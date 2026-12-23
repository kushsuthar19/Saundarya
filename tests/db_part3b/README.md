# Part 3B bridal tests (test-only)

Never run these against the live database. They create and delete bookings
and bills. They run only on the test schema `PURCHASE_TEST`, using the test
settings file (`saundarya-test.env`, outside git). The test server checks the
schema when it starts and refuses to run on anything else. Every database
step checks it again.

| File | What it tests | Needs the DB |
|---|---|---|
| `serve3b.py` | Test server: small pool (max 3), fake WhatsApp (nothing is sent), failure injection, schema-guarded SQL route | yes |
| `part3b_test.py` | Bride, Groom and Sider bookings with an advance (each method plus split). Record Payment. Edit raising and lowering the advance, and with the advance field missing. Failure injected half way through create, payment, edit and delete (nothing may be saved). Daily Entry refuses to delete a BR- bill. Bridal PDF payment lines. Booking delete removes every BR- bill. Owner's digest leaves out Cancelled bookings. After each step it checks today, month and year, Cash/UPI/Card, pending dues, client total spent, visits and points. | yes |
| `ui3b.js` | The page's own bridal functions against a fake page: double-click locks, no "already exists" error, package and ₹0 block, future-date and split questions, Groom Wedding Day row, Edit advance method | no |
| `pdf3b_offline.py` | Bare "Split" bill PDF and bridal PDF payment lines | no |

## Run

Run outside salon hours (before 10 AM or after 9 PM IST). The test schema
shares the live database's session limit.

```bash
# 1. load the test settings without printing them, then start the new code
set -a; source /path/to/saundarya-test.env >/dev/null 2>&1; set +a
export PYTHONPATH=/path/to/saundarya          # repo checkout being deployed
python3 tests/db_part3b/serve3b.py 8030 &      # prints "schema check: PURCHASE_TEST"

# 2. run the database test (it removes its own test data at the end)
TEST_LOGINS=/path/to/test-db/test-logins.txt python3 tests/db_part3b/part3b_test.py after
#    must end with: RESULT: ALL PASS   (exit code 0)

# 3. tests without the database
TZ=Asia/Kolkata node tests/db_part3b/ui3b.js frontend/index.html after   # RESULT: ALL PASS
python3 tests/db_part3b/pdf3b_offline.py
```

`part3b_test.py before`, against a server on port 8031 running the previous
commit, prints the old behaviour for a before/after table. It has no
failure injection and no pass/fail result.
