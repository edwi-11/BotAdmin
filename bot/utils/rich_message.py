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
from typing import Iterable

from telegram import Update
from telegram.constants import ParseMode
from telegram.error import InvalidToken, TelegramError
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


async def reply_table(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    title: str,
    rows: list[tuple[str, str]],
    fallback_markdown: str,
) -> None:
    """Responde al mensaje del comando con una tabla; si no se puede, con el texto clásico."""
    global _unsupported
    message = update.effective_message
    if _ENABLED and not _unsupported and message is not None:
        try:
            await context.bot.do_api_request(
                "sendRichMessage",
                api_kwargs={
                    "chat_id": message.chat_id,
                    "rich_message": {"html": table_html(title, rows)},
                    "reply_parameters": {
                        "message_id": message.message_id,
                        "allow_sending_without_reply": True,
                    },
                },
            )
            return
        except TelegramError as exc:
            text = str(exc).lower()
            if isinstance(exc, InvalidToken) or "not found" in text or "method" in text:
                _unsupported = True
                logger.warning("Este servidor no soporta sendRichMessage; uso texto normal (%s)", exc)
            else:
                logger.warning("No pude enviar la tabla, uso texto normal: %s", exc)
    await message.reply_text(fallback_markdown, parse_mode=ParseMode.MARKDOWN_V2)
