"""Tell other programs about files and tasks: a task's "Send event" action posts JSON to a saved address."""
from contextlib import closing
from email.utils import formatdate
import hashlib
import hmac
from http.client import HTTPException
import json
import logging
import threading
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request
import uuid

import credential_store
from maintenance import UPDATE_TRIGGER, UPDATING_TRIGGER, VERSION
from outbound_guard import reason, urlopen

ACTION = "Send event"
TABLE = "event_addresses"
STORAGE_SCHEMAS = (
    (TABLE, f"CREATE TABLE {TABLE}(uid TEXT PRIMARY KEY, document TEXT NOT NULL)"),
    ("event_deliveries", """CREATE TABLE event_deliveries(
        id TEXT PRIMARY KEY, address TEXT NOT NULL, event TEXT NOT NULL, body TEXT NOT NULL, created REAL NOT NULL,
        due REAL, attempts INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '')"""),
)
EVENTS = {"Schedule": "schedule", "File added": "file.added", "File processing": "file.started", "File processed": "file.finished",
          "File process success": "file.succeeded", "File process failure": "file.failed", UPDATE_TRIGGER: "update.available",
          UPDATING_TRIGGER: "update.started", "Manual": "test"}
WAITING, SENT, FAILED = "Waiting", "Delivered", "Failed"
RETRIES = (30, 120, 600, 3600, 4 * 3600)  # Seconds between the attempts.
KEPT, KEPT_DAYS = 100, 7
changed = threading.Event()
log = logging.getLogger(__name__)


def setup(con):
    for _, schema in STORAGE_SCHEMAS:
        con.execute(schema.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))


def names(con):
    """What the task form offers."""
    found = [(uid, credential_store.load(con, TABLE, uid)["name"]) for uid, in con.execute(f"SELECT uid FROM {TABLE}").fetchall()]
    return [dict(uid=uid, name=name) for uid, name in sorted(found, key=lambda entry: entry[1].casefold())]


def exists(con, uid):
    return isinstance(uid, str) and con.execute(f"SELECT 1 FROM {TABLE} WHERE uid=?", (uid,)).fetchone() is not None


def snapshot(con):
    """The address is shown without what may be a password in it. The secret and the headers stay on the server."""
    result = []
    for entry in names(con):
        saved = credential_store.load(con, TABLE, entry["uid"])
        parts = urlsplit(saved["url"])
        recent = [dict(event=event, created=created, status=status, attempts=attempts, detail=detail) for event, created, status, attempts, detail in con.execute(
            "SELECT event,created,status,attempts,detail FROM event_deliveries WHERE address=? ORDER BY created DESC LIMIT 20", (entry["uid"],)).fetchall()]
        result.append({**entry, "host": f"{parts.scheme}://{parts.hostname}" + (f":{parts.port}" if parts.port else ""), "hasSecret": bool(saved["secret"]),
                       "headers": sorted(saved["headers"]), "deliveries": recent})
    return result


def configure(con, obj):
    """Save, remove or try an address."""
    action, uid = obj.get("action"), obj.get("uid")
    previous = credential_store.load(con, TABLE, uid) if isinstance(uid, str) and exists(con, uid) else None
    if uid is not None and previous is None:
        raise ValueError("That address is gone")
    if action == "remove-address":
        if uid is None:
            raise ValueError("Choose an address")
        tasks = [name for name, in con.execute("SELECT name FROM system_tasks WHERE action=? AND script=?", (ACTION, uid)).fetchall()]
        if tasks:
            raise ValueError("A task still sends to this address: " + ", ".join(tasks))
        con.execute(f"DELETE FROM {TABLE} WHERE uid=?", (uid,))
        con.execute("DELETE FROM event_deliveries WHERE address=?", (uid,))
        return {"uid": uid}
    if action == "try-address":
        if uid is None:
            raise ValueError("Choose an address")
        enqueue(con, uid, "test", {"message": "Noctiflux can reach this address."})
        return {"uid": uid}
    if action != "save-address":
        raise ValueError("Unknown request")
    name = obj.get("name")
    if not isinstance(name, str) or not name.strip() or len(name) > 200 or any(ord(char) < 32 for char in name):
        raise ValueError("Enter a name of up to 200 characters")
    if any(entry["name"].casefold() == name.strip().casefold() and entry["uid"] != uid for entry in names(con)):
        raise ValueError("Another address has this name")
    saved = {"url": "", "secret": "", "headers": {}, **(previous or {}), "name": name.strip()}
    if (url := obj.get("url")) or not saved["url"]:
        parts = urlsplit(url) if isinstance(url, str) and len(url) <= 4096 and url.isascii() and url.isprintable() and " " not in url else None
        if parts is None or parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
            raise ValueError("Enter an HTTP or HTTPS address")
        try:
            parts.port
        except ValueError:
            raise ValueError("Enter a valid port") from None
        if previous and urlsplit(previous["url"])[:2] != parts[:2]:
            # What was meant for one server must not reach another one.
            saved.update(secret="", headers={})
        saved["url"] = url
    if (secret := obj.get("secret")) is not None:
        if not isinstance(secret, str) or len(secret) > 1000:
            raise ValueError("Enter a secret of up to 1000 characters")
        saved["secret"] = secret
    if (headers := obj.get("headers")) is not None:
        saved["headers"] = checked_headers(headers)
    uid = uid or str(uuid.uuid4())
    credential_store.save(con, TABLE, uid, saved)
    return {"uid": uid}


def checked_headers(headers):
    if not isinstance(headers, dict) or len(headers) > 20:
        raise ValueError("Enter up to 20 headers")
    for name, value in headers.items():
        if not name or not all(char.isalnum() or char in "-_" for char in name) or not name.isascii():
            raise ValueError("A header's name has letters, digits and hyphens only")
        if name.lower() in ("host", "content-length", "content-type", "transfer-encoding", "connection") or name.lower().startswith("x-noctiflux-"):
            raise ValueError(f"{name} is set by Noctiflux")
        if not isinstance(value, str) or len(value) > 4000 or not value.isprintable() or not value.isascii():
            raise ValueError(f"The value of {name} must be a single line of plain text")
    return headers


# Sending

def record(con, uid, cause, variables, slot=None):
    """Called by a task. Only the file and its library are sent: the shared variables can hold passwords."""
    details = {name: variables[name] for name in ("file", "library") if variables.get(name)}
    if slot and slot.startswith("release:"):
        details["version"] = slot.split(":")[1]
    enqueue(con, uid, EVENTS.get(cause, cause), details)


def enqueue(con, uid, event, details):
    now, key = time.time(), uuid.uuid4().hex
    body = json.dumps({"id": key, "event": event, "time": formatdate(now, usegmt=True), "timestamp": int(now), "server": {"name": "Noctiflux", "version": VERSION}, **details},
                      ensure_ascii=False, default=str)
    con.execute("INSERT INTO event_deliveries(id,address,event,body,created,due,status) VALUES(?,?,?,?,?,?,?)", (key, uid, event, body, now, now, WAITING))
    changed.set()


def signature(secret, stamp, body):
    return "sha256=" + hmac.new(secret.encode(), f"{stamp}.".encode() + body, hashlib.sha256).hexdigest()


def post(saved, key, event, body):
    """Returns what went wrong, or None, and whether another attempt makes sense."""
    raw, stamp = body.encode(), int(time.time())
    headers = {**saved["headers"], "Content-Type": "application/json", "X-Noctiflux-Event": event, "X-Noctiflux-Delivery": key, "X-Noctiflux-Timestamp": str(stamp)}
    if saved["secret"]:
        headers["X-Noctiflux-Signature"] = signature(saved["secret"], stamp, raw)
    try:
        with urlopen(Request(saved["url"], data=raw, headers=headers, method="POST"), timeout=20) as response:
            response.read(1024)
        return None, False
    except HTTPError as error:
        error.close()
        # A wrong address or password will not get better by itself.
        return f"The address answered with {error.code}", error.code >= 500 or error.code in (408, 425, 429)
    except (OSError, ValueError, HTTPException) as error:
        return reason(error), True


def deliver(database, now=None):
    """Send what is due. Returns the seconds until the next attempt, or None."""
    now = now or time.time()
    with closing(database()) as con:
        due = con.execute("SELECT id,address,event,body,attempts FROM event_deliveries WHERE status=? AND due<=? ORDER BY created LIMIT 50", (WAITING, now)).fetchall()
        for key, uid, event, body, attempts in due:
            saved = credential_store.load(con, TABLE, uid) if exists(con, uid) else None
            problem, again = post(saved, key, event, body) if saved else ("That address is gone", False)
            waits = RETRIES[attempts] if problem and again and attempts < len(RETRIES) else None
            with con:
                con.execute("UPDATE event_deliveries SET attempts=attempts+1,status=?,detail=?,due=? WHERE id=?",
                            (WAITING if waits else FAILED if problem else SENT, problem or "", time.time() + waits if waits else None, key))
        with con:
            con.execute("DELETE FROM event_deliveries WHERE status<>? AND created<?", (WAITING, now - KEPT_DAYS * 86400))
            for uid, in con.execute("SELECT address FROM event_deliveries WHERE status<>? GROUP BY address HAVING COUNT(*)>?", (WAITING, KEPT)).fetchall():
                con.execute("""DELETE FROM event_deliveries WHERE address=? AND status<>? AND id NOT IN (
                    SELECT id FROM event_deliveries WHERE address=? AND status<>? ORDER BY created DESC LIMIT ?)""", (uid, WAITING, uid, WAITING, KEPT))
        following = con.execute("SELECT MIN(due) FROM event_deliveries WHERE status=?", (WAITING,)).fetchone()[0]
    return None if following is None else max(0, following - time.time())


def start(database):
    def work():
        while True:
            changed.clear()
            try:
                pause = deliver(database)
            except Exception:
                log.exception("Events could not be sent")
                pause = 60
            changed.wait(300 if pause is None else min(300, max(1, pause)))
    threading.Thread(target=work, name="events", daemon=True).start()
