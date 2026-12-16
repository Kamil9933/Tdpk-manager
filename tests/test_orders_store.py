"""Shopify orders copy: row mapping, the daily save (no duplicates, cursor
only moves on success) and paging past 250 orders."""
import asyncio
import json
from datetime import datetime, timezone

import pytest

from core import orders_store as S
from core.shopify import ShopifyClient

NOW = datetime(2026, 12, 16, 4, 10, tzinfo=timezone.utc)


def order(i, **kw):
    money = lambda v: {"shop_money": {"amount": v, "currency_code": "PKR"}}
    return {"id": i, "name": f"#{i}", "created_at": "2026-12-14T20:00:46+05:00", "updated_at": "2026-12-14T20:00:47+05:00",
            "cancelled_at": None, "financial_status": "pending", "fulfillment_status": None,
            "payment_gateway_names": ["Cash on Delivery (COD)"], "subtotal_price": "1200.00", "total_discounts": "100.00",
            "total_shipping_price_set": money("300.00"), "total_tax": "0.00", "total_price": "1500.00",
            "current_subtotal_price": "1200.00", "current_total_price": "1500.00",
            "customer": {"first_name": "Ayesha", "phone": "+923001234567"}, "email": "a@example.com",
            "shipping_address": {"address1": "House 5", "city": "Lahore"},
            "line_items": [{"id": 9, "product_id": 1, "variant_id": 2, "title": "Lamp", "variant_title": "Black",
                            "quantity": 2, "current_quantity": 1, "price": "650.00"}], **kw}


def test_row_mapping_and_no_personal_data():
    r = S.order_row(order(1860))
    assert (r["subtotal"], r["discounts"], r["shipping"], r["total"]) == (1200, 100, 300, 1500)
    assert r["fulfillment_status"] == "unfulfilled" and r["line_items"][0]["current_quantity"] == 1
    blob = json.dumps(r)
    assert not any(x in blob for x in ("Ayesha", "923001234567", "a@example.com", "House 5"))


def test_cancelled_order_keeps_original_but_counts_nothing_now():
    r = S.order_row(order(1, cancelled_at="2026-12-15T10:00:00+05:00", financial_status="voided",
                          current_subtotal_price="0.00", current_total_price="0.00"))
    assert r["total"] == 1500 and r["current_subtotal"] == 0 and r["current_shipping"] == 0 and r["cancelled_at"]


class FakeDB:
    def __init__(self, fail=False): self.rows, self.settings, self.fail = {}, {}, fail
    async def get_cost_settings(self): return dict(self.settings)
    async def update_cost_settings(self, s): self.settings.update(s)
    async def upsert_shopify_orders(self, rows):
        if self.fail: raise RuntimeError("database down")
        for r in rows: self.rows[r["id"]] = r


class FakeShop:
    def __init__(self, orders): self.orders, self.since = orders, []
    async def get_orders_updated_since(self, since): self.since.append(since); return self.orders


def test_daily_save_updates_instead_of_duplicating():
    db, shop = FakeDB(), FakeShop([order(1), order(2)])
    assert asyncio.run(S.sync_orders(db, shop, NOW))["saved"] == 2
    shop.orders = [order(2, current_subtotal_price="0.00", cancelled_at="2026-12-16T09:00:00+05:00"), order(3)]
    asyncio.run(S.sync_orders(db, shop, NOW))
    assert sorted(db.rows) == [1, 2, 3] and db.rows[2]["current_subtotal"] == 0
    assert shop.since[0].startswith("2026-10-17") and shop.since[1].startswith("2026-12-14")  # 60 days, then 2-day overlap


def test_failed_save_is_retried_next_time():
    db = FakeDB(fail=True)
    with pytest.raises(RuntimeError):
        asyncio.run(S.sync_orders(db, FakeShop([order(1)]), NOW))
    assert S.CURSOR_KEY not in db.settings


def test_paging_returns_every_order_once(monkeypatch):
    """Behaves like Shopify: newest first by default, ascending once since_id is sent."""
    c = ShopifyClient("x.myshopify.com", token="t")
    async def fake_get(path, params=None):
        ids = list(range(1, 601))
        if "since_id" in params:
            ids = [i for i in ids if i > params["since_id"]]
        else:
            ids.reverse()
        return {"orders": [{"id": i} for i in ids[:params["limit"]]]}
    monkeypatch.setattr(c, "_get", fake_get)
    for call in (c.get_all_orders(days=365), c.get_all_orders_range("2025-12-16", "2026-12-16"),
                 c.get_orders_updated_since("2026-01-01"), c.get_shipped_orders_updated_since("2026-01-01")):
        got = [o["id"] for o in asyncio.run(call)]
        assert got == list(range(600, 0, -1))  # all of them, once, newest first
