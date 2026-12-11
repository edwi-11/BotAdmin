"""
appeals_db.py
Almacenamiento del sistema de apelaciones.

Reutiliza la conexión SQLite ya abierta de Database (database/bot.db) y solo
añade sus propias tablas `appeal_*` (CREATE TABLE IF NOT EXISTS), igual que
anon_db.py, sin tocar database.py.
"""
from __future__ import annotations

import json
import time
from typing import Optional

import aiosqlite

SCHEMA = """
-- Grupo staff que recibe las apelaciones de cada grupo principal.
CREATE TABLE IF NOT EXISTS appeal_config (
    chat_id       INTEGER PRIMARY KEY,
    staff_chat_id INTEGER NOT NULL,
    updated_at    INTEGER NOT NULL
);

-- Una fila por sanción apelable (ban, kick, mute, warn).
-- appeal_status: none (sin apelar) | pending | accepted | denied
CREATE TABLE IF NOT EXISTS appeal_cases (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id       INTEGER NOT NULL,
    chat_title    TEXT,
    user_id       INTEGER NOT NULL,
    user_name     TEXT NOT NULL,
    action        TEXT NOT NULL,
    reason        TEXT,
    admin_id      INTEGER,
    admin_name    TEXT,
    appeal_status TEXT NOT NULL DEFAULT 'none',
    created_at    INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_appeal_cases_user ON appeal_cases (user_id);

-- La apelación en sí (como mucho una por sanción).
CREATE TABLE IF NOT EXISTS appeals (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id       INTEGER NOT NULL UNIQUE,
    text          TEXT,
    links         TEXT,          -- JSON: lista de URLs
    photos        TEXT,          -- JSON: lista de file_id
    staff_chat_id INTEGER,
    staff_msg_id  INTEGER,
    status        TEXT NOT NULL DEFAULT 'pending',
    resolved_by   INTEGER,
    resolved_name TEXT,
    note          TEXT,
    created_at    INTEGER NOT NULL,
    resolved_at   INTEGER
);
"""


def _row(row: Optional[aiosqlite.Row]) -> Optional[dict]:
    return dict(row) if row is not None else None


class AppealStore:
    def __init__(self, conn: aiosqlite.Connection) -> None:
        self._conn = conn

    async def ensure_schema(self) -> None:
        await self._conn.executescript(SCHEMA)
        await self._conn.commit()

    # ---------------- configuración ---------------- #
    async def set_staff_chat(self, chat_id: int, staff_chat_id: int) -> None:
        await self._conn.execute(
            """
            INSERT INTO appeal_config (chat_id, staff_chat_id, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                staff_chat_id = excluded.staff_chat_id, updated_at = excluded.updated_at
            """,
            (chat_id, staff_chat_id, int(time.time())),
        )
        await self._conn.commit()

    async def remove_staff_chat(self, chat_id: int) -> None:
        await self._conn.execute("DELETE FROM appeal_config WHERE chat_id = ?", (chat_id,))
        await self._conn.commit()

    async def get_staff_chat(self, chat_id: int) -> Optional[int]:
        cur = await self._conn.execute(
            "SELECT staff_chat_id FROM appeal_config WHERE chat_id = ?", (chat_id,)
        )
        row = await cur.fetchone()
        return int(row["staff_chat_id"]) if row else None

    # ---------------- sanciones ---------------- #
    async def create_case(
        self, chat_id: int, chat_title: Optional[str], user_id: int, user_name: str,
        action: str, reason: Optional[str], admin_id: Optional[int], admin_name: Optional[str],
    ) -> int:
        cur = await self._conn.execute(
            """
            INSERT INTO appeal_cases
                (chat_id, chat_title, user_id, user_name, action, reason, admin_id, admin_name, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (chat_id, chat_title, user_id, user_name, action, reason, admin_id, admin_name,
             int(time.time())),
        )
        await self._conn.commit()
        return int(cur.lastrowid)

    async def get_case(self, case_id: int) -> Optional[dict]:
        cur = await self._conn.execute("SELECT * FROM appeal_cases WHERE id = ?", (case_id,))
        return _row(await cur.fetchone())

    async def claim_case_for_appeal(self, case_id: int) -> bool:
        """Marca la sanción como 'pending' solo si aún no tenía apelación (atómico)."""
        cur = await self._conn.execute(
            "UPDATE appeal_cases SET appeal_status = 'pending' "
            "WHERE id = ? AND appeal_status = 'none'",
            (case_id,),
        )
        await self._conn.commit()
        return cur.rowcount == 1

    async def release_case(self, case_id: int) -> None:
        """Deshace claim_case_for_appeal (si falló el envío al staff)."""
        await self._conn.execute(
            "UPDATE appeal_cases SET appeal_status = 'none' WHERE id = ? AND appeal_status = 'pending'",
            (case_id,),
        )
        await self._conn.execute(
            "DELETE FROM appeals WHERE case_id = ? AND status = 'pending' AND staff_msg_id IS NULL",
            (case_id,),
        )
        await self._conn.commit()

    # ---------------- apelaciones ---------------- #
    async def create_appeal(
        self, case_id: int, text: str, links: list[str], photos: list[str], staff_chat_id: int,
    ) -> int:
        cur = await self._conn.execute(
            """
            INSERT INTO appeals (case_id, text, links, photos, staff_chat_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (case_id, text, json.dumps(links), json.dumps(photos), staff_chat_id, int(time.time())),
        )
        await self._conn.commit()
        return int(cur.lastrowid)

    async def set_staff_message(self, appeal_id: int, staff_msg_id: Optional[int]) -> None:
        await self._conn.execute(
            "UPDATE appeals SET staff_msg_id = ? WHERE id = ?", (staff_msg_id, appeal_id)
        )
        await self._conn.commit()

    async def get_appeal(self, appeal_id: int) -> Optional[dict]:
        """Apelación + datos de su sanción en un solo dict (prefijo case_ para la sanción)."""
        cur = await self._conn.execute(
            """
            SELECT a.*, c.chat_id AS case_chat_id, c.chat_title AS case_chat_title,
                   c.user_id AS case_user_id, c.user_name AS case_user_name,
                   c.action AS case_action, c.reason AS case_reason,
                   c.admin_id AS case_admin_id, c.admin_name AS case_admin_name
            FROM appeals a JOIN appeal_cases c ON c.id = a.case_id
            WHERE a.id = ?
            """,
            (appeal_id,),
        )
        row = _row(await cur.fetchone())
        if row is not None:
            row["links"] = json.loads(row["links"] or "[]")
            row["photos"] = json.loads(row["photos"] or "[]")
        return row

    async def resolve_appeal(
        self, appeal_id: int, accepted: bool, staff_id: int, staff_name: str, note: Optional[str],
    ) -> bool:
        """Resuelve solo si seguía pendiente (dos staff pulsando a la vez: gana uno)."""
        status = "accepted" if accepted else "denied"
        cur = await self._conn.execute(
            """
            UPDATE appeals SET status = ?, resolved_by = ?, resolved_name = ?, note = ?, resolved_at = ?
            WHERE id = ? AND status = 'pending'
            """,
            (status, staff_id, staff_name, note, int(time.time()), appeal_id),
        )
        if cur.rowcount != 1:
            await self._conn.commit()
            return False
        await self._conn.execute(
            "UPDATE appeal_cases SET appeal_status = ? "
            "WHERE id = (SELECT case_id FROM appeals WHERE id = ?)",
            (status, appeal_id),
        )
        await self._conn.commit()
        return True
