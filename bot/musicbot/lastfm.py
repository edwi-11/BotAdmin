"""Cliente de la API de Last.fm (única fuente para saber qué está sonando)."""
from __future__ import annotations

import asyncio
import hashlib
import logging
from dataclasses import dataclass, field
from typing import Any

from .http import Http

log = logging.getLogger(__name__)

API_URL = "https://ws.audioscrobbler.com/2.0/"
AUTH_URL = "https://www.last.fm/api/auth/"
PLACEHOLDER_IMAGE_HASH = "2a96cbd8b46e442fc41c2b86b821562f"  # estrella gris «sin imagen»
IMAGE_PREFERENCE = ("extralarge", "mega", "large", "medium", "small")
RETRYABLE_CODES = {8, 11, 16, 29}
NOT_CONFIGURED = -1  # código interno: faltan LASTFM_API_KEY / LASTFM_API_SECRET


class LastFmError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(f"Last.fm error {code}: {message}")
        self.code = code
        self.message = message

    def user_message(self) -> str:
        return {
            NOT_CONFIGURED: "Last.fm aún no está configurado en este bot. Avisa al administrador.",
            6: "No encontré esa cuenta o canción en Last.fm.",
            9: "Tu sesión de Last.fm ya no es válida. Usa /vincular para autorizar de nuevo.",
            14: "Aún no has autorizado el acceso en Last.fm. Abre el enlace, pulsa «Permitir» y vuelve a intentarlo.",
            15: "El enlace de autorización caducó. Usa /vincular para generar uno nuevo.",
            4: "Last.fm rechazó la autorización. Usa /vincular para intentarlo de nuevo.",
            17: "Tu perfil oculta la actividad reciente. Vuelve a vincular la cuenta o desactiva "
                "«Ocultar información de escucha reciente» en los ajustes de privacidad de Last.fm.",
            29: "Last.fm está limitando las peticiones. Prueba otra vez en unos segundos.",
        }.get(self.code, "Last.fm no respondió correctamente. Inténtalo de nuevo en un momento.")


@dataclass
class Track:
    artist: str
    title: str
    album: str | None = None
    url: str | None = None
    artist_url: str | None = None
    album_url: str | None = None
    image_url: str | None = None
    duration_ms: int | None = None
    mbid: str | None = None
    listeners: int | None = None
    playcount: int | None = None
    userplaycount: int | None = None
    tags: list[str] = field(default_factory=list)

    def to_row(self) -> dict[str, Any]:
        return {
            "artist": self.artist, "title": self.title, "album": self.album, "url": self.url,
            "artist_url": self.artist_url, "album_url": self.album_url,
            "image_url": self.image_url, "duration_ms": self.duration_ms, "mbid": self.mbid,
            "listeners": self.listeners, "playcount": self.playcount, "tags": self.tags,
        }

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> "Track":
        return cls(
            artist=row["artist"], title=row["title"], album=row.get("album"),
            url=row.get("url"), artist_url=row.get("artist_url"), album_url=row.get("album_url"),
            image_url=row.get("image_url"), duration_ms=row.get("duration_ms"),
            mbid=row.get("mbid"), listeners=row.get("listeners"), playcount=row.get("playcount"),
            tags=list(row.get("tags") or []),
        )


@dataclass
class RecentPlay:
    track: Track
    now_playing: bool
    uts: int | None  # momento del scrobble (inicio de la reproducción) si no es «now playing»


# ----------------------------------------------------------------- utilidades puras
def sign_params(params: dict[str, Any], secret: str) -> str:
    """api_sig = md5(clave1valor1clave2valor2...secreto) con claves ordenadas.
    `format` y `callback` no entran en la firma."""
    base = "".join(
        f"{k}{params[k]}" for k in sorted(params) if k not in ("format", "callback")
    )
    return hashlib.md5((base + secret).encode("utf-8")).hexdigest()


def best_image(images: Any) -> str | None:
    if not isinstance(images, list):
        return None
    by_size = {i.get("size"): (i.get("#text") or "") for i in images if isinstance(i, dict)}
    for size in IMAGE_PREFERENCE:
        url = by_size.get(size)
        if url and PLACEHOLDER_IMAGE_HASH not in url:
            return url
    return None


def _int(value: Any) -> int | None:
    try:
        v = int(value)
    except (TypeError, ValueError):
        return None
    return v


def _text(value: Any) -> str | None:
    if isinstance(value, dict):
        value = value.get("#text") or value.get("name")
    value = (value or "").strip() if isinstance(value, str) else None
    return value or None


def parse_recent_track(raw: dict[str, Any]) -> RecentPlay:
    artist_raw = raw.get("artist")
    artist = _text(artist_raw) or "Desconocido"
    artist_url = artist_raw.get("url") if isinstance(artist_raw, dict) else None
    album_raw = raw.get("album")
    attr = raw.get("@attr") or {}
    date = raw.get("date") or {}
    track = Track(
        artist=artist,
        title=_text(raw.get("name")) or "Sin título",
        album=_text(album_raw),
        url=raw.get("url") or None,
        artist_url=artist_url or None,
        image_url=best_image(raw.get("image")),
        mbid=(raw.get("mbid") or None),
    )
    return RecentPlay(track=track, now_playing=str(attr.get("nowplaying", "")).lower() == "true",
                      uts=_int(date.get("uts")))


def parse_track_info(raw: dict[str, Any]) -> Track:
    artist_raw = raw.get("artist") or {}
    album_raw = raw.get("album") or {}
    toptags = (raw.get("toptags") or {}).get("tag") or []
    if isinstance(toptags, dict):
        toptags = [toptags]
    dur = _int(raw.get("duration"))
    return Track(
        artist=_text(artist_raw) or "Desconocido",
        title=_text(raw.get("name")) or "Sin título",
        album=_text(album_raw.get("title")) if isinstance(album_raw, dict) else None,
        url=raw.get("url") or None,
        artist_url=artist_raw.get("url") if isinstance(artist_raw, dict) else None,
        album_url=album_raw.get("url") if isinstance(album_raw, dict) else None,
        image_url=best_image(album_raw.get("image")) if isinstance(album_raw, dict) else None,
        duration_ms=dur if dur and dur > 0 else None,
        mbid=raw.get("mbid") or None,
        listeners=_int(raw.get("listeners")),
        playcount=_int(raw.get("playcount")),
        userplaycount=_int(raw.get("userplaycount")),
        tags=[t["name"] for t in toptags if isinstance(t, dict) and t.get("name")][:5],
    )


# --------------------------------------------------------------------- cliente
class LastFm:
    def __init__(self, http: Http, api_key: str, api_secret: str):
        self._http = http
        self._key = api_key
        self._secret = api_secret

    @property
    def configured(self) -> bool:
        return bool(self._key and self._secret)

    async def _call(self, method: str, params: dict[str, Any] | None = None, *,
                    sk: str | None = None, signed: bool = False) -> dict[str, Any]:
        if not self.configured:
            raise LastFmError(NOT_CONFIGURED, "Faltan LASTFM_API_KEY / LASTFM_API_SECRET")

        import httpx

        p: dict[str, Any] = {"method": method, "api_key": self._key}
        for k, v in (params or {}).items():
            if v is not None:
                p[k] = v
        if sk:
            p["sk"] = sk
        if signed or sk:
            p["api_sig"] = sign_params(p, self._secret)
        p["format"] = "json"

        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                resp = await self._http.client.get(API_URL, params=p)
                if resp.status_code >= 500:
                    raise LastFmError(16, f"HTTP {resp.status_code}")
                data = resp.json()
                if isinstance(data, dict) and "error" in data:
                    raise LastFmError(int(data["error"]), str(data.get("message", "")))
                return data
            except LastFmError as exc:
                last_exc = exc
                if exc.code not in RETRYABLE_CODES or attempt == 2:
                    raise
            except (httpx.TransportError, ValueError) as exc:  # red caída o JSON inválido
                last_exc = exc
                if attempt == 2:
                    raise LastFmError(16, f"Error de red: {exc}") from exc
            await asyncio.sleep(0.7 * (attempt + 1))
        raise LastFmError(16, str(last_exc))

    # -- autorización web (sin contraseñas) --
    async def get_token(self) -> str:
        data = await self._call("auth.getToken", signed=True)
        return data["token"]

    def auth_url(self, token: str) -> str:
        return f"{AUTH_URL}?api_key={self._key}&token={token}"

    async def get_session(self, token: str) -> tuple[str, str]:
        data = await self._call("auth.getSession", {"token": token}, signed=True)
        s = data["session"]
        return s["name"], s["key"]

    async def user_profile_url(self, username: str) -> str | None:
        try:
            data = await self._call("user.getInfo", {"user": username})
            return (data.get("user") or {}).get("url") or None
        except LastFmError:
            return None

    # -- lectura --
    async def recent(self, username: str, sk: str | None, limit: int = 2) -> list[RecentPlay]:
        data = await self._call(
            "user.getRecentTracks",
            {"user": username, "limit": limit, "extended": 1}, sk=sk)
        tracks = (data.get("recenttracks") or {}).get("track") or []
        if isinstance(tracks, dict):
            tracks = [tracks]
        return [parse_recent_track(t) for t in tracks if isinstance(t, dict)]

    async def now_playing(self, username: str, sk: str | None
                          ) -> tuple[RecentPlay | None, RecentPlay | None]:
        """(reproduciendo ahora o None, pista anterior ya scrobbleada o None)."""
        plays = await self.recent(username, sk, limit=2)
        if not plays or not plays[0].now_playing:
            return None, None
        previous = next((p for p in plays[1:] if not p.now_playing and p.uts), None)
        return plays[0], previous

    async def track_info(self, artist: str, title: str, username: str | None = None) -> Track:
        data = await self._call(
            "track.getInfo",
            {"artist": artist, "track": title, "autocorrect": 1, "username": username})
        return parse_track_info(data["track"])
