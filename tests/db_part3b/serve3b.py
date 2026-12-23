"""Test server for Part 3B on PURCHASE_TEST. Usage: serve3b.py <port>
Code comes from PYTHONPATH (repo = new code, scratchpad/before = 28453d9).
Small pool (max 3). WhatsApp is ALWAYS faked (nothing is sent).
Test-only routes: /api/_test/sql (schema-guarded), /api/_test/fail (inject a
failure half way through a bridal write), /api/_test/wa_calls, /api/_test/autocomplete."""
import asyncio, sys, functools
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
import backend.services.whatsapp_service as was

WA_CALLS = []
async def _fake_wa(*a, **k):
    WA_CALLS.append({"args": [str(x)[:40] for x in a[1:3]]}); return {"ok": True, "fake": True}
async def _fake_msg(*a, **k):
    WA_CALLS.append({"msg": str(a[0])[:20]}); return {"ok": True, "fake": True}
for mod in (mr, ent, was):
    if hasattr(mod, "send_whatsapp_template"): mod.send_whatsapp_template = _fake_wa
    if hasattr(mod, "send_whatsapp_message"): mod.send_whatsapp_message = _fake_msg

async def _sql(q: str = "", db=Depends(get_db)):
    cur = db.cursor(); await cur.execute("SELECT SYS_CONTEXT('USERENV','CURRENT_SCHEMA') FROM dual"); s = (await cur.fetchone())[0]
    if s != "PURCHASE_TEST": return {"schema": s}
    rows = None
    if q:
        await cur.execute(q)
        if cur.description: rows = [[None if v is None else str(v) for v in r] for r in await cur.fetchall()]
        else: await db.commit()
    return {"schema": s, "rows": rows}

ORIG = {k: getattr(mr, k) for k in ("_bridal_payment_row", "_reverse_beauty_points") if hasattr(mr, k)}

async def _fail(where: str = "off"):
    for k, f in ORIG.items(): setattr(mr, k, f)
    if where == "payrow":
        # last step of create / record payment / edit: booking, bill and
        # total spent are already written when this fails
        async def boom(*a, **k): raise RuntimeError("injected test failure (payment-history row)")
        mr._bridal_payment_row = boom
    elif where == "delete":
        # second bill of a booking delete: the first bill, its total spent
        # change and its items are already gone when this fails
        n = {"c": 0}
        async def boom2(cursor, client_id, inv_no):
            n["c"] += 1
            if n["c"] >= 2: raise RuntimeError("injected test failure (delete, 2nd bill)")
            return await ORIG["_reverse_beauty_points"](cursor, client_id, inv_no)
        mr._reverse_beauty_points = boom2
    return {"fail": where}

async def _wa_calls(): return WA_CALLS

async def _digest(fn_date: str, db=Depends(get_db)):
    return await mr._build_bridal_date_digest(fn_date, db.cursor())

for path, fn in (("/api/_test/sql", _sql), ("/api/_test/fail", _fail), ("/api/_test/wa_calls", _wa_calls),
                 ("/api/_test/digest", _digest)):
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
