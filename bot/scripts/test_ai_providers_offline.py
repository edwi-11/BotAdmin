"""
Pruebas OFFLINE del sistema multi-IA (services/ai_providers.py + handlers/gemini_chat.py).

NO hacen ninguna llamada real a Groq, Cloudflare, Gemini ni Deepgram: httpx se reemplaza por
un simulador y las claves son falsas. No consumen cuota ni generan audio.

Uso (desde la carpeta del bot):   python scripts/test_ai_providers_offline.py
"""
import asyncio
import base64
import os
import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# ---- entorno falso (load_dotenv no pisa variables ya definidas) -------------
os.environ.update({
    "BOT_TOKEN": "123:fake", "OWNER_IDS": "1", "DATABASE_PATH": "database/test_offline.db",
    "GROQ_API_KEY": "gsk_FAKEFAKEFAKEFAKEFAKEFAKEFAKE", "GEMINI_API_KEY": "AIzaFAKEFAKEFAKEFAKEFAKEFAKEFAKE12",
    "CLOUDFLARE_API_TOKEN": "cf_FAKE_TOKEN_1234567890", "CLOUDFLARE_ACCOUNT_ID": "acc123",
    "AI_CHAT_ORDER": "groq,cloudflare,gemini", "AI_TTS_ORDER": "gemini,deepgram",
})

# ---- httpx simulado ---------------------------------------------------------
class TimeoutException(Exception): ...
class HTTPError(Exception): ...
class ConnectError(HTTPError): ...

class Resp:
    def __init__(self, status=200, json_data=None, content=b"", headers=None, text=None):
        self.status_code = status; self._j = json_data; self.content = content
        self.headers = headers or {}
        import json as _json
        self.text = text if text is not None else (_json.dumps(json_data) if json_data is not None else content.decode("latin1"))
    def json(self):
        if self._j is None: raise ValueError("no json")
        return self._j

CALLS: list[dict] = []
SCRIPT: dict[str, list] = {}   # host-fragment -> cola de respuestas/excepciones

class AsyncClient:
    def __init__(self, timeout=None): self.timeout = timeout
    async def __aenter__(self): return self
    async def __aexit__(self, *a): return False
    async def post(self, url, headers=None, json=None, params=None):
        CALLS.append({"url": url, "headers": headers or {}, "json": json, "params": params})
        for frag, queue in SCRIPT.items():
            if frag in url:
                item = queue.pop(0) if len(queue) > 1 else queue[0]
                if isinstance(item, Exception): raise item
                return item
        raise AssertionError("URL no prevista en la prueba: " + url)

stub = types.ModuleType("httpx")
stub.AsyncClient = AsyncClient; stub.TimeoutException = TimeoutException
stub.HTTPError = HTTPError; stub.Response = Resp
sys.modules["httpx"] = stub

from config import settings            # noqa: E402
from services import ai_providers as ai  # noqa: E402

OK = FAIL = 0
def check(name, cond, extra=""):
    global OK, FAIL
    if cond: OK += 1; print("  ✔", name)
    else: FAIL += 1; print("  ✘", name, extra)

def reset(**scripts):
    CALLS.clear(); SCRIPT.clear(); SCRIPT.update(scripts); ai._cooldowns.clear(); ai._stats.clear(); ai._inflight.clear()

def hosts(): return [("groq" if "groq" in c["url"] else "cf-chat" if "glm" in c["url"] else
                      "deepgram" if "aura" in c["url"] else "gemini-tts" if "tts" in c["url"] else "gemini") for c in CALLS]

GROQ_OK = Resp(200, {"choices": [{"message": {"content": "hola desde groq"}}], "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}})
CF_OK = Resp(200, {"success": True, "result": {"response": "hola desde cloudflare"}})
CF_OK_OPENAI = Resp(200, {"success": True, "result": {"choices": [{"message": {"content": "<think>x</think>hola cf openai"}}], "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}}})
GEM_OK = Resp(200, {"candidates": [{"content": {"parts": [{"text": "hola desde gemini"}]}}], "usageMetadata": {"promptTokenCount": 9, "candidatesTokenCount": 4, "totalTokenCount": 13}})
SYS = "PERSONALIDAD-CEO"
HIST = [{"role": "user", "text": "hola"}, {"role": "model", "text": "qué tal"}]

async def main():
    print("Orden y disponibilidad")
    check("orden chat por defecto", ai._orders["chat"] == ["groq", "cloudflare", "gemini"])
    check("orden tts por defecto", ai._orders["tts"] == ["gemini", "deepgram"])
    check("set_order ignora desconocidos", ai.set_order("chat", ["gemini", "xxx", "groq"]) == ["gemini", "groq"])
    ai.set_order("chat", ["groq", "cloudflare", "gemini"])
    check("chat_available/tts_available", ai.chat_available() and ai.tts_available())

    print("Chat: Groq responde -> nadie más es consultado")
    reset(**{"groq": [GROQ_OK]})
    r = await ai.chat("pregunta", HIST, system=SYS)
    check("proveedor=groq", r.provider == "groq" and r.text == "hola desde groq")
    check("solo 1 llamada", hosts() == ["groq"], hosts())
    check("usage reportado", r.usage.get("total") == 15)

    print("Chat: Groq 429 por minuto -> Cloudflare; luego Groq queda en cooldown")
    reset(**{"groq": [Resp(429, {"error": {"message": "Rate limit reached for requests per minute"}}, headers={"retry-after": "12"})], "glm": [CF_OK]})
    r = await ai.chat("p1", HIST, system=SYS)
    check("respondió cloudflare", r.provider == "cloudflare" and r.text == "hola desde cloudflare")
    check("cooldown groq ~12 s", 5 < ai._cooldown_left("chat", "groq")[0] <= 12, ai._cooldown_left("chat", "groq"))
    n = len(CALLS)
    r = await ai.chat("p2", HIST, system=SYS)
    check("segunda consulta no toca Groq", hosts()[n:] == ["cf-chat"], hosts())

    print("Chat: cuota diaria agotada -> cooldown largo")
    reset(**{"groq": [Resp(429, {"error": {"message": "Rate limit reached ... on tokens per day (TPD): Limit 100000"}})], "glm": [CF_OK]})
    await ai.chat("p", HIST, system=SYS)
    left, kind = ai._cooldown_left("chat", "groq")
    check("Groq marcado QUOTA", kind == ai.ErrorKind.QUOTA and left >= 60, (left, kind))

    print("Chat: 401 -> AUTH, 6 h, sin reintentos; 5xx/timeout/red -> siguiente")
    reset(**{"groq": [Resp(401, {"error": {"message": "invalid api key gsk_FAKEFAKEFAKEFAKEFAKEFAKEFAKE"}})], "glm": [Resp(503, {"errors": []})], "generativelanguage": [GEM_OK]})
    r = await ai.chat("p", HIST, system=SYS)
    check("terminó en gemini", r.provider == "gemini" and hosts() == ["groq", "cf-chat", "gemini"], hosts())
    check("groq AUTH 6h", ai._cooldown_left("chat", "groq")[1] == ai.ErrorKind.AUTH and ai._cooldown_left("chat", "groq")[0] > 5 * 3600)
    check("cf SERVER 20s", ai._cooldown_left("chat", "cloudflare")[1] == ai.ErrorKind.SERVER)
    reset(**{"groq": [TimeoutException("t")], "glm": [ConnectError("https://x?key=AIzaFAKEFAKEFAKEFAKEFAKEFAKEFAKE12")], "generativelanguage": [GEM_OK]})
    r = await ai.chat("p", HIST, system=SYS)
    check("timeout y red -> gemini", r.provider == "gemini")
    check("tipos de error", ai._cooldown_left("chat", "groq")[1] == ai.ErrorKind.TIMEOUT and ai._cooldown_left("chat", "cloudflare")[1] == ai.ErrorKind.CONNECTION)

    print("Chat: respuesta inválida / bloqueada")
    reset(**{"groq": [Resp(200, {"choices": []})], "glm": [Resp(200, {"success": True, "result": {}})],
             "generativelanguage": [Resp(200, {"promptFeedback": {"blockReason": "SAFETY"}})]})
    try:
        await ai.chat("p", HIST, system=SYS); check("debía fallar", False)
    except ai.AllProvidersFailed as e:
        check("AllProvidersFailed con 3 errores", len(e.errors) == 3)
        check("block_reason propagado (para /resumen)", e.block_reason == "SAFETY")
    check("INVALID/BLOCKED no ponen cooldown", not ai._cooldowns)

    print("Chat: formato OpenAI de Cloudflare + <think> filtrado")
    reset(**{"groq": [Resp(500, {})], "glm": [CF_OK_OPENAI]})
    r = await ai.chat("p", HIST, system=SYS)
    check("texto limpio", r.text == "hola cf openai" and r.usage.get("total") == 10, r.text)

    print("Estructura de solicitudes y misma personalidad en todos")
    reset(**{"groq": [Resp(500, {})], "glm": [Resp(500, {})], "generativelanguage": [GEM_OK]})
    await ai.chat("pregunta nueva", HIST, system=SYS)
    g, c, m = CALLS
    check("Groq: Bearer + system + historial", g["headers"]["Authorization"].startswith("Bearer ") and g["json"]["messages"][0] == {"role": "system", "content": SYS}
          and g["json"]["messages"][-1]["content"] == "pregunta nueva" and g["json"]["messages"][2]["role"] == "assistant")
    check("CF: URL exacta del endpoint", c["url"] == "https://api.cloudflare.com/client/v4/accounts/acc123/ai/run/@cf/zai-org/glm-4.7-flash", c["url"])
    check("CF: Bearer + mismos mensajes que Groq", c["headers"]["Authorization"] == "Bearer cf_FAKE_TOKEN_1234567890" and c["json"]["messages"] == g["json"]["messages"])
    check("Gemini: misma personalidad", m["json"]["system_instruction"]["parts"][0]["text"] == SYS)
    check("Gemini: clave en header, NO en la URL", m["headers"]["x-goog-api-key"] and "key=" not in m["url"] and not m["params"])
    check("límite de salida aplicado", g["json"]["max_tokens"] == settings.ai_max_output_tokens == c["json"]["max_tokens"])

    print("Dedupe de solicitudes idénticas simultáneas")
    reset(**{"groq": [GROQ_OK]})
    a, b = await asyncio.gather(ai.chat("misma", HIST, system=SYS), ai.chat("misma", HIST, system=SYS))
    check("una sola llamada HTTP", len(CALLS) == 1 and a.text == b.text, len(CALLS))

    print("Protección de credenciales")
    for secret in ("gsk_FAKEFAKEFAKEFAKEFAKEFAKEFAKE", "AIzaFAKEFAKEFAKEFAKEFAKEFAKEFAKE12", "cf_FAKE_TOKEN_1234567890"):
        check("redact oculta " + secret[:6] + "…", secret not in ai.redact(f"error url?key={secret} Bearer {secret}"))

    print("Recorte de historial")
    big = [{"role": "user", "text": "x" * 3000}, {"role": "model", "text": "y" * 3000}, {"role": "user", "text": "z" * 100}, {"role": "model", "text": "w" * 100}]
    t = ai.trim_history(big)
    check("conserva lo más reciente y empieza en 'user'", t and t[0]["role"] == "user" and t[-1]["text"] == "w" * 100, t)

    print("Voz: Gemini OK -> Deepgram NO se llama")
    pcm = base64.b64encode(b"\x00\x01" * 2000).decode()
    GTTS_OK = Resp(200, {"candidates": [{"content": {"parts": [{"inlineData": {"data": pcm, "mimeType": "audio/L16;codec=pcm;rate=24000"}}]}}]})
    reset(**{"gemini-2.5-flash-preview-tts": [GTTS_OK]})
    a = await ai.synthesize("hola")
    check("gemini pcm16 24k", a.provider == "gemini" and a.kind == "pcm16" and a.sample_rate == 24000 and hosts() == ["gemini-tts"], hosts())

    print("Voz: Gemini 429 -> Deepgram (binario); Gemini 500/timeout también")
    mp3 = b"ID3" + b"\x00" * 3000
    for gem_fail in (Resp(429, {"error": {"message": "quota PerDay"}}), Resp(500, {}), TimeoutException("t")):
        reset(**{"gemini-2.5-flash-preview-tts": [gem_fail], "aura-2-es": [Resp(200, content=mp3, headers={"content-type": "audio/mpeg"})]})
        a = await ai.synthesize("hola mundo")
        check(f"fallback a deepgram ({type(gem_fail).__name__})", a.provider == "deepgram" and a.kind == "encoded" and a.data == mp3 and hosts() == ["gemini-tts", "deepgram"], hosts())
    d = CALLS[-1]
    check("Deepgram: URL exacta", d["url"] == "https://api.cloudflare.com/client/v4/accounts/acc123/ai/run/@cf/deepgram/aura-2-es", d["url"])
    check("Deepgram: mismo token CF, texto y voz es", d["headers"]["Authorization"] == "Bearer cf_FAKE_TOKEN_1234567890" and d["json"]["text"] == "hola mundo" and d["json"]["speaker"] in ai.DEEPGRAM_ES_VOICES)
    check("Gemini en cooldown no se reintenta", hosts()[-1] == "deepgram" and ai._cooldown_left("tts", "gemini")[0] > 0)
    n = len(CALLS); await ai.synthesize("otro"); check("siguiente audio va directo a Deepgram", hosts()[n:] == ["deepgram"], hosts()[n:])

    print("Voz: Deepgram devuelve JSON base64; voz inválida cae al default; texto largo se recorta")
    reset(**{"gemini-2.5-flash-preview-tts": [Resp(500, {})], "aura-2-es": [Resp(200, {"result": {"audio": base64.b64encode(mp3).decode()}}, headers={"content-type": "application/json"})]})
    object.__setattr__(settings, "deepgram_voice", "voz_inexistente")
    a = await ai.synthesize("A. " * 1500)
    check("JSON base64 decodificado", a.data == mp3)
    check("voz inválida -> celeste", CALLS[-1]["json"]["speaker"] == "celeste")
    check("texto <= 1900", len(CALLS[-1]["json"]["text"]) <= 1900)

    print("Voz: lista de voces que varía")
    object.__setattr__(settings, "deepgram_voice", "nestor, sirio ,voz_mala,javier")
    object.__setattr__(settings, "gemini_tts_voice", "Charon,Orus,Fenrir")
    check("deepgram: solo válidas y varía", {ai.deepgram_voice() for _ in range(80)} == {"nestor", "sirio", "javier"})
    check("gemini: varía entre las 3", {ai.gemini_voice() for _ in range(80)} == {"Charon", "Orus", "Fenrir"})
    object.__setattr__(settings, "gemini_tts_voice", "Kore")
    check("gemini: una sola voz sigue funcionando", ai.gemini_voice() == "Kore")
    reset(**{"gemini-2.5-flash-preview-tts": [GTTS_OK]})
    object.__setattr__(settings, "gemini_tts_voice", "Charon,Orus")
    await ai.synthesize("hola")
    check("voz enviada a Gemini es de la lista", CALLS[-1]["json"]["generationConfig"]["speechConfig"]["voiceConfig"]["prebuiltVoiceConfig"]["voiceName"] in ("Charon", "Orus"))
    object.__setattr__(settings, "gemini_tts_voice", "Kore")
    object.__setattr__(settings, "deepgram_voice", "voz_inexistente")

    print("Voz: ambos fallan -> error controlado, 1 intento por proveedor")
    reset(**{"gemini-2.5-flash-preview-tts": [Resp(500, {})], "aura-2-es": [Resp(500, {})]})
    try:
        await ai.synthesize("hola"); check("debía fallar", False)
    except ai.AllProvidersFailed:
        check("AllProvidersFailed y exactamente 2 llamadas", len(CALLS) == 2, hosts())

    print("Audio vacío / no binario de Deepgram = respuesta inválida")
    reset(**{"gemini-2.5-flash-preview-tts": [Resp(500, {})], "aura-2-es": [Resp(200, content=b'{"x":1}', headers={"content-type": "audio/mpeg"})]})
    try:
        await ai.synthesize("hola"); check("debía fallar", False)
    except ai.AllProvidersFailed as e:
        check("detectado", e.errors[-1].kind == ai.ErrorKind.INVALID)

    print("Todos en cooldown transitorio -> se intenta una vez el que se libera antes")
    reset(**{"groq": [GROQ_OK]})
    ai._cooldowns["chat:groq"] = (__import__("time").monotonic() + 10, ai.ErrorKind.RATE_LIMIT)
    ai._cooldowns["chat:cloudflare"] = (__import__("time").monotonic() + 30, ai.ErrorKind.SERVER)
    ai._cooldowns["chat:gemini"] = (__import__("time").monotonic() + 30, ai.ErrorKind.SERVER)
    r = await ai.chat("p", HIST, system=SYS)
    check("intenta groq (el de menor espera)", r.provider == "groq")
    reset(); ai._cooldowns["chat:groq"] = (__import__("time").monotonic() + 9999, ai.ErrorKind.QUOTA)
    ai._cooldowns["chat:cloudflare"] = (__import__("time").monotonic() + 9999, ai.ErrorKind.AUTH)
    ai._cooldowns["chat:gemini"] = (__import__("time").monotonic() + 9999, ai.ErrorKind.QUOTA)
    try:
        await ai.chat("p", HIST, system=SYS); check("debía fallar", False)
    except ai.AllProvidersFailed:
        check("cuota/credenciales: cero llamadas HTTP", len(CALLS) == 0)

    # ---- handler de Telegram (con módulos de telegram simulados) ---------------
    print("handlers/gemini_chat.py (import con telegram simulado)")
    for name in ("telegram", "telegram.constants", "telegram.ext", "database", "utils", "utils.message_log"):
        sys.modules.setdefault(name, types.ModuleType(name))
    sys.modules["telegram"].Update = object
    sys.modules["telegram.constants"].ChatAction = types.SimpleNamespace(RECORD_VOICE="rv", TYPING="t")
    sys.modules["telegram.constants"].ChatType = types.SimpleNamespace(PRIVATE="private")
    sys.modules["telegram.ext"].ContextTypes = types.SimpleNamespace(DEFAULT_TYPE=object)
    sys.modules["database"].Database = object
    sys.modules["utils.message_log"].get_previous = lambda *a, **k: []
    from handlers import gemini_chat as gc
    check("importa", hasattr(gc, "_ask_ai") and hasattr(gc, "ceo_trigger") and hasattr(gc, "resumen_command"))
    for i in range(10): gc._push_history(1, 2, f"pregunta {i} " + "q" * 900, "respuesta " + "r" * 2000)
    h = gc._get_history(1, 2)
    check("historial acotado a ai_history_turns", len(h) == settings.ai_history_turns * 2)
    check("turnos recortados", all(len(t["text"]) <= 1200 for t in h))
    check("memo de temas previos", 0 < len(gc._conversation_memo[(1, 2)]) <= 300 and "pregunta 0" in gc._conversation_memo[(1, 2)])
    check("memo viaja en el system prompt", gc._SYSTEM_PROMPT in gc._system_prompt("abc") and "abc" in gc._system_prompt("abc"))
    reset(**{"groq": [GROQ_OK]})
    out = await gc._ask_ai("hola", h, "tema previo")
    check("_ask_ai devuelve texto de Groq con el prompt de CEO", out == "hola desde groq" and gc._SYSTEM_PROMPT in CALLS[0]["json"]["messages"][0]["content"])

    print(f"\nResultado: {OK} OK, {FAIL} fallos")
    sys.exit(1 if FAIL else 0)

asyncio.run(main())
