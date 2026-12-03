"""
services/ai_providers.py
Gestión CENTRALIZADA de los proveedores de IA de CEO (chat y texto a voz).

CHAT   (orden por defecto): Groq -> Cloudflare GLM-4.7-Flash -> Gemini
VOZ    (orden por defecto): Gemini TTS -> Deepgram Aura-2 (vía Cloudflare Workers AI)

El orden se cambia con las variables AI_CHAT_ORDER / AI_TTS_ORDER (o en
caliente con set_order()). Los proveedores sin credenciales se omiten solos.

Reglas que implementa este módulo:
  * Cada proveedor se intenta como MÁXIMO UNA vez por solicitud (sin reintentos).
  * Se clasifica el fallo: 429 (límite), cuota diaria, 401/403 (credenciales),
    5xx, timeout, error de conexión, respuesta inválida/bloqueada.
  * Cooldown en memoria por proveedor+operación:
      - 429 .......... Retry-After (o 30 s)
      - cuota diaria . hasta el próximo reinicio conocido (Gemini: medianoche
                       del Pacífico; Cloudflare: 00:00 UTC; Groq: Retry-After o 1 h)
      - 401/403 ...... 6 h (no se martilla la API con credenciales malas)
      - 5xx/timeout/red 20 s
  * En cuanto un proveedor responde bien, se devuelve esa respuesta y NO se
    consulta a nadie más.
  * Solicitudes idénticas simultáneas de chat se unifican en una sola llamada.
  * Nunca se registran claves ni el contenido de los mensajes.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import random
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Awaitable, Callable, Optional

import httpx

from config import settings

logger = logging.getLogger("ceo.ai")

# ===================================================================== #
# Errores
# ===================================================================== #


class ErrorKind(str, Enum):
    RATE_LIMIT = "rate_limit"          # 429
    QUOTA = "quota_exhausted"          # cuota diaria agotada
    AUTH = "auth"                      # 401/403
    SERVER = "server_error"            # 5xx
    TIMEOUT = "timeout"
    CONNECTION = "connection"
    INVALID = "invalid_response"       # 200 pero sin texto/audio utilizable
    BLOCKED = "blocked"                # filtro de contenido del proveedor
    CLIENT = "client_error"            # 400/404/422... (petición/modelo mal)
    NOT_CONFIGURED = "not_configured"


_TRANSIENT = {ErrorKind.RATE_LIMIT, ErrorKind.SERVER, ErrorKind.TIMEOUT, ErrorKind.CONNECTION}


class AIProviderError(Exception):
    def __init__(
        self, provider: str, kind: ErrorKind, *, status: Optional[int] = None,
        detail: str = "", retry_after: Optional[float] = None,
        block_reason: Optional[str] = None,
    ) -> None:
        super().__init__(f"{provider}: {kind.value}" + (f" (HTTP {status})" if status else "")
                         + (f" - {detail}" if detail else ""))
        self.provider = provider
        self.kind = kind
        self.status = status
        self.detail = detail
        self.retry_after = retry_after
        self.block_reason = block_reason


class AllProvidersFailed(AIProviderError):
    """Todos los proveedores disponibles fallaron (o no había ninguno)."""

    def __init__(self, op: str, errors: list[AIProviderError]) -> None:
        resumen = "; ".join(f"{e.provider}={e.kind.value}" for e in errors) or "ninguno disponible"
        Exception.__init__(self, f"Todos los proveedores de {op} fallaron: {resumen}")
        self.provider = "all"
        self.kind = errors[-1].kind if errors else ErrorKind.NOT_CONFIGURED
        self.status = None
        self.detail = resumen
        self.retry_after = None
        self.errors = errors
        # Compatibilidad con /resumen: si algún proveedor bloqueó por contenido, se propaga.
        self.block_reason = next((e.block_reason for e in errors if e.block_reason), None)


# ===================================================================== #
# Protección de credenciales
# ===================================================================== #
_GENERIC_SECRET_RE = re.compile(
    r"(AIza[0-9A-Za-z_\-]{20,}|gsk_[0-9A-Za-z]{20,}|Bearer\s+[0-9A-Za-z_\-\.]{10,}"
    r"|(?:key|token|api[_-]?key)=[^&\s'\"]+)",
    re.IGNORECASE,
)


def _known_secrets() -> list[str]:
    vals = [settings.gemini_api_key, settings.groq_api_key, settings.cloudflare_api_token]
    return [v for v in vals if v and len(v) >= 8]


def redact(text: Any) -> str:
    """Quita de un texto cualquier clave conocida o con pinta de clave."""
    out = str(text)
    for secret in _known_secrets():
        out = out.replace(secret, "***")
    return _GENERIC_SECRET_RE.sub("***", out)


# ===================================================================== #
# Salud / cooldown de proveedores
# ===================================================================== #
_cooldowns: dict[str, tuple[float, ErrorKind]] = {}   # "op:provider" -> (hasta_monotonic, motivo)
_stats: dict[str, dict[str, int]] = {}                # "op:provider" -> contadores


def _bump(op: str, provider: str, field_: str, n: int = 1) -> None:
    d = _stats.setdefault(f"{op}:{provider}", {})
    d[field_] = d.get(field_, 0) + n


def _seconds_until_utc_midnight() -> float:
    now = datetime.now(timezone.utc)
    nxt = (now + timedelta(days=1)).replace(hour=0, minute=1, second=0, microsecond=0)
    return (nxt - now).total_seconds()


def _seconds_until_pacific_midnight() -> float:
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("America/Los_Angeles")
    except Exception:  # noqa: BLE001  (sin tzdata)
        tz = timezone(timedelta(hours=-8))
    now = datetime.now(tz)
    nxt = (now + timedelta(days=1)).replace(hour=0, minute=1, second=0, microsecond=0)
    return (nxt - now).total_seconds()


def _quota_reset_seconds(provider: str, retry_after: Optional[float]) -> float:
    if provider == "gemini":
        return _seconds_until_pacific_midnight()
    if provider == "cloudflare":
        return _seconds_until_utc_midnight()
    if retry_after:
        return min(max(retry_after, 60.0), 24 * 3600.0)
    return 3600.0


def _cooldown_seconds(err: AIProviderError) -> float:
    if err.kind is ErrorKind.RATE_LIMIT:
        return min(max(err.retry_after or 30.0, 5.0), 300.0)
    if err.kind is ErrorKind.QUOTA:
        return _quota_reset_seconds(err.provider, err.retry_after)
    if err.kind is ErrorKind.AUTH:
        return 6 * 3600.0
    if err.kind in (ErrorKind.SERVER, ErrorKind.TIMEOUT, ErrorKind.CONNECTION):
        return 20.0
    if err.kind is ErrorKind.CLIENT and err.status == 404:
        return 600.0   # modelo/endpoint inexistente: no insistir en cada mensaje
    return 0.0         # INVALID / BLOCKED dependen del contenido, no del proveedor


def _mark_unavailable(op: str, err: AIProviderError) -> None:
    secs = _cooldown_seconds(err)
    if secs > 0:
        _cooldowns[f"{op}:{err.provider}"] = (time.monotonic() + secs, err.kind)
        logger.warning("AI op=%s provider=%s no disponible %.0f s (motivo=%s)",
                       op, err.provider, secs, err.kind.value)


def _cooldown_left(op: str, provider: str) -> tuple[float, Optional[ErrorKind]]:
    item = _cooldowns.get(f"{op}:{provider}")
    if not item:
        return 0.0, None
    left = item[0] - time.monotonic()
    if left <= 0:
        _cooldowns.pop(f"{op}:{provider}", None)
        return 0.0, None
    return left, item[1]


def provider_status() -> list[dict[str, Any]]:
    """Estado interno (para depurar): configurado, cooldown restante y contadores."""
    rows = []
    for op, order, table in (("chat", _orders["chat"], _CHAT), ("tts", _orders["tts"], _TTS)):
        for name in order:
            left, kind = _cooldown_left(op, name)
            rows.append({
                "op": op, "provider": name,
                "configured": bool(name in table and table[name].configured()),
                "cooldown_s": round(left), "cooldown_reason": kind.value if kind else None,
                **_stats.get(f"{op}:{name}", {}),
            })
    return rows


# ===================================================================== #
# HTTP + clasificación de errores
# ===================================================================== #
_QUOTA_HINTS = (
    "perday", "per day", "requests per day", "tokens per day", "(rpd)", "(tpd)",
    "daily", "free allocation", "neurons", "4006", "billing", "exceeded your current quota",
)
_DAILY_HINTS = ("perday", "per day", "(rpd)", "(tpd)", "daily", "free allocation", "neurons", "4006")


def _parse_retry_after(resp: httpx.Response) -> Optional[float]:
    raw = resp.headers.get("retry-after")
    if raw:
        try:
            return float(raw)
        except ValueError:
            pass
    m = re.search(r'retryDelay"\s*:\s*"(\d+(?:\.\d+)?)s', resp.text[:4000])
    if m:
        return float(m.group(1))
    m = re.search(r"try again in (\d+(?:\.\d+)?)\s*(ms|s|m)\b", resp.text[:2000], re.IGNORECASE)
    if m:
        val, unit = float(m.group(1)), m.group(2).lower()
        return val / 1000 if unit == "ms" else val * 60 if unit == "m" else val
    return None


def _extract_detail(resp: httpx.Response) -> str:
    try:
        data = resp.json()
    except Exception:  # noqa: BLE001
        return redact(resp.text[:200])
    msg = None
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict):
            msg = err.get("message")
        elif isinstance(err, str):
            msg = err
        if not msg and isinstance(data.get("errors"), list) and data["errors"]:
            first = data["errors"][0]
            if isinstance(first, dict):
                msg = f"{first.get('code')}: {first.get('message')}"
    return redact(str(msg or resp.text)[:240])


def _error_from_response(provider: str, resp: httpx.Response) -> AIProviderError:
    status = resp.status_code
    body = resp.text[:3000].lower()
    detail = _extract_detail(resp)
    retry_after = _parse_retry_after(resp)
    if status == 429 or (status in (402, 403) and any(h in body for h in _DAILY_HINTS)):
        daily = any(h in body for h in _DAILY_HINTS)
        kind = ErrorKind.QUOTA if (daily or status == 402) else ErrorKind.RATE_LIMIT
    elif status in (401, 403):
        kind = ErrorKind.AUTH
    elif status == 408:
        kind = ErrorKind.TIMEOUT
    elif status >= 500:
        kind = ErrorKind.SERVER
    else:
        kind = ErrorKind.CLIENT
    return AIProviderError(provider, kind, status=status, detail=detail, retry_after=retry_after)


async def _post(provider: str, url: str, *, headers: dict[str, str], payload: dict, timeout: float) -> httpx.Response:
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(url, headers=headers, json=payload)
    except httpx.TimeoutException as exc:
        raise AIProviderError(provider, ErrorKind.TIMEOUT, detail=type(exc).__name__) from None
    except httpx.HTTPError as exc:
        # Se omite str(exc): puede contener la URL completa.
        raise AIProviderError(provider, ErrorKind.CONNECTION, detail=type(exc).__name__) from None
    if resp.status_code >= 400:
        raise _error_from_response(provider, resp)
    return resp


# ===================================================================== #
# Datos de entrada/salida
# ===================================================================== #
@dataclass
class ChatResult:
    text: str
    provider: str
    model: str
    usage: dict[str, int] = field(default_factory=dict)


@dataclass
class AudioResult:
    data: bytes
    provider: str
    model: str
    kind: str                       # "pcm16" (crudo, mono) | "encoded" (mp3/ogg/wav...: ffmpeg lo detecta)
    sample_rate: int = 24000


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: max(limit - 1, 0)].rstrip() + "…"


def trim_history(history: Optional[list[dict[str, str]]], max_chars: Optional[int] = None) -> list[dict[str, str]]:
    """Conserva los turnos MÁS RECIENTES que quepan en el presupuesto de caracteres
    y descarta duplicados consecutivos idénticos. Mismo recorte para todos los proveedores."""
    budget = max_chars or settings.ai_max_history_chars
    kept: list[dict[str, str]] = []
    used = 0
    for turn in reversed(history or []):
        text = turn.get("text", "")
        if not text:
            continue
        if kept and kept[-1] == turn:
            continue
        if used + len(text) > budget and kept:
            break
        kept.append(turn)
        used += len(text)
    kept.reverse()
    # La conversación debe empezar con un turno de usuario.
    while kept and kept[0]["role"] != "user":
        kept.pop(0)
    return kept


@dataclass
class _ChatReq:
    system: str
    history: list[dict[str, str]]
    prompt: str
    max_tokens: int
    temperature: float = 0.9


# ===================================================================== #
# Proveedores de CHAT
# ===================================================================== #
def _strip_think(text: str) -> str:
    return re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE).strip()


def _openai_messages(req: _ChatReq) -> list[dict[str, str]]:
    msgs = [{"role": "system", "content": req.system}]
    for turn in req.history:
        msgs.append({"role": "assistant" if turn["role"] == "model" else "user", "content": turn["text"]})
    msgs.append({"role": "user", "content": req.prompt})
    return msgs


def _usage_openai(u: Any) -> dict[str, int]:
    if not isinstance(u, dict):
        return {}
    return {k: int(v) for k, v in (
        ("in", u.get("prompt_tokens")), ("out", u.get("completion_tokens")), ("total", u.get("total_tokens"))
    ) if isinstance(v, (int, float))}


class _Provider:
    name = ""
    def configured(self) -> bool: ...  # noqa: E704
    def model(self) -> str: ...        # noqa: E704


class GroqChat(_Provider):
    name = "groq"
    URL = "https://api.groq.com/openai/v1/chat/completions"

    def configured(self) -> bool:
        return bool(settings.groq_api_key)

    def model(self) -> str:
        return settings.groq_model

    async def run(self, req: _ChatReq) -> tuple[str, dict[str, int]]:
        payload = {"model": self.model(), "messages": _openai_messages(req),
                   "temperature": req.temperature, "max_tokens": req.max_tokens}
        resp = await _post(self.name, self.URL, headers={"Authorization": f"Bearer {settings.groq_api_key}"},
                           payload=payload, timeout=settings.ai_chat_timeout)
        try:
            data = resp.json()
            text = (data["choices"][0]["message"].get("content") or "").strip()
        except Exception:  # noqa: BLE001
            raise AIProviderError(self.name, ErrorKind.INVALID, detail="JSON inesperado") from None
        if not text:
            raise AIProviderError(self.name, ErrorKind.INVALID, detail="texto vacío")
        return text, _usage_openai(data.get("usage"))


class CloudflareChat(_Provider):
    """Workers AI: POST /accounts/{id}/ai/run/@cf/zai-org/glm-4.7-flash (Bearer token)."""
    name = "cloudflare"

    def configured(self) -> bool:
        return bool(settings.cloudflare_api_token and settings.cloudflare_account_id)

    def model(self) -> str:
        return settings.cloudflare_chat_model

    def url(self) -> str:
        return f"https://api.cloudflare.com/client/v4/accounts/{settings.cloudflare_account_id}/ai/run/{self.model()}"

    @staticmethod
    def _extract_text(data: Any) -> tuple[str, dict[str, int]]:
        """Acepta las dos formas que devuelve Workers AI:
           {"result": {"response": "..."}}  ó  {"result": {"choices": [{"message": {"content": "..."}}]}}"""
        result = data.get("result", data) if isinstance(data, dict) else None
        if not isinstance(result, dict):
            raise ValueError("sin result")
        text: Any = None
        if isinstance(result.get("response"), str):
            text = result["response"]
        elif isinstance(result.get("choices"), list) and result["choices"]:
            content = (result["choices"][0].get("message") or {}).get("content")
            if isinstance(content, list):  # bloques [{"type":"text","text":...}]
                content = "".join(b.get("text", "") for b in content if isinstance(b, dict))
            text = content
        elif isinstance(result.get("output_text"), str):
            text = result["output_text"]
        if not isinstance(text, str):
            raise ValueError("sin texto")
        return _strip_think(text), _usage_openai(result.get("usage"))

    async def run(self, req: _ChatReq) -> tuple[str, dict[str, int]]:
        payload = {"messages": _openai_messages(req), "max_tokens": req.max_tokens, "temperature": req.temperature}
        resp = await _post(self.name, self.url(),
                           headers={"Authorization": f"Bearer {settings.cloudflare_api_token}"},
                           payload=payload, timeout=settings.ai_chat_timeout)
        try:
            data = resp.json()
        except Exception:  # noqa: BLE001
            raise AIProviderError(self.name, ErrorKind.INVALID, detail="JSON inesperado") from None
        if isinstance(data, dict) and data.get("success") is False:
            fake = AIProviderError(self.name, ErrorKind.INVALID, detail=redact(json.dumps(data.get("errors"))[:200]))
            if any(h in str(data.get("errors")).lower() for h in _DAILY_HINTS):
                fake.kind = ErrorKind.QUOTA
            raise fake
        try:
            text, usage = self._extract_text(data)
        except Exception:  # noqa: BLE001
            raise AIProviderError(self.name, ErrorKind.INVALID, detail="formato de respuesta inesperado") from None
        if not text:
            # Modelos con razonamiento pueden gastar todos los tokens "pensando".
            raise AIProviderError(self.name, ErrorKind.INVALID, detail="texto vacío")
        return text, usage


class GeminiChat(_Provider):
    name = "gemini"
    URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

    def configured(self) -> bool:
        return bool(settings.gemini_api_key)

    def model(self) -> str:
        return settings.gemini_model

    async def run(self, req: _ChatReq) -> tuple[str, dict[str, int]]:
        contents = [{"role": t["role"], "parts": [{"text": t["text"]}]} for t in req.history]
        contents.append({"role": "user", "parts": [{"text": req.prompt}]})
        payload = {
            "system_instruction": {"parts": [{"text": req.system}]},
            "contents": contents,
            "generationConfig": {"temperature": req.temperature, "maxOutputTokens": req.max_tokens},
        }
        # La clave va en un header (no en la URL) para que nunca aparezca en errores/logs.
        resp = await _post(self.name, self.URL.format(model=self.model()),
                           headers={"x-goog-api-key": settings.gemini_api_key},
                           payload=payload, timeout=settings.ai_chat_timeout)
        try:
            data = resp.json()
        except Exception:  # noqa: BLE001
            raise AIProviderError(self.name, ErrorKind.INVALID, detail="JSON inesperado") from None
        try:
            parts = data["candidates"][0]["content"]["parts"]
            text = "".join(p.get("text", "") for p in parts).strip()
        except (KeyError, IndexError, TypeError):
            text = ""
        if not text:
            block = (data.get("promptFeedback") or {}).get("blockReason") if isinstance(data, dict) else None
            finish = None
            try:
                finish = data["candidates"][0].get("finishReason")
            except Exception:  # noqa: BLE001
                pass
            kind = ErrorKind.BLOCKED if block else ErrorKind.INVALID
            raise AIProviderError(self.name, kind, detail=f"finishReason={finish} blockReason={block}",
                                  block_reason=block)
        um = data.get("usageMetadata") or {}
        usage = {k: int(v) for k, v in (("in", um.get("promptTokenCount")), ("out", um.get("candidatesTokenCount")),
                                        ("total", um.get("totalTokenCount"))) if isinstance(v, (int, float))}
        return text, usage


_CHAT: dict[str, Any] = {"groq": GroqChat(), "cloudflare": CloudflareChat(), "gemini": GeminiChat()}


# ===================================================================== #
# Proveedores de VOZ (TTS)
# ===================================================================== #
def _default_pcm_rate(mime: str) -> int:
    m = re.search(r"rate=(\d+)", mime or "")
    return int(m.group(1)) if m else 24000


def _voice_list(raw: str) -> list[str]:
    """'Charon, Orus ,Fenrir' -> ['Charon', 'Orus', 'Fenrir'] (sin repetidos ni vacíos)."""
    return list(dict.fromkeys(v.strip() for v in (raw or "").split(",") if v.strip()))


def gemini_voice() -> str:
    """Una voz de GEMINI_TTS_VOICE (lista separada por comas): al azar en cada audio."""
    voices = _voice_list(settings.gemini_tts_voice)
    return random.choice(voices) if voices else "Kore"


class GeminiTTS(_Provider):
    name = "gemini"

    def configured(self) -> bool:
        return bool(settings.gemini_api_key)

    def model(self) -> str:
        return settings.gemini_tts_model

    async def run(self, text: str) -> AudioResult:
        payload = {
            "contents": [{"role": "user", "parts": [{"text": text}]}],
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": gemini_voice()}}},
            },
        }
        resp = await _post(self.name, GeminiChat.URL.format(model=self.model()),
                           headers={"x-goog-api-key": settings.gemini_api_key},
                           payload=payload, timeout=settings.ai_tts_timeout)
        try:
            part = resp.json()["candidates"][0]["content"]["parts"][0]["inlineData"]
            pcm = base64.b64decode(part["data"])
            rate = _default_pcm_rate(part.get("mimeType", ""))
        except Exception:  # noqa: BLE001
            raise AIProviderError(self.name, ErrorKind.INVALID,
                                  detail="Gemini no devolvió audio (¿texto bloqueado?)") from None
        if not pcm:
            raise AIProviderError(self.name, ErrorKind.INVALID, detail="audio vacío")
        return AudioResult(pcm, self.name, self.model(), "pcm16", rate)


# Voces en español de Deepgram Aura-2 (modelo aura-2-es). VERIFICAR contra la
# documentación vigente de Cloudflare/Deepgram: si agregan o quitan voces, se
# edita solo esta lista.
DEEPGRAM_ES_VOICES: frozenset[str] = frozenset({
    "celeste", "estrella", "nestor", "sirio", "carina", "alvaro", "diana", "aquila", "selena",
    "javier", "agustina", "antonia", "gloria", "luciano", "olivia", "silvia", "valerio",
})
DEEPGRAM_DEFAULT_VOICE = "celeste"
_DEEPGRAM_MAX_CHARS = 1900   # el límite del modelo es ~2000 caracteres por solicitud
_voice_warned = False


def deepgram_voice() -> str:
    """Una voz de DEEPGRAM_VOICE (lista separada por comas), elegida al azar en cada audio y
    validada contra las voces que admite aura-2-es. Las que no existan se ignoran."""
    global _voice_warned
    wanted = [v.lower() for v in _voice_list(settings.deepgram_voice)]
    valid = [v for v in wanted if v in DEEPGRAM_ES_VOICES]
    if len(valid) != len(wanted) and not _voice_warned:
        _voice_warned = True
        logger.warning("DEEPGRAM_VOICE incluye voces que no están en aura-2-es (%s); se ignoran.",
                       ", ".join(v for v in wanted if v not in DEEPGRAM_ES_VOICES))
    if valid:
        return random.choice(valid)
    if not _voice_warned:
        _voice_warned = True
        logger.warning("Ninguna voz válida en DEEPGRAM_VOICE; uso %r.", DEEPGRAM_DEFAULT_VOICE)
    return DEEPGRAM_DEFAULT_VOICE


def _fit_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    cut = text[:limit]
    end = max(cut.rfind(". "), cut.rfind("? "), cut.rfind("! "), cut.rfind("\n"))
    return cut[: end + 1].strip() if end > limit * 0.5 else cut.strip()


class DeepgramTTS(_Provider):
    """Deepgram Aura-2 (español) en Cloudflare Workers AI. Solo convierte texto en voz."""
    name = "deepgram"

    def configured(self) -> bool:
        return bool(settings.cloudflare_api_token and settings.cloudflare_account_id)

    def model(self) -> str:
        return settings.deepgram_model

    def url(self) -> str:
        return f"https://api.cloudflare.com/client/v4/accounts/{settings.cloudflare_account_id}/ai/run/{self.model()}"

    async def run(self, text: str) -> AudioResult:
        payload = {"text": _fit_text(text, _DEEPGRAM_MAX_CHARS), "speaker": deepgram_voice(),
                   "encoding": settings.deepgram_encoding}
        resp = await _post(self.name, self.url(),
                           headers={"Authorization": f"Bearer {settings.cloudflare_api_token}"},
                           payload=payload, timeout=settings.ai_tts_timeout)
        ctype = (resp.headers.get("content-type") or "").lower()
        audio: bytes = b""
        if "json" in ctype:
            # Algunas rutas devuelven {"result": {"audio": "<base64>"}}.
            try:
                data = resp.json()
                res = data.get("result", data)
                b64 = res.get("audio") if isinstance(res, dict) else None
                audio = base64.b64decode(b64) if isinstance(b64, str) else b""
            except Exception:  # noqa: BLE001
                audio = b""
        else:
            audio = resp.content   # datos binarios de audio (audio/mpeg, audio/wav, ...)
        if len(audio) < 200 or audio[:1] == b"{":
            raise AIProviderError(self.name, ErrorKind.INVALID, detail="audio vacío o no binario")
        return AudioResult(audio, self.name, self.model(), "encoded")


_TTS: dict[str, Any] = {"gemini": GeminiTTS(), "deepgram": DeepgramTTS()}

# ===================================================================== #
# Orden configurable
# ===================================================================== #
_orders: dict[str, list[str]] = {"chat": [], "tts": []}


def _parse_order(raw: str, table: dict[str, Any], default: list[str]) -> list[str]:
    names = [n.strip().lower() for n in (raw or "").split(",") if n.strip()]
    names = [n for n in dict.fromkeys(names) if n in table]
    return names or default


def set_order(op: str, order: list[str]) -> list[str]:
    """Cambia en caliente el orden de prioridad ('chat' o 'tts'). Ignora nombres desconocidos."""
    table = _CHAT if op == "chat" else _TTS
    _orders[op] = _parse_order(",".join(order), table, _orders[op])
    return list(_orders[op])


_orders["chat"] = _parse_order(settings.ai_chat_order, _CHAT, ["groq", "cloudflare", "gemini"])
_orders["tts"] = _parse_order(settings.ai_tts_order, _TTS, ["gemini", "deepgram"])


def chat_available() -> bool:
    return any(_CHAT[n].configured() for n in _orders["chat"])


def tts_available() -> bool:
    return any(_TTS[n].configured() for n in _orders["tts"])


# ===================================================================== #
# Orquestador genérico con fallback
# ===================================================================== #
async def _run_chain(op: str, table: dict[str, Any], call: Callable[[Any], Awaitable[Any]]) -> Any:
    errors: list[AIProviderError] = []
    skipped: list[tuple[float, str]] = []
    attempted = 0
    names = _orders[op]

    async def _try(name: str) -> Any:
        prov = table[name]
        t0 = time.monotonic()
        try:
            result = await call(prov)
        except AIProviderError as err:
            _bump(op, name, "errors")
            _mark_unavailable(op, err)
            errors.append(err)
            nxt = next((n for n in names[names.index(name) + 1:] if table[n].configured()), None)
            logger.warning("AI op=%s provider=%s model=%s ERROR=%s http=%s detail=%s -> %s",
                           op, name, prov.model(), err.kind.value, err.status, redact(err.detail),
                           f"cambio a {nxt}" if nxt else "sin más proveedores")
            return None
        except Exception as exc:  # noqa: BLE001  (bug inesperado: nunca debe tumbar el fallback)
            err = AIProviderError(name, ErrorKind.INVALID, detail=type(exc).__name__)
            _bump(op, name, "errors")
            errors.append(err)
            logger.exception("AI op=%s provider=%s fallo inesperado (%s)", op, name, type(exc).__name__)
            return None
        _bump(op, name, "ok")
        usage = getattr(result, "usage", None) or {}
        logger.info("AI op=%s provider=%s model=%s ok latency=%.2fs usage=%s%s",
                    op, name, prov.model(), time.monotonic() - t0, usage or "n/d",
                    f" (tras fallo de {', '.join(e.provider for e in errors)})" if errors else "")
        return result

    for name in names:
        prov = table.get(name)
        if prov is None or not prov.configured():
            continue
        left, kind = _cooldown_left(op, name)
        if left > 0:
            skipped.append((left, name))
            _bump(op, name, "skipped")
            logger.info("AI op=%s provider=%s omitido (cooldown %.0f s, %s)", op, name, left,
                        kind.value if kind else "?")
            continue
        attempted += 1
        result = await _try(name)
        if result is not None:
            return result

    # Todos en cooldown: si el motivo es transitorio, se intenta (una vez) el que se libera antes.
    if attempted == 0 and skipped:
        skipped.sort()
        for _left, name in skipped:
            _l, kind = _cooldown_left(op, name)
            if kind in _TRANSIENT:
                result = await _try(name)
                if result is not None:
                    return result
                break
    raise AllProvidersFailed(op, errors)


# ===================================================================== #
# API pública: CHAT
# ===================================================================== #
_inflight: dict[str, "asyncio.Future[ChatResult]"] = {}


async def chat(prompt: str, history: Optional[list[dict[str, str]]] = None, *, system: str,
               max_tokens: Optional[int] = None, temperature: float = 0.9) -> ChatResult:
    """Responde con el primer proveedor de chat disponible. Mismo `system` e historial para todos."""
    req = _ChatReq(
        system=system,
        history=trim_history(history),
        prompt=_clip(prompt, settings.ai_max_prompt_chars),
        max_tokens=max_tokens or settings.ai_max_output_tokens,
        temperature=temperature,
    )
    key = hashlib.sha1(json.dumps([req.system, req.history, req.prompt, req.max_tokens],
                                  ensure_ascii=False).encode()).hexdigest()
    fut = _inflight.get(key)
    if fut is None:
        fut = asyncio.ensure_future(_run_chain("chat", _CHAT, lambda p: _chat_one(p, req)))
        _inflight[key] = fut

        def _done(f: "asyncio.Future[ChatResult]") -> None:
            _inflight.pop(key, None)
            if not f.cancelled():
                f.exception()  # marca la excepción como consumida
        fut.add_done_callback(_done)
    else:
        logger.info("AI op=chat solicitud idéntica en curso: se reutiliza la misma llamada")
    return await asyncio.shield(fut)


async def _chat_one(prov: Any, req: _ChatReq) -> ChatResult:
    text, usage = await prov.run(req)
    return ChatResult(text=text, provider=prov.name, model=prov.model(), usage=usage)


# ===================================================================== #
# API pública: VOZ
# ===================================================================== #
async def synthesize(text: str) -> AudioResult:
    """Convierte texto en voz con el primer proveedor TTS disponible (Gemini -> Deepgram por defecto)."""
    async def _one(prov: Any) -> AudioResult:
        return await prov.run(text)
    return await _run_chain("tts", _TTS, _one)
