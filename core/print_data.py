"""
Real print time and filament per variant, from the Shopify variant metafields
tdpk.print_minutes (whole minutes, PETG, all plates) and tdpk.grams.

Each tick reads them again for every variant in the open print queue and saves
them in variant_print_data, where the database's queue_plan() uses them. A
variant without them keeps the default and is flagged for review.
"""

QUERY = """query($ids: [ID!]!) { nodes(ids: $ids) { ... on ProductVariant { id
  minutes: metafield(namespace: "tdpk", key: "print_minutes") { value }
  grams: metafield(namespace: "tdpk", key: "grams") { value } } } }"""


def _positive(field, cast):
    """The metafield's value as a number, or None if missing, zero or unusable."""
    try:
        value = float(field["value"])
        return cast(value) if 0 < value < 1_000_000 and cast(value) > 0 else None
    except (TypeError, KeyError, ValueError):
        return None


async def read_print_data(shopify, variant_ids):
    """{variant_id: {"print_minutes", "grams"}} for the variants that still exist."""
    ids, out = sorted({int(v) for v in variant_ids}), {}
    for i in range(0, len(ids), 100):
        res = await shopify.graphql(QUERY, {"ids": [f"gid://shopify/ProductVariant/{v}" for v in ids[i:i + 100]]})
        if res.get("errors") or "data" not in res:
            raise RuntimeError("Shopify did not return the print times")
        for node in res["data"]["nodes"]:
            if node and node.get("id"):
                out[int(node["id"].rsplit("/", 1)[1])] = {
                    "print_minutes": _positive(node.get("minutes"), round), "grams": _positive(node.get("grams"), float)}
    return out


async def sync_print_data(db, shopify):
    """Refreshes the open queue's variants. Returns how many have a print time."""
    ids = await db.queue_variant_ids()
    if not ids:
        return 0
    data = await read_print_data(shopify, ids)
    await db.save_variant_print_data(data)
    return sum(1 for d in data.values() if d["print_minutes"])
