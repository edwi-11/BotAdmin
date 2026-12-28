"""
services/channel_subs.py
Venta de accesos a canales: tablas propias (prefijo chs_), pedidos, verificación contra el
proveedor, entrega de invitaciones de un solo uso y vencimientos.

Independiente del sistema de publicidad: solo reutiliza payments/, ads_cfg y la conexión a la base.
`ChannelSubs` expone update_payment(), que es lo que los proveedores necesitan como "store".
"""
from __future__ import annotations

import asyncio
import html
import logging
import re
import secrets
import time
import unicodedata
from datetime import datetime

from telegram import InlineKeyboardButton as B, InlineKeyboardMarkup as K
from telegram.error import Forbidden, TelegramError

from payments import PaymentError, VerifyResult, build_providers
from payments import ton_client as tc

logger = logging.getLogger(__name__)
h = html.escape

LATE_GRACE = 86400          # se sigue verificando un pedido vencido (pago que llegó tarde)
REMINDERS = (3 * 86400, 86400, 3600)     # avisos: 3 días, 24 horas y 1 hora antes
MONTH = 30 * 86400
METHODS = ("stars", "paypal", "ton", "usdt")
KIND_LABEL = {"sale": "Suscripción al canal", "renew": "Renovación del canal",
              "trial": "Prueba de acceso", "sim": "Simulación (sin pago)"}
KIND_CODE = {"sale": "SUB", "renew": "REN", "trial": "PRUEBA", "sim": "SIM"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS chs_channels (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    deleted INTEGER NOT NULL DEFAULT 0,
    methods TEXT NOT NULL DEFAULT 'stars,paypal,ton,usdt',
    link_hours INTEGER NOT NULL DEFAULT 24,
    trial_active INTEGER NOT NULL DEFAULT 0,
    trial_usd REAL NOT NULL DEFAULT 0,
    trial_stars INTEGER NOT NULL DEFAULT 0,
    trial_secs INTEGER NOT NULL DEFAULT 86400
);
CREATE TABLE IF NOT EXISTS chs_plans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    secs INTEGER NOT NULL,
    usd REAL NOT NULL,
    stars INTEGER NOT NULL,
    deleted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS chs_orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_code TEXT NOT NULL UNIQUE,
    concept TEXT NOT NULL,
    kind TEXT NOT NULL,
    channel_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    username TEXT,
    plan_name TEXT NOT NULL,
    secs INTEGER NOT NULL,
    method TEXT NOT NULL,
    amount_native INTEGER NOT NULL,
    currency TEXT NOT NULL,
    destination TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    provider_ref TEXT,
    provider_order_id TEXT,
    invite_link TEXT,
    link_expires_at INTEGER,
    delivered INTEGER NOT NULL DEFAULT 0,
    sub_expires_at INTEGER,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    confirmed_at INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_chs_ref ON chs_orders (method, provider_ref)
    WHERE provider_ref IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_chs_orders ON chs_orders (status, channel_id);
CREATE TABLE IF NOT EXISTS chs_subs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    username TEXT,
    is_sim INTEGER NOT NULL DEFAULT 0,
    starts_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',     -- active | expired | revoked
    removed INTEGER NOT NULL DEFAULT 0,
    reminded INTEGER NOT NULL DEFAULT 0,
    UNIQUE (channel_id, user_id, is_sim)
);
CREATE TABLE IF NOT EXISTS chs_promo (
    key TEXT PRIMARY KEY,                      -- 'ads' o id del canal
    text TEXT NOT NULL DEFAULT '',             -- HTML (conserva el formato)
    media TEXT,
    file_id TEXT
);
CREATE TABLE IF NOT EXISTS chs_tutorials (
    method TEXT PRIMARY KEY,
    file_id TEXT NOT NULL,
    media TEXT NOT NULL DEFAULT 'video'
);
"""


def parse_duration(text: str) -> int:
    """'30', '30d' = días; '12h' = horas. Devuelve segundos."""
    m = re.fullmatch(r"\s*(\d{1,4})\s*([dh]?)\s*", text.lower())
    if not m or int(m[1]) <= 0:
        raise ValueError("Duración no válida. Usa por ejemplo 30d o 12h.")
    return int(m[1]) * (3600 if m[2] == "h" else 86400)


def fmt_secs(secs: int) -> str:
    return f"{secs // 86400} d" if secs % 86400 == 0 else f"{secs // 3600} h"


def fmt_left(secs: int) -> str:
    days, rest = divmod(max(secs, 60), 86400)
    hours, minutes = rest // 3600, rest % 3600 // 60
    parts = [(days, "día", "días"), (hours, "hora", "horas"), (0 if days else minutes, "minuto", "minutos")]
    return " y ".join(f"{n} {one if n == 1 else many}" for n, one, many in parts if n)


def reminder_level(left: int) -> int:
    """Cuántos umbrales de aviso ya se alcanzaron."""
    return sum(left <= t for t in REMINDERS)


def fmt_amount(amount: int, currency: str) -> str:
    if currency == "XTR":
        return f"{amount} ⭐"
    if currency == "USD":
        return f"{amount / 100:.2f} USD"
    if currency == "TON":
        return f"{amount / 1e9:.9f} TON"
    return f"{amount / 1e6:.6f} USDT"


def _slug(name: str) -> str:
    plain = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return re.sub(r"[^A-Za-z0-9]", "", plain).upper()[:12] or "CANAL"


class ChannelSubs:
    def __init__(self, app, db, cfg) -> None:
        self.app, self.db, self.cfg = app, db, cfg
        self.providers = build_providers()
        self._lock = asyncio.Lock()           # confirmación
        self._delivery = asyncio.Lock()       # entrega
        self._warned: set[str] = set()

    async def setup(self) -> None:
        await self.db.conn.executescript(SCHEMA)
        await self.db.conn.commit()

    # ---------------- base de datos ---------------- #
    async def one(self, sql: str, *args):
        cur = await self.db.conn.execute(sql, args)
        row = await cur.fetchone()
        return dict(row) if row else None

    async def all(self, sql: str, *args) -> list[dict]:
        cur = await self.db.conn.execute(sql, args)
        return [dict(r) for r in await cur.fetchall()]

    async def run(self, sql: str, *args):
        cur = await self.db.conn.execute(sql, args)
        await self.db.conn.commit()
        return cur

    async def update_payment(self, order_id: int, **fields) -> None:
        allowed = {"amount_native", "provider_order_id", "destination", "status"}
        cols = [k for k in fields if k in allowed]
        if cols:
            await self.run(f"UPDATE chs_orders SET {', '.join(c + '=?' for c in cols)} WHERE id=?",
                           *[fields[c] for c in cols], order_id)

    async def channel(self, cid: int):
        return await self.one("SELECT * FROM chs_channels WHERE id=? AND deleted=0", cid)

    async def channels(self) -> list[dict]:
        return await self.all("SELECT * FROM chs_channels WHERE deleted=0 ORDER BY name")

    async def plans(self, cid: int) -> list[dict]:
        return await self.all("SELECT * FROM chs_plans WHERE channel_id=? AND deleted=0 ORDER BY secs", cid)

    def channel_methods(self, ch: dict, usd: float, stars: int) -> list[str]:
        enabled = ch["methods"].split(",")
        return [m for m in METHODS if m in enabled and self.providers[m].available(self.cfg)
                and (stars > 0 if m == "stars" else usd > 0)]

    async def trial_used(self, cid: int, user_id: int) -> bool:
        return bool(await self.one(
            "SELECT 1 x FROM chs_orders WHERE channel_id=? AND user_id=? AND kind='trial' AND status='confirmed'",
            cid, user_id))

    # ---------------- avisos y permisos ---------------- #
    async def notify_admins(self, text: str) -> None:
        for admin in self.cfg.admin_ids:
            try:
                await self.app.bot.send_message(admin, text, parse_mode="HTML")
            except TelegramError:
                pass

    async def _warn_once(self, key: str, text: str) -> None:
        if key not in self._warned:
            self._warned.add(key)
            await self.notify_admins(text)

    async def permissions_problem(self, chat_id: int) -> str:
        """Cadena vacía si el bot puede invitar y retirar miembros."""
        try:
            m = await self.app.bot.get_chat_member(chat_id, self.app.bot.id)
        except TelegramError as exc:
            return f"No puedo acceder al canal ({exc})."
        if m.status != "administrator":
            return "El bot no es administrador del canal."
        missing = []
        if not m.can_invite_users:
            missing.append("invitar usuarios")
        if not m.can_restrict_members:
            missing.append("expulsar usuarios")
        return f"Faltan permisos: {', '.join(missing)}." if missing else ""

    # ---------------- pedidos ---------------- #
    async def create_order(self, ch: dict, user, plan: dict | None, method: str) -> dict:
        """plan=None → prueba. method='simulado' → prueba interna del admin, sin dinero."""
        now = int(time.time())
        if plan is None:
            if method != "simulado":
                if not ch["trial_active"]:
                    raise PaymentError("La prueba no está disponible.")
                if await self.trial_used(ch["id"], user.id):
                    raise PaymentError("Ya usaste la prueba de este canal.")
            plan = {"name": "Prueba", "secs": ch["trial_secs"], "usd": ch["trial_usd"], "stars": ch["trial_stars"]}
            kind = "trial"
        else:
            sub = await self.one("SELECT 1 x FROM chs_subs WHERE channel_id=? AND user_id=? AND is_sim=0",
                                 ch["id"], user.id)
            kind = "renew" if sub else "sale"

        if method == "simulado":
            if user.id not in self.cfg.admin_ids:
                raise PaymentError("Solo administradores.")
            kind, amount, currency, destination = "sim", 0, "SIM", None
        else:
            if method not in self.channel_methods(ch, plan["usd"], plan["stars"]):
                raise PaymentError("Método de pago no disponible.")
            pending = await self.one("SELECT COUNT(*) n FROM chs_orders WHERE user_id=? AND status='pending' "
                                     "AND expires_at>?", user.id, now)
            if pending["n"] >= 8:
                raise PaymentError("Tienes demasiados pedidos pendientes. Paga uno o espera a que venzan.")
            quote = await self.providers[method].quote(plan["usd"], plan["stars"], self.cfg)
            amount, currency, destination = quote.amount_native, quote.currency, quote.destination

        code = f"{KIND_CODE[kind]}-{_slug(ch['name'])}-{user.id}-{secrets.token_hex(3).upper()}"
        concept = f"{KIND_LABEL[kind]}: {ch['name'][:40]} · usuario {user.id} · {code}"
        cur = await self.run(
            "INSERT INTO chs_orders (order_code, concept, kind, channel_id, user_id, username, plan_name, secs, "
            "method, amount_native, currency, destination, created_at, expires_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            code, concept, kind, ch["id"], user.id, user.username or user.first_name or "", plan["name"],
            plan["secs"], method, amount, currency, destination, now, now + self.cfg.order_ttl_minutes * 60)
        return await self.one("SELECT * FROM chs_orders WHERE id=?", cur.lastrowid)

    # ---------------- verificación y confirmación ---------------- #
    async def verify(self, order: dict) -> VerifyResult:
        method = order["method"]
        if method in ("ton", "usdt"):
            # Aquí el comentario es OBLIGATORIO y exacto (la wallet se comparte con publicidad).
            cfg = self.cfg
            events = await tc.fetch_events(cfg)
            incoming = (tc.incoming_ton(events, order["destination"]) if method == "ton"
                        else tc.incoming_usdt(events, order["destination"], cfg.usdt_jetton_master))
            for inc in incoming:
                if (inc.comment == order["order_code"] and inc.amount == order["amount_native"]
                        and inc.timestamp >= order["created_at"] - 120):
                    return VerifyResult("confirmed", provider_ref=inc.ref)
            return VerifyResult("pending")
        if method == "paypal":
            return await self.providers[method].verify(order, self.cfg, self)
        return VerifyResult("pending", detail="Se confirma automáticamente al pagar en Telegram.")

    async def check_order(self, order: dict) -> str:
        """Verifica contra el proveedor y entrega. Devuelve un texto para el usuario."""
        if order["status"] == "confirmed":
            if order["delivered"] != 1:
                await self.deliver(order["id"])
            return "Este pago ya está confirmado."
        if order["status"] not in ("pending", "expired"):
            return "Este pedido ya no es válido."
        try:
            res = await self.verify(order)
        except Exception:
            logger.exception("Error verificando %s", order["order_code"])
            return "No pude consultar al proveedor. Intenta en unos minutos."
        if res.status == "confirmed":
            ok = await self.confirm(order["id"], res.provider_ref)
            return "✅ Pago verificado." if ok else "Ese pago ya fue procesado."
        if res.status == "failed":
            await self.run("UPDATE chs_orders SET status='failed' WHERE id=? AND status!='confirmed'", order["id"])
            return res.detail or "El pago no es válido."
        return "Aún no veo el pago. " + (res.detail or "")

    async def confirm(self, order_id: int, provider_ref: str) -> bool:
        """Idempotente: un pedido y una transacción solo se confirman una vez."""
        now = int(time.time())
        async with self._lock:
            o = await self.one("SELECT * FROM chs_orders WHERE id=?", order_id)
            if not o or o["status"] == "confirmed" or not provider_ref:
                return False
            if await self.one("SELECT 1 x FROM chs_orders WHERE method=? AND provider_ref=?",
                              o["method"], provider_ref):
                return False
            is_sim = int(o["kind"] == "sim")
            sub = await self.one("SELECT * FROM chs_subs WHERE channel_id=? AND user_id=? AND is_sim=?",
                                 o["channel_id"], o["user_id"], is_sim)
            base = sub["expires_at"] if sub and sub["status"] == "active" and sub["expires_at"] > now else now
            until = base + o["secs"]
            conn = self.db.conn
            await conn.execute("UPDATE chs_orders SET status='confirmed', provider_ref=?, confirmed_at=?, "
                               "sub_expires_at=? WHERE id=?", (provider_ref, now, until, order_id))
            await conn.execute(
                "INSERT INTO chs_subs (channel_id, user_id, username, is_sim, starts_at, expires_at, reminded) "
                "VALUES (?,?,?,?,?,?,?) ON CONFLICT (channel_id, user_id, is_sim) DO UPDATE SET "
                "username=excluded.username, expires_at=excluded.expires_at, status='active', removed=0, reminded=excluded.reminded",
                (o["channel_id"], o["user_id"], o["username"], is_sim, now, until, reminder_level(until - now)))
            await conn.commit()
        await self.deliver(order_id)
        return True

    # ---------------- entrega ---------------- #
    async def revoke_link(self, chat_id: int, link: str | None) -> None:
        if link:
            try:
                await self.app.bot.revoke_chat_invite_link(chat_id, link)
            except TelegramError:
                pass

    async def deliver(self, order_id: int) -> None:
        async with self._delivery:
            o = await self.one("SELECT * FROM chs_orders WHERE id=?", order_id)
            if not o or o["status"] != "confirmed" or o["delivered"] == 1:
                return
            ch = await self.one("SELECT * FROM chs_channels WHERE id=?", o["channel_id"])
            sub = await self.one("SELECT * FROM chs_subs WHERE channel_id=? AND user_id=? AND is_sim=?",
                                 o["channel_id"], o["user_id"], int(o["kind"] == "sim"))
            now = int(time.time())
            if not ch or not sub or sub["status"] != "active" or sub["expires_at"] <= now:
                await self.run("UPDATE chs_orders SET delivered=1 WHERE id=?", order_id)
                return
            bot = self.app.bot
            head = (f"✅ <b>{h(KIND_LABEL[o['kind']])}: {h(ch['name'])}</b>\n"
                    f"Tendrás acceso hasta el <b>{self.fmt_exact(sub['expires_at'])}</b>\nReferencia: <code>{o['order_code']}</code>")
            try:
                member = await bot.get_chat_member(ch["chat_id"], o["user_id"])
                inside = member.status in ("member", "administrator", "creator") or (
                    member.status == "restricted" and member.is_member)
            except TelegramError:
                inside = False
            link = None
            try:
                await self.revoke_link(ch["chat_id"], o["invite_link"])
                await bot.unban_chat_member(ch["chat_id"], o["user_id"], only_if_banned=True)
                until = min(now + ch["link_hours"] * 3600, max(sub["expires_at"], now + 600))
                invite = await bot.create_chat_invite_link(
                    ch["chat_id"], member_limit=1, expire_date=until, name=o["order_code"][:32])
                link = invite.invite_link
                await self.run("UPDATE chs_orders SET invite_link=?, link_expires_at=? WHERE id=?",
                               link, until, order_id)
                head += (f"\n\nTu enlace personal de un solo uso (vence el {self.fmt_exact(until)}). "
                         "No lo compartas.")
                if inside:
                    head += "\nSi sigues dentro del canal no necesitas usarlo: tu tiempo ya quedó sumado."
                markup = K([[B("🔓 Entrar al canal", url=link)]])
                await bot.send_message(o["user_id"], head, parse_mode="HTML", reply_markup=markup)
            except Forbidden as exc:
                # El usuario bloqueó el bot: sin reintento automático (puede usar «Verificar pago»).
                await self.revoke_link(ch["chat_id"], link)
                await self.run("UPDATE chs_orders SET delivered=2 WHERE id=?", order_id)
                await self._warn_once(f"d{order_id}", f"⚠️ No pude entregar <code>{o['order_code']}</code>: {h(str(exc))}")
                return
            except TelegramError as exc:
                await self._warn_once(f"d{order_id}", f"⚠️ Entrega pendiente de <code>{o['order_code']}</code> "
                                      f"en {h(ch['name'])}: {h(str(exc))}. Reintentaré.")
                return
            await self.run("UPDATE chs_orders SET delivered=1 WHERE id=?", order_id)

    # ---------------- vencimientos ---------------- #
    async def remove_access(self, sub: dict) -> str | None:
        """Expulsa sin dejar baneo (ban + unban). Devuelve "removed", "kept" (admin u otro acceso) o None si falló."""
        ch = await self.one("SELECT * FROM chs_channels WHERE id=?", sub["channel_id"])
        if not ch:
            return "kept"
        for o in await self.all("SELECT invite_link FROM chs_orders WHERE channel_id=? AND user_id=? "
                                "AND invite_link IS NOT NULL AND link_expires_at>?",
                                sub["channel_id"], sub["user_id"], int(time.time())):
            await self.revoke_link(ch["chat_id"], o["invite_link"])
        other = await self.one(
            "SELECT 1 x FROM chs_subs s JOIN chs_channels c ON c.id=s.channel_id WHERE c.chat_id=? AND s.user_id=? "
            "AND s.id!=? AND s.status='active' AND s.expires_at>?",
            ch["chat_id"], sub["user_id"], sub["id"], int(time.time()))
        if other:
            return "kept"
        try:
            member = await self.app.bot.get_chat_member(ch["chat_id"], sub["user_id"])
            if member.status in ("administrator", "creator"):
                return "kept"
            await self.app.bot.ban_chat_member(ch["chat_id"], sub["user_id"])
            await self.app.bot.unban_chat_member(ch["chat_id"], sub["user_id"], only_if_banned=True)
            return "removed"
        except TelegramError as exc:
            await self._warn_once(f"r{sub['id']}", f"⚠️ No pude retirar a <code>{sub['user_id']}</code> de "
                                  f"{h(ch['name'])}: {h(str(exc))}. Reintentaré.")
            return None

    async def revoke_sub(self, sub_id: int) -> bool:
        await self.run("UPDATE chs_subs SET status='revoked', removed=0 WHERE id=?", sub_id)
        sub = await self.one("SELECT * FROM chs_subs WHERE id=?", sub_id)
        ok = bool(await self.remove_access(sub))
        if ok:
            await self.run("UPDATE chs_subs SET removed=1 WHERE id=?", sub_id)
        return ok

    def renew_button(self, cid: int) -> K:
        return K([[B("🔄 Renovar", callback_data=f"chs:ch:{cid}")]])

    async def tick(self, _context=None) -> None:
        now = int(time.time())
        await self.run("UPDATE chs_orders SET status='expired' WHERE status='pending' AND expires_at<?",
                       now - LATE_GRACE)
        for o in await self.all("SELECT * FROM chs_orders WHERE status='pending' AND method IN ('paypal','ton','usdt')"):
            await self.check_order(o)
        for o in await self.all("SELECT id FROM chs_orders WHERE status='confirmed' AND delivered=0"):
            await self.deliver(o["id"])
        for row in await self.all("SELECT id FROM chs_subs WHERE (status='active' AND expires_at<=?) "
                                  "OR (status!='active' AND removed=0)", now):
            await self.expire(row["id"])
        for s in await self.all("SELECT s.*, c.name FROM chs_subs s JOIN chs_channels c ON c.id=s.channel_id "
                                "WHERE s.status='active' AND s.expires_at>? AND s.expires_at<=?",
                                now, now + REMINDERS[0]):
            left = s["expires_at"] - int(time.time())
            level = reminder_level(left)
            if level <= s["reminded"]:
                continue
            try:
                await self.app.bot.send_message(
                    s["user_id"], f"⏰ Te quedan {fmt_left(left)} de acceso a {s['name']}.\n"
                    f"Vence el {self.fmt_exact(s['expires_at'])}.\n\n"
                    "Si renuevas antes, el nuevo período se suma al que te queda.",
                    reply_markup=self.renew_button(s["channel_id"]))
            except Forbidden:
                pass
            except TelegramError:
                continue                    # fallo temporal: se reintenta en el próximo ciclo
            await self.run("UPDATE chs_subs SET reminded=? WHERE id=?", level, s["id"])

    async def expire(self, sub_id: int) -> None:
        # El candado de entrega evita expulsar justo cuando se entrega una renovación.
        async with self._delivery:
            s = await self.one("SELECT * FROM chs_subs WHERE id=?", sub_id)     # relectura: pudo renovar
            if not s or (s["status"] == "active" and s["expires_at"] > time.time()):
                return
            await self.run("UPDATE chs_subs SET status='expired' WHERE id=? AND status='active'", sub_id)
            result = await self.remove_access(s)
            if result is None:
                return
            await self.run("UPDATE chs_subs SET removed=1 WHERE id=?", sub_id)
            current = await self.one("SELECT s.status, c.name FROM chs_subs s JOIN chs_channels c "
                                     "ON c.id=s.channel_id WHERE s.id=?", sub_id)
            if not current or current["status"] != "expired":
                return
            text = f"⏹ Tu suscripción a {current['name']} terminó."
            if result == "removed":
                text += " Fuiste retirado del canal."
            try:
                await self.app.bot.send_message(
                    s["user_id"], text + "\nPuedes renovarla y volver a entrar cuando quieras.",
                    reply_markup=self.renew_button(s["channel_id"]))
            except TelegramError:
                pass

    def fmt_dt(self, ts: int) -> str:
        return datetime.fromtimestamp(ts, self.cfg.tz).strftime("%d/%m/%Y %H:%M")

    def fmt_exact(self, ts: int) -> str:
        d = datetime.fromtimestamp(ts, self.cfg.tz)
        return f"{d:%d/%m/%Y} a las {d:%H:%M:%S} (hora de {self.cfg.tz.key})"
