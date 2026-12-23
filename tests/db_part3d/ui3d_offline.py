"""Part 3D screen check without the database: the real page in Chromium
(Playwright), every /api/v1 call answered from fixed test data.
Usage: python3 ui3d_offline.py <path to frontend/index.html>
Checks: Salary table shows the server's numbers for the chosen month (incl.
timing, fixed salary, Paid, Balance), + / − buttons send a payment for the
chosen month / remove it, Staff Performance columns and numbers, time-only
save sends no Half Day / Morning Duty, 'Out time missing' warning, device ID
on staff cards, apostrophe names on staff / bridal / inquiry buttons.
Prints RESULT: ALL PASS."""
import json, os, re, sys, threading, http.server, functools
from playwright.sync_api import sync_playwright

HTML = os.path.abspath(sys.argv[1])
CALLS, DIALOGS, ERRORS, RES = [], [], [], []
def check(name, observed, ok):
    RES.append(ok); print(f"  {'PASS' if ok else 'FAIL'} {name}: {observed}")

STAFF = [{"id": 1, "name": "Neha O'Brien", "role": "Beautician", "phone": "1", "join_date": None, "base_salary": 15000,
          "commission_pct": 10, "salary_type": "commission", "days_present": 0, "total_services": 0, "comm_earned": 0,
          "paid_salary": 0, "av_class": "a0", "is_active": 1, "device_user_id": 7},
         {"id": 2, "name": "Riya", "role": "Receptionist", "phone": "2", "join_date": None, "base_salary": 9000,
          "commission_pct": 0, "salary_type": "fixed", "days_present": 0, "total_services": 0, "comm_earned": 0,
          "paid_salary": 0, "av_class": "a0", "is_active": 1, "device_user_id": None}]
def summ(total, base, comm, md, timing, rev, n):
    return {"present_days": 18, "half_day_count": 1, "morning_duty_count": md // 150, "per_day_salary": 484,
            "counted_days": 20, "full_absent_days": 2, "day_off_count": 0, "free_holidays": 2, "chargeable_absent_days": 0.5,
            "absence_deduction": 242, "base_earned": base, "services_count": n, "monthly_revenue": rev, "commission_pct": 0.02,
            "commission_amt": comm, "morning_duty_pay": md, "timing_net": timing, "total_salary": total,
            "late_deduction_total": 20, "overtime_addition_total": 0, "timing_breakdown": "", "effective_days": 17.5}
SAL = {"2026-11": [{"staff": STAFF[0] | {"base_salary": 15000}, "month": "2026-11", "days_in_month": 30,
                    "summary": summ(15111, 14758, 503, 0, -150, 25150, 31), "paid_this_month": 15111, "payments_this_month": 1, "balance": 0},
                   {"staff": STAFF[1], "month": "2026-11", "days_in_month": 30,
                    "summary": summ(9000, 9000, 0, 0, 0, 0, 0), "paid_this_month": 0, "payments_this_month": 0, "balance": 9000}],
       "2026-12": [{"staff": STAFF[0], "month": "2026-12", "days_in_month": 31,
                    "summary": summ(16388, 14758, 1230, 450, -50, 61500, 44), "paid_this_month": 0, "payments_this_month": 0, "balance": 16388},
                   {"staff": STAFF[1], "month": "2026-12", "days_in_month": 31,
                    "summary": summ(8710, 8710, 0, 0, 0, 0, 0), "paid_this_month": 0, "payments_this_month": 0, "balance": 8710}]}
PERF = [{"id": 1, "name": "Neha O'Brien", "role": "Beautician", "salary_type": "commission", "present_days": 18, "half_day_count": 1,
         "services_count": 44, "monthly_revenue": 61500, "commission_amt": 1230, "base_earned": 14758, "morning_duty_pay": 450,
         "timing_net": -50, "total_salary": 16388}]
ATT = [{"id": 9, "staff_id": 1, "att_date": "__TODAY__", "is_present": True, "in_time": "10:00", "out_time": None,
        "hours_worked": None, "half_day": True, "morning_duty": True}]

def answer(route):
    req = route.request; u = req.url.split("/api/v1", 1)[1]; path = u.split("?")[0]
    body = req.post_data
    CALLS.append((req.method, u, json.loads(body) if body else None))
    data = []
    if path == "/staff/salary-month": data = SAL.get(re.search(r"month=([\d-]+)", u).group(1), [])
    elif path == "/staff": data = STAFF
    elif path == "/reports/staff-performance": data = PERF
    elif path == "/attendance": data = ATT
    elif path == "/salary/pay": data = {"ok": True}
    elif path.startswith("/attendance/upsert"): data = ATT[0]
    elif path.startswith("/attendance/day-off"): data = {"att_date": "2026-12-23", "is_day_off": False}
    route.fulfill(status=200, content_type="application/json", body=json.dumps(data))

from datetime import date as _date
ATT[0]["att_date"] = str(_date.today())
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(http.server.SimpleHTTPRequestHandler, directory=os.path.dirname(HTML)))
threading.Thread(target=srv.serve_forever, daemon=True).start()
with sync_playwright() as p:
    br = p.chromium.launch(); ctx = br.new_context(bypass_csp=True)
    pg = ctx.new_page()
    pg.route("**/api/v1/**", answer)
    pg.on("dialog", lambda d: (DIALOGS.append(d.message), d.accept()))
    pg.on("pageerror", lambda e: ERRORS.append(str(e)[:160]))
    pg.goto(f"http://127.0.0.1:{srv.server_address[1]}/{os.path.basename(HTML)}"); pg.wait_for_timeout(1500)
    pg.evaluate("()=>{_token='t';_role='admin';}")

    # ── Salary table ──
    def table(month):
        pg.evaluate(f"async()=>{{v('sal-month').value='{month}';await renderSalary();}}")
        return pg.evaluate("()=>[...document.querySelectorAll('#sal-tbody tr')].map(tr=>[...tr.children].map(td=>td.innerText.replace(/\\s+/g,' ').trim()))")
    nov, dec = table("2026-11"), table("2026-12")
    asked = [u for m, u, b in CALLS if u.startswith("/staff/salary-month")]
    check("one request per month", asked, asked == ["/staff/salary-month?month=2026-11", "/staff/salary-month?month=2026-12"])
    check("12 cells per row (Paid column filled)", [len(r) for r in dec], all(len(r) == 12 for r in nov + dec))
    check("Nov: total / paid / balance", nov[0][8:11], nov[0][8].startswith("₹15,111") and "₹15,111" in nov[0][9] and nov[0][10] == "₹0")
    check("Dec: total with timing, morning duty", (dec[0][8], dec[0][7]), dec[0][8].startswith("₹16,388") and "50 timing" in dec[0][8] and "₹450" in dec[0][7])
    check("fixed salary: no commission", dec[1][6], dec[1][6].startswith("₹0") and "Fixed salary" in dec[1][6])
    # + pays the typed amount for December
    n0 = len(CALLS)
    pg.evaluate("()=>{v('sal-adj-1').value='16388';document.querySelector(\"[onclick='adjSalary(1,1)']\").click();}"); pg.wait_for_timeout(800)
    pay = [(m, u, b) for m, u, b in CALLS[n0:] if u.startswith("/salary/pay")]
    check("+ sends a payment for the chosen month", pay[:1], bool(pay) and pay[0][0] == "POST" and pay[0][2]["pay_month"] == "2026-12" and pay[0][2]["total_paid"] == 16388)
    # − on November (paid) asks and removes
    table("2026-11"); n0, d0 = len(CALLS), len(DIALOGS)
    pg.evaluate("()=>document.querySelector(\"[onclick='adjSalary(1,-1)']\").click()"); pg.wait_for_timeout(800)
    rm = [(m, u) for m, u, b in CALLS[n0:] if u.startswith("/salary/pay")]
    check("− asks, then removes November's payment", (DIALOGS[d0:], rm), bool(DIALOGS[d0:]) and "November 2026" in DIALOGS[d0] and rm == [("DELETE", "/salary/pay?staff_id=1&pay_month=2026-11")])

    # ── Staff Performance ──
    pg.evaluate("async()=>await renderStaffPerfReport()")
    hdr = pg.evaluate("()=>[...document.querySelector('#perf-tb').closest('table').querySelectorAll('th')].map(t=>t.innerText)")
    cells = pg.evaluate("()=>[...document.querySelectorAll('#perf-tb tr:first-child td')].map(td=>td.innerText.replace(/\\s+/g,' ').trim())")
    check("report columns", hdr, hdr == ["Staff", "Services", "Business done", "Commission", "Salary"])
    check("report numbers = server", cells[2:], cells[2].startswith("₹61,500") and cells[3].startswith("₹1,230") and cells[4].startswith("₹16,388"))

    # ── Attendance ──
    # after the shift (7:45 PM) the warning shows for today
    pg.evaluate("()=>{window.isAttendanceLocked=()=>true;}")
    pg.evaluate("async()=>await _renderAttList(v('att-list'),true)")
    warn = pg.evaluate("()=>v('att-list').innerText.includes('Out time missing')")
    check("'Out time missing' after 7:45 PM", warn, warn)
    n0 = len(CALLS)
    pg.evaluate("async()=>{v('att-out-1').value='19:30';await saveAttTime(1);}")
    up = [b for m, u, b in CALLS[n0:] if u.startswith("/attendance/upsert")]
    check("time-only save: no half day / morning duty sent, present kept", up,
          bool(up) and "half_day" not in up[0] and "morning_duty" not in up[0] and up[0]["is_present"] is True and up[0]["out_time"] == "19:30")

    # ── Staff cards: device ID, apostrophe delete ──
    pg.evaluate("async()=>await renderStaffGrid()")
    grid = pg.evaluate("()=>v('staff-grid').innerText")
    check("device ID on cards", ("Device ID: #7" in grid, "Device ID: not linked" in grid), "Device ID: #7" in grid and "Device ID: not linked" in grid)
    e0, d0 = len(ERRORS), len(DIALOGS)
    pg.evaluate("()=>{window.deleteStaff=(id,n)=>confirm('Delete '+n+'?');}")
    pg.evaluate("()=>document.querySelector(\"[onclick^='deleteStaff(1,']\").click()"); pg.wait_for_timeout(300)
    check("staff Delete with O'Brien", (DIALOGS[d0:], ERRORS[e0:]), DIALOGS[d0:] == ["Delete Neha O'Brien?"] and not ERRORS[e0:])
    # bridal / inquiry buttons: built the same way, check the HTML they produce
    src = open(HTML, encoding="utf-8").read()
    left = [m for m in re.findall(r"on(?:click|change)=\"[^\"]*'\$\{[^}]*(?:name|Name)[^}]*\}'", src)
            if "pdfName" not in m]   # a PDF file name, not a person's name
    check("no name left inside '...' in a button", left[:3] or "none", not left)
    check("no page errors", ERRORS or "none", not ERRORS)
    br.close()
srv.shutdown()
print("RESULT: ALL PASS" if all(RES) else "RESULT: FAILURES")
