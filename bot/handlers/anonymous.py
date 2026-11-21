"""
handlers/anonymous.py
Mensajes anónimos bidireccionales mediante enlace personal (/anonimo).

Flujo:
    /anonimo                 -> enlace personal permanente (deep link
                                t.me/<bot>?start=anon_<token>) con botones
                                de copiar y compartir.
    Quien abre el enlace     -> el bot le pide UN mensaje inicial por enlace.
    💬 Responder (botón)     -> cada mensaje/respuesta trae el botón; quien lo
                                pulsa escribe y el bot entrega el texto a la
                                otra parte. Conversación ilimitada, ambos
                                anónimos (nunca se muestra nombre/@/ID).

Estados: viven en context.user_data (uno por usuario, con caducidad) y se
limpian al ejecutar cualquier comando en privado, así un comando nunca se
interpreta como mensaje. Los mensajes se guardan en BD antes de entregarse;
si el destinatario bloqueó el bot, quedan pendientes y se entregan cuando
vuelva a abrirlo (/start).
"""
from __future__ import annotations

import html
import logging
import re
import time
from urllib.parse import quote

from telegram import CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatType, ParseMode
from telegram.error import Forbidden, TelegramError
from telegram.ext import ContextTypes

from anon_db import AnonStore
from database import Database
from utils.callbacks import safe_callback

logger = logging.getLogger(__name__)

_STATE_KEY = "anon_state"
_STATE_TTL = 30 * 60          # el estado de escritura caduca a los 30 min
_MAX_LEN = 2000
_START_RE = re.compile(r"^anon_([A-Za-z0-9_-]{16,64})$")
_CB_RE = re.compile(r"^anon:(r|c)(?::(\d+))?$")


# --------------------------------------------------------------------- #
# Utilidades
# --------------------------------------------------------------------- #
async def _store(context: ContextTypes.DEFAULT_TYPE) -> AnonStore:
    store = context.application.bot_data.get("anon_store")
    if store is None:
        db: Database = context.application.bot_data["db"]
        store = AnonStore(db.conn)
        await store.ensure_schema()
        context.application.bot_data["anon_store"] = store
    return store


def _db(context: ContextTypes.DEFAULT_TYPE) -> Database:
    return context.application.bot_data["db"]


async def _bot_username(context: ContextTypes.DEFAULT_TYPE) -> str:
    name = context.application.bot_data.get("anon_bot_username")
    if not name:
        name = (await context.bot.get_me()).username
        context.application.bot_data["anon_bot_username"] = name
    return name


def _reply_markup(conv_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("💬 Responder", callback_data=f"anon:r:{conv_id}")]])


def _cancel_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancelar", callback_data="anon:c")]])


def _get_state(context: ContextTypes.DEFAULT_TYPE):
    state = context.user_data.get(_STATE_KEY)
    if state and time.time() - state.get("ts", 0) > _STATE_TTL:
        context.user_data.pop(_STATE_KEY, None)
        return None
    return state


def _render(msg, conv_id: int) -> str:
    if msg["from_role"] == "sender":
        head = f"📩 <b>Mensaje anónimo</b> · conversación #{conv_id}"
    else:
        head = f"💬 <b>Respuesta anónima</b> · conversación #{conv_id}"
    return f"{head}\n\n{html.escape(msg['text'])}"


async def _deliver(context: ContextTypes.DEFAULT_TYPE, store: AnonStore, msg) -> str:
    """Intenta entregar un mensaje ya guardado. Devuelve 'ok', 'blocked' o 'error'."""
    db = _db(context)
    try:
        await context.bot.send_message(
            msg["recipient_id"],
            _render(msg, msg["conv_id"]),
            parse_mode=ParseMode.HTML,
            reply_markup=_reply_markup(msg["conv_id"]),
        )
    except Forbidden:
        await db.set_dm_ok(msg["recipient_id"], False)
        return "blocked"
    except TelegramError as exc:
        logger.warning("anon: no se pudo entregar el mensaje %s: %s", msg["id"], exc)
        return "error"
    await store.mark_delivered(msg["id"])
    await db.set_dm_ok(msg["recipient_id"], True)
    return "ok"


async def deliver_pending(context: ContextTypes.DEFAULT_TYPE, user_id: int) -> None:
    """Entrega lo que quedó pendiente cuando esta persona no podía recibir
    mensajes. Se llama desde /start (en privado)."""
    store = await _store(context)
    for msg in await store.pending_for(user_id):
        if await _deliver(context, store, msg) != "ok":
            break


_DELAYED = (
    "⚠️ Guardé tu mensaje, pero ahora mismo la otra persona no puede recibirlo. "
    "Se le entregará automáticamente cuando vuelva a abrir el bot."
)
_FAILED = "⚠️ Telegram no me dejó entregar el mensaje ahora. Quedó guardado y se reintentará más tarde."


# --------------------------------------------------------------------- #
# /anonimo — enlace personal
# --------------------------------------------------------------------- #
async def _send_link(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    store = await _store(context)
    token = await store.get_or_create_link(user.id)
    link = f"https://t.me/{await _bot_username(context)}?start=anon_{token}"
    share = f"https://t.me/share/url?url={quote(link, safe='')}&text={quote('Envíame un mensaje anónimo 🤫', safe='')}"
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("📋 Copiar enlace", copy_text=CopyTextButton(text=link)),
        InlineKeyboardButton("📤 Compartir", url=share),
    ]])
    await update.effective_message.reply_text(
        "🤫 <b>Tu enlace de mensajes anónimos</b>\n\n"
        f"<code>{link}</code>\n\n"
        "Es personal y permanente. Quien lo abra podrá mandarte un mensaje sin que "
        "veas quién es, y podrás responderle desde el botón <b>💬 Responder</b>.",
        parse_mode=ParseMode.HTML,
        reply_markup=keyboard,
        disable_web_page_preview=True,
    )


async def anonimo_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if update.effective_chat.type != ChatType.PRIVATE:
        url = f"https://t.me/{await _bot_username(context)}?start=anonimo"
        await message.reply_text(
            "🤫 Tu enlace anónimo se gestiona por privado.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Abrir en privado", url=url)]]),
        )
        return
    await _send_link(update, context)


# --------------------------------------------------------------------- #
# Deep link: /start anonimo  |  /start anon_<token>
# --------------------------------------------------------------------- #
async def handle_anon_start_deeplink(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    args = context.args or []
    if not args or update.effective_chat.type != ChatType.PRIVATE:
        return False
    if args[0] == "anonimo":
        await _send_link(update, context)
        return True
    match = _START_RE.match(args[0])
    if not match:
        return False

    message = update.effective_message
    user = update.effective_user
    store = await _store(context)
    link = await store.get_link_by_token(match.group(1))
    if link is None:
        await message.reply_text("⚠️ Este enlace anónimo no existe o ya no es válido.")
        return True
    if link["user_id"] == user.id:
        await message.reply_text("🙃 No puedes enviarte mensajes anónimos con tu propio enlace.")
        return True
    if await store.get_conversation_for(link["token"], user.id):
        context.user_data.pop(_STATE_KEY, None)
        await message.reply_text(
            "📭 Ya enviaste un mensaje por este enlace. Si te responden, lo recibirás aquí "
            "y podrás contestar con el botón <b>💬 Responder</b>.",
            parse_mode=ParseMode.HTML,
        )
        return True

    context.user_data[_STATE_KEY] = {"kind": "send", "token": link["token"], "ts": time.time()}
    await message.reply_text(
        "🤫 Escribe tu mensaje anónimo en un solo mensaje de texto.\n"
        "La otra persona no verá tu nombre, usuario ni ID.",
        reply_markup=_cancel_markup(),
    )
    return True


# --------------------------------------------------------------------- #
# Los comandos nunca son mensajes: cualquier /comando en privado limpia el estado
# --------------------------------------------------------------------- #
async def anon_clear_on_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data.pop(_STATE_KEY, None)


# --------------------------------------------------------------------- #
# Texto escrito mientras hay un estado activo (mensaje inicial o respuesta)
# --------------------------------------------------------------------- #
async def try_consume_anon_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    state = _get_state(context)
    message = update.effective_message
    user = update.effective_user
    if not state or message is None or user is None or update.effective_chat.type != ChatType.PRIVATE:
        return False

    text = (message.text or "").strip()
    if not text:
        await message.reply_text("Por ahora solo puedo enviar texto. Escríbelo como mensaje de texto.")
        return True
    if len(text) > _MAX_LEN:
        await message.reply_text(f"Ese mensaje tiene {len(text)} caracteres y el máximo es {_MAX_LEN}. Acórtalo y envíalo de nuevo.")
        return True

    store = await _store(context)

    if state["kind"] == "send":
        link = await store.get_link_by_token(state["token"])
        if link is None or link["user_id"] == user.id:
            context.user_data.pop(_STATE_KEY, None)
            await message.reply_text("⚠️ Este enlace anónimo ya no es válido.")
            return True
        conv_id = await store.create_conversation(link["token"], link["user_id"], user.id)
        context.user_data.pop(_STATE_KEY, None)  # estado inicial terminado
        if conv_id is None:
            await message.reply_text("📭 Ya habías enviado un mensaje por este enlace.")
            return True
        msg_id = await store.add_message(conv_id, "sender", link["user_id"], text)
        recipient = link["user_id"]
        role_ok = "✅ Tu mensaje anónimo fue enviado. Si te responden, lo verás aquí."
    else:
        conv = await store.get_conversation(state["conv"])
        context.user_data.pop(_STATE_KEY, None)
        if conv is None or user.id not in (conv["owner_id"], conv["sender_id"]):
            await message.reply_text("⚠️ Esa conversación ya no está disponible.")
            return True
        is_owner = user.id == conv["owner_id"]
        recipient = conv["sender_id"] if is_owner else conv["owner_id"]
        conv_id = conv["id"]
        msg_id = await store.add_message(conv_id, "owner" if is_owner else "sender", recipient, text)
        role_ok = "✅ Respuesta enviada."

    msg = await store.get_message(msg_id)
    result = await _deliver(context, store, msg)
    await message.reply_text({"ok": role_ok, "blocked": _DELAYED}.get(result, _FAILED))
    return True


# --------------------------------------------------------------------- #
# Botones: 💬 Responder / ❌ Cancelar
# --------------------------------------------------------------------- #
@safe_callback
async def anon_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = query.from_user
    match = _CB_RE.match(query.data or "")
    if not match:
        await query.answer()
        return

    if match.group(1) == "c":
        context.user_data.pop(_STATE_KEY, None)
        await query.answer("Cancelado.")
        try:
            await query.edit_message_text("❌ Cancelado.")
        except TelegramError:
            pass
        return

    store = await _store(context)
    conv = await store.get_conversation(int(match.group(2)))
    if conv is None or user.id not in (conv["owner_id"], conv["sender_id"]):
        await query.answer("Esta conversación no está disponible.", show_alert=True)
        return

    context.user_data[_STATE_KEY] = {"kind": "reply", "conv": conv["id"], "ts": time.time()}
    await query.answer()
    try:
        await context.bot.send_message(
            user.id,
            f"✍️ Escribe tu respuesta para la conversación #{conv['id']} (un mensaje de texto). "
            "Tu identidad seguirá oculta.",
            reply_markup=_cancel_markup(),
        )
    except TelegramError as exc:
        logger.warning("anon: no se pudo pedir la respuesta a %s: %s", user.id, exc)
