"""
handlers/mod_audit.py
Registro silencioso de lo que pasa con los miembros de cada grupo, para las
estadísticas del panel (fase 1). No responde nada en los chats.

Escucha los cambios de estado de miembros (ChatMemberHandler.CHAT_MEMBER; el bot
debe ser administrador del grupo para que Telegram se los envíe) y guarda:

  * member_state  -> quién está baneado / silenciado AHORA (Telegram no deja
                     listarlos). Se actualiza con TODO cambio, incluso los que
                     hace el propio bot (captcha, xmod, advertencias...).
  * member_events -> acciones de un ADMIN HUMANO usando las opciones nativas de
                     Telegram (ban, unban, mute, unmute, kick). Lo hecho con
                     comandos del bot NO se repite aquí: ya queda en mod_logs.

Es un handler pasivo: nunca lanza excepciones y no corta a los demás handlers
(vive en su propio grupo, -9).
"""
from __future__ import annotations

import logging
from typing import Any, Optional

from telegram import Update
from telegram.constants import ChatType
from telegram.ext import ContextTypes

logger = logging.getLogger(__name__)

_IN_CHAT = {"member", "administrator", "creator", "restricted"}


def member_state_of(member: Any) -> Optional[str]:
    """'banned' | 'muted' | None según el ChatMember de Telegram."""
    status = getattr(member, "status", None)
    if status == "kicked":
        return "banned"
    if status == "restricted" and getattr(member, "can_send_messages", True) is False:
        return "muted"
    return None


def until_ts_of(member: Any) -> Optional[int]:
    """Fecha de fin (epoch) de un baneo/silencio; None = permanente."""
    until = getattr(member, "until_date", None)
    if until is None:
        return None
    try:
        ts = int(until.timestamp())
    except (AttributeError, OverflowError, OSError, ValueError):
        return None
    return ts if ts > 0 else None


def classify_action(old: Any, new: Any) -> Optional[str]:
    """Acción de moderación que representa el cambio old -> new (o None)."""
    old_state, new_state = member_state_of(old), member_state_of(new)
    if new_state == "banned" and old_state != "banned":
        return "ban"
    if old_state == "banned" and new_state != "banned":
        return "unban"
    if new_state == "muted" and old_state != "muted":
        return "mute"
    if old_state == "muted" and new_state is None and new.status in _IN_CHAT:
        return "unmute"
    if new.status == "left" and old.status in _IN_CHAT:
        return "kick"   # lo sacó otra persona (si se fue solo, actor == víctima y se ignora)
    return None


async def _audit(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    result = update.chat_member
    if result is None or result.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return
    chat, actor = result.chat, result.from_user
    old, new = result.old_chat_member, result.new_chat_member
    victim = new.user
    if victim.id == context.bot.id:
        return

    db = context.application.bot_data["db"]

    old_state, new_state = member_state_of(old), member_state_of(new)
    if new_state is not None:
        if new_state != old_state or until_ts_of(new) != until_ts_of(old):
            await db.set_member_state(
                chat.id, victim.id, new_state, until_ts_of(new),
                actor.id if actor else None, actor.full_name if actor else None, bool(actor and actor.is_bot),
                victim.full_name, victim.username,
            )
    elif old_state is not None:
        await db.clear_member_state(chat.id, victim.id)

    # Evento: solo acciones de un admin humano (el bot y los propios usuarios no cuentan).
    if actor is None or actor.is_bot or actor.id == context.bot.id or actor.id == victim.id:
        return
    action = classify_action(old, new)
    if action is None:
        return
    until = until_ts_of(new) if action in ("ban", "mute") else None
    await db.add_member_event(chat.id, chat.title, action, actor.id, actor.full_name, victim.id, victim.full_name, until)


async def on_member_audit(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        await _audit(update, context)
    except Exception:  # noqa: BLE001  (registro pasivo: jamás debe afectar al bot)
        logger.exception("mod_audit: no se pudo registrar el cambio de miembro")
