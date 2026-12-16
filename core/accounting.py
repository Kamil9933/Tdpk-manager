"""
Business logic for the Accounts tab: printer depreciation, cash account
balances, and PostEx cash-collection reconciliation. The P&L itself is in
core/pnl.py.

Design notes (read this before changing the numbers):
- Revenue and costs are counted on the date they're logged/dated (cash-ish basis,
  not formal accrual accounting) -- e.g. a vendor purchase counts in the month you
  logged it, not the month the filament is actually used. This keeps the model
  simple and matches how a small operation actually tracks money.
- "Recurring" expenses are NOT auto-expanded across months. You log each
  occurrence yourself (e.g. rent for August, then rent for September); the
  recurring/recurrence_period fields are just a label so you remember it repeats.
  Auto-generating entries risks silently double-counting or drifting from what
  actually happened.
- This is an operational P&L for your own visibility, not a compliance-grade
  ledger -- it doesn't do double-entry bookkeeping or tax filing. Export the
  numbers for your accountant if you need that.
"""

from datetime import datetime, date

from core.pnl import months_between


def _to_date(d):
    if isinstance(d, date):
        return d
    if not d:
        return None
    try:
        return datetime.fromisoformat(str(d)[:10]).date()
    except ValueError:
        return None


def straight_line_depreciation(printer, as_of=None):
    """Straight-line depreciation for a single printer, as of a given date."""
    as_of = as_of or datetime.utcnow().date()
    cost = float(printer.get("purchase_cost", 0) or 0)
    salvage = float(printer.get("salvage_value", 0) or 0)
    life_years = float(printer.get("useful_life_years", 0) or 0) or 3
    purchase_date = _to_date(printer.get("purchase_date"))

    depreciable_base = max(cost - salvage, 0)
    annual = depreciable_base / life_years if life_years > 0 else 0
    monthly = annual / 12

    age_months = round(months_between(purchase_date, as_of), 1)

    max_months = life_years * 12
    accumulated = min(monthly * age_months, depreciable_base) if max_months else 0
    book_value = max(cost - accumulated, salvage)
    fully_depreciated = age_months >= max_months if max_months else False

    return {
        "printer_id": printer.get("id"),
        "name": printer.get("name"),
        "purchase_cost": cost,
        "salvage_value": salvage,
        "useful_life_years": life_years,
        "annual_depreciation": round(annual, 2),
        "monthly_depreciation": round(monthly, 2),
        "age_months": age_months,
        "accumulated_depreciation": round(accumulated, 2),
        "book_value": round(book_value, 2),
        "fully_depreciated": fully_depreciated,
    }


def calc_cash_balance(account, transactions):
    opening = float(account.get("opening_balance", 0) or 0)
    total_in = sum(float(t.get("amount", 0) or 0) for t in transactions if t.get("direction") == "in")
    total_out = sum(float(t.get("amount", 0) or 0) for t in transactions if t.get("direction") == "out")
    return round(opening + total_in - total_out, 2)


def reconcile_postex(postex_summary, payouts):
    """Compare what PostEx's own API says was delivered (should've been paid to you)
    against what you've actually logged as received via postex_payouts."""
    expected_collected = float(postex_summary.get("delivered_cod", 0) or 0)
    actually_received = sum(float(p.get("net_amount", 0) or 0) for p in payouts)
    total_fees = sum(float(p.get("fee_deducted", 0) or 0) for p in payouts)
    gap = round(expected_collected - actually_received - total_fees, 2)
    return {
        "expected_collected": round(expected_collected, 2),
        "actually_received": round(actually_received, 2),
        "total_courier_fees": round(total_fees, 2),
        "unreconciled_gap": gap,
        "note": (
            "Positive gap = PostEx shows more delivered COD than you've logged as "
            "received (payout not logged yet, or still pending settlement). "
            "Negative gap = you've logged more than PostEx's delivered total for "
            "this window -- check your date range or a payout logged twice."
        ),
    }
