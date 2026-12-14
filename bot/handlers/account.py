"""Vincular / consultar / cambiar / desvincular la cuenta de Last.fm (autorización web, sin contraseñas)."""
from __future__ import annotations

import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Update
from telegram.constants import ChatType, ParseMode
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from ..formatting import esc, link
from ..lastfm import LastFmError
from .common import app_of, mention_of, remember_user, reply_html, search_button

log = logging.getLogger(__name__)

HELP = (
    "🎧 <b>Bot de música</b>\n\n"
    "• Escribe <b>cur</b> — muestra lo que estás escuchando ahora (con botón 🔥).\n"
    "• Escribe <b>ly</b> — letra de la canción actual, resaltando la línea aproximada.\n"
    "• <code>@{bot} canción o artista</code> — busca en YouTube desde cualquier chat.\n\n"
    "<b>Cuenta de Last.fm</b>\n"
    "/vincular — vincular o cambiar tu cuenta\n"
    "/cuenta — ver tu cuenta vinculada\n"
    "/desvincular — desvincular (tu historial y tus 🔥 se conservan)\n\n"
    "<i>La posición de la letra es una estimación: Last.fm no informa el segundo exacto.</i>"
)


async def _ensure_private(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    msg = update.effective_message
    if msg.chat.type == ChatType.PRIVATE:
        return True
    from .common import link_account_button
    await reply_html(
        msg, "🔒 Por seguridad, la gestión de la cuenta se hace en privado.",
        link_account_button(context.bot.username, in_private=False))
    return False


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg, user = update.effective_message, update.effective_user
    if not msg or not user:
        return
    app = app_of(context)
    await remember_user(app, user)
    if msg.chat.type == ChatType.PRIVATE and context.args and context.args[0] == "link":
        await _begin_link(msg, user, context)
        return
    await reply_html(msg, HELP.replace("{bot}", esc(context.bot.username or "bot")),
                     reply_markup=search_button())


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await cmd_start(update, context)


async def _begin_link(msg, user, context: ContextTypes.DEFAULT_TYPE) -> None:
    app = app_of(context)
    await remember_user(app, user)
    try:
        token = await app.lastfm.get_token()
    except LastFmError as exc:
        log.error("auth.getToken falló: %s", exc)
        await reply_html(msg, "⚠️ " + esc(exc.user_message()))
        return
    await app.run(app.db.create_pending_link, token, user.id)
    markup = InlineKeyboardMarkup([
        [InlineKeyboardButton("🔗 Autorizar en Last.fm", url=app.lastfm.auth_url(token))],
        [InlineKeyboardButton("✅ Ya autoricé", callback_data=f"lnk:{token}")],
    ])
    await reply_html(
        msg,
        "<b>Vincular Last.fm</b>\n\n"
        "1️⃣ Pulsa <b>Autorizar en Last.fm</b>, inicia sesión y elige «Permitir acceso».\n"
        "2️⃣ Vuelve aquí y pulsa <b>Ya autoricé</b>.\n\n"
        "<i>Nunca se te pedirá tu contraseña de Last.fm. El enlace caduca en 60 minutos.</i>",
        markup)


async def cmd_link(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await _ensure_private(update, context):
        await _begin_link(update.effective_message, update.effective_user, context)


async def cmd_account(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_private(update, context):
        return
    msg, user = update.effective_message, update.effective_user
    app = app_of(context)
    await remember_user(app, user)
    acct = await app.run(app.db.get_active_account, user.id)
    if not acct:
        await reply_html(msg, "No tienes ninguna cuenta de Last.fm vinculada.",
                         InlineKeyboardMarkup([[InlineKeyboardButton("🔗 Vincular", callback_data="acct:link")]]))
        return
    markup = InlineKeyboardMarkup([[
        InlineKeyboardButton("🔄 Cambiar cuenta", callback_data="acct:link"),
        InlineKeyboardButton("🗑 Desvincular", callback_data="acct:ask"),
    ]])
    await reply_html(
        msg, f"{mention_of(user)}\n\n✅ Cuenta de Last.fm vinculada: "
             f"{link(acct.lastfm_name, acct.profile_url)}", markup)


async def cmd_unlink(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_private(update, context):
        return
    await _ask_unlink(update.effective_message, app_of(context), update.effective_user.id)


async def _ask_unlink(msg, app, user_id: int) -> None:
    acct = await app.run(app.db.get_active_account, user_id)
    if not acct:
        await reply_html(msg, "No tienes ninguna cuenta vinculada.")
        return
    await reply_html(
        msg, f"¿Desvincular <b>{esc(acct.lastfm_name)}</b>?\n"
             "Se conservarán tu historial y tus 🔥; sólo se elimina el acceso a tu cuenta.",
        InlineKeyboardMarkup([[
            InlineKeyboardButton("Sí, desvincular", callback_data="acct:yes"),
            InlineKeyboardButton("Cancelar", callback_data="acct:no"),
        ]]))


async def on_account_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    app = app_of(context)
    user = q.from_user
    action = (q.data or "").split(":", 1)[1]
    msg = q.message
    if msg is None or msg.chat.type != ChatType.PRIVATE:
        await q.answer("Hazlo desde el chat privado con el bot.", show_alert=True)
        return
    await q.answer()
    if action == "link":
        await _begin_link(msg, user, context)
    elif action == "ask":
        await _ask_unlink(msg, app, user.id)
    elif action == "yes":
        done = await app.run(app.db.unlink_account, user.id)
        text = "✅ Cuenta desvinculada. Tu historial y tus 🔥 se conservan." if done \
            else "No tenías ninguna cuenta vinculada."
        try:
            await q.edit_message_text(text)
        except TelegramError:
            pass
    elif action == "no":
        try:
            await q.edit_message_text("Operación cancelada.")
        except TelegramError:
            pass


async def on_link_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Botón «Ya autoricé»: canjea el token por una sesión de Last.fm."""
    q = update.callback_query
    app = app_of(context)
    user = q.from_user
    token = (q.data or "").split(":", 1)[1]
    owner = await app.run(app.db.get_pending_link, token)
    if owner is None:
        await q.answer("Este enlace caducó. Usa /vincular de nuevo.", show_alert=True)
        return
    if owner != user.id:
        await q.answer("Esta autorización pertenece a otro usuario.", show_alert=True)
        return
    try:
        name, session_key = await app.lastfm.get_session(token)
    except LastFmError as exc:
        await q.answer(exc.user_message(), show_alert=True)
        return
    profile = await app.lastfm.user_profile_url(name)
    await remember_user(app, user)
    await app.run(app.db.link_account, user.id, name, session_key, profile)
    await app.run(app.db.delete_pending_link, token)
    await q.answer("¡Cuenta vinculada!")
    try:
        await q.edit_message_text(
            f"✅ Cuenta vinculada: {link(name, profile)}\n\nYa puedes escribir <b>cur</b> o <b>ly</b>.",
            parse_mode=ParseMode.HTML,
            link_preview_options=LinkPreviewOptions(is_disabled=True))
    except TelegramError:
        pass
