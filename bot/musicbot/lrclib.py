"""Cliente de LRCLIB (fuente de letras). https://lrclib.net/docs"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from .http import Http

log = logging.getLogger(__name__)
BASE = "https://lrclib.net/api"


@dataclass
class Lyrics:
    id: int | None
    synced: str | None
    plain: str | None
    instrumental: bool
    duration: float | None


def _to_lyrics(d: dict[str, Any]) -> Lyrics:
    return Lyrics(
        id=d.get("id"),
        synced=(d.get("syncedLyrics") or None),
        plain=(d.get("plainLyrics") or None),
        instrumental=bool(d.get("instrumental")),
        duration=d.get("duration"),
    )


def pick_best(results: list[dict[str, Any]], duration_s: float | None) -> dict[str, Any] | None:
    """Prefiere letras sincronizadas y, entre ellas, la duración más cercana."""
    usable = [r for r in results if isinstance(r, dict)
              and (r.get("syncedLyrics") or r.get("plainLyrics") or r.get("instrumental"))]
    if not usable:
        return None

    def score(r: dict[str, Any]) -> tuple[int, float]:
        has_sync = 0 if r.get("syncedLyrics") else 1
        diff = abs((r.get("duration") or 0) - duration_s) if duration_s and r.get("duration") else 9999.0
        return has_sync, diff

    return min(usable, key=score)


class LrcLib:
    def __init__(self, http: Http):
        self._http = http

    async def _get(self, path: str, params: dict[str, Any]):
        import httpx

        try:
            resp = await self._http.client.get(f"{BASE}/{path}", params=params)
        except httpx.TransportError as exc:
            log.warning("LRCLIB sin conexión: %s", exc)
            raise
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.json()

    async def find(self, artist: str, title: str, album: str | None,
                   duration_s: float | None) -> Lyrics | None:
        """None = no encontrada. Lanza excepción de red si LRCLIB no responde."""
        params: dict[str, Any] = {"artist_name": artist, "track_name": title}
        if album:
            params["album_name"] = album
        if duration_s:
            params["duration"] = int(round(duration_s))

        # 1) coincidencia exacta (con álbum y duración), 2) sin ellos, 3) búsqueda.
        data = None
        if album or duration_s:
            data = await self._get("get", params)
        if not data:
            data = await self._get("get", {"artist_name": artist, "track_name": title})
        if data and (data.get("syncedLyrics") or data.get("plainLyrics") or data.get("instrumental")):
            return _to_lyrics(data)

        results = await self._get("search", {"artist_name": artist, "track_name": title})
        best = pick_best(results or [], duration_s)
        return _to_lyrics(best) if best else None
