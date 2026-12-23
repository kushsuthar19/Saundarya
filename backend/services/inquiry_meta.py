"""Extra inquiry details kept in system_config (no new table or column).

One row per inquiry: config_key = 'inquiry_meta:<inquiry id>', config_value =
a small JSON:
  {"follow_up": "YYYY-MM-DD" | null,
   "last_contacted": "YYYY-MM-DD" | null,
   "history": [{"date": "YYYY-MM-DD", "text": "WhatsApp sent"}, ...]  (last 15),
   "lost_reason": "Price" | "Date not free" | "Chose another salon" | "Other" | null,
   "converted_to": {"type": "Bridal" | "Appointment" | "Bill", "ref": "...", "date": "YYYY-MM-DD"} | null}

The status itself stays in inquiries.status (New / Followed Up / Converted /
Not Interested); staff notes (inquiries.notes) are never touched.
"""
import json
import logging
import re
from datetime import timedelta

from backend.core.ist import today_ist

logger = logging.getLogger(__name__)

META_PREFIX = "inquiry_meta:"
OPEN_STATUSES = ("New", "Followed Up")
LOST_REASONS = ("Price", "Date not free", "Chose another salon", "Other")
HISTORY_KEEP = 15
_MAX_LEN = 1900          # config_value is VARCHAR2(2000)


def empty_meta() -> dict:
    return {"follow_up": None, "last_contacted": None, "history": [],
            "lost_reason": None, "converted_to": None}


def _load(value) -> dict:
    meta = empty_meta()
    try:
        meta.update(json.loads(value or "{}"))
    except (TypeError, ValueError):
        pass
    if not isinstance(meta.get("history"), list):
        meta["history"] = []
    return meta


def _dump(meta: dict) -> str:
    meta["history"] = meta.get("history", [])[-HISTORY_KEEP:]
    text = json.dumps(meta, ensure_ascii=False, separators=(",", ":"))
    while len(text) > _MAX_LEN and meta["history"]:
        meta["history"].pop(0)
        text = json.dumps(meta, ensure_ascii=False, separators=(",", ":"))
    return text


def last10(phone) -> str:
    return re.sub(r"\D", "", phone or "")[-10:]


async def get_meta(cursor, inquiry_id: int) -> dict:
    await cursor.execute("SELECT config_value FROM system_config WHERE config_key=:1",
                         [f"{META_PREFIX}{inquiry_id}"])
    row = await cursor.fetchone()
    return _load(row[0] if row else None)


async def all_meta(cursor) -> dict:
    """{inquiry id: meta} for every inquiry that has a row."""
    await cursor.execute("SELECT config_key, config_value FROM system_config WHERE config_key LIKE :1",
                         [META_PREFIX + "%"])
    out = {}
    for key, value in await cursor.fetchall():
        try:
            out[int(key[len(META_PREFIX):])] = _load(value)
        except ValueError:
            continue
    return out


async def put_meta(cursor, inquiry_id: int, meta: dict, user_id) -> None:
    """Insert or replace the row. Does not commit (caller's transaction)."""
    await cursor.execute(
        """MERGE /*+ DISABLE_PARALLEL_DML */ INTO system_config t
           USING (SELECT :1 AS k, :2 AS v, :3 AS u FROM dual) s ON (t.config_key = s.k)
           WHEN MATCHED THEN UPDATE SET t.config_value = s.v, t.updated_by = s.u, t.updated_at = SYSTIMESTAMP
           WHEN NOT MATCHED THEN INSERT (config_key, config_value, updated_by, updated_at)
                VALUES (s.k, s.v, s.u, SYSTIMESTAMP)""",
        [f"{META_PREFIX}{inquiry_id}", _dump(meta), user_id])


async def delete_meta(cursor, inquiry_id: int) -> None:
    await cursor.execute("DELETE /*+ DISABLE_PARALLEL_DML */ FROM system_config WHERE config_key=:1",
                         [f"{META_PREFIX}{inquiry_id}"])


def add_history(meta: dict, text: str, contact: bool = True) -> None:
    day = today_ist().isoformat()
    meta.setdefault("history", []).append({"date": day, "text": text})
    meta["history"] = meta["history"][-HISTORY_KEEP:]
    if contact:
        meta["last_contacted"] = day


def _day_label(d) -> str:
    return f"{d.day} {d.strftime('%b')}"


async def mark_converted(cursor, inquiry_id: int, kind: str, ref, user_id, created_at=None) -> dict:
    """Status Converted + link, on the caller's transaction (no commit)."""
    await cursor.execute(
        "UPDATE /*+ DISABLE_PARALLEL_DML */ inquiries SET status='Converted', updated_at=SYSTIMESTAMP WHERE id=:1",
        [inquiry_id])
    meta = await get_meta(cursor, inquiry_id)
    meta["converted_to"] = {"type": kind, "ref": str(ref), "date": today_ist().isoformat()}
    add_history(meta, f"Converted: {kind} {ref}", contact=False)
    await put_meta(cursor, inquiry_id, meta, user_id)
    label = ""
    if created_at is not None:
        # created_at is stamped with the database clock (UTC)
        label = _day_label(created_at + timedelta(hours=5, minutes=30))
    return {"id": inquiry_id, "created": label,
            "note": f"Inquiry from {label} marked Converted" if label else "Inquiry marked Converted"}


async def auto_convert(db, phone, kind: str, ref, user_id) -> list:
    """After a bridal booking, appointment or bill has been SAVED (committed):
    every open inquiry (New / Followed Up) with the same phone (last 10
    digits) becomes Converted and is linked to it. Its own transaction;
    any failure is logged and leaves the inquiries as they were (the
    booking / bill is already saved and is never affected)."""
    p10 = last10(phone)
    if len(p10) < 10:
        return []
    cursor = db.cursor()
    try:
        await cursor.execute(
            """SELECT id, created_at FROM inquiries
               WHERE status IN ('New','Followed Up')
                 AND SUBSTR(REGEXP_REPLACE(phone,'[^0-9]',''),-10) = :1
               ORDER BY id FOR UPDATE""", [p10])
        rows = await cursor.fetchall()
        notes = [await mark_converted(cursor, iid, kind, ref, user_id, created) for iid, created in rows]
        await db.commit()
        return notes
    except Exception as e:
        try:
            await db.rollback()
        except Exception:
            pass
        logger.error(f"Inquiry auto-convert after {kind} {ref} failed (booking kept, inquiries unchanged): {e}")
        return []
