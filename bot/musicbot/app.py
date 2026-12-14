"""Contenedor de dependencias + servicios compartidos por los handlers."""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass

from .audio import AudioService
from .config import Config
from .db import Account, Database
from .http import Http
from .images import Giphy
from .lastfm import LastFm, LastFmError, RecentPlay, Track
from .lrclib import LrcLib, Lyrics
from .youtube import YouTube

log = logging.getLogger(__name__)
GIF_TTL = 30 * 86400


@dataclass
class LyricsResult:
    status: str  # found | instrumental | missing | error
    synced: str | None = None
    plain: str | None = None


class AppContext:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.db = Database(cfg.database_path)
        self.http = Http(cfg.user_agent)
        self.lastfm = LastFm(self.http, cfg.lastfm_api_key, cfg.lastfm_api_secret)
        self.lrclib = LrcLib(self.http)
        self.giphy = Giphy(self.http, cfg.giphy_api_key)
        self.youtube = YouTube(cfg.yt_search_results)
        self.audio = AudioService(cfg, self.db)
        self.audio.cleanup_tmp()  # nada de descargas viejas ocupando disco
        self._last_cmd: dict[int, float] = {}

    async def close(self) -> None:
        await self.http.aclose()
        self.db.close()

    # --- utilidades ---
    @staticmethod
    async def run(fn, *args):
        """Ejecuta una función síncrona de SQLite fuera del bucle de eventos."""
        return await asyncio.to_thread(fn, *args)

    def on_cooldown(self, user_id: int) -> bool:
        now = time.monotonic()
        last = self._last_cmd.get(user_id, 0.0)
        if now - last < self.cfg.command_cooldown:
            return True
        self._last_cmd[user_id] = now
        if len(self._last_cmd) > 5000:
            cutoff = now - 3600
            self._last_cmd = {k: v for k, v in self._last_cmd.items() if v > cutoff}
        return False

    # --- servicios de música ---
    async def track_details(self, play: RecentPlay, username: str) -> tuple[int, Track]:
        """Completa la pista con track.getInfo (enlaces verificados, álbum, duración…) y la cachea."""
        try:
            info = await self.lastfm.track_info(play.track.artist, play.track.title, username)
        except LastFmError as exc:
            log.info("track.getInfo no disponible (%s); uso datos básicos", exc)
            info = None
        if info:
            merged = Track(
                artist=info.artist or play.track.artist, title=info.title or play.track.title,
                album=info.album or play.track.album, url=info.url or play.track.url,
                artist_url=info.artist_url or play.track.artist_url, album_url=info.album_url,
                image_url=info.image_url or play.track.image_url,
                duration_ms=info.duration_ms, mbid=info.mbid or play.track.mbid,
                listeners=info.listeners, playcount=info.playcount,
                userplaycount=info.userplaycount, tags=info.tags)
            track_id = await self.run(self.db.upsert_track, merged.to_row(), True)
            return track_id, merged
        track_id = await self.run(self.db.upsert_track, play.track.to_row(), False)
        return track_id, play.track

    async def cached_duration_ms(self, play: RecentPlay) -> int | None:
        """Duración de una pista (para la anterior): primero caché y luego Last.fm."""
        tid = await self.run(self.db.upsert_track, play.track.to_row(), False)
        row = await self.run(self.db.get_track, tid)
        if row and row.get("duration_ms"):
            return row["duration_ms"]
        try:
            info = await self.lastfm.track_info(play.track.artist, play.track.title)
        except LastFmError:
            return None
        await self.run(self.db.upsert_track, info.to_row(), True)
        return info.duration_ms

    async def gif_for(self, track_id: int, track: Track) -> str | None:
        if not self.giphy.enabled:
            return None
        row = await self.run(self.db.get_track, track_id)
        if row and row.get("gif_checked_at") and time.time() - row["gif_checked_at"] < GIF_TTL:
            return row.get("gif_url")
        url = await self.giphy.find(track.artist, track.title)
        await self.run(self.db.set_track_gif, track_id, url)
        return url

    async def lyrics_for(self, track_id: int, track: Track) -> LyricsResult:
        cached = await self.run(self.db.get_lyrics_cache, track_id)
        if cached:
            fresh = cached["status"] != "missing" or (
                time.time() - cached["fetched_at"] < self.cfg.lyrics_missing_ttl_hours * 3600)
            if fresh:
                return LyricsResult(cached["status"], cached["synced"], cached["plain"])
        try:
            lyr: Lyrics | None = await self.lrclib.find(
                track.artist, track.title, track.album,
                track.duration_ms / 1000 if track.duration_ms else None)
        except Exception as exc:  # red caída / LRCLIB 5xx: no se cachea
            log.warning("LRCLIB falló: %s", exc)
            return LyricsResult("error")
        if lyr is None:
            await self.run(self.db.set_lyrics_cache, track_id, "missing", None, None, None)
            return LyricsResult("missing")
        status = "instrumental" if (lyr.instrumental and not lyr.synced and not lyr.plain) else "found"
        await self.run(self.db.set_lyrics_cache, track_id, status, lyr.id, lyr.synced, lyr.plain)
        return LyricsResult(status, lyr.synced, lyr.plain)


def account_label(acct: Account) -> str:
    return acct.lastfm_name
