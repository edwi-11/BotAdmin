"""
handlers/ads_client.py
Panel del CLIENTE de publicidad (chat privado, 100% botones inline, en español).

Flujo: /start → Contratar publicidad → plan → complemento premium → método de pago → pago
verificado → panel de la suscripción (enviar anuncio, frecuencia, vista previa, pausar,
estado, renovar, comprobantes, ayuda).

Los anuncios se publican con el motor de mensajes recurrentes existente (ver
services/ads_subscriptions.py → sync_campaign): aquí solo se captura el contenido y la frecuencia.
"""
from __future__ import annotations

import html
import json
import logging
from typing import Any, Optional

from telegram import InlineKeyboardButton as B, InlineKeyboardMarkup as K, Update
from telegram.constants import ChatType
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

from handlers.channel_subs import send_promo
from handlers.recurring import _extract_content, _send_content
from payments import PaymentError
from services.ads_subscriptions import AdsService, fmt_dt, fmt_interval, format_amount
from utils.callbacks import safe_callback
from utils.entities import describe_buttons, entities_to_json, json_to_buttons, parse_buttons_text

logger = logging.getLogger(__name__)
h = html.escape

MAX_TEXT, MAX_CAPTION = 4000, 1000
MEDIA_LABEL = {"photo": "Foto", "video": "Video", "animation": "GIF", "document": "Documento"}
CAMPAIGN_LABEL = {
    "idle": "○ Sin publicar", "active": "▶️ Activa", "paused": "⏸ Pausada por ti",
    "paused_admin": "⏸ Pausada por el administrador", "expired": "⏹ Vencida",
}
AD_LABEL = {
    "draft": "✏️ Borrador", "pending": "⏳ En revisión", "approved": "✅ Aprobado",
    "rejected": "❌ Rechazado",
}


async def _ans(q, text: Optional[str] = None, show_alert: bool = False) -> None:
    """answerCallbackQuery que ignora el error si ya se había respondido o caducó."""
    try:
        await q.answer(text, show_alert=show_alert)
    except TelegramError:
        pass


def _svc(context: ContextTypes.DEFAULT_TYPE) -> AdsService:
    return context.application.bot_data["ads"]


async def _show(update: Update, text: str, kb: Optional[K] = None) -> None:
    """Edita el mensaje del botón pulsado o, si viene de un comando, responde con uno nuevo."""
    q = update.callback_query
    if q is not None:
        try:
            await q.edit_message_text(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
            return
        except BadRequest as exc:
            if "not modified" in str(exc).lower():
                return
            logger.debug("edit falló, envío nuevo: %s", exc)
    await update.effective_chat.send_message(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)


# ---------------------------------------------------------------------- #
# Bienvenida
# ---------------------------------------------------------------------- #
def _home_kb(is_admin: bool) -> K:
    rows = [
        [B("📢 Contratar publicidad", callback_data="ad:buy")],
        [B("📅 Mis suscripciones", callback_data="ad:subs")],
        [B("🧾 Mis comprobantes", callback_data="ad:rcp:0")],
        [B("❓ Ayuda", callback_data="ad:help")],
    ]
    if is_admin:
        rows.append([B("🛠 Panel administrativo", callback_data="adm:home")])
    return K(rows)


async def ads_welcome(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    svc = _svc(context)
    user = update.effective_user
    await svc.store.register_user(user.id, user.username, user.first_name or "")
    context.user_data.pop("ad_draft", None)
    text = (
        f"¡Bienvenido al servicio oficial de publicidad de <b>{h(svc.cfg.group_name)}</b>!\n\n"
        "Soy el asistente encargado de gestionar tus contrataciones publicitarias.\n\n"
        "Conmigo podrás contratar publicidad, realizar tus pagos, enviar tus anuncios y configurar "
        "automáticamente su frecuencia de publicación."
    )
    await _show(update, text, _home_kb(svc.is_admin(user.id)))


async def publicidad_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_chat.type != ChatType.PRIVATE:
        me = await context.bot.get_me()
        await update.effective_message.reply_text(
            "📢 La publicidad se gestiona por privado.",
            reply_markup=K([[B("Abrir el bot", url=f"https://t.me/{me.username}?start=publicidad")]]),
        )
        return
    await ads_welcome(update, context)


async def maybe_ads_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Gancho de /start (ver main.py): muestra la bienvenida de publicidad si llegó con
    `?start=publicidad` o si quien escribe no administra ningún grupo (es un cliente)."""
    if update.effective_chat.type != ChatType.PRIVATE or context.application.bot_data.get("ads") is None:
        return False
    arg = (context.args or [""])[0]
    if arg in ("publicidad", "ads"):
        await ads_welcome(update, context)
        return True
    from handlers.menu import _admin_groups
    db = context.application.bot_data["db"]
    if not await _admin_groups(context, db, update.effective_user.id):
        await ads_welcome(update, context)
        return True
    return False


# ---------------------------------------------------------------------- #
# Contratación
# ---------------------------------------------------------------------- #
def _usd(v: float) -> str:
    return f"{v:g}"


async def _plans_view(svc: AdsService, renew: int) -> tuple[str, K]:
    plans = await svc.store.list_plans()
    prem_usd = await svc.store.get_setting("premium_usd")
    prem_stars = await svc.store.get_int("premium_stars")
    free_min = fmt_interval(await svc.store.get_int("free_min_interval"))
    prem_int = fmt_interval(await svc.store.get_int("premium_interval"))
    title = "🔄 <b>Renovar suscripción</b>" if renew else "📢 <b>Planes publicitarios</b>"
    lines = [title, ""]
    rows = []
    for p in plans:
        lines.append(f"• <b>{h(p['name'])}</b> — {p['days']} días: {_usd(p['price_usd'])} USD / {p['stars']} ⭐")
        rows.append([B(f"{p['name']} · {_usd(p['price_usd'])} USD / {p['stars']} ⭐",
                       callback_data=f"ad:pl:{renew}:{p['code']}")])
    lines += ["", f"Frecuencia gratuita: publicación cada {free_min} o más.",
              f"Complemento premium: publicación cada {prem_int} (+{prem_usd} USD / +{prem_stars} ⭐, "
              "pago único por el período)."]
    if renew:
        lines.append("\nLos días se suman a tu vencimiento actual.")
    rows.append([B("🔙 Volver", callback_data=f"ad:sub:{renew}" if renew else "ad:home")])
    if not plans:
        lines = ["No hay planes disponibles por ahora."]
    return "\n".join(lines), K(rows)


async def _premium_view(svc: AdsService, renew: int, code: str) -> tuple[str, K]:
    usd0, st0 = await svc.totals(code, False)
    usd1, st1 = await svc.totals(code, True)
    prem_int = fmt_interval(await svc.store.get_int("premium_interval"))
    plan = await svc.store.get_plan(code)
    text = (
        f"📦 <b>{h(plan['name'])}</b> · {plan['days']} días\n\n"
        f"⚡ <b>Complemento premium</b>: tu anuncio se publica cada <b>{prem_int}</b> durante todo el período "
        "(pago único, no mensual).\n\n¿Quieres agregarlo?"
    )
    kb = K([
        [B(f"Sin premium · {_usd(usd0)} USD / {st0} ⭐", callback_data=f"ad:pm:{renew}:{code}:0")],
        [B(f"⚡ Con premium · {_usd(usd1)} USD / {st1} ⭐", callback_data=f"ad:pm:{renew}:{code}:1")],
        [B("🔙 Volver", callback_data=f"ad:{'renew:' + str(renew) if renew else 'buy'}")],
    ])
    return text, kb


async def _methods_view(svc: AdsService, renew: int, code: str, premium: int) -> tuple[str, K]:
    usd, stars = await svc.totals(code, bool(premium))
    plan = await svc.store.get_plan(code)
    text = (
        f"💳 <b>Elige tu método de pago</b>\n\n"
        f"{h(plan['name'])}{' + premium' if premium else ''}\n"
        f"Total: <b>{_usd(usd)} USD</b> (referencia) o <b>{stars} ⭐</b>"
    )
    rows = []
    for prov, enabled, configured in await svc.enabled_methods():
        if not enabled:
            continue
        if configured:
            rows.append([B(f"{prov.emoji} {prov.label}", callback_data=f"ad:pay:{renew}:{code}:{premium}:{prov.code}")])
        else:
            rows.append([B(f"{prov.emoji} {prov.label} (no disponible)", callback_data="ad:na")])
    rows.append([B("🔙 Volver", callback_data=f"ad:pl:{renew}:{code}")])
    return text, K(rows)


async def _start_payment(update: Update, context: ContextTypes.DEFAULT_TYPE, renew: int, code: str,
                         premium: int, method: str) -> None:
    svc, user = _svc(context), update.effective_user
    q = update.callback_query
    try:
        order, prepared = await svc.create_order(user.id, method, code, bool(premium), renew or None)
    except PaymentError as exc:
        await _ans(q, str(exc), show_alert=True)
        return
    except Exception:
        logger.exception("create_order falló")
        await _ans(q, "No pude crear el pedido. Intenta de nuevo en unos minutos.", show_alert=True)
        return
    rows: list[list[B]] = [[B(label, url=url)] for label, url in prepared.buttons]
    if prepared.can_verify:
        rows.append([B("🔄 Verificar pago", callback_data=f"ad:chk:{order['id']}")])
    rows.append([B("❌ Cancelar pedido", callback_data=f"ad:cnl:{order['id']}")])
    await _show(update, prepared.text, K(rows))
    await _ans(q)
    if prepared.invoice:
        title, desc = await svc.order_title(order)
        try:
            await svc.providers["stars"].send_invoice(context.bot, update.effective_chat.id, order, title, desc)
        except TelegramError as exc:
            logger.warning("send_invoice falló: %s", exc)
            await svc.store.update_payment(order["id"], status="rejected")
            await update.effective_chat.send_message("❌ No pude generar la factura de Stars. Intenta de nuevo.")


# ---------------------------------------------------------------------- #
# Suscripciones
# ---------------------------------------------------------------------- #
async def _own_sub(svc: AdsService, sub_id: int, user_id: int) -> Optional[Any]:
    sub = await svc.store.get_subscription(sub_id)
    return sub if sub is not None and sub["user_id"] == user_id else None


async def _subs_view(svc: AdsService, user_id: int) -> tuple[str, K]:
    subs = await svc.store.user_subscriptions(user_id)
    if not subs:
        return ("📅 <b>Mis suscripciones</b>\n\nAún no tienes suscripciones.",
                K([[B("📢 Contratar publicidad", callback_data="ad:buy")], [B("🔙 Volver", callback_data="ad:home")]]))
    rows = []
    for s in subs:
        plan = await svc.store.get_plan(s["plan_code"])
        icon = "🟢" if s["status"] == "active" else "🔴"
        rows.append([B(f"{icon} #{s['id']} · {plan['name'] if plan else s['plan_code']} · "
                       f"{fmt_dt(svc.cfg, s['expires_at'])[:10]}", callback_data=f"ad:sub:{s['id']}")])
    rows.append([B("🔙 Volver", callback_data="ad:home")])
    return "📅 <b>Mis suscripciones</b>\n\nElige una para administrarla:", K(rows)


async def _sub_view(svc: AdsService, sub: Any) -> tuple[str, K]:
    import time
    now = int(time.time())
    plan = await svc.store.get_plan(sub["plan_code"])
    ad = await svc.store.get_ad(sub["id"])
    camp = await svc.store.get_campaign(sub["id"])
    active = sub["status"] == "active" and sub["expires_at"] > now
    lines = [
        f"📣 <b>Suscripción #{sub['id']}</b> — {h(plan['name'] if plan else sub['plan_code'])}",
        f"Estado: {'🟢 Vigente' if active else '🔴 Vencida'}",
        f"Vence: <b>{fmt_dt(svc.cfg, sub['expires_at'])}</b>",
        f"Premium: {'⚡ Sí, hasta ' + fmt_dt(svc.cfg, sub['premium_until']) if svc.premium_active(sub, now) else 'No'}",
        f"Anuncio: {AD_LABEL.get(ad['status'], '—') if ad else '➖ Aún no enviado'}",
    ]
    if ad and ad["status"] == "rejected" and ad["reject_reason"]:
        lines.append(f"Motivo: {h(ad['reject_reason'])}")
    if camp:
        stats = await svc.store.campaign_pub_stats(camp["id"])
        lines += [f"Campaña: {CAMPAIGN_LABEL.get(camp['state'], camp['state'])}",
                  f"Frecuencia: cada {fmt_interval(camp['interval_seconds'])}",
                  f"Publicaciones: {stats['ok']} (última: {fmt_dt(svc.cfg, stats['last_ok'])})"]
        if stats["fail"]:
            lines.append(f"⚠️ Errores de publicación: {stats['fail']}")
    else:
        lines.append("Campaña: ○ Sin publicar")
    sid = sub["id"]
    rows = [[B("📤 Enviar / editar publicidad", callback_data=f"ad:edit:{sid}")],
            [B("⏱ Frecuencia", callback_data=f"ad:freq:{sid}"), B("👁 Vista previa", callback_data=f"ad:pv:{sid}")]]
    if camp and camp["state"] in ("paused", "paused_admin"):
        rows.append([B("▶️ Reanudar", callback_data=f"ad:resume:{sid}")])
    elif camp and camp["state"] == "active":
        rows.append([B("⏸ Pausar", callback_data=f"ad:pause:{sid}")])
    rows += [[B("📊 Actualizar estado", callback_data=f"ad:sub:{sid}"), B("🔄 Renovar", callback_data=f"ad:renew:{sid}")],
             [B("🧾 Comprobantes", callback_data="ad:rcp:0"), B("❓ Ayuda", callback_data="ad:help")],
             [B("🔙 Mis suscripciones", callback_data="ad:subs")]]
    return "\n".join(lines), K(rows)


async def _freq_view(svc: AdsService, sub: Any) -> tuple[str, K]:
    camp = await svc.store.get_campaign(sub["id"])
    current = camp["interval_seconds"] if camp else 0
    opts = await svc.allowed_intervals(sub)
    premium = await svc.store.get_int("premium_interval")
    rows, row = [], []
    for sec in opts:
        label = ("✅ " if sec == current else "") + ("⚡ " if sec == premium else "") + fmt_interval(sec)
        row.append(B(label, callback_data=f"ad:fset:{sub['id']}:{sec}"))
        if len(row) == 3:
            rows.append(row); row = []
    if row:
        rows.append(row)
    rows.append([B("🔙 Volver", callback_data=f"ad:sub:{sub['id']}")])
    note = "" if svc.premium_active(sub) else (
        f"\n\n⚡ La frecuencia de {fmt_interval(premium)} requiere el complemento premium (renueva con premium).")
    return f"⏱ <b>Frecuencia de publicación</b>\nElige cada cuánto se publica tu anuncio.{note}", K(rows)


# ---------------------------------------------------------------------- #
# Editor de anuncio (borrador en user_data hasta "Enviar")
# ---------------------------------------------------------------------- #
def _new_draft(sub_id: int, ad: Any = None) -> dict:
    d = {"sub": sub_id, "content_type": "text", "text": None, "entities": "[]", "file_id": None,
         "buttons": "[]", "awaiting": None}
    if ad is not None:
        d.update(content_type=ad["content_type"], text=ad["text"], entities=ad["entities"],
                 file_id=ad["file_id"], buttons=ad["buttons"])
    return d


def _editor_view(d: dict) -> tuple[str, K]:
    media = "No definida" if d["content_type"] == "text" else f"Sí ({MEDIA_LABEL.get(d['content_type'], d['content_type'])})"
    text_state = "Definido" if d["text"] else "No definido"
    sid = d["sub"]
    text = (
        "📤 <b>Tu anuncio</b>\n\nConfigura cada parte y revisa la vista previa antes de enviarlo.\n\n"
        f"📷 Imagen/video: <b>{media}</b>\n📝 Texto: <b>{text_state}</b>\n"
        f"🔗 Enlaces (botones):\n{h(describe_buttons(json_to_buttons(d['buttons'])))}"
    )
    kb = K([
        [B("📷 Imagen / video", callback_data=f"ad:ed:{sid}:media")],
        [B("📝 Texto", callback_data=f"ad:ed:{sid}:text")],
        [B("🔗 Enlaces", callback_data=f"ad:ed:{sid}:btns")],
        [B("👁 Vista previa", callback_data=f"ad:ed:{sid}:prev")],
        [B("📨 Guardar y enviar", callback_data=f"ad:ed:{sid}:save"), B("❌ Descartar", callback_data=f"ad:ed:{sid}:cancel")],
    ])
    return text, kb


PROMPTS = {
    "media": "📷 Envíame la <b>foto, video o GIF</b> de tu anuncio.",
    "text": "📝 Envíame el <b>texto</b> de tu anuncio. Se conserva el formato (negritas, enlaces, emojis).",
    "btns": ("🔗 Envíame los <b>enlaces</b>, uno por línea, con el formato:\n"
             "<code>Texto del botón - https://tu-enlace.com</code>\n"
             "Varios botones en la misma fila: sepáralos con <code>|</code>. Escribe <code>no</code> para quitarlos."),
}


async def _send_editor(update: Update, context: ContextTypes.DEFAULT_TYPE, d: dict) -> None:
    text, kb = _editor_view(d)
    await update.effective_chat.send_message(text, parse_mode="HTML", reply_markup=kb)


async def try_consume_ad_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Consume el mensaje libre del cliente cuando el editor espera imagen / texto / enlaces."""
    d: Optional[dict] = context.user_data.get("ad_draft")
    if not d or not d.get("awaiting") or update.effective_chat.type != ChatType.PRIVATE:
        return False
    msg, awaiting = update.effective_message, d["awaiting"]
    if awaiting == "media":
        content = _extract_content(msg)
        if content is None or content[0] not in MEDIA_LABEL:
            await msg.reply_text("❌ Envía una foto, un video, un GIF o un documento.")
            return True
        ctype, caption, ents, file_id = content
        d.update(content_type=ctype, file_id=file_id)
        if caption:  # el pie de foto pasa a ser el texto del anuncio
            d.update(text=caption, entities=ents)
    elif awaiting == "text":
        if not msg.text:
            await msg.reply_text("❌ Envía el texto como mensaje de texto.")
            return True
        limit = MAX_TEXT if d["content_type"] == "text" else MAX_CAPTION
        if len(msg.text) > limit:
            await msg.reply_text(f"❌ El texto es muy largo ({len(msg.text)}). Máximo {limit} caracteres.")
            return True
        d.update(text=msg.text, entities=entities_to_json(msg.entities))
    elif awaiting == "btns":
        raw = (msg.text or "").strip()
        if raw.lower() in ("no", "ninguno", "omitir"):
            d["buttons"] = "[]"
        else:
            rows, errors = parse_buttons_text(raw)
            if errors or not rows:
                await msg.reply_text("❌ Formato inválido:\n- " + "\n- ".join(errors or ["No encontré ningún botón."]))
                return True
            d["buttons"] = json.dumps(rows, ensure_ascii=False)
    else:
        return False
    d["awaiting"] = None
    await _send_editor(update, context, d)
    return True


async def _editor_action(update: Update, context: ContextTypes.DEFAULT_TYPE, sub: Any, action: str) -> None:
    svc, q = _svc(context), update.callback_query
    d: Optional[dict] = context.user_data.get("ad_draft")
    if not d or d["sub"] != sub["id"]:
        d = context.user_data["ad_draft"] = _new_draft(sub["id"], await svc.store.get_ad(sub["id"]))
    if action in PROMPTS:
        d["awaiting"] = action
        await _show(update, PROMPTS[action], K([[B("🔙 Volver al editor", callback_data=f"ad:edit:{sub['id']}")]]))
        return
    d["awaiting"] = None
    if action == "prev":
        if not d["text"] and d["content_type"] == "text":
            await _ans(q, "Primero define el texto.", show_alert=True)
            return
        await _send_content(context, update.effective_chat.id, d["content_type"], d["text"], d["entities"],
                            d["file_id"], d["buttons"])
        await _ans(q, "Así se verá tu anuncio.")
        return
    if action == "cancel":
        context.user_data.pop("ad_draft", None)
        await _show_sub(update, context, sub)
        return
    if action == "save":
        if d["content_type"] == "text" and not d["text"]:
            await _ans(q, "Tu anuncio necesita texto o una imagen/video.", show_alert=True)
            return
        await svc.store.save_ad(sub["user_id"], sub["id"], content_type=d["content_type"], text=d["text"],
                                entities=d["entities"], file_id=d["file_id"], buttons=d["buttons"], status="draft")
        result = await svc.submit_ad(sub["id"])
        context.user_data.pop("ad_draft", None)
        note = {
            "pending": "📨 <b>Anuncio enviado a revisión.</b> Te aviso en cuanto sea aprobado.",
            "approved": "✅ <b>Anuncio guardado y activo.</b> Se publicará según tu frecuencia.",
        }.get(result, "No pude guardar el anuncio.")
        await _show(update, note, K([[B("📣 Ir a mi suscripción", callback_data=f"ad:sub:{sub['id']}")]]))


async def _show_sub(update: Update, context: ContextTypes.DEFAULT_TYPE, sub: Any) -> None:
    sub = await _svc(context).store.get_subscription(sub["id"])
    text, kb = await _sub_view(_svc(context), sub)
    await _show(update, text, kb)


# ---------------------------------------------------------------------- #
# Comprobantes
# ---------------------------------------------------------------------- #
async def _receipts_view(svc: AdsService, user_id: int, page: int) -> tuple[str, K]:
    per = 6
    rows_db, total = await svc.store.list_receipts(page * per, per, user_id=user_id)
    if not total:
        return ("🧾 <b>Mis comprobantes</b>\n\nTodavía no tienes comprobantes.",
                K([[B("🔙 Volver", callback_data="ad:home")]]))
    rows = []
    for r in rows_db:
        p = await svc.store.get_payment(r["payment_id"])
        rows.append([B(f"🧾 {r['number']} · {fmt_dt(svc.cfg, r['created_at'])[:10]} · {format_amount(p)}",
                       callback_data=f"ad:rc:{r['id']}")])
    nav = []
    if page > 0:
        nav.append(B("◀️", callback_data=f"ad:rcp:{page - 1}"))
    if (page + 1) * per < total:
        nav.append(B("▶️", callback_data=f"ad:rcp:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([B("🔙 Volver", callback_data="ad:home")])
    return "🧾 <b>Mis comprobantes</b>\nToca uno para recibirlo:", K(rows)


# ---------------------------------------------------------------------- #
# Router de callbacks "ad:*"
# ---------------------------------------------------------------------- #
@safe_callback
async def ads_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        await _ads_dispatch(update, context)
    except PaymentError as exc:
        await _ans(update.callback_query, str(exc), show_alert=True)


async def _ads_dispatch(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q, user = update.callback_query, update.effective_user
    svc = _svc(context)
    parts = q.data.split(":")
    action = parts[1]
    await svc.store.register_user(user.id, user.username, user.first_name or "")

    if action == "home":
        context.user_data.pop("ad_draft", None)
        await ads_welcome(update, context)
    elif action == "na":
        await _ans(q, "Este método aún no está configurado por el administrador.", show_alert=True)
    elif action == "buy":
        text, kb = await _plans_view(svc, 0)
        if await send_promo(context, update.effective_chat.id, "ads"):
            await update.effective_chat.send_message(text, parse_mode="HTML", reply_markup=kb)
        else:
            await _show(update, text, kb)
    elif action == "renew":  # ad:renew:<sub_id>
        sub_id = int(parts[2])
        if await _own_sub(svc, sub_id, user.id) is None:
            await _ans(q, "Suscripción no encontrada.", show_alert=True)
            return
        text, kb = await _plans_view(svc, sub_id)
        await _show(update, text, kb)
    elif action == "pl":  # ad:pl:<renew>:<plan>
        text, kb = await _premium_view(svc, int(parts[2]), parts[3])
        await _show(update, text, kb)
    elif action == "pm":  # ad:pm:<renew>:<plan>:<premium>
        text, kb = await _methods_view(svc, int(parts[2]), parts[3], int(parts[4]))
        await _show(update, text, kb)
    elif action == "pay":  # ad:pay:<renew>:<plan>:<premium>:<method>
        await _start_payment(update, context, int(parts[2]), parts[3], int(parts[4]), parts[5])
        return
    elif action == "chk":
        order_id = int(parts[2])
        p = await svc.store.get_payment(order_id)
        if p is None or p["user_id"] != user.id:
            await _ans(q, "Pedido no encontrado.", show_alert=True)
            return
        result = await svc.verify_order(order_id)
        if result in ("confirmed", "done"):
            await _ans(q, "✅ ¡Pago confirmado!", show_alert=True)
        elif result == "failed":
            await _ans(q, "❌ No pude validar este pago. Revisa el mensaje que te envié.", show_alert=True)
        else:
            await _ans(q, "Aún no veo el pago. Si ya pagaste, espera un par de minutos y vuelve a verificar.",
                           show_alert=True)
        return
    elif action == "cnl":
        ok = await svc.cancel_order(int(parts[2]), user.id)
        await _ans(q, "Pedido cancelado." if ok else "Ese pedido ya no se puede cancelar.")
        await ads_welcome(update, context)
        return
    elif action == "subs":
        text, kb = await _subs_view(svc, user.id)
        await _show(update, text, kb)
    elif action in ("sub", "edit", "freq", "fset", "pv", "pause", "resume", "ed"):
        sub = await _own_sub(svc, int(parts[2]), user.id)
        if sub is None:
            await _ans(q, "Suscripción no encontrada.", show_alert=True)
            return
        if action == "sub":
            context.user_data.pop("ad_draft", None)
            await _show_sub(update, context, sub)
        elif action == "edit":
            d = context.user_data.get("ad_draft")
            if not d or d["sub"] != sub["id"]:
                d = context.user_data["ad_draft"] = _new_draft(sub["id"], await svc.store.get_ad(sub["id"]))
            d["awaiting"] = None
            text, kb = _editor_view(d)
            await _show(update, text, kb)
        elif action == "ed":
            await _editor_action(update, context, sub, parts[3])
        elif action == "freq":
            text, kb = await _freq_view(svc, sub)
            await _show(update, text, kb)
        elif action == "fset":
            ok = await svc.set_interval(sub["id"], int(parts[3]))
            await _ans(q, "✅ Frecuencia actualizada." if ok else "Esa frecuencia no está disponible.", show_alert=not ok)
            await _show_sub(update, context, sub)
            return
        elif action == "pv":
            ad = await svc.store.get_ad(sub["id"])
            if ad is None:
                await _ans(q, "Aún no has enviado tu anuncio.", show_alert=True)
                return
            await _send_content(context, update.effective_chat.id, ad["content_type"], ad["text"], ad["entities"],
                                ad["file_id"], ad["buttons"])
            await _ans(q, "Así se ve tu anuncio.")
            return
        elif action in ("pause", "resume"):
            ok = await svc.set_paused(sub["id"], action == "pause")
            await _ans(q, ("⏸ Campaña pausada. Tu anuncio queda guardado." if action == "pause" else "▶️ Campaña reanudada.")
                           if ok else "Solo el administrador puede reanudar esta campaña.", show_alert=not ok)
            await _show_sub(update, context, sub)
            return
    elif action == "rcp":
        text, kb = await _receipts_view(svc, user.id, int(parts[2]))
        await _show(update, text, kb)
    elif action == "rc":
        r = await svc.store.get_receipt(int(parts[2]))
        if r is None or r["user_id"] != user.id:
            await _ans(q, "Comprobante no encontrado.", show_alert=True)
            return
        await _ans(q)
        await svc.send_receipt(update.effective_chat.id, r)
        return
    elif action == "help":
        from handlers.ads_support import start_support
        await _ans(q)
        await start_support(update, context)
        return
    await _ans(q)


# ---------------------------------------------------------------------- #
# Telegram Stars: pre-checkout y pago exitoso (payload "ads:<pedido>")
# ---------------------------------------------------------------------- #
async def ads_precheckout(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.pre_checkout_query
    if query is None or not query.invoice_payload.startswith("ads:"):
        return  # no es de publicidad (p. ej. /donar): lo atiende donations.py
    svc = _svc(context)
    order = await svc.store.get_payment_by_code(query.invoice_payload[4:])
    ok = (order is not None and order["method"] == "stars" and order["user_id"] == query.from_user.id
          and order["status"] == "pending" and query.currency == "XTR"
          and query.total_amount == order["amount_native"]
          and not await svc.store.is_suspended(order["user_id"]))
    await query.answer(ok=ok, error_message=None if ok else "Este pedido ya no es válido. Genera uno nuevo desde el menú.")


async def ads_successful_payment(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    pay = update.effective_message.successful_payment
    if pay is None or not pay.invoice_payload.startswith("ads:"):
        return
    svc = _svc(context)
    order = await svc.store.get_payment_by_code(pay.invoice_payload[4:])
    if (order is None or order["user_id"] != update.effective_user.id or pay.currency != "XTR"
            or pay.total_amount != order["amount_native"]):
        logger.error("Pago Stars que no coincide con ningún pedido: %s", pay.invoice_payload)
        await svc.notify_admins(f"⚠️ Pago Stars sin pedido válido: <code>{h(pay.invoice_payload)}</code> "
                                f"cargo <code>{h(pay.telegram_payment_charge_id)}</code>")
        return
    # charge_id único => idempotente aunque Telegram reentregue el update
    await svc.confirm_payment(order["id"], pay.telegram_payment_charge_id)
