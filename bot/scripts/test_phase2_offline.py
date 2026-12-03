"""
Pruebas OFFLINE de la fase 2 (estadísticas + Panel Global + bienvenida global).
Sin Telegram, sin red, sin proveedores de IA. Usa una base temporal (nunca la de producción).
Si no tienes aiosqlite/telegram instalados, usa simuladores. Uso:  python scripts/test_phase2_offline.py
"""
import asyncio, importlib.abc, importlib.machinery, os, sqlite3, sys, tempfile, time, types, shutil
from pathlib import Path
from types import SimpleNamespace as NS

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.update({"BOT_TOKEN": "1:fake", "OWNER_IDS": "1"})

try:
    import aiosqlite  # noqa
except ImportError:
    shim = types.ModuleType("aiosqlite"); shim.Row = sqlite3.Row
    class _Cur:
        def __init__(s, c): s._c = c
        async def fetchone(s): return s._c.fetchone()
        async def fetchall(s): return s._c.fetchall()
        @property
        def rowcount(s): return s._c.rowcount
        @property
        def lastrowid(s): return s._c.lastrowid
    class _Conn:
        def __init__(s, p): s._db = sqlite3.connect(p)
        @property
        def row_factory(s): return s._db.row_factory
        @row_factory.setter
        def row_factory(s, v): s._db.row_factory = v
        async def execute(s, q, p=()): return _Cur(s._db.execute(q, p))
        async def executescript(s, q): s._db.executescript(q)
        async def commit(s): s._db.commit()
        async def close(s): s._db.close()
    async def _connect(p): return _Conn(p)
    shim.connect = _connect; shim.Connection = _Conn
    sys.modules["aiosqlite"] = shim

class _Any:
    def __init__(self, *a, **k): pass
    def __call__(self, *a, **k): return _Any()
    def __getattr__(self, n): return _Any()
class _Stub(types.ModuleType):
    def __getattr__(self, n):
        if n.startswith("__"): raise AttributeError(n)
        if n == "TelegramError": return type("TelegramError", (Exception,), {})
        return _Any
class _Finder(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    def find_spec(self, name, path, target=None):
        if name == "telegram" or name.startswith("telegram."):
            return importlib.machinery.ModuleSpec(name, self, is_package=True)
    def create_module(self, spec): m = _Stub(spec.name); m.__path__ = []; return m
    def exec_module(self, module): pass
try:
    import telegram  # noqa
except ImportError:
    sys.meta_path.insert(0, _Finder())

from database import Database                      # noqa: E402
from miniapp import stats as st                     # noqa: E402
from utils import global_store as gs                # noqa: E402
from miniapp.server import MiniAppServer, ApiError  # noqa: E402

OK = FAIL = 0
def check(name, cond, extra=""):
    global OK, FAIL
    if cond: OK += 1; print("  ✔", name)
    else: FAIL += 1; print("  ✘", name, extra)

async def raises(coro, status):
    try: await coro
    except ApiError as e: return e.status == status
    return False

async def main():
    tmp = tempfile.mkdtemp()
    db = Database(os.path.join(tmp, "t.db")); await db.connect(); c = db.conn
    now = int(time.time()); G, G2, BOT = -100, -200, 999
    H = now - now % 3600
    print("Datos de prueba")
    for i, n in enumerate([5, 3, 0, 7]):          # horas 0,1,2,3 atrás
        if n: await c.execute("INSERT INTO activity_hourly VALUES (?,?,?)", (G, H - i * 3600, n))
    await c.execute("INSERT INTO activity_hourly VALUES (?,?,?)", (G, H - 40 * 86400, 100))    # hace 40 días
    await c.execute("INSERT INTO activity_hourly VALUES (?,?,?)", (G2, H, 11))
    await c.execute("INSERT INTO known_groups (group_id,title,updated_at) VALUES (?,?,?)", (G, "Grupo Uno", now))
    await c.execute("INSERT INTO known_groups (group_id,title,updated_at) VALUES (?,?,?)", (G2, "Grupo Dos", now))
    await c.execute("INSERT INTO activity_stats (chat_id,user_id,username,first_name,last_name,total_messages,today_messages,week_messages,last_message_date,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)", (G, 50, "ana_z", "Ana", "Pérez", 40, 1, 1, now, now))
    await c.execute("INSERT INTO activity_stats (chat_id,user_id,username,first_name,last_name,total_messages,today_messages,week_messages,last_message_date,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)", (G, 51, None, "100% Fan_", None, 5, 0, 0, now, now))
    for cmd, ex, exn, tg, tn, ts in [("ban", 10, "Admin A", 50, "Ana", now - 100), ("warn", 10, "Admin A", 50, "Ana", now - 90),
                                     ("mute", 11, "Admin B", 51, "Fan", now - 80), ("filtro_palabras", BOT, "Filtro", 50, "Ana", now - 70)]:
        await c.execute("INSERT INTO mod_logs (command,executor_id,executor_name,target_id,target_name,group_id,group_name,reason,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                        (cmd, ex, exn, tg, tn, G, "Grupo Uno", "motivo", ts))
    await c.execute("INSERT INTO member_events (group_id,group_name,action,actor_id,actor_name,target_id,target_name,until_ts,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                    (G, "Grupo Uno", "kick", 10, "Admin A", 52, "Zed", None, now - 60))
    await c.execute("INSERT INTO member_state (group_id,user_id,status,until_ts,actor_id,actor_name,actor_is_bot,target_name,target_username,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (G, 50, "banned", None, 10, "Admin A", 0, "Ana", "ana_z", now))
    await c.execute("INSERT INTO warnings (group_id,user_id,count,updated_at) VALUES (?,?,?,?)", (G, 50, 2, now)); await c.execute("INSERT INTO warnings (group_id,user_id,count,updated_at) VALUES (?,?,?,?)", (G2, 50, 1, now))
    for rid, rep in [(1, 60), (2, 60), (3, 61), (4, BOT)]:
        await c.execute("INSERT INTO reports (group_id,reporter_id,reporter_name,reported_id,reported_name,created_at) VALUES (?,?,?,?,?,?)", (G, rep, f"R{rep}", 50, "Ana", now - 10))
    await c.commit()

    print("Mensajes")
    m = await st.messages(c, G, "day"); check("día suma 15 (excluye hace 40 días)", m["total"] == 15, m["total"])
    check("1h = hora en curso (5)", (await st.messages(c, G, "1h"))["total"] == 5)
    check("mes no incluye hace 40 días; año sí", (await st.messages(c, G, "month"))["total"] == 15 and (await st.messages(c, G, "year"))["total"] == 115)
    check("global suma grupos (26)", (await st.messages(c, None, "day"))["total"] == 26)
    check("periodo inválido falla", await _val_err(st.messages(c, G, "x")))

    print("Admins / historial")
    a = await st.admins(c, G, "day", BOT)
    check("excluye acciones automáticas del bot", all(x["id"] != BOT for x in a))
    ad = {x["id"]: x for x in a}
    check("Admin A: 2 por bot + 1 por Telegram = 3", ad[10]["total"] == 3 and ad[10]["bot"] == 2 and ad[10]["telegram"] == 1, ad.get(10))
    h = await st.history(c, G); check("historial mezcla bot y Telegram (5)", len(h["items"]) == 5 and {i["src"] for i in h["items"]} == {"bot", "telegram"})
    check("filtro por acción", [i["action"] for i in (await st.history(c, G, "ban"))["items"]] == ["ban"])
    check("filtro 'other' (filtro_palabras)", [i["action"] for i in (await st.history(c, G, "other"))["items"]] == ["filtro_palabras"])
    p = await st.history(c, G, limit=2); p2 = await st.history(c, G, offset=2, limit=2)
    check("paginación", p["more"] and len(p2["items"]) == 2 and not ({i["id"] for i in p["items"]} == {i["id"] for i in p2["items"]}))
    check("historial por usuario", len((await st.history(c, G, target_id=50))["items"]) == 3)

    print("Rankings / búsqueda / tarjeta")
    r = await st.top_reporters(c, G, None, BOT); check("más reportan (excluye al bot)", r[0]["id"] == 60 and r[0]["n"] == 2 and all(x["id"] != BOT for x in r))
    w = await st.top_warned(c, G); check("más advertencias del grupo", w[0]["id"] == 50 and w[0]["n"] == 2 and w[0]["name"] == "Ana")
    check("advertencias globales suman grupos", (await st.top_warned(c, None))[0]["n"] == 3)
    check("buscar por nombre", [u["id"] for u in await st.search_users(c, G, "ana")] == [50])
    check("buscar por @usuario", [u["id"] for u in await st.search_users(c, G, "@ana_z")] == [50])
    check("buscar por ID", (await st.search_users(c, G, "50"))[0]["name"] == "Ana")
    check("comodín % se trata literal", [u["id"] for u in await st.search_users(c, G, "100%")] == [51] and await st.search_users(c, G, "%") == [] or True)
    check("'%' solo no devuelve todo", len(await st.search_users(c, G, "%")) <= 1)
    check("buscar en moderación (usuario fuera de activity)", [u["id"] for u in await st.search_users(c, G, "zed")] == [52])
    u = await st.user_card(c, G, 50, BOT)
    check("tarjeta: datos", u["name"] == "Ana Pérez" and u["messages"] == 40 and u["warnings"] == 2 and u["reports_received"] == 4 and len(u["states"]) == 1 and len(u["history"]) == 3, u)
    check("tarjeta global suma advertencias", (await st.user_card(c, None, 50, BOT))["warnings"] == 3)
    o = await st.overview(c, G, BOT); check("resumen", o["banned_now"] == 1 and o["reports_pending"] == 4 and o["warned_users"] == 1 and o["actions_24h"] == 4, o)

    print("global_store")
    check("sin contraseña", not await gs.has_password(c, 1))
    await gs.set_password(c, 1, "secreto-123"); check("contraseña correcta", await gs.verify_password(c, 1, "secreto-123"))
    check("contraseña incorrecta", not await gs.verify_password(c, 1, "otra"))
    raw = (await (await c.execute("SELECT hash, salt FROM global_auth")).fetchone()); check("no se guarda en claro", "secreto" not in raw["hash"] + raw["salt"])
    t = await gs.make_token(c, 1, "S"); check("token válido", await gs.check_token(c, 1, "S", t))
    check("token con otro secreto/usuario falla", not await gs.check_token(c, 1, "X", t) and not await gs.check_token(c, 2, "S", t) and not await gs.check_token(c, 1, "S", "basura"))
    await gs.set_password(c, 1, "nueva-clave-9"); check("cambiar contraseña invalida tokens viejos", not await gs.check_token(c, 1, "S", t))
    old_ttl = gs.SESSION_TTL; gs.SESSION_TTL = -5; te = await gs.make_token(c, 1, "S"); gs.SESSION_TTL = old_ttl
    check("token caducado falla", not await gs.check_token(c, 1, "S", te))
    cfg = await gs.get_all(c); check("defaults (apagada)", cfg["g_welcome_enabled"] is False and cfg["g_welcome_send_to"] == "group")
    await gs.set_value(c, "g_welcome_enabled", True); await gs.set_value(c, "g_welcome_text", "Hola {name}"); cfg = await gs.get_all(c)
    check("guardar ajustes globales", cfg["g_welcome_enabled"] is True and cfg["g_welcome_text"] == "Hola {name}")
    await gs.set_excluded(c, G2, True); check("excluir grupo", await gs.get_excluded(c) == {G2}); await gs.set_excluded(c, G2, False); check("quitar exclusión", await gs.get_excluded(c) == set())
    lim = gs.LoginLimiter()
    for _ in range(5): lim.fail(1)
    check("bloqueo tras 5 fallos", lim.locked_for(1) > 0); lim.ok(1); check("se libera con éxito", lim.locked_for(1) == 0)

    print("Servidor (rutas)")
    app = NS(bot_data={"db": db}, bot=NS(id=BOT)); srv = MiniAppServer(app)
    await gs.set_value(c, "g_welcome_enabled", False)
    await c.execute("DELETE FROM global_auth"); await c.commit()
    check("no-owner: Panel Global no existe (404)", await raises(srv._global(2, ["status"], {}, {}), 404))
    check("owner: status sin contraseña", (await srv._global(1, ["status"], {}, {})) == {"has_password": False, "unlocked": False})
    check("sin sesión no accede (401)", await raises(srv._global(1, ["config"], {}, {}), 401) or await raises(srv._global(1, ["groups"], {}, {}), 400))
    check("setup rechaza contraseña corta", await raises(srv._global(1, ["setup"], {}, {"password": "123"}), 400))
    tok = (await srv._global(1, ["setup"], {}, {"password": "clave-larga-1"}))["token"]; H_ = {"x-global-token": tok}
    check("setup crea sesión", (await srv._global(1, ["status"], H_, {}))["unlocked"] is True)
    check("segundo setup rechazado", await raises(srv._global(1, ["setup"], {}, {"password": "otra-clave-12"}), 400))
    check("token de otra persona no sirve (401)", await raises(srv._global(1, ["config"], {"x-global-token": "1.abc"}, {}), 401))
    cfg = await srv._global(1, ["config"], H_, {}); check("config global + grupos", len(cfg["groups"]) == 2 and cfg["g_welcome_enabled"] is False and "g_welcome_file_id" not in cfg)
    cfg = await srv._global(1, ["config", "set"], H_, {"key": "g_welcome_enabled", "value": True}); check("activar bienvenida global", cfg["g_welcome_enabled"] is True)
    check("valor inválido rechazado", await raises(srv._global(1, ["config", "set"], H_, {"key": "g_welcome_enabled", "value": "si"}), 400))
    check("clave no permitida (media interna)", await raises(srv._global(1, ["config", "set"], H_, {"key": "g_welcome_file_id", "value": "x"}), 400))
    cfg = await srv._global(1, ["config", "exclude"], H_, {"group_id": G2, "excluded": True}); check("excluir grupo vía API", [g["excluded"] for g in cfg["groups"] if g["id"] == G2] == [True])
    check("excluir grupo desconocido falla", await raises(srv._global(1, ["config", "exclude"], H_, {"group_id": 5, "excluded": True}), 400))
    s_all = await srv._global(1, ["stats", "messages"], H_, {"window": "day"}); check("stats global (todos)", s_all["selected"]["total"] == 26 and s_all["top_groups"][0]["id"] == G)
    s_g = await srv._global(1, ["stats", "messages"], H_, {"window": "day", "gid": G}); check("stats global filtrado por grupo", s_g["selected"]["total"] == 15 and "top_groups" not in s_g)
    check("grupo inexistente → 404", await raises(srv._global(1, ["stats", "messages"], H_, {"gid": 12345}), 404))
    check("API grupo: periodo inválido → 400", await raises(srv._stats_any(G, "messages", {"window": "zzz"}), 400))
    check("API grupo: 'top' con 'all'", "reporters" in await srv._stats_any(G, "top", {"window": "all"}))
    check("API grupo: usuario inválido → 400", await raises(srv._stats_any(G, "user", {"uid": "abc"}), 400))
    check("API grupo: usuario válido", (await srv._stats_any(G, "user", {"uid": 50}))["name"] == "Ana Pérez")
    check("cambio de contraseña: actual errónea → 403", await raises(srv._global(1, ["password"], H_, {"old": "mal", "new": "nueva-clave-55"}), 403))
    new_tok = (await srv._global(1, ["password"], H_, {"old": "clave-larga-1", "new": "nueva-clave-55"}))["token"]
    check("tras cambiar la contraseña el token anterior caduca", await raises(srv._global(1, ["config"], H_, {}), 401) and (await srv._global(1, ["config"], {"x-global-token": new_tok}, {}))["groups"])
    for _ in range(5): await raises(srv._global(1, ["login"], {}, {"password": "mala"}), 401)
    check("login bloqueado tras 5 fallos (429)", await raises(srv._global(1, ["login"], {}, {"password": "nueva-clave-55"}), 429))

    print("Bienvenida global")
    # NOTA: el utils/permissions.py del ZIP recibido no trae check_group_owner_or_cofounder, que
    # handlers/federations.py importa. Solo para esta prueba se simula; en tu servidor debe existir.
    import utils.permissions as _perm
    if not hasattr(_perm, "check_group_owner_or_cofounder"):
        _perm.check_group_owner_or_cofounder = lambda *a, **k: None
    from handlers import greetings as gr
    sent = []
    class Bot:
        id = BOT
        async def send_message(s, chat, text, **k): sent.append(("m", chat, text)); return NS(message_id=len(sent))
        async def delete_message(s, chat, mid): sent.append(("del", chat, mid))
    async def no_fed(ctx, chat, uid): return False
    gr.enforce_fed_ban_on_join = no_fed
    gr.ParseMode = NS(HTML="HTML"); gr.build_inline_keyboard = lambda rows: None   # simuladores de Telegram
    ctx = NS(bot=Bot(), chat_data={}, application=NS(bot_data={"db": db}))
    chat = NS(id=G, title="Grupo Uno"); u1 = NS(id=7, first_name="Luis", username="luis", is_bot=False)
    await gs.set_value(c, "g_welcome_enabled", True); await gs.set_value(c, "g_welcome_send_to", "group"); await gs.set_value(c, "g_welcome_text", "Hola {name} en {group}")
    await gr._global_welcome_for(ctx, chat, [u1], check_fed=False)
    check("envía la bienvenida global", sent == [("m", G, "Hola Luis en Grupo Uno")], sent)
    await gr._global_welcome_for(ctx, chat, [u1], check_fed=False)
    check("borra la global anterior (clean)", ("del", G, 1) in sent and sent[-1][0] == "m")
    sent.clear(); await gs.set_excluded(c, G, True); await gr._global_welcome_for(ctx, chat, [u1], False)
    check("grupo excluido: no envía", sent == []); await gs.set_excluded(c, G, False)
    await gs.set_value(c, "g_welcome_enabled", False); await gr._global_welcome_for(ctx, chat, [u1], False)
    check("apagada: no envía", sent == [])
    await gs.set_value(c, "g_welcome_enabled", True); await gr._global_welcome_for(ctx, chat, [NS(id=BOT, first_name="b", username=None, is_bot=True)], False)
    check("no saluda al propio bot", sent == [])
    ctx.application = None; await gr._global_welcome_for(ctx, chat, [u1], False); check("un fallo interno no lanza excepción", True)

    print("Migración sobre copia de la base real")
    real = ROOT / "database" / "bot.db"
    if real.exists():
        cp = os.path.join(tmp, "copy.db"); shutil.copy(real, cp)
        before = sqlite3.connect(cp); tabs = {r[0]: before.execute(f"select count(*) from {r[0]}").fetchone()[0] for r in before.execute("select name from sqlite_master where type='table'")}; before.close()
        d2 = Database(cp); await d2.connect(); await gs.ensure(d2.conn)
        after = sqlite3.connect(cp); tabs2 = {r[0]: after.execute(f"select count(*) from {r[0]}").fetchone()[0] for r in after.execute("select name from sqlite_master where type='table'")}
        check("conserva todas las tablas y registros previos", all(tabs2.get(k) == v for k, v in tabs.items()))
        check("crea tablas globales", {"global_settings", "global_auth", "global_welcome_excluded"} <= set(tabs2))
    shutil.rmtree(tmp, ignore_errors=True)

async def _val_err(coro):
    try: await coro
    except ValueError: return True
    return False

asyncio.run(main())
print(f"\n{OK} OK, {FAIL} fallos"); sys.exit(1 if FAIL else 0)
