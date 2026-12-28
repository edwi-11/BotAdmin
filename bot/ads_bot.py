"""
ads_bot.py
BOT DE PUBLICIDAD: proceso separado del bot de moderación, con su propio token de BotFather
(ADS_BOT_TOKEN). Misma base de datos (DATABASE_PATH) y mismo .env, igual que broadcast_bot.py.

Qué hace: contratación y pago de publicidad (Stars, PayPal, TON, USDT), comprobantes, panel del
cliente, panel administrativo (/panelads), soporte y publicación automática de los anuncios.

Publicación: reutiliza el motor de mensajes recurrentes (handlers/recurring.py). Este bot debe ser
miembro del grupo/canal ADS_TARGET_CHAT_ID con permiso de enviar y borrar mensajes. El bot de
moderación NO toca estos anuncios (carga solo sus recurrentes normales).

Cómo correrlo:
    1. Crea un bot nuevo en @BotFather y agrega al .env:  ADS_BOT_TOKEN=123456:ABC...
    2. Agrégalo al grupo de publicación como administrador y pon su ID en ADS_TARGET_CHAT_ID.
    3. python ads_bot.py   (o un servicio systemd propio; ver README_PUBLICIDAD.md)
"""
from __future__ import annotations

import logging

from telegram import BotCommand, Update
from telegram.constants import ChatType
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    Defaults,
    MessageHandler,
    PreCheckoutQueryHandler,
    filters,
)

from ads_config import ads_cfg
from config import settings
from database import Database
from handlers.ads_admin import admin_callback, panelads_command, try_consume_admin_input
from handlers.ads_client import (
    ads_callback,
    ads_precheckout,
    ads_successful_payment,
    ads_welcome,
    publicidad_command,
    try_consume_ad_input,
)
from handlers.channel_subs import init_channel_subs, register_channel_subs
from handlers.ads_support import ayuda_command, support_callback, try_consume_support_input
from handlers.recurring import load_all_recurring_jobs
from services.ads_subscriptions import init_ads
from utils.logger import setup_logging

logger = logging.getLogger(__name__)

COMMANDS = [
    BotCommand("start", "Menú de publicidad"),
    BotCommand("publicidad", "Contratar y administrar tu publicidad"),
    BotCommand("ayuda", "Contactar a soporte"),
    BotCommand("tutorial", "Cómo pagar"),
]


async def post_init(application) -> None:
    db = Database(settings.database_path)
    await db.connect()
    application.bot_data["db"] = db
    await init_ads(application, db, ads_cfg)
    await init_channel_subs(application, db)
    await application.bot.set_my_commands(COMMANDS)
    # Solo los anuncios contratados: el bot de moderación carga los recurrentes normales.
    await load_all_recurring_jobs(application, db, ads=True)
    logger.info("Bot de publicidad listo. Administradores: %s", sorted(ads_cfg.admin_ids))


async def post_shutdown(application) -> None:
    db: Database | None = application.bot_data.get("db")
    if db is not None:
        await db.close()


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_chat.type != ChatType.PRIVATE:
        await publicidad_command(update, context)
        return
    await ads_welcome(update, context)


async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Mensajes libres en privado: editor de anuncio, entradas del admin y soporte."""
    if update.effective_chat is None or update.effective_chat.type != ChatType.PRIVATE:
        return
    for consumer in (try_consume_ad_input, try_consume_admin_input, try_consume_support_input):
        if await consumer(update, context):
            return


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.exception("Excepción no controlada en el bot de publicidad: %s", update, exc_info=context.error)


def main() -> None:
    setup_logging()
    if not ads_cfg.bot_token or ":" not in ads_cfg.bot_token:
        raise SystemExit(
            "❌ Falta ADS_BOT_TOKEN en tu archivo .env. Crea un bot nuevo con @BotFather y agrégalo así:\n"
            "ADS_BOT_TOKEN=123456:ABC-tu-token"
        )
    if ads_cfg.bot_token == settings.bot_token:
        raise SystemExit("❌ ADS_BOT_TOKEN no puede ser el mismo que BOT_TOKEN: debe ser un bot distinto.")

    application = (
        ApplicationBuilder()
        .token(ads_cfg.bot_token)
        .defaults(Defaults(allow_sending_without_reply=True))
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    register_channel_subs(application)  # suscripciones a canales (independiente de publicidad)
    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("publicidad", publicidad_command))
    application.add_handler(CommandHandler("panelads", panelads_command))
    application.add_handler(CommandHandler(["ayuda", "help"], ayuda_command))
    application.add_handler(CallbackQueryHandler(ads_callback, pattern=r"^ad:"))
    application.add_handler(CallbackQueryHandler(admin_callback, pattern=r"^adm:"))
    application.add_handler(CallbackQueryHandler(support_callback, pattern=r"^sup:"))
    application.add_handler(PreCheckoutQueryHandler(ads_precheckout))
    application.add_handler(MessageHandler(filters.SUCCESSFUL_PAYMENT, ads_successful_payment))
    application.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND & ~filters.StatusUpdate.ALL, on_message))
    application.add_error_handler(error_handler)

    logger.info("Iniciando bot de publicidad en modo polling...")
    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
