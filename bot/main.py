"""
main.py
Punto de entrada del bot de moderación.

Comandos con "/" disponibles (a propósito, muy pocos): /start /menu para
abrir el panel de configuración por botones, y los comandos básicos de
moderación /admin /unadmin /warn /unwarn /ban /unban /kick /mute /unmute.
Todo lo demás (bienvenida, despedida, reglamento, palabras prohibidas,
mensajes recurrentes, auto-eliminar, advertencias) se configura desde el
menú de botones (/menu), sin necesidad de recordar ningún comando.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Optional

from telegram import BotCommand, Update
from telegram.error import Forbidden, TelegramError
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    ChatJoinRequestHandler,
    ChatMemberHandler,
    CommandHandler,
    ContextTypes,
    Defaults,
    InlineQueryHandler,
    MessageHandler,
    PreCheckoutQueryHandler,
    filters,
)

from config import settings
from database import Database
from handlers.activation import (
    activar_command,
    desactivar_command,
    group_gate,
    on_bot_membership_change,
)
from handlers.admin import admin_command, permiso_command, quitarpermiso_command, unadmin_command
from handlers.activity_ranking import mytop_command, ranking_callback, top_command
from handlers.anuncios import close_anuncios, init_anuncios, register_anuncios_handlers
from utils.activity_stats import schedule_activity_resets, track_activity
from utils.weekly_summary import count_new_members, schedule_weekly_summary
from handlers.ceo_images import ceo_img_callback, ceo_media_router, ceo_text_router
from handlers.appeals import (
    apelargrupo_command,
    appeal_callback,
    handle_appeal_start_deeplink,
    try_consume_appeal_input,
    try_consume_appeal_note,
    try_consume_staff_forward,
)
from handlers.afk import top_brb_callback, top_brb_command, brb_text_trigger, load_afk_cache, track_and_check_afk, unbrb_text_trigger
from handlers.channel_lock import canal_command, canal_verify_callback, channel_gate
from handlers.captcha import (
    captcha_gatekeeper,
    captcha_menu_callback,
    try_consume_captcha_age_edit,
    try_consume_captcha_answer,
    try_consume_captcha_log_forward,
)
from handlers.auto_cleaner import (
    auto_cleaner_callback,
    schedule_auto_cleaner,
    track_cleaner_marks,
)
from handlers.cleanup import (
    cleanup_menu_callback,
    on_call_started_cleanup,
    on_command_cleanup,
    on_join_cleanup,
    on_leave_cleanup,
    on_pin_cleanup,
)
from handlers.filters_words import check_banned_words, try_consume_pending_words, words_menu_callback
from handlers.free import free_command, freelist_command, unfree_command
from handlers.ceo_imagen import imagen_command
from handlers.gemini_chat import ceo_trigger, resumen_command
from handlers.kang import kang_command
from handlers.wa_stickers import wasticker_command
from handlers.emoji import register_emoji_handlers
from handlers.horoscopo import horoscopo_command, try_consume_pending_birthdate
from handlers.menu import menu_callback, menu_command, try_consume_pending_input
from handlers.miniapp import config_command, send_config_message, set_bot_username
from handlers.global_cmds import global_command, setglobalwelcomeimg_command, setglobalwelcomebotones_command
from miniapp.server import MiniAppServer
from utils.message_log import track_message
from handlers.greetings import (
    on_left_member,
    on_new_members,
    resetwelcomebotones_command,
    resetwelcomeimg_command,
    setwelcomebotones_command,
    setwelcomeimg_command,
)
from handlers.reports import ADMIN_MENTION_RE, admin_mention_trigger, report_callback, report_command
from handlers.moderation import (
    ban_command,
    delban_command,
    delkick_command,
    delwarn_command,
    kick_command,
    mute_command,
    unban_command,
    unmute_command,
    unwarn_command,
    warn_command,
)
from handlers.recurring import LOCAL_FILE_PREFIX
from handlers.recurring import _send_content as _send_broadcast_content
from handlers.recurring import load_all_recurring_jobs, recurring_callback, try_consume_draft_input
from handlers.quote_sticker import (q_command, telegram_link_sticker, sticker_vote_callback,
                                    limpiar_command, limpiar_callback)
from handlers.owner_groups import grupos_callback, grupos_command, salirgrupo_command
from handlers.remote_control import (
    owner_command,
    owner_select_callback,
    ready_command,
    remote_dispatch,
)
from handlers.join_requests import aceptar_command, on_chat_join_request
from handlers.donations import (
    donar_amount_callback,
    donar_command,
    donar_precheckout_callback,
    donar_successful_payment,
)
from handlers.anonymous import (
    anon_callback,
    anon_clear_on_command,
    anonimo_command,
    deliver_pending,
    handle_anon_start_deeplink,
    try_consume_anon_input,
)
from handlers.secret_messages import (
    handle_secret_start_deeplink,
    secret_callback,
    secret_inline_query,
    try_consume_pending_secret_edit,
)
from handlers.utils_cmds import (
    del_command,
    id_command,
    info_command,
    descripcion_command,
    deldescripcion_command,
    npin_command,
    pin_command,
    ping_command,
    send_command,
    stickerid_command,
)
from handlers.warnings import warnings_callback
from handlers.xmod import try_consume_pending_xmod_words, xmod_menu_callback
from handlers.economy import (
    baloncesto_command, bolos_command, cobrar_command, comprar_command,
    dardos_command, depositar_command, diario_command, futbol_command,
    ranking_command, renunciar_command, retirar_command, robar_command,
    saldo_command, tienda_command, trabajo_command, trabajos_command,
    tragamonedas_command, transferir_command,
)
from handlers.antiraid import antiraid_command, on_member_removed, recuperar_command
from handlers.mod_audit import on_member_audit
from handlers.rose_fban import FBAN_PATTERN, on_foreign_fban
from handlers.confessions import (
    cancelar_confesion_command, confesion_command, confesion_text_trigger,
    confession_reaction_callback, handle_confession_start_deeplink, parar_command,
    try_consume_confession_input,
)
from handlers.federations import (
    cancelarfed_command, fban_command, fbanstat_command, fchat_command,
    feddemote_command, fedpromote_callback, fedpromote_command,
    fedsync_command, import_command, joinfed_command, newfed_command,
    try_consume_fed_input,
)
from handlers.votaciones import (
    cancelar_command, handle_votacion_start_deeplink, menu_votacion_command,
    nueva_votacion_command, schedule_votaciones, try_consume_votacion_input,
    votaciones_callback,
)
from utils.logger import setup_logging

logger = logging.getLogger(__name__)

# Cada cuánto se revisa si hay anuncios nuevos encolados por el bot anunciador.
BROADCAST_POLL_SECONDS = 15
# Pequeña pausa entre grupo y grupo al difundir, para no saturar la API de Telegram.
BROADCAST_DELAY_BETWEEN_GROUPS = 0.05

# Lista deliberadamente corta: solo lo esencial. El resto de funciones
# (bienvenida, despedida, reglas, recurrentes, palabras, auto-eliminar,
# advertencias) vive exclusivamente en el menú de botones (/menu).
BOT_COMMANDS = [
    BotCommand("start", "Abrir el menú de configuración"),
    BotCommand("menu", "Abrir el menú de configuración"),
    BotCommand("config", "Abrir la Mini App de configuración"),
    BotCommand("anonimo", "Obtener tu enlace de mensajes anónimos"),
    BotCommand("admin", "Otorgar administración"),
    BotCommand("unadmin", "Revocar administración"),
    BotCommand("warn", "Advertir a un usuario"),
    BotCommand("unwarn", "Quitar una advertencia"),
    BotCommand("delwarn", "Advertir y borrar el mensaje respondido"),
    BotCommand("ban", "Banear a un usuario"),
    BotCommand("delban", "Banear y borrar el mensaje respondido"),
    BotCommand("apelargrupo", "Configurar el grupo staff de apelaciones"),
    BotCommand("unban", "Desbanear a un usuario"),
    BotCommand("kick", "Expulsar a un usuario"),
    BotCommand("delkick", "Expulsar y borrar el mensaje respondido"),
    BotCommand("mute", "Silenciar a un usuario (permanente o temporal)"),
    BotCommand("unmute", "Quitar el silencio a un usuario"),
    BotCommand("del", "Borrar el mensaje respondido"),
    BotCommand("stickerid", "Ver el file_id de un sticker (respondiendo a él)"),
    BotCommand("id", "Ver tu ID o el de a quien respondas"),
    BotCommand("info", "Ver información de un usuario"),
    BotCommand("imagen", "Generar una imagen con IA (solo admins)"),
    BotCommand("descripcion", "Poner tu descripción (se ve en /info)"),
    BotCommand("deldescripcion", "Eliminar tu descripción"),
    BotCommand("ping", "Ver la latencia del bot"),
    BotCommand("horoscopo", "Ver tu horóscopo del día"),
    BotCommand("pin", "Fijar el mensaje respondido (sin notificar)"),
    BotCommand("npin", "Fijar el mensaje respondido (con notificación)"),
    BotCommand("send", "Enviar un mensaje o reenviar contenido como el bot"),
    BotCommand("q", "Citar el mensaje respondido como sticker"),
    BotCommand("emoji", "Convertir una foto/video/GIF en emoji personalizado"),
    BotCommand("emojis", "Convertir un pack de stickers en emojis personalizados"),
    BotCommand("free", "Eximir a un usuario de los filtros del grupo"),
    BotCommand("unfree", "Quitarle la exención a un usuario"),
    BotCommand("freelist", "Ver usuarios liberados en este grupo"),
    # --- Economía ---
    BotCommand("saldo", "Ver tu perfil económico (o el de otro usuario)"),
    BotCommand("diario", "Reclamar tu bono diario"),
    BotCommand("baloncesto", "Jugar baloncesto (1 vez al día)"),
    BotCommand("futbol", "Jugar fútbol (1 vez al día)"),
    BotCommand("dardos", "Jugar dardos (1 vez al día)"),
    BotCommand("bolos", "Jugar bolos (1 vez al día)"),
    BotCommand("tragamonedas", "Jugar tragamonedas (1 vez al día)"),
    BotCommand("trabajos", "Ver los empleos disponibles"),
    BotCommand("trabajo", "Elegir un empleo"),
    BotCommand("renunciar", "Renunciar a tu empleo actual"),
    BotCommand("cobrar", "Cobrar el sueldo de tu empleo"),
    BotCommand("robar", "Intentar robarle monedas a otro usuario"),
    BotCommand("transferir", "Enviar monedas a otro usuario"),
    BotCommand("depositar", "Guardar monedas en el banco"),
    BotCommand("retirar", "Sacar monedas del banco"),
    BotCommand("tienda", "Ver la tienda de objetos"),
    BotCommand("comprar", "Comprar un objeto de la tienda"),
    BotCommand("ranking", "Ver el top de más ricos del grupo"),
    BotCommand("newfed", "Crear una federación"),
    BotCommand("fban", "Banear a alguien en toda la federación"),
    BotCommand("joinfed", "Unir este grupo a una federación"),
    BotCommand("fchat", "Configurar este chat como FChat"),
    BotCommand("fedpromote", "Invitar a alguien a administrar la federación"),
    BotCommand("feddemote", "Quitar a alguien de administrador de la federación"),
    BotCommand("import", "Importar una lista de baneados (.csv)"),
    BotCommand("fbanstat", "Consultar los baneos de federación de alguien"),
    BotCommand("fedsync", "Re-aplicar todos los baneos de la federación en sus grupos"),
    BotCommand("confesion", "Activar las confesiones anónimas en el grupo"),
    BotCommand("parar", "Cortar las confesiones anónimas del grupo"),
    BotCommand("antiraid", "Protección contra expulsiones masivas"),
    BotCommand("recuperar", "Ver quiénes fueron expulsados y por quién"),
    BotCommand("resumen", "Resumir lo último que se habló en el grupo"),
    BotCommand("top", "Ver el top 10 de más mensajes del grupo"),
    BotCommand("mytop", "Ver tu actividad en todos los grupos"),
    BotCommand("nuevavotacion", "Crear una votación (propietario del grupo)"),
    BotCommand("menuvotacion", "Administrar las votaciones del grupo"),
]


def _extract_sent_file_id(message, content_type: str) -> Optional[str]:
    """Toma el file_id que Telegram acaba de asignar (bajo el token de ESTE
    bot) al mensaje recién enviado, para reutilizarlo en los siguientes
    grupos sin tener que volver a subir el archivo desde disco cada vez."""
    if content_type == "photo" and message.photo:
        return message.photo[-1].file_id
    getter = {
        "video": lambda m: m.video, "animation": lambda m: m.animation,
        "document": lambda m: m.document, "audio": lambda m: m.audio,
        "voice": lambda m: m.voice,
    }.get(content_type)
    obj = getter(message) if getter else None
    return obj.file_id if obj else None


async def _broadcast_dispatch_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Revisa la cola de anuncios (llenada por el bot anunciador, si lo usas)
    y envía cada anuncio pendiente a todos los grupos conocidos, a un
    subconjunto de grupos elegido a mano, o por privado a los usuarios que
    ya pueden recibir mensajes del bot, según el destino que se haya
    elegido al crear el anuncio."""
    db: Database = context.application.bot_data["db"]
    pending = await db.get_pending_broadcasts()
    if not pending:
        return

    groups = await db.get_known_groups()
    known_group_ids = {gid for gid, _title in groups}
    dm_users = await db.get_dm_ok_users()

    for broadcast in pending:
        is_users = broadcast.target == "users"
        if is_users:
            recipients = [uid for uid, _name, _username in dm_users]
        elif broadcast.target == "specific":
            try:
                chosen = json.loads(broadcast.target_group_ids or "[]")
            except (TypeError, ValueError):
                chosen = []
            # Descartamos grupos que ya no conocemos (ej. el bot fue
            # expulsado desde que se armó el anuncio).
            recipients = [gid for gid in chosen if gid in known_group_ids]
        else:
            recipients = [gid for gid, _title in groups]
        recipient_kind = "usuario(s)" if is_users else "grupo(s)"
        total = len(recipients)

        # Mensaje de progreso en vivo, editado a medida que se manda el
        # anuncio, para que el propietario que lo creó sepa en tiempo real
        # cuántos van y cuántos faltan (en vez de enterarse recién al
        # final por el log). Si por algún motivo no se puede mandar (ej.
        # el propietario nunca abrió un chat privado con ESTE bot en
        # particular), seguimos igual sin progreso visible.
        progress_message = None
        if broadcast.created_by:
            try:
                progress_message = await context.bot.send_message(
                    broadcast.created_by,
                    f"📤 Enviando anuncio #{broadcast.id} a {total} {recipient_kind}...\n0/{total}",
                )
            except TelegramError as exc:
                logger.info("No pude mandar el progreso del anuncio #%s al propietario: %s", broadcast.id, exc)

        sent_count = 0
        failed_count = 0
        pinned_count = 0
        # El file_id puede venir marcado como archivo local en disco (lo
        # dejó ahí el bot anunciador, porque su file_id no sirve para este
        # bot). Lo subimos una sola vez al primer destinatario y, si
        # funciona, reutilizamos el file_id resultante (ya válido para
        # este bot) en el resto en vez de volver a leer el disco.
        current_file_ref = broadcast.file_id
        is_local = bool(current_file_ref and current_file_ref.startswith(LOCAL_FILE_PREFIX))

        for idx, recipient_id in enumerate(recipients, start=1):
            try:
                sent = await _send_broadcast_content(
                    context, recipient_id, broadcast.content_type, broadcast.text,
                    broadcast.entities, current_file_ref, broadcast.buttons,
                )
                sent_count += 1
                if is_users:
                    await db.set_dm_ok(recipient_id, True)
                if is_local:
                    reused = _extract_sent_file_id(sent, broadcast.content_type)
                    if reused:
                        current_file_ref = reused
                        is_local = False
                if broadcast.pin_enabled:
                    try:
                        await context.bot.pin_chat_message(
                            recipient_id, sent.message_id, disable_notification=broadcast.pin_silent,
                        )
                        pinned_count += 1
                    except TelegramError as exc:
                        # Fijar es "mejor esfuerzo": si el bot no es admin
                        # ahí, o no tiene permiso de fijar, el mensaje ya
                        # se mandó igual, así que no lo contamos como
                        # fallo del envío.
                        logger.info(
                            "No pude fijar el anuncio #%s en %s %s: %s",
                            broadcast.id, "usuario" if is_users else "grupo", recipient_id, exc,
                        )
            except Forbidden:
                # Bloqueo real: nos bloqueó, nunca abrió chat, o se borró la
                # cuenta. Recién acá dejamos de intentar mandarle privados
                # hasta que vuelva a hacer /start.
                failed_count += 1
                if is_users:
                    await db.set_dm_ok(recipient_id, False)
                else:
                    # Grupo confirmado inaccesible (nos expulsaron, el
                    # grupo se borró, etc.): a propósito NO lo borramos de
                    # known_groups (ahí vive el estado de /activar y demás
                    # configuración; si el bot vuelve a entrar más
                    # adelante todo tiene que seguir igual). Solo lo
                    # sacamos de la lista de destinatarios de ESTE envío
                    # para no seguir intentándole mandar broadcasts futuros
                    # sin sentido hasta que /grupos, /owner o /menu lo
                    # vuelvan a verificar y confirmen si ya volvió.
                    known_group_ids.discard(recipient_id)
                logger.warning(
                    "El usuario/grupo %s bloqueó al bot o no es accesible (anuncio #%s).",
                    recipient_id, broadcast.id,
                )
            except TelegramError as exc:
                # Cualquier otro error de Telegram (rate limit, timeout,
                # mensaje mal formado, red, etc.): NO es evidencia de que
                # el usuario bloqueó al bot, así que no lo sacamos de la
                # lista de destinatarios.
                failed_count += 1
                logger.warning(
                    "No se pudo enviar el anuncio #%s a %s %s (no se lo saca de la lista): %s",
                    broadcast.id, "usuario" if is_users else "grupo", recipient_id, exc,
                )
            except FileNotFoundError as exc:
                failed_count += 1
                logger.warning("Anuncio #%s: %s", broadcast.id, exc)
                break

            # Vamos actualizando el progreso cada 10 envíos (y siempre en
            # el último) para no gastar de más el límite de ediciones de
            # Telegram con anuncios grandes.
            if progress_message and (idx % 10 == 0 or idx == total):
                try:
                    await progress_message.edit_text(
                        f"📤 Enviando anuncio #{broadcast.id} a {total} {recipient_kind}...\n"
                        f"{idx}/{total} — ✅ {sent_count} enviados, ⚠️ {failed_count} fallidos"
                        + (f", 📌 {pinned_count} fijados" if broadcast.pin_enabled else ""),
                    )
                except TelegramError:
                    pass  # el progreso es solo informativo, si falla no pasa nada

            await asyncio.sleep(BROADCAST_DELAY_BETWEEN_GROUPS)

        if broadcast.file_id and broadcast.file_id.startswith(LOCAL_FILE_PREFIX):
            local_path = Path(broadcast.file_id[len(LOCAL_FILE_PREFIX):])
            try:
                if local_path.is_file():
                    os.remove(local_path)
            except OSError as exc:
                logger.warning("No se pudo borrar el archivo temporal del anuncio #%s: %s", broadcast.id, exc)

        await db.mark_broadcast_sent(broadcast.id, sent_count, failed_count)
        if progress_message:
            try:
                await progress_message.edit_text(
                    f"✅ Anuncio #{broadcast.id} terminado.\n"
                    f"{sent_count} enviados, {failed_count} fallidos, de {total} {recipient_kind}."
                    + (f"\n📌 {pinned_count} fijados." if broadcast.pin_enabled else "")
                )
            except TelegramError:
                pass
        logger.info(
            "Anuncio #%s enviado: %d exitosos, %d fallidos de %d %s.",
            broadcast.id, sent_count, failed_count, len(recipients), recipient_kind,
        )


async def post_init(application: Application) -> None:
    db = Database(settings.database_path)
    await db.connect()
    application.bot_data["db"] = db
    application.bot_data["afk_cache"] = await load_afk_cache(db)
    await application.bot.set_my_commands(BOT_COMMANDS)
    set_bot_username((await application.bot.get_me()).username)
    if settings.miniapp_port:
        try:
            miniapp = MiniAppServer(application)
            await miniapp.start()
            application.bot_data["miniapp_server"] = miniapp
        except OSError as exc:
            logger.error("No se pudo iniciar el servidor de la Mini App: %s", exc)
    await load_all_recurring_jobs(application, db)
    if application.job_queue is not None:
        application.job_queue.run_repeating(
            _broadcast_dispatch_job, interval=BROADCAST_POLL_SECONDS, first=BROADCAST_POLL_SECONDS,
            name="broadcast_dispatch",
        )
    schedule_activity_resets(application)
    schedule_weekly_summary(application)
    schedule_votaciones(application)
    await schedule_auto_cleaner(application, db)
    await init_anuncios(application)
    logger.info("Bot inicializado correctamente. Propietarios: %s", list(settings.owner_ids))


async def post_shutdown(application: Application) -> None:
    miniapp = application.bot_data.get("miniapp_server")
    if miniapp is not None:
        await miniapp.stop()
    await close_anuncios(application)
    db: Database | None = application.bot_data.get("db")
    if db is not None:
        await db.close()


async def on_message_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Router para mensajes sin comando (texto o media):
    0) Si hay un captcha de edad pendiente para quien escribe por privado,
       se consume aquí (tiene prioridad: mientras alguien está silenciado
       esperando el captcha, no debería quedar "atrapado" en ningún otro
       wizard).
    0.1) Wizards propios del menú de captcha (rango de edad / reenvío del
       canal de registros), se consumen aquí.
    1) Si el autor de un mensaje secreto está mandando el texto editado
       (en el chat privado con el bot), se consume aquí.
    2) Si el editor de mensajes recurrentes está esperando un campo
       (foto/texto/botones), se consume aquí.
    3) Si el usuario está agregando/eliminando palabras prohibidas, se consume aquí.
    4) Si el usuario tiene una edición pendiente desde el menú de botones
       (ej. estaba escribiendo el nuevo mensaje de bienvenida), se consume aquí.
    5) Si el usuario está escribiendo una confesión por privado (llegó ahí
       tocando el botón del cartel de /confesion), se consume aquí.
    5.1) Si en un grupo alguien escribió "confesión" sola (sin barra), se
       trata igual que /confesion.
    6) Si no, se comprueba si es "unbrb" (el propietario o alguien con el
       permiso, respondiendo al mensaje de alguien AFK, se lo saca a la fuerza).
    7) Si no, se comprueba si el mensaje es un disparador "brb" en texto plano.
    """
    if await try_consume_captcha_answer(update, context):
        return
    if await try_consume_captcha_age_edit(update, context):
        return
    if await try_consume_captcha_log_forward(update, context):
        return
    # Apelaciones: borrador del usuario (privado), texto opcional del staff y
    # mensaje reenviado del grupo staff tras /apelargrupo.
    if await try_consume_appeal_input(update, context):
        return
    if await try_consume_appeal_note(update, context):
        return
    if await try_consume_staff_forward(update, context):
        return
    if await try_consume_anon_input(update, context):
        return
    if await try_consume_pending_secret_edit(update, context):
        return
    if await try_consume_draft_input(update, context):
        return
    if await try_consume_pending_words(update, context):
        return
    if await try_consume_pending_xmod_words(update, context):
        return
    if await try_consume_pending_input(update, context):
        return
    if await try_consume_pending_birthdate(update, context):
        return
    if await try_consume_fed_input(update, context):
        return
    if await try_consume_votacion_input(update, context):
        return
    if await try_consume_confession_input(update, context):
        return
    if await confesion_text_trigger(update, context):
        return
    if await unbrb_text_trigger(update, context):
        return
    await brb_text_trigger(update, context)


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/start normal -> abre el menú. /start secedit_<id> (deep link usado
    por el botón "Editar mensaje" de un mensaje secreto) -> se desvía para
    pedir el texto nuevo en vez de mostrar el menú. Si el usuario tiene un
    captcha de edad pendiente (llegó acá tocando el botón "Iniciar chat
    con el bot" desde un grupo, porque el bot no pudo escribirle por
    privado de entrada), se le manda la pregunta de edad directamente,
    sin importar si administra o no algún grupo."""
    if update.effective_chat.type == "private":
        db: Database = context.application.bot_data["db"]
        user = update.effective_user
        await db.upsert_user(user.id, user.username, user.first_name)
        await db.set_dm_ok(user.id, True)
        # Mensajes anónimos que quedaron sin entregar mientras no podíamos escribirle.
        try:
            await deliver_pending(context, user.id)
        except Exception:
            logger.exception("No se pudieron entregar los mensajes anónimos pendientes")

        pending = await db.get_pending_captcha_for_user(user.id)
        if pending is not None:
            group_title = pending.group_title or str(pending.group_id)
            await update.effective_message.reply_text(
                f"🔞 Detecté un mensaje tuyo en el grupo «{group_title}».\n\n"
                "Antes de poder participar necesito verificar tu edad. Respondé "
                "este mensaje con tu edad en números, sin puntos, guiones ni "
                "ningún otro carácter (por ejemplo: 21)."
            )
            return

    if await handle_appeal_start_deeplink(update, context):
        return
    if await handle_secret_start_deeplink(update, context):
        return
    if await handle_anon_start_deeplink(update, context):
        return
    if await handle_confession_start_deeplink(update, context):
        return
    if await handle_votacion_start_deeplink(update, context):
        return
    if (context.args or [""])[0] == "config" and update.effective_chat.type == "private":
        await send_config_message(update)
        return
    await menu_command(update, context)


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.exception("Excepción no controlada al procesar un update: %s", update, exc_info=context.error)


def build_application() -> Application:
    application = (
        ApplicationBuilder()
        .token(settings.bot_token)
        .defaults(
            # allow_sending_without_reply=True: si un handler responde a un
            # mensaje que ya no existe en ESE chat (se borró, o — como en
            # el modo remoto de /owner — el mensaje "original" en realidad
            # vive en el chat privado, no en el grupo al que se reenvía el
            # comando), Telegram simplemente manda el mensaje sin citar
            # nada, en vez de fallar por completo con "message to reply
            # not found". Sin esto, CUALQUIER comando ejecutado por modo
            # remoto fallaba en silencio (la acción de fondo podía llegar
            # a aplicarse igual, pero la confirmación de texto nunca se
            # mandaba, y el error quedaba atrapado por dentro de la
            # librería sin que remote_dispatch se enterara).
            Defaults(allow_sending_without_reply=True)
        )
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )

    # --- Bloqueo por canal (/canal) --- Máxima prioridad de TODAS (grupo
    # -20): si el grupo está bloqueado porque su dueño todavía no se unió
    # al canal de anuncios, esto corta el update acá mismo, antes que el
    # captcha, la activación, el tracking de actividad o cualquier otra
    # cosa. El propietario del bot nunca queda bloqueado.
    application.add_handler(
        MessageHandler(filters.ChatType.GROUPS, channel_gate), group=-20
    )
    application.add_handler(CommandHandler("canal", canal_command))
    application.add_handler(CallbackQueryHandler(canal_verify_callback, pattern=r"^canalver:"))

    # --- Sistema de activación de grupos (solo el owner puede activar) ---
    # Debe registrarse ANTES (grupo -3) que cualquier otro handler de
    # comandos, para poder bloquear el update por completo si el grupo no
    # está activado o el usuario no tiene permisos.
    application.add_handler(
        MessageHandler(filters.COMMAND & filters.ChatType.GROUPS, group_gate), group=-3
    )

    # --- Captcha de edad: máxima prioridad de todas (grupo -6), para
    # borrar/silenciar el primer mensaje de cada usuario ANTES que
    # cualquier otro handler llegue a verlo (historial de /q, filtro de
    # palabras, AFK, "@admin", etc.) ---
    application.add_handler(
        MessageHandler(
            filters.ChatType.GROUPS & ~filters.COMMAND & ~filters.StatusUpdate.ALL, captcha_gatekeeper
        ),
        group=-6,
    )
    application.add_handler(CallbackQueryHandler(captcha_menu_callback, pattern=r"^cap:"))

    # --- Historial en memoria para /q N y /q r ---
    # Se registra bien temprano (grupo -4) y para TODOS los mensajes de
    # grupo, sin filtrar por comando ni por texto, para que /q pueda citar
    # mensajes anteriores (incluida media sin texto) aunque otro handler ya
    # los haya procesado.
    application.add_handler(
        MessageHandler(filters.ChatType.GROUPS & ~filters.StatusUpdate.ALL, track_message), group=-4
    )

    # --- Estadísticas de actividad para /top (ranking de mensajes) ---
    # Grupo propio (-7): si compartiera el -4 con track_message, nunca se
    # ejecutaría, porque dentro de un mismo grupo solo corre el primer
    # handler cuyo filtro matchee, y ambos usan el mismo filtro.
    application.add_handler(
        MessageHandler(filters.ChatType.GROUPS & ~filters.StatusUpdate.ALL, track_activity), group=-7
    )
    # --- Eliminación automática (CEO Cleaner): marca el primer message_id de cada
    # hora en los grupos con la función activa. Grupo propio (-8): no pisa a nadie
    # ni corta la propagación del update. ---
    application.add_handler(
        MessageHandler(filters.ChatType.GROUPS, track_cleaner_marks), group=-8
    )
    application.add_handler(ChatMemberHandler(on_bot_membership_change, ChatMemberHandler.MY_CHAT_MEMBER))
    # Antiraid: necesita ver TODOS los cambios de miembros (no solo los del
    # propio bot) para poder detectar expulsiones masivas y atribuirlas.
    application.add_handler(ChatMemberHandler(on_member_removed, ChatMemberHandler.CHAT_MEMBER))
    # Registro pasivo para las estadísticas del panel (baneados/silenciados actuales y
    # acciones nativas de admins). Grupo propio (-9): corre en paralelo con antiraid
    # sin quitarle el update.
    application.add_handler(ChatMemberHandler(on_member_audit, ChatMemberHandler.CHAT_MEMBER), group=-9)
    # /fban hechos por admins con otro bot (MissRose...): se cuentan en las estadísticas.
    application.add_handler(
        MessageHandler(filters.ChatType.GROUPS & filters.UpdateType.MESSAGE & filters.Regex(FBAN_PATTERN),
                       on_foreign_fban, block=False),
        group=-8,
    )
    application.add_handler(CommandHandler("activar", activar_command))
    application.add_handler(CommandHandler("desactivar", desactivar_command))

    # --- Menú de configuración con botones (todo pasa por aquí) ---
    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("menu", menu_command))
    application.add_handler(CommandHandler("config", config_command))
    # Panel Global (oculto: solo owner, solo privado, fuera de BOT_COMMANDS)
    application.add_handler(CommandHandler("global", global_command))
    application.add_handler(CommandHandler("setglobalwelcomeimg", setglobalwelcomeimg_command))
    application.add_handler(CommandHandler("setglobalwelcomebotones", setglobalwelcomebotones_command))
    # Mensajes anónimos: cualquier comando en privado limpia el estado de escritura.
    application.add_handler(
        MessageHandler(filters.COMMAND & filters.ChatType.PRIVATE, anon_clear_on_command), group=-12
    )
    application.add_handler(CommandHandler("anonimo", anonimo_command))
    application.add_handler(CallbackQueryHandler(anon_callback, pattern=r"^anon:"))
    application.add_handler(CallbackQueryHandler(menu_callback, pattern=r"^m:"))
    application.add_handler(CallbackQueryHandler(report_callback, pattern=r"^rpt:"))
    application.add_handler(CallbackQueryHandler(recurring_callback, pattern=r"^r:"))
    application.add_handler(CallbackQueryHandler(words_menu_callback, pattern=r"^w:"))
    application.add_handler(CallbackQueryHandler(cleanup_menu_callback, pattern=r"^c:"))
    application.add_handler(CallbackQueryHandler(auto_cleaner_callback, pattern=r"^cl:"))
    application.add_handler(CallbackQueryHandler(warnings_callback, pattern=r"^aw:"))
    application.add_handler(CallbackQueryHandler(xmod_menu_callback, pattern=r"^xm:"))

    # --- Mensajes secretos (modo en línea, estilo @mensajesecretobot) ---
    application.add_handler(InlineQueryHandler(secret_inline_query))
    application.add_handler(CallbackQueryHandler(secret_callback, pattern=r"^sec:"))

    # --- Donaciones en Telegram Stars ---
    application.add_handler(CommandHandler("donar", donar_command))
    application.add_handler(CallbackQueryHandler(donar_amount_callback, pattern=r"^donar:"))
    application.add_handler(PreCheckoutQueryHandler(donar_precheckout_callback))
    application.add_handler(MessageHandler(filters.SUCCESSFUL_PAYMENT, donar_successful_payment))

    # --- Lista de grupos + links de invitación (solo el propietario) ---
    application.add_handler(CommandHandler("grupos", grupos_command))
    application.add_handler(CommandHandler("salirgrupo", salirgrupo_command))
    application.add_handler(CommandHandler(["kang", "steal"], kang_command))
    application.add_handler(CommandHandler(["wasticker", "towa"], wasticker_command))
    # /emoji (también en pie de foto) y /emojis -> handlers/emoji.py.
    # Va antes del router de mensajes libres (más abajo) a propósito.
    register_emoji_handlers(application)
    application.add_handler(CommandHandler("owner", owner_command))
    application.add_handler(CommandHandler("ready", ready_command))
    application.add_handler(CallbackQueryHandler(owner_select_callback, pattern=r"^remote:"))
    application.add_handler(CallbackQueryHandler(grupos_callback, pattern=r"^g:"))
    # Máxima prioridad: intercepta los comandos del propietario en privado
    # ANTES que cualquier otro handler, mientras el modo remoto (/owner)
    # esté activo, y los reenvía al grupo elegido.
    application.add_handler(
        MessageHandler(filters.COMMAND & filters.ChatType.PRIVATE, remote_dispatch), group=-10
    )

    # --- Solicitudes de ingreso (grupos con "Aprobar nuevos miembros") ---
    application.add_handler(ChatJoinRequestHandler(on_chat_join_request, block=False))
    application.add_handler(CommandHandler("aceptar", aceptar_command, block=False))

    # --- Moderación básica (los únicos comandos "/" que quedan) ---
    application.add_handler(CommandHandler("topbrb", top_brb_command))
    application.add_handler(CommandHandler("ban", ban_command))
    application.add_handler(CommandHandler("reportar", report_command))
    application.add_handler(CommandHandler("setwelcomeimg", setwelcomeimg_command))
    application.add_handler(CommandHandler("resetwelcomeimg", resetwelcomeimg_command))
    application.add_handler(CommandHandler("setwelcomebotones", setwelcomebotones_command))
    application.add_handler(CommandHandler("resetwelcomebotones", resetwelcomebotones_command))
    application.add_handler(CommandHandler("delban", delban_command))
    application.add_handler(CommandHandler("apelargrupo", apelargrupo_command))
    application.add_handler(CallbackQueryHandler(appeal_callback, pattern=r"^ap:"))
    application.add_handler(CommandHandler("kick", kick_command))
    application.add_handler(CommandHandler("delkick", delkick_command))
    application.add_handler(CommandHandler("mute", mute_command))
    application.add_handler(CommandHandler("unmute", unmute_command))
    application.add_handler(CommandHandler("unban", unban_command))
    application.add_handler(CommandHandler("warn", warn_command))
    application.add_handler(CommandHandler("unwarn", unwarn_command))
    application.add_handler(CommandHandler("delwarn", delwarn_command))
    application.add_handler(CommandHandler("admin", admin_command))
    application.add_handler(CommandHandler("permiso", permiso_command))
    application.add_handler(CommandHandler("quitarpermiso", quitarpermiso_command))
    application.add_handler(CommandHandler("unadmin", unadmin_command))
    application.add_handler(CommandHandler("del", del_command))
    application.add_handler(CommandHandler("stickerid", stickerid_command))
    application.add_handler(CommandHandler("id", id_command))
    application.add_handler(CommandHandler("info", info_command))
    application.add_handler(CommandHandler("descripcion", descripcion_command))
    application.add_handler(CommandHandler("deldescripcion", deldescripcion_command))
    application.add_handler(CommandHandler("ping", ping_command))
    application.add_handler(CommandHandler("horoscopo", horoscopo_command))
    application.add_handler(CommandHandler("pin", pin_command))
    application.add_handler(CommandHandler("npin", npin_command))
    application.add_handler(CommandHandler("send", send_command))
    application.add_handler(CommandHandler("q", q_command))
    application.add_handler(CallbackQueryHandler(sticker_vote_callback, pattern=r"^qsv:"))
    application.add_handler(CommandHandler("limpiar", limpiar_command))
    application.add_handler(CallbackQueryHandler(limpiar_callback, pattern=r"^qlimp:"))
    application.add_handler(
        MessageHandler(
            (filters.TEXT | filters.CAPTION) & filters.ChatType.GROUPS & filters.Regex(r"(?i)(?:t|telegram)\.me/"),
            telegram_link_sticker,
        ),
        group=8,
    )
    application.add_handler(CommandHandler("free", free_command))
    application.add_handler(CommandHandler("unfree", unfree_command))
    application.add_handler(CommandHandler("freelist", freelist_command))

    # --- /top: ranking de mensajes ---
    application.add_handler(CommandHandler("top", top_command))
    application.add_handler(CommandHandler("mytop", mytop_command))
    application.add_handler(CallbackQueryHandler(top_brb_callback, pattern=r"^brbtop_(g|w)$"))

    # --- Economía (handlers/economy.py) ---
    application.add_handler(CommandHandler(["saldo", "perfil", "economia"], saldo_command))
    application.add_handler(CommandHandler("diario", diario_command))
    application.add_handler(CommandHandler("baloncesto", baloncesto_command))
    application.add_handler(CommandHandler("futbol", futbol_command))
    application.add_handler(CommandHandler("dardos", dardos_command))
    application.add_handler(CommandHandler("bolos", bolos_command))
    application.add_handler(CommandHandler("tragamonedas", tragamonedas_command))
    application.add_handler(CommandHandler("trabajos", trabajos_command))
    application.add_handler(CommandHandler("trabajo", trabajo_command))
    application.add_handler(CommandHandler("renunciar", renunciar_command))
    application.add_handler(CommandHandler("cobrar", cobrar_command))
    application.add_handler(CommandHandler("robar", robar_command))
    application.add_handler(CommandHandler("transferir", transferir_command))
    application.add_handler(CommandHandler("depositar", depositar_command))
    application.add_handler(CommandHandler("retirar", retirar_command))
    application.add_handler(CommandHandler("tienda", tienda_command))
    application.add_handler(CommandHandler("comprar", comprar_command))
    application.add_handler(CommandHandler("ranking", ranking_command))

    # --- Federaciones (handlers/federations.py) ---
    application.add_handler(CommandHandler("newfed", newfed_command))
    application.add_handler(CommandHandler("cancelarfed", cancelarfed_command))
    application.add_handler(CommandHandler("fban", fban_command))
    application.add_handler(CommandHandler("joinfed", joinfed_command))
    application.add_handler(CommandHandler("fchat", fchat_command))
    application.add_handler(CommandHandler("fedpromote", fedpromote_command))
    application.add_handler(CommandHandler("feddemote", feddemote_command))
    application.add_handler(CommandHandler("import", import_command))
    application.add_handler(CommandHandler("fbanstat", fbanstat_command))
    application.add_handler(CommandHandler("fedsync", fedsync_command))

    # --- Confesiones anónimas (handlers/confessions.py) ---
    application.add_handler(CommandHandler(["confesion", "confesiones"], confesion_command))
    application.add_handler(CommandHandler("parar", parar_command))

    # --- Antiraid (handlers/antiraid.py) ---
    application.add_handler(CommandHandler("antiraid", antiraid_command))
    application.add_handler(CommandHandler("recuperar", recuperar_command))
    application.add_handler(CommandHandler("resumen", resumen_command))
    application.add_handler(CommandHandler("imagen", imagen_command))
    application.add_handler(CommandHandler("cancelar", cancelar_command))

    # --- Votaciones (handlers/votaciones.py) ---
    application.add_handler(CommandHandler("nuevavotacion", nueva_votacion_command))
    application.add_handler(CommandHandler("menuvotacion", menu_votacion_command))
    application.add_handler(CallbackQueryHandler(votaciones_callback, pattern=r"^vt:"))
    application.add_handler(CallbackQueryHandler(fedpromote_callback, pattern=r"^fedp:"))
    application.add_handler(CallbackQueryHandler(confession_reaction_callback, pattern=r"^conf:react:"))
    application.add_handler(CallbackQueryHandler(ranking_callback, pattern=r"^ranking_((g|w)_)?(today|week|all)$"))

    # Router de mensajes libres (texto o media): editor de recurrentes,
    # wizard de palabras prohibidas, ediciones pendientes del menú y "brb".
    application.add_handler(
        MessageHandler(filters.ALL & ~filters.COMMAND & ~filters.StatusUpdate.ALL, on_message_router)
    )

    # Eventos de ingreso/salida de miembros (mensajes de servicio de Telegram)
    application.add_handler(MessageHandler(filters.StatusUpdate.NEW_CHAT_MEMBERS, on_new_members))
    application.add_handler(MessageHandler(filters.StatusUpdate.LEFT_CHAT_MEMBER, on_left_member))

    # --- Contador de miembros nuevos para el resumen semanal (domingos) ---
    # Grupo aparte (6): no compite con on_join_cleanup (2) ni con la
    # bienvenida (0), solo suma al contador de weekly_new_members.
    application.add_handler(
        MessageHandler(filters.StatusUpdate.NEW_CHAT_MEMBERS, count_new_members), group=6
    )

    # --- Auto-eliminar mensajes de servicio (grupo aparte para no pisar
    # los handlers de bienvenida/despedida, que publican el aviso propio) ---
    application.add_handler(
        MessageHandler(filters.StatusUpdate.NEW_CHAT_MEMBERS, on_join_cleanup), group=2
    )
    application.add_handler(
        MessageHandler(filters.StatusUpdate.LEFT_CHAT_MEMBER, on_leave_cleanup), group=2
    )
    application.add_handler(
        MessageHandler(filters.StatusUpdate.VIDEO_CHAT_STARTED, on_call_started_cleanup), group=2
    )
    application.add_handler(
        MessageHandler(filters.StatusUpdate.PINNED_MESSAGE, on_pin_cleanup), group=2
    )

    # --- Auto-eliminar mensajes con comandos "/" (se ejecuta DESPUÉS de que
    # el comando ya fue procesado por su handler correspondiente) ---
    application.add_handler(
        MessageHandler(filters.COMMAND & filters.ChatType.GROUPS, on_command_cleanup), group=5
    )

    # --- CEO A CONFIGURAR: reconocimiento exacto de imágenes (handlers/ceo_images.py).
    # Grupo -5: corre antes que ceo_trigger (Gemini) para que «CEO A CONFIGURAR»
    # y «ceo codigo» no se interpreten como charla con la IA. ---
    application.add_handler(CallbackQueryHandler(ceo_img_callback, pattern=r"^ceoi:"))
    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND & (filters.ChatType.GROUPS | filters.ChatType.PRIVATE),
                       ceo_text_router),
        group=-5,
    )
    application.add_handler(
        MessageHandler((filters.PHOTO | filters.Document.IMAGE)
                       & (filters.ChatType.GROUPS | filters.ChatType.PRIVATE), ceo_media_router),
        group=-5,
    )

    # --- Filtro de palabras prohibidas: revisa cada mensaje de texto/caption
    # de grupo antes que cualquier otra cosa (grupo -2, corre primero) ---
    application.add_handler(
        MessageHandler((filters.TEXT | filters.CAPTION) & filters.ChatType.GROUPS, check_banned_words),
        group=-2,
    )

    # Middleware AFK / caché de usuarios: se ejecuta en un grupo anterior (-1)
    # para procesar el estado AFK antes que cualquier comando.
    application.add_handler(
        MessageHandler(filters.ALL & ~filters.StatusUpdate.ALL, track_and_check_afk),
        group=-1,
    )

    # --- Reportes: "@admin [motivo]" en cualquier mensaje de texto de un
    # grupo (respondiendo o no a otro mensaje). Se registra antes que
    # ceo_trigger en el mismo grupo para que ambos convivan sin pisarse:
    # solo se ejecuta el primer handler cuyo filtro matchee cada mensaje. ---
    application.add_handler(
        MessageHandler(filters.Regex(ADMIN_MENTION_RE) & filters.ChatType.GROUPS & ~filters.COMMAND, admin_mention_trigger),
        group=2,
    )

    # --- Integración con Gemini: mensajes que empiezan con "ceo" (cualquier
    # combinación de mayúsc/minúsc), solo en grupos activados ---
    application.add_handler(
        MessageHandler(filters.TEXT & filters.ChatType.GROUPS & ~filters.COMMAND, ceo_trigger),
        group=2,
    )

    # --- Sistema de anuncios (handlers/anuncios.py + anuncios_db.py) ---
    register_anuncios_handlers(application)

    application.add_error_handler(error_handler)
    return application


def main() -> None:
    setup_logging()
    application = build_application()
    logger.info("Iniciando bot en modo polling...")
    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
