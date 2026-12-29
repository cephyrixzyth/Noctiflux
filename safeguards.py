"""What the console's Safeguards page shows and changes."""
import os
import shutil
import subprocess
from urllib.parse import parse_qs, quote

import audit_log
import library_health
import processing_guards
import recycle_bin
import rehearsal
import savings


def details(con, data):
    return {"bin": recycle_bin.details(con), "guards": processing_guards.details(con),
            "health": library_health.details(con), "estimates": savings.listed(con), **rehearsal.details(con, data)}


def notices(con):
    """What the dashboard has to point out."""
    return {"waiting": rehearsal.waiting_count(con), "damaged": library_health.damaged_count(con),
            "holds": processing_guards.holds(con)}


def act(con, data, obj, actor, ip):
    action = obj.get("action")

    def note(key, what, name):
        audit_log.observed(con, "System", key, what, name, *actor, ip)

    answer = {}
    if action == "guards":
        with con:
            processing_guards.configure(con, obj)
            note("processing-guards", "Saved", "Pause rules")
        processing_guards.changed.set()
    elif action == "health":
        with con:
            library_health.configure(con, obj)
            note("library-health", "Saved", "Library health checks")
        library_health.changed.set()
    elif action in ("approve", "reject"):
        approved = action == "approve"
        name = rehearsal.decide(con, data, obj.get("id"), approved)
        with con:
            note(obj["id"], "Approved" if approved else "Rejected", name)
    elif action == "trial":
        job = rehearsal.request_trial(con, data, obj)
        with con:
            note(job, "Started a trial run", obj["path"])
    elif action == "estimate":
        key = savings.request(con, obj)
        with con:
            note(key, "Started an estimate", "Savings")
    elif action == "remove-estimate":
        savings.remove(con, data, obj.get("id"))
    elif action == "remove-trial":
        rehearsal.remove_trial(con, data, obj.get("id"))
    elif action == "recheck":
        with con:
            library_health.recheck(con, obj.get("library"), obj.get("path"))
        library_health.changed.set()
    elif action == "restore":
        record, exchanged = recycle_bin.restore(con, obj.get("library"), obj.get("id"))
        with con:
            note(record["id"], "Restored", record["path"])
        answer["message"] = "Restored " + record["path"] + (
            ". The file that had its place is in the recycle bin now." if exchanged else ".")
    elif action == "undo":
        restored, removed, left = recycle_bin.undo(con, data, obj.get("job"))
        with con:
            note(obj["job"], "Undone", ", ".join(restored)[:500])
        answer["message"] = f"Restored {restored[0] if len(restored) == 1 else f'{len(restored)} files'}." + (
            f" The result {removed} is in the recycle bin now." if removed else f" The result stays at {left}." if left else "")
    elif action == "erase":
        record = recycle_bin.erase(con, obj.get("library"), obj.get("id"))
        with con:
            note(record["id"], "Deleted for good", record["path"])
    elif action == "empty":
        count = recycle_bin.empty(con, obj.get("library"))
        with con:
            note("recycle-bin", "Emptied", f"Recycle bin ({count})")
    else:
        raise ValueError("Unknown action")
    return answer


def send_file(handler, con, data):
    """Answer /rehearsal/<job>/<input or output>, with ?frame=<share of the length> for one picture of it."""
    path, _, query = handler.path.removeprefix("/rehearsal/").partition("?")
    job, _, side = path.partition("/")
    try:
        source, name = rehearsal.file(con, data, job, side)
        if "frame" in (query := parse_qs(query, max_num_fields=4)):
            return handler.reply(rehearsal.frame(source, float(query["frame"][0])), "image/jpeg",
                                 headers={"Cache-Control": "private, max-age=600"})
        reader = source.open("rb")
    except (OSError, ValueError, subprocess.SubprocessError):
        return handler.send_error(404)
    with reader:
        handler.send_response(200)
        handler.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(name, safe=""))
        handler.send_header("Content-Type", "application/octet-stream")
        handler.send_header("Content-Length", str(os.fstat(reader.fileno()).st_size))
        handler.end_headers()
        try:
            shutil.copyfileobj(reader, handler.wfile)
        except (BrokenPipeError, ConnectionResetError):
            pass
