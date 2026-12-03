"""
utils/global_store.py
Almacenamiento del Panel Global (solo owner), independiente de group_settings:

  * global_settings          -> clave/valor (bienvenida global, etc.)
  * global_welcome_excluded  -> grupos que NO reciben la bienvenida global
  * global_auth              -> contraseña del owner (PBKDF2-SHA256 con sal, nunca en claro)

Las tablas se crean con CREATE TABLE IF NOT EXISTS (compatible con bases existentes,
no toca ningún registro anterior). Sesiones: token firmado con HMAC (30 min) que
además queda invalidado si cambia la contraseña.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import secrets
import time
from typing import Any, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS global_settings (
    key         TEXT PRIMARY KEY,
    value       TEXT,
    updated_at  INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS global_welcome_excluded (
    group_id    INTEGER PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS global_auth (
    user_id     INTEGER PRIMARY KEY,
    salt        TEXT NOT NULL,
    hash        TEXT NOT NULL,
    updated_at  INTEGER NOT NULL
);
"""

DEFAULT_GLOBAL_WELCOME = "👋 ¡Bienvenido {mention}! Gracias por unirte a {group}."

DEFAULTS: dict[str, str] = {
    "g_welcome_enabled": "0",
    "g_welcome_text": DEFAULT_GLOBAL_WELCOME,
    "g_welcome_send_to": "group",
    "g_welcome_clean": "1",
    "g_welcome_content_type": "text",
    "g_welcome_file_id": "",
    "g_welcome_buttons": "[]",
}
BOOL_KEYS = {"g_welcome_enabled", "g_welcome_clean"}
ENUM_KEYS = {"g_welcome_send_to": {"group", "private", "both"}}
TEXT_KEYS = {"g_welcome_text"}
# Claves que solo cambian los comandos del bot (media / botones), no la Mini App.
INTERNAL_KEYS = {"g_welcome_content_type", "g_welcome_file_id", "g_welcome_buttons"}

PBKDF2_ROUNDS = 200_000
SESSION_TTL = 30 * 60
MIN_PASSWORD = 8
_ensured: set[int] = set()


async def ensure(conn) -> None:
    if id(conn) in _ensured:
        return
    await conn.executescript(SCHEMA)
    await conn.commit()
    _ensured.add(id(conn))


# ----------------------------------------------------------------------- #
# Configuración global
# ----------------------------------------------------------------------- #
async def get_all(conn) -> dict[str, Any]:
    await ensure(conn)
    cur = await conn.execute("SELECT key, value FROM global_settings")
    raw = {r["key"]: r["value"] for r in await cur.fetchall()}
    out: dict[str, Any] = {}
    for k, default in DEFAULTS.items():
        v = raw.get(k)
        v = default if v is None else v
        out[k] = (v == "1") if k in BOOL_KEYS else v
    if not out["g_welcome_text"]:
        out["g_welcome_text"] = DEFAULT_GLOBAL_WELCOME
    return out


async def set_value(conn, key: str, value: Any) -> None:
    if key not in DEFAULTS:
        raise ValueError("Clave global no permitida")
    await ensure(conn)
    if key in BOOL_KEYS:
        value = "1" if value else "0"
    await conn.execute(
        "INSERT INTO global_settings (key, value, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
        (key, "" if value is None else str(value), int(time.time())),
    )
    await conn.commit()


async def get_excluded(conn) -> set[int]:
    await ensure(conn)
    cur = await conn.execute("SELECT group_id FROM global_welcome_excluded")
    return {r["group_id"] for r in await cur.fetchall()}


async def set_excluded(conn, group_id: int, excluded: bool) -> None:
    await ensure(conn)
    if excluded:
        await conn.execute("INSERT OR IGNORE INTO global_welcome_excluded (group_id) VALUES (?)", (group_id,))
    else:
        await conn.execute("DELETE FROM global_welcome_excluded WHERE group_id = ?", (group_id,))
    await conn.commit()


# ----------------------------------------------------------------------- #
# Contraseña del owner
# ----------------------------------------------------------------------- #
def _hash(password: str, salt: bytes) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, PBKDF2_ROUNDS).hex()


async def _stored(conn, uid: int):
    await ensure(conn)
    cur = await conn.execute("SELECT salt, hash FROM global_auth WHERE user_id = ?", (uid,))
    return await cur.fetchone()


async def has_password(conn, uid: int) -> bool:
    return await _stored(conn, uid) is not None


async def set_password(conn, uid: int, password: str) -> None:
    salt = secrets.token_bytes(16)
    digest = await asyncio.to_thread(_hash, password, salt)
    await ensure(conn)
    await conn.execute(
        "INSERT INTO global_auth (user_id, salt, hash, updated_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(user_id) DO UPDATE SET salt = excluded.salt, hash = excluded.hash, updated_at = excluded.updated_at",
        (uid, salt.hex(), digest, int(time.time())),
    )
    await conn.commit()


async def verify_password(conn, uid: int, password: str) -> bool:
    row = await _stored(conn, uid)
    if row is None:
        return False
    digest = await asyncio.to_thread(_hash, password, bytes.fromhex(row["salt"]))
    return hmac.compare_digest(digest, row["hash"])


# ----------------------------------------------------------------------- #
# Sesión firmada
# ----------------------------------------------------------------------- #
def _sig(secret: str, uid: int, exp: int, stamp: str) -> str:
    key = hashlib.sha256(("global-session|" + secret).encode()).digest()
    return hmac.new(key, f"{uid}.{exp}.{stamp}".encode(), hashlib.sha256).hexdigest()


async def make_token(conn, uid: int, secret: str) -> str:
    row = await _stored(conn, uid)
    exp = int(time.time()) + SESSION_TTL
    return f"{exp}.{_sig(secret, uid, exp, (row['hash'][:16] if row else ''))}"


async def check_token(conn, uid: int, secret: str, token: str) -> bool:
    try:
        exp_s, sig = token.split(".", 1)
        exp = int(exp_s)
    except (ValueError, AttributeError):
        return False
    if exp < time.time():
        return False
    row = await _stored(conn, uid)
    if row is None:
        return False
    return hmac.compare_digest(sig, _sig(secret, uid, exp, row["hash"][:16]))


class LoginLimiter:
    """5 intentos fallidos -> bloqueo de 15 minutos (en memoria, por owner)."""
    MAX_FAILS, LOCK = 5, 15 * 60

    def __init__(self) -> None:
        self._s: dict[int, tuple[int, float]] = {}

    def locked_for(self, uid: int) -> int:
        fails, until = self._s.get(uid, (0, 0.0))
        return max(0, int(until - time.time())) if fails >= self.MAX_FAILS else 0

    def fail(self, uid: int) -> None:
        fails, until = self._s.get(uid, (0, 0.0))
        if fails >= self.MAX_FAILS and until < time.time():
            fails = 0
        fails += 1
        self._s[uid] = (fails, time.time() + self.LOCK if fails >= self.MAX_FAILS else 0.0)

    def ok(self, uid: int) -> None:
        self._s.pop(uid, None)


def valid_new_password(pw: Optional[str]) -> bool:
    return isinstance(pw, str) and MIN_PASSWORD <= len(pw) <= 128
