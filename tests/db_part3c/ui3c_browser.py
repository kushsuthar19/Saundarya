"""Part 3C screen test in a real browser (Playwright Chromium) against the test
server (serve3c.py). Usage: ui3c_browser.py <before|after>
Checks: client list pages, apostrophe names on buttons, appointment dates
DD/MM/YYYY and days newest first, clash warning, a saved service/staff that is
not in the dropdown, the Daily Entry advance line. Its own data uses phones
9000032092-93 and is removed at the end. 'after' ends with RESULT: ALL PASS."""
import os, sys, json
from datetime import timedelta
import httpx
from playwright.sync_api import sync_playwright
from backend.core.ist import today_ist

TAG = sys.argv[1]; AFTER = TAG == "after"
B = {"after": "http://127.0.0.1:8040", "before": "http://127.0.0.1:8041"}[TAG]
TD = today_ist()
def dstr(n): return str(TD + timedelta(days=n))
def ddmm(s): return f"{s[8:10]}/{s[5:7]}/{s[:4]}"
P1, P2 = "9000032092", "9000032093"
def sql(q=""):
    r = httpx.get(B + "/api/_test/sql", params={"q": q}, timeout=60).json()
    assert r["schema"] == "PURCHASE_TEST", f"WRONG SCHEMA {r['schema']}"; return r["rows"]
sql()
creds = {l.split("\t")[0]: l.split("\t")[2].strip() for l in open(os.environ["TEST_LOGINS"]) if not l.startswith("#")}
api = httpx.Client(base_url=B + "/api/v1", timeout=60)
api.headers["Authorization"] = "Bearer " + api.post("/auth/login", json={"username": "testowner", "password": creds["testowner"]}).json()["access_token"]
RES = []
def check(name, observed, ok):
    RES.append({"check": name, "observed": observed, "ok": ok if AFTER else None})
    print(f"  {('PASS ' if ok else 'FAIL ') if AFTER else ''}{name}: {observed}")

def wipe():
    for p in (P1, P2):
        sql(f"DELETE FROM entry_items WHERE entry_id IN (SELECT id FROM daily_entries WHERE phone='{p}' OR client_id IN (SELECT id FROM clients WHERE phone='{p}'))")
        sql(f"DELETE FROM daily_entries WHERE phone='{p}' OR client_id IN (SELECT id FROM clients WHERE phone='{p}')")
        sql(f"DELETE FROM appointments WHERE phone='{p}'")
        sql(f"DELETE FROM wa_log WHERE phone='{p}' OR client_id IN (SELECT id FROM clients WHERE phone='{p}')")
        sql(f"DELETE FROM clients WHERE phone='{p}'")
wipe()

NAME = "P3C O'Brien"
api.post("/clients", json={"name": NAME, "phone": P1, "client_type": "Regular"})
srow = sql("SELECT id, name FROM staff WHERE is_active=1 ORDER BY id FETCH FIRST 1 ROW ONLY")[0]
SID, SNAME = int(srow[0]), srow[1]
def appt(**k):
    body = {"client_name": NAME, "phone": P1, "service": "Facial", "appt_date": dstr(2), "appt_time": "16:00",
            "staff_id": SID, "staff_name": SNAME, "advance": 0, "status": "Confirmed", **k}
    return api.post("/appointments", json=body).json()["id"]
A_MAIN = appt()
A_RARE = appt(service="P3C Rare Service", appt_date=dstr(1), appt_time="11:00")
A_OLDST = appt(staff_id=None, staff_name="P3C Old Staff", appt_date=dstr(1), appt_time="12:00")
if AFTER:
    api.post("/appointments", json={"client_name": "P3C Advance", "phone": P2, "service": "Facial", "appt_date": dstr(3),
                                    "appt_time": "10:00", "advance": 300, "advance_pay_method": "Cash", "status": "Confirmed"})

DIALOGS, ERRORS = [], []
with sync_playwright() as p:
    br = p.chromium.launch(); pg = br.new_context(bypass_csp=True).new_page()
    pg.on("dialog", lambda d: (DIALOGS.append(d.message), d.dismiss()))
    pg.on("pageerror", lambda e: ERRORS.append(str(e)[:160]))
    pg.goto(B + "/"); pg.wait_for_load_state("networkidle")
    pg.fill("#lm-user", "testowner"); pg.fill("#lm-pass", creds["testowner"]); pg.click("#lm-btn")
    pg.wait_for_function("typeof _token!=='undefined' && _token"); pg.wait_for_load_state("networkidle")
    def go(sec):
        pg.locator(f"[onclick*=\"go(this,'{sec}')\"]").first.click(); pg.wait_for_load_state("networkidle"); pg.wait_for_timeout(700)

    # ── M1 client list pages ──
    def wait_js(js, ms=20000):
        try: pg.wait_for_function(js, timeout=ms)
        except Exception: pass
    go("clients")
    wait_js("()=>document.querySelectorAll('#cl-tbody tr').length>=200")
    wait_js("()=>{const p=document.getElementById('cl-pager');return p&&p.innerText.includes(' of ')}", 8000)
    pg.wait_for_load_state("networkidle"); pg.wait_for_timeout(2500)   # the screen's own first loads finish
    pager = pg.locator("#cl-pager")
    t1 = pager.inner_text() if pager.count() and pager.is_visible() else "(no pager)"
    rows1 = pg.locator("#cl-tbody tr").count()
    t2 = "(no pager)"
    if pager.count() and pager.is_visible():
        pager.locator("button", has_text="Next").click()
        wait_js("()=>document.getElementById('cl-pager').innerText.includes('201–')")
        t2 = pager.inner_text()
    check("M1 client list: rows on page 1, pager text", f"{rows1} rows; '{t1[-22:]}' -> after Next '{t2[-22:]}'",
          rows1 == 200 and "1–200 of" in t1 and "201–400 of" in t2)

    # ── M8 apostrophe name on the client buttons ──
    pg.fill("#crm-search", "O'Brien")
    wait_js("()=>{const r=document.querySelectorAll('#cl-tbody tr');return r.length>=1&&r.length<5&&r[0].innerText.includes(\"O'Brien\")}")
    pg.wait_for_timeout(1500)
    row = pg.locator("#cl-tbody tr", has_text="O'Brien").first
    n0, e0 = len(DIALOGS), len(ERRORS)
    if row.count():
        row.locator("[onclick^='toggleRowMenu(']").first.click(); pg.wait_for_timeout(300)   # the ⋮ menu
        row.locator("[onclick^='deleteClient(']").first.click(); pg.wait_for_timeout(500)
    got = DIALOGS[n0:]
    check("M8 client Delete button, name O'Brien", (got[0][:40] if got else "no question shown") + (f"; page error: {ERRORS[e0:]}" if ERRORS[e0:] else ""),
          bool(got) and "O'Brien" in got[0] and not ERRORS[e0:])

    # ── appointments list: DD/MM/YYYY, newest day first, apostrophe delete ──
    go("appt")
    body = pg.locator("#a-tbody").inner_text()
    i2, i1 = body.find(ddmm(dstr(2))), body.find(ddmm(dstr(1)))
    check("19 dates shown DD/MM/YYYY", f"'{ddmm(dstr(2))}' shown: {i2 >= 0}", i2 >= 0)
    same_month = dstr(1)[:7] == dstr(2)[:7]
    check("19 days newest first in the month", f"{dstr(2)} row before {dstr(1)} row: {0 <= i2 < i1}" + ("" if same_month else " (month boundary: skipped)"),
          (0 <= i2 < i1) if same_month else True)
    n0, e0 = len(DIALOGS), len(ERRORS)
    pg.locator(f"[onclick^='deleteAppt({A_MAIN},']").first.click(); pg.wait_for_timeout(500)
    got = DIALOGS[n0:]
    check("M8 appointment Delete button, name O'Brien", (got[0][:45] if got else "no question shown") + (f"; page error: {ERRORS[e0:]}" if ERRORS[e0:] else ""),
          bool(got) and "O'Brien" in got[0] and not ERRORS[e0:])

    # ── Q5 saved service / staff not in the dropdown ──
    pg.locator(f"[onclick='editAppt({A_RARE})']").first.click(); pg.wait_for_load_state("networkidle"); pg.wait_for_timeout(600)
    svc = pg.eval_on_selector("#a-svc", "e=>e.value")
    check("Q5 edit keeps a service not in the dropdown", f"service box: '{svc}'", svc == "P3C Rare Service")
    pg.locator(f"[onclick='editAppt({A_OLDST})']").first.click(); pg.wait_for_load_state("networkidle"); pg.wait_for_timeout(600)
    stf = pg.eval_on_selector("#a-staff", "e=>e.value")
    check("Q5 edit keeps a staff not in the dropdown", f"staff box: '{stf}'", stf == "P3C Old Staff")

    # ── A1 clash warning ──
    pg.evaluate("()=>{clearAppt();const b=v('appt-save-btn');b.setAttribute('onclick','saveAppt()');}")
    pg.fill("#a-name", "P3C Clash"); pg.fill("#a-phone", P1); pg.fill("#a-date", dstr(2)); pg.fill("#a-time", "16:00")
    pg.evaluate(f"""()=>{{const s=v('a-staff');for(let i=0;i<s.options.length;i++){{const o=s.options[i];
                  if(String(o.dataset?.id)==='{SID}'||o.text==={json.dumps(SNAME)}){{s.selectedIndex=i;break;}}}}}}""")
    n0 = len(DIALOGS)
    pg.locator("#appt-save-btn").click(); pg.wait_for_load_state("networkidle"); pg.wait_for_timeout(900)
    got = DIALOGS[n0:]
    saved = int(sql(f"SELECT COUNT(*) FROM appointments WHERE client_name='P3C Clash'")[0][0])
    want = f"{SNAME} already has an appointment at 4:00 PM. Save anyway?"
    check("A1 clash: question / saved after 'Cancel'", f"{got[0] if got else 'no question'}; saved {saved}", got == [want] and saved == 0)

    # ── A2/Q3 Daily Entry takes the appointment advance off ──
    if AFTER:
        go("daily")
        pg.fill("#de-ph", P2); pg.wait_for_load_state("networkidle"); pg.wait_for_timeout(2000)
        lines = pg.evaluate("()=>selectedSvcs.map(s=>s.name+' '+s.price)")
        check("A2 Daily Entry: advance line added from the phone", lines, any(l.startswith("Less: appointment advance") and l.endswith("-300") for l in lines))
    check("no page errors", ERRORS or "none", not ERRORS)
    br.close()

wipe()
json.dump(RES, open(f"ui3c_{TAG}.json", "w"), indent=1, default=str)
if AFTER:
    bad = [r for r in RES if not r["ok"]]
    print(f"\n{len(RES) - len(bad)} pass, {len(bad)} fail")
    print("RESULT: ALL PASS" if not bad else "RESULT: FAILURES")
    sys.exit(1 if bad else 0)
