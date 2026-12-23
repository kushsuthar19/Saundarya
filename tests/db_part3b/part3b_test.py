"""Part 3B bridal test on PURCHASE_TEST.  Usage: part3b_test.py <before|after>
before -> server on 8031 (28453d9), after -> server on 8030 (new code).
Own test client (Exclusive member, so any points would show), phone 90000310xx.
Every booking it makes is removed again at the end (the 'after' run through
the real booking delete; leftovers by SQL)."""
import io, json, os, sys, tempfile, httpx, pypdf
from backend.core.ist import today_ist

TAG = sys.argv[1]
AFTER = TAG == "after"
B = {"after": "http://127.0.0.1:8030", "before": "http://127.0.0.1:8031"}[TAG]
PHONE = {"after": "9000031001", "before": "9000031002"}[TAG]
NAME = f"P3B Test {TAG.title()}"
TODAY = str(today_ist()); MONTH = TODAY[:7]
RESULTS = []

def sql(q=""):
    r = httpx.get(B + "/api/_test/sql", params={"q": q}, timeout=60).json()
    assert r["schema"] == "PURCHASE_TEST", f"WRONG SCHEMA {r['schema']} - stopping"; return r["rows"]
sql(); print(f"[{TAG}] schema: PURCHASE_TEST, today (India) {TODAY}")
# TEST_LOGINS = path to test-db/test-logins.txt (outside git; never print it)
creds = {l.split("\t")[0]: l.split("\t")[2].strip() for l in open(os.environ["TEST_LOGINS"]) if not l.startswith("#")}
c = httpx.Client(base_url=B + "/api/v1", timeout=120)
r = c.post("/auth/login", json={"username": "testowner", "password": creds["testowner"]}); assert r.status_code == 200, r.status_code
c.headers["Authorization"] = "Bearer " + r.json()["access_token"]

def fail(where):
    if AFTER: httpx.post(B + "/api/_test/fail", params={"where": where}, timeout=30)

def wipe():
    """Remove everything this test ever made for its phone (bookings, bills, client)."""
    ids = [int(x[0]) for x in sql(f"SELECT id FROM bridal_bookings WHERE phone='{PHONE}'") or []]
    for bid in ids:
        sql(f"DELETE FROM entry_items WHERE entry_id IN (SELECT id FROM daily_entries WHERE inv_no='BR-ADV-{bid}' OR remarks='Bridal due payment for booking #{bid}' OR services LIKE '%(Job: {bid})%')")
        sql(f"DELETE FROM daily_entries WHERE inv_no='BR-ADV-{bid}' OR remarks='Bridal due payment for booking #{bid}' OR services LIKE '%(Job: {bid})%'")
        sql(f"DELETE FROM bridal_payments WHERE booking_id={bid}")
        sql(f"DELETE FROM bridal_functions WHERE booking_id={bid}")
        sql(f"DELETE FROM bridal_bookings WHERE id={bid}")
    for (cid,) in sql(f"SELECT id FROM clients WHERE SUBSTR(phone,-10)='{PHONE}'") or []:
        sql(f"DELETE FROM beauty_points_log WHERE membership_id IN (SELECT id FROM memberships WHERE client_id={cid})")
        sql(f"DELETE FROM memberships WHERE client_id={cid}")
        sql(f"DELETE FROM entry_items WHERE entry_id IN (SELECT id FROM daily_entries WHERE client_id={cid})")
        sql(f"DELETE FROM daily_entries WHERE client_id={cid}")
        sql(f"DELETE FROM wa_log WHERE client_id={cid}")
        sql(f"DELETE FROM clients WHERE id={cid}")
wipe()

cl = c.post("/clients", json={"name": NAME, "phone": PHONE, "client_type": "Exclusive"}).json(); CID = cl["id"]
m = c.post(f"/clients/{CID}/membership", json={"fee_paid": 1000, "start_date": TODAY}); assert m.status_code in (200, 201), m.text
MID = int(sql(f"SELECT id FROM memberships WHERE client_id={CID}")[0][0])
# membership fee is not part of this test: snapshot after it
print(f"[{TAG}] test client {CID} ({PHONE}), Exclusive membership {MID}")

def snap():
    st = c.get("/revenue/stats").json()
    pd = c.get("/revenue/pending-dues").json()
    cr = sql(f"SELECT NVL(total_spent,0), NVL(visit_count,0) FROM clients WHERE id={CID}")[0]
    pts = sql(f"SELECT NVL(SUM(CASE WHEN entry_type='redeem' THEN -points ELSE points END),0), COUNT(*) FROM beauty_points_log WHERE membership_id={MID}")[0]
    return {"today": st["today"], "month": st["this_month"], "year": st["this_year"],
            "cash": st["cash_month"], "upi": st["upi_month"], "card": st["card_month"],
            "pending": round(sum(float(x["balance_due"] or 0) for x in pd), 2), "pending_n": len(pd),
            "spent": float(cr[0]), "visits": int(cr[1]), "points": int(pts[0]), "points_rows": int(pts[1])}
KEYS = ("today", "month", "year", "cash", "upi", "card", "pending", "pending_n", "spent", "visits", "points")

def bills(bid):
    return sql(f"""SELECT inv_no, net_total, pay_method, TO_CHAR(entry_date,'YYYY-MM-DD') FROM daily_entries
                   WHERE inv_no='BR-ADV-{bid}' OR remarks='Bridal due payment for booking #{bid}'
                      OR (visit_type='Bridal Advance' AND services LIKE '%(Job: {bid})%') ORDER BY id""") or []
def pays(bid):
    return sql(f"SELECT payment_type, amount, pay_method, TO_CHAR(payment_date,'YYYY-MM-DD') FROM bridal_payments WHERE booking_id={bid} ORDER BY payment_date, id") or []
def booking(bid):
    r = sql(f"SELECT advance_paid, balance_due, status, package_name, (SELECT COUNT(*) FROM bridal_functions f WHERE f.booking_id=b.id) FROM bridal_bookings b WHERE id={bid}")
    return r[0] if r else None

def step(label, prev, expect, extra_ok=True, note=""):
    cur = snap()
    d = {k: round(cur[k] - prev[k], 2) for k in KEYS}
    bad = {k: (d[k], v) for k, v in expect.items() if abs(d[k] - v) > 0.01}
    ok = (not bad) and extra_ok
    RESULTS.append({"step": label, "delta": d, "expect": expect, "ok": ok, "bad": bad, "note": note})
    print(f"\n  ── {label} ── {'MATCH' if ok else 'DIFFERENT'}")
    print("     change: " + ", ".join(f"{k} {v:+g}" for k, v in d.items() if v))
    if bad: print(f"     expected-vs-got: {bad}")
    if note: print(f"     {note}")
    return cur

def payload(btype, adv, method, pkg=20000, name=None, pkg_name="Bridal HD — ₹20,999", fns=None):
    return {"booking_type": btype, "client_name": name or NAME, "phone": PHONE, "wedding_date": "2027-02-14",
            "booking_date": TODAY, "advance_pay_method": method, "venue": "Test Hall", "travel_address": None,
            "reference": None, "package_name": pkg_name, "pkg_amount": pkg, "transport": 0, "discount": 0,
            "advance_paid": adv, "notes": None,
            "functions": fns if fns is not None else [{"function_name": "Bridal", "fn_date": "2027-02-14", "fn_time": "10:00",
                                                       "person_count": "1", "pkg_detail": "Bridal HD"}]}

def edit_payload(bid, **over):
    b = c.get(f"/bridal/{bid}").json()
    p = {"client_name": b["client_name"], "phone": b["phone"], "wedding_date": str(b["wedding_date"])[:10],
         "booking_date": str(b.get("booking_date") or TODAY)[:10], "venue": b.get("venue"), "travel_address": None,
         "reference": None, "package_name": b.get("package_name"), "pkg_amount": b["pkg_amount"], "transport": b["transport"],
         "discount": b["discount"], "advance_paid": b["advance_paid"], "status": b.get("status") or "Active", "notes": b.get("notes"),
         "functions": [{k: f.get(k) for k in ("function_name", "fn_date", "fn_time", "person_count", "pkg_detail", "person_name",
                                              "addon_item", "addon_amount", "artist_id", "artist_name")} for f in b.get("functions") or []]}
    for f in p["functions"]:
        if f["fn_date"]: f["fn_date"] = str(f["fn_date"])[:10]
    p.update(over)
    return {k: v for k, v in p.items() if v is not ...}

s = snap()
print(f"[{TAG}] start: today {s['today']:,.0f}, month {s['month']:,.0f}, year {s['year']:,.0f}, cash/upi/card {s['cash']:,.0f}/{s['upi']:,.0f}/{s['card']:,.0f}, pending {s['pending']:,.0f} ({s['pending_n']}), spent {s['spent']}, points {s['points']}")
START = dict(s)

# ── 1-4: new bookings with an advance, each method + split ──
made = {}
for key, btype, adv, meth, exp in (
        ("bride_cash", "Bride", 5000, "Cash", {"cash": 5000}),
        ("groom_upi", "Groom", 3000, "GPay/UPI", {"upi": 3000}),
        ("sider_card", "Sider", 2000, "Card", {"card": 2000}),
        ("bride_split", "Bride", 2500, "Split|Cash:1000|UPI:1500|Card:0", {"cash": 1000, "upi": 1500})):
    pkg = 20000 if btype != "Sider" else 6000
    r = c.post("/bridal", json=payload(btype, adv, meth, pkg=pkg, pkg_name=(None if btype == "Sider" else "Bridal HD — ₹20,999")))
    assert r.status_code in (200, 201), r.text
    bid = r.json()["id"]; made[key] = bid
    bl = bills(bid)
    e = {"today": adv, "month": adv, "year": adv, "pending": pkg - adv, "pending_n": 1, "spent": adv, "points": 0, "visits": 0,
         "cash": 0, "upi": 0, "card": 0}; e.update(exp)
    okb = len(bl) == 1 and bl[0][0] == f"BR-ADV-{bid}" and float(bl[0][1]) == adv and bl[0][2] == meth and bl[0][3] == TODAY
    s = step(f"New {btype} booking, advance {adv} {meth}", s, e, okb, f"bills: {bl}  payments: {pays(bid)}")

B1 = made["bride_cash"]

# ── 5: record a payment (UPI 4000) ──
r = c.patch(f"/bridal/{B1}/payment", params={"amount": 4000, "pay_method": "GPay/UPI", "entry_date": TODAY})
assert r.status_code == 200, r.text
bl = bills(B1)
s = step("Record payment 4000 GPay/UPI on bride #1", s,
         {"today": 4000, "month": 4000, "year": 4000, "upi": 4000, "cash": 0, "card": 0, "pending": -4000, "pending_n": 0, "spent": 4000, "points": 0, "visits": 0},
         len(bl) == 2 and bl[1][0].startswith("BR-DUE-") and bl[1][3] == TODAY, f"bills: {bl}")

# ── 6: payment with a failure injected half way ──
if AFTER:
    before_b = booking(B1); nb = len(bills(B1)); npy = len(pays(B1))
    fail("payrow")
    r = c.patch(f"/bridal/{B1}/payment", params={"amount": 1500, "pay_method": "Cash", "entry_date": TODAY}); fail("off")
    same = booking(B1) == before_b and len(bills(B1)) == nb and len(pays(B1)) == npy
    s = step("Record payment 1500 with failure injected", s, {k: 0 for k in KEYS}, r.status_code == 500 and same,
             f"HTTP {r.status_code} {r.json().get('detail')!r}; booking/bills/payments unchanged: {same}")
else:
    RESULTS.append({"step": "Record payment 1500 with failure injected", "ok": None, "note": "no injection on old code"})

# ── 7: edit, raise advance by 1000 with UPI ──
adv_now = float(booking(B1)[0])
r = c.patch(f"/bridal/{B1}/edit", json=edit_payload(B1, advance_paid=adv_now + 1000, advance_pay_method="GPay/UPI"))
assert r.status_code == 200, r.text
adj = [b for b in bills(B1) if b[0].startswith("BR-ADJ")]
s = step("Edit: raise advance +1000, method GPay/UPI", s,
         {"today": 1000, "month": 1000, "year": 1000, "upi": 1000, "cash": 0, "card": 0, "pending": -1000, "pending_n": 0, "spent": 1000, "points": 0, "visits": 0},
         len(adj) == 1 and adj[0][2] == "GPay/UPI" and adj[0][3] == TODAY and float(adj[0][1]) == 1000, f"adjustment bill: {adj}")

# ── 8: edit with the advance field missing ──
adv_now = float(booking(B1)[0]); nb = len(bills(B1))
r = c.patch(f"/bridal/{B1}/edit", json=edit_payload(B1, advance_paid=..., notes="edited without advance"))
s = step("Edit with advance field missing", s, {k: 0 for k in KEYS},
         r.status_code == 200 and float(booking(B1)[0]) == adv_now and len(bills(B1)) == nb,
         f"HTTP {r.status_code}; advance {adv_now} -> {booking(B1)[0]}; bills {nb} -> {len(bills(B1))}")

# ── 9: edit, lower advance by 500 (cash returned) ──
adv_now = float(booking(B1)[0])
r = c.patch(f"/bridal/{B1}/edit", json=edit_payload(B1, advance_paid=adv_now - 500, advance_pay_method="Cash"))
assert r.status_code == 200, r.text
adj = [b for b in bills(B1) if b[0].startswith("BR-ADJ")]
s = step("Edit: lower advance −500, method Cash", s,
         {"today": -500, "month": -500, "year": -500, "cash": -500, "upi": 0, "card": 0, "pending": 500, "pending_n": 0, "spent": -500, "points": 0, "visits": 0},
         len(adj) == 2 and float(adj[1][1]) == -500 and adj[1][3] == TODAY, f"adjustment bills: {adj}; payments: {pays(B1)}")

# ── 10: lowering with Split is refused ──
if AFTER:
    adv_now = float(booking(B1)[0]); nb = len(bills(B1))
    r = c.patch(f"/bridal/{B1}/edit", json=edit_payload(B1, advance_paid=adv_now - 200, advance_pay_method="Split|Cash:100|UPI:100|Card:0"))
    s = step("Edit: lower advance by Split (refused)", s, {k: 0 for k in KEYS},
             r.status_code == 400 and float(booking(B1)[0]) == adv_now and len(bills(B1)) == nb,
             f"HTTP {r.status_code} {r.json().get('detail')!r}")

# ── 11: edit with a failure injected half way ──
if AFTER:
    before_b = booking(B1); nb = bills(B1); npy = pays(B1)
    fn_before = sql(f"SELECT function_name, TO_CHAR(fn_date,'YYYY-MM-DD') FROM bridal_functions WHERE booking_id={B1} ORDER BY id")
    fail("payrow")
    p = edit_payload(B1, advance_paid=float(before_b[0]) + 700, advance_pay_method="Card", notes="should not stick")
    p["functions"].append({"function_name": "Reception", "fn_date": "2027-02-15"})
    r = c.patch(f"/bridal/{B1}/edit", json=p); fail("off")
    fn_after = sql(f"SELECT function_name, TO_CHAR(fn_date,'YYYY-MM-DD') FROM bridal_functions WHERE booking_id={B1} ORDER BY id")
    notes = sql(f"SELECT NVL(notes,'-') FROM bridal_bookings WHERE id={B1}")[0][0]
    same = booking(B1) == before_b and bills(B1) == nb and pays(B1) == npy and fn_after == fn_before and notes != "should not stick"
    s = step("Edit with failure injected (advance +700, new function, notes)", s, {k: 0 for k in KEYS}, r.status_code == 500 and same,
             f"HTTP {r.status_code} {r.json().get('detail')!r}; booking, bills, payments, functions, notes unchanged: {same}")
else:
    RESULTS.append({"step": "Edit with failure injected", "ok": None, "note": "no injection on old code"})

# ── 12: create with a failure injected ──
if AFTER:
    nbk = sql(f"SELECT COUNT(*) FROM bridal_bookings WHERE phone='{PHONE}'")[0][0]
    fail("payrow")
    r = c.post("/bridal", json=payload("Bride", 3333, "Cash", name=NAME + " FAIL")); fail("off")
    nbk2 = sql(f"SELECT COUNT(*) FROM bridal_bookings WHERE phone='{PHONE}'")[0][0]
    nfb = sql(f"SELECT COUNT(*) FROM daily_entries WHERE client_name LIKE '{NAME} FAIL%'")[0][0]
    s = step("New booking with failure injected", s, {k: 0 for k in KEYS}, r.status_code == 500 and nbk == nbk2 and nfb == "0",
             f"HTTP {r.status_code} {r.json().get('detail')!r}; bookings {nbk} -> {nbk2}; its bills {nfb}")

# ── 13: delete a BR- bill from Daily Entry / Revenue ──
due_id = sql(f"SELECT id FROM daily_entries WHERE remarks='Bridal due payment for booking #{B1}'")[0][0]
nb = bills(B1)
r = c.delete(f"/entries/{due_id}")
s = step("Daily Entry delete of a BR-DUE bill", s, {k: 0 for k in KEYS} if AFTER else {},
         (r.status_code == 400 and bills(B1) == nb) if AFTER else True,
         f"HTTP {r.status_code} {(r.json() or {}).get('detail')!r}; bills still there: {bills(B1) == nb}")
if not AFTER and r.status_code == 200:
    RESULTS[-1]["note"] += "  (old code deleted it; booking still counts it as paid)"

# ── 14: PDF of bride #1 ──
r = c.get(f"/bridal/{B1}/pdf")
txt = "\n".join(p.extract_text() for p in pypdf.PdfReader(io.BytesIO(r.content)).pages) if r.status_code == 200 else f"HTTP {r.status_code}"
L = [x.strip() for x in txt.splitlines()]
i0 = next((i for i, l in enumerate(L) if l.startswith("Grand Total")), 0)
i1 = next((i for i, l in enumerate(L) if l.startswith("Due Amount")), len(L))
pdf_lines = L[i0:i1 + 2]
b = booking(B1)
print("\n  ── PDF bill lines (bride #1) ──"); [print("     " + l) for l in pdf_lines]
pdf_ok = all(any(l.startswith(w) for l in pdf_lines) for w in ("Advance", "Due Payment", "Advance (added)", "Advance Reduced"))
RESULTS.append({"step": "PDF bill lines (Advance, Due Payment, Advance (added), Advance Reduced each on its own line)", "ok": pdf_ok if AFTER else None, "note": " | ".join(pdf_lines), "booking": [str(x) for x in b]})

# ── 15: booking delete with a failure injected ──
if AFTER:
    nb = bills(B1); npy = pays(B1); bk = booking(B1)
    fail("delete")
    r = c.delete(f"/bridal/{B1}"); fail("off")
    same = bills(B1) == nb and pays(B1) == npy and booking(B1) == bk
    s = step("Delete booking with failure injected (2nd bill)", s, {k: 0 for k in KEYS}, r.status_code == 500 and same,
             f"HTTP {r.status_code} {r.json().get('detail')!r}; bills, payments, booking unchanged: {same}")

# ── 16: delete bride #1 (BR-ADV + BR-DUE + 2x BR-ADJ) ──
bl = bills(B1)
paid = sum(float(x[1]) for x in bl)
from collections import defaultdict
parts = defaultdict(float)
for inv, net, pm, dt in bl:
    net = float(net)
    if pm.startswith("Split"):
        for seg in pm.split("|")[1:]:
            k, v = seg.split(":"); parts[k.lower()] += float(v)
    elif pm == "Cash": parts["cash"] += net
    elif pm in ("UPI", "GPay", "GPay/UPI", "Bank Transfer"): parts["upi"] += net
    elif pm == "Card": parts["card"] += net
bal = float(booking(B1)[1])
r = c.delete(f"/bridal/{B1}")
left = {"bills": bills(B1), "payments": pays(B1), "booking": booking(B1)}
s = step(f"Delete bride #1 (bills {[x[0].rsplit('-',1)[0] for x in bl]})", s,
         {"today": -paid, "month": -paid, "year": -paid, "cash": -parts["cash"], "upi": -parts["upi"], "card": -parts["card"],
          "pending": -bal, "pending_n": -(1 if bal > 0 else 0), "spent": -paid, "points": 0, "visits": 0},
         r.status_code == 200 and not left["bills"] and not left["payments"] and left["booking"] is None,
         f"HTTP {r.status_code}; left behind: {left}")

# ── 17: owner's digest leaves out Cancelled ──
if AFTER:
    G = made["groom_upi"]
    d0 = httpx.get(B + "/api/_test/digest", params={"fn_date": "2027-02-14"}, timeout=60).json()
    in0 = G in [x.get("booking_id") or x.get("id") for x in d0.get("bookings", d0.get("rows", []))] or NAME in json.dumps(d0)
    r = c.patch(f"/bridal/{G}/edit", json=edit_payload(G, status="Cancelled"))
    d1 = httpx.get(B + "/api/_test/digest", params={"fn_date": "2027-02-14"}, timeout=60).json()
    names1 = json.dumps(d1)
    cnt0 = json.dumps(d0).count(NAME); cnt1 = names1.count(NAME)
    s = step("Groom set to Cancelled → owner's digest", s, {"pending": -17000, "pending_n": -1, **{k: 0 for k in KEYS if k not in ('pending', 'pending_n')}},
             cnt1 < cnt0, f"test bookings in digest for 2027-02-14: {cnt0} -> {cnt1}; its advance stays in revenue")

# ── cleanup: delete the remaining bookings through the real delete, then the client ──
for k, bid in made.items():
    if booking(bid) is not None: c.delete(f"/bridal/{bid}")
end = snap()
print(f"\n[{TAG}] after all deletes vs start: " + ", ".join(f"{k} {end[k]-START[k]:+g}" for k in KEYS if abs(end[k] - START[k]) > 0.01) or "no change")
back = all(abs(end[k] - START[k]) < 0.01 for k in KEYS)
RESULTS.append({"step": "All test bookings deleted → totals back to start", "delta": {k: round(end[k] - START[k], 2) for k in KEYS}, "ok": back if AFTER else None})
leftover = sql(f"SELECT COUNT(*) FROM daily_entries WHERE SUBSTR(phone,-10)='{PHONE}' AND inv_no LIKE 'BR-%'")[0][0]
print(f"[{TAG}] BR- bills left for test phone after booking deletes: {leftover}")
RESULTS.append({"step": "BR- bills left after booking deletes", "ok": (leftover == "0") if AFTER else None, "note": leftover})
print(f"[{TAG}] fake WhatsApp calls: {len(httpx.get(B + '/api/_test/wa_calls').json())}")
wipe()
json.dump(RESULTS, open(os.path.join(os.environ.get("TEST_OUT", tempfile.gettempdir()), f"p3b_{TAG}.json"), "w"), indent=1, default=str)
print(f"[{TAG}] done; test data removed")
failed = [r["step"] for r in RESULTS if r.get("ok") is False]
if AFTER:
    print("RESULT:", "ALL PASS" if not failed else f"FAILED: {failed}")
    sys.exit(1 if failed else 0)
