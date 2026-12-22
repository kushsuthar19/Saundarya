"""Daily entries (bills/invoices) endpoints."""
import hashlib
import hmac
import logging
from datetime import date
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse, Response
import oracledb
import io

from backend.core.config import settings
from backend.core.database import get_db
from backend.core.security import get_current_user
from backend.schemas.schemas import DailyEntryCreate, DailyEntryOut
from backend.services.pdf_service import generate_daily_invoice, generate_daily_batch_pdf
from backend.services.whatsapp_service import send_whatsapp_message, build_daily_invoice_message, send_whatsapp_template

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/entries", tags=["entries"])


def _entry_pdf_token(entry_id: int) -> str:
    """Same pattern as bridal's _bridal_pdf_token in main_routers.py —
    deterministic signed token so the invoice PDF can be fetched without
    login (AiSensy needs a public URL to attach as a document), derived
    from SECRET_KEY so it can't be forged and needs no DB storage."""
    return hmac.new(
        settings.SECRET_KEY.encode(),
        f"entry-pdf-{entry_id}".encode(),
        hashlib.sha256
    ).hexdigest()[:24]


async def _get_next_inv_no(cursor) -> str:
    await cursor.execute("SELECT seq_inv.NEXTVAL FROM DUAL")
    row = await cursor.fetchone()
    return f"INV-{row[0]}"


def _wa_services_list(items) -> str:
    """Service names for the client-facing WhatsApp message, collapsing
    only the rows that came from the same "Split between staff" action
    (tracked by split_group) into one name — NOT any two rows that merely
    happen to share a service name. Two separate, unrelated services
    billed under the same name (e.g. two different Threading charges)
    still both show, since neither has a split_group linking them. The
    internal services column/list view is untouched — this is only for
    the WhatsApp text."""
    seen_groups = set()
    names = []
    for it in items:
        name = it.service_name if hasattr(it, "service_name") else it.get("service_name", "")
        group = it.split_group if hasattr(it, "split_group") else it.get("split_group")
        if not name:
            continue
        if group:
            if group in seen_groups:
                continue
            seen_groups.add(group)
        names.append(name)
    return ", ".join(names)


async def _get_entry_with_items(entry_id: int, cursor) -> dict:
    await cursor.execute(
        """SELECT id, inv_no, client_id, client_name, phone, entry_date, visit_type,
                  services, gross_total, discount, net_total, pay_method,
                  next_visit, remarks, wa_sent, created_at
           FROM daily_entries WHERE id = :1""",
        [entry_id]
    )
    row = await cursor.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Entry not found")
    cols = [d[0].lower() for d in cursor.description]
    entry = dict(zip(cols, row))
    # Get items
    await cursor.execute(
        """SELECT id, service_name, price, qty, staff_id, staff_name, line_total, split_group
           FROM entry_items WHERE entry_id = :1 ORDER BY id""",
        [entry_id]
    )
    items = await cursor.fetchall()
    item_cols = [d[0].lower() for d in cursor.description]
    entry["items"] = [dict(zip(item_cols, r)) for r in items]
    return entry


@router.get("", response_model=List[DailyEntryOut])
async def list_entries(
    entry_date: Optional[date] = Query(None),
    from_date: Optional[date] = Query(None),
    to_date: Optional[date] = Query(None),
    pay_method: Optional[str] = Query(None),
    visit_type: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    phone: Optional[str] = Query(None),
    skip: int = Query(0, ge=0),
    limit: int = Query(100, le=500),
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    cursor = db.cursor()
    sql = """SELECT id, inv_no, client_id, client_name, phone, entry_date, visit_type,
                    services, gross_total, discount, net_total, pay_method,
                    next_visit, remarks, wa_sent, created_at
             FROM daily_entries WHERE 1=1"""
    params = []
    def P():
        return f":{len(params)+1}"
    if entry_date:
        sql += f" AND entry_date = TO_DATE({P()},'YYYY-MM-DD')"
        params.append(str(entry_date))
    if from_date:
        sql += f" AND entry_date >= TO_DATE({P()},'YYYY-MM-DD')"
        params.append(str(from_date))
    if to_date:
        sql += f" AND entry_date <= TO_DATE({P()},'YYYY-MM-DD')"
        params.append(str(to_date))
    if pay_method:
        sql += f" AND pay_method = {P()}"
        params.append(pay_method)
    if visit_type:
        sql += f" AND visit_type = {P()}"
        params.append(visit_type)
    if search:
        sql += f" AND (UPPER(client_name) LIKE {P()} OR inv_no LIKE {P()})"
        params += [f"%{search.upper()}%", f"%{search}%"]
    if phone:
        sql += f" AND phone = {P()}"
        params.append(phone)
    sql += f" ORDER BY entry_date DESC, id DESC OFFSET {P()} ROWS FETCH NEXT {P()} ROWS ONLY"
    params += [skip, limit]
    await cursor.execute(sql, params)
    rows = await cursor.fetchall()
    cols = [d[0].lower() for d in cursor.description]
    entries = [dict(zip(cols, r)) for r in rows]
    # Service lines for all listed bills in one query (was one query per
    # bill: up to 501 round trips for a full page).
    items_by_entry = {e["id"]: [] for e in entries}
    ids = list(items_by_entry)
    for start in range(0, len(ids), 500):   # Oracle allows 1000 items per IN list
        chunk = ids[start:start + 500]
        binds = ",".join(f":{i + 1}" for i in range(len(chunk)))
        await cursor.execute(
            f"""SELECT entry_id, id, service_name, price, qty, staff_id, staff_name, line_total, split_group
                FROM entry_items WHERE entry_id IN ({binds}) ORDER BY entry_id, id""",
            chunk
        )
        ic = [d[0].lower() for d in cursor.description]
        for ir in await cursor.fetchall():
            item = dict(zip(ic, ir))
            items_by_entry[item.pop("entry_id")].append(item)
    for e in entries:
        e["items"] = items_by_entry[e["id"]]
    return entries


@router.post("", response_model=DailyEntryOut, status_code=201)
async def create_entry(
    data: DailyEntryCreate,
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    cursor =  db.cursor()
    inv_no = await _get_next_inv_no(cursor)

    # Calculate totals
    gross = sum(item.price * item.qty for item in data.items)
    net = max(0, gross - data.discount)
    services_str = ", ".join(
        f"{item.service_name}{f' ×{item.qty}' if item.qty > 1 else ''}"
        for item in data.items
    )

    # Find or create client. Match on the last 10 digits only (not an exact
    # string match) so "+91 98765 43210", "9876543210" and "98765-43210" all
    # resolve to the SAME client — otherwise a formatting difference from a
    # prior visit silently creates a duplicate "New" client record and the
    # real one's Regular/Exclusive status + visit history never gets credited.
    client_id = None
    if data.phone:
        await cursor.execute(
            """SELECT id FROM clients WHERE SUBSTR(REGEXP_REPLACE(phone,'[^0-9]',''),-10) =
                                             SUBSTR(REGEXP_REPLACE(:1,'[^0-9]',''),-10)""",
            [data.phone]
        )
        row = await cursor.fetchone()
        if row:
            client_id = row[0]
    if not client_id:
        await cursor.execute(
            "SELECT id FROM clients WHERE UPPER(name) = :1 AND phone IS NULL",
            [data.client_name.upper()]
        )
        row = await cursor.fetchone()
        if row:
            client_id = row[0]
    if not client_id:
        # Auto-create client
        await cursor.execute(
            """INSERT INTO clients (name, phone, source, client_type, visit_count, total_spent)
               VALUES (:1,:2,'Daily Entry','New',0,0)
               RETURNING id INTO :3""",
            [data.client_name, data.phone, cursor.var(oracledb.NUMBER)]
        )
        cid_var = cursor.bindvars[-1]
        cid_val = cid_var.getvalue()
        client_id = int(cid_val[0] if isinstance(cid_val, list) else cid_val)

    # Check if this is a NEW day visit (different from last_visit date)
    # This determines New→Regular promotion (only after 2nd DIFFERENT day)
    is_new_day_visit = True
    last_v_str = None
    try:
        await cursor.execute(
            "SELECT TO_CHAR(last_visit,'YYYY-MM-DD'), NVL(visit_count,0), NVL(client_type,'New') FROM clients WHERE id=:1",
            [client_id]
        )
        cv_row = await cursor.fetchone()
        if cv_row:
            last_v_str, cur_visit_count, cur_type = cv_row
            today_str = str(data.entry_date)
            # Same day = not a new visit (e.g. 2 entries on same day)
            if last_v_str and last_v_str == today_str:
                is_new_day_visit = False
    except Exception:
        pass

    # A grace period (extra days added past the normal 60-day revisit
    # deadline) only ever covers ONE cycle — once the client genuinely
    # visits on a newer date than their last recorded one, the next
    # deadline is simply last_visit+60 again, same as any normal visit,
    # so any leftover grace_days must not silently carry into that next
    # cycle too.
    try:
        if is_new_day_visit and (not last_v_str or str(data.entry_date) > last_v_str):
            await cursor.execute(
                """UPDATE memberships SET grace_days=0
                   WHERE client_id=:1 AND status='Active' AND NVL(grace_days,0)!=0""",
                [client_id]
            )
    except Exception:
        pass

    # Update client stats
    try:
        if is_new_day_visit:
            # last_visit only ever moves FORWARD to a more recent date, never
            # backward — a backdated entry (e.g. a membership-fee entry auto-
            # created with an old date) must not overwrite a genuinely more
            # recent real visit with an older one.
            await cursor.execute(
                """UPDATE clients
                   SET visits = NVL(visits,0) + 1,
                       total_spent = NVL(total_spent,0) + :1,
                       visit_count = NVL(visit_count,0) + 1,
                       last_visit = GREATEST(NVL(last_visit, TO_DATE(:2,'YYYY-MM-DD')), TO_DATE(:3,'YYYY-MM-DD')),
                       client_type = CASE
                           WHEN NVL(client_type,'New') = 'Exclusive' THEN 'Exclusive'
                           WHEN NVL(visit_count,0) >= 1 THEN 'Regular'
                           ELSE 'New'
                       END,
                       updated_at = SYSTIMESTAMP
                   WHERE id = :4""",
                [net, str(data.entry_date), str(data.entry_date), client_id]
            )
        else:
            # Same day revisit — only update total_spent, not visit count
            await cursor.execute(
                """UPDATE clients
                   SET total_spent = NVL(total_spent,0) + :1,
                       updated_at = SYSTIMESTAMP
                   WHERE id = :2""",
                [net, client_id]
            )
    except Exception as e:
        # Fallback
        try:
            await cursor.execute(
                "UPDATE clients SET visits=NVL(visits,0)+1, total_spent=NVL(total_spent,0)+:1, updated_at=SYSTIMESTAMP WHERE id=:2",
                [net, client_id]
            )
        except Exception:
            pass

    # Auto-add beauty points if Exclusive member (₹100 = 1 point).
    # The membership enrollment fee itself never earns points — only the
    # 20 joining gift points apply at signup; everything else accrues from
    # real services booked after the join date.
    pts_to_add = int(net // 100) if data.visit_type != 'Membership' else 0
    if pts_to_add > 0 and client_id:
        try:
            # Log points earned first — :1=pts, :2=inv_no string, :3=client_id
            await cursor.execute(
                """INSERT INTO beauty_points_log
                   (membership_id, entry_type, points, notes)
                   SELECT id, 'Earned', :1, 'Service: '||:2
                   FROM memberships WHERE client_id=:3 AND status='Active'""",
                [pts_to_add, str(inv_no), client_id]
            )
            if cursor.rowcount == 0:
                logger.warning(
                    f"Beauty points not credited for invoice {inv_no} (client {client_id}): "
                    f"no active membership row matched — client may not be an active Exclusive member."
                )
            else:
                # Read correct balance from log and write to DB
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
            # Previously a bare `except: pass` — this silently dropped beauty
            # points for 21 Exclusive members (42 invoices) with no trace of
            # why, discovered 2026-11-21. Logging now so a real failure is
            # visible instead of invisible; entry creation still must not
            # fail just because point-crediting had a problem.
            logger.error(f"Failed to credit beauty points for invoice {inv_no} (client {client_id}): {e}")

    # Insert entry
    nv = str(data.next_visit) if data.next_visit else None
    await cursor.execute(
        """INSERT INTO daily_entries
           (inv_no, client_id, client_name, phone, entry_date, visit_type,
            services, gross_total, discount, net_total, pay_method, next_visit, remarks, created_by)
           VALUES (:1,:2,:3,:4,TO_DATE(:5,'YYYY-MM-DD'),:6,:7,:8,:9,:10,:11,
                   CASE WHEN :12 IS NOT NULL THEN TO_DATE(:13,'YYYY-MM-DD') ELSE NULL END,
                   :14,:15)
           RETURNING id INTO :16""",
        [inv_no, client_id, data.client_name, data.phone, str(data.entry_date),
         data.visit_type, services_str, gross, data.discount, net, data.pay_method,
         nv, nv, data.remarks, int(current_user["id"]),
         cursor.var(oracledb.NUMBER)]
    )
    eid_val = cursor.bindvars[-1].getvalue()
    entry_id = int(eid_val[0] if isinstance(eid_val, list) else eid_val)

    # Insert items + update staff commission
    for item in data.items:
        line_total = item.price * item.qty
        await cursor.execute(
            """INSERT INTO entry_items (entry_id, service_name, price, qty, staff_id, staff_name, line_total, split_group)
               VALUES (:1,:2,:3,:4,:5,:6,:7,:8)""",
            [entry_id, item.service_name, item.price, item.qty,
             item.staff_id, item.staff_name, line_total, item.split_group]
        )
        if item.staff_id:
            await cursor.execute(
                """UPDATE staff
                   SET total_services = total_services + 1,
                       comm_earned = comm_earned + :1,
                       updated_at = SYSTIMESTAMP
                   WHERE id = :2""",
                [line_total * (await _get_staff_commission(item.staff_id, cursor) / 100), item.staff_id]
            )

    await db.commit()

    # ── WhatsApp: auto-send Daily Entry confirmation ────────────────────
    # Regular clients get "daily_entry"; Exclusive members get
    # "exclusive_points" instead (never both — the points one already
    # covers what the visit was for). This is purely best-effort: any
    # failure here is logged and swallowed, never allowed to fail the
    # save that already succeeded above. Skips silently if there's no
    # phone on file — nothing to send to.
    if data.phone:
        try:
            await cursor.execute("SELECT NVL(client_type,'New') FROM clients WHERE id=:1", [client_id])
            ct_row = await cursor.fetchone()
            is_exclusive = bool(ct_row and ct_row[0] == 'Exclusive')
            wa_services_str = _wa_services_list(data.items)

            if is_exclusive:
                # Balance was already recomputed and saved above (points
                # block) — read it back fresh rather than trust a variable
                # that's only set when pts_to_add > 0.
                await cursor.execute(
                    "SELECT NVL(beauty_points,0) FROM memberships WHERE client_id=:1 AND status='Active'",
                    [client_id]
                )
                bal_row = await cursor.fetchone()
                new_balance = int(bal_row[0]) if bal_row else 0
                await send_whatsapp_template(
                    db, data.phone, "exclusive_points",
                    [data.client_name, wa_services_str, f"{int(net):,}", pts_to_add, new_balance],
                    client_id=client_id, ref_id=entry_id, user_name=data.client_name,
                )
            else:
                await send_whatsapp_template(
                    db, data.phone, "daily_entry",
                    [data.client_name, wa_services_str, f"{int(net):,}", str(data.entry_date)],
                    client_id=client_id, ref_id=entry_id, user_name=data.client_name,
                )
        except Exception as wa_err:
            logger.error(f"Daily Entry auto WhatsApp send failed (non-fatal): {wa_err}")

    return await _get_entry_with_items(entry_id, cursor)


async def _get_staff_commission(staff_id: int, cursor) -> float:
    await cursor.execute("SELECT commission_pct FROM staff WHERE id = :1", [staff_id])
    row = await cursor.fetchone()
    return float(row[0]) if row else 10.0


@router.get("/{entry_id}", response_model=DailyEntryOut)
async def get_entry(
    entry_id: int,
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    cursor = db.cursor()
    return await _get_entry_with_items(entry_id, cursor)


# ── PDF Invoice ───────────────────────────────────────────
@router.get("/{entry_id}/pdf")
async def download_invoice_pdf(
    entry_id: int,
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    cursor = db.cursor()
    entry = await _get_entry_with_items(entry_id, cursor)
    pdf_bytes = generate_daily_invoice(entry, entry["items"])
    filename = f"Invoice_{entry['inv_no']}.pdf"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'}
    )


@router.get("/{entry_id}/pdf/public")
async def download_invoice_pdf_public(
    entry_id: int,
    token: str = Query(...),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """Unauthenticated invoice download for AiSensy to fetch and attach as
    a WhatsApp document — same signed-token pattern as bridal's
    /bridal/{id}/pdf/public. Needs the site reachable over HTTPS to
    actually work as a WhatsApp media URL; code-complete either way."""
    if token != _entry_pdf_token(entry_id):
        raise HTTPException(status_code=403, detail="Invalid or expired link")
    cursor = db.cursor()
    entry = await _get_entry_with_items(entry_id, cursor)
    pdf_bytes = generate_daily_invoice(entry, entry["items"])
    filename = f"Invoice_{entry['inv_no']}.pdf"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{filename}"'}
    )


# ── Batch PDF for a date ──────────────────────────────────
@router.get("/batch/pdf")
async def download_batch_pdf(
    entry_date: date = Query(...),
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """Download all invoices for a date as a single PDF."""
    cursor = db.cursor()
    await cursor.execute(
        "SELECT id FROM daily_entries WHERE entry_date = TO_DATE(:1,'YYYY-MM-DD') ORDER BY id",
        [str(entry_date)]
    )
    ids = [r[0] for r in await cursor.fetchall()]
    if not ids:
        raise HTTPException(status_code=404, detail=f"No entries for date {entry_date}")

    entries_data = []
    for eid in ids:
        e = await _get_entry_with_items(eid, cursor)
        entries_data.append({"entry": e, "items": e["items"]})

    pdf_bytes = generate_daily_batch_pdf(entries_data, entry_date)
    filename = f"DailyReport_{entry_date}.pdf"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'}
    )


# ── Send WhatsApp ─────────────────────────────────────────
@router.post("/{entry_id}/whatsapp")
async def send_invoice_whatsapp(
    entry_id: int,
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    cursor = db.cursor()
    entry = await _get_entry_with_items(entry_id, cursor)

    if not entry.get("phone"):
        raise HTTPException(status_code=400, detail="No phone number for this entry")

    message = build_daily_invoice_message(entry, entry["items"])
    result = await send_whatsapp_message(entry["phone"], message, user_name=entry.get("client_name", ""))

    if result["success"]:
        await cursor.execute(
            "UPDATE daily_entries SET wa_sent = 1 WHERE id = :1", [entry_id]
        )
        await db.commit()
        return {"success": True, "message": "WhatsApp sent"}
    else:
        return {"success": False, "error": result.get("error")}


@router.post("/{entry_id}/whatsapp/pdf")
async def send_invoice_whatsapp_pdf(
    entry_id: int,
    request: Request,
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """Send the invoice as a real attached WhatsApp document (template
    'daily_entry_pdf'), not a text message and not a link — manual button
    only, mirrors bridal's /whatsapp/pdf. Requires the site to be reachable
    over HTTPS for AiSensy to fetch the PDF; code-complete now, actual
    delivery to be confirmed once HTTPS is live."""
    cursor = db.cursor()
    entry = await _get_entry_with_items(entry_id, cursor)
    if not entry.get("phone"):
        raise HTTPException(status_code=400, detail="No phone number for this entry")

    doc_url = f"{str(request.base_url).rstrip('/')}/api/v1/entries/{entry_id}/pdf/public?token={_entry_pdf_token(entry_id)}"
    result = await send_whatsapp_template(
        db, entry["phone"], "daily_entry_pdf",
        [entry.get("client_name", ""), _wa_services_list(entry.get("items", [])), f"{int(entry.get('net_total', 0)):,}", str(entry.get("entry_date", ""))],
        media_url=doc_url, media_filename=f"Invoice_{entry['inv_no']}.pdf",
        client_id=entry.get("client_id"), ref_id=entry_id, user_name=entry.get("client_name", ""),
    )
    if result["success"]:
        await cursor.execute("UPDATE daily_entries SET wa_sent = 1 WHERE id = :1", [entry_id])
        await db.commit()
    return result


@router.delete("/{entry_id}")
async def delete_entry(
    entry_id: int,
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    cursor = db.cursor()
    try:
        # Step 1: Read entry details BEFORE deleting
        await cursor.execute(
            """SELECT client_id, phone, net_total, entry_date, visit_type
               FROM daily_entries WHERE id=:1""",
            [entry_id]
        )
        row = await cursor.fetchone()
        client_id = row[0] if row else None
        phone = row[1] if row else None
        net_total = float(row[2] or 0) if row else 0
        entry_date = row[3] if row else None
        visit_type = row[4] if row else None

        # Step 2: Delete entry items and entry
        await cursor.execute("DELETE FROM entry_items WHERE entry_id=:1", [entry_id])
        await db.commit()
        await cursor.execute("DELETE FROM daily_entries WHERE id=:1", [entry_id])
        await db.commit()

        # Step 3: Reverse client stats if we have a client
        if client_id:
            try:
                # Check if this was the ONLY entry on that date (for visit_count)
                check_date = str(entry_date)[:10] if entry_date else None
                same_day_count = 0
                if check_date:
                    await cursor.execute(
                        """SELECT COUNT(*) FROM daily_entries
                           WHERE client_id=:1 AND TO_CHAR(entry_date,'YYYY-MM-DD')=:2""",
                        [client_id, check_date]
                    )
                    r2 = await cursor.fetchone()
                    same_day_count = r2[0] if r2 else 0

                if same_day_count == 0:
                    # No other entries on that day — reduce visit_count too
                    await cursor.execute(
                        """UPDATE clients
                           SET total_spent = GREATEST(0, NVL(total_spent,0) - :1),
                               visits = GREATEST(0, NVL(visits,0) - 1),
                               visit_count = GREATEST(0, NVL(visit_count,0) - 1),
                               updated_at = SYSTIMESTAMP
                           WHERE id=:2""",
                        [net_total, client_id]
                    )
                else:
                    # Other entries exist on same day — only reduce spent
                    await cursor.execute(
                        """UPDATE clients
                           SET total_spent = GREATEST(0, NVL(total_spent,0) - :1),
                               updated_at = SYSTIMESTAMP
                           WHERE id=:2""",
                        [net_total, client_id]
                    )
                await db.commit()
            except Exception:
                pass  # Don't fail delete if stats update fails

            # Step 4: Reverse beauty points earned from this entry
            # (Membership-fee entries never earned points, so nothing to reverse)
            pts_to_remove = int(net_total // 100) if visit_type != 'Membership' else 0
            if pts_to_remove > 0:
                try:
                    # Log the reversal
                    await cursor.execute(
                        """INSERT INTO beauty_points_log
                               (membership_id, entry_type, points, notes)
                           SELECT id, 'redeem', :1, 'Points reversed - entry deleted'
                           FROM memberships WHERE client_id=:2 AND status='Active'""",
                        [pts_to_remove, client_id]
                    )
                    # Sync DB from log
                    await cursor.execute(
                        """UPDATE memberships
                           SET beauty_points = GREATEST(0, NVL((
                               SELECT SUM(CASE WHEN entry_type='redeem' THEN -points ELSE points END)
                               FROM beauty_points_log WHERE membership_id=memberships.id
                           ), 0))
                           WHERE client_id=:1 AND status='Active'""",
                        [client_id]
                    )
                    await db.commit()
                except Exception:
                    pass  # Non-member or log table issue

        return {"deleted": entry_id}
    except Exception as e:
        try: await db.rollback()
        except Exception: pass
        from fastapi import HTTPException
        raise HTTPException(status_code=500, detail=f"Delete failed: {str(e)}")


@router.patch("/{entry_id}")
async def update_entry(
    entry_id: int,
    data: dict,
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    cursor = db.cursor()
    # Update main entry fields
    fields = []
    values = []
    allowed = ['client_name','phone','discount','pay_method','remarks','net_total','gross_total']
    if data.get('entry_date'):
        fields.append(f"entry_date=TO_DATE(:{len(fields)+1},'YYYY-MM-DD')")
        values.append(data['entry_date'])
    for k, v2 in data.items():
        if k in allowed:
            fields.append(f"{k}=:{len(values)+1}")
            values.append(v2)
    if fields:
        values.append(entry_id)
        await cursor.execute(
            f"UPDATE daily_entries SET {','.join(fields)},updated_at=SYSTIMESTAMP WHERE id=:{len(values)}",
            values
        )
    # Update items if provided
    items = data.get('items')
    if items is not None:
        # Delete existing items and re-insert (now includes staff assignment)
        await cursor.execute("DELETE FROM entry_items WHERE entry_id=:1", [entry_id])
        for it in items:
            await cursor.execute(
                """INSERT INTO entry_items (entry_id, service_name, price, qty, staff_id, staff_name, line_total, split_group)
                   VALUES (:1,:2,:3,:4,:5,:6,:7,:8)""",
                [entry_id, it.get('service_name',''), it.get('price',0),
                 it.get('qty',1), it.get('staff_id'), it.get('staff_name'),
                 it.get('line_total',0), it.get('split_group') or None]
            )
        # Update services string in main entry
        svc_str = ', '.join(it.get('service_name','') for it in items if it.get('service_name'))
        await cursor.execute(
            "UPDATE daily_entries SET services=:1 WHERE id=:2",
            [svc_str[:2000], entry_id]
        )

    # Adjust beauty points to match the entry's current net_total.
    # client_id and visit_type are never editable here (not in `allowed`
    # above), so the only thing that can move a client's earned points is
    # net_total changing (via discount or item edits) — this corrects the
    # existing log row for THIS invoice using the same matching key
    # ('Service: '||inv_no) create_entry uses, instead of leaving points
    # stuck at whatever was earned on the original (pre-edit) amount.
    try:
        await cursor.execute(
            "SELECT inv_no, client_id, visit_type, net_total FROM daily_entries WHERE id=:1",
            [entry_id]
        )
        erow = await cursor.fetchone()
        if erow and erow[1]:
            inv_no, e_client_id, e_visit_type, e_net = erow
            correct_pts = int(float(e_net) // 100) if e_visit_type != 'Membership' else 0
            await cursor.execute(
                """SELECT l.id, l.points FROM beauty_points_log l
                   JOIN memberships m ON m.id=l.membership_id AND m.client_id=:1
                   WHERE l.notes='Service: '||:2 AND l.entry_type='Earned'""",
                [e_client_id, str(inv_no)]
            )
            log_row = await cursor.fetchone()
            changed = False
            if log_row:
                log_id, logged_pts = log_row
                if correct_pts <= 0:
                    await cursor.execute("DELETE FROM beauty_points_log WHERE id=:1", [log_id])
                    changed = True
                elif correct_pts != logged_pts:
                    await cursor.execute(
                        "UPDATE beauty_points_log SET points=:1 WHERE id=:2",
                        [correct_pts, log_id]
                    )
                    changed = True
            elif correct_pts > 0:
                await cursor.execute(
                    """INSERT INTO beauty_points_log (membership_id, entry_type, points, notes)
                       SELECT id, 'Earned', :1, 'Service: '||:2
                       FROM memberships WHERE client_id=:3 AND status='Active'""",
                    [correct_pts, str(inv_no), e_client_id]
                )
                changed = cursor.rowcount > 0
            if changed:
                await cursor.execute(
                    """SELECT m.id,
                           NVL(SUM(CASE WHEN l.entry_type='redeem' THEN -l.points ELSE l.points END),0),
                           NVL(SUM(CASE WHEN l.entry_type!='redeem' THEN l.points ELSE 0 END),0)
                       FROM memberships m
                       LEFT JOIN beauty_points_log l ON l.membership_id=m.id
                       WHERE m.client_id=:1 AND m.status='Active'
                       GROUP BY m.id""",
                    [e_client_id]
                )
                sync_row = await cursor.fetchone()
                if sync_row:
                    await cursor.execute(
                        "UPDATE memberships SET beauty_points=:1, lifetime_points=:2 WHERE id=:3",
                        [max(0, int(sync_row[1] or 0)), int(sync_row[2] or 0), sync_row[0]]
                    )
    except Exception as e:
        logger.error(f"Failed to adjust beauty points for edited entry {entry_id}: {e}")

    await db.commit()
    return {"updated": entry_id}