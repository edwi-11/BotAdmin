import hashlib
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from musicbot import formatting as fm  # noqa: E402
from musicbot.config import ConfigError, load_config  # noqa: E402
from musicbot.db import Database  # noqa: E402
from musicbot.images import is_relevant, pick_media_url  # noqa: E402
from musicbot.lastfm import (PLACEHOLDER_IMAGE_HASH, Track, best_image,  # noqa: E402
                             parse_recent_track, parse_track_info, sign_params)
from musicbot.lrc import current_index, parse_lrc, window  # noqa: E402
from musicbot.lrclib import pick_best  # noqa: E402
from musicbot.progress import elapsed_seconds, estimate_start  # noqa: E402
from musicbot.youtube import parse_entries, split_artist_title  # noqa: E402

LRC = """[ar: Alguien]
[ti: Tema]
[00:10.00] Primera
[00:15.50] Segunda
[00:20.000]
[00:25.5][01:00.00] Estribillo
[02:00] Final
"""


class LrcTests(unittest.TestCase):
    def test_parse(self):
        lines = parse_lrc(LRC)
        self.assertEqual(lines[0], (10_000, "Primera"))
        self.assertEqual(lines[1], (15_500, "Segunda"))
        self.assertEqual(lines[2], (20_000, ""))
        self.assertEqual([t for t, _ in lines if _ == "Estribillo"], [25_500, 60_000])
        self.assertEqual(lines[-1], (120_000, "Final"))
        self.assertEqual(len(lines), 6)

    def test_offset(self):
        lines = parse_lrc("[offset:+500]\n[00:10.00]a")
        self.assertEqual(lines, [(9_500, "a")])

    def test_index_and_window(self):
        lines = parse_lrc(LRC)
        self.assertEqual(current_index(lines, 5_000), -1)
        self.assertEqual(current_index(lines, 10_000), 0)
        self.assertEqual(current_index(lines, 16_000), 1)
        self.assertEqual(current_index(lines, 999_000), len(lines) - 1)
        w = window(lines, 1)
        self.assertEqual(len(w), 4)
        self.assertEqual([c for _, c in w], [False, True, False, False])
        self.assertEqual(w[0][0], "Primera")
        self.assertEqual(w[2][0], "♪")  # línea vacía → nota musical
        last = window(lines, len(lines) - 1)
        self.assertEqual(len(last), 4)
        self.assertTrue(last[-1][1])
        before = window(lines, -1)
        self.assertTrue(all(not c for _, c in before))
        self.assertEqual(window([], 0), [])


class ProgressTests(unittest.TestCase):
    def test_from_previous_scrobble(self):
        now = 10_000
        start, src = estimate_start(now, cur_duration_ms=200_000, prev_uts=9_700,
                                    prev_duration_ms=240_000 // 4 * 1, stored_start=None)
        # prev empezó en 9700 y dura 60 s → actual empezó en 9760, han pasado 240 s > 230 límite
        self.assertEqual(src, "ahora")
        start, src = estimate_start(now, cur_duration_ms=300_000, prev_uts=9_700,
                                    prev_duration_ms=60_000, stored_start=None)
        self.assertEqual((start, src), (9_760, "scrobble_previo"))
        self.assertEqual(elapsed_seconds(now, start, 300_000), 240)

    def test_stored_and_fallback(self):
        now = 5_000
        self.assertEqual(estimate_start(now, cur_duration_ms=200_000, prev_uts=None,
                                        prev_duration_ms=None, stored_start=4_900),
                         (4_900, "deteccion_previa"))
        # estado viejo (otra reproducción) → se descarta
        self.assertEqual(estimate_start(now, cur_duration_ms=100_000, prev_uts=None,
                                        prev_duration_ms=None, stored_start=1_000),
                         (now, "ahora"))

    def test_elapsed_clamped(self):
        self.assertEqual(elapsed_seconds(1000, 0, 200_000), 200)
        self.assertEqual(elapsed_seconds(0, 10, None), 0)


class LastFmTests(unittest.TestCase):
    def test_sign(self):
        params = {"method": "auth.getSession", "api_key": "K", "token": "T", "format": "json"}
        expected = hashlib.md5(b"api_keyKmethodauth.getSessiontokenTSECRET").hexdigest()
        self.assertEqual(sign_params(params, "SECRET"), expected)

    def test_unicode_sign(self):
        self.assertEqual(sign_params({"a": "ñ"}, "s"), hashlib.md5("añs".encode()).hexdigest())

    def test_parse_recent(self):
        raw = {"name": "Song", "url": "https://www.last.fm/music/A/_/Song", "mbid": "",
               "artist": {"name": "A", "url": "https://www.last.fm/music/A", "image": []},
               "album": {"#text": "Alb", "mbid": ""},
               "image": [{"size": "small", "#text": "s.jpg"},
                         {"size": "extralarge", "#text": "https://x/300x300/abc.png"}],
               "@attr": {"nowplaying": "true"}}
        p = parse_recent_track(raw)
        self.assertTrue(p.now_playing)
        self.assertIsNone(p.uts)
        self.assertEqual((p.track.artist, p.track.album), ("A", "Alb"))
        self.assertEqual(p.track.artist_url, "https://www.last.fm/music/A")
        self.assertEqual(p.track.image_url, "https://x/300x300/abc.png")

    def test_parse_recent_non_extended_and_date(self):
        raw = {"name": "S", "artist": {"#text": "B"}, "album": {"#text": ""},
               "date": {"uts": "1700000000"}, "image": []}
        p = parse_recent_track(raw)
        self.assertFalse(p.now_playing)
        self.assertEqual(p.uts, 1_700_000_000)
        self.assertEqual(p.track.artist, "B")
        self.assertIsNone(p.track.album)

    def test_placeholder_image_ignored(self):
        imgs = [{"size": "extralarge", "#text": f"https://x/{PLACEHOLDER_IMAGE_HASH}.png"}]
        self.assertIsNone(best_image(imgs))

    def test_parse_info(self):
        raw = {"name": "T", "url": "u", "duration": "215000", "listeners": "10", "playcount": "99",
               "userplaycount": "3", "artist": {"name": "A", "url": "au"},
               "album": {"title": "Al", "url": "alu", "image": [{"size": "large", "#text": "i.png"}]},
               "toptags": {"tag": [{"name": "rock"}, {"name": "pop"}]}}
        t = parse_track_info(raw)
        self.assertEqual((t.duration_ms, t.userplaycount, t.album_url), (215000, 3, "alu"))
        self.assertEqual(t.tags, ["rock", "pop"])
        self.assertEqual(t.image_url, "i.png")


class DbTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "t.sqlite3")
        self.db = Database(self.path)
        self.db.upsert_user(1, "Ana", None, "ana")
        self.db.upsert_user(2, "Beto", None, None)

    def tearDown(self):
        self.db.close()
        self.dir.cleanup()

    def _track(self, title="Song"):
        return self.db.upsert_track({"artist": "Artist", "title": title, "album": None,
                                     "duration_ms": 1000}, False)

    def test_fires_unique_and_persistent(self):
        tid = self._track()
        post = self.db.create_post(10, 1, tid, "ana_fm")
        self.db.set_post_message(post, 55)
        self.assertEqual(self.db.add_fire(post, 2), (True, 1))
        self.assertEqual(self.db.add_fire(post, 2), (False, 1))  # mismo usuario: no suma
        self.assertEqual(self.db.add_fire(post, 1), (True, 2))
        self.assertIsNone(self.db.add_fire(9999, 1))
        self.db.close()
        self.db = Database(self.path)  # «reinicio» del bot
        self.assertEqual(self.db.count_fires(post), 2)
        self.assertEqual(self.db.add_fire(post, 2), (False, 2))

    def test_fires_are_per_post(self):
        tid = self._track()
        p1 = self.db.create_post(10, 1, tid, "x")
        p2 = self.db.create_post(10, 1, tid, "x")
        self.db.add_fire(p1, 2)
        self.assertEqual(self.db.add_fire(p2, 2), (True, 1))

    def test_unlink_keeps_history(self):
        tid = self._track()
        self.db.link_account(1, "ana_fm", "sk1", "http://p")
        post = self.db.create_post(10, 1, tid, "ana_fm")
        self.db.add_fire(post, 2)
        self.db.record_listen(1, "ana_fm", tid, True, None)
        self.assertTrue(self.db.unlink_account(1))
        self.assertIsNone(self.db.get_active_account(1))
        self.assertEqual(self.db.count_fires(post), 1)
        n = self.db._one("SELECT COUNT(*) n FROM listens")["n"]
        self.assertEqual(n, 1)
        row = self.db._one("SELECT session_key, is_active FROM lastfm_accounts")
        self.assertIsNone(row["session_key"])  # la clave de sesión se elimina
        self.assertFalse(self.db.unlink_account(1))

    def test_change_account(self):
        self.db.link_account(1, "uno", "k1", None)
        a = self.db.link_account(1, "dos", "k2", None)
        self.assertEqual(a.lastfm_name, "dos")
        self.assertEqual(self.db._one("SELECT COUNT(*) n FROM lastfm_accounts")["n"], 2)
        self.assertEqual(self.db._one("SELECT COUNT(*) n FROM lastfm_accounts WHERE is_active=1")["n"], 1)

    def test_accounts_are_per_user(self):
        self.db.link_account(1, "a", "k1", None)
        self.db.link_account(2, "b", "k2", None)
        self.assertEqual(self.db.get_active_account(1).lastfm_name, "a")
        self.assertEqual(self.db.get_active_account(2).lastfm_name, "b")

    def test_track_upsert_keeps_existing(self):
        a = self.db.upsert_track({"artist": "X", "title": "Y", "album": "Alb", "tags": ["rock"]}, True)
        b = self.db.upsert_track({"artist": "x", "title": "y ", "album": None, "duration_ms": 5}, False)
        self.assertEqual(a, b)
        row = self.db.get_track(a)
        self.assertEqual((row["album"], row["duration_ms"], row["tags"]), ("Alb", 5, ["rock"]))
        self.assertIsNotNone(row["info_fetched_at"])

    def test_claim_command_dedupes(self):
        self.assertTrue(self.db.claim_command(1, 2, "cur"))
        self.assertFalse(self.db.claim_command(1, 2, "cur"))
        self.assertTrue(self.db.claim_command(1, 2, "ly"))

    def test_pending_link_and_caches(self):
        self.db.create_pending_link("tok", 1)
        self.assertEqual(self.db.get_pending_link("tok"), 1)
        self.db.delete_pending_link("tok")
        self.assertIsNone(self.db.get_pending_link("tok"))
        tid = self._track()
        self.db.set_lyrics_cache(tid, "found", 7, "[00:01.00]a", "a")
        self.assertEqual(self.db.get_lyrics_cache(tid)["lrclib_id"], 7)
        self.db.set_audio_cache("abcdefghijk", "FID", "t", "p", 10, 99)
        self.assertEqual(self.db.get_audio_cache("abcdefghijk")["file_id"], "FID")
        self.db.set_track_state(1, tid, 1.0, 2.0, "ahora")
        self.assertEqual(self.db.get_track_state(1)["est_start_at"], 2.0)

    def test_listen_dedupe(self):
        tid = self._track()
        self.assertTrue(self.db.record_listen(1, "a", tid, True, None))
        self.assertFalse(self.db.record_listen(1, "a", tid, True, None))
        tid2 = self._track("Otra")
        self.assertTrue(self.db.record_listen(1, "a", tid2, True, None))


class FormattingTests(unittest.TestCase):
    def test_mention_and_escape(self):
        self.assertEqual(fm.user_mention(5, "A<b>"), '<a href="tg://user?id=5">A&lt;b&gt;</a>')
        self.assertEqual(fm.link("x", None), "x")
        self.assertIn('href="https://a/?q=1&amp;r=2"', fm.link("x", "https://a/?q=1&r=2"))

    def test_time_and_fire(self):
        self.assertEqual(fm.fmt_time(65), "1:05")
        self.assertEqual(fm.fmt_time(3725), "1:02:05")
        self.assertEqual(fm.fire_label(3), "🔥 3")

    def test_caption(self):
        t = Track(artist="Art", title="Tit", album="Alb", url="https://u", artist_url="https://a",
                  album_url="https://al", duration_ms=185000, userplaycount=1234, listeners=1000, tags=["rock"])
        c = fm.cur_caption(fm.user_mention(1, "Ana"), t)
        self.assertTrue(c.startswith('<a href="tg://user?id=1">Ana</a>'))
        for part in ('href="https://u">Tit', 'href="https://a">Art', 'href="https://al">Alb', "3:05"):
            self.assertIn(part, c)
        self.assertLessEqual(len(c), 1024)

    def test_caption_without_links_does_not_invent_them(self):
        c = fm.cur_caption("U", Track(artist="A", title="T"))
        self.assertNotIn("href=\"http", c)

    def test_ly_messages(self):
        t = Track(artist="A", title="T", url="https://u", duration_ms=200000)
        s = fm.ly_synced("U", t, [("uno", False), ("dos", True)], 65, "scrobble_previo", True)
        self.assertIn("▶ <b>dos</b>", s)
        self.assertIn("estimado", s)
        self.assertIn("aproximada", s)
        p = fm.ly_plain("U", t, "linea\n" * 2000)
        self.assertLessEqual(len(p), 4096)
        self.assertIn("sin sincronizar", p)
        self.assertNotIn("▶", p)


class MiscTests(unittest.TestCase):
    def test_split_artist_title(self):
        self.assertEqual(split_artist_title("Queen - Bohemian Rhapsody (Official Video)", "QueenVEVO"),
                         ("Queen", "Bohemian Rhapsody"))
        self.assertEqual(split_artist_title("Mi canción", "Canal - Topic"), ("Canal", "Mi canción"))

    def test_parse_entries(self):
        hits = parse_entries([
            {"id": "dQw4w9WgXcQ", "title": "T", "channel": "C", "duration": 213},
            {"id": "short", "title": "bad id", "duration": 5},
            {"id": "aaaaaaaaaaa", "title": "live", "duration": 5, "live_status": "is_live"},
            {"id": "bbbbbbbbbbb", "title": "nodur"},
        ])
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].url, "https://www.youtube.com/watch?v=dQw4w9WgXcQ")

    def test_giphy_relevance(self):
        gif = {"title": "Daft Punk dancing GIF", "slug": "daft-punk-123", "images": {
            "fixed_height": {"mp4": "https://m/p.mp4"}}}
        self.assertTrue(is_relevant("Daft Punk", gif))
        self.assertFalse(is_relevant("Metallica", gif))
        self.assertEqual(pick_media_url(gif), "https://m/p.mp4")

    def test_lrclib_pick_best(self):
        res = [{"id": 1, "plainLyrics": "a", "duration": 200},
               {"id": 2, "syncedLyrics": "[00:01.00]a", "duration": 260},
               {"id": 3, "syncedLyrics": "[00:01.00]a", "duration": 201}]
        self.assertEqual(pick_best(res, 200)["id"], 3)
        self.assertIsNone(pick_best([{"id": 9}], 200))

    def test_config(self):
        with self.assertRaises(ConfigError):
            load_config(None, env={})
        cfg = load_config(None, env={"MUSIC_BOT_TOKEN": "t", "LASTFM_API_KEY": "k",
                                     "LASTFM_API_SECRET": "s", "AUDIO_ALLOWED_USER_IDS": "1, 2",
                                     "AUDIO_DOWNLOAD_ENABLED": "true"})
        self.assertTrue(cfg.audio_download_enabled)
        self.assertEqual(cfg.audio_allowed_user_ids, frozenset({1, 2}))
        self.assertFalse(load_config(None, env={"MUSIC_BOT_TOKEN": "t", "LASTFM_API_KEY": "k",
                                                "LASTFM_API_SECRET": "s"}).audio_download_enabled)
        with self.assertRaises(ConfigError):
            load_config(None, env={"MUSIC_BOT_TOKEN": "t", "LASTFM_API_KEY": "k",
                                   "LASTFM_API_SECRET": "s", "AUDIO_MAX_MB": "80"})


if __name__ == "__main__":
    unittest.main()
