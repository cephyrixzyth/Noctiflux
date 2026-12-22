"""Storage for job logs and their retention."""

from contextlib import closing
from datetime import datetime, timedelta
import json
import logging
import re
import sqlite3
import threading
import time
import zlib

import native_job_logs
import service_logs


retention_changed = threading.Event()
RETENTION_HOUR = 5
ORPHAN_GRACE = 3600
DAY_SECONDS = 86_400
PAGE_SIZE = 250
MESSAGE_BYTES_COLUMN = "message_bytes BLOB"
NATIVE_POLLING_COMPLETION = "native-polling-runner-completion"
POLLING_TAIL = "polling-runner-tail"
SCHEMA = f"""
    CREATE TABLE events(
        rowid INTEGER PRIMARY KEY AUTOINCREMENT,
        job TEXT,
        stamp TEXT DEFAULT CURRENT_TIMESTAMP,
        message TEXT,
        source TEXT NOT NULL DEFAULT 'server',
        {MESSAGE_BYTES_COLUMN}
    )
"""


def setup(con):
    """Create or upgrade the event log inside the caller's write transaction."""
    columns = {row[1] for row in con.execute("PRAGMA table_info(events)")}
    if not columns:
        con.execute(SCHEMA)
    elif "rowid" not in columns:
        # Preserve the numeric checkpoints used by in-flight agent attempts.
        trigger = native_job_logs.RUNNER_BOUNDARY_START
        had_runner_boundary = con.execute("SELECT 1 FROM sqlite_schema WHERE type='trigger' AND name=?",
                                          (trigger,)).fetchone()
        if had_runner_boundary:
            con.execute(f"DROP TRIGGER {trigger}")
        con.execute("ALTER TABLE events RENAME TO events_before_ids")
        con.execute(SCHEMA)
        source = "source" if "source" in columns else "'legacy'"
        stamp = "stamp" if "stamp" in columns else "CURRENT_TIMESTAMP"
        con.execute(f"""INSERT INTO events(rowid,job,stamp,message,source)
                       SELECT rowid,job,{stamp},message,{source} FROM events_before_ids""")
        con.execute("DROP TABLE events_before_ids")
        floor = 0
        if had_runner_boundary:
            cutoff, = con.execute("SELECT COALESCE(MAX(after_event),0) FROM runner_log_boundaries").fetchone()
            floor = max(floor, cutoff)
            native_job_logs.install_runner_boundary_start(con)
        if floor > 0:
            # The legacy table may already have lost its highest numbered rows.
            con.execute("""INSERT INTO sqlite_sequence(name,seq)
                           SELECT 'events',0 WHERE NOT EXISTS
                           (SELECT 1 FROM sqlite_sequence WHERE name='events')""")
            con.execute("UPDATE sqlite_sequence SET seq=max(seq,?) WHERE name='events'", (floor,))
    elif "message_bytes" not in columns:
        con.execute(f"ALTER TABLE events ADD COLUMN {MESSAGE_BYTES_COLUMN}")
    con.execute("CREATE INDEX IF NOT EXISTS event_job ON events(job)")


def message_fields(message):
    if isinstance(message, str) and "\0" in message:
        # Keep a searchable projection for SQL and the exact UTF-8 for log delivery.
        return message.replace("\0", "\ufffd"), message.encode("utf-8")
    return message, None


def log_message(message, exact):
    return message if exact is None else bytes(exact).decode("utf-8")


def append(con, job, message, source="server", *, checkpoint=False):
    text, exact = message_fields(message)
    insert = "INSERT INTO events(job,message,source,message_bytes) VALUES(?,?,?,?)"
    if checkpoint:
        return con.execute(insert + " RETURNING rowid", (job, text, source, exact)).fetchone()[0]
    con.execute(insert, (job, text, source, exact))


def retain_polling_completion(con, job, executor, event):
    """A full Polling log supersedes the plain fragments from that run."""
    con.execute("DELETE FROM events WHERE job=? AND source=?", (job, POLLING_TAIL))
    con.execute("DELETE FROM native_job_logs WHERE job=? AND kind=?", (job, NATIVE_POLLING_COMPLETION))
    payload = json.dumps([executor, event]).encode("utf-8")
    con.execute("INSERT INTO native_job_logs(job,kind,content,written_at) VALUES(?,?,?,?)",
                (job, NATIVE_POLLING_COMPLETION, zlib.compress(payload), time.time()))


def polling_completion(con, job, boundary):
    """The runner that finished the job and its last runner event, or None."""
    saved = native_job_logs.text(con, job, NATIVE_POLLING_COMPLETION)
    if saved is None:
        return None
    executor, checkpoint = json.loads(saved)
    if boundary is not None and checkpoint <= boundary:
        return None
    if not con.execute("SELECT 1 FROM events WHERE job=? AND rowid=? AND source='runner'", (job, checkpoint)).fetchone():
        return None
    return executor, checkpoint


def retain_native_polling_completion(con, job, executor):
    boundary = native_job_logs.runner_boundary(con, job) or 0
    row = con.execute("SELECT MAX(rowid) FROM events WHERE job=? AND source='runner' AND rowid>?",
                      (job, boundary)).fetchone()
    if row[0] is not None:
        retain_polling_completion(con, job, executor, row[0])


def current_polling_completion(con, job, executor):
    # A receipt from an earlier attempt may still be retried after the job was run again.
    finished = con.execute("""SELECT 1 FROM jobs WHERE id=? AND status IN ('Complete','Failed','Cancelled')
                             AND NOT EXISTS (SELECT 1 FROM leases WHERE job=?)""", (job, job)).fetchone()
    if not finished:
        return None
    boundary = native_job_logs.runner_boundary(con, job)
    completion = polling_completion(con, job, boundary)
    return completion if completion is not None and completion[0] == executor else None


def append_polling_tail(con, job, executor, text, overwrite, *, require_canonical=False):
    completion = current_polling_completion(con, job, executor)
    if completion is None:
        return False
    checkpoint = completion[1]
    if require_canonical:
        retained = con.execute("""SELECT 1 FROM events WHERE job=? AND source='runner'
                                  AND rowid>? AND rowid<=? AND message=? LIMIT 1""",
                               (job, native_job_logs.runner_boundary(con, job) or 0, checkpoint, text)).fetchone()
        if not retained:
            return False
    text = text.strip()
    if overwrite:
        con.execute("DELETE FROM events WHERE job=? AND source=? AND rowid>?", (job, POLLING_TAIL, checkpoint))
    elif con.execute("SELECT 1 FROM events WHERE job=? AND source=? AND rowid>? LIMIT 1",
                     (job, POLLING_TAIL, checkpoint)).fetchone():
        text += "\n"
    append(con, job, text, POLLING_TAIL)
    return True


def signed_polling_log(con, job, boundary):
    completion = polling_completion(con, job, boundary)
    if completion is None:
        return None
    rows = con.execute("SELECT message,message_bytes FROM events WHERE job=? AND source=? AND rowid>? ORDER BY rowid",
                       (job, POLLING_TAIL, completion[1]))
    tail = [log_message(*row) for row in rows]
    if not tail:
        return None
    return native_job_logs.plain_log("".join(tail).encode("utf-8")).decode("utf-8")


def page(con, job, source, after):
    rows = con.execute("""
        WITH log_state AS (
            SELECT j.id, j.status, CASE WHEN ? > 0 AND NOT EXISTS (
                SELECT 1 FROM events previous
                WHERE previous.rowid = ? AND previous.job = j.id
                    AND previous.source IN (?, 'legacy')
            ) THEN 1 ELSE 0 END AS reset
            FROM jobs j WHERE j.id = ? AND NOT EXISTS (
                SELECT 1 FROM replaced_library_jobs replaced WHERE replaced.job = j.id
            )
        )
        SELECT log_state.status, log_state.reset, e.rowid, e.stamp, e.message, e.message_bytes
        FROM log_state LEFT JOIN events e ON e.job = log_state.id
            AND e.source IN (?, 'legacy')
            AND (e.rowid > ? OR log_state.reset = 1)
        ORDER BY e.rowid LIMIT ?
    """, (after, after, source, job, source, after, PAGE_SIZE + 1)).fetchall()
    if not rows:
        return None
    status, reset = rows[0][:2]
    events = [[row[2], row[3], log_message(row[4], row[5])] for row in rows[:PAGE_SIZE] if row[2] is not None]
    return {"status": status, "reset": bool(reset), "events": events,
            "after": events[-1][0] if events else 0 if reset else after,
            "more": len(rows) > PAGE_SIZE}


def legacy_local_completion(con, job, attempt):
    """Identify a legacy server-run completion from its retained dispatch history."""
    report = con.execute("""SELECT 1 FROM report_jobs WHERE job=? AND attempt=? AND agent='Local'""", (job, attempt)).fetchone()
    if not report:
        return False
    messages = [message for message, in con.execute("""SELECT message FROM events WHERE job=? AND source='server'
        AND (message LIKE 'Started on local runner %' OR message LIKE 'Claimed by %'
          OR message LIKE 'Dispatched to %' OR message LIKE 'Awaiting pre-execution check on %'
          OR message LIKE 'Awaiting workspace check on %')""", (job,))]
    return bool(messages and all(re.fullmatch(r"Started on local runner [1-9][0-9]*", message)
                                 for message in messages))


def prune(con, days, *, now):
    cutoff = now - days * DAY_SECONDS if days else None
    # Each server and runner log ages as a unit. A recent entry keeps its earlier context.
    con.execute("""DELETE FROM events WHERE (job,source) IN (
        SELECT logs.job,logs.source
        FROM (SELECT job,source,MAX(stamp) AS written FROM events GROUP BY job,source) logs
        LEFT JOIN jobs j ON j.id=logs.job
        WHERE ((j.id IS NULL AND unixepoch(logs.written)<=?)
               OR (j.status NOT IN ('Queued','Running','Stopping') AND unixepoch(logs.written)<?))
          AND logs.job NOT IN (SELECT job FROM failure_runs WHERE job IS NOT NULL
                                AND status NOT IN ('Failed','Complete'))
    )""", (now - ORPHAN_GRACE, cutoff))
    if cutoff is not None:
        con.execute("DELETE FROM native_job_logs WHERE written_at<?", (cutoff,))


def delay_until_daily_cleanup(now):
    local_time = datetime.fromtimestamp(now)
    next_run = local_time.replace(hour=RETENTION_HOUR, minute=0, second=0, microsecond=0)
    if next_run <= local_time:
        next_run += timedelta(days=1)
    return next_run.timestamp() - now


def start_retention(database):
    def run():
        while True:
            retention_changed.clear()
            try:
                with closing(database()) as con, con:
                    con.execute("BEGIN IMMEDIATE")
                    prune(con, service_logs.settings(con)["jobRetentionDays"], now=time.time())
            except Exception:
                logging.getLogger(__name__).exception("Could not expire library file logs")
                retention_changed.wait(60)
            else:
                retention_changed.wait(delay_until_daily_cleanup(time.time()))

    threading.Thread(target=run, name="library-file-log-retention", daemon=True).start()
