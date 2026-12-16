"""
utils/brb_image.py
Imagen + mensaje de `top BRB`: TOP 10 de tiempo acumulado en BRB por grupo.

Reutiliza el diseño y las herramientas gráficas de utils/ranking_image.py
(fondo, panel, encabezado, filas con avatar y barra, footer con logo) y
utils/telegram_media.py (avatares y emojis). Solo cuenta periodos BRB
FINALIZADOS (tabla brb_stats); si alguien sigue en BRB en este grupo, su
tiempo actual se suma solo para mostrarlo (nunca se guarda).
"""
from __future__ import annotations

import asyncio
import io
import time
from dataclasses import dataclass
from typing import Optional

from PIL import Image, ImageDraw
from telegram import Bot, Chat

from database import ActivityEntry, AfkRecord, Database
from utils.ranking_image import (
    AVATAR_SIZE, FOOTER_HEIGHT, MARGIN, PANEL_PADDING, ROW_COUNT, SIZE,
    _FONTS, _MEDAL_EMOJIS, _draw_glass_panel, _caption_name, draw_background,
    draw_footer, draw_header, draw_user,
)
from utils.telegram_media import fetch_avatar, fetch_unicode_emoji_images

_FOOTER_EMOJIS = {"members": "👥", "messages": "⏰", "calendar": "📅", "robot": "🤖"}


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


def _generate(
    rows: list[tuple[ActivityEntry, int]],
    avatars: dict[int, Optional[Image.Image]],
    medals: dict[int, Optional[Image.Image]],
    icons: dict[str, Optional[Image.Image]],
    members_count: Optional[int],
    total_seconds: int,
    updated_label: str,
) -> Image.Image:
    img = draw_background()
    panel_box = (MARGIN, MARGIN, SIZE - MARGIN, SIZE - MARGIN)
    _draw_glass_panel(img, panel_box)
    draw = ImageDraw.Draw(img)
    box = (panel_box[0] + PANEL_PADDING, panel_box[1] + PANEL_PADDING,
           panel_box[2] - PANEL_PADDING, panel_box[3] - PANEL_PADDING)

    rows_top = draw_header(img, draw, box, "all", title="TOP BRB",
                           subtitle="Tiempo acumulado ausente en el grupo", pill_label="SIEMPRE")
    rows_bottom = box[3] - FOOTER_HEIGHT - 22
    row_h = 68
    gap = max(4.0, (rows_bottom - rows_top - ROW_COUNT * row_h) / max(1, ROW_COUNT - 1))
    max_secs = max((s for _, s in rows), default=0)

    y = float(rows_top)
    for rank, (entry, secs) in enumerate(rows[:ROW_COUNT]):
        draw_user(img, draw, rank, entry, secs, max_secs, avatars.get(entry.user_id),
                  medals.get(rank), box, int(round(y)), row_h, count_text=format_duration(secs))
        y += row_h + gap

    footer_box = (box[0], box[3] - FOOTER_HEIGHT, box[2], box[3])
    draw_footer(img, draw, footer_box, panel_box, members_count, 0, updated_label, icons,
                total_label=format_duration(total_seconds) + " en BRB")
    return img.convert("RGB")


async def build_brb_image(
    bot: Bot, db: Database, chat: Chat, afk_cache: dict[int, AfkRecord],
) -> Optional[BrbResult]:
    stored = await db.get_brb_top(chat.id, ROW_COUNT)
    now = int(time.time())
    ongoing = {uid: r for uid, r in afk_cache.items() if r.group_id == chat.id}

    # user_id -> [username, first_name, finalizado, actual]
    data: dict[int, list] = {uid: [un, fn, secs, 0] for uid, un, fn, secs in stored}
    missing = [uid for uid in ongoing if uid not in data]
    totals = await db.get_brb_totals(chat.id, missing)
    for uid, rec in ongoing.items():
        row = data.setdefault(uid, [rec.username, rec.first_name, totals.get(uid, 0), 0])
        row[3] = max(0, now - rec.since)
        row[0], row[1] = rec.username or row[0], rec.first_name or row[1]

    ranked = sorted(((uid, v) for uid, v in data.items() if v[2] + v[3] > 0),
                    key=lambda kv: (-(kv[1][2] + kv[1][3]), kv[0]))[:ROW_COUNT]
    if not ranked:
        return None

    rows: list[tuple[ActivityEntry, int]] = []
    for uid, (un, fn, fin, cur) in ranked:
        entry = ActivityEntry(uid, un, fn or str(uid), None, 0, 0, 0, 0)
        rows.append((entry, fin + cur))

    avatars_list, emoji_map = await asyncio.gather(
        asyncio.gather(*(fetch_avatar(bot, e.user_id, AVATAR_SIZE) for e, _ in rows), return_exceptions=True),
        fetch_unicode_emoji_images(_MEDAL_EMOJIS + list(_FOOTER_EMOJIS.values())),
    )
    avatars = {e.user_id: (a if isinstance(a, Image.Image) else None) for (e, _), a in zip(rows, avatars_list)}
    medals = {i: emoji_map.get(_MEDAL_EMOJIS[i]) for i in range(3)}
    icons = {k: emoji_map.get(v) for k, v in _FOOTER_EMOJIS.items()}
    try:
        members_count = await bot.get_chat_member_count(chat.id)
    except Exception:  # noqa: BLE001
        members_count = None

    image = await asyncio.to_thread(
        _generate, rows, avatars, medals, icons, members_count,
        sum(s for _, s in rows), time.strftime("Hoy %H:%M"),
    )
    buf = io.BytesIO()
    image.save(buf, format="PNG", optimize=True)
    buf.seek(0)
    buf.name = "top_brb.png"

    lines = ["🏆 TOP BRB", ""]
    medals_txt = ["🥇", "🥈", "🥉"]
    for i, ((entry, secs), (uid, _)) in enumerate(zip(rows, ranked)):
        mark = medals_txt[i] if i < 3 else f"{i + 1}."
        live = " 💤 (en BRB ahora)" if uid in ongoing else ""
        lines.append(f"{mark} {_caption_name(entry)} — {format_duration(secs)}{live}")
    return BrbResult(photo=buf, caption="\n".join(lines))
