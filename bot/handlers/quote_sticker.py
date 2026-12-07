"""
handlers/quote_sticker.py
Comando /q — convierte el mensaje respondido en una "tarjeta de cita"
al estilo Telegram y la envía como sticker (o como imagen, si se pide).

Uso:
    /q                         -> cita el mensaje respondido como sticker
    /q red / blue / green / purple / orange / pink / black / white / gray
                                -> color del fondo de la tarjeta
    /q #cbafff                  -> color personalizado (hex)
    /q random                   -> color aleatorio
    /q i / img / p / png        -> envía como imagen (foto) en vez de sticker
    /q r                        -> si el mensaje respondido a su vez respondía
                                    a otro mensaje, ese mensaje "padre" se
                                    agrega como una burbuja completa más
                                    (nombre, texto y adjuntos) arriba de la
                                    burbuja principal, mostrando ambos
                                    mensajes dentro del mismo sticker.
    /q 1 / /q 2 / /q 3 ...      -> además del mensaje respondido, muestra los
                                    N mensajes anteriores a él en el chat, en
                                    orden cronológico (conversación).

Todo es combinable: /q r 2, /q 4 r, /q i red 2, etc.

Qué se dibuja además del texto (según el tipo de mensaje citado):
    foto, sticker, video, GIF, nota de video -> miniatura
    documento, audio, nota de voz            -> tarjeta con ícono
    ubicación / venue                        -> tarjeta con coordenadas
    encuesta                                 -> tarjeta con la pregunta
    contacto                                 -> tarjeta con nombre/teléfono
    reenviado                                -> insignia "↪ Reenviado"
    emojis premium (custom_emoji)            -> se descargan y se dibujan
                                                 tal cual (si son estáticos);
                                                 si no se pudieron descargar,
                                                 se dibuja el emoji unicode
                                                 equivalente (el que Telegram
                                                 manda como respaldo en el
                                                 propio texto), y si tampoco
                                                 hay forma de dibujarlo, se
                                                 omite ESE emoji puntual —
                                                 nunca se muestra un cuadrito
                                                 "□" roto. Esto también aplica
                                                 a nombres con emoji premium.

Limitaciones que vienen de la Bot API de Telegram y no se pueden evitar:
    - Stickers/GIFs o emojis premium ANIMADOS (.tgs / Lottie) no se pueden
      rasterizar sin la librería `rlottie`; se usa la miniatura estática
      que Telegram manda, o si no hay, se cae al emoji unicode original.
    - Stickers/GIFs en VIDEO (.webm) necesitarían `ffmpeg`; mismo fallback.
    - La ubicación se muestra como tarjeta con coordenadas, no como mapa
      real (necesitaría una API de mapas con su propia clave).

Requiere Pillow (ya en requirements.txt). El texto se dibuja con las
fuentes DejaVu Sans que vienen EMPAQUETADAS en `bot/assets/fonts/` (no
dependen de que el servidor tenga fuentes instaladas — si a esa carpeta
le falta algún archivo, cae a buscarlas en el sistema, y si tampoco las
encuentra ahí, Pillow usa una fuente de emergencia minúscula que hace
que todo el texto/espaciado se vea roto; por eso es importante que la
carpeta `assets/fonts/` viaje junto con este archivo).
Para emojis a color de verdad hace falta una fuente de emoji-color
instalada en el servidor (opcional, ej. `apt install fonts-noto-color-emoji`)
— pero los emojis NORMALES ya no dependen de esto: se descargan como
imagen (ver utils/telegram_media.py) la primera vez que aparecen.
"""
from __future__ import annotations

import asyncio
import io
import logging
import random
import re
import unicodedata
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Optional

from fontTools.ttLib import TTFont
from PIL import Image, ImageDraw, ImageFilter, ImageFont
from telegram import ChatMemberAdministrator, ChatMemberOwner, Message, MessageEntity, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from utils.formatting import error
from utils.message_log import describe_media, get_previous
from utils.telegram_media import (
    MediaThumb,
    _download_image,
    circular_crop,
    fetch_avatar,
    fetch_custom_emoji_images,
    fetch_message_media,
    fetch_unicode_emoji_images,
    fit_within,
    rounded_crop,
)

logger = logging.getLogger(__name__)

# --------------------------------------------------------------------- #
# Fuentes — primero se busca la que viaja EMPAQUETADA con el bot en
# bot/assets/fonts/ (así funciona igual sin importar qué tenga instalado
# el servidor); si por algo falta ese archivo, se prueban rutas típicas
# del sistema como respaldo.
# --------------------------------------------------------------------- #
_ASSETS_FONTS_DIR = Path(__file__).resolve().parent.parent / "assets" / "fonts"

_REGULAR_FONT_PATHS = [
    str(_ASSETS_FONTS_DIR / "DejaVuSans.ttf"),
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
]
_BOLD_FONT_PATHS = [
    str(_ASSETS_FONTS_DIR / "DejaVuSans-Bold.ttf"),
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
]
_ITALIC_FONT_PATHS = [
    str(_ASSETS_FONTS_DIR / "DejaVuSans-Oblique.ttf"),
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Oblique.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Italic.ttf",
]
# Fuente de emoji A COLOR (opcional, del sistema). Si no está, los emojis
# normales igual se ven bien porque se descargan como imagen (ver
# utils/telegram_media.fetch_unicode_emoji_images); esta fuente es solo
# un respaldo extra para el caso en que la descarga falle.
_COLOR_EMOJI_FONT_PATHS = [
    "/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf",
    "/usr/share/fonts/noto/NotoColorEmoji.ttf",
    "/usr/share/fonts/truetype/noto-color-emoji/NotoColorEmoji.ttf",
]

_font_cache: dict[tuple[str, int], ImageFont.FreeTypeFont] = {}


def _load_font(paths: list[str], size: int) -> ImageFont.FreeTypeFont:
    key = (paths[0] if paths else "default", size)
    if key in _font_cache:
        return _font_cache[key]
    for path in paths:
        try:
            font = ImageFont.truetype(path, size)
            _font_cache[key] = font
            return font
        except OSError:
            continue
    logger.warning(
        "No se encontró ninguna fuente TrueType en %s (¿falta la carpeta bot/assets/fonts/?). "
        "Usando la fuente de respaldo de Pillow a tamaño %s.",
        paths, size,
    )
    try:
        # Pillow >= 10.1: load_default(size=...) devuelve una fuente
        # escalable de verdad, no el bitmap fijo diminuto de versiones
        # viejas — así que aunque falten TODAS las fuentes, el layout no
        # queda roto/desalineado.
        font = ImageFont.load_default(size=size)
    except TypeError:
        font = ImageFont.load_default()
    _font_cache[key] = font
    return font


def _load_color_emoji_font() -> Optional[ImageFont.FreeTypeFont]:
    key = ("__color_emoji__", 0)
    if key in _font_cache:
        cached = _font_cache[key]
        return cached if cached is not None else None
    for path in _COLOR_EMOJI_FONT_PATHS:
        try:
            # Las fuentes de emoji a color suelen venir con un solo tamaño de
            # "strike" embebido (típicamente 109px); Pillow igual la puede
            # usar con draw.text(..., embedded_color=True).
            font = ImageFont.truetype(path, 109)
            _font_cache[key] = font
            return font
        except OSError:
            continue
    _font_cache[key] = None
    return None


# --------------------------------------------------------------------- #
# Glifos realmente soportados por la fuente empaquetada (mismo enfoque que
# utils/ranking_image.py): se lee la tabla `cmap` real de la fuente en vez
# de usar ImageFont.getmask().getbbox(), porque el glifo ".notdef" (el
# "cuadrito" □ que se dibuja cuando falta un carácter) muchas veces SÍ
# tiene un bbox no vacío, así que ese chequeo no detecta el problema.
# --------------------------------------------------------------------- #
@lru_cache(maxsize=None)
def _font_cmap(font_path: str) -> frozenset[int]:
    try:
        tt = TTFont(font_path, lazy=True)
        cmap = tt.getBestCmap() or {}
        return frozenset(cmap.keys())
    except Exception:  # noqa: BLE001
        logger.warning("No se pudo leer la tabla cmap de %s", font_path)
        return frozenset()


def _regular_font_cmap() -> frozenset[int]:
    """Cmap de la fuente "regular" empaquetada/del sistema (la misma
    familia tipográfica que usan name_font/text_font/etc., solo cambia
    el tamaño, así que su cobertura de caracteres es la misma)."""
    for path in _REGULAR_FONT_PATHS:
        if Path(path).is_file():
            return _font_cmap(path)
    return frozenset()


# NFKC ya normaliza la mayoría de las "fuentes" unicode decorativas
# (negrita, cursiva, gótica, ancho completo, círculos, etc.), pero el
# estilo "small caps" (ᴀʙᴄᴅᴇ...), muy usado también para decorar nombres,
# no tiene descomposición de compatibilidad. Se mapea a mano.
_SMALLCAPS_MAP = str.maketrans(
    "ᴀʙᴄᴅᴇꜰɢʜɪᴊᴋʟᴍɴᴏᴘǫʀᴛᴜᴠᴡʏᴢ",
    "ABCDEFGHIJKLMNOPQRTUVWYZ",
)


# --------------------------------------------------------------------- #
# Saneo de texto — se preserva el texto tal cual llega (mayúsculas/
# minúsculas, espacios invisibles, emojis, RTL, CJK...) siempre que la
# fuente lo pueda dibujar. Se descartan caracteres de control C0 (salvo
# salto de línea/tab) y sustitutos UTF-16 sueltos (inválidos por sí solos
# en un str de Python), se normalizan tipografías Unicode "decoradas" a su
# forma normal equivalente (ej. 𝓔𝓭𝔀𝓲𝓷 -> Edwin, Ⓔⓝⓒⓘⓞ -> Encio, sᴛᴠᴇ -> STVE)
# y, si aun así queda algún carácter que la fuente no sepa dibujar (otro
# alfabeto o símbolo que ni la fuente empaquetada ni la del sistema
# cubran), se descarta puntualmente ese carácter: es preferible perder un
# carácter aislado a mostrar un cuadrito "□" (tofu) roto en el sticker.
# --------------------------------------------------------------------- #
def _sanitize_text(text: str) -> str:
    cleaned = []
    for ch in text:
        cat = unicodedata.category(ch)
        if cat == "Cs":
            continue
        if cat == "Cc" and ch not in ("\n", "\t"):
            continue
        cleaned.append(ch)
    result = "".join(cleaned).strip("\n").strip()

    cmap = _regular_font_cmap()
    if not cmap:
        return unicodedata.normalize("NFKC", result.translate(_SMALLCAPS_MAP))

    out: list[str] = []
    for ch in result:
        if _keep_regardless_of_font(ch) or ord(ch) in cmap:
            out.append(ch)  # tipografía original, tal cual
            continue
        # La fuente no dibuja este carácter: se intenta su forma normal
        # equivalente (𝓔 -> E, Ⓔ -> E, ᴀ -> A) y si tampoco, se omite.
        alt = unicodedata.normalize("NFKC", ch.translate(_SMALLCAPS_MAP))
        if alt and all(_keep_regardless_of_font(c) or ord(c) in cmap for c in alt):
            out.append(alt)
    result = "".join(out)

    return result


def _keep_regardless_of_font(ch: str) -> bool:
    """Caracteres que el filtro de glifos de arriba NUNCA debe descartar,
    aunque `ch` no esté en la tabla `cmap` de la fuente de texto: los
    emojis unicode (incluidos los que actúan como "placeholder" de un
    emoji premium) no se dibujan con esa fuente — se resuelven aparte,
    como imagen descargada o, si eso falla, con la fuente de emoji a
    color del sistema (ver _draw_rich_text) — así que borrarlos acá
    los haría desaparecer del todo en vez de solo evitar el tofu."""
    if ch.isspace():
        return True
    code = ord(ch)
    return (
        _is_emoji_codepoint(code)
        or code in _VARIATION_SELECTORS
        or _REGIONAL_INDICATOR[0] <= code <= _REGIONAL_INDICATOR[1]
        or _SKIN_TONES[0] <= code <= _SKIN_TONES[1]
    )


# --------------------------------------------------------------------- #
# Detección de "runs" de emoji dentro de una línea, para poder elegir
# fuente de emoji (a color, si hay) en vez de la fuente normal, sin romper
# secuencias compuestas (ZWJ, banderas, tonos de piel).
# --------------------------------------------------------------------- #
_EMOJI_RANGES: list[tuple[int, int]] = [
    (0x1F000, 0x1FFFF),
    (0x2600, 0x27BF),
    (0x2190, 0x21FF),
    (0x2B00, 0x2BFF),
    (0x2300, 0x23FF),
    (0xFE00, 0xFE0F),
]
_JOINERS = {0x200D}  # ZWJ


def _is_emoji_codepoint(code: int) -> bool:
    return code in _JOINERS or any(start <= code <= end for start, end in _EMOJI_RANGES)


def _split_runs(text: str) -> list[tuple[str, bool]]:
    """Divide `text` en tramos alternados (texto, es_emoji)."""
    if not text:
        return []
    runs: list[tuple[str, bool]] = []
    current = text[0]
    current_is_emoji = _is_emoji_codepoint(ord(text[0]))
    for ch in text[1:]:
        is_emoji = _is_emoji_codepoint(ord(ch))
        if is_emoji == current_is_emoji:
            current += ch
        else:
            runs.append((current, current_is_emoji))
            current = ch
            current_is_emoji = is_emoji
    runs.append((current, current_is_emoji))
    return runs


_REGIONAL_INDICATOR = (0x1F1E6, 0x1F1FF)
_SKIN_TONES = (0x1F3FB, 0x1F3FF)


def _emoji_clusters(run: str) -> list[str]:
    """Divide un tramo YA sabido-todo-emoji en 'clusters' (cada uno es un
    solo emoji visual): agrupa banderas (2 indicadores regionales), y
    secuencias unidas con ZWJ (familias, profesiones con género, etc.) y
    sus modificadores de tono de piel / selectores de variación, para
    poder pedir/pegar UNA imagen por emoji visual en vez de una por
    carácter suelto."""
    clusters: list[str] = []
    i, n = 0, len(run)
    while i < n:
        code = ord(run[i])
        if _REGIONAL_INDICATOR[0] <= code <= _REGIONAL_INDICATOR[1] and i + 1 < n and (
            _REGIONAL_INDICATOR[0] <= ord(run[i + 1]) <= _REGIONAL_INDICATOR[1]
        ):
            clusters.append(run[i:i + 2])
            i += 2
            continue

        j = i + 1

        def _consume_modifiers(j: int) -> int:
            while j < n and (ord(run[j]) in _VARIATION_SELECTORS or _SKIN_TONES[0] <= ord(run[j]) <= _SKIN_TONES[1]):
                j += 1
            return j

        j = _consume_modifiers(j)
        while j < n and ord(run[j]) == 0x200D and j + 1 < n:
            j += 2  # ZWJ + el siguiente carácter base
            j = _consume_modifiers(j)

        clusters.append(run[i:j])
        i = j
    return clusters


_VARIATION_SELECTORS = {0xFE0E, 0xFE0F}


def _collect_emoji_clusters(*texts: str) -> set[str]:
    """Todos los clusters de emoji unicode 'normales' presentes en `texts`
    (nombre, mensaje, vista previa de respuesta, etc.), listos para
    pedirle sus imágenes a utils.telegram_media.fetch_unicode_emoji_images."""
    found: set[str] = set()
    for text in texts:
        if not text:
            continue
        for run_text, is_emoji in _split_runs(text):
            if is_emoji:
                found.update(_emoji_clusters(run_text))
    return found


# --------------------------------------------------------------------- #
# Offsets UTF-16 (los que usa Telegram) <-> índices de str de Python
# --------------------------------------------------------------------- #
def _utf16_unit_len(ch: str) -> int:
    return 2 if ord(ch) > 0xFFFF else 1


def _utf16_offset_to_py_index(text: str, utf16_offset: int) -> int:
    count = 0
    for i, ch in enumerate(text):
        if count >= utf16_offset:
            return i
        count += _utf16_unit_len(ch)
    return len(text)


def _custom_emoji_spans(text: str, entities: Optional[list[MessageEntity]]) -> list[tuple[int, int, str]]:
    """[(inicio_py, fin_py, custom_emoji_id), ...] ordenado, sobre `text`."""
    if not entities:
        return []
    spans = []
    for e in entities:
        if e.type != MessageEntity.CUSTOM_EMOJI or not e.custom_emoji_id:
            continue
        start = _utf16_offset_to_py_index(text, e.offset)
        end = _utf16_offset_to_py_index(text, e.offset + e.length)
        if start < end:
            spans.append((start, end, e.custom_emoji_id))
    spans.sort(key=lambda s: s[0])
    return spans


# --------------------------------------------------------------------- #
# Colores
# --------------------------------------------------------------------- #
_NAMED_COLORS: dict[str, tuple[int, int, int]] = {
    "red": (168, 39, 40),
    "blue": (34, 66, 122),
    "green": (36, 97, 62),
    "purple": (78, 52, 122),
    "orange": (163, 90, 24),
    "pink": (150, 45, 92),
    "black": (24, 24, 26),
    "white": (235, 235, 235),
    "gray": (60, 62, 66),
    "grey": (60, 62, 66),
}

_ACCENT_COLORS = [
    (230, 126, 118), (250, 168, 121), (167, 151, 227),
    (124, 199, 128), (111, 202, 204), (102, 169, 224), (238, 123, 175),
]


def _accent_color_for(seed: int) -> tuple[int, int, int]:
    return _ACCENT_COLORS[seed % len(_ACCENT_COLORS)]


def _parse_hex(text: str) -> Optional[tuple[int, int, int]]:
    text = text.strip().lstrip("#")
    if len(text) != 6:
        return None
    try:
        return tuple(int(text[i:i + 2], 16) for i in (0, 2, 4))  # type: ignore[return-value]
    except ValueError:
        return None


def _text_is_light(rgb: tuple[int, int, int]) -> bool:
    r, g, b = rgb
    luminance = 0.299 * r + 0.587 * g + 0.114 * b
    return luminance > 150


# --------------------------------------------------------------------- #
# Parseo de argumentos:
# /q [red|blue|...|#hex|random] [i|img|p|png] [r|reply] [N]
# --------------------------------------------------------------------- #
def _parse_command_args(args: list[str]) -> tuple[Optional[tuple[int, int, int]], bool, bool, int]:
    """Devuelve (color_de_fondo, como_imagen, incluir_padre, cantidad_previos)."""
    bg = None
    as_image = False
    reply_mode = False
    count = 0

    for raw in args:
        token = raw.strip().lower()
        if token in ("i", "img", "p", "png", "image", "imagen"):
            as_image = True
        elif token in ("r", "reply", "responde", "respondido"):
            reply_mode = True
        elif token.isdigit():
            count = max(count, min(int(token), 10))  # tope de 10 para no romper el sticker
        elif token == "random":
            bg = tuple(random.randint(30, 200) for _ in range(3))  # type: ignore[assignment]
        elif token.startswith("#"):
            parsed = _parse_hex(token)
            if parsed:
                bg = parsed
        elif token in _NAMED_COLORS:
            bg = _NAMED_COLORS[token]

    return bg, as_image, reply_mode, count


# --------------------------------------------------------------------- #
# Word-wrap con truncado a una cantidad máxima de líneas
# --------------------------------------------------------------------- #
def _wrap_and_truncate(
    draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont, max_width: int, max_lines: int
) -> list[str]:
    words = text.split(" ")
    lines: list[str] = []
    current = ""
    for word in words:
        candidate = f"{current} {word}".strip()
        if draw.textlength(candidate, font=font) <= max_width:
            current = candidate
        else:
            if current:
                lines.append(current)
            current = word
            while draw.textlength(current, font=font) > max_width and len(current) > 1:
                current = current[:-1]
        if len(lines) >= max_lines:
            break
    if current and len(lines) < max_lines:
        lines.append(current)

    lines = lines[:max_lines] or [""]
    if len(" ".join(lines)) < len(text.strip()) and lines:
        last = lines[-1]
        while draw.textlength(last + "…", font=font) > max_width and len(last) > 1:
            last = last[:-1]
        lines[-1] = last.rstrip() + "…"
    return lines


def _wrap_preserving_emoji_spans(
    draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont, max_width: int, max_lines: int
) -> list[tuple[str, int]]:
    """Como _wrap_and_truncate, pero además devuelve, por línea, el índice
    (en `text`) donde empieza esa línea — necesario para poder ubicar los
    emojis premium (que se referencian por offset en el texto original)."""
    lines = _wrap_and_truncate(draw, text, font, max_width, max_lines)
    out: list[tuple[str, int]] = []
    search_from = 0
    for line in lines:
        probe = line.rstrip("…").rstrip()
        idx = text.find(probe, search_from) if probe else search_from
        if idx == -1:
            idx = search_from
        out.append((line, idx))
        search_from = idx + len(probe)
    return out


# --------------------------------------------------------------------- #
# Dibuja texto (nombre O mensaje — se usa para ambos) sustituyendo:
#   1) emojis premium (custom_emoji) por su imagen real, si se descargó;
#   2) emojis unicode normales por su imagen real (estilo Twemoji), si se
#      descargó;
#   3) y solo si ninguna de las dos está disponible, cae a dibujar el
#      carácter con la fuente de emoji-color del sistema (si hay) o, en
#      último caso, con la fuente de texto normal (riesgo de "tofu").
# Devuelve el ancho total dibujado (útil si hace falta medir de nuevo).
# --------------------------------------------------------------------- #
def _draw_rich_text(
    draw: ImageDraw.ImageDraw,
    xy: tuple[int, int],
    line: str,
    line_start_idx: int,
    font: ImageFont.FreeTypeFont,
    emoji_font: Optional[ImageFont.FreeTypeFont],
    fill: tuple[int, int, int],
    custom_spans: list[tuple[int, int, str]],
    custom_images: dict[str, Optional[Image.Image]],
    unicode_images: dict[str, Optional[Image.Image]],
    canvas: Image.Image,
) -> int:
    x, y = xy
    start_x = x
    font_size = font.size
    pos = 0  # índice dentro de `line`
    while pos < len(line):
        abs_idx = line_start_idx + pos

        # 1) ¿Emoji premium con imagen ya descargada en este punto?
        custom = next(
            (s for s in custom_spans if s[0] <= abs_idx < s[1] and custom_images.get(s[2]) is not None), None
        )
        if custom:
            _, span_end, emoji_id = custom
            span_len_in_line = min(span_end, line_start_idx + len(line)) - abs_idx
            paste = custom_images[emoji_id].convert("RGBA").resize((font_size, font_size), Image.LANCZOS)
            canvas.paste(paste, (int(x), int(y)), paste)
            x += font_size
            pos += span_len_in_line
            continue

        rest = line[pos:]
        run_text, run_is_emoji = _split_runs(rest)[0]
        # No cruzar hacia un emoji premium ya cubierto más adelante en el run.
        for s in custom_spans:
            if s[0] > abs_idx and s[0] < abs_idx + len(run_text) and custom_images.get(s[2]) is not None:
                run_text = run_text[: s[0] - abs_idx]
                break

        if not run_is_emoji:
            draw.text((x, y), run_text, font=font, fill=fill)
            x += draw.textlength(run_text, font=font)
            pos += len(run_text)
            continue

        # 2) Emoji(s) unicode normales (incluye el placeholder de un emoji
        #    premium cuando no se pudo descargar su imagen — ver punto 1):
        #    un cluster (un emoji visual) a la vez.
        for cluster in _emoji_clusters(run_text):
            img = unicode_images.get(cluster)
            if img is not None:
                paste = img.convert("RGBA").resize((font_size, font_size), Image.LANCZOS)
                canvas.paste(paste, (int(x), int(y)), paste)
                x += font_size
                continue
            if emoji_font is not None:
                try:
                    tmp = Image.new("RGBA", (136, 136), (0, 0, 0, 0))
                    ImageDraw.Draw(tmp).text((0, 0), cluster, font=emoji_font, embedded_color=True)
                    tmp = tmp.resize((font_size, font_size), Image.LANCZOS)
                    canvas.paste(tmp, (int(x), int(y)), tmp)
                    x += font_size
                    continue
                except OSError:
                    pass
            # Última opción: dibujar con la fuente de texto normal, pero
            # SOLO si de verdad tiene el glifo para ese carácter — si no,
            # se omite ese emoji puntual (mejor perder un emoji aislado
            # que mostrar un cuadrito "□" roto), y el resto del nombre o
            # mensaje sigue intacto.
            cmap = _regular_font_cmap()
            if not cmap or all(ord(c) in cmap for c in cluster if not c.isspace()):
                draw.text((x, y), cluster, font=font, fill=fill)
                x += draw.textlength(cluster, font=font)
        pos += len(run_text)

    return int(x - start_x)


# --------------------------------------------------------------------- #
# Filas de la tarjeta (cada una es un mensaje: el citado, uno de contexto,
# o la vista previa de "a qué respondía")
# --------------------------------------------------------------------- #
@dataclass(slots=True)
class _Attachment:
    icon: str
    title: str
    subtitle: str = ""


@dataclass(slots=True)
class _ReplyPreview:
    name: str
    text: str
    seed: int


@dataclass(slots=True)
class _Row:
    name: str
    text: str
    seed: int
    emoji_spans: list[tuple[int, int, str]] = field(default_factory=list)
    emoji_images: dict[str, Optional[Image.Image]] = field(default_factory=dict)
    avatar: Optional[Image.Image] = None
    media: Optional[MediaThumb] = None
    attachment: Optional[_Attachment] = None
    forwarded_from: Optional[str] = None
    reply_preview: Optional[_ReplyPreview] = None
    title: Optional[str] = None
    role_label: Optional[str] = None


def _sender_name(message: Message) -> tuple[str, int]:
    if message.from_user:
        name = message.from_user.full_name or message.from_user.username or "Usuario"
        seed = message.from_user.id
    elif message.sender_chat:
        name = message.sender_chat.title or "Canal"
        seed = message.sender_chat.id
    else:
        name, seed = "Usuario", 0
    return name, (seed or hash(name))


def _forward_label(message: Message) -> Optional[str]:
    origin = getattr(message, "forward_origin", None)
    if origin is None:
        return None
    kind = getattr(origin, "type", "")
    if kind == "user" and getattr(origin, "sender_user", None):
        return origin.sender_user.first_name or origin.sender_user.username or "alguien"
    if kind == "hidden_user":
        return getattr(origin, "sender_user_name", None) or "alguien"
    if kind == "chat" and getattr(origin, "sender_chat", None):
        return origin.sender_chat.title or "un canal"
    if kind == "channel" and getattr(origin, "chat", None):
        return origin.chat.title or "un canal"
    return "otro chat"


def _build_attachment(message: Message) -> Optional[_Attachment]:
    if message.document:
        size = message.document.file_size or 0
        subtitle = _human_size(size) if size else ""
        return _Attachment("📄", message.document.file_name or "Documento", subtitle)
    if message.audio:
        title = message.audio.title or message.audio.file_name or "Audio"
        subtitle = message.audio.performer or _human_duration(message.audio.duration)
        return _Attachment("🎵", title, subtitle)
    if message.voice:
        return _Attachment("🎤", "Nota de voz", _human_duration(message.voice.duration))
    if message.location:
        loc = message.location
        return _Attachment("📍", "Ubicación", f"{loc.latitude:.5f}, {loc.longitude:.5f}")
    if message.venue:
        return _Attachment("📍", message.venue.title, message.venue.address or "")
    if message.poll:
        poll = message.poll
        subtitle = f"{len(poll.options)} opciones · {poll.total_voter_count} votos"
        return _Attachment("📊", poll.question, subtitle)
    if message.contact:
        contact = message.contact
        name = " ".join(filter(None, [contact.first_name, contact.last_name])) or "Contacto"
        return _Attachment("👤", name, contact.phone_number or "")
    if message.dice:
        return _Attachment(message.dice.emoji, f"Dado: {message.dice.value}", "")
    return None


def _human_size(n: int) -> str:
    n = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def _human_duration(seconds: int) -> str:
    m, s = divmod(int(seconds or 0), 60)
    return f"{m}:{s:02d}"


def _has_media(message: Message) -> bool:
    return bool(
        message.photo or message.sticker or message.video or message.animation or message.video_note
    )


async def _member_title(bot, chat_id, user_id) -> Optional[str]:
    """owner / admin / título personalizado dentro del grupo (None si es miembro normal)."""
    try:
        member = await bot.get_chat_member(chat_id, user_id)
    except Exception:  # noqa: BLE001
        return None
    if isinstance(member, (ChatMemberOwner, ChatMemberAdministrator)):
        custom = _sanitize_text(getattr(member, "custom_title", None) or "")
        return custom or ("owner" if isinstance(member, ChatMemberOwner) else "admin")
    return None


async def _chat_avatar(bot, chat_id, size: int = 96) -> Optional[Image.Image]:
    try:
        chat = await bot.get_chat(chat_id)
        if chat.photo:
            img = await _download_image(bot, chat.photo.small_file_id)
            return circular_crop(img, size) if img is not None else None
    except Exception:  # noqa: BLE001
        pass
    return None


async def _row_from_message(
    bot, message: Message, *, with_avatar: bool = False, with_media: bool = False,
    chat_id=None, unwrap_forward: bool = False, role_label: Optional[str] = None,
) -> _Row:
    name, seed = _sender_name(message)
    user_id = message.from_user.id if message.from_user else None
    forwarded = _forward_label(message)
    avatar_chat_id = None

    # Mensaje recuperado desde un enlace (se reenvía temporalmente para leerlo):
    # la identidad real es la del autor original, no la del bot.
    if unwrap_forward:
        origin = getattr(message, "forward_origin", None)
        kind = getattr(origin, "type", "")
        user_id = None
        if kind == "user" and origin.sender_user:
            u = origin.sender_user
            name, seed, user_id = u.full_name or u.username or "Usuario", u.id, u.id
        elif kind == "hidden_user":
            name = origin.sender_user_name or "Usuario"
            seed = hash(name)
        elif kind in ("chat", "channel"):
            c = getattr(origin, "sender_chat", None) or getattr(origin, "chat", None)
            if c:
                name, seed, avatar_chat_id = c.title or "Canal", c.id, c.id
        forwarded = None

    raw_text = (message.text or message.caption or "")
    entities = message.entities or message.caption_entities or []

    text = _sanitize_text(raw_text) or _sanitize_text(describe_media(message))
    spans = _custom_emoji_spans(raw_text, entities) if raw_text else []

    emoji_images: dict[str, Optional[Image.Image]] = {}
    if spans:
        try:
            emoji_images = await fetch_custom_emoji_images(bot, entities)
        except Exception as exc:  # noqa: BLE001
            logger.debug("No pude traer los emojis premium: %s", exc)

    row = _Row(
        name=_sanitize_text(name) or "Usuario",
        text=text,
        seed=seed,
        emoji_spans=spans,
        emoji_images=emoji_images,
        forwarded_from=forwarded,
        attachment=None if raw_text.strip() and not _has_media(message) else _build_attachment(message),
        role_label=role_label,
    )

    if user_id:
        if chat_id is not None:
            row.title = await _member_title(bot, chat_id, user_id)
        if with_avatar:
            try:
                row.avatar = await fetch_avatar(bot, user_id, 96)
            except Exception as exc:  # noqa: BLE001
                logger.debug("No pude traer el avatar: %s", exc)
    elif avatar_chat_id and with_avatar:
        row.avatar = await _chat_avatar(bot, avatar_chat_id)

    if with_media and _has_media(message):
        try:
            row.media = await fetch_message_media(bot, message)
        except Exception as exc:  # noqa: BLE001
            logger.debug("No pude traer la miniatura: %s", exc)

    return row


async def _render_rows(bot, rows: list[_Row], bg, as_image: bool) -> io.BytesIO:
    """Descarga emojis unicode necesarios y dibuja las tarjetas (hilo aparte)."""
    texts = [t for r in rows for t in (r.name, r.text, r.title or "", r.role_label or "")]
    clusters = _collect_emoji_clusters(*texts)
    try:
        unicode_images = await fetch_unicode_emoji_images(clusters) if clusters else {}
    except Exception as exc:  # noqa: BLE001
        logger.debug("No pude traer las imágenes de emoji unicode: %s", exc)
        unicode_images = {}

    def _sync() -> io.BytesIO:
        card = _render_quote_card(rows, bg, rounded=not as_image, unicode_images=unicode_images)
        return _to_bytes(card, as_webp=not as_image)

    return await asyncio.to_thread(_sync)


# --------------------------------------------------------------------- #
# Render principal — tarjetas redondeadas con sombra sobre un fondo con
# degradado morado/azul. Cada mensaje es una tarjeta con avatar (o
# iniciales), nombre con su tipografía Unicode, título del grupo
# (owner / admin / personalizado), texto con emojis normales y premium,
# y miniaturas/adjuntos. El último mensaje es la tarjeta clara
# (principal/respuesta); los anteriores son tarjetas oscuras de cristal.
# --------------------------------------------------------------------- #
_CANVAS_SIDE = 512
_MARGIN = 18
_GAP = 12
_CARD_RADIUS = 26
_CARD_PAD = 18
_CARD_W = _CANVAS_SIDE - _MARGIN * 2
_AVATAR_SIZE = 56
_NAME_SIZE = 24
_TITLE_SIZE = 15
_TEXT_SIZE = 26
_LINE_SPACING = 1.3
_FORWARD_LABEL_SIZE = 17
_MEDIA_MAX_H = 200
_ATTACHMENT_H = 70
_GRAD_TOP = (112, 58, 214)
_GRAD_BOTTOM = (38, 96, 232)

_ROLE_COLORS = {"owner": (232, 168, 40), "admin": (46, 160, 110)}


def _panel_color(bg: tuple[int, int, int]) -> tuple[int, int, int]:
    if _text_is_light(bg):
        return tuple(max(0, c - 16) for c in bg)  # type: ignore[return-value]
    return tuple(min(255, c + 16) for c in bg)  # type: ignore[return-value]


def _row_accent(seed: int, bg: tuple[int, int, int]) -> tuple[int, int, int]:
    color = _accent_color_for(seed)
    if _text_is_light(bg):
        color = tuple(max(0, c - 60) for c in color)  # type: ignore[assignment]
    return color


def _initials(name: str) -> str:
    parts = [p for p in name.split() if any(ch.isalnum() for ch in p)]
    letters = []
    for p in parts[:2]:
        for ch in p:
            if ch.isalnum():
                letters.append(ch.upper())
                break
    return "".join(letters) or "?"


def _gradient(size: tuple[int, int], c1, c2) -> Image.Image:
    w, h = size
    mask = Image.linear_gradient("L").resize((w, h))
    return Image.composite(Image.new("RGBA", size, (*c2, 255)), Image.new("RGBA", size, (*c1, 255)), mask)


def _background(w: int, h: int, bg: Optional[tuple[int, int, int]]) -> Image.Image:
    c1, c2 = (_GRAD_TOP, _GRAD_BOTTOM) if bg is None else (bg, tuple(min(255, c + 70) for c in bg))
    base = _gradient((w, h), c1, c2)
    glow = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    gd.ellipse((-w // 3, -h // 3, w // 2, h // 2), fill=(190, 140, 255, 90))
    gd.ellipse((w // 2, h // 2, w + w // 3, h + h // 3), fill=(80, 200, 255, 80))
    glow = glow.filter(ImageFilter.GaussianBlur(60))
    return Image.alpha_composite(base, glow)


def _row_metrics(row: _Row, draw, fonts: dict, max_lines: int, media_max_h: int) -> dict:
    inner_w = _CARD_W - _CARD_PAD * 2
    m: dict = {"lines": []}
    h = _CARD_PAD
    h += _AVATAR_SIZE + 10
    if row.forwarded_from:
        h += _FORWARD_LABEL_SIZE + 8
    if row.text.strip():
        m["lines"] = _wrap_preserving_emoji_spans(
            draw, row.text.replace("\n", " "), fonts["text"], inner_w, max_lines
        )
        h += len(m["lines"]) * int(_TEXT_SIZE * _LINE_SPACING)
    m["media"] = None
    if row.media is not None:
        fitted = fit_within(row.media.image, inner_w, media_max_h)
        m["media"] = rounded_crop(fitted, fitted.size[0], fitted.size[1], 16)
        h += m["media"].size[1] + 10
    elif row.attachment is not None:
        h += _ATTACHMENT_H
    h += _CARD_PAD - 4
    m["h"] = h
    return m


def _draw_avatar(img: Image.Image, row: _Row, x: int, y: int, fonts: dict) -> None:
    ring = Image.new("RGBA", (_AVATAR_SIZE + 6, _AVATAR_SIZE + 6), (0, 0, 0, 0))
    ImageDraw.Draw(ring).ellipse((0, 0, _AVATAR_SIZE + 5, _AVATAR_SIZE + 5), fill=(*_accent_color_for(row.seed), 255))
    img.alpha_composite(ring, (x - 3, y - 3))
    if row.avatar is not None:
        av = row.avatar.convert("RGBA").resize((_AVATAR_SIZE, _AVATAR_SIZE), Image.LANCZOS)
        img.alpha_composite(av, (x, y))
        return
    c = _accent_color_for(row.seed)
    disk = _gradient((_AVATAR_SIZE, _AVATAR_SIZE), c, tuple(max(0, v - 70) for v in c))
    mask = Image.new("L", (_AVATAR_SIZE, _AVATAR_SIZE), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, _AVATAR_SIZE - 1, _AVATAR_SIZE - 1), fill=255)
    img.paste(disk, (x, y), mask)
    d = ImageDraw.Draw(img)
    txt = _initials(row.name)
    f = fonts["initials"]
    tw = d.textlength(txt, font=f)
    d.text((x + (_AVATAR_SIZE - tw) / 2, y + (_AVATAR_SIZE - f.size) / 2 - 2), txt, font=f, fill=(255, 255, 255))


def _render_quote_card(
    rows: list[_Row],
    bg: Optional[tuple[int, int, int]],
    rounded: bool,
    reply_preview: Optional[_ReplyPreview] = None,
    unicode_images: Optional[dict[str, Optional[Image.Image]]] = None,
) -> Image.Image:
    if not rows:
        rows = [_Row(name="Usuario", text="", seed=0)]
    unicode_images = unicode_images or {}
    n = len(rows)
    max_lines = 8 if n == 1 else max(2, 10 // n)
    media_max_h = _MEDIA_MAX_H if n == 1 else 120

    fonts = {
        "name": _load_font(_BOLD_FONT_PATHS, _NAME_SIZE),
        "text": _load_font(_REGULAR_FONT_PATHS, _TEXT_SIZE),
        "title": _load_font(_BOLD_FONT_PATHS, _TITLE_SIZE),
        "small": _load_font(_REGULAR_FONT_PATHS, 20),
        "small_bold": _load_font(_BOLD_FONT_PATHS, 20),
        "italic": _load_font(_ITALIC_FONT_PATHS or _REGULAR_FONT_PATHS, _FORWARD_LABEL_SIZE),
        "icon": _load_font(_REGULAR_FONT_PATHS, 30),
        "initials": _load_font(_BOLD_FONT_PATHS, 24),
    }
    emoji_font = _load_color_emoji_font()
    probe_draw = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
    metrics = [_row_metrics(r, probe_draw, fonts, max_lines, media_max_h) for r in rows]

    total_h = _MARGIN * 2 + sum(m["h"] for m in metrics) + _GAP * (n - 1)
    total_h = max(150, int(total_h))
    img = _background(_CANVAS_SIDE, total_h, bg)

    line_h = int(_TEXT_SIZE * _LINE_SPACING)
    y = _MARGIN
    for i, (row, m) in enumerate(zip(rows, metrics)):
        is_main = i == n - 1
        x0, y0, x1, y1 = _MARGIN, y, _MARGIN + _CARD_W, y + m["h"]

        # sombra suave
        shadow = Image.new("RGBA", img.size, (0, 0, 0, 0))
        ImageDraw.Draw(shadow).rounded_rectangle((x0, y0 + 6, x1, y1 + 6), radius=_CARD_RADIUS, fill=(10, 8, 40, 120))
        img.alpha_composite(shadow.filter(ImageFilter.GaussianBlur(10)))

        # tarjeta: clara para la principal/respuesta, cristal oscuro para el resto
        layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
        ld = ImageDraw.Draw(layer)
        if is_main:
            ld.rounded_rectangle((x0, y0, x1, y1), radius=_CARD_RADIUS, fill=(255, 255, 255, 240))
            text_color, muted, name_bg = (28, 28, 42), (112, 112, 140), (255, 255, 255)
        else:
            ld.rounded_rectangle(
                (x0, y0, x1, y1), radius=_CARD_RADIUS, fill=(24, 18, 60, 175),
                outline=(255, 255, 255, 70), width=2,
            )
            text_color, muted, name_bg = (246, 246, 255), (190, 190, 222), (24, 18, 60)
        img.alpha_composite(layer)
        draw = ImageDraw.Draw(img)
        accent = _row_accent(row.seed, name_bg)

        tx = x0 + _CARD_PAD
        ty = y0 + _CARD_PAD

        # cabecera: avatar + nombre + título + etiqueta de rol
        _draw_avatar(img, row, tx, ty, fonts)
        draw = ImageDraw.Draw(img)
        hx = tx + _AVATAR_SIZE + 14
        chip_w = 0
        if row.role_label:
            lab = row.role_label.upper()
            lw = int(draw.textlength(lab, font=fonts["title"])) + 20
            chip_w = lw + 8
            cx1 = x1 - _CARD_PAD
            draw.rounded_rectangle((cx1 - lw, ty, cx1, ty + 24), radius=12, fill=(*accent, 255))
            draw.text((cx1 - lw + 10, ty + 3), lab, font=fonts["title"], fill=(255, 255, 255))
        name_avail = x1 - _CARD_PAD - hx - chip_w
        name_txt = _wrap_and_truncate(draw, row.name, fonts["name"], name_avail, 1)[0]
        name_y = ty + (2 if row.title else 14)
        _draw_rich_text(draw, (hx, name_y), name_txt, 0, fonts["name"], emoji_font, accent, [], {}, unicode_images, img)
        if row.title:
            ttxt = _wrap_and_truncate(draw, row.title, fonts["title"], 200, 1)[0]
            tw = int(draw.textlength(ttxt, font=fonts["title"])) + 18
            pill = _ROLE_COLORS.get(row.title.lower(), accent)
            py = ty + 32
            draw.rounded_rectangle((hx, py, hx + tw, py + 22), radius=11, fill=(*pill, 255))
            _draw_rich_text(draw, (hx + 9, py + 2), ttxt, 0, fonts["title"], emoji_font, (255, 255, 255), [], {}, unicode_images, img)
        ty += _AVATAR_SIZE + 10

        if row.forwarded_from:
            draw.text((tx, ty), f"↪ Reenviado de {row.forwarded_from}", font=fonts["italic"], fill=muted)
            ty += _FORWARD_LABEL_SIZE + 8

        for line, idx in m["lines"]:
            _draw_rich_text(
                draw, (tx, ty), line, idx, fonts["text"], emoji_font,
                text_color, row.emoji_spans, row.emoji_images, unicode_images, img,
            )
            ty += line_h

        if m["media"] is not None:
            img.alpha_composite(m["media"], (tx, ty))
        elif row.attachment is not None:
            att = row.attachment
            card_w = _CARD_W - _CARD_PAD * 2
            panel = (230, 228, 246) if is_main else (60, 50, 110)
            draw.rounded_rectangle((tx, ty, tx + card_w, ty + _ATTACHMENT_H - 8), radius=14, fill=(*panel, 255))
            draw.text((tx + 14, ty + 14), att.icon, font=fonts["icon"], fill=text_color)
            tl = _wrap_and_truncate(draw, att.title, fonts["small_bold"], card_w - 70, 1)
            draw.text((tx + 60, ty + 10), tl[0], font=fonts["small_bold"], fill=text_color)
            if att.subtitle:
                sl = _wrap_and_truncate(draw, att.subtitle, fonts["small"], card_w - 70, 1)
                draw.text((tx + 60, ty + 36), sl[0], font=fonts["small"], fill=muted)

        y = y1 + _GAP

    if img.size[1] > _CANVAS_SIDE:  # Telegram: ningún lado de un sticker puede pasar de 512
        scale = _CANVAS_SIDE / img.size[1]
        img = img.resize((max(1, round(img.size[0] * scale)), _CANVAS_SIDE), Image.LANCZOS)

    if rounded:
        mask = Image.new("L", img.size, 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, img.size[0] - 1, img.size[1] - 1), radius=34, fill=255)
        out = Image.new("RGBA", img.size, (0, 0, 0, 0))
        out.paste(img, (0, 0), mask)
        img = out
    return img


def _to_bytes(img: Image.Image, as_webp: bool) -> io.BytesIO:
    buf = io.BytesIO()
    if as_webp:
        img.save(buf, format="WEBP", lossless=True)
    else:
        flattened = Image.new("RGB", img.size, (255, 255, 255))
        flattened.paste(img, (0, 0), img)
        flattened.save(buf, format="PNG")
    buf.seek(0)
    return buf


# --------------------------------------------------------------------- #
# Comando /q
# --------------------------------------------------------------------- #
async def q_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    chat = update.effective_chat
    bot = context.bot

    target = message.reply_to_message
    if not target:
        await message.reply_text(error("Responde a un mensaje con /q para citarlo."))
        return

    bg, as_image, reply_mode, count = _parse_command_args(context.args or [])

    try:
        await context.bot.send_chat_action(chat.id, "upload_photo" if as_image else "choose_sticker")
    except Exception:  # noqa: BLE001
        pass

    is_r = reply_mode and target.reply_to_message is not None
    main_row = await _row_from_message(
        bot, target, with_avatar=True, with_media=True, chat_id=chat.id,
        role_label="Respuesta" if is_r else None,
    )
    if not main_row.text and main_row.attachment is None and main_row.media is None:
        await message.reply_text(
            error("Ese mensaje no tiene nada que pueda citar (texto, imagen, etc.).")
        )
        return

    rows: list[_Row] = []
    if count > 0:
        for stub in get_previous(chat.id, target.message_id, count):
            text = (stub.text or "").strip()
            if text:
                r = _Row(name=_sanitize_text(stub.name) or "Usuario", text=_sanitize_text(text), seed=stub.user_id)
                if stub.user_id:
                    r.title = await _member_title(bot, chat.id, stub.user_id)
                    try:
                        r.avatar = await fetch_avatar(bot, stub.user_id, 96)
                    except Exception:  # noqa: BLE001
                        pass
                rows.append(r)

    # /q r: UN solo sticker con el mensaje original (arriba, tarjeta oscura)
    # y la respuesta (abajo, tarjeta clara), cada uno con su avatar/nombre/título.
    if is_r:
        parent_row = await _row_from_message(
            bot, target.reply_to_message, with_avatar=True, with_media=True,
            chat_id=chat.id, role_label="Original",
        )
        if parent_row.text or parent_row.attachment is not None or parent_row.media is not None:
            rows.append(parent_row)
        else:
            main_row.role_label = None

    rows.append(main_row)

    try:
        buf = await _render_rows(bot, rows, bg, as_image)
    except Exception as exc:  # noqa: BLE001
        logger.exception("Error generando la tarjeta de cita: %s", exc)
        await message.reply_text(error("No pude generar la cita, intenta de nuevo."))
        return

    try:
        if as_image:
            await message.reply_photo(buf, reply_to_message_id=target.message_id)
        else:
            await message.reply_sticker(buf, reply_to_message_id=target.message_id)
    except TelegramError as exc:
        logger.warning("Error enviando la cita: %s", exc)
        await message.reply_text(error(f"No pude enviar la cita: {exc}"))


# --------------------------------------------------------------------- #
# Enlaces t.me/... a mensajes -> sticker en el mismo grupo.
# La Bot API no permite leer un mensaje por ID, así que se reenvía
# temporalmente al mismo chat (solo funciona si el bot es miembro del chat
# de origen y el contenido no está protegido), se lee y se borra de inmediato.
# --------------------------------------------------------------------- #
_TG_LINK_RE = re.compile(
    r"(?:https?://)?(?:t|telegram)\.me/(?:c/(\d+)|([A-Za-z]\w{3,}))((?:/\d+){1,2})(?:\?\S*)?",
    re.IGNORECASE,
)
_RESERVED = {"joinchat", "addstickers", "addemoji", "addtheme", "share", "proxy", "socks", "boost"}


async def telegram_link_sticker(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    chat = update.effective_chat
    if not message or not chat or (message.from_user and message.from_user.is_bot):
        return
    text = message.text or message.caption or ""
    seen: set[tuple] = set()
    for m in _TG_LINK_RE.finditer(text):
        cid, uname, tail = m.group(1), m.group(2), m.group(3)
        if uname and uname.lower() in _RESERVED:
            continue
        src = int(f"-100{cid}") if cid else f"@{uname}"
        mid = int(tail.strip("/").split("/")[-1])
        if (src, mid) in seen:
            continue
        seen.add((src, mid))
        if len(seen) > 3:
            break

        fwd = None
        try:
            fwd = await context.bot.forward_message(
                chat_id=chat.id, from_chat_id=src, message_id=mid, disable_notification=True,
                message_thread_id=message.message_thread_id if message.is_topic_message else None,
            )
        except TelegramError as exc:
            logger.debug("Sin acceso al mensaje %s/%s: %s", src, mid, exc)
            continue
        try:
            src_chat_id = getattr(getattr(fwd, "forward_origin", None), "chat", None)
            src_chat_id = src_chat_id.id if src_chat_id else (src if isinstance(src, int) else None)
            row = await _row_from_message(
                context.bot, fwd, with_avatar=True, with_media=True,
                chat_id=src_chat_id, unwrap_forward=True,
            )
        finally:
            try:
                await fwd.delete()
            except TelegramError:
                pass
        if not row.text and row.attachment is None and row.media is None:
            continue
        try:
            buf = await _render_rows(context.bot, [row], None, False)
            await message.reply_sticker(buf)
        except Exception as exc:  # noqa: BLE001
            logger.warning("No pude generar/enviar el sticker del enlace: %s", exc)
