"""Material visual para CUR: GIF relacionado (Giphy, opcional) y, si no, portada oficial."""
from __future__ import annotations

import logging
import random
import re

from .http import Http

log = logging.getLogger(__name__)
GIPHY_SEARCH = "https://api.giphy.com/v1/gifs/search"


def _norm(s: str) -> str:
    return re.sub(r"[^\w]+", " ", s.casefold()).strip()


def is_relevant(artist: str, gif: dict) -> bool:
    """Acepta el GIF sólo si el nombre del artista aparece en su título/slug/usuario,
    para no mostrar GIFs aleatorios sin relación con la música."""
    haystack = _norm(" ".join(str(gif.get(k) or "") for k in ("title", "slug", "alt_text")))
    user = gif.get("user") or {}
    haystack += " " + _norm(str(user.get("display_name") or "") + " " + str(user.get("username") or ""))
    return bool(_norm(artist)) and _norm(artist) in haystack


def pick_media_url(gif: dict) -> str | None:
    images = gif.get("images") or {}
    for key in ("fixed_height", "downsized", "original"):
        item = images.get(key) or {}
        url = item.get("mp4") or item.get("url")
        if url:
            return url
    return None


class Giphy:
    def __init__(self, http: Http, api_key: str):
        self._http = http
        self._key = api_key

    @property
    def enabled(self) -> bool:
        return bool(self._key)

    async def find(self, artist: str, title: str) -> str | None:
        if not self.enabled:
            return None
        import httpx

        for query in (f"{artist} {title}", artist):
            try:
                resp = await self._http.client.get(GIPHY_SEARCH, params={
                    "api_key": self._key, "q": query, "limit": 15, "rating": "pg-13"})
                resp.raise_for_status()
                items = resp.json().get("data") or []
            except (httpx.HTTPError, ValueError) as exc:
                log.warning("Giphy falló: %s", exc)
                return None
            relevant = [g for g in items if is_relevant(artist, g)]
            if relevant:
                return pick_media_url(random.choice(relevant[:5]))
        return None
