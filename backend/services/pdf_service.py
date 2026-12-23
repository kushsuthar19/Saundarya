"""
PDF invoice generation — fixed all issues:
1. Bridal: person_count field (NUMBER in Oracle, not string)
2. Bridal: pkg_detail shows in Package column
3. Bridal: Due Amount visible with white text on dark green
4. Bridal: Footer address fully readable (white on green)
5. Bridal: balance recalculated correctly
6. Booked functions highlighted in table
"""
import io
import os
from datetime import date, datetime
from backend.core.ist import today_ist, now_ist
from backend.core.payments import pay_amounts, describe as describe_payment
from typing import List, Dict, Any

from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.lib import colors
from reportlab.platypus import (
    SimpleDocTemplate, Table, TableStyle,
    Paragraph, Spacer, PageBreak, Image
)
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.enums import TA_CENTER, TA_RIGHT, TA_LEFT

LOGO_PATH = os.path.normpath(os.path.join(
    os.path.dirname(__file__), "..", "..", "frontend", "logo.jpg"
))

DARK_GREEN  = colors.HexColor("#1A4A3A")
GOLD        = colors.HexColor("#9A7B2C")
LIGHT_GOLD  = colors.HexColor("#C8A84B")
WHITE       = colors.white
BLACK       = colors.black
LIGHT_GRAY  = colors.HexColor("#F7F7F7")
MED_GRAY    = colors.HexColor("#DDDDDD")
TEXT_GRAY   = colors.HexColor("#555555")
GREEN_LIGHT = colors.HexColor("#E8F5EE")
RED_COLOR   = colors.HexColor("#C0392B")

M = 14 * mm


def S(name, **kw):
    d = dict(fontName="Helvetica", fontSize=10, textColor=BLACK, leading=14)
    d.update(kw); return ParagraphStyle(name, **d)

def SB(name, **kw):
    kw.setdefault("fontName", "Helvetica-Bold"); return S(name, **kw)


def _fmt_time12(t):
    """'HH:MM' (24-hour, straight from an <input type=time>) -> 'h:mm AM/PM'."""
    if not t:
        return ""
    try:
        h, m = str(t).split(":")[:2]
        h = int(h)
        ampm = "AM" if h < 12 else "PM"
        h = h % 12 or 12
        return f"{h}:{m.zfill(2)} {ampm}"
    except Exception:
        return str(t)


def _payment_note_html(payments) -> str:
    """One small grey sub-line per recorded payment (date + method), meant
    to be appended under the bill table's 'Advance' row via <br/> — replaces
    the earlier standalone 'Payment History' table, which read as its own
    confusing extra section rather than context on the Advance line itself.
    Returns '' when there's nothing recorded yet."""
    if not payments:
        return ""
    lines = []
    for p in payments:
        pd = p.get("payment_date")
        if isinstance(pd, date):
            pd_str = pd.strftime("%d %b %Y")
        elif pd:
            try:    pd_str = datetime.strptime(str(pd)[:10], "%Y-%m-%d").strftime("%d %b %Y")
            except: pd_str = str(pd)
        else:
            pd_str = ""
        method = describe_payment(p.get("pay_method"), p.get("amount")) if p.get("pay_method") else ""
        amt = p.get("amount")
        amt_str = f"Rs.{int(amt):,} — " if amt else ""
        lines.append(f'<font size="7.5" color="#777777">({amt_str}{pd_str}, {method})</font>')
    return "<br/>" + "<br/>".join(lines)


def _payment_rows(advance, payments, BL, BV) -> list:
    """Bill-table rows for what has been paid on a bridal booking: the
    first payment as 'Advance' (with its date and method), then every later
    payment (due payment, final payment, advance raised or lowered on edit)
    as its own row. The rows add up to advance_paid, so Grand Total and Due
    Amount are unchanged. With no recorded payments, one 'Advance' row."""
    def _amt(p):
        try:    return float(p.get("amount") or 0)
        except: return 0.0
    if not payments:
        return [[Paragraph("<b>Advance</b>", BL), Paragraph(f"Rs.{int(advance):,}", BV)]]
    later = payments[1:]
    first_amt = advance - sum(_amt(p) for p in later)
    if first_amt < 0:
        # Recorded payments don't add up to the booking's paid amount (old
        # data): keep the single Advance line with every payment under it.
        return [[Paragraph(f"<b>Advance</b>{_payment_note_html(payments)}", BL),
                 Paragraph(f"Rs.{int(advance):,}", BV)]]
    first = dict(payments[0]); first["amount"] = None
    rows = [[Paragraph(f"<b>Advance</b>{_payment_note_html([first])}", BL),
             Paragraph(f"Rs.{int(first_amt):,}", BV)]]
    for p in later:
        a = _amt(p)
        label = p.get("payment_type") or "Payment"
        if a < 0:
            label = "Advance Reduced"
        elif label == "Advance":
            label = "Advance (added)"
        q = dict(p); q["amount"] = None
        amt_txt = f"- Rs.{int(abs(a)):,}" if a < 0 else f"Rs.{int(a):,}"
        rows.append([Paragraph(f"<b>{label}</b>{_payment_note_html([q])}", BL),
                     Paragraph(amt_txt, BV)])
    return rows


def _header(booking_type=""):
    if os.path.exists(LOGO_PATH):
        logo_img = Image(LOGO_PATH, width=26*mm, height=25*mm)
        logo_img.hAlign = "LEFT"
        logo = [logo_img]
    else:
        # Fallback if the logo file is missing — keep invoices working
        logo = [
            Paragraph("<b>Saundarya</b>",
                      S("ln", fontName="Helvetica-Bold", fontSize=26, textColor=GOLD)),
            Paragraph("Beauty Care",
                      S("ls", fontSize=9, textColor=TEXT_GRAY, leading=13)),
        ]
    # Booking type shown in phone box on right
    phone = [
        Paragraph("96621 35422",
                  SB("p1", fontSize=11, textColor=WHITE, alignment=TA_RIGHT)),
        Paragraph("9723044589",
                  S("p2", fontSize=11, textColor=WHITE, alignment=TA_RIGHT)),
    ]
    if booking_type:
        phone.insert(0, Paragraph(booking_type.upper(),
                                   SB("bt", fontSize=8, textColor=LIGHT_GOLD,
                                      alignment=TA_RIGHT, leading=12)))
    t = Table([[logo, phone]], colWidths=[118*mm, 64*mm])
    t.setStyle(TableStyle([
        ("VALIGN",        (0,0),(-1,-1),"MIDDLE"),
        ("TOPPADDING",    (0,0),(-1,-1),0),
        ("BOTTOMPADDING", (0,0),(-1,-1),0),
        ("BACKGROUND",    (1,0),(1,0),  DARK_GREEN),
        ("LEFTPADDING",   (1,0),(1,0),  12),
        ("RIGHTPADDING",  (1,0),(1,0),  12),
        ("TOPPADDING",    (1,0),(1,0),  10),
        ("BOTTOMPADDING", (1,0),(1,0),  10),
    ]))
    return t


def _footer():
    addr  = Paragraph(
        "12, Vishnuprashad Society, Outside Panigate, Waghodiya Road, Vadodara",
        S("fa", fontSize=9, textColor=WHITE))
    brand = Paragraph("Saundarya Beauty Care",
                      SB("fb", fontSize=11, textColor=LIGHT_GOLD, alignment=TA_RIGHT))
    t = Table([[addr, brand]], colWidths=[118*mm, 64*mm])
    t.setStyle(TableStyle([
        ("BACKGROUND",    (0,0),(-1,-1), DARK_GREEN),
        ("VALIGN",        (0,0),(-1,-1), "MIDDLE"),
        ("TOPPADDING",    (0,0),(-1,-1), 9),
        ("BOTTOMPADDING", (0,0),(-1,-1), 9),
        ("LEFTPADDING",   (0,0),(0,0),   10),
        ("RIGHTPADDING",  (1,0),(1,0),   10),
    ]))
    return t


# ── Bridal Terms & Conditions page ───────────────────────
# Static second page appended to every Bride/Groom/Sider invoice (including
# the individual sider add-on mini invoice) — same fixed content every
# time, not tied to the specific booking.
_TC_BULLETS = [
    "A booking amount of 30% of the total package value is mandatory.",
    "The full remaining package amount must be paid by the client at the bride's final sitting.",
    "If there are any changes in the booked package, the difference amount cannot be refunded or adjusted against any other service.",
    "Any damage or loss to jewellery provided by the salon will be charged at its full value.",
    "Please double-check all jewellery before taking it from the salon.",
    "If you take any jewellery or accessories from the salon, it must be returned within 24 hours.",
    "If the items are not returned within 24 hours, the full value of those items will be charged.",
    "No additional services or discounts will be provided on complimentary items included in any package.",
]


def _terms_conditions_page() -> list:
    flow = [PageBreak()]

    title_inner = Table(
        [[Paragraph("<b>Terms &amp; Conditions</b>",
                     S("tc_title", fontSize=14, textColor=WHITE, alignment=TA_CENTER))]],
        colWidths=[75*mm]
    )
    title_inner.setStyle(TableStyle([
        ("BACKGROUND",    (0,0),(-1,-1), DARK_GREEN),
        ("TOPPADDING",    (0,0),(-1,-1), 8),
        ("BOTTOMPADDING", (0,0),(-1,-1), 8),
    ]))
    title_wrap = Table([[title_inner]], colWidths=[182*mm])
    title_wrap.setStyle(TableStyle([("ALIGN", (0,0),(-1,-1), "CENTER")]))
    flow.append(title_wrap)
    flow.append(Spacer(1, 10*mm))

    bullet_style = S("tcb", fontSize=11, leading=16, leftIndent=14,
                      firstLineIndent=-14, spaceAfter=10)
    for term in _TC_BULLETS:
        flow.append(Paragraph(f"•  {term}", bullet_style))

    flow.append(Spacer(1, 6*mm))
    blank_rows = [[""] for _ in range(14)]
    blank_lines = Table(blank_rows, colWidths=[182*mm], rowHeights=[8*mm]*14)
    line_style = [
        ("TOPPADDING",    (0,0),(-1,-1), 0),
        ("BOTTOMPADDING", (0,0),(-1,-1), 0),
        ("LEFTPADDING",   (0,0),(-1,-1), 0),
        ("RIGHTPADDING",  (0,0),(-1,-1), 0),
    ]
    for r in range(14):
        line_style.append(("LINEBELOW", (0,r),(0,r), 0.6, MED_GRAY, None, (1,2)))
    blank_lines.setStyle(TableStyle(line_style))
    flow.append(blank_lines)

    flow.append(Spacer(1, 8*mm))
    caption = Table(
        [["", Paragraph("<i>*Terms &amp; Conditions Applied.</i>",
                         S("tc_cap", fontSize=10, alignment=TA_CENTER, textColor=TEXT_GRAY)), ""]],
        colWidths=[55*mm, 72*mm, 55*mm]
    )
    caption.setStyle(TableStyle([
        ("VALIGN",        (0,0),(-1,-1), "MIDDLE"),
        ("LINEBELOW",     (0,0),(0,0),   0.8, DARK_GREEN),
        ("LINEBELOW",     (2,0),(2,0),   0.8, DARK_GREEN),
        ("TOPPADDING",    (0,0),(-1,-1), 4),
        ("BOTTOMPADDING", (0,0),(-1,-1), 4),
    ]))
    flow.append(caption)
    return flow


# ── Daily invoice ─────────────────────────────────────────
def generate_daily_invoice(entry: Dict[str, Any],
                           items: List[Dict[str, Any]]) -> bytes:
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4,
                            leftMargin=M, rightMargin=M,
                            topMargin=10*mm, bottomMargin=10*mm)
    story = _daily_story(entry, items)
    doc.build(story)
    return buf.getvalue()


def _daily_story(entry, items):
    story = []
    story.append(_header())
    story.append(Spacer(1, 5*mm))

    ttl = Table([[Paragraph("SERVICES",
                            SB("st", fontSize=13, textColor=WHITE, alignment=TA_CENTER))]],
                colWidths=[100*mm])
    ttl.setStyle(TableStyle([
        ("BACKGROUND",    (0,0),(-1,-1), DARK_GREEN),
        ("TOPPADDING",    (0,0),(-1,-1), 7),
        ("BOTTOMPADDING", (0,0),(-1,-1), 7),
    ]))
    story.append(Table([[Spacer(1,1), ttl, Spacer(1,1)]], colWidths=[37*mm,108*mm,37*mm]))
    story.append(Spacer(1, 5*mm))

    ed = entry.get("entry_date")
    if isinstance(ed, date):
        ds = ed.strftime("%d/%m/%Y"); dy = ed.strftime("%A")
    else:
        ds = str(ed or ""); dy = ""

    story.append(Table([[
        Paragraph(f"<b>Date:</b>  {ds}", S("m1")),
        Paragraph(f"<b>Invoice:</b>  {entry.get('inv_no','')}", SB("m2", textColor=DARK_GREEN)),
        Paragraph(f"<b>Day:</b>  {dy}", S("m3")),
    ]], colWidths=[60*mm, 72*mm, 50*mm]))
    story.append(Spacer(1, 2*mm))
    story.append(Paragraph(
        f"<b>Client:</b>  {entry.get('client_name','')}   |   "
        f"<b>Phone:</b>  {entry.get('phone','') or '—'}   |   "
        f"<b>Payment:</b>  {describe_payment(entry.get('pay_method') or 'Cash', entry.get('net_total', 0))}",
        S("ci")))
    story.append(Spacer(1, 4*mm))

    COL = [14*mm, 132*mm, 36*mm]
    TH = SB("th", fontSize=9, textColor=WHITE, alignment=TA_CENTER)
    rows = [[
        Paragraph("<b>Sr.</b>", TH),
        Paragraph("<b>Service / Work Done</b>", SB("th2", fontSize=9, textColor=WHITE)),
        Paragraph("<b>Amount (Rs)</b>", SB("th3", fontSize=9, textColor=WHITE, alignment=TA_RIGHT)),
    ]]
    # A service split between several staff (e.g. "Pedicure" done by 2
    # people) is stored as separate line items so each staff member's
    # share counts correctly internally, but the client just needs one
    # "Pedicure" line with the combined amount — not the same name
    # repeated once per staff member. Only rows sharing the same
    # split_group (set by the actual Split action) are merged — two
    # unrelated rows that merely happen to share a service name (e.g.
    # two separate Threading charges) are never merged with each other.
    merged = {}
    merged_order = []
    for idx, it in enumerate(items):
        name = it.get("service_name", "")
        qty = it.get("qty", 1); price = it.get("price", 0)
        group = it.get("split_group")
        key = group if group else f"__row{idx}"
        if key not in merged:
            merged[key] = {"name": name, "qty": 0, "total": 0.0, "is_split": bool(group)}
            merged_order.append(key)
        merged[key]["qty"] += qty
        merged[key]["total"] += price * qty

    for i, key in enumerate(merged_order, 1):
        g = merged[key]
        # No "xN" for a split service — the client should just see the
        # service name once, not anything hinting it was split between
        # staff. A genuine single line with qty > 1 (someone ordered 2 of
        # the same thing) still shows its real quantity as before.
        disp_name = g["name"] + (f" x{g['qty']}" if (g['qty'] > 1 and not g["is_split"]) else "")
        rows.append([
            Paragraph(str(i), S("sr", alignment=TA_CENTER)),
            Paragraph(disp_name, S("sn")),
            # A "Less: appointment advance" line is minus
            Paragraph(f"- Rs.{int(abs(g['total'])):,}" if g['total'] < 0 else f"Rs.{int(g['total']):,}",
                      S("am", alignment=TA_RIGHT)),
        ])
    if not merged_order:
        # A bill with no service lines (bridal advance BR-ADV, due payment
        # BR-DUE, adjustment BR-ADJ): show what it was for and its amount.
        merged_order.append("__bill")
        rows.append([
            Paragraph("1", S("sr", alignment=TA_CENTER)),
            Paragraph(str(entry.get("services") or entry.get("visit_type") or "Payment"), S("sn")),
            Paragraph(f"Rs.{int(float(entry.get('gross_total', 0) or 0)):,}", S("am", alignment=TA_RIGHT)),
        ])
    while len(rows) <= 6:
        rows.append(["", "", ""])

    svc = Table(rows, colWidths=COL, repeatRows=1)
    svc.setStyle(TableStyle([
        ("BACKGROUND",    (0,0),(-1,0),  DARK_GREEN),
        ("ROWBACKGROUNDS",(0,1),(-1,-1), [WHITE, LIGHT_GRAY]),
        ("GRID",          (0,0),(-1,-1), 0.4, MED_GRAY),
        ("TOPPADDING",    (0,0),(-1,-1), 6),
        ("BOTTOMPADDING", (0,0),(-1,-1), 6),
        ("LEFTPADDING",   (0,0),(-1,-1), 5),
        ("ALIGN",         (2,0),(2,-1),  "RIGHT"),
        ("ALIGN",         (0,0),(0,-1),  "CENTER"),
    ]))
    story.append(svc)
    story.append(Spacer(1, 4*mm))

    gross = float(entry.get("gross_total", 0))
    disc  = float(entry.get("discount", 0))
    net   = float(entry.get("net_total", 0))
    # Shared payment reading (backend/core/payments.py): real split amounts,
    # GPay/UPI and Bank Transfer count as online.
    pm_raw = (entry.get("pay_method") or "Cash").strip()
    # An old bare "Split" (saved with no amounts) was paid in full, but how
    # it was split is unknown: show one "Received (Split)" line for the whole
    # net and Pending 0, without guessing Cash/UPI parts.
    bare_split = pm_raw == "Split"
    paid  = pay_amounts(pm_raw, net)
    cash  = paid["cash"]
    onl   = paid["upi"] + paid["card"]
    pend  = 0 if bare_split else max(0, net - cash - onl)

    tr = [
        [Paragraph("Total Services", S("tl")),
         Paragraph(str(len(merged_order)),  SB("tv", alignment=TA_RIGHT))],
        [Paragraph("Total Amount",   S("tl")),
         Paragraph(f"Rs.{int(gross):,}", SB("tv", alignment=TA_RIGHT))],
    ]
    if disc > 0:
        tr.append([Paragraph("Discount", S("tl")),
                   Paragraph(f"- Rs.{int(disc):,}", SB("dv", alignment=TA_RIGHT, textColor=RED_COLOR))])
    if bare_split:
        tr.append([Paragraph("Received (Split)", S("tl")),
                   Paragraph(f"Rs.{int(net):,}", SB("tv", alignment=TA_RIGHT))])
    else:
        tr += [
            [Paragraph("Cash Received",   S("tl")),
             Paragraph(f"Rs.{int(cash):,}", SB("tv", alignment=TA_RIGHT))],
            [Paragraph("Online Received", S("tl")),
             Paragraph(f"Rs.{int(onl):,}", SB("tv", alignment=TA_RIGHT))],
        ]
    tr += [
        [Paragraph("<b>Pending Amount</b>",
                   SB("pl", textColor=BLACK if pend==0 else RED_COLOR)),
         Paragraph(f"<b>Rs.{int(pend):,}</b>",
                   SB("pv", alignment=TA_RIGHT,
                      textColor=DARK_GREEN if pend==0 else RED_COLOR))],
    ]
    tot = Table(tr, colWidths=[132*mm, 50*mm])
    tot.setStyle(TableStyle([
        ("BOX",          (0,0),(-1,-1), 0.8, DARK_GREEN),
        ("LINEBELOW",    (0,0),(-1,-2), 0.4, MED_GRAY),
        ("BACKGROUND",   (0,-1),(-1,-1), GREEN_LIGHT),
        ("TOPPADDING",   (0,0),(-1,-1), 6),
        ("BOTTOMPADDING",(0,0),(-1,-1), 6),
        ("LEFTPADDING",  (0,0),(0,-1),  10),
        ("RIGHTPADDING", (1,0),(1,-1),  10),
        ("ALIGN",        (1,0),(1,-1),  "RIGHT"),
    ]))
    story.append(tot)
    story.append(Spacer(1, 4*mm))
    if entry.get("remarks"):
        story.append(Paragraph(f"<i>Note: {entry['remarks']}</i>",
                               S("note", fontSize=9, textColor=TEXT_GRAY)))
        story.append(Spacer(1, 3*mm))
    story.append(Spacer(1, 3*mm))
    story.append(_footer())
    return story


# ── Bridal invoice ────────────────────────────────────────
def generate_bridal_invoice(booking: Dict[str, Any],
                             functions: List[Dict[str, Any]]) -> bytes:
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4,
                            leftMargin=M, rightMargin=M,
                            topMargin=8*mm, bottomMargin=8*mm)
    story = []
    btype = booking.get("booking_type", "Bride")
    story.append(_header(btype))
    story.append(Spacer(1, 5*mm))

    # The date printed here is the booking date (when it was made/advance
    # paid), not the day the PDF happens to be downloaded — a booking made
    # 02/08 shouldn't show whatever today's date is just because the PDF
    # was re-downloaded weeks later.
    bd = booking.get("booking_date")
    if isinstance(bd, date):
        today = bd.strftime("%d/%m/%Y")
    elif bd:
        try:    today = datetime.strptime(str(bd)[:10], "%Y-%m-%d").strftime("%d/%m/%Y")
        except: today = str(bd)
    else:
        today = now_ist().strftime("%d/%m/%Y")
    job_no = booking.get("job_no", "")
    story.append(Table([[
        Paragraph(f"<b>Job No.:</b>  {job_no}", SB("jn", fontSize=11)),
        Paragraph(f"<b>Date:</b>  {today}",
                  SB("jd", fontSize=11, alignment=TA_RIGHT)),
    ]], colWidths=[95*mm, 87*mm]))
    story.append(Spacer(1, 5*mm))

    # Client info
    wd = booking.get("wedding_date")
    if isinstance(wd, date):
        wd_str = wd.strftime("%d/%m/%Y")
    elif wd:
        try:    wd_str = datetime.strptime(str(wd)[:10], "%Y-%m-%d").strftime("%d/%m/%Y")
        except: wd_str = str(wd)
    else:
        wd_str = ""

    def dotted(label, value):
        dots = "." * max(5, 58 - len(label) - len(str(value)))
        return [Paragraph(f"<b>{label}:</b>  {value}{dots}",
                          S("dl", fontSize=10, leading=13))]

    info_rows = [
        dotted("Wedding Person Name", booking.get("client_name", "")),
        dotted("Wedding Date",        wd_str),
        dotted("Venue",               booking.get("venue") or ""),
    ]
    # Only when there's an actual travel charge — no transport, no line.
    if float(booking.get("transport") or 0) > 0 and booking.get("travel_address"):
        info_rows.append(dotted("Travel Address", booking.get("travel_address")))
    info_rows += [
        dotted("Reference",           booking.get("reference") or ""),
        dotted("Contact",             booking.get("phone") or ""),
    ]
    # Matches the 182mm content width every other table on this page uses
    # (A4 minus the 14mm margins) — it was 176mm before, which ReportLab's
    # default centered table alignment then inset evenly on both sides,
    # making this box's left AND right edges sit inboard of the others.
    info_inner = Table([[r[0]] for r in info_rows], colWidths=[178*mm])
    info_inner.setStyle(TableStyle([
        ("TOPPADDING",    (0,0),(-1,-1), 3),
        ("BOTTOMPADDING", (0,0),(-1,-1), 3),
        ("LEFTPADDING",   (0,0),(-1,-1), 8),
        ("RIGHTPADDING",  (0,0),(-1,-1), 8),
    ]))
    info_box = Table([[info_inner]], colWidths=[182*mm])
    info_box.setStyle(TableStyle([
        ("BOX",           (0,0),(-1,-1), 1.2, DARK_GREEN),
        ("TOPPADDING",    (0,0),(-1,-1), 3),
        ("BOTTOMPADDING", (0,0),(-1,-1), 3),
    ]))
    story.append(info_box)
    story.append(Spacer(1, 5*mm))

    # Function schedule
    STANDARD = [
        "Bridal","Engagement","Reception","Haldi Rasam",
        "Ganesh Pooja","Sangeet","Mahendi","Mamera/Mosadu",
        "Grah Santi Pooja","Party","Baby Shower","Other Function",
    ]
    # A booking can have several Add-on Services rows tied to the same
    # function name — e.g. a Bride's own Sangeet schedule row, PLUS a
    # separate Sider add-on for her Mom and another for her Sister, both
    # also logged against "Sangeet". Those must stay as distinct, clearly
    # attributed line items (who each charge is for) rather than being
    # merged into one combined row by function name, which would silently
    # drop all but one person's name/amount. So split add-on rows out from
    # the plain schedule rows up front, and only merge-by-name the latter.
    def _is_addon_row(fn):
        # A named person (Add-on For) is enough on its own — the price may
        # not be decided yet, but who's included shouldn't be lost because
        # of that. Only a bare function with no name, item, or amount is
        # safe to merge with another same-named row.
        return bool(fn.get("addon_item")) or float(fn.get("addon_amount") or 0) > 0 or bool((fn.get("person_name") or "").strip())
    addon_rows = [fn for fn in functions if _is_addon_row(fn)]
    schedule_fns = [fn for fn in functions if not _is_addon_row(fn)]

    fn_map: Dict[str, Dict] = {}
    extra: List[str] = []
    for fn in schedule_fns:
        nm = (fn.get("function_name") or "").strip()
        if not nm:
            continue
        if nm not in fn_map:
            fn_map[nm] = dict(fn)
            if nm not in STANDARD:
                extra.append(nm)
            continue
        existing = fn_map[nm]
        for k in ("fn_date", "fn_time", "person_count", "pkg_detail", "artist_name"):
            if not existing.get(k) and fn.get(k):
                existing[k] = fn.get(k)

    # Only list functions that were actually booked — an empty checklist row
    # for every standard function type the client never chose just clutters
    # the invoice (e.g. a Bride who only booked "Bridal" doesn't need 10
    # blank rows for Engagement/Reception/Haldi/etc. printed underneath it).
    all_fn = [nm for nm in (STANDARD + extra) if nm in fn_map]
    TH_W = SB("fth", fontSize=9, textColor=WHITE, alignment=TA_CENTER, leading=11)
    fn_data = [[
        Paragraph("<b>Function</b>", SB("fh0", fontSize=9, textColor=WHITE, leading=11)),
        Paragraph("<b>Date</b>",    TH_W),
        Paragraph("<b>Timing</b>",  TH_W),
        Paragraph("<b>Person</b>",  TH_W),
        Paragraph("<b>Package</b>", TH_W),
    ]]

    def _fmt_short_date(fd):
        if isinstance(fd, date):
            return fd.strftime("%d/%m/%y")
        if fd:
            try:    return datetime.strptime(str(fd)[:10], "%Y-%m-%d").strftime("%d/%m/%y")
            except: return str(fd)
        return ""

    booked_rows = []
    for idx, fn_name in enumerate(all_fn):
        fn  = fn_map.get(fn_name, {})
        is_booked = fn_name in fn_map
        fd_str = _fmt_short_date(fn.get("fn_date"))

        # person_count is NUMBER in Oracle
        pc = fn.get("person_count")
        pc_str = str(int(pc)) if (pc is not None and pc != "") else ""

        pkg = fn.get("pkg_detail") or ""

        fn_data.append([
            Paragraph(
                f"<b>{fn_name}:</b>" if is_booked else f"{fn_name}:",
                SB("fnb", fontSize=9, textColor=DARK_GREEN, leading=11)
                if is_booked else S("fnr", fontSize=9, leading=11)
            ),
            Paragraph(fd_str,                    S("fd", fontSize=9, alignment=TA_CENTER, leading=11)),
            Paragraph(_fmt_time12(fn.get("fn_time")),   S("ft", fontSize=9, alignment=TA_CENTER, leading=11)),
            Paragraph(pc_str,                    S("fp", fontSize=9, alignment=TA_CENTER, leading=11)),
            Paragraph(pkg,                       S("fpk", fontSize=9, leading=11)),
        ])
        if is_booked:
            booked_rows.append(idx + 1)   # +1 for header row

    fn_cols = [46*mm, 36*mm, 32*mm, 26*mm, 42*mm]
    fn_tbl  = Table(fn_data, colWidths=fn_cols, repeatRows=1)
    style_cmds = [
        ("BACKGROUND",    (0,0),(-1,0),  DARK_GREEN),
        ("TEXTCOLOR",     (0,0),(-1,0),  WHITE),
        ("GRID",          (0,0),(-1,-1), 0.4, MED_GRAY),
        ("BOX",           (0,0),(-1,-1), 0.8, DARK_GREEN),
        ("TOPPADDING",    (0,0),(-1,-1), 3),
        ("BOTTOMPADDING", (0,0),(-1,-1), 3),
        ("LEFTPADDING",   (0,0),(-1,-1), 5),
        ("RIGHTPADDING",  (0,0),(-1,-1), 5),
        ("VALIGN",        (0,0),(-1,-1), "MIDDLE"),
    ]
    for r in booked_rows:
        style_cmds.append(("BACKGROUND", (0,r),(-1,r), GREEN_LIGHT))
    fn_tbl.setStyle(TableStyle(style_cmds))
    story.append(fn_tbl)
    story.append(Spacer(1, 5*mm))

    # Add-on Services — e.g. a Sider makeup package for the Bride/Groom's
    # Mom, Sister, Brother etc., each billed on this SAME invoice. Listed
    # as its own table (not merged into the schedule above) so every
    # person's charge stays individually visible even when several share
    # the same function name.
    if addon_rows:
        AH = SB("ah", fontSize=9, textColor=WHITE, alignment=TA_CENTER)
        addon_data = [[
            Paragraph("<b>For</b>",      AH),
            Paragraph("<b>Function</b>", AH),
            Paragraph("<b>Date</b>",     AH),
            Paragraph("<b>Timing</b>",   AH),
            Paragraph("<b>Item</b>",     AH),
            Paragraph("<b>Amount</b>",   AH),
        ]]
        for fn in addon_rows:
            addon_data.append([
                Paragraph(fn.get("person_name") or "—", S("af", fontSize=9, alignment=TA_CENTER)),
                Paragraph(fn.get("function_name") or "—", S("afn", fontSize=9, alignment=TA_CENTER)),
                Paragraph(_fmt_short_date(fn.get("fn_date")), S("afd", fontSize=9, alignment=TA_CENTER)),
                Paragraph(_fmt_time12(fn.get("fn_time")), S("aft", fontSize=9, alignment=TA_CENTER)),
                Paragraph(fn.get("addon_item") or "Add-on", S("ai", fontSize=9)),
                Paragraph(f"Rs.{int(float(fn.get('addon_amount') or 0)):,}",
                          SB("aa", fontSize=9, alignment=TA_CENTER)),
            ])
        addon_tbl = Table(addon_data, colWidths=[30*mm, 30*mm, 24*mm, 22*mm, 44*mm, 32*mm])
        addon_tbl.setStyle(TableStyle([
            ("BACKGROUND",    (0,0),(-1,0),  DARK_GREEN),
            ("TEXTCOLOR",     (0,0),(-1,0),  WHITE),
            ("GRID",          (0,0),(-1,-1), 0.4, MED_GRAY),
            ("BOX",           (0,0),(-1,-1), 0.8, DARK_GREEN),
            ("TOPPADDING",    (0,0),(-1,-1), 3),
            ("BOTTOMPADDING", (0,0),(-1,-1), 3),
        ]))
        story.append(Paragraph("<b>Add-on Services</b>", SB("aoh", fontSize=10, textColor=DARK_GREEN)))
        story.append(Spacer(1, 2*mm))
        story.append(addon_tbl)
        story.append(Spacer(1, 5*mm))

    payments = booking.get("payments") or []

    notes = (booking.get("notes") or "").strip()
    if notes:
        story.append(Paragraph("<b>Notes</b>", SB("nth", fontSize=10, textColor=DARK_GREEN)))
        story.append(Spacer(1, 2*mm))
        story.append(Paragraph(notes, SB("ntv", fontSize=9.5, leading=13)))
        story.append(Spacer(1, 5*mm))

    # Billing
    pkg_amt    = float(booking.get("pkg_amount",  0))
    transport  = float(booking.get("transport",   0))
    discount   = float(booking.get("discount",    0))
    advance    = float(booking.get("advance_paid",0))
    addon_total = sum(float(fn.get("addon_amount") or 0) for fn in functions)
    balance    = max(0, pkg_amt + transport + addon_total - discount - advance)

    grand_total = pkg_amt + transport + addon_total - discount

    BL = SB("bl", fontSize=10, alignment=TA_RIGHT, leading=12)
    BV = S("bv",  fontSize=10, alignment=TA_CENTER, leading=12)
    bill_rows = [
        [Paragraph("<b>Package Amount</b>",         BL),
         Paragraph(f"Rs.{int(pkg_amt):,}",          BV)],
    ]
    if addon_total:
        bill_rows.append(
            [Paragraph("<b>Add-on Packages</b>",    BL),
             Paragraph(f"Rs.{int(addon_total):,}",  BV)])
    if transport:
        bill_rows.append(
            [Paragraph("<b>Outdoor Transportation</b>", BL),
             Paragraph(f"Rs.{int(transport):,}",        BV)])
    if discount:
        bill_rows.append(
            [Paragraph("<b>Discount</b>",               BL),
             Paragraph(f"Rs.{int(discount):,}",         BV)])
    bill_rows += [
        [Paragraph("<b>Grand Total</b>",            BL),
         Paragraph(f"Rs.{int(grand_total):,}",      BV)],
    ]
    bill_rows += _payment_rows(advance, payments, BL, BV)
    bill_rows += [
        [Paragraph("<b>Due Amount</b>",
                   SB("dl2", fontSize=11, textColor=WHITE, alignment=TA_RIGHT)),
         Paragraph(f"<b>Rs.{int(balance):,}</b>",
                   SB("dv2", fontSize=12, textColor=WHITE, alignment=TA_CENTER))],
    ]
    bill_tbl = Table(bill_rows, colWidths=[74*mm, 38*mm])
    bill_tbl.setStyle(TableStyle([
        ("BOX",           (0,0),(-1,-1), 0.8, DARK_GREEN),
        ("LINEBELOW",     (0,0),(-1,-2), 0.4, MED_GRAY),
        ("BACKGROUND",    (0,-1),(-1,-1), DARK_GREEN),
        ("TOPPADDING",    (0,0),(-1,-1), 4),
        ("BOTTOMPADDING", (0,0),(-1,-1), 4),
        ("RIGHTPADDING",  (0,0),(0,-1),  10),
        ("LEFTPADDING",   (1,0),(1,-1),  8),
        ("RIGHTPADDING",  (1,0),(1,-1),  8),
    ]))

    sign_rows = [
        [Paragraph("Customer",
                   S("s1", fontSize=10, textColor=TEXT_GRAY))],
        [Paragraph("Name & Sign  _______________________", S("s2", fontSize=10))],
        [Spacer(1, 10*mm)],
        [Paragraph("Authorised Sign  ___________________", S("s3", fontSize=10))],
    ]
    sign_tbl = Table(sign_rows, colWidths=[80*mm])

    combined = Table([[bill_tbl, Spacer(1,4), sign_tbl]],
                     colWidths=[114*mm, 4*mm, 64*mm])
    combined.setStyle(TableStyle([("VALIGN",(0,0),(-1,-1),"TOP")]))
    story.append(combined)
    story.append(Spacer(1, 6*mm))
    story.append(_footer())
    story.extend(_terms_conditions_page())
    doc.build(story)
    return buf.getvalue()


# ── Batch daily PDF ───────────────────────────────────────
def generate_daily_batch_pdf(entries_with_items: List[Dict[str, Any]],
                              batch_date: date) -> bytes:
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4,
                            leftMargin=M, rightMargin=M,
                            topMargin=10*mm, bottomMargin=10*mm)
    story = []
    for idx, ed in enumerate(entries_with_items):
        if idx > 0:
            story.append(PageBreak())
        story.extend(_daily_story(ed["entry"], ed["items"]))
    doc.build(story)
    return buf.getvalue()


# ══════════════════════════════════════════════════════════
# SIDER INVOICE  — Person | Function | Date | Time | Package | Amount
# All persons on ONE page, compact layout
# ══════════════════════════════════════════════════════════
def generate_sider_invoice(booking: Dict[str, Any],
                            functions: List[Dict[str, Any]]) -> bytes:
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4,
                            leftMargin=M, rightMargin=M,
                            topMargin=8*mm, bottomMargin=8*mm)
    story = []

    story.append(_header("Sider / Guest"))
    story.append(Spacer(1, 4*mm))

    # Job No + Date (compact)
    today  = now_ist().strftime("%d/%m/%Y")
    job_no = booking.get("job_no", "")
    story.append(Table([[
        Paragraph(f"<b>Job No.:</b>  {job_no}", SB("jn", fontSize=10)),
        Paragraph(f"<b>Booking Date:</b>  {today}",
                  SB("jd", fontSize=10, alignment=TA_RIGHT)),
    ]], colWidths=[95*mm, 87*mm]))
    story.append(Spacer(1, 3*mm))

    # Main client info (compact single line)
    story.append(Paragraph(
        f"<b>Contact Name:</b>  {booking.get('client_name','')}   "
        f"|   <b>Phone:</b>  {booking.get('phone','') or '—'}   "
        f"|   <b>Event Date:</b>  {booking.get('wedding_date','') or '—'}",
        S("ci", fontSize=10)
    ))
    story.append(Spacer(1, 4*mm))

    # ── Function table: Person | Function | Date | Time | Package | Amount ──
    TH = SB("th", fontSize=9, textColor=WHITE, alignment=TA_CENTER)
    rows = [[
        Paragraph("<b>Person Name</b>",  TH),
        Paragraph("<b>Function</b>",     TH),
        Paragraph("<b>Date</b>",         TH),
        Paragraph("<b>Time</b>",         TH),
        Paragraph("<b>Package</b>",      TH),
        Paragraph("<b>Amount (Rs)</b>",  SB("th6", fontSize=9, textColor=WHITE, alignment=TA_RIGHT)),
    ]]

    # Parse functions — each row has:
    # function_name = function name (e.g. "Ghrashanti")
    # pkg_detail    = "Person Name - Package Name" (e.g. "Rikesh - UHD Makeup")
    total_amount = 0
    for fn in functions:
        fd = fn.get("fn_date")
        if isinstance(fd, date):
            fd_str = fd.strftime("%d/%m/%y")
        elif fd:
            try:    fd_str = datetime.strptime(str(fd)[:10], "%Y-%m-%d").strftime("%d/%m/%y")
            except: fd_str = str(fd)
        else:
            fd_str = ""

        pkg_raw  = fn.get("pkg_detail") or ""
        fn_name  = fn.get("function_name") or ""

        # Parse "PersonName - PackageName" format
        if " - " in pkg_raw:
            parts    = pkg_raw.split(" - ", 1)
            person   = parts[0].strip()
            pkg_name = parts[1].strip()
        else:
            person   = pkg_raw
            pkg_name = ""

        # Try to extract amount from package name
        # e.g. "UHD Makeup — 15,499" or just use booking total / count
        rows.append([
            Paragraph(person,          S("pn", fontSize=10, fontName="Helvetica-Bold")),
            Paragraph(fn_name,         S("fn2", fontSize=10, textColor=DARK_GREEN,
                                         fontName="Helvetica-Bold")),
            Paragraph(fd_str,          S("fd2", fontSize=10, alignment=TA_CENTER)),
            Paragraph(_fmt_time12(fn.get("fn_time")), S("ft2", fontSize=10, alignment=TA_CENTER)),
            Paragraph(pkg_name,        S("pk2", fontSize=10)),
            Paragraph("",              S("am2", fontSize=10, alignment=TA_RIGHT)),
        ])

    # Add empty rows for signature if very few entries
    min_rows = max(len(functions), 3)
    while len(rows) - 1 < min_rows:
        rows.append(["", "", "", "", "", ""])

    # Column widths — must fit A4 (182mm usable)
    COL = [38*mm, 35*mm, 24*mm, 20*mm, 45*mm, 20*mm]

    fn_tbl = Table(rows, colWidths=COL, repeatRows=1)
    fn_tbl.setStyle(TableStyle([
        ("BACKGROUND",    (0,0), (-1,0),  DARK_GREEN),
        ("TEXTCOLOR",     (0,0), (-1,0),  WHITE),
        ("ROWBACKGROUNDS",(0,1), (-1,-1), [WHITE, LIGHT_GRAY]),
        ("GRID",          (0,0), (-1,-1), 0.5, MED_GRAY),
        ("BOX",           (0,0), (-1,-1), 1.0, DARK_GREEN),
        ("TOPPADDING",    (0,0), (-1,-1), 7),
        ("BOTTOMPADDING", (0,0), (-1,-1), 7),
        ("LEFTPADDING",   (0,0), (-1,-1), 5),
        ("RIGHTPADDING",  (0,0), (-1,-1), 5),
        ("VALIGN",        (0,0), (-1,-1), "MIDDLE"),
        ("ALIGN",         (5,0), (5,-1),  "RIGHT"),
        ("ALIGN",         (2,0), (3,-1),  "CENTER"),
    ]))
    story.append(fn_tbl)
    story.append(Spacer(1, 5*mm))

    # ── Billing summary ───────────────────────────────────
    pkg_amt   = float(booking.get("pkg_amount",  0))
    transport = float(booking.get("transport",   0))
    discount  = float(booking.get("discount",    0))
    advance   = float(booking.get("advance_paid",0))
    balance   = max(0, pkg_amt + transport - discount - advance)

    BL = SB("bl", fontSize=10, alignment=TA_RIGHT)
    BV = S("bv",  fontSize=10, alignment=TA_CENTER, fontName="Helvetica-Bold")

    bill_rows = [
        [Paragraph("<b>Total Amount</b>",           BL),
         Paragraph(f"Rs.{int(pkg_amt):,}",          BV)],
        [Paragraph("<b>Outdoor Transportation</b>", BL),
         Paragraph(f"Rs.{int(transport):,}",        BV)],
        [Paragraph("<b>Discount</b>",               BL),
         Paragraph(f"Rs.{int(discount):,}",         BV)],
        [Paragraph("<b>Advance</b>",                BL),
         Paragraph(f"Rs.{int(advance):,}",          BV)],
        [Paragraph("<b>Due Amount</b>",
                   SB("dl2", fontSize=11, textColor=WHITE, alignment=TA_RIGHT)),
         Paragraph(f"<b>Rs.{int(balance):,}</b>",
                   SB("dv2", fontSize=12, textColor=WHITE, alignment=TA_CENTER))],
    ]
    bill_tbl = Table(bill_rows, colWidths=[74*mm, 38*mm])
    bill_tbl.setStyle(TableStyle([
        ("BOX",           (0,0), (-1,-1), 0.8, DARK_GREEN),
        ("LINEBELOW",     (0,0), (-1,-2), 0.4, MED_GRAY),
        ("BACKGROUND",    (0,-1),(-1,-1), DARK_GREEN),
        ("TOPPADDING",    (0,0), (-1,-1), 6),
        ("BOTTOMPADDING", (0,0), (-1,-1), 6),
        ("RIGHTPADDING",  (0,0), (0,-1),  10),
        ("LEFTPADDING",   (1,0), (1,-1),  8),
        ("RIGHTPADDING",  (1,0), (1,-1),  8),
    ]))

    sign_rows = [
        [Paragraph("Customer Name & Sign", S("s1", fontSize=10, textColor=TEXT_GRAY))],
        [Paragraph("_______________________________", S("s2", fontSize=10))],
        [Spacer(1, 8*mm)],
        [Paragraph("Authorised Sign  _______________", S("s3", fontSize=10))],
    ]
    sign_tbl = Table(sign_rows, colWidths=[80*mm])

    combined = Table([[bill_tbl, Spacer(1,4), sign_tbl]],
                     colWidths=[114*mm, 4*mm, 64*mm])
    combined.setStyle(TableStyle([("VALIGN",(0,0),(-1,-1),"TOP")]))
    story.append(combined)
    story.append(Spacer(1, 5*mm))
    story.append(_footer())

    doc.build(story)
    return buf.getvalue()


# ══════════════════════════════════════════════════════════
# SIDER / GUEST INVOICE — separate layout, 1 page guaranteed
# Name | Function | Date | Time | Package | Amount
# ══════════════════════════════════════════════════════════
def generate_sider_invoice(booking: Dict[str, Any],
                            functions: List[Dict[str, Any]]) -> bytes:
    """
    Compact 1-page invoice for Sider/Guest bookings.
    Each row = one person × one function with package and amount.
    """
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4,
                            leftMargin=M, rightMargin=M,
                            topMargin=8*mm, bottomMargin=8*mm)
    story = []

    story.append(_header("Sider / Guest"))
    story.append(Spacer(1, 4*mm))

    # Job No + Booked On (the actual date the booking/advance was made, not
    # the PDF-generation date — functions can span several different dates
    # for a Sider group, so a single "Event Date" up top would be misleading)
    today  = now_ist().strftime("%d/%m/%Y")
    job_no = booking.get("job_no", "")
    bkd = booking.get("booking_date") or booking.get("created_at")
    if isinstance(bkd, (date, datetime)):
        bkd_str = bkd.strftime("%d/%m/%Y")
    elif bkd:
        try:    bkd_str = datetime.strptime(str(bkd)[:10], "%Y-%m-%d").strftime("%d/%m/%Y")
        except: bkd_str = str(bkd)[:10]
    else:
        bkd_str = today
    story.append(Table([[
        Paragraph(f"<b>Job No.:</b>  {job_no}", SB("jn", fontSize=11)),
        Paragraph(f"<b>Booked On:</b>  {bkd_str}", SB("jd", fontSize=11, alignment=TA_RIGHT)),
    ]], colWidths=[95*mm, 87*mm]))
    story.append(Spacer(1, 3*mm))

    # Client info (compact)
    info = Table([[
        Paragraph(f"<b>Client Group:</b>  {booking.get('client_name','')}", S("ci1")),
        Paragraph(f"<b>Phone:</b>  {booking.get('phone') or '—'}", S("ci2", alignment=TA_RIGHT)),
    ]], colWidths=[95*mm, 87*mm])
    info.setStyle(TableStyle([
        ("BOX",           (0,0),(-1,-1), 0.8, DARK_GREEN),
        ("TOPPADDING",    (0,0),(-1,-1), 6),
        ("BOTTOMPADDING", (0,0),(-1,-1), 6),
        ("LEFTPADDING",   (0,0),(-1,-1), 8),
        ("RIGHTPADDING",  (0,0),(-1,-1), 8),
        ("BACKGROUND",    (0,0),(-1,-1), LIGHT_GRAY),
    ]))
    story.append(info)
    story.append(Spacer(1, 4*mm))

    # ── Main services table ───────────────────────────────
    # Each function row = person | function | date | time | package | amount
    TH  = SB("th", fontSize=9, textColor=WHITE, alignment=TA_CENTER)
    THL = SB("thl", fontSize=9, textColor=WHITE)

    # Columns: # | Person Name | Function | Date | Time | Package | Amount
    COL = [8*mm, 38*mm, 35*mm, 24*mm, 18*mm, 40*mm, 19*mm]

    rows = [[
        Paragraph("<b>#</b>",            TH),
        Paragraph("<b>Person Name</b>",  THL),
        Paragraph("<b>Function</b>",     THL),
        Paragraph("<b>Date</b>",         TH),
        Paragraph("<b>Time</b>",         TH),
        Paragraph("<b>Package</b>",      THL),
        Paragraph("<b>Amount</b>",       SB("tha", fontSize=9, textColor=WHITE, alignment=TA_RIGHT)),
    ]]

    total_amount = 0.0
    for i, fn in enumerate(functions, 1):
        # Data stored as: person_name=person's name, function_name=event, pkg_detail=package, artist_name=amount
        person_nm = str(fn.get("person_name") or "").strip() or "—"
        func_nm   = str(fn.get("function_name") or "").strip() or "—"
        pkg_nm    = str(fn.get("pkg_detail") or "").strip() or "—"

        # Amount stored in artist_name field as string
        amt = 0.0
        amt_str_raw = fn.get("artist_name") or ""
        try:
            amt = float(amt_str_raw) if amt_str_raw else 0.0
        except (ValueError, TypeError):
            amt = 0.0

        # Fallback: map package name to price if amount not stored
        if amt == 0 and pkg_nm and pkg_nm != "—":
            PKG_PRICES = {
                "basic makeup": 2299, "+lashes": 3999, "+extension": 5999,
                "+lens": 7999, "+all": 10500, "hd makeup": 12500,
                "uhd makeup": 15499, "airbrush": 18499,
            }
            for k, v2 in PKG_PRICES.items():
                if k in pkg_nm.lower():
                    amt = float(v2); break

        # Date
        fd = fn.get("fn_date")
        if isinstance(fd, date):
            fd_str = fd.strftime("%d/%m/%y")
        elif fd:
            try:    fd_str = datetime.strptime(str(fd)[:10], "%Y-%m-%d").strftime("%d/%m/%y")
            except: fd_str = str(fd)
        else:
            fd_str = ""

        ft_str = _fmt_time12(fn.get("fn_time"))

        total_amount += amt
        amt_str = f"Rs.{int(amt):,}" if amt > 0 else "—"

        row_bg = LIGHT_GRAY if i % 2 == 0 else WHITE
        rows.append([
            Paragraph(str(i), S("sr", fontSize=9, alignment=TA_CENTER)),
            Paragraph(person_nm or "—",  SB("pn", fontSize=9, textColor=DARK_GREEN)),
            Paragraph(func_nm or "—",    S("fn2", fontSize=9)),
            Paragraph(fd_str,            S("fd2", fontSize=9, alignment=TA_CENTER)),
            Paragraph(ft_str,            S("ft2", fontSize=9, alignment=TA_CENTER)),
            Paragraph(pkg_nm or "—",     S("pk2", fontSize=9)),
            Paragraph(amt_str,           SB("am2", fontSize=9, alignment=TA_RIGHT)),
        ])

    # Ensure minimum 8 rows so table looks complete
    while len(rows) < 9:
        rows.append(["", "", "", "", "", "", ""])

    svc = Table(rows, colWidths=COL, repeatRows=1)
    svc.setStyle(TableStyle([
        ("BACKGROUND",    (0,0), (-1,0),  DARK_GREEN),
        ("ROWBACKGROUNDS",(0,1), (-1,-1), [WHITE, LIGHT_GRAY]),
        ("GRID",          (0,0), (-1,-1), 0.4, MED_GRAY),
        ("BOX",           (0,0), (-1,-1), 0.8, DARK_GREEN),
        ("TOPPADDING",    (0,0), (-1,-1), 5),
        ("BOTTOMPADDING", (0,0), (-1,-1), 5),
        ("LEFTPADDING",   (0,0), (-1,-1), 4),
        ("RIGHTPADDING",  (0,0), (-1,-1), 4),
        ("VALIGN",        (0,0), (-1,-1), "MIDDLE"),
        ("ALIGN",         (0,0), (0,-1),  "CENTER"),
        ("ALIGN",         (3,0), (3,-1),  "CENTER"),
        ("ALIGN",         (4,0), (4,-1),  "CENTER"),
        ("ALIGN",         (6,0), (6,-1),  "RIGHT"),
    ]))
    story.append(svc)
    story.append(Spacer(1, 4*mm))

    notes = (booking.get("notes") or "").strip()
    if notes:
        story.append(Paragraph("<b>Notes</b>", SB("nth", fontSize=10, textColor=DARK_GREEN)))
        story.append(Spacer(1, 2*mm))
        story.append(Paragraph(notes, SB("ntv", fontSize=9.5, leading=13)))
        story.append(Spacer(1, 4*mm))

    payments = booking.get("payments") or []

    # ── Billing summary ───────────────────────────────────
    pkg_amt    = float(booking.get("pkg_amount",  0)) or total_amount
    transport  = float(booking.get("transport",   0))
    discount   = float(booking.get("discount",    0))
    advance    = float(booking.get("advance_paid",0))
    # Each function's own addon_amount (e.g. an extra service on top of
    # their base package) was never added in here — the booking's actual
    # balance_due (shown correctly everywhere else, e.g. the View Booking
    # screen) already includes it, so the PDF's own recomputation silently
    # under-counted the due amount by exactly this much.
    addon_total = sum(float(fn.get("addon_amount") or 0) for fn in functions)
    balance    = max(0, pkg_amt + transport + addon_total - discount - advance)
    grand_total = pkg_amt + transport + addon_total - discount

    BL = SB("bl", fontSize=10, alignment=TA_RIGHT)
    BV = S("bv",  fontSize=10, alignment=TA_CENTER)

    bill_rows = [
        [Paragraph("<b>Package Amount</b>",         BL),
         Paragraph(f"Rs.{int(pkg_amt):,}",          BV)],
    ]
    if addon_total:
        bill_rows.append(
            [Paragraph("<b>Add-on Packages</b>",    BL),
             Paragraph(f"Rs.{int(addon_total):,}",  BV)])
    if transport:
        bill_rows.append(
            [Paragraph("<b>Outdoor Transportation</b>", BL),
             Paragraph(f"Rs.{int(transport):,}",        BV)])
    if discount:
        bill_rows.append(
            [Paragraph("<b>Discount</b>",               BL),
             Paragraph(f"Rs.{int(discount):,}",         BV)])
    bill_rows += [
        [Paragraph("<b>Grand Total</b>",            BL),
         Paragraph(f"Rs.{int(grand_total):,}",      BV)],
    ]
    bill_rows += _payment_rows(advance, payments, BL, BV)
    bill_rows += [
        [Paragraph("<b>Due Amount</b>",
                   SB("dl2", fontSize=11, textColor=WHITE, alignment=TA_RIGHT)),
         Paragraph(f"<b>Rs.{int(balance):,}</b>",
                   SB("dv2", fontSize=12, textColor=WHITE, alignment=TA_CENTER))],
    ]
    bill_tbl = Table(bill_rows, colWidths=[74*mm, 36*mm])
    bill_tbl.setStyle(TableStyle([
        ("BOX",           (0,0), (-1,-1), 0.8, DARK_GREEN),
        ("LINEBELOW",     (0,0), (-1,-2), 0.4, MED_GRAY),
        ("BACKGROUND",    (0,-1),(-1,-1), DARK_GREEN),
        ("TOPPADDING",    (0,0), (-1,-1), 6),
        ("BOTTOMPADDING", (0,0), (-1,-1), 6),
        ("RIGHTPADDING",  (0,0), (0,-1),  8),
        ("LEFTPADDING",   (1,0), (1,-1),  6),
        ("RIGHTPADDING",  (1,0), (1,-1),  6),
    ]))

    sign_rows = [
        [Paragraph("Customer Name & Sign", S("s1", fontSize=9, textColor=TEXT_GRAY))],
        [Paragraph("_________________________", S("s2", fontSize=10))],
        [Spacer(1, 8*mm)],
        [Paragraph("Authorised Sign _______________", S("s3", fontSize=10))],
    ]
    sign_tbl = Table(sign_rows, colWidths=[80*mm])

    combined = Table([[bill_tbl, Spacer(1,4), sign_tbl]],
                     colWidths=[112*mm, 4*mm, 66*mm])
    combined.setStyle(TableStyle([("VALIGN", (0,0), (-1,-1), "TOP")]))
    story.append(combined)
    story.append(Spacer(1, 4*mm))
    story.append(_footer())
    story.extend(_terms_conditions_page())

    doc.build(story)
    return buf.getvalue()


def generate_sider_addon_invoice(booking: Dict[str, Any], fn: Dict[str, Any]) -> bytes:
    """
    A small one-off invoice for a single sider person added as an Add-on
    Service inside a Bride/Groom booking (e.g. the bride's Mom or Sister).
    They don't have their own advance/balance — that's tracked combined
    with the parent booking — so this just states their line item plus a
    reference back to whose booking it's part of, instead of fabricating a
    standalone due amount that doesn't really exist for them individually.
    """
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4,
                            leftMargin=M, rightMargin=M,
                            topMargin=8*mm, bottomMargin=8*mm)
    story = []

    story.append(_header("Sider / Guest"))
    story.append(Spacer(1, 4*mm))

    job_no = booking.get("job_no", "")
    today  = now_ist().strftime("%d/%m/%Y")
    story.append(Table([[
        Paragraph(f"<b>Job No.:</b>  {job_no}", SB("jn", fontSize=11)),
        Paragraph(f"<b>Date:</b>  {today}", SB("jd", fontSize=11, alignment=TA_RIGHT)),
    ]], colWidths=[95*mm, 87*mm]))
    story.append(Spacer(1, 3*mm))

    wd = booking.get("wedding_date")
    if isinstance(wd, (date, datetime)):
        wd_str = wd.strftime("%d/%m/%Y")
    elif wd:
        try:    wd_str = datetime.strptime(str(wd)[:10], "%Y-%m-%d").strftime("%d/%m/%Y")
        except: wd_str = str(wd)[:10]
    else:
        wd_str = "—"

    person_nm = str(fn.get("person_name") or "").strip() or "Guest"
    info = Table([[
        Paragraph(
            f"<b>Guest Name:</b>  {person_nm}<br/>"
            f"<b>Sider for:</b>  {booking.get('client_name','')}'s "
            f"{booking.get('booking_type','Bridal')} — {wd_str}<br/>"
            f"<b>Reference Booking:</b>  {job_no}",
            S("ci", fontSize=10, leading=15)
        ),
    ]], colWidths=[182*mm])
    info.setStyle(TableStyle([
        ("BOX",           (0,0),(-1,-1), 0.8, DARK_GREEN),
        ("TOPPADDING",    (0,0),(-1,-1), 8),
        ("BOTTOMPADDING", (0,0),(-1,-1), 8),
        ("LEFTPADDING",   (0,0),(-1,-1), 8),
        ("RIGHTPADDING",  (0,0),(-1,-1), 8),
        ("BACKGROUND",    (0,0),(-1,-1), LIGHT_GRAY),
    ]))
    story.append(info)
    story.append(Spacer(1, 5*mm))

    fd = fn.get("fn_date")
    if isinstance(fd, (date, datetime)):
        fd_str = fd.strftime("%d/%m/%y")
    elif fd:
        try:    fd_str = datetime.strptime(str(fd)[:10], "%Y-%m-%d").strftime("%d/%m/%y")
        except: fd_str = str(fd)
    else:
        fd_str = "—"

    TH = SB("th", fontSize=9, textColor=WHITE, alignment=TA_CENTER)
    svc_rows = [[
        Paragraph("<b>Function</b>", TH),
        Paragraph("<b>Date</b>",     TH),
        Paragraph("<b>Time</b>",     TH),
        Paragraph("<b>Item</b>",     TH),
        Paragraph("<b>Amount</b>",   TH),
    ], [
        Paragraph(fn.get("function_name") or "—",              S("f1", fontSize=10)),
        Paragraph(fd_str,                                       S("f2", fontSize=10, alignment=TA_CENTER)),
        Paragraph(_fmt_time12(fn.get("fn_time")) or "—",                     S("f3", fontSize=10, alignment=TA_CENTER)),
        Paragraph(fn.get("addon_item") or fn.get("pkg_detail") or "—", S("f4", fontSize=10)),
        Paragraph(f"Rs.{int(float(fn.get('addon_amount') or 0)):,}",
                  SB("f5", fontSize=10, alignment=TA_RIGHT)),
    ]]
    svc_tbl = Table(svc_rows, colWidths=[40*mm, 26*mm, 24*mm, 60*mm, 32*mm])
    svc_tbl.setStyle(TableStyle([
        ("BACKGROUND",    (0,0),(-1,0),  DARK_GREEN),
        ("GRID",          (0,0),(-1,-1), 0.4, MED_GRAY),
        ("BOX",           (0,0),(-1,-1), 0.8, DARK_GREEN),
        ("TOPPADDING",    (0,0),(-1,-1), 6),
        ("BOTTOMPADDING", (0,0),(-1,-1), 6),
        ("VALIGN",        (0,0),(-1,-1), "MIDDLE"),
    ]))
    story.append(svc_tbl)
    story.append(Spacer(1, 6*mm))

    story.append(Paragraph(
        f"This amount is included in the combined invoice for "
        f"{booking.get('client_name','')} (Job {job_no}) — payment is tracked "
        f"there, not separately for this guest.",
        S("note", fontSize=9, textColor=TEXT_GRAY, leading=13)
    ))
    story.append(Spacer(1, 8*mm))
    story.append(_footer())
    story.extend(_terms_conditions_page())

    doc.build(story)
    return buf.getvalue()