"""Print hours from Bambu's history: real start to end, once per print."""
import asyncio
from datetime import datetime, timezone

import pytest

from core import print_log as L

NOW = datetime(2026, 12, 17, 12, tzinfo=timezone.utc)


def task(i, start="2026-12-16T20:00:00Z", end="2026-12-16T22:30:00Z", status=2, dev="D1", **kw):
    return {"id": i, "deviceId": dev, "status": status, "startTime": start, "endTime": end, "title": f"plate {i}", "costTime": 8400, "weight": 41.5, **kw}


def test_row_has_real_hours_and_pakistan_date():
    r = L.to_log(task(7), {"D1": "p1"}, NOW)
    assert (r["hours"], r["log_date"], r["planned_minutes"], r["grams"], r["result"]) == (2.5, "2026-12-17", 140, 41.5, "finished")
    assert L.to_log(task(8, status=3), {"D1": "p1"}, NOW)["result"] == "stopped"


@pytest.mark.parametrize("bad", [task(1, status=4), task(1, status=None), task(1, end=None), task(1, end="2026-12-17T13:00:00Z"),
                                 task(1, end="2026-12-16T20:00:00Z"), task(1, dev="other"), task(None)])
def test_running_unknown_or_broken_prints_are_left_out(bad):
    assert L.to_log(bad, {"D1": "p1"}, NOW) is None


class Db:
    def __init__(self, known=()): self.known, self.saved = set(known), []
    async def list_printers(self): return [{"id": "p1", "bambu_dev_id": "D1"}, {"id": "p2"}]
    async def get_cost_settings(self): return {"bambu_access_token": "t"}
    async def logged_print_ids(self): return self.known
    async def save_prints(self, rows): self.saved += rows


def history(monkeypatch, tasks, ok=True, ignore_after=False):
    calls = []
    async def get(token, limit, after=None):
        calls.append(after)
        i = 0 if after is None or ignore_after else [t["id"] for t in tasks].index(after) + 1
        return {"ok": ok, "http_status": 200 if ok else 401, "tasks": tasks[i:i + limit]}
    monkeypatch.setattr(L.bambu_cloud, "get_print_history", get)
    return calls


def test_pages_back_until_known_prints_and_never_twice(monkeypatch):
    tasks = [task(i) for i in range(250, 0, -1)]
    calls = history(monkeypatch, tasks); db = Db()
    assert asyncio.run(L.sync_print_log(db, NOW)) == {"added": 250, "not_counted": 0} and len(calls) == 3
    calls = history(monkeypatch, [task(251)] + tasks); db = Db(str(i) for i in range(1, 251))
    assert asyncio.run(L.sync_print_log(db, NOW))["added"] == 1 and [r["bambu_task_id"] for r in db.saved] == ["251"]
    calls = history(monkeypatch, tasks, ignore_after=True); db = Db()      # if Bambu ignores paging, stop, don't loop
    assert asyncio.run(L.sync_print_log(db, NOW))["added"] == 100 and len(calls) == 2


def test_expired_login_is_reported(monkeypatch):
    history(monkeypatch, [], ok=False)
    with pytest.raises(RuntimeError, match="401"):
        asyncio.run(L.sync_print_log(Db(), NOW))
