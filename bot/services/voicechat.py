"""
services/voicechat.py
Reproductor de chats de voz integrado en el bot existente MUSIC_BOT_TOKEN.

- El BOT (python-telegram-bot) recibe comandos, administra la cola y pinta el reproductor.
- El USERBOT (Kurigram (fork de Pyrogram) + PyTgCalls, sesión propia en USER_SESSION) entra al VC y transmite.

Reutiliza musicbot.youtube (búsqueda con yt-dlp, sin API key). El audio se descarga a una
carpeta temporal que se borra al terminar cada canción. La sesión nunca se imprime ni se registra.
"""
from __future__ import annotations

import asyncio
import html
import logging
import os
import shlex
import shutil
import tempfile
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import BadRequest, RetryAfter, TelegramError

from musicbot.youtube import YouTube, split_artist_title, thumbnail_url, watch_url
from services.music_config import MusicSettings

logger = logging.getLogger(__name__)
esc = html.escape

IDLE_SECONDS = 300            # Sin canciones durante 5 min → el userbot sale del VC
PROGRESS_INTERVAL = 10        # Segundos entre ediciones de la barra (límites de Telegram)
MAX_QUEUE = 50
MAX_DURATION = 2 * 3600       # No se aceptan canciones de más de 2 h
MAX_SOURCE_BYTES = 150 * 1024 * 1024
DOWNLOAD_TIMEOUT = 180
BAR_SLOTS = 15
MAX_RECONNECTS = 2

# Cadena de filtros de ffmpeg aplicada en vivo al audio que se transmite al VC:
#   highpass   → quita rumble sub-grave que no se oye y le quita "espacio" al resto
#   equalizer  → -2 dB en 250 Hz (menos "boxy/enlodado") y +2 dB en 4 kHz (más presencia/claridad)
#   acompressor→ parejo el volumen (el VC comprime la música; así no se pierden los pasajes suaves)
#   alimiter   → tope en 0.97 para evitar distorsión/clipping al subir el nivel
# Se puede cambiar sin tocar código con VC_AUDIO_FILTER en .env ("off" la desactiva).
AUDIO_FILTER = (
    "highpass=f=30,"
    "equalizer=f=250:t=q:w=1:g=-2,"
    "equalizer=f=4000:t=q:w=1:g=2,"
    "acompressor=threshold=0.125:ratio=2.5:attack=15:release=200:makeup=2,"
    "alimiter=limit=0.97"
)


def _audio_filter() -> str:
    raw = os.getenv("VC_AUDIO_FILTER", "").strip()
    if raw.lower() in ("off", "0", "false", "no", "none"):
        return ""
    return raw or AUDIO_FILTER


class VoiceError(Exception):
    """Error con mensaje apto para mostrar al usuario. fatal=True: afecta a la llamada, no a la pista."""

    def __init__(self, user_message: str, fatal: bool = False):
        super().__init__(user_message)
        self.user_message = user_message
        self.fatal = fatal


@dataclass
class VTrack:
    video_id: str
    title: str
    artist: str
    duration: int
    requested_by: str
    path: Path | None = None
    tmpdir: Path | None = None

    @property
    def cover(self) -> str:
        return thumbnail_url(self.video_id)


@dataclass
class ChatPlayer:
    chat_id: int
    queue: deque = field(default_factory=deque)
    current: VTrack | None = None
    started: float = 0.0
    offset: float = 0.0
    paused_at: float | None = None
    message_id: int | None = None
    has_photo: bool = False
    last_text: str = ""
    joined: bool = False
    silenced: bool = False
    retries: int = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    idle_task: asyncio.Task | None = None
    progress_task: asyncio.Task | None = None

    def elapsed(self) -> int:
        if self.current is None:
            return 0
        now = self.paused_at if self.paused_at is not None else time.monotonic()
        return int(max(0, min(self.current.duration, self.offset + now - self.started)))


def _fmt(seconds: int) -> str:
    h, rem = divmod(max(0, int(seconds)), 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def _download_sync(video_id: str, outdir: Path) -> Path:
    import yt_dlp

    opts = {
        "quiet": True, "no_warnings": True, "noplaylist": True, "noprogress": True,
        "format": "bestaudio/best", "outtmpl": str(outdir / "%(id)s.%(ext)s"),
        "socket_timeout": 20, "retries": 3, "fragment_retries": 3,
        "http_chunk_size": 10 * 1024 * 1024, "max_filesize": MAX_SOURCE_BYTES, "cachedir": False,
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(watch_url(video_id), download=True)
        if info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming"):
            raise VoiceError("No se pueden reproducir transmisiones en vivo.")
        path = Path(ydl.prepare_filename(info))
    if not path.exists():
        raise VoiceError("No pude descargar el audio de esa canción.")
    return path


class VoiceMusic:
    def __init__(self, bot: Bot, settings: MusicSettings) -> None:
        from pyrogram import Client
        from pytgcalls import PyTgCalls

        self.bot = bot
        self.players: dict[int, ChatPlayer] = {}
        self.youtube = YouTube(max_results=5)
        # Sesión independiente, solo en memoria: no se escribe ningún archivo .session.
        self.user = Client(
            "ceo_music_user", api_id=settings.api_id, api_hash=settings.api_hash,
            session_string=settings.user_session, in_memory=True,
        )
        self.calls = PyTgCalls(self.user)
        self._register_events()

    # ------------------------------------------------------------ ciclo de vida
    async def start(self) -> None:
        await self.calls.start()
        try:  # Rellena la caché de chats del userbot (la sesión es en memoria)
            async for _ in self.user.get_dialogs(limit=200):
                pass
        except Exception:
            logger.warning("No se pudo precargar la lista de chats del userbot.")
        me = await self.user.get_me()
        logger.info("Userbot de voz conectado como id %s", me.id)

    async def stop(self) -> None:
        for chat_id in list(self.players):
            await self._teardown(chat_id)
        try:
            await self.user.stop()
        except Exception:
            pass

    # ------------------------------------------------------------------ eventos
    def _register_events(self) -> None:
        from pytgcalls import filters
        from pytgcalls.types import ChatUpdate

        status = ChatUpdate.Status
        gone = status.KICKED | status.LEFT_GROUP | status.CLOSED_VOICE_CHAT | status.DISCARDED_CALL

        @self.calls.on_update(filters.stream_end())
        async def _ended(_, update) -> None:
            await self._on_track_end(update.chat_id)

        @self.calls.on_update(filters.chat_update(gone))
        async def _chat(_, update) -> None:
            await self._on_disconnect(update.chat_id, update.status in (status.KICKED, status.LEFT_GROUP))

    async def _on_track_end(self, chat_id: int) -> None:
        p = self.players.get(chat_id)
        if p is None:
            return
        async with p.lock:
            if p.current is None or self.players.get(chat_id) is not p:
                return
            self._cleanup(p.current)
            p.current = None
            if not await self._advance_safe(p):
                await self._finish_queue(p, "✅ Cola terminada")

    async def _on_disconnect(self, chat_id: int, can_retry: bool) -> None:
        p = self.players.get(chat_id)
        if p is None:
            return
        async with p.lock:
            if self.players.get(chat_id) is not p:
                return
            track = p.current
            if can_retry and track and track.path and p.retries < MAX_RECONNECTS:
                p.retries += 1
                try:
                    pos = p.elapsed()
                    await self._play_file(p, track.path, seek=pos)
                    p.offset, p.started, p.paused_at = float(pos), time.monotonic(), None
                    logger.info("Reconectado al VC del chat %s (intento %s)", chat_id, p.retries)
                    return
                except Exception:
                    logger.warning("Falló la reconexión al VC del chat %s", chat_id)
            await self._teardown(
                chat_id, leave=False,
                reason="⚠️ Se perdió la conexión con el chat de voz. Detuve la reproducción y vacié la cola.",
            )

    # ------------------------------------------------------------- API pública
    async def enqueue(self, chat_id: int, query: str, requested_by: str) -> tuple[str, VTrack, int]:
        """Busca y agrega. Devuelve ('playing'|'queued', pista, posición en cola)."""
        track = await self._search(query, requested_by)
        for _ in range(2):
            p = self.players.setdefault(chat_id, ChatPlayer(chat_id))
            async with p.lock:
                if self.players.get(chat_id) is not p:
                    continue  # lo desmontaron mientras esperábamos
                if len(p.queue) >= MAX_QUEUE:
                    raise VoiceError(f"La cola está llena ({MAX_QUEUE} canciones).")
                self._cancel(p.idle_task)
                p.idle_task = None
                p.queue.append(track)
                if p.current is not None:
                    return "queued", track, len(p.queue)
                try:
                    await self._advance(p, interactive=True)
                except VoiceError:
                    if p.current is None and not p.queue:
                        await self._teardown(chat_id)
                    raise
                return "playing", track, 0
        raise VoiceError("Intenta de nuevo en un momento.")

    async def skip(self, chat_id: int) -> tuple[bool, VTrack | None]:
        p = self.players.get(chat_id)
        if p is None:
            return False, None
        async with p.lock:
            if self.players.get(chat_id) is not p or (p.current is None and not p.queue):
                return False, None
            if p.current is not None:
                self._cleanup(p.current)
                p.current = None
            if await self._advance_safe(p):
                return True, p.current
            if self.players.get(chat_id) is p:
                await self._silence(p)
                await self._finish_queue(p, "⏭ Cola terminada")
            return True, None

    async def stop_chat(self, chat_id: int) -> bool:
        p = self.players.get(chat_id)
        if p is None:
            return False
        async with p.lock:
            return await self._teardown(chat_id, final="⏹ Reproducción detenida")

    async def action(self, chat_id: int, message_id: int, action: str) -> str:
        """Botones del reproductor. Devuelve el texto para answerCallbackQuery."""
        p = self.players.get(chat_id)
        if p is None or p.message_id != message_id:
            return "Este reproductor ya no está activo."
        if action == "next":
            ok, nxt = await self.skip(chat_id)
            return "⏭ Siguiente" if nxt else "⏭ No hay más canciones"
        if action == "stop":
            await self.stop_chat(chat_id)
            return "⏹ Detenido"
        async with p.lock:
            if p.current is None or self.players.get(chat_id) is not p:
                return "No hay nada reproduciéndose."
            if action == "pause" and p.paused_at is None:
                if await self._safe_call(self.calls.pause(chat_id)):
                    p.paused_at = time.monotonic()
                    await self._edit(p, force=True)
                    return "⏸ Pausado"
                return "No pude pausar."
            if action == "resume" and p.paused_at is not None:
                if await self._safe_call(self.calls.resume(chat_id)):
                    p.started += time.monotonic() - p.paused_at
                    p.paused_at = None
                    await self._edit(p, force=True)
                    return "▶️ Reanudado"
                return "No pude reanudar."
            await self._edit(p, force=True)
            return "🔄 Actualizado"

    # --------------------------------------------------------------- búsqueda
    async def _search(self, query: str, requested_by: str) -> VTrack:
        try:
            hits = await self.youtube.search(query)
        except Exception:
            logger.warning("Búsqueda en YouTube fallida", exc_info=True)
            raise VoiceError("No pude buscar ahora mismo. Intenta de nuevo en un momento.")
        hit = next((h for h in hits if h.duration <= MAX_DURATION), None)
        if hit is None:
            raise VoiceError(f"No encontré resultados para «{esc(query)}».")
        artist, title = split_artist_title(hit.title, hit.channel)
        return VTrack(hit.id, title, artist, hit.duration, requested_by)

    # ----------------------------------------------------------- reproducción
    async def _advance(self, p: ChatPlayer, interactive: bool) -> bool:
        """Reproduce la siguiente pista de la cola. Llamar con p.lock tomado."""
        while p.queue:
            track = p.queue.popleft()
            try:
                await self._start_track(p, track)
                return True
            except VoiceError as exc:
                self._cleanup(track)
                if exc.fatal:
                    p.queue.clear()
                    raise
                if interactive and not p.queue:
                    raise
                await self._say(p.chat_id, f"⚠️ {esc(exc.user_message)}")
        return False

    async def _advance_safe(self, p: ChatPlayer) -> bool:
        try:
            return await self._advance(p, interactive=False)
        except VoiceError as exc:
            await self._teardown(p.chat_id, reason=f"⚠️ {esc(exc.user_message)}")
            return False

    async def _start_track(self, p: ChatPlayer, track: VTrack) -> None:
        track.tmpdir = Path(tempfile.mkdtemp(prefix="vc_"))
        try:
            track.path = await asyncio.wait_for(
                asyncio.to_thread(_download_sync, track.video_id, track.tmpdir), DOWNLOAD_TIMEOUT)
        except VoiceError:
            raise
        except Exception:
            logger.warning("Descarga fallida para %s", track.video_id, exc_info=True)
            raise VoiceError(f"No pude descargar «{track.title}» (no disponible o bloqueada).")
        if not p.joined:
            await self._ensure_member(p.chat_id)
        await self._play_file(p, track.path)
        if p.silenced:
            await self._safe_call(self.calls.resume(p.chat_id))
        p.joined, p.silenced, p.retries = True, False, 0
        p.current, p.offset, p.started, p.paused_at = track, 0.0, time.monotonic(), None
        self._cancel(p.idle_task)
        p.idle_task = None
        await self._send_player(p)
        self._cancel(p.progress_task)
        p.progress_task = asyncio.create_task(self._progress_loop(p))

    async def _play_file(self, p: ChatPlayer, path: Path, seek: int = 0) -> None:
        from pytgcalls.exceptions import NoActiveGroupCall
        from pytgcalls.types import AudioQuality, MediaStream

        parts: list[str] = []
        if seek > 0:
            parts.append(f"-ss {int(seek)}")  # base/start → antes de -i
        flt = _audio_filter()
        if flt:
            # py-tgcalls: "--audio ---mid" coloca los flags DESPUÉS de -i (los filtros -af lo exigen)
            parts.append(f"--audio ---mid -af {shlex.quote(flt)}")
        extra = {"ffmpeg_parameters": " ".join(parts)} if parts else {}
        stream = MediaStream(str(path), AudioQuality.HIGH, video_flags=MediaStream.Flags.IGNORE, **extra)
        try:
            await self.calls.play(p.chat_id, stream)
        except NoActiveGroupCall:
            raise VoiceError("No hay un chat de voz activo en este grupo. Inicia uno y pide la canción otra vez.", fatal=True)
        except VoiceError:
            raise
        except Exception as exc:
            logger.warning("No se pudo entrar al VC del chat %s: %s", p.chat_id, type(exc).__name__)
            raise VoiceError("No pude conectarme al chat de voz. Revisa que el userbot esté en el grupo y pueda hablar.", fatal=True)

    async def _ensure_member(self, chat_id: int) -> None:
        from pyrogram.errors import UserAlreadyParticipant

        async def is_member() -> bool:
            try:
                await self.user.get_chat_member(chat_id, "me")
                return True
            except Exception:
                return False

        if await is_member():
            return
        try:  # La caché en memoria puede no conocer el grupo todavía
            async for _ in self.user.get_dialogs(limit=200):
                pass
        except Exception:
            pass
        if await is_member():
            return
        try:
            chat = await self.bot.get_chat(chat_id)
            if chat.username:
                await self.user.join_chat(chat.username)
            else:
                link = await self.bot.create_chat_invite_link(chat_id, member_limit=1)
                await self.user.join_chat(link.invite_link)
        except UserAlreadyParticipant:
            pass
        except Exception:
            raise VoiceError(
                "La cuenta del userbot no está en este grupo y no pude añadirla sola. "
                "Añádela manualmente (o dale al bot permiso de invitar usuarios).", fatal=True)

    # ------------------------------------------------------------ cola / cierre
    async def _silence(self, p: ChatPlayer) -> None:
        if await self._safe_call(self.calls.pause(p.chat_id)):
            p.silenced = True

    async def _finish_queue(self, p: ChatPlayer, status: str) -> None:
        self._cancel(p.progress_task)
        p.progress_task = None
        if p.message_id:
            await self._finalize_message(p, status)
        p.message_id = None
        self._cancel(p.idle_task)
        p.idle_task = asyncio.create_task(self._idle_wait(p))

    async def _idle_wait(self, p: ChatPlayer) -> None:
        await asyncio.sleep(IDLE_SECONDS)
        async with p.lock:
            if self.players.get(p.chat_id) is p and p.current is None and not p.queue:
                await self._teardown(p.chat_id, reason="👋 Salí del chat de voz por inactividad (5 min sin canciones).")

    async def _teardown(self, chat_id: int, leave: bool = True, reason: str | None = None,
                        final: str | None = None) -> bool:
        p = self.players.pop(chat_id, None)
        if p is None:
            return False
        for task in (p.idle_task, p.progress_task):
            self._cancel(task)
        if p.current is not None:
            self._cleanup(p.current)
        for track in p.queue:
            self._cleanup(track)
        p.queue.clear()
        if leave:
            await self._safe_call(self.calls.leave_call(chat_id))
        if p.message_id:
            await self._finalize_message(p, final or "⏹ Reproducción finalizada")
        p.current = None
        if reason:
            await self._say(chat_id, reason)
        return True

    @staticmethod
    def _cancel(task: asyncio.Task | None) -> None:
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()

    @staticmethod
    def _cleanup(track: VTrack) -> None:
        if track.tmpdir is not None:
            shutil.rmtree(track.tmpdir, ignore_errors=True)
            track.tmpdir = track.path = None

    @staticmethod
    async def _safe_call(coro) -> bool:
        try:
            await coro
            return True
        except Exception:
            return False

    # -------------------------------------------------------------- reproductor
    def _render(self, p: ChatPlayer, status: str | None = None) -> tuple[str, InlineKeyboardMarkup | None]:
        t = p.current
        if t is None:
            return "", None
        elapsed = p.elapsed()
        filled = min(BAR_SLOTS, round(BAR_SLOTS * elapsed / t.duration)) if t.duration else 0
        bar = "▰" * filled + "▱" * (BAR_SLOTS - filled)
        state = status or ("⏸ En pausa" if p.paused_at is not None else "▶️ Reproduciendo")
        lines = [
            f"🎧 <b>{esc(t.title)}</b>", f"👤 {esc(t.artist)}", "",
            bar,
            f"⏱ {_fmt(elapsed)} / {_fmt(t.duration)} · quedan {_fmt(t.duration - elapsed)}",
            state,
            f"🙋 Pedida por {esc(t.requested_by)}" + (f" · 📋 En cola: {len(p.queue)}" if p.queue else ""),
        ]
        markup = None if status else InlineKeyboardMarkup([
            [InlineKeyboardButton("⏸ Pausar", callback_data="vc:pause"),
             InlineKeyboardButton("▶️ Reanudar", callback_data="vc:resume")],
            [InlineKeyboardButton("⏭ Siguiente", callback_data="vc:next"),
             InlineKeyboardButton("⏹ Detener", callback_data="vc:stop")],
            [InlineKeyboardButton("🔄 Actualizar reproductor", callback_data="vc:refresh")],
        ])
        return "\n".join(lines), markup

    async def _send_player(self, p: ChatPlayer) -> None:
        old = p.message_id
        text, markup = self._render(p)
        msg = None
        try:
            msg = await self.bot.send_photo(p.chat_id, p.current.cover, caption=text,
                                            parse_mode=ParseMode.HTML, reply_markup=markup)
            p.has_photo = True
        except TelegramError:
            try:
                msg = await self.bot.send_message(p.chat_id, text, parse_mode=ParseMode.HTML, reply_markup=markup)
                p.has_photo = False
            except TelegramError:
                logger.warning("No pude enviar el reproductor al chat %s", p.chat_id)
        p.message_id, p.last_text = (msg.message_id if msg else None), text
        if old:
            await self._safe_call(self.bot.delete_message(p.chat_id, old))

    async def _edit(self, p: ChatPlayer, force: bool = False) -> None:
        if not p.message_id or p.current is None:
            return
        text, markup = self._render(p)
        if text == p.last_text and not force:
            return
        try:
            if p.has_photo:
                await self.bot.edit_message_caption(p.chat_id, p.message_id, caption=text,
                                                    parse_mode=ParseMode.HTML, reply_markup=markup)
            else:
                await self.bot.edit_message_text(text, p.chat_id, p.message_id,
                                                 parse_mode=ParseMode.HTML, reply_markup=markup)
            p.last_text = text
        except RetryAfter as exc:
            await asyncio.sleep(min(exc.retry_after, 30))
        except BadRequest as exc:
            if "not modified" in str(exc).lower():
                p.last_text = text
            elif "not found" in str(exc).lower():
                p.message_id = None
        except TelegramError:
            pass

    async def _finalize_message(self, p: ChatPlayer, status: str) -> None:
        if p.current is not None:
            text, _ = self._render(p, status=status)
        else:
            text = p.last_text.rsplit("\n", 2)[0] + f"\n{status}" if p.last_text else status
        try:
            if p.has_photo:
                await self.bot.edit_message_caption(p.chat_id, p.message_id, caption=text,
                                                    parse_mode=ParseMode.HTML, reply_markup=None)
            else:
                await self.bot.edit_message_text(text, p.chat_id, p.message_id,
                                                 parse_mode=ParseMode.HTML, reply_markup=None)
        except TelegramError:
            pass

    async def _progress_loop(self, p: ChatPlayer) -> None:
        try:
            while True:
                await asyncio.sleep(PROGRESS_INTERVAL)
                if p.current is None or self.players.get(p.chat_id) is not p:
                    return
                if p.paused_at is None:
                    await self._edit(p)
        except asyncio.CancelledError:
            pass

    async def _say(self, chat_id: int, text: str) -> None:
        try:
            await self.bot.send_message(chat_id, text, parse_mode=ParseMode.HTML)
        except TelegramError:
            pass
