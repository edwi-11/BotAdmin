"""Prueba del flujo de los handlers con un Telegram simulado (no requiere red ni python-telegram-bot).

Si python-telegram-bot está instalado se omite el simulador de clases y se usa la librería real
sólo para las importaciones; los objetos Message/Bot siguen siendo dobles de prueba.
"""
import asyncio
import os
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import AsyncMock, MagicMock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _install_stubs():
    try:
        import telegram  # noqa: F401
        return
    except ImportError:
        pass

    class Simple:
        def __init__(self, *a, **k):
            self.args = a
            self.__dict__.update(k)

    tg = types.ModuleType("telegram")
    for name in ("InlineKeyboardButton", "InlineKeyboardMarkup", "InlineQueryResultArticle",
                 "InputMediaAudio", "InputTextMessageContent", "LinkPreviewOptions", "Message",
                 "ReplyParameters", "Update", "User", "BotCommand"):
        setattr(tg, name, type(name, (Simple,), {}))
    const = types.ModuleType("telegram.constants")
    const.ChatType = types.SimpleNamespace(PRIVATE="private", GROUP="group")
    const.ParseMode = types.SimpleNamespace(HTML="HTML")
    err = types.ModuleType("telegram.error")
    err.TelegramError = type("TelegramError", (Exception,), {})
    for n in ("BadRequest", "Forbidden", "RetryAfter"):
        setattr(err, n, type(n, (err.TelegramError,), {}))
    ext = types.ModuleType("telegram.ext")
    ext.ContextTypes = types.SimpleNamespace(DEFAULT_TYPE=object)
    sys.modules.update({"telegram": tg, "telegram.constants": const,
                        "telegram.error": err, "telegram.ext": ext})


_install_stubs()

from musicbot.app import AppContext  # noqa: E402
from musicbot.audio import AudioResult  # noqa: E402
from musicbot.config import load_config  # noqa: E402
from musicbot.handlers import account, cur, inline, ly  # noqa: E402
from musicbot.lastfm import LastFmError, RecentPlay, Track  # noqa: E402
from musicbot.lrclib import Lyrics  # noqa: E402

LRC = "[00:00.00]uno\n[00:10.00]dos\n[00:20.00]tres\n[00:30.00]cuatro\n[00:40.00]cinco"


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def make_env(tmp, **extra):
    env = {"MUSIC_BOT_TOKEN": "t", "LASTFM_API_KEY": "k", "LASTFM_API_SECRET": "s",
           "MUSIC_DATABASE_PATH": os.path.join(tmp, "db.sqlite3"), "COMMAND_COOLDOWN_SECONDS": "0"}
    env.update(extra)
    return load_config(None, env=env)


class FakeUser:
    def __init__(self, uid, name="Ana"):
        self.id, self.first_name, self.last_name, self.username, self.is_bot = uid, name, None, None, False


class FakeChat:
    def __init__(self, type_="group"):
        self.type = type_


class FakeBot:
    username = "MiBot"

    def __init__(self):
        for n in ("send_message", "send_photo", "send_animation", "edit_message_media",
                  "edit_message_text", "send_audio"):
            setattr(self, n, AsyncMock(return_value=types.SimpleNamespace(message_id=900, audio=types.SimpleNamespace(file_id="FID"))))


class FakeMsg:
    def __init__(self, bot, mid=1, chat_type="group"):
        self.message_id, self.chat_id, self.chat = mid, -100, FakeChat(chat_type)
        self.is_topic_message, self.message_thread_id, self.text = False, None, "cur"
        self._bot = bot

    def get_bot(self):
        return self._bot


def make_update(user, msg):
    return types.SimpleNamespace(effective_message=msg, effective_user=user, callback_query=None)


def make_context(app, bot):
    return types.SimpleNamespace(application=types.SimpleNamespace(bot_data={"app": app}),
                                 bot=bot, args=[])


class HandlerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.app = AppContext(make_env(self.tmp.name))
        self.bot = FakeBot()
        self.ctx = make_context(self.app, self.bot)
        self.user = FakeUser(7)
        play = RecentPlay(Track("Daft Punk", "One More Time", "Discovery", "https://www.last.fm/t",
                                "https://www.last.fm/a", image_url="https://img/cover.png"), True, None)
        info = Track("Daft Punk", "One More Time", "Discovery", "https://www.last.fm/t",
                     "https://www.last.fm/a", "https://www.last.fm/al", "https://img/cover.png",
                     320000, userplaycount=12, tags=["electronic"])
        self.app.lastfm.now_playing = AsyncMock(return_value=(play, None))
        self.app.lastfm.track_info = AsyncMock(return_value=info)

    def tearDown(self):
        self.app.db.close()
        self.tmp.cleanup()

    def _msg(self, mid):
        return FakeMsg(self.bot, mid)

    def test_cur_not_linked(self):
        run(cur.run_cur(make_update(self.user, self._msg(1)), self.ctx))
        kw = self.bot.send_message.call_args.kwargs
        self.assertIn("vinculada", kw["text"])
        self.assertEqual(kw["reply_parameters"].message_id, 1)
        self.assertEqual(kw["reply_markup"].args[0][0][0].url, "https://t.me/MiBot?start=link")

    def test_cur_full_flow_reply_and_fires(self):
        self.app.db.upsert_user(7, "Ana", None, None)
        self.app.db.link_account(7, "ana_fm", "sk", None)
        msg = self._msg(42)
        run(cur.run_cur(make_update(self.user, msg), self.ctx))
        self.bot.send_photo.assert_awaited_once()
        kw = self.bot.send_photo.call_args.kwargs
        self.assertEqual(kw["photo"], "https://img/cover.png")
        self.assertEqual(kw["reply_parameters"].message_id, 42)  # responde al mensaje «cur»
        self.assertTrue(kw["caption"].startswith('<a href="tg://user?id=7">Ana</a>'))
        self.assertIn('href="https://www.last.fm/t">One More Time', kw["caption"])
        button = kw["reply_markup"].args[0][0][0]
        self.assertEqual(button.args[0], "🔥 0")
        self.assertEqual(button.callback_data, "fire:1")
        # mismo mensaje procesado otra vez → no duplica
        run(cur.run_cur(make_update(self.user, msg), self.ctx))
        self.bot.send_photo.assert_awaited_once()

        # 🔥: un usuario no puede sumar dos veces
        def press(uid):
            q = MagicMock()
            q.data, q.from_user = "fire:1", FakeUser(uid, "B")
            q.answer, q.edit_message_reply_markup = AsyncMock(), AsyncMock()
            q.message = object()
            run(cur.on_fire(types.SimpleNamespace(callback_query=q), self.ctx))
            return q
        q1 = press(8)
        self.assertEqual(q1.edit_message_reply_markup.call_args.kwargs["reply_markup"]
                         .args[0][0][0].args[0], "🔥 1")
        q2 = press(8)
        q2.edit_message_reply_markup.assert_not_awaited()
        self.assertEqual(self.app.db.count_fires(1), 1)
        press(9)
        self.assertEqual(self.app.db.count_fires(1), 2)

    def test_cur_photo_fails_falls_back_to_text(self):
        from telegram.error import TelegramError
        self.app.db.upsert_user(7, "Ana", None, None)
        self.app.db.link_account(7, "ana_fm", "sk", None)
        self.bot.send_photo.side_effect = TelegramError("bad url")
        run(cur.run_cur(make_update(self.user, self._msg(5)), self.ctx))
        self.assertIn("One More Time", self.bot.send_message.call_args.kwargs["text"])

    def test_cur_nothing_playing_and_lastfm_error(self):
        self.app.db.upsert_user(7, "Ana", None, None)
        self.app.db.link_account(7, "ana_fm", "sk", None)
        self.app.lastfm.now_playing = AsyncMock(return_value=(None, None))
        run(cur.run_cur(make_update(self.user, self._msg(3)), self.ctx))
        self.assertIn("No encontré música", self.bot.send_message.call_args.kwargs["text"])
        self.app.lastfm.now_playing = AsyncMock(side_effect=LastFmError(6, "x"))
        run(cur.run_cur(make_update(self.user, self._msg(4)), self.ctx))
        self.assertIn("⚠️", self.bot.send_message.call_args.kwargs["text"])

    def test_ly_synced_highlights_line(self):
        self.app.db.upsert_user(7, "Ana", None, None)
        self.app.db.link_account(7, "ana_fm", "sk", None)
        prev = RecentPlay(Track("X", "Prev"), False, int(time.time()) - 100)
        cur_play = self.app.lastfm.now_playing.return_value[0]
        self.app.lastfm.now_playing = AsyncMock(return_value=(cur_play, prev))
        self.app.cached_duration_ms = AsyncMock(return_value=75_000)  # empezó hace ≈25 s
        self.app.lrclib.find = AsyncMock(return_value=Lyrics(1, LRC, "plain", False, 320))
        run(ly.run_ly(make_update(self.user, self._msg(10)), self.ctx))
        text = self.bot.send_message.call_args.kwargs["text"]
        self.assertIn("▶ <b>tres</b>", text)
        self.assertIn("estimado", text)
        self.assertEqual(self.app.db.get_track_state(7)["est_source"], "scrobble_previo")

    def test_ly_plain_and_missing(self):
        self.app.db.upsert_user(7, "Ana", None, None)
        self.app.db.link_account(7, "ana_fm", "sk", None)
        self.app.lrclib.find = AsyncMock(return_value=Lyrics(2, None, "línea a\nlínea b", False, 320))
        run(ly.run_ly(make_update(self.user, self._msg(11)), self.ctx))
        text = self.bot.send_message.call_args.kwargs["text"]
        self.assertIn("línea a", text)
        self.assertNotIn("▶", text)
        self.assertIn("sin sincronizar", text)
        # caché: segunda llamada no vuelve a LRCLIB
        run(ly.run_ly(make_update(self.user, self._msg(12)), self.ctx))
        self.assertEqual(self.app.lrclib.find.await_count, 1)

    def test_ly_missing(self):
        self.app.db.upsert_user(7, "Ana", None, None)
        self.app.db.link_account(7, "ana_fm", "sk", None)
        self.app.lrclib.find = AsyncMock(return_value=None)
        run(ly.run_ly(make_update(self.user, self._msg(13)), self.ctx))
        self.assertIn("No encontré la letra", self.bot.send_message.call_args.kwargs["text"])

    def test_link_flow(self):
        self.app.lastfm.get_token = AsyncMock(return_value="TOK123")
        self.app.lastfm.get_session = AsyncMock(return_value=("ana_fm", "SK"))
        self.app.lastfm.user_profile_url = AsyncMock(return_value="https://www.last.fm/user/ana_fm")
        msg = FakeMsg(self.bot, 1, "private")
        run(account.cmd_link(make_update(self.user, msg), self.ctx))
        kb = self.bot.send_message.call_args.kwargs["reply_markup"].args[0]
        self.assertEqual(kb[1][0].callback_data, "lnk:TOK123")
        q = MagicMock()
        q.data, q.from_user = "lnk:TOK123", self.user
        q.answer, q.edit_message_text = AsyncMock(), AsyncMock()
        run(account.on_link_confirm(types.SimpleNamespace(callback_query=q), self.ctx))
        self.assertEqual(self.app.db.get_active_account(7).lastfm_name, "ana_fm")
        # otro usuario no puede canjear el token (ya consumido → caducado)
        q2 = MagicMock()
        q2.data, q2.from_user = "lnk:TOK123", FakeUser(99)
        q2.answer = AsyncMock()
        run(account.on_link_confirm(types.SimpleNamespace(callback_query=q2), self.ctx))
        self.assertIsNone(self.app.db.get_active_account(99))

    def test_inline_flow(self):
        cfg = make_env(self.tmp.name, AUDIO_DOWNLOAD_ENABLED="true")
        self.app.cfg = cfg
        self.app.audio._cfg = cfg
        hit = types.SimpleNamespace(id="dQw4w9WgXcQ", title="T", channel="C", duration=100,
                                    url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                                    thumbnail="https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg")
        self.app.youtube.search = AsyncMock(return_value=[hit])
        iq = MagicMock()
        iq.query, iq.from_user, iq.answer = "daft punk", self.user, AsyncMock()
        run(inline.on_inline_query(types.SimpleNamespace(inline_query=iq), self.ctx))
        results = iq.answer.call_args.args[0]
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].id, "dQw4w9WgXcQ")
        self.assertEqual(results[0].thumbnail_url, hit.thumbnail)

        self.app.audio.get_audio = AsyncMock(return_value=AudioResult("dQw4w9WgXcQ", "FID", "T", "C", 100))
        chosen = types.SimpleNamespace(result_id="dQw4w9WgXcQ", inline_message_id="IM1", from_user=self.user)
        run(inline.on_chosen_inline(types.SimpleNamespace(chosen_inline_result=chosen), self.ctx))
        media = self.bot.edit_message_media.call_args.kwargs["media"]
        self.assertEqual(media.media, "FID")
        self.assertEqual(self.bot.edit_message_media.call_args.kwargs["inline_message_id"], "IM1")

    def test_inline_disabled_is_link_only(self):
        hit = types.SimpleNamespace(id="dQw4w9WgXcQ", title="T", channel="C", duration=100,
                                    url="https://youtu.be/x", thumbnail="https://t")
        self.app.youtube.search = AsyncMock(return_value=[hit])
        iq = MagicMock()
        iq.query, iq.from_user, iq.answer = "algo", self.user, AsyncMock()
        run(inline.on_inline_query(types.SimpleNamespace(inline_query=iq), self.ctx))
        self.assertIsNone(iq.answer.call_args.args[0][0].reply_markup)
        chosen = types.SimpleNamespace(result_id="dQw4w9WgXcQ", inline_message_id=None, from_user=self.user)
        self.app.audio.get_audio = AsyncMock()
        run(inline.on_chosen_inline(types.SimpleNamespace(chosen_inline_result=chosen), self.ctx))
        self.app.audio.get_audio.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
