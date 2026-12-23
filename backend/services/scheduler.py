"""
Scheduled WhatsApp reminders — runs once daily inside the FastAPI process
via APScheduler (in-process; no OS-level cron needed). Registered from
main.py's lifespan on startup, shut down on app shutdown.

Four jobs:
  - run_winback_30_job()          ('winback_30') — New/Regular clients whose
    last_visit was 30 days ago (first, gentler reminder).
  - run_winback_job()             ('winback') — New/Regular clients whose
    last_visit was 60 days ago (follow-up if they still haven't come back).
    Both skip Exclusive members and clients with an upcoming appointment,
    and catch up a day the job didn't run (see _winback_candidates).
  - run_membership_expiry_job()   ('membership') — Exclusive memberships
    expiring in exactly 7, 3, or 0 days.
  - run_bridal_auto_complete_job() — Active bridal bookings whose event
    date (wedding_date) has already passed get marked Completed, whatever
    their payment status is.

All are best-effort per client: one client's send failing (bad phone,
AiSensy hiccup) never stops the rest of the batch, and every send already
goes through send_whatsapp_template()'s own non-blocking error handling.
Each also checks wa_log first so a server restart or manual re-trigger on
the same day can't double-send the same client.
"""
import asyncio
import fcntl
import logging
import os
import sys
import tempfile
from datetime import timedelta
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from backend.core.config import settings
from backend.core.database import get_connection
from backend.core.ist import today_ist, now_ist, ist_day_utc_bounds
from backend.services.whatsapp_service import send_whatsapp_template, TEMPLATE_CAMPAIGNS

# The appointment reminder's campaign, added to the shared template list
# here (whatsapp_service.py itself is left as it is).
APPT_REMINDER_KEY = "appt_reminder"
TEMPLATE_CAMPAIGNS.setdefault(APPT_REMINDER_KEY, settings.AISENSY_CAMPAIGN_APPT_REMINDER)

logger = logging.getLogger(__name__)

# Cron times below are India time (the server clock is UTC).
_scheduler = AsyncIOScheduler(timezone="Asia/Kolkata")

# Only one app process may run the scheduler, however many workers uvicorn
# starts (otherwise every job, and every WhatsApp message, runs once per
# worker). Each worker tries a non-blocking exclusive lock on this file; the
# one that gets it runs the scheduler and holds the lock until it exits. The
# OS releases the lock automatically if that worker dies, and the others
# retry every LOCK_RETRY_SECONDS, so one of them takes over.
SCHEDULER_LOCK_FILE = os.environ.get(
    "SCHEDULER_LOCK_FILE", os.path.join(tempfile.gettempdir(), "saundarya-scheduler.lock"))
LOCK_RETRY_SECONDS = 60
_lock_fd: int | None = None
_retry_task: asyncio.Task | None = None


async def _run_in_subprocess(job_name: str):
    """Runs the named job (see backend/scripts/run_scheduled_job.py) in its
    own disposable OS process instead of inline in this event loop. On
    2026-11-10 a segfault inside the Oracle driver during the auto-Day-Off
    job crashed the entire app process, taking the live website down for
    ~13 seconds and killing the job before it could finish. Running each
    job in a subprocess means a crash there only kills that subprocess —
    the web server keeps serving requests untouched either way."""
    logger.info(f"Scheduled job '{job_name}' starting (scheduler pid {os.getpid()}).")
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "backend.scripts.run_scheduled_job", job_name,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await proc.communicate()
        output = (stdout.decode(errors="replace") + stderr.decode(errors="replace")).strip()
        if proc.returncode != 0:
            logger.error(f"Scheduled job '{job_name}' crashed (exit code {proc.returncode}): {output[-2000:]}")
        elif output:
            logger.info(output[-2000:])
    except Exception as e:
        logger.error(f"Failed to launch scheduled job '{job_name}': {e}")


# APScheduler needs real coroutine functions to await (a lambda returning a
# coroutine object would just get garbage-collected unawaited), hence one
# tiny wrapper per job rather than passing _run_in_subprocess directly.
async def _winback_30_subprocess(): await _run_in_subprocess("winback_30")
async def _winback_subprocess(): await _run_in_subprocess("winback")
async def _membership_expiry_subprocess(): await _run_in_subprocess("membership_expiry")
async def _auto_day_off_subprocess(): await _run_in_subprocess("auto_day_off")
async def _bridal_auto_complete_subprocess(): await _run_in_subprocess("bridal_auto_complete")
async def _membership_inactivity_subprocess(): await _run_in_subprocess("membership_inactivity")


async def _already_sent_today(cursor, client_id, template_key: str) -> bool:
    if not client_id:
        return False
    # sent_at is stamped by the database's UTC clock (DEFAULT SYSTIMESTAMP),
    # so "today" is the India day expressed as a UTC range.
    day_start, day_end = ist_day_utc_bounds(today_ist())
    await cursor.execute(
        """SELECT COUNT(*) FROM wa_log
           WHERE client_id=:1 AND template_key=:2 AND sent_at >= :day_start AND sent_at < :day_end""",
        {"1": client_id, "2": template_key, "day_start": day_start, "day_end": day_end}
    )
    row = await cursor.fetchone()
    return bool(row and row[0] > 0)


# A day the job didn't run (server down, crash) is caught up by the next
# run: clients whose day passed within the last WINBACK_CATCHUP_DAYS are
# still candidates, and wa_log makes sure each client gets each win-back
# message at most once per absence (nothing logged since their last visit).
WINBACK_CATCHUP_DAYS = 7


async def _winback_candidates(cursor, days: int, template_key: str):
    """Clients due a win-back message `days` after their last visit (or up
    to WINBACK_CATCHUP_DAYS later if that day was missed). Skipped:
    Exclusive members (they get the membership reminder), clients with an
    upcoming Confirmed/Pending appointment (matched by phone, last 10
    digits), and anyone already sent this message since their last visit."""
    await cursor.execute(
        f"""SELECT c.id, c.name, c.phone FROM clients c
           WHERE c.phone IS NOT NULL
             AND c.last_visit IS NOT NULL
             AND :today_ist - TRUNC(c.last_visit) BETWEEN {int(days)} AND {int(days) + WINBACK_CATCHUP_DAYS}
             AND NVL(c.client_type,'New') <> 'Exclusive'
             AND NOT EXISTS (
                 SELECT 1 FROM appointments a
                 WHERE a.status IN ('Confirmed','Pending')
                   AND TRUNC(a.appt_date) >= :today_ist
                   AND a.phone IS NOT NULL
                   AND SUBSTR(REGEXP_REPLACE(a.phone,'[^0-9]',''),-10) = SUBSTR(REGEXP_REPLACE(c.phone,'[^0-9]',''),-10))
             AND NOT EXISTS (
                 SELECT 1 FROM wa_log w
                 WHERE w.client_id = c.id AND w.template_key = :tkey
                   AND w.sent_at >= CAST(TRUNC(c.last_visit) AS TIMESTAMP))""",
        {"today_ist": today_ist(), "tkey": template_key}
    )
    return await cursor.fetchall()


async def run_winback_job():
    """New/Regular clients whose last recorded visit was 60 days ago
    (missed days caught up, see _winback_candidates)."""
    try:
        async with get_connection() as db:
            cursor = db.cursor()
            rows = await _winback_candidates(cursor, 60, "winback")
            sent = 0
            for client_id, name, phone in rows:
                if await _already_sent_today(cursor, client_id, "winback"):
                    continue
                result = await send_whatsapp_template(
                    db, phone, "winback", [name],
                    client_id=client_id, ref_id=client_id, user_name=name,
                )
                if result.get("success"):
                    sent += 1
                else:
                    logger.warning(f"Winback send failed for client {client_id}: {result.get('error')}")
            logger.info(f"Winback job: {sent} sent, {len(rows)} candidate(s) checked.")
    except Exception as e:
        logger.error(f"Winback job failed: {e}")


async def run_winback_30_job():
    """Same as run_winback_job() but a first, gentler reminder at exactly
    30 days since last visit — the existing 60-day one above still fires
    as the follow-up if they still haven't come back by then."""
    try:
        async with get_connection() as db:
            cursor = db.cursor()
            rows = await _winback_candidates(cursor, 30, "winback_30")
            # The approved template has an Image header, so a media URL is
            # required on every send — without one the send fails outright.
            image_url = f"{settings.PUBLIC_BASE_URL.rstrip('/')}/static/winback-30day.png" if settings.PUBLIC_BASE_URL else None
            sent = 0
            for client_id, name, phone in rows:
                if await _already_sent_today(cursor, client_id, "winback_30"):
                    continue
                result = await send_whatsapp_template(
                    db, phone, "winback_30", [name],
                    media_url=image_url, media_filename="winback-30day.png",
                    client_id=client_id, ref_id=client_id, user_name=name,
                )
                if result.get("success"):
                    sent += 1
                else:
                    logger.warning(f"30-day winback send failed for client {client_id}: {result.get('error')}")
            logger.info(f"30-day winback job: {sent} sent, {len(rows)} candidate(s) checked.")
    except Exception as e:
        logger.error(f"30-day winback job failed: {e}")


async def run_membership_expiry_job():
    """Active memberships whose expiry_date is exactly 7, 3, or 0 days
    from today — one of three phrasings goes into the {{2}} param."""
    phrases = {7: "expires in 7 days", 3: "expires in 3 days", 0: "expires today"}
    try:
        async with get_connection() as db:
            cursor = db.cursor()
            await cursor.execute(
                """SELECT c.id, c.name, c.phone,
                          TRUNC(m.expiry_date) - :today_ist as days_left
                   FROM memberships m
                   JOIN clients c ON c.id = m.client_id
                   WHERE m.status = 'Active'
                     AND c.phone IS NOT NULL
                     AND m.expiry_date IS NOT NULL
                     AND TRUNC(m.expiry_date) - :today_ist IN (7, 3, 0)""",
                {"today_ist": today_ist()}
            )
            rows = await cursor.fetchall()
            sent = 0
            for client_id, name, phone, days_left in rows:
                phrase = phrases.get(int(days_left))
                if not phrase or await _already_sent_today(cursor, client_id, "membership"):
                    continue
                result = await send_whatsapp_template(
                    db, phone, "membership", [name, phrase],
                    client_id=client_id, ref_id=client_id, user_name=name,
                )
                if result.get("success"):
                    sent += 1
                else:
                    logger.warning(f"Membership expiry send failed for client {client_id}: {result.get('error')}")
            logger.info(f"Membership expiry job: {sent} sent, {len(rows)} candidate(s) checked.")
    except Exception as e:
        logger.error(f"Membership expiry job failed: {e}")
    # Same morning run: tomorrow's appointment reminders (own error handling)
    await run_appt_reminder_job()


def _time_12h(t) -> str:
    """'14:30' -> '2:30 PM'; anything else is shown as it was typed."""
    t = (t or "").strip()
    try:
        hh, mm = t.split(":")[:2]
        h, m = int(hh), int(mm[:2])
        if not (0 <= h <= 23 and 0 <= m <= 59):
            raise ValueError
        return f"{(h % 12) or 12}:{m:02d} {'AM' if h < 12 else 'PM'}"
    except (ValueError, IndexError):
        return t or "your booked time"


async def run_appt_reminder_job():
    """WhatsApp reminder the day before: Confirmed appointments for tomorrow
    (India date) that have a phone. Once per appointment: skipped when
    wa_log already has a sent 'appt_reminder' for that appointment id.
    Params: {{1}} name, {{2}} date (24 Dec 2026), {{3}} time, {{4}} service."""
    if not settings.AISENSY_CAMPAIGN_APPT_REMINDER:
        logger.info("Appointment reminder: AISENSY_CAMPAIGN_APPT_REMINDER is not set, nothing sent.")
        return
    try:
        async with get_connection() as db:
            cursor = db.cursor()
            tomorrow = today_ist() + timedelta(days=1)
            await cursor.execute(
                """SELECT a.id, a.client_name, a.phone, a.appt_time, a.service
                   FROM appointments a
                   WHERE a.status = 'Confirmed'
                     AND a.phone IS NOT NULL
                     AND TRUNC(a.appt_date) = :tomorrow
                     AND NOT EXISTS (SELECT 1 FROM wa_log w
                                     WHERE w.template_key = :tkey AND w.ref_id = a.id AND w.status = 'sent')
                   ORDER BY a.appt_time, a.id""",
                {"tomorrow": tomorrow, "tkey": APPT_REMINDER_KEY}
            )
            rows = await cursor.fetchall()
            day_text = f"{tomorrow.day} {tomorrow.strftime('%b %Y')}"
            sent = 0
            for appt_id, name, phone, appt_time, service in rows:
                if not (phone or "").strip():
                    continue
                result = await send_whatsapp_template(
                    db, phone, APPT_REMINDER_KEY,
                    [name or "there", day_text, _time_12h(appt_time), service or "your appointment"],
                    ref_id=appt_id, user_name=name or "",
                )
                if result.get("success"):
                    sent += 1
                else:
                    logger.warning(f"Appointment reminder send failed for appointment {appt_id}: {result.get('error')}")
            logger.info(f"Appointment reminder job: {sent} sent, {len(rows)} appointment(s) for {tomorrow} checked.")
    except Exception as e:
        logger.error(f"Appointment reminder job failed: {e}")


async def run_auto_day_off_job():
    """If literally nobody has punched in/out anywhere by 6 PM, assume the
    salon is closed today (a Diwali-style shutdown) and auto-apply the same
    Day Off exclusion the admin's manual dashboard toggle sets — no salary
    deduction for anyone that day. Never overrides a day someone already
    showed up on, and never double-inserts if the admin already toggled it
    manually earlier in the day."""
    try:
        async with get_connection() as db:
            cursor = db.cursor()
            today = today_ist()
            try:
                await cursor.execute(
                    """SELECT COUNT(*) FROM attendance
                       WHERE TRUNC(att_date)=:today_ist
                         AND (is_present=1 OR in_time IS NOT NULL OR morning_in_time IS NOT NULL)""",
                    {"today_ist": today}
                )
            except Exception:
                # Fallback if morning_in_time column doesn't exist yet
                await cursor.execute(
                    """SELECT COUNT(*) FROM attendance
                       WHERE TRUNC(att_date)=:today_ist
                         AND (is_present=1 OR in_time IS NOT NULL)""",
                    {"today_ist": today}
                )
            row = await cursor.fetchone()
            if row and row[0] > 0:
                return  # someone showed up — not a closure day
            await cursor.execute("SELECT 1 FROM day_off_dates WHERE off_date=:today_ist", {"today_ist": today})
            if await cursor.fetchone():
                return  # already marked (e.g. admin's manual toggle)
            await cursor.execute("INSERT INTO day_off_dates (off_date) VALUES (:today_ist)", {"today_ist": today})
            await db.commit()
            logger.info("Auto Day Off: no punches by 6 PM, marked today as a business closure.")
    except Exception as e:
        logger.error(f"Auto Day Off job failed: {e}")


async def run_bridal_auto_complete_job():
    """Active bridal bookings whose event (wedding_date) is before today —
    the event has already happened, so mark it Completed regardless of
    payment status. Being paid off early must not make a booking vanish
    from the notification bell (which only shows Active bookings) days
    before its actual event — that's what used to happen when payment
    completion alone flipped the status; now only the event date passing
    does."""
    try:
        async with get_connection() as db:
            cursor = db.cursor()
            await cursor.execute(
                """UPDATE bridal_bookings
                   SET status='Completed', updated_at=SYSTIMESTAMP
                   WHERE status='Active'
                     AND wedding_date IS NOT NULL
                     AND TRUNC(wedding_date) < :today_ist""",
                {"today_ist": today_ist()}
            )
            count = cursor.rowcount
            await db.commit()
            logger.info(f"Bridal auto-complete job: {count} booking(s) marked Completed (event date passed).")
    except Exception as e:
        logger.error(f"Bridal auto-complete job failed: {e}")


MEMBERSHIP_EXPIRED_NOTE = "Membership expired"


async def _expire_memberships(cursor) -> list:
    """Owner rule: a membership whose expiry date has passed (India date)
    ends. Status Expired, the client goes back to Regular (so stops earning
    points) and the points go to 0, recorded in the points history as
    'Membership expired'. Running it again changes nothing (only Active
    memberships are picked)."""
    await cursor.execute(
        """SELECT m.id, m.client_id,
                  NVL((SELECT SUM(CASE WHEN l.entry_type='redeem' THEN -l.points ELSE l.points END)
                       FROM beauty_points_log l WHERE l.membership_id=m.id), 0)
           FROM memberships m
           WHERE m.status = 'Active' AND m.expiry_date IS NOT NULL
             AND TRUNC(m.expiry_date) < :today_ist
           FOR UPDATE OF m.status""",
        {"today_ist": today_ist()}
    )
    rows = await cursor.fetchall()
    for mem_id, client_id, balance in rows:
        balance = int(balance or 0)
        if balance > 0:
            await cursor.execute(
                """INSERT /*+ DISABLE_PARALLEL_DML */ INTO beauty_points_log
                       (membership_id, entry_type, points, reference_inv, notes)
                   VALUES (:1, 'redeem', :2, 'EXPIRED', :3)""",
                [mem_id, balance, MEMBERSHIP_EXPIRED_NOTE]
            )
        await cursor.execute(
            """UPDATE /*+ DISABLE_PARALLEL_DML */ memberships
               SET status='Expired', beauty_points=0,
                   notes = NVL(notes,'') || ' [Expired: membership end date passed]',
                   updated_at = SYSTIMESTAMP
               WHERE id=:1""",
            [mem_id]
        )
        await cursor.execute(
            "UPDATE /*+ DISABLE_PARALLEL_DML */ clients SET client_type='Regular' WHERE id=:1 AND client_type='Exclusive'",
            [client_id]
        )
    return [(r[0], int(r[2] or 0)) for r in rows]


async def _complete_past_appointments(cursor) -> int:
    """Confirmed appointments whose date has passed (India date) are marked
    Completed. Pending and Cancelled are left as they are."""
    await cursor.execute(
        """UPDATE /*+ DISABLE_PARALLEL_DML */ appointments
           SET status='Completed', updated_at=SYSTIMESTAMP
           WHERE status='Confirmed' AND appt_date IS NOT NULL AND TRUNC(appt_date) < :today_ist""",
        {"today_ist": today_ist()}
    )
    return cursor.rowcount


async def run_membership_inactivity_job():
    """Exclusive members with no visit in 60 days (+ their grace_days) are
    discontinued and moved back to Regular. Exactly the rule, queries and
    updates GET /dashboard/membership-inactivity used to run on every app
    open; now once a night. Uses whichever is MOST RECENT of the client's
    last visit, the membership's start_date, or its updated_at (so a
    just-reactivated membership gets a fresh 60-day window)."""
    try:
        async with get_connection() as db:
            cursor = db.cursor()
            await cursor.execute(
                """SELECT m.id, c.id, c.name
                   FROM memberships m
                   JOIN clients c ON c.id = m.client_id
                   WHERE m.status = 'Active'
                     AND GREATEST(NVL(c.last_visit, m.start_date), m.start_date, m.updated_at) <= :now_ist - 60 - NVL(m.grace_days,0)""",
                {"now_ist": now_ist()}
            )
            to_discontinue = await cursor.fetchall()
            for mem_id, client_id, name in to_discontinue:
                await cursor.execute(
                    # updated_at marks when the night job stopped it, so the
                    # app can show the "auto-discontinued" notice once.
                    """UPDATE memberships SET status='Discontinued',
                           notes = NVL(notes,'') || ' [Auto-discontinued: no visit in 2 months]',
                           updated_at = SYSTIMESTAMP
                       WHERE id=:1""",
                    [mem_id]
                )
                await cursor.execute(
                    "UPDATE clients SET client_type='Regular' WHERE id=:1",
                    [client_id]
                )
            if to_discontinue:
                await db.commit()
            logger.info(f"Membership inactivity job: {len(to_discontinue)} membership(s) discontinued"
                        + (f" (membership ids {[r[0] for r in to_discontinue]})" if to_discontinue else "") + ".")
    except Exception as e:
        logger.error(f"Membership inactivity job failed: {e}")

    # Same night job: memberships past their expiry date, then past
    # appointments. Each is its own transaction, so one failing doesn't
    # undo or block the others.
    try:
        async with get_connection() as db:
            cursor = db.cursor()
            expired = await _expire_memberships(cursor)
            await db.commit()
            logger.info(f"Membership expiry: {len(expired)} membership(s) expired"
                        + (f" (membership id, points zeroed: {expired})" if expired else "") + ".")
    except Exception as e:
        logger.error(f"Membership expiry step failed, nothing changed: {e}")
    try:
        async with get_connection() as db:
            cursor = db.cursor()
            done = await _complete_past_appointments(cursor)
            await db.commit()
            logger.info(f"Appointments: {done} past Confirmed appointment(s) marked Completed.")
    except Exception as e:
        logger.error(f"Past appointments step failed, nothing changed: {e}")


def _try_lock() -> bool:
    """Non-blocking attempt to become the one scheduler process."""
    global _lock_fd
    if _lock_fd is not None:
        return True
    fd = os.open(SCHEDULER_LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return False
    os.ftruncate(fd, 0)
    os.write(fd, str(os.getpid()).encode())
    _lock_fd = fd
    return True


def _add_jobs_and_start():
    # 08:55 / 09:00 / 09:05 India time — staggered a few minutes
    # apart so the jobs don't compete for DB connections at the exact same
    # tick.
    _scheduler.add_job(_winback_30_subprocess, CronTrigger(hour=8, minute=55), id="wa_winback_30", replace_existing=True)
    _scheduler.add_job(_winback_subprocess, CronTrigger(hour=9, minute=0), id="wa_winback", replace_existing=True)
    _scheduler.add_job(_membership_expiry_subprocess, CronTrigger(hour=9, minute=5), id="wa_membership_expiry", replace_existing=True)
    _scheduler.add_job(_auto_day_off_subprocess, CronTrigger(hour=18, minute=0), id="auto_day_off", replace_existing=True)
    _scheduler.add_job(_bridal_auto_complete_subprocess, CronTrigger(hour=0, minute=15), id="bridal_auto_complete", replace_existing=True)
    _scheduler.add_job(_membership_inactivity_subprocess, CronTrigger(hour=0, minute=30), id="membership_inactivity", replace_existing=True)
    _scheduler.start()
    logger.info(f"WhatsApp reminder scheduler started in pid {os.getpid()} (winback 08:55/09:00, membership expiry 09:05, auto day-off 18:00, bridal auto-complete 00:15, membership inactivity 00:30 daily).")


async def _retry_lock_forever():
    """Workers that didn't get the lock keep trying, so the scheduler moves
    to another worker if the one running it dies."""
    while True:
        await asyncio.sleep(LOCK_RETRY_SECONDS)
        if _try_lock():
            _add_jobs_and_start()
            return


def start_scheduler():
    """Call once from main.py's lifespan on startup (in every worker)."""
    global _retry_task
    if _scheduler.running:
        return
    if _try_lock():
        _add_jobs_and_start()
    else:
        logger.info(f"Scheduler already running in another worker; pid {os.getpid()} will not start it (retries every {LOCK_RETRY_SECONDS}s).")
        _retry_task = asyncio.get_running_loop().create_task(_retry_lock_forever())


def stop_scheduler():
    """Call once from main.py's lifespan on shutdown."""
    global _lock_fd, _retry_task
    if _retry_task is not None:
        _retry_task.cancel()
        _retry_task = None
    if _scheduler.running:
        _scheduler.shutdown(wait=False)
    if _lock_fd is not None:
        try:
            fcntl.flock(_lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(_lock_fd)
            _lock_fd = None
