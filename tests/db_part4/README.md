# Part 4 tests: Broadcast removed, Reports, Inquiry, appointment reminder (test-only)

Never run the database tests against the live database. They create and
remove their own data: phones `9000034Nxx`, names starting `P4 `, test staff
`P4 Staff N a/b`, bills in a far-away month (May 2031 / May 2032), inquiries
and their `inquiry_meta:<id>` rows in `system_config`. They run only on the
test schema `PURCHASE_TEST`, with the test settings file (`saundarya-test.env`,
outside git). The test server checks the schema when it starts, and every
database step checks it again. WhatsApp is always faked (nothing is sent).

| File | What it tests | Needs the DB |
|---|---|---|
| `serve4.py` | Test server: small pool (max 3), fake WhatsApp, failure injection, schema-guarded SQL, run a scheduled job now (`/api/_test/job?name=morning`), pretend the reminder campaign is set (`/api/_test/setting?appt_campaign=x`) | yes |
| `part4_test.py` | Broadcast API gone (tables kept); bill / bridal / inquiry WhatsApp and the scheduled jobs still run. Reports: income = sum of bills, Cash + UPI + Card = income, financial year from 1 April, April vs May (month picker), services joined and after discount, split service counted once, new vs returning, top clients, bridal by status with due, Staff Performance = staff card for every staff member. Revenue Card total. Inquiry: empty name / phone refused, follow-up list (today + overdue), Not Interested reason, last contacted + history, auto-convert after bill / appointment / bridal booking (linked, note), nothing changes when that save fails, Convert button, Converted still listed for the filter. Reminder: nothing without the setting; only tomorrow's Confirmed appointments with a phone; never twice. | yes |
| `logic4_offline.py` | Same report maths, inquiry details row, auto-convert (and its failure), reminder query and message, with fake database answers; `whatsapp_service.py` unchanged | no (test settings loaded) |
| `ui4_offline.py` | The real page in Chromium with the server's answers faked: Broadcast gone and every other menu opens, Revenue Card box, Reports month picker and every box (P11), Inquiry counts / Converted hidden / follow-up / history / reason / Convert to booking, notes after a save, dashboard and bell lists | no |

## Run

Run the database tests outside salon hours (before 10 AM or after 9 PM IST),
and not between 00:00 and 05:30 IST.

```bash
set -a; source /path/to/saundarya-test.env >/dev/null 2>&1; set +a
export PYTHONPATH=/path/to/saundarya
cd /some/scratch/folder                  # never the project folder (it has the real .env)
python3 /path/to/saundarya/tests/db_part4/serve4.py 8060 &
export TEST_LOGINS=/path/to/test-db/test-logins.txt
python3 /path/to/saundarya/tests/db_part4/part4_test.py after      # must end with RESULT: ALL PASS
python3 /path/to/saundarya/tests/db_part4/logic4_offline.py        # RESULT: ALL PASS
python3 /path/to/saundarya/tests/db_part4/ui4_offline.py /path/to/saundarya/frontend/index.html   # RESULT: ALL PASS
```

`part4_test.py before`, against a server on port 8061 running the previous
commit (f84582b), prints the old behaviour for a before/after table.
