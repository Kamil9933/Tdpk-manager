"""P&L from the real sources: depreciation months, order-to-parcel matching,
cash vs sales, the never-reached-PostEx list, no double-counted ads, and the
"incomplete" marker."""
import asyncio
from datetime import date, datetime, timezone

import pytest
from fastapi.testclient import TestClient

import main
from core import pnl as P
from core.accounting import straight_line_depreciation
from core.auth import verify_session

F, T = "2026-11-01", "2026-11-30"


def order(n, total, net=None, ship=0, status="pending", fulfilled="fulfilled", gateway="Cash on Delivery (COD)", cancelled=None, day="2026-11-05"):
    net = total - ship if net is None else net
    return {"name": f"#{n}", "created_at": f"{day}T08:00:00+00:00", "cancelled_at": cancelled, "financial_status": status,
            "fulfillment_status": fulfilled, "payment_gateways": [gateway], "is_test": False, "subtotal": total - ship, "discounts": 0,
            "tax": 0, "total": total, "current_subtotal": net, "current_shipping": ship if net else 0, "current_total": net + (ship if net else 0)}


def parcel(ref, bucket, cod, fee=165.0, day="2026-11-06", tn="T1"):
    p = {"orderRefNumber": ref, "_bucket": bucket, "invoicePayment": cod, "transactionDate": f"{day}T10:00:00", "trackingNumber": tn,
         "transactionFee": 0, "transactionTax": 0, "reversalFee": 0, "reversalTax": 0}
    if bucket == "delivered": p.update(transactionFee=fee, transactionTax=fee * 0.16)
    if bucket == "returned": p.update(reversalFee=fee, reversalTax=fee * 0.16)
    return p


ORDERS = [
    order(1801, 1300, ship=300), order(1802, 2000), order(1803, 900),                       # delivered, returned, shared parcel
    order(1804, 600), order(1805, 1500, status="paid", gateway="PAYFAST(Card)"),             # shared parcel, paid online
    order(1806, 700, net=0, status="voided", fulfilled="unfulfilled", cancelled="2026-11-07T00:00:00Z"),
    order(1807, 800, fulfilled="unfulfilled"), order(1808, 5000, status="paid"),             # not shipped, paid but no parcel
    order(1809, 3000), order(1810, 999, status="paid", gateway="PAYFAST(Card)"),             # 1,000 paid by bank; prepaid, no parcel
]
PARCELS = [parcel("#1801", "delivered", 1300, tn="A"), parcel("#1802", "returned", 2000), parcel("1803 + 1804", "delivered", 1500),
           parcel("#1805", "delivered", 0), parcel("#1806", "unclassified", 700, fee=0), parcel("#1809 redo", "delivered", 2000),
           parcel("GR ring", "delivered", 800, tn="C9")]


def report(**kw):
    args = dict(orders=ORDERS, first_order_date=date(2025, 12, 16), parcels=PARCELS, ads={"total": 5000.0, "by_month": [], "source": "Meta Ads"},
                first_filament_date=date(2026, 10, 7), first_expense_date=date(2026, 10, 14))
    args.update(kw)
    return P.compute_pnl(F, T, **args)


def test_months_are_calendar_months_and_add_up():
    d = date
    assert P.months_between(d(2026, 12, 1), d(2026, 12, 31)) == 1
    assert P.months_between(d(2026, 1, 1), d(2026, 12, 31)) == 12
    assert P.months_between(d(2026, 2, 1), d(2026, 1, 1)) == 0
    split = P.months_between(d(2026, 1, 1), d(2026, 5, 9)) + P.months_between(d(2026, 5, 10), d(2026, 12, 31))
    assert split == pytest.approx(12)


def test_depreciation_only_while_owned_and_inside_the_period():
    pr = lambda bought, **kw: {"name": "x", "purchase_cost": 360000, "purchase_date": bought, "useful_life_years": 3, **kw}
    dep = lambda bought, f, t: P.printer_depreciation(pr(bought), f, t)["period_depreciation"]
    assert dep("2025-01-20", date(2026, 1, 1), date(2026, 12, 31)) == 120000      # 12 x 10,000, not 13
    assert dep("2026-07-01", date(2026, 1, 1), date(2026, 12, 31)) == 60000       # bought half way
    assert dep("2027-01-01", date(2026, 1, 1), date(2026, 12, 31)) == 0           # not bought yet
    assert dep("2024-01-01", date(2026, 7, 1), date(2027, 6, 30)) == 60000        # 3-year life ends 31 Dec 2026
    assert dep(None, date(2026, 1, 1), date(2026, 12, 31)) == 0
    assert straight_line_depreciation(pr("2026-01-01"), as_of=date(2026, 12, 31))["book_value"] == 240000


def test_sales_and_cash_side_by_side():
    r = report()
    assert r["revenue"]["shopify"] == 1000 + 900 + 600 + 1500 + 800 + 5000 + 3000 + 999   # not #1802, it came back
    assert r["revenue"]["delivery_charged"] == 300 and r["revenue"]["returns_and_cancellations"] == 700 + 2000
    c = r["cash"]
    assert c["cod_delivered"] == 1300 + 1500 + 2000 + 800 and c["paid_online"] == 1500 + 999
    assert c["received"] == c["cod_delivered"] + c["paid_online"]
    assert c["cod_without_shopify_order"] == {"parcels": 1, "amount": 800}
    assert c["maybe_paid_to_you_directly"]["delivered_with_less_cod"] == 1000
    assert c["maybe_paid_to_you_directly"]["marked_paid_but_no_parcel"] == 5000
    assert r["net_profit"] == r["revenue"]["total"] - r["total_costs"] and r["cash_profit"] == round(c["received"] - r["total_costs"], 2)


def test_every_sale_is_explained():
    """Shopify's total = cash from its orders + everything listed as not (yet) received."""
    r = report(); s, c = r["sales_check"], r["cash"]
    from_orders = c["received"] - c["cod_without_shopify_order"]["amount"]
    missing = sum(x["amount"] for x in s["not_in_postex"] if x["reason"] in ("unknown", "unfulfilled"))
    assert r["revenue"]["shopify"] + r["revenue"]["delivery_charged"] == from_orders + missing \
        + c["maybe_paid_to_you_directly"]["delivered_with_less_cod"] + s["in_transit"]


def test_sales_that_never_reached_postex():
    s = report()["sales_check"]
    assert {x["order"]: x["reason"] for x in s["not_in_postex"]} == {
        "#1806": "cancelled", "#1807": "unfulfilled", "#1808": "unknown", "#1810": "prepaid"}
    assert next(x for x in s["not_in_postex"] if x["order"] == "#1806")["parcel_booked_then_cancelled"]
    assert s["returned_but_still_sales_in_shopify"] == {"orders": 1, "amount": 2000, "list": ["#1802"]}


def test_returned_parcel_is_not_a_sale():
    back = [order(1820, 1300, ship=300)]
    r = report(orders=back, parcels=[parcel("#1820", "returned", 1300)])
    assert (r["revenue"]["shopify"], r["revenue"]["delivery_charged"], r["revenue"]["total"]) == (0, 0, 0)
    assert report(orders=back, parcels=None)["revenue"]["total"] == 1300      # can't know without PostEx, and the note says so
    cancelled = [order(1821, 1300, net=0, status="voided", cancelled="2026-11-09T00:00:00Z")]
    assert report(orders=cancelled, parcels=[parcel("#1821", "returned", 1300)])["revenue"]["total"] == 0   # not taken out twice


def test_courier_and_per_order():
    r = report(); o = r["per_order"]
    assert r["courier_fees"] == round(6 * 165 * 1.16, 2) and o["courier_per_parcel"] == 191.4
    assert (o["parcels_sent"], o["parcels_returned"], o["return_rate_pct"]) == (6, 1, 16.7)
    assert o["orders"] == 10 and o["orders_cancelled"] == 1 and o["ads_per_order"] == 500


def test_meta_spend_is_not_counted_twice():
    ex = [{"category": "advertising", "description": "Meta ads spend (auto-synced)", "amount": 681},
          {"category": "advertising", "description": "Flyers", "amount": 200}, {"category": "software", "amount": 7000}]
    assert report(expenses=ex)["opex"]["by_category"] == {"advertising": 5200, "software": 7000}
    fallback = report(expenses=ex, ads=None)
    assert fallback["opex"]["by_category"]["advertising"] == 881 and any("Meta couldn't be reached" in n for n in fallback["notes"])


def test_custom_order_collected_by_postex_is_counted_once():
    custom = [{"sale_price": 800, "amount_paid": 800, "notes": "PostEx tracking C9"}, {"sale_price": 12500, "amount_paid": 12500, "notes": "Bank"}]
    assert report(custom_orders=custom)["cash"]["custom_orders_direct"] == 12500


def test_incomplete_until_filament_covers_the_period():
    assert report()["profit_status"] == "complete"
    r = report(first_filament_date=date(2026, 11, 10))
    assert r["profit_status"] == "incomplete" and "10 Nov 2026" in r["incomplete_reasons"][0]
    assert report(first_filament_date=None)["profit_status"] == "incomplete"
    assert report(first_order_date=date(2026, 11, 20))["profit_status"] == "incomplete"


def test_postex_down_falls_back_and_says_so():
    r = report(parcels=None, postex_payouts=[{"fee_deducted": 487.2}])
    assert r["courier_fees"] == 487.2 and r["cash"] is None and r["cash_profit"] is None
    assert any("PostEx couldn't be reached" in n for n in r["notes"])


def test_empty_period():
    r = P.compute_pnl(F, T, parcels=[], ads={"total": 0, "by_month": []})
    assert r["revenue"]["total"] == 0 and r["per_order"]["average_order_value"] is None


# ── route and export, with every outside service faked ──

class FakeDB:
    def __getattr__(self, name):
        if name.startswith("list_"):
            async def empty(*a, **k): return []
            return empty
        raise AttributeError(name)
    async def list_shopify_orders(self, a, b): self.asked = (a, b); return ORDERS
    async def first_shopify_order_date(self): return date(2025, 12, 16)
    async def get_cost_settings(self): return {"shopify_orders_synced_at": datetime.now(timezone.utc).isoformat()}


class FakePostex:
    async def get_orders_classified(self, status_id, from_date, to_date): return PARCELS, {}


class FakeMeta:
    async def get_spend_by_month(self, a, b): return [{"month": "2026-11", "spend": 5000.0}]


@pytest.fixture
def client(monkeypatch):
    for n, v in (("db", FakeDB()), ("postex", FakePostex()), ("meta", FakeMeta())):
        monkeypatch.setattr(main, n, v)
    main.app.dependency_overrides[verify_session] = lambda: True
    yield TestClient(main.app)
    main.app.dependency_overrides.clear()


def test_route_and_csv(client):
    r = client.get(f"/api/accounting/pnl?from_date={F}&to_date={T}").json()
    assert r["cash"]["received"] == 8099 and r["ads"]["total"] == 5000 and main.db.asked == ("2026-09-17", T)
    assert client.get("/api/accounting/pnl?from_date=2026-12-01&to_date=2026-11-01").status_code == 400
    csv_text = client.get(f"/api/accounting/export?from_date={F}&to_date={T}").text
    assert "PROFIT STATUS,INCOMPLETE" in csv_text and "Total cash received,8099" in csv_text and "#1808" in csv_text
