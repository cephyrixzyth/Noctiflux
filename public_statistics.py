"""Statistics over durable counters and watched-library records."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import logging
import re
import sqlite3
from threading import Thread
import time
from urllib.parse import parse_qs, parse_qsl

import audit_log

ROOT = "/api/statistics"
ROUTES = (
    f"POST {ROOT}/record-running-total", f"POST {ROOT}/record-average",
    f"GET {ROOT}/running-totals/{{name}}", f"GET {ROOT}/average/{{name}}",
    f"GET {ROOT}/storage-saved-raw", f"GET {ROOT}/storage-saved", f"POST {ROOT}/clear",
)
STORAGE = ("STORAGE_SAVED", "STORAGE_SAVED_MONTH")
RECORD_ACTIONS = {"record-running-total":"running-totals", "record-average":"average"}
STORAGE_SYNC_DELAY = 5
MAX_STORAGE_SYNC_DELAY = 60


def setup_storage_sync(con):
    con.execute("""CREATE TABLE IF NOT EXISTS api_storage_sync(
        id INTEGER PRIMARY KEY, first_at REAL, due_at REAL)""")
    con.execute("INSERT OR IGNORE INTO api_storage_sync(id) VALUES(1)")


def setup(con):
    con.executescript("""
        CREATE TABLE IF NOT EXISTS api_statistic_values(
            name TEXT NOT NULL, kind TEXT NOT NULL, bucket TEXT NOT NULL, total INTEGER NOT NULL,
            PRIMARY KEY(name,kind,bucket));
        CREATE TABLE IF NOT EXISTS api_hidden_storage(name TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS api_storage_savings(name TEXT PRIMARY KEY, data TEXT NOT NULL);
        CREATE TRIGGER IF NOT EXISTS refresh_storage_statistics AFTER UPDATE OF status ON jobs
        WHEN NEW.status IN ('Complete','Failed') AND OLD.status!=NEW.status BEGIN
            DELETE FROM api_hidden_storage;
            DELETE FROM api_statistic_values WHERE name IN ('STORAGE_SAVED','STORAGE_SAVED_MONTH');
        END;
    """)
    with con:
        setup_storage_sync(con)
        con.execute("DELETE FROM api_hidden_storage")
        con.execute("DELETE FROM api_statistic_values WHERE name IN (?,?)",STORAGE)
        con.execute("DELETE FROM api_storage_savings")
        con.execute("UPDATE api_storage_sync SET first_at=NULL,due_at=NULL WHERE id=1")


def record(con,name,kind,bucket):
    """Update a series inside the caller's write transaction."""
    if not name.strip() or not bucket.strip():
        return
    con.execute("DELETE FROM api_statistic_values WHERE name=? AND kind!=?", (name,kind))
    con.execute("""INSERT INTO api_statistic_values VALUES(?,?,?,1)
                ON CONFLICT(name,kind,bucket) DO UPDATE SET total=api_statistic_values.total+1""", (name,kind,bucket))
    if name in STORAGE:
        con.execute("INSERT OR IGNORE INTO api_hidden_storage VALUES(?)",(name,))
        con.execute("UPDATE api_storage_savings SET data='[]' WHERE name=?", (name,))


def record_workflow(con, action, name, value):
    if not isinstance(name, str) or len(name) > 255:
        raise ValueError("Expected a statistic name of up to 255 characters")
    if action == "record-average":
        if type(value) is not int or not -(2**31) <= value < 2**31:
            raise ValueError("Expected a signed 32-bit statistic value")
    elif not isinstance(value, str):
        raise ValueError("Expected a text statistic value")
    record(con, name, RECORD_ACTIONS[action], str(value))


def values(con,name,kind):
    return dict(con.execute("""SELECT bucket,total FROM api_statistic_values
                              WHERE name=? AND kind=? ORDER BY rowid""",(name,kind)))


def clear(con,name,address):
    with con:
        con.execute("BEGIN IMMEDIATE")
        if name.strip():
            con.execute("DELETE FROM api_statistic_values WHERE name=?",(name,))
            targets = [name] if name in STORAGE else []
        else:
            con.execute("DELETE FROM api_statistic_values")
            targets = STORAGE
        con.executemany("INSERT OR IGNORE INTO api_hidden_storage VALUES(?)",((entry,) for entry in targets))
        con.executemany("UPDATE api_storage_savings SET data='[]' WHERE name=?", ((entry,) for entry in targets))
        audit_log.observed(con,"Statistic",audit_log.named_key(name),"Cleared","values","API","api",address)


def storage(con, period=0, now=None):
    name = STORAGE[period==31]
    if now is None:
        row = con.execute("SELECT data FROM api_storage_savings WHERE name=?", (name,)).fetchone()
        if row is not None:
            return json.loads(row[0])
    return storage_rows(con, period, now)


def storage_rows(con, period, now):
    name = STORAGE[period==31]
    cutoff = ""
    if period==31:
        now = now or datetime.now(timezone.utc)
        cutoff = (now.astimezone(timezone.utc) - timedelta(days=31)).replace(tzinfo=None).isoformat(sep=" ")
    rows = con.execute("""
        SELECT l.name,COUNT(*),
               SUM(CASE WHEN r.input_bytes>0 AND COALESCE(m.bytes,r.output_bytes)>0 THEN r.input_bytes ELSE 0 END),
               SUM(CASE WHEN r.input_bytes>0 AND COALESCE(m.bytes,r.output_bytes)>0 THEN COALESCE(m.bytes,r.output_bytes) ELSE 0 END)
        FROM report_jobs r JOIN report_library b ON b.job=r.job
        JOIN libraries l ON json_extract(l.options,'$.library_uid')=b.uid
        LEFT JOIN reported_missing_outputs m ON m.job=r.job
        WHERE NOT EXISTS(SELECT 1 FROM api_hidden_storage WHERE name=?)
          AND (?='' OR r.finished>=?)
        GROUP BY b.uid,l.name ORDER BY b.uid
    """,(name,cutoff,cutoff))
    return [dict(library=name,totalFiles=count,originalSize=int(original),finalSize=int(final))
            for name,count,original,final in rows]


def request_storage_sync(con, *, now=None):
    now = time.time() if now is None else now
    con.execute("""UPDATE api_storage_sync SET
        due_at=CASE WHEN first_at IS NOT NULL AND first_at+?<? THEN first_at+? ELSE ? END,
        first_at=COALESCE(first_at,?) WHERE id=1""",
        (MAX_STORAGE_SYNC_DELAY, now + STORAGE_SYNC_DELAY, MAX_STORAGE_SYNC_DELAY,
         now + STORAGE_SYNC_DELAY, now))


def sync_storage(con, now):
    """Publish both saved-statistics windows in the caller's write transaction."""
    con.execute("DELETE FROM api_hidden_storage")
    con.execute("DELETE FROM api_statistic_values WHERE name IN (?,?)", STORAGE)
    stamp = datetime.fromtimestamp(now, timezone.utc)
    # PostgreSQL holds the connection lock while consuming the batch parameters.
    snapshots = [(name, json.dumps(storage_rows(con, period, stamp)))
                 for period, name in zip((0, 31), STORAGE)]
    con.executemany("""INSERT INTO api_storage_savings(name,data) VALUES(?,?)
        ON CONFLICT(name) DO UPDATE SET data=excluded.data""", snapshots)
    con.execute("UPDATE api_storage_sync SET first_at=NULL,due_at=NULL WHERE id=1")


def next_storage_sync(now):
    local = datetime.fromtimestamp(now)
    boundary = local.replace(hour=0, minute=0, second=0, microsecond=0)
    while boundary < local + timedelta(minutes=3):
        boundary += timedelta(hours=3)
    return boundary.timestamp()


def sync_storage_if_due(con, now, boundary):
    query = "SELECT due_at FROM api_storage_sync WHERE id=1"
    due, = con.execute(query).fetchone()
    if now < boundary and (due is None or now < due):
        return
    with con:
        con.execute("BEGIN IMMEDIATE")
        due, = con.execute(query).fetchone()
        if now >= boundary or (due is not None and now >= due):
            sync_storage(con, now)


def start_storage_sync(database):
    def run():
        boundary = next_storage_sync(time.time())
        while True:
            now = time.time()
            try:
                with closing(database()) as con:
                    sync_storage_if_due(con, now, boundary)
                if now >= boundary:
                    boundary = next_storage_sync(now)
            except sqlite3.Error:
                logging.getLogger(__name__).exception("Could not refresh storage savings")
            time.sleep(1)

    Thread(target=run, name="storage-savings-refresh", daemon=True).start()


def storage_chart(rows):
    def saved(row):
        return row["originalSize"]-row["finalSize"]

    def combine(label,items):
        return dict(library=label,totalFiles=sum(r["totalFiles"] for r in items),
                    originalSize=sum(r["originalSize"] for r in items),finalSize=sum(r["finalSize"] for r in items))

    ordered = sorted(rows,key=saved,reverse=True)
    if len(ordered)>5:
        ordered = ordered[:4]+[combine("Other",ordered[4:])]
    ordered.append(combine("Total",ordered))
    return dict(series=[dict(name="Final Size",data=[row["finalSize"] for row in ordered]),
                        dict(name="Savings",data=[max(0,saved(row)) for row in ordered]),
                        dict(name="Increase",data=[max(0,-saved(row)) for row in ordered])],
                labels=[row["library"].replace("###TOTAL###","Total") for row in ordered],
                items=[row["totalFiles"] for row in ordered])


def integer(value,label):
    value = value.strip()
    if not re.fullmatch(r"[+-]?[0-9]+",value):
        raise ValueError(f"{label} must be a signed 32-bit integer")
    number = int(value)
    if not -(2**31)<=number<2**31:
        raise ValueError(f"{label} must be a signed 32-bit integer")
    return number


def serve(handler,con,suffix):
    parameters = handler.path.partition("?")[2]
    try:
        if handler.command=="GET":
            if suffix=="storage-saved":
                return handler.reply(storage_chart(storage(con)))
            if suffix=="storage-saved-raw":
                days = next((value for key, value in parse_qsl(parameters, keep_blank_values=True)
                             if key.lower() == "days"), "0")
                try:
                    period = integer(days, "Days")
                except ValueError:
                    period = 0
                return handler.reply(storage(con, period))
            kind,_,name = suffix.partition("/")
            if kind in ("running-totals","average") and name:
                return handler.reply(values(con,name,kind))
        elif handler.command=="POST":
            query = {key.lower():vals[-1] for key,vals in parse_qs(parameters,keep_blank_values=True).items()}
            name = query.get("name","")
            if len(name)>255:
                raise ValueError("Statistic names support up to 255 characters")
            if suffix in RECORD_ACTIONS:
                value = query.get("value","")
                if suffix == "record-average":
                    value = str(integer(query.get("value","0"),"Value"))
                with con:
                    con.execute("BEGIN IMMEDIATE")
                    record(con,name,RECORD_ACTIONS[suffix],value)
                return handler.reply(b"")
            if suffix=="clear":
                clear(con,name,handler.client_address[0])
                return handler.reply(b"")
    except ValueError as error:
        return handler.reply({"error":str(error)},code=400)
    return handler.reply({"error":"Unknown endpoint"},code=404)
