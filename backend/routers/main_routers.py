"""
Appointments, Staff, Attendance, Bridal Bookings, Revenue, Reports routers.
"""
import hashlib
import hmac
import logging
import os
from datetime import date
from typing import List, Optional
from fastapi import APIRouter, Depends, File, Header, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse
import oracledb

from backend.core.config import settings
from backend.core.database import get_db
from backend.core.ist import today_ist, now_ist, fy_start_year, fy_bounds
from backend.core.payments import amount_sql, filter_sql, METHODS
from backend.core.security import get_current_user, require_admin
from backend.schemas.schemas import (
    AppointmentCreate, AppointmentOut,
    StaffCreate, StaffOut,
    AttendanceUpsert, AttendanceOut, DayOffToggle, DayOffOut, DevicePunch,
    BridalCreate, BridalOut,
    DashboardStats, RevenueStats, SalaryPaymentCreate,
)
from backend.services.pdf_service import generate_bridal_invoice, generate_sider_invoice
from backend.services.whatsapp_service import send_whatsapp_message, build_bridal_invoice_message, send_whatsapp_template
from backend.services import inquiry_meta as inq_meta
from backend.core.security import hash_password

logger = logging.getLogger(__name__)


def _bridal_pdf_token(booking_id: int) -> str:
    """Deterministic, unguessable token for sharing a booking's invoice PDF
    without requiring the recipient to log in — derived from SECRET_KEY so
    it can't be forged, and needs no DB storage since it's recomputed."""
    return hmac.new(
        settings.SECRET_KEY.encode(),
        f"bridal-pdf-{booking_id}".encode(),
        hashlib.sha256
    ).hexdigest()[:24]


# ── Salon attendance timing schedule ───────────────────────
# Morning Duty is a separate early session (2:30 AM-9:00 AM) from the main
# day shift — any punch landing in this window belongs to Morning Duty.
MORNING_DUTY_START_MIN = 2 * 60 + 30   # 02:30
MORNING_DUTY_END_MIN = 9 * 60          # 09:00


def _parse_hhmm(t):
    if not t:
        return None
    try:
        parts = str(t).split(':')
        return int(parts[0]) * 60 + int(parts[1])
    except Exception:
        return None


def _compute_day_timing(in_time, out_time):
    """Derives the salon's late-arrival / overtime schedule from a main
    day-shift's punch times (10:00 AM-7:45 PM nominal). Returns
    (late_deduction, overtime_addition, forced_status):
      - forced_status is None on a normal present day — the deduction and
        addition amounts (each 0 if not applicable) apply on top of full pay.
      - forced_status is 'half_day' or 'absent' when the punch times fall
        into those bands — the rupee amounts don't apply; the existing
        half-day/absent salary math takes over instead."""
    in_min = _parse_hhmm(in_time)
    out_min = _parse_hhmm(out_time)

    deduction = 0
    arrival_half = False
    if in_min is not None:
        if in_min <= 610:          # up to 10:10 AM — on time
            deduction = 0
        elif in_min <= 645:        # 10:10-10:45 AM
            deduction = 20
        elif in_min <= 750:        # 10:45 AM-12:30 PM
            deduction = 50
        else:                      # after 12:30 PM
            arrival_half = True

    addition = 0
    departure_status = None
    if out_min is not None:
        if out_min < 825:          # before 1:45 PM
            departure_status = 'absent'
        elif out_min < 1080:       # 1:45 PM-6:00 PM
            departure_status = 'half_day'
        elif out_min < 1185:       # 6:00 PM-7:45 PM — normal, no penalty
            departure_status = None
        elif out_min < 1220:       # 7:45-8:20 PM — grace, no addition
            addition = 0
        elif out_min < 1260:       # 8:20-9:00 PM
            addition = 20
        else:                      # after 9:00 PM
            addition = 40

    if arrival_half:
        # Credited as half day only if she stays to complete it (out >=
        # 7:45 PM, or hasn't left yet today); leaving earlier downgrades
        # the whole day to Absent.
        if out_min is not None and out_min < 1185:
            return 0, 0, 'absent'
        return 0, 0, 'half_day'
    if departure_status == 'absent':
        return 0, 0, 'absent'
    if departure_status == 'half_day':
        return 0, 0, 'half_day'
    return deduction, addition, None


# ════════════════════════════════
# APPOINTMENTS
# ════════════════════════════════
appt_router = APIRouter(prefix="/appointments", tags=["appointments"])


APPT_COLS = "id,client_name,phone,service,appt_date,appt_time,staff_id,staff_name,advance,status,notes,created_at"


@appt_router.get("", response_model=List[AppointmentOut])
async def list_appointments(
    appt_date: Optional[date] = Query(None),
    status: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    limit: Optional[int] = Query(None, ge=1, le=1000),
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """All appointments (newest date first), or one day's with appt_date.
    limit is honoured when given (the dashboard asks for today's only)."""
    cursor = db.cursor()
    sql = f"SELECT {APPT_COLS} FROM appointments WHERE 1=1"
    params = []
    if appt_date:
        params.append(str(appt_date)); sql += f" AND appt_date = TO_DATE(:{len(params)},'YYYY-MM-DD')"
    if status:
        params.append(status); sql += f" AND status = :{len(params)}"
    if search:
        params.append(f"%{search.upper()}%"); sql += f" AND UPPER(client_name) LIKE :{len(params)}"
    sql += " ORDER BY appt_date DESC, appt_time"
    if limit:
        params.append(limit); sql += f" FETCH FIRST :{len(params)} ROWS ONLY"
    await cursor.execute(sql, params)
    rows = await cursor.fetchall()
    cols = [d[0].lower() for d in cursor.description]
    return [dict(zip(cols, r)) for r in rows]


# ── Appointment advance (Part 3C, from now on only) ─────────────────────
# The advance is a Daily Entry bill AP-ADV-<appointment id>, dated the day it
# is taken (India date), so it counts in that day's revenue and in Cash/UPI/
# Card. A changed advance gets an adjustment bill AP-ADJ-<n> (minus when
# lowered). Like bridal bills they add to the client's total spent, are not a
# visit and earn no points. The final bill takes the unused advance off with
# a "Less: appointment advance (Appt: <id>)" line (entries.py). A cancelled
# appointment's advance stays in revenue and is not taken off.

@appt_router.get("/advance-available")
async def appt_advance_for_phone(
    phone: str = Query(...),
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """Unused appointment advances of this phone (last 10 digits), for the
    final bill to take off. Cancelled appointments and advances already on
    a bill are left out; old appointments with no AP-ADV bill too."""
    from backend.routers.entries import appt_advance_available
    cursor = db.cursor()
    await cursor.execute(
        """SELECT a.id, TO_CHAR(a.appt_date,'YYYY-MM-DD'), a.service, a.appt_time FROM appointments a
           WHERE a.status <> 'Cancelled' AND a.phone IS NOT NULL
             AND SUBSTR(REGEXP_REPLACE(a.phone,'[^0-9]',''),-10) = SUBSTR(REGEXP_REPLACE(:1,'[^0-9]',''),-10)
             AND EXISTS (SELECT 1 FROM daily_entries d WHERE d.inv_no = 'AP-ADV-' || a.id)
           ORDER BY a.appt_date, a.id""",
        [phone]
    )
    out = []
    for aid, ad, svc, at in await cursor.fetchall():
        amt = await appt_advance_available(cursor, aid)
        if amt > 0:
            out.append({"appt_id": aid, "appt_date": ad, "service": svc, "appt_time": at, "amount": amt})
    return out


async def _appt_bill(cursor, inv_no, appt_id, client_name, phone, amount, pay_method, user_id, adjustment=False):
    cl_id = await _bridal_client(cursor, client_name, phone, source='Appointment')
    await _bridal_bill(
        cursor, inv_no, cl_id, f"{client_name} (Appointment Advance)", phone,
        today_ist().strftime('%Y-%m-%d'), 'Appointment Advance',
        f"Appointment advance{' adjustment' if adjustment else ''} (Appt: {appt_id})",
        amount, pay_method or 'Cash', f"Advance for appointment #{appt_id}", user_id)


async def _appt_advance_used_on(cursor, appt_id):
    """inv_no of the final bill that took this appointment's advance off, else None."""
    from backend.routers.entries import APPT_ADV_LINE
    await cursor.execute(
        """SELECT d.inv_no FROM entry_items i JOIN daily_entries d ON d.id = i.entry_id
           WHERE i.service_name = :1 FETCH FIRST 1 ROW ONLY""",
        [f"{APPT_ADV_LINE}{appt_id})"]
    )
    row = await cursor.fetchone()
    return row[0] if row else None


@appt_router.post("", response_model=AppointmentOut, status_code=201)
async def create_appointment(
    data: AppointmentCreate,
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """The appointment and, if it has an advance, its AP-ADV bill: ONE
    transaction. Saves the staff link (staff_id) as well as the name."""
    cursor = db.cursor()
    ad = str(data.appt_date) if data.appt_date else None
    try:
        await cursor.execute(
            """INSERT /*+ DISABLE_PARALLEL_DML */ INTO appointments (client_name, phone, service, appt_date, appt_time,
               staff_id, staff_name, advance, status, notes, created_by)
               VALUES (:1,:2,:3,TO_DATE(:4,'YYYY-MM-DD'),:5,:6,:7,:8,:9,:10,:11)
               RETURNING id INTO :12""",
            [data.client_name, data.phone, data.service, ad, data.appt_time,
             data.staff_id, data.staff_name, data.advance, data.status, data.notes,
             int(current_user["id"]), cursor.var(oracledb.NUMBER)]
        )
        new_id = int(cursor.bindvars[-1].getvalue()[0])
        if float(data.advance or 0) > 0:
            await _appt_bill(cursor, f"AP-ADV-{new_id}", new_id, data.client_name, data.phone,
                             float(data.advance), data.advance_pay_method, int(current_user["id"]))
        await db.commit()
    except HTTPException:
        await db.rollback(); raise
    except Exception as e:
        await db.rollback()
        logger.error(f"Appointment save failed, nothing saved: {e}")
        raise HTTPException(status_code=500, detail="Could not save the appointment. Nothing was saved. Please try again.")
    # The appointment is saved: an open inquiry with this phone becomes Converted
    converted = await inq_meta.auto_convert(db, data.phone, "Appointment", f"#{new_id}", int(current_user["id"]))
    await cursor.execute(f"SELECT {APPT_COLS} FROM appointments WHERE id=:1", [new_id])
    row = await cursor.fetchone()
    cols = [d[0].lower() for d in cursor.description]
    out = dict(zip(cols, row))
    out["inquiry_converted"] = converted
    return out


@appt_router.get("/{appt_id}")
async def get_appt(
    appt_id: int,
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    cursor = db.cursor()
    await cursor.execute(
        "SELECT id,client_name,phone,service,appt_date,appt_time,staff_id,staff_name,advance,status,notes FROM appointments WHERE id=:1",
        [appt_id]
    )
    row = await cursor.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Appointment not found")
    cols = [d[0].lower() for d in cursor.description]
    return dict(zip(cols, row))

@appt_router.delete("/{appt_id}")
async def delete_appt(
    appt_id: int,
    current_user: dict = Depends(require_admin),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """Owner only. ONE transaction: the appointment and its unused advance
    bills (AP-ADV / AP-ADJ, with their total spent). Refused when the
    advance was already taken off a final bill."""
    cursor = db.cursor()
    try:
        await cursor.execute("SELECT id FROM appointments WHERE id=:1 FOR UPDATE", [appt_id])
        if not await cursor.fetchone():
            return {"deleted": appt_id}
        used_on = await _appt_advance_used_on(cursor, appt_id)
        if used_on:
            raise HTTPException(400, f"This appointment's advance is already taken off bill {used_on}. Remove it from that bill first.")
        await cursor.execute(
            """SELECT id, client_id, net_total FROM daily_entries
               WHERE (inv_no LIKE 'AP-ADV-%' OR inv_no LIKE 'AP-ADJ-%') AND services LIKE :1""",
            [f"%(Appt: {appt_id})%"]
        )
        for eid, cid, net in await cursor.fetchall():
            if cid and net:
                await cursor.execute(
                    """UPDATE /*+ DISABLE_PARALLEL_DML */ clients
                       SET total_spent = GREATEST(0, NVL(total_spent,0) - :1), updated_at = SYSTIMESTAMP WHERE id = :2""",
                    [float(net), cid])
            await cursor.execute("DELETE /*+ DISABLE_PARALLEL_DML */ FROM entry_items WHERE entry_id=:1", [eid])
            await cursor.execute("DELETE /*+ DISABLE_PARALLEL_DML */ FROM daily_entries WHERE id=:1", [eid])
        await cursor.execute("DELETE /*+ DISABLE_PARALLEL_DML */ FROM appointments WHERE id=:1", [appt_id])
        await db.commit()
        return {"deleted": appt_id}
    except HTTPException:
        await db.rollback(); raise
    except Exception as e:
        await db.rollback()
        logger.error(f"Appointment delete {appt_id} failed, nothing deleted: {e}")
        raise HTTPException(status_code=500, detail="Could not delete the appointment. Nothing was deleted. Please try again.")

@appt_router.patch("/{appt_id}")
async def update_appt(
    appt_id: int,
    data: dict,
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """Staff and owner can edit (owner decision). The date is sent to the
    database with an explicit YYYY-MM-DD format (it used to depend on the
    session's date format and fail). Saves staff_id as well as the name. A
    changed advance gets an AP-ADJ bill (minus when lowered), dated today, in
    the same transaction."""
    cursor = db.cursor()
    allowed = ['client_name','phone','service','appt_date','appt_time','staff_id','staff_name','advance','status','notes']
    if 'status' in data and data['status'] not in ("Confirmed", "Pending", "Completed", "Cancelled"):
        raise HTTPException(400, "Status must be Confirmed, Pending, Completed or Cancelled")
    fields, values = [], []
    for k, v2 in data.items():
        if k not in allowed:
            continue
        if v2 == "":
            v2 = None
        if k == 'appt_date':
            if v2:
                try:
                    v2 = date.fromisoformat(str(v2)[:10]).isoformat()
                except ValueError:
                    raise HTTPException(400, "Date must be YYYY-MM-DD")
            fields.append(f"appt_date=TO_DATE(:{len(values)+1},'YYYY-MM-DD')")
        elif k == 'staff_id':
            v2 = int(v2) if v2 not in (None, "") else None
            fields.append(f"staff_id=:{len(values)+1}")
        elif k == 'advance':
            v2 = float(v2 or 0)
            fields.append(f"advance=:{len(values)+1}")
        else:
            fields.append(f"{k}=:{len(values)+1}")
        values.append(v2)
    if not fields:
        return {"error": "No valid fields"}
    try:
        await cursor.execute(
            "SELECT client_name, phone, NVL(advance,0) FROM appointments WHERE id=:1 FOR UPDATE", [appt_id])
        prev = await cursor.fetchone()
        if not prev:
            raise HTTPException(404, "Appointment not found")
        prev_name, prev_phone, prev_adv = prev
        new_adv = float(data['advance'] or 0) if 'advance' in data else float(prev_adv or 0)
        delta = round(new_adv - float(prev_adv or 0), 2)
        if delta:
            used_on = await _appt_advance_used_on(cursor, appt_id)
            if used_on:
                raise HTTPException(400, f"This advance is already taken off bill {used_on}; it can't be changed.")
            pay_m = data.get('advance_pay_method') or 'Cash'
            if delta < 0 and str(pay_m).startswith('Split'):
                raise HTTPException(400, "Choose one payment method for an advance that is lowered.")
        values.append(appt_id)
        await cursor.execute(
            f"UPDATE /*+ DISABLE_PARALLEL_DML */ appointments SET {','.join(fields)},updated_at=SYSTIMESTAMP WHERE id=:{len(values)}",
            values)
        if delta:
            name = data.get('client_name') or prev_name
            phone = data.get('phone', prev_phone)
            # First advance on an appointment saved without one -> its AP-ADV
            # bill; otherwise an adjustment for the difference.
            await cursor.execute("SELECT COUNT(*) FROM daily_entries WHERE inv_no=:1", [f"AP-ADV-{appt_id}"])
            has_adv_bill = (await cursor.fetchone())[0] > 0
            if not has_adv_bill and float(prev_adv or 0) == 0:
                inv = f"AP-ADV-{appt_id}"; adj = False
            else:
                await cursor.execute("SELECT seq_inv.NEXTVAL FROM DUAL")
                inv = f"AP-ADJ-{(await cursor.fetchone())[0]}"; adj = True
            await _appt_bill(cursor, inv, appt_id, name, phone, delta, pay_m, int(current_user["id"]), adjustment=adj)
        await db.commit()
    except HTTPException:
        await db.rollback(); raise
    except Exception as e:
        await db.rollback()
        logger.error(f"Appointment edit {appt_id} failed, nothing changed: {e}")
        raise HTTPException(status_code=500, detail="Could not save the changes. Nothing was changed. Please try again.")
    return {"updated": appt_id}

@appt_router.patch("/{appt_id}/status")
async def update_status(
    appt_id: int,
    status: str,
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    allowed = {"Confirmed", "Pending", "Completed", "Cancelled"}
    if status not in allowed:
        raise HTTPException(400, f"Status must be one of {allowed}")
    cursor = db.cursor()
    await cursor.execute(
        "UPDATE /*+ DISABLE_PARALLEL_DML */ appointments SET status=:1, updated_at=SYSTIMESTAMP WHERE id=:2",
        [status, appt_id]
    )
    if cursor.rowcount == 0:
        raise HTTPException(404, "Appointment not found")
    await db.commit()
    return {"id": appt_id, "status": status}



# ════════════════════════════════
# STAFF
# ════════════════════════════════
staff_router = APIRouter(prefix="/staff", tags=["staff"])


@staff_router.get("", response_model=List[StaffOut])
async def list_staff(
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    cursor = db.cursor()
    from datetime import date
    today = today_ist()
    month_start = today.strftime('%Y-%m-01')
    month_end = today.strftime('%Y-%m-') + str(today.day).zfill(2)

    await cursor.execute(
        """SELECT s.id, s.name, s.role, s.phone, s.join_date, s.base_salary, s.commission_pct,
                  NVL(s.salary_type,'commission') AS salary_type,
                  s.days_present, s.total_services, s.comm_earned, s.paid_salary, s.av_class, s.is_active,
                  s.device_user_id,
                  NVL(SUM(CASE WHEN a.half_day=1 THEN 1 ELSE 0 END), 0) AS half_day_count,
                  NVL(SUM(CASE WHEN a.morning_duty=1 THEN 1 ELSE 0 END), 0) AS morning_duty_count,
                  NVL(SUM(CASE WHEN a.is_present=1 THEN 1 ELSE 0 END), 0) AS monthly_days_present,
                  NVL((SELECT SUM(ei.line_total)
                       FROM entry_items ei
                       JOIN daily_entries de ON de.id=ei.entry_id
                       WHERE ei.staff_id=s.id
                         AND de.entry_date >= TO_DATE(:1,'YYYY-MM-DD')
                         AND de.entry_date <= TO_DATE(:2,'YYYY-MM-DD')
                  ), 0) AS monthly_revenue,
                  NVL((SELECT COUNT(*)
                       FROM entry_items ei
                       JOIN daily_entries de ON de.id=ei.entry_id
                       WHERE ei.staff_id=s.id
                         AND de.entry_date >= TO_DATE(:3,'YYYY-MM-DD')
                         AND de.entry_date <= TO_DATE(:4,'YYYY-MM-DD')
                  ), 0) AS monthly_services
           FROM staff s
           LEFT JOIN attendance a ON a.staff_id=s.id
             AND a.att_date >= TO_DATE(:5,'YYYY-MM-DD')
             AND a.att_date <= TO_DATE(:6,'YYYY-MM-DD')
           WHERE s.is_active=1
           GROUP BY s.id, s.name, s.role, s.phone, s.join_date, s.base_salary, s.commission_pct,
                    s.salary_type, s.days_present, s.total_services, s.comm_earned, s.paid_salary,
                    s.av_class, s.is_active, s.device_user_id
           ORDER BY s.name""",
        [month_start, month_end, month_start, month_end, month_start, month_end]
    )
    rows = await cursor.fetchall()
    cols = [d[0].lower() for d in cursor.description]
    return [dict(zip(cols, r)) for r in rows]


@staff_router.post("", response_model=StaffOut, status_code=201)
async def create_staff(
    data: StaffCreate,
    current_user: dict = Depends(require_admin),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    cursor =  db.cursor()
    user_id = None

    # Create user account for staff login if username+password provided
    if data.username and data.password:
        await cursor.execute("SELECT COUNT(*) FROM users WHERE username=:1", [data.username])
        if (await cursor.fetchone())[0]:
            raise HTTPException(status_code=400, detail="This username is already taken")
        try:
            await cursor.execute(
                """INSERT INTO users (username, full_name, hashed_pw, role)
                   VALUES (:1,:2,:3,'staff') RETURNING id INTO :4""",
                [data.username, data.name, hash_password(data.password), cursor.var(oracledb.NUMBER)]
            )
        except oracledb.IntegrityError:
            # same username saved at the same moment by someone else
            await db.rollback()
            raise HTTPException(status_code=400, detail="This username is already taken")
        uid_val = cursor.bindvars[-1].getvalue()
        user_id = int(uid_val[0] if isinstance(uid_val, list) else uid_val)

    jd = str(data.join_date) if data.join_date else None
    await cursor.execute(
        """INSERT INTO staff (user_id, name, role, phone, join_date, base_salary,
           commission_pct, salary_type, av_class, device_user_id)
           VALUES (:1,:2,:3,:4,TO_DATE(:5,'YYYY-MM-DD'),:6,:7,:8,:9,:10)
           RETURNING id INTO :11""",
        [user_id, data.name, data.role, data.phone, jd,
         data.base_salary, data.commission_pct, data.salary_type, data.av_class, data.device_user_id,
         cursor.var(oracledb.NUMBER)]
    )
    new_id = int(cursor.bindvars[-1].getvalue()[0])
    await db.commit()
    await cursor.execute(
        """SELECT id,name,role,phone,join_date,base_salary,commission_pct,
           NVL(salary_type,'commission') AS salary_type,
           days_present,total_services,comm_earned,paid_salary,av_class,is_active,device_user_id
           FROM staff WHERE id=:1""",
        [new_id]
    )
    row = await cursor.fetchone()
    cols = [d[0].lower() for d in cursor.description]
    return dict(zip(cols, row))


@staff_router.get("/check-duplicate")
async def check_duplicate_staff(
    name: str = Query(...),
    exclude_id: Optional[int] = Query(None),
    current_user: dict = Depends(require_admin),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """Used by the Add/Edit Staff form before saving, to catch accidentally
    creating a second record for someone already in the system, or editing
    the wrong person's card into someone else's identity — the exact two
    mistakes that happened with Dhruv/Trushna and Dipti/Sabina."""
    cursor = db.cursor()
    sql = "SELECT id, name, phone FROM staff WHERE is_active=1 AND UPPER(TRIM(name))=UPPER(:1)"
    params = [name.strip()]
    if exclude_id:
        sql += " AND id!=:2"
        params.append(exclude_id)
    await cursor.execute(sql, params)
    row = await cursor.fetchone()
    if row:
        return {"duplicate": True, "existing_id": row[0], "existing_name": row[1], "existing_phone": row[2]}
    return {"duplicate": False}


# ── Monthly salary: ONE formula ─────────────────────────────────────────
# The staff card (month detail), the Salary table and Reports' Staff
# Performance all use _month_salary(), so they always show the same numbers.
# The rules are the ones the owner confirmed in the month detail: arrival /
# departure times, Rs.20/50 late fines, half day, Rs.20/40 overtime, the first
# 2 absent-day-equivalents free, 2 half days = 1 absent day, closed days cost
# nothing, morning duty Rs.150, commission 2% / 3% from Rs.1,00,000 business,
# none for fixed-salary staff.
FREE_HOLIDAYS_PER_MONTH = 2


# K2 (owner rule): a change of base salary or salary type applies from the
# current month on; earlier months keep the values they had. The old values
# are kept as rows in the existing system_config table (no new table or
# column): key 'staff_pay_history:<staff id>', value a JSON list of
# {"until": "YYYY-MM", "base_salary": n, "salary_type": "..."} - the values
# that were in effect up to and including that month.
PAY_HISTORY_KEY = "staff_pay_history:"


async def _pay_histories(cursor, staff_id=None):
    """{staff_id: [entries sorted by 'until']} from system_config."""
    import json
    if staff_id is None:
        await cursor.execute(
            "SELECT config_key, config_value FROM system_config WHERE config_key LIKE :1",
            [PAY_HISTORY_KEY + "%"])
    else:
        await cursor.execute(
            "SELECT config_key, config_value FROM system_config WHERE config_key = :1",
            [f"{PAY_HISTORY_KEY}{staff_id}"])
    out = {}
    for key, val in await cursor.fetchall():
        try:
            sid = int(key[len(PAY_HISTORY_KEY):])
            out[sid] = sorted(json.loads(val or "[]"), key=lambda e: e["until"])
        except (ValueError, KeyError, TypeError):
            logger.warning(f"Ignoring unreadable {key} in system_config")
    return out


def _pay_values_for_month(staff_info, history, month):
    """staff_info with the base salary / type that applied in `month`."""
    for e in history or []:
        if month <= e["until"]:
            return {**staff_info, "base_salary": e.get("base_salary") or 0,
                    "salary_type": e.get("salary_type") or "commission"}
    return staff_info


def _month_bounds(month: Optional[str]):
    import calendar
    if not month:
        month = today_ist().strftime('%Y-%m')
    try:
        yr, mo = int(month[:4]), int(month[5:7])
        if month[4] != '-' or not 1 <= mo <= 12:
            raise ValueError
    except (ValueError, IndexError):
        raise HTTPException(status_code=400, detail="Month must be YYYY-MM")
    dim = calendar.monthrange(yr, mo)[1]
    return f"{yr}-{mo:02d}", yr, mo, dim, f"{yr}-{mo:02d}-01", f"{yr}-{mo:02d}-{dim:02d}"


async def _load_month_data(cursor, month_start, month_end, staff_id=None):
    """Attendance, services and closed days of a month, for one staff member
    (staff_id) or everyone, in 3 queries. Returns
    (attendance {staff_id: {date: row}}, services {staff_id: [rows]}, closed days)."""
    where_staff = " AND staff_id=:3" if staff_id is not None else ""
    params = [month_start, month_end] + ([staff_id] if staff_id is not None else [])
    try:
        await cursor.execute(
            f"""SELECT staff_id, TO_CHAR(att_date,'YYYY-MM-DD') as d, is_present, in_time, out_time,
                      hours_worked, NVL(half_day,0) as half_day, NVL(morning_duty,0) as morning_duty,
                      morning_in_time, morning_out_time, id
               FROM attendance
               WHERE att_date>=TO_DATE(:1,'YYYY-MM-DD') AND att_date<=TO_DATE(:2,'YYYY-MM-DD'){where_staff}
               ORDER BY att_date""", params)
    except Exception:
        # Fallback if morning_in_time/morning_out_time columns don't exist yet
        await cursor.execute(
            f"""SELECT staff_id, TO_CHAR(att_date,'YYYY-MM-DD') as d, is_present, in_time, out_time,
                      hours_worked, NVL(half_day,0) as half_day, NVL(morning_duty,0) as morning_duty,
                      id
               FROM attendance
               WHERE att_date>=TO_DATE(:1,'YYYY-MM-DD') AND att_date<=TO_DATE(:2,'YYYY-MM-DD'){where_staff}
               ORDER BY att_date""", params)
    cols = [d[0].lower() for d in cursor.description]
    att = {}
    for r in await cursor.fetchall():
        rec = dict(zip(cols, r))
        sid = rec.pop('staff_id')
        att.setdefault(sid, {})[rec['d']] = rec

    # Global business-closure days (e.g. Diwali shutdown): no deduction for anyone.
    await cursor.execute(
        """SELECT TO_CHAR(off_date,'YYYY-MM-DD') as d FROM day_off_dates
           WHERE off_date>=TO_DATE(:1,'YYYY-MM-DD') AND off_date<=TO_DATE(:2,'YYYY-MM-DD')""",
        [month_start, month_end])
    day_off_set = {r[0] for r in await cursor.fetchall()}

    where_staff = " AND ei.staff_id=:3" if staff_id is not None else " AND ei.staff_id IS NOT NULL"
    await cursor.execute(
        f"""SELECT ei.staff_id, TO_CHAR(de.entry_date,'YYYY-MM-DD') as d, de.client_name, ei.service_name,
                  ei.price, ei.qty, ei.line_total, de.inv_no, de.id as entry_id
           FROM entry_items ei
           JOIN daily_entries de ON de.id=ei.entry_id
           WHERE de.entry_date>=TO_DATE(:1,'YYYY-MM-DD') AND de.entry_date<=TO_DATE(:2,'YYYY-MM-DD'){where_staff}
           ORDER BY de.entry_date, de.id""", params)
    cols = [d[0].lower() for d in cursor.description]
    svcs = {}
    for r in await cursor.fetchall():
        rec = dict(zip(cols, r))
        svcs.setdefault(rec.pop('staff_id'), []).append(rec)
    return att, svcs, day_off_set


def _month_salary(staff_info, yr, mo, days_in_month, attendance_by_day, svc_rows, day_off_set):
    """The month detail's day list and salary summary (pure calculation).
    Days not reached yet in the current month (India date) are not counted
    as absent; past months are counted in full, as before."""
    services_by_day = {}
    monthly_revenue = 0.0
    for rec in svc_rows:
        services_by_day.setdefault(rec['d'], []).append(rec)
        monthly_revenue += float(rec['line_total'] or 0)

    today = today_ist()
    if (yr, mo) < (today.year, today.month):
        counted_days = days_in_month
    elif (yr, mo) == (today.year, today.month):
        counted_days = today.day
    else:
        counted_days = 0

    days = []
    present_count = half_day_count = morning_duty_count = 0
    total_late_deduction = total_overtime_addition = 0
    late_days_count = overtime_days_count = 0
    full_absent_days = 0
    for day in range(1, days_in_month + 1):
        d_str = f"{yr}-{mo:02d}-{day:02d}"
        att = attendance_by_day.get(d_str)
        svcs = services_by_day.get(d_str, [])
        is_present = bool(att and att.get('is_present'))
        is_half = bool(att and att.get('half_day'))
        is_morning = bool(att and att.get('morning_duty'))
        if is_present:
            present_count += 1
        if is_half:
            half_day_count += 1
        if is_morning:
            morning_duty_count += 1
        # Absent = a counted day she wasn't present that isn't a closed day.
        if day <= counted_days and not is_present and d_str not in day_off_set:
            full_absent_days += 1
        day_revenue = sum(float(x['line_total'] or 0) for x in svcs)

        day_ded, day_add, day_forced = _compute_day_timing(
            att.get('in_time') if att else None, att.get('out_time') if att else None
        )
        if day_ded:
            total_late_deduction += day_ded
            late_days_count += 1
        if day_add:
            total_overtime_addition += day_add
            overtime_days_count += 1

        days.append({
            "date": d_str,
            "is_present": is_present,
            "half_day": is_half,
            "morning_duty": is_morning,
            "day_off": d_str in day_off_set,
            "in_time": att.get('in_time') if att else None,
            "out_time": att.get('out_time') if att else None,
            "morning_in_time": att.get('morning_in_time') if att else None,
            "morning_out_time": att.get('morning_out_time') if att else None,
            "hours_worked": float(att['hours_worked']) if att and att.get('hours_worked') else None,
            "attendance_id": att.get('id') if att else None,
            "late_deduction": day_ded,
            "overtime_addition": day_add,
            "timing_status": day_forced,  # None / 'half_day' / 'absent'
            # S12: punched in but no out time (warning only, pay unchanged)
            "out_missing": bool(att and att.get('in_time') and not att.get('out_time')),
            "services": svcs,
            "day_revenue": day_revenue,
        })

    per_day = (staff_info['base_salary'] or 0) / days_in_month if days_in_month else 0
    dp = present_count
    if dp >= half_day_count:
        effective_days = dp - (half_day_count * 0.5)
    else:
        effective_days = dp + (half_day_count * 0.5)
    day_off_count = sum(
        1 for d in day_off_set
        if not (attendance_by_day.get(d) or {}).get('is_present')
    )
    absent_equivalent_days = full_absent_days + (half_day_count * 0.5)
    chargeable_absent_days = max(0, absent_equivalent_days - FREE_HOLIDAYS_PER_MONTH)
    absence_deduction = chargeable_absent_days * per_day
    base_earned = round((staff_info['base_salary'] or 0) - absence_deduction)
    morning_pay = morning_duty_count * 150
    if staff_info['salary_type'] == 'fixed':
        comm_pct = 0.0
    else:
        comm_pct = 0.03 if monthly_revenue >= 100000 else 0.02
    commission = round(monthly_revenue * comm_pct)
    timing_net = total_overtime_addition - total_late_deduction
    total_salary = base_earned + commission + morning_pay + timing_net

    timing_parts = []
    if late_days_count:
        timing_parts.append(f"{late_days_count} late arrival{'s' if late_days_count > 1 else ''} (−₹{total_late_deduction})")
    if overtime_days_count:
        timing_parts.append(f"{overtime_days_count} overtime (+₹{total_overtime_addition})")
    timing_breakdown = " · ".join(timing_parts) if timing_parts else "No late arrivals or overtime this month"

    summary = {
        "present_days": present_count,
        "half_day_count": half_day_count,
        "morning_duty_count": morning_duty_count,
        "effective_days": effective_days,
        "per_day_salary": round(per_day),
        "counted_days": counted_days,
        "full_absent_days": full_absent_days,
        "day_off_count": day_off_count,
        "absent_equivalent_days": absent_equivalent_days,
        "free_holidays": FREE_HOLIDAYS_PER_MONTH,
        "chargeable_absent_days": chargeable_absent_days,
        "absence_deduction": round(absence_deduction),
        "base_earned": base_earned,
        "services_count": len(svc_rows),
        "monthly_revenue": monthly_revenue,
        "commission_pct": comm_pct,
        "commission_amt": commission,
        "morning_duty_pay": morning_pay,
        "late_deduction_total": total_late_deduction,
        "overtime_addition_total": total_overtime_addition,
        "timing_net": timing_net,
        "timing_breakdown": timing_breakdown,
        "total_salary": total_salary,
    }
    return days, summary


@staff_router.get("/salary-month")
async def staff_salary_month(
    month: Optional[str] = Query(None, description="YYYY-MM, defaults to current month"),
    current_user: dict = Depends(require_admin),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """The Salary table in ONE request: every active staff member's month
    summary (same numbers as her staff card) plus what was paid for that
    month only."""
    cursor = db.cursor()
    month, yr, mo, dim, m_start, m_end = _month_bounds(month)
    await cursor.execute(
        """SELECT id, name, role, base_salary, device_user_id, NVL(salary_type,'commission')
           FROM staff WHERE is_active=1 ORDER BY name""")
    staff_rows = await cursor.fetchall()
    att, svcs, day_off_set = await _load_month_data(cursor, m_start, m_end)
    await cursor.execute(
        """SELECT staff_id, NVL(SUM(total_paid),0), COUNT(*) FROM salary_payments
           WHERE pay_month=:1 GROUP BY staff_id""", [month])
    paid = {r[0]: (float(r[1] or 0), int(r[2])) for r in await cursor.fetchall()}
    hist = await _pay_histories(cursor)
    out = []
    for sid, name, role, base, dev, stype in staff_rows:
        info = _pay_values_for_month({"id": sid, "name": name, "role": role, "base_salary": base or 0,
                                      "device_user_id": dev, "salary_type": stype}, hist.get(sid), month)
        _days, summary = _month_salary(info, yr, mo, dim, att.get(sid, {}), svcs.get(sid, []), day_off_set)
        p_amt, p_n = paid.get(sid, (0.0, 0))
        out.append({"staff": info, "month": month, "days_in_month": dim, "summary": summary,
                    "paid_this_month": p_amt, "payments_this_month": p_n,
                    "balance": max(0, summary["total_salary"] - p_amt)})
    return out


@staff_router.get("/{staff_id}/month-detail")
async def staff_month_detail(
    staff_id: int,
    month: Optional[str] = Query(None, description="YYYY-MM, defaults to current month"),
    current_user: dict = Depends(require_admin),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    cursor = db.cursor()
    month, yr, mo, days_in_month, month_start, month_end = _month_bounds(month)
    await cursor.execute(
        "SELECT id, name, role, base_salary, device_user_id, NVL(salary_type,'commission') FROM staff WHERE id=:1",
        [staff_id]
    )
    srow = await cursor.fetchone()
    if not srow:
        raise HTTPException(status_code=404, detail="Staff not found")
    staff_info = {"id": srow[0], "name": srow[1], "role": srow[2], "base_salary": srow[3] or 0,
                  "device_user_id": srow[4], "salary_type": srow[5]}
    staff_info = _pay_values_for_month(staff_info, (await _pay_histories(cursor, staff_id)).get(staff_id), month)
    att, svcs, day_off_set = await _load_month_data(cursor, month_start, month_end, staff_id)
    days, summary = _month_salary(staff_info, yr, mo, days_in_month,
                                  att.get(staff_id, {}), svcs.get(staff_id, []), day_off_set)
    return {
        "staff": staff_info,
        "month": month,
        "days_in_month": days_in_month,
        "days": days,
        "summary": summary,
    }


@staff_router.get("/{staff_id}")
async def get_staff_by_id(
    staff_id: int,
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    cursor = db.cursor()
    await cursor.execute(
        """SELECT id, name, role, phone, join_date, base_salary, commission_pct,
                  NVL(salary_type,'commission') AS salary_type,
                  days_present, total_services, comm_earned, paid_salary, av_class, is_active,
                  device_user_id
           FROM staff WHERE id=:1""",
        [staff_id]
    )
    row = await cursor.fetchone()
    if not row:
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="Staff not found")
    cols = [d[0].lower() for d in cursor.description]
    return dict(zip(cols, row))

@staff_router.put("/{staff_id}")
async def update_staff_by_id(
    staff_id: int,
    data: dict,
    current_user: dict = Depends(require_admin),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    cursor = db.cursor()
    fields = []
    values = []
    allowed = ['name','role','phone','join_date','base_salary','commission_pct','salary_type','device_user_id']
    for k,v2 in data.items():
        if k in allowed:
            if k == 'join_date' and v2:
                fields.append(f"join_date=TO_DATE(:{len(values)+1},'YYYY-MM-DD')")
                values.append(str(v2))
            else:
                fields.append(f"{k}=:{len(values)+1}")
                values.append(v2)
    if not fields:
        return {"error": "No valid fields"}
    values.append(staff_id)
    import json
    try:
        await cursor.execute(
            "SELECT NVL(base_salary,0), NVL(salary_type,'commission') FROM staff WHERE id=:1 FOR UPDATE", [staff_id])
        prev = await cursor.fetchone()
        if not prev:
            raise HTTPException(status_code=404, detail="Staff not found")
        new_base = float(data['base_salary'] or 0) if 'base_salary' in data else float(prev[0])
        new_type = (data.get('salary_type') or 'commission') if 'salary_type' in data else prev[1]
        if prev and (new_base != float(prev[0]) or new_type != prev[1]):
            # K2: months before this one keep the old values.
            t = today_ist()
            until = f"{t.year - 1}-12" if t.month == 1 else f"{t.year}-{t.month - 1:02d}"
            hist = (await _pay_histories(cursor, staff_id)).get(staff_id, [])
            # A 2nd change in the same month doesn't touch earlier months.
            if not any(e["until"] >= until for e in hist):
                hist.append({"until": until, "base_salary": float(prev[0]), "salary_type": prev[1]})
                while len(json.dumps(hist)) > 1900:   # config_value is 2000 characters
                    hist.pop(0)
                await cursor.execute(
                    """MERGE /*+ DISABLE_PARALLEL_DML */ INTO system_config t
                       USING (SELECT :k AS config_key FROM dual) s
                       ON (t.config_key = s.config_key)
                       WHEN MATCHED THEN UPDATE SET config_value = :v, updated_by = :u, updated_at = SYSTIMESTAMP
                       WHEN NOT MATCHED THEN INSERT (config_key, config_value, updated_by, updated_at)
                                             VALUES (:k, :v, :u, SYSTIMESTAMP)""",
                    {"k": f"{PAY_HISTORY_KEY}{staff_id}", "v": json.dumps(hist), "u": int(current_user["id"])})
        await cursor.execute(
            f"UPDATE /*+ DISABLE_PARALLEL_DML */ staff SET {','.join(fields)},updated_at=SYSTIMESTAMP WHERE id=:{len(values)}",
            values
        )
        await db.commit()
    except HTTPException:
        await db.rollback(); raise
    except Exception as e:
        await db.rollback()
        logger.error(f"Staff {staff_id} update failed, nothing changed: {e}")
        raise HTTPException(status_code=500, detail="Could not save the staff details. Nothing was changed. Please try again.")
    return {"updated": staff_id}

@staff_router.delete("/{staff_id}")
async def delete_staff_by_id(
    staff_id: int,
    current_user: dict = Depends(require_admin),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """Owner rule: deleting a staff member only hides her (is_active=0) and
    stops her login. Her attendance, salary payments, past bills and
    appointments stay exactly as they are."""
    cursor = db.cursor()
    await cursor.execute("SELECT user_id FROM staff WHERE id=:1", [staff_id])
    row = await cursor.fetchone()
    await cursor.execute("UPDATE /*+ DISABLE_PARALLEL_DML */ staff SET is_active=0, updated_at=SYSTIMESTAMP WHERE id=:1", [staff_id])
    if row and row[0]:
        await cursor.execute("UPDATE /*+ DISABLE_PARALLEL_DML */ users SET is_active=0 WHERE id=:1", [row[0]])
    await db.commit()
    return {"deleted": staff_id}


# ════════════════════════════════
# ATTENDANCE
# ════════════════════════════════
att_router = APIRouter(prefix="/attendance", tags=["attendance"])


@att_router.get("", response_model=List[AttendanceOut])
async def get_attendance(
    att_date: date = Query(...),
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    cursor = db.cursor()
    await cursor.execute(
        """SELECT id, staff_id, att_date, is_present, in_time, out_time, hours_worked,
                  NVL(half_day,0) AS half_day, NVL(morning_duty,0) AS morning_duty
           FROM attendance WHERE att_date = TO_DATE(:1,'YYYY-MM-DD')""",
        [str(att_date)]
    )
    rows = await cursor.fetchall()
    cols = [d[0].lower() for d in cursor.description]
    return [dict(zip(cols, r)) for r in rows]


@att_router.post("/upsert", response_model=AttendanceOut)
async def upsert_attendance(
    data: AttendanceUpsert,
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    cursor = db.cursor()
    ad = str(data.att_date)

    # Calculate hours
    hours = None
    if data.in_time and data.out_time:
        try:
            ih, im = map(int, data.in_time.split(":"))
            oh, om = map(int, data.out_time.split(":"))
            mins = (oh * 60 + om) - (ih * 60 + im)
            if mins > 0:
                hours = round(mins / 60, 2)
        except Exception:
            pass

    # Check existing
    await cursor.execute(
        """SELECT id, is_present, NVL(half_day,0), NVL(morning_duty,0) FROM attendance
           WHERE staff_id=:1 AND att_date=TO_DATE(:2,'YYYY-MM-DD')""",
        [data.staff_id, ad]
    )
    existing = await cursor.fetchone()
    is_present = 1 if data.is_present else 0
    # Not sent (a time-only save) = keep what the day already has, so a time
    # correction no longer drops the morning-duty mark (Rs.150) or Half Day.
    if data.morning_duty is None:
        morning = 1 if (existing and existing[3]) else 0
    else:
        morning = 1 if data.morning_duty else 0
    if data.half_day is None:
        half = 1 if (existing and existing[2]) else 0
    else:
        half = 1 if data.half_day else 0

    # Auto late-arrival/overtime schedule — whenever punch times are present,
    # they decide Half Day / Absent for the day (overriding whatever was
    # submitted); admin can still override by adjusting the times themselves
    # or explicitly marking Absent (no times at all, handled above).
    _, _, forced_status = _compute_day_timing(data.in_time, data.out_time)
    if data.in_time:
        is_present = 1  # a recorded punch always means she showed up
    if forced_status == 'half_day':
        is_present, half = 1, 1
    elif forced_status == 'absent':
        is_present, half = 0, 0

    if existing:
        old_present = existing[1]
        try:
            await cursor.execute(
                """UPDATE attendance SET is_present=:1, in_time=:2, out_time=:3,
                   hours_worked=:4, half_day=:5, morning_duty=:6, updated_at=SYSTIMESTAMP
                   WHERE staff_id=:7 AND att_date=TO_DATE(:8,'YYYY-MM-DD')""",
                [is_present, data.in_time, data.out_time, hours, half, morning, data.staff_id, ad]
            )
        except Exception:
            # Fallback if morning_duty column doesn't exist yet
            await cursor.execute(
                """UPDATE attendance SET is_present=:1, in_time=:2, out_time=:3,
                   hours_worked=:4, half_day=:5, updated_at=SYSTIMESTAMP
                   WHERE staff_id=:6 AND att_date=TO_DATE(:7,'YYYY-MM-DD')""",
                [is_present, data.in_time, data.out_time, hours, half, data.staff_id, ad]
            )
        # Update days_present count
        if old_present != is_present:
            delta = 1 if is_present else -1
            await cursor.execute(
                "UPDATE staff SET days_present=GREATEST(0, days_present+:1) WHERE id=:2",
                [delta, data.staff_id]
            )
    else:
        try:
            await cursor.execute(
                """INSERT INTO attendance (staff_id, att_date, is_present, in_time, out_time, hours_worked, half_day, morning_duty)
                   VALUES (:1,TO_DATE(:2,'YYYY-MM-DD'),:3,:4,:5,:6,:7,:8)""",
                [data.staff_id, ad, is_present, data.in_time, data.out_time, hours, half, morning]
            )
        except Exception:
            # Fallback if morning_duty column doesn't exist yet
            await cursor.execute(
                """INSERT INTO attendance (staff_id, att_date, is_present, in_time, out_time, hours_worked, half_day)
                   VALUES (:1,TO_DATE(:2,'YYYY-MM-DD'),:3,:4,:5,:6,:7)""",
                [data.staff_id, ad, is_present, data.in_time, data.out_time, hours, half]
            )
        if is_present:
            await cursor.execute(
                "UPDATE staff SET days_present=days_present+1 WHERE id=:1", [data.staff_id]
            )

    await db.commit()
    await cursor.execute(
        "SELECT id,staff_id,att_date,is_present,in_time,out_time,hours_worked,NVL(half_day,0) AS half_day,NVL(morning_duty,0) AS morning_duty FROM attendance WHERE staff_id=:1 AND att_date=TO_DATE(:2,'YYYY-MM-DD')",
        [data.staff_id, ad]
    )
    row = await cursor.fetchone()
    cols = [d[0].lower() for d in cursor.description]
    return dict(zip(cols, row))


async def _ingest_punch(db: oracledb.AsyncConnection, device_user_id: int, punch_dt) -> Optional[dict]:
    """Shared by both punch sources — the local bridge's /attendance/punch
    and the device's own direct ADMS push — so a punch is handled exactly
    the same way regardless of which path it arrived through. Routes the
    punch into either the Morning Duty session (2:30-9:00 AM) or the main
    day-shift session based on its time, then runs the same late-arrival/
    overtime schedule as a manual edit would. Returns None if the device
    user_id isn't linked to any staff member."""
    cursor = db.cursor()
    await cursor.execute("SELECT id FROM staff WHERE device_user_id=:1", [device_user_id])
    srow = await cursor.fetchone()
    if not srow:
        return None
    staff_id = srow[0]

    ad = str(punch_dt.date())
    hhmm = punch_dt.strftime('%H:%M')
    minute_of_day = punch_dt.hour * 60 + punch_dt.minute

    await cursor.execute(
        """SELECT id, is_present, in_time, out_time, half_day, morning_duty,
                  morning_in_time, morning_out_time
           FROM attendance WHERE staff_id=:1 AND att_date=TO_DATE(:2,'YYYY-MM-DD')""",
        [staff_id, ad]
    )
    row = await cursor.fetchone()
    cols = [d[0].lower() for d in cursor.description] if row else []
    cur = dict(zip(cols, row)) if row else {}

    in_time = cur.get('in_time')
    out_time = cur.get('out_time')
    morning_in = cur.get('morning_in_time')
    morning_out = cur.get('morning_out_time')
    morning_duty = bool(cur.get('morning_duty'))

    if MORNING_DUTY_START_MIN <= minute_of_day < MORNING_DUTY_END_MIN:
        if not morning_in:
            morning_in = hhmm
        else:
            morning_out = hhmm  # 2nd+ punch in the window is always the latest "out"
        morning_duty = True
    else:
        if not in_time:
            in_time = hhmm
        else:
            out_time = hhmm  # 2nd+ punch is always the latest "out"

    hours = None
    im, om = _parse_hhmm(in_time), _parse_hhmm(out_time)
    if im is not None and om is not None and om > im:
        hours = round((om - im) / 60, 2)

    _, _, forced_status = _compute_day_timing(in_time, out_time)
    is_present = 1  # any punch at all means she showed up today
    half = 1 if forced_status == 'half_day' else 0
    if forced_status == 'absent':
        is_present, half = 0, 0

    if row:
        old_present = cur.get('is_present')
        try:
            await cursor.execute(
                """UPDATE attendance SET is_present=:1, in_time=:2, out_time=:3, hours_worked=:4,
                   half_day=:5, morning_duty=:6, morning_in_time=:7, morning_out_time=:8,
                   updated_at=SYSTIMESTAMP
                   WHERE staff_id=:9 AND att_date=TO_DATE(:10,'YYYY-MM-DD')""",
                [is_present, in_time, out_time, hours, half, 1 if morning_duty else 0,
                 morning_in, morning_out, staff_id, ad]
            )
        except Exception:
            # Fallback if morning_in_time/morning_out_time columns don't exist yet
            await cursor.execute(
                """UPDATE attendance SET is_present=:1, in_time=:2, out_time=:3, hours_worked=:4,
                   half_day=:5, morning_duty=:6, updated_at=SYSTIMESTAMP
                   WHERE staff_id=:7 AND att_date=TO_DATE(:8,'YYYY-MM-DD')""",
                [is_present, in_time, out_time, hours, half, 1 if morning_duty else 0, staff_id, ad]
            )
        if old_present != is_present:
            delta = 1 if is_present else -1
            await cursor.execute(
                "UPDATE staff SET days_present=GREATEST(0, days_present+:1) WHERE id=:2",
                [delta, staff_id]
            )
    else:
        try:
            await cursor.execute(
                """INSERT INTO attendance (staff_id, att_date, is_present, in_time, out_time,
                   hours_worked, half_day, morning_duty, morning_in_time, morning_out_time)
                   VALUES (:1,TO_DATE(:2,'YYYY-MM-DD'),:3,:4,:5,:6,:7,:8,:9,:10)""",
                [staff_id, ad, is_present, in_time, out_time, hours, half,
                 1 if morning_duty else 0, morning_in, morning_out]
            )
        except Exception:
            await cursor.execute(
                """INSERT INTO attendance (staff_id, att_date, is_present, in_time, out_time,
                   hours_worked, half_day, morning_duty)
                   VALUES (:1,TO_DATE(:2,'YYYY-MM-DD'),:3,:4,:5,:6,:7,:8)""",
                [staff_id, ad, is_present, in_time, out_time, hours, half, 1 if morning_duty else 0]
            )
        if is_present:
            await cursor.execute(
                "UPDATE staff SET days_present=days_present+1 WHERE id=:1", [staff_id]
            )

    await db.commit()
    return {"staff_id": staff_id, "att_date": ad, "in_time": in_time, "out_time": out_time,
            "morning_in_time": morning_in, "morning_out_time": morning_out,
            "is_present": bool(is_present), "half_day": bool(half)}


@att_router.post("/punch")
async def receive_device_punch(
    data: DevicePunch,
    x_bridge_key: str = Header(None, alias="X-Bridge-Key"),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """Called by the fingerprint-machine bridge program for every punch it
    catches — not a logged-in user, authenticated with a shared secret
    instead of a JWT."""
    if not settings.PUNCH_BRIDGE_KEY or x_bridge_key != settings.PUNCH_BRIDGE_KEY:
        raise HTTPException(status_code=403, detail="Invalid bridge key")

    result = await _ingest_punch(db, data.device_user_id, data.timestamp)
    if result is None:
        return {"ignored": True, "reason": "unknown device_user_id"}
    return result


@att_router.get("/monthly")
async def get_monthly_attendance(
    staff_id: int,
    month: str = Query(..., pattern=r"^\d{4}-\d{2}$"),
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    cursor =  db.cursor()
    await cursor.execute(
        """SELECT id, att_date, is_present, in_time, out_time, hours_worked
           FROM attendance
           WHERE staff_id=:1
           AND TO_CHAR(att_date,'YYYY-MM')=:2
           ORDER BY att_date""",
        [staff_id, month]
    )
    rows = await cursor.fetchall()
    cols = [d[0].lower() for d in cursor.description]
    return [dict(zip(cols, r)) for r in rows]


@att_router.get("/day-off", response_model=DayOffOut)
async def get_day_off(
    att_date: date = Query(...),
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    cursor = db.cursor()
    await cursor.execute(
        "SELECT 1 FROM day_off_dates WHERE off_date=TO_DATE(:1,'YYYY-MM-DD')",
        [str(att_date)]
    )
    row = await cursor.fetchone()
    return {"att_date": att_date, "is_day_off": bool(row)}


@att_router.post("/day-off", response_model=DayOffOut)
async def set_day_off(
    data: DayOffToggle,
    current_user: dict = Depends(require_admin),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    cursor = db.cursor()
    ad = str(data.att_date)
    if data.is_day_off:
        try:
            await cursor.execute(
                "INSERT INTO day_off_dates (off_date) VALUES (TO_DATE(:1,'YYYY-MM-DD'))",
                [ad]
            )
        except Exception:
            pass  # already marked day off
    else:
        await cursor.execute(
            "DELETE FROM day_off_dates WHERE off_date=TO_DATE(:1,'YYYY-MM-DD')",
            [ad]
        )
    await db.commit()
    return {"att_date": data.att_date, "is_day_off": data.is_day_off}


# ════════════════════════════════
# BRIDAL BOOKINGS
# ════════════════════════════════
bridal_router = APIRouter(prefix="/bridal", tags=["bridal"])


async def _next_job_no(booking_type: str, cursor) -> str:
    await cursor.execute("SELECT seq_inv.NEXTVAL FROM DUAL")
    row = await cursor.fetchone()
    prefix = {"Bride": "BR", "Groom": "GR", "Sider": "SD"}.get(booking_type, "BR")
    return f"{prefix}-{row[0]}"


async def _credit_beauty_points(cursor, client_id, inv_no, amount: float):
    """Bridal advance/due payments are real revenue too, so Exclusive members
    should earn beauty points on them exactly like a regular Daily Entry bill
    (₹100 = 1 point). This mirrors the points logic in entries.py's
    create_entry() — that one only runs for the Daily Entry form, so bridal
    payments (mirrored into daily_entries via raw SQL here, not via POST
    /entries) were silently never earning points, split-paid or not."""
    if not client_id or not amount:
        return
    pts_to_add = int(float(amount) // 100)
    if pts_to_add <= 0:
        return
    try:
        await cursor.execute(
            """INSERT INTO beauty_points_log
               (membership_id, entry_type, points, notes)
               SELECT id, 'Earned', :1, 'Service: '||:2
               FROM memberships WHERE client_id=:3 AND status='Active'""",
            [pts_to_add, str(inv_no), client_id]
        )
        if cursor.rowcount == 0:
            return  # not an active Exclusive member — expected, not an error
        await cursor.execute(
            """SELECT m.id,
                   NVL(SUM(CASE WHEN l.entry_type='redeem' THEN -l.points ELSE l.points END),0),
                   NVL(SUM(CASE WHEN l.entry_type!='redeem' THEN l.points ELSE 0 END),0)
               FROM memberships m
               LEFT JOIN beauty_points_log l ON l.membership_id=m.id
               WHERE m.client_id=:1 AND m.status='Active'
               GROUP BY m.id""",
            [client_id]
        )
        sync_row = await cursor.fetchone()
        if sync_row:
            await cursor.execute(
                "UPDATE memberships SET beauty_points=:1, lifetime_points=:2 WHERE id=:3",
                [max(0, int(sync_row[1] or 0)), int(sync_row[2] or 0), sync_row[0]]
            )
    except Exception as e:
        # Previously a bare `except: pass` — silently dropped points with no
        # trace of why (discovered 2026-11-21, affected 21 Exclusive members
        # across both this path and entries.py's matching one). Logging now
        # so a real failure is visible; a payment still must not fail just
        # because point-crediting had a problem.
        logger.error(f"Failed to credit beauty points for invoice {inv_no} (client {client_id}): {e}")


async def _reverse_beauty_points(cursor, client_id, inv_no):
    """Undo what _credit_beauty_points() did for this inv_no — used when the
    bridal booking/payment it was earned from gets deleted, so the client
    isn't left holding points for a payment that no longer exists."""
    if not client_id:
        return
    try:
        await cursor.execute(
            """DELETE /*+ DISABLE_PARALLEL_DML */ FROM beauty_points_log
               WHERE notes=:1
                 AND membership_id IN (SELECT id FROM memberships WHERE client_id=:2)""",
            ['Service: ' + str(inv_no), client_id]
        )
        await cursor.execute(
            """SELECT m.id,
                   NVL(SUM(CASE WHEN l.entry_type='redeem' THEN -l.points ELSE l.points END),0),
                   NVL(SUM(CASE WHEN l.entry_type!='redeem' THEN l.points ELSE 0 END),0)
               FROM memberships m
               LEFT JOIN beauty_points_log l ON l.membership_id=m.id
               WHERE m.client_id=:1 AND m.status='Active'
               GROUP BY m.id""",
            [client_id]
        )
        sync_row = await cursor.fetchone()
        if sync_row:
            await cursor.execute(
                "UPDATE /*+ DISABLE_PARALLEL_DML */ memberships SET beauty_points=:1, lifetime_points=:2 WHERE id=:3",
                [max(0, int(sync_row[1] or 0)), int(sync_row[2] or 0), sync_row[0]]
            )
    except Exception:
        pass  # non-member or table not ready — don't fail the delete over this


# ── Bridal money helpers (Part 3B) ─────────────────────────
# A bridal payment = the booking's paid figure + its Daily Entry bill
# (BR-ADV / BR-DUE / BR-ADJ) + its payment-history row, all written in the
# caller's ONE transaction. Bridal payments earn no beauty points (owner),
# and each one adds to the client's total spent. The payment row's notes
# carry SPENT_MARK + the bill's inv_no, so deleting the booking takes off
# exactly what was added (older payments never added anything).
SPENT_MARK = "[in total spent]"


async def _bridal_client(cursor, client_name, phone, source='Bridal'):
    """Client for a bridal (or appointment-advance) bill: matched on the last
    10 phone digits, else created (source 'Bridal' / 'Appointment')."""
    if phone:
        await cursor.execute(
            """SELECT id FROM clients WHERE SUBSTR(REGEXP_REPLACE(phone,'[^0-9]',''),-10) =
                                             SUBSTR(REGEXP_REPLACE(:1,'[^0-9]',''),-10)""",
            [phone]
        )
        row = await cursor.fetchone()
        if row:
            return row[0]
    await cursor.execute(
        """INSERT /*+ DISABLE_PARALLEL_DML */ INTO clients (name,phone,source,client_type,visit_count,total_spent)
           VALUES (:1,:2,:3,'New',0,0) RETURNING id INTO :4""",
        [client_name, phone, source, cursor.var(oracledb.NUMBER)]
    )
    return int(cursor.bindvars[-1].getvalue()[0])


async def _bridal_bill(cursor, inv_no, cl_id, client_label, phone, entry_date, visit_type,
                       services, amount, pay_method, remarks, user_id):
    """The Daily Entry bill for a bridal payment, plus the client's total spent."""
    await cursor.execute(
        """INSERT /*+ DISABLE_PARALLEL_DML */ INTO daily_entries
           (inv_no,client_id,client_name,phone,entry_date,visit_type,
            services,gross_total,discount,net_total,pay_method,remarks,created_by)
           VALUES (:1,:2,:3,:4,TO_DATE(:5,'YYYY-MM-DD'),:6,:7,:8,0,:9,:10,:11,:12)""",
        [inv_no, cl_id, client_label, phone, entry_date, visit_type,
         services, amount, amount, pay_method, remarks, user_id]
    )
    if cl_id and amount:
        await cursor.execute(
            """UPDATE /*+ DISABLE_PARALLEL_DML */ clients
               SET total_spent = GREATEST(0, NVL(total_spent,0) + :1), updated_at = SYSTIMESTAMP
               WHERE id = :2""",
            [amount, cl_id]
        )


async def _bridal_payment_row(cursor, booking_id, payment_type, amount, pay_method,
                              payment_date, notes, inv_no, user_id):
    await cursor.execute(
        """INSERT /*+ DISABLE_PARALLEL_DML */ INTO bridal_payments
               (booking_id, payment_type, amount, pay_method, payment_date, notes, created_by)
           VALUES (:1,:2,:3,:4,TO_DATE(:5,'YYYY-MM-DD'),:6,:7)""",
        [booking_id, payment_type, amount, pay_method, payment_date,
         f"{notes} · {inv_no} {SPENT_MARK}", user_id]
    )


async def _get_bridal(booking_id: int, cursor) -> dict:
    try:
        await cursor.execute(
            """SELECT id, job_no, booking_type, client_name, phone, booking_date, wedding_date,
                      venue, travel_address, reference, package_name, pkg_amount, transport, discount,
                      advance_paid, balance_due, status, wa_sent, created_at, notes
               FROM bridal_bookings WHERE id=:1""",
            [booking_id]
        )
    except oracledb.DatabaseError:
        try:
            # travel_address column not migrated yet on this DB — fall back
            await cursor.execute(
                """SELECT id, job_no, booking_type, client_name, phone, booking_date, wedding_date,
                          venue, reference, package_name, pkg_amount, transport, discount,
                          advance_paid, balance_due, status, wa_sent, created_at, notes
                   FROM bridal_bookings WHERE id=:1""",
                [booking_id]
            )
        except oracledb.DatabaseError:
            # booking_date column not migrated yet on this DB either — fall back further
            await cursor.execute(
                """SELECT id, job_no, booking_type, client_name, phone, wedding_date, venue,
                          reference, package_name, pkg_amount, transport, discount, advance_paid,
                          balance_due, status, wa_sent, created_at, notes
                   FROM bridal_bookings WHERE id=:1""",
                [booking_id]
            )
    row = await cursor.fetchone()
    if not row:
        raise HTTPException(404, "Bridal booking not found")
    cols = [d[0].lower() for d in cursor.description]
    booking = dict(zip(cols, row))
    booking.setdefault("booking_date", None)
    booking.setdefault("travel_address", None)
    try:
        await cursor.execute(
            """SELECT id, function_name, fn_date, fn_time, person_count, person_name,
                      pkg_detail, artist_name, addon_item, addon_amount
               FROM bridal_functions WHERE booking_id=:1 ORDER BY id""",
            [booking_id]
        )
    except oracledb.DatabaseError:
        try:
            # addon_item/addon_amount not migrated yet on this DB — fall back gracefully
            await cursor.execute(
                """SELECT id, function_name, fn_date, fn_time, person_count, person_name,
                          pkg_detail, artist_name
                   FROM bridal_functions WHERE booking_id=:1 ORDER BY id""",
                [booking_id]
            )
        except oracledb.DatabaseError:
            # person_name column not migrated yet either — fall back further
            await cursor.execute(
                """SELECT id, function_name, fn_date, fn_time, person_count, pkg_detail, artist_name
                   FROM bridal_functions WHERE booking_id=:1 ORDER BY id""",
                [booking_id]
            )
    fn_rows = await cursor.fetchall()
    fn_cols = [d[0].lower() for d in cursor.description]
    booking["functions"] = [dict(zip(fn_cols, r)) for r in fn_rows]
    for f in booking["functions"]:
        f.setdefault("person_name", None)
    booking["payments"] = []
    try:
        await cursor.execute(
            """SELECT id, payment_type, amount, pay_method,
                      TO_CHAR(payment_date,'YYYY-MM-DD') as payment_date, notes
               FROM bridal_payments WHERE booking_id=:1 ORDER BY payment_date, id""",
            [booking_id]
        )
        pay_rows = await cursor.fetchall()
        pay_cols = [d[0].lower() for d in cursor.description]
        booking["payments"] = [dict(zip(pay_cols, r)) for r in pay_rows]
    except Exception:
        pass  # bridal_payments table not migrated yet — degrade gracefully
    booking["pdf_token"] = _bridal_pdf_token(booking_id)
    return booking


async def _get_bridal_many(booking_ids: list, cursor) -> list:
    """Same result as [await _get_bridal(i, cursor) for i in booking_ids],
    in the same order, but with one query per table (bookings, functions
    incl. add-ons, payments) for all ids instead of 3 queries per booking.
    Uses exactly _get_bridal's queries and fallbacks, just with IN (...)."""
    if not booking_ids:
        return []
    chunks = [booking_ids[i:i + 500] for i in range(0, len(booking_ids), 500)]  # Oracle: max 1000 per IN

    async def run(variants, prefix=""):
        """Run the first query variant that works (like _get_bridal's
        try/except chain), over every chunk; return (cols, rows)."""
        for n, sql in enumerate(variants):
            try:
                cols, rows = None, []
                for chunk in chunks:
                    binds = ",".join(f":{i + 1}" for i in range(len(chunk)))
                    await cursor.execute(sql.replace("{IDS}", binds), chunk)
                    rows += await cursor.fetchall()
                    cols = [d[0].lower() for d in cursor.description]
                return cols, rows
            except oracledb.DatabaseError:
                if n == len(variants) - 1:
                    raise

    b_cols, b_rows = await run([
        """SELECT id, job_no, booking_type, client_name, phone, booking_date, wedding_date,
                  venue, travel_address, reference, package_name, pkg_amount, transport, discount,
                  advance_paid, balance_due, status, wa_sent, created_at, notes
           FROM bridal_bookings WHERE id IN ({IDS})""",
        """SELECT id, job_no, booking_type, client_name, phone, booking_date, wedding_date,
                  venue, reference, package_name, pkg_amount, transport, discount,
                  advance_paid, balance_due, status, wa_sent, created_at, notes
           FROM bridal_bookings WHERE id IN ({IDS})""",
        """SELECT id, job_no, booking_type, client_name, phone, wedding_date, venue,
                  reference, package_name, pkg_amount, transport, discount, advance_paid,
                  balance_due, status, wa_sent, created_at, notes
           FROM bridal_bookings WHERE id IN ({IDS})""",
    ])
    bookings = {}
    for r in b_rows:
        b = dict(zip(b_cols, r))
        b.setdefault("booking_date", None)
        b.setdefault("travel_address", None)
        b["functions"] = []
        b["payments"] = []
        bookings[b["id"]] = b

    f_cols, f_rows = await run([
        """SELECT booking_id AS bk__id, id, function_name, fn_date, fn_time, person_count, person_name,
                  pkg_detail, artist_name, addon_item, addon_amount
           FROM bridal_functions WHERE booking_id IN ({IDS}) ORDER BY booking_id, id""",
        """SELECT booking_id AS bk__id, id, function_name, fn_date, fn_time, person_count, person_name,
                  pkg_detail, artist_name
           FROM bridal_functions WHERE booking_id IN ({IDS}) ORDER BY booking_id, id""",
        """SELECT booking_id AS bk__id, id, function_name, fn_date, fn_time, person_count, pkg_detail, artist_name
           FROM bridal_functions WHERE booking_id IN ({IDS}) ORDER BY booking_id, id""",
    ])
    for r in f_rows:
        f = dict(zip(f_cols, r))
        bid = f.pop("bk__id")
        f.setdefault("person_name", None)
        if bid in bookings:
            bookings[bid]["functions"].append(f)

    try:
        p_cols, p_rows = await run([
            """SELECT booking_id AS bk__id, id, payment_type, amount, pay_method,
                      TO_CHAR(payment_date,'YYYY-MM-DD') as payment_date, notes
               FROM bridal_payments WHERE booking_id IN ({IDS}) ORDER BY booking_id, payment_date, id""",
        ])
        for r in p_rows:
            p = dict(zip(p_cols, r))
            bid = p.pop("bk__id")
            if bid in bookings:
                bookings[bid]["payments"].append(p)
    except Exception:
        pass  # bridal_payments table not migrated yet — degrade gracefully

    result = []
    for bid in booking_ids:
        b = bookings.get(bid)
        if b is None:
            # deleted between the id list and this load: _get_bridal raised 404
            raise HTTPException(404, "Bridal booking not found")
        b["pdf_token"] = _bridal_pdf_token(bid)
        result.append(b)
    return result


async def _recalc_bridal_balance(cursor, booking_id: int) -> float:
    """Recompute and persist a booking's balance_due from its current
    pkg_amount/transport/discount/advance_paid plus the live sum of its
    functions' addon_amount — used after editing or deleting a single
    Add-on Service row, since that changes what's owed without touching
    any of the other top-level booking fields."""
    await cursor.execute(
        "SELECT pkg_amount, transport, discount, advance_paid FROM bridal_bookings WHERE id=:1",
        [booking_id]
    )
    row = await cursor.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Bridal booking not found")
    pkg, transport, discount, advance = [float(x or 0) for x in row]
    addon_total = 0.0
    try:
        await cursor.execute(
            "SELECT NVL(SUM(addon_amount),0) FROM bridal_functions WHERE booking_id=:1",
            [booking_id]
        )
        addon_row = await cursor.fetchone()
        addon_total = float(addon_row[0] or 0) if addon_row else 0.0
    except oracledb.DatabaseError:
        pass  # addon_amount column not migrated yet on this DB — treat as 0
    balance = max(0, pkg + transport + addon_total - discount - advance)
    await cursor.execute(
        "UPDATE bridal_bookings SET balance_due=:1, updated_at=SYSTIMESTAMP WHERE id=:2",
        [balance, booking_id]
    )
    return balance


async def _build_bridal_date_digest(fn_date_str: str, cursor) -> dict:
    """Build the owner's own WhatsApp digest for every bridal_functions row
    on one date, across Bride/Groom/Sider bookings — a personal reminder
    (not sent to any client), grouping multiple functions under the same
    booking into lettered sub-lines so each person/package is distinguishable."""
    from datetime import datetime as _dt

    await cursor.execute(
        """SELECT bb.id, bb.job_no, bb.booking_type, bb.client_name, bb.phone,
                  TO_CHAR(bb.wedding_date,'YYYY-MM-DD') AS wedding_date,
                  bb.package_name, bb.pkg_amount, bb.balance_due,
                  bf.function_name, bf.fn_time, bf.person_name,
                  bf.pkg_detail, bf.addon_item, bf.addon_amount
           FROM bridal_functions bf
           JOIN bridal_bookings bb ON bb.id = bf.booking_id
           WHERE bf.fn_date = TO_DATE(:1,'YYYY-MM-DD')
             AND NVL(bb.status,'Active') <> 'Cancelled'
           ORDER BY bb.id, bf.id""",
        [fn_date_str]
    )
    rows = await cursor.fetchall()
    cols = [d[0].lower() for d in cursor.description]
    raw = [dict(zip(cols, r)) for r in rows]

    bookings, order = {}, []
    for r in raw:
        bid = r['id']
        if bid not in bookings:
            bookings[bid] = {**r, 'functions': []}
            order.append(bid)
        bookings[bid]['functions'].append({
            'function_name': r['function_name'], 'fn_time': r['fn_time'],
            'person_name': r['person_name'], 'pkg_detail': r['pkg_detail'],
            'addon_item': r['addon_item'], 'addon_amount': r['addon_amount'],
        })

    def _pkg_label(f):
        if f['addon_item']:
            return f"{f['addon_item']} — ₹{float(f['addon_amount'] or 0):,.0f}"
        return f['pkg_detail'] or "—"

    def _date_disp(d):
        try:
            return _dt.strptime(d, '%Y-%m-%d').strftime('%d %b %Y')
        except Exception:
            return d or "—"

    letters = 'abcdefghijklmnopqrstuvwxyz'
    lines = []
    total_due = 0.0
    total_persons = 0
    for idx, bid in enumerate(order, start=1):
        b = bookings[bid]
        fns = b['functions']
        persons = len(fns)
        total_persons += persons
        due = float(b['balance_due'] or 0)
        total_due += due
        lines.append(
            f"*{idx}.* {b['client_name']} ({b['phone'] or '—'}) — {b['booking_type']} — "
            f"{persons} person{'s' if persons != 1 else ''}"
        )
        if persons == 1:
            f = fns[0]
            lines.append(f"   Function: {f['function_name'] or '—'} | Time: {f['fn_time'] or '—'}")
            lines.append(f"   Package: {_pkg_label(f)}")
            lines.append(f"   Due ₹{due:,.0f}")
        else:
            for i, f in enumerate(fns):
                who = f" — for {f['person_name']}" if f['person_name'] else ""
                lines.append(
                    f"   *{letters[i % 26]})* {f['function_name'] or '—'}{who} | "
                    f"Time: {f['fn_time'] or '—'} | Package: {_pkg_label(f)}"
                )
            lines.append(f"   Due (whole booking): ₹{due:,.0f}")
        if b['wedding_date'] and b['wedding_date'] != fn_date_str:
            main_pkg = f" ({b['package_name']} — ₹{float(b['pkg_amount'] or 0):,.0f})" if b['package_name'] else ""
            lines.append(f"   Main wedding: {_date_disp(b['wedding_date'])}{main_pkg}")
        lines.append("")

    header = f"{_date_disp(fn_date_str)} ({total_persons} person{'s' if total_persons != 1 else ''})"
    body = "\n".join(lines).rstrip()
    if order:
        footer = (
            f"Total due across {len(order)} booking{'s' if len(order) != 1 else ''}: ₹{total_due:,.0f}\n"
            f"Total persons: {total_persons}"
        )
        text = f"{header}\n\n{body}\n\n{footer}"
    else:
        text = f"{header}\n\nNo bookings for this date."

    # WhatsApp template PARAMETERS reject literal newline/tab characters
    # outright ("Param text cannot have new-line/tab characters") — this is
    # a hard platform rule, not something swappable with a Unicode line-break
    # look-alike (U+2028 was tried and renders as an unprintable "?" glyph
    # instead of a line break on real devices). So the WhatsApp-bound text
    # is built as a genuinely single-line message using plain, printable
    # separators (•, -) instead of pretending at line breaks.
    wa_parts = []
    for idx, bid in enumerate(order, start=1):
        b = bookings[bid]
        fns = b['functions']
        persons = len(fns)
        due = float(b['balance_due'] or 0)
        head = f"*{idx})* {b['client_name']} ({b['phone'] or '—'}) - {b['booking_type']} - {persons} person{'s' if persons != 1 else ''}"
        if persons == 1:
            f = fns[0]
            seg = f"{head} - {f['function_name'] or '—'} @{f['fn_time'] or '—'} - Pkg: {_pkg_label(f)} - Due ₹{due:,.0f}"
        else:
            sub = "; ".join(
                f"*{letters[i % 26]})* {f['function_name'] or '—'}"
                + (f" for {f['person_name']}" if f['person_name'] else "")
                + f" @{f['fn_time'] or '—'} Pkg:{_pkg_label(f)}"
                for i, f in enumerate(fns)
            )
            seg = f"{head} - {sub} - Due (whole): ₹{due:,.0f}"
        if b['wedding_date'] and b['wedding_date'] != fn_date_str:
            main_pkg = f" ({b['package_name']} ₹{float(b['pkg_amount'] or 0):,.0f})" if b['package_name'] else ""
            seg += f" - Main wedding: {_date_disp(b['wedding_date'])}{main_pkg}"
        wa_parts.append(seg)

    # Reverted to ONE combined message (not one-per-booking) per explicit
    # request — all the same detail, just delivered as a single WhatsApp
    # message instead of several separate bubbles.
    if wa_parts:
        wa_text = (
            f"{header} • " + " • ".join(wa_parts) +
            f" • Total due across {len(order)} booking{'s' if len(order) != 1 else ''}: ₹{total_due:,.0f}"
            f" • Total persons: {total_persons}"
        )
    else:
        wa_text = f"{header} • No bookings for this date."

    return {
        "fn_date": fn_date_str,
        "bookings": [
            {
                "id": b["id"], "job_no": b["job_no"], "booking_type": b["booking_type"],
                "client_name": b["client_name"], "phone": b["phone"],
                "wedding_date": b["wedding_date"], "balance_due": b["balance_due"],
                "functions": b["functions"],
            }
            for b in bookings.values()
        ],
        "total_persons": total_persons,
        "total_due": total_due,
        "text": text,
        "wa_text": wa_text,
    }


@bridal_router.get("/date-summary")
async def bridal_date_summary(
    fn_date: str = Query(...),
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """Everyone with a bridal_functions row on this date, across Bride/Groom/
    Sider — feeds the date-click reminder screen in All Bookings (table +
    the exact text that would be sent as the WhatsApp digest)."""
    cursor = db.cursor()
    return await _build_bridal_date_digest(fn_date, cursor)


@bridal_router.post("/date-summary/whatsapp")
async def bridal_date_summary_whatsapp(
    data: dict,
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """Send the per-date bookings digest to whatever WhatsApp number is
    entered on the reminder screen — a personal reminder for the salon
    owner/staff, never sent to a client. Rebuilds the text fresh from the
    DB rather than trusting anything the frontend cached. One combined
    WhatsApp message with every booking's full detail."""
    fn_date = data.get("fn_date")
    phone = data.get("phone")
    if not fn_date or not phone:
        raise HTTPException(status_code=400, detail="fn_date and phone are required")
    cursor = db.cursor()
    digest = await _build_bridal_date_digest(fn_date, cursor)
    return await send_whatsapp_template(
        db, phone, "bridal_date_digest", [digest["wa_text"]],
        user_name="Saundarya Beauty Care",
    )


@bridal_router.patch("/{booking_id}/functions/{function_id}")
async def edit_bridal_function(
    booking_id: int,
    function_id: int,
    data: dict,
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """Edit a single function/add-on row in place — e.g. renaming a sider
    (Mom/Sister) or changing their function/date/item/amount — without
    touching the rest of the booking or replacing the whole schedule."""
    cursor = db.cursor()
    await cursor.execute(
        "SELECT id FROM bridal_functions WHERE id=:1 AND booking_id=:2",
        [function_id, booking_id]
    )
    if not await cursor.fetchone():
        raise HTTPException(status_code=404, detail="Function/add-on row not found on this booking")

    allowed = ['function_name', 'fn_date', 'fn_time', 'person_count', 'person_name',
               'pkg_detail', 'addon_item', 'addon_amount']
    fields, values = [], []
    for k, v2 in data.items():
        if k not in allowed:
            continue
        if k == 'fn_date' and v2:
            fields.append(f"fn_date=TO_DATE(:{len(values)+1},'YYYY-MM-DD')")
        else:
            fields.append(f"{k}=:{len(values)+1}")
        values.append(v2)
    if fields:
        values.append(function_id)
        try:
            await cursor.execute(
                f"UPDATE bridal_functions SET {','.join(fields)} WHERE id=:{len(values)}",
                values
            )
        except oracledb.DatabaseError as e:
            raise HTTPException(status_code=500, detail=f"Failed to update: {str(e)}")

    balance = await _recalc_bridal_balance(cursor, booking_id)
    await db.commit()
    return {"updated": function_id, "balance_due": balance}


@bridal_router.delete("/{booking_id}/functions/{function_id}")
async def delete_bridal_function(
    booking_id: int,
    function_id: int,
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """Remove a single function/add-on row (e.g. drop a sider like Mom or
    Sister) without touching the rest of the booking, then re-total the
    balance_due since that add-on's amount no longer applies."""
    cursor = db.cursor()
    await cursor.execute(
        "DELETE FROM bridal_functions WHERE id=:1 AND booking_id=:2",
        [function_id, booking_id]
    )
    if cursor.rowcount == 0:
        raise HTTPException(status_code=404, detail="Function/add-on row not found on this booking")
    balance = await _recalc_bridal_balance(cursor, booking_id)
    await db.commit()
    return {"deleted": function_id, "balance_due": balance}


@bridal_router.get("", response_model=List[BridalOut])
async def list_bridal(
    booking_type: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    cursor = db.cursor()
    sql = """SELECT id FROM bridal_bookings WHERE 1=1"""
    params = []
    if booking_type:
        sql += " AND booking_type=:1"; params.append(booking_type)
    if status:
        sql += " AND status=:2"; params.append(status)
    if search:
        sql += " AND UPPER(client_name) LIKE :3"; params.append(f"%{search.upper()}%")
    sql += " ORDER BY created_at DESC"
    await cursor.execute(sql, params)
    ids = [r[0] for r in await cursor.fetchall()]
    return await _get_bridal_many(ids, cursor)


@bridal_router.post("", response_model=BridalOut, status_code=201)
async def create_bridal(
    data: BridalCreate,
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    cursor = db.cursor()
    job_no = await _next_job_no(data.booking_type, cursor)
    # Add-on packages (e.g. a Sider makeup package tacked onto a specific
    # function like Sangeet, on top of the main package) count toward what's
    # owed just like transport/discount do.
    addon_total = sum(float(fn.addon_amount or 0) for fn in data.functions)
    balance = max(0, data.pkg_amount + data.transport + addon_total - data.discount - data.advance_paid)
    wd = str(data.wedding_date) if data.wedding_date else None
    bd = str(data.booking_date) if data.booking_date else today_ist().strftime('%Y-%m-%d')

    # Booking, functions, the advance bill (BR-ADV), the client's total spent
    # and the payment-history row are saved in ONE transaction: if any part
    # fails nothing is saved and the screen gets an error.
    try:
        try:
            await cursor.execute(
                """INSERT /*+ DISABLE_PARALLEL_DML */ INTO bridal_bookings
                   (job_no, booking_type, client_name, phone, booking_date, wedding_date, venue,
                    travel_address, reference, package_name, pkg_amount, transport, discount, advance_paid,
                    balance_due, notes, created_by)
                   VALUES (:1,:2,:3,:4,TO_DATE(:5,'YYYY-MM-DD'),TO_DATE(:6,'YYYY-MM-DD'),:7,:8,:9,:10,
                           :11,:12,:13,:14,:15,:16,:17)
                   RETURNING id INTO :18""",
                [job_no, data.booking_type, data.client_name, data.phone, bd, wd,
                 data.venue, data.travel_address, data.reference, data.package_name,
                 data.pkg_amount, data.transport, data.discount, data.advance_paid,
                 balance, data.notes, int(current_user["id"]),
                 cursor.var(oracledb.NUMBER)]
            )
        except oracledb.DatabaseError:
            # booking_date column not migrated yet on this DB — fall back gracefully
            await cursor.execute(
                """INSERT /*+ DISABLE_PARALLEL_DML */ INTO bridal_bookings
                   (job_no, booking_type, client_name, phone, wedding_date, venue, reference,
                    package_name, pkg_amount, transport, discount, advance_paid, balance_due,
                    notes, created_by)
                   VALUES (:1,:2,:3,:4,TO_DATE(:5,'YYYY-MM-DD'),:6,:7,:8,:9,:10,:11,:12,:13,:14,:15)
                   RETURNING id INTO :16""",
                [job_no, data.booking_type, data.client_name, data.phone, wd,
                 data.venue, data.reference, data.package_name,
                 data.pkg_amount, data.transport, data.discount, data.advance_paid,
                 balance, data.notes, int(current_user["id"]),
                 cursor.var(oracledb.NUMBER)]
            )
        new_id = int(cursor.bindvars[-1].getvalue()[0])

        for fn in data.functions:
            fnd = str(fn.fn_date) if fn.fn_date else None
            try:
                await cursor.execute(
                    """INSERT /*+ DISABLE_PARALLEL_DML */ INTO bridal_functions
                       (booking_id, function_name, fn_date, fn_time, person_count, person_name,
                        pkg_detail, artist_id, artist_name, addon_item, addon_amount)
                       VALUES (:1,:2,TO_DATE(:3,'YYYY-MM-DD'),:4,:5,:6,:7,:8,:9,:10,:11)""",
                    [new_id, fn.function_name, fnd, fn.fn_time or None,
                     fn.person_count or None, fn.person_name or None, fn.pkg_detail or None,
                     fn.artist_id, fn.artist_name or None, fn.addon_item or None, fn.addon_amount or 0]
                )
            except oracledb.DatabaseError:
                try:
                    # addon_item/addon_amount not migrated yet on this DB — fall back gracefully
                    await cursor.execute(
                        """INSERT /*+ DISABLE_PARALLEL_DML */ INTO bridal_functions
                           (booking_id, function_name, fn_date, fn_time, person_count, person_name,
                            pkg_detail, artist_id, artist_name)
                           VALUES (:1,:2,TO_DATE(:3,'YYYY-MM-DD'),:4,:5,:6,:7,:8,:9)""",
                        [new_id, fn.function_name, fnd, fn.fn_time or None,
                         fn.person_count or None, fn.person_name or None, fn.pkg_detail or None,
                         fn.artist_id, fn.artist_name or None]
                    )
                except oracledb.DatabaseError:
                    # person_name column not migrated yet either — fall back further
                    await cursor.execute(
                        """INSERT /*+ DISABLE_PARALLEL_DML */ INTO bridal_functions
                           (booking_id, function_name, fn_date, fn_time, person_count, pkg_detail, artist_id, artist_name)
                           VALUES (:1,:2,TO_DATE(:3,'YYYY-MM-DD'),:4,:5,:6,:7,:8)""",
                        [new_id, fn.function_name, fnd, fn.fn_time or None,
                         fn.person_count or None, fn.pkg_detail or None,
                         fn.artist_id, fn.artist_name or None]
                    )

        # Advance paid at booking -> Daily Entry bill BR-ADV-<id>, dated the
        # booking date (as before). No beauty points on bridal payments.
        if data.advance_paid and float(data.advance_paid) > 0:
            booking_dt = data.booking_date
            entry_date_str = booking_dt.strftime('%Y-%m-%d') if booking_dt else today_ist().strftime('%Y-%m-%d')
            btype = data.booking_type or 'Bride'
            adv_inv = f"BR-ADV-{new_id}"
            pay_m = data.advance_pay_method or 'Cash'
            adv_amount = float(data.advance_paid)
            cl_id = await _bridal_client(cursor, data.client_name, data.phone)
            await _bridal_bill(cursor, adv_inv, cl_id, f"{data.client_name} (Bridal Advance - {btype})", data.phone,
                               entry_date_str, 'Bridal Advance', f"Bridal Advance - {btype} (Job: {new_id})",
                               adv_amount, pay_m, f"Bridal advance for booking #{new_id}", int(current_user["id"]))
            await _bridal_payment_row(cursor, new_id, 'Advance', adv_amount, pay_m, entry_date_str,
                                      'Advance paid at booking', adv_inv, int(current_user["id"]))
        await db.commit()
    except HTTPException:
        await db.rollback()
        raise
    except Exception as e:
        await db.rollback()
        logger.error(f"Bridal booking save failed, nothing saved: {e}")
        raise HTTPException(status_code=500, detail="Could not save the booking. Nothing was saved. Please try again.")

    # The booking is saved: an open inquiry with this phone becomes Converted
    await cursor.execute("SELECT job_no FROM bridal_bookings WHERE id=:1", [new_id])
    jrow = await cursor.fetchone()
    converted = await inq_meta.auto_convert(db, data.phone, "Bridal", (jrow[0] if jrow else None) or f"#{new_id}",
                                            int(current_user["id"]))

    # ── WhatsApp: auto-send booking confirmation ────────────────────────
    # One template per booking_type — never more than one of the three
    # fires for a given booking. Best-effort: any failure here is logged
    # and swallowed, never allowed to fail the save that already succeeded.
    if data.phone:
        try:
            template_key = {
                "Bride": "bridal_bride", "Groom": "bridal_groom", "Sider": "bridal_sider",
            }.get(data.booking_type)
            if template_key:
                event_dates = ", ".join(sorted({
                    str(fn.fn_date) for fn in data.functions if fn.fn_date
                })) or (wd or "")
                total_bill = data.pkg_amount + data.transport + addon_total - data.discount
                await send_whatsapp_template(
                    db, data.phone, template_key,
                    [data.client_name, event_dates, f"{int(total_bill):,}", f"{int(data.advance_paid):,}"],
                    ref_id=new_id, user_name=data.client_name,
                )
        except Exception as wa_err:
            logger.error(f"Bridal auto WhatsApp send failed (non-fatal): {wa_err}")

    out = await _get_bridal(new_id, cursor)
    out["inquiry_converted"] = converted
    return out


@bridal_router.get("/{booking_id}", response_model=BridalOut)
async def get_bridal(
    booking_id: int,
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    cursor = db.cursor()
    return await _get_bridal(booking_id, cursor)


@bridal_router.patch("/{booking_id}/status")
async def update_bridal_status(
    booking_id: int,
    status: str,
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    allowed = {"Active", "Completed", "Cancelled"}
    if status not in allowed:
        raise HTTPException(400, f"Status must be one of {allowed}")
    cursor = db.cursor()
    await cursor.execute(
        "UPDATE bridal_bookings SET status=:1, updated_at=SYSTIMESTAMP WHERE id=:2",
        [status, booking_id]
    )
    await db.commit()
    return {"id": booking_id, "status": status}


@bridal_router.get("/{booking_id}/pdf")
async def bridal_invoice_pdf(
    booking_id: int,
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    cursor = db.cursor()
    booking = await _get_bridal(booking_id, cursor)
    # Use sider-specific invoice for Sider bookings
    if booking.get("booking_type") == "Sider":
        from backend.services.pdf_service import generate_sider_invoice
        pdf_bytes = generate_sider_invoice(booking, booking["functions"])
    else:
        pdf_bytes = generate_bridal_invoice(booking, booking["functions"])
    filename = f"Invoice_{booking['job_no']}.pdf"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'}
    )


@bridal_router.get("/{booking_id}/functions/{function_id}/pdf")
async def bridal_sider_addon_pdf(
    booking_id: int,
    function_id: int,
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """Standalone one-off PDF for a single sider person added as an Add-on
    Service inside a Bride/Groom booking (e.g. the bride's Mom or Sister) —
    downloadable on its own from the Sider tab, without needing the whole
    parent booking's invoice."""
    from backend.services.pdf_service import generate_sider_addon_invoice
    cursor = db.cursor()
    booking = await _get_bridal(booking_id, cursor)
    fn = next((f for f in booking["functions"] if f.get("id") == function_id), None)
    if not fn:
        raise HTTPException(status_code=404, detail="Function/add-on row not found on this booking")
    pdf_bytes = generate_sider_addon_invoice(booking, fn)
    person = (fn.get("person_name") or "Guest").replace(" ", "_")
    filename = f"Sider_{person}_{booking['job_no']}.pdf"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'}
    )


@bridal_router.get("/{booking_id}/pdf/public")
async def bridal_invoice_pdf_public(
    booking_id: int,
    token: str = Query(...),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """Unauthenticated invoice download for sharing via WhatsApp/SMS —
    only works with the correct signed token for this exact booking."""
    if token != _bridal_pdf_token(booking_id):
        raise HTTPException(status_code=403, detail="Invalid or expired link")
    cursor = db.cursor()
    booking = await _get_bridal(booking_id, cursor)
    if booking.get("booking_type") == "Sider":
        pdf_bytes = generate_sider_invoice(booking, booking["functions"])
    else:
        pdf_bytes = generate_bridal_invoice(booking, booking["functions"])
    filename = f"Invoice_{booking['job_no']}.pdf"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{filename}"'}
    )


@bridal_router.post("/{booking_id}/whatsapp")
async def bridal_whatsapp(
    booking_id: int,
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    cursor = db.cursor()
    booking = await _get_bridal(booking_id, cursor)
    if not booking.get("phone"):
        raise HTTPException(400, "No phone number")
    message = build_bridal_invoice_message(booking)
    result = await send_whatsapp_message(booking["phone"], message, user_name=booking.get("client_name", ""))
    if result["success"]:
        await cursor.execute(
            "UPDATE bridal_bookings SET wa_sent=1 WHERE id=:1", [booking_id]
        )
        await db.commit()
    return result


@bridal_router.post("/{booking_id}/reminder-whatsapp")
async def bridal_reminder_whatsapp(
    booking_id: int,
    function_name: str = Query(...),
    fn_date: str = Query(...),
    fn_time: str = Query(""),
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """Manual 'WA Reminder' button on the bridal notification card — sends
    the day-before reminder for one specific function. The function/date/
    time are passed in from the notification itself (already known there)
    rather than re-looked-up, since a booking can have several functions
    and the notification is always about one particular one."""
    cursor = db.cursor()
    booking = await _get_bridal(booking_id, cursor)
    if not booking.get("phone"):
        raise HTTPException(400, "No phone number")
    result = await send_whatsapp_template(
        db, booking["phone"], "makeup_reminder",
        [booking["client_name"], function_name, fn_date, fn_time or "the scheduled time"],
        ref_id=booking_id, user_name=booking["client_name"],
    )
    return result


@bridal_router.post("/{booking_id}/whatsapp/pdf")
async def bridal_whatsapp_pdf(
    booking_id: int,
    request: Request,
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """Send the actual invoice PDF as a WhatsApp document — not a link.

    Was calling send_whatsapp_document(), which only checks/uses a generic
    WA_CAMPAIGN_NAME env var that's never been set — a different, older
    config path than the per-purpose AISENSY_CAMPAIGN_BRIDAL_* templates
    actually configured. Now uses send_whatsapp_template() (same one Daily
    Entry's equivalent /whatsapp/pdf endpoint uses) with the dedicated
    "_with_invoice" document-type templates — separate from the plain-text
    confirmation ones, since a template must be specifically approved with
    a File/Document header to carry a PDF attachment.
    """
    cursor = db.cursor()
    booking = await _get_bridal(booking_id, cursor)
    if not booking.get("phone"):
        raise HTTPException(400, "No phone number")
    template_key = {
        "Bride": "bridal_bride_with_invoice",
        "Groom": "bridal_groom_with_invoice",
        "Sider": "bridal_sider_with_invoice",
    }.get(booking.get("booking_type"))
    if not template_key:
        raise HTTPException(400, f"Unknown booking type: {booking.get('booking_type')}")
    functions = booking.get("functions") or []
    event_dates = ", ".join(sorted({
        str(fn.get("fn_date")) for fn in functions if fn.get("fn_date")
    })) or str(booking.get("wedding_date") or "")
    addon_total = sum(float(fn.get("addon_amount") or 0) for fn in functions)
    total_bill = float(booking.get("pkg_amount") or 0) + float(booking.get("transport") or 0) \
        + addon_total - float(booking.get("discount") or 0)
    # A cache-busting query param (ignored by the endpoint itself, which
    # only checks `token`) so WhatsApp/AiSensy's media cache treats every
    # send as a brand-new file — without it, the URL is identical on every
    # send for this booking, so after editing the booking (new dates,
    # add-ons, amounts) a re-send here kept delivering the stale PDF that
    # was cached from the very first send.
    from datetime import datetime as _dt
    doc_url = (f"{str(request.base_url).rstrip('/')}/api/v1/bridal/{booking_id}/pdf/public"
               f"?token={_bridal_pdf_token(booking_id)}&v={int(_dt.now().timestamp())}")
    result = await send_whatsapp_template(
        db, booking["phone"], template_key,
        [booking.get("client_name", ""), event_dates, f"{int(total_bill):,}", f"{int(booking.get('advance_paid') or 0):,}"],
        media_url=doc_url, media_filename=f"Invoice_{booking['job_no']}.pdf",
        ref_id=booking_id, user_name=booking.get("client_name", ""),
    )
    if result["success"]:
        await cursor.execute(
            "UPDATE bridal_bookings SET wa_sent=1 WHERE id=:1", [booking_id]
        )
        await db.commit()
    return result


@bridal_router.patch("/{booking_id}/edit")
async def edit_bridal(
    booking_id: int,
    data: dict,
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    cursor = db.cursor()
    # The whole edit is ONE transaction (functions, booking, moved advance
    # date, advance adjustment bill): if any part fails nothing is changed.
    try:
        # Fetch current values first so we can tell if the advance amount is
        # being changed by this edit (vs. just re-saving the same number).
        prev_booking_date = None
        try:
            await cursor.execute(
                "SELECT client_name, phone, advance_paid, booking_type, booking_date FROM bridal_bookings WHERE id=:1 FOR UPDATE",
                [booking_id]
            )
            prev_row = await cursor.fetchone()
            if not prev_row:
                raise HTTPException(404, "Bridal booking not found")
            prev_client_name, prev_phone, prev_advance, prev_type, prev_booking_date = prev_row
        except oracledb.DatabaseError:
            # booking_date column not migrated yet on this DB — fall back gracefully
            await cursor.execute(
                "SELECT client_name, phone, advance_paid, booking_type FROM bridal_bookings WHERE id=:1 FOR UPDATE",
                [booking_id]
            )
            prev_row = await cursor.fetchone()
            if not prev_row:
                raise HTTPException(404, "Bridal booking not found")
            prev_client_name, prev_phone, prev_advance, prev_type = prev_row
        prev_advance = float(prev_advance or 0)
        # Advance not sent by the screen -> keep the saved value (was taken as 0)
        if data.get('advance_paid') in (None, ''):
            data.pop('advance_paid', None)

        allowed = ['client_name','phone','booking_date','wedding_date','venue','travel_address','reference',
                   'package_name','pkg_amount','transport','discount',
                   'advance_paid','status','notes']

        def _build_fields(include_booking_date: bool):
            fields, values = [], []
            for k, v2 in data.items():
                if k == 'booking_date' and not include_booking_date:
                    continue
                if k in allowed:
                    if k in ('wedding_date', 'booking_date') and v2:
                        fields.append(f"{k}=TO_DATE(:{len(values)+1},'YYYY-MM-DD')")
                    else:
                        fields.append(f"{k}=:{len(values)+1}")
                    values.append(v2)
            return fields, values

        fields, values = _build_fields(True)
        if not fields and 'functions' not in data:
            return {"error": "No valid fields"}

        # Replace the Function Schedule + Add-ons if a "functions" list was
        # submitted — full edit support.
        if isinstance(data.get('functions'), list):
            await cursor.execute("DELETE /*+ DISABLE_PARALLEL_DML */ FROM bridal_functions WHERE booking_id=:1", [booking_id])
            for fn in data['functions']:
                fname = (fn.get('function_name') or '').strip()
                if not fname:
                    continue
                fnd = fn.get('fn_date') or None
                try:
                    await cursor.execute(
                        """INSERT /*+ DISABLE_PARALLEL_DML */ INTO bridal_functions
                           (booking_id, function_name, fn_date, fn_time, person_count, person_name,
                            pkg_detail, artist_id, artist_name, addon_item, addon_amount)
                           VALUES (:1,:2,TO_DATE(:3,'YYYY-MM-DD'),:4,:5,:6,:7,:8,:9,:10,:11)""",
                        [booking_id, fname, fnd, fn.get('fn_time') or None,
                         fn.get('person_count') or None, fn.get('person_name') or None,
                         fn.get('pkg_detail') or None, fn.get('artist_id') or None,
                         fn.get('artist_name') or None, fn.get('addon_item') or None,
                         fn.get('addon_amount') or 0]
                    )
                except oracledb.DatabaseError:
                    try:
                        # addon_item/addon_amount not migrated yet on this DB — fall back gracefully
                        await cursor.execute(
                            """INSERT /*+ DISABLE_PARALLEL_DML */ INTO bridal_functions
                               (booking_id, function_name, fn_date, fn_time, person_count, person_name,
                                pkg_detail, artist_id, artist_name)
                               VALUES (:1,:2,TO_DATE(:3,'YYYY-MM-DD'),:4,:5,:6,:7,:8,:9)""",
                            [booking_id, fname, fnd, fn.get('fn_time') or None,
                             fn.get('person_count') or None, fn.get('person_name') or None,
                             fn.get('pkg_detail') or None, fn.get('artist_id') or None,
                             fn.get('artist_name') or None]
                        )
                    except oracledb.DatabaseError:
                        # person_name column not migrated yet either — fall back further
                        await cursor.execute(
                            """INSERT /*+ DISABLE_PARALLEL_DML */ INTO bridal_functions
                               (booking_id, function_name, fn_date, fn_time, person_count, pkg_detail, artist_id, artist_name)
                               VALUES (:1,:2,TO_DATE(:3,'YYYY-MM-DD'),:4,:5,:6,:7,:8)""",
                            [booking_id, fname, fnd, fn.get('fn_time') or None,
                             fn.get('person_count') or None, fn.get('pkg_detail') or None,
                             fn.get('artist_id') or None, fn.get('artist_name') or None]
                        )

        if not fields:
            await db.commit()
            return {"updated": True}

        # Recalculate balance_due — must include add-on amounts the same way
        # create_bridal does.
        pkg = data.get('pkg_amount', 0) or 0
        tr = data.get('transport', 0) or 0
        disc = data.get('discount', 0) or 0
        adv = data['advance_paid'] if 'advance_paid' in data else prev_advance
        addon_total = 0.0
        try:
            await cursor.execute(
                "SELECT NVL(SUM(addon_amount),0) FROM bridal_functions WHERE booking_id=:1",
                [booking_id]
            )
            addon_row = await cursor.fetchone()
            addon_total = float(addon_row[0] or 0) if addon_row else 0.0
        except oracledb.DatabaseError:
            pass  # addon_amount column not migrated yet on this DB — treat as 0
        balance = max(0, float(pkg) + float(tr) + addon_total - float(disc) - float(adv))
        fields.append(f"balance_due=:{len(values)+1}")
        values.append(balance)
        fields.append(f"updated_at=SYSTIMESTAMP")
        values.append(booking_id)
        try:
            await cursor.execute(
                f"UPDATE /*+ DISABLE_PARALLEL_DML */ bridal_bookings SET {','.join(fields)} WHERE id=:{len(values)}",
                values
            )
        except oracledb.DatabaseError:
            # booking_date column not migrated yet on this DB — retry without it
            fields, values = _build_fields(False)
            fields.append(f"balance_due=:{len(values)+1}")
            values.append(balance)
            fields.append(f"updated_at=SYSTIMESTAMP")
            values.append(booking_id)
            await cursor.execute(
                f"UPDATE /*+ DISABLE_PARALLEL_DML */ bridal_bookings SET {','.join(fields)} WHERE id=:{len(values)}",
                values
            )

        # Booking Date changed -> move the advance paid at booking (bill
        # BR-ADV-<id> and its payment row) with it. Adjustment bills (BR-ADJ)
        # keep their own date: they are dated the day the change was made.
        new_bkd = data.get('booking_date')
        prev_bkd_str = str(prev_booking_date)[:10] if prev_booking_date else None
        if new_bkd and new_bkd != prev_bkd_str:
            await cursor.execute(
                """UPDATE /*+ DISABLE_PARALLEL_DML */ daily_entries SET entry_date=TO_DATE(:1,'YYYY-MM-DD')
                   WHERE inv_no=:2""",
                [new_bkd, f"BR-ADV-{booking_id}"]
            )
            await cursor.execute(
                """UPDATE /*+ DISABLE_PARALLEL_DML */ bridal_payments SET payment_date=TO_DATE(:1,'YYYY-MM-DD')
                   WHERE booking_id=:2 AND payment_type='Advance'
                     AND (notes LIKE 'Advance paid at booking%' OR notes='Backfilled from existing booking')""",
                [new_bkd, booking_id]
            )

        # Advance raised or lowered in this edit -> an adjustment bill BR-ADJ
        # for the difference (minus when lowered), dated today (India) so a
        # closed month never changes, paid by the method the screen asked for.
        new_advance = float(adv or 0)
        if new_advance != prev_advance:
            delta = new_advance - prev_advance
            client_name = data.get('client_name') or prev_client_name
            phone = data.get('phone', prev_phone)
            btype = prev_type or 'Bride'
            pay_m = data.get('advance_pay_method') or 'Cash'
            if delta < 0 and pay_m.startswith('Split'):
                # A minus bill's split parts would be counted as money in.
                raise HTTPException(400, "Choose one payment method for an advance that is lowered.")
            entry_date_str = today_ist().strftime('%Y-%m-%d')
            cl_id = await _bridal_client(cursor, client_name, phone)
            await cursor.execute("SELECT seq_inv.NEXTVAL FROM DUAL")
            inv_row = await cursor.fetchone()
            adv_inv = f"BR-ADJ-{inv_row[0]}"
            raised = delta > 0
            await _bridal_bill(cursor, adv_inv, cl_id, f"{client_name} (Bridal Advance - {btype})", phone,
                               entry_date_str, 'Bridal Advance', f"Bridal Advance adjustment (Job: {booking_id})",
                               delta, pay_m,
                               f"Advance {'increased' if raised else 'lowered'} on edit for booking #{booking_id}",
                               int(current_user["id"]))
            await _bridal_payment_row(cursor, booking_id, 'Advance' if raised else 'Advance Reduced', delta, pay_m,
                                      entry_date_str,
                                      'Advance updated via booking edit' if raised else 'Advance lowered via booking edit',
                                      adv_inv, int(current_user["id"]))
        await db.commit()
    except HTTPException:
        await db.rollback()
        raise
    except Exception as e:
        await db.rollback()
        logger.error(f"Bridal edit of booking {booking_id} failed, nothing changed: {e}")
        raise HTTPException(status_code=500, detail="Could not save the changes. Nothing was changed. Please try again.")

    return {"updated": booking_id, "balance_due": balance}

@bridal_router.delete("/{booking_id}")
async def delete_bridal(
    booking_id: int,
    current_user: dict = Depends(require_admin),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    cursor = db.cursor()
    # ONE transaction: the booking's Daily Entry bills (advance BR-ADV, due
    # payments BR-DUE and edit adjustments BR-ADJ), their effects (old points,
    # the client's total spent), its payment-history rows, functions and the
    # booking. If anything fails nothing is deleted.
    try:
        await cursor.execute("SELECT id FROM bridal_bookings WHERE id=:1 FOR UPDATE", [booking_id])
        if not await cursor.fetchone():
            return {"deleted": booking_id}
        # Bills are only linked by text: BR-ADV by inv_no, BR-ADV/BR-ADJ by
        # "(Job: <id>)" in services, BR-DUE by its remarks.
        await cursor.execute(
            """SELECT id, client_id, inv_no, net_total FROM daily_entries
               WHERE inv_no=:1 OR remarks=:2
                  OR (visit_type='Bridal Advance' AND services LIKE :3)""",
            [f"BR-ADV-{booking_id}", f"Bridal due payment for booking #{booking_id}", f"%(Job: {booking_id})%"]
        )
        linked_entries = await cursor.fetchall()
        # Payments saved since Part 3B added to total spent (marked); take
        # exactly those amounts off again.
        await cursor.execute("SELECT notes FROM bridal_payments WHERE booking_id=:1", [booking_id])
        marked = " ".join(r[0] or "" for r in await cursor.fetchall())
        for entry_id, client_id, inv_no, net in linked_entries:
            await _reverse_beauty_points(cursor, client_id, inv_no)   # points from before Part 3B
            if client_id and f"{inv_no} {SPENT_MARK}" in marked:
                await cursor.execute(
                    """UPDATE /*+ DISABLE_PARALLEL_DML */ clients
                       SET total_spent = GREATEST(0, NVL(total_spent,0) - :1), updated_at = SYSTIMESTAMP
                       WHERE id = :2""",
                    [float(net or 0), client_id]
                )
            await cursor.execute("DELETE /*+ DISABLE_PARALLEL_DML */ FROM entry_items WHERE entry_id=:1", [entry_id])
            await cursor.execute("DELETE /*+ DISABLE_PARALLEL_DML */ FROM daily_entries WHERE id=:1", [entry_id])
        await cursor.execute("DELETE /*+ DISABLE_PARALLEL_DML */ FROM bridal_payments WHERE booking_id=:1", [booking_id])
        await cursor.execute("DELETE /*+ DISABLE_PARALLEL_DML */ FROM bridal_functions WHERE booking_id=:1", [booking_id])
        await cursor.execute("DELETE /*+ DISABLE_PARALLEL_DML */ FROM bridal_bookings WHERE id=:1", [booking_id])
        await db.commit()
        return {"deleted": booking_id}
    except Exception as e:
        try:
            await db.rollback()
        except Exception:
            pass
        logger.error(f"Bridal delete of booking {booking_id} failed, nothing deleted: {e}")
        raise HTTPException(status_code=500, detail="Could not delete the booking. Nothing was deleted. Please try again.")

@bridal_router.patch("/{booking_id}/payment")
async def record_advance_payment(
    booking_id: int,
    amount: float,
    pay_method: str = "Cash",
    entry_date: Optional[str] = None,
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """Record an advance/due payment. Reduces balance_due, increases advance_paid,
    and mirrors it into daily_entries so it's counted in revenue reports
    (Today's Revenue, payment split, etc.) the same way the initial advance is."""
    if amount <= 0:
        raise HTTPException(400, "Amount must be positive")
    cursor = db.cursor()
    # The booking's paid figure, its BR-DUE bill, the client's total spent and
    # the payment-history row are saved in ONE transaction: if any part fails
    # nothing is saved and the screen gets an error (a payment could
    # previously raise the paid figure with no bill behind it).
    try:
        await cursor.execute(
            """SELECT advance_paid, balance_due, pkg_amount, transport, discount,
                      client_name, phone, booking_type
               FROM bridal_bookings WHERE id=:1 FOR UPDATE""",
            [booking_id]
        )
        row = await cursor.fetchone()
        if not row:
            raise HTTPException(404, "Booking not found")
        (advance_paid, balance_due, pkg_amount, transport, discount,
         client_name, phone, booking_type) = row
        new_advance = float(advance_paid or 0) + amount
        new_balance = max(0, float(balance_due or 0) - amount)
        # Stays "Active" even once fully paid — being paid early must not make
        # a booking vanish from the notification bell (which only shows Active
        # bookings) days before its actual event. A separate daily job
        # (run_bridal_auto_complete_job) marks it Completed once the event
        # date itself has passed, regardless of payment status.
        new_status = "Active"
        await cursor.execute(
            """UPDATE /*+ DISABLE_PARALLEL_DML */ bridal_bookings
               SET advance_paid=:1, balance_due=:2, status=:3, updated_at=SYSTIMESTAMP
               WHERE id=:4""",
            [new_advance, new_balance, new_status, booking_id]
        )

        # Mirror into daily_entries so this due payment shows up in daily/monthly
        # revenue reports, not just on the bridal booking itself.
        edate = entry_date or today_ist().strftime('%Y-%m-%d')
        cl_id = await _bridal_client(cursor, client_name, phone)
        await cursor.execute("SELECT seq_inv.NEXTVAL FROM DUAL")
        seq_row = await cursor.fetchone()
        inv_no = f"BR-DUE-{seq_row[0]}"
        await _bridal_bill(cursor, inv_no, cl_id, f"{client_name} (Bridal Due - {booking_type or 'Bride'})", phone,
                           edate, 'Bridal Due Payment', f"Due payment for booking #{booking_id}",
                           amount, pay_method, f"Bridal due payment for booking #{booking_id}",
                           int(current_user["id"]))

        # The booking's own payment history, so the invoice can show every
        # payment date (advance + each due payment) separately.
        pay_type = "Final Payment" if new_balance == 0 else "Due Payment"
        await _bridal_payment_row(cursor, booking_id, pay_type, amount, pay_method, edate,
                                  f"Balance after this payment: {new_balance}", inv_no,
                                  int(current_user["id"]))
        await db.commit()
    except HTTPException:
        await db.rollback()
        raise
    except Exception as e:
        await db.rollback()
        logger.error(f"Bridal payment for booking {booking_id} failed, nothing saved: {e}")
        raise HTTPException(status_code=500, detail="Could not record the payment. Nothing was saved. Please try again.")

    return {
        "booking_id": booking_id,
        "amount_paid": amount,
        "new_advance_paid": new_advance,
        "new_balance_due": new_balance,
        "status": new_status
    }


# ════════════════════════════════
# DASHBOARD
# ════════════════════════════════
dash_router = APIRouter(prefix="/dashboard", tags=["dashboard"])


@dash_router.get("", response_model=DashboardStats)
async def get_dashboard(
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    cursor = db.cursor()
    today = today_ist()
    today_str = str(today)

    await cursor.execute(
        "SELECT COALESCE(SUM(net_total),0) FROM daily_entries WHERE entry_date=TO_DATE(:1,'YYYY-MM-DD')",
        [today_str]
    )
    today_rev = float((await cursor.fetchone())[0])

    await cursor.execute(
        "SELECT COUNT(*) FROM appointments WHERE appt_date=TO_DATE(:1,'YYYY-MM-DD')",
        [today_str]
    )
    today_appts = int((await cursor.fetchone())[0])

    await cursor.execute(
        "SELECT COUNT(*) FROM daily_entries WHERE entry_date=TO_DATE(:1,'YYYY-MM-DD') AND visit_type='Walk-in'",
        [today_str]
    )
    today_walkins = int((await cursor.fetchone())[0])

    await cursor.execute("SELECT COUNT(*) FROM bridal_bookings WHERE status='Active'")
    active_bridal = int((await cursor.fetchone())[0])

    await cursor.execute(
        "SELECT COUNT(*) FROM attendance WHERE att_date=TO_DATE(:1,'YYYY-MM-DD') AND is_present=1",
        [today_str]
    )
    staff_present = int((await cursor.fetchone())[0])

    await cursor.execute("SELECT COUNT(*) FROM staff WHERE is_active=1")
    staff_total = int((await cursor.fetchone())[0])

    await cursor.execute(
        "SELECT COUNT(*) FROM daily_entries WHERE entry_date=TO_DATE(:1,'YYYY-MM-DD')",
        [today_str]
    )
    today_entries = int((await cursor.fetchone())[0])

    return DashboardStats(
        today_revenue=today_rev,
        today_appointments=today_appts,
        today_walkins=today_walkins,
        active_bridal=active_bridal,
        staff_present=staff_present,
        staff_total=staff_total,
        today_entries=today_entries,
    )


# ════════════════════════════════
# REVENUE (Admin only)
# ════════════════════════════════
revenue_router = APIRouter(prefix="/revenue", tags=["revenue"])


@revenue_router.get("/stats", response_model=RevenueStats)
async def revenue_stats(
    current_user: dict = Depends(require_admin),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    cursor = db.cursor()
    today_str = str(today_ist())
    month_str = today_ist().strftime("%Y-%m")
    fy_from, fy_to = fy_bounds(fy_start_year())   # "this year" = 1 Apr - 31 Mar

    async def scalar(sql, params=None, multi=False):
        await cursor.execute(sql, params or [])
        row = await cursor.fetchone()
        if multi:
            return row if row else []
        return float(row[0]) if row and row[0] else 0.0

    today = await scalar(
        "SELECT COALESCE(SUM(net_total),0) FROM daily_entries WHERE entry_date=TO_DATE(:1,'YYYY-MM-DD')",
        [today_str]
    )
    month = await scalar(
        "SELECT COALESCE(SUM(net_total),0) FROM daily_entries WHERE TO_CHAR(entry_date,'YYYY-MM')=:1",
        [month_str]
    )
    year = await scalar(
        "SELECT COALESCE(SUM(net_total),0) FROM daily_entries "
        "WHERE entry_date >= TO_DATE(:1,'YYYY-MM-DD') AND entry_date < TO_DATE(:2,'YYYY-MM-DD') + 1",
        [fy_from, fy_to]
    )
    # Cash/UPI/Card totals via the shared payment helper (backend/core/payments.py):
    # UPI includes GPay/UPI and Bank Transfer; split parts count under their own method.
    cash_upi_card = await scalar(
        f"""SELECT SUM({amount_sql('Cash')}) as cash_total,
                   SUM({amount_sql('UPI')}) as upi_total,
                   SUM({amount_sql('Card')}) as card_total
           FROM daily_entries WHERE TO_CHAR(entry_date,'YYYY-MM')=:1""",
        [month_str], multi=True
    )
    cash = float(cash_upi_card[0] or 0) if cash_upi_card else 0
    upi = float(cash_upi_card[1] or 0) if cash_upi_card else 0
    card = float(cash_upi_card[2] or 0) if cash_upi_card else 0
    dues = await scalar("SELECT COALESCE(SUM(balance_due),0) FROM bridal_bookings WHERE balance_due>0 AND status='Active'")

    advance_paid = await scalar(
        "SELECT COALESCE(SUM(advance_paid),0) FROM bridal_bookings WHERE status IN ('Active','Completed')"
    )
    bridal_value = await scalar(
        "SELECT COALESCE(SUM(pkg_amount+transport-discount),0) FROM bridal_bookings WHERE status='Active'"
    )
    return RevenueStats(
        today=today, this_month=month, this_year=year,
        cash_month=cash, upi_month=upi, card_month=card, pending_dues=dues,
        advance_paid_total=advance_paid, bridal_total_value=bridal_value
    )


@revenue_router.get("/daily")
async def revenue_daily(
    entry_date: Optional[date] = Query(None),
    month: Optional[str] = Query(None, description="YYYY-MM format"),
    pay_method: Optional[str] = Query(None),
    current_user: dict = Depends(require_admin),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    cursor = db.cursor()
    sql = """SELECT id, inv_no, entry_date, client_name, services, gross_total,
                    discount, net_total, pay_method, visit_type
             FROM daily_entries WHERE 1=1"""
    params = []
    if entry_date:
        sql += " AND entry_date=TO_DATE(:1,'YYYY-MM-DD')"; params.append(str(entry_date))
    elif month:
        sql += " AND TO_CHAR(entry_date,'YYYY-MM')=:1"; params.append(month)
    if pay_method in METHODS:
        # Cash / UPI / Card: bills paid that way plus split bills with a part in it
        sql += " AND " + filter_sql(pay_method)
    elif pay_method:
        sql += f" AND pay_method=:{len(params)+1}"; params.append(pay_method)
    sql += " ORDER BY entry_date DESC, id DESC"
    await cursor.execute(sql, params)
    rows = await cursor.fetchall()
    cols = [d[0].lower() for d in cursor.description]
    return [dict(zip(cols, r)) for r in rows]


@revenue_router.get("/monthly")
async def revenue_monthly(
    year: Optional[str] = Query(None, description="financial year by its start year: 2026 = 1 Apr 2026 - 31 Mar 2027"),
    current_user: dict = Depends(require_admin),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    cursor = db.cursor()
    # Worked out on each request (India date), not once when the app started.
    fy_from, fy_to = fy_bounds(int(year) if year else fy_start_year())
    # Split-aware cash/upi/card totals — same pattern /revenue/stats already
    # uses. Handles: Cash, UPI/GPay/GPay-UPI, Card, Split|Cash:N|UPI:N|Card:N.
    # Previously only matched the exact words 'Cash'/'UPI'/'Card', so a
    # Split-paid entry's pay_method ("Split|Cash:6500|UPI:3400|Card:0")
    # never matched any of the three and silently contributed ₹0 to all of
    # them here, even though the Net column next to it was already correct.
    await cursor.execute(
        f"""SELECT TO_CHAR(entry_date,'MM') as month_num,
                  COUNT(*) as entries,
                  SUM(gross_total) as gross,
                  SUM(discount) as discounts,
                  SUM(net_total) as net,
                  SUM({amount_sql('Cash')}) as cash,
                  SUM({amount_sql('UPI')}) as upi,
                  SUM({amount_sql('Card')}) as card
           FROM daily_entries
           WHERE entry_date >= TO_DATE(:1,'YYYY-MM-DD') AND entry_date < TO_DATE(:2,'YYYY-MM-DD') + 1
           GROUP BY TO_CHAR(entry_date,'MM')
           ORDER BY MIN(entry_date)""",
        [fy_from, fy_to]
    )
    rows = await cursor.fetchall()
    cols = [d[0].lower() for d in cursor.description]
    return [dict(zip(cols, r)) for r in rows]


@revenue_router.get("/pending-dues")
async def pending_dues(
    current_user: dict = Depends(require_admin),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    cursor = db.cursor()
    await cursor.execute(
        """SELECT id, job_no, booking_type, client_name, phone, wedding_date,
                  pkg_amount, advance_paid, balance_due, status
           FROM bridal_bookings WHERE balance_due > 0 AND status='Active'
           ORDER BY wedding_date"""
    )
    rows = await cursor.fetchall()
    cols = [d[0].lower() for d in cursor.description]
    return [dict(zip(cols, r)) for r in rows]


# ════════════════════════════════
# REPORTS (Admin only)
# ════════════════════════════════
reports_router = APIRouter(prefix="/reports", tags=["reports"])


def _norm_service(name) -> str:
    """Same service written differently ('Hair Cut', 'haircut ') -> one key."""
    return "".join((name or "").lower().split())


@reports_router.get("/summary")
async def reports_summary(
    month: Optional[str] = Query(None, description="YYYY-MM, defaults to this month (India)"),
    current_user: dict = Depends(require_admin),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """Every number of the Reports page for one month. Income = bills only
    (bridal and appointment advances are bills already). The financial-year
    figure runs from 1 April up to the end of the chosen month."""
    cursor = db.cursor()
    month, yr, mo, dim, m_start, m_end = _month_bounds(month)
    fy_from, _fy_to = fy_bounds(fy_start_year(date(yr, mo, 1)))

    async def income(d_from, d_to):
        await cursor.execute(
            f"""SELECT COALESCE(SUM(net_total),0), COUNT(*),
                       COALESCE(SUM({amount_sql('Cash')}),0),
                       COALESCE(SUM({amount_sql('UPI')}),0),
                       COALESCE(SUM({amount_sql('Card')}),0)
                FROM daily_entries
                WHERE entry_date >= TO_DATE(:1,'YYYY-MM-DD') AND entry_date < TO_DATE(:2,'YYYY-MM-DD') + 1""",
            [d_from, d_to])
        tot, n, cash, upi, card = await cursor.fetchone()
        tot, cash, upi, card = float(tot or 0), float(cash or 0), float(upi or 0), float(card or 0)
        # Old bills saved as a bare "Split" with no amounts belong to no
        # method (Part 3A rule); shown on their own line so the parts add up.
        return {"total": tot, "bills": int(n or 0), "cash": cash, "upi": upi, "card": card,
                "unsplit": round(tot - cash - upi - card, 2)}

    inc_month = await income(m_start, m_end)
    inc_fy = await income(fy_from, m_end)

    # Bridal bookings whose event (wedding_date) falls in the month, by status
    await cursor.execute(
        """SELECT NVL(status,'Active'), COUNT(*), COALESCE(SUM(GREATEST(NVL(balance_due,0),0)),0)
           FROM bridal_bookings
           WHERE wedding_date >= TO_DATE(:1,'YYYY-MM-DD') AND wedding_date < TO_DATE(:2,'YYYY-MM-DD') + 1
           GROUP BY NVL(status,'Active')""", [m_start, m_end])
    bridal = {s: {"count": 0, "due": 0.0} for s in ("Active", "Completed", "Cancelled")}
    for st, n, due in await cursor.fetchall():
        b = bridal.setdefault(st, {"count": 0, "due": 0.0})
        b["count"] += int(n or 0); b["due"] += float(due or 0)

    await cursor.execute(
        """SELECT COUNT(DISTINCT client_id) FROM daily_entries
           WHERE client_id IS NOT NULL
             AND entry_date >= TO_DATE(:1,'YYYY-MM-DD') AND entry_date < TO_DATE(:2,'YYYY-MM-DD') + 1""",
        [m_start, m_end])
    clients_month = int((await cursor.fetchone())[0] or 0)
    await cursor.execute(
        """SELECT COUNT(DISTINCT a.staff_id) FROM attendance a JOIN staff s ON s.id=a.staff_id
           WHERE s.is_active=1 AND a.is_present=1
             AND a.att_date >= TO_DATE(:1,'YYYY-MM-DD') AND a.att_date < TO_DATE(:2,'YYYY-MM-DD') + 1""",
        [m_start, m_end])
    staff_worked = int((await cursor.fetchone())[0] or 0)
    await cursor.execute("SELECT COUNT(*) FROM staff WHERE is_active=1")
    staff_count = int((await cursor.fetchone())[0] or 0)

    return {
        "month": month, "fy_from": fy_from, "fy_to": m_end,
        "income_month": inc_month, "income_fy": inc_fy,
        "bridal": bridal,
        "clients_month": clients_month,
        "staff_worked": staff_worked, "staff_count": staff_count,
        # old names, same meaning, for anything still reading them
        "monthly_revenue": inc_month["total"], "total_profit_month": inc_month["total"],
        "yearly_revenue": inc_fy["total"], "total_profit_year": inc_fy["total"],
        "total_entries": inc_month["bills"],
    }


@reports_router.get("/service-revenue")
async def service_revenue(
    month: Optional[str] = Query(None, description="YYYY-MM, defaults to this month (India)"),
    current_user: dict = Depends(require_admin),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """Revenue by service for one month, after the bill's discount (shared
    over the bill's service lines by their price). Names that differ only in
    case or spaces are one service; the two halves of a service split
    between staff (same split_group on one bill) count as one service.
    Lines with no price or a minus price (e.g. 'Less: appointment advance')
    are not services and are left out."""
    cursor = db.cursor()
    month, _yr, _mo, _dim, m_start, m_end = _month_bounds(month)
    await cursor.execute(
        """SELECT de.id, NVL(de.discount,0), ei.id, ei.service_name, NVL(ei.line_total,0), ei.split_group
           FROM entry_items ei JOIN daily_entries de ON de.id = ei.entry_id
           WHERE de.entry_date >= TO_DATE(:1,'YYYY-MM-DD') AND de.entry_date < TO_DATE(:2,'YYYY-MM-DD') + 1
           ORDER BY de.id, ei.id""", [m_start, m_end])
    rows = await cursor.fetchall()
    pos_total = {}
    for eid, _disc, _iid, _name, lt, _g in rows:
        if float(lt) > 0:
            pos_total[eid] = pos_total.get(eid, 0.0) + float(lt)
    out, spellings, seen_groups = {}, {}, set()
    for eid, disc, _iid, name, lt, grp in rows:
        lt = float(lt)
        if lt <= 0 or not (name or "").strip():
            continue
        base = pos_total[eid]
        share = lt * max(0.0, base - float(disc)) / base if base else 0.0
        key = _norm_service(name)
        r = out.setdefault(key, {"service_name": None, "count": 0, "revenue": 0.0, "gross": 0.0})
        r["revenue"] += share; r["gross"] += lt
        if not grp or (eid, grp) not in seen_groups:
            r["count"] += 1
            if grp: seen_groups.add((eid, grp))
        sp = spellings.setdefault(key, {})
        clean = " ".join(name.split())
        sp[clean] = sp.get(clean, 0) + 1
    for key, r in out.items():
        # the spelling used most; on a tie, the first one billed
        r["service_name"] = max(spellings[key].items(), key=lambda kv: kv[1])[0]
        r["revenue"] = round(r["revenue"], 2); r["gross"] = round(r["gross"], 2)
    return sorted(out.values(), key=lambda r: r["revenue"], reverse=True)


@reports_router.get("/clients")
async def report_clients(
    month: Optional[str] = Query(None, description="YYYY-MM, defaults to this month (India)"),
    current_user: dict = Depends(require_admin),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """New vs returning clients and the top 10 clients of a month, from
    bills. New = the client's first bill ever is in this month."""
    cursor = db.cursor()
    month, _yr, _mo, _dim, m_start, m_end = _month_bounds(month)
    await cursor.execute(
        """SELECT m.client_id, m.spent, m.bills, m.visits,
                  (SELECT MIN(p.entry_date) FROM daily_entries p WHERE p.client_id = m.client_id) AS first_bill,
                  c.name, c.phone, m.any_name
           FROM (SELECT client_id, SUM(net_total) AS spent, COUNT(*) AS bills,
                        COUNT(DISTINCT entry_date) AS visits, MAX(client_name) AS any_name
                 FROM daily_entries
                 WHERE client_id IS NOT NULL
                   AND entry_date >= TO_DATE(:1,'YYYY-MM-DD') AND entry_date < TO_DATE(:2,'YYYY-MM-DD') + 1
                 GROUP BY client_id) m
           LEFT JOIN clients c ON c.id = m.client_id""", [m_start, m_end])
    month_start = date.fromisoformat(m_start)
    new = {"clients": 0, "spent": 0.0}
    ret = {"clients": 0, "spent": 0.0}
    rows = []
    for cid, spent, bills, visits, first, name, phone, any_name in await cursor.fetchall():
        first_d = first.date() if hasattr(first, "date") else first
        is_new = first_d is None or first_d >= month_start
        grp = new if is_new else ret
        grp["clients"] += 1; grp["spent"] += float(spent or 0)
        rows.append({"client_id": cid, "name": name or any_name or "", "phone": phone or "",
                     "spent": float(spent or 0), "bills": int(bills or 0), "visits": int(visits or 0),
                     "is_new": is_new})
    rows.sort(key=lambda r: (-r["spent"], r["name"]))
    return {"month": month, "new": new, "returning": ret, "top": rows[:10]}


@reports_router.get("/staff-performance")
async def staff_performance(
    month: Optional[str] = Query(None, description="YYYY-MM, defaults to current month"),
    current_user: dict = Depends(require_admin),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """Same numbers as each staff card's month detail (_month_salary)."""
    cursor = db.cursor()
    month, yr, mo, dim, m_start, m_end = _month_bounds(month)
    await cursor.execute(
        """SELECT id, name, role, base_salary, device_user_id, NVL(salary_type,'commission')
           FROM staff WHERE is_active=1""")
    staff_rows = await cursor.fetchall()
    att, svcs, day_off_set = await _load_month_data(cursor, m_start, m_end)
    hist = await _pay_histories(cursor)
    result = []
    for sid, name, role, base, dev, stype in staff_rows:
        info = _pay_values_for_month({"id": sid, "name": name, "role": role, "base_salary": base or 0,
                                      "device_user_id": dev, "salary_type": stype}, hist.get(sid), month)
        _d, sm = _month_salary(info, yr, mo, dim, att.get(sid, {}), svcs.get(sid, []), day_off_set)
        result.append({
            "id": sid, "name": name, "role": role, "base_salary": info["base_salary"], "salary_type": info["salary_type"],
            "present_days": sm["present_days"], "half_day_count": sm["half_day_count"],
            "morning_duty_count": sm["morning_duty_count"], "services_count": sm["services_count"],
            "monthly_revenue": sm["monthly_revenue"], "commission_pct": sm["commission_pct"],
            "commission_amt": sm["commission_amt"], "base_earned": sm["base_earned"],
            "morning_duty_pay": sm["morning_duty_pay"], "timing_net": sm["timing_net"],
            "total_salary": sm["total_salary"],
            "month": month, "days_in_month": dim, "day_off_count": sm["day_off_count"],
        })
    result.sort(key=lambda r: r["monthly_revenue"], reverse=True)
    return result


# ════════════════════════════════
# SALARY
# ════════════════════════════════
salary_router = APIRouter(prefix="/salary", tags=["salary"])


@salary_router.post("/pay")
async def record_salary_payment(
    data: SalaryPaymentCreate,
    current_user: dict = Depends(require_admin),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """Owner rule: one salary payment per staff member and month. The staff
    row is locked first, so two clicks at the same moment can't both pass."""
    import calendar
    if not data.total_paid or data.total_paid <= 0:
        raise HTTPException(status_code=400, detail="Enter the amount paid")
    cursor = db.cursor()
    try:
        await cursor.execute("SELECT id FROM staff WHERE id=:1 FOR UPDATE", [data.staff_id])
        if not await cursor.fetchone():
            raise HTTPException(status_code=404, detail="Staff not found")
        await cursor.execute(
            "SELECT COUNT(*) FROM salary_payments WHERE staff_id=:1 AND pay_month=:2",
            [data.staff_id, data.pay_month])
        if (await cursor.fetchone())[0]:
            raise HTTPException(
                status_code=400,
                detail=f"Salary for {calendar.month_name[int(data.pay_month[5:7])]} is already paid")
        await cursor.execute(
            """INSERT /*+ DISABLE_PARALLEL_DML */ INTO salary_payments
                   (staff_id, pay_month, base_amount, commission, total_paid, notes, created_by)
               VALUES (:1,:2,:3,:4,:5,:6,:7)""",
            [data.staff_id, data.pay_month, data.base_amount, data.commission,
             data.total_paid, data.notes, int(current_user["id"])]
        )
        await cursor.execute(
            "UPDATE /*+ DISABLE_PARALLEL_DML */ staff SET paid_salary=paid_salary+:1 WHERE id=:2",
            [data.total_paid, data.staff_id]
        )
        await db.commit()
    except HTTPException:
        await db.rollback(); raise
    except Exception as e:
        await db.rollback()
        logger.error(f"Salary payment for staff {data.staff_id} failed, nothing saved: {e}")
        raise HTTPException(status_code=500, detail="Could not save the salary payment. Nothing was saved. Please try again.")
    return {"message": "Salary recorded", "staff_id": data.staff_id, "amount": data.total_paid}


@salary_router.delete("/pay")
async def undo_salary_payment(
    staff_id: int = Query(...),
    pay_month: str = Query(..., pattern=r"^\d{4}-\d{2}$"),
    current_user: dict = Depends(require_admin),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """Owner only: remove a month's salary payment that was a mistake, so it
    can be paid again. One transaction."""
    import calendar
    cursor = db.cursor()
    try:
        await cursor.execute("SELECT id FROM staff WHERE id=:1 FOR UPDATE", [staff_id])
        if not await cursor.fetchone():
            raise HTTPException(status_code=404, detail="Staff not found")
        await cursor.execute(
            "SELECT NVL(SUM(total_paid),0), COUNT(*) FROM salary_payments WHERE staff_id=:1 AND pay_month=:2",
            [staff_id, pay_month])
        amt, n = await cursor.fetchone()
        if not n:
            raise HTTPException(
                status_code=400,
                detail=f"No salary payment for {calendar.month_name[int(pay_month[5:7])]} to remove")
        await cursor.execute(
            "DELETE /*+ DISABLE_PARALLEL_DML */ FROM salary_payments WHERE staff_id=:1 AND pay_month=:2",
            [staff_id, pay_month])
        await cursor.execute(
            "UPDATE /*+ DISABLE_PARALLEL_DML */ staff SET paid_salary=GREATEST(0, NVL(paid_salary,0)-:1) WHERE id=:2",
            [float(amt or 0), staff_id])
        await db.commit()
    except HTTPException:
        await db.rollback(); raise
    except Exception as e:
        await db.rollback()
        logger.error(f"Undo salary payment for staff {staff_id} {pay_month} failed, nothing changed: {e}")
        raise HTTPException(status_code=500, detail="Could not remove the payment. Nothing was changed. Please try again.")
    return {"removed": float(amt or 0), "staff_id": staff_id, "pay_month": pay_month}


# ════════════════════════════════
# SERVICES CATALOG
# ════════════════════════════════
svc_router = APIRouter(prefix="/services", tags=["services"])


@svc_router.get("")
async def list_services(
    category: Optional[str] = Query(None),
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    cursor = db.cursor()
    sql = "SELECT id, category, name, base_price, sort_order FROM service_catalog WHERE is_active=1"
    params = []
    if category:
        sql += " AND category=:1"; params.append(category)
    sql += " ORDER BY category, sort_order"
    await cursor.execute(sql, params)
    rows = await cursor.fetchall()
    cols = [d[0].lower() for d in cursor.description]
    return [dict(zip(cols, r)) for r in rows]


# ════════════════════════════════════════════════
# MEMBERSHIP NOTIFICATIONS (Dashboard)
# ════════════════════════════════════════════════

@dash_router.get("/membership-expiry")
async def membership_expiry_alerts(
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    cursor = db.cursor()
    await cursor.execute(
        """SELECT c.name, c.phone, m.membership_id, m.status,
                  TO_CHAR(m.expiry_date,'YYYY-MM-DD') as expiry_date,
                  ROUND(m.expiry_date - :now_ist) as days_remaining,
                  c.id as client_id, m.id as mem_id,
                  m.beauty_points
           FROM memberships m
           JOIN clients c ON c.id=m.client_id
           WHERE m.status='Active'
             AND m.expiry_date <= :now_ist + 15
           ORDER BY m.expiry_date ASC""",
        {"now_ist": now_ist()}
    )
    rows = await cursor.fetchall()
    cols = [d[0].lower() for d in cursor.description]
    return [dict(zip(cols, r)) for r in rows]


@dash_router.get("/membership-inactivity")
async def membership_inactivity_alerts(
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """
    Exclusive members must visit at least once every 2 months (60 days) or
    their membership is automatically discontinued and they revert to a
    Regular client. Warns 15 days before that deadline.

    Read-only: the discontinuing itself runs once a night in the scheduler
    (run_membership_inactivity_job, 00:30 India time) with the same rule. It
    used to happen here, on every app open. "discontinued" now lists the
    members that job stopped in the last 24 hours (it stamps updated_at), so
    the screen can still show its one-time notice.
    """
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz
    cursor = db.cursor()
    # updated_at is stamped by the database's UTC clock, so compare in UTC.
    since_utc = (_dt.now(_tz.utc) - _td(days=1)).replace(tzinfo=None)
    await cursor.execute(
        """SELECT m.id, c.id, c.name
           FROM memberships m
           JOIN clients c ON c.id = m.client_id
           WHERE m.status = 'Discontinued'
             AND m.notes LIKE '%[Auto-discontinued: no visit in 2 months]%'
             AND m.updated_at >= :since_utc
           ORDER BY m.id""",
        {"since_utc": since_utc}
    )
    discontinued = [{"client_id": cid, "name": name, "membership_db_id": mid}
                    for mid, cid, name in await cursor.fetchall()]

    # Warn about still-Active members approaching the 60-day deadline. Uses
    # the same GREATEST(last_visit, start_date, updated_at) baseline as the
    # auto-discontinue check above — otherwise a just-reactivated member
    # would still show an (incorrect, already-passed) deadline computed
    # from their old stale last_visit instead of the fresh reactivation.
    await cursor.execute(
        """SELECT c.name, c.phone, m.membership_id, c.id as client_id,
                  TO_CHAR(GREATEST(NVL(c.last_visit, m.start_date), m.start_date, m.updated_at),'YYYY-MM-DD') as last_visit,
                  TO_CHAR(GREATEST(NVL(c.last_visit, m.start_date), m.start_date, m.updated_at) + 60 + NVL(m.grace_days,0),'YYYY-MM-DD') as visit_deadline,
                  ROUND(GREATEST(NVL(c.last_visit, m.start_date), m.start_date, m.updated_at) + 60 + NVL(m.grace_days,0) - :now_ist) as days_left
           FROM memberships m
           JOIN clients c ON c.id = m.client_id
           WHERE m.status = 'Active'
             AND GREATEST(NVL(c.last_visit, m.start_date), m.start_date, m.updated_at) <= :now_ist - 45
           ORDER BY days_left ASC""",
        {"now_ist": now_ist()}
    )
    rows = await cursor.fetchall()
    cols = [d[0].lower() for d in cursor.description]
    warnings = [dict(zip(cols, r)) for r in rows]

    return {"discontinued": discontinued, "warnings": warnings}


# ════════════════════════════════════════════════
# INQUIRY ROUTER
# ════════════════════════════════════════════════

inquiry_router = APIRouter(prefix="/inquiries", tags=["inquiries"])

def _inq_text(data: dict, key: str) -> str:
    return str(data.get(key) or "").strip()


def _inq_day(value, what: str):
    """'' / None -> None, else a YYYY-MM-DD string (400 if it isn't one)."""
    if value in (None, ""):
        return None
    try:
        return date.fromisoformat(str(value)[:10]).isoformat()
    except ValueError:
        raise HTTPException(400, f"{what} must be a date (YYYY-MM-DD)")


def _inq_with_meta(row: dict, meta: Optional[dict]) -> dict:
    m = meta or inq_meta.empty_meta()
    row.update({"follow_up": m.get("follow_up"), "last_contacted": m.get("last_contacted"),
                "history": m.get("history") or [], "lost_reason": m.get("lost_reason"),
                "converted_to": m.get("converted_to")})
    return row


@inquiry_router.get("")
async def list_inquiries(
    search: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """All inquiries (Converted ones too: the screen hides them unless the
    'Converted' filter is chosen, and still counts them), each with its
    follow-up date, last contacted date, history, reason and booking link."""
    cursor = db.cursor()
    sql = """SELECT id, name, phone, service, event_date, budget, source,
                    status, notes, created_at
             FROM inquiries WHERE 1=1"""
    params = []
    if search:
        sql += " AND (LOWER(name) LIKE :1 OR phone LIKE :2)"
        params += [f"%{search.lower()}%", f"%{search}%"]
    if status:
        sql += f" AND status=:{len(params)+1}"
        params.append(status)
    sql += " ORDER BY created_at DESC"
    await cursor.execute(sql, params)
    rows = await cursor.fetchall()
    cols = [d[0].lower() for d in cursor.description]
    metas = await inq_meta.all_meta(cursor)
    return [_inq_with_meta(dict(zip(cols, r)), metas.get(r[0])) for r in rows]


@inquiry_router.get("/follow-ups")
async def inquiry_follow_ups(
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """Open inquiries (New / Followed Up) whose follow-up date is today or
    already past (India date), oldest first."""
    cursor = db.cursor()
    today = today_ist().isoformat()
    metas = await inq_meta.all_meta(cursor)
    due = {iid: m for iid, m in metas.items() if m.get("follow_up") and m["follow_up"] <= today}
    if not due:
        return []
    await cursor.execute(
        """SELECT id, name, phone, service, event_date, status, created_at
           FROM inquiries WHERE status IN ('New','Followed Up')""")
    cols = [d[0].lower() for d in cursor.description]
    out = []
    for r in await cursor.fetchall():
        if r[0] in due:
            row = _inq_with_meta(dict(zip(cols, r)), due[r[0]])
            row["overdue"] = row["follow_up"] < today
            out.append(row)
    out.sort(key=lambda x: (x["follow_up"], x["id"]))
    return out


@inquiry_router.post("")
async def create_inquiry(
    data: dict,
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    name, phone = _inq_text(data, 'name'), _inq_text(data, 'phone')
    if not name:
        raise HTTPException(400, "Enter the client's name")
    if not phone:
        raise HTTPException(400, "Enter the phone number")
    follow_up = _inq_day(data.get('follow_up'), "Follow-up date")
    cursor = db.cursor()
    try:
        await cursor.execute(
            """INSERT /*+ DISABLE_PARALLEL_DML */ INTO inquiries (name, phone, service, event_date, budget, source, status, notes)
               VALUES (:1, :2, :3, TO_DATE(:4,'YYYY-MM-DD'), :5, :6, :7, :8)
               RETURNING id INTO :9""",
            [name, phone, data.get('service'),
             data.get('date') or None, data.get('budget') or 0,
             data.get('source','Walk-in'), data.get('status','New'), data.get('notes'),
             cursor.var(oracledb.NUMBER)]
        )
        new_id = int(cursor.bindvars[-1].getvalue()[0])
        if follow_up:
            meta = inq_meta.empty_meta(); meta["follow_up"] = follow_up
            await inq_meta.put_meta(cursor, new_id, meta, int(current_user["id"]))
        await db.commit()
    except HTTPException:
        await db.rollback(); raise
    except Exception as e:
        await db.rollback()
        logger.error(f"Inquiry save failed, nothing saved: {e}")
        raise HTTPException(500, "Could not save the inquiry. Nothing was saved. Please try again.")
    return {"created": True, "id": new_id}

@inquiry_router.put("/{inquiry_id}")
async def update_inquiry(
    inquiry_id: int,
    data: dict,
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """Inquiry columns as before, plus follow_up (date or '' to clear) and
    lost_reason (when marked Not Interested), kept in its system_config row."""
    cursor = db.cursor()
    for k in ('name', 'phone'):
        if k in data and not _inq_text(data, k):
            raise HTTPException(400, "Enter the client's name" if k == 'name' else "Enter the phone number")
    if data.get('status') == 'Not Interested' and data.get('lost_reason') not in inq_meta.LOST_REASONS:
        raise HTTPException(400, "Choose why: " + ", ".join(inq_meta.LOST_REASONS))
    fields, values = [], []
    allowed = ['name','phone','service','budget','source','status','notes']
    for k, v2 in data.items():
        if k in allowed:
            if k in ('name', 'phone'):
                v2 = _inq_text(data, k)
            fields.append(f"{k}=:{len(values)+1}")
            values.append(v2)
    if data.get('date'):
        fields.append(f"event_date=TO_DATE(:{len(values)+1},'YYYY-MM-DD')")
        values.append(data['date'])
    meta_change = 'follow_up' in data or data.get('status') == 'Not Interested'
    if not fields and not meta_change:
        return {"error": "No valid fields"}
    follow_up = _inq_day(data.get('follow_up'), "Follow-up date") if 'follow_up' in data else None
    try:
        await cursor.execute("SELECT id FROM inquiries WHERE id=:1 FOR UPDATE", [inquiry_id])
        if not await cursor.fetchone():
            raise HTTPException(404, "Inquiry not found")
        if fields:
            values.append(inquiry_id)
            await cursor.execute(
                f"UPDATE /*+ DISABLE_PARALLEL_DML */ inquiries SET {','.join(fields)},updated_at=SYSTIMESTAMP WHERE id=:{len(values)}",
                values
            )
        if meta_change:
            meta = await inq_meta.get_meta(cursor, inquiry_id)
            if 'follow_up' in data:
                meta["follow_up"] = follow_up
            if data.get('status') == 'Not Interested':
                meta["lost_reason"] = data['lost_reason']
                inq_meta.add_history(meta, f"Not interested: {data['lost_reason']}", contact=False)
            await inq_meta.put_meta(cursor, inquiry_id, meta, int(current_user["id"]))
        await db.commit()
    except HTTPException:
        await db.rollback(); raise
    except Exception as e:
        await db.rollback()
        logger.error(f"Inquiry {inquiry_id} update failed, nothing changed: {e}")
        raise HTTPException(500, "Could not update the inquiry. Nothing was changed. Please try again.")
    return {"updated": inquiry_id}


@inquiry_router.post("/{inquiry_id}/convert")
async def convert_inquiry(
    inquiry_id: int,
    data: dict,
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """'Convert to booking': called by the screen only AFTER the Bridal
    booking / Appointment opened from this inquiry was saved. Marks it
    Converted and links it ({type, ref}). Already converted -> unchanged."""
    kind = data.get('type')
    ref = str(data.get('ref') or '').strip()
    if kind not in ('Bridal', 'Appointment', 'Bill') or not ref:
        raise HTTPException(400, "Booking type and number are needed")
    cursor = db.cursor()
    try:
        await cursor.execute("SELECT status, created_at FROM inquiries WHERE id=:1 FOR UPDATE", [inquiry_id])
        row = await cursor.fetchone()
        if not row:
            raise HTTPException(404, "Inquiry not found")
        if row[0] == 'Converted':
            await db.rollback()
            return {"id": inquiry_id, "already": True,
                    "converted_to": (await inq_meta.get_meta(cursor, inquiry_id)).get("converted_to")}
        note = await inq_meta.mark_converted(cursor, inquiry_id, kind, ref, int(current_user["id"]), row[1])
        await db.commit()
        return note
    except HTTPException:
        await db.rollback(); raise
    except Exception as e:
        await db.rollback()
        logger.error(f"Inquiry {inquiry_id} convert failed, nothing changed: {e}")
        raise HTTPException(500, "Could not mark the inquiry Converted. Please try again.")


@inquiry_router.delete("/{inquiry_id}")
async def delete_inquiry(
    inquiry_id: int,
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    cursor = db.cursor()
    try:
        await cursor.execute("DELETE /*+ DISABLE_PARALLEL_DML */ FROM inquiries WHERE id=:1", [inquiry_id])
        await inq_meta.delete_meta(cursor, inquiry_id)
        await db.commit()
    except Exception as e:
        await db.rollback()
        logger.error(f"Inquiry {inquiry_id} delete failed, nothing deleted: {e}")
        raise HTTPException(500, "Could not delete the inquiry. Please try again.")
    return {"deleted": inquiry_id}


async def _inq_contacted(db, inquiry_id: int, text: str, user_id) -> None:
    """Last contacted + history line after a WhatsApp went out. Never fails
    the send (the message is already gone)."""
    cursor = db.cursor()
    try:
        meta = await inq_meta.get_meta(cursor, inquiry_id)
        inq_meta.add_history(meta, text)
        await inq_meta.put_meta(cursor, inquiry_id, meta, user_id)
        await db.commit()
    except Exception as e:
        try: await db.rollback()
        except Exception: pass
        logger.error(f"Inquiry {inquiry_id}: could not note '{text}': {e}")


@inquiry_router.post("/{inquiry_id}/whatsapp")
async def send_inquiry_whatsapp(
    inquiry_id: int,
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """Manual WhatsApp button in the Inquiry section — sends the
    inquiry_response template (name + service(s) inquired about). Real API
    send, not the wa.me hand-off the button used before. Manual-only, no
    auto-send on inquiry save, per your answer to the open question."""
    cursor = db.cursor()
    await cursor.execute("SELECT name, phone, service FROM inquiries WHERE id=:1", [inquiry_id])
    row = await cursor.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Inquiry not found")
    name, phone, service = row
    if not phone:
        raise HTTPException(status_code=400, detail="No phone number for this inquiry")
    result = await send_whatsapp_template(
        db, phone, "inquiry", [name, service or "our services"],
        ref_id=inquiry_id, user_name=name,
    )
    if result.get("success"):
        await _inq_contacted(db, inquiry_id, "WhatsApp sent", int(current_user["id"]))
    return result


# ── Service booklet (template #9: inquiry_response_with_booklet) ───────────
# One fixed PDF, admin-uploadable/replaceable from the app — not generated
# per-record like the invoices, so no per-record signed token needed.
_BOOKLET_FILENAME = "service_booklet.pdf"  # on-disk storage name only
_BOOKLET_DISPLAY_FILENAME = "Saundarya Makeup Packages.pdf"  # shown to the recipient in WhatsApp


def _booklet_path() -> str:
    return os.path.join(settings.UPLOAD_DIR, _BOOKLET_FILENAME)


@inquiry_router.post("/booklet")
async def upload_service_booklet(
    file: UploadFile = File(...),
    current_user: dict = Depends(require_admin),
):
    """Admin-only — uploads/replaces the service booklet PDF sent by the
    'Send Booklet' button. Whatever's uploaded here is what every future
    'Send Booklet' click sends, until replaced again."""
    if not (file.content_type == "application/pdf" or (file.filename or "").lower().endswith(".pdf")):
        raise HTTPException(status_code=400, detail="Only PDF files are accepted")
    os.makedirs(settings.UPLOAD_DIR, exist_ok=True)
    contents = await file.read()
    with open(_booklet_path(), "wb") as f:
        f.write(contents)
    return {"uploaded": True, "size": len(contents)}


@inquiry_router.get("/booklet/public")
async def get_service_booklet_public():
    """Public download for AiSensy to fetch and attach as a WhatsApp
    document. No signed token like the invoice PDFs — this is the same
    fixed marketing PDF for every inquiry, not personal/financial data, so
    there's nothing per-record to protect."""
    path = _booklet_path()
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail="No service booklet uploaded yet")
    return FileResponse(path, media_type="application/pdf", filename=_BOOKLET_FILENAME)


@inquiry_router.post("/{inquiry_id}/whatsapp/booklet")
async def send_inquiry_booklet_whatsapp(
    inquiry_id: int,
    request: Request,
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """Manual 'Send Booklet' button — sends the uploaded booklet as a real
    attached WhatsApp document via inquiry_response_with_booklet. Requires
    the site to be reachable over HTTPS for AiSensy to fetch the PDF;
    code-complete now, actual delivery to be confirmed once HTTPS is live."""
    if not os.path.exists(_booklet_path()):
        raise HTTPException(status_code=400, detail="No service booklet uploaded yet — upload one first")
    cursor = db.cursor()
    await cursor.execute("SELECT name, phone, service FROM inquiries WHERE id=:1", [inquiry_id])
    row = await cursor.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Inquiry not found")
    name, phone, service = row
    if not phone:
        raise HTTPException(status_code=400, detail="No phone number for this inquiry")
    doc_url = f"{str(request.base_url).rstrip('/')}/api/v1/inquiries/booklet/public"
    result = await send_whatsapp_template(
        db, phone, "inquiry_pdf", [name, service or "our services"],
        media_url=doc_url, media_filename=_BOOKLET_DISPLAY_FILENAME,
        ref_id=inquiry_id, user_name=name,
    )
    if result.get("success"):
        await _inq_contacted(db, inquiry_id, "Booklet sent", int(current_user["id"]))
    return result