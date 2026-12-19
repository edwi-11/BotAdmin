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
import json
import logging
import os
import random
import re
import time
import unicodedata
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Optional

from fontTools.ttLib import TTFont
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont
from telegram import (ChatMemberAdministrator, ChatMemberOwner, InlineKeyboardButton,
                      InlineKeyboardMarkup, Message, MessageEntity, Update)
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from config import settings
from utils.formatting import error
from utils.message_log import describe_media, get_previous, get_stub
from utils.permissions import check_executor_is_admin, is_owner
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


# ---------------------------------------------------------------------
# Stickers sociales: votos, catálogo Mini App y publicaciones automáticas
# ---------------------------------------------------------------------
def _sticker_keyboard(sticker_id: int, likes: int, dislikes: int, group_id: int,
                      bot_username: Optional[str] = None):
    rows = [[
        InlineKeyboardButton(f"👍 {likes}", callback_data=f"qsv:{sticker_id}:1"),
        InlineKeyboardButton(f"👎 {dislikes}", callback_data=f"qsv:{sticker_id}:-1"),
    ]]

    # En grupos se usa un enlace profundo de Telegram (startapp), nunca la
    # URL HTTPS del sitio web: esta última abre el navegador fuera de Telegram.
    # Requiere que la Mini App esté configurada como Main Mini App en BotFather.
    username = (bot_username or "").strip().lstrip("@")
    if settings.miniapp_direct_link:
        base = settings.miniapp_direct_link.strip().rstrip("/")
        sep = "&" if "?" in base else "?"
        url = f"{base}{sep}startapp=stickers_{group_id}_{sticker_id}"
        rows.append([InlineKeyboardButton("✨ Mini App", url=url)])
    elif username:
        url = f"https://t.me/{username}?startapp=stickers_{group_id}_{sticker_id}"
        rows.append([InlineKeyboardButton("✨ Mini App", url=url)])
    return InlineKeyboardMarkup(rows)


async def _save_sticker_record(context, group_id: int, sent_message, author_id, author_name: str,
                               source_message_id: int, quoted_by: Optional[tuple] = None,
                               participants: Optional[list] = None) -> Optional[int]:
    sticker = getattr(sent_message, "sticker", None)
    if sticker is None:
        return None
    db = context.application.bot_data.get("db")
    if db is None:
        return None
    qb_id, qb_name = (quoted_by or (None, None))
    try:
        cur = await db.conn.execute(
            "INSERT INTO quote_stickers(group_id,message_id,file_id,author_id,author_name,source_message_id,created_at,"
            "quoted_by_id,quoted_by_name,participants) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (group_id, sent_message.message_id, sticker.file_id, author_id, author_name,
             source_message_id, int(time.time()), qb_id, qb_name,
             json.dumps(participants, ensure_ascii=False) if participants else None),
        )
    except Exception:  # noqa: BLE001  (base de datos sin las columnas nuevas: guarda igual)
        logger.warning("quote_stickers sin columnas nuevas; guardando en formato básico")
        cur = await db.conn.execute(
            "INSERT INTO quote_stickers(group_id,message_id,file_id,author_id,author_name,source_message_id,created_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (group_id, sent_message.message_id, sticker.file_id, author_id, author_name,
             source_message_id, int(time.time())),
        )
    await db.conn.commit()
    sid = cur.lastrowid
    try:
        await sent_message.edit_reply_markup(
            reply_markup=_sticker_keyboard(sid, 0, 0, group_id, context.bot.username))
    except TelegramError as exc:
        logger.warning("No pude poner los botones al sticker: %s", exc)
    return sid


async def _refresh_vote_buttons(query, context, sticker_id: int, group_id: int) -> None:
    """Redibuja 👍/👎 con los conteos reales de la base (ignora 'message is not modified')."""
    db = context.application.bot_data["db"]
    cur = await db.conn.execute("SELECT likes,dislikes FROM quote_stickers WHERE id=?", (sticker_id,))
    counts = await cur.fetchone()
    if counts is None:
        return
    try:
        await query.edit_message_reply_markup(reply_markup=_sticker_keyboard(
            sticker_id, counts["likes"], counts["dislikes"], group_id, context.bot.username))
    except TelegramError as exc:
        if "not modified" not in str(exc).lower():
            logger.warning("No pude actualizar los botones del sticker %s: %s", sticker_id, exc)


async def sticker_vote_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    try:
        _, raw_id, raw_vote = query.data.split(":")
        sticker_id, vote = int(raw_id), int(raw_vote)
        if vote not in (-1, 1):
            raise ValueError
    except (ValueError, AttributeError):
        await query.answer("Voto inválido.", show_alert=True)
        return
    db = context.application.bot_data.get("db")
    if db is None:
        await query.answer("No disponible.", show_alert=True)
        return

    answered = False
    try:
        cur = await db.conn.execute("SELECT * FROM quote_stickers WHERE id=?", (sticker_id,))
        sticker = await cur.fetchone()
        if sticker is None:
            await query.answer("Esta publicación ya no existe.", show_alert=True)
            answered = True
            return
        cur = await db.conn.execute(
            "SELECT vote FROM quote_sticker_votes WHERE sticker_id=? AND user_id=?",
            (sticker_id, query.from_user.id),
        )
        previous = await cur.fetchone()
        if previous and previous["vote"] == vote:
            # Ya votó igual: se responde YA y se refrescan los botones por si quedaron viejos.
            await query.answer("Ya habías votado así.")
            answered = True
            await _refresh_vote_buttons(query, context, sticker_id, sticker["group_id"])
            return
        if previous:
            await db.conn.execute(
                "UPDATE quote_sticker_votes SET vote=?,created_at=? WHERE sticker_id=? AND user_id=?",
                (vote, int(time.time()), sticker_id, query.from_user.id),
            )
            await db.conn.execute(
                "UPDATE quote_stickers SET likes=likes-?, dislikes=dislikes-? WHERE id=?",
                (1 if previous["vote"] == 1 else 0, 1 if previous["vote"] == -1 else 0, sticker_id),
            )
        else:
            await db.conn.execute(
                "INSERT INTO quote_sticker_votes(sticker_id,user_id,vote,created_at) VALUES(?,?,?,?)",
                (sticker_id, query.from_user.id, vote, int(time.time())),
            )
        await db.conn.execute(
            "UPDATE quote_stickers SET likes=likes+?, dislikes=dislikes+? WHERE id=?",
            (1 if vote == 1 else 0, 1 if vote == -1 else 0, sticker_id),
        )
        await db.conn.commit()
        # Se responde primero (quita el "cargando") y luego se actualizan los botones.
        await query.answer("¡Voto registrado!")
        answered = True
        await _refresh_vote_buttons(query, context, sticker_id, sticker["group_id"])
    except Exception:  # noqa: BLE001
        logger.exception("Error registrando el voto del sticker %s", sticker_id)
    finally:
        if not answered:
            try:
                await query.answer("No pude registrar tu voto, intenta de nuevo.", show_alert=True)
            except TelegramError:
                pass


async def _limpiar_where(context, chat_id: int, mode: str) -> tuple[str, tuple]:
    if mode == "auto":  # solo los que publicó/generó el propio bot
        return "group_id=? AND quoted_by_id=?", (chat_id, context.bot.id)
    return "group_id=?", (chat_id,)


async def limpiar_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/limpiar (solo owner, dentro del grupo): borra los stickers guardados del grupo.
    /limpiar auto -> solo los generados por el bot; /limpiar -> todos (pide confirmación)."""
    message, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not message or not chat or not user or not is_owner(user.id):
        return
    if chat.type not in ("group", "supergroup"):
        await message.reply_text("Este comando se usa dentro del grupo.")
        return
    db = context.application.bot_data.get("db")
    if db is None:
        return
    mode = "auto" if context.args and context.args[0].lower() in ("auto", "bot") else "all"
    where, args = await _limpiar_where(context, chat.id, mode)
    cur = await db.conn.execute(f"SELECT COUNT(*) FROM quote_stickers WHERE {where}", args)
    total = (await cur.fetchone())[0]
    if not total:
        await message.reply_text("No hay stickers guardados para borrar.")
        return
    what = "generados por el bot" if mode == "auto" else "guardados"
    await message.reply_text(
        f"🧹 ¿Borrar {total} stickers {what} de este grupo? Se pierden también sus votos y no se puede deshacer.",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Sí, borrar", callback_data=f"qlimp:y:{mode}"),
            InlineKeyboardButton("✖️ Cancelar", callback_data="qlimp:n"),
        ]]),
    )


async def limpiar_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.message or not is_owner(query.from_user.id):
        if query:
            await query.answer("Solo el owner puede hacer esto.", show_alert=True)
        return
    parts = (query.data or "").split(":")
    if parts[1:2] != ["y"]:
        await query.edit_message_text("Cancelado. No se borró nada.")
        await query.answer()
        return
    db = context.application.bot_data.get("db")
    if db is None:
        await query.answer("No disponible.", show_alert=True)
        return
    mode = parts[2] if len(parts) > 2 and parts[2] in ("all", "auto") else "all"
    where, args = await _limpiar_where(context, query.message.chat.id, mode)
    cur = await db.conn.execute(f"SELECT COUNT(*) FROM quote_stickers WHERE {where}", args)
    total = (await cur.fetchone())[0]
    await db.conn.execute(
        f"DELETE FROM quote_sticker_votes WHERE sticker_id IN (SELECT id FROM quote_stickers WHERE {where})", args)
    await db.conn.execute(f"DELETE FROM quote_stickers WHERE {where}", args)
    await db.conn.commit()
    await query.edit_message_text(f"🧹 Listo: se borraron {total} stickers guardados.")
    await query.answer("Borrado")


# Cada cuánto el bot publica un sticker ya guardado en cada grupo (por defecto 30 min).
# Se puede cambiar con AUTO_STICKER_MINUTES en el .env.
try:
    AUTO_STICKER_INTERVAL = max(60, int(os.getenv("AUTO_STICKER_MINUTES", "30") or 30) * 60)
except ValueError:
    AUTO_STICKER_INTERVAL = 30 * 60


async def maybe_auto_sticker(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Cada AUTO_STICKER_INTERVAL segundos envía un sticker YA HECHO y guardado del grupo,
    respondiendo al último mensaje enviado en el grupo.

    NUNCA genera una cita nueva ni guarda registros nuevos: solo reenvía uno de los
    stickers existentes (los más votados tienen más probabilidad y no se repiten los
    últimos 10). Si el grupo aún no tiene stickers guardados, no hace nada.
    """
    message = update.effective_message
    chat = update.effective_chat
    if not message or not chat or chat.type not in ("group", "supergroup"):
        return
    if not message.from_user or message.from_user.is_bot or message.text and message.text.startswith("/"):
        return
    now = time.time()
    states = context.application.bot_data.setdefault("quote_auto_state", {})
    state = states.get(chat.id)
    if state is None:  # primer mensaje visto: arranca el reloj, no envía nada todavía
        states[chat.id] = {"next_at": now + AUTO_STICKER_INTERVAL, "recent": []}
        return
    if now < state["next_at"]:
        return
    state["next_at"] = now + AUTO_STICKER_INTERVAL  # antes de cualquier await: evita envíos dobles
    db = context.application.bot_data.get("db")
    if db is None:
        return
    try:
        cur = await db.conn.execute(
            "SELECT id,file_id,likes,dislikes FROM quote_stickers WHERE group_id=? "
            "ORDER BY RANDOM() LIMIT 60", (chat.id,))
        rows = await cur.fetchall()
        if not rows:
            return
        pool = [r for r in rows if r["id"] not in state["recent"]] or rows
        weights = [max(1, int(r["likes"] or 0) - int(r["dislikes"] or 0) + 1) for r in pool]
        chosen = random.choices(pool, weights=weights, k=1)[0]
        await context.bot.send_sticker(
            chat.id, chosen["file_id"], reply_to_message_id=message.message_id,
            allow_sending_without_reply=True,
            reply_markup=_sticker_keyboard(chosen["id"], chosen["likes"], chosen["dislikes"],
                                           chat.id, context.bot.username),
        )
        state["recent"] = (state["recent"] + [chosen["id"]])[-10:]
    except Exception as exc:  # noqa: BLE001
        logger.debug("Sticker automático omitido: %s", exc)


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


_MATH_FONT = _ASSETS_FONTS_DIR / "NotoSansMath-Regular.ttf"
_MATH_FONT_PATHS = [str(_MATH_FONT)]


@lru_cache(maxsize=None)
def _primary_cmap() -> frozenset[int]:
    for path in _REGULAR_FONT_PATHS:
        if Path(path).is_file():
            return _font_cmap(path)
    return frozenset()


@lru_cache(maxsize=None)
def _math_cmap() -> frozenset[int]:
    return _font_cmap(str(_MATH_FONT)) if _MATH_FONT.is_file() else frozenset()


@lru_cache(maxsize=None)
def _regular_font_cmap() -> frozenset[int]:
    """Caracteres que se pueden dibujar: fuente normal + fuente de respaldo
    (Noto Sans Math: cursivas, scripts, góticas, doble trazo, etc.)."""
    p = _primary_cmap()
    return (p | _math_cmap()) if p else p


def _font_segments(text: str, font) -> list[tuple[str, ImageFont.FreeTypeFont]]:
    if not text:
        return []
    prim, mcm = _primary_cmap(), _math_cmap()
    if not prim or not mcm:
        return [(text, font)]
    mf = _load_font(_MATH_FONT_PATHS, font.size)
    segs: list[tuple[str, ImageFont.FreeTypeFont]] = []
    cur, cur_f = "", None
    for ch in text:
        f = mf if (ord(ch) not in prim and ord(ch) in mcm) else font
        if cur and f is cur_f:
            cur += ch
        else:
            if cur:
                segs.append((cur, cur_f))
            cur, cur_f = ch, f
    if cur:
        segs.append((cur, cur_f))
    return segs


def _tlen(draw, text: str, font=None) -> float:
    return sum(f.getlength(seg) for seg, f in _font_segments(text, font))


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
        if _tlen(draw, candidate, font=font) <= max_width:
            current = candidate
        else:
            if current:
                lines.append(current)
            current = word
            while _tlen(draw, current, font=font) > max_width and len(current) > 1:
                current = current[:-1]
        if len(lines) >= max_lines:
            break
    if current and len(lines) < max_lines:
        lines.append(current)

    lines = lines[:max_lines] or [""]
    if len(" ".join(lines)) < len(text.strip()) and lines:
        last = lines[-1]
        while _tlen(draw, last + "…", font=font) > max_width and len(last) > 1:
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
            for seg, f in _font_segments(run_text, font):
                draw.text((x, y), seg, font=f, fill=fill)
                x += f.getlength(seg)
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
                x += _tlen(draw, cluster, font=font)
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
    media: Optional[Image.Image] = None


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
    status_emoji: Optional[Image.Image] = None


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


def _media_label(message: Message) -> str:
    """Igual que describe_media, pero sin el emoji de cámara en las fotos
    (en el sticker solo debe leerse "Foto", junto a la miniatura)."""
    if message.photo and not (message.text or message.caption):
        return "Foto"
    return describe_media(message)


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


def _realign_spans(raw: str, clean: str, spans: list[tuple[int, int, str]]) -> list[tuple[int, int, str]]:
    """Los offsets de los emojis premium se calcularon sobre el texto crudo;
    tras sanear (strip, caracteres descartados) se reubican en el texto limpio."""
    out, cur = [], 0
    for st, en, eid in spans:
        frag = raw[st:en]
        i = clean.find(frag, cur) if frag else -1
        if i >= 0:
            out.append((i, i + len(frag), eid))
            cur = i + len(frag)
    return out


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


_STATUS_CACHE: dict[int, tuple[float, Optional[Image.Image]]] = {}


async def _status_emoji(bot, user_id: int) -> Optional[Image.Image]:
    """Emoji de estado premium junto al nombre (solo si la Bot API lo expone:
    getChat funciona con usuarios que ya hablaron con el bot)."""
    hit = _STATUS_CACHE.get(user_id)
    if hit and time.monotonic() - hit[0] < 600:
        return hit[1]
    img = None
    try:
        info = await bot.get_chat(user_id)
        eid = getattr(info, "emoji_status_custom_emoji_id", None)
        if eid:
            ent = MessageEntity(type=MessageEntity.CUSTOM_EMOJI, offset=0, length=2, custom_emoji_id=eid)
            img = (await fetch_custom_emoji_images(bot, [ent])).get(eid)
    except Exception:  # noqa: BLE001
        img = None
    _STATUS_CACHE[user_id] = (time.monotonic(), img)
    return img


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
    with_status: bool = False,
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

    text = _sanitize_text(raw_text) or _sanitize_text(_media_label(message))
    spans = _custom_emoji_spans(raw_text, entities) if raw_text else []
    if spans:
        spans = _realign_spans(raw_text, text, spans)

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
        if with_status:
            row.status_emoji = await _status_emoji(bot, user_id)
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


async def _preview_for(bot, parent: Optional[Message]) -> Optional[_ReplyPreview]:
    """Cita compacta: miniatura del contenido original (nunca avatar), nombre y texto."""
    if parent is None or getattr(parent, "forum_topic_created", None):
        return None
    prow = await _row_from_message(bot, parent, with_avatar=False, with_media=True)
    text = " ".join(prow.text.split())
    if not text and prow.attachment:
        text = prow.attachment.title
    media = prow.media.image.copy() if prow.media is not None else None
    if not text and media is None:
        return None
    return _ReplyPreview(name=prow.name, text=text, seed=prow.seed, media=media)


async def _render_rows(bot, rows: list[_Row], bg, as_image: bool, photo_only: bool = False) -> io.BytesIO:
    """Descarga emojis unicode necesarios y dibuja las tarjetas (hilo aparte)."""
    texts = [t for r in rows for t in (r.name, r.text, r.title or "", r.reply_preview.name if r.reply_preview else "", r.reply_preview.text if r.reply_preview else "")]
    clusters = _collect_emoji_clusters(*texts)
    try:
        unicode_images = await fetch_unicode_emoji_images(clusters) if clusters else {}
    except Exception as exc:  # noqa: BLE001
        logger.debug("No pude traer las imágenes de emoji unicode: %s", exc)
        unicode_images = {}

    def _sync() -> io.BytesIO:
        if photo_only:
            card = _render_photo_card(rows[-1], bg, rounded=not as_image, unicode_images=unicode_images)
        else:
            card = _render_quote_card(rows, bg, rounded=not as_image, unicode_images=unicode_images)
        return _to_bytes(card, as_webp=not as_image)

    return await asyncio.to_thread(_sync)


# --------------------------------------------------------------------- #
# Render principal — estilo burbuja de Telegram/Quotly: avatar a la
# izquierda, burbuja con cola y degradado morado/azul con sombra, nombre
# con su tipografía Unicode + emoji de estado (premium) + título del grupo
# (owner/admin/personalizado) a la derecha, y, en /q r, el mensaje
# original dentro de la misma burbuja como panel de respuesta (barra de
# color, mini avatar, nombre y texto) sobre el texto de la respuesta.
# El sticker se recorta al contenido y se escala a 512 px.
# --------------------------------------------------------------------- #
_CANVAS_W = 512
_OUT = 12
_AVATAR = 64
_AV_GAP = 10
_BUB_X = _OUT + _AVATAR + _AV_GAP
_BUB_MAX_W = _CANVAS_W - _OUT - _BUB_X
_PX, _PT, _PB = 22, 16, 18
_BUB_R = 28
_NAME_SIZE, _TITLE_SIZE, _TEXT_SIZE = 26, 17, 30
_LINE_SPACING = 1.25
_RP_AV = 36
_RP_NAME, _RP_TEXT = 21, 22
_RP_H = _RP_AV + 20
_FWD_SIZE = 18
_MEDIA_MAX_H = 240
_ATT_H = 70
_BUB_TOP, _BUB_BOTTOM = (62, 42, 92), (30, 32, 70)
_TITLE_COLORS = {"owner": (244, 196, 92), "admin": (128, 214, 168)}


def _row_accent(seed: int, bg: tuple[int, int, int]) -> tuple[int, int, int]:
    color = _accent_color_for(seed)
    if _text_is_light(bg):
        color = tuple(max(0, c - 60) for c in color)  # type: ignore[assignment]
    return color


def _initials(name: str) -> str:
    cmap = _regular_font_cmap()
    letters = []
    for p in name.split():
        for ch in unicodedata.normalize("NFKC", p):
            if ch.isalnum() and (not cmap or ord(ch) in cmap):
                letters.append(ch.upper())
                break
        if len(letters) == 2:
            break
    return "".join(letters) or "?"


def _gradient(size: tuple[int, int], c1, c2) -> Image.Image:
    w, h = size
    mask = Image.linear_gradient("L").resize((w, h))
    return Image.composite(Image.new("RGBA", size, (*c2, 255)), Image.new("RGBA", size, (*c1, 255)), mask)


def _background(w: int, h: int, bg: Optional[tuple[int, int, int]] = None) -> Image.Image:
    c1, c2 = (_GRAD_TOP, _GRAD_BOTTOM) if bg is None else (bg, tuple(min(255, c + 70) for c in bg))
    base = _gradient((w, h), c1, c2)
    glow = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    gd.ellipse((-w // 3, -h // 3, w // 2, h // 2), fill=(190, 140, 255, 90))
    gd.ellipse((w // 2, h // 2, w + w // 3, h + h // 3), fill=(80, 200, 255, 80))
    return Image.alpha_composite(base, glow.filter(ImageFilter.GaussianBlur(60)))


_GRAD_TOP = (112, 58, 214)
_GRAD_BOTTOM = (38, 96, 232)


def _blend_rrect(img: Image.Image, box, radius: int, fill) -> None:
    x0, y0, x1, y1 = (int(v) for v in box)
    w, h = x1 - x0, y1 - y0
    if w <= 0 or h <= 0:
        return
    tmp = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    ImageDraw.Draw(tmp).rounded_rectangle((0, 0, w - 1, h - 1), radius=min(radius, h // 2, w // 2), fill=fill)
    img.alpha_composite(tmp, (x0, y0))


def _avatar_tile(avatar: Optional[Image.Image], name: str, seed: int, size: int) -> Image.Image:
    if avatar is not None:
        return avatar.convert("RGBA").resize((size, size), Image.LANCZOS)
    c = _accent_color_for(seed)
    disk = _gradient((size, size), c, tuple(max(0, v - 80) for v in c))
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size - 1, size - 1), fill=255)
    out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    out.paste(disk, (0, 0), mask)
    d = ImageDraw.Draw(out)
    f = _load_font(_BOLD_FONT_PATHS, max(10, int(size * 0.42)))
    txt = _initials(name)
    tw = _tlen(d, txt, font=f)
    d.text(((size - tw) / 2, (size - f.size) / 2 - size * 0.05), txt, font=f, fill=(255, 255, 255))
    return out


def _measure(row: _Row, draw, fonts: dict, show_name: bool, max_lines: int) -> dict:
    inner_max = _BUB_MAX_W - _PX * 2
    m: dict = {"h": _PT + _PB, "w": 0, "lines": [], "media": None, "pill_w": 0, "title": ""}
    if show_name:
        status = (_NAME_SIZE + 6) if row.status_emoji is not None else 0
        pill = 0
        if row.title:
            m["title"] = _wrap_and_truncate(draw, row.title, fonts["title"], 150, 1)[0]
            pill = int(_tlen(draw, m["title"], font=fonts["title"])) + 20
        m["pill_w"] = pill
        m["w"] = max(m["w"], min(int(_tlen(draw, row.name, font=fonts["name"])) + status + (pill + 16 if pill else 0), inner_max))
        m["h"] += _NAME_SIZE + 10
    if row.forwarded_from:
        m["w"] = max(m["w"], min(int(_tlen(draw, f"↪ Reenviado de {row.forwarded_from}", font=fonts["italic"])), inner_max))
        m["h"] += _FWD_SIZE + 8
    rp = row.reply_preview
    if rp is not None:
        thumb = 42 if rp.media is not None else 0
        avail = inner_max - 18 - thumb - (10 if thumb else 0) - 14
        rp_lines = _wrap_and_truncate(draw, rp.text or " ", fonts["rp_text"], avail, 2)
        m["rp"] = (_wrap_and_truncate(draw, rp.name, fonts["rp_name"], avail, 1)[0], rp_lines)
        rp_width = max([_tlen(draw, m["rp"][0], font=fonts["rp_name"])] +
                       [_tlen(draw, line, font=fonts["rp_text"]) for line in rp_lines])
        pw = 18 + thumb + (10 if thumb else 0) + int(rp_width) + 14
        m["w"] = max(m["w"], min(pw, inner_max))
        m["rp_h"] = max(52 if thumb else 48, 12 + 25 + len(rp_lines) * 22)
        m["h"] += m["rp_h"] + 10
    if row.text.strip():
        m["lines"] = _wrap_preserving_emoji_spans(draw, row.text.replace("\n", " "), fonts["text"], inner_max, max_lines)
        for line, _i in m["lines"]:
            m["w"] = max(m["w"], min(int(_tlen(draw, line, font=fonts["text"])), inner_max))
        m["h"] += len(m["lines"]) * int(_TEXT_SIZE * _LINE_SPACING)
    if row.media is not None:
        fitted = fit_within(row.media.image, inner_max, _MEDIA_MAX_H)
        m["media"] = rounded_crop(fitted, fitted.size[0], fitted.size[1], 18)
        m["w"] = max(m["w"], m["media"].size[0])
        m["h"] += m["media"].size[1] + 8
    elif row.attachment is not None:
        m["w"] = inner_max
        m["h"] += _ATT_H
    m["w"] = max(60, min(m["w"], inner_max))
    m["bw"] = m["w"] + _PX * 2
    m["h"] = max(m["h"], 84)
    return m


def _render_quote_card(
    rows: list[_Row],
    bg: Optional[tuple[int, int, int]],
    rounded: bool,
    reply_preview: Optional[_ReplyPreview] = None,
    unicode_images: Optional[dict[str, Optional[Image.Image]]] = None,
) -> Image.Image:
    if not rows:
        rows = [_Row(name="Usuario", text="", seed=0)]
    if reply_preview is not None and rows[-1].reply_preview is None:
        rows[-1].reply_preview = reply_preview
    unicode_images = unicode_images or {}
    n = len(rows)
    max_lines = 8 if n == 1 else 5

    if bg is None:
        top, bot = _BUB_TOP, _BUB_BOTTOM
        text_c, muted = (246, 246, 252), (198, 190, 226)
    else:
        top, bot = bg, tuple(int(c * 0.72) for c in bg)
        text_c = (30, 30, 34) if _text_is_light(bg) else (246, 246, 252)
        muted = tuple((a + b) // 2 for a, b in zip(text_c, bg))

    fonts = {
        "name": _load_font(_BOLD_FONT_PATHS, _NAME_SIZE),
        "title": _load_font(_BOLD_FONT_PATHS, _TITLE_SIZE),
        "text": _load_font(_REGULAR_FONT_PATHS, _TEXT_SIZE),
        "rp_name": _load_font(_BOLD_FONT_PATHS, _RP_NAME),
        "rp_text": _load_font(_REGULAR_FONT_PATHS, _RP_TEXT),
        "small_bold": _load_font(_BOLD_FONT_PATHS, 21),
        "small": _load_font(_REGULAR_FONT_PATHS, 20),
        "italic": _load_font(_ITALIC_FONT_PATHS or _REGULAR_FONT_PATHS, _FWD_SIZE),
        "icon": _load_font(_REGULAR_FONT_PATHS, 30),
    }
    emoji_font = _load_color_emoji_font()
    pd = ImageDraw.Draw(Image.new("RGBA", (10, 10)))

    show_name = [i == 0 or rows[i - 1].seed != rows[i].seed for i in range(n)]
    is_last = [i == n - 1 or rows[i + 1].seed != rows[i].seed for i in range(n)]
    metrics = [_measure(r, pd, fonts, show_name[i], max_lines) for i, r in enumerate(rows)]

    ys, y = [], _OUT
    for i in range(n):
        ys.append(y)
        y += metrics[i]["h"] + (14 if is_last[i] else 6)
    total_h = ys[-1] + metrics[-1]["h"] + _OUT
    img = Image.new("RGBA", (_CANVAS_W, total_h), (0, 0, 0, 0))

    # sombras de todas las burbujas (una sola pasada)
    sh = Image.new("RGBA", img.size, (0, 0, 0, 0))
    sd = ImageDraw.Draw(sh)
    for i in range(n):
        sd.rounded_rectangle((_BUB_X, ys[i] + 5, _BUB_X + metrics[i]["bw"], ys[i] + metrics[i]["h"] + 5), radius=_BUB_R, fill=(8, 6, 30, 140))
    img.alpha_composite(sh.filter(ImageFilter.GaussianBlur(7)))

    line_h = int(_TEXT_SIZE * _LINE_SPACING)
    for i, row in enumerate(rows):
        m = metrics[i]
        bx0, by0 = _BUB_X, ys[i]
        bx1, by1 = bx0 + m["bw"], by0 + m["h"]

        grad = _gradient((m["bw"], m["h"]), top, bot)
        mask = Image.new("L", grad.size, 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, grad.size[0] - 1, grad.size[1] - 1), radius=_BUB_R, fill=255)
        grad.putalpha(mask)
        img.alpha_composite(grad, (bx0, by0))

        if is_last[i]:
            tail = Image.new("RGBA", img.size, (0, 0, 0, 0))
            ImageDraw.Draw(tail).polygon([(bx0 + 16, by1 - 36), (bx0 - 10, by1), (bx0 + 38, by1 - 2)], fill=(*bot, 255))
            img.alpha_composite(tail)
            tile = _avatar_tile(row.avatar, row.name, row.seed, _AVATAR)
            img.alpha_composite(tile, (_OUT, by1 - _AVATAR))

        accent = _row_accent(row.seed, top)
        tx, ty = bx0 + _PX, by0 + _PT
        draw = ImageDraw.Draw(img)

        if show_name[i]:
            avail = m["w"] - (m["pill_w"] + 16 if m["pill_w"] else 0) - ((_NAME_SIZE + 6) if row.status_emoji is not None else 0)
            nm = _wrap_and_truncate(pd, row.name, fonts["name"], max(40, avail) + 3, 1)[0]
            wdt = _draw_rich_text(draw, (tx, ty), nm, 0, fonts["name"], emoji_font, accent, [], {}, unicode_images, img)
            if row.status_emoji is not None:
                st = row.status_emoji.convert("RGBA").resize((_NAME_SIZE, _NAME_SIZE), Image.LANCZOS)
                img.alpha_composite(st, (int(tx + wdt + 6), ty + 1))
            if m["pill_w"]:
                px1 = tx + m["w"]
                px0 = px1 - m["pill_w"]
                _blend_rrect(img, (px0, ty + 1, px1, ty + 27), 13, (255, 255, 255, 36))
                draw = ImageDraw.Draw(img)
                pcol = _TITLE_COLORS.get((row.title or "").lower(), (216, 202, 242))
                _draw_rich_text(draw, (px0 + 10, ty + 4), m["title"], 0, fonts["title"], emoji_font, pcol, [], {}, unicode_images, img)
            ty += _NAME_SIZE + 10

        if row.forwarded_from:
            draw.text((tx, ty), f"↪ Reenviado de {row.forwarded_from}", font=fonts["italic"], fill=muted)
            ty += _FWD_SIZE + 8

        rp = row.reply_preview
        if rp is not None:
            rp_acc = _row_accent(rp.seed, top)
            _blend_rrect(img, (tx, ty, tx + m["w"], ty + _RP_H), 14, (255, 255, 255, 28))
            draw = ImageDraw.Draw(img)
            draw.rounded_rectangle((tx + 8, ty + 9, tx + 12, ty + _RP_H - 9), radius=2, fill=(*rp_acc, 255))
            if rp.media is not None:
                thumb = rounded_crop(fit_within(rp.media, 42, 42), 42, 42, 8)
                img.alpha_composite(thumb, (tx + 18, ty + 5))
                rx = tx + 18 + 42 + 10
            else:
                rx = tx + 18
            _draw_rich_text(draw, (rx, ty + 7), m["rp"][0], 0, fonts["rp_name"], emoji_font, rp_acc, [], {}, unicode_images, img)
            for line_index, line in enumerate(m["rp"][1]):
                _draw_rich_text(draw, (rx, ty + 31 + line_index * 22), line, 0, fonts["rp_text"], emoji_font, muted, [], {}, unicode_images, img)
            ty += m["rp_h"] + 10

        for line, idx in m["lines"]:
            _draw_rich_text(
                draw, (tx, ty), line, idx, fonts["text"], emoji_font,
                text_c, row.emoji_spans, row.emoji_images, unicode_images, img,
            )
            ty += line_h

        if m["media"] is not None:
            img.alpha_composite(m["media"], (tx, ty))
        elif row.attachment is not None:
            att = row.attachment
            _blend_rrect(img, (tx, ty, tx + m["w"], ty + _ATT_H - 8), 14, (255, 255, 255, 28))
            draw = ImageDraw.Draw(img)
            draw.text((tx + 14, ty + 14), att.icon, font=fonts["icon"], fill=text_c)
            tl = _wrap_and_truncate(pd, att.title, fonts["small_bold"], m["w"] - 70, 1)
            draw.text((tx + 60, ty + 9), tl[0], font=fonts["small_bold"], fill=text_c)
            if att.subtitle:
                sl = _wrap_and_truncate(pd, att.subtitle, fonts["small"], m["w"] - 70, 1)
                draw.text((tx + 60, ty + 35), sl[0], font=fonts["small"], fill=muted)

    return _finish_card(img, rounded)


def _finish_card(img: Image.Image, rounded: bool) -> Image.Image:
    """Recorta al contenido y deja el sticker (512 px) o la imagen con fondo."""
    alpha = img.getchannel("A").point(lambda v: 255 if v > 20 else 0)
    l, t, r, b = alpha.getbbox() or (0, 0, *img.size)
    img = img.crop((max(0, l - 4), max(0, t - 4), min(img.width, r + 4), min(img.height, b + 4)))

    if rounded:  # zona transparente inferior/derecha para que la hora no tape el contenido
        safe = Image.new("RGBA", (img.width + 34, img.height + 42), (0, 0, 0, 0))
        safe.alpha_composite(img, (0, 0))
        img = safe
        s = min(512 / max(img.size), 1.6)
        img = img.resize((max(1, round(img.width * s)), max(1, round(img.height * s))), Image.LANCZOS)
    else:        # imagen: se apoya sobre el degradado morado/azul
        canvas = _background(img.width + 48, img.height + 48)
        canvas.alpha_composite(img, (24, 24))
        img = canvas
    return img


# --------------------------------------------------------------------- #
# /q sobre una FOTO SIN TEXTO: sin burbuja. Solo la foto de perfil, la foto
# citada y una pestaña unida arriba de la foto con el nombre, el emoji de
# estado (premium) y el título (owner/admin/personalizado).
# Si la foto trae texto (pie de foto) se usa la burbuja normal.
# --------------------------------------------------------------------- #
_PH_MAX_W = _CANVAS_W - _OUT - _BUB_X      # ancho máximo de la foto
_PH_MAX_H = 480
_PH_MIN_W = 230                            # fotos muy angostas se amplían para que quepa la pestaña
_PH_R = 24
_PH_TAB_H = 54


def _is_photo_only(message: Message, row: "_Row", count: int, reply_mode: bool) -> bool:
    """Foto (sin pie de foto ni texto), sin contexto extra ni /q r."""
    return bool(
        message.photo
        and not (message.text or message.caption or "").strip()
        and row.media is not None and row.media.kind == "photo"
        and count == 0 and not reply_mode
    )


def _render_photo_card(
    row: _Row,
    bg: Optional[tuple[int, int, int]],
    rounded: bool,
    unicode_images: Optional[dict[str, Optional[Image.Image]]] = None,
) -> Image.Image:
    unicode_images = unicode_images or {}
    if bg is None:
        top, bot = _BUB_TOP, _BUB_BOTTOM
    else:
        top, bot = bg, tuple(int(c * 0.72) for c in bg)

    fonts = {
        "name": _load_font(_BOLD_FONT_PATHS, _NAME_SIZE),
        "title": _load_font(_BOLD_FONT_PATHS, _TITLE_SIZE),
    }
    emoji_font = _load_color_emoji_font()
    pd = ImageDraw.Draw(Image.new("RGBA", (10, 10)))

    photo = fit_within(row.media.image.convert("RGBA"), _PH_MAX_W, _PH_MAX_H)
    up = min(_PH_MIN_W / photo.width, _PH_MAX_H / photo.height)
    if up > 1.0:
        photo = photo.resize((max(1, round(photo.width * up)), max(1, round(photo.height * up))), Image.LANCZOS)
    pw, ph = photo.size
    tab_h = _PH_TAB_H

    # --- pestaña: nombre + emoji de estado + título ---
    pad = 16
    status = (_NAME_SIZE + 6) if row.status_emoji is not None else 0
    title_txt, pill_w = "", 0
    if row.title:
        title_txt = _wrap_and_truncate(pd, row.title, fonts["title"], 150, 1)[0]
        pill_w = int(_tlen(pd, title_txt, font=fonts["title"])) + 20
    name_avail = max(40, pw - pad * 2 - status - (pill_w + 12 if pill_w else 0))
    nm = _wrap_and_truncate(pd, row.name, fonts["name"], name_avail + 3, 1)[0]

    block = Image.new("RGBA", (pw, tab_h + ph), (0, 0, 0, 0))
    block.alpha_composite(_gradient((pw, tab_h), top, bot), (0, 0))
    block.alpha_composite(photo, (0, tab_h))

    accent = _row_accent(row.seed, top)
    draw = ImageDraw.Draw(block)
    ty = (tab_h - _NAME_SIZE) // 2 - 3
    wdt = _draw_rich_text(draw, (pad, ty), nm, 0, fonts["name"], emoji_font, accent, [], {}, unicode_images, block)
    if row.status_emoji is not None:
        st = row.status_emoji.convert("RGBA").resize((_NAME_SIZE, _NAME_SIZE), Image.LANCZOS)
        block.alpha_composite(st, (int(pad + wdt + 6), ty + 1))
    if pill_w:
        px1 = pw - pad
        px0 = px1 - pill_w
        _blend_rrect(block, (px0, ty + 1, px1, ty + 27), 13, (255, 255, 255, 36))
        draw = ImageDraw.Draw(block)
        pcol = _TITLE_COLORS.get((row.title or "").lower(), (216, 202, 242))
        _draw_rich_text(draw, (px0 + 10, ty + 4), title_txt, 0, fonts["title"], emoji_font, pcol, [], {}, unicode_images, block)

    # una sola forma redondeada (pestaña + foto)
    mask = Image.new("L", block.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, block.width - 1, block.height - 1), radius=_PH_R, fill=255)
    block.putalpha(ImageChops.multiply(block.getchannel("A"), mask))

    # --- lienzo: foto de perfil a la izquierda, abajo ---
    bx, by = _BUB_X, _OUT
    total_h = by + block.height + _OUT
    img = Image.new("RGBA", (_CANVAS_W, total_h), (0, 0, 0, 0))
    sh = Image.new("RGBA", img.size, (0, 0, 0, 0))
    ImageDraw.Draw(sh).rounded_rectangle((bx, by + 5, bx + pw, by + block.height + 5), radius=_PH_R, fill=(8, 6, 30, 140))
    img.alpha_composite(sh.filter(ImageFilter.GaussianBlur(7)))
    img.alpha_composite(block, (bx, by))
    tile = _avatar_tile(row.avatar, row.name, row.seed, _AVATAR)
    img.alpha_composite(tile, (_OUT, by + block.height - _AVATAR))
    return _finish_card(img, rounded)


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
async def _delete_saved_sticker(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/q d (respondiendo a un sticker): borra ese sticker del grupo, de la base de datos y sus
    votos. Solo administradores. No toca ningún otro sticker."""
    message, chat, user = update.effective_message, update.effective_chat, update.effective_user
    perm = await check_executor_is_admin(context.bot, chat.id, user.id)
    if not perm.allowed:
        await message.reply_text(error("Solo los administradores pueden usar /q d."))
        return
    target = message.reply_to_message
    if target is None or target.sticker is None:
        await message.reply_text(error("Responde al sticker que quieres eliminar con /q d."))
        return
    db = context.application.bot_data["db"]
    sid = None
    # 1) id guardado en los botones 👍/👎 del propio sticker (sirve también para los publicados automáticamente)
    markup = getattr(target, "reply_markup", None)
    for row in (markup.inline_keyboard if markup else []):
        for btn in row:
            m = re.match(r"^qsv:(\d+):", btn.callback_data or "")
            if m:
                sid = int(m.group(1))
    # 2) por mensaje, 3) por file_id (siempre dentro de este grupo)
    if sid is None:
        cur = await db.conn.execute("SELECT id FROM quote_stickers WHERE group_id=? AND message_id=?",
                                    (chat.id, target.message_id))
        row = await cur.fetchone()
        if row is None:
            cur = await db.conn.execute("SELECT id FROM quote_stickers WHERE group_id=? AND file_id=? LIMIT 1",
                                        (chat.id, target.sticker.file_id))
            row = await cur.fetchone()
        sid = row["id"] if row else None
    if sid is not None:
        cur = await db.conn.execute("SELECT id FROM quote_stickers WHERE id=? AND group_id=?", (sid, chat.id))
        if await cur.fetchone() is None:
            sid = None
    if sid is None:
        await message.reply_text(error("Ese sticker no está guardado en la base de CEO."))
        return
    await db.conn.execute("DELETE FROM quote_sticker_votes WHERE sticker_id=?", (sid,))
    await db.conn.execute("DELETE FROM quote_stickers WHERE id=?", (sid,))
    await db.conn.commit()
    for msg in (target, message):
        try:
            await msg.delete()
        except TelegramError as exc:
            logger.warning("/q d: no pude borrar el mensaje %s: %s", msg.message_id, exc)
    try:
        sent = await context.bot.send_message(chat.id, "🗑️ Sticker eliminado.")
    except TelegramError:
        return
    if context.job_queue:
        async def _cleanup(ctx):
            try:
                await ctx.bot.delete_message(chat.id, sent.message_id)
            except TelegramError:
                pass
        context.job_queue.run_once(_cleanup, 5)


async def q_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    chat = update.effective_chat
    bot = context.bot

    if context.args and context.args[0].lower() == "d":
        await _delete_saved_sticker(update, context)
        return

    target = message.reply_to_message
    if not target:
        await message.reply_text(error("Responde a un mensaje con /q para citarlo."))
        return

    bg, as_image, reply_mode, count = _parse_command_args(context.args or [])

    try:
        await context.bot.send_chat_action(chat.id, "upload_photo" if as_image else "choose_sticker")
    except Exception:  # noqa: BLE001
        pass

    main_row = await _row_from_message(
        bot, target, with_avatar=True, with_media=True, chat_id=chat.id, with_status=True,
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
            if text == "📷 Foto":  # sin emoji de cámara: solo "Foto"
                text = "Foto"
            if text:
                r = _Row(name=_sanitize_text(stub.name) or "Usuario", text=_sanitize_text(text), seed=stub.user_id)
                if stub.user_id:
                    r.title = await _member_title(bot, chat.id, stub.user_id)
                    try:
                        r.avatar = await fetch_avatar(bot, stub.user_id, 96)
                    except Exception:  # noqa: BLE001
                        pass
                rows.append(r)

    # /q r: el mensaje respondido a su vez respondía a otro. La Bot API NO
    # incluye ese segundo nivel (target.reply_to_message viene vacío), así
    # que se recupera del historial en memoria, que guarda el mensaje tal
    # como llegó (con su reply_to_message). Ambos quedan en UN solo sticker:
    # el original como panel dentro de la burbuja de la respuesta.
    if reply_mode:
        parent = target.reply_to_message
        if parent is None:
            st = get_stub(chat.id, target.message_id)
            parent = st.msg.reply_to_message if st and st.msg else None
        main_row.reply_preview = await _preview_for(bot, parent)

    # Foto + texto: la foto va como miniatura dentro de un panel (barra de color,
    # nombre y "Foto") y el texto debajo, igual que el panel de una respuesta.
    if (target.photo and (target.caption or "").strip() and main_row.media is not None
            and main_row.media.kind == "photo" and main_row.reply_preview is None):
        main_row.reply_preview = _ReplyPreview(
            name=main_row.name, text="Foto", seed=main_row.seed, media=main_row.media.image.copy())
        main_row.media = None

    rows.append(main_row)

    try:
        photo_only = len(rows) == 1 and _is_photo_only(target, main_row, count, reply_mode)
        buf = await _render_rows(bot, rows, bg, as_image, photo_only=photo_only)
    except Exception as exc:  # noqa: BLE001
        logger.exception("Error generando la tarjeta de cita: %s", exc)
        await message.reply_text(error("No pude generar la cita, intenta de nuevo."))
        return

    try:
        if as_image:
            await message.reply_photo(buf, reply_to_message_id=target.message_id)
        else:
            sent = await message.reply_sticker(buf, reply_to_message_id=target.message_id)
            people, seen = [], set()
            for r in rows:  # en orden de aparición, sin repetir
                if r.seed in seen:
                    continue
                seen.add(r.seed)
                people.append({"id": r.seed, "name": r.name})
            await _save_sticker_record(
                context, chat.id, sent,
                target.from_user.id if target.from_user else None,
                main_row.name, target.message_id,
                quoted_by=(message.from_user.id, message.from_user.full_name) if message.from_user else None,
                participants=people,
            )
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
    bot = context.bot
    if not message or not chat or (message.from_user and message.from_user.is_bot):
        return
    text = message.text or message.caption or ""
    only_link = bool(_TG_LINK_RE.fullmatch(text.strip()))
    seen: set[tuple] = set()
    sent = False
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
        logger.info("Enlace de Telegram detectado: %s/%s en chat %s", src, mid, chat.id)

        src_id = src if isinstance(src, int) else None
        if src_id is None:
            try:
                src_id = (await bot.get_chat(src)).id
            except TelegramError as exc:
                logger.info("No pude resolver %s: %s", src, exc)

        row = None
        # 1) Si el bot ya vio ese mensaje (historial en memoria), se usa tal cual.
        stub = get_stub(src_id, mid) if src_id is not None else None
        if stub and stub.msg:
            row = await _row_from_message(
                bot, stub.msg, with_avatar=True, with_media=True, chat_id=src_id, with_status=True,
            )
            row.reply_preview = await _preview_for(bot, stub.msg.reply_to_message)
        else:
            # 2) Si no, se reenvía al mismo chat, se lee y se borra enseguida.
            fwd = None
            try:
                fwd = await bot.forward_message(
                    chat_id=chat.id, from_chat_id=src_id if src_id is not None else src, message_id=mid,
                    disable_notification=True,
                    message_thread_id=message.message_thread_id if message.is_topic_message else None,
                )
            except TelegramError as exc:
                logger.info("Sin acceso al mensaje %s/%s: %s", src, mid, exc)
                continue
            try:
                origin_chat = getattr(getattr(fwd, "forward_origin", None), "chat", None)
                row = await _row_from_message(
                    bot, fwd, with_avatar=True, with_media=True,
                    chat_id=origin_chat.id if origin_chat else src_id,
                    unwrap_forward=True, with_status=True,
                )
            finally:
                try:
                    await fwd.delete()
                except TelegramError:
                    pass

        if row is None or (not row.text and row.attachment is None and row.media is None):
            continue
        try:
            buf = await _render_rows(bot, [row], None, False)
            posted = await message.reply_sticker(buf)
            await _save_sticker_record(context, chat.id, posted,
                                       row.seed, row.name, message.message_id)
            sent = True
        except Exception as exc:  # noqa: BLE001
            logger.warning("No pude generar/enviar el sticker del enlace: %s", exc)

    if only_link and not sent:
        await message.reply_text(
            error("No pude leer ese mensaje: el bot debe estar en ese chat y el contenido no debe tener restricción de guardado.")
        )
