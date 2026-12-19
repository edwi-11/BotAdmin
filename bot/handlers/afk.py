"""
handlers/afk.py
Sistema AFK / BRB.

- Escribiendo "brb" (sin necesidad de "/") a inicio de mensaje, opcionalmente
  seguido de un motivo (ej. "brb almorzando"), se activa el estado AFK.
  También se mantiene /brb como alias por compatibilidad.
- Al responder o mencionar a un usuario AFK: se muestra su motivo y tiempo ausente.
- Al escribir cualquier mensaje, si el usuario estaba AFK, se desactiva
  automáticamente y se muestra un mensaje de bienvenida (una sola vez).
- El AFK puede activarse/desactivarse por grupo desde el menú de botones
  (⚙️ Configuración → 💤 AFK / BRB).

Rendimiento: el estado AFK se mantiene en un diccionario en memoria
(`context.application.bot_data["afk_cache"]`), indexado por user_id,
por lo que no se recorre la base de datos en cada mensaje. La base de
datos solo se usa para persistir el estado entre reinicios.
"""
from __future__ import annotations

import logging
import re
import time
from typing import Optional

from telegram import MessageEntity, Update
from telegram.constants import MessageEntityType, ParseMode
from telegram.ext import ContextTypes

from config import settings
from database import AfkRecord, Database
from utils.action_stickers import send_action_sticker
from utils.formatting import escape_md, humanize_seconds, mention
from utils.permissions import is_owner
from utils.rich_message import h, reply_table, user_link

logger = logging.getLogger(__name__)

# Coincide con "brb" al inicio del mensaje (sin importar mayúsculas/minúsculas),
# seguido opcionalmente de un motivo. No dispara con palabras como "brbrb".
_BRB_TEXT_PATTERN = re.compile(r"^brb\b[\s:,-]*(.*)$", re.IGNORECASE | re.DOTALL)
# "brb" como ÚLTIMA palabra del mensaje ("oh viene el brb", "ya vengo, brb!").
# \b evita que dispare con "unbrb" o "brbrb".
_BRB_END_PATTERN = re.compile(r"\bbrb\b[\s.!?¡¿,;:)\]]*$", re.IGNORECASE)
# "unbrb" (sin "/"), sola o seguida de cualquier cosa al inicio del mensaje.
_UNBRB_TEXT_PATTERN = re.compile(r"^unbrb\b", re.IGNORECASE)
# "top brb" (sin "/"): ranking de tiempo acumulado en BRB. Se evalúa ANTES que los
# patrones de brb porque "top brb" termina en la palabra "brb".
_TOP_BRB_PATTERN = re.compile(r"^top\s+brb\s*$", re.IGNORECASE)


def _get_db(context: ContextTypes.DEFAULT_TYPE) -> Database:
    return context.application.bot_data["db"]


def _get_cache(context: ContextTypes.DEFAULT_TYPE) -> dict[int, AfkRecord]:
    return context.application.bot_data["afk_cache"]


async def load_afk_cache(db: Database) -> dict[int, AfkRecord]:
    """Carga el estado AFK persistido en la base de datos hacia memoria al iniciar el bot."""
    records = await db.get_all_afk()
    cache = {record.user_id: record for record in records}
    logger.info("Caché AFK cargada con %d usuario(s).", len(cache))
    return cache


async def _record_brb_time(db: Database, record: AfkRecord) -> None:
    """Suma al acumulado del grupo donde se activó el BRB el periodo que acaba de terminar.
    Nunca rompe el flujo BRB si falla."""
    if record.group_id is None:
        return
    elapsed = int(time.time()) - record.since
    if elapsed <= 0:
        return
    try:
        await db.add_brb_time(record.group_id, record.user_id, elapsed)
    except Exception:  # noqa: BLE001
        logger.exception("No se pudo guardar el tiempo BRB de %s", record.user_id)


def _brb_keyboard(scope: str):
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("• 📍 GRUPO •" if scope == "group" else "📍 GRUPO", callback_data="brbtop_g"),
        InlineKeyboardButton("• 🌎 GLOBAL •" if scope == "global" else "🌎 GLOBAL", callback_data="brbtop_w"),
    ]])


async def top_brb_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """`top BRB` o /topbrb: imagen con el TOP 10 de tiempo acumulado en BRB (botones GRUPO / GLOBAL)."""
    from utils.brb_image import build_brb_image  # import perezoso: Pillow solo al usarlo

    chat, message = update.effective_chat, update.effective_message
    if chat is None or message is None:
        return
    if chat.type not in ("group", "supergroup"):
        await message.reply_text("Este comando solo funciona en grupos.")
        return
    result = await build_brb_image(context.bot, _get_db(context), chat, _get_cache(context))
    if result is None:
        await message.reply_text("Todavía nadie tiene tiempo acumulado en BRB en este grupo.")
        return
    await message.reply_photo(photo=result.photo, caption=result.caption, reply_markup=_brb_keyboard("group"))


async def top_brb_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Botones GRUPO / GLOBAL de /topbrb: editan la misma imagen."""
    from telegram import InputMediaPhoto
    from telegram.error import BadRequest
    from utils.brb_image import build_brb_image

    query = update.callback_query
    scope = "global" if (query.data or "").endswith("_w") else "group"
    result = await build_brb_image(context.bot, _get_db(context), update.effective_chat, _get_cache(context), scope)
    if result is None:
        await query.answer("Todavía no hay tiempo acumulado en BRB.", show_alert=True)
        return
    try:
        await query.edit_message_media(
            media=InputMediaPhoto(result.photo, filename=f"top_brb_{scope}.png", caption=result.caption),
            reply_markup=_brb_keyboard(scope),
        )
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            logger.warning("No se pudo editar el top BRB: %s", exc)
    await query.answer()


async def _is_afk_enabled_here(db: Database, chat) -> bool:
    if chat.type not in ("group", "supergroup"):
        return True
    settings = await db.get_group_settings(chat.id)
    return settings.afk_enabled


async def _activate_afk(
    update: Update, context: ContextTypes.DEFAULT_TYPE, reason: Optional[str], quiet_if_disabled: bool = False
) -> None:
    user = update.effective_user
    chat = update.effective_chat
    db = _get_db(context)
    cache = _get_cache(context)

    if not await _is_afk_enabled_here(db, chat):
        if not quiet_if_disabled:
            await update.effective_message.reply_text(
                "⚠️ El estado AFK está desactivado en este grupo\\.", parse_mode=ParseMode.MARKDOWN_V2
            )
        return

    previous = cache.get(user.id)
    if previous is not None:  # BRB anterior que no se había cerrado: se contabiliza antes de reiniciar el reloj
        await _record_brb_time(db, previous)

    record = await db.set_afk(
        user_id=user.id,
        first_name=user.first_name,
        username=user.username,
        group_id=chat.id if chat.type in ("group", "supergroup") else None,
        group_name=chat.title if chat.type in ("group", "supergroup") else None,
        reason=reason,
    )
    cache[user.id] = record

    reason_display = escape_md(reason) if reason else "No especificado"
    text = (
        f"💤 *{mention(user.id, user.first_name)} ahora está ausente \\(AFK\\)*\n"
        f"📝 Motivo: {reason_display}"
    )
    await reply_table(update, context, "💤 Ahora está AFK", [
        ("👤 Usuario", user_link(user.id, user.first_name)),
        ("📝 Motivo", h(reason or "No especificado")),
    ], text)
    await send_action_sticker(context.bot, chat.id, settings.sticker_brb)


async def brb_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Alias de compatibilidad: /brb [motivo]. El uso recomendado es escribir "brb" directamente."""
    reason = " ".join(context.args).strip() or None
    await _activate_afk(update, context, reason)


async def brb_text_trigger(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """
    Detecta el mensaje de texto plano "brb" (sin "/") al inicio del mensaje.
    Devuelve True si el mensaje fue consumido como activación de AFK.
    """
    message = update.effective_message
    user = update.effective_user
    if message is None or user is None or user.is_bot:
        return False

    text = (message.text or "").strip()
    if _TOP_BRB_PATTERN.match(text):
        await top_brb_command(update, context)
        return True
    match = _BRB_TEXT_PATTERN.match(text)
    if match:
        # "brb almorzando" -> brb al INICIO, lo que sigue es el motivo.
        await _activate_afk(update, context, match.group(1).strip() or None)
        return True

    if _BRB_END_PATTERN.search(text):
        # "oh viene el brb" -> brb como ÚLTIMA palabra, sin motivo. Si el AFK
        # está apagado en el grupo no avisamos (es una frase casual).
        await _activate_afk(update, context, None, quiet_if_disabled=True)
        return True
    return False


async def unbrb_text_trigger(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """
    Detecta el mensaje de texto plano "unbrb" (sin "/"), respondiendo al
    mensaje de la persona a la que se le quiere sacar el estado BRB/AFK a
    la fuerza. Solo el propietario del bot, o alguien a quien el
    propietario le haya dado el permiso "unbrb" con /permiso, puede
    usarlo. Devuelve True si el mensaje fue consumido (sea que haya
    funcionado o no), para que no siga cayendo en otros handlers de texto
    plano.
    """
    message = update.effective_message
    user = update.effective_user
    if message is None or user is None or user.is_bot:
        return False

    text = (message.text or "").strip()
    if not _UNBRB_TEXT_PATTERN.match(text):
        return False

    db = _get_db(context)
    if not (is_owner(user.id) or await db.has_permission(user.id, "unbrb")):
        # No tiene permiso: no reaccionamos ni damos pistas de que este
        # comando existe, dejamos que el mensaje siga su curso normal.
        return False

    target = message.reply_to_message.from_user if message.reply_to_message else None
    if target is None:
        await message.reply_text(
            "Respondé al mensaje de la persona a la que le querés quitar el BRB con \"unbrb\"."
        )
        return True

    cache = _get_cache(context)
    record = cache.pop(target.id, None)
    if record is None:
        await message.reply_text(f"{escape_md(target.first_name)} no está en BRB ahora mismo\\.", parse_mode=ParseMode.MARKDOWN_V2)
        return True

    await db.remove_afk(target.id)
    await _record_brb_time(db, record)
    await reply_table(update, context, "✅ BRB removido", [
        ("👤 Usuario", user_link(target.id, target.first_name)),
        ("🛡 Removido por", user_link(user.id, user.first_name)),
    ], f"✅ El owner te ha removido el brb, {mention(target.id, target.first_name)}\\.")
    return True


def _extract_mentioned_usernames(message) -> list[str]:
    """@usernames del mensaje. Usa parse_entities de PTB, que maneja bien los
    offsets en UTF-16 (con emojis antes de la mención, slicing a mano fallaba)."""
    usernames: list[str] = []
    for parsed in (
        message.parse_entities([MessageEntityType.MENTION]),
        message.parse_caption_entities([MessageEntityType.MENTION]),
    ):
        usernames.extend(t.lstrip("@").lower() for t in parsed.values())
    return usernames


def _extract_text_mention_ids(message) -> list[int]:
    ids: list[int] = []
    for entity in tuple(message.entities or ()) + tuple(message.caption_entities or ()):
        if entity.type == MessageEntityType.TEXT_MENTION and entity.user:
            ids.append(entity.user.id)
    return ids


async def _build_afk_notice(record: AfkRecord) -> tuple[list[tuple[str, str]], str]:
    """Devuelve (filas de la tabla, texto de respaldo en MarkdownV2)."""
    elapsed = int(time.time()) - record.since
    reason_display = escape_md(record.reason) if record.reason else "No especificado"
    fallback = (
        f"💤 {mention(record.user_id, record.first_name)} está ausente \\(AFK\\)\n"
        f"📝 Motivo: {reason_display}\n"
        f"⏱ Tiempo ausente: {escape_md(humanize_seconds(elapsed))}"
    )
    rows = [
        ("👤 Usuario", user_link(record.user_id, record.first_name)),
        ("📝 Motivo", h(record.reason or "No especificado")),
        ("⏱ Tiempo ausente", h(humanize_seconds(elapsed))),
    ]
    return rows, fallback


async def track_and_check_afk(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Middleware ejecutado en cada mensaje no-comando:
    1) Actualiza el caché de usuarios (para resolver @username en comandos).
    2) Si el autor estaba AFK, lo da de baja y da la bienvenida (una sola vez).
    3) Si el mensaje responde o menciona a un usuario AFK, muestra su estado.
    """
    message = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if message is None or user is None or user.is_bot:
        return

    db = _get_db(context)
    cache = _get_cache(context)

    # 1) Mantener el caché de usuarios actualizado para resolución @username -> ID
    await db.upsert_user(user.id, user.username, user.first_name)
    if chat is not None and chat.type in ("group", "supergroup"):
        await db.upsert_group(chat.id, chat.title)
        if not await _is_afk_enabled_here(db, chat):
            return  # AFK desactivado en este grupo: no procesamos ni avisamos nada más.

    # 2) ¿El autor estaba AFK? -> bienvenida (una sola vez) y salimos.
    record = cache.pop(user.id, None)
    if record is not None:
        await db.remove_afk(user.id)
        await _record_brb_time(db, record)
        elapsed = int(time.time()) - record.since
        reason_display = escape_md(record.reason) if record.reason else "No especificado"
        text = (
            f"👋 *¡Bienvenido de nuevo, {escape_md(user.first_name)}\\!*\n"
            f"⏱ Estuviste ausente: {escape_md(humanize_seconds(elapsed))}\n"
            f"📝 Motivo: {reason_display}"
        )
        await reply_table(update, context, "👋 ¡Bienvenido de nuevo!", [
            ("👤 Usuario", user_link(user.id, user.first_name)),
            ("⏱ Estuviste ausente", h(humanize_seconds(elapsed))),
            ("📝 Motivo", h(record.reason or "No especificado")),
        ], text)
        if chat is not None:
            await send_action_sticker(context.bot, chat.id, settings.sticker_brb_back)
        return

    if not cache:
        return  # Nadie está AFK, no hay nada más que comprobar.

    notices: list[tuple[list[tuple[str, str]], str]] = []
    checked: set[int] = set()

    # 3a) Respuesta a un mensaje de un usuario AFK
    if message.reply_to_message and message.reply_to_message.from_user:
        target_id = message.reply_to_message.from_user.id
        target_record = cache.get(target_id)
        if target_record and target_id not in checked:
            notices.append(await _build_afk_notice(target_record))
            checked.add(target_id)

    # 3b) Menciones por @username
    afk_by_username = {r.username.lower(): uid for uid, r in cache.items() if r.username}
    for username in _extract_mentioned_usernames(message):
        # 1) Caché AFK en memoria (instantáneo y no depende de la tabla users).
        target_id = afk_by_username.get(username)
        # 2) Tabla de usuarios conocidos.
        if target_id is None:
            target_id = await db.get_user_id_by_username(username)
        if target_id is None:
            # Respaldo: si nunca vimos a ese usuario escribir un mensaje,
            # a Telegram directamente para resolver el @username (funciona
            # con cualquier username público, no depende de nuestra caché).
            try:
                chat_info = await context.bot.get_chat(f"@{username}")
                target_id = chat_info.id
            except Exception:  # noqa: BLE001 - username no existe o no es resoluble
                target_id = None
        if target_id and target_id not in checked:
            target_record = cache.get(target_id)
            if target_record:
                notices.append(await _build_afk_notice(target_record))
                checked.add(target_id)

    # 3c) Menciones directas (text_mention, usuarios sin @username)
    for target_id in _extract_text_mention_ids(message):
        if target_id not in checked:
            target_record = cache.get(target_id)
            if target_record:
                notices.append(await _build_afk_notice(target_record))
                checked.add(target_id)

    for rows, fallback in notices:
        await reply_table(update, context, "💤 Está AFK", rows, fallback)
