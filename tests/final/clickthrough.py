"""Final click-through in a real browser against the test server (serve4.py on
8060, PURCHASE_TEST, WhatsApp faked). Usage (test settings loaded):
    python3 clickthrough.py
Owner and staff, computer (1366x850) and phone (390x844) size. For each:
log in with the login form; open every menu item the role can see (section
passwords / attendance PIN from the test settings, never printed); click every
visible button, tab and menu in it (not delete / logout / lock / day off /
upload / print-PDF / WhatsApp send; those are covered by the part tests),
close each popup again; then save real forms (inquiry, client, appointment,
bill, and for the owner a bridal booking) and check they reached the database.
Console errors, page errors and server 5xx answers are collected.
Test data uses phones 90000350xx and is removed at the end.
Prints RESULT: ALL PASS."""
import os, re, sys, json
from datetime import timedelta
import httpx
from playwright.sync_api import sync_playwright
from backend.core.ist import today_ist

B = os.environ.get("CT_BASE", "http://127.0.0.1:8060")
TOM = str(today_ist() + timedelta(days=1))
PW = {k: os.environ.get(f"SECTION_PW_{k.upper()}", "") for k in ("staff", "revenue", "reports", "attendance")}
creds = {l.split("\t")[0]: l.split("\t")[2].strip() for l in open(os.environ["TEST_LOGINS"]) if not l.startswith("#")}
def sql(q=""):
    r = httpx.get(B + "/api/_test/sql", params={"q": q}, timeout=60).json()
    assert r["schema"] == "PURCHASE_TEST", f"WRONG SCHEMA {r['schema']}"; return r["rows"]
sql(); print("schema: PURCHASE_TEST")
MINE = "REGEXP_LIKE(REGEXP_REPLACE({c},'[^0-9]',''),'90000350[0-9]{{2}}$')"
def mine(c): return MINE.format(c=c)
def wipe():
    for (bid,) in sql(f"SELECT id FROM bridal_bookings WHERE {mine('phone')}") or []:
        for t in ("bridal_payments", "bridal_functions"): sql(f"DELETE FROM {t} WHERE booking_id={bid}")
        sql(f"DELETE FROM bridal_bookings WHERE id={bid}")
    cl = f"SELECT id FROM clients WHERE {mine('phone')}"
    sql(f"DELETE FROM entry_items WHERE entry_id IN (SELECT id FROM daily_entries WHERE {mine('phone')} OR client_id IN ({cl}))")
    sql(f"DELETE FROM daily_entries WHERE {mine('phone')} OR client_id IN ({cl})")
    sql(f"DELETE FROM appointments WHERE {mine('phone')}")
    sql(f"DELETE FROM wa_log WHERE {mine('phone')} OR client_id IN ({cl})")
    sql(f"DELETE FROM clients WHERE {mine('phone')}")
    sql(f"DELETE FROM system_config WHERE config_key IN (SELECT 'inquiry_meta:'||id FROM inquiries WHERE {mine('phone')})")
    sql(f"DELETE FROM inquiries WHERE {mine('phone')}")
wipe()

SKIP = re.compile(r"delete|remove|logout|lockSec|dayoff|DayOff|upload|print|pdf|Pdf|PDF|send|Wa\(|whatsapp|WhatsApp|"
                  r"save|Save|submit|record|pay\(|Pay\(|adjSalary|enrol|renew|redeem|refund|cancel|Cancel|status|Status|"
                  r"tel:|window\.open|download|export|reset|clearAll|markAll|punch|checkAttPin|checkPw|toggleDark", re.I)
RES, ROWS = [], []
def check(name, observed, ok):
    RES.append(ok); print(f"  {'PASS' if ok else 'FAIL'} {name}: {observed}")

def run(p, role, user, view):
    tag = f"{role}/{view}"
    size = {"computer": {"width": 1366, "height": 850}, "phone": {"width": 390, "height": 844}}[view]
    ctx = p.chromium.launch().new_context(viewport=size, is_mobile=(view == "phone"), has_touch=(view == "phone"))
    pg = ctx.new_page()
    cons, perr, s5, dialogs = [], [], [], []
    pg.on("console", lambda m: cons.append(m.text[:160]) if m.type == "error" else None)
    pg.on("pageerror", lambda e: perr.append(str(e)[:160]))
    pg.on("response", lambda r: s5.append(f"{r.status} {r.request.method} {r.url.split('/api/v1')[-1][:70]}") if r.status >= 500 else None)
    pg.on("dialog", lambda d: (dialogs.append(d.message[:60]), d.dismiss()))
    ctx.on("page", lambda newp: newp.close())
    pg.goto(B + "/"); pg.wait_for_load_state("networkidle")
    pg.fill("#lm-user", user); pg.fill("#lm-pass", creds[user]); pg.click("#lm-btn")
    pg.wait_for_function("()=>!!_token", timeout=20000); pg.wait_for_timeout(2500)
    ok_login = pg.evaluate("()=>_role") == ("admin" if role == "owner" else "staff")
    secs = pg.evaluate("""()=>[...document.querySelectorAll('.nb[data-sec]')].filter(b=>getComputedStyle(b).display!=='none').map(b=>b.dataset.sec)""")
    opened, clicks, gates = [], 0, []
    for sid in secs:
        pg.evaluate(f"()=>document.querySelector('.nb[data-sec=\"{sid}\"]').click()"); pg.wait_for_timeout(900)
        if pg.evaluate(f"()=>{{const g=document.getElementById('{sid}-gate');return !!g&&getComputedStyle(g).display!=='none'}}"):
            pg.evaluate(f"([id,pw])=>{{v(id+'-pw').value=pw;}}", [sid, PW.get(sid, "")])
            pg.evaluate(f"async()=>await checkPw('{sid}')"); pg.wait_for_timeout(1500)
            gates.append((sid, pg.evaluate(f"()=>getComputedStyle(document.getElementById('{sid}-content')).display!=='none'")))
        if sid == "staff" and pg.evaluate("()=>!!v('att-pin')&&v('att-pin').offsetParent!==null"):
            pg.evaluate("(pw)=>{v('att-pin').value=pw;}", PW["attendance"])
            pg.evaluate("async()=>{try{await checkAttPin()}catch(e){}}"); pg.wait_for_timeout(1200)
        if pg.evaluate(f"()=>document.getElementById('sec-{sid}').classList.contains('on')"): opened.append(sid)
        # every visible clickable thing in this screen
        n = pg.evaluate(f"""()=>{{
            const sec=document.getElementById('sec-{sid}');
            const els=[...sec.querySelectorAll('button,.btab,[onclick]')].filter(e=>e.offsetParent!==null&&!e.disabled);
            els.forEach((e,i)=>e.setAttribute('data-ct',i)); return els.length}}""")
        for i in range(min(n, 80)):
            el = pg.query_selector(f"#sec-{sid} [data-ct='{i}']")
            if not el: continue
            desc = (el.get_attribute("onclick") or "") + " " + (el.inner_text() or "")[:40]
            if SKIP.search(desc) or not el.is_visible(): continue
            try:
                el.click(timeout=2500); clicks += 1
            except Exception:
                try: pg.evaluate("(e)=>e.click()", el); clicks += 1
                except Exception: pass
            pg.wait_for_timeout(250)
            # close any popup it opened, stay on this screen
            pg.evaluate("""()=>{document.querySelectorAll('.modal-ov.show').forEach(m=>{const c=m.querySelector('.modal-close');if(c)c.click();m.classList.remove('show')});
                               document.querySelectorAll('.row-dropdown-menu').forEach(m=>m.style.display='none');}""")
            if not pg.evaluate(f"()=>document.getElementById('sec-{sid}').classList.contains('on')"):
                pg.evaluate(f"()=>document.querySelector('.nb[data-sec=\"{sid}\"]').click()"); pg.wait_for_timeout(600)
    # real saves through the forms
    k = {"owner/computer": 0, "owner/phone": 2, "staff/computer": 4, "staff/phone": 6}[tag]
    P = lambda j: f"90000350{k + j}{k + j}"[:10]
    def go(sid): pg.evaluate(f"()=>document.querySelector('.nb[data-sec=\"{sid}\"]').click()"); pg.wait_for_timeout(900)
    def click_js(sel): pg.evaluate(f"()=>document.querySelector({json.dumps(sel)}).click()")
    saved = {}
    go("inquiry")
    click_js("#sec-inquiry .btn-emerald.btn-sm")
    pg.fill("#inq-name", f"CT {tag} Inquiry"); pg.fill("#inq-phone", P(0)); pg.fill("#inq-follow", str(today_ist()))
    pg.evaluate("()=>document.querySelector('#inq-form .btn-emerald').click()"); pg.wait_for_timeout(1800)
    saved["inquiry"] = int(sql(f"SELECT COUNT(*) FROM inquiries WHERE phone='{P(0)}'")[0][0])
    go("appt")
    pg.evaluate("([n,ph,d])=>{v('a-name').value=n;v('a-phone').value=ph;v('a-date').value=d;v('a-time').value='17:40';v('a-svc').value='Facial';}",
                [f"CT {tag} Appt", P(0), TOM])
    click_js("#appt-save-btn"); pg.wait_for_timeout(2500)
    saved["appointment"] = int(sql(f"SELECT COUNT(*) FROM appointments WHERE phone='{P(0)}'")[0][0])
    saved["inquiry auto-converted"] = sql(f"SELECT status FROM inquiries WHERE phone='{P(0)}'")[0][0] if saved["inquiry"] else None
    go("daily")
    pg.evaluate("([n,ph])=>{v('de-n').value=n;v('de-ph').value=ph;selectedSvcs=[{name:'Hair Cut',price:300,qty:1,staff:null,staffId:null}];renderSelSvcs();deBill&&deBill();}",
                [f"CT {tag} Bill", P(1)])
    click_js("[onclick=\"saveDe()\"]"); pg.wait_for_timeout(3000)
    saved["bill"] = int(sql(f"SELECT COUNT(*) FROM daily_entries WHERE phone='{P(1)}'")[0][0])
    pg.evaluate("()=>{const m=v('inv-modal');if(m)m.classList.remove('show')}")
    go("clients")
    pg.evaluate("([n,ph])=>{v('cl-n').value=n;v('cl-ph').value=ph;}", [f"CT {tag} Client", f"90000350{k}9"])
    click_js("#cl-save-btn"); pg.wait_for_timeout(2000)
    saved["client"] = int(sql(f"SELECT COUNT(*) FROM clients WHERE phone='90000350{k}9'")[0][0])
    if role == "owner":
        go("bridal")
        pg.evaluate("()=>bTab(document.querySelector(`.btab[onclick=\"bTab(this,'bride')\"]`),'bride')")
        pg.evaluate("([n,ph,d])=>{v('br-n').value=n;v('br-ph').value=ph;v('br-wd').value=d;const s=v('br-pa');if(s)s.value='10000';}",
                    [f"CT {tag} Bride", P(1)[:-1] + "8", str(today_ist() + timedelta(days=150))])
        click_js("[onclick=\"saveBridal('bride')\"]"); pg.wait_for_timeout(3000)
        saved["bridal"] = int(sql(f"SELECT COUNT(*) FROM bridal_bookings WHERE phone='{P(1)[:-1] + '8'}'")[0][0])
    pg.wait_for_timeout(800)
    want_secs = 9 if role == "owner" else 6
    bad_cons = [c for c in cons if "favicon" not in c]
    check(f"{tag}: login", ok_login, ok_login)
    check(f"{tag}: every menu opens", opened, opened == secs and len(secs) >= (want_secs if role == "owner" else 4))
    if role == "owner": check(f"{tag}: Staff / Revenue / Reports open (owner sees no gate, or it opens with the password)",
                              (gates, [s for s in ("staff", "revenue", "reports") if s in opened]),
                              all(g[1] for g in gates) and {"staff", "revenue", "reports"} <= set(opened))
    else: check(f"{tag}: staff don't see Staff / Revenue / Reports", secs, not ({"staff", "revenue", "reports"} & set(secs)))
    check(f"{tag}: buttons clicked", clicks, clicks >= 15)
    check(f"{tag}: saves reached the database", saved,
          saved["inquiry"] == 1 and saved["appointment"] == 1 and saved["bill"] == 1 and saved["client"] == 1
          and saved["inquiry auto-converted"] == "Converted" and saved.get("bridal", 1) == 1)
    check(f"{tag}: no console / page errors, no server 5xx", (bad_cons[:4], perr[:4], s5[:4]), not bad_cons and not perr and not s5)
    ROWS.append({"run": tag, "menus": len(opened), "clicks": clicks, "saves": saved, "console": len(bad_cons), "page": len(perr), "5xx": len(s5)})
    ctx.browser.close()

with sync_playwright() as p:
    for role, user in (("owner", "testowner"), ("staff", "teststaff")):
        for view in ("computer", "phone"):
            try: run(p, role, user, view)
            except Exception as e: check(f"{role}/{view}", f"stopped: {type(e).__name__}: {str(e)[:150]}", False)
wipe()
left = int(sql(f"SELECT COUNT(*) FROM inquiries WHERE {mine('phone')}")[0][0]) + int(sql(f"SELECT COUNT(*) FROM daily_entries WHERE {mine('phone')}")[0][0])
print(json.dumps(ROWS, indent=1)); print("test rows left:", left)
print("RESULT: ALL PASS" if all(RES) and left == 0 else "RESULT: FAILURES")
