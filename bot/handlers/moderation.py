"""
handlers/moderation.py
Comandos de moderación: /ban /kick /mute /unmute /unban
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from telegram import ChatPermissions, Update
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import ContextTypes

import config
from config import settings
from database import Database
from utils.action_stickers import send_action_sticker
from utils.formatting import error, escape_md, humanize_seconds, mention, success
from utils.parsing import resolve_target
from handlers.appeals import appeal_markup, dm_sanction, open_case
from utils.rich_message import h, reply_table, user_link
from utils.permissions import can_moderate, check_bot_rights, check_executor_is_admin
from utils.time_parser import parse_duration

logger = logging.getLogger(__name__)


def _get_db(context: ContextTypes.DEFAULT_TYPE) -> Database:
    return context.application.bot_data["db"]


async def _reply(update: Update, text: str) -> None:
    await update.effective_message.reply_text(text, parse_mode=ParseMode.MARKDOWN_V2)


async def _guard_group(update: Update) -> bool:
    if update.effective_chat is None or update.effective_chat.type not in ("group", "supergroup"):
        await update.effective_message.reply_text(
            error("Este comando solo funciona en grupos o supergrupos.")
        )
        return False
    return True


async def _delete_replied_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Borra el mensaje al que se respondió (usado por /delban /delkick /delwarn)."""
    message = update.effective_message
    if message.reply_to_message is None:
        return
    try:
        await context.bot.delete_message(update.effective_chat.id, message.reply_to_message.message_id)
    except TelegramError as exc:
        logger.warning("No se pudo borrar el mensaje respondido: %s", exc)


async def _ban_impl(update: Update, context: ContextTypes.DEFAULT_TYPE, delete_replied: bool) -> None:
    if not await _guard_group(update):
        return
    db = _get_db(context)
    chat = update.effective_chat
    executor = update.effective_user

    bot_rights = await check_bot_rights(context.bot, chat.id)
    if not bot_rights.allowed:
        await _reply(update, error(bot_rights.reason))
        return

    resolved = await resolve_target(update, db, context.args)
    if isinstance(resolved, str):
        await _reply(update, error(resolved))
        return

    perm = await can_moderate(context.bot, chat.id, executor.id, resolved.user_id)
    if not perm.allowed:
        await _reply(update, error(perm.reason))
        return

    reason = " ".join(resolved.remaining_args).strip() or "No especificado"

    if delete_replied:
        await _delete_replied_message(update, context)

    try:
        await context.bot.ban_chat_member(chat.id, resolved.user_id)
    except TelegramError as exc:
        await _reply(update, error(f"No pude banear al usuario: {escape_md(str(exc))}"))
        return

    await db.add_log("ban", executor.id, executor.first_name, resolved.user_id,
                      resolved.display_name, chat.id, chat.title, reason)

    text = (
        f"🔨 *Usuario baneado*\n"
        f"👤 Usuario: {mention(resolved.user_id, resolved.display_name)}\n"
        f"🛡 Administrador: {mention(executor.id, executor.first_name)}\n"
        f"📝 Motivo: {escape_md(reason)}"
    )
    await reply_table(update, context, "🔨 Usuario baneado", [
        ("👤 Usuario", user_link(resolved.user_id, resolved.display_name)),
        ("🛡 Administrador", user_link(executor.id, executor.first_name)),
        ("📝 Motivo", h(reason)),
    ], text)
    await send_action_sticker(context.bot, chat.id, settings.sticker_ban)

    # Apelación: el baneado ya no ve el grupo, así que se le avisa por privado.
    case_id = await open_case(context, chat, "ban", resolved.user_id, resolved.display_name, reason, executor)
    if case_id:
        await dm_sanction(context, case_id, resolved.user_id, "ban", chat.title, reason, executor.first_name)

    from handlers.ceo_brain import record_pattern  # import perezoso, evita ciclo
    await record_pattern(update, context, "BAN", reason=reason)


async def ban_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _ban_impl(update, context, delete_replied=False)


async def delban_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/delban [@usuario|ID|responder] [motivo] — igual que /ban, pero además
    borra el mensaje al que se respondió (si se usó respondiendo a uno)."""
    await _ban_impl(update, context, delete_replied=True)


async def _kick_impl(update: Update, context: ContextTypes.DEFAULT_TYPE, delete_replied: bool) -> None:
    if not await _guard_group(update):
        return
    db = _get_db(context)
    chat = update.effective_chat
    executor = update.effective_user

    bot_rights = await check_bot_rights(context.bot, chat.id)
    if not bot_rights.allowed:
        await _reply(update, error(bot_rights.reason))
        return

    resolved = await resolve_target(update, db, context.args)
    if isinstance(resolved, str):
        await _reply(update, error(resolved))
        return

    perm = await can_moderate(context.bot, chat.id, executor.id, resolved.user_id)
    if not perm.allowed:
        await _reply(update, error(perm.reason))
        return

    reason = " ".join(resolved.remaining_args).strip() or "No especificado"

    if delete_replied:
        await _delete_replied_message(update, context)

    try:
        await context.bot.ban_chat_member(chat.id, resolved.user_id)
        await context.bot.unban_chat_member(chat.id, resolved.user_id, only_if_banned=True)
    except TelegramError as exc:
        await _reply(update, error(f"No pude expulsar al usuario: {escape_md(str(exc))}"))
        return

    await db.add_log("kick", executor.id, executor.first_name, resolved.user_id,
                      resolved.display_name, chat.id, chat.title, reason)

    text = (
        f"👢 *Usuario expulsado*\n"
        f"👤 Usuario: {mention(resolved.user_id, resolved.display_name)}\n"
        f"🛡 Administrador: {mention(executor.id, executor.first_name)}\n"
        f"📝 Motivo: {escape_md(reason)}"
    )
    await reply_table(update, context, "👢 Usuario expulsado", [
        ("👤 Usuario", user_link(resolved.user_id, resolved.display_name)),
        ("🛡 Administrador", user_link(executor.id, executor.first_name)),
        ("📝 Motivo", h(reason)),
    ], text)
    await send_action_sticker(context.bot, chat.id, settings.sticker_completado)

    case_id = await open_case(context, chat, "kick", resolved.user_id, resolved.display_name, reason, executor)
    if case_id:
        await dm_sanction(context, case_id, resolved.user_id, "kick", chat.title, reason, executor.first_name)

    from handlers.ceo_brain import record_pattern  # import perezoso, evita ciclo
    await record_pattern(update, context, "KICK", reason=reason)


async def kick_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _kick_impl(update, context, delete_replied=False)


async def delkick_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/delkick [@usuario|ID|responder] [motivo] — igual que /kick, pero
    además borra el mensaje al que se respondió."""
    await _kick_impl(update, context, delete_replied=True)


async def mute_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _guard_group(update):
        return
    db = _get_db(context)
    chat = update.effective_chat
    executor = update.effective_user

    bot_rights = await check_bot_rights(context.bot, chat.id)
    if not bot_rights.allowed:
        await _reply(update, error(bot_rights.reason))
        return

    resolved = await resolve_target(update, db, context.args)
    if isinstance(resolved, str):
        await _reply(update, error(resolved))
        return

    perm = await can_moderate(context.bot, chat.id, executor.id, resolved.user_id)
    if not perm.allowed:
        await _reply(update, error(perm.reason))
        return

    duration = None
    remaining = resolved.remaining_args
    if remaining:
        duration = parse_duration(remaining[0])
        if duration is not None:
            remaining = remaining[1:]

    reason = " ".join(remaining).strip() or "No especificado"
    until_date = datetime.now(timezone.utc) + duration if duration else None

    try:
        await context.bot.restrict_chat_member(
            chat.id,
            resolved.user_id,
            permissions=ChatPermissions(can_send_messages=False, can_send_other_messages=False,
                                         can_send_polls=False, can_add_web_page_previews=False),
            until_date=until_date,
        )
    except TelegramError as exc:
        await _reply(update, error(f"No pude silenciar al usuario: {escape_md(str(exc))}"))
        return

    await db.add_log("mute", executor.id, executor.first_name, resolved.user_id,
                      resolved.display_name, chat.id, chat.title, reason)

    text = (
        f"🔇 *Usuario silenciado*\n"
        f"👤 Usuario: {mention(resolved.user_id, resolved.display_name)}\n"
        f"🛡 Administrador: {mention(executor.id, executor.first_name)}\n"
        f"⏱ Duración: {'Permanente' if not duration else escape_md(str(duration))}\n"
        f"📝 Motivo: {escape_md(reason)}"
    )
    case_id = await open_case(context, chat, "mute", resolved.user_id, resolved.display_name, reason, executor)
    await reply_table(update, context, "🔇 Usuario silenciado", [
        ("👤 Usuario", user_link(resolved.user_id, resolved.display_name)),
        ("🛡 Administrador", user_link(executor.id, executor.first_name)),
        ("⏱ Duración", "Permanente" if not duration else h(humanize_seconds(int(duration.total_seconds())))),
        ("📝 Motivo", h(reason)),
    ], text, reply_markup=appeal_markup(context, case_id) if case_id else None)
    await send_action_sticker(context.bot, chat.id, settings.sticker_mute)

    from handlers.ceo_brain import record_pattern  # import perezoso, evita ciclo
    duration_seconds = int(duration.total_seconds()) if duration else None
    await record_pattern(update, context, "MUTE", reason=reason, duration_seconds=duration_seconds)


async def unmute_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _guard_group(update):
        return
    db = _get_db(context)
    chat = update.effective_chat
    executor = update.effective_user

    bot_rights = await check_bot_rights(context.bot, chat.id)
    if not bot_rights.allowed:
        await _reply(update, error(bot_rights.reason))
        return

    executor_check = await check_executor_is_admin(context.bot, chat.id, executor.id)
    if not executor_check.allowed:
        await _reply(update, error(executor_check.reason))
        return

    resolved = await resolve_target(update, db, context.args)
    if isinstance(resolved, str):
        await _reply(update, error(resolved))
        return

    try:
        chat_full = await context.bot.get_chat(chat.id)
        default_perms = chat_full.permissions or ChatPermissions(
            can_send_messages=True, can_send_other_messages=True,
            can_send_polls=True, can_add_web_page_previews=True,
        )
        await context.bot.restrict_chat_member(chat.id, resolved.user_id, permissions=default_perms)
    except TelegramError as exc:
        await _reply(update, error(f"No pude reactivar al usuario: {escape_md(str(exc))}"))
        return

    await db.add_log("unmute", executor.id, executor.first_name, resolved.user_id,
                      resolved.display_name, chat.id, chat.title, None)

    text = (
        f"🔊 *Usuario reactivado*\n"
        f"👤 Usuario: {mention(resolved.user_id, resolved.display_name)}\n"
        f"🛡 Administrador: {mention(executor.id, executor.first_name)}"
    )
    await reply_table(update, context, "🔊 Usuario reactivado", [
        ("👤 Usuario", user_link(resolved.user_id, resolved.display_name)),
        ("🛡 Administrador", user_link(executor.id, executor.first_name)),
    ], text)
    await send_action_sticker(context.bot, chat.id, settings.sticker_completado)


async def _warn_impl(update: Update, context: ContextTypes.DEFAULT_TYPE, delete_replied: bool) -> None:
    """Agrega una advertencia. Al llegar al límite configurado (por defecto 3),
    aplica el castigo configurado en el menú ⚙️ → ❗ Advertencias
    (mute/kick/ban) y reinicia el contador del usuario."""
    if not await _guard_group(update):
        return
    db = _get_db(context)
    chat = update.effective_chat
    executor = update.effective_user

    bot_rights = await check_bot_rights(context.bot, chat.id)
    if not bot_rights.allowed:
        await _reply(update, error(bot_rights.reason))
        return

    resolved = await resolve_target(update, db, context.args)
    if isinstance(resolved, str):
        await _reply(update, error(resolved))
        return

    perm = await can_moderate(context.bot, chat.id, executor.id, resolved.user_id)
    if not perm.allowed:
        await _reply(update, error(perm.reason))
        return

    reason = " ".join(resolved.remaining_args).strip() or "No especificado"

    if delete_replied:
        await _delete_replied_message(update, context)

    settings = await db.get_group_settings(chat.id)
    count = await db.add_warning(chat.id, resolved.user_id)

    await db.add_log("warn", executor.id, executor.first_name, resolved.user_id,
                      resolved.display_name, chat.id, chat.title, reason)

    from handlers.ceo_brain import record_pattern  # import perezoso, evita ciclo
    await record_pattern(update, context, "WARN", reason=reason)

    if count < settings.warn_limit:
        text = (
            f"❗ *Advertencia registrada*\n"
            f"👤 Usuario: {mention(resolved.user_id, resolved.display_name)}\n"
            f"🛡 Administrador: {mention(executor.id, executor.first_name)}\n"
            f"📝 Motivo: {escape_md(reason)}\n"
            f"🔢 Advertencias: *{count}/{settings.warn_limit}*"
        )
        case_id = await open_case(context, chat, "warn", resolved.user_id, resolved.display_name, reason, executor)
        await reply_table(update, context, "❗ Advertencia registrada", [
            ("👤 Usuario", user_link(resolved.user_id, resolved.display_name)),
            ("🛡 Administrador", user_link(executor.id, executor.first_name)),
            ("📝 Motivo", h(reason)),
            ("🔢 Advertencias", f"<b>{count}/{settings.warn_limit}</b>"),
        ], text, reply_markup=appeal_markup(context, case_id) if case_id else None)
        return

    # Se alcanzó el límite: aplicar castigo configurado y reiniciar el contador.
    await db.reset_warnings(chat.id, resolved.user_id)
    punishment_text = await _apply_warn_punishment(context, chat.id, resolved.user_id, settings)

    text = (
        f"❗ *{mention(resolved.user_id, resolved.display_name)} recibió {count} advertencias*\n"
        f"🛡 Administrador: {mention(executor.id, executor.first_name)}\n"
        f"📝 Motivo: {escape_md(reason)}\n"
        f"{escape_md(punishment_text)}"
    )
    case_id = await open_case(context, chat, "warn", resolved.user_id, resolved.display_name,
                              f"{reason} ({punishment_text})", executor)
    await reply_table(update, context, f"❗ {resolved.display_name} recibió {count} advertencias", [
        ("👤 Usuario", user_link(resolved.user_id, resolved.display_name)),
        ("🛡 Administrador", user_link(executor.id, executor.first_name)),
        ("📝 Motivo", h(reason)),
        ("⚖️ Castigo", h(punishment_text)),
    ], text, reply_markup=appeal_markup(context, case_id) if case_id else None)
    # Si el castigo lo saca del grupo (ban/kick) ya no verá la tabla: se le avisa por privado.
    if case_id and settings.warn_action in ("ban", "kick"):
        await dm_sanction(context, case_id, resolved.user_id, "warn", chat.title,
                          f"{reason} ({punishment_text})", executor.first_name)


async def warn_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _warn_impl(update, context, delete_replied=False)


async def delwarn_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/delwarn [@usuario|ID|responder] [motivo] — igual que /warn, pero
    además borra el mensaje al que se respondió."""
    await _warn_impl(update, context, delete_replied=True)


async def _apply_warn_punishment(context: ContextTypes.DEFAULT_TYPE, chat_id: int, user_id: int, settings) -> str:
    """Aplica el castigo configurado para advertencias y devuelve una línea describiéndolo."""
    try:
        if settings.warn_action == "ban":
            await context.bot.ban_chat_member(chat_id, user_id)
            return "🔨 Castigo aplicado: usuario baneado."
        if settings.warn_action == "kick":
            await context.bot.ban_chat_member(chat_id, user_id)
            await context.bot.unban_chat_member(chat_id, user_id, only_if_banned=True)
            return "👢 Castigo aplicado: usuario expulsado."
        # mute (por defecto)
        until_date = None
        if settings.warn_mute_seconds > 0:
            until_date = datetime.now(timezone.utc) + timedelta(seconds=settings.warn_mute_seconds)
        await context.bot.restrict_chat_member(
            chat_id, user_id,
            permissions=ChatPermissions(can_send_messages=False, can_send_other_messages=False,
                                         can_send_polls=False, can_add_web_page_previews=False),
            until_date=until_date,
        )
        duration_text = "permanentemente" if settings.warn_mute_seconds == 0 else \
            f"por {humanize_seconds(settings.warn_mute_seconds)}"
        return f"🔇 Castigo aplicado: silenciado {duration_text}."
    except TelegramError as exc:
        return f"⚠️ No se pudo aplicar el castigo automáticamente: {exc}"


async def unwarn_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/unwarn [@usuario|ID|responder] — quita una advertencia."""
    if not await _guard_group(update):
        return
    db = _get_db(context)
    chat = update.effective_chat
    executor = update.effective_user

    executor_check = await check_executor_is_admin(context.bot, chat.id, executor.id)
    if not executor_check.allowed:
        await _reply(update, error(executor_check.reason))
        return

    resolved = await resolve_target(update, db, context.args)
    if isinstance(resolved, str):
        await _reply(update, error(resolved))
        return

    count = await db.remove_warning(chat.id, resolved.user_id)
    settings = await db.get_group_settings(chat.id)

    await db.add_log("unwarn", executor.id, executor.first_name, resolved.user_id,
                      resolved.display_name, chat.id, chat.title, None)

    text = (
        f"✅ *Advertencia retirada*\n"
        f"👤 Usuario: {mention(resolved.user_id, resolved.display_name)}\n"
        f"🛡 Administrador: {mention(executor.id, executor.first_name)}\n"
        f"🔢 Advertencias: *{count}/{settings.warn_limit}*"
    )
    await reply_table(update, context, "✅ Advertencia retirada", [
        ("👤 Usuario", user_link(resolved.user_id, resolved.display_name)),
        ("🛡 Administrador", user_link(executor.id, executor.first_name)),
        ("🔢 Advertencias", f"<b>{count}/{settings.warn_limit}</b>"),
    ], text)
    # Ojo: acá arriba "settings" es la variable local de db.get_group_settings,
    # no el config global — para el sticker genérico hay que ir por el módulo.
    await send_action_sticker(context.bot, chat.id, config.settings.sticker_completado)


async def unban_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _guard_group(update):
        return
    db = _get_db(context)
    chat = update.effective_chat
    executor = update.effective_user

    bot_rights = await check_bot_rights(context.bot, chat.id)
    if not bot_rights.allowed:
        await _reply(update, error(bot_rights.reason))
        return

    executor_check = await check_executor_is_admin(context.bot, chat.id, executor.id)
    if not executor_check.allowed:
        await _reply(update, error(executor_check.reason))
        return

    resolved = await resolve_target(update, db, context.args)
    if isinstance(resolved, str):
        await _reply(update, error(resolved))
        return

    try:
        await context.bot.unban_chat_member(chat.id, resolved.user_id, only_if_banned=True)
    except TelegramError as exc:
        await _reply(update, error(f"No pude desbanear al usuario: {escape_md(str(exc))}"))
        return

    await db.add_log("unban", executor.id, executor.first_name, resolved.user_id,
                      resolved.display_name, chat.id, chat.title, None)

    text = (
        f"♻️ *Usuario desbaneado*\n"
        f"👤 Usuario: {mention(resolved.user_id, resolved.display_name)}\n"
        f"🛡 Administrador: {mention(executor.id, executor.first_name)}"
    )
    await reply_table(update, context, "♻️ Usuario desbaneado", [
        ("👤 Usuario", user_link(resolved.user_id, resolved.display_name)),
        ("🛡 Administrador", user_link(executor.id, executor.first_name)),
    ], text)
    await send_action_sticker(context.bot, chat.id, settings.sticker_completado)
