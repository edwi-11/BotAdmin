"""
Pruebas OFFLINE de la fase 1 del panel (estadísticas): tablas nuevas, contador por hora,
estado de baneados/silenciados y registro de acciones nativas de Telegram.

No usa Telegram ni red. Si no tienes aiosqlite/telegram instalados usa un simulador
sobre sqlite3 (la base de datos es real). Uso:  python scripts/test_phase1_offline.py
"""
import asyncio, os, shutil, sqlite3, sys, tempfile, time, types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.update({"BOT_TOKEN": "1:fake", "OWNER_IDS": "1"})

# ---- simulador de aiosqlite (solo lo que usa database.py) --------------------
shim = types.ModuleType("aiosqlite")
shim.Row = sqlite3.Row
class _Cur:
    def __init__(self, c): self._c = c
    async def fetchone(self): return self._c.fetchone()
    async def fetchall(self): return self._c.fetchall()
    @property
    def rowcount(self): return self._c.rowcount
    @property
    def lastrowid(self): return self._c.lastrowid
class _Conn:
    def __init__(self, path): self._db = sqlite3.connect(path)
    @property
    def row_factory(self): return self._db.row_factory
    @row_factory.setter
    def row_factory(self, v): self._db.row_factory = v
    async def execute(self, sql, params=()): return _Cur(self._db.execute(sql, params))
    async def executescript(self, sql): self._db.executescript(sql)
    async def commit(self): self._db.commit()
    async def close(self): self._db.close()
async def _connect(path): return _Conn(path)
shim.connect = _connect; shim.Connection = _Conn
sys.modules["aiosqlite"] = shim

for name in ("telegram", "telegram.constants", "telegram.ext"):
    sys.modules.setdefault(name, types.ModuleType(name))
sys.modules["telegram"].Update = object
sys.modules["telegram.constants"].ChatType = NS(GROUP="group", SUPERGROUP="supergroup", PRIVATE="private")
sys.modules["telegram.ext"].ContextTypes = NS(DEFAULT_TYPE=object)

import database as dbmod                      # noqa: E402
from database import Database                 # noqa: E402
from handlers import mod_audit as ma          # noqa: E402

OK = FAIL = 0
def check(name, cond, extra=""):
    global OK, FAIL
    if cond: OK += 1; print("  ✔", name)
    else: FAIL += 1; print("  ✘", name, extra)

BOT_ID, GROUP = 999, -100123
def user(i, name, bot=False, uname=None): return NS(id=i, full_name=name, username=uname, is_bot=bot)
def member(status, u, can_send=True, until=None): return NS(status=status, user=u, can_send_messages=can_send, until_date=until)
def upd(old, new, actor, chat_type="supergroup"):
    return NS(chat_member=NS(chat=NS(id=GROUP, title="Mi Grupo", type=chat_type), from_user=actor, old_chat_member=old, new_chat_member=new))

async def main():
    tmp = tempfile.mkdtemp()
    print("Migración sobre una base NUEVA y sobre la base vieja del proyecto")
    db = Database(os.path.join(tmp, "nueva.db")); await db.connect()
    tables = {r["name"] for r in await (await db.conn.execute("select name from sqlite_master where type='table'")).fetchall()}
    check("tablas nuevas creadas", {"activity_hourly", "member_state", "member_events"} <= tables)
    old_db = ROOT / "database" / "bot.db"
    if old_db.exists():
        shutil.copy(old_db, os.path.join(tmp, "vieja.db"))
        db_old = Database(os.path.join(tmp, "vieja.db")); await db_old.connect()
        n_logs = (await (await db_old.conn.execute("select count(*) c from mod_logs")).fetchone())["c"]
        check("base vieja migra sin perder datos (mod_logs intacto)", n_logs == 2, n_logs)
        await db_old.connect()  # segundo arranque: idempotente
        check("arrancar dos veces no falla", True)

    print("Contador de mensajes por hora")
    real_time = time.time
    base = 1_800_000_000 - 1_800_000_000 % 3600      # inicio de una hora
    time.time = lambda: base + 100
    for _ in range(3): await db.record_message_activity(GROUP, 5, "u", "Ana", None)
    time.time = lambda: base + 3600 + 5
    await db.record_message_activity(GROUP, 6, None, "Beto", None)
    await db.record_message_activity(-555, 5, None, "Otro", None)
    time.time = lambda: base + 7200
    rows = await db.get_hourly_messages(GROUP, base)
    check("suma por hora", rows == [(base, 3), (base + 3600, 1)], rows)
    check("grupos separados", await db.get_hourly_messages(-555, base) == [(base + 3600, 1)])
    r = await db.get_activity_ranking(GROUP, "all")
    check("ranking /top sigue funcionando", r and r[0].total_messages == 3 if hasattr(r[0], "total_messages") else bool(r))
    time.time = real_time
    await db.conn.execute("INSERT INTO activity_hourly VALUES (?, ?, 9)", (GROUP, int(time.time()) - 500 * 86400))
    await db.conn.commit()
    check("purga datos de >400 días", await db.purge_old_activity_hourly() == 1)

    print("Estado de baneados/silenciados")
    now = int(time.time())
    await db.set_member_state(GROUP, 7, "banned", None, 1, "Admin", False, "Pepe", "PEPE")
    await db.set_member_state(GROUP, 8, "muted", now + 3600, 1, "Admin", False, "Lola", None)
    await db.set_member_state(GROUP, 9, "muted", now - 10, 1, "Admin", False, "Vencido", None)
    check("lista solo vigentes", {r["user_id"] for r in await db.list_member_state(GROUP)} == {7, 8})
    check("filtra por estado", [r["user_id"] for r in await db.list_member_state(GROUP, "banned")] == [7])
    check("username en minúsculas", (await db.list_member_state(GROUP, "banned"))[0]["target_username"] == "pepe")
    await db.set_member_state(GROUP, 7, "muted", None, 2, "Otro", False, "Pepe", None)
    check("upsert cambia el estado", [r["status"] for r in await db.list_member_state(GROUP) if r["user_id"] == 7] == ["muted"])
    await db.clear_member_state(GROUP, 7)
    check("clear borra", 7 not in {r["user_id"] for r in await db.list_member_state(GROUP)})

    print("Handler de acciones nativas")
    ctx = NS(bot=NS(id=BOT_ID), application=NS(bot_data={"db": db}))
    await db.conn.execute("DELETE FROM member_state"); await db.conn.execute("DELETE FROM member_events"); await db.conn.commit()
    adm, vic, bot = user(10, "Admin Uno"), user(20, "Víctima", uname="Vic"), user(BOT_ID, "CEO", bot=True)

    await ma.on_member_audit(upd(member("member", vic), member("kicked", vic), adm), ctx)
    st = await db.list_member_state(GROUP, "banned")
    ev = await db.list_member_events(GROUP)
    check("ban nativo: estado + evento", len(st) == 1 and st[0]["actor_id"] == 10 and not st[0]["actor_is_bot"] and ev[0]["action"] == "ban" and ev[0]["actor_id"] == 10 and ev[0]["target_id"] == 20)
    await ma.on_member_audit(upd(member("kicked", vic), member("left", vic), adm), ctx)
    check("unban nativo: estado borrado + evento", not await db.list_member_state(GROUP) and (await db.list_member_events(GROUP))[0]["action"] == "unban")
    fut = datetime.now(timezone.utc) + timedelta(hours=2)
    await ma.on_member_audit(upd(member("member", vic), member("restricted", vic, can_send=False, until=fut), adm), ctx)
    st = await db.list_member_state(GROUP, "muted")
    check("mute con duración", len(st) == 1 and abs(st[0]["until_ts"] - int(fut.timestamp())) <= 1 and (await db.list_member_events(GROUP))[0]["action"] == "mute")
    await ma.on_member_audit(upd(member("restricted", vic, can_send=False), member("member", vic), adm), ctx)
    check("unmute", not await db.list_member_state(GROUP) and (await db.list_member_events(GROUP))[0]["action"] == "unmute")
    n = len(await db.list_member_events(GROUP))

    await ma.on_member_audit(upd(member("member", vic), member("kicked", vic), bot), ctx)
    st = await db.list_member_state(GROUP, "banned")
    check("ban hecho por el bot: estado (actor=bot) pero SIN evento duplicado", len(st) == 1 and st[0]["actor_is_bot"] == 1 and len(await db.list_member_events(GROUP)) == n)
    await db.clear_member_state(GROUP, 20)
    await ma.on_member_audit(upd(member("member", vic), member("left", vic), vic), ctx)
    check("salir por cuenta propia: nada", len(await db.list_member_events(GROUP)) == n and not await db.list_member_state(GROUP))
    await ma.on_member_audit(upd(member("member", vic), member("left", vic), adm), ctx)
    check("kick por admin: evento 'kick', sin estado", (await db.list_member_events(GROUP))[0]["action"] == "kick" and not await db.list_member_state(GROUP))
    n = len(await db.list_member_events(GROUP))
    await ma.on_member_audit(upd(member("member", vic), member("restricted", vic, can_send=True), adm), ctx)
    check("restricción parcial (puede escribir) no cuenta como mute", len(await db.list_member_events(GROUP)) == n and not await db.list_member_state(GROUP))
    await ma.on_member_audit(upd(member("member", vic), member("kicked", vic), adm, chat_type="private"), ctx)
    check("chat privado ignorado", len(await db.list_member_events(GROUP)) == n)
    await ma.on_member_audit(upd(member("member", bot), member("kicked", bot), adm), ctx)
    check("cambios del propio bot ignorados", len(await db.list_member_events(GROUP)) == n)
    check("filtro por usuario", all(e["target_id"] == 20 for e in await db.list_member_events(GROUP, target_id=20)))

    class Roto:  # la base falla: el handler NO debe lanzar excepción
        async def set_member_state(self, *a, **k): raise RuntimeError("boom")
    try:
        await ma.on_member_audit(upd(member("member", vic), member("kicked", vic), adm), NS(bot=NS(id=BOT_ID), application=NS(bot_data={"db": Roto()})))
        check("errores internos no se propagan", True)
    except Exception as e:
        check("errores internos no se propagan", False, e)

    print(f"\nResultado: {OK} OK, {FAIL} fallos"); sys.exit(1 if FAIL else 0)

asyncio.run(main())
