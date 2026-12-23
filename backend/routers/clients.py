"""Clients CRUD endpoints + Membership Module — all Oracle bind params positional."""
from typing import List, Optional
from datetime import date, timedelta
import logging
from fastapi import APIRouter, BackgroundTasks, Body, Depends, HTTPException, Query
import oracledb
from backend.core.database import get_db
from backend.core.ist import today_ist, now_ist
from backend.core.security import get_current_user, require_admin
from backend.schemas.schemas import ClientCreate, ClientUpdate, ClientOut
from backend.services.whatsapp_service import send_whatsapp_template

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/clients", tags=["clients"])


# ── helpers ──────────────────────────────────────────────────────────────────

async def _get_client(client_id: int, cursor) -> dict:
    await cursor.execute(
        """SELECT id, name, phone, email,
                  TO_CHAR(birthday,'YYYY-MM-DD') as birthday,
                  skin_type, hair_type, tag, preferences,
                  NVL(visits,0) as visits,
                  NVL(total_spent,0) as total_spent,
                  source, created_at,
                  NVL(client_type,'New') as client_type,
                  TO_CHAR(anniversary,'YYYY-MM-DD') as anniversary,
                  preferred_staff,
                  NVL(visit_count,0) as visit_count,
                  TO_CHAR(last_visit,'YYYY-MM-DD') as last_visit
           FROM clients WHERE id = :1""",
        [client_id]
    )
    row = await cursor.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Client not found")
    cols = [d[0].lower() for d in cursor.description]
    return dict(zip(cols, row))


async def _next_membership_id(cursor) -> str:
    # MAX-based (not COUNT-based) so a deleted membership row can't cause a
    # regenerated ID to collide with an existing one.
    await cursor.execute(
        # Only IDs that are exactly "SBC" + digits count: an odd custom ID
        # like "SBC12A" would make TO_NUMBER fail and stop every enrolment.
        "SELECT NVL(MAX(TO_NUMBER(SUBSTR(membership_id,4))),0) FROM memberships WHERE REGEXP_LIKE(membership_id,'^SBC[0-9]+$')"
    )
    row = await cursor.fetchone()
    nxt = (row[0] if row else 0) + 1
    return f"SBC{str(int(nxt)).zfill(3)}"


# Preview-only: what _next_membership_id() would hand out right now, so the
# enrollment form can show/pre-fill it before the member is actually saved
# (still editable there — this is just the suggested default). Doesn't
# reserve or consume anything, since the real ID is only assigned MAX+1 at
# actual insert time.
@router.get("/next-membership-id")
async def next_membership_id_preview(
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    cursor = db.cursor()
    return {"membership_id": await _next_membership_id(cursor)}


# ── list clients ─────────────────────────────────────────────────────────────

@router.get("", response_model=List[ClientOut])
async def list_clients(
    search: Optional[str] = Query(None),
    tag: Optional[str] = Query(None),
    client_type: Optional[str] = Query(None),
    skip: int = Query(0, ge=0),
    limit: int = Query(200, le=500),
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    cursor = db.cursor()
    sql = """SELECT id, name, phone, email,
                    TO_CHAR(birthday,'YYYY-MM-DD') as birthday,
                    skin_type, hair_type, tag, preferences,
                    NVL(visits,0) as visits,
                    NVL(total_spent,0) as total_spent,
                    source, created_at,
                    NVL(client_type,'New') as client_type,
                    TO_CHAR(anniversary,'YYYY-MM-DD') as anniversary,
                    preferred_staff,
                    NVL(visit_count,0) as visit_count,
                    TO_CHAR(last_visit,'YYYY-MM-DD') as last_visit
             FROM clients WHERE 1=1"""
    params = []

    def P():
        return f":{len(params)+1}"

    if search:
        sql += f" AND (UPPER(name) LIKE {P()} OR phone LIKE {P()})"
        params += [f"%{search.upper()}%", f"%{search}%"]
    if tag:
        sql += f" AND tag = {P()}"
        params.append(tag)
    if client_type:
        sql += f" AND NVL(client_type,'New') = {P()}"
        params.append(client_type)
    sql += f" ORDER BY created_at DESC OFFSET {P()} ROWS FETCH NEXT {P()} ROWS ONLY"
    params += [skip, limit]
    await cursor.execute(sql, params)
    rows = await cursor.fetchall()
    cols = [d[0].lower() for d in cursor.description]
    return [dict(zip(cols, r)) for r in rows]


@router.get("/count")
async def count_clients(
    search: Optional[str] = Query(None),
    tag: Optional[str] = Query(None),
    client_type: Optional[str] = Query(None),
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """How many clients the list would show with these filters (for its pages)."""
    cursor = db.cursor()
    sql = "SELECT COUNT(*) FROM clients WHERE 1=1"
    params = []
    if search:
        sql += f" AND (UPPER(name) LIKE :{len(params)+1} OR phone LIKE :{len(params)+2})"
        params += [f"%{search.upper()}%", f"%{search}%"]
    if tag:
        sql += f" AND tag = :{len(params)+1}"; params.append(tag)
    if client_type:
        sql += f" AND NVL(client_type,'New') = :{len(params)+1}"; params.append(client_type)
    await cursor.execute(sql, params)
    return {"total": int((await cursor.fetchone())[0])}


async def _phone_owner(cursor, phone, exclude_id=None):
    """Id of another client with this phone (last 10 digits), else None."""
    if not phone:
        return None
    await cursor.execute(
        """SELECT id FROM clients WHERE SUBSTR(REGEXP_REPLACE(phone,'[^0-9]',''),-10) =
                                         SUBSTR(REGEXP_REPLACE(:1,'[^0-9]',''),-10)
             AND (:2 IS NULL OR id <> :3)
           FETCH FIRST 1 ROW ONLY""",
        [phone, exclude_id, exclude_id]
    )
    row = await cursor.fetchone()
    return row[0] if row else None


# ── lookup by phone ───────────────────────────────────────────────────────────

@router.get("/lookup")
async def lookup_by_phone(
    phone: str = Query(...),
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    cursor = db.cursor()
    await cursor.execute(
        """SELECT c.id, c.name, c.phone, c.email,
                  NVL(c.client_type,'New') as client_type,
                  NVL(c.visit_count,0) as visit_count,
                  NVL(c.total_spent,0) as total_spent,
                  TO_CHAR(c.last_visit,'YYYY-MM-DD') as last_visit,
                  m.membership_id, m.status as mem_status,
                  TO_CHAR(m.expiry_date,'YYYY-MM-DD') as expiry_date,
                  m.id as membership_db_id,
                  NVL((SELECT SUM(CASE WHEN l.entry_type='redeem' THEN -l.points ELSE l.points END)
                       FROM beauty_points_log l WHERE l.membership_id=m.id), m.beauty_points) as beauty_points
           FROM clients c
           LEFT JOIN memberships m ON m.client_id=c.id AND m.status='Active'
           WHERE SUBSTR(REGEXP_REPLACE(c.phone,'[^0-9]',''),-10) =
                 SUBSTR(REGEXP_REPLACE(:1,'[^0-9]',''),-10)""",
        [phone]
    )
    row = await cursor.fetchone()
    if not row:
        return None
    cols = [d[0].lower() for d in cursor.description]
    return dict(zip(cols, row))


# ── create client ─────────────────────────────────────────────────────────────

@router.post("", response_model=ClientOut, status_code=201)
async def create_client(
    data: ClientCreate,
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    cursor = db.cursor()
    if data.phone:
        await cursor.execute(
            """SELECT id FROM clients WHERE SUBSTR(REGEXP_REPLACE(phone,'[^0-9]',''),-10) =
                                             SUBSTR(REGEXP_REPLACE(:1,'[^0-9]',''),-10)""",
            [data.phone]
        )
        if await cursor.fetchone():
            raise HTTPException(status_code=400, detail="Client with this phone already exists")

    bday = data.birthday.strftime("%Y-%m-%d") if data.birthday else None
    ann = data.anniversary.strftime("%Y-%m-%d") if getattr(data, 'anniversary', None) else None
    pst = getattr(data, 'preferred_staff', None)

    gender = getattr(data, 'gender', None)
    address = getattr(data, 'address', None)
    client_type_val = getattr(data, 'client_type', 'New') or 'New'
    await cursor.execute(
        """INSERT INTO clients (name, phone, email, birthday, skin_type, hair_type,
                                tag, preferences, source, client_type,
                                anniversary, preferred_staff, gender, address)
           VALUES (:1,:2,:3,
                   CASE WHEN :4 IS NOT NULL THEN TO_DATE(:5,'YYYY-MM-DD') ELSE NULL END,
                   :6,:7,:8,:9,:10,:11,
                   CASE WHEN :12 IS NOT NULL THEN TO_DATE(:13,'YYYY-MM-DD') ELSE NULL END,
                   :14,:15,:16)
           RETURNING id INTO :17""",
        [data.name, data.phone, data.email,
         bday, bday,
         data.skin_type or 'Normal', data.hair_type or 'Normal',
         data.tag or 'Regular', data.preferences, data.source or 'Manual',
         client_type_val, ann, ann, pst, gender, address,
         cursor.var(oracledb.NUMBER)]
    )
    new_id = cursor.bindvars[-1].getvalue()
    await db.commit()
    return await _get_client(int(new_id[0] if isinstance(new_id, list) else new_id), cursor)


# ── get single client ─────────────────────────────────────────────────────────

# ── NFC Card endpoints ───────────────────────────────────────────────────────

@router.post("/{client_id}/nfc-card")
async def register_nfc_card(
    client_id: int,
    data: dict,
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """Register or replace NFC card UID for a member."""
    cursor = db.cursor()
    uid = (data.get('card_uid') or '').strip()
    if not uid:
        raise HTTPException(status_code=400, detail="Card UID is required")

    # Check UID not already used by another client
    await cursor.execute(
        """SELECT n.id, c.name FROM nfc_cards n
           JOIN memberships m ON m.id=n.membership_id
           JOIN clients c ON c.id=m.client_id
           WHERE n.card_uid=:1 AND n.status='Active'""",
        [uid]
    )
    existing = await cursor.fetchone()
    if existing:
        raise HTTPException(status_code=400, detail=f"UID already assigned to {existing[1]}")

    # Get active membership id
    await cursor.execute(
        "SELECT id FROM memberships WHERE client_id=:1 AND status='Active'",
        [client_id]
    )
    mem_row = await cursor.fetchone()
    if not mem_row:
        raise HTTPException(status_code=404, detail="No active membership found for this client")
    mem_id = mem_row[0]

    # Deactivate any old cards for this membership
    await cursor.execute(
        "UPDATE nfc_cards SET status='Inactive', deactivated_at=SYSTIMESTAMP WHERE membership_id=:1 AND status='Active'",
        [mem_id]
    )

    # A physical card keeps one row for its whole life, not a new row every
    # time it changes hands — reassigning a previously-deactivated card
    # (e.g. after replacing someone's card) reuses that same row instead of
    # inserting a second one with the same card_uid, which the database
    # rejects (Internal Server Error) since card_uid is unique.
    await cursor.execute("SELECT id FROM nfc_cards WHERE card_uid=:1", [uid])
    old_row = await cursor.fetchone()
    if old_row:
        await cursor.execute(
            """UPDATE nfc_cards
               SET membership_id=:1, status='Active', issued_date=:now_ist, deactivated_at=NULL
               WHERE id=:2""",
            {"1": mem_id, "2": old_row[0], "now_ist": now_ist()}
        )
    else:
        await cursor.execute(
            """INSERT INTO nfc_cards (membership_id, card_uid, status, issued_date)
               VALUES (:1, :2, 'Active', :now_ist)
               RETURNING id INTO :3""",
            {"1": mem_id, "2": uid, "3": cursor.var(oracledb.NUMBER), "now_ist": now_ist()}
        )
    await db.commit()
    return {"registered": True, "card_uid": uid, "membership_id": mem_id}


@router.get("/card-search")
async def nfc_lookup(
    uid: str,
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """Look up client by NFC card UID or membership ID."""
    cursor = db.cursor()
    uid = uid.strip()

    # Try NFC card UID first
    await cursor.execute(
        """SELECT c.id, c.name, c.phone, NVL(c.client_type,'New') as client_type,
                  m.membership_id, m.beauty_points,
                  TO_CHAR(m.expiry_date,'YYYY-MM-DD') as expiry_date,
                  m.status as mem_status
           FROM nfc_cards n
           JOIN memberships m ON m.id=n.membership_id
           JOIN clients c ON c.id=m.client_id
           WHERE n.card_uid=:1 AND n.status='Active'""",
        [uid]
    )
    row = await cursor.fetchone()

    # If not found by UID, try membership_id (SBC001 etc)
    if not row:
        await cursor.execute(
            """SELECT c.id, c.name, c.phone, NVL(c.client_type,'New') as client_type,
                      m.membership_id, m.beauty_points,
                      TO_CHAR(m.expiry_date,'YYYY-MM-DD') as expiry_date,
                      m.status as mem_status
               FROM memberships m
               JOIN clients c ON c.id=m.client_id
               WHERE UPPER(m.membership_id)=UPPER(:1) AND m.status='Active'""",
            [uid]
        )
        row = await cursor.fetchone()

    if not row:
        return None
    cols = [d[0].lower() for d in cursor.description]
    return dict(zip(cols, row))


@router.get("/{client_id}/nfc-card")
async def get_nfc_card(
    client_id: int,
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """Get NFC card status for a member."""
    cursor = db.cursor()
    await cursor.execute(
        """SELECT n.card_uid, n.status,
                  TO_CHAR(n.issued_date,'YYYY-MM-DD') as issued_date,
                  m.membership_id
           FROM nfc_cards n
           JOIN memberships m ON m.id=n.membership_id
           WHERE m.client_id=:1 AND n.status='Active'
           ORDER BY n.issued_date DESC""",
        [client_id]
    )
    row = await cursor.fetchone()
    if not row:
        return {"card_uid": None, "status": "Not Assigned", "issued_date": None, "membership_id": None}
    cols = [d[0].lower() for d in cursor.description]
    return dict(zip(cols, row))


async def _points_rows(cursor, where_sql, params):
    await cursor.execute(
        f"""SELECT l.entry_type, l.points, l.notes, l.reference_inv,
                  TO_CHAR(l.created_at,'YYYY-MM-DD HH24:MI') as created_at,
                  m.membership_id
           FROM beauty_points_log l JOIN memberships m ON m.id = l.membership_id
           WHERE {where_sql}
           ORDER BY l.created_at ASC, l.id ASC""",
        params
    )
    rows = await cursor.fetchall()
    cols = [d[0].lower() for d in cursor.description]
    # Running balance for each row, then newest first
    balance = 0
    result = []
    for row in rows:
        d = dict(zip(cols, row))
        balance += -int(d['points'] or 0) if d['entry_type'] == 'redeem' else int(d['points'] or 0)
        d['running_balance'] = balance
        result.append(d)
    result.reverse()
    return result


async def _current_membership_id(cursor, client_id):
    """The membership the card shows: the Active one, else the newest."""
    await cursor.execute(
        """SELECT id FROM memberships WHERE client_id=:1
           ORDER BY CASE WHEN status='Active' THEN 0 ELSE 1 END, created_at DESC, id DESC
           FETCH FIRST 1 ROW ONLY""",
        [client_id]
    )
    row = await cursor.fetchone()
    return row[0] if row else None


@router.get("/{client_id}/membership/points-log")
async def get_points_log(
    client_id: int,
    scope: Optional[str] = Query(None),
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """Points history of the CURRENT membership (the one the card shows), so
    its balance always matches the card. scope=all: every membership the
    client ever had in one list (as before; the service history uses it to
    show each invoice's points)."""
    cursor = db.cursor()
    if scope == "all":
        return await _points_rows(cursor, "m.client_id = :1", [client_id])
    mem_db_id = await _current_membership_id(cursor, client_id)
    if mem_db_id is None:
        return []
    return await _points_rows(cursor, "l.membership_id = :1", [mem_db_id])


@router.get("/{client_id}/membership/points-log/older")
async def get_older_points_log(
    client_id: int,
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """Earlier memberships of this client (not the current one), each with
    its own history and totals — shown under the current one, read-only."""
    cursor = db.cursor()
    cur_id = await _current_membership_id(cursor, client_id)
    await cursor.execute(
        """SELECT id, membership_id, status, TO_CHAR(start_date,'YYYY-MM-DD'), TO_CHAR(expiry_date,'YYYY-MM-DD')
           FROM memberships WHERE client_id=:1 AND id <> NVL(:2,-1) ORDER BY created_at DESC, id DESC""",
        [client_id, cur_id]
    )
    out = []
    for mid, membership_id, status, start, expiry in await cursor.fetchall():
        rows = await _points_rows(cursor, "l.membership_id = :1", [mid])
        out.append({
            "membership_id": membership_id, "status": status, "start_date": start, "expiry_date": expiry,
            "earned": sum(int(r['points'] or 0) for r in rows if r['entry_type'] != 'redeem'),
            "used": sum(int(r['points'] or 0) for r in rows if r['entry_type'] == 'redeem'),
            "balance": rows[0]['running_balance'] if rows else 0,
            "rows": rows,
        })
    return out


@router.get("/membership/expiry-notifications")
async def expiry_notifications(
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    cursor = db.cursor()
    await cursor.execute(
        """SELECT c.name, c.phone, m.membership_id, m.status,
                  TO_CHAR(m.expiry_date,'YYYY-MM-DD') as expiry_date,
                  ROUND(m.expiry_date - :now_ist) as days_remaining,
                  c.id as client_id, m.id as mem_id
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

@router.get("/{client_id}", response_model=ClientOut)
async def get_client(
    client_id: int,
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    cursor = db.cursor()
    return await _get_client(client_id, cursor)


@router.post("/{client_id}/whatsapp")
async def send_client_whatsapp(
    client_id: int,
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """Manual 'Update' button in the Clients section — sends the
    client_general_update template (just the client's name, no other
    params). Real API send, not the wa.me hand-off the button used before."""
    cursor = db.cursor()
    client = await _get_client(client_id, cursor)
    if not client.get("phone"):
        raise HTTPException(status_code=400, detail="No phone number for this client")
    result = await send_whatsapp_template(
        db, client["phone"], "client_update", [client["name"]],
        client_id=client_id, ref_id=client_id, user_name=client["name"],
    )
    return result


@router.post("/{client_id}/membership/expiry-whatsapp")
async def send_membership_expiry_whatsapp(
    client_id: int,
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """Manual 'WA' button on the membership-expiry notification card —
    separate template/wording from the scheduled 7/3/0-day auto-send."""
    cursor = db.cursor()
    client = await _get_client(client_id, cursor)
    if not client.get("phone"):
        raise HTTPException(status_code=400, detail="No phone number for this client")
    await cursor.execute(
        """SELECT membership_id, TO_CHAR(expiry_date,'YYYY-MM-DD'),
                  GREATEST(0, ROUND(expiry_date - :now_ist))
           FROM memberships WHERE client_id=:1 AND status='Active'
           ORDER BY created_at DESC FETCH FIRST 1 ROW ONLY""",
        {"1": client_id, "now_ist": now_ist()}
    )
    mem_row = await cursor.fetchone()
    if not mem_row:
        raise HTTPException(status_code=404, detail="No active membership for this client")
    membership_id, expiry_date, days_left = mem_row
    result = await send_whatsapp_template(
        db, client["phone"], "membership_expiry_manual",
        [client["name"], membership_id, int(days_left), expiry_date],
        client_id=client_id, ref_id=client_id, user_name=client["name"],
    )
    return result


@router.post("/{client_id}/membership/revisit-whatsapp")
async def send_membership_revisit_whatsapp(
    client_id: int,
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """Manual 'WA' button on the membership-inactivity/revisit-warning
    notification card ("Visit needed by... or membership auto-discontinues").
    Reuses the same membership_expiry_manual template/campaign as the plain
    expiry button — one less template to create/approve — just fed the
    visit-deadline date and its own days-left instead of the literal
    expiry_date, since for an inactivity warning that's the number that
    actually matters. Same GREATEST(last_visit, start_date, updated_at)
    baseline the notification itself uses, recomputed fresh at send time."""
    cursor = db.cursor()
    client = await _get_client(client_id, cursor)
    if not client.get("phone"):
        raise HTTPException(status_code=400, detail="No phone number for this client")
    await cursor.execute(
        """SELECT m.membership_id,
                  TO_CHAR(GREATEST(NVL(c.last_visit, m.start_date), m.start_date, m.updated_at) + 60 + NVL(m.grace_days,0),'YYYY-MM-DD') as visit_deadline,
                  GREATEST(0, ROUND(GREATEST(NVL(c.last_visit, m.start_date), m.start_date, m.updated_at) + 60 + NVL(m.grace_days,0) - :now_ist)) as days_left
           FROM memberships m JOIN clients c ON c.id = m.client_id
           WHERE m.client_id=:1 AND m.status='Active'
           ORDER BY m.created_at DESC FETCH FIRST 1 ROW ONLY""",
        {"1": client_id, "now_ist": now_ist()}
    )
    mem_row = await cursor.fetchone()
    if not mem_row:
        raise HTTPException(status_code=404, detail="No active membership for this client")
    membership_id, visit_deadline, days_left = mem_row
    result = await send_whatsapp_template(
        db, client["phone"], "membership_expiry_manual",
        [client["name"], membership_id, int(days_left), visit_deadline],
        client_id=client_id, ref_id=client_id, user_name=client["name"],
    )
    return result


@router.post("/{client_id}/membership/grace-period")
async def grant_membership_grace_period(
    client_id: int,
    days: int = Query(..., ge=1, le=90),
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """Staff-granted extra days on top of the normal 60-day revisit
    deadline, from that client's own Exclusive Member Profile — no reason
    required, any logged-in role can use it. Stored as a running day-count
    (added to, not replaced, on repeated use) so it keeps combining
    correctly with whatever the GREATEST(...) baseline recalculates to.
    Only covers the current cycle — reset to 0 automatically the next time
    the client's last_visit genuinely advances (see entries.py)."""
    cursor = db.cursor()
    await cursor.execute(
        "SELECT id FROM memberships WHERE client_id=:1 AND status='Active'",
        [client_id]
    )
    row = await cursor.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="No active membership for this client")
    # Deliberately does NOT touch updated_at — the GREATEST(last_visit,
    # start_date, updated_at) deadline formula used everywhere else treats
    # a fresh updated_at as "just reactivated today," which would silently
    # reset her whole deadline to a brand-new ~60-day runway instead of
    # her real near-due deadline + these extra days.
    await cursor.execute(
        "UPDATE memberships SET grace_days=NVL(grace_days,0)+:1 WHERE id=:2",
        [days, row[0]]
    )
    await db.commit()
    await cursor.execute(
        "SELECT NVL(grace_days,0) FROM memberships WHERE id=:1", [row[0]]
    )
    total_row = await cursor.fetchone()
    return {"granted_days": days, "total_grace_days": int(total_row[0])}


# ── update client ─────────────────────────────────────────────────────────────

@router.put("/{client_id}", response_model=ClientOut)
async def update_client(
    client_id: int,
    data: ClientUpdate,
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    cursor = db.cursor()
    updates = []
    params = []

    def add(col_expr, val):
        updates.append(col_expr.replace("?", f":{len(params)+1}"))
        params.append(val)

    if data.phone and await _phone_owner(cursor, data.phone, client_id):
        raise HTTPException(status_code=400, detail="This phone already belongs to another client")
    if data.name is not None:          add("name=?", data.name)
    if data.phone is not None:         add("phone=?", data.phone)
    if data.email is not None:         add("email=?", data.email)
    if data.birthday is not None:
        bday = data.birthday.strftime("%Y-%m-%d")
        updates.append(f"birthday=TO_DATE(:{len(params)+1},'YYYY-MM-DD')")
        params.append(bday)
    if data.skin_type is not None:     add("skin_type=?", data.skin_type)
    if data.hair_type is not None:     add("hair_type=?", data.hair_type)
    if data.tag is not None:           add("tag=?", data.tag)
    if data.preferences is not None:   add("preferences=?", data.preferences)
    ann = getattr(data, 'anniversary', None)
    if ann is not None:
        av = ann.strftime("%Y-%m-%d")
        updates.append(f"anniversary=TO_DATE(:{len(params)+1},'YYYY-MM-DD')")
        params.append(av)
    pst = getattr(data, 'preferred_staff', None)
    if pst is not None:                add("preferred_staff=?", pst)
    gender = getattr(data, 'gender', None)
    if gender is not None:             add("gender=?", gender)
    address = getattr(data, 'address', None)
    if address is not None:            add("address=?", address)

    if not updates:
        raise HTTPException(status_code=400, detail="No fields to update")

    updates.append("updated_at=SYSTIMESTAMP")
    params.append(client_id)
    sql = f"UPDATE clients SET {', '.join(updates)} WHERE id=:{len(params)}"
    await cursor.execute(sql, params)
    if cursor.rowcount == 0:
        raise HTTPException(status_code=404, detail="Client not found")
    await db.commit()
    return await _get_client(client_id, cursor)


# ── delete client ─────────────────────────────────────────────────────────────

@router.delete("/{client_id}")
async def delete_client(
    client_id: int,
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """ONE transaction: either everything below happens or nothing does.
    Exclusive clients are never actually deleted — "Delete" instead
    downgrades them to Regular and discontinues their membership, keeping
    the client record, history and their membership_id intact (so it stays
    reusable via the reactivation flow, but is not lost). Any other client:
    their bills are kept (unlinked), then their points history, cards,
    memberships and the client record are removed."""
    cursor = db.cursor()
    try:
        await cursor.execute("SELECT client_type FROM clients WHERE id=:1 FOR UPDATE", [client_id])
        row = await cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Client not found")
        if row[0] == 'Exclusive':
            await cursor.execute(
                "UPDATE /*+ DISABLE_PARALLEL_DML */ memberships SET status='Discontinued', updated_at=SYSTIMESTAMP "
                "WHERE client_id=:1 AND status='Active'",
                [client_id]
            )
            await cursor.execute(
                "UPDATE /*+ DISABLE_PARALLEL_DML */ clients SET client_type='Regular' WHERE id=:1",
                [client_id]
            )
            await db.commit()
            return {"deleted": client_id, "downgraded": True}

        # Bills and the WhatsApp log stay (history), no longer linked to this
        # client; both point at clients, so the delete would fail otherwise.
        # (appointments have no client_id column, so nothing to unlink there.)
        await cursor.execute(
            "UPDATE /*+ DISABLE_PARALLEL_DML */ daily_entries SET client_id=NULL WHERE client_id=:1", [client_id])
        await cursor.execute(
            "UPDATE /*+ DISABLE_PARALLEL_DML */ wa_log SET client_id=NULL WHERE client_id=:1", [client_id])
        await cursor.execute(
            "DELETE /*+ DISABLE_PARALLEL_DML */ FROM beauty_points_log WHERE membership_id IN "
            "(SELECT id FROM memberships WHERE client_id=:1)", [client_id])
        await cursor.execute(
            "DELETE /*+ DISABLE_PARALLEL_DML */ FROM nfc_cards WHERE membership_id IN "
            "(SELECT id FROM memberships WHERE client_id=:1)", [client_id])
        await cursor.execute(
            "DELETE /*+ DISABLE_PARALLEL_DML */ FROM memberships WHERE client_id=:1", [client_id])
        await cursor.execute("DELETE /*+ DISABLE_PARALLEL_DML */ FROM clients WHERE id=:1", [client_id])
        await db.commit()
        return {"deleted": client_id}
    except HTTPException:
        try: await db.rollback()
        except Exception: pass
        raise
    except Exception as e:
        try: await db.rollback()
        except Exception: pass
        logger.error(f"Delete of client {client_id} failed, nothing changed: {e}")
        raise HTTPException(status_code=500, detail="Could not delete the client. Nothing was changed. Please try again.")


# ══════════════════════════════════════════════════════════════════════════════
# MEMBERSHIP ROUTES
# ══════════════════════════════════════════════════════════════════════════════

async def _create_membership_tx(cursor, client_id: int, data: dict) -> dict:
    """Start (or restart) a client's membership on the caller's transaction,
    without committing: the membership row, the 20 gift points and the
    client becoming Exclusive. Same rules as before."""
    await cursor.execute(
        "SELECT id FROM memberships WHERE client_id=:1 AND status='Active'",
        [client_id]
    )
    if await cursor.fetchone():
        raise HTTPException(status_code=400, detail="Client already has active membership")

    from datetime import datetime as _dt
    start = today_ist()
    # Use provided start_date if given
    if data.get('start_date'):
        try:
            start = _dt.strptime(data['start_date'], '%Y-%m-%d').date()
        except Exception:
            pass
    # Use provided expiry_date if given, else +12 months
    expiry = start + timedelta(days=365)
    if data.get('expiry_date'):
        try:
            expiry = _dt.strptime(data['expiry_date'], '%Y-%m-%d').date()
        except Exception:
            pass

    # Starting points = 20 joining gift only. Points only accrue from
    # visits AFTER the join date (handled automatically in entries.py
    # whenever a new daily entry is created for an Active member).
    starting_pts = 20

    # Membership IDs can collide if a prior row was deleted; retry a couple
    # times on a unique-constraint violation instead of surfacing a raw 500.
    # If the enrollment form's ID field was edited to something other than
    # the auto-suggested default, use that instead — but only try it once
    # (retrying with a different auto ID after the user typed a specific
    # one would silently ignore what they asked for).
    custom_mem_id = (data.get('membership_id') or '').strip().upper()
    new_mem_db_id = None
    reused_existing_row = False
    last_err = None
    mem_id = None

    # A specific ID that already belongs to a Discontinued / Expired (not
    # Active) membership is free to reuse — reuse that exact row instead of
    # inserting a second row with the same ID, which the unique constraint
    # on membership_id would reject regardless of status. Its points history
    # is kept and the balance continues from it.
    if custom_mem_id:
        await cursor.execute(
            "SELECT id, status FROM memberships WHERE membership_id=:1",
            [custom_mem_id]
        )
        existing_row = await cursor.fetchone()
        if existing_row:
            if existing_row[1] == 'Active':
                raise HTTPException(status_code=400, detail=f"Membership ID '{custom_mem_id}' is already in use")
            mem_id = custom_mem_id
            await cursor.execute(
                """UPDATE /*+ DISABLE_PARALLEL_DML */ memberships
                   SET client_id=:1, status='Active', fee_paid=:2,
                       start_date=TO_DATE(:3,'YYYY-MM-DD'), expiry_date=TO_DATE(:4,'YYYY-MM-DD'),
                       notes=:5, grace_days=0, updated_at=SYSTIMESTAMP
                   WHERE id=:6""",
                [client_id, data.get('fee_paid', 1000),
                 start.strftime('%Y-%m-%d'), expiry.strftime('%Y-%m-%d'),
                 data.get('notes', ''), existing_row[0]]
            )
            new_mem_db_id = existing_row[0]
            reused_existing_row = True

    if new_mem_db_id is None:
        for _attempt in range(1 if custom_mem_id else 3):
            mem_id = custom_mem_id or await _next_membership_id(cursor)
            try:
                await cursor.execute(
                    """INSERT /*+ DISABLE_PARALLEL_DML */ INTO memberships
                           (client_id, membership_id, status, fee_paid, start_date, expiry_date,
                            beauty_points, lifetime_points, notes)
                       VALUES (:1,:2,'Active',:3,TO_DATE(:4,'YYYY-MM-DD'),TO_DATE(:5,'YYYY-MM-DD'),:6,:7,:8)
                       RETURNING id INTO :9""",
                    [client_id, mem_id, data.get('fee_paid', 1000),
                     start.strftime('%Y-%m-%d'), expiry.strftime('%Y-%m-%d'),
                     starting_pts, starting_pts,
                     data.get('notes', ''),
                     cursor.var(oracledb.NUMBER)]
                )
                new_mem_id = cursor.bindvars[-1].getvalue()
                new_mem_db_id = int(new_mem_id[0] if isinstance(new_mem_id, list) else new_mem_id)
                break
            except oracledb.IntegrityError as e:
                last_err = e
                continue
        if new_mem_db_id is None:
            if custom_mem_id:
                raise HTTPException(status_code=400, detail=f"Membership ID '{custom_mem_id}' is already in use")
            raise HTTPException(status_code=500, detail=f"Failed to create membership after retries: {str(last_err)}")
    # Log the 20 gift points — labelled differently for a reactivation so
    # the points history makes clear this row picked back up rather than
    # being a first-time signup.
    await cursor.execute(
        """INSERT /*+ DISABLE_PARALLEL_DML */ INTO beauty_points_log
               (membership_id, entry_type, points, reference_inv, notes)
           VALUES (:1,'add',20,'GIFT',:2)""",
        [new_mem_db_id, 'Reactivation gift — 20 points' if reused_existing_row else 'Welcome gift — 20 joining points']
    )
    # Balance = the points history (a restart keeps the balance it had, plus
    # the gift; it used to be overwritten with 20).
    await cursor.execute(
        """SELECT NVL(SUM(CASE WHEN entry_type='redeem' THEN -points ELSE points END),0),
                  NVL(SUM(CASE WHEN entry_type!='redeem' THEN points ELSE 0 END),0)
           FROM beauty_points_log WHERE membership_id=:1""",
        [new_mem_db_id]
    )
    bal, earned = await cursor.fetchone()
    await cursor.execute(
        "UPDATE /*+ DISABLE_PARALLEL_DML */ memberships SET beauty_points=:1, lifetime_points=:2 WHERE id=:3",
        [max(0, int(bal or 0)), int(earned or 0), new_mem_db_id]
    )
    await cursor.execute(
        "UPDATE /*+ DISABLE_PARALLEL_DML */ clients SET client_type='Exclusive' WHERE id=:1",
        [client_id]
    )
    return {"membership_id": mem_id, "membership_db_id": new_mem_db_id,
            "start_date": str(start), "expiry_date": str(expiry), "status": "Active"}


async def _membership_fee_bill(cursor, name, phone, membership_id, fee, pay_method, user_id, renewal=False):
    """The membership fee bill, saved on the caller's transaction: dated
    today (India date), same bill as the enrolment form always made (counts
    as a visit, no points). Returns (entry_id, client_id, net, pts)."""
    from backend.routers.entries import create_entry_tx
    from backend.schemas.schemas import DailyEntryCreate
    entry = DailyEntryCreate(
        client_name=f"{name} (Membership - {membership_id})"[:100],
        phone=phone, entry_date=today_ist(), visit_type='Membership',
        items=[{"service_name": 'Saundarya Exclusive Membership', "price": float(fee or 0), "qty": 1}],
        discount=0, pay_method=pay_method or 'Cash',
        remarks=(f"Membership renewal: {membership_id}" if renewal else f"Membership ID: {membership_id}"),
    )
    return await create_entry_tx(cursor, entry, user_id)


def _send_fee_bill_whatsapp(background_tasks, phone, name, membership_id, fee, entry_id, client_id):
    """Same WhatsApp the fee bill sent when the screen saved it through
    /entries; after the commit, best-effort."""
    if not phone:
        return
    from backend.routers.entries import _send_entry_whatsapp
    background_tasks.add_task(
        _send_entry_whatsapp, phone, f"{name} (Membership - {membership_id})"[:100],
        'Saundarya Exclusive Membership', float(fee or 0), today_ist(), client_id, entry_id, 0,
    )


@router.post("/{client_id}/membership")
async def create_membership(
    client_id: int,
    data: dict,
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    cursor = db.cursor()
    try:
        result = await _create_membership_tx(cursor, client_id, data)
        await db.commit()
    except HTTPException:
        try: await db.rollback()
        except Exception: pass
        raise
    except Exception as e:
        try: await db.rollback()
        except Exception: pass
        logger.error(f"Membership for client {client_id} failed, nothing saved: {e}")
        raise HTTPException(status_code=500, detail="Could not save the membership. Nothing was saved. Please try again.")
    result.pop("membership_db_id", None)
    return result


_CLIENT_FIELDS = ("name", "phone", "birthday", "anniversary", "preferred_staff", "preferences", "gender", "address")


@router.post("/enrol")
async def enrol_member(
    background_tasks: BackgroundTasks,
    data: dict = Body(...),
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """Exclusive enrolment in ONE transaction: the client (found by id or
    phone, else created; details updated), the membership and its fee bill.
    If any part fails nothing is saved. The fee bill is dated today (India
    date); the membership start date stays what staff chose.
    A client who already has an active membership gets their details
    updated and {"already_active": true, "membership_id": ...} back."""
    name = (data.get("name") or "").strip()
    phone = (data.get("phone") or "").strip() or None
    if not name:
        raise HTTPException(400, "Enter client name")
    cursor = db.cursor()
    try:
        client_id = data.get("client_id")
        found_by_phone = False
        if client_id:
            await cursor.execute("SELECT id FROM clients WHERE id=:1 FOR UPDATE", [int(client_id)])
            if not await cursor.fetchone():
                raise HTTPException(404, "Client not found")
            client_id = int(client_id)
        elif phone:
            client_id = await _phone_owner(cursor, phone)
            found_by_phone = bool(client_id)
        if phone and client_id and await _phone_owner(cursor, phone, client_id):
            raise HTTPException(400, "This phone already belongs to another client")

        if client_id:
            # Same details the screen used to send with PUT /clients/{id}
            # (empty fields are left as they are).
            sets, vals = [], []
            for k in _CLIENT_FIELDS:
                v2 = data.get(k)
                # found by this phone: keep the phone as saved (as before)
                if v2 in (None, "") or (k == "phone" and found_by_phone):
                    continue
                if k in ("birthday", "anniversary"):
                    sets.append(f"{k}=TO_DATE(:{len(vals)+1},'YYYY-MM-DD')")
                else:
                    sets.append(f"{k}=:{len(vals)+1}")
                vals.append(v2)
            if sets:
                vals.append(client_id)
                await cursor.execute(
                    f"UPDATE /*+ DISABLE_PARALLEL_DML */ clients SET {', '.join(sets)}, updated_at=SYSTIMESTAMP WHERE id=:{len(vals)}",
                    vals)
        else:
            bday = data.get("birthday") or None
            ann = data.get("anniversary") or None
            await cursor.execute(
                """INSERT /*+ DISABLE_PARALLEL_DML */ INTO clients (name, phone, birthday, skin_type, hair_type,
                                        tag, preferences, source, client_type,
                                        anniversary, preferred_staff, gender, address)
                   VALUES (:1,:2,
                           CASE WHEN :3 IS NOT NULL THEN TO_DATE(:4,'YYYY-MM-DD') ELSE NULL END,
                           'Normal','Normal','Regular',:5,'Manual','Exclusive',
                           CASE WHEN :6 IS NOT NULL THEN TO_DATE(:7,'YYYY-MM-DD') ELSE NULL END,
                           :8,:9,:10)
                   RETURNING id INTO :11""",
                [name, phone, bday, bday, data.get("preferences") or None, ann, ann,
                 data.get("preferred_staff") or None, data.get("gender") or None, data.get("address") or None,
                 cursor.var(oracledb.NUMBER)]
            )
            v_ = cursor.bindvars[-1].getvalue()
            client_id = int(v_[0] if isinstance(v_, list) else v_)

        await cursor.execute(
            "SELECT membership_id FROM memberships WHERE client_id=:1 AND status='Active'", [client_id])
        active = await cursor.fetchone()
        if active:
            await db.commit()   # the details update only
            return {"already_active": True, "membership_id": active[0], "client_id": client_id}

        fee = float(data.get("fee_paid") if data.get("fee_paid") not in (None, "") else 1000)
        mem = await _create_membership_tx(cursor, client_id, {
            "fee_paid": fee, "start_date": data.get("start_date"), "expiry_date": data.get("expiry_date"),
            "membership_id": data.get("membership_id"), "notes": data.get("notes", ""),
        })
        entry_id, bill_client_id, _net, _pts = await _membership_fee_bill(
            cursor, name, phone, mem["membership_id"], fee, data.get("pay_method") or "Cash", int(current_user["id"]))
        await db.commit()
    except HTTPException:
        try: await db.rollback()
        except Exception: pass
        raise
    except Exception as e:
        try: await db.rollback()
        except Exception: pass
        logger.error(f"Enrolment failed, nothing saved: {e}")
        raise HTTPException(status_code=500, detail="Could not enrol the member. Nothing was saved. Please try again.")
    _send_fee_bill_whatsapp(background_tasks, phone, name, mem["membership_id"], fee, entry_id, bill_client_id)
    mem.pop("membership_db_id", None)
    return {**mem, "client_id": client_id, "fee_entry_id": entry_id}


@router.get("/{client_id}/membership")
async def get_membership(
    client_id: int,
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    cursor = db.cursor()
    await cursor.execute(
        """SELECT m.id, m.membership_id, m.status, m.fee_paid,
                  TO_CHAR(m.start_date,'YYYY-MM-DD') as start_date,
                  TO_CHAR(m.expiry_date,'YYYY-MM-DD') as expiry_date,
                  m.beauty_points,
                  m.lifetime_points,
                  m.notes,
                  ROUND(m.expiry_date - :now_ist) as days_remaining,
                  NVL((SELECT SUM(CASE WHEN l.entry_type='redeem' THEN -l.points ELSE l.points END)
                       FROM beauty_points_log l WHERE l.membership_id=m.id), m.beauty_points) as log_balance,
                  NVL((SELECT SUM(CASE WHEN l.entry_type!='redeem' THEN l.points ELSE 0 END)
                       FROM beauty_points_log l WHERE l.membership_id=m.id), 0) as log_earned,
                  NVL(m.grace_days,0) as grace_days,
                  TO_CHAR(GREATEST(NVL(c.last_visit, m.start_date), m.start_date, m.updated_at) + 60 + NVL(m.grace_days,0),'YYYY-MM-DD') as visit_deadline,
                  ROUND(GREATEST(NVL(c.last_visit, m.start_date), m.start_date, m.updated_at) + 60 + NVL(m.grace_days,0) - :now_ist) as visit_days_left
           FROM memberships m
           JOIN clients c ON c.id = m.client_id
           WHERE m.client_id=:1
           ORDER BY m.created_at DESC""",
        {"1": client_id, "now_ist": now_ist()}
    )
    rows = await cursor.fetchall()
    cols = [d[0].lower() for d in cursor.description]
    result = []
    for row in rows:
        d = dict(zip(cols, row))
        # Use log_balance as truth if log exists, else fall back to DB beauty_points
        if d.get('log_balance') is not None:
            d['beauty_points'] = int(d['log_balance'])
        d['lifetime_points'] = int(d.get('log_earned') or d.get('lifetime_points') or 0)
        result.append(d)
    return result


@router.post("/{client_id}/membership/renew")
async def renew_membership(
    client_id: int,
    background_tasks: BackgroundTasks,
    data: dict = Body(default={}),
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """Renew for 12 months from today (as before) and, in the SAME
    transaction, save the renewal fee as a bill (same bill as the enrolment
    fee: dated today, counts as a visit, no points) with the amount and
    payment method the screen asked for. No amount (or 0) -> no bill."""
    try:
        fee = float(data.get("fee_paid") or 0)
    except (TypeError, ValueError):
        raise HTTPException(400, "Enter a valid renewal amount")
    if fee < 0:
        raise HTTPException(400, "Enter a valid renewal amount")
    cursor = db.cursor()
    entry_id = bill_client_id = None
    try:
        await cursor.execute(
            """SELECT m.id, m.membership_id, c.name, c.phone FROM memberships m JOIN clients c ON c.id=m.client_id
               WHERE m.client_id=:1 AND m.status='Active' FOR UPDATE OF m.id""",
            [client_id]
        )
        row = await cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="No active membership found")
        mem_db_id, membership_id, name, phone = row
        new_expiry = (today_ist() + timedelta(days=365)).strftime('%Y-%m-%d')
        await cursor.execute(
            """UPDATE /*+ DISABLE_PARALLEL_DML */ memberships
               SET expiry_date=TO_DATE(:1,'YYYY-MM-DD'),
                   start_date=TO_DATE(:2,'YYYY-MM-DD')
               WHERE id=:3""",
            [new_expiry, today_ist().strftime('%Y-%m-%d'), mem_db_id]
        )
        if fee > 0:
            entry_id, bill_client_id, _n, _p = await _membership_fee_bill(
                cursor, name, phone, membership_id, fee, data.get("pay_method") or "Cash",
                int(current_user["id"]), renewal=True)
        await db.commit()
    except HTTPException:
        try: await db.rollback()
        except Exception: pass
        raise
    except Exception as e:
        try: await db.rollback()
        except Exception: pass
        logger.error(f"Renewal for client {client_id} failed, nothing saved: {e}")
        raise HTTPException(status_code=500, detail="Could not renew the membership. Nothing was saved. Please try again.")
    if entry_id:
        _send_fee_bill_whatsapp(background_tasks, phone, name, membership_id, fee, entry_id, bill_client_id)
    return {"renewed": True, "new_expiry": new_expiry, "fee_entry_id": entry_id}


@router.put("/{client_id}/membership")
async def update_membership_dates(
    client_id: int,
    data: dict,
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """Edit an existing active membership's start_date/expiry_date."""
    cursor = db.cursor()
    await cursor.execute(
        "SELECT id FROM memberships WHERE client_id=:1 AND status='Active'",
        [client_id]
    )
    row = await cursor.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="No active membership found")
    mem_db_id = row[0]

    from datetime import datetime as _dt
    fields = []
    values = []
    if data.get('start_date'):
        try:
            _dt.strptime(data['start_date'], '%Y-%m-%d')
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid start_date, expected YYYY-MM-DD")
        fields.append(f"start_date=TO_DATE(:{len(values)+1},'YYYY-MM-DD')")
        values.append(data['start_date'])
    if data.get('expiry_date'):
        try:
            _dt.strptime(data['expiry_date'], '%Y-%m-%d')
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid expiry_date, expected YYYY-MM-DD")
        fields.append(f"expiry_date=TO_DATE(:{len(values)+1},'YYYY-MM-DD')")
        values.append(data['expiry_date'])
    if data.get('membership_id'):
        new_mid = data['membership_id'].strip().upper()
        if not new_mid:
            raise HTTPException(status_code=400, detail="Membership ID cannot be blank")
        fields.append(f"membership_id=:{len(values)+1}")
        values.append(new_mid)
    if not fields:
        raise HTTPException(status_code=400, detail="No valid fields provided")

    values.append(mem_db_id)
    try:
        await cursor.execute(
            f"UPDATE memberships SET {','.join(fields)} WHERE id=:{len(values)}",
            values
        )
    except oracledb.IntegrityError:
        raise HTTPException(status_code=400, detail="That Membership ID is already in use by another member")
    await db.commit()
    return {"updated": True}


@router.put("/{client_id}/membership/points")
async def update_points(
    client_id: int,
    data: dict,
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    cursor = db.cursor()
    await cursor.execute(
        "SELECT id, beauty_points, lifetime_points FROM memberships WHERE client_id=:1 AND status='Active'",
        [client_id]
    )
    row = await cursor.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="No active membership")
    mem_id = row[0]
    action = data.get('action', 'add')
    try:
        points = int(data.get('points', 0))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Enter a whole number of points")
    # Add / redeem must be a real amount; 'set' (make the balance equal to
    # this) may be 0 but never minus.
    if (action in ('add', 'redeem') and points <= 0) or points < 0:
        raise HTTPException(status_code=400, detail="Points must be more than 0")

    # Read TRUE current balance from log (not stale DB column)
    await cursor.execute(
        """SELECT NVL(SUM(CASE WHEN entry_type='redeem' THEN -points ELSE points END),0)
           FROM beauty_points_log WHERE membership_id=:1""",
        [mem_id]
    )
    log_row = await cursor.fetchone()
    true_balance = max(0, int(log_row[0] or 0)) if log_row else 0

    if action == 'redeem':
        if points > true_balance:
            raise HTTPException(status_code=400, detail=f"Insufficient points. Balance: {true_balance}")

    # 'set' means "make the balance equal to `points`" — the ledger only
    # understands add/redeem deltas, so convert the target into a delta
    # here rather than inserting a raw 'set' row (which the SUM in
    # log_balance would otherwise silently treat as another addition).
    log_action = action
    log_points = points
    if action == 'set':
        delta = points - true_balance
        if delta == 0:
            return {"beauty_points": true_balance, "lifetime_points": row[2]}
        log_action = 'add' if delta > 0 else 'redeem'
        log_points = abs(delta)

    # Insert into log FIRST
    await cursor.execute(
        """INSERT INTO beauty_points_log
               (membership_id, entry_type, points, reference_inv, notes)
           VALUES (:1,:2,:3,:4,:5)""",
        [mem_id, log_action, log_points,
         data.get('invoice', '') or '',
         (data.get('notes', '') or '') + (f' (balance set to {points})' if action=='set' else '')]
    )
    # Sync DB beauty_points from log (source of truth)
    await db.commit()
    # Re-read correct balance directly from log (source of truth)
    await cursor.execute(
        """SELECT
               NVL(SUM(CASE WHEN l.entry_type='redeem' THEN -l.points ELSE l.points END), 0) as balance,
               NVL(SUM(CASE WHEN l.entry_type!='redeem' THEN l.points ELSE 0 END), 0) as earned
           FROM beauty_points_log l WHERE l.membership_id=:1""",
        [mem_id]
    )
    log_row = await cursor.fetchone()
    final_balance = max(0, int(log_row[0] or 0))
    final_earned = int(log_row[1] or 0)
    # Write correct values back to DB
    await cursor.execute(
        "UPDATE memberships SET beauty_points=:1, lifetime_points=:2 WHERE id=:3",
        [final_balance, final_earned, mem_id]
    )
    await db.commit()
    return {"beauty_points": final_balance, "lifetime_points": final_earned}