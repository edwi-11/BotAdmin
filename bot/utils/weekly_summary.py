"""
utils/weekly_summary.py
Resumen semanal automático: cada domingo a la noche (antes de que
`utils/activity_stats.py` reinicie los contadores de la semana el lunes
a las 00:05), se manda un mensaje a cada grupo con:
  - Los usuarios más activos de la semana (top 5, mismos datos que /top).
  - El total de mensajes de la semana en el grupo.
  - Cuántos miembros nuevos entraron esta semana.

El conteo de miembros nuevos se hace acá mismo (`count_new_members`, un
MessageHandler chiquito registrado en main.py sobre
StatusUpdate.NEW_CHAT_MEMBERS) para no tener que tocar handlers/greetings.py.
Ese contador se reinicia junto con `week_messages`
(ver Database.reset_weekly_activity), así que este resumen tiene que
correr ANTES de ese reinicio semanal.

Los grupos bloqueados por /canal (ver handlers/channel_lock.py) no
reciben el resumen mientras sigan bloqueados.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import logging

from telegram import Update
from telegram.error import TelegramError
from telegram.ext import Application, ContextTypes

from database import Database

logger = logging.getLogger(__name__)

# Domingo a las 20:00 (hora del servidor), bien antes del reinicio semanal
# de activity_stats (lunes 00:05).
_SUMMARY_HOUR = 20
_SUMMARY_MINUTE = 0
_SUMMARY_WEEKDAY = (6,)  # run_daily: 0=lunes ... 6=domingo

async def count_new_members(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Suma 1 al contador semanal de miembros nuevos del grupo. No hace
    nada más (la bienvenida en sí la maneja handlers/greetings.py)."""
    message = update.effective_message
    chat = update.effective_chat
    if message is None or chat is None or chat.type not in ("group", "supergroup"):
        return
    if not message.new_chat_members:
        return

    db: Database = context.application.bot_data["db"]
    for member in message.new_chat_members:
        if member.is_bot:
            continue
        await db.increment_weekly_new_members(chat.id)


def current_week_key() -> str:
    y, w, _ = dt.date.today().isocalendar()
    return f"{y}-W{w:02d}"


def _week_label(week_key: str) -> str:
    try:
        y, w = week_key.split("-W")
        mon = dt.date.fromisocalendar(int(y), int(w), 1)
        return f"SEMANA {mon:%d/%m} - {mon + dt.timedelta(days=6):%d/%m}"
    except ValueError:
        return "SEMANA"


async def send_weekly_reports(context: ContextTypes.DEFAULT_TYPE, week_key: str) -> None:
    """Manda a cada grupo (1) el resumen semanal con podio y (2) el Top BRB semanal, ambos como
    imagen. Cada envío se marca en `activity_meta` (clave por grupo + semana) para no duplicarse
    aunque el job corra dos veces. Debe ejecutarse ANTES del reinicio semanal de contadores."""
    from utils.brb_image import build_brb_weekly_image
    from utils.ceo_cards import build_weekly_podium

    db: Database = context.application.bot_data["db"]
    label = _week_label(week_key)
    for group_id, title in await db.get_known_groups():
        if await db.is_channel_locked(group_id):
            continue
        sum_key, brb_key = f"wk_sum:{group_id}", f"wk_brb:{group_id}"
        try:
            if await db.get_meta(sum_key) != week_key:
                photo = await build_weekly_podium(context.bot, db, group_id, title, label)
                if photo is not None:
                    await context.bot.send_photo(group_id, photo)
                await db.set_meta(sum_key, week_key)
            if await db.get_meta(brb_key) != week_key:
                res = await build_brb_weekly_image(context.bot, db, group_id, title, label)
                if res is not None:
                    await context.bot.send_photo(group_id, res.photo, caption=res.caption)
                await db.set_meta(brb_key, week_key)
        except TelegramError as exc:
            logger.warning("No se pudo mandar el resumen semanal al grupo %s: %s", group_id, exc)
        except Exception:  # noqa: BLE001
            logger.exception("Falló el resumen semanal del grupo %s", group_id)
        await asyncio.sleep(0.5)  # evita flood limits con muchos grupos


async def _weekly_summary_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    await send_weekly_reports(context, current_week_key())


def schedule_weekly_summary(application: Application) -> None:
    """Programa el resumen semanal automático de los domingos. Se llama
    una vez desde main.py -> post_init, después de dejar `db` en
    application.bot_data."""
    if application.job_queue is None:
        logger.warning(
            "job_queue no está disponible (¿falta el extra 'job-queue' de "
            "python-telegram-bot?); el resumen semanal no se mandará solo."
        )
        return
    application.job_queue.run_daily(
        _weekly_summary_job,
        time=dt.time(hour=_SUMMARY_HOUR, minute=_SUMMARY_MINUTE),
        days=_SUMMARY_WEEKDAY,
        name="weekly_summary",
    )
