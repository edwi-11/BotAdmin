"""Persistencia SQLite. Nada se borra al desvincular cuentas o cambiar de canción."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
    tg_id INTEGER PRIMARY KEY,
    first_name TEXT, last_name TEXT, username TEXT,
    created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS lastfm_accounts(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tg_id INTEGER NOT NULL REFERENCES users(tg_id),
    lastfm_name TEXT NOT NULL,
    session_key TEXT,
    profile_url TEXT,
    linked_at INTEGER NOT NULL,
    unlinked_at INTEGER,
    is_active INTEGER NOT NULL DEFAULT 1
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_active_account ON lastfm_accounts(tg_id) WHERE is_active = 1;
CREATE TABLE IF NOT EXISTS pending_links(
    token TEXT PRIMARY KEY, tg_id INTEGER NOT NULL, created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS tracks(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    artist TEXT NOT NULL, title TEXT NOT NULL,
    artist_key TEXT NOT NULL, title_key TEXT NOT NULL,
    album TEXT, url TEXT, artist_url TEXT, album_url TEXT, image_url TEXT,
    duration_ms INTEGER, mbid TEXT, listeners INTEGER, playcount INTEGER, tags TEXT,
    gif_url TEXT, gif_checked_at INTEGER,
    info_fetched_at INTEGER,
    created_at INTEGER NOT NULL,
    UNIQUE(artist_key, title_key)
);
CREATE TABLE IF NOT EXISTS listens(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tg_id INTEGER NOT NULL, lastfm_name TEXT NOT NULL,
    track_id INTEGER NOT NULL REFERENCES tracks(id),
    detected_at INTEGER NOT NULL, now_playing INTEGER NOT NULL, scrobble_uts INTEGER
);
CREATE INDEX IF NOT EXISTS ix_listens_user ON listens(tg_id, detected_at DESC);
CREATE TABLE IF NOT EXISTS track_state(
    tg_id INTEGER PRIMARY KEY,
    track_id INTEGER NOT NULL REFERENCES tracks(id),
    first_seen_at REAL NOT NULL,
    est_start_at REAL NOT NULL,
    est_source TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS lyrics_cache(
    track_id INTEGER PRIMARY KEY REFERENCES tracks(id),
    status TEXT NOT NULL,              -- found | instrumental | missing
    lrclib_id INTEGER, synced TEXT, plain TEXT,
    fetched_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS posts(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL, message_id INTEGER,
    tg_id INTEGER NOT NULL,
    track_id INTEGER NOT NULL REFERENCES tracks(id),
    lastfm_name TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    UNIQUE(chat_id, message_id)
);
CREATE TABLE IF NOT EXISTS fires(
    post_id INTEGER NOT NULL REFERENCES posts(id),
    tg_id INTEGER NOT NULL,
    track_id INTEGER NOT NULL REFERENCES tracks(id),
    created_at INTEGER NOT NULL,
    PRIMARY KEY(post_id, tg_id)
);
CREATE TABLE IF NOT EXISTS handled_commands(
    chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL, command TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    PRIMARY KEY(chat_id, message_id, command)
);
CREATE TABLE IF NOT EXISTS audio_cache(
    video_id TEXT PRIMARY KEY, file_id TEXT NOT NULL,
    title TEXT, performer TEXT, duration INTEGER, size_bytes INTEGER,
    created_at INTEGER NOT NULL
);
"""

TRACK_FIELDS = (
    "album", "url", "artist_url", "album_url", "image_url",
    "duration_ms", "mbid", "listeners", "playcount",
)


@dataclass(frozen=True)
class Account:
    id: int
    tg_id: int
    lastfm_name: str
    session_key: str | None
    profile_url: str | None
    linked_at: int


def key_of(text: str) -> str:
    return " ".join((text or "").casefold().split())


class Database:
    def __init__(self, path: str):
        if path != ":memory:":
            Path(path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.executescript(SCHEMA)

    # ------------------------------------------------------------------ util
    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    def _one(self, sql: str, params: tuple = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(sql, params).fetchone()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ----------------------------------------------------------------- users
    def upsert_user(self, tg_id: int, first_name: str | None, last_name: str | None,
                    username: str | None) -> None:
        now = int(time.time())
        with self._tx() as c:
            c.execute(
                """INSERT INTO users(tg_id, first_name, last_name, username, created_at, updated_at)
                   VALUES(?,?,?,?,?,?)
                   ON CONFLICT(tg_id) DO UPDATE SET first_name=excluded.first_name,
                     last_name=excluded.last_name, username=excluded.username,
                     updated_at=excluded.updated_at""",
                (tg_id, first_name, last_name, username, now, now),
            )

    # -------------------------------------------------------------- accounts
    def get_active_account(self, tg_id: int) -> Account | None:
        r = self._one(
            "SELECT * FROM lastfm_accounts WHERE tg_id=? AND is_active=1", (tg_id,))
        if not r:
            return None
        return Account(r["id"], r["tg_id"], r["lastfm_name"], r["session_key"],
                       r["profile_url"], r["linked_at"])

    def link_account(self, tg_id: int, lastfm_name: str, session_key: str,
                     profile_url: str | None) -> Account:
        """Vincula (o cambia) la cuenta. La anterior queda archivada, no se borra."""
        now = int(time.time())
        with self._tx() as c:
            c.execute(
                "UPDATE lastfm_accounts SET is_active=0, unlinked_at=?, session_key=NULL "
                "WHERE tg_id=? AND is_active=1", (now, tg_id))
            c.execute(
                "INSERT INTO lastfm_accounts(tg_id, lastfm_name, session_key, profile_url, linked_at) "
                "VALUES(?,?,?,?,?)", (tg_id, lastfm_name, session_key, profile_url, now))
        acct = self.get_active_account(tg_id)
        assert acct is not None
        return acct

    def unlink_account(self, tg_id: int) -> bool:
        """Desvincula: elimina la clave de sesión pero conserva historial y fuegos."""
        now = int(time.time())
        with self._tx() as c:
            cur = c.execute(
                "UPDATE lastfm_accounts SET is_active=0, unlinked_at=?, session_key=NULL "
                "WHERE tg_id=? AND is_active=1", (now, tg_id))
            c.execute("DELETE FROM track_state WHERE tg_id=?", (tg_id,))
            return cur.rowcount > 0

    # --------------------------------------------------------- pending links
    def create_pending_link(self, token: str, tg_id: int) -> None:
        now = int(time.time())
        with self._tx() as c:
            c.execute("DELETE FROM pending_links WHERE created_at < ?", (now - 3600,))
            c.execute("INSERT OR REPLACE INTO pending_links(token, tg_id, created_at) VALUES(?,?,?)",
                      (token, tg_id, now))

    def get_pending_link(self, token: str) -> int | None:
        r = self._one("SELECT tg_id, created_at FROM pending_links WHERE token=?", (token,))
        if not r or r["created_at"] < int(time.time()) - 3600:
            return None
        return int(r["tg_id"])

    def delete_pending_link(self, token: str) -> None:
        with self._tx() as c:
            c.execute("DELETE FROM pending_links WHERE token=?", (token,))

    # ---------------------------------------------------------------- tracks
    def upsert_track(self, data: dict[str, Any], from_info: bool = False) -> int:
        """Inserta/actualiza la canción en caché. Los valores nulos no pisan los existentes."""
        now = int(time.time())
        artist, title = data["artist"], data["title"]
        ak, tk = key_of(artist), key_of(title)
        tags = json.dumps(data.get("tags") or [], ensure_ascii=False)
        vals = {f: data.get(f) for f in TRACK_FIELDS}
        with self._tx() as c:
            row = c.execute("SELECT id FROM tracks WHERE artist_key=? AND title_key=?",
                            (ak, tk)).fetchone()
            if row is None:
                cur = c.execute(
                    f"INSERT INTO tracks(artist,title,artist_key,title_key,{','.join(TRACK_FIELDS)},"
                    f"tags,info_fetched_at,created_at) VALUES(?,?,?,?,{','.join('?' * len(TRACK_FIELDS))},?,?,?)",
                    (artist, title, ak, tk, *vals.values(), tags,
                     now if from_info else None, now))
                return int(cur.lastrowid)
            sets = [f"{f}=COALESCE(?, {f})" for f in TRACK_FIELDS]
            params: list[Any] = [*vals.values()]
            if data.get("tags"):
                sets.append("tags=?")
                params.append(tags)
            if from_info:
                sets.append("info_fetched_at=?")
                params.append(now)
            c.execute(f"UPDATE tracks SET {', '.join(sets)} WHERE id=?", (*params, row["id"]))
            return int(row["id"])

    def get_track(self, track_id: int) -> dict[str, Any] | None:
        r = self._one("SELECT * FROM tracks WHERE id=?", (track_id,))
        if not r:
            return None
        d = dict(r)
        d["tags"] = json.loads(d["tags"]) if d.get("tags") else []
        return d

    def set_track_gif(self, track_id: int, gif_url: str | None) -> None:
        with self._tx() as c:
            c.execute("UPDATE tracks SET gif_url=?, gif_checked_at=? WHERE id=?",
                      (gif_url, int(time.time()), track_id))

    def record_listen(self, tg_id: int, lastfm_name: str, track_id: int, now_playing: bool,
                      scrobble_uts: int | None, dedupe_seconds: int = 600) -> bool:
        """Guarda la detección en el historial (evita duplicados consecutivos)."""
        now = int(time.time())
        with self._tx() as c:
            last = c.execute(
                "SELECT track_id, detected_at FROM listens WHERE tg_id=? ORDER BY id DESC LIMIT 1",
                (tg_id,)).fetchone()
            if last and last["track_id"] == track_id and now - last["detected_at"] < dedupe_seconds:
                return False
            c.execute(
                "INSERT INTO listens(tg_id,lastfm_name,track_id,detected_at,now_playing,scrobble_uts) "
                "VALUES(?,?,?,?,?,?)",
                (tg_id, lastfm_name, track_id, now, int(now_playing), scrobble_uts))
            return True

    # ------------------------------------------------------- progress state
    def get_track_state(self, tg_id: int) -> dict[str, Any] | None:
        r = self._one("SELECT * FROM track_state WHERE tg_id=?", (tg_id,))
        return dict(r) if r else None

    def set_track_state(self, tg_id: int, track_id: int, first_seen_at: float,
                        est_start_at: float, est_source: str) -> None:
        with self._tx() as c:
            c.execute(
                """INSERT INTO track_state(tg_id,track_id,first_seen_at,est_start_at,est_source,updated_at)
                   VALUES(?,?,?,?,?,?)
                   ON CONFLICT(tg_id) DO UPDATE SET track_id=excluded.track_id,
                     first_seen_at=excluded.first_seen_at, est_start_at=excluded.est_start_at,
                     est_source=excluded.est_source, updated_at=excluded.updated_at""",
                (tg_id, track_id, first_seen_at, est_start_at, est_source, int(time.time())))

    # ---------------------------------------------------------------- lyrics
    def get_lyrics_cache(self, track_id: int) -> dict[str, Any] | None:
        r = self._one("SELECT * FROM lyrics_cache WHERE track_id=?", (track_id,))
        return dict(r) if r else None

    def set_lyrics_cache(self, track_id: int, status: str, lrclib_id: int | None,
                         synced: str | None, plain: str | None) -> None:
        with self._tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO lyrics_cache(track_id,status,lrclib_id,synced,plain,fetched_at) "
                "VALUES(?,?,?,?,?,?)",
                (track_id, status, lrclib_id, synced, plain, int(time.time())))

    # ----------------------------------------------------------------- posts
    def create_post(self, chat_id: int, tg_id: int, track_id: int, lastfm_name: str) -> int:
        with self._tx() as c:
            cur = c.execute(
                "INSERT INTO posts(chat_id,tg_id,track_id,lastfm_name,created_at) VALUES(?,?,?,?,?)",
                (chat_id, tg_id, track_id, lastfm_name, int(time.time())))
            return int(cur.lastrowid)

    def set_post_message(self, post_id: int, message_id: int) -> None:
        with self._tx() as c:
            c.execute("UPDATE posts SET message_id=? WHERE id=?", (message_id, post_id))

    def get_post(self, post_id: int) -> dict[str, Any] | None:
        r = self._one("SELECT * FROM posts WHERE id=?", (post_id,))
        return dict(r) if r else None

    # ----------------------------------------------------------------- fires
    def add_fire(self, post_id: int, tg_id: int) -> tuple[bool, int] | None:
        """Registra un 🔥. Devuelve (añadido, total) o None si la publicación no existe."""
        with self._tx() as c:
            post = c.execute("SELECT track_id FROM posts WHERE id=?", (post_id,)).fetchone()
            if post is None:
                return None
            cur = c.execute(
                "INSERT OR IGNORE INTO fires(post_id,tg_id,track_id,created_at) VALUES(?,?,?,?)",
                (post_id, tg_id, post["track_id"], int(time.time())))
            total = c.execute("SELECT COUNT(*) FROM fires WHERE post_id=?", (post_id,)).fetchone()[0]
            return cur.rowcount == 1, int(total)

    def count_fires(self, post_id: int) -> int:
        r = self._one("SELECT COUNT(*) AS n FROM fires WHERE post_id=?", (post_id,))
        return int(r["n"]) if r else 0

    # ---------------------------------------------------- command dedupe
    def claim_command(self, chat_id: int, message_id: int, command: str) -> bool:
        """True si es la primera vez que se procesa este mensaje/comando (evita duplicados)."""
        now = int(time.time())
        with self._tx() as c:
            c.execute("DELETE FROM handled_commands WHERE created_at < ?", (now - 86400,))
            cur = c.execute(
                "INSERT OR IGNORE INTO handled_commands(chat_id,message_id,command,created_at) "
                "VALUES(?,?,?,?)", (chat_id, message_id, command, now))
            return cur.rowcount == 1

    # ----------------------------------------------------------- audio cache
    def get_audio_cache(self, video_id: str) -> dict[str, Any] | None:
        r = self._one("SELECT * FROM audio_cache WHERE video_id=?", (video_id,))
        return dict(r) if r else None

    def set_audio_cache(self, video_id: str, file_id: str, title: str, performer: str,
                        duration: int, size_bytes: int) -> None:
        with self._tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO audio_cache(video_id,file_id,title,performer,duration,"
                "size_bytes,created_at) VALUES(?,?,?,?,?,?,?)",
                (video_id, file_id, title, performer, duration, size_bytes, int(time.time())))

    def delete_audio_cache(self, video_id: str) -> None:
        with self._tx() as c:
            c.execute("DELETE FROM audio_cache WHERE video_id=?", (video_id,))
