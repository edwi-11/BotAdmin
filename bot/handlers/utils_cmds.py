"""
handlers/utils_cmds.py
Comandos: /del /id /ping /info /descripcion /deldescripcion /pin /npin /send
"""
from __future__ import annotations

import logging
import time

from telegram import MessageEntity, Update
from telegram.constants import ChatMemberStatus, ParseMode
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from config import settings
from database import Database
from utils.action_stickers import send_action_sticker
from utils.activity_stats import get_activity_title
from utils.formatting import error, escape_md, mention
from utils.parsing import resolve_target
from utils.permissions import check_bot_rights, check_executor_is_admin, get_member, is_owner
from utils.rich_message import h, reply_table, user_link

logger = logging.getLogger(__name__)


def _get_db(context: ContextTypes.DEFAULT_TYPE) -> Database:
    return context.application.bot_data["db"]


async def _reply(update: Update, text: str) -> None:
    await update.effective_message.reply_text(text, parse_mode=ParseMode.MARKDOWN_V2)


async def del_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    chat = update.effective_chat
    executor = update.effective_user

    if chat.type not in ("group", "supergroup"):
        await message.reply_text(error("Este comando solo funciona en grupos."))
        return

    executor_check = await check_executor_is_admin(context.bot, chat.id, executor.id)
    if not executor_check.allowed:
        await message.reply_text(error(executor_check.reason))
        return

    bot_rights = await check_bot_rights(context.bot, chat.id)
    if not bot_rights.allowed:
        await message.reply_text(error(bot_rights.reason))
        return

    if not message.reply_to_message:
        await message.reply_text(error("Debes usar /del respondiendo al mensaje que quieres eliminar."))
        return

    reason = " ".join(context.args).strip() or "No especificado"
    target_message_id = message.reply_to_message.message_id

    try:
        await context.bot.delete_message(chat.id, target_message_id)
    except TelegramError as exc:
        await message.reply_text(error(f"No pude eliminar el mensaje: {escape_md(str(exc))}"))
        return

    try:
        await context.bot.delete_message(chat.id, message.message_id)
    except TelegramError:
        pass

    notice_text = (
        f"🗑 *Mensaje eliminado*\n"
        f"🛡 Por: {mention(executor.id, executor.first_name)}\n"
        f"📝 Motivo: {escape_md(reason)}"
    )
    notice_id = await reply_table(update, context, "🗑 Mensaje eliminado", [
        ("🛡 Por", user_link(executor.id, executor.first_name)),
        ("📝 Motivo", h(reason)),
    ], notice_text, reply=False)
    await send_action_sticker(context.bot, chat.id, settings.sticker_del)

    from handlers.ceo_brain import record_pattern  # import perezoso, evita ciclo
    await record_pattern(update, context, "DEL", reason=reason)

    async def _delete_notice_job(job_context: ContextTypes.DEFAULT_TYPE) -> None:
        try:
            await job_context.bot.delete_message(chat.id, notice_id)
        except TelegramError:
            pass

    if notice_id is not None:
        context.job_queue.run_once(_delete_notice_job, when=settings.del_notice_seconds)


async def id_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user

    target_user = user
    if message.reply_to_message and message.reply_to_message.from_user:
        target_user = message.reply_to_message.from_user

    lines = [
        f"🆔 *Información de ID*",
        f"👤 Usuario: {mention(target_user.id, target_user.first_name)}",
        f"🔢 ID de usuario: `{target_user.id}`",
    ]
    if chat.type in ("group", "supergroup", "channel"):
        lines.append(f"👥 ID del grupo: `{chat.id}`")

    await message.reply_text("\n".join(lines), parse_mode=ParseMode.MARKDOWN_V2)


async def ping_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    start = time.perf_counter()
    message = await update.effective_message.reply_text("🏓 Calculando latencia\\.\\.\\.", parse_mode=ParseMode.MARKDOWN_V2)
    elapsed_ms = (time.perf_counter() - start) * 1000
    await message.edit_text(f"🏓 *Pong\\!* Latencia: `{elapsed_ms:.0f} ms`", parse_mode=ParseMode.MARKDOWN_V2)


async def info_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    chat = update.effective_chat
    db = _get_db(context)

    resolved = await resolve_target(update, db, context.args)
    if isinstance(resolved, str):
        # Sin objetivo especificado -> mostrar info del propio usuario
        target = update.effective_user
        target_id, target_name, target_username = target.id, target.first_name, target.username
    else:
        target_id, target_name, target_username = resolved.user_id, resolved.display_name, resolved.username

    groups = await db.count_user_groups(target_id)
    desc = await db.get_user_description(target_id)
    lines = [
        "*ℹ️ Información del usuario*",
        f"👤 Usuario: {mention(target_id, target_name)}",
        f"📛 Username: {escape_md('@' + target_username) if target_username else 'No tiene'}",
        f"🔢 ID: `{target_id}`",
        f"👥 Grupos: {groups}",
    ]
    if desc:
        lines.append(f"📝 Descripción: {escape_md(desc)}")

    await message.reply_text("\n".join(lines), parse_mode=ParseMode.MARKDOWN_V2)


_DESC_MAX = 200


def _desc_target(update: Update):
    """Usuario al que se le pone/quita la descripción: el del mensaje respondido o, si no hay, uno mismo."""
    reply = update.effective_message.reply_to_message
    if reply is not None and reply.from_user is not None:
        return reply.from_user
    return update.effective_user


async def descripcion_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/descripcion <texto>: pone la descripción que se ve en /info. Cualquier usuario puede usarlo,
    sobre sí mismo o respondiendo al mensaje de otro usuario."""
    message = update.effective_message
    target = _desc_target(update)
    if target.is_bot:
        await message.reply_text(error("No se puede poner descripción a un bot."))
        return
    text = " ".join(_text_after_command(message).split())  # sin saltos de línea ni espacios dobles
    if not text:
        await message.reply_text(
            "Uso: /descripcion <texto> (máx. 200 caracteres). Respondiendo a alguien se la pones a esa persona.\n"
            "Para quitarla: /deldescripcion")
        return
    if len(text) > _DESC_MAX:
        await message.reply_text(error(f"La descripción es muy larga ({len(text)}/{_DESC_MAX} caracteres)."))
        return
    if "t.me" in text.lower() or "http" in text.lower() or "www." in text.lower():
        await message.reply_text(error("La descripción no puede llevar enlaces."))
        return
    db = _get_db(context)
    await db.upsert_user(target.id, target.username, target.first_name)
    await db.set_user_description(target.id, text)
    await message.reply_text("✅ Descripción guardada. Se verá en /info.")


async def deldescripcion_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/deldescripcion: elimina la descripción propia o, respondiendo a alguien, la de esa persona."""
    target = _desc_target(update)
    removed = await _get_db(context).delete_user_description(target.id)
    await update.effective_message.reply_text(
        "🗑️ Descripción eliminada." if removed else "Esa persona no tiene ninguna descripción.")


def _text_after_command(message) -> str:
    """Devuelve el texto que sigue al comando, preservando saltos de línea
    y espacios (a diferencia de context.args, que colapsa todo por
    espacios en blanco)."""
    text = message.text or ""
    if message.entities:
        for ent in message.entities:
            if ent.type == MessageEntity.BOT_COMMAND and ent.offset == 0:
                return text[ent.length:].lstrip()
    parts = text.split(maxsplit=1)
    return parts[1] if len(parts) > 1 else ""


async def _pin_command(update: Update, context: ContextTypes.DEFAULT_TYPE, *, notify: bool) -> None:
    message = update.effective_message
    chat = update.effective_chat
    executor = update.effective_user

    if chat.type not in ("group", "supergroup"):
        await message.reply_text(error("Este comando solo funciona en grupos."))
        return

    executor_check = await check_executor_is_admin(context.bot, chat.id, executor.id)
    if not executor_check.allowed:
        await message.reply_text(error(executor_check.reason))
        return

    if not message.reply_to_message:
        await message.reply_text(error("Debes usar este comando respondiendo al mensaje que quieres fijar."))
        return

    me = await context.bot.get_me()
    bot_member = await get_member(context.bot, chat.id, me.id)
    if bot_member is None or not getattr(bot_member, "can_pin_messages", False):
        await message.reply_text(
            error("Al bot le falta el permiso de administrador «Fijar mensajes».")
        )
        return

    try:
        await context.bot.pin_chat_message(
            chat.id, message.reply_to_message.message_id, disable_notification=not notify
        )
    except TelegramError as exc:
        await message.reply_text(error(f"No pude fijar el mensaje: {escape_md(str(exc))}"))
        return


async def pin_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Fija el mensaje respondido SIN notificar a los miembros del grupo."""
    await _pin_command(update, context, notify=False)


async def npin_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Fija el mensaje respondido notificando a los miembros del grupo."""
    await _pin_command(update, context, notify=True)


async def send_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Envía un mensaje como si lo hubiera escrito el bot. Dos formas de uso:
      - /send <texto>                   -> el bot envía ese texto (con su formato).
        Si además se responde a un mensaje, el bot envía el texto RESPONDIENDO
        a ese mensaje (no reenvía el mensaje respondido).
      - responder a un mensaje/foto/    -> SIN texto: el bot reenvía ese
        video/documento con /send          contenido tal cual (sin "Reenviado de").
    """
    message = update.effective_message
    chat = update.effective_chat
    executor = update.effective_user

    if chat.type not in ("group", "supergroup"):
        await message.reply_text(error("Este comando solo funciona en grupos."))
        return

    executor_check = await check_executor_is_admin(context.bot, chat.id, executor.id)
    if not executor_check.allowed:
        await message.reply_text(error(executor_check.reason))
        return

    text_after = _text_after_command(message)
    reply = message.reply_to_message

    try:
        if text_after:
            # Con texto: el bot envía el texto (respondiendo al mensaje respondido, si hay).
            raw = message.text or ""
            shift = len(raw) - len(text_after)
            entities = [
                MessageEntity(type=e.type, offset=e.offset - shift, length=e.length,
                              url=e.url, user=e.user, language=e.language,
                              custom_emoji_id=e.custom_emoji_id)
                for e in (message.entities or [])
                if e.type != MessageEntity.BOT_COMMAND and e.offset >= shift
            ]
            await context.bot.send_message(
                chat.id, text_after, entities=entities or None,
                reply_to_message_id=reply.message_id if reply else None,
                allow_sending_without_reply=True,
            )
        elif reply:
            # Sin texto: se reenvía el mensaje respondido tal cual.
            await context.bot.copy_message(
                chat_id=chat.id,
                from_chat_id=chat.id,
                message_id=reply.message_id,
            )
        else:
            await message.reply_text(
                error("Escribe un mensaje después de /send, o responde a un mensaje/foto con /send.")
            )
            return
    except TelegramError as exc:
        await message.reply_text(error(f"No pude enviar el mensaje: {escape_md(str(exc))}"))
        return

    try:
        await context.bot.delete_message(chat.id, message.message_id)
    except TelegramError:
        pass  # Si no se pudo borrar (falta permiso), no es crítico.


async def stickerid_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/stickerid — respondé a un sticker con este comando y el bot te
    devuelve su file_id, para usarlo en STICKER_BAN / STICKER_MUTE /
    STICKER_BRB / STICKER_BRB_BACK / STICKER_DEL en el archivo .env."""
    message = update.effective_message
    reply = message.reply_to_message

    if not reply or not reply.sticker:
        await message.reply_text(
            "Respondé a un sticker con /stickerid para obtener su ID\\.",
            parse_mode=ParseMode.MARKDOWN_V2,
        )
        return

    file_id = reply.sticker.file_id
    await message.reply_text(
        f"🆔 ID de este sticker:\n`{escape_md(file_id)}`",
        parse_mode=ParseMode.MARKDOWN_V2,
    )
