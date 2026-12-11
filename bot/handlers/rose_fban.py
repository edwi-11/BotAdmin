"""
handlers/rose_fban.py
Registro silencioso de los /fban que los ADMINS hacen con otro bot de
federaciones (por ejemplo MissRose) dentro de un grupo, para que cuenten en las
estadísticas de la mini app (pestaña Admins e Historial, acción "Fban").

Qué detecta (solo en grupos, solo si lo escribe un admin humano del grupo):
  /fban@MissRose_bot usuario motivo        (dirigido a otro bot)
  /fban usuario motivo                      (sin @) -> solo si este grupo NO
                                            usa la federación propia de CEO,
                                            porque en ese caso el comando lo
                                            atiende CEO.
  Se ignora /fban@<este bot>: ese lo atiende federations.py.

El usuario se toma de: mensaje respondido, mención, @username o ID. Si no se
puede identificar, igual se registra el /fban con el texto tal cual.

Solo cuenta en grupos activados en CEO. Es pasivo: no responde nada y nunca lanza excepciones (grupo -8, no bloquea).
No puede saber si el otro bot aceptó o rechazó el comando: cuenta el intento
de un admin del grupo.
"""
from __future__ import annotations

import logging
import re
from typing import Optional

from telegram import MessageEntity, Update
from telegram.constants import ChatMemberStatus, ChatType
from telegram.ext import ContextTypes

from utils.parsing import resolve_target

logger = logging.getLogger(__name__)

FBAN_PATTERN = r"^/fban(?:@\w+)?(?:\s|$)"
_FBAN_RE = re.compile(r"^/fban(?:@(\w+))?(?:\s+(.*))?$", re.IGNORECASE | re.DOTALL)


async def _is_group_admin(context: ContextTypes.DEFAULT_TYPE, chat_id: int, user_id: int) -> bool:
    try:
        member = await context.bot.get_chat_member(chat_id, user_id)
    except Exception:  # noqa: BLE001
        return False
    return member.status in (ChatMemberStatus.OWNER, ChatMemberStatus.ADMINISTRATOR)


async def _record(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not message or not chat or not user or user.is_bot or not message.text:
        return
    if chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return
    m = _FBAN_RE.match(message.text.strip())
    if not m:
        return
    mentioned_bot, rest = m.group(1), (m.group(2) or "").strip()
    me = (context.bot.username or "").lower()

    db = context.application.bot_data.get("db")
    if db is None:
        return

    if not await db.is_group_activated(chat.id):
        return  # solo grupos donde CEO está activo (los que salen en las estadísticas)

    if mentioned_bot:
        if mentioned_bot.lower() == me:
            return  # dirigido a CEO: lo atiende federations.py
    else:
        # Sin @: si el grupo usa la federación de CEO, el comando es de CEO.
        if await db.get_group_fed(chat.id) is not None:
            return

    if not await _is_group_admin(context, chat.id, user.id):
        return

    args = rest.split() if rest else []
    target_id: Optional[int] = None
    target_name: Optional[str] = None
    reason_args = args

    # Mención con nombre (sin @username): viene como entidad text_mention.
    mention = next((e for e in (message.entities or [])
                    if e.type == MessageEntity.TEXT_MENTION and e.user), None)
    if mention and not message.reply_to_message:
        target_id, target_name = mention.user.id, mention.user.full_name
        mention_text = message.text[mention.offset:mention.offset + mention.length]
        reason_args = " ".join(args).replace(mention_text, "", 1).split()
    else:
        resolved = await resolve_target(update, db, args)
        if isinstance(resolved, str):
            if args:  # no se pudo identificar: se guarda lo que escribió
                target_name, reason_args = args[0], args[1:]
        else:
            target_id, target_name, reason_args = resolved.user_id, resolved.display_name, resolved.remaining_args

    if target_id is None and not target_name:
        return  # /fban vacío: nada que registrar

    reason = " ".join(reason_args).strip() or "No especificado"
    await db.add_log(
        "fban", user.id, user.first_name, target_id, target_name,
        chat.id, chat.title, reason,
    )


async def on_foreign_fban(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        await _record(update, context)
    except Exception:  # noqa: BLE001  (registro pasivo: jamás debe afectar al bot)
        logger.exception("rose_fban: no se pudo registrar el /fban")
