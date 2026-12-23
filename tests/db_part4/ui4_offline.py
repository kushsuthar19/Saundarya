"""Part 4 screen check without the database: the real page in Chromium
(Playwright), every /api/v1 call answered from fixed test data.
Usage: python3 ui4_offline.py <path to frontend/index.html>
Checks: Broadcast gone and every other menu opens; Revenue Card box; Reports
month picker sends the month to every report and fills every box (P11);
Cash / UPI / Card line; Inquiry counts, Converted hidden, follow-up, history,
Not Interested reason, Convert to booking (form filled, Converted only after
save), auto-convert note; dashboard and bell "Follow up" lists.
Prints RESULT: ALL PASS."""
import json, os, re, sys, threading, http.server, functools
from datetime import date, timedelta
from playwright.sync_api import sync_playwright

HTML = os.path.abspath(sys.argv[1])
CALLS, DIALOGS, ERRORS, RES = [], [], [], []
def check(name, observed, ok):
    RES.append(ok); print(f"  {'PASS' if ok else 'FAIL'} {name}: {observed}")

T = str(date.today()); Y = str(date.today() - timedelta(days=3))
def summary(m):
    m = m or "2026-12"           # the old page sends no month
    k = 2 if m.endswith("-04") else 1
    return {"month": m, "fy_from": m[:4] + "-04-01" if int(m[5:]) >= 4 else str(int(m[:4]) - 1) + "-04-01", "fy_to": m + "-30",
            "income_month": {"total": 5150 * k, "bills": 5 * k, "cash": 2150 * k, "upi": 2100 * k, "card": 900 * k - 400, "unsplit": 400},
            "income_fy": {"total": 9999 * k, "bills": 9, "cash": 5000 * k, "upi": 3999 * k, "card": 1000 * k, "unsplit": 0},
            "bridal": {"Active": {"count": 2, "due": 7000}, "Completed": {"count": 1, "due": 500}, "Cancelled": {"count": 1, "due": 0}},
            "clients_month": 4 * k, "staff_worked": 3, "staff_count": 5}
INQ = [
    {"id": 1, "name": "Asha O'Neil", "phone": "9000034101", "service": "Bridal Makeup", "event_date": "2027-02-14", "budget": 0,
     "source": "Walk-in", "status": "New", "notes": "", "created_at": "2026-12-20T10:00:00", "follow_up": T, "last_contacted": Y,
     "history": [{"date": Y, "text": "WhatsApp sent"}, {"date": T, "text": "Booklet sent"}], "lost_reason": None, "converted_to": None},
    {"id": 2, "name": "Bina", "phone": "9000034102", "service": "Facial", "event_date": None, "budget": 0, "source": "Walk-in",
     "status": "Converted", "notes": "", "created_at": "2026-12-19T10:00:00", "follow_up": None, "last_contacted": None,
     "history": [], "lost_reason": None, "converted_to": {"type": "Bill", "ref": "INV-9", "date": T}},
    {"id": 3, "name": "Chitra", "phone": "9000034103", "service": "Hair Spa", "event_date": "2027-01-05", "budget": 0, "source": "Walk-in",
     "status": "Not Interested", "notes": "", "created_at": "2026-12-18T10:00:00", "follow_up": None, "last_contacted": None,
     "history": [], "lost_reason": "Price", "converted_to": None},
]
FU = [dict(INQ[0], overdue=False)]

def answer(route):
    req = route.request; u = req.url.split("/api/v1", 1)[1]; path = u.split("?")[0]
    body = req.post_data
    CALLS.append((req.method, u, json.loads(body) if body else None))
    q = dict(re.findall(r"[?&]([^=&]+)=([^&]*)", u))
    data = []
    if path == "/reports/summary": data = summary(q.get("month"))
    elif path == "/reports/service-revenue": data = [{"service_name": "Hair Cut <b>", "count": 3, "revenue": 2150 if q.get("month", "").endswith("05") else 99}]
    elif path == "/reports/staff-performance": data = [{"id": 1, "name": "Neha", "role": "B", "salary_type": "commission", "present_days": 1,
                                                        "half_day_count": 0, "services_count": 2, "monthly_revenue": 3000, "commission_amt": 60,
                                                        "base_earned": 9000, "morning_duty_pay": 0, "timing_net": 0, "total_salary": 9060}]
    elif path == "/reports/clients": data = {"month": q.get("month"), "new": {"clients": 3, "spent": 4450}, "returning": {"clients": 1, "spent": 700},
                                             "top": [{"client_id": 5, "name": "Eleven", "phone": "1", "spent": 2000, "bills": 1, "visits": 1, "is_new": True}]}
    elif path == "/revenue/stats": data = {"today": 1, "this_month": 2, "this_year": 3, "cash_month": 100, "upi_month": 200, "card_month": 345,
                                           "pending_dues": 0, "advance_paid_total": 0, "bridal_total_value": 0}
    elif path == "/inquiries/follow-ups": data = FU
    elif path == "/inquiries" and req.method == "GET": data = INQ
    elif re.fullmatch(r"/inquiries/\d+/convert", path): data = {"id": int(path.split("/")[2]), "note": "Inquiry from 20 Dec marked Converted"}
    elif path.startswith("/inquiries/"): data = {"updated": 1}
    elif path == "/appointments" and req.method == "POST": data = {"id": 55, "client_name": "x", "inquiry_converted": []}
    elif path == "/dashboard": data = {}
    elif req.method != "GET": data = {}
    route.fulfill(status=200, content_type="application/json", body=json.dumps(data))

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
    def ev(js):
        """pg.evaluate, but a missing function (old page) is a failed check, not a crash."""
        try: return pg.evaluate(js)
        except Exception as e: ERRORS.append("evaluate: " + str(e).split("\n")[0][:120]); return None
    W = lambda ms=600: pg.wait_for_timeout(ms)

    try:
        # ── 1. Broadcast gone, every other menu opens ──
        gone = ev("""()=>({btn:!!document.querySelector('[data-sec="broadcast"]'),sec:!!document.getElementById('sec-broadcast'),
            name:('broadcast' in PAGE_NAMES),fns:['renderWaTemplates','openWaBroadcastModal','sendWaBroadcast','openWaHistoryModal','getAllClientsCached'].filter(f=>typeof window[f]!=='undefined')})""")
        check("Broadcast menu, screen, name, functions gone", gone, gone == {"btn": False, "sec": False, "name": False, "fns": []})
        secs = ev("()=>[...document.querySelectorAll('.nb[data-sec]')].map(b=>b.dataset.sec)")
        opened, e0 = [], len(ERRORS)
        for sid in secs:
            ev(f"()=>go(document.querySelector('.nb[data-sec=\"{sid}\"]'),'{sid}')"); W(300)
            if ev(f"()=>document.getElementById('sec-{sid}').classList.contains('on')"): opened.append(sid)
        check("every other menu opens, no page error", (opened, ERRORS[e0:]), opened == secs and not ERRORS[e0:] and len(secs) >= 8)

        # ── 3. Revenue Card box ──
        ev("async()=>await updateRevKpis()"); W()
        rv = ev("()=>[...document.querySelectorAll('#revenue-content .kgrid .kpi')].map(k=>k.innerText.replace(/\\s+/g,' ').trim())")
        ci = next((i for i, t in enumerate(rv) if t.startswith("Card")), -1)
        check("Revenue: Card (Month) box next to UPI, filled", rv[ci - 2:ci + 1] if ci > 1 else rv,
              ci > 1 and rv[ci - 1].startswith("UPI") and rv[ci - 2].startswith("Cash") and "345" in rv[ci]
              and ev("()=>v('rv-card').closest('.kpi').className") == "kpi k-emerald")

        # ── 2. Reports ──
        n0 = len(CALLS)
        ev("async()=>{await updateReports();}"); W(800)
        first = [u for m, u, b in CALLS[n0:] if u.startswith("/reports/")]
        tm = ev("()=>tM()")
        check("picker starts on this month; every report asked for it", (ev("()=>v('rpt-month').value"), first),
              ev("()=>v('rpt-month').value") == tm and sorted(first or []) == sorted([f"/reports/{x}?month={tm}" for x in ("summary", "service-revenue", "staff-performance", "clients")]))
        def boxes():
            return ev("""()=>Object.fromEntries(['rpt-m','rpt-m-t','rpt-m-split','rpt-y','rpt-y-t','rpt-y-split','rpt-cl','rpt-br','rpt-br-split','rpt-br-due','rpt-st','rpt-st-t','rpt-ent']
                .map(id=>[id,(document.getElementById(id)||{}).textContent??null]))""")
        n0 = len(CALLS)
        ev("async()=>{v('rpt-month').value='2031-05';v('rpt-month').dispatchEvent(new Event('change'));}"); W(900)
        may = boxes(); may_calls = sorted(u for m, u, b in CALLS[n0:] if u.startswith("/reports/"))
        n0 = len(CALLS)
        ev("async()=>{v('rpt-month').value='2031-04';v('rpt-month').dispatchEvent(new Event('change'));}"); W(900)
        apr = boxes(); apr_calls = sorted(u for m, u, b in CALLS[n0:] if u.startswith("/reports/"))
        check("month change asks every report for that month", (may_calls, apr_calls),
              may_calls == sorted(f"/reports/{x}?month=2031-05" for x in ("summary", "service-revenue", "staff-performance", "clients"))
              and apr_calls == sorted(f"/reports/{x}?month=2031-04" for x in ("summary", "service-revenue", "staff-performance", "clients")))
        check("P11: every box exists and is filled", [k for k, v in may.items() if not v] or "all filled", all(may.values()))
        check("May numbers", (may["rpt-m"], may["rpt-m-split"], may["rpt-y-t"]), "5,150" in may["rpt-m"] and "Cash ₹2,150" in may["rpt-m-split"]
              and "UPI ₹2,100" in may["rpt-m-split"] and "Card ₹500" in may["rpt-m-split"] and "Old split bills ₹400" in may["rpt-m-split"] and "Apr 2031" in may["rpt-y-t"])
        check("FY line has no 'old split' part when it is 0", may["rpt-y-split"], "Old split" not in may["rpt-y-split"])
        check("bridal split + due", (may["rpt-br"], may["rpt-br-split"], may["rpt-br-due"]), may["rpt-br"] == "4" and may["rpt-br-split"] == "Active 2 · Completed 1 · Cancelled 1" and "7,500" in may["rpt-br-due"])
        check("numbers change with the month", (may["rpt-m"], apr["rpt-m"], may["rpt-cl"], apr["rpt-cl"]), may["rpt-m"] != apr["rpt-m"] and may["rpt-cl"] != apr["rpt-cl"])
        svc = ev("()=>v('svc-rev-box').innerText")
        check("Revenue by Service for the month, name shown as text", svc[:80].replace("\n", " "), "Apr 2031" in svc and "Hair Cut <b>" in svc)
        cl = ev("()=>[v('rpt-nvr-tb').innerText,v('rpt-top-tb').innerText]")
        check("new vs returning + top clients table", [x.replace("\n", " ").replace("\t", " ") for x in cl], "New" in cl[0] and "4,450" in cl[0] and "Returning" in cl[0] and "Eleven" in cl[1])
        gate = ev("()=>!!document.getElementById('reports-gate')&&!!document.getElementById('reports-pw')")
        check("Reports password gate still there", gate, gate)

        # ── 4. Inquiry ──
        ev("async()=>{v('inq-status-filter').value='';await renderInquiries('');}"); W()
        rows = ev("()=>[...document.querySelectorAll('#inq-tbody tr')].map(r=>r.innerText.replace(/\\s+/g,' '))")
        cnt = ev("()=>v('inq-counts').textContent")
        check("Converted hidden from the main list", [r[:30] for r in rows], len(rows) == 2 and not any("Bina" in r for r in rows))
        check("all still counted", cnt, cnt == "3 inquiries: New 1 · Followed Up 0 · Converted 1 · Not Interested 1")
        ev("async()=>{v('inq-status-filter').value='Converted';await renderInquiries('');}"); W()
        crow = ev("()=>v('inq-tbody').innerText")
        check("'Converted' filter shows them with the booking", crow.replace("\n", " ")[:80], "Bina" in crow and "Bill INV-9" in crow)
        ev("async()=>{v('inq-status-filter').value='';await renderInquiries('');}"); W()
        r1 = rows[0]
        check("follow-up, last contacted, history, reason shown", r1[:160],
              "Follow up today" in r1 and "Last contacted" in r1 and "History (2)" in r1 and "Reason: Price" in rows[1])
        # Not Interested: reason asked; closing the chooser changes nothing
        n0 = len(CALLS)
        ev("()=>{const s=document.querySelector('#inq-tbody select');s.value='Not Interested';s.dispatchEvent(new Event('change'));}"); W(300)
        shown = ev("()=>[v('inq-pick-modal').classList.contains('show'),v('inq-pick-opts').innerText.split('\\n').filter(Boolean)]")
        ev("()=>inqPickDone(null)"); W(400)
        put0 = [b for m, u, b in CALLS[n0:] if m == "PUT"]
        ev("()=>{const s=document.querySelector('#inq-tbody select');s.value='Not Interested';s.dispatchEvent(new Event('change'));}"); W(300)
        ev("()=>[...document.querySelectorAll('#inq-pick-opts button')].find(b=>b.innerText==='Date not free').click()"); W(400)
        put1 = [b for m, u, b in CALLS[n0:] if m == "PUT"]
        check("Not Interested asks the reason (4 choices); closed = no change", (shown, put0),
              shown == [True, ["Price", "Date not free", "Chose another salon", "Other"]] and put0 == [])
        check("reason sent with the status", put1, put1 == [{"status": "Not Interested", "lost_reason": "Date not free"}])
        # Convert to booking -> Appointment
        ev("async()=>{await renderInquiries('');}"); W()
        ev("()=>{convertInquiry(1);}"); W(300)
        ev("()=>[...document.querySelectorAll('#inq-pick-opts button')].find(b=>b.innerText==='Appointment').click()"); W(500)
        form = ev("()=>[document.getElementById('sec-appt').classList.contains('on'),v('a-name').value,v('a-phone').value,v('a-svc').value,v('a-date').value]")
        check("Appointment form opened and filled", form, form == [True, "Asha O'Neil", "9000034101", "Bridal Makeup", "2027-02-14"])
        conv_before = [u for m, u, b in CALLS if "/convert" in u]
        n0 = len(CALLS)
        ev("async()=>{await _saveAppt();}"); W(900)
        conv = [(u, b) for m, u, b in CALLS[n0:] if "/convert" in u]
        check("Converted only after the appointment saved", (conv_before, conv), conv_before == [] and conv == [("/inquiries/1/convert", {"type": "Appointment", "ref": "#55"})])
        pg.wait_for_timeout(2400)
        check("staff see the note", ev("()=>v('toast').innerText"), "Inquiry from 20 Dec marked Converted" in ev("()=>v('toast').innerText"))
        # Convert -> Bridal: form filled; a failed save (null) sends nothing
        ev("()=>{convertInquiry(1);}"); W(300)
        ev("()=>[...document.querySelectorAll('#inq-pick-opts button')].find(b=>b.innerText==='Bridal').click()"); W(500)
        bform = ev("()=>[document.getElementById('sec-bridal').classList.contains('on'),v('br-n').value,v('br-ph').value,v('br-wd').value,v('br-notes').value]")
        check("Bridal form opened and filled", bform, bform == [True, "Asha O'Neil", "9000034101", "2027-02-14", "Inquiry: Bridal Makeup"])
        src = open(HTML, encoding="utf-8").read()
        hooks = [bool(re.search(r"if\(!r\)return;\s*toast\([^\n]*\n\s*inqAfterSave\('" + k, src)) for k in ("Appointment", "Bridal", "Bill")]
        check("bill / bridal / appointment: note step runs only after a successful save", hooks, all(hooks))
        n0 = len(CALLS)
        ev("async()=>{await inqAfterSave('Bill',{inquiry_converted:[{id:7,note:'Inquiry from 22 Dec marked Converted'}]},'INV-1','X','1');}")
        pg.wait_for_timeout(2800)
        check("auto-convert note after a bill", ev("()=>v('toast').innerText"), "Inquiry from 22 Dec marked Converted" in ev("()=>v('toast').innerText"))
        # dashboard + bell
        ev("async()=>{await renderDashFollowUps();}"); W()
        dash = ev("()=>v('dash-fu-list').innerText")
        check("dashboard 'Follow up today'", dash.replace("\n", " ")[:80], "Asha O'Neil" in dash and "Today" in dash)
        ev("async()=>{clearNotifs();await loadInquiryNotifications();}"); W()
        bell = ev("()=>v('notif-list').innerText")
        check("notifications 'Follow up today'", bell.replace("\n", " ")[:80], "FOLLOW UP TODAY" in bell and "Asha O'Neil" in bell)
    except Exception as e:   # the old page lacks a feature: the remaining checks fail
        check("remaining checks", f"stopped: {type(e).__name__}: {str(e)[:100]}", False)
    check("no page errors", ERRORS or "none", not ERRORS)
    br.close()
srv.shutdown()
print("RESULT: ALL PASS" if all(RES) else "RESULT: FAILURES")
