"""
services/music_config.py
Configuración auxiliar del reproductor de voz integrado en el bot de música existente.
Reutiliza MUSIC_BOT_TOKEN; API_ID/API_HASH/USER_SESSION autentican la cuenta de usuario
que transmite en los chats de voz.

Variables nuevas en .env:
    MUSIC_BOT_TOKEN (compartido), AUDIUS_API_KEY, AUDIUS_BEARER_TOKEN, JAMENDO_CLIENT_ID
(LOG_LEVEL, si existe, se reutiliza solo para leer el nivel de logging.)
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


@dataclass(frozen=True)
class MusicSettings:
    bot_token: str
    audius_api_key: str
    audius_bearer_token: str
    jamendo_client_id: str
    log_level: str
    logs_dir: Path
    api_id: int = 0
    api_hash: str = ""
    user_session: str = ""

    @property
    def voice_enabled(self) -> bool:
        return bool(self.api_id and self.api_hash and self.user_session)

    @property
    def audius_enabled(self) -> bool:
        return bool(self.audius_api_key or self.audius_bearer_token)

    @property
    def jamendo_enabled(self) -> bool:
        return bool(self.jamendo_client_id)

    def validate(self) -> None:
        if not self.bot_token or ":" not in self.bot_token:
            raise RuntimeError("Falta MUSIC_BOT_TOKEN en .env.")
        if not (self.audius_enabled or self.jamendo_enabled or self.voice_enabled):
            raise RuntimeError(
                "No hay ningún proveedor musical configurado. Define AUDIUS_API_KEY / AUDIUS_BEARER_TOKEN "
                "y/o JAMENDO_CLIENT_ID en .env."
            )


def load_music_settings(bot_token_override: str | None = None) -> MusicSettings:
    """Carga ajustes de música; permite integrar la función VC al bot existente."""
    return MusicSettings(
        bot_token=(bot_token_override or os.getenv("MUSIC_BOT_TOKEN", "").strip()),
        audius_api_key=os.getenv("AUDIUS_API_KEY", "").strip(),
        audius_bearer_token=os.getenv("AUDIUS_BEARER_TOKEN", "").strip(),
        jamendo_client_id=os.getenv("JAMENDO_CLIENT_ID", "").strip(),
        log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO",
        logs_dir=BASE_DIR / "logs",
        api_id=int(os.getenv("API_ID", "0").strip() or 0) if os.getenv("API_ID", "0").strip().isdigit() else 0,
        api_hash=os.getenv("API_HASH", "").strip(),
        user_session=os.getenv("USER_SESSION", "").strip(),
    )
