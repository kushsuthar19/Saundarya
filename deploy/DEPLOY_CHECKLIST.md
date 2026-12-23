# Deploy checklist: server `.env` settings

Check these in the server's `.env` **before** deploying `fix/report-fixes`.
This file lists setting **names only**. Never write values here or anywhere
else in git.

## The app refuses to start without these

At startup the app checks these two. If one is wrong it stops with a
message that names the setting (never its value).

| Setting | Must be |
|---|---|
| `SECRET_KEY` | Set, not empty, and not the `CHANGE_ME…` placeholder. A long random value. |
| `ORACLE_PASSWORD` | Set, not empty, and not the old built-in default. |

The database connection also needs these. They have no usable defaults
for the live server:
`ORACLE_USER`, `ORACLE_DSN`, `ORACLE_WALLET_DIR`, `ORACLE_WALLET_PASSWORD`.

## New in Part 1

| Setting | Value to use |
|---|---|
| `REFRESH_TOKEN_EXPIRE_DAYS` | `1` (a login lasts 1 day). If `.env` still has `7`, that overrides the new default. |

## New in Part 2

| Setting | What it is | If it is missing |
|---|---|---|
| `ADMS_DEVICE_SN` | Serial number of the fingerprint machine (comma-separated if more than one). Shown on the machine under its device info. | Punches are still accepted from any device, as before. Startup logs the warning `ADMS_DEVICE_SN not set – machine address is open`. |
| `SECTION_PW_STAFF` | Starting password for the Staff section | That section can't be opened until the owner saves a new password under Change Passwords. Startup logs which ones are missing. |
| `SECTION_PW_REVENUE` | Starting password for Revenue | as above |
| `SECTION_PW_REPORTS` | Starting password for Reports | as above |
| `SECTION_PW_ATTENDANCE` | Starting PIN for Attendance | as above |

Put the **current** section passwords in these, so nothing changes for
staff. Once the owner saves a new one under Change Passwords, it's stored
bcrypt-hashed in `SYSTEM_CONFIG` and takes priority over `.env`.

## New in Part 4

| Setting | What it is | If it is missing |
|---|---|---|
| `AISENSY_CAMPAIGN_APPT_REMINDER` | AiSensy campaign name of the approved appointment-reminder template (sent the day before, by the 09:05 morning job) | No reminder is sent. The morning job logs one line: `Appointment reminder: AISENSY_CAMPAIGN_APPT_REMINDER is not set, nothing sent.` |

## Before any deploy: tests that must pass

### Part 3B bridal database tests

Part 3B ("Part 3B: bridal") was committed **without** its database tests,
because the test database couldn't be reached at the time. They were run
on 2026-12-23 on the test schema (with the Part 3C code) and passed. They
**must run and pass again** in the final full test before anything from
`fix/report-fixes` is deployed. If they don't pass, don't deploy.

- Scripts and how to run them: `tests/db_part3b/README.md`
- Test schema `PURCHASE_TEST` only, with the test settings file. Never live.
- Run outside salon hours (before 10 AM or after 9 PM IST).
- `part3b_test.py after` must print `RESULT: ALL PASS` (exit code 0). That
  covers:
  - one-transaction create, payment, edit and delete (failure injected →
    nothing saved);
  - total spent going up and down;
  - no points on bridal payments;
  - booking delete leaving no BR- bills;
  - Daily Entry refusing to delete a BR- bill;
  - the owner's digest leaving out Cancelled bookings;
  - totals back to the start afterwards.
- `ui3b.js ... after` must print `RESULT: ALL PASS`.
- Also run the bridal auto-complete job once on the test schema. Check that
  it marks only Active bookings whose wedding date is before today (India
  date) as Completed.

### Part 3C clients, membership and appointment tests

Same rules (test schema only, outside salon hours). Scripts and how to run
them: `tests/db_part3c/README.md`.

- `part3c_test.py after` must print `RESULT: ALL PASS` (exit code 0).
- `ui3c_browser.py after` must print `RESULT: ALL PASS`.

### Part 3D staff, attendance and salary tests (still pending)

Part 3D ("Part 3D: staff, attendance, salary") was committed **without** its
database tests, because the test database couldn't be reached at the time
(the checks that don't need the database passed). They **must run and pass**
in the final full test before anything from `fix/report-fixes` is deployed.
If they don't pass, don't deploy. Same rules (test schema only, outside
salon hours). Scripts and how to run them: `tests/db_part3d/README.md`.

- `part3d_test.py after` must print `RESULT: ALL PASS` (exit code 0). That
  includes the 3-way check: for every staff member, for November and
  December, Salary table = staff card = Staff Performance (show the table).
- `salary3d_offline.py` and `ui3d_offline.py` must print `RESULT: ALL PASS`.

### Part 4 Broadcast removal, reports, inquiry, reminder tests (still pending)

Part 4 ("Part 4: remove Broadcast, reports, inquiry") was also committed
**without** its database tests (test database unreachable at the time; the
checks that don't need the database passed). They **must run and pass** in
the final full test before deploy. Same rules. Scripts and how to run them:
`tests/db_part4/README.md`.

- `part4_test.py after` must print `RESULT: ALL PASS` (exit code 0).
- `logic4_offline.py` and `ui4_offline.py` must print `RESULT: ALL PASS`.
- Run `part4_test.py` outside 00:00–05:30 IST (it compares with the
  computer's own date for "today" and "tomorrow").

## After deploy, check the log

```bash
journalctl -u saundarya -n 50 | grep -E "will not start|ADMS_DEVICE_SN|Section password settings"
```

- No `will not start` line: the required settings are fine.
- No `ADMS_DEVICE_SN not set` line: the machine check is on.
- No `Section password settings not set` line: all four section passwords are set.
