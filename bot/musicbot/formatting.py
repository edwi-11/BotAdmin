"""Construcción de mensajes HTML para Telegram (diseño consistente)."""
from __future__ import annotations

import html

from .lastfm import Track
from .progress import SOURCE_LABELS

MAX_CAPTION = 1024


def esc(text: str | None) -> str:
    return html.escape(text or "", quote=False)


def link(text: str, url: str | None) -> str:
    if not url:
        return esc(text)
    return f'<a href="{html.escape(url, quote=True)}">{esc(text)}</a>'


def user_mention(user_id: int, name: str) -> str:
    """Enlace directo al perfil de Telegram del usuario."""
    return link(name or "Usuario", f"tg://user?id={user_id}")


def display_name(first_name: str | None, last_name: str | None, username: str | None) -> str:
    full = " ".join(p for p in (first_name, last_name) if p).strip()
    return full or (f"@{username}" if username else "Usuario")


def fmt_time(seconds: float | int | None) -> str:
    if seconds is None:
        return "?:??"
    s = int(max(0, seconds))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def fire_label(count: int) -> str:
    return f"🔥 {count}"


def _short(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def track_line(track: Track) -> str:
    return f"🎵 {link(_short(track.title, 120), track.url)}"


def cur_caption(user_html: str, track: Track) -> str:
    lines = [f"{user_html} está escuchando", "", track_line(track),
             f"🎤 {link(_short(track.artist, 100), track.artist_url)}"]
    if track.album:
        lines.append(f"💿 {link(_short(track.album, 100), track.album_url)}")
    meta = []
    if track.duration_ms:
        meta.append(f"⏱ {fmt_time(track.duration_ms / 1000)}")
    if track.userplaycount is not None:
        meta.append(f"🎧 {track.userplaycount:,} tuyas".replace(",", "."))
    if track.listeners:
        meta.append(f"👥 {track.listeners:,}".replace(",", "."))
    if meta:
        lines.append("  ·  ".join(meta))
    if track.tags:
        lines.append("🏷 " + ", ".join(esc(_short(t, 24)) for t in track.tags[:3]))
    return "\n".join(lines)[:MAX_CAPTION]


def no_music_text(user_html: str) -> str:
    return (f"{user_html}\n\n🔇 No encontré música reproduciéndose en tu cuenta de Last.fm.\n"
            "Comprueba que tu aplicación esté haciendo scrobble y vuelve a intentarlo.")


def not_linked_text(user_html: str) -> str:
    return (f"{user_html}\n\n🔗 Aún no tienes una cuenta de Last.fm vinculada.\n"
            "Pulsa el botón de abajo (o usa /vincular en privado) para autorizarla; "
            "no se te pedirá ninguna contraseña.")


def _lyrics_header(user_html: str, track: Track) -> str:
    return (f"{user_html}\n\n{track_line(track)}\n"
            f"🎤 {link(_short(track.artist, 100), track.artist_url)}")


def ly_synced(user_html: str, track: Track, win: list[tuple[str, bool]], elapsed_s: float,
              source: str, started: bool) -> str:
    rows = []
    for text, current in win:
        rows.append(f"▶ <b>{esc(text)}</b>" if current else f"   {esc(text)}")
    body = "\n".join(rows)
    dur = f" de {fmt_time(track.duration_ms / 1000)}" if track.duration_ms else ""
    pos = f"⏱ ≈ {fmt_time(elapsed_s)}{dur}" if started else "⏱ La letra aún no ha empezado (≈ intro)"
    note = SOURCE_LABELS.get(source, "")
    return (f"{_lyrics_header(user_html, track)}\n\n<blockquote>{body}</blockquote>\n\n"
            f"{pos} (estimado)\n"
            f"<i>ℹ️ Last.fm no informa la posición exacta: la línea resaltada es aproximada"
            f"{' (' + esc(note) + ')' if note else ''}.</i>")


def ly_plain(user_html: str, track: Track, plain: str, max_chars: int = 2800) -> str:
    text = plain.strip()
    truncated = len(text) > max_chars
    if truncated:
        text = text[:max_chars].rsplit("\n", 1)[0] + "\n…"
    return (f"{_lyrics_header(user_html, track)}\n\n"
            f"<blockquote expandable>{esc(text)}</blockquote>\n\n"
            "<i>ℹ️ Letra sin sincronizar: no hay marcas de tiempo disponibles.</i>"
            + ("\n<i>Letra recortada por el límite de Telegram.</i>" if truncated else ""))


def ly_notice(user_html: str, track: Track, message: str) -> str:
    return f"{_lyrics_header(user_html, track)}\n\n{message}"
