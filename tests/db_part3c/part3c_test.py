"""Part 3C test on PURCHASE_TEST.  Usage: part3c_test.py <before|after>
before -> server on 8041 (ad55a39), after -> server on 8040 (new code).
Own test clients, phones 90000320xx (after 10-49, before 50-89). Everything
it makes is removed at the end (and at the start, in case of an old run).
'after' prints PASS/FAIL per check and ends with RESULT: ALL PASS.
'before' only records what the old code does, for the before/after table.
Results are written to part3c_<tag>.json next to the current directory."""
import json, os, re, sys, traceback
from datetime import date, timedelta
import httpx
from backend.core.ist import today_ist

TAG = sys.argv[1]
AFTER = TAG == "after"
B = {"after": "http://127.0.0.1:8040", "before": "http://127.0.0.1:8041"}[TAG]
BASE = 10 if AFTER else 50
TD = today_ist(); TODAY = str(TD)
def dstr(n): return str(TD + timedelta(days=n))
def ph(n): return f"90000320{BASE + n:02d}"
RES = []

def sql(q=""):
    r = httpx.get(B + "/api/_test/sql", params={"q": q}, timeout=60).json()
    assert r["schema"] == "PURCHASE_TEST", f"WRONG SCHEMA {r['schema']} - stopping"; return r["rows"]
def one(q):
    r = sql(q); return r[0] if r else None
sql(); print(f"[{TAG}] schema: PURCHASE_TEST, today (India) {TODAY}")

# TEST_LOGINS = path to test-db/test-logins.txt (outside git; never print it)
creds = {l.split("\t")[0]: l.split("\t")[2].strip() for l in open(os.environ["TEST_LOGINS"]) if not l.startswith("#")}
def login(u):
    c = httpx.Client(base_url=B + "/api/v1", timeout=120)
    r = c.post("/auth/login", json={"username": u, "password": creds[u]}); assert r.status_code == 200, (u, r.status_code)
    c.headers["Authorization"] = "Bearer " + r.json()["access_token"]; return c
c = login("testowner"); cs = login("teststaff")

def fail(regex=""): httpx.post(B + "/api/_test/fail", params={"sql": regex}, timeout=30)
def wa_calls(clear=0): return httpx.get(B + "/api/_test/wa_calls", params={"clear": clear}, timeout=30).json()

def check(section, name, observed, ok=None):
    """ok: True/False in the 'after' run (None = info only)."""
    RES.append({"section": section, "check": name, "observed": observed, "ok": ok if AFTER else None})
    mark = "" if (ok is None or not AFTER) else ("PASS " if ok else "FAIL ")
    print(f"  {mark}[{section}] {name}: {observed}")

def stats():
    s = c.get("/revenue/stats").json()
    return {k: float(s.get(k) or 0) for k in ("today", "this_month", "this_year", "cash_month", "upi_month", "card_month")}
def dstats(a, b): return {k: round(b[k] - a[k], 2) for k in a if round(b[k] - a[k], 2)}

# this run's phones only (after 9000032010-49, before 9000032050-89)
TENS = "".join(str(BASE // 10 + i) for i in range(4))
def mine(col): return f"REGEXP_LIKE({col},'^90000320[{TENS}][0-9]$')"
def wipe():
    sql(f"""DELETE FROM entry_items WHERE entry_id IN (SELECT id FROM daily_entries WHERE {mine('phone')}
            OR client_id IN (SELECT id FROM clients WHERE {mine('phone')}))""")
    sql(f"DELETE FROM daily_entries WHERE {mine('phone')} OR client_id IN (SELECT id FROM clients WHERE {mine('phone')})")
    sql(f"DELETE FROM appointments WHERE {mine('phone')}")
    sql(f"DELETE FROM wa_log WHERE {mine('phone')} OR client_id IN (SELECT id FROM clients WHERE {mine('phone')})")
    sql(f"DELETE FROM beauty_points_log WHERE membership_id IN (SELECT m.id FROM memberships m JOIN clients x ON x.id=m.client_id WHERE {mine('x.phone')})")
    sql(f"DELETE FROM nfc_cards WHERE membership_id IN (SELECT m.id FROM memberships m JOIN clients x ON x.id=m.client_id WHERE {mine('x.phone')})")
    sql(f"DELETE FROM memberships WHERE client_id IN (SELECT id FROM clients WHERE {mine('phone')})")
    sql(f"DELETE FROM memberships WHERE membership_id = 'SBC77A{BASE}'")
    sql(f"DELETE FROM clients WHERE {mine('phone')}")
wipe()
fail(""); wa_calls(clear=1)

def new_client(n, name, ctype="Regular"):
    r = c.post("/clients", json={"name": name, "phone": ph(n), "client_type": ctype})
    assert r.status_code in (200, 201), r.text
    return r.json()["id"]
def bill(n, name, items, pay="Cash", d=TODAY):
    return c.post("/entries", json={"client_name": name, "phone": ph(n), "entry_date": d, "visit_type": "Walk-in",
                                    "items": items, "discount": 0, "pay_method": pay})
def mem_row(cid):
    return one(f"""SELECT membership_id, status, TO_CHAR(start_date,'YYYY-MM-DD'), TO_CHAR(expiry_date,'YYYY-MM-DD'), beauty_points,
                   (SELECT NVL(SUM(CASE WHEN entry_type='redeem' THEN -points ELSE points END),0) FROM beauty_points_log l WHERE l.membership_id=m.id)
                   FROM memberships m WHERE client_id={cid} ORDER BY created_at DESC, id DESC FETCH FIRST 1 ROW ONLY""")

def section(fn):
    try: fn()
    except Exception as e:
        fail("")
        check(fn.__name__, "ERROR", f"{type(e).__name__}: {str(e)[:200]}", False); traceback.print_exc()
    return fn

# ── M1 client list in pages ─────────────────────────────────────────────
@section
def client_pages():
    p1 = c.get("/clients", params={"limit": 200, "skip": 0}).json()
    p2 = c.get("/clients", params={"limit": 200, "skip": 200}).json()
    ids1, ids2 = {x["id"] for x in p1}, {x["id"] for x in p2}
    check("M1 pages", "page 1 / page 2 rows, overlap", f"{len(p1)} / {len(p2)}, overlap {len(ids1 & ids2)}",
          len(p1) == 200 and len(p2) > 0 and not (ids1 & ids2))
    r = c.get("/clients/count")
    total = int(one("SELECT COUNT(*) FROM clients")[0])
    check("M1 pages", "GET /clients/count", f"HTTP {r.status_code} {r.text[:60]} (DB has {total})",
          r.status_code == 200 and r.json().get("total") == total)
    r = c.get("/clients/count", params={"search": "P3C"})
    check("M1 pages", "count with search", f"HTTP {r.status_code} {r.text[:40]}", r.status_code == 200)

# ── C6 duplicate phone on edit ──────────────────────────────────────────
@section
def dup_phone():
    a = new_client(1, "P3C Dup A"); b = new_client(2, "P3C Dup B")
    r = c.put(f"/clients/{b}", json={"name": "P3C Dup B", "phone": ph(1)})
    now = one(f"SELECT phone FROM clients WHERE id={b}")[0]
    check("C6 dup phone", "give B the phone of A", f"HTTP {r.status_code} {r.json().get('detail', '') if r.status_code >= 400 else ''}; B phone now {now}",
          r.status_code == 400 and "already belongs to another client" in r.text and now == ph(2))
    if now != ph(2): sql(f"UPDATE clients SET phone='{ph(2)}' WHERE id={b}")
    r = c.put(f"/clients/{b}", json={"name": "P3C Dup B2", "phone": ph(2)})
    check("C6 dup phone", "keep own phone, change name", f"HTTP {r.status_code}", r.status_code == 200)

# ── C10 delete as one transaction ───────────────────────────────────────
@section
def delete_tx():
    cid = new_client(3, "P3C Delete")
    r = bill(3, "P3C Delete", [{"service_name": "Facial", "price": 500, "qty": 1}]); assert r.status_code in (200, 201), r.text
    eid = r.json()["id"]
    # an old (stopped) membership with points history, and a WhatsApp log row
    m = c.post(f"/clients/{cid}/membership", json={"fee_paid": 1000, "start_date": TODAY}); assert m.status_code in (200, 201), m.text
    sql(f"UPDATE memberships SET status='Discontinued' WHERE client_id={cid}")
    sql(f"UPDATE clients SET client_type='Regular' WHERE id={cid}")
    sql(f"INSERT INTO wa_log (phone, type, message, status, client_id, template_key) VALUES ('{ph(3)}','template','P3C','sent',{cid},'winback')")
    def state():
        return {"client": int(one(f"SELECT COUNT(*) FROM clients WHERE id={cid}")[0]),
                "bill_linked": int(one(f"SELECT COUNT(*) FROM daily_entries WHERE id={eid} AND client_id={cid}")[0]),
                "memberships": int(one(f"SELECT COUNT(*) FROM memberships WHERE client_id={cid}")[0]),
                "points_rows": int(one(f"SELECT COUNT(*) FROM beauty_points_log l JOIN memberships m ON m.id=l.membership_id WHERE m.client_id={cid}")[0]),
                "wa_linked": int(one(f"SELECT COUNT(*) FROM wa_log WHERE client_id={cid}")[0])}
    s0 = state()
    fail(r"DELETE .*FROM clients")      # the last step fails
    r = c.delete(f"/clients/{cid}"); fail("")
    s1 = state()
    check("C10 delete", "failure at the last step", f"HTTP {r.status_code}; before {s0} after {s1}",
          r.status_code == 500 and s0 == s1)
    r = c.delete(f"/clients/{cid}")
    s2 = state()
    kept = {"bill_kept": int(one(f"SELECT COUNT(*) FROM daily_entries WHERE id={eid}")[0]),
            "wa_kept": int(one(f"SELECT COUNT(*) FROM wa_log WHERE phone='{ph(3)}'")[0])}
    check("C10 delete", "real delete (client has a WA log)", f"HTTP {r.status_code} {r.text[:80]}; {s2} {kept}",
          r.status_code == 200 and s2["client"] == 0 and s2["memberships"] == 0 and kept["bill_kept"] == 1 and kept["wa_kept"] >= 1)

# ── M2/M3/M4 enrolment ──────────────────────────────────────────────────
ENROL = {}
@section
def enrol():
    start = dstr(-10)
    body = {"name": "P3C Enrol", "phone": ph(4), "fee_paid": 1000, "pay_method": "UPI", "start_date": start,
            "expiry_date": str(date.fromisoformat(start) + timedelta(days=365))}
    s0 = stats()
    def old_flow():
        """what the old screen did: client, membership, fee bill (3 calls)"""
        r1 = c.post("/clients", json={"name": body["name"], "phone": ph(4), "client_type": "Exclusive"})
        cid = r1.json()["id"] if r1.status_code in (200, 201) else int(one(f"SELECT id FROM clients WHERE phone='{ph(4)}'")[0])
        r2 = c.post(f"/clients/{cid}/membership", json={"fee_paid": 1000, "start_date": start, "expiry_date": body["expiry_date"]})
        mid = r2.json().get("membership_id")
        r3 = c.post("/entries", json={"client_name": f"P3C Enrol (Membership - {mid})", "phone": ph(4), "entry_date": start,
                                      "visit_type": "Membership", "items": [{"service_name": "Saundarya Exclusive Membership", "price": 1000, "qty": 1}],
                                      "discount": 0, "pay_method": "UPI", "remarks": f"Membership ID: {mid}"})
        return r3, cid
    # 1. failure while saving the fee bill
    fail(r"INSERT .*INTO daily_entries")
    if AFTER: r = c.post("/clients/enrol", json=body); cid = None
    else: r, cid = old_flow()
    fail("")
    left = {"clients": int(one(f"SELECT COUNT(*) FROM clients WHERE phone='{ph(4)}'")[0]),
            "memberships": int(one(f"SELECT COUNT(*) FROM memberships m JOIN clients x ON x.id=m.client_id WHERE x.phone='{ph(4)}'")[0]),
            "bills": int(one(f"SELECT COUNT(*) FROM daily_entries WHERE phone='{ph(4)}'")[0])}
    check("M3 enrol", "failure while saving the fee bill", f"HTTP {r.status_code}; left behind {left}",
          r.status_code == 500 and left == {"clients": 0, "memberships": 0, "bills": 0})
    s1 = stats()
    check("M3 enrol", "revenue change after the failure", dstats(s0, s1) or "none", not dstats(s0, s1))
    if not AFTER:   # old code left the client and membership: remove them for a clean second try
        wipe()
    # 2. real enrolment
    s1 = stats()
    if AFTER: r = c.post("/clients/enrol", json=body); cid = r.json().get("client_id")
    else: r, cid = old_flow()
    s2 = stats()
    mr_ = mem_row(cid)
    b = one(f"SELECT TO_CHAR(entry_date,'YYYY-MM-DD'), pay_method, net_total, visit_type FROM daily_entries WHERE phone='{ph(4)}' AND visit_type='Membership'")
    cl = one(f"SELECT client_type, NVL(visit_count,0) FROM clients WHERE id={cid}")
    ENROL.update(cid=cid, mid=mr_[0] if mr_ else None)
    check("M4 enrol", "membership start / fee bill date / method / amount",
          f"start {mr_[2] if mr_ else None}; bill dated {b[0] if b else None}, {b[1] if b else None}, {b[2] if b else None}",
          bool(mr_ and b) and mr_[2] == start and b[0] == TODAY and b[1] == "UPI" and float(b[2]) == 1000)
    check("M4 enrol", "revenue change (today/month/year/UPI)", dstats(s1, s2),
          dstats(s1, s2) == {"today": 1000, "this_month": 1000, "this_year": 1000, "upi_month": 1000})
    check("M4 enrol", "client type / visits / points", f"{cl[0]}, visits {cl[1]}, points {mr_[5] if mr_ else None}",
          cl[0] == "Exclusive" and int(cl[1]) == 1 and mr_ and int(mr_[5]) == 20)
    # 3. M2: enrol the same (already Exclusive) client again
    if AFTER:
        r = c.post("/clients/enrol", json={**body, "client_id": cid})
        check("M2 enrol", "enrol an existing active member again", f"HTTP {r.status_code} {r.text[:90]}",
              r.status_code == 200 and r.json().get("already_active") is True)
    else:
        r = c.post(f"/clients/{cid}/membership", json={"fee_paid": 1000, "start_date": TODAY})
        check("M2 enrol", "enrol an existing active member again", f"HTTP {r.status_code} {r.text[:90]} (old screen showed this as a red error)")
    bills = int(one(f"SELECT COUNT(*) FROM daily_entries WHERE phone='{ph(4)}'")[0])
    check("M2 enrol", "fee bills after the repeat", bills, bills == 1)

# ── M7 renew ────────────────────────────────────────────────────────────
@section
def renew():
    cid = ENROL["cid"]
    sql(f"UPDATE memberships SET expiry_date=TO_DATE('{dstr(20)}','YYYY-MM-DD') WHERE client_id={cid} AND status='Active'")
    s0 = stats()
    if AFTER:
        fail(r"INSERT .*INTO daily_entries")
        r = c.post(f"/clients/{cid}/membership/renew", json={"fee_paid": 1500, "pay_method": "Card"}); fail("")
        m = mem_row(cid)
        check("M7 renew", "failure while saving the renewal bill", f"HTTP {r.status_code}; expiry still {m[3]}",
              r.status_code == 500 and m[3] == dstr(20))
    r = c.post(f"/clients/{cid}/membership/renew", json={"fee_paid": 1500, "pay_method": "Card"})
    s1 = stats(); m = mem_row(cid)
    b = one(f"SELECT TO_CHAR(entry_date,'YYYY-MM-DD'), pay_method, net_total, remarks FROM daily_entries WHERE phone='{ph(4)}' AND remarks LIKE 'Membership renewal%'")
    check("M7 renew", "renewal: new expiry and fee bill", f"HTTP {r.status_code}; start {m[2]} expiry {m[3]}; bill {b}",
          r.status_code == 200 and m[2] == TODAY and m[3] == str(TD + timedelta(days=365)) and b and b[0] == TODAY and b[1] == "Card" and float(b[2]) == 1500)
    check("M7 renew", "revenue change (today/month/year/Card)", dstats(s0, s1) or "none",
          dstats(s0, s1) == {"today": 1500, "this_month": 1500, "this_year": 1500, "card_month": 1500})

# ── C7 manual points ────────────────────────────────────────────────────
@section
def points_c7():
    cid = ENROL["cid"]
    for action, pts in (("add", 0), ("add", -5), ("redeem", 0), ("redeem", -5)):
        bal0 = mem_row(cid)[5]
        r = c.put(f"/clients/{cid}/membership/points", json={"action": action, "points": pts, "notes": "P3C"})
        bal1 = mem_row(cid)[5]
        check("C7 points", f"{action} {pts}", f"HTTP {r.status_code}; balance {bal0} -> {bal1}", r.status_code == 400 and bal0 == bal1)
    r = c.put(f"/clients/{cid}/membership/points", json={"action": "add", "points": 30, "notes": "P3C"})
    check("C7 points", "add 30", f"HTTP {r.status_code}; balance {mem_row(cid)[5]}", r.status_code == 200 and int(mem_row(cid)[5]) == 50)

# ── C4 restart keeps the balance, M6 current/older history ──────────────
@section
def restart_c4():
    cid = ENROL["cid"]; mid = ENROL["mid"]
    sql(f"UPDATE memberships SET status='Discontinued' WHERE client_id={cid}")
    sql(f"UPDATE clients SET client_type='Regular' WHERE id={cid}")
    r = c.post(f"/clients/{cid}/membership", json={"fee_paid": 1000, "start_date": TODAY, "membership_id": mid})
    m = mem_row(cid)
    api = c.get(f"/clients/{cid}/membership").json()
    check("C4 restart", "restart same ID: stored balance / history balance / screen",
          f"HTTP {r.status_code}; stored {m[4]}, history {m[5]}, screen {api[0]['beauty_points'] if api else None}",
          r.status_code in (200, 201) and int(m[4]) == 70 and int(m[5]) == 70)

@section
def history_m6():
    cid = new_client(5, "P3C History")
    c.post(f"/clients/{cid}/membership", json={"fee_paid": 1000, "start_date": TODAY})
    c.put(f"/clients/{cid}/membership/points", json={"action": "add", "points": 15, "notes": "P3C old"})
    sql(f"UPDATE memberships SET status='Discontinued' WHERE client_id={cid}")
    sql(f"UPDATE clients SET client_type='Regular' WHERE id={cid}")
    r = c.post(f"/clients/{cid}/membership", json={"fee_paid": 1000, "start_date": TODAY})
    cur = c.get(f"/clients/{cid}/membership/points-log").json()
    allr = c.get(f"/clients/{cid}/membership/points-log", params={"scope": "all"}).json()
    older = c.get(f"/clients/{cid}/membership/points-log/older")
    ol = older.json() if older.status_code == 200 else older.text[:60]
    check("M6 history", "current / all / older", f"current {len(cur)} rows, all {len(allr)} rows, older HTTP {older.status_code} "
          + (str([(x['membership_id'], x['status'], x['earned'], x['balance'], len(x['rows'])) for x in ol]) if older.status_code == 200 else ol),
          len(cur) == 1 and len(allr) == 3 and older.status_code == 200 and len(ol) == 1 and int(ol[0]["balance"]) == 35)

# ── C5 odd membership IDs ───────────────────────────────────────────────
@section
def odd_id_c5():
    cid = int(one(f"SELECT id FROM clients WHERE phone='{ph(5)}'")[0])
    sql(f"""INSERT INTO memberships (client_id, membership_id, status, fee_paid, start_date, expiry_date, beauty_points, lifetime_points)
            VALUES ({cid}, 'SBC77A{BASE}', 'Discontinued', 0, SYSDATE-500, SYSDATE-135, 0, 0)""")
    r = c.get("/clients/next-membership-id")
    check("C5 odd ID", "next ID with 'SBC77A..' in the table", f"HTTP {r.status_code} {r.text[:60]}",
          r.status_code == 200 and re.fullmatch(r"SBC\d+", r.json().get("membership_id", r.json().get("next_id", "")) or "") is not None)
    sql(f"DELETE FROM memberships WHERE membership_id='SBC77A{BASE}'")

# ── C1/W5 expired membership, Q2 past appointments: the night job ───────
@section
def night_job():
    cid = new_client(6, "P3C Expire")
    c.post(f"/clients/{cid}/membership", json={"fee_paid": 1000, "start_date": dstr(-370)})
    c.put(f"/clients/{cid}/membership/points", json={"action": "add", "points": 35, "notes": "P3C"})
    sql(f"UPDATE memberships SET expiry_date=TO_DATE('{dstr(-2)}','YYYY-MM-DD') WHERE client_id={cid}")
    sql(f"UPDATE clients SET last_visit=TO_DATE('{dstr(-5)}','YYYY-MM-DD') WHERE id={cid}")
    ap = {}
    for k, d, st in (("conf_past", -1, "Confirmed"), ("pend_past", -1, "Pending"), ("conf_future", 1, "Confirmed"), ("canc_past", -1, "Cancelled")):
        r = c.post("/appointments", json={"client_name": "P3C Expire", "phone": ph(6), "service": "Facial", "appt_date": dstr(d),
                                          "appt_time": "16:00", "advance": 0, "status": st})
        ap[k] = r.json()["id"]
    def st():
        m = mem_row(cid)
        return {"membership": m[1], "points": int(m[5]), "client": one(f"SELECT client_type FROM clients WHERE id={cid}")[0],
                "note_rows": int(one(f"SELECT COUNT(*) FROM beauty_points_log l JOIN memberships m ON m.id=l.membership_id WHERE m.client_id={cid} AND l.notes='Membership expired'")[0]),
                **{k: one(f"SELECT status FROM appointments WHERE id={v}")[0] for k, v in ap.items()}}
    s0 = st()
    httpx.post(B + "/api/_test/job", params={"name": "night"}, timeout=300)
    s1 = st()
    httpx.post(B + "/api/_test/job", params={"name": "night"}, timeout=300)
    s2 = st()
    check("C1 night job", "before the job", s0)
    check("C1 night job", "after 1st run", s1, s1 == {"membership": "Expired", "points": 0, "client": "Regular", "note_rows": 1,
          "conf_past": "Completed", "pend_past": "Pending", "conf_future": "Confirmed", "canc_past": "Cancelled"})
    check("C1 night job", "2nd run changes nothing", "same" if s2 == s1 else s2, s2 == s1)
    # an expired member earns no points on a new visit
    r = bill(6, "P3C Expire", [{"service_name": "Facial", "price": 1000, "qty": 1}])
    check("C1 night job", "points after a Rs.1000 visit", int(mem_row(cid)[5]), int(mem_row(cid)[5]) == 0)

# ── Appointments: create/edit/staff/delete, advance (A2/Q3) ─────────────
@section
def appointments():
    cid = ENROL["cid"]
    srow = one("SELECT id, name FROM staff WHERE NVL(is_active,1)=1 ORDER BY id FETCH FIRST 1 ROW ONLY")
    sid, sname = int(srow[0]), srow[1]
    s0 = stats(); sp0 = float(one(f"SELECT NVL(total_spent,0) FROM clients WHERE id={cid}")[0])
    body = {"client_name": "P3C Enrol", "phone": ph(4), "service": "Hair Spa", "appt_date": dstr(1), "appt_time": "16:00",
            "staff_id": sid, "staff_name": sname, "advance": 500, "advance_pay_method": "GPay", "status": "Confirmed"}
    if AFTER:
        fail(r"INSERT .*INTO daily_entries")
        r = c.post("/appointments", json=body); fail("")
        n = int(one(f"SELECT COUNT(*) FROM appointments WHERE phone='{ph(4)}'")[0])
        check("A2 advance", "failure while saving the advance bill", f"HTTP {r.status_code}; appointments saved {n}", r.status_code == 500 and n == 0)
    r = c.post("/appointments", json=body); aid = r.json()["id"]
    row = one(f"SELECT staff_id, TO_CHAR(appt_date,'YYYY-MM-DD'), advance FROM appointments WHERE id={aid}")
    check("Q4 staff link", "create: staff_id saved / date", f"staff_id {row[0]} (sent {sid}), date {row[1]}", row[0] == str(sid) and row[1] == dstr(1))
    s1 = stats(); sp1 = float(one(f"SELECT NVL(total_spent,0) FROM clients WHERE id={cid}")[0])
    b = sql(f"SELECT inv_no, TO_CHAR(entry_date,'YYYY-MM-DD'), pay_method, net_total FROM daily_entries WHERE inv_no LIKE 'AP-%' AND services LIKE '%(Appt: {aid})%'")
    check("A2 advance", "create with Rs.500 GPay: bill / revenue / total spent", f"{b}; {dstats(s0, s1) or 'no revenue change'}; spent +{sp1 - sp0:g}",
          bool(b) and b[0][0] == f"AP-ADV-{aid}" and b[0][1] == TODAY and dstats(s0, s1) == {"today": 500, "this_month": 500, "this_year": 500, "upi_month": 500} and sp1 - sp0 == 500)
    # staff edits: date with an explicit format, staff link, advance up
    sid2 = int((one(f"SELECT id FROM staff WHERE id<>{sid} AND NVL(is_active,1)=1 ORDER BY id FETCH FIRST 1 ROW ONLY") or [sid])[0])
    r = cs.patch(f"/appointments/{aid}", json={"appt_date": dstr(3), "staff_id": sid2, "staff_name": "X", "advance": 800, "advance_pay_method": "Cash"})
    row = one(f"SELECT staff_id, TO_CHAR(appt_date,'YYYY-MM-DD'), advance FROM appointments WHERE id={aid}")
    check("17 staff edit", "staff edits date / staff / advance 500->800", f"HTTP {r.status_code} {r.text[:60] if r.status_code >= 400 else ''}; now {row}",
          r.status_code == 200 and row[:2] == [str(sid2), dstr(3)] and float(row[2]) == 800)
    r = c.patch(f"/appointments/{aid}", json={"appt_date": dstr(2) + "T00:00:00"})
    row = one(f"SELECT TO_CHAR(appt_date,'YYYY-MM-DD') FROM appointments WHERE id={aid}")
    check("Q1 edit date", "owner edits date (value with a time part)", f"HTTP {r.status_code} {r.text[:60] if r.status_code >= 400 else ''}; date {row[0]}",
          r.status_code == 200 and row[0] == dstr(2))
    s2 = stats()
    r = c.patch(f"/appointments/{aid}", json={"advance": 200, "advance_pay_method": "Cash"})
    s3 = stats()
    b = sql(f"SELECT inv_no, net_total, pay_method FROM daily_entries WHERE inv_no LIKE 'AP-%' AND services LIKE '%(Appt: {aid})%' ORDER BY id")
    check("A2 advance", "bills after 500 -> 800 -> 200", [(x[0][:6], x[1], x[2]) for x in (b or [])],
          [(x[0][:6], float(x[1])) for x in (b or [])] == [("AP-ADV", 500), ("AP-ADJ", 300), ("AP-ADJ", -600)])
    check("A2 advance", "revenue change of 'lower to 200' step", dstats(s2, s3) or "none",
          dstats(s2, s3) == {"today": -600, "this_month": -600, "this_year": -600, "cash_month": -600})
    # status change (Change dropdown) as staff
    r = cs.patch(f"/appointments/{aid}/status", params={"status": "Pending"})
    st_ = one(f"SELECT status FROM appointments WHERE id={aid}")[0]
    check("19 status", "staff: Change -> Pending", f"HTTP {r.status_code} {r.text[:80] if r.status_code >= 400 else ''}; now {st_}", r.status_code == 200 and st_ == "Pending")
    r = c.patch(f"/appointments/{aid}/status", params={"status": "Confirmed"})
    st_ = one(f"SELECT status FROM appointments WHERE id={aid}")[0]
    check("19 status", "owner: Change -> Confirmed", f"HTTP {r.status_code}; now {st_}", r.status_code == 200 and st_ == "Confirmed")
    # dashboard: only today's
    c.post("/appointments", json={**body, "appt_date": TODAY, "advance": 0, "appt_time": "18:00"})
    r = c.get("/appointments", params={"appt_date": TODAY}).json()
    check("H4 dashboard", "today's list has only today", f"{len(r)} rows, dates {sorted({str(x['appt_date'])[:10] for x in r})}",
          len(r) >= 1 and {str(x['appt_date'])[:10] for x in r} == {TODAY})
    # final bill takes the advance off
    if AFTER:
        av = c.get("/appointments/advance-available", params={"phone": ph(4)}).json()
        check("A2 advance", "advance available for the final bill", av, len(av) == 1 and av[0]["appt_id"] == aid and av[0]["amount"] == 200)
        pts0 = int(mem_row(cid)[5]); s4 = stats()
        line = {"service_name": f"Less: appointment advance (Appt: {aid})", "price": -200, "qty": 1}
        r = bill(4, "P3C Enrol", [{"service_name": "Hair Spa", "price": 1000, "qty": 1}, line])
        s5 = stats(); pts1 = int(mem_row(cid)[5])
        check("A2 advance", "final bill 1000 less 200: net / revenue / points", f"HTTP {r.status_code}; net {r.json().get('net_total') if r.status_code < 300 else r.text[:60]}; {dstats(s4, s5)}; points +{pts1 - pts0}",
              r.status_code in (200, 201) and float(r.json()["net_total"]) == 800 and dstats(s4, s5) == {"today": 800, "this_month": 800, "this_year": 800, "cash_month": 800} and pts1 - pts0 == 10)
        r2 = bill(4, "P3C Enrol", [{"service_name": "Hair Spa", "price": 1000, "qty": 1}, line])
        check("A2 advance", "take the same advance off again", f"HTTP {r2.status_code} {r2.text[:80]}", r2.status_code == 400)
        r3 = bill(4, "P3C Enrol", [{"service_name": "Facial", "price": -100, "qty": 1}])
        check("A2 advance", "a minus price on a normal service", f"HTTP {r3.status_code}", r3.status_code == 422)
        r4 = c.patch(f"/appointments/{aid}", json={"advance": 300})
        check("A2 advance", "change an advance already used", f"HTTP {r4.status_code} {r4.text[:80]}", r4.status_code == 400)
        r5 = c.delete(f"/entries/{int(one(f'SELECT id FROM daily_entries WHERE inv_no=' + chr(39) + f'AP-ADV-{aid}' + chr(39))[0])}")
        check("A2 advance", "delete the AP-ADV bill from Daily Entry", f"HTTP {r5.status_code} {r5.text[:80]}", r5.status_code == 400)
    # delete: staff refused, owner
    r = cs.delete(f"/appointments/{aid}")
    check("17 delete", "staff deletes", f"HTTP {r.status_code}", r.status_code == 403)
    r = c.delete(f"/appointments/{aid}")
    check("17 delete", "owner deletes one whose advance was used", f"HTTP {r.status_code} {r.text[:80]}", (r.status_code == 400) if AFTER else None)
    # cancelled appointment: advance stays in revenue, not taken off; delete removes unused bills
    r = c.post("/appointments", json={**body, "advance": 300, "advance_pay_method": "Cash"}); a2 = r.json()["id"]
    c.patch(f"/appointments/{a2}/status", params={"status": "Cancelled"})
    if AFTER:
        av = c.get("/appointments/advance-available", params={"phone": ph(4)}).json()
        check("A2 advance", "cancelled appointment's advance offered?", av, av == [])
    s6 = stats(); r = c.delete(f"/appointments/{a2}"); s7 = stats()
    left = int(one(f"SELECT COUNT(*) FROM daily_entries WHERE inv_no LIKE 'AP-%' AND services LIKE '%(Appt: {a2})%'")[0])
    check("A2 advance", "owner deletes an unused-advance appointment", f"HTTP {r.status_code}; bills left {left}; {dstats(s6, s7) or 'no revenue change'}",
          r.status_code == 200 and left == 0 and dstats(s6, s7) == {"today": -300, "this_month": -300, "this_year": -300, "cash_month": -300})

# ── Win-back (W4, W1, 24) ───────────────────────────────────────────────
@section
def winback():
    setup = {"W1 Regular, 60 days": (7, 60, "Regular", None, None),
             "W2 Regular, 63 days (missed day)": (8, 63, "Regular", None, None),
             "W3 Exclusive, 60 days": (9, 60, "Exclusive", None, None),
             "W4 Regular, 60 days, appointment tomorrow": (10, 60, "Regular", "appt", None),
             "W5 Regular, 62 days, already sent yesterday": (11, 62, "Regular", None, "sent")}
    ids = {}
    for label, (n, days, ctype, appt, sent) in setup.items():
        cid = new_client(n, f"P3C {label[:2]}", ctype)
        sql(f"UPDATE clients SET last_visit=TO_DATE('{dstr(-days)}','YYYY-MM-DD'), client_type='{ctype}' WHERE id={cid}")
        if appt:
            c.post("/appointments", json={"client_name": "P3C W4", "phone": ph(n), "service": "Facial", "appt_date": dstr(1),
                                          "appt_time": "11:00", "advance": 0, "status": "Confirmed"})
        if sent:
            sql(f"INSERT INTO wa_log (phone, type, message, status, client_id, template_key, sent_at) VALUES ('{ph(n)}','template','P3C','sent',{cid},'winback',SYSTIMESTAMP - INTERVAL '1' DAY)")
        ids[ph(n)] = label
    def run():
        wa_calls(clear=1)
        httpx.post(B + "/api/_test/job", params={"name": "winback"}, timeout=600)
        return sorted(ids[x["phone"]][:2] for x in wa_calls() if x.get("key") == "winback" and x.get("phone") in ids)
    first = run(); second = run()
    check("W win-back", "60-day message sent to (1st run)", first or "nobody", first == ["W1", "W2"])
    check("W win-back", "2nd run (same day)", second or "nobody", second == [])

# ── clean up ─────────────────────────────────────────────────────────────
fail("")
wipe()
left = int(one(f"SELECT COUNT(*) FROM clients WHERE {mine('phone')}")[0]) + int(one(f"SELECT COUNT(*) FROM daily_entries WHERE {mine('phone')}")[0])
print(f"\n[{TAG}] test data left after clean-up: {left}")
json.dump(RES, open(f"part3c_{TAG}.json", "w"), indent=1, default=str)
if AFTER:
    bad = [r for r in RES if r["ok"] is False]
    print(f"\n{len([r for r in RES if r['ok']])} pass, {len(bad)} fail")
    for r in bad: print("  FAIL", r["section"], "-", r["check"], "->", r["observed"])
    print("RESULT: ALL PASS" if not bad and left == 0 else "RESULT: FAILURES")
    sys.exit(0 if not bad and left == 0 else 1)
