"""Print hours from Bambu's own print history.

The live MQTT status is only read when the Manager is awake (about twice a
day), so adding up what it shows would miss most prints. Bambu's cloud keeps
the real start and end of every print sent through it; each finished or
stopped print becomes one printer_usage_logs row, counted once by its id, and
printers.total_hours is the sum of all rows (hand-typed ones included).
Prints started from the SD card or in LAN-only mode aren't in that history.
"""
from datetime import datetime, timedelta, timezone

from core import bambu_cloud

PKT = timezone(timedelta(hours=5))
RESULTS = {2: "finished", 3: "stopped"}   # anything else is still running or unknown
PAGE, MAX_PAGES = 100, 10


def _time(v):
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _num(v):
    try:
        return float(v) if float(v) > 0 else None
    except (TypeError, ValueError):
        return None


def to_log(task, printer_ids, now):
    """One print as a printer_usage_logs row, or None if it can't be counted yet."""
    pid, result = printer_ids.get(task.get("deviceId")), RESULTS.get(task.get("status"))
    start, end = _time(task.get("startTime")), _time(task.get("endTime"))
    if not (task.get("id") and pid and result and start and end and start < end <= now):
        return None
    planned = _num(task.get("costTime"))   # the slicer's estimate, in seconds
    return {"printer_id": pid, "bambu_task_id": str(task["id"]), "log_date": start.astimezone(PKT).date().isoformat(),
            "hours": round((end - start).total_seconds() / 3600, 2), "notes": str(task.get("title") or task.get("designTitle") or "")[:200],
            "started_at": start.isoformat(), "ended_at": end.isoformat(), "result": result,
            "planned_minutes": round(planned / 60) if planned else None, "grams": _num(task.get("weight"))}


async def sync_print_log(db, now=None):
    """Saves prints that aren't logged yet. Returns what it did, for the cron answer."""
    now = now or datetime.now(timezone.utc)
    printers = {p["bambu_dev_id"]: p["id"] for p in await db.list_printers() if p.get("bambu_dev_id")}
    token = (await db.get_cost_settings()).get("bambu_access_token", "")
    if not printers or not token:
        return {"added": 0}
    known = await db.logged_print_ids()
    rows, seen, waiting, after = {}, set(), 0, None
    for _ in range(MAX_PAGES):
        r = await bambu_cloud.get_print_history(token, PAGE, after)
        if not r["ok"]:
            raise RuntimeError(f"Bambu print history answered {r['http_status']}")
        fresh = [t for t in r["tasks"] if t.get("id") and str(t["id"]) not in seen]
        seen |= {str(t["id"]) for t in fresh}
        unlogged = [t for t in fresh if str(t["id"]) not in known]
        for t in unlogged:
            row = to_log(t, printers, now)
            if row:
                rows[row["bambu_task_id"]] = row
            else:
                waiting += 1
        if not unlogged or len(fresh) < PAGE:
            break
        after = fresh[-1]["id"]
    if rows:
        await db.save_prints(list(rows.values()))
    return {"added": len(rows), "not_counted": waiting}
