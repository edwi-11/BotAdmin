"""
utils/rich_message.py
Mensajes con TABLA nativa de Telegram (Bot API 10.1+, método sendRichMessage).

python-telegram-bot 22.8 aún no trae el método, así que se llama directo con
Bot.do_api_request. Si el servidor/cliente no lo soporta (o falla por lo que
sea) se envía el texto de respaldo de siempre (MarkdownV2), así que nunca se
pierde un aviso de moderación.

Se puede apagar con RICH_TABLES=0 en el .env.
"""
from __future__ import annotations

import html
import logging
import os
from typing import Iterable, Optional

from telegram import InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, InvalidToken, TelegramError
from telegram.ext import ContextTypes

logger = logging.getLogger(__name__)

_ENABLED = os.getenv("RICH_TABLES", "1").strip().lower() not in ("0", "false", "no", "off")
_unsupported = False  # se activa si la Bot API no conoce sendRichMessage (no se vuelve a intentar)


def h(value: object) -> str:
    """Escapa texto para el HTML de los mensajes enriquecidos."""
    return html.escape(str(value if value is not None else ""), quote=True)


def user_link(user_id: int, name: str) -> str:
    """Mención clicable de un usuario (HTML), segura aunque no tenga @username."""
    return f'<a href="tg://user?id={int(user_id)}">{h(name)}</a>'


def table_html(title: str, rows: Iterable[tuple[str, str]]) -> str:
    """Tabla de dos columnas (campo | valor). Los valores ya vienen en HTML seguro."""
    body = "".join(
        f"<tr><td><b>{h(label)}</b></td><td>{value}</td></tr>" for label, value in rows
    )
    return f"<table bordered striped><caption>{h(title)}</caption>{body}</table>"


def _server_lacks_rich(exc: TelegramError) -> bool:
    """True solo si el error significa 'este servidor no conoce sendRichMessage'.

    Ojo: "chat not found" (usuario que nunca abrió el bot) NO cuenta, o se
    desactivarían las tablas para todo el mundo por un fallo puntual.
    """
    if isinstance(exc, (Forbidden,)):
        return False
    text = str(exc).lower().strip()
    return isinstance(exc, InvalidToken) or "method not found" in text or text == "not found"


async def send_table(
    bot,
    chat_id: int,
    title: str,
    rows: list[tuple[str, str]],
    fallback_markdown: str,
    *,
    reply_to: Optional[int] = None,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
) -> Optional[int]:
    """Envía una tabla a cualquier chat. Devuelve el message_id (o None si no se supo).

    Si la tabla no se puede enviar usa el texto de respaldo (MarkdownV2) con los
    mismos botones. Si el chat no es alcanzable (ej. usuario que no abrió el bot)
    la excepción se propaga para que quien llama decida.
    """
    global _unsupported
    if _ENABLED and not _unsupported:
        try:
            kwargs: dict = {
                "chat_id": chat_id,
                "rich_message": {"html": table_html(title, rows)},
            }
            if reply_to:
                kwargs["reply_parameters"] = {
                    "message_id": reply_to,
                    "allow_sending_without_reply": True,
                }
            if reply_markup is not None:
                kwargs["reply_markup"] = reply_markup.to_dict()
            result = await bot.do_api_request("sendRichMessage", api_kwargs=kwargs)
            if isinstance(result, dict):
                return result.get("message_id")
            return getattr(result, "message_id", None)
        except TelegramError as exc:
            if _server_lacks_rich(exc):
                _unsupported = True
                logger.warning("Este servidor no soporta sendRichMessage; uso texto normal (%s)", exc)
            else:
                logger.warning("No pude enviar la tabla, uso texto normal: %s", exc)
    sent = await bot.send_message(
        chat_id, fallback_markdown, parse_mode=ParseMode.MARKDOWN_V2,
        reply_to_message_id=reply_to, reply_markup=reply_markup,
        allow_sending_without_reply=True,
    )
    return sent.message_id


async def reply_table(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    title: str,
    rows: list[tuple[str, str]],
    fallback_markdown: str,
    *,
    reply: bool = True,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
) -> Optional[int]:
    """Responde en el chat del update con una tabla (o texto de respaldo).

    Devuelve el message_id enviado. Con reply=False no cita el mensaje original
    (útil si ese mensaje se va a borrar, como en /del). `reply_markup` añade botones.
    """
    message = update.effective_message
    chat_id = update.effective_chat.id if update.effective_chat else message.chat_id
    return await send_table(
        context.bot, chat_id, title, rows, fallback_markdown,
        reply_to=message.message_id if (reply and message is not None) else None,
        reply_markup=reply_markup,
    )
