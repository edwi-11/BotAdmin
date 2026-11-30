"""
handlers/miniapp.py
Accesos a la Mini App de configuración: comando /config y botón "🚀 Mini App"
del /menu. Ambos usan la misma URL (MINIAPP_URL en .env).

- En privado: botón oficial de Telegram Web App (abre la Mini App directo).
- En grupos Telegram no permite botones web_app; se usa el enlace directo
  (MINIAPP_DIRECT_LINK = t.me/<bot>/<app>) si está configurado, y si no, un
  enlace al privado del bot (/start config) que ahí manda el botón web_app.
"""
from __future__ import annotations

from typing import Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update, WebAppInfo
from telegram.ext import ContextTypes

from config import settings
from utils.permissions import is_chat_admin

_bot_username: Optional[str] = None


def set_bot_username(username: Optional[str]) -> None:
    global _bot_username
    _bot_username = username


def miniapp_enabled() -> bool:
    return bool(settings.miniapp_url.startswith("https://"))


def miniapp_button(text: str, is_private: bool) -> Optional[InlineKeyboardButton]:
    if not miniapp_enabled():
        return None
    if is_private:
        return InlineKeyboardButton(text, web_app=WebAppInfo(url=settings.miniapp_url))
    if settings.miniapp_direct_link:
        return InlineKeyboardButton(text, url=settings.miniapp_direct_link)
    if _bot_username:
        return InlineKeyboardButton(text, url=f"https://t.me/{_bot_username}?start=config")
    return None


CONFIG_TEXT = (
    "⚙️ <b>Panel de configuración de CEO</b>\n\n"
    "Administra y personaliza tu grupo desde un panel visual: bienvenida, reglamento, "
    "advertencias, captcha, filtros y mucho más, todo en un solo lugar.\n\n"
    "Toca el botón para abrirlo 👇"
)


async def send_config_message(update: Update) -> None:
    message = update.effective_message
    is_private = update.effective_chat.type == "private"
    if not miniapp_enabled():
        await message.reply_text("⚠️ La Mini App aún no está configurada en el servidor (falta MINIAPP_URL con https).")
        return
    button = miniapp_button("🚀 Abrir Mini App", is_private)
    markup = InlineKeyboardMarkup([[button]]) if button else None
    await message.reply_text(CONFIG_TEXT, parse_mode="HTML", reply_markup=markup)


async def config_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat, user = update.effective_chat, update.effective_user
    if chat.type != "private" and not await is_chat_admin(context.bot, chat.id, user.id):
        await update.effective_message.reply_text("❌ No tienes permisos de administrador para usar este comando.")
        return
    await send_config_message(update)
