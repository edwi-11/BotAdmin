"""
handlers/ads_admin.py
Panel administrativo de publicidad dentro de Telegram. Acceso EXCLUSIVO para ADMIN_IDS
(si no se define, los OWNER_IDS del bot). Comando: /panelads (también botón en /publicidad).

Secciones: estadísticas, clientes, pagos, suscripciones, campañas, comprobantes, soporte,
planes, configuración, suspender usuarios, pausar publicidad y aprobar anuncios.
Todas las cifras salen de consultas reales a la base de datos.
"""
from __future__ import annotations

import html
import logging
from typing import Optional

from telegram import InlineKeyboardButton as B, InlineKeyboardMarkup as K, Update
from telegram.constants import ChatType
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

from handlers.recurring import _send_content
from services.ads_subscriptions import AdsService, fmt_dt, fmt_interval, format_amount
from utils.callbacks import safe_callback

logger = logging.getLogger(__name__)
h = html.escape
PER = 8
STATUS_ICON = {"pending": "⏳", "processing": "🔄", "confirmed": "✅", "rejected": "❌", "refunded": "↩️"}
CAMP_ICON = {"idle": "○", "active": "▶️", "paused": "⏸", "paused_admin": "⏸🛠", "expired": "⏹"}
AD_STATUS = {"draft": "✏️ borrador", "pending": "⏳ pendiente", "approved": "✅ aprobado", "rejected": "❌ rechazado"}
SETTING_LABELS = {
    "premium_usd": ("Precio del premium (USD)", float),
    "premium_stars": ("Precio del premium (Stars)", int),
    "premium_interval": ("Frecuencia premium (minutos)", int),
    "free_min_interval": ("Frecuencia gratuita mínima (minutos)", int),
    "reminder_days": ("Días de aviso antes del vencimiento", int),
}
TOGGLES = {
    "require_approval": "Aprobar anuncios antes de publicar",
    "method_stars": "⭐ Telegram Stars", "method_paypal": "💳 PayPal",
    "method_ton": "💎 TON", "method_usdt": "🟢 USDT en TON",
}


def _svc(context: ContextTypes.DEFAULT_TYPE) -> AdsService:
    return context.application.bot_data["ads"]


def _pager(prefix: str, page: int, total: int) -> list[B]:
    nav = []
    if page > 0:
        nav.append(B("◀️", callback_data=f"{prefix}:{page - 1}"))
    if (page + 1) * PER < total:
        nav.append(B("▶️", callback_data=f"{prefix}:{page + 1}"))
    return nav


async def _edit(update: Update, text: str, kb: Optional[K] = None) -> None:
    q = update.callback_query
    if q is not None:
        try:
            await q.edit_message_text(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
            return
        except BadRequest as exc:
            if "not modified" in str(exc).lower():
                return
    await update.effective_chat.send_message(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)


async def _ans(q, text: Optional[str] = None, alert: bool = False) -> None:
    try:
        await q.answer(text, show_alert=alert)
    except TelegramError:
        pass


def _user_label(u, uid: int) -> str:
    if u is not None and u["username"]:
        return f"@{u['username']}"
    return (u["first_name"] if u is not None and u["first_name"] else None) or str(uid)


# ---------------------------------------------------------------------- #
# Entrada
# ---------------------------------------------------------------------- #
async def panelads_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    svc, user = _svc(context), update.effective_user
    if not svc.is_admin(user.id) or update.effective_chat.type != ChatType.PRIVATE:
        return  # silencio: el panel no se revela a nadie más
    await _home(update, context)


async def _home(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    svc = _svc(context)
    st = await svc.store.stats()
    rows = [
        [B("📊 Estadísticas", callback_data="adm:st"), B("👥 Clientes", callback_data="adm:cl:0")],
        [B("💳 Pagos", callback_data="adm:pg:0"), B("📅 Suscripciones", callback_data="adm:sb:0")],
        [B("📣 Campañas", callback_data="adm:cp:0"), B("🧾 Comprobantes", callback_data="adm:rc:0")],
        [B(f"🆘 Soporte ({st['open_tickets']})", callback_data="sup:list:0"), B("🏷 Planes", callback_data="adm:pl")],
        [B(f"📝 Aprobar anuncios ({st['pending_ads']})", callback_data="adm:ads:0")],
        [B("🚫 Suspender usuarios", callback_data="adm:cl:0"), B("⏸ Pausar publicidad", callback_data="adm:cp:0")],
        [B("⚙️ Configuración", callback_data="adm:cfg")],
        [B("🖼 Descripción y multimedia", callback_data="chs:a:pr:ads")],
        [B("🔙 Menú de publicidad", callback_data="ad:home")],
    ]
    await _edit(update, "🛠 <b>Panel administrativo · Publicidad</b>", K(rows))


# ---------------------------------------------------------------------- #
# Vistas
# ---------------------------------------------------------------------- #
async def _stats_view(svc: AdsService) -> tuple[str, K]:
    s = await svc.store.stats()
    by = "\n".join(f"   • {m['method']}: {m['usd'] or 0:.2f} USD ({m['n']} ventas)" for m in s["by_method"]) or "   —"
    text = (
        "📊 <b>Estadísticas</b>\n\n"
        f"💰 Ingresos totales: <b>{s['revenue_usd']:.2f} USD</b> (referencia)\n"
        f"Por método:\n{by}\n\n"
        f"🛒 Ventas realizadas: <b>{s['sales']}</b>\n"
        f"👥 Usuarios registrados: <b>{s['users']}</b> · activos: <b>{s['active_users']}</b>\n"
        f"📅 Suscripciones vigentes: <b>{s['subs_active']}</b> · vencidas: <b>{s['subs_expired']}</b>\n"
        f"🔄 Renovaciones: <b>{s['renewals']}</b>\n"
        f"📣 Campañas activas: <b>{s['campaigns_active']}</b>\n"
        f"📨 Publicaciones realizadas: <b>{s['pubs_ok']}</b> (con error: {s['pubs_fail']})"
    )
    return text, K([[B("🔄 Actualizar", callback_data="adm:st")], [B("🔙 Panel", callback_data="adm:home")]])


async def _clients_view(svc: AdsService, page: int) -> tuple[str, K]:
    users, total = await svc.store.list_clients(page * PER, PER)
    rows = []
    for u in users:
        flag = "🚫 " if u["ads_suspended"] else ""
        rows.append([B(f"{flag}{_user_label(u, u['user_id'])} · {u['user_id']}", callback_data=f"adm:cu:{u['user_id']}")])
    nav = _pager("adm:cl", page, total)
    if nav:
        rows.append(nav)
    rows.append([B("🔙 Panel", callback_data="adm:home")])
    return f"👥 <b>Clientes</b> ({total})", K(rows)


async def _client_view(svc: AdsService, uid: int) -> tuple[str, K]:
    u = await svc.store.get_user(uid)
    subs = await svc.store.user_subscriptions(uid)
    paid, _ = await svc.store.list_payments(0, 1, user_id=uid, status="confirmed")
    _, n_paid = await svc.store.list_payments(0, 1, user_id=uid, status="confirmed")
    suspended = bool(u and u["ads_suspended"])
    lines = [f"👤 <b>{h(_user_label(u, uid))}</b> · ID <code>{uid}</code>",
             f"Estado: {'🚫 suspendido' if suspended else '🟢 activo'}",
             f"Pagos confirmados: {n_paid} · Suscripciones: {len(subs)}",
             f"Perfil: <a href=\"tg://user?id={uid}\">abrir</a>"]
    rows = [[B(f"📅 #{s['id']} · {s['status']} · {fmt_dt(svc.cfg, s['expires_at'])[:10]}", callback_data=f"adm:sv:{s['id']}")]
            for s in subs[:6]]
    rows.append([B("✅ Reactivar" if suspended else "🚫 Suspender", callback_data=f"adm:susp:{uid}:{0 if suspended else 1}")])
    rows.append([B("🔙 Clientes", callback_data="adm:cl:0")])
    return "\n".join(lines), K(rows)


async def _payments_view(svc: AdsService, page: int) -> tuple[str, K]:
    pays, total = await svc.store.list_payments(page * PER, PER)
    rows = [[B(f"{STATUS_ICON.get(p['status'], '?')} #{p['id']} · {p['method']} · {format_amount(p)}",
               callback_data=f"adm:pv:{p['id']}")] for p in pays]
    nav = _pager("adm:pg", page, total)
    if nav:
        rows.append(nav)
    rows.append([B("🔙 Panel", callback_data="adm:home")])
    return f"💳 <b>Pagos</b> ({total})", K(rows)


async def _payment_view(svc: AdsService, pid: int) -> tuple[str, K]:
    p = await svc.store.get_payment(pid)
    u = await svc.store.get_user(p["user_id"])
    lines = [
        f"💳 <b>Pago #{p['id']}</b> · <code>{h(p['order_code'])}</code>",
        f"Cliente: {h(_user_label(u, p['user_id']))} (<code>{p['user_id']}</code>)",
        f"Plan: {p['plan_code']}{' + premium' if p['premium'] else ''}{' (renovación)' if p['renew_subscription_id'] else ''}",
        f"Método: {p['method']} · Importe: <b>{h(format_amount(p))}</b> (ref. {p['amount_usd']:g} USD)",
        f"Estado: {STATUS_ICON.get(p['status'], '')} <b>{p['status']}</b>",
        f"Referencia del proveedor: <code>{h(str(p['provider_ref'] or '—'))}</code>",
        f"Creado: {fmt_dt(svc.cfg, p['created_at'])} · Confirmado: {fmt_dt(svc.cfg, p['confirmed_at'])}",
    ]
    rows = []
    if p["status"] in ("pending", "processing"):
        rows.append([B("🔄 Re-verificar con el proveedor", callback_data=f"adm:rv:{pid}")])
        rows.append([B("❌ Rechazar", callback_data=f"adm:rej:{pid}")])
    if p["status"] == "confirmed":
        rows.append([B("🧾 Ver comprobante", callback_data=f"adm:pr:{pid}"), B("↩️ Reembolsar", callback_data=f"adm:rf:{pid}")])
    rows.append([B("🔙 Pagos", callback_data="adm:pg:0")])
    return "\n".join(lines), K(rows)


async def _subs_view(svc: AdsService, page: int) -> tuple[str, K]:
    subs, total = await svc.store.list_subscriptions(page * PER, PER)
    rows = []
    for s in subs:
        u = await svc.store.get_user(s["user_id"])
        icon = "🟢" if s["status"] == "active" else "🔴"
        rows.append([B(f"{icon} #{s['id']} · {_user_label(u, s['user_id'])} · {fmt_dt(svc.cfg, s['expires_at'])[:10]}",
                       callback_data=f"adm:sv:{s['id']}")])
    nav = _pager("adm:sb", page, total)
    if nav:
        rows.append(nav)
    rows.append([B("🔙 Panel", callback_data="adm:home")])
    return f"📅 <b>Suscripciones</b> ({total})", K(rows)


async def _sub_view(svc: AdsService, sid: int) -> tuple[str, K]:
    s = await svc.store.get_subscription(sid)
    u = await svc.store.get_user(s["user_id"])
    camp = await svc.store.get_campaign(sid)
    ad = await svc.store.get_ad(sid)
    lines = [
        f"📅 <b>Suscripción #{sid}</b> · {h(_user_label(u, s['user_id']))}",
        f"Plan: {s['plan_code']} · Estado: <b>{s['status']}</b>",
        f"Inicio: {fmt_dt(svc.cfg, s['starts_at'])} · Vence: <b>{fmt_dt(svc.cfg, s['expires_at'])}</b>",
        f"Premium hasta: {fmt_dt(svc.cfg, s['premium_until']) if s['premium_until'] else 'No'}",
        f"Anuncio: {AD_STATUS.get(ad['status'], '—') if ad else '➖ sin enviar'}",
    ]
    rows = []
    if camp:
        stats = await svc.store.campaign_pub_stats(camp["id"])
        lines += [f"Campaña #{camp['id']}: {CAMP_ICON.get(camp['state'], '')} {camp['state']} · cada {fmt_interval(camp['interval_seconds'])}",
                  f"Publicaciones: {stats['ok']} · errores: {stats['fail']}"]
        if stats["last_error"]:
            lines.append(f"Último error: <code>{h(stats['last_error'][:200])}</code>")
        if camp["state"] in ("paused", "paused_admin"):
            rows.append([B("▶️ Reanudar campaña", callback_data=f"adm:cres:{sid}")])
        elif camp["state"] == "active":
            rows.append([B("⏸ Pausar publicidad", callback_data=f"adm:cpau:{sid}")])
    if ad:
        rows.append([B("👁 Ver anuncio", callback_data=f"adm:adv:{ad['id']}")])
    rows.append([B("👤 Cliente", callback_data=f"adm:cu:{s['user_id']}"), B("🔙 Suscripciones", callback_data="adm:sb:0")])
    return "\n".join(lines), K(rows)


async def _campaigns_view(svc: AdsService, page: int) -> tuple[str, K]:
    camps, total = await svc.store.list_campaigns(page * PER, PER)
    rows = []
    for c in camps:
        u = await svc.store.get_user(c["user_id"])
        rows.append([B(f"{CAMP_ICON.get(c['state'], '')} #{c['id']} · {_user_label(u, c['user_id'])} · "
                       f"cada {fmt_interval(c['interval_seconds'])}", callback_data=f"adm:sv:{c['subscription_id']}")])
    nav = _pager("adm:cp", page, total)
    if nav:
        rows.append(nav)
    rows.append([B("🔙 Panel", callback_data="adm:home")])
    return f"📣 <b>Campañas</b> ({total})\nToca una para pausarla/reanudarla.", K(rows)


async def _pending_ads_view(svc: AdsService, page: int) -> tuple[str, K]:
    ads, total = await svc.store.list_ads("pending", page * PER, PER)
    rows = []
    for a in ads:
        u = await svc.store.get_user(a["user_id"])
        rows.append([B(f"📝 #{a['id']} · {_user_label(u, a['user_id'])}", callback_data=f"adm:adv:{a['id']}")])
    nav = _pager("adm:ads", page, total)
    if nav:
        rows.append(nav)
    rows.append([B("🔙 Panel", callback_data="adm:home")])
    return f"📝 <b>Anuncios pendientes</b> ({total})", K(rows)


async def _receipts_view(svc: AdsService, page: int) -> tuple[str, K]:
    recs, total = await svc.store.list_receipts(page * PER, PER)
    rows = []
    for r in recs:
        u = await svc.store.get_user(r["user_id"])
        rows.append([B(f"🧾 {r['number']} · {_user_label(u, r['user_id'])}", callback_data=f"adm:rcs:{r['id']}")])
    nav = _pager("adm:rc", page, total)
    if nav:
        rows.append(nav)
    rows.append([B("🔙 Panel", callback_data="adm:home")])
    return f"🧾 <b>Comprobantes</b> ({total})", K(rows)


async def _plans_view(svc: AdsService) -> tuple[str, K]:
    plans = await svc.store.list_plans(active_only=False)
    s = svc.store
    lines = ["🏷 <b>Planes y precios</b>", ""]
    rows = []
    for p in plans:
        lines.append(f"{'🟢' if p['active'] else '⚪'} <b>{h(p['name'])}</b> (<code>{p['code']}</code>): {p['days']} días · "
                     f"{p['price_usd']:g} USD · {p['stars']} ⭐")
        rows.append([B(f"✏️ {p['name']}", callback_data=f"adm:ple:{p['code']}")])
    lines += ["", f"⚡ Premium: {await s.get_setting('premium_usd')} USD / {await s.get_int('premium_stars')} ⭐ · "
                  f"cada {fmt_interval(await s.get_int('premium_interval'))}",
              f"Gratis: cada {fmt_interval(await s.get_int('free_min_interval'))} o más"]
    rows += [[B("➕ Nuevo plan", callback_data="adm:pln")],
             [B("⚡ Premium USD", callback_data="adm:set:premium_usd"), B("⚡ Premium ⭐", callback_data="adm:set:premium_stars")],
             [B("⏱ Freq. premium", callback_data="adm:set:premium_interval"), B("⏱ Freq. gratis", callback_data="adm:set:free_min_interval")],
             [B("🔙 Panel", callback_data="adm:home")]]
    return "\n".join(lines), K(rows)


async def _plan_edit_view(svc: AdsService, code: str) -> tuple[str, K]:
    p = await svc.store.get_plan(code)
    text = (f"✏️ <b>{h(p['name'])}</b> (<code>{code}</code>)\nDuración: {p['days']} días\n"
            f"Precio: {p['price_usd']:g} USD · {p['stars']} ⭐\nEstado: {'🟢 activo' if p['active'] else '⚪ oculto'}")
    kb = K([[B("Nombre", callback_data=f"adm:plf:{code}:name"), B("Días", callback_data=f"adm:plf:{code}:days")],
            [B("Precio USD", callback_data=f"adm:plf:{code}:price_usd"), B("Stars", callback_data=f"adm:plf:{code}:stars")],
            [B("🔴 Ocultar" if p["active"] else "🟢 Activar", callback_data=f"adm:plt:{code}")],
            [B("🔙 Planes", callback_data="adm:pl")]])
    return text, kb


async def _config_view(svc: AdsService) -> tuple[str, K]:
    cfg, s = svc.cfg, svc.store
    cred = {
        "stars": ("Telegram Stars", True, ""), "paypal": ("PayPal", cfg.paypal_enabled, "PAYPAL_CLIENT_ID / PAYPAL_SECRET"),
        "ton": ("TON", cfg.ton_enabled, "TON_WALLET_ADDRESS"), "usdt": ("USDT", cfg.ton_enabled, "TON_WALLET_ADDRESS"),
    }
    lines = ["⚙️ <b>Configuración</b>", "",
             f"Grupo de publicación: <code>{cfg.target_chat_id or 'NO CONFIGURADO (ADS_TARGET_CHAT_ID)'}</code>",
             f"Administradores: {', '.join(map(str, sorted(cfg.admin_ids)))}", "", "<b>Credenciales</b>"]
    for _, (label, ok, var) in cred.items():
        lines.append(f"{'✅' if ok else '❌'} {label}" + (f" — falta {var}" if not ok else ""))
    lines.append(f"\nAviso de vencimiento: {await s.get_int('reminder_days')} días antes")
    rows = []
    for key, label in TOGGLES.items():
        on = bool(await s.get_int(key))
        rows.append([B(f"{'🟢' if on else '⚪'} {label}", callback_data=f"adm:tg:{key}")])
    rows += [[B("⏰ Días de aviso", callback_data="adm:set:reminder_days")],
             [B("💾 Copia de seguridad ahora", callback_data="adm:bk")],
             [B("🔙 Panel", callback_data="adm:home")]]
    return "\n".join(lines), K(rows)


# ---------------------------------------------------------------------- #
# Entrada de texto del admin (precios, motivos de rechazo…)
# ---------------------------------------------------------------------- #
async def try_consume_admin_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    pending = context.user_data.get("adm_input")
    msg = update.effective_message
    svc: Optional[AdsService] = context.application.bot_data.get("ads")
    if not pending or svc is None or update.effective_chat.type != ChatType.PRIVATE or not msg or not msg.text:
        return False
    if not svc.is_admin(update.effective_user.id):
        return False
    context.user_data.pop("adm_input", None)
    text, kind = msg.text.strip(), pending["kind"]
    try:
        if kind == "reject":
            await svc.reject_ad(pending["ad"], text[:300])
            await msg.reply_text("❌ Anuncio rechazado y cliente avisado.")
        elif kind == "setting":
            key = pending["key"]
            _, cast = SETTING_LABELS[key]
            val = cast(text.replace(",", "."))
            if val < 0 or (key.endswith("interval") and val < 10) or (key == "reminder_days" and val > 30):
                raise ValueError
            await svc.store.set_setting(key, str(val * 60 if key.endswith("interval") else val))
            await msg.reply_text("✅ Guardado.")
        elif kind == "plan_field":
            field, code = pending["field"], pending["code"]
            val = {"name": str, "days": int, "price_usd": float, "stars": int}[field](text.replace(",", ".") if field != "name" else text)
            if field != "name" and val <= 0:
                raise ValueError
            await svc.store.update_plan(code, **{field: val})
            await msg.reply_text("✅ Plan actualizado.")
        elif kind == "plan_new":
            code, name, days, usd, stars = (text.split(None, 4) + [""] * 5)[:5]
            name = name.replace("_", " ")
            if not (code.isalnum() and name and int(days) > 0 and float(usd) > 0 and int(stars) > 0):
                raise ValueError
            await svc.store.conn.execute(
                "INSERT INTO plans (code, name, days, price_usd, stars, sort_order) VALUES (?,?,?,?,?,99)",
                (code.lower(), name, int(days), float(usd), int(stars)))
            await svc.store.conn.commit()
            await msg.reply_text("✅ Plan creado.")
    except Exception:
        await msg.reply_text("❌ Valor no válido. Cancelado; vuelve a intentarlo desde el panel.")
    await msg.reply_text("🛠 Volver al panel:", reply_markup=K([[B("🛠 Panel", callback_data="adm:home")]]))
    return True


def _ask(context: ContextTypes.DEFAULT_TYPE, **data) -> None:
    context.user_data.pop("sup_reply", None)  # el modo respuesta de soporte no debe capturar esta entrada
    context.user_data["adm_input"] = data


# ---------------------------------------------------------------------- #
# Router de callbacks "adm:*"
# ---------------------------------------------------------------------- #
@safe_callback
async def admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q, user = update.callback_query, update.effective_user
    svc = _svc(context)
    if not svc.is_admin(user.id) or update.effective_chat.type != ChatType.PRIVATE:
        await _ans(q, "No autorizado.", True)
        return
    parts = q.data.split(":")
    a = parts[1]
    arg = parts[2] if len(parts) > 2 else ""

    async def show(view):
        text, kb = view
        await _edit(update, text, kb)

    if a == "home":
        await _home(update, context)
    elif a == "st":
        await show(await _stats_view(svc))
    elif a == "cl":
        await show(await _clients_view(svc, int(arg)))
    elif a == "cu":
        await show(await _client_view(svc, int(arg)))
    elif a == "susp":
        await svc.set_user_suspended(int(arg), parts[3] == "1")
        await _ans(q, "Hecho.")
        await show(await _client_view(svc, int(arg)))
        return
    elif a == "pg":
        await show(await _payments_view(svc, int(arg)))
    elif a == "pv":
        await show(await _payment_view(svc, int(arg)))
    elif a == "rv":
        res = await svc.verify_order(int(arg))
        await _ans(q, {"confirmed": "✅ Confirmado.", "done": "Ya estaba confirmado.", "failed": "❌ Rechazado.",
                       "pending": "Aún sin pago en el proveedor."}.get(res, res), True)
        await show(await _payment_view(svc, int(arg)))
        return
    elif a == "rej":
        p = await svc.store.get_payment(int(arg))
        if p and p["status"] in ("pending", "processing"):
            await svc.store.update_payment(p["id"], status="rejected")
        await show(await _payment_view(svc, int(arg)))
    elif a == "pr":
        r = await svc.store.get_receipt_by_payment(int(arg))
        await _ans(q, None if r else "Sin comprobante.", r is None)
        if r:
            await svc.send_receipt(update.effective_chat.id, r)
        return
    elif a == "rf":  # confirmación previa
        await show((f"↩️ ¿Reembolsar el pago #{arg}? Se detendrá la suscripción asociada.",
                    K([[B("Sí, reembolsar", callback_data=f"adm:rfy:{arg}"), B("No", callback_data=f"adm:pv:{arg}")]])))
    elif a == "rfy":
        ok, note = await svc.refund(int(arg))
        await _ans(q, note[:190], True)
        await show(await _payment_view(svc, int(arg)))
        return
    elif a == "sb":
        await show(await _subs_view(svc, int(arg)))
    elif a == "sv":
        await show(await _sub_view(svc, int(arg)))
    elif a in ("cpau", "cres"):
        ok = await svc.set_paused(int(arg), a == "cpau", by_admin=True)
        await _ans(q, "Hecho." if ok else "No se pudo.")
        await show(await _sub_view(svc, int(arg)))
        return
    elif a == "cp":
        await show(await _campaigns_view(svc, int(arg)))
    elif a == "ads":
        await show(await _pending_ads_view(svc, int(arg)))
    elif a == "adv":  # ver anuncio + botones de decisión
        ad = await svc.store.get_ad_by_id(int(arg))
        if ad is None:
            await _ans(q, "Anuncio no encontrado.", True)
            return
        await _ans(q)
        await _send_content(context, update.effective_chat.id, ad["content_type"], ad["text"], ad["entities"],
                            ad["file_id"], ad["buttons"])
        kb = K([[B("✅ Aprobar", callback_data=f"adm:ap:{ad['id']}"), B("❌ Rechazar", callback_data=f"adm:rj:{ad['id']}")],
                [B("🔙 Pendientes", callback_data="adm:ads:0")]])
        await update.effective_chat.send_message(f"Anuncio #{ad['id']} · estado: {AD_STATUS.get(ad['status'], ad['status'])}",
                                                 reply_markup=kb)
        return
    elif a == "ap":
        ok = await svc.approve_ad(int(arg))
        await _ans(q, "✅ Aprobado y publicado." if ok else "Anuncio no encontrado.", True)
        return
    elif a == "rj":
        _ask(context, kind="reject", ad=int(arg))
        await _ans(q)
        await update.effective_chat.send_message(
            "✍️ Escribe el motivo del rechazo (se le enviará al cliente):",
            reply_markup=K([[B("Sin motivo", callback_data=f"adm:rjn:{arg}")]]))
        return
    elif a == "rjn":
        context.user_data.pop("adm_input", None)
        await svc.reject_ad(int(arg))
        await _ans(q, "❌ Rechazado.", True)
        return
    elif a == "rc":
        await show(await _receipts_view(svc, int(arg)))
    elif a == "rcs":
        r = await svc.store.get_receipt(int(arg))
        await _ans(q)
        if r:
            await svc.send_receipt(update.effective_chat.id, r)
        return
    elif a == "pl":
        await show(await _plans_view(svc))
    elif a == "ple":
        await show(await _plan_edit_view(svc, arg))
    elif a == "plt":
        p = await svc.store.get_plan(arg)
        await svc.store.update_plan(arg, active=0 if p["active"] else 1)
        await show(await _plan_edit_view(svc, arg))
    elif a == "plf":
        _ask(context, kind="plan_field", code=arg, field=parts[3])
        await _ans(q)
        await update.effective_chat.send_message("✍️ Escribe el nuevo valor:")
        return
    elif a == "pln":
        _ask(context, kind="plan_new")
        await _ans(q)
        await update.effective_chat.send_message(
            "✍️ Envía: <code>codigo nombre_con_guiones días precioUSD stars</code>\n"
            "Ejemplo: <code>semanal Plan_semanal 7 3 300</code>", parse_mode="HTML")
        return
    elif a == "set":
        _ask(context, kind="setting", key=arg)
        await _ans(q)
        await update.effective_chat.send_message(f"✍️ {SETTING_LABELS[arg][0]}: escribe el nuevo valor:")
        return
    elif a == "cfg":
        await show(await _config_view(svc))
    elif a == "tg":
        if arg in TOGGLES:
            await svc.store.set_setting(arg, "0" if await svc.store.get_int(arg) else "1")
        await show(await _config_view(svc))
    elif a == "bk":
        path = await svc.backup_job()
        await _ans(q, f"💾 Copia creada: {path.name}" if path else "❌ No se pudo crear la copia.", True)
        return
    await _ans(q)
