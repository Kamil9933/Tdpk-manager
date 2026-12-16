"""
Keeps our own copy of every Shopify order (shopify_orders table), because
Shopify only shows an app the last 60 days unless it has read_all_orders --
which is why a yearly P&L used to show 30 orders instead of 437.

The year from 16 Dec 2025 was loaded once from Shopify on 16 Dec 2026. From
then on every cron tick saves orders created or changed since the last save,
keyed on the Shopify order id: saving an order again updates it (a later
cancellation or return is picked up) and can never duplicate it.

No customer name, phone, email or address is stored.
"""
from datetime import datetime, timedelta, timezone

# Looking back further than the last save makes a missed or half-failed tick
# harmless: re-saving an order is free.
OVERLAP = timedelta(days=2)
FIRST_RUN_LOOKBACK = timedelta(days=60)
CURSOR_KEY = "shopify_orders_synced_at"


def _amount(v):
    return round(float(v or 0), 2)


def _shop_money(price_set):
    return _amount(((price_set or {}).get("shop_money") or {}).get("amount"))


def order_row(o):
    """One shopify_orders row from a REST order. Pure, so it's easy to test."""
    shipping = _shop_money(o.get("total_shipping_price_set"))
    current_shipping = o.get("current_shipping_price_set")
    if current_shipping is not None:
        current_shipping = _shop_money(current_shipping)
    else:  # older API versions don't send it: a cancelled order charges nothing
        current_shipping = 0.0 if o.get("cancelled_at") else shipping
    items = []
    for li in o.get("line_items") or []:
        qty = int(li.get("quantity") or 0)
        current = li.get("current_quantity")
        items.append({
            "id": li.get("id"), "product_id": li.get("product_id"), "variant_id": li.get("variant_id"),
            "title": li.get("title"), "variant": li.get("variant_title"),
            "quantity": qty, "current_quantity": qty if current is None else int(current), "price": _amount(li.get("price")),
        })
    return {
        "id": int(o["id"]), "name": o.get("name") or f"#{o.get('order_number')}",
        "created_at": o["created_at"], "updated_at": o.get("updated_at"), "cancelled_at": o.get("cancelled_at"),
        "financial_status": (o.get("financial_status") or "").lower(),
        "fulfillment_status": (o.get("fulfillment_status") or "unfulfilled").lower(),
        "payment_gateways": o.get("payment_gateway_names") or [],
        "source_name": o.get("source_name"), "is_test": bool(o.get("test")),
        "subtotal": _amount(o.get("subtotal_price")), "discounts": _amount(o.get("total_discounts")),
        "shipping": shipping, "tax": _amount(o.get("total_tax")), "total": _amount(o.get("total_price")),
        "current_subtotal": _amount(o.get("current_subtotal_price")), "current_shipping": current_shipping,
        "current_total": _amount(o.get("current_total_price")), "line_items": items,
        "synced_at": datetime.now(timezone.utc).isoformat(),
    }


async def refresh_if_stale(db, shopify, now, max_age=timedelta(hours=1)):
    """Reports call this so they include today's orders, not just the last
    cron tick's. Returns a note for the report if the copy couldn't be
    brought up to date, else None."""
    try:
        last = (await db.get_cost_settings()).get(CURSOR_KEY)
        if last and now - datetime.fromisoformat(last) < max_age:
            return None
        await sync_orders(db, shopify, now)
        return None
    except Exception:
        return "Shopify couldn't be reached, so the newest orders may be missing."


async def sync_orders(db, shopify, now=None):
    """Cron hook. The cursor only moves forward after the save succeeded, so a
    failed tick is simply caught up by the next one."""
    now = now or datetime.now(timezone.utc)
    last = (await db.get_cost_settings()).get(CURSOR_KEY)
    since = datetime.fromisoformat(last) - OVERLAP if last else now - FIRST_RUN_LOOKBACK
    orders = await shopify.get_orders_updated_since(since.isoformat())
    await db.upsert_shopify_orders([order_row(o) for o in orders])
    await db.update_cost_settings({CURSOR_KEY: now.isoformat()})
    return {"saved": len(orders), "since": since.date().isoformat()}
