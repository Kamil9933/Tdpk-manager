import asyncio

import pytest

from core.print_data import read_print_data, sync_print_data


class FakeShop:
    def __init__(self, values, error=False):
        self.values, self.error, self.calls = values, error, 0

    async def graphql(self, query, variables):
        self.calls += 1
        if self.error:
            return {"errors": [{"message": "Throttled"}]}
        nodes = []
        for gid in variables["ids"]:
            v = int(gid.rsplit("/", 1)[1])
            if v not in self.values:
                nodes.append(None)
                continue
            m, g = self.values[v]
            nodes.append({"id": gid, "minutes": m and {"value": m}, "grams": g and {"value": g}})
        return {"data": {"nodes": nodes}}


class FakeDB:
    def __init__(self, ids):
        self.ids, self.saved = ids, None

    async def queue_variant_ids(self):
        return self.ids

    async def save_variant_print_data(self, data):
        self.saved = data


def test_reads_both_values_and_ignores_unusable_ones():
    shop = FakeShop({1: ("135", "42.5"), 2: (None, None), 3: ("0", "abc"), 4: ("-5", "nan")})
    got = asyncio.run(read_print_data(shop, [1, 2, 3, 4, 5]))
    none = {"print_minutes": None, "grams": None}
    assert got == {1: {"print_minutes": 135, "grams": 42.5}, 2: none, 3: none, 4: none}


def test_asks_in_batches_of_100():
    shop = FakeShop({v: ("10", "1") for v in range(1, 251)})
    assert len(asyncio.run(read_print_data(shop, range(1, 251)))) == 250 and shop.calls == 3


def test_a_shopify_error_saves_nothing():
    db = FakeDB([1])
    with pytest.raises(RuntimeError):
        asyncio.run(sync_print_data(db, FakeShop({}, error=True)))
    assert db.saved is None


def test_sync_counts_variants_with_a_time():
    db = FakeDB([1, 2])
    assert asyncio.run(sync_print_data(db, FakeShop({1: ("60", None), 2: (None, "5")}))) == 1
    assert set(db.saved) == {1, 2}
