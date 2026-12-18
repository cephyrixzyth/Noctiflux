"""Signed server and queue controls."""
import time
from datetime import datetime, timezone
from urllib.parse import parse_qs

import audit_log
import maintenance
import queue_controls
from public_files import boolean
from public_statistics import integer

ROUTES = ["POST /api/system/pause", "POST /api/system/restart"]
NO_PAUSE = "0001-01-01T00:00:00"
INDEFINITE = "9999-12-31T23:59:59.9999999"


def serve(handler, con, suffix, wake):
    if handler.command == "POST" and suffix == "restart":
        return maintenance.request_restart(handler,con,("Signed API","api"))
    if handler.command != "POST" or suffix != "pause":
        return handler.reply({"error": "Unknown endpoint"}, code=404)
    query = {key.casefold(): items[-1] for key, items in
             parse_qs(handler.path.partition("?")[2], keep_blank_values=True).items()}
    try:
        duration = integer(query.get("duration", "0"), "Duration")
        abort = boolean(query.get("abort", "false"))
    except ValueError as error:
        return handler.reply({"error": str(error)}, code=400)
    audit_log.watch(con, "/settings", ("Signed API", "api"), handler.client_address[0])
    with con:
        con.execute("BEGIN IMMEDIATE")
        now = time.time()
        manual, until = con.execute("SELECT paused,paused_until FROM settings WHERE id=1").fetchone()
        if duration < 1:
            queue_controls.set_paused(con, False)
            result = NO_PAUSE
        elif manual:
            result = INDEFINITE
        else:
            if until is None or until <= now:
                until = now + duration * 60
                con.execute("UPDATE settings SET paused_until=? WHERE id=1", (until,))
            result = datetime.fromtimestamp(until, timezone.utc).isoformat().replace("+00:00", "Z")
        if abort and duration > 0:
            for key, in con.execute("SELECT id FROM jobs WHERE status='Running'").fetchall():
                queue_controls.apply(con, key, "cancel")
                con.execute("INSERT INTO events(job,message) VALUES(?,?)", (key, "Aborted by system pause"))
    if wake is not None:
        wake.set()
    return handler.reply(result)
