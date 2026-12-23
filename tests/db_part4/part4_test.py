"""Part 4 test on PURCHASE_TEST.  Usage: part4_test.py <before|after>
before -> server on 8061 (f84582b), after -> server on 8060 (new code).
Own data only: phones 9000034Nxx (N=1 after, 2 before), test staff 'P4 Staff N a/b',
bills in a far-away month (after: May 2031, before: May 2032). Everything it
makes is removed at the start and at the end. 'after' prints PASS/FAIL and
ends with RESULT: ALL PASS. Results go to part4_<tag>.json (current folder)."""
import json, os, sys, traceback
from datetime import date, timedelta
import httpx

TAG = sys.argv[1]; AFTER = TAG == "after"
B = {"after": "http://127.0.0.1:8060", "before": "http://127.0.0.1:8061"}[TAG]
N = 1 if AFTER else 2
YR = 2031 if AFTER else 2032
M4, M5 = f"{YR}-04", f"{YR}-05"
TODAY = date.today()                       # the server works on India dates; run outside 00:00-05:30 IST
TOM = TODAY + timedelta(days=1)
RES = []

def ph(n): return f"9000034{N}{n:02d}"
def sql(q=""):
    r = httpx.get(B + "/api/_test/sql", params={"q": q}, timeout=60).json()
    assert r["schema"] == "PURCHASE_TEST", f"WRONG SCHEMA {r['schema']} - stopping"; return r["rows"]
def one(q):
    r = sql(q); return r[0] if r else None
sql(); print(f"[{TAG}] schema: PURCHASE_TEST")
creds = {l.split("\t")[0]: l.split("\t")[2].strip() for l in open(os.environ["TEST_LOGINS"]) if not l.startswith("#")}
c = httpx.Client(base_url=B + "/api/v1", timeout=120)
c.headers["Authorization"] = "Bearer " + c.post("/auth/login", json={"username": "testowner", "password": creds["testowner"]}).json()["access_token"]
def fail(regex=""): httpx.post(B + "/api/_test/fail", params={"sql": regex}, timeout=30)
def wa_calls(clear=0): return httpx.get(B + "/api/_test/wa_calls", params={"clear": clear}, timeout=30).json()
def job(name): return httpx.post(B + "/api/_test/job", params={"name": name}, timeout=300).json()
def setting(v=""): return httpx.post(B + "/api/_test/setting", params={"appt_campaign": v}, timeout=30).json()

def check(section, name, observed, ok=None):
    RES.append({"section": section, "check": name, "observed": observed, "ok": ok if AFTER else None})
    mark = "" if (ok is None or not AFTER) else ("PASS " if ok else "FAIL ")
    print(f"  {mark}[{section}] {name}: {observed}")

MINE = f"REGEXP_LIKE(%s,'9000034{N}[0-9]{{2}}$')"
def mine(col): return MINE % f"REGEXP_REPLACE({col},'[^0-9]','')"
STAFF = f"'P4 Staff {N} a','P4 Staff {N} b'"
def wipe():
    for (bid,) in sql(f"SELECT id FROM bridal_bookings WHERE {mine('phone')}") or []:
        sql(f"DELETE FROM bridal_payments WHERE booking_id={bid}")
        sql(f"DELETE FROM bridal_functions WHERE booking_id={bid}")
        sql(f"DELETE FROM bridal_bookings WHERE id={bid}")
    cl = f"SELECT id FROM clients WHERE {mine('phone')}"
    sql(f"DELETE FROM entry_items WHERE entry_id IN (SELECT id FROM daily_entries WHERE {mine('phone')} OR client_id IN ({cl}))")
    sql(f"DELETE FROM daily_entries WHERE {mine('phone')} OR client_id IN ({cl})")
    sql(f"DELETE FROM appointments WHERE {mine('phone')} OR client_name LIKE 'P4 {N} %'")
    sql(f"DELETE FROM wa_log WHERE {mine('phone')} OR client_id IN ({cl})")
    sql(f"DELETE FROM clients WHERE {mine('phone')}")
    sql(f"DELETE FROM system_config WHERE config_key IN (SELECT 'inquiry_meta:'||id FROM inquiries WHERE {mine('phone')} OR name LIKE 'P4 {N} %')")
    sql(f"DELETE FROM inquiries WHERE {mine('phone')} OR name LIKE 'P4 {N} %'")
    for (sid,) in sql(f"SELECT id FROM staff WHERE name IN ({STAFF})") or []:
        sql(f"DELETE FROM attendance WHERE staff_id={sid}")
        sql(f"DELETE FROM staff WHERE id={sid}")
wipe(); fail(""); setting(""); wa_calls(clear=1)

def section(fn):
    try: fn()
    except Exception as e:
        fail(""); setting("")
        check(fn.__name__, "ERROR", f"{type(e).__name__}: {str(e)[:200]}", False); traceback.print_exc()
    return fn

def item(name, price, sid=None, grp=None):
    return {"service_name": name, "price": price, "qty": 1, "staff_id": sid, "staff_name": None, "split_group": grp}
def bill(n, name, items, pay="Cash", d=None, disc=0, phone=None):
    return c.post("/entries", json={"client_name": name, "phone": phone or ph(n), "entry_date": d or str(TODAY),
                                    "visit_type": "Walk-in", "items": items, "discount": disc, "pay_method": pay})
def inquiry(n, name, status="New", follow_up=None, phone=None):
    r = c.post("/inquiries", json={"name": name, "phone": phone or ph(n), "service": "Bridal Makeup", "status": status,
                                   "follow_up": follow_up, "source": "Walk-in"})
    assert r.status_code == 200, r.text
    return int(one(f"SELECT MAX(id) FROM inquiries WHERE name='{name}'")[0])
def inq_row(iid):
    return next((x for x in c.get("/inquiries").json() if x["id"] == iid), None)
def bridal(n, name, wd, adv=0, phone=None):
    return c.post("/bridal", json={"booking_type": "Bride", "client_name": name, "phone": phone or ph(n), "wedding_date": wd,
                                   "booking_date": str(TODAY), "advance_pay_method": "Cash", "venue": "P4 Hall", "travel_address": None,
                                   "reference": None, "package_name": "P4 Package", "pkg_amount": 10000, "transport": 0, "discount": 0,
                                   "advance_paid": adv, "notes": None,
                                   "functions": [{"function_name": "Bridal", "fn_date": wd, "fn_time": "10:00", "person_count": "1", "pkg_detail": "HD"}]})
def appt(n, name, d, status="Confirmed", phone="__mine__", adv=0, time="11:30"):
    return c.post("/appointments", json={"client_name": name, "phone": ph(n) if phone == "__mine__" else phone, "service": "Facial",
                                         "appt_date": str(d), "appt_time": time, "advance": adv, "advance_pay_method": "Cash",
                                         "status": status, "notes": None})

# ── 1. Broadcast removed, the rest still works ─────────────────────────────
@section
def broadcast():
    r = c.get("/wa-templates")
    check("1 Broadcast", "GET /wa-templates", f"HTTP {r.status_code}", r.status_code == 404)
    tabs = int(one("SELECT COUNT(*) FROM user_tables WHERE table_name IN ('WA_TEMPLATES','WA_BROADCASTS')")[0])
    check("1 Broadcast", "wa_templates / wa_broadcasts tables kept", tabs, tabs == 2)
    wa_calls(clear=1)
    r = bill(1, f"P4 {N} WA bill", [item("Hair Cut", 400)])
    iid = inquiry(2, f"P4 {N} WA inq")
    rb = c.post(f"/inquiries/{iid}/whatsapp")
    rbr = bridal(3, f"P4 {N} WA bride", str(TODAY + timedelta(days=200)))
    import time; time.sleep(2)   # the bill's WhatsApp is sent in the background
    keys = sorted({x.get("key") for x in wa_calls() if x.get("phone", "").startswith(f"9000034{N}")})
    check("1 Broadcast", "bill / inquiry / bridal still send WhatsApp", (r.status_code, rb.status_code, rbr.status_code, keys),
          r.status_code == 201 and rb.status_code == 200 and rbr.status_code == 201
          and {"daily_entry", "inquiry", "bridal_bride"} <= set(keys))
    errs = {j: job(j) for j in ("winback", "winback_30", "morning", "night")}
    check("1 Broadcast", "scheduled jobs still run", errs, all(v.get("ran") == j for j, v in errs.items()))

# ── 2. Reports ──────────────────────────────────────────────────────────────
ST = {}
@section
def reports():
    for k in ("a", "b"):
        r = c.post("/staff", json={"name": f"P4 Staff {N} {k}", "role": "Beautician", "base_salary": 10000, "salary_type": "commission"})
        assert r.status_code in (200, 201), r.text; ST[k] = r.json()["id"]
    a, b = ST["a"], ST["b"]
    d4, d5, d5b = f"{M4}-20", f"{M5}-10", f"{M5}-22"
    bills = [
        bill(10, "P4 Ten", [item("Hair Cut", 1000, a), item("hair  cut ", 500, b)], "Cash", d5, disc=150),     # 1350
        bill(11, "P4 Eleven", [item("Facial", 1000, a, "g1"), item("Facial", 1000, b, "g1")], "UPI", d5),       # 2000 (split)
        bill(10, "P4 Ten", [item("Threading", 300, a)], "Split|Cash:100|UPI:100|Card:100", d5b),              # 300
        bill(12, "P4 Twelve", [item("HAIRCUT", 800, b)], "Card", d5b),                                         # 800
        bill(13, "P4 Thirteen", [item("Facial", 500, a)], "Cash", d4),                                         # April 500
        bill(13, "P4 Thirteen", [item("Facial", 700, b)], "Cash", d5b),                                        # 700
    ]
    assert all(x.status_code == 201 for x in bills), [x.text[:80] for x in bills]
    mine_sum = lambda m: float(one(f"SELECT NVL(SUM(net_total),0) FROM daily_entries WHERE TO_CHAR(entry_date,'YYYY-MM')='{m}'")[0])
    s5 = c.get("/reports/summary", params={"month": M5}).json()
    s4 = c.get("/reports/summary", params={"month": M4}).json()
    if not AFTER:
        check("2 Reports", "summary for May (old: month ignored)", {k: s5.get(k) for k in ("total_profit_month", "total_profit_year", "bridal_bookings", "total_clients")})
        r = c.get("/reports/service-revenue", params={"from_date": f"{M5}-01", "to_date": f"{M5}-31"}).json()
        check("2 Reports", "service revenue (old, by date range)", [(x["service_name"], x["count"], x["revenue"]) for x in r if x["service_name"].lower().replace(" ", "") in ("haircut", "facial", "threading")])
        return
    im, iy = s5["income_month"], s5["income_fy"]
    check("2 Reports", "income this month = sum of May bills", (im["total"], mine_sum(M5)), abs(im["total"] - mine_sum(M5)) < 0.01 and im["total"] == 5150)
    check("2 Reports", "Cash + UPI + Card = income (May)", im, abs(im["cash"] + im["upi"] + im["card"] + im["unsplit"] - im["total"]) < 0.01
          and (im["cash"], im["upi"], im["card"]) == (2150, 2100, 900))
    check("2 Reports", "financial year Apr..May = April + May bills", (iy["total"], mine_sum(M4) + mine_sum(M5), s5["fy_from"]),
          abs(iy["total"] - mine_sum(M4) - mine_sum(M5)) < 0.01 and s5["fy_from"] == f"{YR}-04-01")
    check("2 Reports", "month picker: April shows April only", (s4["income_month"]["total"], s4["income_month"]["bills"], s5["income_month"]["bills"]),
          s4["income_month"]["total"] == 500 and s4["income_month"]["bills"] == 1 and s5["income_month"]["bills"] == 5)
    sv = {x["service_name"].lower().replace(" ", ""): x for x in c.get("/reports/service-revenue", params={"month": M5}).json()}
    hc, fa, th = sv.get("haircut", {}), sv.get("facial", {}), sv.get("threading", {})
    check("2 Reports", "Hair Cut / hair  cut / HAIRCUT joined, after discount", (hc.get("count"), hc.get("revenue")), (hc.get("count"), hc.get("revenue")) == (3, 2150))
    check("2 Reports", "Facial split between 2 staff counted once", (fa.get("count"), fa.get("revenue")), (fa.get("count"), fa.get("revenue")) == (2, 2700))
    check("2 Reports", "services add up to income", round(sum(x["revenue"] for x in sv.values()), 2), abs(sum(x["revenue"] for x in sv.values()) - 5150) < 0.01 and th.get("revenue") == 300)
    cr = c.get("/reports/clients", params={"month": M5}).json()
    top = [(x["name"], x["spent"], x["visits"]) for x in cr["top"][:4]]
    check("2 Reports", "new vs returning (May)", (cr["new"], cr["returning"]), cr["new"]["clients"] == 3 and cr["returning"]["clients"] == 1
          and cr["new"]["spent"] == 4450 and cr["returning"]["spent"] == 700)
    check("2 Reports", "top clients", top, top == [("P4 Eleven", 2000, 1), ("P4 Ten", 1650, 2), ("P4 Twelve", 800, 1), ("P4 Thirteen", 700, 1)])
    # bridal card: events in the month by status, with the amount due
    ids = []
    for i, (st, adv) in enumerate((("Active", 3000), ("Completed", 0), ("Cancelled", 0))):
        r = bridal(20 + i, f"P4 {N} Bride {i}", f"{M5}-15", adv=adv); assert r.status_code == 201, r.text
        ids.append(r.json()["id"])
        if st != "Active": c.patch(f"/bridal/{ids[-1]}/status", params={"status": st})
    br = c.get("/reports/summary", params={"month": M5}).json()["bridal"]
    check("2 Reports", "bridal Active / Completed / Cancelled + due", br,
          (br["Active"]["count"], br["Completed"]["count"], br["Cancelled"]["count"]) == (1, 1, 1) and br["Active"]["due"] == 7000)
    # staff performance follows the month and = staff card
    bad = []
    for m in (M4, M5):
        perf = {x["id"]: x for x in c.get("/reports/staff-performance", params={"month": m}).json()}
        for sid, p in perf.items():
            card = c.get(f"/staff/{sid}/month-detail", params={"month": m}).json()["summary"]
            if (card["total_salary"], card["monthly_revenue"]) != (p["total_salary"], p["monthly_revenue"]):
                bad.append((m, p["name"], card["total_salary"], p["total_salary"]))
    pa = {x["id"]: x for x in c.get("/reports/staff-performance", params={"month": M5}).json()}.get(a, {})
    check("2 Reports", "Staff Performance = staff card, every staff, Apr + May", bad or "all equal", not bad)
    check("2 Reports", "Staff Performance follows the month (P4 Staff a, May business)", pa.get("monthly_revenue"), pa.get("monthly_revenue") == 1000 + 1000 + 300)

# ── 3. Revenue Card total ───────────────────────────────────────────────────
@section
def revenue_card():
    s = c.get("/revenue/stats").json()
    check("3 Revenue", "card_month given with cash/upi", {k: s.get(k) for k in ("cash_month", "upi_month", "card_month")}, "card_month" in s)

# ── 4. Inquiry ──────────────────────────────────────────────────────────────
@section
def inquiry_k10():
    r1 = c.post("/inquiries", json={"name": "  ", "phone": ph(30)})
    r2 = c.post("/inquiries", json={"name": f"P4 {N} NoPhone", "phone": ""})
    r3 = c.post("/inquiries", json={"name": f"P4 {N} NoPhone2"})
    check("4.7 K10", "empty name / empty phone / no phone", (r1.status_code, r2.status_code, r3.status_code),
          (r1.status_code, r2.status_code, r3.status_code) == (400, 400, 400))
    iid = inquiry(31, f"P4 {N} K10")
    r = c.put(f"/inquiries/{iid}", json={"name": "", "phone": ph(31)})
    check("4.7 K10", "edit to an empty name", r.status_code, r.status_code == 400)

@section
def inquiry_followup():
    t, y, tm = str(TODAY), str(TODAY - timedelta(days=2)), str(TOM)
    a = inquiry(32, f"P4 {N} FU today", follow_up=t)
    b = inquiry(33, f"P4 {N} FU late", status="Followed Up", follow_up=y)
    cc = inquiry(34, f"P4 {N} FU tomorrow", follow_up=tm)
    d = inquiry(35, f"P4 {N} FU lost", follow_up=t)
    rd = c.put(f"/inquiries/{d}", json={"status": "Not Interested"})
    check("4.4 reason", "Not Interested without a reason", rd.status_code, rd.status_code == 400 if AFTER else None)
    rd = c.put(f"/inquiries/{d}", json={"status": "Not Interested", "lost_reason": "Price"})
    fu = c.get("/inquiries/follow-ups")
    got = {x["id"]: x.get("overdue") for x in fu.json()} if fu.status_code == 200 else fu.status_code
    check("4.1 follow-up", "today's list (today + overdue; not tomorrow, not lost)", got,
          isinstance(got, dict) and got.get(a) is False and got.get(b) is True and cc not in got and d not in got)
    row = inq_row(d) or {}
    check("4.4 reason", "reason saved", (row.get("status"), row.get("lost_reason")), (row.get("status"), row.get("lost_reason")) == ("Not Interested", "Price"))
    r = c.put(f"/inquiries/{cc}", json={"follow_up": t})
    check("4.1 follow-up", "follow-up date changed by Edit", (inq_row(cc) or {}).get("follow_up"), (inq_row(cc) or {}).get("follow_up") == t)

@section
def inquiry_history():
    iid = inquiry(36, f"P4 {N} History")
    c.post(f"/inquiries/{iid}/whatsapp")
    c.post("/inquiries/booklet", files={"file": ("b.pdf", b"%PDF-1.4\n%%EOF\n", "application/pdf")})
    c.post(f"/inquiries/{iid}/whatsapp/booklet")
    row = inq_row(iid) or {}
    hist = [h.get("text") for h in row.get("history") or []]
    check("4.3 history", "last contacted + history after WhatsApp and booklet", (row.get("last_contacted"), hist),
          row.get("last_contacted") == str(TODAY) and hist == ["WhatsApp sent", "Booklet sent"])

def status_of(iid): return one(f"SELECT status FROM inquiries WHERE id={iid}")[0]
def meta_of(iid):
    r = one(f"SELECT config_value FROM system_config WHERE config_key='inquiry_meta:{iid}'")
    return json.loads(r[0]) if r else {}

@section
def auto_convert():
    i1 = inquiry(40, f"P4 {N} Auto bill")
    i2 = inquiry(41, f"P4 {N} Auto appt", status="Followed Up")
    i3 = inquiry(42, f"P4 {N} Auto bridal")
    i4 = inquiry(43, f"P4 {N} Auto lost"); c.put(f"/inquiries/{i4}", json={"status": "Not Interested", "lost_reason": "Other"})
    rb = bill(40, f"P4 {N} Auto bill", [item("Hair Cut", 300)], phone="+91 " + ph(40)[:5] + " " + ph(40)[5:])
    ra = appt(41, f"P4 {N} Auto appt", TODAY + timedelta(days=9))
    rr = bridal(42, f"P4 {N} Auto bridal", str(TODAY + timedelta(days=120)), adv=1000)
    rl = bill(43, f"P4 {N} Auto lost", [item("Hair Cut", 300)])
    note = (rb.json().get("inquiry_converted") or [{}])[0].get("note")
    created = one(f"SELECT TO_CHAR(created_at + INTERVAL '330' MINUTE,'FMDD Mon') FROM inquiries WHERE id={i1}")[0]
    check("4.5 auto", "bill saved -> inquiry Converted, linked, note", (status_of(i1), meta_of(i1).get("converted_to"), note),
          status_of(i1) == "Converted" and meta_of(i1).get("converted_to", {}).get("ref") == rb.json()["inv_no"]
          and note == f"Inquiry from {created} marked Converted")
    check("4.5 auto", "appointment saved -> Converted", (status_of(i2), meta_of(i2).get("converted_to")),
          status_of(i2) == "Converted" and meta_of(i2).get("converted_to", {}).get("ref") == f"#{ra.json()['id']}")
    check("4.5 auto", "bridal booking saved -> Converted", (status_of(i3), meta_of(i3).get("converted_to")),
          status_of(i3) == "Converted" and meta_of(i3).get("converted_to", {}).get("ref") == rr.json()["job_no"])
    check("4.5 auto", "Not Interested inquiry not touched", (status_of(i4), rl.json().get("inquiry_converted")), status_of(i4) == "Not Interested")
    # failed saves: nothing changes
    i5 = inquiry(44, f"P4 {N} Fail")
    fail(r"INSERT INTO entry_items"); r1 = bill(44, f"P4 {N} Fail", [item("Hair Cut", 300)]); fail("")
    fail(r"INSERT .*INTO daily_entries"); r2 = appt(44, f"P4 {N} Fail", TODAY + timedelta(days=9), adv=200); fail("")
    # (bridal function rows have a fallback insert, so break its advance bill instead)
    fail(r"INSERT .*INTO daily_entries"); r3 = bridal(44, f"P4 {N} Fail", str(TODAY + timedelta(days=130)), adv=500); fail("")
    check("4.5 auto", "bill / appointment / booking save fails -> inquiry unchanged",
          (r1.status_code, r2.status_code, r3.status_code, status_of(i5), meta_of(i5).get("converted_to")),
          (r1.status_code, r2.status_code, r3.status_code) == (500, 500, 500) and status_of(i5) == "New" and not meta_of(i5).get("converted_to"))
    # Convert button: booking saved under another phone, then /convert
    i6 = inquiry(45, f"P4 {N} Button")
    ra = appt(46, f"P4 {N} Button", TODAY + timedelta(days=9))
    before = status_of(i6)
    r = c.post(f"/inquiries/{i6}/convert", json={"type": "Appointment", "ref": f"#{ra.json()['id']}"})
    r2 = c.post(f"/inquiries/{i6}/convert", json={"type": "Appointment", "ref": "#0"})
    check("4.2 convert", "button: still New until saved, Converted after, second call no change",
          (before, r.status_code, status_of(i6), r2.json().get("already"), meta_of(i6).get("converted_to", {}).get("ref")),
          before == "New" and r.status_code == 200 and status_of(i6) == "Converted" and r2.json().get("already") is True
          and meta_of(i6).get("converted_to", {}).get("ref") == f"#{ra.json()['id']}")
    allr = c.get("/inquiries").json()
    conv = [x["id"] for x in allr if x["status"] == "Converted" and x["id"] in (i1, i2, i3, i6)]
    check("4.6 hidden", "Converted still returned (screen hides them unless filtered, counts them)", len(conv), len(conv) == 4)
    r = c.delete(f"/inquiries/{i6}")
    check("4.6 hidden", "deleting an inquiry removes its detail row", meta_of(i6) or "gone", not meta_of(i6))

# ── 5. Appointment reminder ─────────────────────────────────────────────────
@section
def reminder():
    ids = {}
    for k, (d, st, phone) in {"ok": (TOM, "Confirmed", "__mine__"), "pending": (TOM, "Pending", "__mine__"),
                              "cancelled": (TOM, "Cancelled", "__mine__"), "nophone": (TOM, "Confirmed", None),
                              "later": (TOM + timedelta(days=1), "Confirmed", "__mine__"), "today": (TODAY, "Confirmed", "__mine__")}.items():
        r = appt(50 + len(ids), f"P4 {N} Rem {k}", d, st, phone, time="14:30"); assert r.status_code == 201, r.text
        ids[k] = r.json()["id"]
    def sent(): return [x for x in wa_calls() if x.get("key") == "appt_reminder" and x.get("phone", "").startswith(f"9000034{N}")]
    wa_calls(clear=1); setting("")
    job("appt_reminder")
    check("5 reminder", "setting empty -> nothing sent", len(sent()), len(sent()) == 0)
    setting("p4_test_campaign")
    job("morning")
    first = sent()
    rows = sql(f"SELECT ref_id FROM wa_log WHERE template_key='appt_reminder' AND {mine('phone')}") or []
    check("5 reminder", "morning job: only tomorrow's Confirmed with a phone", (len(first), [int(r[0]) for r in rows]),
          len(first) == 1 and [int(r[0]) for r in rows] == [ids["ok"]])
    job("appt_reminder"); job("morning")
    check("5 reminder", "run again -> not sent twice", len(sent()), len(sent()) == 1)
    setting("")

wipe(); fail(""); setting("")
left = int(one(f"SELECT COUNT(*) FROM inquiries WHERE {mine('phone')} OR name LIKE 'P4 {N} %'")[0]) + \
       int(one(f"SELECT COUNT(*) FROM daily_entries WHERE {mine('phone')}")[0])
print(f"\n[{TAG}] test rows left after clean-up: {left}")
json.dump(RES, open(f"part4_{TAG}.json", "w"), indent=1, default=str)
if AFTER:
    bad = [r for r in RES if r["ok"] is False]
    print(f"\n{len([r for r in RES if r['ok']])} pass, {len(bad)} fail")
    for r in bad: print("  FAIL", r["section"], "-", r["check"], "->", r["observed"])
    print("RESULT: ALL PASS" if not bad and left == 0 else "RESULT: FAILURES")
    sys.exit(0 if not bad and left == 0 else 1)
