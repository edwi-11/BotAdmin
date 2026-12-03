"""
handlers/greetings.py
Sistema de Bienvenida / Despedida / Reglamento.

Comandos (solo administradores, excepto /rules que es público):
    /setwelcome <texto>   - define el mensaje de bienvenida
    /welcome [on|off]      - activa/desactiva o muestra el estado
    /resetwelcome           - vuelve al mensaje de bienvenida por defecto
    /setwelcomeimg           - respondiendo a una foto/video/GIF/documento,
                                lo usa como imagen de la bienvenida
                                ("/setwelcomeimg off" para quitarla)
    /setwelcomebotones        - define botones en línea para la bienvenida,
                                con la misma sintaxis que los mensajes
                                recurrentes: "Texto - https://enlace.com"
                                (una fila por línea, " | " separa botones
                                de una misma fila; "off" para quitarlos)
    /setgoodbye <texto>      - define el mensaje de despedida
    /goodbye [on|off]         - activa/desactiva o muestra el estado
    /resetgoodbye              - vuelve al mensaje de despedida por defecto
    /setrules <texto>           - define el reglamento del grupo
    /rules                       - muestra el reglamento (cualquier usuario)
    /resetrules                   - borra el reglamento configurado

Placeholders disponibles en las plantillas:
    {name}      Nombre del usuario
    {mention}   Mención clickeable del usuario
    {username}  @usuario (o "sin usuario" si no tiene)
    {id}        ID numérico del usuario
    {group}     Nombre del grupo

Pensado para comunidades grandes: al activar "clean_welcome" (activado por
defecto), el bot borra el mensaje de bienvenida anterior antes de publicar
uno nuevo, evitando que el chat se llene de avisos cuando entran muchos
usuarios seguidos.
"""
from __future__ import annotations

import logging

from telegram import Update
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from database import DEFAULT_GOODBYE_TEXT, DEFAULT_RULES_TEXT, DEFAULT_WELCOME_TEXT, Database
from handlers.federations import enforce_fed_ban_on_join
from handlers.recurring import MEDIA_LABELS, _extract_content
from utils.entities import build_inline_keyboard, buttons_to_json, describe_buttons, json_to_buttons, parse_buttons_text
from utils import global_store
from utils.formatting import error, escape_md, render_template, success
from utils.permissions import check_executor_is_admin

logger = logging.getLogger(__name__)


def _get_db(context: ContextTypes.DEFAULT_TYPE) -> Database:
    return context.application.bot_data["db"]


async def _guard_group_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    chat = update.effective_chat
    user = update.effective_user
    message = update.effective_message

    if chat.type not in ("group", "supergroup"):
        await message.reply_text(error("Este comando solo funciona en grupos."))
        return False

    check = await check_executor_is_admin(context.bot, chat.id, user.id)
    if not check.allowed:
        await message.reply_text(error(check.reason))
        return False
    return True


def _extract_text(message, context) -> str | None:
    """Obtiene el texto a guardar: desde args, o del texto de un mensaje citado."""
    if context.args:
        return " ".join(context.args).strip()
    if message.reply_to_message and (message.reply_to_message.text or message.reply_to_message.caption):
        return (message.reply_to_message.text or message.reply_to_message.caption).strip()
    return None


# --------------------------------------------------------------------- #
# /setwelcome /welcome /resetwelcome
# --------------------------------------------------------------------- #
async def setwelcome_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _guard_group_admin(update, context):
        return
    message = update.effective_message
    db = _get_db(context)

    text = _extract_text(message, context)
    if not text:
        await message.reply_text(
            error(
                "Debes indicar el texto de bienvenida. Ejemplo:\n"
                "/setwelcome ¡Hola {mention}, bienvenido a {group}!"
            )
        )
        return

    await db.set_group_setting(update.effective_chat.id, "welcome_text", text)
    preview = render_template(
        text, user_id=update.effective_user.id, first_name=update.effective_user.first_name,
        username=update.effective_user.username, group_title=update.effective_chat.title,
    )
    await message.reply_text(success("Mensaje de bienvenida actualizado."))
    await message.reply_text(f"👀 Vista previa:\n\n{preview}", parse_mode=ParseMode.HTML)


async def welcome_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _guard_group_admin(update, context):
        return
    message = update.effective_message
    db = _get_db(context)
    chat_id = update.effective_chat.id

    if not context.args:
        settings = await db.get_group_settings(chat_id)
        estado = "activada ✅" if settings.welcome_enabled else "desactivada ❌"
        media_label = (
            MEDIA_LABELS.get(settings.welcome_content_type, settings.welcome_content_type)
            if settings.welcome_content_type != "text" and settings.welcome_file_id
            else "Ninguna"
        )
        botones = len(json_to_buttons(settings.welcome_buttons))
        await message.reply_text(
            f"La bienvenida está actualmente {estado}\\.\n"
            f"🖼 Imagen/adjunto: {escape_md(media_label)}\n"
            f"🔘 Botones configurados: {botones}",
            parse_mode=ParseMode.MARKDOWN_V2,
        )
        return

    arg = context.args[0].lower()
    if arg not in ("on", "off"):
        await message.reply_text(error("Uso: /welcome on | /welcome off"))
        return

    await db.set_group_setting(chat_id, "welcome_enabled", 1 if arg == "on" else 0)
    await message.reply_text(success(f"Bienvenida {'activada' if arg == 'on' else 'desactivada'}."))


async def resetwelcome_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _guard_group_admin(update, context):
        return
    db = _get_db(context)
    await db.reset_group_setting(update.effective_chat.id, "welcome_text")
    await update.effective_message.reply_text(success("Mensaje de bienvenida restablecido al valor por defecto."))


# --------------------------------------------------------------------- #
# Envío de la bienvenida con imagen/adjunto + botones opcionales.
# Reutiliza _extract_content() de handlers/recurring.py (misma lógica que
# usan los mensajes recurrentes para reconocer foto/video/gif/documento) y
# los helpers de utils/entities.py para los botones en línea, en vez de
# reimplementar todo esto desde cero.
# --------------------------------------------------------------------- #
async def _send_welcome_message(context: ContextTypes.DEFAULT_TYPE, chat_id: int, settings, text: str):
    """Envía el mensaje de bienvenida ya renderizado (placeholders resueltos),
    con la imagen/adjunto y los botones configurados, si los hay."""
    markup = build_inline_keyboard(json_to_buttons(settings.welcome_buttons))
    content_type = settings.welcome_content_type
    file_id = settings.welcome_file_id

    if content_type == "text" or not file_id:
        return await context.bot.send_message(chat_id, text, parse_mode=ParseMode.HTML, reply_markup=markup)

    kwargs = dict(caption=text, parse_mode=ParseMode.HTML, reply_markup=markup)
    if content_type == "photo":
        return await context.bot.send_photo(chat_id, photo=file_id, **kwargs)
    if content_type == "video":
        return await context.bot.send_video(chat_id, video=file_id, **kwargs)
    if content_type == "animation":
        return await context.bot.send_animation(chat_id, animation=file_id, **kwargs)
    if content_type == "document":
        return await context.bot.send_document(chat_id, document=file_id, **kwargs)
    # Tipo desconocido/no soportado: no rompemos la bienvenida, la mandamos como texto.
    return await context.bot.send_message(chat_id, text, parse_mode=ParseMode.HTML, reply_markup=markup)


async def setwelcomeimg_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _guard_group_admin(update, context):
        return
    message = update.effective_message
    db = _get_db(context)
    chat_id = update.effective_chat.id

    if context.args and context.args[0].lower() in ("off", "quitar", "borrar", "no"):
        await db.set_group_setting(chat_id, "welcome_content_type", "text")
        await db.set_group_setting(chat_id, "welcome_file_id", None)
        await message.reply_text(success("Imagen/adjunto de la bienvenida eliminado."))
        return

    target_message = message.reply_to_message
    if target_message is None:
        await message.reply_text(
            error(
                "Debes responder a una foto, video, GIF o documento con /setwelcomeimg "
                "para usarlo como imagen de bienvenida, o usar /setwelcomeimg off para quitarlo."
            )
        )
        return

    content = _extract_content(target_message)
    if content is None or content[0] == "text" or content[3] is None:
        await message.reply_text(error("El mensaje al que respondiste no tiene una imagen o adjunto válido."))
        return

    content_type, _caption_unused, _entities_unused, file_id = content
    await db.set_group_setting(chat_id, "welcome_content_type", content_type)
    await db.set_group_setting(chat_id, "welcome_file_id", file_id)
    label = MEDIA_LABELS.get(content_type, content_type)
    await message.reply_text(success(f"Imagen de bienvenida actualizada ({label})."))


async def resetwelcomeimg_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _guard_group_admin(update, context):
        return
    db = _get_db(context)
    chat_id = update.effective_chat.id
    await db.set_group_setting(chat_id, "welcome_content_type", "text")
    await db.set_group_setting(chat_id, "welcome_file_id", None)
    await update.effective_message.reply_text(success("Imagen/adjunto de la bienvenida eliminado."))


async def setwelcomebotones_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _guard_group_admin(update, context):
        return
    message = update.effective_message
    db = _get_db(context)
    chat_id = update.effective_chat.id

    text = _extract_text(message, context)
    if not text or text.strip().lower() in ("off", "quitar", "borrar", "no"):
        await db.set_group_setting(chat_id, "welcome_buttons", "[]")
        await message.reply_text(success("Botones de la bienvenida eliminados."))
        return

    rows, errors = parse_buttons_text(text)
    if errors:
        await message.reply_text(error("Hay errores en los botones:\n" + "\n".join(errors)))
        return
    if not rows:
        await message.reply_text(
            error(
                "No se detectó ningún botón válido. Ejemplo:\n"
                "/setwelcomebotones 📢 Canal - https://t.me/canal | 📜 Reglas - https://t.me/reglas"
            )
        )
        return

    await db.set_group_setting(chat_id, "welcome_buttons", buttons_to_json(rows))
    await message.reply_text(success("Botones de la bienvenida actualizados.") + "\n\n" + describe_buttons(rows))


async def resetwelcomebotones_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _guard_group_admin(update, context):
        return
    db = _get_db(context)
    await db.set_group_setting(update.effective_chat.id, "welcome_buttons", "[]")
    await update.effective_message.reply_text(success("Botones de la bienvenida eliminados."))


# --------------------------------------------------------------------- #
# /setgoodbye /goodbye /resetgoodbye
# --------------------------------------------------------------------- #
async def setgoodbye_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _guard_group_admin(update, context):
        return
    message = update.effective_message
    db = _get_db(context)

    text = _extract_text(message, context)
    if not text:
        await message.reply_text(
            error(
                "Debes indicar el texto de despedida. Ejemplo:\n"
                "/setgoodbye {name} ha salido de {group}."
            )
        )
        return

    await db.set_group_setting(update.effective_chat.id, "goodbye_text", text)
    preview = render_template(
        text, user_id=update.effective_user.id, first_name=update.effective_user.first_name,
        username=update.effective_user.username, group_title=update.effective_chat.title,
    )
    await message.reply_text(success("Mensaje de despedida actualizado."))
    await message.reply_text(f"👀 Vista previa:\n\n{preview}", parse_mode=ParseMode.HTML)


async def goodbye_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _guard_group_admin(update, context):
        return
    message = update.effective_message
    db = _get_db(context)
    chat_id = update.effective_chat.id

    if not context.args:
        settings = await db.get_group_settings(chat_id)
        estado = "activada ✅" if settings.goodbye_enabled else "desactivada ❌"
        await message.reply_text(f"La despedida está actualmente {estado}\\.", parse_mode=ParseMode.MARKDOWN_V2)
        return

    arg = context.args[0].lower()
    if arg not in ("on", "off"):
        await message.reply_text(error("Uso: /goodbye on | /goodbye off"))
        return

    await db.set_group_setting(chat_id, "goodbye_enabled", 1 if arg == "on" else 0)
    await message.reply_text(success(f"Despedida {'activada' if arg == 'on' else 'desactivada'}."))


async def resetgoodbye_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _guard_group_admin(update, context):
        return
    db = _get_db(context)
    await db.reset_group_setting(update.effective_chat.id, "goodbye_text")
    await update.effective_message.reply_text(success("Mensaje de despedida restablecido al valor por defecto."))


# --------------------------------------------------------------------- #
# /setrules /rules /resetrules
# --------------------------------------------------------------------- #
async def setrules_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _guard_group_admin(update, context):
        return
    message = update.effective_message
    db = _get_db(context)

    text = _extract_text(message, context)
    if not text:
        await message.reply_text(
            error("Debes indicar el texto del reglamento. Ejemplo:\n/setrules 1. Respeta a los demás...")
        )
        return

    await db.set_group_setting(update.effective_chat.id, "rules_text", text)
    await message.reply_text(success("Reglamento actualizado. Los miembros pueden verlo con /rules."))


async def rules_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    message = update.effective_message
    db = _get_db(context)

    if chat.type not in ("group", "supergroup"):
        await message.reply_text(error("Este comando solo funciona en grupos."))
        return

    settings = await db.get_group_settings(chat.id)
    text = render_template(
        settings.rules_text, user_id=update.effective_user.id,
        first_name=update.effective_user.first_name, username=update.effective_user.username,
        group_title=chat.title,
    )
    await message.reply_text(f"📜 <b>Reglamento de {chat.title}</b>\n\n{text}", parse_mode=ParseMode.HTML)


async def resetrules_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _guard_group_admin(update, context):
        return
    db = _get_db(context)
    await db.reset_group_setting(update.effective_chat.id, "rules_text")
    await update.effective_message.reply_text(success("Reglamento restablecido (vacío)."))


# --------------------------------------------------------------------- #
# /welcomeclean - controla el borrado automático del aviso anterior
# --------------------------------------------------------------------- #
async def welcomeclean_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _guard_group_admin(update, context):
        return
    message = update.effective_message
    db = _get_db(context)
    chat_id = update.effective_chat.id

    if not context.args:
        settings = await db.get_group_settings(chat_id)
        estado = "activada ✅" if settings.clean_welcome else "desactivada ❌"
        await message.reply_text(
            f"La limpieza automática de bienvenidas está {estado}\\.\n"
            f"Cuando está activada, el bot borra el aviso de bienvenida anterior "
            f"antes de publicar uno nuevo\\.",
            parse_mode=ParseMode.MARKDOWN_V2,
        )
        return

    arg = context.args[0].lower()
    if arg not in ("on", "off"):
        await message.reply_text(error("Uso: /welcomeclean on | /welcomeclean off"))
        return

    await db.set_group_setting(chat_id, "clean_welcome", 1 if arg == "on" else 0)
    await message.reply_text(success(f"Limpieza automática {'activada' if arg == 'on' else 'desactivada'}."))


# --------------------------------------------------------------------- #
# Detección automática de ingresos / salidas
# --------------------------------------------------------------------- #
async def _global_welcome_for(context: ContextTypes.DEFAULT_TYPE, chat, users, check_fed: bool) -> None:
    """Bienvenida GLOBAL (Panel Global del owner). Es independiente de la bienvenida del
    grupo: se envía además de ella, con su propio texto/adjunto/botones y su propio
    auto-borrado. Nunca lanza excepciones: si falla, la bienvenida del grupo no se afecta."""
    try:
        db = _get_db(context)
        cfg = await global_store.get_all(db.conn)
        if not cfg["g_welcome_enabled"] or chat.id in await global_store.get_excluded(db.conn):
            return
        users = [u for u in users if not (u.is_bot and u.id == context.bot.id)]
        if not users:
            return
        if check_fed:
            users = [u for u in users if not await enforce_fed_ban_on_join(context, chat.id, u.id)]
            if not users:
                return
        from types import SimpleNamespace
        cfg_obj = SimpleNamespace(
            welcome_buttons=cfg["g_welcome_buttons"] or "[]",
            welcome_content_type=cfg["g_welcome_content_type"] or "text",
            welcome_file_id=cfg["g_welcome_file_id"] or None,
        )
        send_to = cfg["g_welcome_send_to"]
        if cfg["g_welcome_clean"] and send_to in ("group", "both"):
            previous_id = context.chat_data.get("last_global_welcome_msg_id")
            if previous_id:
                try:
                    await context.bot.delete_message(chat.id, previous_id)
                except TelegramError:
                    pass
        for u in users:
            text = render_template(cfg["g_welcome_text"], user_id=u.id, first_name=u.first_name,
                                   username=u.username, group_title=chat.title)
            if send_to in ("group", "both"):
                try:
                    sent = await _send_welcome_message(context, chat.id, cfg_obj, text)
                    if cfg["g_welcome_clean"]:
                        context.chat_data["last_global_welcome_msg_id"] = sent.message_id
                except TelegramError as exc:
                    logger.warning("No se pudo enviar la bienvenida global en %s: %s", chat.id, exc)
            if send_to in ("private", "both"):
                try:
                    await _send_welcome_message(context, u.id, cfg_obj, text)
                    await db.set_dm_ok(u.id, True)
                except TelegramError as exc:
                    logger.info("No pude mandar la bienvenida global por privado a %s: %s", u.id, exc)
    except Exception:  # noqa: BLE001
        logger.exception("Error en la bienvenida global")


async def on_new_members(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    chat = update.effective_chat
    db = _get_db(context)

    settings = await db.get_group_settings(chat.id)
    if not settings.welcome_enabled:
        # Aunque la bienvenida del grupo esté apagada, la global (si está activa) sigue funcionando.
        await _global_welcome_for(context, chat, message.new_chat_members, check_fed=True)
        return
    welcomed_users = []

    # Si "clean_welcome" está activo, borramos el aviso de bienvenida anterior
    # (guardado en chat_data, aislado automáticamente por chat por PTB).
    if settings.clean_welcome:
        previous_id = context.chat_data.get("last_welcome_msg_id")
        if previous_id:
            try:
                await context.bot.delete_message(chat.id, previous_id)
            except TelegramError:
                pass  # Puede que ya no exista o no tengamos permiso; lo ignoramos.

    send_to = settings.welcome_send_to  # group | private | both
    need_group = send_to in ("group", "both")
    need_private = send_to in ("private", "both")

    for new_user in message.new_chat_members:
        if new_user.is_bot and new_user.id == context.bot.id:
            continue  # El propio bot fue añadido al grupo; no es un "nuevo miembro" a saludar.

        if await enforce_fed_ban_on_join(context, chat.id, new_user.id):
            # Está fbaneado en la federación de este grupo: ya se lo baneó
            # ahí mismo, así que no corresponde darle la bienvenida.
            continue

        await db.upsert_user(new_user.id, new_user.username, new_user.first_name)
        welcomed_users.append(new_user)
        text = render_template(
            settings.welcome_text, user_id=new_user.id, first_name=new_user.first_name,
            username=new_user.username, group_title=chat.title,
        )

        if need_group:
            try:
                sent = await _send_welcome_message(context, chat.id, settings, text)
                if settings.clean_welcome:
                    context.chat_data["last_welcome_msg_id"] = sent.message_id
            except TelegramError as exc:
                logger.warning("No se pudo enviar mensaje de bienvenida en %s: %s", chat.id, exc)

        if need_private:
            already_welcomed = await db.was_join_request_welcomed(chat.id, new_user.id)
            if already_welcomed:
                continue  # ya le llegó por privado apenas mandó la solicitud de ingreso
            try:
                await _send_welcome_message(context, new_user.id, settings, text)
                await db.set_dm_ok(new_user.id, True)
            except TelegramError as exc:
                # Motivo casi siempre: el usuario nunca abrió un chat con el
                # bot, y Telegram no deja que un bot le escriba primero a
                # nadie en esa situación (no hay forma de saltarse esto).
                logger.info("No pude mandar bienvenida privada a %s en %s: %s", new_user.id, chat.id, exc)
                await db.set_dm_ok(new_user.id, False)

    await _global_welcome_for(context, chat, welcomed_users, check_fed=False)

    # Nota: si la bienvenida es solo por privado (send_to="private") y el
    # DM falla porque el usuario nunca abrió un chat con el bot, NO se
    # manda ningún aviso de reemplazo en el grupo — simplemente se omite
    # en silencio. Si el usuario abre un chat con el bot más adelante,
    # no recibe la bienvenida retroactivamente (no hay cola de reintento
    # para esto), pero tampoco se le pide "iniciá el bot" en el grupo.


async def on_left_member(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    chat = update.effective_chat
    db = _get_db(context)

    settings = await db.get_group_settings(chat.id)
    if not settings.goodbye_enabled:
        return

    left_user = message.left_chat_member
    if left_user is None or (left_user.is_bot and left_user.id == context.bot.id):
        return

    text = render_template(
        settings.goodbye_text, user_id=left_user.id, first_name=left_user.first_name,
        username=left_user.username, group_title=chat.title,
    )
    try:
        await context.bot.send_message(chat.id, text, parse_mode=ParseMode.HTML)
    except TelegramError as exc:
        logger.warning("No se pudo enviar mensaje de despedida en %s: %s", chat.id, exc)
