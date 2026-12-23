# Part 3D staff, attendance and salary tests (test-only)

Never run the database tests against the live database. They create and
remove test staff (`P3D ...`, usernames `p3d_*`), attendance, salary
payments, a bill and a `staff_pay_history:` row in `system_config`. They run
only on the test schema `PURCHASE_TEST`, with the test settings file
(`saundarya-test.env`, outside git). The test server checks the schema when
it starts, and every database step checks it again. WhatsApp is faked.

| File | What it tests | Needs the DB |
|---|---|---|
| `serve3d.py` | Test server: small pool (max 3), fake WhatsApp, failure injection, schema-guarded SQL, fake "today" (`/api/_test/today?d=2026-12-20`) | yes |
| `part3d_test.py` | Duplicate username refused cleanly. Device ID in the staff list. Time-only save keeps Morning Duty (₹150) and Half Day. "Out missing" flag. 20 Dec: days not reached yet are not absent. Salary change applies from this month on (November keeps the old salary in the card, Salary table and report). Salary paid twice for a month refused; "−" removes it; ₹0 refused. Delete only hides (attendance, payments, bill lines kept; login stopped). For every staff member, November and December: Salary table = staff card = Staff Performance. | yes |
| `salary3d_offline.py` | The shared salary formula gives exactly the old month-detail numbers on 2,000 random past months; current/future months; the salary-history lookup | no (test settings loaded) |
| `ui3d_offline.py` | The real page in Chromium with the server's answers faked: Salary table from one request per month, 12 cells (Paid filled), timing, fixed salary, + / − buttons, Staff Performance columns, time-only save, "Out time missing", device ID on cards, apostrophe names | no |

## Run

Run the database tests outside salon hours (before 10 AM or after 9 PM IST).

```bash
set -a; source /path/to/saundarya-test.env >/dev/null 2>&1; set +a
export PYTHONPATH=/path/to/saundarya
python3 tests/db_part3d/serve3d.py 8050 &
export TEST_LOGINS=/path/to/test-db/test-logins.txt
python3 tests/db_part3d/part3d_test.py after        # must end with RESULT: ALL PASS
python3 tests/db_part3d/salary3d_offline.py         # RESULT: ALL PASS
python3 tests/db_part3d/ui3d_offline.py frontend/index.html   # RESULT: ALL PASS
```

`part3d_test.py before`, against a server on port 8051 running the previous
commit, prints the old behaviour for a before/after table.
