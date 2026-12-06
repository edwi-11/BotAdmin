"""
services/ads_receipts.py
Comprobante PNG profesional con Pillow (se genera solo tras confirmar un pago).
Usa el logo y las fuentes que ya trae el proyecto (assets/branding, assets/fonts/poppins).
"""
from __future__ import annotations

import asyncio
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from config import BASE_DIR

FONTS = BASE_DIR / "assets" / "fonts" / "poppins"
LOGO = BASE_DIR / "assets" / "branding" / "ceo_logo.png"

BG, CARD, INK, MUTED = (244, 246, 251), (255, 255, 255), (28, 32, 56), (110, 118, 150)
ACCENT, ACCENT2, GREEN = (67, 56, 202), (124, 58, 237), (22, 163, 74)
W, H = 900, 1370


def _font(name: str, size: int) -> ImageFont.FreeTypeFont:
    try:
        return ImageFont.truetype(str(FONTS / name), size)
    except OSError:
        return ImageFont.load_default()


def _gradient(width: int, height: int) -> Image.Image:
    img = Image.new("RGB", (width, height), ACCENT)
    px = img.load()
    for x in range(width):
        t = x / max(1, width - 1)
        c = tuple(int(ACCENT[i] + (ACCENT2[i] - ACCENT[i]) * t) for i in range(3))
        for y in range(height):
            px[x, y] = c
    return img


def render_receipt(data: dict, out_path: Path) -> Path:
    """data: number, name, username, user_id, plan, method, amount, premium, purchased, starts, expires, status."""
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)

    # Cabecera con degradado + logo
    img.paste(_gradient(W, 230), (0, 0))
    if LOGO.is_file():
        logo = Image.open(LOGO).convert("RGBA").resize((120, 120))
        plate = Image.new("RGBA", (140, 140), (255, 255, 255, 255))
        mask = Image.new("L", (140, 140), 0)
        ImageDraw.Draw(mask).ellipse((0, 0, 139, 139), fill=255)
        img.paste(plate, (60, 45), mask)
        img.paste(logo, (70, 55), logo)
    d.text((225, 62), "COMPROBANTE DE PAGO", font=_font("Poppins-ExtraBold.ttf", 40), fill="white")
    d.text((225, 118), "Servicio oficial de publicidad", font=_font("Poppins-Regular.ttf", 26), fill=(226, 232, 255))
    d.text((225, 158), data["number"], font=_font("Poppins-SemiBold.ttf", 28), fill="white")

    # Tarjeta
    d.rounded_rectangle((40, 200, W - 40, H - 60), radius=28, fill=CARD)
    label_f, value_f = _font("Poppins-Regular.ttf", 22), _font("Poppins-SemiBold.ttf", 27)
    rows = [
        ("Cliente", data["name"]),
        ("Usuario", data["username"] or "—"),
        ("ID de Telegram", str(data["user_id"])),
        ("Plan adquirido", data["plan"]),
        ("Método de pago", data["method"]),
        ("Importe", data["amount"]),
        ("Complemento premium", data["premium"]),
        ("Fecha de compra", data["purchased"]),
        ("Inicio de suscripción", data["starts"]),
        ("Vencimiento", data["expires"]),
    ]
    y = 250
    for i, (label, value) in enumerate(rows):
        d.text((80, y), label.upper(), font=_font("Poppins-Medium.ttf", 18), fill=MUTED)
        value = str(value)
        while d.textlength(value, font=value_f) > W - 160 and len(value) > 4:
            value = value[:-2] + "…"
        d.text((80, y + 28), value, font=value_f, fill=INK)
        y += 90
        if i < len(rows) - 1:
            d.line((80, y - 14, W - 80, y - 14), fill=(232, 235, 245), width=2)

    # Sello PAGADO
    bw, bh = 330, 78
    bx, by = (W - bw) // 2, y + 10
    d.rounded_rectangle((bx, by, bx + bw, by + bh), radius=39, fill=GREEN)
    f = _font("Poppins-ExtraBold.ttf", 38)
    tw = d.textlength(data["status"], font=f)
    d.text((bx + (bw - tw) / 2, by + 14), data["status"], font=f, fill="white")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path, "PNG", optimize=True)
    return out_path


async def render_receipt_async(data: dict, out_path: Path) -> Path:
    return await asyncio.to_thread(render_receipt, data, out_path)
