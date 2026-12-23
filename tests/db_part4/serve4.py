"""Test server for Part 4 on PURCHASE_TEST. Usage: serve4.py <port>
Code comes from PYTHONPATH (repo = new code, scratchpad/before4 = f84582b).
Small pool (max 3). WhatsApp is ALWAYS faked (nothing is sent).
Test-only routes:
  /api/_test/sql       schema-guarded SQL
  /api/_test/fail      ?sql=<regex>: the next SQL statement matching it (on a
                       request's own connection) raises, as if the DB failed
                       half way. ?sql= (empty) turns it off.
  /api/_test/wa_calls  fake WhatsApp sends so far (?clear=1 empties the list)
  /api/_test/job       ?name=night|winback|winback_30|morning|appt_reminder: run
                       that scheduled job now (morning = the 09:05 job, which
                       ends with the appointment reminder)
  /api/_test/setting   ?appt_campaign=<name>: pretend AISENSY_CAMPAIGN_APPT_REMINDER
                       is set (empty = not set)"""
import asyncio, re, sys, functools
import oracledb
import uvicorn
from fastapi import Depends
from backend import main as bm
from backend.core import database as dbm
bm.start_scheduler = lambda: None; bm.stop_scheduler = lambda: None
bm.init_pool = functools.partial(dbm.init_pool, min_size=1, max_size=3)
from backend.main import app
from backend.core.database import get_db
import backend.routers.main_routers as mr
import backend.routers.entries as ent
import backend.routers.clients as clr
import backend.services.whatsapp_service as was
import backend.services.scheduler as sch

TEST_PHONE_PREFIX = "9000034"   # this test's own clients
WA_CALLS = []

async def _fake_wa(db, destination, template_key, *a, **k):
    WA_CALLS.append({"phone": str(destination)[-10:], "key": template_key, "client_id": k.get("client_id")})
    # like the real sender, log it in wa_log (only for this test's clients,
    # so other test data is not touched)
    if str(destination)[-10:].startswith(TEST_PHONE_PREFIX) and db is not None:
        try:
            cur = db.cursor()
            await cur.execute(
                """INSERT /*+ DISABLE_PARALLEL_DML */ INTO wa_log (phone, type, ref_id, message, status, client_id, template_key)
                   VALUES (:1,'template',:2,'P4 fake send','sent',:3,:4)""",
                [str(destination), k.get("ref_id"), k.get("client_id"), template_key])
            await db.commit()
        except Exception as e:
            WA_CALLS.append({"log_error": str(e)[:80]})
    return {"success": True, "ok": True, "fake": True}
async def _fake_msg(*a, **k):
    WA_CALLS.append({"msg": str(a[0])[:20] if a else ""}); return {"success": True, "ok": True, "fake": True}
for mod in (mr, ent, clr, was, sch):
    if hasattr(mod, "send_whatsapp_template"): mod.send_whatsapp_template = _fake_wa
    if hasattr(mod, "send_whatsapp_message"): mod.send_whatsapp_message = _fake_msg

# ── failure injection on a request's own connection ─────────────────────────
FAIL = {"re": None}

class _Cur:
    def __init__(self, c): self._c = c
    def __getattr__(self, n): return getattr(self._c, n)
    async def execute(self, sql, *a, **k):
        if FAIL["re"] and re.search(FAIL["re"], " ".join(str(sql).split()), re.I):
            FAIL["re"] = None   # once
            raise oracledb.DatabaseError("injected test failure")
        return await self._c.execute(sql, *a, **k)

class _Conn:
    def __init__(self, c): self._c = c
    def __getattr__(self, n): return getattr(self._c, n)
    def cursor(self, *a, **k): return _Cur(self._c.cursor(*a, **k))

async def _db_wrapped():
    async for conn in get_db():
        yield _Conn(conn)
app.dependency_overrides[get_db] = _db_wrapped

async def _fail(sql: str = ""):
    FAIL["re"] = sql or None
    return {"fail": FAIL["re"]}

# ── other test routes ───────────────────────────────────────────────────────
async def _sql(q: str = "", db=Depends(get_db)):
    cur = db.cursor(); await cur.execute("SELECT SYS_CONTEXT('USERENV','CURRENT_SCHEMA') FROM dual"); s = (await cur.fetchone())[0]
    if s != "PURCHASE_TEST": return {"schema": s}
    rows = None
    if q:
        await cur.execute(q)
        if cur.description: rows = [[None if v is None else str(v) for v in r] for r in await cur.fetchall()]
        else: await db.commit()
    return {"schema": s, "rows": rows}

async def _wa_calls(clear: int = 0):
    out = list(WA_CALLS)
    if clear: WA_CALLS.clear()
    return out

async def _setting(appt_campaign: str = ""):
    sch.settings.AISENSY_CAMPAIGN_APPT_REMINDER = appt_campaign
    sch.TEMPLATE_CAMPAIGNS[getattr(sch, "APPT_REMINDER_KEY", "appt_reminder")] = appt_campaign
    return {"appt_campaign": appt_campaign}

async def _job(name: str):
    fn = {"night": sch.run_membership_inactivity_job, "winback": sch.run_winback_job,
          "winback_30": sch.run_winback_30_job, "morning": sch.run_membership_expiry_job,
          "appt_reminder": getattr(sch, "run_appt_reminder_job", None)}[name]
    if fn is None:
        return {"ran": None, "missing": name}
    await fn()
    return {"ran": name}

for path, fn in (("/api/_test/sql", _sql), ("/api/_test/fail", _fail), ("/api/_test/wa_calls", _wa_calls),
                 ("/api/_test/job", _job), ("/api/_test/setting", _setting)):
    app.add_api_route(path, fn, methods=["GET", "POST"]); app.router.routes.insert(0, app.router.routes.pop())

def _schema_guard():
    """Refuse to start unless the settings point at the test schema."""
    from backend.core.config import settings as st
    async def chk():
        c = await oracledb.connect_async(user=st.ORACLE_USER, password=st.ORACLE_PASSWORD, dsn=st.ORACLE_DSN,
                                         config_dir=st.ORACLE_WALLET_DIR, wallet_location=st.ORACLE_WALLET_DIR,
                                         wallet_password=st.ORACLE_WALLET_PASSWORD, tcp_connect_timeout=15)
        try:
            cur = c.cursor(); await cur.execute("SELECT SYS_CONTEXT('USERENV','CURRENT_SCHEMA') FROM dual")
            return (await cur.fetchone())[0]
        finally:
            await c.close()
    schema = asyncio.run(chk())
    if schema != "PURCHASE_TEST":
        sys.exit(f"Refusing to start: schema is {schema}, not PURCHASE_TEST. These tests write data.")
    print("schema check: PURCHASE_TEST")
_schema_guard()

uvicorn.run(app, host="127.0.0.1", port=int(sys.argv[1]), log_level="warning")
