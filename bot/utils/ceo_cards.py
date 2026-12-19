"""
utils/ceo_cards.py
Nuevo estilo gráfico de CEO (fondo blanco, azul eléctrico / azul oscuro / morado,
tarjetas con sombra, robot y escudo originales) para TODAS las imágenes de ranking:
/top, /topbrb, /mytop y el resumen semanal (podio + top BRB semanal).

- Render (Pillow, sync): `render_ranking`, `render_mytop`, `render_weekly`.
- Orquestadores async: `build_messages_ranking`, `build_mytop`, `build_weekly_podium`,
  `rows_to_ranking_image` (lo reutiliza utils/brb_image.py).
Reutiliza avatares/emojis de utils/telegram_media.py y el saneo de nombres de utils/ranking_image.py.
"""
from __future__ import annotations

import asyncio
import io
import time
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Optional

from PIL import Image, ImageDraw, ImageFilter, ImageFont
from telegram import Bot, Chat
from telegram.error import TelegramError

from database import ActivityEntry, Database
from utils.ranking_image import _clean_text
from utils.telegram_media import fetch_avatar

W = 1200
BLUE = (8, 126, 234)
BLUE_D = (36, 88, 216)
PURPLE = (118, 36, 219)
NAVY = (17, 27, 53)
GREY = (110, 120, 150)
LINE = (219, 228, 250)
GOLD = ((255, 190, 40), (240, 128, 10))
SILVER = ((205, 213, 228), (135, 146, 170))
BRONZE = ((234, 156, 98), (176, 98, 48))
METALS = (GOLD, SILVER, BRONZE)

PERIOD_LABELS = {"today": "Hoy", "week": "Semana", "all": "Siempre"}
ROW_COUNT = 10

_ASSETS = Path(__file__).resolve().parent.parent / "assets"
_FONT_FILES = {"xb": "Poppins-ExtraBold.ttf", "b": "Poppins-Bold.ttf", "sb": "Poppins-SemiBold.ttf",
               "m": "Poppins-Medium.ttf", "r": "Poppins-Regular.ttf"}


@lru_cache(maxsize=None)
def font(weight: str, size: int) -> ImageFont.FreeTypeFont:
    try:
        return ImageFont.truetype(str(_ASSETS / "fonts" / "poppins" / _FONT_FILES[weight]), size)
    except OSError:
        return ImageFont.truetype(str(_ASSETS / "fonts" / "DejaVuSans-Bold.ttf"), size)


@lru_cache(maxsize=None)
def _asset(name: str) -> Optional[Image.Image]:
    try:
        return Image.open(_ASSETS / "branding" / name).convert("RGBA")
    except OSError:
        return None


def fmt(n: int) -> str:
    return f"{int(n):,}".replace(",", ".")


# --------------------------------------------------------------------- #
# Primitivas de dibujo
# --------------------------------------------------------------------- #
def _lerp(a, b, t):
    return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))


def hgrad(size, c1, c2) -> Image.Image:
    w, h = size
    g = Image.new("RGB", (max(1, w), 1))
    px = g.load()
    for x in range(max(1, w)):
        px[x, 0] = _lerp(c1, c2, x / max(1, w - 1))
    return g.resize((max(1, w), max(1, h)))


def vgrad(size, c1, c2) -> Image.Image:
    w, h = size
    g = Image.new("RGB", (1, max(1, h)))
    px = g.load()
    for y in range(max(1, h)):
        px[0, y] = _lerp(c1, c2, y / max(1, h - 1))
    return g.resize((max(1, w), max(1, h)))


def _rmask(size, r, ss=3) -> Image.Image:
    w, h = size
    m = Image.new("L", (w * ss, h * ss), 0)
    ImageDraw.Draw(m).rounded_rectangle((0, 0, w * ss - 1, h * ss - 1), radius=r * ss, fill=255)
    return m.resize((w, h), Image.LANCZOS)


def _paste_grad(img, pos, size, c1, c2, radius, vertical=False):
    g = (vgrad if vertical else hgrad)(size, c1, c2)
    img.paste(g, pos, _rmask(size, radius))


def card(img, box, r=28, fill=(255, 255, 255), border=LINE, shadow=True):
    x0, y0, x1, y1 = box
    w, h = x1 - x0, y1 - y0
    if shadow:
        pad = 36
        sh = Image.new("RGBA", (w + pad * 2, h + pad * 2), (0, 0, 0, 0))
        ImageDraw.Draw(sh).rounded_rectangle((pad, pad + 8, pad + w, pad + h + 8), radius=r, fill=(36, 70, 190, 42))
        sh = sh.filter(ImageFilter.GaussianBlur(13))
        img.alpha_composite(sh, (max(0, x0 - pad), max(0, y0 - pad)))
    face = Image.new("RGBA", (w, h), fill + (255,))
    img.paste(face, (x0, y0), _rmask((w, h), r))
    if border:
        ring = Image.new("L", (w * 3, h * 3), 0)
        ImageDraw.Draw(ring).rounded_rectangle((0, 0, w * 3 - 1, h * 3 - 1), radius=r * 3, outline=255, width=5)
        img.paste(Image.new("RGB", (w, h), border), (x0, y0), ring.resize((w, h), Image.LANCZOS))


def _circle_mask(d, ss=4) -> Image.Image:
    m = Image.new("L", (d * ss, d * ss), 0)
    ImageDraw.Draw(m).ellipse((0, 0, d * ss - 1, d * ss - 1), fill=255)
    return m.resize((d, d), Image.LANCZOS)


def _text_w(text, f) -> float:
    return ImageDraw.Draw(Image.new("RGB", (1, 1))).textlength(text, font=f)


def fit(text: str, weight: str, size: int, max_w: int, min_size: int = 18):
    while size > min_size and _text_w(text, font(weight, size)) > max_w:
        size -= 2
    f = font(weight, size)
    if _text_w(text, f) > max_w:
        while len(text) > 3 and _text_w(text + "...", f) > max_w:
            text = text[:-1]
        text = text.rstrip() + "..."
    return f, text


def gtext(img, xy, text, f, c1=BLUE, c2=PURPLE) -> None:
    d = ImageDraw.Draw(img)
    bb = d.textbbox((0, 0), text, font=f)
    w, h = bb[2] - bb[0] + 6, bb[3] - bb[1] + 6
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).text((3 - bb[0], 3 - bb[1]), text, font=f, fill=255)
    img.paste(hgrad((w, h), c1, c2), (int(xy[0] + bb[0] - 3), int(xy[1] + bb[1] - 3)), mask)


def _center_text(d, cx, y, text, f, fill):
    d.text((cx - d.textlength(text, font=f) / 2, y), text, font=f, fill=fill)


def _right_text(d, rx, y, text, f, fill):
    d.text((rx - d.textlength(text, font=f), y), text, font=f, fill=fill)


# --------------------------------------------------------------------- #
# Fondo, decoración, cabecera
# --------------------------------------------------------------------- #
def _stripe(img, p0, p1, width, ring=False):
    pad = width + 6
    x0, y0 = min(p0[0], p1[0]) - pad, min(p0[1], p1[1]) - pad
    x1, y1 = max(p0[0], p1[0]) + pad, max(p0[1], p1[1]) + pad
    w, h, ss = x1 - x0, y1 - y0, 3
    m = Image.new("L", (w * ss, h * ss), 0)
    d = ImageDraw.Draw(m)

    def pill(wd, fill):
        a = ((p0[0] - x0) * ss, (p0[1] - y0) * ss)
        b = ((p1[0] - x0) * ss, (p1[1] - y0) * ss)
        d.line((a, b), fill=fill, width=wd * ss)
        for c in (a, b):
            d.ellipse((c[0] - wd * ss / 2, c[1] - wd * ss / 2, c[0] + wd * ss / 2, c[1] + wd * ss / 2), fill=fill)

    pill(width, 255)
    if ring:
        pill(width - 7, 0)
    m = m.resize((w, h), Image.LANCZOS)
    img.paste(hgrad((w, h), BLUE, PURPLE), (x0, y0), m)


def _dots(img, x, y, cols, rows, gap=26, r=4):
    d = ImageDraw.Draw(img)
    for i in range(cols):
        col = _lerp(BLUE, PURPLE, i / max(1, cols - 1))
        for j in range(rows):
            cx, cy = x + i * gap, y + j * gap
            d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=col)


def _plus(img, cx, cy, s=11):
    d = ImageDraw.Draw(img)
    d.line((cx - s, cy, cx + s, cy), fill=BLUE, width=4)
    d.line((cx, cy - s, cx, cy + s), fill=BLUE, width=4)


def new_canvas(h: int) -> Image.Image:
    img = Image.new("RGBA", (W, h), (252, 253, 255, 255))
    _dots(img, 40, 40, 4, 4)
    _dots(img, W - 40 - 3 * 26, h - 40 - 3 * 26, 4, 4)
    _stripe(img, (W - 150, 14), (W - 8, -120), 30, ring=True)
    _stripe(img, (-10, h - 20), (110, h - 150), 34)
    _stripe(img, (12, h - 10), (130, h - 120), 8, ring=False)
    _plus(img, 1010, 58)
    _plus(img, 36, 480)
    _plus(img, W - 40, h - 330)
    return img


def header(img, title: str, subtitle: str, pill: Optional[str] = None) -> None:
    """Escudo + título degradado + robot (asoma detrás de la primera tarjeta, y=270)."""
    robot = _asset("ceo_robot.png")
    if robot is not None:
        rh = 252
        rw = int(robot.width * rh / robot.height)
        img.alpha_composite(robot.resize((rw, rh), Image.LANCZOS), (W - 50 - rw, 34))
    logo = _asset("ceo_logo_color.png")
    if logo is not None:
        img.alpha_composite(logo.resize((132, 132), Image.LANCZOS), (52, 40))
    f, t = fit(title, "xb", 64, 540, 36)
    gtext(img, (204, 44), t, f)
    d = ImageDraw.Draw(img)
    f2, s = fit(subtitle, "m", 27, 540, 18)
    d.text((206, 126), s, font=f2, fill=GREY)
    if pill:
        pf = font("sb", 22)
        pw = int(_text_w(pill, pf)) + 44
        _paste_grad(img, (206, 180), (pw, 44), BLUE, PURPLE, 22)
        ImageDraw.Draw(img).text((206 + 22, 180 + 5), pill, font=pf, fill=(255, 255, 255))


def footer(img, y: int, text: Optional[str]) -> None:
    d = ImageDraw.Draw(img)
    if text:
        f = font("sb", 26)
        pw = int(_text_w(text, f)) + 64
        x = (W - pw) // 2
        card(img, (x, y, x + pw, y + 60), r=30, shadow=False, fill=(240, 245, 255))
        ImageDraw.Draw(img).text((x + 32, y + 11), text, font=f, fill=BLUE_D)
        y += 84
    _center_text(d, W / 2, y, "Powered by CEO Bot by @Sky_lent", font("m", 20), (150, 160, 185))


def _initial(name: str) -> str:
    n = (name or "?").lstrip("@")
    return (n[:1] or "?").upper()


def avatar(img, cx, cy, size, av: Optional[Image.Image], name: str, ring=(BLUE, PURPLE)) -> None:
    outer = size + 10
    ox, oy = int(cx - outer / 2), int(cy - outer / 2)
    img.paste(hgrad((outer, outer), *ring), (ox, oy), _circle_mask(outer))
    img.paste(Image.new("RGB", (size + 4, size + 4), (255, 255, 255)), (ox + 3, oy + 3), _circle_mask(size + 4))
    ax, ay = int(cx - size / 2), int(cy - size / 2)
    if av is not None:
        a = av.resize((size, size), Image.LANCZOS) if av.size != (size, size) else av
        img.alpha_composite(a.convert("RGBA"), (ax, ay))
    else:
        img.paste(hgrad((size, size), BLUE, PURPLE), (ax, ay), _circle_mask(size))
        f = font("b", int(size * 0.46))
        _center_text(ImageDraw.Draw(img), cx, cy - size * 0.36, _initial(name), f, (255, 255, 255))


def badge(img, cx, cy, d, rank: int) -> None:
    c = METALS[rank] if rank < 3 else (BLUE, PURPLE)
    x, y = int(cx - d / 2), int(cy - d / 2)
    img.paste(vgrad((d, d), *c) if rank < 3 else hgrad((d, d), *c), (x, y), _circle_mask(d))
    _center_text(ImageDraw.Draw(img), cx, cy - d * 0.37, str(rank + 1), font("b", int(d * 0.5)), (255, 255, 255))


# --------------------------------------------------------------------- #
# Datos
# --------------------------------------------------------------------- #
@dataclass(slots=True)
class RankRow:
    user_id: int
    name: str
    username: Optional[str]
    value: int
    value_text: str

    def label(self, f=None) -> str:
        cleaned = _clean_text(self.name or "", f or font("sb", 30))
        if cleaned:
            return cleaned
        return f"@{self.username}" if self.username else f"ID {self.user_id}"


def _bar(img, x, y, w, h, frac, c1=BLUE, c2=PURPLE):
    img.paste(Image.new("RGB", (w, h), (234, 240, 255)), (x, y), _rmask((w, h), h // 2))
    bw = max(h, int(w * max(0.04, min(1.0, frac))))
    _paste_grad(img, (x, y), (bw, h), c1, c2, h // 2)


def _row_card(img, y, rank, row: RankRow, av, max_v, x0=50, x1=1150, rh=88, count_w=300):
    card(img, (x0, y, x1, y + rh), r=26)
    cy = y + rh // 2
    badge(img, x0 + 48, cy, 52, rank)
    avatar(img, x0 + 134, cy, 62, av, row.name, ring=METALS[rank] if rank < 3 else (BLUE, PURPLE))
    tx = x0 + 190
    f, name = fit(row.label(), "sb", 30, x1 - tx - count_w - 20, 20)
    d = ImageDraw.Draw(img)
    d.text((tx, y + 12), name, font=f, fill=NAVY)
    _bar(img, tx, y + 58, x1 - tx - count_w, 12, row.value / max_v if max_v else 0,
         *(METALS[rank] if rank < 3 else (BLUE, PURPLE)))
    _right_text(d, x1 - 28, y + 24, row.value_text, font("b", 29), BLUE_D)


# --------------------------------------------------------------------- #
# Renderers
# --------------------------------------------------------------------- #
def render_ranking(title, subtitle, pill, rows: list[RankRow], avatars: dict, footer_text: Optional[str]) -> Image.Image:
    n = max(1, len(rows))
    h = 300 + n * 100 + 150
    img = new_canvas(h)
    header(img, title, subtitle, pill)
    max_v = max((r.value for r in rows), default=0)
    y = 300
    for i, row in enumerate(rows):
        _row_card(img, y, i, row, avatars.get(row.user_id), max_v)
        y += 100
    footer(img, y + 20, footer_text)
    return img.convert("RGB")


def render_mytop(name, username, av, groups: list[tuple[str, int, int, int]], total: int, hidden: int) -> Image.Image:
    n = max(1, len(groups))
    h = 520 + n * 118 + 150
    img = new_canvas(h)
    header(img, "MI ACTIVIDAD", "Tus mensajes en todos los grupos", "MYTOP")
    card(img, (50, 290, 1150, 480), r=32)
    avatar(img, 150, 385, 120, av, name)
    d = ImageDraw.Draw(img)
    f, nm = fit(name, "xb", 40, 470, 24)
    d.text((240, 330), nm, font=f, fill=NAVY)
    if username:
        d.text((242, 386), f"@{username}", font=font("m", 25), fill=GREY)
    d.text((242, 424), f"{len(groups) + hidden} grupos", font=font("m", 22), fill=GREY)
    _paste_grad(img, (730, 322), (380, 126), BLUE, PURPLE, 30)
    d = ImageDraw.Draw(img)
    _center_text(d, 920, 332, fmt(total), font("xb", 52), (255, 255, 255))
    _center_text(d, 920, 402, "mensajes en total", font("m", 24), (235, 240, 255))
    y = 520
    max_v = max((g[1] for g in groups), default=0)
    for i, (gname, msgs, pos, members) in enumerate(groups):
        card(img, (50, y, 1150, y + 106), r=26)
        badge(img, 112, y + 53, 56, min(pos, 99) - 1)  # medalla/número = posición en ESE grupo
        d = ImageDraw.Draw(img)
        f, gn = fit(gname, "sb", 30, 640, 20)
        d.text((165, y + 12), gn, font=f, fill=NAVY)
        d.text((165, y + 52), f"Puesto #{pos} de {members}", font=font("m", 21), fill=GREY)
        _bar(img, 165, y + 86, 640, 10, msgs / max_v if max_v else 0)
        _right_text(d, 1122, y + 28, f"{fmt(msgs)} mensajes", font("b", 30), BLUE_D)
        y += 118
    if not groups:
        ImageDraw.Draw(img).text((70, 540), "Aún no hay mensajes registrados.", font=font("m", 28), fill=GREY)
        y += 118
    footer(img, y + 10, f"y {hidden} grupos más" if hidden else None)
    return img.convert("RGB")


def render_weekly(group: str, week_label: str, top: list[RankRow], avatars: dict, total: int, new_members: int) -> Image.Image:
    rest = top[3:6]
    h = 870 + (66 + len(rest) * 100 if rest else 0) + 280
    img = new_canvas(h)
    header(img, "RESUMEN SEMANAL", group, week_label)
    card(img, (50, 290, 1150, 840), r=40)
    base = 790
    slots = {0: (450, 300, 152, 0), 1: (135, 250, 120, 1), 2: (765, 215, 120, 2)}  # idx -> (x, alto, avatar, metal)
    for idx, (bx, bh, asz, m) in slots.items():
        if idx >= len(top):
            continue
        row = top[idx]
        top_y = base - bh
        c = METALS[m]
        _paste_grad(img, (bx, top_y), (300, bh), c[0], c[1], 30, vertical=True)
        d = ImageDraw.Draw(img)
        _center_text(d, bx + 150, top_y + 8, str(idx + 1), font("xb", 80), (255, 255, 255))
        f, nm = fit(row.label(), "sb", 28, 270, 18)
        _center_text(d, bx + 150, top_y + 108, nm, f, NAVY)
        _center_text(d, bx + 150, top_y + 150, row.value_text, font("b", 27), (255, 255, 255))
        avatar(img, bx + 150, top_y - asz // 2 - 14, asz, avatars.get(row.user_id), row.name, ring=c)
    if not top:
        ImageDraw.Draw(img).text((70, 540), "Esta semana no hubo actividad.", font=font("m", 28), fill=GREY)
    y = 870
    if rest:
        d = ImageDraw.Draw(img)
        gtext(img, (58, y), "PUESTOS 4 · 5 · 6", font("xb", 30))
        y += 56
        max_v = max(r.value for r in rest)
        for i, row in enumerate(rest):
            _row_card(img, y, i + 3, row, avatars.get(row.user_id), max_v)
            y += 100
        y += 10
    for x, label, val in ((50, "MENSAJES DEL GRUPO", fmt(total)), (620, "NUEVOS INTEGRANTES", fmt(new_members))):
        card(img, (x, y + 10, x + 530, y + 140), r=30)
        d = ImageDraw.Draw(img)
        d.text((x + 34, y + 30), label, font=font("sb", 21), fill=GREY)
        gtext(img, (x + 34, y + 62), val, font("xb", 54))
    footer(img, y + 170, None)
    return img.convert("RGB")


# --------------------------------------------------------------------- #
# Orquestadores async
# --------------------------------------------------------------------- #
def to_png(image: Image.Image, name: str) -> io.BytesIO:
    buf = io.BytesIO()
    image.save(buf, format="PNG", optimize=True)
    buf.seek(0)
    buf.name = name
    return buf


async def fetch_avatars(bot: Bot, user_ids: list[int], size: int = 120) -> dict[int, Optional[Image.Image]]:
    res = await asyncio.gather(*(fetch_avatar(bot, uid, size) for uid in user_ids), return_exceptions=True)
    return {uid: (a if isinstance(a, Image.Image) else None) for uid, a in zip(user_ids, res)}


def entry_row(e: ActivityEntry, period: str) -> RankRow:
    v = e.today_messages if period == "today" else e.week_messages if period == "week" else e.total_messages
    return RankRow(e.user_id, e.display_name, e.username, v, f"{fmt(v)} mensajes")


async def rows_to_ranking_image(bot, title, subtitle, pill, rows, footer_text, name="ranking.png") -> io.BytesIO:
    avatars = await fetch_avatars(bot, [r.user_id for r in rows], 72)
    img = await asyncio.to_thread(render_ranking, title, subtitle, pill, rows, avatars, footer_text)
    return to_png(img, name)


@dataclass(slots=True)
class RankingResult:
    photo: io.BytesIO
    caption: str


async def build_messages_ranking(bot: Bot, db: Database, chat: Chat, period: str, scope: str = "group") -> Optional[RankingResult]:
    """Ranking de mensajes (scope 'group' o 'global'). None si no hay datos."""
    glob = scope == "global"
    entries = (await db.get_activity_ranking_global(period, ROW_COUNT) if glob
               else await db.get_activity_ranking(chat.id, period, limit=ROW_COUNT))
    if not entries:
        return None
    rows = [entry_row(e, period) for e in entries]
    if glob:
        total = await db.get_activity_total_global(period)
        sub, foot = "Ranking global · todos los grupos", f"Total global: {fmt(total)} mensajes"
    else:
        _u, total = await db.get_activity_group_totals(chat.id)
        sub, foot = chat.title or "Ranking del grupo", f"Total del grupo: {fmt(total)} mensajes"
    pill = f"{'GLOBAL' if glob else 'GRUPO'} · {PERIOD_LABELS.get(period, 'Siempre').upper()}"
    photo = await rows_to_ranking_image(bot, "TOP MENSAJES", sub, pill, rows, foot, f"ranking_{scope}_{period}.png")
    lines = [f"🏆 TOP MENSAJES — {'🌎 Global' if glob else '📍 Grupo'} · {PERIOD_LABELS.get(period, 'Siempre')}", ""]
    for i, r in enumerate(rows, 1):
        lines.append(f"{i}. {'@' + r.username if r.username else r.name} — {r.value_text}")
    lines += ["", f"💬 {foot}"]
    return RankingResult(photo, "\n".join(lines))


async def build_mytop(bot: Bot, db: Database, user) -> io.BytesIO:
    data = await db.get_user_group_activity(user.id)
    total = sum(g[2] for g in data)
    shown = data[:30]
    clean = lambda t: _clean_text(t or "", font("sb", 30)) or "Grupo"  # noqa: E731
    groups = [(clean(g[1]), g[2], g[3], g[4]) for g in shown]
    av = (await fetch_avatars(bot, [user.id], 120)).get(user.id)
    name = _clean_text(user.full_name or "", font("xb", 40)) or (f"@{user.username}" if user.username else f"ID {user.id}")
    img = await asyncio.to_thread(render_mytop, name, user.username, av, groups, total, len(data) - len(shown))
    return to_png(img, "mytop.png")


async def build_weekly_podium(bot: Bot, db: Database, group_id: int, title: str, week_label: str) -> Optional[io.BytesIO]:
    entries = await db.get_activity_ranking(group_id, "week", limit=6)
    total = await db.get_activity_week_total(group_id)
    new_members = await db.get_weekly_new_members(group_id)
    if not entries and total == 0 and new_members == 0:
        return None
    rows = [entry_row(e, "week") for e in entries]
    for r in rows:
        r.value_text = f"{fmt(r.value)} msgs"
    avatars = await fetch_avatars(bot, [r.user_id for r in rows], 152)
    clean_title = _clean_text(title or "", font("m", 27)) or "Resumen del grupo"
    img = await asyncio.to_thread(render_weekly, clean_title, week_label, rows, avatars, total, new_members)
    return to_png(img, "resumen_semanal.png")
