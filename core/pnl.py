"""
Profit & loss from the real sources (16 Dec 2026). One builder for the
dashboard, the CSV export, the MCP tool and the chat command.

Where each number comes from:
  - Sales and returns: our copy of every Shopify order (core/orders_store.py).
    Net sales = items after discounts, returns and cancellations. Delivery
    charged to customers is revenue too.
  - Courier: PostEx's own fee + tax on every parcel booked in the period.
  - Advertising: Meta's reported spend for the period. Meta spend logged by
    hand or by the daily sync in `expenses` is left out, so it isn't counted
    twice.
  - Depreciation: straight line from each printer's purchase date, only for
    the part of the period the printer was owned.
  - Everything else: what was logged in Accounts for the period.

Shopify counts a cash-on-delivery order as a sale when it's placed, so net
sales and money received differ a lot. Both are shown, each with its own
profit, plus the list of sales that never reached PostEx.
"""
import re
from calendar import monthrange
from datetime import date, datetime, timedelta, timezone

PKT = timezone(timedelta(hours=5))
SHIPPED = ("delivered", "returned", "in_transit")
FEE_FIELDS = ("transactionFee", "transactionTax", "reversalFee", "reversalTax")
# Orders are shipped after they're placed, so parcels are also read past the
# end of the period to see what happened to its last orders.
SHIP_LAG_DAYS = 45


def _f(v):
    return float(v or 0)


def to_date(v):
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v)[:10]) if v else None
    except ValueError:
        return None


def pkt_date(ts):
    return datetime.fromisoformat(str(ts).replace("Z", "+00:00")).astimezone(PKT).date()


# ───────────────────────── depreciation ─────────────────────────

def months_between(start, end):
    """Calendar months in [start, end], both included; part months count by
    day. 1-31 Dec is exactly 1, and back-to-back periods always add up."""
    if not start or not end or end < start:
        return 0.0
    total, y, m = 0.0, start.year, start.month
    while (y, m) <= (end.year, end.month):
        days = monthrange(y, m)[1]
        first = start.day if (y, m) == (start.year, start.month) else 1
        last = end.day if (y, m) == (end.year, end.month) else days
        total += (last - first + 1) / days
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return total


def printer_depreciation(printer, from_date, to_date_):
    cost, salvage = _f(printer.get("purchase_cost")), _f(printer.get("salvage_value"))
    life = _f(printer.get("useful_life_years")) or 3
    bought = to_date(printer.get("purchase_date"))
    monthly = max(cost - salvage, 0) / (life * 12)
    months = 0.0
    if bought:
        before = months_between(bought, from_date - timedelta(days=1))  # 0 if bought later
        months = months_between(max(bought, from_date), to_date_)
        months = min(months, max(life * 12 - before, 0))  # stop at the end of its life
    return {"printer_id": printer.get("id"), "name": printer.get("name"), "purchase_cost": cost,
            "purchase_date": bought.isoformat() if bought else None,
            "purchase_date_estimated": bool(printer.get("purchase_date_estimated")),
            "useful_life_years": life, "monthly_depreciation": round(monthly, 2),
            "months_charged": round(months, 2), "period_depreciation": round(monthly * months, 2)}


# ───────────────────────── orders vs parcels ─────────────────────────

def order_numbers(parcel, known):
    """Shopify order numbers in a parcel's reference: "#1430", "1521 redo" or
    "1835 + 1836" (two orders sent together)."""
    return [n for n in dict.fromkeys(re.findall(r"(?<!\d)\d{4,6}(?!\d)", str(parcel.get("orderRefNumber") or ""))) if n in known]


def parcel_fee(p):
    return sum(_f(p.get(f)) for f in FEE_FIELDS)


def _paid_online(order):
    return order.get("financial_status") == "paid" and any(
        "cod" not in g.lower() and "cash on delivery" not in g.lower() for g in order.get("payment_gateways") or [])


def _cancelled(order):
    return bool(order.get("cancelled_at")) or order.get("financial_status") == "voided"


def match_orders(orders, parcels):
    """{order name without #: {"order", "sent": [parcels], "tried": [...], "cod": delivered COD}}.
    The COD of a shared parcel is split by order value."""
    by = {str(o["name"]).lstrip("#"): {"order": o, "sent": [], "tried": [], "cod": 0.0} for o in orders}
    unmatched = []
    for p in parcels:
        nums = order_numbers(p, by)
        if not nums:
            unmatched.append(p)
        value = sum(_f(by[n]["order"].get("total")) for n in nums) or 1
        for n in nums:
            by[n]["sent" if p.get("_bucket") in SHIPPED else "tried"].append(p)
            if p.get("_bucket") == "delivered":
                share = _f(by[n]["order"].get("total")) / value if len(nums) > 1 else 1
                by[n]["cod"] += _f(p.get("invoicePayment")) * share
    return by, unmatched


def reconcile_sales(matched):
    """Sorts each order by what actually happened to it."""
    out = {"online_paid": 0.0, "cod_matched": 0.0, "returned_still_sales": [], "returned_goods": 0.0, "returned_delivery": 0.0, "cod_shortfall": [],
           "in_transit": 0.0, "not_in_postex": []}
    for n, m in sorted(matched.items()):
        o, sale = m["order"], _f(m["order"].get("current_total"))
        online = _paid_online(o)
        row = {"order": o["name"], "date": pkt_date(o["created_at"]).isoformat(), "amount": round(sale, 2),
               "payment_status": o.get("financial_status"), "fulfillment_status": o.get("fulfillment_status")}
        if online:
            out["online_paid"] += sale
        if not m["sent"]:
            reason = ("cancelled" if _cancelled(o) else "prepaid" if online
                      else "unfulfilled" if o.get("fulfillment_status") != "fulfilled" else "unknown")
            if reason == "cancelled":
                row["amount"] = round(_f(o.get("total")), 2)  # what it would have been worth
            out["not_in_postex"].append({**row, "reason": reason, "parcel_booked_then_cancelled": bool(m["tried"])})
        elif any(p["_bucket"] == "delivered" for p in m["sent"]):
            out["cod_matched"] += m["cod"]
            gap = sale - m["cod"]
            if not online and not _cancelled(o) and gap > 1:
                out["cod_shortfall"].append({**row, "cod_collected": round(m["cod"], 2), "gap": round(gap, 2)})
        elif any(p["_bucket"] == "in_transit" for p in m["sent"]):
            out["in_transit"] += 0 if online else sale
        elif sale > 0 and not online:
            out["returned_still_sales"].append(row)
            out["returned_goods"] += _f(o.get("current_subtotal"))
            out["returned_delivery"] += _f(o.get("current_shipping"))
    return out


def _by_reason(rows):
    out = {}
    for r in rows:
        d = out.setdefault(r["reason"], {"orders": 0, "amount": 0.0})
        d["orders"] += 1
        d["amount"] = round(d["amount"] + r["amount"], 2)
    return out


# ───────────────────────── the report ─────────────────────────

def _sum(rows, key):
    return round(sum(_f(r.get(key)) for r in rows), 2)


def compute_pnl(from_date, to_date_, orders=(), first_order_date=None, parcels=None, ads=None,
                custom_orders=(), vendor_purchases=(), outsourced_jobs=(), expenses=(), employee_payments=(),
                printer_maintenance=(), printers=(), postex_payouts=(), first_filament_date=None,
                first_expense_date=None, today=None):
    """Pure: everything is passed in. `parcels` is None when PostEx couldn't
    be read and `ads` is None when Meta couldn't; the logged figures are used
    instead and the report says so."""
    f, t = to_date(from_date), to_date(to_date_)
    incomplete, notes = [], []
    orders = [o for o in orders if not o.get("is_test")]
    in_period = [o for o in orders if f <= pkt_date(o["created_at"]) <= t]

    # ── Sales ──
    ordered_items = _sum(in_period, "subtotal")
    discounts, net_sales = _sum(in_period, "discounts"), _sum(in_period, "current_subtotal")
    delivery, tax = _sum(in_period, "current_shipping"), _sum(in_period, "tax")
    custom = _sum(custom_orders, "sale_price")
    if not first_order_date:
        incomplete.append("No Shopify orders have been saved yet.")
    elif f < first_order_date:
        incomplete.append(f"Shopify orders before {first_order_date:%d %b %Y} aren't loaded.")

    # ── Parcels ──
    cash, sales_check = None, None
    if parcels is None:
        courier = _sum(postex_payouts, "fee_deducted")
        booked = []
        notes.append("PostEx couldn't be reached: courier fees are the ones logged so far, cash received isn't shown, and returned parcels still count as sales.")
    else:
        booked = [p for p in parcels if (d := to_date(p.get("transactionDate"))) and f <= d <= t]
        courier = round(sum(parcel_fee(p) for p in booked), 2)
        matched, _ = match_orders(orders, parcels)
        period_names = {str(o["name"]).lstrip("#") for o in in_period}
        rec = reconcile_sales({n: m for n, m in matched.items() if n in period_names})
        # The parcel came back unpaid, so it isn't a sale even if Shopify still says so.
        net_sales = round(net_sales - rec["returned_goods"], 2)
        delivery = round(delivery - rec["returned_delivery"], 2)
        _, unmatched = match_orders(orders, [p for p in booked if p["_bucket"] == "delivered"])
        tracking = {str(p.get("trackingNumber")) for p in booked if p.get("trackingNumber")}
        custom_direct = round(sum(_f(c.get("amount_paid")) for c in custom_orders
                                  if not any(tn in str(c.get("notes") or "") for tn in tracking)), 2)
        cod = round(sum(_f(p.get("invoicePayment")) for p in booked if p["_bucket"] == "delivered"), 2)
        received = round(cod + rec["online_paid"] + custom_direct, 2)
        unknown_paid = [r for r in rec["not_in_postex"] if r["reason"] == "unknown" and r["payment_status"] == "paid"]
        cash = {
            "received": received, "cod_delivered": cod, "paid_online": round(rec["online_paid"], 2),
            "custom_orders_direct": custom_direct,
            "cod_without_shopify_order": {"parcels": len(unmatched), "amount": _sum(unmatched, "invoicePayment")},
            "maybe_paid_to_you_directly": {
                "delivered_with_less_cod": round(sum(r["gap"] for r in rec["cod_shortfall"]), 2),
                "marked_paid_but_no_parcel": _sum(unknown_paid, "amount"),
                "note": "Not counted as received: there's no PostEx or online payment for it. Likely bank/Raast transfers or hand deliveries."},
        }
        sales_check = {
            "not_in_postex": rec["not_in_postex"], "not_in_postex_summary": _by_reason(rec["not_in_postex"]),
            "returned_but_still_sales_in_shopify": {"orders": len(rec["returned_still_sales"]),
                                                    "amount": _sum(rec["returned_still_sales"], "amount"),
                                                    "list": [r["order"] for r in rec["returned_still_sales"]]},
            "delivered_with_less_cod": rec["cod_shortfall"], "in_transit": round(rec["in_transit"], 2),
        }

    total_revenue = round(net_sales + delivery + custom, 2)

    # ── Costs ──
    materials = round(sum(_f(p.get("total_cost")) for p in vendor_purchases
                          if p.get("category") in ("filament", "packaging", "parts")), 2)
    outsourced, maintenance = _sum(outsourced_jobs, "cost_charged"), _sum(printer_maintenance, "cost")
    dep_detail = [printer_depreciation(p, f, t) for p in printers if p.get("status") != "retired"]
    depreciation = round(sum(d["period_depreciation"] for d in dep_detail), 2)
    cogs = round(materials + outsourced + maintenance + depreciation, 2)

    opex = {}
    for e in expenses:
        cat = e.get("category") or "other"
        if cat == "advertising" and ads is not None and str(e.get("description") or "").lower().startswith("meta ads"):
            continue  # Meta's own figure below already covers it
        opex[cat] = round(opex.get(cat, 0) + _f(e.get("amount")), 2)
    if ads is not None:
        opex["advertising"] = round(opex.get("advertising", 0) + ads["total"], 2)
    else:
        notes.append("Meta couldn't be reached: advertising is only what was logged in expenses.")
    opex_total = round(sum(opex.values()), 2)
    labor = _sum(employee_payments, "amount")
    total_costs = round(cogs + opex_total + courier + labor, 2)

    if not first_filament_date:
        incomplete.append("No filament purchases are logged.")
    elif f < first_filament_date:
        incomplete.append(f"Filament bought before {first_filament_date:%d %b %Y} isn't logged, so material cost is too low and profit too high.")
    if first_expense_date and f < first_expense_date:
        notes.append(f"Salaries, packaging, rent and other running costs are only logged from {first_expense_date:%d %b %Y}.")
    for d in dep_detail:
        if not d["purchase_date"]:
            incomplete.append(f"{d['name']} has no purchase date, so its depreciation is missing.")
        elif d["purchase_date_estimated"]:
            notes.append(f"{d['name']}'s purchase date ({d['purchase_date']}) is estimated.")
    if cash and cash["paid_online"]:
        notes.append("Card/wallet gateway fees on online payments aren't included.")

    net_profit = round(total_revenue - total_costs, 2)
    cash_profit = round(cash["received"] - total_costs, 2) if cash else None

    # ── Per order ──
    n = len(in_period)
    sent = [p for p in booked if p["_bucket"] in SHIPPED]
    returned = sum(1 for p in sent if p["_bucket"] == "returned")
    cancelled = sum(1 for o in in_period if _cancelled(o))
    per = lambda total, count: round(total / count, 2) if count else None
    per_order = {
        "orders": n, "average_order_value": per(ordered_items, n), "ads_per_order": per(opex.get("advertising", 0), n),
        "courier_per_order": per(courier, n), "courier_per_parcel": per(courier, len(sent)),
        "delivery_charged_per_order": per(delivery, n),
        "parcels_sent": len(sent), "parcels_delivered": sum(1 for p in sent if p["_bucket"] == "delivered"),
        "parcels_returned": returned, "return_rate_pct": round(returned / len(sent) * 100, 1) if sent else None,
        "orders_cancelled": cancelled, "cancel_rate_pct": round(cancelled / n * 100, 1) if n else None,
    }

    return {
        "period": {"from": f.isoformat(), "to": t.isoformat(), "months": round(months_between(f, t), 2)},
        "revenue": {
            "shopify": net_sales, "gross_sales": round(ordered_items + discounts, 2), "discounts": discounts,
            "returns_and_cancellations": round(ordered_items - net_sales, 2), "delivery_charged": delivery,
            "custom_orders": custom, "total": total_revenue, "tax_included": tax,
        },
        "cash": cash,
        "cogs": {"materials_packaging": materials, "outsourced_production": outsourced, "printer_maintenance": maintenance,
                 "printer_depreciation": depreciation, "total": cogs, "depreciation_detail": dep_detail},
        "opex": {"by_category": opex, "total": opex_total},
        "ads": ads, "courier_fees": courier, "labor_cost": labor, "total_costs": total_costs,
        "net_profit": net_profit, "margin_pct": round(net_profit / total_revenue * 100, 1) if total_revenue else 0.0,
        "cash_profit": cash_profit, "cash_collected_estimate": cash["received"] if cash else None,
        "profit_status": "incomplete" if incomplete else "complete", "incomplete_reasons": incomplete, "notes": notes,
        "per_order": per_order, "sales_check": sales_check,
    }


async def build_pnl(db, shopify, postex, meta, from_date, to_date_, now=None):
    """Fetches everything and computes the report. A source that fails is
    named in the report instead of failing the whole thing."""
    from core.orders_store import refresh_if_stale
    now = now or datetime.now(timezone.utc)
    f, t = to_date(from_date), to_date(to_date_)
    if not f or not t or t < f:
        raise ValueError("from_date and to_date must be YYYY-MM-DD, with from_date first")
    stale = await refresh_if_stale(db, shopify, now)
    # Orders from before the period are needed to recognise their parcels.
    orders = await db.list_shopify_orders((f - timedelta(days=SHIP_LAG_DAYS)).isoformat(), t.isoformat())

    last = min(t + timedelta(days=SHIP_LAG_DAYS), max(now.astimezone(PKT).date(), t))
    parcels, raw = await postex.get_orders_classified(status_id=0, from_date=f.isoformat(), to_date=last.isoformat())
    if (raw or {}).get("error"):
        parcels = None
    try:
        months = await meta.get_spend_by_month(f.isoformat(), t.isoformat())
        ads = {"total": round(sum(m["spend"] for m in months), 2), "by_month": months, "source": "Meta Ads"}
    except Exception:
        ads = None

    a, b = f.isoformat(), t.isoformat()
    purchases = await db.list_vendor_purchases()
    dates = lambda rows, key: [d for d in (to_date(r.get(key)) for r in rows) if d]
    expenses = await db.list_expenses()
    out = compute_pnl(
        f, t, orders=orders, first_order_date=await db.first_shopify_order_date(), parcels=parcels, ads=ads,
        custom_orders=await db.list_custom_orders(a, b),
        vendor_purchases=[p for p in purchases if (d := to_date(p.get("purchase_date"))) and f <= d <= t],
        outsourced_jobs=await db.list_outsourced_jobs(a, b),
        expenses=[e for e in expenses if (d := to_date(e.get("expense_date"))) and f <= d <= t],
        employee_payments=await db.list_employee_payments(None, a, b),
        printer_maintenance=await db.list_printer_maintenance(None, a, b), printers=await db.list_printers(),
        postex_payouts=await db.list_postex_payouts(a, b),
        first_filament_date=min(dates([p for p in purchases if p.get("category") == "filament"], "purchase_date"), default=None),
        first_expense_date=min(dates(expenses, "expense_date"), default=None),
    )
    if stale:
        out["notes"].append(stale)
    return out
