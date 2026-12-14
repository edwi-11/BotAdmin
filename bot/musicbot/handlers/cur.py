"""CUR: canción actual de Last.fm + botón 🔥 persistente."""
from __future__ import annotations

import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest, RetryAfter, TelegramError
from telegram.ext import ContextTypes

from ..formatting import cur_caption, esc, fire_label, no_music_text, not_linked_text
from ..lastfm import LastFmError
from .common import (app_of, link_account_button, mention_of, remember_user, reply_html,
                     reply_to, thread_of)

log = logging.getLogger(__name__)


def fire_markup(post_id: int, count: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(fire_label(count), callback_data=f"fire:{post_id}")]])


async def run_cur(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg, user = update.effective_message, update.effective_user
    if msg is None or user is None or user.is_bot:
        return
    app = app_of(context)
    if not await app.run(app.db.claim_command, msg.chat_id, msg.message_id, "cur"):
        return  # ya procesado (evita respuestas duplicadas)
    if app.on_cooldown(user.id):
        return
    await remember_user(app, user)
    mention = mention_of(user)

    acct = await app.run(app.db.get_active_account, user.id)
    if not acct:
        await reply_html(msg, not_linked_text(mention),
                         link_account_button(context.bot.username, msg.chat.type == ChatType.PRIVATE))
        return
    try:
        current, _prev = await app.lastfm.now_playing(acct.lastfm_name, acct.session_key)
    except LastFmError as exc:
        log.warning("CUR: Last.fm falló para %s: %s", acct.lastfm_name, exc)
        await reply_html(msg, f"{mention}\n\n⚠️ {esc(exc.user_message())}")
        return
    if current is None:
        await reply_html(msg, no_music_text(mention))
        return

    track_id, track = await app.track_details(current, acct.lastfm_name)
    await app.run(app.db.record_listen, user.id, acct.lastfm_name, track_id, True, None)
    gif_url = await app.gif_for(track_id, track)

    post_id = await app.run(app.db.create_post, msg.chat_id, user.id, track_id, acct.lastfm_name)
    caption = cur_caption(mention, track)
    markup = fire_markup(post_id, 0)
    bot = context.bot
    common = dict(chat_id=msg.chat_id, caption=caption, parse_mode=ParseMode.HTML,
                  reply_markup=markup, reply_parameters=reply_to(msg),
                  message_thread_id=thread_of(msg))

    sent = None
    # 1) GIF/animación relacionada; 2) portada oficial; 3) sólo texto.
    if gif_url:
        try:
            sent = await bot.send_animation(animation=gif_url, **common)
        except TelegramError as exc:
            log.info("No se pudo enviar el GIF (%s); uso la portada", exc)
    if sent is None and track.image_url:
        try:
            sent = await bot.send_photo(photo=track.image_url, **common)
        except TelegramError as exc:
            log.info("No se pudo enviar la portada (%s); envío texto", exc)
    if sent is None:
        sent = await reply_html(msg, caption, markup)
    await app.run(app.db.set_post_message, post_id, sent.message_id)


async def on_fire(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    app = app_of(context)
    user = q.from_user
    try:
        post_id = int((q.data or "").split(":", 1)[1])
    except (IndexError, ValueError):
        await q.answer()
        return
    await remember_user(app, user)
    result = await app.run(app.db.add_fire, post_id, user.id)
    if result is None:
        await q.answer("Esta publicación ya no existe en la base de datos.", show_alert=True)
        return
    added, total = result
    await q.answer("🔥 ¡Fuego añadido!" if added else "Ya reaccionaste a esta publicación 🔥")
    if not added or q.message is None:
        return
    try:
        await q.edit_message_reply_markup(reply_markup=fire_markup(post_id, total))
    except RetryAfter:
        pass  # el contador ya está guardado; el botón se actualizará en la siguiente pulsación
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            log.warning("No se pudo actualizar el botón 🔥: %s", exc)
    except TelegramError as exc:
        log.warning("No se pudo actualizar el botón 🔥: %s", exc)
