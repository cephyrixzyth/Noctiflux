"""Preserve report row order when a catalog is copied between databases."""

from collections import defaultdict
from datetime import datetime, timezone
from math import ceil, isqrt
import os
import sqlite3
from struct import unpack
from uuid import UUID


TABLE = "report_transfer_optimization"
UID_ORDER = "hf_transfer_job_order"
TABLE_DDL = f"""CREATE TABLE {TABLE} (
    position INTEGER PRIMARY KEY, job TEXT NOT NULL UNIQUE, provider TEXT NOT NULL,
    status INTEGER NOT NULL, hold_until TEXT NOT NULL, library_uid TEXT NOT NULL,
    name TEXT, library_name TEXT, input_bytes INTEGER, output_bytes INTEGER, additional TEXT,
    agent TEXT, finished TEXT, raw_finished TEXT, attempt INTEGER NOT NULL)"""
INDEXES = {
    "report_transfer_optimization_hold": f"CREATE INDEX report_transfer_optimization_hold ON {TABLE}(status,hold_until,library_uid)",
    "report_transfer_optimization_lookup": f"CREATE INDEX report_transfer_optimization_lookup ON {TABLE}(status)",
}
DELETE_TRIGGER = "remove_report_transfer_optimization"
DELETE_DDL = f"""CREATE TRIGGER {DELETE_TRIGGER} AFTER DELETE ON jobs BEGIN
    DELETE FROM {TABLE} WHERE job=OLD.id;
END"""

# .NET 10 HashHelpers.Primes (MIT), used by ConcurrentDictionary when it grows.
# https://github.com/dotnet/runtime/blob/v10.0.0/src/libraries/System.Private.CoreLib/src/System/Collections/HashHelpers.cs
CAPACITIES = (
    3, 7, 11, 17, 23, 29, 37, 47, 59, 71, 89, 107, 131, 163, 197, 239, 293, 353, 431, 521, 631, 761, 919,
    1103, 1327, 1597, 1931, 2333, 2801, 3371, 4049, 4861, 5839, 7013, 8419, 10103, 12143, 14591, 17519,
    21023, 25229, 30293, 36353, 43627, 52361, 62851, 75431, 90523, 108631, 130363, 156437, 187751,
    225307, 270371, 324449, 389357, 467237, 560689, 672827, 807403, 968897, 1162687, 1395263, 1674319,
    2009191, 2411033, 2893249, 3471899, 4166287, 4999559, 5999471, 7199369,
)


def bucket_capacity(minimum):
    for capacity in CAPACITIES:
        if capacity >= minimum:
            return capacity
    candidate = minimum | 1
    while (candidate - 1) % 101 == 0 or any(candidate % factor == 0 for factor in range(3, isqrt(candidate) + 1, 2)):
        candidate += 2
    return candidate


def guid_hash(uid):
    a, b, c, d = unpack("<4I", uid.bytes_le)
    return a ^ b ^ c ^ d


def processor_count():
    override = os.environ.get("DOTNET_PROCESSOR_COUNT", "")
    if override.isascii() and override.isdecimal() and len(override) <= 5 and 0 < int(override):
        return int(override)
    return getattr(os, "process_cpu_count", os.cpu_count)() or 1


def cache_order(keys, processors):
    """Return the GUID cache's sequential insertion and Values traversal order."""
    locks = processors
    capacity = bucket_capacity(max(31, locks))
    counts = [0] * locks
    budget = capacity // locks
    buckets = defaultdict(list)
    count = 0
    for key, uid in keys:
        hashed = guid_hash(uid)
        bucket = hashed % capacity
        buckets[bucket].append((key, hashed))
        lock = bucket % locks
        counts[lock] += 1
        count += 1
        if counts[lock] <= budget:
            continue
        if count < capacity // 4:
            budget *= 2
            continue
        capacity = bucket_capacity(capacity * 2)
        if locks < 1024:
            locks *= 2
        counts = [0] * locks
        enlarged = defaultdict(list)
        for index in sorted(buckets):
            for record in reversed(buckets[index]):
                target = record[1] % capacity
                enlarged[target].append(record)
                counts[target % locks] += 1
        buckets = enlarged
        budget = max(1, capacity // locks)
    return [key for index in sorted(buckets) for key, _ in reversed(buckets[index])]


def valid_keys(source):
    for key, in source.execute("SELECT id FROM jobs ORDER BY rowid"):
        try:
            uid = UUID(key)
        except (ValueError, AttributeError, TypeError):
            continue
        yield key, uid


def setup(connection):
    connection.execute(TABLE_DDL.replace("CREATE TABLE", "CREATE TABLE IF NOT EXISTS", 1))
    for ddl in INDEXES.values():
        connection.execute(ddl.replace("CREATE INDEX", "CREATE INDEX IF NOT EXISTS", 1))
    connection.execute(DELETE_DDL.replace("CREATE TRIGGER", "CREATE TRIGGER IF NOT EXISTS", 1))


def prepare(source, entries, provider):
    """Add a transfer projection without modifying the portable source database."""
    tables = {name for kind, name, _, _ in entries if kind == "table"}
    if not {"jobs", "report_jobs", "native_job_history", "report_library"} <= tables:
        return entries
    report_columns = {row[1] for row in source.execute("PRAGMA table_info(report_jobs)")}
    if not {"optimization", "finished", "agent", "input_bytes", "output_bytes"} <= report_columns:
        return entries
    if TABLE in tables:
        if source.execute(f"SELECT 1 FROM {TABLE} WHERE provider=? LIMIT 1", (provider,)).fetchone():
            return entries
    detection = " OR r.input_media IS NOT NULL" if "input_media" in report_columns else ""
    if not source.execute(f"""SELECT 1 FROM report_jobs r JOIN jobs j ON j.id=r.job
        WHERE (r.finished IS NOT NULL AND j.status='Complete'){detection} LIMIT 1""").fetchone():
        return entries
    keys = valid_keys(source)
    if provider == "postgres":
        ids = cache_order(keys, processor_count())
    else:
        ids = [key for key, _ in sorted(keys, key=lambda item: item[1].int)]
    if not ids:
        return entries
    source.execute(f"CREATE TEMP TABLE {UID_ORDER}(position INTEGER PRIMARY KEY, job TEXT NOT NULL UNIQUE)")
    source.executemany(f"INSERT INTO {UID_ORDER} VALUES(?,?)", enumerate(ids, 1))
    source.execute(TABLE_DDL.replace("CREATE TABLE", "CREATE TEMP TABLE", 1))
    for name, ddl in INDEXES.items():
        source.execute(ddl.replace(f"INDEX {name}", f"INDEX temp.{name}", 1))
    # The transferred catalog uses the target's clock precision. Keep the
    # original clock and attempt so the report can recognize a later run.
    precision = 23 if provider == "postgres" else 19
    document = "CASE WHEN json_valid(h.document) THEN h.document END"
    attempt = "COALESCE(r.attempt,0)" if "attempt" in report_columns else "0"
    source.execute(f"""INSERT INTO temp.{TABLE}
        SELECT o.position, j.id, ?, (j.status='Complete'),
            COALESCE(substr(json_extract({document},'$.holdUntil'),1,?), '0001-01-01 00:00:00'),
            COALESCE(l.uid,'00000000-0000-0000-0000-000000000000'),
            j.name,l.name,r.input_bytes,r.output_bytes,
            CASE WHEN json_valid(r.optimization) THEN
                json_set(COALESCE(json_extract({document},'$.additional'),'{{}}'),'$.OptimizeInfo',json(r.optimization))
                ELSE json_extract({document},'$.additional') END,
            r.agent,substr(r.finished,1,?),r.finished,{attempt}
        FROM temp.{UID_ORDER} o JOIN jobs j ON j.id=o.job
        LEFT JOIN report_jobs r ON r.job=j.id
        LEFT JOIN report_library l ON l.job=j.id
        LEFT JOIN native_job_history h ON h.job=j.id
        ORDER BY o.position""", (provider, precision, precision))
    # SQLite lists the newest index first. Create the status index before the
    # hold index in PostgreSQL so a cold plan can use the composite scan.
    stored = [entry for entry in entries if entry[2] != TABLE]
    stored.append(("table", TABLE, TABLE, TABLE_DDL))
    stored.extend(("index", name, TABLE, ddl) for name, ddl in INDEXES.items())
    if not any(entry[1] == DELETE_TRIGGER for entry in stored):
        stored.append(("trigger", DELETE_TRIGGER, "jobs", DELETE_DDL))
    return stored


def date_bound(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).replace(tzinfo=None).isoformat(sep=" ")


def bounds(since, due, period, postgres):
    from reporting import SERVER_CALENDAR_PERIOD, exact_rolling_bounds

    if period == "rolling":
        return exact_rolling_bounds(since, due, whole_seconds=False)
    if period == SERVER_CALENDAR_PERIOD:
        fraction = ".9990001" if postgres else ".0000001"
        return date_bound(since), date_bound(ceil(due) - 1) + fraction
    if period in ("today", "yesterday", "last3months", "last6months", "last12months", "custom"):
        fraction = ".9990001" if postgres and period != "custom" else ".0000001" if postgres else ".9999999"
        return date_bound(since), date_bound(due - 1) + fraction
    return date_bound(since), date_bound(due) + ".9999999"


def transfer_backend(con):
    if isinstance(con, sqlite3.Connection):
        return None
    from server_database import PostgresConnection
    from server_mysql_runtime import Connection as MySQLConnection

    if isinstance(con, PostgresConnection):
        exists, = con.execute("SELECT to_regclass(?) IS NOT NULL", (TABLE,)).fetchone()
        return "postgres" if exists else None
    if isinstance(con, MySQLConnection):
        exists = con.execute("""SELECT 1 FROM information_schema.tables
            WHERE table_schema=DATABASE() AND table_name=?""", (TABLE,)).fetchone()
        return "mysql" if exists else None
    return None


def transfer_window(con, since, due, period, postgres):
    from reporting import SERVER_CALENDAR_PERIOD, oracle_mysql_calendar_window

    if period == SERVER_CALENDAR_PERIOD and not postgres:
        if window := oracle_mysql_calendar_window(con, "raw_finished", since, due):
            return window
    return "finished>=? AND finished<?", bounds(since, due, period, postgres)


def apply_positions(rows, position):
    """Reorder source rows while leaving unranked records in their original slots."""
    rows = list(rows)
    ranked = [(rank, index) for index, row in enumerate(rows) if (rank := position(row)) is not None]
    ordered = iter(rows[index] for _, index in sorted(ranked))
    slots = {index for _, index in ranked}
    return [next(ordered) if index in slots else row for index, row in enumerate(rows)]


def detection_rank(con):
    if isinstance(con, sqlite3.Connection):
        if not con.execute("SELECT 1 FROM native_job_history WHERE document IS NOT NULL LIMIT 1").fetchone():
            return "NULL"
        return """CASE WHEN json_valid(h.document)
            THEN COALESCE(json_extract(h.document,'$.detectionSourcePosition'),
                          json_extract(h.document,'$.processingSourcePosition')) END"""
    if transfer_backend(con):
        # The detection query scans creation history in copied catalog order.
        # It includes failed and pending rows and has no status index predicate.
        return f"(SELECT position FROM {TABLE} copied_order WHERE copied_order.job=r.job)"
    return "NULL"


def positions(con, since, due, period):
    provider = transfer_backend(con)
    if not provider:
        return {}
    postgres = provider == "postgres"
    condition = ("jsonb_typeof(additional::jsonb -> 'OptimizeInfo')='object'" if postgres else
                 "JSON_EXTRACT(additional, '$.OptimizeInfo') IS NOT NULL")
    window, values = transfer_window(con, since, due, period, postgres)
    rows = con.execute(f"""SELECT job,name,library_uid,library_name,input_bytes,output_bytes,additional,agent,
            attempt,raw_finished FROM {TABLE}
        WHERE status=1 AND {window} AND {condition}""", values)
    return {(row[0], row[-2], row[-1]): index for index, row in enumerate(rows)}


def processing_positions(con, since, due, period, libraries=()):
    if isinstance(con, sqlite3.Connection):
        if not con.execute("""SELECT 1 FROM sqlite_schema
                WHERE type='table' AND name='native_job_history'""").fetchone():
            return {}
        rows = con.execute("""SELECT h.job,NULL,r.finished,
                       CASE WHEN json_valid(h.document)
                           THEN json_extract(h.document,'$.processingSourcePosition') END
            FROM native_job_history h JOIN report_jobs r ON r.job=h.job""")
        return {(job, attempt, finished): position for job, attempt, finished, position in rows if type(position) is int}
    provider = transfer_backend(con)
    if not provider:
        return {}
    window, parameters = transfer_window(con, since, due, period, provider == "postgres")
    if libraries:
        options = ",".join("?" for _ in libraries)
        selection = f" AND library_uid IN ({options})"
        parameters = (*parameters, *libraries)
    else:
        selection = ""
    # Use the provider's fetch order. The caller uses its live report window
    # and identity filters to decide which of these rows are still eligible.
    rows = con.execute(f"""SELECT job,name,agent,input_bytes,output_bytes,finished,library_uid,
            library_name,attempt,raw_finished FROM {TABLE}
        WHERE status=1 AND {window}{selection}""", parameters)
    return {(row[0], row[-2], row[-1]): index for index, row in enumerate(rows)}
