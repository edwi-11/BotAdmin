"""
utils/brb_image.py
Imagen + mensaje de `top BRB` (nuevo estilo CEO, ver utils/ceo_cards.py).
Ámbitos: grupo, global (suma de todos los grupos por ID de Telegram) y semanal
(tabla brb_weekly_stats, usada por el envío automático de los domingos).
Solo cuenta periodos BRB FINALIZADOS; el BRB en curso se suma solo para mostrarlo.
"""
from __future__ import annotations

import io
import time
from dataclasses import dataclass
from typing import Optional

from telegram import Bot, Chat

from database import AfkRecord, Database
from utils.ceo_cards import ROW_COUNT, RankRow, rows_to_ranking_image


def format_duration(seconds: int) -> str:
    """Días, horas y minutos (omite días/horas en cero a la izquierda)."""
    minutes = max(0, int(seconds)) // 60
    days, rem = divmod(minutes, 1440)
    hours, mins = divmod(rem, 60)
    if days:
        return f"{days}d {hours}h {mins}m"
    if hours:
        return f"{hours}h {mins}m"
    return f"{mins}m"


@dataclass(slots=True)
class BrbResult:
    photo: io.BytesIO
    caption: str


def _caption(title: str, rows: list[RankRow], live: set[int]) -> str:
    medals = ["🥇", "🥈", "🥉"]
    lines = [title, ""]
    for i, r in enumerate(rows):
        mark = medals[i] if i < 3 else f"{i + 1}."
        who = f"@{r.username}" if r.username else r.name
        lines.append(f"{mark} {who} — {r.value_text}{' 💤 (en BRB ahora)' if r.user_id in live else ''}")
    return "\n".join(lines)


async def build_brb_image(
    bot: Bot, db: Database, chat: Chat, afk_cache: dict[int, AfkRecord], scope: str = "group",
) -> Optional[BrbResult]:
    glob = scope == "global"
    now = int(time.time())
    if glob:
        stored = await db.get_brb_top_global(ROW_COUNT)
        ongoing = {uid: r for uid, r in afk_cache.items() if r.group_id is not None}
    else:
        stored = await db.get_brb_top(chat.id, ROW_COUNT)
        ongoing = {uid: r for uid, r in afk_cache.items() if r.group_id == chat.id}

    data: dict[int, list] = {uid: [un, fn, secs, 0] for uid, un, fn, secs in stored}
    missing = [uid for uid in ongoing if uid not in data]
    totals = await (db.get_brb_totals_global(missing) if glob else db.get_brb_totals(chat.id, missing))
    for uid, rec in ongoing.items():
        row = data.setdefault(uid, [rec.username, rec.first_name, totals.get(uid, 0), 0])
        row[3] = max(0, now - rec.since)
        row[0], row[1] = rec.username or row[0], rec.first_name or row[1]

    ranked = sorted(((uid, v) for uid, v in data.items() if v[2] + v[3] > 0),
                    key=lambda kv: (-(kv[1][2] + kv[1][3]), kv[0]))[:ROW_COUNT]
    if not ranked:
        return None
    rows = [RankRow(uid, fn or str(uid), un, fin + cur, format_duration(fin + cur)) for uid, (un, fn, fin, cur) in ranked]
    total = sum(r.value for r in rows)
    sub = "Ranking global · todos los grupos" if glob else (chat.title or "Ranking del grupo")
    photo = await rows_to_ranking_image(
        bot, "TOP BRB", sub, "GLOBAL · SIEMPRE" if glob else "GRUPO · SIEMPRE", rows,
        f"Tiempo total: {format_duration(total)} en BRB", f"top_brb_{scope}.png")
    title = "🏆 TOP BRB — " + ("🌎 Global" if glob else "📍 Grupo")
    return BrbResult(photo, _caption(title, rows, set(ongoing)))


async def build_brb_weekly_image(bot: Bot, db: Database, group_id: int, title: str, week_label: str) -> Optional[BrbResult]:
    stored = await db.get_brb_weekly_top(group_id, ROW_COUNT)
    if not stored:
        return None
    rows = [RankRow(uid, fn or str(uid), un, secs, format_duration(secs)) for uid, un, fn, secs in stored]
    photo = await rows_to_ranking_image(
        bot, "TOP BRB SEMANAL", title or "Ranking del grupo", week_label, rows,
        f"Tiempo total: {format_duration(sum(r.value for r in rows))} en BRB", "top_brb_semanal.png")
    return BrbResult(photo, _caption("🏆 TOP BRB DE LA SEMANA", rows, set()))
