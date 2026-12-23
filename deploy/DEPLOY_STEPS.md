# Deploy steps: `fix/report-fixes` (Parts 1 to 4)

Simple steps, in order. Do them **outside salon hours** (before 10 AM or after
9 PM India time). Setting **names only** here: never write a password, key or
serial number in this file or anywhere in git.

How deploying works here: anything pushed to `main` on GitHub is deployed to
the server automatically (`.github/workflows/deploy.yml` pulls `main` and
restarts the `saundarya` service). So **merging = deploying**.

The version live today is `main` at commit **`dde2c92`**. That is what you go
back to if something is wrong.

---

## 0. Before you start

- All tests in `deploy/DEPLOY_CHECKLIST.md` ("Before any deploy") have passed.
- These parts add **no new table and no new column**, so the database needs
  no migration. New data is only kept as extra rows in the existing
  `SYSTEM_CONFIG` table (section passwords, salary history, inquiry details).

## 1. Settings in the server `.env`

Log in to the server and open `/home/ubuntu/saundarya/.env`. Make sure each
of these is present (full details in `deploy/DEPLOY_CHECKLIST.md`):

| Setting | Notes |
|---|---|
| `SECRET_KEY` | Long random value, not the `CHANGE_ME…` placeholder. **The app will not start without it.** |
| `ORACLE_PASSWORD` | The real password, not the old default. **The app will not start without it.** |
| `ORACLE_USER`, `ORACLE_DSN`, `ORACLE_WALLET_DIR`, `ORACLE_WALLET_PASSWORD` | Same as now |
| `REFRESH_TOKEN_EXPIRE_DAYS` | `1` (change it if it still says `7`) |
| `ADMS_DEVICE_SN` | The fingerprint machine's serial number |
| `SECTION_PW_STAFF`, `SECTION_PW_REVENUE`, `SECTION_PW_REPORTS`, `SECTION_PW_ATTENDANCE` | The **current** section passwords / PIN, so nothing changes for staff |
| `AISENSY_CAMPAIGN_APPT_REMINDER` | AiSensy campaign of the approved day-before reminder template. Leave empty until it is approved (then no reminder is sent, nothing breaks). |

## 2. Back up first

On the server:

```bash
cd /home/ubuntu
cp -a saundarya saundarya-backup-$(date +%Y%m%d)      # code + .env + uploads (invoices, booklet)
cd saundarya && git log --oneline -1                   # write this down: should be dde2c92
```

Database (Oracle Cloud console → Autonomous Database → your live database):

- Write down the **exact date and time** you start (for a point-in-time
  restore if ever needed; the database keeps automatic backups).
- Optional but good: **More actions → Create manual backup** (if a backup
  bucket is set up), or a Data Pump export of the live schema.

## 3. Deploy

1. On GitHub, open a pull request **from `fix/report-fixes` into `main`**.
2. Check it lists the 7 commits (Part 1 … Part 4) and nothing else.
3. Merge it. GitHub Actions starts **Deploy Saundarya** by itself.
4. Wait until that run is green (Actions tab). It takes about a minute.

## 4. Check it works (5 minutes)

On the server:

```bash
curl -i http://127.0.0.1:8000/api/health          # must be HTTP 200
journalctl -u saundarya -n 80 --no-pager | grep -E "will not start|ADMS_DEVICE_SN|Section password|ERROR"
```

- `HTTP 200` and **no** `will not start` line: the app is up.
- No `ADMS_DEVICE_SN not set` and no `Section password settings not set` line.

In the browser (owner login), quickly:

- Log in, open every menu item: Dashboard, Appointments, Bridal, Daily
  Entry, Clients, Inquiry, Staff, Revenue, Reports. Each opens (Staff /
  Revenue / Reports / Attendance ask their usual password).
- Save one small test bill → it shows its invoice. Delete it again.
- Reports: change the month → the numbers change.
- Punch on the fingerprint machine → it shows in today's attendance.
- Log in as a staff member on a phone: Daily Entry and Appointments work.

If all that is fine, you're done. Keep the backup folder for a few weeks.

## 5. Roll back if something is wrong

Fastest (on the server, back to the old version in one minute):

```bash
cd /home/ubuntu/saundarya
git reset --hard dde2c92
sudo systemctl restart saundarya
curl -i http://127.0.0.1:8000/api/health          # HTTP 200 again
```

Then make GitHub match, so the next push doesn't bring the new code back:
on GitHub, open the merged pull request and click **Revert**, then merge the
revert pull request (this deploys `main` = old code again).

Notes:

- No table or column was changed, so the old code runs on the same
  database without any database undo.
- The extra settings in `.env` can stay; the old code ignores them.
- Only if data itself went wrong: restore the database to the time you wrote
  down in step 2 (Oracle Cloud console → Autonomous Database → Restore).
  This undoes **everything** saved after that time, so it's the last resort.
- Your `saundarya-backup-YYYYMMDD` folder has the old code, `.env` and
  `uploads/` if anything there needs copying back.
