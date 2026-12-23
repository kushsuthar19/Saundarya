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


def fy_start_year(day: date | None = None) -> int:
    """Financial year (1 Apr – 31 Mar) that `day` (default: India today) is
    in, named by the year it starts: 15 Feb 2027 -> 2026 (FY 2026-27)."""
    day = day or today_ist()
    return day.year if day.month >= 4 else day.year - 1


def fy_bounds(start_year: int) -> tuple[str, str]:
    """('YYYY-04-01', 'YYYY+1-03-31') for that financial year."""
    return f"{start_year}-04-01", f"{start_year + 1}-03-31"


def ist_day_utc_bounds(day: date) -> tuple[datetime, datetime]:
    """[start, end) of an India calendar day expressed in UTC, as naive
    datetimes, for comparing against columns stamped with the database's
    UTC clock (DEFAULT SYSTIMESTAMP), e.g. wa_log.sent_at."""
    start = datetime(day.year, day.month, day.day, tzinfo=IST).astimezone(timezone.utc).replace(tzinfo=None)
    return start, start + timedelta(days=1)
