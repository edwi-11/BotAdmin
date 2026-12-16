"""
ceo_images_db.py
Almacenamiento de la función «CEO A CONFIGURAR» (reconocimiento EXACTO de imágenes).

Igual que appeals_db.py: reutiliza la conexión SQLite ya abierta de Database y
solo añade sus propias tablas `ceo_img_*` (CREATE TABLE IF NOT EXISTS), sin
tocar database.py. Todo es persistente (sobrevive a reinicios).
"""
from __future__ import annotations

import json
import time
from typing import Optional

import aiosqlite

CODE_TTL = 600  # 10 minutos

SCHEMA = """
-- Configuración ACTIVA por grupo (solo existe tras vincular con el código).
CREATE TABLE IF NOT EXISTS ceo_img_config (
    chat_id        INTEGER PRIMARY KEY,
    staff_chat_id  INTEGER NOT NULL,
    punishment     TEXT NOT NULL,            -- ban | mute | warn | del
    delete_message INTEGER NOT NULL DEFAULT 0,
    enabled        INTEGER NOT NULL DEFAULT 1,
    configured_by  INTEGER NOT NULL,
    updated_at     INTEGER NOT NULL
);

-- Imágenes registradas (una fila por huella SHA-256 y grupo).
CREATE TABLE IF NOT EXISTS ceo_img_registry (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id    INTEGER NOT NULL,
    sha256     TEXT NOT NULL,
    size       INTEGER NOT NULL,
    kind       TEXT NOT NULL,                -- photo | document
    dhash      TEXT,                         -- huella visual (hex, 256 bits)
    created_by INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    UNIQUE (chat_id, sha256)
);
CREATE INDEX IF NOT EXISTS idx_ceo_img_registry_size ON ceo_img_registry (chat_id, size);

-- file_unique_id de cada imagen registrada (una foto trae varios tamaños).
CREATE TABLE IF NOT EXISTS ceo_img_uids (
    chat_id        INTEGER NOT NULL,
    file_unique_id TEXT NOT NULL,
    registry_id    INTEGER NOT NULL,
    PRIMARY KEY (chat_id, file_unique_id)
);

-- Configuración en curso (una por administrador).
CREATE TABLE IF NOT EXISTS ceo_img_pending (
    admin_id       INTEGER PRIMARY KEY,
    origin_chat_id INTEGER NOT NULL,
    target_chat_id INTEGER,
    target_title   TEXT,
    state          TEXT NOT NULL,   -- select | collecting | action | delete | confirm | ready
    punishment     TEXT,
    delete_message INTEGER,
    code_hash      TEXT,
    code_chat_id   INTEGER,
    code_expires   INTEGER,
    code_attempts  INTEGER NOT NULL DEFAULT 0,
    updated_at     INTEGER NOT NULL
);

-- Imágenes enviadas durante la configuración (aún sin activar).
CREATE TABLE IF NOT EXISTS ceo_img_staging (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    admin_id   INTEGER NOT NULL,
    sha256     TEXT NOT NULL,
    size       INTEGER NOT NULL,
    kind       TEXT NOT NULL,
    dhash      TEXT,
    uids       TEXT NOT NULL,               -- JSON: lista de file_unique_id
    created_at INTEGER NOT NULL,
    UNIQUE (admin_id, sha256)
);

-- Detecciones: una por mensaje (UNIQUE evita sanciones duplicadas).
CREATE TABLE IF NOT EXISTS ceo_img_events (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id       INTEGER NOT NULL,
    chat_title    TEXT,
    message_id    INTEGER NOT NULL,
    user_id       INTEGER NOT NULL,
    user_name     TEXT,
    username      TEXT,
    registry_id   INTEGER,
    method        TEXT,                     -- file_unique_id | sha256
    action        TEXT,
    result        TEXT,
    deleted       INTEGER NOT NULL DEFAULT 0,
    file_id       TEXT,
    kind          TEXT,
    staff_chat_id INTEGER,
    created_at    INTEGER NOT NULL,
    UNIQUE (chat_id, message_id)
);
"""


def hamming(a: str, b: str) -> int:
    """Bits distintos entre dos huellas visuales (hex)."""
    return bin(int(a, 16) ^ int(b, 16)).count("1")


def _row(row: Optional[aiosqlite.Row]) -> Optional[dict]:
    return dict(row) if row is not None else None


class CeoImageStore:
    def __init__(self, conn: aiosqlite.Connection) -> None:
        self._conn = conn

    async def ensure_schema(self) -> None:
        await self._conn.executescript(SCHEMA)
        for table in ("ceo_img_registry", "ceo_img_staging"):  # bases creadas antes de la huella visual
            try:
                await self._conn.execute(f"ALTER TABLE {table} ADD COLUMN dhash TEXT")
            except aiosqlite.OperationalError:
                pass
        await self._conn.commit()

    # ---------------- configuración activa ---------------- #
    async def get_config(self, chat_id: int) -> Optional[dict]:
        cur = await self._conn.execute(
            "SELECT * FROM ceo_img_config WHERE chat_id = ? AND enabled = 1", (chat_id,)
        )
        return _row(await cur.fetchone())

    async def count_images(self, chat_id: int) -> int:
        cur = await self._conn.execute(
            "SELECT COUNT(*) AS n FROM ceo_img_registry WHERE chat_id = ?", (chat_id,)
        )
        return int((await cur.fetchone())["n"])

    # ---------------- configuración pendiente ---------------- #
    async def get_pending(self, admin_id: int) -> Optional[dict]:
        cur = await self._conn.execute("SELECT * FROM ceo_img_pending WHERE admin_id = ?", (admin_id,))
        return _row(await cur.fetchone())

    async def start_pending(self, admin_id: int, origin_chat_id: int) -> None:
        """Empieza (o reinicia) la configuración del administrador."""
        await self._conn.execute("DELETE FROM ceo_img_staging WHERE admin_id = ?", (admin_id,))
        await self._conn.execute(
            """
            INSERT INTO ceo_img_pending (admin_id, origin_chat_id, state, updated_at)
            VALUES (?, ?, 'select', ?)
            ON CONFLICT(admin_id) DO UPDATE SET
                origin_chat_id = excluded.origin_chat_id, target_chat_id = NULL, target_title = NULL,
                state = 'select', punishment = NULL, delete_message = NULL, code_hash = NULL,
                code_chat_id = NULL, code_expires = NULL, code_attempts = 0,
                updated_at = excluded.updated_at
            """,
            (admin_id, origin_chat_id, int(time.time())),
        )
        await self._conn.commit()

    async def update_pending(self, admin_id: int, **fields) -> None:
        allowed = {"target_chat_id", "target_title", "state", "punishment", "delete_message",
                   "code_hash", "code_chat_id", "code_expires", "code_attempts", "origin_chat_id"}
        sets = {k: v for k, v in fields.items() if k in allowed}
        if not sets:
            return
        cols = ", ".join(f"{k} = ?" for k in sets)
        await self._conn.execute(
            f"UPDATE ceo_img_pending SET {cols}, updated_at = ? WHERE admin_id = ?",
            (*sets.values(), int(time.time()), admin_id),
        )
        await self._conn.commit()

    async def cancel_pending(self, admin_id: int) -> None:
        await self._conn.execute("DELETE FROM ceo_img_staging WHERE admin_id = ?", (admin_id,))
        await self._conn.execute("DELETE FROM ceo_img_pending WHERE admin_id = ?", (admin_id,))
        await self._conn.commit()

    # ---------------- imágenes en preparación ---------------- #
    async def stage_image(
        self, admin_id: int, sha256: str, size: int, kind: str, uids: list[str],
        dhash: Optional[str] = None, max_dist: int = 0,
    ) -> bool:
        """Devuelve False si la imagen ya estaba (misma huella, mismo file_unique_id
        o huella visual prácticamente idéntica)."""
        cur = await self._conn.execute(
            "SELECT sha256, uids, dhash FROM ceo_img_staging WHERE admin_id = ?", (admin_id,)
        )
        incoming = set(uids)
        for row in await cur.fetchall():
            if row["sha256"] == sha256 or incoming & set(json.loads(row["uids"])):
                return False
            if dhash and row["dhash"] and hamming(dhash, row["dhash"]) <= max_dist:
                return False
        await self._conn.execute(
            "INSERT INTO ceo_img_staging (admin_id, sha256, size, kind, dhash, uids, created_at) VALUES (?,?,?,?,?,?,?)",
            (admin_id, sha256, size, kind, dhash, json.dumps(sorted(incoming)), int(time.time())),
        )
        await self._conn.commit()
        return True

    async def count_staged(self, admin_id: int) -> int:
        cur = await self._conn.execute(
            "SELECT COUNT(*) AS n FROM ceo_img_staging WHERE admin_id = ?", (admin_id,)
        )
        return int((await cur.fetchone())["n"])

    # ---------------- códigos de vinculación ---------------- #
    async def set_code(self, admin_id: int, code_hash: str, chat_id: int) -> None:
        await self.update_pending(
            admin_id, code_hash=code_hash, code_chat_id=chat_id,
            code_expires=int(time.time()) + CODE_TTL, code_attempts=0,
        )

    async def clear_code(self, admin_id: int) -> None:
        await self.update_pending(admin_id, code_hash=None, code_chat_id=None, code_expires=None, code_attempts=0)

    async def add_attempt(self, admin_id: int) -> int:
        await self._conn.execute(
            "UPDATE ceo_img_pending SET code_attempts = code_attempts + 1 WHERE admin_id = ?", (admin_id,)
        )
        await self._conn.commit()
        row = await self.get_pending(admin_id)
        return int(row["code_attempts"]) if row else 0

    # ---------------- activación (atómica) ---------------- #
    async def activate(self, admin_id: int, staff_chat_id: int) -> Optional[int]:
        """Mueve la configuración pendiente a activa y las imágenes al registro.
        Devuelve el chat_id activado, o None si ya no había configuración válida."""
        pending = await self.get_pending(admin_id)
        if pending is None or pending["target_chat_id"] is None or not pending["punishment"]:
            return None
        chat_id = int(pending["target_chat_id"])
        now = int(time.time())
        try:
            await self._conn.execute(
                """
                INSERT INTO ceo_img_config
                    (chat_id, staff_chat_id, punishment, delete_message, enabled, configured_by, updated_at)
                VALUES (?, ?, ?, ?, 1, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    staff_chat_id = excluded.staff_chat_id, punishment = excluded.punishment,
                    delete_message = excluded.delete_message, enabled = 1,
                    configured_by = excluded.configured_by, updated_at = excluded.updated_at
                """,
                (chat_id, staff_chat_id, pending["punishment"], int(pending["delete_message"] or 0),
                 admin_id, now),
            )
            cur = await self._conn.execute(
                "SELECT sha256, size, kind, dhash, uids FROM ceo_img_staging WHERE admin_id = ?", (admin_id,)
            )
            for row in await cur.fetchall():
                await self._conn.execute(
                    "INSERT OR IGNORE INTO ceo_img_registry (chat_id, sha256, size, kind, dhash, created_by, created_at) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (chat_id, row["sha256"], row["size"], row["kind"], row["dhash"], admin_id, now),
                )
                rid = (await (await self._conn.execute(
                    "SELECT id FROM ceo_img_registry WHERE chat_id = ? AND sha256 = ?",
                    (chat_id, row["sha256"]),
                )).fetchone())["id"]
                for uid in json.loads(row["uids"]):
                    await self._conn.execute(
                        "INSERT OR IGNORE INTO ceo_img_uids (chat_id, file_unique_id, registry_id) VALUES (?,?,?)",
                        (chat_id, uid, rid),
                    )
            await self._conn.execute("DELETE FROM ceo_img_staging WHERE admin_id = ?", (admin_id,))
            await self._conn.execute("DELETE FROM ceo_img_pending WHERE admin_id = ?", (admin_id,))
            await self._conn.commit()
        except Exception:
            await self._conn.rollback()
            raise
        return chat_id

    # ---------------- reconocimiento ---------------- #
    async def match_uids(self, chat_id: int, uids: list[str]) -> Optional[int]:
        if not uids:
            return None
        marks = ",".join("?" * len(uids))
        cur = await self._conn.execute(
            f"SELECT registry_id FROM ceo_img_uids WHERE chat_id = ? AND file_unique_id IN ({marks}) LIMIT 1",
            (chat_id, *uids),
        )
        row = await cur.fetchone()
        return int(row["registry_id"]) if row else None

    async def get_dhashes(self, chat_id: int) -> list[tuple[int, str]]:
        cur = await self._conn.execute(
            "SELECT id, dhash FROM ceo_img_registry WHERE chat_id = ? AND dhash IS NOT NULL", (chat_id,)
        )
        return [(int(r["id"]), r["dhash"]) for r in await cur.fetchall()]

    async def has_size(self, chat_id: int, size: Optional[int]) -> bool:
        """Prefiltro sin falsos negativos: huellas iguales implican tamaños iguales.
        Si Telegram no informó el tamaño (None) se debe descargar igualmente."""
        if size is None:
            return True
        cur = await self._conn.execute(
            "SELECT 1 FROM ceo_img_registry WHERE chat_id = ? AND size = ? LIMIT 1", (chat_id, size)
        )
        return (await cur.fetchone()) is not None

    async def match_sha(self, chat_id: int, sha256: str) -> Optional[int]:
        cur = await self._conn.execute(
            "SELECT id FROM ceo_img_registry WHERE chat_id = ? AND sha256 = ?", (chat_id, sha256)
        )
        row = await cur.fetchone()
        return int(row["id"]) if row else None

    # ---------------- eventos ---------------- #
    async def claim_event(
        self, chat_id: int, chat_title: Optional[str], message_id: int, user_id: int,
        user_name: str, username: Optional[str], registry_id: int, method: str,
        file_id: Optional[str], kind: str, staff_chat_id: int,
    ) -> Optional[int]:
        """Reserva el mensaje. Devuelve None si ya se había procesado (sin duplicar sanciones)."""
        cur = await self._conn.execute(
            """
            INSERT OR IGNORE INTO ceo_img_events
                (chat_id, chat_title, message_id, user_id, user_name, username, registry_id, method,
                 file_id, kind, staff_chat_id, created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (chat_id, chat_title, message_id, user_id, user_name, username, registry_id, method,
             file_id, kind, staff_chat_id, int(time.time())),
        )
        await self._conn.commit()
        return int(cur.lastrowid) if cur.rowcount == 1 else None

    async def finish_event(self, event_id: int, action: str, result: str, deleted: bool) -> None:
        await self._conn.execute(
            "UPDATE ceo_img_events SET action = ?, result = ?, deleted = ? WHERE id = ?",
            (action, result, int(deleted), event_id),
        )
        await self._conn.commit()

    async def get_event(self, event_id: int) -> Optional[dict]:
        cur = await self._conn.execute("SELECT * FROM ceo_img_events WHERE id = ?", (event_id,))
        return _row(await cur.fetchone())

    async def count_user_events(self, chat_id: int, user_id: int) -> int:
        cur = await self._conn.execute(
            "SELECT COUNT(*) AS n FROM ceo_img_events WHERE chat_id = ? AND user_id = ?", (chat_id, user_id)
        )
        return int((await cur.fetchone())["n"])
