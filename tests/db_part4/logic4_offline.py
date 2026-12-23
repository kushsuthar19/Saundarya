"""Part 4 logic check without the database (fake cursor answers).
Usage (test settings loaded, PYTHONPATH = repo): python3 logic4_offline.py
1. Revenue by Service: after discount, names joined (case / spaces), a split
   service counted once, minus lines left out, totals = bills.
2. New vs returning / Top 10 clients.
3. Inquiry details row: history kept short, fits the column, last 10 digits.
4. Auto-convert: open inquiries converted + note; a failure changes nothing.
5. Appointment reminder: setting empty -> skipped with one log line; only the
   rows the query returns are sent, with name / date / 12-hour time / service.
6. whatsapp_service.py unchanged; Broadcast router gone.
Prints RESULT: ALL PASS."""
import asyncio, json, logging, subprocess, os
from datetime import date, datetime, timedelta
import backend.routers.main_routers as mr
import backend.services.inquiry_meta as im
import backend.services.scheduler as sch

RES = []
def check(name, observed, ok):
    RES.append(ok); print(f"  {'PASS' if ok else 'FAIL'} {name}: {observed}")

class Cur:
    """Answers each execute() with the next canned result; records SQL."""
    def __init__(self, answers, fail_on=None):
        self.answers, self.sql, self.fail_on, self._last = list(answers), [], fail_on, []
        self.description = None
    async def execute(self, sql, params=None):
        self.sql.append((" ".join(sql.split()), params))
        if self.fail_on and self.fail_on in sql:
            raise RuntimeError("injected")
        self._last = self.answers.pop(0) if self.answers else []
    async def fetchall(self): return self._last
    async def fetchone(self): return self._last[0] if self._last else None
class Db:
    def __init__(self, cur): self.cur, self.commits, self.rollbacks = cur, 0, 0
    def cursor(self): return self.cur
    async def commit(self): self.commits += 1
    async def rollback(self): self.rollbacks += 1
run = asyncio.run
ADMIN = {"id": 1, "role": "admin"}

# 1. service revenue
rows = [  # entry id, discount, item id, name, line_total, split_group
    (1, 150, 11, "Hair Cut", 1000, None), (1, 150, 12, "hair  cut ", 500, None),
    (2, 0, 21, "Facial", 1000, "g1"), (2, 0, 22, "Facial", 1000, "g1"),
    (3, 0, 31, "HAIRCUT", 800, None), (3, 0, 32, "Facial", 700, None),
    (4, 100, 41, "Bridal Makeup", 5000, None), (4, 100, 42, "Less: appointment advance (Appt: 7)", -500, None),
]
out = run(mr.service_revenue(month="2031-05", current_user=ADMIN, db=Db(Cur([rows]))))
got = {r["service_name"]: (r["count"], r["revenue"]) for r in out}
check("services joined, after discount, split once", got,
      got == {"Hair Cut": (3, 2150.0), "Facial": (2, 2700.0), "Bridal Makeup": (1, 4900.0)})
nets = 1350 + 2000 + 1500 + (5000 - 500 - 100)
check("services = bills (advance line is not a service)", (sum(r["revenue"] for r in out), nets - (-500)),
      abs(sum(r["revenue"] for r in out) - (nets + 500)) < 0.01)
c1 = Cur([rows]); run(mr.service_revenue(month="2031-05", current_user=ADMIN, db=Db(c1)))
check("only the chosen month is read", c1.sql[0][1], c1.sql[0][1] == ["2031-05-01", "2031-05-31"])
try:
    run(mr.service_revenue(month="May", current_user=ADMIN, db=Db(Cur([[]])))); bad_m = "no error"
except mr.HTTPException as e: bad_m = e.status_code
check("bad month refused", bad_m, bad_m == 400)

# 2. clients
crow = [  # client_id, spent, bills, visits, first bill, name, phone, any_name
    (1, 1650, 2, 2, datetime(2031, 5, 10), "Ten", "1", "Ten"),
    (2, 2000, 1, 1, datetime(2031, 5, 10), "Eleven", "2", "Eleven"),
    (3, 700, 1, 1, datetime(2031, 4, 20), None, None, "Thirteen (bill name)"),
] + [(10 + i, 100 + i, 1, 1, datetime(2030, 1, 1), f"Old {i}", "", "") for i in range(12)]
r = run(mr.report_clients(month="2031-05", current_user=ADMIN, db=Db(Cur([crow]))))
check("new vs returning", (r["new"], r["returning"]["clients"]), r["new"] == {"clients": 2, "spent": 3650.0} and r["returning"]["clients"] == 13)
check("top 10, biggest first, name from the bill when the client has none",
      [x["name"] for x in r["top"][:3]] + [len(r["top"])], [x["name"] for x in r["top"][:3]] == ["Eleven", "Ten", "Thirteen (bill name)"] and len(r["top"]) == 10)

# 3. inquiry details
m = im.empty_meta(); m["follow_up"] = "2026-12-24"
for i in range(40): im.add_history(m, f"WhatsApp sent {i} " + "x" * 120)
txt = im._dump(m)
check("history kept to the last entries and fits VARCHAR2(2000)", (len(json.loads(txt)["history"]), len(txt)),
      len(txt) <= 1900 and json.loads(txt)["history"][-1]["text"].startswith("WhatsApp sent 39") and json.loads(txt)["follow_up"] == "2026-12-24")
check("last contacted set by a contact, not by a status note", m["last_contacted"] == str(mr.today_ist()), m["last_contacted"] == str(mr.today_ist()))
m2 = im.empty_meta(); im.add_history(m2, "Converted: Bill X", contact=False)
check("conversion note does not count as contact", m2["last_contacted"], m2["last_contacted"] is None)
check("phone last 10 digits", (im.last10("+91 98765-43210"), im.last10("12345")), im.last10("+91 98765-43210") == "9876543210")
check("broken row read as empty", im._load("{not json")["history"], im._load("{not json")["history"] == [])

# 4. auto convert
created = datetime(2026, 12, 22, 3, 0)          # UTC 03:00 = 22 Dec IST
cur = Cur([[(7, created), (9, created)], [], [None], [], [], [None], []])
db = Db(cur)
notes = run(im.auto_convert(db, "+91 90000 34101", "Bill", "INV-1", 1))
upd = [p for s, p in cur.sql if s.startswith("UPDATE /*+ DISABLE_PARALLEL_DML */ inquiries SET status='Converted'")]
merges = [json.loads(p[1]) for s, p in cur.sql if s.startswith("MERGE")]
check("open inquiries with the same phone converted, note shown", ([n["note"] for n in notes], upd, db.commits),
      [n["note"] for n in notes] == ["Inquiry from 22 Dec marked Converted"] * 2 and upd == [[7], [9]] and db.commits == 1)
check("only New / Followed Up, by last 10 digits", cur.sql[0][1], "status IN ('New','Followed Up')" in cur.sql[0][0] and cur.sql[0][1] == ["9000034101"])
check("linked to the bill", merges[0]["converted_to"]["type"] + " " + merges[0]["converted_to"]["ref"], merges[0]["converted_to"] == {"type": "Bill", "ref": "INV-1", "date": str(mr.today_ist())})
dbf = Db(Cur([[(7, created)]], fail_on="MERGE"))
notes = run(im.auto_convert(dbf, "9000034101", "Bill", "INV-2", 1))
check("a failure: rolled back, nothing reported", (notes, dbf.commits, dbf.rollbacks), notes == [] and dbf.commits == 0 and dbf.rollbacks == 1)
check("no phone: nothing done", run(im.auto_convert(Db(Cur([])), None, "Bill", "X", 1)), run(im.auto_convert(Db(Cur([])), None, "Bill", "X", 1)) == [])

# inquiry routes (K10, reason)
for body, want in (({"name": " ", "phone": "1"}, 400), ({"name": "A", "phone": ""}, 400), ({"name": "A"}, 400)):
    try: run(mr.create_inquiry(data=body, current_user=ADMIN, db=Db(Cur([])))); got = 200
    except mr.HTTPException as e: got = e.status_code
    check(f"K10 create {body}", got, got == want)
try: run(mr.update_inquiry(5, data={"status": "Not Interested"}, current_user=ADMIN, db=Db(Cur([])))); got = 200
except mr.HTTPException as e: got = (e.status_code, e.detail)
check("Not Interested needs a reason", got, got[0] == 400 and "Price" in got[1])

# 5. reminder
class Conn:
    def __init__(self, db): self.db = db
    async def __aenter__(self): return self.db
    async def __aexit__(self, *a): return False
SENT = []
async def fake_send(db, phone, key, params, **k): SENT.append((phone, key, params, k.get("ref_id"))); return {"success": True}
sch.send_whatsapp_template = fake_send
logs = []
class H(logging.Handler):
    def emit(self, rec): logs.append(rec.getMessage())
sch.logger.addHandler(H()); sch.logger.setLevel(logging.INFO)
sch.settings.AISENSY_CAMPAIGN_APPT_REMINDER = ""
calls = []
sch.get_connection = lambda: calls.append(1) or Conn(Db(Cur([])))
run(sch.run_appt_reminder_job())
check("setting empty: skipped, one log line, no DB", (logs[-1:], calls, SENT), len(logs) == 1 and "not set" in logs[0] and not calls and not SENT)
sch.settings.AISENSY_CAMPAIGN_APPT_REMINDER = "x"
rc = Cur([[(5, "Riya", "9000034150", "14:30", "Facial"), (6, "Neha", " ", "10:00", None)]])
sch.get_connection = lambda: Conn(Db(rc))
sch.today_ist = lambda: date(2026, 12, 23)
run(sch.run_appt_reminder_job())
q, p = rc.sql[0]
check("query: tomorrow, Confirmed, phone, not already sent", p,
      p == {"tomorrow": date(2026, 12, 24), "tkey": "appt_reminder"} and "a.status = 'Confirmed'" in q and "w.status = 'sent'" in q and "w.ref_id = a.id" in q)
check("sent with name / date / 12-hour time / service, blank phone skipped", SENT,
      SENT == [("9000034150", "appt_reminder", ["Riya", "24 Dec 2026", "2:30 PM", "Facial"], 5)])
check("campaign registered for send_whatsapp_template", sch.TEMPLATE_CAMPAIGNS.get("appt_reminder") is not None, "appt_reminder" in sch.TEMPLATE_CAMPAIGNS)

# 6. untouched / removed
repo = os.environ.get("PYTHONPATH", ".").split(":")[0]
d = subprocess.run(["git", "-C", repo, "diff", "HEAD", "--stat", "--", "backend/services/whatsapp_service.py"], capture_output=True, text=True).stdout
check("whatsapp_service.py unchanged", d.strip() or "no change", not d.strip())
import backend.main as bm
paths = {getattr(r, "path", "") for r in bm.app.routes}
check("Broadcast API gone", [p for p in paths if "wa-templates" in p] or "none", not [p for p in paths if "wa-templates" in p])
print("RESULT: ALL PASS" if all(RES) else "RESULT: FAILURES")
