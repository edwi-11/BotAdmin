"""
handlers/ads_support.py
Soporte bidireccional cliente <-> administrador (con historial en support_tickets/support_messages).

- Se activa con /ayuda, /help, el botón «Ayuda» o escribiendo la palabra «ayuda» por privado.
- Cada mensaje del cliente se avisa a ADMIN_IDS con username, ID, nombre, enlace al perfil y el mensaje.
- El admin responde con el botón «Responder» o respondiendo (reply) al aviso, desde su chat privado.
"""
from __future__ import annotations

import html
import logging
import re
from typing import Optional

from telegram import InlineKeyboardButton as B, InlineKeyboardMarkup as K, Update
from telegram.constants import ChatType
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from services.ads_subscriptions import AdsService, fmt_dt
from utils.callbacks import safe_callback

logger = logging.getLogger(__name__)
h = html.escape
WORD_AYUDA = re.compile(r"\bayuda\b", re.IGNORECASE)


def _svc(context: ContextTypes.DEFAULT_TYPE) -> AdsService:
    return context.application.bot_data["ads"]


def _who(user) -> str:
    handle = f"@{user.username}" if user.username else "sin username"
    name = h(user.full_name or str(user.id))
    return f"<a href=\"tg://user?id={user.id}\">{name}</a> ({handle}) · ID <code>{user.id}</code>"


def _admin_kb(ticket_id: int) -> K:
    return K([[B("💬 Responder", callback_data=f"sup:rep:{ticket_id}"), B("📜 Historial", callback_data=f"sup:h:{ticket_id}")],
              [B("✅ Cerrar ticket", callback_data=f"sup:cl:{ticket_id}")]])


async def start_support(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    svc, user = _svc(context), update.effective_user
    ticket_id = await svc.store.open_ticket(user.id)
    context.user_data["ad_support"] = ticket_id
    kb = K([[B("✅ Terminar", callback_data="sup:end")]])
    await update.effective_chat.send_message(
        "🆘 <b>Soporte</b>\n\nEscribe tu mensaje y lo recibirá el administrador. "
        "Te responderé por aquí mismo. Toca «Terminar» cuando hayas resuelto tu consulta.",
        parse_mode="HTML", reply_markup=kb,
    )


def _clear_admin_reply_mode(context: ContextTypes.DEFAULT_TYPE, ticket_id: int) -> None:
    """Saca del modo respuesta a todos los admins que estaban respondiendo este ticket."""
    for _uid, data in list(context.application.user_data.items()):
        if data.get("sup_reply") == ticket_id:
            data.pop("sup_reply", None)


async def ayuda_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_chat.type != ChatType.PRIVATE:
        me = await context.bot.get_me()
        await update.effective_message.reply_text(
            "🆘 El soporte se atiende por privado.",
            reply_markup=K([[B("Abrir el bot", url=f"https://t.me/{me.username}?start=publicidad")]]),
        )
        return
    await start_support(update, context)


async def _forward_to_admins(update: Update, context: ContextTypes.DEFAULT_TYPE, ticket_id: int) -> None:
    svc, msg, user = _svc(context), update.effective_message, update.effective_user
    text = msg.text or msg.caption or "(adjunto sin texto)"
    local_id = await svc.store.add_support_message(ticket_id, "user", text)
    body = (f"🆘 <b>Soporte · ticket #{ticket_id}</b>\n👤 {_who(user)}\n"
            f"🔗 {'https://t.me/' + user.username if user.username else 'tg://user?id=' + str(user.id)}\n\n"
            f"💬 {h(text)}")
    first = True
    for admin_id, message_id in await svc.notify_admins(body, _admin_kb(ticket_id)):
        if first:
            await svc.store.set_support_notify(local_id, admin_id, message_id)
            first = False
        else:
            await svc.store.add_support_message(ticket_id, "notify", "(aviso)", admin_id, message_id)
        if not (msg.text and not msg.caption):  # adjuntos: se copian tal cual para el admin
            try:
                await context.bot.copy_message(admin_id, msg.chat_id, msg.message_id)
            except TelegramError:
                pass
    await msg.reply_text("📨 Mensaje enviado a soporte. Te responderán por aquí.")


async def _send_admin_reply(update: Update, context: ContextTypes.DEFAULT_TYPE, ticket_id: int) -> None:
    svc, msg = _svc(context), update.effective_message
    ticket = await svc.store.get_ticket(ticket_id)
    text = msg.text or msg.caption
    if ticket is not None and ticket["status"] != "open":
        _clear_admin_reply_mode(context, ticket_id)
        await msg.reply_text(f"🔒 El ticket #{ticket_id} ya está cerrado. No se envió tu mensaje.")
        return
    if ticket is None or not text:
        await msg.reply_text("❌ Envía la respuesta como texto.")
        return
    try:
        await context.bot.send_message(ticket["user_id"], f"💬 <b>Soporte:</b>\n{h(text)}", parse_mode="HTML")
    except TelegramError as exc:
        await msg.reply_text(f"❌ No pude entregar el mensaje: {exc}")
        return
    await svc.store.add_support_message(ticket_id, "admin", text)
    await msg.reply_text(f"✅ Enviado (ticket #{ticket_id}).",
                         reply_markup=K([[B("✖️ Salir del modo respuesta", callback_data="sup:stop"),
                                          B("✅ Cerrar ticket", callback_data=f"sup:cl:{ticket_id}")]]))


async def try_consume_support_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Gancho del router de mensajes libres (ver main.py). Solo actúa en chats privados."""
    msg, user = update.effective_message, update.effective_user
    if update.effective_chat.type != ChatType.PRIVATE or msg is None or user is None:
        return False
    svc: Optional[AdsService] = context.application.bot_data.get("ads")
    if svc is None:
        return False

    if svc.is_admin(user.id):
        # Respuesta del admin: reply al aviso, o modo respuesta activo.
        if msg.reply_to_message is not None:
            ticket_id = await svc.store.ticket_by_notification(update.effective_chat.id, msg.reply_to_message.message_id)
            if ticket_id is not None:
                await _send_admin_reply(update, context, ticket_id)
                return True
        ticket_id = context.user_data.get("sup_reply")
        if ticket_id:
            await _send_admin_reply(update, context, ticket_id)
            return True
        return False

    ticket_id = context.user_data.get("ad_support")
    if ticket_id:
        ticket = await svc.store.get_ticket(ticket_id)
        if ticket is not None and ticket["status"] == "open":
            await _forward_to_admins(update, context, ticket_id)
            return True
        context.user_data.pop("ad_support", None)
    # La palabra «ayuda» suelta abre el soporte y registra ese primer mensaje.
    if msg.text and WORD_AYUDA.search(msg.text):
        await svc.store.register_user(user.id, user.username, user.first_name or "")
        ticket_id = await svc.store.open_ticket(user.id)
        context.user_data["ad_support"] = ticket_id
        await _forward_to_admins(update, context, ticket_id)
        return True
    return False


# ---------------------------------------------------------------------- #
# Callbacks "sup:*" (admin) y "sup:end" (cliente)
# ---------------------------------------------------------------------- #
async def _ticket_view(svc: AdsService, ticket_id: int) -> tuple[str, K]:
    t = await svc.store.get_ticket(ticket_id)
    user = await svc.store.get_user(t["user_id"])
    who = f"@{user['username']}" if user and user["username"] else str(t["user_id"])
    lines = [f"🆘 <b>Ticket #{ticket_id}</b> · {h(who)} · {'🟢 abierto' if t['status'] == 'open' else '⚪ cerrado'}", ""]
    for m in await svc.store.ticket_messages(ticket_id):
        who_m = "👤" if m["direction"] == "user" else "🛠"
        lines.append(f"{who_m} <i>{fmt_dt(svc.cfg, m['created_at'])}</i>\n{h(m['text'][:400])}")
    rows = [[B("💬 Responder", callback_data=f"sup:rep:{ticket_id}")]]
    if t["status"] == "open":
        rows.append([B("✅ Cerrar ticket", callback_data=f"sup:cl:{ticket_id}")])
    rows.append([B("🔙 Tickets", callback_data="sup:list:0")])
    return "\n".join(lines), K(rows)


@safe_callback
async def support_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q, user = update.callback_query, update.effective_user
    svc = _svc(context)
    parts = q.data.split(":")
    action = parts[1]

    if action == "end":  # cliente
        ticket_id = context.user_data.pop("ad_support", None)
        if ticket_id:
            await svc.store.close_ticket(ticket_id)
            _clear_admin_reply_mode(context, ticket_id)
            await svc.notify_admins(f"🔒 El cliente finalizó el soporte. Ticket #{ticket_id} cerrado.")
        await q.answer("Soporte finalizado.")
        try:
            await q.edit_message_text("✅ Soporte finalizado. Si necesitas algo más, escribe /ayuda.")
        except TelegramError:
            pass
        return

    if not svc.is_admin(user.id):
        await q.answer("Solo para administradores.", show_alert=True)
        return
    if action == "stop":
        context.user_data.pop("sup_reply", None)
        await q.answer("Modo respuesta desactivado.")
    elif action == "rep":
        ticket_id = int(parts[2])
        context.user_data["sup_reply"] = ticket_id
        await q.answer("Escribe tu respuesta.")
        await update.effective_chat.send_message(
            f"✍️ Respondiendo al ticket #{ticket_id}. Todo lo que escribas aquí se enviará al cliente "
            "(o responde directamente al aviso).")
    elif action == "h" or action == "v":
        text, kb = await _ticket_view(svc, int(parts[2]))
        await q.answer()
        await update.effective_chat.send_message(text, parse_mode="HTML", reply_markup=kb)
    elif action == "cl":
        ticket_id = int(parts[2])
        t = await svc.store.get_ticket(ticket_id)
        await svc.store.close_ticket(ticket_id)
        _clear_admin_reply_mode(context, ticket_id)
        await q.answer("Ticket cerrado.")
        if t is not None:
            try:
                await context.bot.send_message(t["user_id"], "✅ Tu consulta de soporte fue marcada como resuelta. "
                                               "Si necesitas más ayuda, escribe /ayuda.")
            except TelegramError:
                pass
    elif action == "list":
        page = int(parts[2])
        rows_db, total = await svc.store.list_tickets(page * 8, 8)
        rows = []
        for t in rows_db:
            u = await svc.store.get_user(t["user_id"])
            label = f"#{t['id']} · {('@' + u['username']) if u and u['username'] else t['user_id']}"
            rows.append([B(label, callback_data=f"sup:v:{t['id']}")])
        nav = []
        if page > 0:
            nav.append(B("◀️", callback_data=f"sup:list:{page - 1}"))
        if (page + 1) * 8 < total:
            nav.append(B("▶️", callback_data=f"sup:list:{page + 1}"))
        if nav:
            rows.append(nav)
        rows.append([B("🔙 Panel", callback_data="adm:home")])
        text = f"🆘 <b>Tickets abiertos</b> ({total})" if total else "🆘 No hay tickets abiertos."
        try:
            await q.edit_message_text(text, parse_mode="HTML", reply_markup=K(rows))
        except TelegramError:
            pass
        await q.answer()
        return
    else:
        await q.answer()
