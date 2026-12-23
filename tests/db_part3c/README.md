# Part 3C client, membership and appointment tests (test-only)

Never run these against the live database. They create and delete clients,
memberships, bills, appointments and WhatsApp log rows. They run only on
the test schema `PURCHASE_TEST`, using the test settings file
(`saundarya-test.env`, outside git). The test server checks the schema when
it starts and refuses to run on anything else. Every database step checks
it again. WhatsApp is always faked: nothing is sent.

| File | What it tests | Needs the DB |
|---|---|---|
| `serve3c.py` | Test server: small pool (max 3), fake WhatsApp, failure injection (the next SQL statement matching a pattern fails), runs a night job on request, schema-guarded SQL route | yes |
| `part3c_test.py` | Client list pages and count. Duplicate phone refused on edit. Client delete with a failure injected (nothing changed), then a real delete of a client with a WhatsApp log. Enrolment and renewal fee bills (dated today, chosen method, all-or-nothing with a failure injected, today/month/year and Cash/UPI/Card totals). Manual points 0/minus refused. Restart keeps the balance. Current and older points history. Odd membership IDs ignored. Night job: expired member goes to Regular with 0 points and a "Membership expired" row, past Confirmed appointments become Completed, a 2nd run changes nothing. Appointments: staff link, date with an explicit format, staff can edit, only the owner deletes, status change, today-only list, the advance bills (AP-ADV / AP-ADJ) in revenue and taken off the final bill once. Win-back: no Exclusive members, no clients with a future appointment, a missed day caught up once. | yes |
| `ui3c_browser.py` | The real page in Chromium (Playwright): client list pages, an apostrophe name on the Delete buttons, appointment dates DD/MM/YYYY and days newest first, the clash question, a saved service/staff not in the dropdown, the Daily Entry advance line | yes |

## Run

Run outside salon hours (before 10 AM or after 9 PM IST). The test schema
shares the live database's session limit.

```bash
# 1. load the test settings without printing them, then start the new code
set -a; source /path/to/saundarya-test.env >/dev/null 2>&1; set +a
export PYTHONPATH=/path/to/saundarya          # repo checkout being deployed
python3 tests/db_part3c/serve3c.py 8040 &

# 2. the tests (each removes its own test data at the end)
export TEST_LOGINS=/path/to/test-db/test-logins.txt
python3 tests/db_part3c/part3c_test.py after     # must end with RESULT: ALL PASS
python3 tests/db_part3c/ui3c_browser.py after    # must end with RESULT: ALL PASS
```

`before` instead of `after`, against a server on port 8041 running the
previous commit, prints the old behaviour for a before/after table. It has
no pass/fail result.
