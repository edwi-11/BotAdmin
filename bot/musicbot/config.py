"""Configuración mediante variables de entorno (y opcionalmente un archivo .env)."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from . import __version__


class ConfigError(RuntimeError):
    """Configuración ausente o inválida."""


def load_dotenv(path: str | os.PathLike) -> None:
    """Carga un .env sencillo (KEY=VALUE). Las variables ya definidas en el entorno no se pisan."""
    p = Path(path)
    if not p.is_file():
        return
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key, value)


def _get(env: dict, key: str, default: str = "") -> str:
    return (env.get(key) or default).strip()


def _bool(value: str, default: bool = False) -> bool:
    if value == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "si", "sí", "on"}


def _int(env: dict, key: str, default: int, lo: int | None = None, hi: int | None = None) -> int:
    raw = _get(env, key, str(default))
    try:
        val = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{key} debe ser un entero (valor recibido: {raw!r})") from exc
    if lo is not None and val < lo:
        raise ConfigError(f"{key} debe ser >= {lo}")
    if hi is not None and val > hi:
        raise ConfigError(f"{key} debe ser <= {hi}")
    return val


def _id_set(raw: str) -> frozenset[int]:
    out: set[int] = set()
    for part in raw.replace(";", ",").split(","):
        part = part.strip()
        if part:
            try:
                out.add(int(part))
            except ValueError as exc:
                raise ConfigError(f"ID de usuario inválido en AUDIO_ALLOWED_USER_IDS: {part!r}") from exc
    return frozenset(out)


@dataclass(frozen=True)
class Config:
    telegram_token: str
    lastfm_api_key: str
    lastfm_api_secret: str
    database_path: str
    user_agent: str
    giphy_api_key: str
    command_cooldown: float
    lyrics_missing_ttl_hours: int
    track_cache_ttl_days: int
    # --- YouTube / audio ---
    yt_search_results: int
    audio_download_enabled: bool
    audio_allowed_user_ids: frozenset[int]
    audio_require_cc_license: bool
    audio_max_mb: int
    audio_max_seconds: int
    audio_bitrate_kbps: int
    audio_concurrency: int
    storage_chat_id: int | None
    tmp_dir: str
    ffmpeg_path: str
    log_level: str


def load_config(env_file: str | None = ".env", env: dict | None = None) -> Config:
    if env is None:
        if env_file:
            load_dotenv(env_file)
        env = dict(os.environ)

    # En el .env compartido de bot_18 se usa MUSIC_BOT_TOKEN (BOT_TOKEN es del bot de moderación).
    token = _get(env, "MUSIC_BOT_TOKEN") or _get(env, "TELEGRAM_BOT_TOKEN")
    key = _get(env, "LASTFM_API_KEY")
    secret = _get(env, "LASTFM_API_SECRET")
    missing = [
        name
        for name, val in (
            ("MUSIC_BOT_TOKEN", token),
        )
        if not val
    ]
    if missing:
        raise ConfigError("Faltan variables de entorno obligatorias: " + ", ".join(missing))

    # Last.fm es opcional: sin claves el bot arranca y los comandos que lo usan avisan al usuario.
    if bool(key) != bool(secret):
        raise ConfigError("LASTFM_API_KEY y LASTFM_API_SECRET deben definirse juntas (o ninguna).")

    storage_raw = _get(env, "STORAGE_CHAT_ID")
    try:
        storage = int(storage_raw) if storage_raw else None
    except ValueError as exc:
        raise ConfigError("STORAGE_CHAT_ID debe ser un entero (ID numérico del chat)") from exc

    return Config(
        telegram_token=token,
        lastfm_api_key=key,
        lastfm_api_secret=secret,
        # Ojo: NO se lee DATABASE_PATH (es la base del bot de moderación y las tablas chocarían).
        database_path=_get(env, "MUSIC_DATABASE_PATH", "database/musicbot.sqlite3"),
        user_agent=_get(env, "USER_AGENT", f"MusicBotTelegram/{__version__} (self-hosted)"),
        giphy_api_key=_get(env, "GIPHY_API_KEY"),
        command_cooldown=float(_get(env, "COMMAND_COOLDOWN_SECONDS", "3") or 3),
        lyrics_missing_ttl_hours=_int(env, "LYRICS_MISSING_TTL_HOURS", 24, 1),
        track_cache_ttl_days=_int(env, "TRACK_CACHE_TTL_DAYS", 30, 1),
        yt_search_results=_int(env, "YT_SEARCH_RESULTS", 10, 1, 50),
        audio_download_enabled=_bool(_get(env, "AUDIO_DOWNLOAD_ENABLED"), False),
        audio_allowed_user_ids=_id_set(_get(env, "AUDIO_ALLOWED_USER_IDS")),
        audio_require_cc_license=_bool(_get(env, "AUDIO_REQUIRE_CC_LICENSE"), False),
        audio_max_mb=_int(env, "AUDIO_MAX_MB", 45, 1, 50),
        audio_max_seconds=_int(env, "AUDIO_MAX_SECONDS", 900, 30),
        audio_bitrate_kbps=_int(env, "AUDIO_BITRATE_KBPS", 128, 32, 320),
        audio_concurrency=_int(env, "AUDIO_CONCURRENCY", 2, 1, 16),
        storage_chat_id=storage,
        tmp_dir=_get(env, "TMP_DIR", "/tmp/musicbot"),
        ffmpeg_path=_get(env, "FFMPEG_PATH", "ffmpeg"),
        log_level=_get(env, "LOG_LEVEL", "INFO").upper(),
    )
