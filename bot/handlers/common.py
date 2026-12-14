"""Utilidades comunes de los handlers."""
from __future__ import annotations

import logging

from telegram import (InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Message,
                      ReplyParameters, User)
from telegram.constants import ParseMode
from telegram.ext import ContextTypes

from ..app import AppContext
from ..formatting import display_name, user_mention

log = logging.getLogger(__name__)


def app_of(context: ContextTypes.DEFAULT_TYPE) -> AppContext:
    return context.application.bot_data["app"]


def mention_of(user: User) -> str:
    return user_mention(user.id, display_name(user.first_name, user.last_name, user.username))


async def remember_user(app: AppContext, user: User) -> None:
    await app.run(app.db.upsert_user, user.id, user.first_name, user.last_name, user.username)


def reply_to(msg: Message) -> ReplyParameters:
    """Respuesta directa al mensaje original (equivale a `reply_to_message_id`)."""
    return ReplyParameters(message_id=msg.message_id, allow_sending_without_reply=True)


def thread_of(msg: Message) -> int | None:
    return msg.message_thread_id if msg.is_topic_message else None


async def reply_html(msg: Message, text: str, reply_markup: InlineKeyboardMarkup | None = None):
    return await msg.get_bot().send_message(
        chat_id=msg.chat_id, text=text, parse_mode=ParseMode.HTML,
        reply_parameters=reply_to(msg), message_thread_id=thread_of(msg),
        reply_markup=reply_markup,
        link_preview_options=LinkPreviewOptions(is_disabled=True))


def link_account_button(bot_username: str | None, in_private: bool) -> InlineKeyboardMarkup:
    if in_private:
        return InlineKeyboardMarkup([[InlineKeyboardButton("🔗 Vincular Last.fm", callback_data="acct:link")]])
    url = f"https://t.me/{bot_username}?start=link" if bot_username else "https://t.me"
    return InlineKeyboardMarkup([[InlineKeyboardButton("🔗 Vincular Last.fm", url=url)]])


def search_button() -> InlineKeyboardMarkup:
    """Botón «🔍 Buscar»: escribe @bot en la barra de mensajes del chat actual (modo inline)."""
    return InlineKeyboardMarkup([[InlineKeyboardButton("🔍 Buscar", switch_inline_query_current_chat="")]])
