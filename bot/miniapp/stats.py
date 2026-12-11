"""
miniapp/stats.py
Consultas de solo lectura para el panel de estadísticas (por grupo y global).
Todas reciben la conexión de la base y `gid` (None = todos los grupos, solo Panel Global).
Usa únicamente tablas existentes: activity_hourly, activity_stats, mod_logs,
member_events, member_state, warnings, reports, users, known_groups.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any, Optional

WINDOWS = {"1h": 3600, "6h": 6 * 3600, "12h": 12 * 3600, "day": 86400,
           "week": 7 * 86400, "month": 30 * 86400, "year": 365 * 86400}
ACTIONS = ("ban", "unban", "mute", "unmute", "kick", "warn", "unwarn", "fban")
PAGE = 30


def _win(window: str) -> int:
    if window not in WINDOWS:
        raise ValueError("Periodo inválido")
    return WINDOWS[window]


def _gf(col: str, gid: Optional[int]) -> tuple[str, list]:
    return (f" AND {col} = ?", [gid]) if gid is not None else ("", [])


def _norm(action: str) -> str:
    """Acción de mod_logs -> categoría simple (lo demás cae en 'other')."""
    return action if action in ACTIONS else "other"


def _like(q: str) -> str:
    return "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


# ----------------------------------------------------------------------- #
# Mensajes por periodo
# ----------------------------------------------------------------------- #
async def messages(conn, gid: Optional[int], window: str) -> dict[str, Any]:
    secs, now = _win(window), int(time.time())
    # Los contadores son por hora: "1h" = la hora en curso; el resto, las horas que
    # se solapan con el periodo (precisión de ±1 hora en el borde inicial).
    since = now - now % 3600 if window == "1h" else now - secs - (now - secs) % 3600
    cond, params = _gf("chat_id", gid)
    cur = await conn.execute(
        f"SELECT hour_ts, SUM(messages) AS n FROM activity_hourly WHERE hour_ts >= ?{cond} GROUP BY hour_ts ORDER BY hour_ts",
        (since, *params))
    rows = await cur.fetchall()
    buckets: dict[int, int] = {}
    for r in rows:
        ts = r["hour_ts"]
        if secs <= 86400:
            key = ts
        elif secs <= 30 * 86400:
            key = ts - ts % 86400
        else:
            d = datetime.fromtimestamp(ts, timezone.utc)
            key = int(datetime(d.year, d.month, 1, tzinfo=timezone.utc).timestamp())
        buckets[key] = buckets.get(key, 0) + r["n"]
    unit = "hour" if secs <= 86400 else "day" if secs <= 30 * 86400 else "month"
    return {"window": window, "total": sum(buckets.values()), "unit": unit,
            "series": [{"ts": k, "n": v} for k, v in sorted(buckets.items())]}


# ----------------------------------------------------------------------- #
# Administradores (acciones por el bot + acciones nativas de Telegram)
# ----------------------------------------------------------------------- #
async def admins(conn, gid: Optional[int], window: str, bot_id: int) -> list[dict]:
    since = int(time.time()) - _win(window)
    cond, params = _gf("group_id", gid)
    acc: dict[int, dict] = {}

    def slot(uid: int, name: Optional[str]) -> dict:
        d = acc.setdefault(uid, {"id": uid, "name": name or str(uid), "total": 0, "bot": 0, "telegram": 0, "by": {}})
        if name:
            d["name"] = name
        return d

    cur = await conn.execute(
        f"SELECT executor_id, MAX(executor_name) AS name, command, COUNT(*) AS n FROM mod_logs "
        f"WHERE created_at >= ? AND executor_id != ?{cond} GROUP BY executor_id, command", (since, bot_id, *params))
    for r in await cur.fetchall():
        a = _norm(r["command"])
        d = slot(r["executor_id"], r["name"])
        d["by"][a] = d["by"].get(a, 0) + r["n"]
        d["bot"] += r["n"]
        d["total"] += r["n"]
    cur = await conn.execute(
        f"SELECT actor_id, MAX(actor_name) AS name, action, COUNT(*) AS n FROM member_events "
        f"WHERE created_at >= ?{cond} GROUP BY actor_id, action", (since, *params))
    for r in await cur.fetchall():
        d = slot(r["actor_id"], r["name"])
        d["by"][r["action"]] = d["by"].get(r["action"], 0) + r["n"]
        d["telegram"] += r["n"]
        d["total"] += r["n"]
    return sorted(acc.values(), key=lambda d: -d["total"])[:50]


# ----------------------------------------------------------------------- #
# Historial de acciones (mod_logs + member_events)
# ----------------------------------------------------------------------- #
async def history(conn, gid: Optional[int], action: Optional[str] = None, target_id: Optional[int] = None,
                  offset: int = 0, limit: int = PAGE) -> dict[str, Any]:
    cond, params = _gf("group_id", gid)
    inner = (
        "SELECT 'bot' AS src, id, command AS action, executor_id AS actor_id, executor_name AS actor_name, "
        "target_id, target_name, reason, NULL AS until_ts, created_at, group_id, group_name FROM mod_logs WHERE 1=1" + cond +
        " UNION ALL SELECT 'telegram', id, action, actor_id, actor_name, target_id, target_name, NULL, until_ts, "
        "created_at, group_id, group_name FROM member_events WHERE 1=1" + cond)
    where, wp = "", []
    if action:
        if action == "other":
            where += " AND action NOT IN (%s)" % ",".join("?" * len(ACTIONS))
            wp += list(ACTIONS)
        else:
            where += " AND action = ?"
            wp.append(action)
    if target_id is not None:
        where += " AND target_id = ?"
        wp.append(target_id)
    limit = max(1, min(int(limit), 100))
    cur = await conn.execute(
        f"SELECT * FROM ({inner}) WHERE 1=1{where} ORDER BY created_at DESC, src, id DESC LIMIT ? OFFSET ?",
        (*params, *params, *wp, limit + 1, max(0, int(offset))))
    rows = [dict(r) for r in await cur.fetchall()]
    more = len(rows) > limit
    return {"items": rows[:limit], "more": more, "offset": max(0, int(offset)), "limit": limit}


# ----------------------------------------------------------------------- #
# Rankings: quién más reporta / más advertencias
# ----------------------------------------------------------------------- #
async def top_reporters(conn, gid: Optional[int], window: Optional[str], bot_id: int) -> list[dict]:
    cond, params = _gf("group_id", gid)
    since = int(time.time()) - _win(window) if window else 0
    cur = await conn.execute(
        f"SELECT reporter_id AS id, MAX(reporter_name) AS name, COUNT(*) AS n FROM reports "
        f"WHERE created_at >= ? AND reporter_id != ?{cond} GROUP BY reporter_id ORDER BY n DESC LIMIT 10",
        (since, bot_id, *params))
    return [dict(r) for r in await cur.fetchall()]


async def top_warned(conn, gid: Optional[int]) -> list[dict]:
    cond, params = _gf("w.group_id", gid)
    cur = await conn.execute(
        "SELECT w.user_id AS id, SUM(w.count) AS n, "
        "COALESCE(MAX(a.first_name), MAX(u.first_name)) AS name, COALESCE(MAX(a.username), MAX(u.username)) AS username "
        "FROM warnings w LEFT JOIN activity_stats a ON a.chat_id = w.group_id AND a.user_id = w.user_id "
        "LEFT JOIN users u ON u.user_id = w.user_id "
        f"WHERE w.count > 0{cond} GROUP BY w.user_id ORDER BY n DESC LIMIT 10", params)
    return [dict(r) for r in await cur.fetchall()]


# ----------------------------------------------------------------------- #
# Resumen
# ----------------------------------------------------------------------- #
async def overview(conn, gid: Optional[int], bot_id: int) -> dict[str, Any]:
    out: dict[str, Any] = {}
    c_ms, p_ms = _gf("group_id", gid)
    cur = await conn.execute(f"SELECT status, COUNT(*) AS n FROM member_state WHERE 1=1{c_ms} GROUP BY status", p_ms)
    st = {r["status"]: r["n"] for r in await cur.fetchall()}
    out["banned_now"], out["muted_now"] = st.get("banned", 0), st.get("muted", 0)
    cur = await conn.execute(f"SELECT COUNT(*) AS n FROM reports WHERE status = 'pending'{c_ms}", p_ms)
    out["reports_pending"] = (await cur.fetchone())["n"]
    cur = await conn.execute(f"SELECT COUNT(DISTINCT user_id) AS n FROM warnings WHERE count > 0{c_ms}", p_ms)
    out["warned_users"] = (await cur.fetchone())["n"]
    c_ac, p_ac = _gf("chat_id", gid)
    cur = await conn.execute(f"SELECT COUNT(DISTINCT user_id) AS u, COALESCE(SUM(total_messages),0) AS m FROM activity_stats WHERE 1=1{c_ac}", p_ac)
    r = await cur.fetchone()
    out["users"], out["messages_total"] = r["u"], r["m"]
    since = int(time.time()) - 86400
    cur = await conn.execute(f"SELECT COUNT(*) AS n FROM mod_logs WHERE created_at >= ? AND executor_id != ?{c_ms}", (since, bot_id, *p_ms))
    n1 = (await cur.fetchone())["n"]
    cur = await conn.execute(f"SELECT COUNT(*) AS n FROM member_events WHERE created_at >= ?{c_ms}", (since, *p_ms))
    out["actions_24h"] = n1 + (await cur.fetchone())["n"]
    return out


async def top_groups(conn, window: str) -> list[dict]:
    secs, now = _win(window), int(time.time())
    since = now - now % 3600 if window == "1h" else now - secs - (now - secs) % 3600
    cur = await conn.execute(
        "SELECT h.chat_id AS id, COALESCE(k.title, CAST(h.chat_id AS TEXT)) AS title, SUM(h.messages) AS n "
        "FROM activity_hourly h LEFT JOIN known_groups k ON k.group_id = h.chat_id "
        "WHERE h.hour_ts >= ? GROUP BY h.chat_id ORDER BY n DESC LIMIT 10", (since,))
    return [dict(r) for r in await cur.fetchall()]


# ----------------------------------------------------------------------- #
# Búsqueda de usuarios y tarjeta individual
# ----------------------------------------------------------------------- #
async def search_users(conn, gid: Optional[int], q: str) -> list[dict]:
    q = (q or "").strip().lstrip("@")
    if not q or len(q) > 64:
        return []
    found: dict[int, dict] = {}

    def add(uid, name, username):
        if uid is None:
            return
        d = found.setdefault(uid, {"id": uid, "name": None, "username": None})
        d["name"] = d["name"] or name
        d["username"] = d["username"] or username

    c_ac, p_ac = _gf("chat_id", gid)
    c_ms, p_ms = _gf("group_id", gid)
    if q.lstrip("-").isdigit():
        uid = int(q)
        cur = await conn.execute(f"SELECT user_id, first_name, username FROM activity_stats WHERE user_id = ?{c_ac} LIMIT 1", (uid, *p_ac))
        for r in await cur.fetchall():
            add(r["user_id"], r["first_name"], r["username"])
        cur = await conn.execute("SELECT user_id, first_name, username FROM users WHERE user_id = ?", (uid,))
        for r in await cur.fetchall():
            add(r["user_id"], r["first_name"], r["username"])
        cur = await conn.execute(f"SELECT target_id, MAX(target_name) AS nm FROM member_events WHERE target_id = ?{c_ms}", (uid, *p_ms))
        for r in await cur.fetchall():
            if r["target_id"] is not None:
                add(r["target_id"], r["nm"], None)
        cur = await conn.execute(f"SELECT target_id, MAX(target_name) AS nm FROM mod_logs WHERE target_id = ?{c_ms}", (uid, *p_ms))
        for r in await cur.fetchall():
            if r["target_id"] is not None:
                add(r["target_id"], r["nm"], None)
        if not found:
            add(uid, None, None)   # ID válido aunque no tenga datos: se abre su tarjeta vacía
    else:
        like = _like(q)
        cur = await conn.execute(
            f"SELECT user_id, first_name, last_name, username FROM activity_stats WHERE (first_name LIKE ? ESCAPE '\\' "
            f"OR last_name LIKE ? ESCAPE '\\' OR username LIKE ? ESCAPE '\\'){c_ac} ORDER BY total_messages DESC LIMIT 20",
            (like, like, like, *p_ac))
        for r in await cur.fetchall():
            add(r["user_id"], " ".join(x for x in (r["first_name"], r["last_name"]) if x), r["username"])
        if gid is None:
            cur = await conn.execute(
                "SELECT user_id, first_name, username FROM users WHERE first_name LIKE ? ESCAPE '\\' OR username LIKE ? ESCAPE '\\' LIMIT 20",
                (like, like))
            for r in await cur.fetchall():
                add(r["user_id"], r["first_name"], r["username"])
        for table in ("member_events", "mod_logs"):
            cur = await conn.execute(
                f"SELECT target_id, MAX(target_name) AS nm FROM {table} WHERE target_name LIKE ? ESCAPE '\\'{c_ms} "
                f"AND target_id IS NOT NULL GROUP BY target_id LIMIT 20", (like, *p_ms))
            for r in await cur.fetchall():
                add(r["target_id"], r["nm"], None)
    return list(found.values())[:20]


async def user_card(conn, gid: Optional[int], uid: int, bot_id: int) -> dict[str, Any]:
    c_ac, p_ac = _gf("chat_id", gid)
    c_ms, p_ms = _gf("group_id", gid)
    cur = await conn.execute(
        f"SELECT first_name, last_name, username, SUM(total_messages) AS m, MAX(last_message_date) AS last "
        f"FROM activity_stats WHERE user_id = ?{c_ac}", (uid, *p_ac))
    a = await cur.fetchone()
    name = " ".join(x for x in (a["first_name"], a["last_name"]) if x) if a and a["first_name"] else None
    username = a["username"] if a else None
    if not name:
        cur = await conn.execute("SELECT first_name, username FROM users WHERE user_id = ?", (uid,))
        u = await cur.fetchone()
        if u:
            name, username = u["first_name"], username or u["username"]
    if not name:
        cur = await conn.execute(f"SELECT target_name FROM member_events WHERE target_id = ? AND target_name IS NOT NULL{c_ms} ORDER BY id DESC LIMIT 1", (uid, *p_ms))
        r = await cur.fetchone()
        name = r["target_name"] if r else None
    cur = await conn.execute(f"SELECT COALESCE(SUM(count),0) AS n FROM warnings WHERE user_id = ?{c_ms}", (uid, *p_ms))
    warns = (await cur.fetchone())["n"]
    cur = await conn.execute(f"SELECT COUNT(*) AS n FROM reports WHERE reporter_id = ?{c_ms}", (uid, *p_ms))
    made = (await cur.fetchone())["n"]
    cur = await conn.execute(f"SELECT COUNT(*) AS n FROM reports WHERE reported_id = ?{c_ms}", (uid, *p_ms))
    received = (await cur.fetchone())["n"]
    cur = await conn.execute(f"SELECT group_id, status, until_ts, actor_name, actor_is_bot FROM member_state WHERE user_id = ?{c_ms}", (uid, *p_ms))
    states = [dict(r) for r in await cur.fetchall()]
    hist = await history(conn, gid, target_id=uid, limit=50)
    # Acciones que ESTE usuario hizo como administrador (si aplica)
    cur = await conn.execute(f"SELECT COUNT(*) AS n FROM mod_logs WHERE executor_id = ? AND executor_id != ?{c_ms}", (uid, bot_id, *p_ms))
    done = (await cur.fetchone())["n"]
    cur = await conn.execute(f"SELECT COUNT(*) AS n FROM member_events WHERE actor_id = ?{c_ms}", (uid, *p_ms))
    done += (await cur.fetchone())["n"]
    return {"id": uid, "name": name, "username": username, "messages": (a["m"] or 0) if a else 0,
            "last_message": (a["last"] or None) if a else None, "warnings": warns,
            "reports_made": made, "reports_received": received, "states": states,
            "actions_done": done, "history": hist["items"], "history_more": hist["more"]}
