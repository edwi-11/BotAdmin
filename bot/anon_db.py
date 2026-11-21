"""
anon_db.py
Almacenamiento de los mensajes anónimos bidireccionales (/anonimo).

Reutiliza la conexión SQLite ya abierta de Database (database/bot.db): solo
añade sus propias tablas `anon_*` (CREATE TABLE IF NOT EXISTS), sin tocar
database.py. Vive en la raíz por el mismo motivo que anuncios_db.py.
"""
from __future__ import annotations

import secrets
import sqlite3
import time
from typing import Optional

import aiosqlite

SCHEMA = """
-- Un enlace personal, único y permanente por usuario.
CREATE TABLE IF NOT EXISTS anon_links (
    user_id    INTEGER PRIMARY KEY,
    token      TEXT NOT NULL UNIQUE,
    created_at INTEGER NOT NULL
);

-- Una conversación por (enlace, remitente): el UNIQUE garantiza un solo
-- mensaje inicial por persona y enlace, incluso con envíos simultáneos.
CREATE TABLE IF NOT EXISTS anon_conversations (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    token      TEXT NOT NULL,
    owner_id   INTEGER NOT NULL,
    sender_id  INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    UNIQUE (token, sender_id)
);
CREATE INDEX IF NOT EXISTS idx_anon_conv_owner ON anon_conversations (owner_id);

-- Todos los mensajes se guardan ANTES de entregarse; `delivered` = 0 hasta
-- que Telegram confirma el envío (así no se pierden si el otro bloqueó el bot).
CREATE TABLE IF NOT EXISTS anon_messages (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    conv_id      INTEGER NOT NULL,
    from_role    TEXT NOT NULL,
    recipient_id INTEGER NOT NULL,
    text         TEXT NOT NULL,
    created_at   INTEGER NOT NULL,
    delivered    INTEGER NOT NULL DEFAULT 0,
    delivered_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_anon_msg_pending ON anon_messages (recipient_id, delivered);
"""


class AnonStore:
    def __init__(self, conn: aiosqlite.Connection) -> None:
        self._conn = conn

    async def ensure_schema(self) -> None:
        await self._conn.executescript(SCHEMA)
        await self._conn.commit()

    # ---- enlaces ---------------------------------------------------- #
    async def get_or_create_link(self, user_id: int) -> str:
        cursor = await self._conn.execute("SELECT token FROM anon_links WHERE user_id = ?", (user_id,))
        row = await cursor.fetchone()
        if row:
            return row["token"]
        for _ in range(5):
            token = secrets.token_urlsafe(16)  # 128 bits, impredecible
            await self._conn.execute(
                "INSERT OR IGNORE INTO anon_links (user_id, token, created_at) VALUES (?, ?, ?)",
                (user_id, token, int(time.time())),
            )
            await self._conn.commit()
            cursor = await self._conn.execute("SELECT token FROM anon_links WHERE user_id = ?", (user_id,))
            row = await cursor.fetchone()
            if row:  # puede ser el de otra petición simultánea: da igual, es el único
                return row["token"]
        raise RuntimeError("No se pudo generar el enlace anónimo")

    async def get_link_by_token(self, token: str) -> Optional[aiosqlite.Row]:
        cursor = await self._conn.execute("SELECT * FROM anon_links WHERE token = ?", (token,))
        return await cursor.fetchone()

    # ---- conversaciones --------------------------------------------- #
    async def get_conversation_for(self, token: str, sender_id: int) -> Optional[aiosqlite.Row]:
        cursor = await self._conn.execute(
            "SELECT * FROM anon_conversations WHERE token = ? AND sender_id = ?", (token, sender_id)
        )
        return await cursor.fetchone()

    async def get_conversation(self, conv_id: int) -> Optional[aiosqlite.Row]:
        cursor = await self._conn.execute("SELECT * FROM anon_conversations WHERE id = ?", (conv_id,))
        return await cursor.fetchone()

    async def create_conversation(self, token: str, owner_id: int, sender_id: int) -> Optional[int]:
        """None si esta persona ya había usado este enlace."""
        try:
            cursor = await self._conn.execute(
                "INSERT INTO anon_conversations (token, owner_id, sender_id, created_at) VALUES (?, ?, ?, ?)",
                (token, owner_id, sender_id, int(time.time())),
            )
            await self._conn.commit()
            return cursor.lastrowid
        except sqlite3.IntegrityError:
            await self._conn.rollback()
            return None

    # ---- mensajes --------------------------------------------------- #
    async def add_message(self, conv_id: int, from_role: str, recipient_id: int, text: str) -> int:
        cursor = await self._conn.execute(
            "INSERT INTO anon_messages (conv_id, from_role, recipient_id, text, created_at) VALUES (?, ?, ?, ?, ?)",
            (conv_id, from_role, recipient_id, text, int(time.time())),
        )
        await self._conn.commit()
        return cursor.lastrowid

    async def get_message(self, message_id: int) -> Optional[aiosqlite.Row]:
        cursor = await self._conn.execute("SELECT * FROM anon_messages WHERE id = ?", (message_id,))
        return await cursor.fetchone()

    async def mark_delivered(self, message_id: int) -> None:
        await self._conn.execute(
            "UPDATE anon_messages SET delivered = 1, delivered_at = ? WHERE id = ?",
            (int(time.time()), message_id),
        )
        await self._conn.commit()

    async def pending_for(self, recipient_id: int, limit: int = 50) -> list[aiosqlite.Row]:
        cursor = await self._conn.execute(
            "SELECT * FROM anon_messages WHERE recipient_id = ? AND delivered = 0 ORDER BY id LIMIT ?",
            (recipient_id, limit),
        )
        return await cursor.fetchall()
