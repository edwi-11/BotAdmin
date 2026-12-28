"""
handlers/channel_subs.py
Suscripciones a canales en el bot de ventas: compra (deep link /start canal_ID), /link, /tutorial,
/tuto, /prueba y el panel administrativo /panelcanales. Callbacks con prefijo "chs:".
Los handlers van en grupos negativos para no tocar el sistema de publicidad.
"""
from __future__ import annotations

import html
import logging
import re
import time

from telegram import InlineKeyboardButton as B, InlineKeyboardMarkup as K, LabeledPrice, Update
from telegram.constants import ChatType
from telegram.error import BadRequest, TelegramError
from telegram.ext import (
    ApplicationHandlerStop, CallbackQueryHandler, ChatMemberHandler, CommandHandler, ContextTypes,
    MessageHandler, PreCheckoutQueryHandler, filters,
)

from ads_config import ads_cfg
from payments import PaymentError
from services.channel_subs import (
    KIND_LABEL, METHODS, MONTH, ChannelSubs, fmt_amount, fmt_secs, parse_duration,
)

logger = logging.getLogger(__name__)
h = html.escape
PAGE = 8
STATE = "chs_input"
ADS_STATES = ("ad_draft", "ad_support", "adm_input", "sup_reply")
DISCOUNTS = {2: 10.0, 3: 15.0}       # % sugerido; editable desde el panel
DRAFT = "chs_draft"
NAMES = {"paypal": "💳 PayPal", "ton": "💎 Gram (TON)", "usdt": "🟢 USDT (TON)", "stars": "⭐ Stars"}


def _svc(context) -> ChannelSubs:
    return context.application.bot_data["chs"]


def _is_admin(update: Update) -> bool:
    return update.effective_user is not None and update.effective_user.id in ads_cfg.admin_ids


async def _show(update: Update, text: str, rows: list | None = None) -> None:
    kb = K(rows) if rows else None
    q = update.callback_query
    if q is not None:
        try:
            await q.edit_message_text(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
            return
        except BadRequest as exc:
            if "not modified" in str(exc).lower():
                return
    await update.effective_chat.send_message(text, parse_mode="HTML", reply_markup=kb,
                                             disable_web_page_preview=True)


def _back(data: str = "chs:a:home") -> list:
    return [B("⬅️ Volver", callback_data=data)]


# ------------------------------------------------------------------ precios 1, 2 y 3 meses
def _off(total: float, monthly: float, months: float) -> float:
    return round((1 - total / (monthly * months)) * 100, 1) if monthly else 0.0


def _saving(base: dict | None, plan: dict) -> str:
    if not base or plan["secs"] <= MONTH:
        return ""
    key = "usd" if base["usd"] else "stars"
    off = _off(plan[key], base[key], plan["secs"] / MONTH)
    return f" (-{off:g}%)" if off >= 1 else ""


def _suggest(usd: float, stars: int, months: int, off: float) -> tuple[float, int]:
    factor = months * (1 - off / 100)
    return round(usd * factor, 2), round(stars * factor)


def _new_draft(cid: int, usd: float, stars: int, discounts: dict | None = None) -> dict:
    off = discounts or DISCOUNTS
    return {"cid": cid, "prices": {1: (usd, stars), **{m: _suggest(usd, stars, m, off[m]) for m in (2, 3)}}}


async def _draft_panel(update, context) -> None:
    d = context.user_data[DRAFT]
    cid, prices = d["cid"], d["prices"]
    usd1, stars1 = prices[1]
    lines = []
    for m, (usd, stars) in prices.items():
        line = f"<b>{m} {'mes' if m == 1 else 'meses'}</b>: {usd:g} USD / {stars} ⭐"
        if m > 1:
            line += (f"  (descuento: {_off(usd, usd1, m):g}% USD)" if usd1
                     else f"  (descuento: {_off(stars, stars1, m):g}% ⭐)")
        lines.append(line)
    await _show(update, "💰 <b>Precios sugeridos</b> (aún sin guardar)\n\n" + "\n".join(lines), [
        [B("✅ Guardar los 3 planes", callback_data=f"chs:a:pksave:{cid}")],
        [B("✏️ Descuentos", callback_data=f"chs:a:pkd:{cid}")],
        [B(f"✏️ {m} {'mes' if m == 1 else 'meses'}", callback_data=f"chs:a:pk{m}:{cid}") for m in (1, 2, 3)],
        _back(f"chs:a:plans:{cid}")])


async def _save_draft(svc, draft: dict) -> None:
    cid = draft["cid"]
    existing = await svc.plans(cid)
    for m, (usd, stars) in draft["prices"].items():
        name = f"{m} {'mes' if m == 1 else 'meses'}"
        old = next((p for p in existing if p["secs"] == m * MONTH), None)
        if old:
            await svc.run("UPDATE chs_plans SET name=?, usd=?, stars=? WHERE id=?", name, usd, stars, old["id"])
        else:
            await svc.run("INSERT INTO chs_plans (channel_id, name, secs, usd, stars) VALUES (?,?,?,?,?)",
                          cid, name, m * MONTH, usd, stars)


# ------------------------------------------------------------------ descripción y multimedia
async def send_promo(context, chat_id: int, key: str) -> bool:
    """Envía la presentación configurada. False si no hay ninguna."""
    promo = await _svc(context).one("SELECT * FROM chs_promo WHERE key=?", key)
    if not promo or not (promo["text"] or promo["file_id"]):
        return False
    text, media = promo["text"], promo["media"]
    try:
        if not media:
            await context.bot.send_message(chat_id, text, parse_mode="HTML")
            return True
        send = getattr(context.bot, f"send_{media}")          # photo | video | animation | document
        fits = len(html.unescape(re.sub(r"<[^>]+>", "", text)).encode("utf-16-le")) // 2 <= 1024
        await send(chat_id, promo["file_id"], caption=(text or None) if fits else None, parse_mode="HTML")
        if not fits:
            await context.bot.send_message(chat_id, text, parse_mode="HTML")
        return True
    except TelegramError:
        logger.exception("No pude enviar la presentación %s", key)
        return False


async def _promo_panel(update, context, key: str) -> None:
    promo = await _svc(context).one("SELECT * FROM chs_promo WHERE key=?", key) or {}
    title = "publicidad" if key == "ads" else "este canal"
    rows = [[B("✏️ Cambiar", callback_data=f"chs:a:prset:{key}"),
             B("👁 Vista previa", callback_data=f"chs:a:prv:{key}")],
            [B("🗑 Quitar texto", callback_data=f"chs:a:prdt:{key}"),
             B("🗑 Quitar multimedia", callback_data=f"chs:a:prdm:{key}")],
            _back("adm:home" if key == "ads" else f"chs:a:c:{key}")]
    await _show(update, f"🖼 <b>Presentación de {title}</b>\n\n"
                        f"Descripción: {'✅' if promo.get('text') else 'sin definir'}\n"
                        f"Multimedia: {'✅' if promo.get('file_id') else 'sin definir'}", rows)


async def _save_promo(svc, key: str, msg) -> None:
    media = file_id = None
    if msg.photo:
        media, file_id = "photo", msg.photo[-1].file_id
    else:
        for kind in ("animation", "video", "document"):
            if getattr(msg, kind):
                media, file_id = kind, getattr(msg, kind).file_id
                break
    text = (msg.text_html if msg.text else msg.caption_html if msg.caption else "") or ""
    if not text and not file_id:
        raise ValueError("Envía texto, foto, video, GIF o archivo.")
    await svc.run("INSERT OR IGNORE INTO chs_promo (key) VALUES (?)", key)
    if text:
        await svc.run("UPDATE chs_promo SET text=? WHERE key=?", text, key)
    if file_id:
        await svc.run("UPDATE chs_promo SET media=?, file_id=? WHERE key=?", media, file_id, key)


# ------------------------------------------------------------------ compra
async def show_channel(update, context, cid: int, promo: bool = False) -> None:
    svc = _svc(context)
    ch = await svc.channel(cid)
    if not ch or not ch["active"]:
        await _show(update, "Este canal no está disponible.")
        return
    plans = await svc.plans(cid)
    base = next((p for p in plans if p["secs"] == MONTH), None)
    rows = [[B(f"{p['name']} · {p['usd']:g} USD / {p['stars']} ⭐{_saving(base, p)}",
               callback_data=f"chs:pl:{cid}:{p['id']}")] for p in plans]
    if ch["trial_active"] and not await svc.trial_used(cid, update.effective_user.id):
        rows.append([B(f"🧪 Prueba · {fmt_secs(ch['trial_secs'])}", callback_data=f"chs:pl:{cid}:t")])
    text = f"🔐 <b>{h(ch['name'])}</b>\n\n" + ("Elige un plan:" if rows else "Aún no hay planes disponibles.")
    if promo and await send_promo(context, update.effective_chat.id, str(cid)):
        await update.effective_chat.send_message(text, parse_mode="HTML", reply_markup=K(rows) if rows else None)
        return
    await _show(update, text, rows)


async def show_methods(update, context, cid: int, pid: str) -> None:
    svc = _svc(context)
    ch = await svc.channel(cid)
    if not ch or not ch["active"]:
        return await show_channel(update, context, cid)
    if pid == "t":
        name, secs, usd, stars = "Prueba", ch["trial_secs"], ch["trial_usd"], ch["trial_stars"]
    else:
        plan = next((p for p in await svc.plans(cid) if p["id"] == int(pid)), None)
        if not plan:
            return await show_channel(update, context, cid)
        name, secs, usd, stars = plan["name"], plan["secs"], plan["usd"], plan["stars"]
    rows = [[B(NAMES[m], callback_data=f"chs:pay:{cid}:{pid}:{m}")] for m in svc.channel_methods(ch, usd, stars)]
    rows.append(_back(f"chs:bk:{cid}"))
    await _show(update, f"<b>{h(ch['name'])}</b> — {h(name)} ({fmt_secs(secs)})\n"
                        f"Precio: {usd:g} USD / {stars} ⭐\n\nMétodo de pago:", rows)


async def pay(update, context, cid: int, pid: str, method: str) -> None:
    svc, user = _svc(context), update.effective_user
    ch = await svc.channel(cid)
    if not ch or not ch["active"]:
        return await show_channel(update, context, cid)
    plan = None
    if pid != "t":
        plan = next((p for p in await svc.plans(cid) if p["id"] == int(pid)), None)
        if plan is None:
            return await show_channel(update, context, cid)
    problem = await svc.permissions_problem(ch["chat_id"])
    if problem:
        await svc.notify_admins(f"⚠️ Venta bloqueada en {h(ch['name'])}: {h(problem)}")
        await _show(update, "Este canal no puede vender accesos ahora. Intenta más tarde.")
        return
    try:
        order = await svc.create_order(ch, user, plan, method)
        if method == "stars":
            title = f"{KIND_LABEL[order['kind']]}: {ch['name']}"[:32]
            await context.bot.send_invoice(
                chat_id=update.effective_chat.id, title=title, description=order["concept"][:255],
                payload="chs:" + order["order_code"], provider_token="", currency="XTR",
                prices=[LabeledPrice(label=title, amount=order["amount_native"])])
            return
        prepared = await svc.providers[method].prepare(order, svc.cfg, svc, context.bot)
    except PaymentError as exc:
        await _show(update, f"❌ {h(str(exc))}", [_back(f"chs:bk:{cid}")])
        return
    rows = [[B(label, url=url)] for label, url in prepared.buttons]
    rows.append([B("🔄 Verificar pago", callback_data=f"chs:v:{order['id']}")])
    await _show(update, f"<b>{h(order['concept'])}</b>\n\n{prepared.text}", rows)


async def precheckout(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q, svc = update.pre_checkout_query, _svc(context)
    o = await svc.one("SELECT * FROM chs_orders WHERE order_code=?", q.invoice_payload[4:])
    ok = bool(o and o["method"] == "stars" and o["status"] == "pending" and o["user_id"] == q.from_user.id
              and q.currency == "XTR" and q.total_amount == o["amount_native"] and o["expires_at"] > time.time())
    if ok:
        ch = await svc.channel(o["channel_id"])
        ok = bool(ch and ch["active"]) and not await svc.permissions_problem(ch["chat_id"])
        if ok and o["kind"] == "trial":
            ok = not await svc.trial_used(o["channel_id"], o["user_id"])
    await q.answer(ok=ok, error_message=None if ok else "Este pedido ya no es válido. Genera uno nuevo.")
    raise ApplicationHandlerStop


async def successful_payment(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    pay_info = update.effective_message.successful_payment
    if not pay_info.invoice_payload.startswith("chs:"):
        return  # publicidad u otro
    svc = _svc(context)
    o = await svc.one("SELECT * FROM chs_orders WHERE order_code=?", pay_info.invoice_payload[4:])
    if (not o or o["method"] != "stars" or o["user_id"] != update.effective_user.id
            or pay_info.currency != "XTR" or pay_info.total_amount != o["amount_native"]):
        await svc.notify_admins(f"⚠️ Pago Stars sin pedido válido: <code>{h(pay_info.invoice_payload)}</code> "
                                f"cargo <code>{h(pay_info.telegram_payment_charge_id)}</code>")
    else:
        await svc.confirm(o["id"], pay_info.telegram_payment_charge_id)
    raise ApplicationHandlerStop


async def on_join(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Si otra persona usa el enlace de un comprador, se la retira."""
    ev = update.chat_member
    if not ev.invite_link or ev.new_chat_member.status not in ("member", "restricted"):
        return
    svc = _svc(context)
    o = await svc.one("SELECT * FROM chs_orders WHERE order_code=? AND kind!='sim'", ev.invite_link.name or "")
    joined = ev.new_chat_member.user
    if not o or joined.id == o["user_id"] or joined.id in ads_cfg.admin_ids:
        return
    try:
        await context.bot.ban_chat_member(ev.chat.id, joined.id)
        await context.bot.unban_chat_member(ev.chat.id, joined.id, only_if_banned=True)
        # El comprador aún puede recibir un enlace nuevo.
        await svc.run("UPDATE chs_orders SET delivered=0 WHERE id=?", o["id"])
        await svc.notify_admins(f"⚠️ <code>{joined.id}</code> usó el enlace de <code>{o['user_id']}</code> y fue retirado.")
    except TelegramError:
        logger.exception("No pude retirar a %s", joined.id)


# ------------------------------------------------------------------ comandos
async def start_deeplink(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_chat.type == ChatType.PRIVATE:
        arg = (context.args or [""])[0].removeprefix("canal_")
        if arg.isdigit():
            context.user_data.pop(STATE, None)
            await show_channel(update, context, int(arg), promo=True)
    raise ApplicationHandlerStop


async def tutorial_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "¿Qué método quieres aprender a usar?",
        reply_markup=K([[B(NAMES[m], callback_data=f"chs:tut:{m}")] for m in ("paypal", "ton", "usdt", "stars")]))


async def _channel_list(update, context, action: str, title: str, extra: list | None = None) -> None:
    rows = [[B(("" if c["active"] else "⏸ ") + c["name"], callback_data=f"chs:a:{action}:{c['id']}")]
            for c in await _svc(context).channels()]
    await _show(update, title if rows else "No hay canales. Agrégalos en /panelcanales.", rows + (extra or []))


async def _home(update, context) -> None:
    await _channel_list(update, context, "c", "🛠 <b>Suscripciones a canales</b>", [
        [B("➕ Agregar canal", callback_data="chs:a:add")],
        [B("🖼 Descripción de publicidad", callback_data="chs:a:pr:ads")], [B("🎬 Tutoriales", callback_data="chs:a:tuto")]])


async def _tuto(update, context) -> None:
    have = {r["method"] for r in await _svc(context).all("SELECT method FROM chs_tutorials")}
    await _show(update, "🎬 <b>Videos tutoriales</b>\nElige un método para subir o reemplazar su video.",
                [[B(("✅ " if m in have else "▫️ ") + NAMES[m], callback_data=f"chs:a:tv:{m}")]
                 for m in ("paypal", "ton", "usdt", "stars")])


async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_admin(update) or update.effective_chat.type != ChatType.PRIVATE:
        return
    cmd = update.effective_message.text.split()[0].lstrip("/").split("@")[0].lower()
    if cmd == "link":
        await _channel_list(update, context, "lk", "🔗 ¿De qué canal quieres el enlace de compra?")
    elif cmd == "prueba":
        await _channel_list(update, context, "trial", "🧪 Elige el canal para configurar su prueba:")
    elif cmd == "tuto":
        await _tuto(update, context)
    else:
        await _home(update, context)


# ------------------------------------------------------------------ panel
async def _channel_panel(update, context, cid: int) -> None:
    svc = _svc(context)
    ch = await svc.channel(cid)
    if not ch:
        return await _home(update, context)
    enabled = ch["methods"].split(",")

    def cb(a):
        return f"chs:a:{a}:{cid}"

    rows = [
        [B("✏️ Nombre", callback_data=cb("name")), B("🆔 ID", callback_data=cb("chat"))],
        [B("📦 Planes", callback_data=cb("plans")), B("🧪 Prueba", callback_data=cb("trial"))],
        [B(("✅ " if m in enabled else "❌ ") + NAMES[m], callback_data=f"chs:a:m:{cid}:{m}") for m in METHODS[:2]],
        [B(("✅ " if m in enabled else "❌ ") + NAMES[m], callback_data=f"chs:a:m:{cid}:{m}") for m in METHODS[2:]],
        [B(f"⏱ Enlace: {ch['link_hours']} h", callback_data=cb("hours")),
         B("🔗 Link de compra", callback_data=cb("lk"))],
        [B("🖼 Descripción y multimedia", callback_data=f"chs:a:pr:{cid}")],
        [B("👥 Suscripciones", callback_data=f"chs:a:subs:{cid}:0"),
         B("🧾 Transacciones", callback_data=f"chs:a:tx:{cid}:0")],
        [B("📊 Estadísticas", callback_data=cb("st")), B("🔍 Permisos", callback_data=cb("perm"))],
        [B("⏸ Desactivar" if ch["active"] else "▶️ Activar", callback_data=cb("on")),
         B("🗑 Eliminar", callback_data=cb("del"))],
        _back(),
    ]
    await _show(update, f"<b>{h(ch['name'])}</b>\nID: <code>{ch['chat_id']}</code>", rows)


async def _trial_panel(update, context, cid: int) -> None:
    ch = await _svc(context).channel(cid)
    if not ch:
        return await _home(update, context)
    await _show(update, f"🧪 <b>Prueba de {h(ch['name'])}</b>\nEstado: {'activa' if ch['trial_active'] else 'inactiva'}\n"
                        f"Precio: {ch['trial_usd']:g} USD / {ch['trial_stars']} ⭐\nDuración: {fmt_secs(ch['trial_secs'])}",
                [[B("Desactivar" if ch["trial_active"] else "Activar", callback_data=f"chs:a:ton:{cid}")],
                 [B("✏️ Precio y duración", callback_data=f"chs:a:tset:{cid}")],
                 [B("🧪 Simular entrega (sin pago)", callback_data=f"chs:a:sim:{cid}")],
                 _back(f"chs:a:c:{cid}")])


async def _plans_panel(update, context, cid: int) -> None:
    rows = []
    for p in await _svc(context).plans(cid):
        rows.append([B(f"✏️ {p['name']} · {fmt_secs(p['secs'])} · {p['usd']:g} USD / {p['stars']}⭐",
                       callback_data=f"chs:a:pe:{cid}:{p['id']}"),
                     B("🗑", callback_data=f"chs:a:pd:{cid}:{p['id']}")])
    rows += [[B("💰 Precios de 1, 2 y 3 meses", callback_data=f"chs:a:pk:{cid}")],
             [B("➕ Plan personalizado", callback_data=f"chs:a:padd:{cid}")], _back(f"chs:a:c:{cid}")]
    await _show(update, "📦 <b>Planes</b>", rows)


def _pager(base: str, page: int, more: bool) -> list:
    row = [B("◀️", callback_data=f"{base}:{page - 1}")] if page else []
    if more:
        row.append(B("▶️", callback_data=f"{base}:{page + 1}"))
    return row


async def _subs_panel(update, context, cid: int, page: int) -> None:
    svc = _svc(context)
    subs = await svc.all("SELECT * FROM chs_subs WHERE channel_id=? ORDER BY (status='active') DESC, expires_at "
                         "LIMIT ? OFFSET ?", cid, PAGE + 1, page * PAGE)
    rows = [[B(f"{'🟢' if s['status'] == 'active' else '⚪'}{' SIM' if s['is_sim'] else ''} "
               f"{s['username'] or s['user_id']} · {svc.fmt_dt(s['expires_at'])}", callback_data=f"chs:a:s:{s['id']}")]
            for s in subs[:PAGE]]
    nav = _pager(f"chs:a:subs:{cid}", page, len(subs) > PAGE)
    await _show(update, "👥 <b>Compradores y suscripciones</b>" + ("" if rows else "\nSin registros."),
                rows + ([nav] if nav else []) + [_back(f"chs:a:c:{cid}")])


async def _sub_panel(update, context, sid: int) -> None:
    svc = _svc(context)
    s = await svc.one("SELECT * FROM chs_subs WHERE id=?", sid)
    if not s:
        return await _home(update, context)
    rows = []
    if s["status"] == "active":
        rows.append([B("+7 días", callback_data=f"chs:a:ext:{sid}:7"),
                     B("+30 días", callback_data=f"chs:a:ext:{sid}:30")])
        rows.append([B("⛔ Revocar acceso", callback_data=f"chs:a:rev:{sid}")])
    rows.append(_back(f"chs:a:subs:{s['channel_id']}:0"))
    await _show(update, f"Usuario: {h(s['username'] or '')} <code>{s['user_id']}</code>\nEstado: {s['status']}"
                        f"{' (simulación)' if s['is_sim'] else ''}\nVence: {svc.fmt_dt(s['expires_at'])}", rows)


async def _tx_panel(update, context, cid: int, page: int) -> None:
    svc = _svc(context)
    orders = await svc.all("SELECT * FROM chs_orders WHERE channel_id=? ORDER BY id DESC LIMIT ? OFFSET ?",
                           cid, PAGE + 1, page * PAGE)
    lines = []
    for o in orders[:PAGE]:
        amount = "sin pago" if o["kind"] == "sim" else fmt_amount(o["amount_native"], o["currency"])
        lines.append(f"<b>{o['status']}</b> · {svc.fmt_dt(o['created_at'])}\n{h(o['concept'])}\n"
                     f"{amount} · {o['method']}"
                     + (f"\nTx: <code>{h(o['provider_ref'])}</code>" if o["provider_ref"] else "")
                     + (f"\nVence: {svc.fmt_dt(o['sub_expires_at'])}" if o["sub_expires_at"] else ""))
    nav = _pager(f"chs:a:tx:{cid}", page, len(orders) > PAGE)
    await _show(update, "🧾 <b>Transacciones</b>\n\n" + ("\n\n".join(lines) or "Sin registros."),
                ([nav] if nav else []) + [_back(f"chs:a:c:{cid}")])


async def _stats(update, context, cid: int) -> None:
    svc = _svc(context)
    rows = await svc.all("SELECT CASE kind WHEN 'trial' THEN 'Pruebas' WHEN 'sim' THEN 'Simulaciones' ELSE 'Ventas' "
                         "END grp, currency, COUNT(*) n, SUM(amount_native) total FROM chs_orders "
                         "WHERE channel_id=? AND status='confirmed' GROUP BY grp, currency ORDER BY grp", cid)
    active = await svc.one("SELECT COUNT(*) n FROM chs_subs WHERE channel_id=? AND status='active' AND is_sim=0", cid)
    lines = [f"{r['grp']}: {r['n']}" + ("" if r["currency"] == "SIM" else f" · {fmt_amount(r['total'], r['currency'])}")
             for r in rows]
    await _show(update, f"📊 <b>Estadísticas</b>\nSuscriptores activos: {active['n']}\n\n"
                        + ("\n".join(lines) or "Sin ventas."), [_back(f"chs:a:c:{cid}")])


PROMPTS = {
    "promo": "Envía la descripción, una foto/video/GIF/archivo, o ambos en un solo mensaje (con pie de texto).",
    "pk": "Envía el precio de <b>1 mes</b> así:\n<code>10 | 500</code>\n(USD | Stars)",
    "pkd": "Envía los descuentos para 2 y 3 meses, por ejemplo:\n<code>10 | 15</code>",
    "pkm": "Envía el precio total de ese plan así:\n<code>18 | 900</code>\n(USD | Stars)",
    "add": "Envía el ID del canal (-100…) o reenvía un mensaje del canal. El bot debe ser administrador.",
    "name": "Envía el nuevo nombre del canal.",
    "chat": "Envía el nuevo ID (-100…) o reenvía un mensaje del canal.",
    "hours": "¿Cuántas horas debe durar el enlace de invitación? (1 a 720)",
    "padd": "Envía el plan así:\n<code>Nombre | 30d | 10 | 500</code>\n(duración | USD | Stars)",
    "pe": "Envía los nuevos datos:\n<code>Nombre | 30d | 10 | 500</code>\n(duración | USD | Stars)",
    "tset": "Envía así:\n<code>1 | 50 | 1d</code>\n(USD | Stars | duración)",
}


async def _ask(update, context, action: str, **data) -> None:
    for key in ADS_STATES:
        context.user_data.pop(key, None)
    context.user_data[STATE] = {"a": action, **data}
    text = PROMPTS.get(action, "Envía ahora el video tutorial.")
    await update.effective_chat.send_message(text, parse_mode="HTML",
                                             reply_markup=K([[B("Cancelar", callback_data="chs:a:home")]]))


async def admin_callback(update, context, parts: list[str]) -> None:
    svc = _svc(context)
    action, args = parts[0], parts[1:]
    context.user_data.pop(STATE, None)
    if action == "home":
        return await _home(update, context)
    if action == "tuto":
        return await _tuto(update, context)
    if action == "add":
        return await _ask(update, context, "add")
    if action == "tv":
        return await _ask(update, context, "tv", method=args[0])
    if action in ("s", "ext", "rev"):
        sid = int(args[0])
        if action == "ext":
            await svc.run("UPDATE chs_subs SET expires_at=expires_at+?, reminded=0 WHERE id=? AND status='active'",
                          int(args[1]) * 86400, sid)
        elif action == "rev" and not await svc.revoke_sub(sid):
            await update.effective_chat.send_message("Acceso revocado; no pude expulsarlo aún, reintentaré.")
        return await _sub_panel(update, context, sid)

    if action in ("pr", "prset", "prv", "prdt", "prdm"):
        key = args[0]
        if action == "prset":
            return await _ask(update, context, "promo", key=key)
        if action == "prv":
            if not await send_promo(context, update.effective_chat.id, key):
                await update.effective_chat.send_message("Todavía no hay nada que mostrar.")
            return
        if action == "prdt":
            await svc.run("UPDATE chs_promo SET text='' WHERE key=?", key)
        elif action == "prdm":
            await svc.run("UPDATE chs_promo SET media=NULL, file_id=NULL WHERE key=?", key)
        return await _promo_panel(update, context, key)

    cid = int(args[0])
    ch = await svc.channel(cid)
    if not ch:
        return await _home(update, context)
    if action in ("name", "chat", "hours", "padd", "tset"):
        return await _ask(update, context, action, cid=cid)
    if action == "pe":
        return await _ask(update, context, "pe", cid=cid, pid=int(args[1]))
    if action in ("pk", "pkd", "pk1", "pk2", "pk3", "pksave"):
        draft = context.user_data.get(DRAFT)
        if action == "pk" or not draft or draft["cid"] != cid:
            return await _ask(update, context, "pk", cid=cid)
        if action == "pkd":
            return await _ask(update, context, "pkd", cid=cid)
        if action == "pksave":
            await _save_draft(svc, draft)
            context.user_data.pop(DRAFT, None)
            return await _plans_panel(update, context, cid)
        return await _ask(update, context, "pkm", cid=cid, months=int(action[2]))
    if action == "pd":
        await svc.run("UPDATE chs_plans SET deleted=1 WHERE id=? AND channel_id=?", int(args[1]), cid)
        return await _plans_panel(update, context, cid)
    if action == "plans":
        return await _plans_panel(update, context, cid)
    if action == "trial":
        return await _trial_panel(update, context, cid)
    if action == "ton":
        if not ch["trial_active"] and not (ch["trial_usd"] > 0 or ch["trial_stars"] > 0):
            await update.effective_chat.send_message("Configura primero el precio de la prueba.")
        else:
            await svc.run("UPDATE chs_channels SET trial_active=1-trial_active WHERE id=?", cid)
        return await _trial_panel(update, context, cid)
    if action == "sim":
        problem = await svc.permissions_problem(ch["chat_id"])
        if problem:
            await update.effective_chat.send_message(problem)
            return
        order = await svc.create_order(ch, update.effective_user, None, "simulado")
        await svc.confirm(order["id"], "SIM:" + order["order_code"])
        return
    if action == "m":
        methods = set(ch["methods"].split(",")) ^ {args[1]}
        await svc.run("UPDATE chs_channels SET methods=? WHERE id=?",
                      ",".join(m for m in METHODS if m in methods), cid)
    elif action == "on":
        await svc.run("UPDATE chs_channels SET active=1-active WHERE id=?", cid)
    elif action == "del":
        return await _show(update, f"¿Eliminar <b>{h(ch['name'])}</b>? Los accesos vigentes se respetan hasta vencer.",
                           [[B("Sí, eliminar", callback_data=f"chs:a:delok:{cid}")], _back(f"chs:a:c:{cid}")])
    elif action == "delok":
        await svc.run("UPDATE chs_channels SET deleted=1, active=0 WHERE id=?", cid)
        return await _home(update, context)
    elif action == "lk":
        link = f"https://t.me/{context.bot.username}?start=canal_{cid}"
        return await _show(update, f"🔗 <b>{h(ch['name'])}</b>\n<code>{link}</code>", [_back(f"chs:a:c:{cid}")])
    elif action == "perm":
        problem = await svc.permissions_problem(ch["chat_id"])
        await update.effective_chat.send_message(problem or "✅ Permisos correctos.")
    elif action == "subs":
        return await _subs_panel(update, context, cid, int(args[1]))
    elif action == "tx":
        return await _tx_panel(update, context, cid, int(args[1]))
    elif action == "st":
        return await _stats(update, context, cid)
    await _channel_panel(update, context, cid)


async def callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q, svc = update.callback_query, _svc(context)
    parts = q.data.split(":")[1:]
    kind = parts[0]
    if kind == "a" and not _is_admin(update):
        await q.answer("Solo administradores.", show_alert=True)
        return
    if kind == "v":
        o = await svc.one("SELECT * FROM chs_orders WHERE id=? AND user_id=?", int(parts[1]), q.from_user.id)
        text = await svc.check_order(o) if o else "Pedido no encontrado."
        await q.answer(text[:190], show_alert=True)
        return
    await q.answer()
    if kind == "a":
        await admin_callback(update, context, parts[1:])
    elif kind == "ch":
        await show_channel(update, context, int(parts[1]), promo=True)
    elif kind == "bk":
        await show_channel(update, context, int(parts[1]))
    elif kind == "pl":
        await show_methods(update, context, int(parts[1]), parts[2])
    elif kind == "pay" and update.effective_chat.type == ChatType.PRIVATE:
        await pay(update, context, int(parts[1]), parts[2], parts[3])
    elif kind == "tut":
        video = await svc.one("SELECT * FROM chs_tutorials WHERE method=?", parts[1])
        if not video:
            await update.effective_chat.send_message("Este tutorial todavía no está disponible.")
        elif video["media"] == "document":
            await update.effective_chat.send_document(video["file_id"], caption=f"Tutorial: {NAMES[parts[1]]}")
        else:
            await update.effective_chat.send_video(video["file_id"], caption=f"Tutorial: {NAMES[parts[1]]}")


# ------------------------------------------------------------------ entradas del admin
async def _apply_input(update, context, st: dict) -> None:
    svc, msg = _svc(context), update.effective_message
    action, cid = st["a"], st.get("cid")
    text = (msg.text or "").strip()
    if action == "promo":
        await _save_promo(svc, st["key"], msg)
        await msg.reply_text("✅ Guardado.")
        return await _promo_panel(update, context, st["key"])
    if action == "tv":
        if msg.video:
            file_id, media = msg.video.file_id, "video"
        elif msg.document and (msg.document.mime_type or "").startswith("video/"):
            file_id, media = msg.document.file_id, "document"
        else:
            raise ValueError("Envía un video.")
        await svc.run("INSERT OR REPLACE INTO chs_tutorials (method, file_id, media) VALUES (?,?,?)",
                      st["method"], file_id, media)
        await msg.reply_text("✅ Tutorial guardado.")
        return await _tuto(update, context)
    if action in ("add", "chat"):
        origin = getattr(msg.forward_origin, "chat", None)
        if origin is None and not text.lstrip("-").isdigit():
            raise ValueError("Envía un ID numérico o reenvía un mensaje del canal.")
        chat_id = origin.id if origin else int(text)
        problem = await svc.permissions_problem(chat_id)
        if problem:
            raise ValueError(problem)
        chat = await context.bot.get_chat(chat_id)
        if chat.type not in (ChatType.CHANNEL, ChatType.SUPERGROUP):
            raise ValueError("Ese ID no es un canal.")
        if await svc.one("SELECT 1 x FROM chs_channels WHERE chat_id=? AND deleted=0 AND id!=?", chat_id, cid or 0):
            raise ValueError("Ese canal ya está configurado.")
        if action == "add":
            cur = await svc.run("INSERT INTO chs_channels (chat_id, name) VALUES (?,?)",
                                chat_id, (chat.title or str(chat_id))[:64])
            cid = cur.lastrowid
        else:
            await svc.run("UPDATE chs_channels SET chat_id=? WHERE id=?", chat_id, cid)
    elif action == "name":
        if not text:
            raise ValueError("El nombre no puede estar vacío.")
        await svc.run("UPDATE chs_channels SET name=? WHERE id=?", text[:64], cid)
    elif action == "hours":
        if not text.isdigit() or not 1 <= int(text) <= 720:
            raise ValueError("Envía un número entre 1 y 720.")
        await svc.run("UPDATE chs_channels SET link_hours=? WHERE id=?", int(text), cid)
    elif action in ("pk", "pkd", "pkm"):
        try:
            a, b = (float(f.strip().rstrip("%").replace(",", ".")) for f in text.split("|"))
        except ValueError:
            raise ValueError("Formato no válido. Usa dos números separados por |") from None
        draft = context.user_data.get(DRAFT)
        if action != "pk" and (not draft or draft["cid"] != cid):
            raise ValueError("El borrador ya no existe. Toca Cancelar y vuelve a empezar.")
        if action == "pkd":
            if not (0 <= a < 100 and 0 <= b < 100):
                raise ValueError("Los descuentos van de 0 a 99.")
            context.user_data[DRAFT] = _new_draft(cid, *draft["prices"][1], {2: a, 3: b})
        else:
            if not (0 <= a <= 100000 and 0 <= b <= 100000 and b == int(b) and (a or b)):
                raise ValueError("Revisa los precios (las Stars son enteras).")
            price = (round(a, 2), int(b))
            if action == "pk":
                context.user_data[DRAFT] = _new_draft(cid, *price)
            elif st["months"] == 1:
                context.user_data[DRAFT] = _new_draft(cid, *price)
            else:
                draft["prices"][st["months"]] = price
        return await _draft_panel(update, context)
    else:
        fields = [f.strip() for f in text.split("|")]
        try:
            if action == "tset":
                usd, stars, secs = float(fields[0].replace(",", ".")), int(fields[1]), parse_duration(fields[2])
                name = "Prueba"
            else:
                name, secs = fields[0][:32], parse_duration(fields[1])
                usd, stars = float(fields[2].replace(",", ".")), int(fields[3])
        except (IndexError, ValueError):
            raise ValueError("Formato no válido.") from None
        if not name or not 0 <= usd <= 100000 or not 0 <= stars <= 100000 or not (usd or stars):
            raise ValueError("Revisa los precios y el nombre.")
        if action == "tset":
            await svc.run("UPDATE chs_channels SET trial_usd=?, trial_stars=?, trial_secs=? WHERE id=?",
                          usd, stars, secs, cid)
            return await _trial_panel(update, context, cid)
        if action == "padd":
            await svc.run("INSERT INTO chs_plans (channel_id, name, secs, usd, stars) VALUES (?,?,?,?,?)",
                          cid, name, secs, usd, stars)
        else:
            await svc.run("UPDATE chs_plans SET name=?, secs=?, usd=?, stars=? WHERE id=? AND channel_id=?",
                          name, secs, usd, stars, st["pid"], cid)
        if secs == MONTH:       # cambió el precio de 1 mes: sugerir 2 y 3 meses
            context.user_data[DRAFT] = _new_draft(cid, usd, stars)
            return await _draft_panel(update, context)
        return await _plans_panel(update, context, cid)
    await _channel_panel(update, context, cid)


async def on_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    st = context.user_data.get(STATE)
    if not st or not _is_admin(update):
        return
    try:
        await _apply_input(update, context, st)
        context.user_data.pop(STATE, None)
    except (ValueError, TelegramError) as exc:
        await update.effective_message.reply_text(f"❌ {exc}")
    raise ApplicationHandlerStop


async def _clear_on_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data.pop(STATE, None)


async def _clear_on_other_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not (update.callback_query.data or "").startswith("chs:"):
        context.user_data.pop(STATE, None)


def register_channel_subs(app) -> None:
    private = filters.ChatType.PRIVATE
    app.add_handler(MessageHandler(filters.COMMAND, _clear_on_command), group=-2)
    app.add_handler(CallbackQueryHandler(_clear_on_other_button), group=-2)

    app.add_handler(CommandHandler("start", start_deeplink,
                                   filters=filters.Regex(r"^/start(@\w+)?\s+canal_\d+$")), group=-1)
    app.add_handler(CommandHandler("tutorial", tutorial_command, filters=private), group=-1)
    app.add_handler(CommandHandler(["link", "tuto", "prueba", "panelcanales"], admin_command), group=-1)
    app.add_handler(CallbackQueryHandler(callback, pattern=r"^chs:"), group=-1)
    app.add_handler(PreCheckoutQueryHandler(precheckout, pattern=r"^chs:"), group=-1)
    app.add_handler(MessageHandler(filters.SUCCESSFUL_PAYMENT, successful_payment), group=-1)
    app.add_handler(MessageHandler(private & ~filters.COMMAND & ~filters.StatusUpdate.ALL
                                   & ~filters.SUCCESSFUL_PAYMENT, on_input), group=-1)
    app.add_handler(ChatMemberHandler(on_join, ChatMemberHandler.CHAT_MEMBER), group=-1)


async def init_channel_subs(app, db) -> None:
    svc = ChannelSubs(app, db, ads_cfg)
    await svc.setup()
    app.bot_data["chs"] = svc
    app.job_queue.run_repeating(svc.tick, interval=45, first=10, name="chs_tick")
