"""
handlers/global_cmds.py
Comandos OCULTOS del Panel Global (solo owner, solo en privado; no aparecen en el menú de
comandos de Telegram y para cualquier otra persona el bot simplemente no responde).

  /global                          -> botón para abrir el Panel Global de la Mini App
  /setglobalwelcomeimg             -> respondiendo a foto/video/GIF/documento: adjunto de la bienvenida global
  /setglobalwelcomeimg off         -> quita el adjunto
  /setglobalwelcomebotones <...>   -> botones de la bienvenida global (mismo formato que /setwelcomebotones)
  /setglobalwelcomebotones off     -> quita los botones

El resto de la configuración global (texto, activar, destino, grupos excluidos) se hace en la Mini App.
"""
from __future__ import annotations

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update, WebAppInfo
from telegram.ext import ContextTypes

from config import settings
from handlers.greetings import _extract_text
from handlers.miniapp import miniapp_enabled
from handlers.recurring import MEDIA_LABELS, _extract_content
from utils import global_store
from utils.entities import buttons_to_json, describe_buttons, parse_buttons_text
from utils.formatting import error, success
from utils.permissions import is_owner


def _allowed(update: Update) -> bool:
    user, chat = update.effective_user, update.effective_chat
    return bool(user and chat and chat.type == "private" and is_owner(user.id))


async def global_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _allowed(update):
        return
    if not miniapp_enabled():
        await update.effective_message.reply_text("⚠️ Falta MINIAPP_URL (https) en el servidor.")
        return
    url = settings.miniapp_url.rstrip("/") + "/#global"
    await update.effective_message.reply_text(
        "🔐 <b>Panel Global</b>\nToca el botón e inicia sesión con tu contraseña global.",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🌐 Abrir Panel Global", web_app=WebAppInfo(url=url))]]),
    )


async def setglobalwelcomeimg_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _allowed(update):
        return
    message, conn = update.effective_message, context.application.bot_data["db"].conn
    if context.args and context.args[0].lower() in ("off", "quitar", "borrar", "no"):
        await global_store.set_value(conn, "g_welcome_content_type", "text")
        await global_store.set_value(conn, "g_welcome_file_id", "")
        await message.reply_text(success("Adjunto de la bienvenida global eliminado."))
        return
    target = message.reply_to_message
    content = _extract_content(target) if target is not None else None
    if content is None or content[0] == "text" or content[3] is None:
        await message.reply_text(error(
            "Responde a una foto, video, GIF o documento con /setglobalwelcomeimg (o usa /setglobalwelcomeimg off)."))
        return
    content_type, _c, _e, file_id = content
    await global_store.set_value(conn, "g_welcome_content_type", content_type)
    await global_store.set_value(conn, "g_welcome_file_id", file_id)
    await message.reply_text(success(f"Adjunto de la bienvenida global actualizado ({MEDIA_LABELS.get(content_type, content_type)})."))


async def setglobalwelcomebotones_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _allowed(update):
        return
    message, conn = update.effective_message, context.application.bot_data["db"].conn
    text = _extract_text(message, context)
    if not text or text.strip().lower() in ("off", "quitar", "borrar", "no"):
        await global_store.set_value(conn, "g_welcome_buttons", "[]")
        await message.reply_text(success("Botones de la bienvenida global eliminados."))
        return
    rows, errors = parse_buttons_text(text)
    if errors:
        await message.reply_text(error("Hay errores en los botones:\n" + "\n".join(errors)))
        return
    if not rows:
        await message.reply_text(error("No se detectó ningún botón válido. Ejemplo:\n"
                                       "/setglobalwelcomebotones 📢 Canal - https://t.me/canal | 📜 Reglas - https://t.me/reglas"))
        return
    await global_store.set_value(conn, "g_welcome_buttons", buttons_to_json(rows))
    await message.reply_text(success("Botones de la bienvenida global actualizados.") + "\n\n" + describe_buttons(rows))
