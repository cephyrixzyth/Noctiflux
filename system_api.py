"""Signed routes for the server itself.

    GET    /api/system/pause      whether new work is held: {"paused", "until"}
    POST   /api/system/pause      hold new work: {"minutes": 15, "cancel_running": false}; without
                                  minutes the hold lasts until it is resumed
    POST   /api/system/resume     let work start again
    GET    /api/system/update     whether a newer release is known: {"available"}
    POST   /api/system/restart    restart the server once running work is drained
"""
import time
from datetime import datetime, timezone

import audit_log
import maintenance
import queue_controls
from signed_common import body, guarded, routes

ROUTES = routes(__doc__)


def _state(con, now):
    manual, until = con.execute("SELECT paused,paused_until FROM settings WHERE id=1").fetchone()
    timed = until is not None and until > now
    return {"paused": bool(manual) or timed,
            "until": None if manual or not timed else
            datetime.fromtimestamp(until, timezone.utc).isoformat().replace("+00:00", "Z")}


def _route(handler, con, suffix, raw, wake):
    method = handler.command
    if method == "POST" and suffix == "restart":
        return maintenance.request_restart(handler, con, ("Signed API", "api"))
    if method == "GET" and suffix == "update":
        return handler.reply({"available": maintenance.details(con)["updateAvailable"]})
    if method == "GET" and suffix == "pause":
        return handler.reply(_state(con, time.time()))
    if method != "POST" or suffix not in ("pause", "resume"):
        return NotImplemented
    model = body(raw, ("minutes", "cancel_running") if suffix == "pause" else ())
    minutes, cancel = model.get("minutes"), model.get("cancel_running", False)
    if minutes is not None and (type(minutes) is not int or not 1 <= minutes <= 525600):
        raise ValueError("minutes is a whole number from 1 to 525600")
    if type(cancel) is not bool:
        raise ValueError("cancel_running is true or false")
    audit_log.watch(con, "/settings", ("Signed API", "api"), handler.client_address[0])
    with con:
        con.execute("BEGIN IMMEDIATE")
        now = time.time()
        if suffix == "resume":
            queue_controls.set_paused(con, False)
        elif minutes is None:
            queue_controls.set_paused(con, True)
        else:
            manual, until = con.execute("SELECT paused,paused_until FROM settings WHERE id=1").fetchone()
            if not manual and (until is None or until <= now):
                con.execute("UPDATE settings SET paused_until=? WHERE id=1", (now + minutes * 60,))
        if cancel:
            for job, in con.execute("SELECT id FROM jobs WHERE status='Running'").fetchall():
                queue_controls.apply(con, job, "cancel")
                con.execute("INSERT INTO events(job,message) VALUES(?,?)", (job, "Cancelled by system pause"))
        result = _state(con, now)
    if wake is not None:
        wake.set()
    return handler.reply(result)


def serve(handler, con, suffix, raw, wake):
    return guarded(handler, lambda: _route(handler, con, suffix, raw, wake))
