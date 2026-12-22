"""
India time helpers. The server and the database clocks run on UTC, but every
business date (today's bills, the dashboard, reminders, day-off, bridal
auto-complete) is an India date. Use these instead of date.today(),
datetime.now(), SYSDATE or TRUNC(SYSDATE) for anything that means "today".
"""
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


def _utc_now() -> datetime:
    # Single source of "now" (tests replace this to fake the clock).
    return datetime.now(timezone.utc)


def now_ist() -> datetime:
    """Current India date and time, as a naive datetime (same shape as the
    old datetime.now(); binds to Oracle as DATE, like SYSDATE)."""
    return _utc_now().astimezone(IST).replace(tzinfo=None, microsecond=0)


def today_ist() -> date:
    """Today's date in India (replaces date.today() / TRUNC(SYSDATE))."""
    return now_ist().date()


def ist_day_utc_bounds(day: date) -> tuple[datetime, datetime]:
    """[start, end) of an India calendar day expressed in UTC, as naive
    datetimes, for comparing against columns stamped with the database's
    UTC clock (DEFAULT SYSTIMESTAMP), e.g. wa_log.sent_at."""
    start = datetime(day.year, day.month, day.day, tzinfo=IST).astimezone(timezone.utc).replace(tzinfo=None)
    return start, start + timedelta(days=1)
