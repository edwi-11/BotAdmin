"""
config.py
Carga y valida la configuración del bot a partir de variables de entorno (.env).
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent


def _parse_owner_ids(raw: str) -> frozenset[int]:
    ids: set[int] = set()
    for chunk in raw.split(","):
        chunk = chunk.strip()
        if chunk:
            try:
                ids.add(int(chunk))
            except ValueError:
                logging.getLogger(__name__).warning(
                    "OWNER_IDS contiene un valor no numérico ignorado: %s", chunk
                )
    return frozenset(ids)


@dataclass(frozen=True)
class Settings:
    bot_token: str
    owner_ids: frozenset[int]
    database_path: str
    log_level: str
    del_notice_seconds: int
    logs_dir: Path = field(default_factory=lambda: BASE_DIR / "logs")
    broadcast_bot_token: str = ""  # Token del bot anunciador (opcional, ver broadcast_bot.py)
    # --- CEO Cleaner (limpieza automática, ver cleaner_bot.py y LEEME_CEO_CLEANER.txt) ---
    cleaner_bot_token: str = ""    # Token propio de CEO Cleaner (solo lo necesita su proceso)
    cleaner_bot_id_raw: str = ""   # Opcional: ID numérico del bot (si no, se deduce del token)
    cleaner_secret: str = ""       # Secreto compartido CEO <-> CEO Cleaner (firma HMAC de los trabajos)
    cleaner_timezone: str = "America/Managua"
    gemini_api_key: str = ""       # API key de Google AI Studio (opcional, ver handlers/gemini_chat.py)
    gemini_model: str = "gemini-flash-latest"
    gemini_tts_model: str = "gemini-2.5-flash-preview-tts"
    gemini_tts_voice: str = "Kore"
    groq_api_key: str = ""         # Respaldo gratuito cuando Gemini se queda sin cuota (opcional, ver https://console.groq.com/keys)
    groq_model: str = "openai/gpt-oss-120b"

    # --- Cloudflare Workers AI (chat GLM-4.7-Flash + voz Deepgram Aura-2) ---
    cloudflare_api_token: str = ""      # CLOUDFLARE_API_TOKEN (permiso Workers AI). Solo en .env, nunca en el código
    cloudflare_account_id: str = ""     # CLOUDFLARE_ACCOUNT_ID
    cloudflare_chat_model: str = "@cf/zai-org/glm-4.7-flash"
    deepgram_model: str = "@cf/deepgram/aura-2-es"
    deepgram_voice: str = "celeste"     # voz en español de aura-2-es (ver services/ai_providers.py)
    deepgram_encoding: str = "mp3"

    # --- Orden de prioridad y límites del sistema multi-IA (services/ai_providers.py) ---
    ai_chat_order: str = "groq,cloudflare,gemini"
    ai_tts_order: str = "gemini,deepgram"
    ai_max_output_tokens: int = 1000    # tope de tokens de SALIDA por respuesta de chat
    ai_max_history_chars: int = 5000    # presupuesto de caracteres de historial enviado a la IA
    ai_max_prompt_chars: int = 30000    # tope del mensaje nuevo (incluye transcripciones de /resumen)
    ai_history_turns: int = 6           # pares pregunta/respuesta que se recuerdan por persona y chat
    ai_chat_timeout: float = 15.0       # segundos por proveedor (chat)
    ai_tts_timeout: float = 45.0        # segundos por proveedor (voz)
    ai_total_timeout: float = 45.0      # segundos máximos para TODA la cadena de chat

    # --- Mini App de configuración (ver miniapp/ y handlers/miniapp.py) ---
    miniapp_url: str = ""          # URL pública HTTPS donde se sirve la Mini App (ej. https://ceo.midominio.com)
    miniapp_host: str = "0.0.0.0"  # Interfaz donde escucha el servidor interno
    miniapp_port: int = 8080       # Puerto del servidor interno (0 = desactivar la Mini App)
    miniapp_direct_link: str = ""  # Opcional: enlace directo t.me/<bot>/<app> (para abrirla desde grupos)

    # Stickers que se envían automáticamente al ejecutar ciertos comandos.
    # Se configuran con el file_id de Telegram (ver /stickerid). Si están
    # vacíos, simplemente no se envía ningún sticker para ese evento.
    sticker_ban: str = ""
    sticker_mute: str = ""
    sticker_brb: str = ""       # Al activarse el estado BRB/AFK
    sticker_brb_back: str = ""  # Al volver de BRB/AFK
    sticker_del: str = ""
    sticker_completado: str = ""  # Genérico: se manda al terminar OK una acción sin sticker propio

    @property
    def cleaner_bot_id(self) -> int | None:
        """ID del bot CEO Cleaner (para que CEO verifique que está en el grupo)."""
        raw = self.cleaner_bot_id_raw or self.cleaner_bot_token.split(":", 1)[0]
        return int(raw) if raw.strip().isdigit() else None

    def validate(self) -> None:
        if not self.bot_token or ":" not in self.bot_token:
            raise RuntimeError(
                "BOT_TOKEN no está configurado correctamente en el archivo .env"
            )
        if not self.owner_ids:
            raise RuntimeError(
                "OWNER_IDS no está configurado. Define al menos un propietario en .env"
            )


def _env_num(name: str, default, cast):
    try:
        return cast(os.getenv(name, "").strip() or default)
    except ValueError:
        logging.getLogger(__name__).warning("%s no es un número válido; uso %s", name, default)
        return cast(default)


def load_settings() -> Settings:
    raw_owner_ids = os.getenv("OWNER_IDS", "")
    database_path = os.getenv("DATABASE_PATH", "database/bot.db")

    # Aseguramos que el directorio de la base de datos exista
    db_full_path = BASE_DIR / database_path
    db_full_path.parent.mkdir(parents=True, exist_ok=True)

    settings = Settings(
        bot_token=os.getenv("BOT_TOKEN", "").strip(),
        owner_ids=_parse_owner_ids(raw_owner_ids),
        database_path=str(db_full_path),
        log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
        del_notice_seconds=int(os.getenv("DEL_NOTICE_SECONDS", "10")),
        broadcast_bot_token=os.getenv("BROADCAST_BOT_TOKEN", "").strip(),
        cleaner_bot_token=os.getenv("CLEANER_BOT_TOKEN", "").strip(),
        cleaner_bot_id_raw=os.getenv("CLEANER_BOT_ID", "").strip(),
        cleaner_secret=os.getenv("CLEANER_SHARED_SECRET", "").strip(),
        cleaner_timezone=os.getenv("CLEANER_TIMEZONE", "America/Managua").strip() or "America/Managua",
        gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
        gemini_model=os.getenv("GEMINI_MODEL", "gemini-flash-latest").strip(),
        gemini_tts_model=os.getenv("GEMINI_TTS_MODEL", "gemini-2.5-flash-preview-tts").strip(),
        gemini_tts_voice=os.getenv("GEMINI_TTS_VOICE", "Kore").strip(),
        groq_api_key=os.getenv("GROQ_API_KEY", "").strip(),
        groq_model=os.getenv("GROQ_MODEL", "openai/gpt-oss-120b").strip(),
        cloudflare_api_token=os.getenv("CLOUDFLARE_API_TOKEN", "").strip(),
        cloudflare_account_id=os.getenv("CLOUDFLARE_ACCOUNT_ID", "").strip(),
        cloudflare_chat_model=os.getenv("CLOUDFLARE_CHAT_MODEL", "@cf/zai-org/glm-4.7-flash").strip(),
        deepgram_model=os.getenv("DEEPGRAM_MODEL", "@cf/deepgram/aura-2-es").strip(),
        deepgram_voice=os.getenv("DEEPGRAM_VOICE", "celeste").strip().lower(),
        deepgram_encoding=os.getenv("DEEPGRAM_ENCODING", "mp3").strip().lower(),
        ai_chat_order=os.getenv("AI_CHAT_ORDER", "groq,cloudflare,gemini").strip(),
        ai_tts_order=os.getenv("AI_TTS_ORDER", "gemini,deepgram").strip(),
        ai_max_output_tokens=_env_num("AI_MAX_OUTPUT_TOKENS", 1000, int),
        ai_max_history_chars=_env_num("AI_MAX_HISTORY_CHARS", 5000, int),
        ai_max_prompt_chars=_env_num("AI_MAX_PROMPT_CHARS", 30000, int),
        ai_history_turns=_env_num("AI_HISTORY_TURNS", 6, int),
        ai_chat_timeout=_env_num("AI_CHAT_TIMEOUT", 15, float),
        ai_tts_timeout=_env_num("AI_TTS_TIMEOUT", 45, float),
        ai_total_timeout=_env_num("AI_TOTAL_TIMEOUT", 45, float),
        miniapp_url=os.getenv("MINIAPP_URL", "").strip().rstrip("/"),
        miniapp_host=os.getenv("MINIAPP_HOST", "0.0.0.0").strip() or "0.0.0.0",
        miniapp_port=int(os.getenv("MINIAPP_PORT", "8080") or 8080),
        miniapp_direct_link=os.getenv("MINIAPP_DIRECT_LINK", "").strip(),
        sticker_ban=os.getenv("STICKER_BAN", "").strip(),
        sticker_mute=os.getenv("STICKER_MUTE", "").strip(),
        sticker_brb=os.getenv("STICKER_BRB", "").strip(),
        sticker_brb_back=os.getenv("STICKER_BRB_BACK", "").strip(),
        sticker_del=os.getenv("STICKER_DEL", "").strip(),
        sticker_completado=os.getenv("STICKER_COMPLETADO", "").strip(),
    )
    settings.validate()
    return settings


settings = load_settings()
