"""LY: letra de LRCLIB resaltando la línea aproximada según el progreso estimado."""
from __future__ import annotations

import logging
import time

from telegram import Update
from telegram.constants import ChatType
from telegram.ext import ContextTypes

from .. import formatting as fm
from ..lastfm import LastFmError
from ..lrc import current_index, parse_lrc, window
from ..progress import elapsed_seconds, estimate_start
from .common import app_of, link_account_button, mention_of, remember_user, reply_html

log = logging.getLogger(__name__)


async def run_ly(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg, user = update.effective_message, update.effective_user
    if msg is None or user is None or user.is_bot:
        return
    app = app_of(context)
    if not await app.run(app.db.claim_command, msg.chat_id, msg.message_id, "ly"):
        return
    if app.on_cooldown(user.id):
        return
    await remember_user(app, user)
    mention = mention_of(user)

    acct = await app.run(app.db.get_active_account, user.id)
    if not acct:
        await reply_html(msg, fm.not_linked_text(mention),
                         link_account_button(context.bot.username, msg.chat.type == ChatType.PRIVATE))
        return
    try:
        current, previous = await app.lastfm.now_playing(acct.lastfm_name, acct.session_key)
    except LastFmError as exc:
        log.warning("LY: Last.fm falló para %s: %s", acct.lastfm_name, exc)
        await reply_html(msg, f"{mention}\n\n⚠️ {fm.esc(exc.user_message())}")
        return
    if current is None:
        await reply_html(msg, fm.no_music_text(mention))
        return

    now = time.time()
    track_id, track = await app.track_details(current, acct.lastfm_name)
    await app.run(app.db.record_listen, user.id, acct.lastfm_name, track_id, True, None)
    lyr = await app.lyrics_for(track_id, track)

    if lyr.status == "error":
        await reply_html(msg, fm.ly_notice(mention, track,
                         "⚠️ LRCLIB no respondió. Inténtalo de nuevo en unos segundos."))
        return
    if lyr.status == "missing":
        await reply_html(msg, fm.ly_notice(mention, track, "📭 No encontré la letra de esta canción en LRCLIB."))
        return
    if lyr.status == "instrumental":
        await reply_html(msg, fm.ly_notice(mention, track, "🎼 LRCLIB indica que esta pista es instrumental."))
        return

    lines = parse_lrc(lyr.synced) if lyr.synced else []
    if not lines:
        if lyr.plain:  # sin marcas de tiempo: se muestra la letra sin simular sincronización
            await reply_html(msg, fm.ly_plain(mention, track, lyr.plain))
        else:
            await reply_html(msg, fm.ly_notice(mention, track, "📭 No encontré la letra de esta canción en LRCLIB."))
        return

    # --- progreso aproximado ---
    prev_dur = await app.cached_duration_ms(previous) if previous else None
    state = await app.run(app.db.get_track_state, user.id)
    stored = state["est_start_at"] if state and state["track_id"] == track_id else None
    start, source = estimate_start(
        now, cur_duration_ms=track.duration_ms,
        prev_uts=previous.uts if previous else None, prev_duration_ms=prev_dur,
        stored_start=stored)
    first_seen = state["first_seen_at"] if state and state["track_id"] == track_id and stored == start else now
    await app.run(app.db.set_track_state, user.id, track_id, first_seen, start, source)

    elapsed = elapsed_seconds(now, start, track.duration_ms)
    idx = current_index(lines, elapsed * 1000)
    win = window(lines, idx)
    await reply_html(msg, fm.ly_synced(mention, track, win, elapsed, source, started=idx >= 0))
