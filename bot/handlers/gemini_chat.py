"""
handlers/gemini_chat.py
Integración con la API de Gemini (Google AI Studio). Cuando alguien escribe
un mensaje que EMPIEZA con la palabra "ceo" (sin importar mayúsculas o
minúsculas: "CEO", "Ceo", "ceo", etc.) en un grupo ACTIVADO, el bot le
manda el resto del mensaje a Gemini y responde con el resultado, como si
fuera una persona normal charlando (con emojis, tono natural, etc).

Ejemplos que disparan la respuesta de TEXTO:
    "ceo que hora es en nicaragua"
    "CEO cuéntame un chiste"
    "Ceo, ¿cómo estás?"

Si después de "ceo" sigue la palabra "audio", en vez de texto se genera
una NOTA DE VOZ real (usando el modelo TTS de Gemini) con lo que sigue:
    "ceo audio: diles buenos días a todos"
    "CEO audio cuéntales un chiste"

Requiere GEMINI_API_KEY configurada en el .env (ver README para sacar una
key gratis en https://aistudio.google.com/apikey). Si no está configurada,
el trigger simplemente no hace nada (no rompe el bot).

SISTEMA MULTI-IA (ver services/ai_providers.py, donde vive toda la lógica de
proveedores y respaldo):
  CHAT : Groq -> Cloudflare GLM-4.7-Flash -> Gemini
  VOZ  : Gemini TTS -> Deepgram Aura-2 (Cloudflare Workers AI)
Todos los proveedores de chat reciben exactamente el mismo prompt de personalidad,
historial y memoria corta de la conversación. El orden se cambia con
AI_CHAT_ORDER / AI_TTS_ORDER en el .env. Deepgram solo convierte texto en voz; la
conversación sigue siendo de los modelos de chat.

La función de audio además requiere tener `ffmpeg` instalado en el
servidor (para convertir el audio crudo que devuelve Gemini al formato
OGG/Opus que exige Telegram para notas de voz):
    apt install -y ffmpeg
"""
from __future__ import annotations

import asyncio
import logging
import re
import tempfile
import uuid
from collections import OrderedDict
from pathlib import Path

from telegram import Update
from telegram.constants import ChatAction, ChatType
from telegram.ext import ContextTypes

from config import settings
from database import Database
from services import ai_providers
from utils.message_log import get_previous

logger = logging.getLogger(__name__)

# Dispara con "ceo" al INICIO del mensaje (mayúsc/minúsc, con o sin coma/
# dos puntos después: "ceo,", "ceo:", "ceo que hora es...").
_TRIGGER_RE = re.compile(r"^\s*ceo\b[\s,:.\-]*", re.IGNORECASE)

# Si justo después viene la palabra "audio", el resto se convierte en nota
# de voz en vez de responderse como texto: "ceo audio: <texto>".
_AUDIO_RE = re.compile(r"^audio\b[\s,:.\-]*", re.IGNORECASE)
_IMAGE_RE = re.compile(r"^(imagen|imágen|dibuja|dibújame)\b[\s,:.\-]*", re.IGNORECASE)

_SYSTEM_PROMPT = (
    "Eres un integrante más de un grupo de Telegram, no un asistente corporativo ni "
    "formal. Escribes en español neutro/latino, tal como hablaría cualquier persona "
    "del grupo, no como un ejecutivo ni con lenguaje de oficina.\n\n"
    "Se te muestra el historial reciente de la conversación con esta persona (si lo "
    "hay) antes del mensaje nuevo. Úsalo para seguir el hilo: si la pregunta se conecta "
    "con algo dicho antes, respóndela con ese contexto en mente en vez de repetirte o "
    "ignorar lo anterior, como haría cualquiera siguiendo una charla.\n\n"
    "Sobre el tono: fíjate en cómo habla la gente en ese chat (formal, relajado, con "
    "groserías leves, sarcástico, con modismos locales, etc.) y responde en ese mismo "
    "registro, no con un tono propio fijo. Evita los emojis salvo que aporten algo "
    "puntual; nunca los uses en cada frase ni como muletilla.\n\n"
    "Adapta la extensión según lo que te pregunten:\n"
    "- Para saludos, comentarios casuales, bromas o preguntas simples/random: responde "
    "breve y natural, 1-4 frases, sin sonar impostado.\n"
    "- Para preguntas específicas, técnicas, que pidan un dato concreto, una explicación, "
    "instrucciones, o algo que requiera precisión (cálculos, definiciones, cómo hacer algo, "
    "hechos, tutoriales, etc.): responde clara, completa y bien explicada, con el nivel de "
    "detalle que la pregunta necesite (puede ser más larga si hace falta, con pasos o "
    "puntos si ayuda a entender mejor), sin sacrificar precisión por el tono.\n\n"
    "No expliques que eres una IA, que estás 'siguiendo el hilo' o que estás adaptando "
    "el tono; simplemente responde cada mensaje como corresponda."
)

# Historial de conversación en memoria, por (chat_id, user_id), para que el
# bot pueda seguir el hilo si la misma persona le vuelve a escribir. Se guardan
# como máximo las últimas settings.ai_history_turns interacciones (par
# pregunta/respuesta) y cada mensaje se recorta, para no disparar el consumo de
# tokens. Lo que se va descartando deja una nota mínima (sin llamar a la IA) con
# los temas ya tratados, que se agrega al prompt de sistema de TODOS los proveedores.
_MAX_TURN_CHARS = {"user": 700, "model": 1200}
_MEMO_MAX_CHARS = 300
_conversation_history: dict[tuple[int, int], list[dict[str, str]]] = {}
_conversation_memo: dict[tuple[int, int], str] = {}


def _get_history(chat_id: int, user_id: int) -> list[dict[str, str]]:
    return _conversation_history.setdefault((chat_id, user_id), [])


def _push_history(chat_id: int, user_id: int, question: str, answer: str) -> None:
    history = _get_history(chat_id, user_id)
    history.append({"role": "user", "text": _clip_text(question, _MAX_TURN_CHARS["user"])})
    history.append({"role": "model", "text": _clip_text(answer, _MAX_TURN_CHARS["model"])})
    excess = len(history) - settings.ai_history_turns * 2
    if excess > 0:
        dropped = history[:excess]
        del history[:excess]
        topics = " | ".join(_clip_text(t["text"], 60) for t in dropped if t["role"] == "user")
        if topics:
            memo = (_conversation_memo.get((chat_id, user_id), "") + " | " + topics).strip(" |")
            _conversation_memo[(chat_id, user_id)] = memo[-_MEMO_MAX_CHARS:]


def _clip_text(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _system_prompt(memo: str = "") -> str:
    if not memo:
        return _SYSTEM_PROMPT
    return _SYSTEM_PROMPT + "\n\nTemas que ya se habló antes con esta persona (nota breve): " + memo


class GeminiError(Exception):
    def __init__(self, message: str, *, block_reason: str | None = None) -> None:
        super().__init__(message)
        self.block_reason = block_reason


# --------------------------------------------------------------------- #
# Texto (chat normal) — delegado en services/ai_providers.py
# --------------------------------------------------------------------- #
# Máximo 5 consultas a la IA a la vez, para que una IA lenta o caída no acumule
# tareas. El tope de tiempo de TODA la cadena de proveedores es AI_TOTAL_TIMEOUT.
_AI_SEM = asyncio.Semaphore(5)


async def _ask_ai(prompt: str, history: list[dict[str, str]] | None = None, memo: str = "") -> str:
    """Punto único de consulta de chat (lo usan también ceo_brain y ceo_moderation).
    Groq -> Cloudflare GLM-4.7-Flash -> Gemini, con el mismo prompt para todos."""
    async with _AI_SEM:
        try:
            result = await asyncio.wait_for(
                ai_providers.chat(prompt, history, system=_system_prompt(memo)),
                timeout=settings.ai_total_timeout,
            )
        except asyncio.TimeoutError as exc:
            logger.warning("La IA tardó más de %s s en responder; consulta cancelada.", settings.ai_total_timeout)
            raise GeminiError("La IA tardó demasiado en responder (timeout).") from exc
    return result.text


# --------------------------------------------------------------------- #
# Audio (texto a voz)
# --------------------------------------------------------------------- #
async def _to_ogg(data: bytes, *, pcm_rate: int | None = None) -> Path:
    """Convierte audio a .ogg/Opus (único formato válido para send_voice).
    pcm_rate != None -> PCM16 mono crudo (Gemini). None -> audio con contenedor
    (mp3/wav/ogg de Deepgram): ffmpeg detecta el formato solo.
    Requiere `ffmpeg` instalado en el sistema."""
    out_path = Path(tempfile.gettempdir()) / f"ceo_tts_{uuid.uuid4().hex}.ogg"
    input_args = ["-f", "s16le", "-ar", str(pcm_rate), "-ac", "1"] if pcm_rate else []
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", *input_args, "-i", "pipe:0",
            "-c:a", "libopus", "-b:a", "48k", "-ac", "1", "-y", str(out_path),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise GeminiError(
            "ffmpeg no está instalado en el servidor. Instálalo con: apt install -y ffmpeg"
        ) from exc

    _, stderr = await proc.communicate(input=data)
    if proc.returncode != 0 or not out_path.exists():
        out_path.unlink(missing_ok=True)
        raise GeminiError(f"ffmpeg falló al convertir el audio: {stderr.decode(errors='ignore')[:300]}")
    return out_path


async def _generate_voice_note(text: str) -> Path:
    """Gemini TTS primero; si falla (429, cuota, timeout, 5xx...), Deepgram Aura-2.
    Se genera UN solo audio por solicitud."""
    audio = await ai_providers.synthesize(text)
    if audio.kind == "pcm16":
        return await _to_ogg(audio.data, pcm_rate=audio.sample_rate)
    return await _to_ogg(audio.data)


# Evita generar dos audios para la misma solicitud (reentregas de Telegram, doble
# disparo): se recuerdan los mensajes en curso y los últimos ya atendidos.
_audio_inflight: set[tuple[int, int]] = set()
_audio_done: "OrderedDict[tuple[int, int], None]" = OrderedDict()
_AUDIO_DONE_MAX = 300


async def _handle_audio_request(update: Update, context: ContextTypes.DEFAULT_TYPE, text_to_speak: str) -> None:
    message = update.effective_message
    chat = update.effective_chat

    if not text_to_speak:
        await message.reply_text(
            "🎙️ Dime qué quieres que diga. Ejemplo: «ceo audio: hola a todos, buenos días»"
        )
        return

    if not ai_providers.tts_available():
        await message.reply_text("😅 La voz no está configurada todavía (falta GEMINI_API_KEY o las claves de Cloudflare).")
        return

    key = (chat.id, message.message_id)
    if key in _audio_inflight or key in _audio_done:
        return  # ya se está generando / ya se respondió este mismo pedido
    _audio_inflight.add(key)

    try:
        try:
            await context.bot.send_chat_action(chat.id, ChatAction.RECORD_VOICE)
        except Exception:  # noqa: BLE001
            pass

        try:
            ogg_path = await _generate_voice_note(text_to_speak)
        except Exception as exc:  # noqa: BLE001
            logger.warning("No se pudo generar el audio (Gemini + Deepgram): %s", ai_providers.redact(exc))
            await message.reply_text("😅 No pude generar el audio ahora mismo, intenta de nuevo en un ratito.")
            return

        try:
            with open(ogg_path, "rb") as audio_file:
                await message.reply_voice(audio_file)
            _audio_done[key] = None
            while len(_audio_done) > _AUDIO_DONE_MAX:
                _audio_done.popitem(last=False)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Error enviando la nota de voz: %s", ai_providers.redact(exc))
            await message.reply_text("😅 Generé el audio pero no pude enviarlo, intenta de nuevo.")
        finally:
            try:
                ogg_path.unlink(missing_ok=True)
            except OSError:
                pass
    finally:
        _audio_inflight.discard(key)


# --------------------------------------------------------------------- #
# Trigger principal
# --------------------------------------------------------------------- #
async def ceo_trigger(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    chat = update.effective_chat
    if message is None or not message.text or chat is None or chat.type == ChatType.PRIVATE:
        return

    match = _TRIGGER_RE.match(message.text)
    if not match:
        return

    if not ai_providers.chat_available() and not ai_providers.tts_available():
        return  # función no configurada todavía (ningún proveedor con clave): ignorar en silencio

    db: Database = context.application.bot_data["db"]
    if not await db.is_group_activated(chat.id):
        return  # solo respondemos en grupos activados por el owner

    remainder = message.text[match.end():].strip()

    # ¿Pidieron audio? ("ceo audio: <texto>" / "ceo audio <texto>")
    audio_match = _AUDIO_RE.match(remainder)
    if audio_match:
        text_to_speak = remainder[audio_match.end():].strip()
        await _handle_audio_request(update, context, text_to_speak)
        return

    # ¿Pidieron una imagen? ("ceo imagen una flor"): solo administradores, ver handlers/ceo_imagen.py
    image_match = _IMAGE_RE.match(remainder)
    if image_match:
        from handlers.ceo_imagen import handle_image_request
        await handle_image_request(update, context, remainder[image_match.end():])
        return

    # ¿Es una orden de moderación en lenguaje natural ("CEO banealo",
    # "CEO mutealo 10 minutos", "CEO borra esto")? Import perezoso para
    # evitar import circular (ceo_moderation importa _ask_ai de este
    # mismo módulo). Si algo falla acá, NUNCA debe frenar el chat normal.
    if remainder:
        try:
            from handlers.ceo_moderation import try_handle_moderation_intent
            handled = await try_handle_moderation_intent(update, context, remainder)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Error en el clasificador de moderación de CEO (sigo con chat normal): %s", exc)
            handled = False
        if handled:
            return

    # Chat normal de texto
    question = remainder or "Salúdame brevemente y pregúntame en qué puedes ayudar."
    user_id = update.effective_user.id if update.effective_user else 0
    history = _get_history(chat.id, user_id)
    memo = _conversation_memo.get((chat.id, user_id), "")

    try:
        await context.bot.send_chat_action(chat.id, ChatAction.TYPING)
    except Exception:  # noqa: BLE001
        pass

    try:
        answer = await _ask_ai(question, history, memo)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Error consultando la IA (todos los proveedores): %s", ai_providers.redact(exc))
        await message.reply_text("😅 Se me trabó la cabeza justo ahora, intenta de nuevo en un ratito.")
        return

    _push_history(chat.id, user_id, question, answer)
    await message.reply_text(answer)


# --------------------------------------------------------------------- #
# /resumen — resumir lo último que se habló, para el que vuelve después
# de un rato sin mirar el grupo.
# --------------------------------------------------------------------- #
DEFAULT_RESUMEN_COUNT = 150
MAX_RESUMEN_COUNT = 400  # tope real: es cuánto guarda utils/message_log.py por chat

_RESUMEN_PROMPT = (
    "Te paso la transcripción reciente de un grupo de Telegram, línea por línea como "
    "\"Nombre: mensaje\". Hacé un resumen breve, en viñetas, de los temas de los que se habló, "
    "quién dijo qué solo si es relevante para entender el tema, y si hubo alguna decisión o "
    "acuerdo. No inventes nada que no esté en la transcripción. Si hay mensajes de sistema, "
    "imágenes, stickers u otros mensajes sin texto útil, ignoralos. Respondé directamente con "
    "el resumen, sin introducciones tipo \"Acá tienes el resumen\".\n\n"
    "Transcripción:\n{transcript}"
)


async def resumen_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    chat = update.effective_chat
    if chat is None or chat.type == ChatType.PRIVATE:
        await message.reply_text("Este comando se usa dentro de un grupo.")
        return

    if not ai_providers.chat_available():
        await message.reply_text(
            "😅 Esta función necesita que el owner del bot configure al menos una IA "
            "(GROQ_API_KEY, GEMINI_API_KEY o CLOUDFLARE_API_TOKEN + CLOUDFLARE_ACCOUNT_ID) en el .env. Avisale."
        )
        return

    db: Database = context.application.bot_data["db"]
    if not await db.is_group_activated(chat.id):
        await message.reply_text("Este grupo todavía no está activado con /activar.")
        return

    count = DEFAULT_RESUMEN_COUNT
    if context.args and context.args[0].isdigit():
        count = max(10, min(MAX_RESUMEN_COUNT, int(context.args[0])))

    stubs = get_previous(chat.id, message.message_id, count)
    stubs = [s for s in stubs if s.text]
    if not stubs:
        await message.reply_text(
            "No tengo mensajes recientes registrados todavía para resumir "
            "(el historial se guarda en memoria mientras el bot está corriendo, "
            "así que si se reinició hace poco, puede que todavía no haya nada)."
        )
        return

    transcript = "\n".join(f"{s.name}: {s.text}" for s in stubs)
    prompt = _RESUMEN_PROMPT.format(transcript=transcript)

    try:
        await context.bot.send_chat_action(chat.id, ChatAction.TYPING)
    except Exception:  # noqa: BLE001
        pass

    try:
        resumen = await _ask_ai(prompt)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Error generando /resumen: %s", exc)
        block_reason = getattr(exc, "block_reason", None) or getattr(exc.__cause__, "block_reason", None)
        if block_reason:
            await message.reply_text(
                "😅 La IA bloqueó el resumen por su filtro de contenido "
                f"(motivo: {block_reason}) — probablemente algo en los mensajes recientes lo disparó. "
                "No es un error del bot; probá con menos mensajes (/resumen 50) o más tarde."
            )
        else:
            await message.reply_text("😅 No pude armar el resumen ahora mismo, probá de nuevo en un ratito.")
        return

    await message.reply_text(f"📋 Resumen de los últimos {len(stubs)} mensajes:\n\n{resumen}")
