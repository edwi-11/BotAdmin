"""Buscador inline de YouTube: @bot consulta → resultados → audio MP3 (si está autorizado)."""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from telegram import (InlineKeyboardButton, InlineKeyboardMarkup, InlineQueryResultArticle,
                      InlineQueryResultCachedAudio, InputMediaAudio, InputTextMessageContent,
                      LinkPreviewOptions, Update)
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, TelegramError
from telegram.ext import ContextTypes

from ..audio import AudioError
from ..formatting import esc, fmt_time, link
from ..youtube import VIDEO_ID_RE, VideoHit, split_artist_title, watch_url
from .common import app_of, search_button

log = logging.getLogger(__name__)
MIN_QUERY = 2


CACHED_PREFIX = "c:"  # id de resultado cuyo audio ya existe (se envía directo, sin placeholder)


def _text_for(hit: VideoHit, downloading: bool) -> str:
    if downloading:
        # Placeholder mínimo: sin enlace (no genera vista previa de YouTube) y se convierte en el audio.
        return "⏳ Preparando…"
    return f"🎵 <b>{esc(hit.title)}</b>\n📺 {esc(hit.channel)} · ⏱ {fmt_time(hit.duration)}\n" \
           + link("▶️ Abrir en YouTube", hit.url)


def _article(hit: VideoHit, downloading: bool) -> InlineQueryResultArticle:
    markup = None
    if downloading:  # un teclado es lo que permite recibir inline_message_id y editar luego
        markup = InlineKeyboardMarkup([[InlineKeyboardButton("⏳ Preparando…", callback_data=f"iw:{hit.id}")]])
    return InlineQueryResultArticle(
        id=hit.id,
        title=hit.title,
        description=f"{hit.channel} · {fmt_time(hit.duration)}",
        thumbnail_url=hit.thumbnail,
        thumbnail_width=480, thumbnail_height=360,
        input_message_content=InputTextMessageContent(
            _text_for(hit, downloading), parse_mode=ParseMode.HTML,
            link_preview_options=LinkPreviewOptions(is_disabled=True)),
        reply_markup=markup,
    )


def _cached(hit: VideoHit, file_id: str) -> InlineQueryResultCachedAudio:
    """Canción ya descargada antes: se envía directo como audio «vía @bot» + botón Buscar, al instante."""
    return InlineQueryResultCachedAudio(
        id=f"{CACHED_PREFIX}{hit.id}", audio_file_id=file_id, reply_markup=search_button())


async def on_inline_query(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    iq = update.inline_query
    app = app_of(context)
    query = (iq.query or "").strip()
    if len(query) < MIN_QUERY:
        await iq.answer([], cache_time=5)
        return
    try:
        hits = await app.youtube.search(query)
    except Exception as exc:  # yt-dlp / red / timeout
        log.warning("Búsqueda en YouTube falló: %s", exc)
        await iq.answer([], cache_time=5)
        return
    downloading = app.audio.is_allowed(iq.from_user.id)
    results = []
    for h in hits[:50]:
        cached = app.db.get_audio_cache(h.id) if downloading else None
        results.append(_cached(h, cached["file_id"]) if cached else _article(h, downloading))
    try:
        await iq.answer(results, cache_time=30, is_personal=True)
    except BadRequest as exc:
        log.warning("answerInlineQuery falló: %s", exc)


async def on_waiting_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.callback_query.answer("⏳ Estoy preparando el audio; tardará unos segundos.")


async def _edit_text(bot, inline_message_id: str, text: str) -> None:
    try:
        await bot.edit_message_text(text, inline_message_id=inline_message_id,
                                    parse_mode=ParseMode.HTML, reply_markup=None,
                                    link_preview_options=LinkPreviewOptions(is_disabled=True))
    except TelegramError as exc:
        log.warning("No se pudo editar el mensaje inline: %s", exc)


async def on_chosen_inline(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Se ejecuta al elegir un resultado (requiere «Inline feedback» activado en BotFather)."""
    chosen = update.chosen_inline_result
    app = app_of(context)
    video_id, inline_id, user = chosen.result_id, chosen.inline_message_id, chosen.from_user
    if video_id.startswith(CACHED_PREFIX):
        return  # ya se envió como audio directo; no hay nada que descargar ni editar
    log.info("Resultado inline elegido: video=%s user=%s inline_message_id=%s",
             video_id, user.id, "sí" if inline_id else "NO")
    if not inline_id or not VIDEO_ID_RE.match(video_id or ""):
        log.warning("Sin inline_message_id: el resultado no llevaba teclado; no se puede editar.")
        return  # modo sólo-enlace: no hay nada que procesar
    if not app.audio.is_allowed(user.id):
        log.info("Usuario %s no autorizado para descargar audio", user.id)
        return
    bot = context.bot

    temp_copies: list[tuple[int, int]] = []  # copias en el chat del usuario que hay que borrar

    async def upload(path: Path, title: str, performer: str, duration: int) -> str:
        """Sube el MP3 al chat de almacenamiento y devuelve su file_id."""
        target = app.cfg.storage_chat_id or user.id
        try:
            with open(path, "rb") as fh:
                sent = await bot.send_audio(
                    chat_id=target, audio=fh, title=title, performer=performer,
                    duration=duration, filename=(f"{performer} - {title}"[:90] + path.suffix),
                    read_timeout=180, write_timeout=180, connect_timeout=30, disable_notification=True)
        except Forbidden as exc:
            raise AudioError("Abre una conversación privada con el bot, pulsa /start y repite la búsqueda "
                             "(o el administrador debe definir STORAGE_CHAT_ID).") from exc
        except TelegramError as exc:
            log.error("Fallo al subir el audio a Telegram: %s", exc)
            raise AudioError("Telegram rechazó la subida del archivo.") from exc
        if not app.cfg.storage_chat_id:
            temp_copies.append((target, sent.message_id))  # se borra en cuanto el inline quede editado
        return sent.audio.file_id

    async def drop_temp_copies() -> None:
        for chat_id, message_id in temp_copies:
            try:
                await bot.delete_message(chat_id, message_id)
            except TelegramError as exc:
                log.warning("No pude borrar la copia temporal del audio: %s", exc)

    log.info("Descargando audio de %s…", video_id)
    try:
        result = await app.audio.get_audio(video_id, upload)
    except AudioError as exc:
        await drop_temp_copies()
        await _edit_text(bot, inline_id, f"❌ {esc(exc.user_message)}\n{link('Abrir en YouTube', watch_url(video_id))}")
        return
    except Exception:
        log.exception("Error inesperado procesando %s", video_id)
        await drop_temp_copies()
        await _edit_text(bot, inline_id, f"❌ Ocurrió un error inesperado.\n{link('Abrir en YouTube', watch_url(video_id))}")
        return

    media = InputMediaAudio(media=result.file_id, title=result.title, performer=result.performer,
                            duration=result.duration or None)
    for attempt in range(3):  # el mensaje inline puede tardar un instante en ser editable
        try:
            await bot.edit_message_media(media=media, inline_message_id=inline_id,
                                         reply_markup=search_button())
            log.info("Audio %s enviado al mensaje inline", video_id)
            await drop_temp_copies()
            return
        except BadRequest as exc:
            text = str(exc).lower()
            if "file" in text and ("invalid" in text or "wrong" in text or "not found" in text):
                app.db.delete_audio_cache(video_id)  # file_id caducado: se regenerará
            if attempt == 2:
                log.error("edit_message_media falló: %s", exc)
                await drop_temp_copies()
                await _edit_text(bot, inline_id,
                                 f"❌ No pude adjuntar el audio.\n{link('Abrir en YouTube', watch_url(video_id))}")
                return
            await asyncio.sleep(1.5)
        except TelegramError as exc:
            log.error("edit_message_media falló: %s", exc)
            await drop_temp_copies()
            await _edit_text(bot, inline_id,
                             f"❌ No pude adjuntar el audio.\n{link('Abrir en YouTube', watch_url(video_id))}")
            return
