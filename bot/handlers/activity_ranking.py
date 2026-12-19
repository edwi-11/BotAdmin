"""
handlers/activity_ranking.py
/top (ranking de mensajes) y /mytop (tu actividad en todos los grupos), con el
estilo gráfico de utils/ceo_cards.py.

/top: botones de período [Hoy][Semana][Siempre] y de ámbito [📍 GRUPO][🌎 GLOBAL]
que EDITAN la misma imagen (callback_data: ranking_<g|w>_<today|week|all>; se sigue
aceptando el formato viejo ranking_<período> = grupo), sin mandar mensajes nuevos.
La actividad se registra en utils/activity_stats.py.
"""
from __future__ import annotations

import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto, Update
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

from database import Database
from utils.ceo_cards import PERIOD_LABELS, build_messages_ranking, build_mytop
from utils.formatting import error

logger = logging.getLogger(__name__)

_PERIODS = ("today", "week", "all")
_SCOPES = {"g": "group", "w": "global"}
_NO_DATA_TEXT = {
    "today": "Todavía nadie mandó mensajes hoy.",
    "week": "Todavía nadie mandó mensajes esta semana.",
    "all": "Todavía no hay mensajes registrados.",
}


def _get_db(context: ContextTypes.DEFAULT_TYPE) -> Database:
    return context.application.bot_data["db"]


def _keyboard(active: str, scope: str = "group") -> InlineKeyboardMarkup:
    code = "w" if scope == "global" else "g"
    periods = [
        InlineKeyboardButton(f"• {PERIOD_LABELS[p]} •" if p == active else PERIOD_LABELS[p],
                             callback_data=f"ranking_{code}_{p}")
        for p in _PERIODS
    ]
    scopes = [
        InlineKeyboardButton("• 📍 GRUPO •" if scope == "group" else "📍 GRUPO", callback_data=f"ranking_g_{active}"),
        InlineKeyboardButton("• 🌎 GLOBAL •" if scope == "global" else "🌎 GLOBAL", callback_data=f"ranking_w_{active}"),
    ]
    return InlineKeyboardMarkup([scopes, periods])


async def top_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat, message = update.effective_chat, update.effective_message
    if chat.type not in ("group", "supergroup"):
        await message.reply_text(error("Este comando solo funciona en grupos."))
        return
    result = await build_messages_ranking(context.bot, _get_db(context), chat, "all", "group")
    if result is None:
        await message.reply_text(_NO_DATA_TEXT["all"])
        return
    await message.reply_photo(photo=result.photo, caption=result.caption, reply_markup=_keyboard("all", "group"))


async def ranking_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    chat = update.effective_chat
    parts = (query.data or "").split("_")  # ranking_<g|w>_<período>  |  ranking_<período>
    if len(parts) == 3:
        scope, period = _SCOPES.get(parts[1]), parts[2]
    else:
        scope, period = "group", parts[-1]
    if scope is None or period not in _PERIODS:
        await query.answer()
        return

    result = await build_messages_ranking(context.bot, _get_db(context), chat, period, scope)
    if result is None:
        await query.answer(_NO_DATA_TEXT[period], show_alert=True)
        return
    try:
        await query.edit_message_media(
            media=InputMediaPhoto(result.photo, filename=f"ranking_{scope}_{period}.png", caption=result.caption),
            reply_markup=_keyboard(period, scope),
        )
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            logger.warning("No se pudo editar la imagen del ranking: %s", exc)
    await query.answer()


async def mytop_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/mytop: imagen personal con tus mensajes, posición y total en cada grupo."""
    message, user = update.effective_message, update.effective_user
    if message is None or user is None:
        return
    try:
        photo = await build_mytop(context.bot, _get_db(context), user)
        await message.reply_photo(photo=photo)
    except TelegramError as exc:
        logger.warning("No se pudo enviar /mytop: %s", exc)
