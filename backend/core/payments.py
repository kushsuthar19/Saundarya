"""One shared reading of a bill's pay_method, used by the revenue totals,
the Revenue method filter and the PDFs, so they always agree with each
other and with the screens (frontend payAmounts()).

pay_method values in use:
  Cash | Card | UPI | GPay | GPay/UPI | Bank Transfer (counted as UPI/online)
  Split|Cash:500|UPI:500|Card:0   (amounts may have decimals)
  Split                           (old bills saved with no amounts)

An old bare "Split" with no amounts is not guessed: it counts in no
Cash/UPI/Card part (the month total still includes it), as the server's
revenue totals always did.
"""
import re

UPI_METHODS = ("UPI", "GPay", "GPay/UPI", "Bank Transfer")
METHODS = ("Cash", "UPI", "Card")

_LEG = {m: re.compile(rf"{m}:([0-9]+(?:\.[0-9]+)?)") for m in METHODS}


def pay_amounts(pay_method, net) -> dict:
    """{'cash', 'upi', 'card'} for one bill."""
    pm = (pay_method or "Cash").strip()
    net = float(net or 0)
    out = {"cash": 0.0, "upi": 0.0, "card": 0.0}
    if pm.startswith("Split"):
        for m in METHODS:
            hit = _LEG[m].search(pm)
            out[m.lower()] = float(hit.group(1)) if hit else 0.0
    elif pm == "Cash":
        out["cash"] = net
    elif pm in UPI_METHODS:
        out["upi"] = net
    elif pm == "Card":
        out["card"] = net
    return out


def describe(pay_method, net) -> str:
    """Readable payment text, e.g. 'Split (Cash Rs.500 + UPI Rs.500)'."""
    pm = pay_method or "Cash"
    if not pm.startswith("Split"):
        return pm
    a = pay_amounts(pm, net)
    parts = [f"{lbl} Rs.{a[k]:,.0f}" for k, lbl in (("cash", "Cash"), ("upi", "UPI"), ("card", "Card")) if a[k]]
    return "Split (" + " + ".join(parts) + ")" if parts else "Split"


# ── SQL versions of the same rules ──────────────────────────
_UPI_SQL = ",".join(f"'{m}'" for m in UPI_METHODS)


def _leg_sql(leg: str, col: str) -> str:
    return (f"NVL(TO_NUMBER(REGEXP_SUBSTR({col},'{leg}:([0-9]+(\\.[0-9]+)?)',1,1,'',1),"
            f"'999999999999.999999'),0)")


def amount_sql(method: str, col: str = "pay_method", net: str = "net_total") -> str:
    """CASE expression: the part of a bill's net paid by `method`
    ('Cash', 'UPI' or 'Card'). Use inside SUM()."""
    whole = {"Cash": f"{col} = 'Cash'", "UPI": f"{col} IN ({_UPI_SQL})", "Card": f"{col} = 'Card'"}[method]
    return (f"CASE WHEN {whole} THEN {net} "
            f"WHEN {col} LIKE 'Split%' THEN {_leg_sql(method, col)} "
            f"ELSE 0 END")


def filter_sql(method: str, col: str = "pay_method", net: str = "net_total") -> str:
    """WHERE condition for the method filter: bills paid wholly by `method`,
    plus split bills with a part in it."""
    whole = {"Cash": f"{col} = 'Cash'", "UPI": f"{col} IN ({_UPI_SQL})", "Card": f"{col} = 'Card'"}[method]
    return f"({whole} OR ({col} LIKE 'Split%' AND ({amount_sql(method, col, net)}) > 0))"
