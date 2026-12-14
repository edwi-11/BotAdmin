"""Descarga + conversión a MP3 (yt-dlp + FFmpeg) con caché, límites y control de errores.

La descarga SÓLO se ejecuta si el operador la habilitó (AUDIO_DOWNLOAD_ENABLED=true), el usuario está
autorizado (AUDIO_ALLOWED_USER_IDS, si se definió) y, opcionalmente, el video declara una licencia
Creative Commons (AUDIO_REQUIRE_CC_LICENSE=true).
"""
from __future__ import annotations

import asyncio
import logging
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .config import Config
from .db import Database
from .youtube import split_artist_title, watch_url

log = logging.getLogger(__name__)
MAX_SOURCE_BYTES = 150 * 1024 * 1024
CONVERT_TIMEOUT = 600


class AudioError(Exception):
    """Error con mensaje apto para mostrar al usuario."""

    def __init__(self, user_message: str):
        super().__init__(user_message)
        self.user_message = user_message


@dataclass(frozen=True)
class AudioResult:
    video_id: str
    file_id: str
    title: str
    performer: str
    duration: int


class AudioService:
    def __init__(self, cfg: Config, db: Database):
        self._cfg = cfg
        self._db = db
        self._sem = asyncio.Semaphore(cfg.audio_concurrency)
        self._locks: dict[str, asyncio.Lock] = {}
        self._max_bytes = cfg.audio_max_mb * 1024 * 1024

    # ---------------------------------------------------------- autorización
    def is_allowed(self, user_id: int) -> bool:
        if not self._cfg.audio_download_enabled:
            return False
        allowed = self._cfg.audio_allowed_user_ids
        return not allowed or user_id in allowed

    # ------------------------------------------------------------ yt-dlp
    def _ydl_opts(self, outdir: Path | None) -> dict[str, Any]:
        opts: dict[str, Any] = {
            "quiet": True, "no_warnings": True, "noplaylist": True,
            "socket_timeout": 20, "retries": 3, "fragment_retries": 3,
            # m4a/aac directo: Telegram lo reproduce igual que un MP3 y NO hace falta convertir con FFmpeg
            "format": "bestaudio[ext=m4a]/bestaudio/best", "max_filesize": MAX_SOURCE_BYTES,
            # Descarga por trozos: evita el estrangulamiento de velocidad de YouTube
            "http_chunk_size": 10 * 1024 * 1024,
            "concurrent_fragment_downloads": 4,
            "noprogress": True,
            "cachedir": False,  # yt-dlp no guarda caché en disco
        }
        if outdir is not None:
            opts["outtmpl"] = str(outdir / "%(id)s.%(ext)s")
        if self._cfg.ffmpeg_path and self._cfg.ffmpeg_path != "ffmpeg":
            opts["ffmpeg_location"] = self._cfg.ffmpeg_path
        return opts

    def _validate_info(self, info: dict[str, Any]) -> None:
        if info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming"):
            raise AudioError("No se pueden procesar transmisiones en vivo.")
        duration = int(info.get("duration") or 0)
        if duration <= 0:
            raise AudioError("No pude determinar la duración del video.")
        if duration > self._cfg.audio_max_seconds:
            raise AudioError(
                f"El video dura demasiado ({duration // 60} min). "
                f"El máximo permitido es {self._cfg.audio_max_seconds // 60} min.")
        est_bytes = duration * self._cfg.audio_bitrate_kbps * 1000 // 8
        if est_bytes > self._max_bytes:
            raise AudioError("El audio resultante superaría el límite de tamaño de Telegram.")
        if self._cfg.audio_require_cc_license:
            license_ = (info.get("license") or "").lower()
            if "creative commons" not in license_:
                raise AudioError("Este video no declara una licencia Creative Commons, "
                                 "así que no se descarga. Puedes abrirlo en YouTube.")

    def _download_sync(self, video_id: str, outdir: Path) -> tuple[Path, dict[str, Any]]:
        import yt_dlp
        from yt_dlp.utils import DownloadError

        try:
            with yt_dlp.YoutubeDL(self._ydl_opts(outdir)) as ydl:
                info = ydl.extract_info(watch_url(video_id), download=False)
                if not info:
                    raise AudioError("YouTube no devolvió información del video.")
                self._validate_info(info)
                ydl.process_ie_result(info, download=True)
        except DownloadError as exc:
            log.warning("yt-dlp falló para %s: %s", video_id, exc)
            msg = str(exc).lower()
            if "private" in msg or "sign in" in msg or "age" in msg:
                raise AudioError("El video no está disponible públicamente (privado o con restricción de edad).") from exc
            if "unavailable" in msg or "removed" in msg or "copyright" in msg:
                raise AudioError("El video no está disponible.") from exc
            if "filesize" in msg or "larger than" in msg:
                raise AudioError("El archivo de origen es demasiado grande.") from exc
            raise AudioError("No pude descargar el audio de YouTube. Inténtalo más tarde.") from exc
        files = [p for p in outdir.glob(f"{video_id}.*") if p.suffix not in (".part", ".ytdl")]
        if not files:
            raise AudioError("La descarga no produjo ningún archivo.")
        return files[0], info

    async def _convert(self, src: Path, dst: Path, title: str, artist: str) -> None:
        cmd = [
            self._cfg.ffmpeg_path, "-nostdin", "-y", "-loglevel", "error",
            "-i", str(src), "-vn", "-map_metadata", "-1",
            "-codec:a", "libmp3lame", "-b:a", f"{self._cfg.audio_bitrate_kbps}k",
            "-metadata", f"title={title}", "-metadata", f"artist={artist}", str(dst),
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        except FileNotFoundError as exc:
            raise AudioError("FFmpeg no está instalado en el servidor.") from exc
        try:
            _, err = await asyncio.wait_for(proc.communicate(), timeout=CONVERT_TIMEOUT)
        except asyncio.TimeoutError as exc:
            proc.kill()
            await proc.wait()
            raise AudioError("La conversión tardó demasiado y fue cancelada.") from exc
        if proc.returncode != 0 or not dst.exists():
            log.error("FFmpeg falló (%s): %s", proc.returncode, (err or b"").decode(errors="replace")[-500:])
            raise AudioError("Falló la conversión a MP3.")

    # ------------------------------------------------------------- público
    async def get_audio(self, video_id: str, upload: Callable[..., Any]) -> AudioResult:
        """Devuelve el audio desde caché o lo procesa. `upload(path, title, performer, duration)`
        sube el MP3 a Telegram y devuelve su file_id."""
        cached = self._db.get_audio_cache(video_id)
        if cached:
            return AudioResult(video_id, cached["file_id"], cached["title"] or "",
                               cached["performer"] or "", cached["duration"] or 0)

        lock = self._locks.setdefault(video_id, asyncio.Lock())
        try:
            async with lock:
                cached = self._db.get_audio_cache(video_id)  # otro usuario pudo terminarlo
                if cached:
                    return AudioResult(video_id, cached["file_id"], cached["title"] or "",
                                       cached["performer"] or "", cached["duration"] or 0)
                async with self._sem:
                    return await self._process(video_id, upload)
        finally:
            if not lock.locked():
                self._locks.pop(video_id, None)

    async def _process(self, video_id: str, upload: Callable[..., Any]) -> AudioResult:
        Path(self._cfg.tmp_dir).mkdir(parents=True, exist_ok=True)
        workdir = Path(tempfile.mkdtemp(prefix=f"{video_id}_", dir=self._cfg.tmp_dir))
        try:
            src, info = await asyncio.wait_for(
                asyncio.to_thread(self._download_sync, video_id, workdir), timeout=900)
            artist, title = split_artist_title(info.get("title") or "", info.get("channel")
                                               or info.get("uploader") or "")
            if src.suffix.lower() in (".m4a", ".mp3"):
                dst = src  # ya es compatible con Telegram: sin conversión (mucho más rápido)
            else:
                dst = workdir / f"{video_id}.mp3"
                await self._convert(src, dst, title, artist)
            size = dst.stat().st_size
            if size > self._max_bytes:
                raise AudioError(
                    f"El archivo pesa {size / 1048576:.1f} MB y supera el límite de {self._cfg.audio_max_mb} MB.")
            duration = int(info.get("duration") or 0)
            try:
                file_id = await upload(dst, title, artist, duration)
            finally:
                # Se borra del VPS JUSTO al terminar de enviarlo (o si falla el envío)
                shutil.rmtree(workdir, ignore_errors=True)
            self._db.set_audio_cache(video_id, file_id, title, artist, duration, size)
            return AudioResult(video_id, file_id, title, artist, duration)
        except asyncio.TimeoutError as exc:
            raise AudioError("El proceso tardó demasiado y fue cancelado.") from exc
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

    def cleanup_tmp(self) -> None:
        """Borra restos de descargas interrumpidas (se llama al arrancar el bot)."""
        tmp = Path(self._cfg.tmp_dir)
        if tmp.is_dir():
            for child in tmp.iterdir():
                shutil.rmtree(child, ignore_errors=True) if child.is_dir() else child.unlink(missing_ok=True)
