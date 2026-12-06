"""
Prueba offline (sin red, sin Telegram, sin pagos reales) de la lógica de publicidad:
idempotencia de pagos, renovación, puente con el motor recurrente, vencimiento y recuperación.
Usa stubs de telegram/httpx/aiosqlite SOLO si no están instalados.  python scripts/test_ads_offline.py
"""
import asyncio, os, sys, time, types, sqlite3, tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.update(BOT_TOKEN="1:x", OWNER_IDS="1", DATABASE_PATH="database/_t.db", ADS_TARGET_CHAT_ID="-100123", ADMIN_IDS="1")

def stub(name, **attrs):
    if name in sys.modules: return
    m = types.ModuleType(name); m.__dict__.update(attrs); sys.modules[name] = m
try:
    import aiosqlite  # noqa
except ImportError:
    class Cur:
        def __init__(s, c): s.c = c; s.rowcount = c.rowcount; s.lastrowid = c.lastrowid
        async def fetchone(s): return s.c.fetchone()
        async def fetchall(s): return s.c.fetchall()
    class Conn:
        row_factory = None
        def __init__(s, p): s.d = sqlite3.connect(p); s.d.row_factory = sqlite3.Row
        async def execute(s, q, p=()): return Cur(s.d.execute(q, p))
        async def executescript(s, q): s.d.executescript(q)
        async def commit(s): s.d.commit()
        async def rollback(s): s.d.rollback()
        async def close(s): s.d.close()
    async def connect(p): return Conn(p)
    stub("aiosqlite", connect=connect, Row=sqlite3.Row, Connection=Conn)
stub("httpx", AsyncClient=object)
class _Any:
    def __init__(s, *a, **k): pass
for n in ("telegram", "telegram.ext", "telegram.error", "telegram.constants"):
    stub(n)
sys.modules["telegram"].InlineKeyboardButton = _Any; sys.modules["telegram"].InlineKeyboardMarkup = _Any
sys.modules["telegram"].LabeledPrice = _Any
for a in ("Application", "ContextTypes"): setattr(sys.modules["telegram.ext"], a, object)
sys.modules["telegram.error"].TelegramError = Exception

# handlers.recurring falso: registra qué se programa (el real exige python-telegram-bot)
sched = {}
rec = types.ModuleType("handlers.recurring")
rec.INTERVAL_OPTIONS = [("30 min", 1800), ("1 h", 3600), ("2 h", 7200)]
rec.schedule_recurring_job = lambda app, rid, iv, first=None: sched.__setitem__(rid, (iv, first))
rec.unschedule_recurring_job = lambda app, rid: sched.pop(rid, None)
sys.modules["handlers.recurring"] = rec

import database, ads_config
from ads_store import AdsStore
from payments.base import PaymentProvider, Quote, Prepared, VerifyResult
from services.ads_subscriptions import AdsService

class FakeProv(PaymentProvider):
    code, label = "stars", "Stars"
    async def quote(s, usd, stars, cfg): return Quote(stars, "XTR")
    async def prepare(s, o, cfg, st, bot): return Prepared("x", invoice=True)
    async def verify(s, o, cfg, st): return VerifyResult("pending")
class Bot:
    sent = []
    async def send_message(s, chat, text, **k): s.sent.append((chat, text)); return types.SimpleNamespace(message_id=1)
    async def delete_message(s, *a): pass
    async def send_document(s, *a, **k): s.sent.append(("doc", a[0]))
async def main():
    path = tempfile.mktemp(suffix=".db"); db = database.Database(path); await db.connect()
    store = AdsStore(db); await store.setup()
    cfg = ads_config.load_ads_config(); object.__setattr__(cfg, "receipts_dir", Path(tempfile.mkdtemp()))
    app = types.SimpleNamespace(bot=Bot(), job_queue=None, bot_data={})
    svc = AdsService(app, db, store, cfg, {"stars": FakeProv()})
    await store.register_user(42, "cli", "Cliente")

    # 1) pedido -> confirmación idempotente (mismo evento 2 veces => 1 sola suscripción)
    order, _ = await svc.create_order(42, "stars", "mensual", True)
    assert order["amount_native"] == 1200, order["amount_native"]
    sid1 = await svc.confirm_payment(order["id"], "CHG1")
    sid2 = await svc.confirm_payment(order["id"], "CHG1")
    assert sid1 and sid2 is None
    assert len(await store.user_subscriptions(42)) == 1
    # 2) la misma transacción NO puede confirmar otro pedido
    o2, _ = await svc.create_order(42, "stars", "quincenal", False)
    assert await svc.confirm_payment(o2["id"], "CHG1") is None
    assert (await store.get_payment(o2["id"]))["status"] == "pending"
    sub = await store.get_subscription(sid1)
    assert svc.premium_active(sub) and abs(sub["expires_at"] - time.time() - 30 * 86400) < 5
    assert (await store.get_receipt_by_payment(order["id"])) is not None
    # 3) sin anuncio aprobado no hay fila recurrente; con aprobación sí, enlazada al dueño/suscripción
    await svc.sync_campaign(sid1); assert not sched
    await store.save_ad(42, sid1, content_type="text", text="Hola", status="draft")
    assert await svc.submit_ad(sid1) == "pending"          # revisión activada por defecto
    await svc.approve_ad((await store.get_ad(sid1))["id"])
    camp = await store.get_campaign(sid1); r = await db.get_recurring_message(camp["recurring_id"])
    assert r.subscription_id == sid1 and r.owner_user_id == 42 and r.enabled and r.delete_previous
    assert sched[r.id][0] == 3600 and (await db.get_recurring_messages(-100123)) == []  # oculto en moderación
    assert await svc.can_publish(r)
    # 4) frecuencia: 30 min permitido solo con premium vigente
    assert await svc.set_interval(sid1, 1800) and sched[r.id][0] == 1800
    # 5) pausa/reanuda; admin pausa no la reanuda el cliente
    await svc.set_paused(sid1, True); assert r.id not in sched and not await svc.can_publish(r)
    await svc.set_paused(sid1, True, by_admin=True); assert not await svc.set_paused(sid1, False)
    await svc.set_paused(sid1, False, by_admin=True); assert r.id in sched
    # 6) renovación anticipada suma días al vencimiento previo; sin premium => baja a 60 min
    old_exp = sub["expires_at"]
    o3, _ = await svc.create_order(42, "stars", "quincenal", False, renew_sub_id=sid1)
    await svc.confirm_payment(o3["id"], "CHG3")
    sub = await store.get_subscription(sid1); assert sub["expires_at"] == old_exp + 15 * 86400
    assert sub["premium_until"] == old_exp  # premium conserva su vigencia original
    # 7) vencimiento: se detiene, se conserva el anuncio, renovar reanuda
    await store.update_subscription(sid1, expires_at=int(time.time()) - 5, premium_until=None)
    await svc.housekeeping_job()
    assert (await store.get_subscription(sid1))["status"] == "expired" and r.id not in sched
    assert (await store.get_ad(sid1))["text"] == "Hola" and not await svc.can_publish(r)
    o4, _ = await svc.create_order(42, "stars", "mensual", False, renew_sub_id=sid1)
    await svc.confirm_payment(o4["id"], "CHG4")
    sub = await store.get_subscription(sid1)
    assert sub["status"] == "active" and abs(sub["expires_at"] - time.time() - 30 * 86400) < 5  # vencido: cuenta desde hoy
    assert r.id in sched and sched[r.id][0] == 3600  # sin premium vigente => 60 min
    # 8) recuperación: pago confirmado sin suscripción (caída) se aplica una sola vez
    o5, _ = await svc.create_order(42, "stars", "quincenal", False)
    await store.claim_confirmation(o5["id"], "CHG5")
    await store.update_payment(o5["id"], confirmed_at=int(time.time()) - 600)
    n = len(await store.user_subscriptions(42)); await svc.housekeeping_job(); await svc.housekeeping_job()
    assert len(await store.user_subscriptions(42)) == n + 1
    # 9) estadísticas reales
    st = await store.stats(); assert st["sales"] == 4 and st["renewals"] == 2 and st["subs_active"] == 2, st
    print("OK: todas las comprobaciones de publicidad pasaron")
asyncio.run(main())
