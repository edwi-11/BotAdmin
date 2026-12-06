"""
ads_store.py
Tablas y consultas del sistema de publicidad por suscripción.

Reutiliza la MISMA conexión/base (bot.db) del bot de moderación:
  - `users` ya existe (se amplió con ads_registered_at / ads_suspended en database.py).
  - `recurring_messages` ya existe y es el motor de publicación (se amplió con
    owner_user_id / subscription_id / campaign_id / expires_at / ad_status / last_sent_at).
  - Aquí solo se agregan las tablas que faltaban.
Los administradores salen de ADMIN_IDS (.env), por eso no hay tabla `admins`.
"""
from __future__ import annotations

import logging
import sqlite3
import time
from typing import Any, Optional

import aiosqlite

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS ads_settings (
    key    TEXT PRIMARY KEY,
    value  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS plans (
    code        TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    days        INTEGER NOT NULL,
    price_usd   REAL NOT NULL,
    stars       INTEGER NOT NULL,
    active      INTEGER NOT NULL DEFAULT 1,
    sort_order  INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS payments (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    order_code         TEXT NOT NULL UNIQUE,
    user_id            INTEGER NOT NULL,
    method             TEXT NOT NULL,              -- stars | paypal | ton | usdt
    plan_code          TEXT NOT NULL,
    premium            INTEGER NOT NULL DEFAULT 0,
    renew_subscription_id INTEGER,                 -- renovación de una suscripción existente
    amount_usd         REAL NOT NULL,
    amount_native      INTEGER NOT NULL,           -- stars | centavos USD | nanoTON | micro-USDT
    currency           TEXT NOT NULL,              -- XTR | USD | TON | USDT
    destination        TEXT,                       -- wallet receptora (TON/USDT)
    status             TEXT NOT NULL DEFAULT 'pending',  -- pending|processing|confirmed|rejected|refunded
    provider_ref       TEXT,                       -- hash de tx / id de captura PayPal / charge_id de Stars
    provider_order_id  TEXT,                       -- id de orden PayPal
    subscription_id    INTEGER,                    -- suscripción creada/renovada por este pago
    created_at         INTEGER NOT NULL,
    updated_at         INTEGER NOT NULL,
    confirmed_at       INTEGER,
    expires_at         INTEGER
);
CREATE INDEX IF NOT EXISTS idx_payments_user ON payments (user_id, created_at);
CREATE INDEX IF NOT EXISTS idx_payments_status ON payments (status, method);
-- Idempotencia: una misma transacción del proveedor solo puede confirmar UN pago.
CREATE UNIQUE INDEX IF NOT EXISTS uq_payments_ref ON payments (method, provider_ref)
    WHERE provider_ref IS NOT NULL;

CREATE TABLE IF NOT EXISTS subscriptions (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id           INTEGER NOT NULL,
    plan_code         TEXT NOT NULL,
    premium_until     INTEGER,                      -- NULL = sin complemento premium
    starts_at         INTEGER NOT NULL,
    expires_at        INTEGER NOT NULL,
    status            TEXT NOT NULL DEFAULT 'active',  -- active | expired | suspended
    reminder_sent     INTEGER NOT NULL DEFAULT 0,
    expired_notified  INTEGER NOT NULL DEFAULT 0,
    created_at        INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_subs_user ON subscriptions (user_id);
CREATE INDEX IF NOT EXISTS idx_subs_status ON subscriptions (status, expires_at);

CREATE TABLE IF NOT EXISTS advertisements (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id          INTEGER NOT NULL,
    subscription_id  INTEGER NOT NULL UNIQUE,
    content_type     TEXT NOT NULL DEFAULT 'text',
    text             TEXT,
    entities         TEXT NOT NULL DEFAULT '[]',
    file_id          TEXT,
    buttons          TEXT NOT NULL DEFAULT '[]',
    status           TEXT NOT NULL DEFAULT 'draft',  -- draft | pending | approved | rejected
    reject_reason    TEXT,
    created_at       INTEGER NOT NULL,
    updated_at       INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS campaigns (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    subscription_id   INTEGER NOT NULL UNIQUE,
    user_id           INTEGER NOT NULL,
    recurring_id      INTEGER,                      -- fila de recurring_messages (motor existente)
    interval_seconds  INTEGER NOT NULL DEFAULT 3600,
    state             TEXT NOT NULL DEFAULT 'idle', -- idle | active | paused | paused_admin | expired
    created_at        INTEGER NOT NULL,
    updated_at        INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS receipts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    number      TEXT NOT NULL UNIQUE,
    payment_id  INTEGER NOT NULL UNIQUE,
    user_id     INTEGER NOT NULL,
    file_path   TEXT NOT NULL,
    created_at  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_receipts_user ON receipts (user_id, created_at);

CREATE TABLE IF NOT EXISTS publication_logs (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign_id      INTEGER,
    recurring_id     INTEGER NOT NULL,
    subscription_id  INTEGER,
    user_id          INTEGER,
    chat_id          INTEGER NOT NULL,
    message_id       INTEGER,
    ok               INTEGER NOT NULL,
    error            TEXT,
    created_at       INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_publogs_campaign ON publication_logs (campaign_id, created_at);
CREATE INDEX IF NOT EXISTS idx_publogs_time ON publication_logs (created_at);

CREATE TABLE IF NOT EXISTS support_tickets (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    status      TEXT NOT NULL DEFAULT 'open',      -- open | closed
    created_at  INTEGER NOT NULL,
    updated_at  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tickets_user ON support_tickets (user_id, status);

CREATE TABLE IF NOT EXISTS support_messages (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id     INTEGER NOT NULL,
    direction     TEXT NOT NULL,                   -- user | admin
    text          TEXT NOT NULL,
    notify_chat   INTEGER,                         -- mensaje de aviso enviado al admin (para responder con "responder")
    notify_msg    INTEGER,
    created_at    INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_supmsg_ticket ON support_messages (ticket_id, id);
CREATE INDEX IF NOT EXISTS idx_supmsg_notify ON support_messages (notify_chat, notify_msg);
"""

DEFAULT_SETTINGS = {
    "premium_usd": "2",
    "premium_stars": "200",
    "premium_interval": "1800",     # complemento premium: cada 30 minutos
    "free_min_interval": "3600",    # gratis: cada 60 minutos o más
    "require_approval": "1",
    "reminder_days": "3",
    "method_stars": "1",
    "method_paypal": "1",
    "method_ton": "1",
    "method_usdt": "1",
}

DEFAULT_PLANS = [
    # code, name, days, price_usd, stars, sort
    ("mensual", "Plan mensual", 30, 10.0, 1000, 1),
    ("quincenal", "Plan quincenal", 15, 5.0, 500, 2),
]

# Campos editables por UPDATE dinámico (lista blanca)
_PLAN_FIELDS = {"name", "days", "price_usd", "stars", "active", "sort_order"}
_PAYMENT_FIELDS = {
    "status", "provider_ref", "provider_order_id", "subscription_id", "confirmed_at",
    "updated_at", "destination", "amount_native", "expires_at",
}
_SUB_FIELDS = {"premium_until", "expires_at", "status", "reminder_sent", "expired_notified", "plan_code"}
_AD_FIELDS = {"content_type", "text", "entities", "file_id", "buttons", "status", "reject_reason"}
_CAMPAIGN_FIELDS = {"recurring_id", "interval_seconds", "state"}


class AdsStore:
    def __init__(self, db: Any) -> None:
        self._db = db

    @property
    def conn(self) -> aiosqlite.Connection:
        return self._db.conn

    # ------------------------------------------------------------------ #
    async def setup(self) -> None:
        await self.conn.executescript(SCHEMA)
        for key, value in DEFAULT_SETTINGS.items():
            await self.conn.execute("INSERT OR IGNORE INTO ads_settings (key, value) VALUES (?, ?)", (key, value))
        for code, name, days, usd, stars, sort in DEFAULT_PLANS:
            await self.conn.execute(
                "INSERT OR IGNORE INTO plans (code, name, days, price_usd, stars, sort_order) VALUES (?,?,?,?,?,?)",
                (code, name, days, usd, stars, sort),
            )
        await self.conn.commit()

    async def _one(self, sql: str, params: tuple = ()) -> Optional[aiosqlite.Row]:
        cur = await self.conn.execute(sql, params)
        return await cur.fetchone()

    async def _all(self, sql: str, params: tuple = ()) -> list[aiosqlite.Row]:
        cur = await self.conn.execute(sql, params)
        return list(await cur.fetchall())

    async def _update(self, table: str, allowed: set[str], row_id: Any, key: str = "id", **fields) -> None:
        sets = {k: v for k, v in fields.items() if k in allowed}
        if not sets:
            return
        cols = ", ".join(f"{k} = ?" for k in sets)
        await self.conn.execute(f"UPDATE {table} SET {cols} WHERE {key} = ?", (*sets.values(), row_id))
        await self.conn.commit()

    # ------------------------------------------------------------------ #
    # Ajustes
    # ------------------------------------------------------------------ #
    async def get_setting(self, key: str, default: str = "") -> str:
        row = await self._one("SELECT value FROM ads_settings WHERE key = ?", (key,))
        return row["value"] if row else DEFAULT_SETTINGS.get(key, default)

    async def get_int(self, key: str) -> int:
        try:
            return int(float(await self.get_setting(key, "0")))
        except ValueError:
            return int(float(DEFAULT_SETTINGS.get(key, "0")))

    async def set_setting(self, key: str, value: str) -> None:
        await self.conn.execute(
            "INSERT INTO ads_settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, str(value)),
        )
        await self.conn.commit()

    # ------------------------------------------------------------------ #
    # Planes
    # ------------------------------------------------------------------ #
    async def list_plans(self, active_only: bool = True) -> list[aiosqlite.Row]:
        sql = "SELECT * FROM plans" + (" WHERE active = 1" if active_only else "") + " ORDER BY sort_order, code"
        return await self._all(sql)

    async def get_plan(self, code: str) -> Optional[aiosqlite.Row]:
        return await self._one("SELECT * FROM plans WHERE code = ?", (code,))

    async def update_plan(self, code: str, **fields) -> None:
        await self._update("plans", _PLAN_FIELDS, code, key="code", **fields)

    # ------------------------------------------------------------------ #
    # Usuarios
    # ------------------------------------------------------------------ #
    async def register_user(self, user_id: int, username: Optional[str], first_name: str) -> None:
        await self._db.upsert_user(user_id, username, first_name)
        await self.conn.execute(
            "UPDATE users SET ads_registered_at = COALESCE(ads_registered_at, ?) WHERE user_id = ?",
            (int(time.time()), user_id),
        )
        await self.conn.commit()

    async def get_user(self, user_id: int) -> Optional[aiosqlite.Row]:
        return await self._one("SELECT * FROM users WHERE user_id = ?", (user_id,))

    async def is_suspended(self, user_id: int) -> bool:
        row = await self._one("SELECT ads_suspended FROM users WHERE user_id = ?", (user_id,))
        return bool(row and row["ads_suspended"])

    async def set_suspended(self, user_id: int, suspended: bool) -> None:
        await self.conn.execute("UPDATE users SET ads_suspended = ? WHERE user_id = ?", (int(suspended), user_id))
        await self.conn.commit()

    async def list_clients(self, offset: int, limit: int) -> tuple[list[aiosqlite.Row], int]:
        base = "FROM users WHERE ads_registered_at IS NOT NULL"
        total = (await self._one(f"SELECT COUNT(*) AS n {base}"))["n"]
        rows = await self._all(
            f"SELECT * {base} ORDER BY ads_registered_at DESC LIMIT ? OFFSET ?", (limit, offset)
        )
        return rows, total

    # ------------------------------------------------------------------ #
    # Pagos
    # ------------------------------------------------------------------ #
    async def create_payment(self, **f) -> int:
        now = int(time.time())
        cur = await self.conn.execute(
            """
            INSERT INTO payments (order_code, user_id, method, plan_code, premium, renew_subscription_id,
                                  amount_usd, amount_native, currency, destination, status,
                                  created_at, updated_at, expires_at)
            VALUES (?,?,?,?,?,?,?,?,?,?, 'pending', ?, ?, ?)
            """,
            (f["order_code"], f["user_id"], f["method"], f["plan_code"], int(f["premium"]),
             f.get("renew_subscription_id"), f["amount_usd"], f["amount_native"], f["currency"],
             f.get("destination"), now, now, f.get("expires_at")),
        )
        await self.conn.commit()
        return cur.lastrowid

    async def get_payment(self, payment_id: int) -> Optional[aiosqlite.Row]:
        return await self._one("SELECT * FROM payments WHERE id = ?", (payment_id,))

    async def get_payment_by_code(self, code: str) -> Optional[aiosqlite.Row]:
        return await self._one("SELECT * FROM payments WHERE order_code = ?", (code,))

    async def update_payment(self, payment_id: int, **fields) -> None:
        fields.setdefault("updated_at", int(time.time()))
        await self._update("payments", _PAYMENT_FIELDS, payment_id, **fields)

    async def claim_confirmation(self, payment_id: int, provider_ref: str) -> bool:
        """Transición atómica pending/processing -> confirmed. Devuelve True SOLO para quien
        gana la carrera; si el pago ya estaba confirmado, o si esa misma transacción del
        proveedor ya confirmó otro pedido (índice único), devuelve False. Es la barrera de
        idempotencia: una transacción nunca activa dos suscripciones."""
        now = int(time.time())
        try:
            cur = await self.conn.execute(
                "UPDATE payments SET status='confirmed', provider_ref=?, confirmed_at=?, updated_at=? "
                "WHERE id=? AND status IN ('pending','processing')",
                (provider_ref, now, now, payment_id),
            )
            await self.conn.commit()
            return cur.rowcount == 1
        except sqlite3.IntegrityError:
            await self.conn.rollback()
            logger.warning("Transacción %s ya usada por otro pedido (pago %s).", provider_ref, payment_id)
            return False

    async def list_payments(self, offset: int, limit: int, user_id: Optional[int] = None,
                            status: Optional[str] = None) -> tuple[list[aiosqlite.Row], int]:
        where, params = [], []
        if user_id is not None:
            where.append("user_id = ?"); params.append(user_id)
        if status:
            where.append("status = ?"); params.append(status)
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        total = (await self._one(f"SELECT COUNT(*) AS n FROM payments{clause}", tuple(params)))["n"]
        rows = await self._all(
            f"SELECT * FROM payments{clause} ORDER BY id DESC LIMIT ? OFFSET ?", (*params, limit, offset)
        )
        return rows, total

    async def open_payments(self, methods: tuple[str, ...]) -> list[aiosqlite.Row]:
        marks = ",".join("?" for _ in methods)
        return await self._all(
            f"SELECT * FROM payments WHERE status IN ('pending','processing') AND method IN ({marks}) ORDER BY id",
            methods,
        )

    async def count_open_orders(self, user_id: int) -> int:
        return (await self._one(
            "SELECT COUNT(*) AS n FROM payments WHERE user_id = ? AND status IN ('pending','processing')", (user_id,)
        ))["n"]

    async def unapplied_payments(self) -> list[aiosqlite.Row]:
        """Pagos confirmados cuya suscripción aún no se aplicó (caída entre confirmar y activar)."""
        return await self._all("SELECT * FROM payments WHERE status='confirmed' AND subscription_id IS NULL")

    async def unreceipted_payments(self) -> list[aiosqlite.Row]:
        return await self._all(
            "SELECT p.* FROM payments p LEFT JOIN receipts r ON r.payment_id = p.id "
            "WHERE p.status='confirmed' AND p.subscription_id IS NOT NULL AND r.id IS NULL"
        )

    async def expire_stale_payments(self, now: int) -> list[aiosqlite.Row]:
        rows = await self._all(
            "SELECT * FROM payments WHERE status='pending' AND expires_at IS NOT NULL AND expires_at < ?", (now,)
        )
        if rows:
            await self.conn.execute(
                "UPDATE payments SET status='rejected', updated_at=? "
                "WHERE status='pending' AND expires_at IS NOT NULL AND expires_at < ?", (now, now),
            )
            await self.conn.commit()
        return rows

    # ------------------------------------------------------------------ #
    # Suscripciones
    # ------------------------------------------------------------------ #
    async def create_subscription(self, user_id: int, plan_code: str, starts_at: int, expires_at: int,
                                  premium_until: Optional[int]) -> int:
        cur = await self.conn.execute(
            "INSERT INTO subscriptions (user_id, plan_code, premium_until, starts_at, expires_at, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (user_id, plan_code, premium_until, starts_at, expires_at, int(time.time())),
        )
        await self.conn.commit()
        return cur.lastrowid

    async def get_subscription(self, sub_id: int) -> Optional[aiosqlite.Row]:
        return await self._one("SELECT * FROM subscriptions WHERE id = ?", (sub_id,))

    async def update_subscription(self, sub_id: int, **fields) -> None:
        await self._update("subscriptions", _SUB_FIELDS, sub_id, **fields)

    async def user_subscriptions(self, user_id: int) -> list[aiosqlite.Row]:
        return await self._all(
            "SELECT * FROM subscriptions WHERE user_id = ? ORDER BY (status='active') DESC, expires_at DESC",
            (user_id,),
        )

    async def list_subscriptions(self, offset: int, limit: int, status: Optional[str] = None
                                 ) -> tuple[list[aiosqlite.Row], int]:
        clause, params = ("WHERE status = ?", (status,)) if status else ("", ())
        total = (await self._one(f"SELECT COUNT(*) AS n FROM subscriptions {clause}", params))["n"]
        rows = await self._all(
            f"SELECT * FROM subscriptions {clause} ORDER BY id DESC LIMIT ? OFFSET ?", (*params, limit, offset)
        )
        return rows, total

    async def subs_due_reminder(self, now: int, within_seconds: int) -> list[aiosqlite.Row]:
        return await self._all(
            "SELECT * FROM subscriptions WHERE status='active' AND reminder_sent=0 "
            "AND expires_at > ? AND expires_at <= ?", (now, now + within_seconds),
        )

    async def subs_expired(self, now: int) -> list[aiosqlite.Row]:
        return await self._all("SELECT * FROM subscriptions WHERE status='active' AND expires_at <= ?", (now,))

    # ------------------------------------------------------------------ #
    # Anuncios (contenido) y campañas
    # ------------------------------------------------------------------ #
    async def get_ad(self, sub_id: int) -> Optional[aiosqlite.Row]:
        return await self._one("SELECT * FROM advertisements WHERE subscription_id = ?", (sub_id,))

    async def get_ad_by_id(self, ad_id: int) -> Optional[aiosqlite.Row]:
        return await self._one("SELECT * FROM advertisements WHERE id = ?", (ad_id,))

    async def save_ad(self, user_id: int, sub_id: int, **fields) -> int:
        now = int(time.time())
        existing = await self.get_ad(sub_id)
        if existing is None:
            cur = await self.conn.execute(
                "INSERT INTO advertisements (user_id, subscription_id, created_at, updated_at) VALUES (?,?,?,?)",
                (user_id, sub_id, now, now),
            )
            await self.conn.commit()
            ad_id = cur.lastrowid
        else:
            ad_id = existing["id"]
        fields["updated_at"] = now
        await self._update("advertisements", _AD_FIELDS | {"updated_at"}, ad_id, **fields)
        return ad_id

    async def list_ads(self, status: str, offset: int, limit: int) -> tuple[list[aiosqlite.Row], int]:
        total = (await self._one("SELECT COUNT(*) AS n FROM advertisements WHERE status = ?", (status,)))["n"]
        rows = await self._all(
            "SELECT * FROM advertisements WHERE status = ? ORDER BY updated_at DESC LIMIT ? OFFSET ?",
            (status, limit, offset),
        )
        return rows, total

    async def get_campaign(self, sub_id: int) -> Optional[aiosqlite.Row]:
        return await self._one("SELECT * FROM campaigns WHERE subscription_id = ?", (sub_id,))

    async def get_campaign_by_id(self, camp_id: int) -> Optional[aiosqlite.Row]:
        return await self._one("SELECT * FROM campaigns WHERE id = ?", (camp_id,))

    async def ensure_campaign(self, user_id: int, sub_id: int, interval_seconds: int) -> aiosqlite.Row:
        row = await self.get_campaign(sub_id)
        if row is None:
            now = int(time.time())
            await self.conn.execute(
                "INSERT OR IGNORE INTO campaigns (subscription_id, user_id, interval_seconds, created_at, updated_at) "
                "VALUES (?,?,?,?,?)", (sub_id, user_id, interval_seconds, now, now),
            )
            await self.conn.commit()
            row = await self.get_campaign(sub_id)
        return row

    async def update_campaign(self, camp_id: int, **fields) -> None:
        fields["updated_at"] = int(time.time())
        await self._update("campaigns", _CAMPAIGN_FIELDS | {"updated_at"}, camp_id, **fields)

    async def list_campaigns(self, offset: int, limit: int, state: Optional[str] = None
                             ) -> tuple[list[aiosqlite.Row], int]:
        clause, params = ("WHERE state = ?", (state,)) if state else ("", ())
        total = (await self._one(f"SELECT COUNT(*) AS n FROM campaigns {clause}", params))["n"]
        rows = await self._all(
            f"SELECT * FROM campaigns {clause} ORDER BY id DESC LIMIT ? OFFSET ?", (*params, limit, offset)
        )
        return rows, total

    async def campaigns_needing_downgrade(self, now: int, free_min: int) -> list[aiosqlite.Row]:
        """Campañas con frecuencia premium cuyo complemento ya venció (renovaron sin premium)."""
        return await self._all(
            "SELECT c.* FROM campaigns c JOIN subscriptions s ON s.id = c.subscription_id "
            "WHERE c.state = 'active' AND c.interval_seconds < ? "
            "AND (s.premium_until IS NULL OR s.premium_until <= ?)", (free_min, now),
        )

    async def user_campaigns_by_user(self, user_id: int) -> list[aiosqlite.Row]:
        return await self._all("SELECT * FROM campaigns WHERE user_id = ?", (user_id,))

    # ------------------------------------------------------------------ #
    # Recurrentes (motor existente) — columnas de publicidad
    # ------------------------------------------------------------------ #
    async def link_recurring(self, rec_id: int, **fields) -> None:
        """Enlaza una fila de recurring_messages con dueño/suscripción/campaña/vencimiento."""
        await self._db.update_recurring_message(rec_id, **fields)

    # ------------------------------------------------------------------ #
    # Comprobantes
    # ------------------------------------------------------------------ #
    async def create_receipt(self, payment_id: int, user_id: int, file_path: str) -> aiosqlite.Row:
        existing = await self._one("SELECT * FROM receipts WHERE payment_id = ?", (payment_id,))
        if existing:
            return existing
        now = int(time.time())
        cur = await self.conn.execute(
            "INSERT INTO receipts (number, payment_id, user_id, file_path, created_at) VALUES ('', ?,?,?,?)",
            (payment_id, user_id, file_path, now),
        )
        number = f"REC-{cur.lastrowid:06d}"
        await self.conn.execute("UPDATE receipts SET number = ? WHERE id = ?", (number, cur.lastrowid))
        await self.conn.commit()
        return await self._one("SELECT * FROM receipts WHERE id = ?", (cur.lastrowid,))

    async def get_receipt(self, receipt_id: int) -> Optional[aiosqlite.Row]:
        return await self._one("SELECT * FROM receipts WHERE id = ?", (receipt_id,))

    async def get_receipt_by_payment(self, payment_id: int) -> Optional[aiosqlite.Row]:
        return await self._one("SELECT * FROM receipts WHERE payment_id = ?", (payment_id,))

    async def list_receipts(self, offset: int, limit: int, user_id: Optional[int] = None
                            ) -> tuple[list[aiosqlite.Row], int]:
        clause, params = ("WHERE user_id = ?", (user_id,)) if user_id is not None else ("", ())
        total = (await self._one(f"SELECT COUNT(*) AS n FROM receipts {clause}", params))["n"]
        rows = await self._all(
            f"SELECT * FROM receipts {clause} ORDER BY id DESC LIMIT ? OFFSET ?", (*params, limit, offset)
        )
        return rows, total

    # ------------------------------------------------------------------ #
    # Registro de publicaciones
    # ------------------------------------------------------------------ #
    async def add_publication_log(self, rec_id: int, campaign_id: Optional[int], sub_id: Optional[int],
                                  user_id: Optional[int], chat_id: int, message_id: Optional[int],
                                  error: Optional[str]) -> None:
        await self.conn.execute(
            "INSERT INTO publication_logs (campaign_id, recurring_id, subscription_id, user_id, chat_id, "
            "message_id, ok, error, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (campaign_id, rec_id, sub_id, user_id, chat_id, message_id, int(error is None),
             (error or None) and error[:500], int(time.time())),
        )
        await self.conn.commit()

    async def campaign_pub_stats(self, camp_id: int) -> dict[str, Any]:
        row = await self._one(
            "SELECT SUM(ok) AS ok, COUNT(*) - SUM(ok) AS fail, MAX(CASE WHEN ok=1 THEN created_at END) AS last_ok "
            "FROM publication_logs WHERE campaign_id = ?", (camp_id,),
        )
        last_err = await self._one(
            "SELECT error, created_at FROM publication_logs WHERE campaign_id = ? AND ok = 0 "
            "ORDER BY id DESC LIMIT 1", (camp_id,),
        )
        return {
            "ok": row["ok"] or 0, "fail": row["fail"] or 0, "last_ok": row["last_ok"],
            "last_error": last_err["error"] if last_err else None,
        }

    # ------------------------------------------------------------------ #
    # Soporte
    # ------------------------------------------------------------------ #
    async def open_ticket(self, user_id: int) -> int:
        row = await self._one("SELECT id FROM support_tickets WHERE user_id = ? AND status = 'open' "
                              "ORDER BY id DESC LIMIT 1", (user_id,))
        now = int(time.time())
        if row:
            await self.conn.execute("UPDATE support_tickets SET updated_at = ? WHERE id = ?", (now, row["id"]))
            await self.conn.commit()
            return row["id"]
        cur = await self.conn.execute(
            "INSERT INTO support_tickets (user_id, created_at, updated_at) VALUES (?,?,?)", (user_id, now, now)
        )
        await self.conn.commit()
        return cur.lastrowid

    async def get_ticket(self, ticket_id: int) -> Optional[aiosqlite.Row]:
        return await self._one("SELECT * FROM support_tickets WHERE id = ?", (ticket_id,))

    async def close_ticket(self, ticket_id: int) -> None:
        await self.conn.execute(
            "UPDATE support_tickets SET status='closed', updated_at=? WHERE id=?", (int(time.time()), ticket_id)
        )
        await self.conn.commit()

    async def add_support_message(self, ticket_id: int, direction: str, text: str,
                                  notify_chat: Optional[int] = None, notify_msg: Optional[int] = None) -> int:
        now = int(time.time())
        cur = await self.conn.execute(
            "INSERT INTO support_messages (ticket_id, direction, text, notify_chat, notify_msg, created_at) "
            "VALUES (?,?,?,?,?,?)", (ticket_id, direction, text, notify_chat, notify_msg, now),
        )
        await self.conn.execute("UPDATE support_tickets SET updated_at = ? WHERE id = ?", (now, ticket_id))
        await self.conn.commit()
        return cur.lastrowid

    async def set_support_notify(self, msg_id: int, chat_id: int, message_id: int) -> None:
        await self.conn.execute(
            "UPDATE support_messages SET notify_chat = ?, notify_msg = ? WHERE id = ?", (chat_id, message_id, msg_id)
        )
        await self.conn.commit()

    async def ticket_by_notification(self, chat_id: int, message_id: int) -> Optional[int]:
        row = await self._one(
            "SELECT ticket_id FROM support_messages WHERE notify_chat = ? AND notify_msg = ?", (chat_id, message_id)
        )
        return row["ticket_id"] if row else None

    async def ticket_messages(self, ticket_id: int, limit: int = 12) -> list[aiosqlite.Row]:
        rows = await self._all(
            "SELECT * FROM support_messages WHERE ticket_id = ? AND direction IN ('user','admin') "
            "ORDER BY id DESC LIMIT ?", (ticket_id, limit)
        )
        return list(reversed(rows))

    async def list_tickets(self, offset: int, limit: int, status: str = "open"
                           ) -> tuple[list[aiosqlite.Row], int]:
        total = (await self._one("SELECT COUNT(*) AS n FROM support_tickets WHERE status = ?", (status,)))["n"]
        rows = await self._all(
            "SELECT * FROM support_tickets WHERE status = ? ORDER BY updated_at DESC LIMIT ? OFFSET ?",
            (status, limit, offset),
        )
        return rows, total

    # ------------------------------------------------------------------ #
    # Estadísticas (todas salen de la base)
    # ------------------------------------------------------------------ #
    async def stats(self) -> dict[str, Any]:
        now = int(time.time())
        by_method = await self._all(
            "SELECT method, COUNT(*) AS n, SUM(amount_usd) AS usd FROM payments WHERE status='confirmed' "
            "GROUP BY method ORDER BY usd DESC"
        )
        total = await self._one(
            "SELECT COUNT(*) AS n, COALESCE(SUM(amount_usd),0) AS usd FROM payments WHERE status='confirmed'"
        )
        users = (await self._one("SELECT COUNT(*) AS n FROM users WHERE ads_registered_at IS NOT NULL"))["n"]
        active_users = (await self._one(
            "SELECT COUNT(DISTINCT user_id) AS n FROM subscriptions WHERE status='active' AND expires_at > ?", (now,)
        ))["n"]
        subs_active = (await self._one(
            "SELECT COUNT(*) AS n FROM subscriptions WHERE status='active' AND expires_at > ?", (now,)
        ))["n"]
        subs_expired = (await self._one(
            "SELECT COUNT(*) AS n FROM subscriptions WHERE status='expired' OR (status='active' AND expires_at <= ?)",
            (now,),
        ))["n"]
        renewals = (await self._one(
            "SELECT COUNT(*) AS n FROM payments WHERE status='confirmed' AND renew_subscription_id IS NOT NULL"
        ))["n"]
        camps = (await self._one("SELECT COUNT(*) AS n FROM campaigns WHERE state = 'active'"))["n"]
        pubs = await self._one("SELECT COALESCE(SUM(ok),0) AS ok, COUNT(*) - COALESCE(SUM(ok),0) AS fail "
                               "FROM publication_logs")
        pending_ads = (await self._one("SELECT COUNT(*) AS n FROM advertisements WHERE status='pending'"))["n"]
        open_tickets = (await self._one("SELECT COUNT(*) AS n FROM support_tickets WHERE status='open'"))["n"]
        return {
            "revenue_usd": total["usd"], "sales": total["n"], "by_method": [dict(r) for r in by_method],
            "users": users, "active_users": active_users, "subs_active": subs_active,
            "subs_expired": subs_expired, "renewals": renewals, "campaigns_active": camps,
            "pubs_ok": pubs["ok"], "pubs_fail": pubs["fail"], "pending_ads": pending_ads,
            "open_tickets": open_tickets,
        }
