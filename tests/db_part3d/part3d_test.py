"""Part 3D test on PURCHASE_TEST.  Usage: part3d_test.py <before|after>
before -> server on 8051 (cd3a076), after -> server on 8050 (new code).
Own test staff 'P3D ...' (device IDs 99031-99033, usernames p3d_*) and a
client phone 9000033xxx. Everything it makes is removed at the end (and at
the start). 'after' prints PASS/FAIL and ends with RESULT: ALL PASS.
Results go to part3d_<tag>.json in the current directory."""
import json, os, sys, traceback
import httpx

TAG = sys.argv[1]; AFTER = TAG == "after"
B = {"after": "http://127.0.0.1:8050", "before": "http://127.0.0.1:8051"}[TAG]
N = 1 if AFTER else 2                       # keeps the two runs apart
DEV = {"main": 99030 + N * 10 + 1, "del": 99030 + N * 10 + 2}
PH = f"900003300{N}"
RES = []

def sql(q=""):
    r = httpx.get(B + "/api/_test/sql", params={"q": q}, timeout=60).json()
    assert r["schema"] == "PURCHASE_TEST", f"WRONG SCHEMA {r['schema']} - stopping"; return r["rows"]
def one(q):
    r = sql(q); return r[0] if r else None
sql(); print(f"[{TAG}] schema: PURCHASE_TEST")
creds = {l.split("\t")[0]: l.split("\t")[2].strip() for l in open(os.environ["TEST_LOGINS"]) if not l.startswith("#")}
c = httpx.Client(base_url=B + "/api/v1", timeout=120)
c.headers["Authorization"] = "Bearer " + c.post("/auth/login", json={"username": "testowner", "password": creds["testowner"]}).json()["access_token"]
def today(d=""): return httpx.post(B + "/api/_test/today", params={"d": d}, timeout=30).json()["today"]

def check(section, name, observed, ok=None):
    RES.append({"section": section, "check": name, "observed": observed, "ok": ok if AFTER else None})
    print(f"  {('PASS ' if ok else 'FAIL ') if (AFTER and ok is not None) else ''}[{section}] {name}: {observed}")

NAMES = f"'P3D Main {N}','P3D Delete {N}'"
def wipe():
    ids = [int(r[0]) for r in sql(f"SELECT id FROM staff WHERE name IN ({NAMES})") or []]
    for sid in ids:
        sql(f"DELETE FROM attendance WHERE staff_id={sid}")
        sql(f"DELETE FROM salary_payments WHERE staff_id={sid}")
        sql(f"DELETE FROM system_config WHERE config_key='staff_pay_history:{sid}'")
        sql(f"UPDATE appointments SET staff_id=NULL WHERE staff_id={sid}")
    sql(f"DELETE FROM entry_items WHERE entry_id IN (SELECT id FROM daily_entries WHERE phone='{PH}')")
    sql(f"DELETE FROM daily_entries WHERE phone='{PH}'")
    sql(f"DELETE FROM wa_log WHERE phone='{PH}' OR client_id IN (SELECT id FROM clients WHERE phone='{PH}')")
    sql(f"DELETE FROM clients WHERE phone='{PH}'")
    for sid in ids:
        u = one(f"SELECT user_id FROM staff WHERE id={sid}")
        sql(f"DELETE FROM staff WHERE id={sid}")
        if u and u[0]: sql(f"DELETE FROM users WHERE id={u[0]}")
    sql(f"DELETE FROM users WHERE username IN ('p3d_main_{N}','p3d_del_{N}')")
wipe(); today("")

def section(fn):
    try: fn()
    except Exception as e:
        today("")
        check(fn.__name__, "ERROR", f"{type(e).__name__}: {str(e)[:200]}", False); traceback.print_exc()
    return fn

ST = {}
def add_staff(key, name, user=None):
    body = {"name": name, "role": "Beautician", "base_salary": 15000, "salary_type": "commission",
            "device_user_id": DEV[key]}
    if user: body.update(username=user, password="Test@1234x")
    r = c.post("/staff", json=body); assert r.status_code in (200, 201), r.text
    ST[key] = r.json()["id"]; return ST[key]
def att(sid, d, **k):
    body = {"staff_id": sid, "att_date": d, "is_present": True, **k}
    r = c.post("/attendance/upsert", json=body); assert r.status_code == 200, r.text; return r.json()
def detail(sid, month): return c.get(f"/staff/{sid}/month-detail", params={"month": month}).json()

# ── K4 duplicate username ───────────────────────────────────────────────
@section
def username_k4():
    add_staff("main", f"P3D Main {N}", user=f"p3d_main_{N}")
    r = c.post("/staff", json={"name": f"P3D Delete {N}", "role": "Beautician", "base_salary": 10000,
                               "username": "testowner", "password": "Test@1234x"})
    check("K4 username", "new staff with username 'testowner'", f"HTTP {r.status_code} {r.text[:70]}",
          r.status_code == 400 and "This username is already taken" in r.text)
    left = int(one(f"SELECT COUNT(*) FROM staff WHERE name='P3D Delete {N}'")[0])
    check("K4 username", "staff saved anyway", left, left == 0)
    sql(f"DELETE FROM staff WHERE name='P3D Delete {N}'")

# ── S9 device ID in the staff list ──────────────────────────────────────
@section
def device_s9():
    row = [s for s in c.get("/staff").json() if s["id"] == ST["main"]]
    check("S9 device ID", "staff list shows device ID", row[0].get("device_user_id") if row else "not listed",
          bool(row) and row[0].get("device_user_id") == DEV["main"])

# ── S10 time correction on a morning-duty day ───────────────────────────
@section
def morning_s10():
    sid = ST["main"]
    att(sid, "2026-12-05", morning_duty=True, half_day=False, in_time="10:00", out_time="19:00")
    a0 = detail(sid, "2026-12")["summary"]
    # what the Attendance screen sends when only a time is corrected
    att(sid, "2026-12-05", in_time="10:05", out_time="19:00")
    row = one(f"SELECT morning_duty, in_time FROM attendance WHERE staff_id={sid} AND att_date=DATE '2026-12-05'")
    a1 = detail(sid, "2026-12")["summary"]
    check("S10 times", "after a time-only save: morning duty / in time / morning pay",
          f"morning {row[0]}, in {row[1]}, pay {a0['morning_duty_pay']} -> {a1['morning_duty_pay']}",
          row[0] == "1" and row[1] == "10:05" and a1["morning_duty_pay"] == 150)
    att(sid, "2026-12-06", half_day=True, in_time="10:00", out_time="19:00")
    att(sid, "2026-12-06", in_time="10:00", out_time="19:30")
    h = one(f"SELECT half_day FROM attendance WHERE staff_id={sid} AND att_date=DATE '2026-12-06'")[0]
    check("S10 times", "half day kept after a time-only save", h, h == "1")

# ── S12 in time but no out time ─────────────────────────────────────────
@section
def out_missing_s12():
    sid = ST["main"]
    att(sid, "2026-12-03", in_time="10:00")
    d = [x for x in detail(sid, "2026-12")["days"] if x["date"] == "2026-12-03"][0]
    check("S12 no out", "day flagged 'out missing' / pay rules", f"out_missing {d.get('out_missing')}, present {d['is_present']}",
          d.get("out_missing") is True and d["is_present"] is True)

# ── L4 / S19 days not reached yet (fake today 20 Dec) ───────────────────
@section
def future_l4():
    sid = ST["main"]
    for day in (1, 2, 4, 7, 8):
        att(sid, f"2026-12-{day:02d}", in_time="10:00", out_time="19:00")
    today("2026-12-20")
    s = detail(sid, "2026-12")["summary"]
    today("")
    present = s["present_days"]
    # 20 counted days - present days (no closed days set up for the test)
    off = int(one("SELECT COUNT(*) FROM day_off_dates WHERE off_date BETWEEN DATE '2026-12-01' AND DATE '2026-12-20'")[0])
    want = 20 - present - off
    check("L4 future days", "absent days on 20 Dec (present %d)" % present,
          f"absent {s['full_absent_days']} (expected {want} = 20 − present − closed), base earned {s['base_earned']}",
          s["full_absent_days"] == want)

# ── K2 a salary change applies from this month on ───────────────────────
@section
def change_k2():
    sid = ST["main"]
    nov0 = detail(sid, "2026-11")["staff"]["base_salary"]
    r = c.put(f"/staff/{sid}", json={"base_salary": 20000})
    nov1 = detail(sid, "2026-11")["staff"]["base_salary"]; dec1 = detail(sid, "2026-12")["staff"]["base_salary"]
    c.put(f"/staff/{sid}", json={"base_salary": 22000})   # 2nd change in the same month
    nov2 = detail(sid, "2026-11")["staff"]["base_salary"]; dec2 = detail(sid, "2026-12")["staff"]["base_salary"]
    check("K2 salary change", "Nov / Dec base after 15000 -> 20000 -> 22000 in December",
          f"HTTP {r.status_code}; Nov {nov0} -> {nov1} -> {nov2}; Dec {dec1} -> {dec2}",
          r.status_code == 200 and float(nov1) == 15000 and float(nov2) == 15000 and float(dec1) == 20000 and float(dec2) == 22000)
    sal = [x for x in (c.get("/staff/salary-month", params={"month": "2026-11"}).json() if AFTER else []) if x["staff"]["id"] == sid]
    perf = [x for x in c.get("/reports/staff-performance", params={"month": "2026-11"}).json() if x["id"] == sid]
    check("K2 salary change", "Nov in Salary table / report",
          f"table {sal[0]['staff']['base_salary'] if sal else '-'}, report {perf[0]['base_salary'] if perf else '-'}",
          bool(sal and perf) and float(sal[0]["staff"]["base_salary"]) == 15000 and float(perf[0]["base_salary"]) == 15000)
    c.put(f"/staff/{sid}", json={"base_salary": 15000})

# ── K3 pay twice ────────────────────────────────────────────────────────
@section
def pay_k3():
    sid = ST["main"]
    body = {"staff_id": sid, "pay_month": "2026-12", "total_paid": 5000, "base_amount": 5000, "commission": 0}
    r1 = c.post("/salary/pay", json=body); r2 = c.post("/salary/pay", json=body)
    n = int(one(f"SELECT COUNT(*) FROM salary_payments WHERE staff_id={sid} AND pay_month='2026-12'")[0])
    check("K3 pay twice", "1st / 2nd payment for December", f"HTTP {r1.status_code} / {r2.status_code} {r2.text[:60]}; rows {n}",
          r1.status_code == 200 and r2.status_code == 400 and "Salary for December is already paid" in r2.text and n == 1)
    r3 = c.post("/salary/pay", json={**body, "pay_month": "2026-11"})
    check("K3 pay twice", "November still payable", f"HTTP {r3.status_code}", r3.status_code == 200)
    if AFTER:
        row = [x for x in c.get("/staff/salary-month", params={"month": "2026-12"}).json() if x["staff"]["id"] == sid][0]
        check("S20 paid", "Dec row: paid this month / balance", f"paid {row['paid_this_month']}, balance {row['balance']}, total {row['summary']['total_salary']}",
              row["paid_this_month"] == 5000 and row["balance"] == max(0, row["summary"]["total_salary"] - 5000))
        r4 = c.delete("/salary/pay", params={"staff_id": sid, "pay_month": "2026-12"})
        r5 = c.post("/salary/pay", json=body)
        check("K3 pay twice", "'−' removes December, then it can be paid again", f"HTTP {r4.status_code} / {r5.status_code}",
              r4.status_code == 200 and r5.status_code == 200)
        r6 = c.post("/salary/pay", json={**body, "pay_month": "2026-10", "total_paid": 0})
        check("K3 pay twice", "payment of 0", f"HTTP {r6.status_code}", r6.status_code == 400)

# ── K1 delete hides only ────────────────────────────────────────────────
@section
def delete_k1():
    sid = add_staff("del", f"P3D Delete {N}", user=f"p3d_del_{N}")
    att(sid, "2026-12-02", in_time="10:00", out_time="19:00")
    c.post("/salary/pay", json={"staff_id": sid, "pay_month": "2026-11", "total_paid": 3000})
    r = c.post("/entries", json={"client_name": "P3D Client", "phone": PH, "entry_date": "2026-12-02", "visit_type": "Walk-in",
                                 "items": [{"service_name": "Facial", "price": 800, "qty": 1, "staff_id": sid, "staff_name": f"P3D Delete {N}"}],
                                 "discount": 0, "pay_method": "Cash"})
    assert r.status_code in (200, 201), r.text
    def st():
        return {"attendance": int(one(f"SELECT COUNT(*) FROM attendance WHERE staff_id={sid}")[0]),
                "payments": int(one(f"SELECT COUNT(*) FROM salary_payments WHERE staff_id={sid}")[0]),
                "bill_lines": int(one(f"SELECT COUNT(*) FROM entry_items WHERE staff_id={sid}")[0])}
    s0 = st()
    r = c.delete(f"/staff/{sid}")
    s1 = st()
    listed = any(x["id"] == sid for x in c.get("/staff").json())
    login = httpx.post(B + "/api/v1/auth/login", json={"username": f"p3d_del_{N}", "password": "Test@1234x"}, timeout=60).status_code
    check("K1 delete", "before -> after delete", f"HTTP {r.status_code}; {s0} -> {s1}; in staff list {listed}; her login HTTP {login}",
          r.status_code == 200 and s1 == s0 and not listed and login != 200)

# ── L1/L2/L3 Salary table = staff card = Staff Performance (API) ────────
@section
def same_numbers():
    for month in ("2026-11", "2026-12"):
        perf = {x["id"]: x for x in c.get("/reports/staff-performance", params={"month": month}).json()}
        sal = {x["staff"]["id"]: x for x in c.get("/staff/salary-month", params={"month": month}).json()} if AFTER else {}
        bad, n = [], 0
        for sid in perf:
            card = detail(sid, month)["summary"]["total_salary"]
            n += 1
            if AFTER and not (sal.get(sid, {}).get("summary", {}).get("total_salary") == card == perf[sid].get("total_salary")):
                bad.append((perf[sid]["name"], sal.get(sid, {}).get("summary", {}).get("total_salary"), card, perf[sid].get("total_salary")))
        if AFTER:
            check("L1 same numbers", f"{month}: Salary table = card = report, {n} staff", bad or "all equal", not bad)
        else:
            check("L1 same numbers", f"{month}: one-request salary list",
                  f"HTTP {c.get('/staff/salary-month', params={'month': month}).status_code}; report has total_salary: {any('total_salary' in x for x in perf.values())}")

wipe(); today("")
left = int(one(f"SELECT COUNT(*) FROM staff WHERE name IN ({NAMES})")[0])
print(f"\n[{TAG}] test staff left after clean-up: {left}")
json.dump(RES, open(f"part3d_{TAG}.json", "w"), indent=1, default=str)
if AFTER:
    bad = [r for r in RES if r["ok"] is False]
    print(f"\n{len([r for r in RES if r['ok']])} pass, {len(bad)} fail")
    for r in bad: print("  FAIL", r["section"], "-", r["check"], "->", r["observed"])
    print("RESULT: ALL PASS" if not bad and left == 0 else "RESULT: FAILURES")
    sys.exit(0 if not bad and left == 0 else 1)
