"""Account-scoped FileDrop page subscriptions and event fragments."""
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from html import escape
import threading
import time
from unicodedata import category
from urllib.parse import quote

ACTIVE = {"Queued", "Running", "Stopping"}
TABLE = "drop_status_events"
SCHEMA = """CREATE TABLE drop_status_events(
    rowid INTEGER PRIMARY KEY AUTOINCREMENT,
    owner TEXT NOT NULL, publication_uid TEXT NOT NULL,
    job TEXT NOT NULL, job_order INTEGER NOT NULL, job_name TEXT NOT NULL,
    flow TEXT, status TEXT NOT NULL, result TEXT, cost INTEGER NOT NULL, mime_type TEXT,
    stamp TEXT DEFAULT CURRENT_TIMESTAMP
)"""
TRIGGERS = {
    "drop_status_added": ("drop_submissions", """CREATE TRIGGER drop_status_added AFTER INSERT ON drop_submissions
WHEN NEW.flow_uid IS NOT NULL BEGIN
    INSERT INTO drop_status_events(owner,publication_uid,job,job_order,job_name,flow,status,result,cost,mime_type)
    SELECT o."user",NEW.flow_uid,j.id,j.rowid,j.name,j.flow,j.status,j.result,COALESCE(o.cost,0),NEW.mime_type
      FROM jobs j JOIN drop_owners o ON o.job=j.id WHERE j.id=NEW.job AND j.name IS NOT NULL AND j.status IS NOT NULL AND o."user" IS NOT NULL;
END"""),
    "drop_status_changed": ("jobs", """CREATE TRIGGER drop_status_changed AFTER UPDATE OF status ON jobs
WHEN OLD.status IS NOT NEW.status AND NEW.status IS NOT NULL AND NEW.name IS NOT NULL BEGIN
    INSERT INTO drop_status_events(owner,publication_uid,job,job_order,job_name,flow,status,result,cost,mime_type)
    SELECT o."user",s.flow_uid,NEW.id,NEW.rowid,NEW.name,NEW.flow,NEW.status,NEW.result,COALESCE(o.cost,0),
           CASE WHEN NEW.status='Queued' THEN NULL ELSE s.mime_type END
      FROM drop_owners o JOIN drop_submissions s ON s.job=o.job
      WHERE o.job=NEW.id AND s.flow_uid IS NOT NULL AND o."user" IS NOT NULL;
END"""),
}


def setup(con):
    con.execute(SCHEMA.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))
    for _, ddl in TRIGGERS.values():
        con.execute(ddl.replace("CREATE TRIGGER ", "CREATE TRIGGER IF NOT EXISTS ", 1))


def expire(con, now):
    cutoff = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(now - 3600))
    con.execute("DELETE FROM drop_status_events WHERE stamp<?", (cutoff,))


@dataclass
class Account:
    histories: dict | None = None
    next_poll: float = 0
    cursor: int | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)


@dataclass
class Connection:
    owner: str
    account: Account
    selection: tuple[int, str] | None = None
    notices: deque = field(default_factory=lambda: deque(maxlen=32))
    batches: deque = field(default_factory=lambda: deque(maxlen=32))


class Pages:
    def __init__(self):
        self._active = {}
        self._accounts = {}
        self._lock = threading.Lock()

    @contextmanager
    def connect(self, page, owner):
        client = None
        with self._lock:
            previous = self._active.get(page)
            if previous is None or previous.owner == owner:
                account = self._accounts.get(owner)
                if account is None:
                    account = self._accounts[owner] = Account()
                client = self._active[page] = Connection(owner, account)
        try:
            yield client
        finally:
            with self._lock:
                if client is not None and self._active.get(page) is client:
                    del self._active[page]
                    if not any(other.owner == owner for other in self._active.values()):
                        del self._accounts[owner]

    def select(self, page, owner, selection):
        with self._lock:
            client = self._active.get(page)
            if client is None or client.owner != owner:
                return False
            client.selection = selection
            return True

    def notify(self, owner, severity, message):
        packet = frame("custom", f"toast-{severity}: {message}")
        with self._lock:
            for client in self._active.values():
                if client.owner == owner:
                    client.notices.append(packet)

    def connected(self, page, client):
        with self._lock:
            return self._active.get(page) is client

    def drain(self, page, client):
        with self._lock:
            if self._active.get(page) is not client:
                return None
            selection = client.selection
            notices = list(client.notices)
            client.notices.clear()
            batches = list(client.batches)
            client.batches.clear()
        packets = [packet for batch in batches for selected, packet in batch
                   if selected is None or selection == selected]
        return selection, notices, packets

    def refresh(self, client, read):
        account = client.account
        with account.lock:
            if time.monotonic() < account.next_poll:
                return account.histories
            current, changes, cursor = read(account.cursor)
            if account.histories is not None:
                projected = account.histories.copy()
                packets = []
                changing = {key for key, _ in changes}
                for key in ordered_keys(projected, current):
                    if key not in changing:
                        packets.extend(updates(key, projected.get(key, []), current.get(key, [])))
                for key, job in changes:
                    previous = projected.get(key, [])
                    records = transition(previous, job)
                    packets.extend(updates(key, previous, records))
                    projected[key] = records
                for key in ordered_keys(projected, current):
                    if key in changing:
                        packets.extend(updates(key, projected.get(key, []), current.get(key, [])))
                if packets:
                    with self._lock:
                        for other in self._active.values():
                            if other.account is account:
                                other.batches.append(packets)
            account.cursor = cursor
            account.histories = current
            account.next_poll = time.monotonic() + 1
            return current


def ordered_keys(previous, current):
    return sorted((key for key in previous.keys() | current.keys() if key[1]))


def has_filedrop_prefix(name, prefix):
    index = 0
    for char in name:
        kind = category(char)
        if (kind == "Cf" or (kind == "Cc" and char not in "\t\n\v\f\r\x85")
                or char == "\u034f" or "\ufe00" <= char <= "\ufe0f"):
            continue
        if char != prefix[index]:
            return False
        index += 1
        if index == len(prefix):
            return True
    return False


def normalize(name):
    if not name:
        return ""
    prefix = "FileDrop: "
    if name.startswith(prefix):
        name = name[len(prefix):]
    elif has_filedrop_prefix(name, prefix):
        encoded = name.encode("utf-16-le", errors="surrogatepass")
        name = encoded[len(prefix) * 2:].decode("utf-16-le", errors="surrogatepass")

    # The reference regex matches word characters one UTF-16 code unit at a time.
    return "".join(char if char == "İ" else char.lower() for char in name
                   if ord(char) <= 0xffff and char != "_"
                   and category(char) in ("Lu", "Ll", "Lt", "Lm", "Lo", "Mn", "Nd", "Pc"))


def frame(event, value):
    line = str(value).replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    return f"event: {event}\ndata: {line}\n\n".encode()


def row(job):
    key = quote(job["id"], safe="")
    name = escape(job["name"])
    status = escape(job["status"])
    output = []
    if job["status"] == "Complete":
        mode = job["preview_mode"]
        if mode:
            route = "/thumbnail/" if mode == 2 else "/my-image/"
            available = job.get("thumbnail_available") if mode == 2 else job["image_available"]
            output.append(f'<img src="{route}{key}" alt="{name}" loading="lazy">' if available
                          else "Preview unavailable")
        output.append(f'<a href="/download/{key}">Download</a>' if job["output_available"]
                      else "Output unavailable")
    size = job["output_bytes"] if job["status"] == "Complete" else job["input_bytes"]
    details = " ".join(part for part in (escape(job["mime_type"] or ""),
                                        f"{size:,} bytes" if size is not None else "", *output) if part)
    return f'<div data-job="{key}"><strong>{name}</strong> · {status} · {job["cost"]} tokens {details}</div>'


def split(history):
    queued, finished = [], []
    for job in history:
        (queued if job["status"] in ACTIVE else finished).append(job)
    return queued, finished



def transition(history, job):
    remaining = [old for old in history if old["id"] != job["id"]]
    queued, finished = split(remaining)
    if job["status"] in ACTIVE:
        queued.append(job)
        queued.sort(key=lambda item: item["job_order"])
    else:
        finished.insert(0, job)
    return queued + finished[:10]


def queue(uid, jobs):
    content = "".join(map(row, jobs)) or "<p>No queued files.</p>"
    return f'<div sse-swap="queue-{uid}" hx-swap="outerHTML">{content}</div>'


def files(uid, queued, finished):
    history = "".join(map(row, finished))
    return f'<section sse-swap="files" hx-swap="outerHTML">{queue(uid, queued)}<div sse-swap="processed-{uid}" hx-swap="afterbegin">{history}</div></section>'


def updates(key, previous, current):
    _, uid = key
    old_queue, old_finished = split(previous)
    new_queue, new_finished = split(current)
    previous_ids = {job["id"] for job in old_finished}
    added = [job for job in new_finished if job["id"] not in previous_ids]
    if new_queue != old_queue:
        yield None, frame("queue-" + uid, queue(uid, new_queue))
    for job in reversed(added):
        yield None, frame("processed-" + uid, row(job))
    if new_finished != added + old_finished:
        yield key, frame("files", files(uid, new_queue, new_finished))
