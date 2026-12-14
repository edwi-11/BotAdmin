"""Búsqueda en YouTube (única fuente del buscador inline) mediante yt-dlp, sin API key."""
from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass

log = logging.getLogger(__name__)

VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_NOISE = re.compile(
    r"[\(\[]\s*(official|oficial|lyrics?|letra|audio|video|vídeo|hd|4k|mv|visuali[sz]er|"
    r"music video|videoclip)[^\)\]]*[\)\]]", re.I)
_SPLIT = re.compile(r"^\s*(.+?)\s+[-–—]\s+(.+?)\s*$")


@dataclass(frozen=True)
class VideoHit:
    id: str
    title: str
    channel: str
    duration: int  # segundos
    url: str
    thumbnail: str


def watch_url(video_id: str) -> str:
    return f"https://www.youtube.com/watch?v={video_id}"


def thumbnail_url(video_id: str) -> str:
    return f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"


def clean_channel(channel: str) -> str:
    channel = re.sub(r"\s*-\s*Topic$", "", channel or "", flags=re.I)
    channel = re.sub(r"\s*VEVO$", "", channel, flags=re.I)
    return channel.strip()


def split_artist_title(video_title: str, channel: str) -> tuple[str, str]:
    """(artista, título) a partir del título del video y el canal."""
    title = _NOISE.sub("", video_title or "").strip()
    title = re.sub(r"\s{2,}", " ", title)
    m = _SPLIT.match(title)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return clean_channel(channel) or "YouTube", title or (video_title or "Sin título")


def parse_entries(entries: list[dict]) -> list[VideoHit]:
    hits: list[VideoHit] = []
    for e in entries or []:
        if not isinstance(e, dict):
            continue
        vid = e.get("id") or ""
        if not VIDEO_ID_RE.match(vid):
            continue
        if e.get("live_status") in ("is_live", "is_upcoming"):
            continue
        duration = int(e.get("duration") or 0)
        if duration <= 0:
            continue
        hits.append(VideoHit(
            id=vid,
            title=(e.get("title") or "Sin título").strip(),
            channel=(e.get("channel") or e.get("uploader") or "YouTube").strip(),
            duration=duration,
            url=watch_url(vid),
            thumbnail=thumbnail_url(vid),
        ))
    return hits


class YouTube:
    CACHE_TTL = 600
    CACHE_MAX = 300

    def __init__(self, max_results: int = 10):
        self._max = max_results
        self._cache: dict[str, tuple[float, list[VideoHit]]] = {}

    def _search_sync(self, query: str, n: int) -> list[VideoHit]:
        import yt_dlp

        opts = {
            "quiet": True, "no_warnings": True, "extract_flat": True,
            "skip_download": True, "noplaylist": True, "socket_timeout": 15,
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"ytsearch{n}:{query}", download=False)
        return parse_entries((info or {}).get("entries") or [])

    async def search(self, query: str) -> list[VideoHit]:
        key = " ".join(query.casefold().split())
        now = time.monotonic()
        cached = self._cache.get(key)
        if cached and now - cached[0] < self.CACHE_TTL:
            return cached[1]
        hits = await asyncio.wait_for(
            asyncio.to_thread(self._search_sync, query, self._max), timeout=25)
        if len(self._cache) >= self.CACHE_MAX:
            self._cache.pop(next(iter(self._cache)))
        self._cache[key] = (now, hits)
        return hits
