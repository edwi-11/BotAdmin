"""Punto de entrada: registra handlers y arranca el long polling."""
from __future__ import annotations

import logging
import re
import sys

from telegram import BotCommand, Update
from telegram.ext import (Application, ApplicationBuilder, CallbackQueryHandler, CommandHandler,
                          ChosenInlineResultHandler, ContextTypes, InlineQueryHandler, MessageHandler,
                          filters)

from .app import AppContext
from .config import ConfigError, load_config
from .handlers import account, cur, inline, ly

log = logging.getLogger("musicbot")

TRIGGER = re.compile(r"^\s*(cur|ly)\s*[!.]*\s*$", re.IGNORECASE)


async def text_trigger(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Reconoce «cur» y «ly» escritos sin barra."""
    msg = update.effective_message
    if not msg or not msg.text:
        return
    m = TRIGGER.match(msg.text)
    if not m:
        return
    if m.group(1).lower() == "cur":
        await cur.run_cur(update, context)
    else:
        await ly.run_ly(update, context)


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.error("Excepción no controlada", exc_info=context.error)


async def post_init(application: Application) -> None:
    me = await application.bot.get_me()
    log.info("Conectado como @%s", me.username)
    await application.bot.set_my_commands([
        BotCommand("cur", "Canción que estás escuchando"),
        BotCommand("ly", "Letra de la canción actual"),
        BotCommand("vincular", "Vincular o cambiar tu Last.fm"),
        BotCommand("cuenta", "Ver tu cuenta de Last.fm"),
        BotCommand("desvincular", "Desvincular tu Last.fm"),
        BotCommand("help", "Ayuda"),
    ])


async def post_shutdown(application: Application) -> None:
    app: AppContext = application.bot_data["app"]
    await app.close()


def build_application(app_ctx: AppContext) -> Application:
    application = (
        ApplicationBuilder()
        .token(app_ctx.cfg.telegram_token)
        .concurrent_updates(True)   # una descarga lenta no bloquea los demás comandos
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    application.bot_data["app"] = app_ctx

    application.add_handler(CommandHandler("start", account.cmd_start))
    application.add_handler(CommandHandler(["help", "ayuda"], account.cmd_help))
    application.add_handler(CommandHandler(["vincular", "link"], account.cmd_link))
    application.add_handler(CommandHandler(["cuenta", "account"], account.cmd_account))
    application.add_handler(CommandHandler(["desvincular", "unlink"], account.cmd_unlink))
    application.add_handler(CommandHandler("cur", cur.run_cur))
    application.add_handler(CommandHandler("ly", ly.run_ly))
    application.add_handler(MessageHandler(
        filters.TEXT & ~filters.COMMAND & filters.Regex(TRIGGER), text_trigger))

    application.add_handler(CallbackQueryHandler(cur.on_fire, pattern=r"^fire:\d+$"))
    application.add_handler(CallbackQueryHandler(account.on_link_confirm, pattern=r"^lnk:"))
    application.add_handler(CallbackQueryHandler(account.on_account_callback, pattern=r"^acct:"))
    application.add_handler(CallbackQueryHandler(inline.on_waiting_button, pattern=r"^iw:"))

    application.add_handler(InlineQueryHandler(inline.on_inline_query))
    application.add_handler(ChosenInlineResultHandler(inline.on_chosen_inline))
    application.add_error_handler(on_error)
    return application


def main() -> int:
    try:
        cfg = load_config(".env")
    except ConfigError as exc:
        print(f"Error de configuración: {exc}", file=sys.stderr)
        return 2
    logging.basicConfig(
        level=getattr(logging, cfg.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)

    app_ctx = AppContext(cfg)
    application = build_application(app_ctx)
    application.run_polling(
        allowed_updates=["message", "callback_query", "inline_query", "chosen_inline_result"],
        drop_pending_updates=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
