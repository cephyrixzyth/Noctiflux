"""Periodic discovery of stable files in user-selected local directories."""

import json
import math
import logging
import service_logs
import os
import re
import shutil
import sqlite3
import stat
import threading
import time
import uuid
from contextlib import ExitStack, closing, contextmanager, nullcontext
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple
from weakref import WeakValueDictionary

import graph
import agent_workspace
import audio_source
import folder_input
import native_files
import failure_flows
import library_output
import library_media
import library_inputs
import library_events
import flux_extras
import path_filters
import server_formulas
import public_api


_name_refresh_requested = threading.Event()
_NAME_REFRESH_PENDING = "refresh_recorded_name"
_STATE_SCAN_DEADLINE = "state_scan_deadline"
_scan_slots = WeakValueDictionary()
_scan_slots_lock = threading.Lock()
DISPATCH_POLICY_FIELD = "dispatch_policy_epoch"
DISPATCH_POLICY_EPOCH = uuid.uuid4().hex
# Watcher startup registers policies without invalidating an existing queue sort.
WATCHER_SETUP_DELAY = 10
SCAN_WAIT_SECONDS = 10
DISPATCH_SORT_DELAY = 1
DISPATCH_CLOCK_SQL = "(julianday('now') - 2440587.5) * 86400.0"
DISPATCH_SORT_EVENTS = {
    "dispatch_sort_after_add": "INSERT ON jobs WHEN NEW.status='Queued'",
    "dispatch_sort_after_remove": "DELETE ON jobs WHEN OLD.status='Queued'",
    "dispatch_sort_after_status": (
        "UPDATE OF status ON jobs WHEN OLD.status<>NEW.status "
        "AND (OLD.status='Queued' OR NEW.status='Queued')"
    ),
}
COMPACT_SAVINGS_DELAY = 10
COMPACT_SAVINGS_EVENTS = {
    "compact_savings_after_add": "INSERT ON jobs",
    "compact_savings_after_remove": "DELETE ON jobs",
    "compact_savings_after_status": (
        "UPDATE OF status ON jobs WHEN (OLD.status<>'Running' AND NEW.status='Running') OR "
        "(OLD.status IN ('Queued','Running') AND NEW.status IN ('Stopping','Cancelled'))"
    ),
}


class DetailNames:
    """Retain the pre-refresh label for an external provider's single-file view."""

    def __init__(self):
        self.lock = threading.Lock()
        self.names = {}

    def get(self, job, library, current_name):
        with self.lock:
            return self.names.get((job, library), current_name)


def refresh_recorded_names(con, detail_names=None, *, reconcile=False):
    selector = """SELECT id,name,options FROM libraries WHERE
                  json_extract(options,'$.refresh_recorded_name') IS NOT NULL"""
    if reconcile:
        selector += """ OR EXISTS (SELECT 1 FROM report_library r
            WHERE r.uid=json_extract(libraries.options,'$.library_uid')
              AND (r.name IS NULL OR r.name<>libraries.name))"""
    with detail_names.lock if detail_names is not None else nullcontext():
        previous = {}
        with con:
            if not con.execute("SELECT 1 FROM (" + selector + ") pending LIMIT 1").fetchone():
                return
            con.execute("BEGIN IMMEDIATE")
            for id_, name, raw in con.execute(selector).fetchall():
                options = json.loads(raw)
                uid = options["library_uid"]
                if detail_names is not None:
                    rows = con.execute("""SELECT r.job,r.name FROM report_library r
                        JOIN jobs j ON j.id=r.job WHERE r.uid=? AND (r.name IS NULL OR r.name<>?)""", (uid, name))
                    previous.update({(job, uid): label if label is not None else "Manually Added" for job, label in rows})
                con.execute("UPDATE report_library SET name=? WHERE uid=? AND (name IS NULL OR name<>?)",
                            (name, uid, name))
                if options.pop(_NAME_REFRESH_PENDING, None) is not None:
                    con.execute("UPDATE libraries SET options=? WHERE id=?", (json.dumps(options), id_))
        if detail_names is not None:
            for identity, name in previous.items():
                detail_names.names.setdefault(identity, name)


def active(schedule, now=None):
    if schedule is None:
        return True
    local = time.localtime(now)
    minute = local.tm_hour * 60 + local.tm_min
    return any(start <= minute < end for start, end in schedule[local.tm_wday])


def register(con):
    con.create_function("library_active", 1, lambda opts: active(json.loads(opts).get("schedule")) if opts else True)


def validate_schedule(schedule):
    if schedule is None:
        return None
    if not isinstance(schedule, list) or len(schedule) != 7:
        raise ValueError("A weekly schedule requires seven days starting with Monday")
    for day in schedule:
        if not isinstance(day, list):
            raise ValueError("Each day requires a list of time ranges")
        for span in day:
            if (not isinstance(span, list) or len(span) != 2 or
                    any(type(v) is not int for v in span) or not 0 <= span[0] < span[1] <= 1440):
                raise ValueError("Use increasing start and end times within a single day")
    return schedule


def schedule_from_slots(slots):
    """Read Sunday-first, quarter-hour schedule."""
    if slots is None or slots == "":
        return None
    if not isinstance(slots, str) or len(slots) != 672 or set(slots) - {"0", "1"}:
        raise ValueError("A library schedule needs 672 quarter-hour settings")
    schedule = []
    for day in (1, 2, 3, 4, 5, 6, 0):
        spans = []
        start = None
        for quarter, slot in enumerate(slots[day * 96 : (day + 1) * 96] + "0"):
            if slot == "1" and start is None:
                start = quarter * 15
            elif slot == "0" and start is not None:
                spans.append([start, quarter * 15])
                start = None
        schedule.append(spans)
    return schedule


def schedule_to_slots(schedule):
    """Project a weekly schedule at quarter-hour boundaries."""
    if schedule is None:
        return "1" * 672
    return "".join(
        "1" if any(start <= minute < end for start, end in schedule[day]) else "0"
        for day in (6, 0, 1, 2, 3, 4, 5)
        for minute in range(0, 1440, 15)
    )


REPLACED_JOBS_TABLE = "replaced_library_jobs"
REPLACED_JOBS_SCHEMA = "CREATE TABLE replaced_library_jobs(job TEXT PRIMARY KEY)"
REPLACED_JOBS_CLEANUP = """CREATE TRIGGER remove_replaced_library_job AFTER DELETE ON jobs
BEGIN DELETE FROM replaced_library_jobs WHERE job=OLD.id; END"""


LIVE_OUTPUT_TABLE = "library_live_outputs"
LIVE_OUTPUT_SCHEMA = f"""CREATE TABLE {LIVE_OUTPUT_TABLE}(
    job TEXT PRIMARY KEY, path TEXT NOT NULL, facts TEXT NOT NULL)"""
LIVE_OUTPUT_TRIGGERS = {
    "remove_library_live_output": """CREATE TRIGGER remove_library_live_output AFTER DELETE ON jobs
    BEGIN DELETE FROM library_live_outputs WHERE job=OLD.id; END""",
    "reset_library_live_output": """CREATE TRIGGER reset_library_live_output AFTER UPDATE OF status ON jobs
    WHEN NEW.status='Queued' AND OLD.status!='Queued'
    BEGIN DELETE FROM library_live_outputs WHERE job=NEW.id; END""",
}


def setup(con):
    public_api.setup_objects(con)
    stamp = manual_library_timestamp()
    con.execute("INSERT OR IGNORE INTO public_objects VALUES(?,?,?,?)", (
        MANUAL_LIBRARY_KIND, MANUAL_LIBRARY_UID, "manually added",
        json.dumps({"maxRunners": 1, "dateCreated": stamp, "dateModified": stamp}),
    ))
    con.executescript("""
        CREATE TABLE IF NOT EXISTS libraries (
            id INTEGER PRIMARY KEY, name TEXT NOT NULL, path TEXT NOT NULL,
            flow_id INTEGER NOT NULL, options TEXT NOT NULL, enabled INTEGER NOT NULL,
            revision INTEGER NOT NULL DEFAULT 1, last_scan REAL NOT NULL DEFAULT 0,
            issue TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS compact_library_savings (
            id INTEGER PRIMARY KEY CHECK(id=1), refresh_at REAL, totals TEXT NOT NULL
        );
        INSERT OR IGNORE INTO compact_library_savings VALUES(1,NULL,'{}');
        CREATE TABLE IF NOT EXISTS dispatch_library_sort (
            id INTEGER PRIMARY KEY CHECK(id=1), epoch TEXT, registered_at REAL,
            refresh_at REAL, applied INTEGER NOT NULL
        );
        INSERT OR IGNORE INTO dispatch_library_sort VALUES(1,NULL,NULL,NULL,0);
        CREATE TABLE IF NOT EXISTS dispatch_watcher_libraries (
            library_id INTEGER PRIMARY KEY, library_uid TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS library_files (
            library_id INTEGER NOT NULL, relative_path TEXT NOT NULL,
            signature TEXT NOT NULL, job_id TEXT NOT NULL,
            PRIMARY KEY(library_id, relative_path)
        );
        CREATE TABLE IF NOT EXISTS job_provenance(job TEXT PRIMARY KEY, facts TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS job_sources(job TEXT PRIMARY KEY, path TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS job_run_variables(job TEXT PRIMARY KEY,config TEXT NOT NULL);
        CREATE TRIGGER IF NOT EXISTS remove_job_run_variables AFTER DELETE ON jobs
        BEGIN DELETE FROM job_run_variables WHERE job=OLD.id; END;
        CREATE TABLE IF NOT EXISTS library_queue(
            job_id TEXT PRIMARY KEY, library_id INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS library_delivery(
            job_id TEXT PRIMARY KEY, destination TEXT NOT NULL, subfolder TEXT NOT NULL,
            collision TEXT NOT NULL, generation INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS library_output_policy(job TEXT PRIMARY KEY, policy TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS library_output_paths(job TEXT PRIMARY KEY, path TEXT NOT NULL);
        CREATE TRIGGER IF NOT EXISTS remove_library_output_path AFTER DELETE ON jobs
        BEGIN DELETE FROM library_output_paths WHERE job=OLD.id; END;
        CREATE TRIGGER IF NOT EXISTS reset_library_output_path AFTER UPDATE OF status ON jobs
        WHEN NEW.status='Queued' AND OLD.status!='Queued'
        BEGIN DELETE FROM library_output_paths WHERE job=NEW.id; END;
        CREATE INDEX IF NOT EXISTS library_queue_library ON library_queue(library_id);
    """)
    con.execute(LIVE_OUTPUT_SCHEMA.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))
    for ddl in LIVE_OUTPUT_TRIGGERS.values():
        con.execute(ddl.replace("CREATE TRIGGER ", "CREATE TRIGGER IF NOT EXISTS ", 1))
    if "relative" not in {row[1] for row in con.execute("PRAGMA table_info(job_sources)")}:
        con.execute("ALTER TABLE job_sources ADD COLUMN relative TEXT")
    if "source_times" not in {row[1] for row in con.execute("PRAGMA table_info(job_sources)")} :
        con.execute("ALTER TABLE job_sources ADD COLUMN source_times TEXT")
    if "library_priority" not in {r[1] for r in con.execute("PRAGMA table_info(libraries)")}:
        con.execute("ALTER TABLE libraries ADD COLUMN library_priority INTEGER NOT NULL DEFAULT 0")
    con.execute("""INSERT OR IGNORE INTO library_queue(job_id, library_id)
                   SELECT job_id,library_id FROM library_files""")

    if "library_uid" not in {row[1] for row in con.execute("PRAGMA table_info(library_queue)")}:
        con.execute("ALTER TABLE library_queue ADD COLUMN library_uid TEXT")
    for key,raw in con.execute("SELECT id,options FROM libraries").fetchall():
        options=json.loads(raw)
        if not options.get("library_uid"):
            options["library_uid"]=str(uuid.uuid4())
            con.execute("UPDATE libraries SET options=? WHERE id=?", (json.dumps(options),key))
        con.execute("UPDATE library_queue SET library_uid=? WHERE library_id=? AND library_uid IS NULL",
                    (options["library_uid"],key))
    con.execute(REPLACED_JOBS_SCHEMA.replace("CREATE TABLE", "CREATE TABLE IF NOT EXISTS", 1))
    con.execute(REPLACED_JOBS_CLEANUP.replace("CREATE TRIGGER", "CREATE TRIGGER IF NOT EXISTS", 1))
    for name, event in COMPACT_SAVINGS_EVENTS.items():
        con.execute(f"""CREATE TRIGGER IF NOT EXISTS {name} AFTER {event} BEGIN
            UPDATE compact_library_savings SET refresh_at=(julianday('now') - 2440587.5) * 86400.0
                + {COMPACT_SAVINGS_DELAY} WHERE id=1;
            END""")
    for name, event in DISPATCH_SORT_EVENTS.items():
        con.execute(f"""CREATE TRIGGER IF NOT EXISTS {name} AFTER {event} BEGIN
            {REQUEST_DISPATCH_SORT};
            END""")
    backfill_replaced_jobs(con)


def backfill_replaced_jobs(con):
    con.execute("""INSERT OR IGNORE INTO replaced_library_jobs(job)
        SELECT j.id FROM jobs j JOIN library_queue q ON q.job_id=j.id
        JOIN job_sources old_source ON old_source.job=j.id
        JOIN library_files current ON current.library_id=q.library_id
            AND (current.relative_path=old_source.relative OR current.relative_path=old_source.path)
        JOIN job_sources new_source ON new_source.job=current.job_id AND new_source.path=old_source.path
        JOIN library_queue new_queue ON new_queue.job_id=current.job_id AND new_queue.library_uid=q.library_uid
        WHERE current.job_id<>j.id AND j.status='Complete'""")


def is_replaced(con, key):
    return con.execute("SELECT 1 FROM replaced_library_jobs WHERE job=?", (key,)).fetchone() is not None


MANUAL_LIBRARY_UID = "22222222-2222-2222-2222-222222222222"
MANUAL_LIBRARY_KIND = "manual-library"
MANUAL_LIBRARY_MEMBERSHIP = "(r.uid=? OR (r.uid IS NULL AND q.job_id IS NULL))"


def manual_library_timestamp():
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0).isoformat()


def manual_library_settings(con):
    row = con.execute("SELECT document FROM public_objects WHERE kind=? AND uid=?",
                      (MANUAL_LIBRARY_KIND, MANUAL_LIBRARY_UID)).fetchone()
    return json.loads(row[0]) if row else None


def save_manual_library_settings(con, document):
    con.execute("""INSERT INTO public_objects VALUES(?,?,?,?)
        ON CONFLICT(kind,uid) DO UPDATE SET document=excluded.document""", (
        MANUAL_LIBRARY_KIND, MANUAL_LIBRARY_UID, "manually added", json.dumps(document),
    ))


def compact_savings(con):
    row = con.execute("SELECT totals FROM compact_library_savings WHERE id=1").fetchone()
    return json.loads(row[0])


def rebuild_compact_savings(con, *, clear_request=False):
    rows = con.execute("""
        SELECT library, COUNT(*), SUM(original), SUM(final) FROM (
            SELECT COALESCE(r.uid, q.library_uid, CASE WHEN q.job_id IS NULL THEN ? END) AS library,
                   p.input_bytes AS original, COALESCE(m.bytes,p.output_bytes) AS final
              FROM jobs j JOIN report_jobs p ON p.job=j.id
              LEFT JOIN library_queue q ON q.job_id=j.id
              LEFT JOIN report_library r ON r.job=j.id
              LEFT JOIN reported_missing_outputs m ON m.job=j.id
             WHERE j.status='Complete'
        ) completed
        WHERE library IS NOT NULL AND original>0 AND final>0 AND original<>final
        GROUP BY library
    """, (MANUAL_LIBRARY_UID,))
    totals = {uid: [int(files), int(original), int(final)] for uid, files, original, final in rows}
    deadline = "NULL" if clear_request else "refresh_at"
    con.execute(f"UPDATE compact_library_savings SET refresh_at={deadline},totals=? WHERE id=1", (json.dumps(totals),))


def refresh_compact_savings(con, now):
    pending = "SELECT refresh_at FROM compact_library_savings WHERE id=1"
    deadline, = con.execute(pending).fetchone()
    if deadline is None or deadline > now:
        return deadline
    with con:
        con.execute("BEGIN IMMEDIATE")
        deadline, = con.execute(pending).fetchone()
        if deadline is not None and deadline <= now:
            rebuild_compact_savings(con, clear_request=True)
            return None
    return deadline


FILE_TYPE_IDS = {"custom":0, "video":1, "audio":2, "image":3, "comic_book":4, "audio_book":5, "ebook":6, "any":99}
PRESET_EXTENSIONS = {
    "video": "mp4 avi mov mkv mpeg mpg mpv m2ts ts wmv webm flv m4v 3gp ogv".split(),
    "image": "jpg jpeg png bmp gif tif tiff webp heic avif".split(),
    "audio": "mp3 wav aac flac ogg m4a wma opus".split(),
    "ebook": "epub pdf mobi azw azw3 fb2 djvu txt".split(),
    "comic_book": "cbz cbr cb7 cbt cba".split(),
    "audio_book": "m4b m4a mp3 aa aax ogg".split(),
    "any": [],
}


def file_type_mode(options):
    return options.get("file_type", "custom" if options.get("extensions") else "any")


def effective_extensions(options):
    return PRESET_EXTENSIONS.get(file_type_mode(options), options.get("extensions") or [])


def job_library_uid(con,key):
    row=con.execute("SELECT library_uid FROM library_queue WHERE job_id=?", (key,)).fetchone()
    return row[0] if row else MANUAL_LIBRARY_UID


def workflow_library_context(con, key, fallback_name, *, global_variables=None):
    row = con.execute("""
        SELECT r.name, l.name, l.path, q.library_uid, l.options FROM jobs j
        LEFT JOIN report_library r ON r.job=j.id
        LEFT JOIN library_queue q ON q.job_id=j.id
        LEFT JOIN libraries l ON l.id=q.library_id
        WHERE j.id=?
    """, (key,)).fetchone()
    context = {"libraryFile.Name": original_name(con, key, fallback_name)}
    if con.execute("SELECT 1 FROM job_provenance WHERE job=?", (key,)).fetchone():
        context["comicInfoSourceUpdates"] = True
    if global_variables is None:
        global_variables = public_api.workflow_variables(con)
    if global_variables:
        context["globalVariables"] = global_variables
    custom = con.execute("SELECT config FROM job_run_variables WHERE job=?", (key,)).fetchone()
    if custom:
        context["customVariables"] = json.loads(custom[0])
    try:
        context["libraryFile.Uid"] = str(uuid.UUID(key))
    except ValueError:
        pass
    if row:
        name, current_name, path, uid, raw_options = row
        if raw_options:
            options = json.loads(raw_options)
            if options.get("output_mode", "existing") != "existing":
                context["LibraryOutput"] = {
                    "ReplaceOriginal": options.get("output_mode") == "replace",
                    "OutputDestination": options.get("destination") or "",
                    "AlwaysMove": options.get("unprocessed") == "move",
                    "OnCompletion": {"keep":0, "delete_file":1, "delete_folder":2}[options.get("completion", "keep")],
                }
            extensions = options.get("extensions") or []
            context["LibraryExtensions"] = {
                "Extensions": extensions, "Filters": options.get("include", []),
                "ExclusionFilters": options.get("exclude", []), "ExcludeHidden": options.get("exclude_hidden", True),
                "FileTypes": FILE_TYPE_IDS[file_type_mode(options)],
            }
            if options.get("filter_syntax"):
                context["LibraryExtensions"]["FilterSyntax"] = options["filter_syntax"]
        name = name or current_name or ("Manually Added" if uid is None else None)
        if name is not None:
            context["library.name"] = name
        if path:
            context["library.path"] = path
    return context


def snapshot(con):
    rows = con.execute("""
        SELECT l.id, l.name, l.path, l.flow_id, l.enabled, l.options, l.issue, l.library_priority,
               l.last_scan, (SELECT COUNT(*) FROM library_files f WHERE f.library_id=l.id)
        FROM libraries l ORDER BY l.name, l.id
    """)
    return [dict(id=id_, name=name, path=path, flow=flow, enabled=bool(enabled),
                 issue=issue, priority=priority, last_scan=last_scan, files=count,
                 **{key: value for key, value in json.loads(options).items()
                    if key not in (_NAME_REFRESH_PENDING, _STATE_SCAN_DEADLINE, DISPATCH_POLICY_FIELD,
                                   library_events.REGISTRATION_FIELD, library_events.SCAN_REGISTRATION_FIELD)})
            for id_, name, path, flow, enabled, options, issue, priority, last_scan, count in rows]


DETECTION_FIELDS = ("size", "created", "modified")
DETECTION_DATE = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
    r"(?:T[0-9]{2}:[0-9]{2}(?::[0-9]{2}(?P<fraction>\.[0-9]{1,16})?)?(?P<zone>Z|[+-][0-9]{2}:[0-9]{2})?)?"
)


def parse_detection_date(value):
    match = DETECTION_DATE.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise ValueError("Expected an ISO 8601 detection date")
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return stamp, match["fraction"] or "", match["zone"]


def bind_detection_date(value):
    if value is None:
        return None
    stamp, fraction, zone = parse_detection_date(value)
    try:
        if zone and zone != "Z":
            stamp = stamp.astimezone()
    except (OSError, OverflowError) as exc:
        raise ValueError("Invalid detection date") from exc
    rendered = stamp.isoformat(timespec="seconds")
    suffix = "Z" if zone == "Z" else rendered[19:]
    return rendered[:19] + fraction[:8].rstrip("0").rstrip(".") + suffix


@lru_cache(maxsize=512)
def signed_detection_ticks(value):
    stamp, fraction, _ = parse_detection_date(value)
    # The signed model compares DateTime clock ticks with the filesystem UTC clock.
    elapsed = stamp.replace(tzinfo=None, microsecond=0) - datetime(1970, 1, 1)
    second_ticks = (elapsed.days * 86400 + elapsed.seconds) * 10_000_000
    return second_ticks + int(fraction[1:8].ljust(7, "0"))


def detection_rules(value):
    if not isinstance(value, dict):
        raise ValueError("Detection conditions must be an object")
    conditions = {}
    for field, rule in value.items():
        if field not in DETECTION_FIELDS or not isinstance(rule, dict):
            raise ValueError("Invalid detection condition")
        mode = rule.get("mode")
        if mode == "any":
            continue
        modes = {"greater", "less", "between", "outside"}
        if field != "size":
            modes.update(("before", "after"))
        if mode not in modes:
            raise ValueError(f"Invalid detection mode for {field}")
        if mode in ("before", "after") and "signed_date" in rule:
            signed_date = rule["signed_date"]
            if signed_date is not None:
                if not isinstance(signed_date, str):
                    raise ValueError("Expected an ISO 8601 detection date")
                signed_detection_ticks(signed_date)
            conditions[field] = {"mode": mode, "signed_date": signed_date}
            continue
        keys = ("lower", "upper") if mode in ("between", "outside") else ("lower",)
        result = {"mode": mode}
        for key in keys:
            number = rule.get(key)
            if type(number) not in (int, float) or not math.isfinite(number):
                raise ValueError(f"Enter a valid {field} threshold")
            if number < 0 and mode not in ("before", "after"):
                raise ValueError(f"Enter a nonnegative {field} threshold")
            result[key] = number
        if "upper" in result and result["upper"] < result["lower"]:
            raise ValueError(f"Invalid detection range for {field}")
        conditions[field] = result
    return conditions


def detects(metadata, conditions, now, *, contents_size=None, source=None):
    for field, rule in conditions.items():
        mode, lower = rule["mode"], rule.get("lower")
        if "signed_date" in rule:
            signed_date = rule["signed_date"]
            if signed_date is None:
                return False
            stamp = native_files.creation_ns(metadata, source) if field == "created" else metadata.st_mtime_ns
            if stamp is None:
                return False
            value, lower = stamp // 100, signed_detection_ticks(signed_date)
        elif field == "size":
            value = metadata.st_size if contents_size is None else contents_size
        else:
            if field == "created":
                created = native_files.creation_ns(metadata, source)
                if created is None:
                    return False
                stamp = created / 1_000_000_000
            else:
                stamp = metadata.st_mtime
            value = stamp if rule["mode"] in ("before", "after") else int(now - stamp)
        if mode in ("greater", "after") and value <= lower:
            return False
        if mode in ("less", "before") and value >= lower:
            return False
        if mode in ("between", "outside"):
            inside = lower <= value <= rule["upper"]
            if inside != (mode == "between"):
                return False
    return True


def storage_root(con):
    if (data := getattr(con, "data", None)) is not None:
        return data.resolve()
    path = con.execute("PRAGMA database_list").fetchone()[2]
    return Path(path).resolve().parent if path else None


def watch_folder(con, raw_path):
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValueError("Enter a library folder path")
    folder = Path(raw_path).expanduser()
    if not folder.is_absolute() or not folder.is_dir():
        raise ValueError("Choose an existing folder using its absolute path")
    folder = folder.resolve()
    root = storage_root(con)
    if root and folder.is_relative_to(root):
        raise ValueError("Choose a folder outside the Noctiflux data directory")
    return folder



def assign_failure_flow(con, identifier):
    from flow_lifecycle import failure_reference, reserve_type_change

    if failure_reference(con, uid=identifier):
        return reserve_type_change(con, identifier)
    return None


REQUEST_DISPATCH_SORT = f"""UPDATE dispatch_library_sort
    SET refresh_at={DISPATCH_CLOCK_SQL} + {DISPATCH_SORT_DELAY} WHERE id=1 AND applied=0"""
WATCHER_SNAPSHOT_DUE = f"""id=1 AND epoch=? AND applied=0
    AND refresh_at >= registered_at AND refresh_at <= ({DISPATCH_CLOCK_SQL})"""
WATCHER_SNAPSHOT_ACTIVE = f"""EXISTS(SELECT 1 FROM dispatch_library_sort
    WHERE id=1 AND applied=1 AND epoch='{DISPATCH_POLICY_EPOCH}')"""


def register_watcher_dispatch_policies(con):
    """Publish policies for the persisted libraries the startup watcher enumerates."""
    with con:
        con.execute("BEGIN IMMEDIATE")
        con.execute("DELETE FROM dispatch_watcher_libraries")
        con.execute("""INSERT INTO dispatch_watcher_libraries(library_id,library_uid)
                       SELECT id,json_extract(options,'$.library_uid') FROM libraries
                       WHERE json_extract(options,'$.native_dates') IS NOT NULL""")
        con.execute(f"""UPDATE dispatch_library_sort SET epoch=?,registered_at={DISPATCH_CLOCK_SQL},applied=0
                       WHERE id=1""", (DISPATCH_POLICY_EPOCH,))


def apply_watcher_dispatch_policies(con):
    """Apply the startup registry after the next debounced queue sort."""
    if not con.execute(f"SELECT 1 FROM dispatch_library_sort WHERE {WATCHER_SNAPSHOT_DUE}",
                       (DISPATCH_POLICY_EPOCH,)).fetchone():
        return False
    with con:
        con.execute("BEGIN IMMEDIATE")
        result = con.execute(f"UPDATE dispatch_library_sort SET applied=1 WHERE {WATCHER_SNAPSHOT_DUE}",
                             (DISPATCH_POLICY_EPOCH,))
        return result.rowcount == 1


def dispatch_policy_active(options):
    return options.get("native_dates") is None or options.get(DISPATCH_POLICY_FIELD) == DISPATCH_POLICY_EPOCH


def scheduled_scan_at(last_scan, options, revision):
    due = last_scan + options["interval"]
    saved = options.get(_STATE_SCAN_DEADLINE)
    return max(due, saved[1]) if saved and saved[0] == revision else due


def upcoming_scan_at(last_scan, options, revision, now):
    interval = options["interval"]
    due = scheduled_scan_at(last_scan, options, revision)
    if not last_scan and due == interval:
        return now + interval
    if due < now:
        due += ((now - due) // interval + 1) * interval
    return due


def set_enabled(con, library_id, enabled):
    raw, path, was_enabled, last_scan, revision = con.execute(
        "SELECT options,path,enabled,last_scan,revision FROM libraries WHERE id=?", (library_id,)).fetchone()
    options = json.loads(raw)
    if bool(was_enabled) == enabled:
        if enabled and not dispatch_policy_active(options):
            options[DISPATCH_POLICY_FIELD] = DISPATCH_POLICY_EPOCH
            con.execute("UPDATE libraries SET options=? WHERE id=?", (json.dumps(options), library_id))
            con.execute(REQUEST_DISPATCH_SORT)
        return None
    library_events.retain_registration(options, path, enabled, (options, path, was_enabled))
    dates = options.get("native_dates")
    if dates is not None:
        options[DISPATCH_POLICY_FIELD] = DISPATCH_POLICY_EPOCH
        dates["modified"] = datetime.now(timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")
    next_revision = revision + int(enabled)
    options[_STATE_SCAN_DEADLINE] = [next_revision, upcoming_scan_at(last_scan, options, revision, time.time())]
    con.execute("UPDATE libraries SET enabled=?,options=?,revision=? WHERE id=?",
                (enabled, json.dumps(options), next_revision, library_id))
    if enabled:
        con.execute(REQUEST_DISPATCH_SORT)
    return dates


def create(con, obj, *, activate_dispatch=None, retain_disabling_scan=False):
    """Create or edit a library, or request a fresh scan of an existing one."""
    id_ = obj.get("id")
    if id_ is not None and not con.execute("SELECT 1 FROM libraries WHERE id=?", (id_,)).fetchone():
        raise ValueError("Library does not exist")
    if obj.get("action") == "rescan" and id_ is not None:
        con.execute("UPDATE libraries SET last_scan=0, revision=revision+1 WHERE id=?", (id_,))
        return
    name = str(obj.get("name", "")).strip()
    raw_path = obj.get("path")
    if not name or len(name) > 200 or not isinstance(raw_path, str) or not raw_path.strip():
        raise ValueError("Enter a library name and folder path")
    folder = watch_folder(con, raw_path)
    if not con.in_transaction:
        con.execute("BEGIN IMMEDIATE")
    previous = (con.execute("""SELECT flow_id,options,name,path,enabled,last_scan,revision
                              FROM libraries WHERE id=?""", (id_,)).fetchone() if id_ is not None else None)
    stored = json.loads(previous[1]) if previous else {}
    flow = obj.get("flow")
    if isinstance(flow, str) and flow.startswith("failure:"):
        identifier = str(uuid.UUID(flow.removeprefix("failure:")))
        flow = assign_failure_flow(con, identifier)
        if flow is None:
            raise ValueError("Choose an existing Failure Flow")
    formula = obj.get("formula") or (stored.get("formula") if not flow and obj.get("processor")!="flow" else None)
    if formula:
        plan = server_formulas.snapshot(con,formula)
        flow = 0
    else:
        from flow_lifecycle import failure_reference

        if saved := con.execute("SELECT steps FROM flows WHERE id=?", (flow,)).fetchone():
            plan = library_graph_snapshot(con, flow, saved[0])
        elif failure_reference(con, flow=flow):
            plan = None
        elif previous and previous[0] == flow and con.execute(
                "SELECT 1 FROM flow_type_links WHERE flow=?", (flow,)).fetchone():
            plan = None
        else:
            raise ValueError("Choose an existing flow")
    priority = obj.get("priority", 0)
    if type(priority) is not int or not -(2**31) <= priority < 2**31:
        raise ValueError("Library priority must be a 32-bit integer")
    options = {"detection": detection_rules(obj.get("detection", {})),
               "schedule": validate_schedule(obj.get("schedule"))}
    renamed = previous is not None and previous[2] != name
    if renamed or stored.get(_NAME_REFRESH_PENDING):
        options[_NAME_REFRESH_PENDING] = True
    options.update(library_media.settings(obj, stored))
    for field in ("disable_filesystem_events", "ignore_file_size_changes", "downloads_directory", "skip_file_access_tests"):
        value = obj.get(field, stored.get(field, False))
        if type(value) is not bool:
            raise ValueError(f"Expected a boolean for {field}")
        options[field] = value
    for field, maximum in (("hold_minutes", 2**31 - 1), ("max_runners", 2**31 - 1), ("processing_order", 6)):
        value = obj.get(field, stored.get(field, 0))
        if type(value) is not int or not 0 <= value <= maximum:
            raise ValueError(f"Invalid library setting: {field}")
        options[field] = value
    if formula:
        options["formula"] = formula
    destination = obj.get("destination", "")
    if not isinstance(destination, str):
        raise ValueError("Output folder must be a path")
    if destination.strip():
        target = Path(destination.strip()).expanduser()
        if not target.is_absolute() or not target.is_dir():
            raise ValueError("Choose an existing absolute output folder")
        target = target.resolve()
        if folder.is_relative_to(target):
            raise ValueError("Choose a separate output folder or a subfolder of the watched library")
        if (root := storage_root(con)) and target.is_relative_to(root):
            raise ValueError("Choose an output folder outside Noctiflux data")
        options["destination"] = str(target)
    # Legacy clients may edit a library without posting the newer policy keys.
    options["input_type"] = obj.get("input_type",stored.get("input_type","file"))
    if formula and options["input_type"] == "folder":
        raise ValueError("A media formula processes files. Choose file input.")
    if options["input_type"] not in ("file","folder"):
        raise ValueError("Choose file or folder input")
    uid = obj.get("library_uid")
    if uid is not None and not isinstance(uid,str):
        raise ValueError("Expected a library UUID")
    uid = (uid or "").strip() or stored.get("library_uid")
    try:
        options["library_uid"] = str(uuid.UUID(uid)) if uid else str(uuid.uuid4())
    except (TypeError,ValueError,AttributeError) as exc:
        raise ValueError("Expected a library UUID") from exc
    if con.execute("SELECT 1 FROM libraries WHERE json_extract(options,'$.library_uid')=? AND id IS NOT ?",
                   (options["library_uid"],id_)).fetchone():
        raise ValueError("Library UUID is already assigned")
    description = obj.get("description", stored.get("description"))
    if description is not None:
        if not isinstance(description, str):
            raise ValueError("Expected library description text")
        options["description"] = description
    dates = obj.get("native_dates", stored.get("native_dates"))
    if dates is not None:
        if not isinstance(dates, dict) or not all(isinstance(dates.get(key),str) for key in ("created","modified")):
            raise ValueError("Invalid dates")
        options["native_dates"] = dates
        # Keep the saved settings available to the signed read and sort paths.
        saved_policy = id_ is not None if activate_dispatch is None else activate_dispatch
        if saved_policy:
            options[DISPATCH_POLICY_FIELD] = DISPATCH_POLICY_EPOCH
            if obj.get("enabled", True):
                con.execute(REQUEST_DISPATCH_SORT)
    policy = library_output.settings(obj,stored,options.get("destination"))
    options.update(policy)
    options["preserve_path"] = bool(obj.get("preserve_path", True))
    options["collision"] = obj.get("collision", "skip")
    if options["collision"] not in ("skip", "unique"):
        raise ValueError("Choose Skip or Unique for output collisions")
    for field, default in [("interval", 30), ("settle", 2), ("min_size", 0), ("max_size", 0)]:
        value = obj.get(field, default)
        if type(value) is not int or not (int(field == "interval") <= value < 2**63):
            raise ValueError(f"Invalid library setting: {field}")
        options[field] = value
    if "file_access_interval" in obj or "file_access_interval" in stored:
        interval = obj.get("file_access_interval", stored.get("file_access_interval"))
        if type(interval) is not int or not 0 <= interval < 2**31:
            raise ValueError("Invalid file size detection interval")
        options["file_access_interval"] = interval
    wait_time = obj.get("wait_time_seconds", stored.get("wait_time_seconds", 0))
    if type(wait_time) is not int or not -(2**31) <= wait_time < 2**31:
        raise ValueError("WaitTimeSeconds must be a 32-bit integer")
    if wait_time:
        options["wait_time_seconds"] = wait_time
    if options["max_size"] and options["min_size"] > options["max_size"]:
        raise ValueError("Minimum file size exceeds maximum")
    stored_syntax = stored.get("filter_syntax", {})
    syntax = obj.get("filter_syntax", stored_syntax)
    if (not isinstance(syntax, dict) or set(syntax) - {*path_filters.RULES, "extensions"}
            or any(mode not in ("glob", "simple") for mode in syntax.values())):
        raise ValueError("Invalid library filter syntax")
    syntax = dict(syntax)
    extension_syntax = obj.get("filter_syntax", {}) if "extensions" in obj else stored_syntax
    if extension_syntax.get("extensions") == "simple":
        syntax["extensions"] = "simple"
    else:
        syntax.pop("extensions", None)
    options["filter_syntax"] = syntax
    for field in path_filters.RULES:
        values = obj.get(field, [])
        if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
            raise ValueError(f"Expected a list of strings for {field}")
        options[field] = values if syntax.get(field) == "simple" else [v.strip() for v in values if v.strip()]
    if syntax.get("extensions") == "simple":
        values = obj.get("extensions", stored.get("extensions"))
        if values is not None and (not isinstance(values, list)
                                   or any(value is not None and not isinstance(value, str) for value in values)):
            raise ValueError("Expected a list of extension strings")
        options["extensions"] = None if values is None else [
            value.strip() if value is not None else None for value in values]
    else:
        values = obj.get("extensions", [])
        if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
            raise ValueError("Expected a list of strings for extensions")
        options["extensions"] = [value.strip().lower().lstrip(".") for value in values if value.strip()]
    options["file_type"] = obj.get("file_type", stored.get("file_type", file_type_mode(options)))
    if options["file_type"] not in FILE_TYPE_IDS:
        raise ValueError("Unknown library file type")
    options["recursive"] = bool(obj.get("recursive", True))
    options["exclude_hidden"] = bool(obj.get("exclude_hidden", True))
    enabled = bool(obj.get("enabled", True))
    registration = (stored, previous[3], previous[4]) if previous else None
    library_events.retain_registration(options, folder, enabled, registration)
    revision_change = 1
    if (retain_disabling_scan and previous and previous[4] and not enabled
            and previous[3] == str(folder) and previous[0] == flow):
        bookkeeping = {"native_dates", DISPATCH_POLICY_FIELD, _STATE_SCAN_DEADLINE,
                       library_events.REGISTRATION_FIELD, library_events.SCAN_REGISTRATION_FIELD}
        compared = (stored.keys() | options.keys()) - bookkeeping
        if all(stored.get(field) == options.get(field) for field in compared):
            revision_change = 0
    if not enabled and dates is not None:
        now = time.time()
        if previous and stored.get("interval") == options["interval"]:
            due = upcoming_scan_at(previous[5], stored, previous[6], now)
        else:
            due = now + options["interval"]
        revision = previous[6] + revision_change if previous else 1
        options[_STATE_SCAN_DEADLINE] = [revision, due]
    fields = (name, str(folder), flow, json.dumps(options), enabled, priority)
    if id_ is None:
        con.execute("INSERT INTO libraries(name,path,flow_id,options,enabled,library_priority) VALUES(?,?,?,?,?,?)", fields)
    else:
        previous_path = previous[3]
        if previous_path != str(folder):
            rebase_tracking_paths(con, id_, previous_path, folder)
        con.execute("""UPDATE libraries SET name=?, path=?, flow_id=?, options=?, enabled=?, library_priority=?,
                       last_scan=0, revision=revision+? WHERE id=?""", (*fields, revision_change, id_))
        if renamed:
            _name_refresh_requested.set()
        if plan is not None and (formula or stored.get("formula")) and formula != stored.get("formula"):
            con.execute("""UPDATE jobs SET flow=?,steps=? WHERE status='Queued' AND id IN
                        (SELECT job_id FROM library_queue WHERE library_id=?)""",(*plan,id_))



def signature(st):
    return f"{st.st_dev}:{st.st_ino}:{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}"


def file_size_changed(expected, actual):
    if expected <= 0:
        return True
    allowance = min(10 * 1024 * 1024, max(32, int(expected * 0.005)))
    return abs(expected - actual) > allowance


def retain_library_input(previous, fingerprint, st, options):
    if previous is None:
        return False
    stored_signature, status = previous
    if options is None or status is None:
        return stored_signature == fingerprint
    if status != "Complete":
        return True
    if options.get("downloads_directory"):
        return False
    if options.get("ignore_file_size_changes") or stat.S_ISDIR(st.st_mode):
        return True
    # A publication marker records the output size at its own relative path.
    # The original path keeps the size of the captured input when it is retained.
    try:
        expected = int(stored_signature.split(":", 3)[2])
    except (ValueError, IndexError):
        return stored_signature == fingerprint
    return not file_size_changed(expected, st.st_size)


def can_access_file(fd, filename, fingerprint):
    if isinstance(fd, Path):
        from windows_files import read_write_available

        path = library_inputs.child_path(fd, filename)
        return (read_write_available(path)
                and signature(library_inputs.current_file_stat(fd, filename)) == fingerprint)
    import fcntl

    try:
        access_fd = os.open(filename, native_files.READ | os.O_RDWR, dir_fd=fd)
        try:
            if signature(os.fstat(access_fd)) != fingerprint:
                return False
            fcntl.flock(access_fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return True
        finally:
            os.close(access_fd)
    except OSError:
        return False


def native_file_flow(encoded):
    from agent_flow_plans import native_document

    doc = native_document(json.loads(encoded))
    return doc if doc and doc.get("kind") == "process" else None


def library_graph_snapshot(con, flow, encoded):
    native = native_file_flow(encoded) if encoded is not None else None
    return graph.snapshot(con, flow, allow_disabled=native is not None and native.get("enabled") is False)


def processing_plan(con, flow, options):
    if formula := options.get("formula"):
        return server_formulas.snapshot(con, formula)
    saved = con.execute("SELECT steps FROM flows WHERE id=?", (flow,)).fetchone()
    if saved is None:
        if plan := failure_flows.library_plan(con, flow):
            return plan
    return library_graph_snapshot(con, flow, saved[0] if saved else None)


def tracking_path(root, path):
    """Key a physical file in the library's index, including its previous roots."""
    root, path = Path(root), Path(path)
    if path != root and path.is_relative_to(root):
        return path.relative_to(root).as_posix()
    return str(path)


def rebase_tracking_paths(con, library, previous, current, *, relocate=False):
    previous, current = Path(previous), Path(current)
    rows = con.execute("""SELECT relative_path,signature,job_id FROM library_files
                          WHERE library_id=?""", (library,)).fetchall()
    moved = []
    for saved, signature, job in rows:
        path = previous / saved
        in_previous = path.is_relative_to(previous)
        if relocate and in_previous:
            path = current / path.relative_to(previous)
        key = tracking_path(current, path)
        if key != saved:
            moved.append((saved, key, signature, job, bool(relocate and in_previous)))
    if moved:
        con.executemany("DELETE FROM library_files WHERE library_id=? AND relative_path=?",
                        ((library, saved) for saved, *_ in moved))
        # During an explicit migration the entries being relocated own their new paths.
        for _, key, signature, job, relocated in sorted(moved, key=lambda row: row[-1]):
            statement = """INSERT INTO library_files VALUES(?,?,?,?)
                ON CONFLICT(library_id,relative_path) DO NOTHING"""
            if relocated:
                statement = """INSERT INTO library_files VALUES(?,?,?,?)
                    ON CONFLICT(library_id,relative_path) DO UPDATE SET
                        signature=excluded.signature,job_id=excluded.job_id"""
            con.execute(statement, (library, key, signature, job))


class TrackedSource(NamedTuple):
    path: Path
    relative: str
    root: Path
    signature: str | None
    index_path: str


def tracked_source(con, job, *, allow_unindexed_current=False):
    """Locate the entry for this job's input, independent of its output markers."""
    details = con.execute("""SELECT s.path,s.relative,l.path,l.id FROM job_sources s
        JOIN library_queue q ON q.job_id=s.job JOIN libraries l ON l.id=q.library_id
        WHERE s.job=?""", (job,)).fetchone()
    if not details:
        return None
    raw, relative, configured_root, library = details
    path = Path(raw)
    try:
        parts = native_files.relative_parts(relative)
        if not path.is_absolute() or ".." in path.parts or len(path.parents) < len(parts):
            return None
        root = path.parents[len(parts) - 1]
        if root.joinpath(*parts) != path:
            return None
    except ValueError:
        return None
    index_path = tracking_path(configured_root, path)
    row = con.execute("""SELECT signature FROM library_files
        WHERE library_id=? AND relative_path=? AND job_id=?""", (library, index_path, job)).fetchone()
    if row or (allow_unindexed_current and root == Path(configured_root)):
        return TrackedSource(path, relative, root, row[0] if row else None, index_path)


def enqueue(con, data, wake, library, revision, relative, fd, filename, st, *,
            expected_uid=None, on_added=None, filesystem_event=False, scan_options=None, watcher_admission=None,
            scan_admission=None, attached_root=None):
    row = con.execute("SELECT path FROM libraries WHERE id=? AND revision=?", (library, revision)).fetchone()
    if row is None:
        return
    source_root = Path(attached_root if attached_root is not None else row[0])
    source_path = source_root / relative
    file_key = tracking_path(row[0], source_path)

    def prior_job():
        return con.execute("""SELECT f.signature,j.status FROM library_files f LEFT JOIN jobs j ON j.id=f.job_id
                              WHERE f.library_id=? AND f.relative_path=?""", (library, file_key)).fetchone()

    def retain_input(previous, stamp, options=scan_options):
        if retain_library_input(previous, stamp, st, options):
            return True
        if previous and previous[1] == "Queued" and con.execute("""SELECT COUNT(*) FROM sqlite_master
                WHERE type='table' AND name IN ('job_controls','report_jobs')""").fetchone()[0] == 2:
            return bool(con.execute("""SELECT 1 FROM library_files f JOIN job_controls c ON c.job=f.job_id
                JOIN report_jobs r ON r.job=c.job WHERE f.library_id=? AND f.relative_path=?
                  AND c.renamed_reprocess_attempt=r.attempt""", (library,file_key)).fetchone())
        return False

    admission = watcher_admission or scan_admission
    admission_field = "_watcher_admission" if watcher_admission is not None else "_scan_admission"

    def inserted_by_peer(stamp):
        boot, peer = admission
        row = con.execute("""SELECT s.source_times FROM library_files f JOIN job_sources s ON s.job=f.job_id
                             WHERE f.library_id=? AND f.relative_path=? AND f.signature=?""",
                          (library, file_key, stamp)).fetchone()
        return bool(row and row[0] and json.loads(row[0]).get(admission_field) == [boot, not peer])

    root_stamp = signature(st) if folder_input.directory_link(st) else None
    is_folder = root_stamp is not None or stat.S_ISDIR(st.st_mode)
    with ExitStack() as stack:
        contents_size = None
        links = {}
        location = scope = None
        access_deferred = False
        if is_folder:
            if root_stamp is None:
                source_fd = library_inputs.open_child(fd, filename, stack)
            else:
                scope = source_root
                path = source_path
                source_fd, location = folder_input.open_linked_root(fd, path, scope, root_stamp, stack, excluded=data)
                if scan_options is not None and (location.joinpath(path_filters.MARKER).is_file()
                                                 or location == scope):
                    return
                st = library_inputs.directory_stat(source_fd)
            entries, contents_size = folder_input.inventory_and_size(source_fd, links=links)
            fingerprint = signature(st)+":"+folder_input.fingerprint(entries)
            if root_stamp is not None:
                fingerprint += ":" + root_stamp
            current_stat = lambda: library_inputs.directory_stat(source_fd)
        else:
            try:
                source = stack.enter_context(library_inputs.open_file(fd, filename))
            except OSError as error:
                if isinstance(fd, Path) and getattr(error, "winerror", None) in (32, 33):
                    return
                if not (isinstance(error, PermissionError) and scan_options is not None
                        and scan_options.get("skip_file_access_tests")):
                    raise
                access_deferred = True
            if access_deferred:
                source_fd = None
                current_stat = lambda: library_inputs.stat_child(fd, filename)
            else:
                source_fd = source.fileno()
                current_stat = lambda: os.fstat(source_fd)
                if isinstance(fd, Path):
                    opened = current_stat()
                    if (native_files.identity(opened), opened.st_size, opened.st_mtime_ns) != (
                            native_files.identity(st), st.st_size, st.st_mtime_ns):
                        return
                    st = opened
            fingerprint = signature(st)
        if signature(current_stat()) != signature(st):
            return
        previous = prior_job()
        unseen_at_discovery = admission is not None and previous is None
        if retain_input(previous, fingerprint):
            return
        metadata_target = source_fd
        if access_deferred:
            metadata_target = library_inputs.child_path(fd, filename) if isinstance(fd, Path) else (fd, filename)
        sizes = {}
        if links or root_stamp is not None:
            if scope is None:
                scope = source_root
            contents_size = folder_input.measured_folder_size(source_fd, scope, entries, links,
                                                            relative=relative, location=location)
            sizes = {"folder_links": links, "folder_size": contents_size}
            if root_stamp is not None:
                sizes["folder_root_link"] = root_stamp
                sizes["folder_root_parent"] = native_files.identity(library_inputs.directory_stat(fd))
        if scan_options is not None:
            if contents_size is not None and not size_within_scan_limits(contents_size, scan_options):
                return
            if not detects(st, scan_options.get("detection", {}), time.time(),
                           contents_size=contents_size, source=metadata_target):
                return
        if scan_options is not None and not is_folder and not scan_options.get("skip_file_access_tests"):
            interval = min(scan_options.get("file_access_interval", 0), 300)
            if interval and st.st_mtime > time.time() - 10:
                # The pathname may acquire a new regular file during the size check.
                # Its detection rules were evaluated before this wait.
                source.close()
                time.sleep(interval)
                st = candidate_stat(fd, filename, scan_options)
                if st is None:
                    return
                source = stack.enter_context(library_inputs.open_file(fd, filename))
                source_fd = source.fileno()
                metadata_target = source_fd
                if isinstance(fd, Path):
                    st = library_inputs.current_file_stat(fd, filename)
                fingerprint = signature(st)
                if signature(current_stat()) != fingerprint:
                    return
                if retain_input(prior_job(), fingerprint) and not (unseen_at_discovery and inserted_by_peer(fingerprint)):
                    return
            if not can_access_file(fd, filename, fingerprint):
                return
        discovered_media = None
        if scan_options is not None and not is_folder and not access_deferred:
            path = library_inputs.child_path(fd, filename) if isinstance(fd, Path) else None
            mode = file_type_mode(scan_options)
            suffix = Path(filename).suffix.lower()
            transport_probe = public_api.watched_transport_probe(con) if mode == "video" and suffix == ".ts" else None
            media = library_media.inspect_media(source_fd, suffix, mode, path=path, transport_probe=transport_probe,
                                               cache_path=source_path)
            if not library_media.matches(media, mode, scan_options):
                return
            discovered_media = library_media.discovered_media(media, mode)
        key = uuid.uuid4().hex
        dest = data / key
        dest.mkdir()
        queued = False
        try:
            # A scanned file is only recorded here. Its working copy is made when a runner takes the job.
            copy_pending = scan_options is not None and not is_folder and not access_deferred
            if not access_deferred and not copy_pending:
                with (dest / "input").open("xb") as target:
                    if is_folder:
                        folder_input.write_snapshot(source_fd,entries,target)
                    else:
                        shutil.copyfileobj(source, target, length=1024 * 1024)
            if signature(current_stat()) != signature(st):
                return
            if root_stamp is not None and not folder_input.checked_root(
                    fd, path, scope, root_stamp, source_fd, excluded=data):
                return
            with con:
                con.execute("BEGIN IMMEDIATE")
                # A watched scan can finish after disable. Event and direct admissions still require an enabled library.
                scan_in_progress = scan_options is not None and not filesystem_event
                flow = con.execute("""
                    SELECT l.flow_id, l.options, l.path FROM libraries l WHERE l.id=? AND l.revision=?
                    AND (l.enabled=1 OR ?=1)
                    AND (CAST(? AS TEXT) IS NULL OR json_extract(l.options,'$.library_uid')=?)
                """, (library, revision, int(scan_in_progress), expected_uid, expected_uid)).fetchone()
                if not flow:
                    return
                options = json.loads(flow[1])
                if filesystem_event and scanning_paused(con):
                    return
                duplicate = unseen_at_discovery and inserted_by_peer(fingerprint)
                if not duplicate and retain_input(prior_job(), fingerprint, options if scan_options is not None else None):
                    return
                if not duplicate:
                    con.execute("""INSERT OR IGNORE INTO replaced_library_jobs(job)
                        SELECT j.id FROM library_files f JOIN jobs j ON j.id=f.job_id
                        JOIN job_sources s ON s.job=j.id
                        JOIN library_queue q ON q.job_id=j.id AND q.library_uid=?
                        WHERE f.library_id=? AND f.relative_path=? AND s.path=? AND j.status='Complete'""",
                        (options.get("library_uid"), library, file_key, str(source_path)))
                    con.execute("""
                        INSERT INTO library_files VALUES(?,?,?,?)
                        ON CONFLICT(library_id,relative_path) DO UPDATE
                        SET signature=excluded.signature, job_id=excluded.job_id
                    """, (library, file_key, fingerprint, key))
                folder_stat = library_inputs.directory_stat(fd)
                times = {"folder_created_ns":native_files.creation_ns(folder_stat,fd),"folder_modified_ns":folder_stat.st_mtime_ns,
                         "created_ns":native_files.creation_ns(st,metadata_target),"modified_ns":st.st_mtime_ns,
                         "link_count":st.st_nlink,"mode":st.st_mode}
                if access_deferred:
                    times["access_deferred"] = True
                if copy_pending:
                    times[COPY_PENDING] = fingerprint
                if admission is not None:
                    times[admission_field] = list(admission)
                con.execute("INSERT INTO job_sources(job,path,relative,source_times) VALUES(?,?,?,?)",
                            (key,str(source_path),relative,json.dumps(times)))
                saved_flow = processing_plan(con,flow[0],options)
                policy=options.get("output_mode","existing")!="existing"
                plan=json.loads(saved_flow[1])
                if isinstance(plan, dict) and plan.get("blueprint", {}).get("kind") == "process":
                    plan["libraryFlowExplicit"] = False
                    saved_flow = saved_flow[0], json.dumps(plan)
                native_operations=native_files.needs_provenance(plan,include_optional=True)
                facts = None
                if is_folder:
                    facts={"root":str(source_root),"relative":relative,"input_type":"folder","entries":entries,
                           "signature":signature(st), **sizes}
                elif policy or native_operations or audio_source.enabled(plan, {"relative": relative}):
                    facts=native_files.provenance(str(source_root),relative,st,
                        with_siblings=native_operations or options.get("completion")=="delete_folder",
                        with_ancestors=(options.get("completion")=="delete_folder" or
                                        native_files.needs_source_folder_ancestors(plan)),
                        metadata_only=access_deferred)
                if facts:
                    native_files.capture_source_folder_trees(facts, native_files.source_folder_models(plan))
                    con.execute("INSERT INTO job_provenance(job,facts) VALUES(?,?)",(key,json.dumps(facts)))
                con.execute("""INSERT INTO jobs(id,name,flow,steps,status,stage,result)
                               VALUES(?,?,?,?,'Queued','','')""", (key,filename,*saved_flow))
                if discovered_media and discovered_media.get("status") == "measured":
                    con.execute("UPDATE report_jobs SET discovered_media=? WHERE job=?",
                                (json.dumps(discovered_media), key))
                if sizes:
                    con.execute("UPDATE report_jobs SET input_bytes=? WHERE job=?", (sizes["folder_size"], key))
                elif access_deferred or copy_pending:
                    con.execute("UPDATE report_jobs SET input_bytes=? WHERE job=?", (st.st_size, key))
                con.execute("INSERT INTO library_queue(job_id,library_id,library_uid) VALUES(?,?,?)", (key, library,options.get("library_uid")))
                if hold := options.get("hold_minutes", 0):
                    con.execute("INSERT INTO reprocess_queue(job,ready,target) VALUES(?,?,NULL)",
                                (key, time.time() + 60 * hold))
                if policy:
                    config={k:options[k] for k in ("output_mode","completion","unprocessed","extensions","include","exclude")}
                    config["extensions"] = effective_extensions(options)
                    config["exclude_hidden"] = options.get("exclude_hidden", True)
                    config["filter_syntax"] = options.get("filter_syntax", {})
                    con.execute("INSERT INTO library_output_policy VALUES(?,?)",(key,json.dumps(config)))
                if options.get("output_mode")=="replace":
                    con.execute("INSERT INTO library_delivery(job_id,destination,subfolder,collision) VALUES(?,?,?,?)",
                                (key,str(source_root),str(Path(relative).parent),"skip"))
                elif options.get("destination"):
                    subfolder = str(Path(relative).parent) if policy or options["preserve_path"] else "."
                    con.execute("""INSERT INTO library_delivery(job_id,destination,subfolder,collision)
                                   VALUES(?,?,?,?)""", (key, options["destination"], subfolder, options["collision"]))
                if on_added:
                    on_added(con,key)
            queued = True
            wake.set()
            return key
        finally:
            if not queued:
                shutil.rmtree(dest)


def matching_candidate(root, relative, options, extensions):
    if path_filters.control_file(relative.name) or any(path_filters.move_directory(part) for part in relative.parts):
        return False
    if options.get("formula") and flux_extras.is_sidecar(relative):
        return False
    if options["exclude_hidden"] and library_inputs.hidden_name(relative.name):
        return False
    if options.get("input_type") != "folder":
        simple_extensions = options.get("filter_syntax", {}).get("extensions") == "simple"
        subject = str(root / relative) if simple_extensions else relative.name
        if not path_filters.extension_allows(subject, extensions, simple=simple_extensions):
            return False
    return path_filters.rules_allow(root, relative, options)


def size_within_scan_limits(size, options):
    return size >= options["min_size"] and (not options["max_size"] or size <= options["max_size"])


def candidate_stat(fd, filename, options):
    folder = options.get("input_type") == "folder"
    st = folder_input.folder_candidate(fd, filename) if folder else library_inputs.stat_child(fd, filename)
    if st is None or options["exclude_hidden"] and library_inputs.hidden(st):
        return None
    if folder:
        return st
    if stat.S_ISREG(st.st_mode) and size_within_scan_limits(st.st_size, options):
        return st


def filesystem_candidate(con, data, wake, library, root, options, revision, path, *, watcher_admission=None):
    """Check a specific event using the same input filters as a scheduled scan."""
    relative = path.relative_to(root)
    folder_mode = options.get("input_type") == "folder"
    if (not relative.parts or (folder_mode or not options["recursive"]) and len(relative.parts) > 1
            or path.is_relative_to(data) or data.is_relative_to(path)
            or options.get("destination") and path.is_relative_to(options["destination"])
            or options["exclude_hidden"] and library_inputs.hidden_ancestor(path.parent)
            or not matching_candidate(root, relative, options, effective_extensions(options))):
        return 0
    with library_inputs.parent_directory(root, relative.parts[:-1]) as parent:
        st = candidate_stat(parent, relative.name, options)
        now = time.time()
        if st is None:
            return 0
        if path_filters.ignored_ancestor(path if folder_mode and not folder_input.directory_link(st) else path.parent):
            return 0
        if not folder_mode and path.with_name(path.name + path_filters.MARKER).is_file():
            return 0
        if (delay := st.st_mtime + options["settle"] - now) > 0:
            return delay
        enqueue(con, data, wake, library, revision, relative.as_posix(), parent, relative.name, st,
                expected_uid=options.get("library_uid"), filesystem_event=True, scan_options=options,
                watcher_admission=watcher_admission, attached_root=root)
    return 0


def scan(con, data, wake, library, root, options, revision, *, scan_admission=None):
    root = Path(root)
    if not root.is_dir() or root.is_symlink():
        raise OSError("Library folder is unavailable")
    issue = ""
    data = data.resolve()
    extensions = effective_extensions(options)
    folder_mode = options.get("input_type") == "folder"
    if path_filters.ignored_ancestor(root):
        return ""
    verbose = service_logs.enabled("verboseLibraries")
    if verbose:
        logging.getLogger("library.discovery").info("Scanning library %s at %s", library, root)

    def scan_error(error):
        nonlocal issue
        if not isinstance(error, PermissionError):
            raise error
        issue = str(error)

    for base, dirs, files, fd in library_inputs.walk(root, folder_candidates=folder_mode, on_error=scan_error):
        children = sorted(d for d in dirs if not path_filters.move_directory(d)
                         and Path(base, d) != data and str(Path(base, d)) != options.get("destination")
                         and (folder_mode or not (Path(base, d) / path_filters.MARKER).is_file()))
        dirs[:] = children if options["recursive"] and not folder_mode else []
        if options["exclude_hidden"] and library_inputs.hidden_ancestor(Path(base)):
            continue
        for filename in children if folder_mode else sorted(files):
            relative = Path(base, filename).relative_to(root)
            if not matching_candidate(root, relative, options, extensions):
                continue
            if verbose:
                logging.getLogger("library.discovery").info("Library %s candidate: %s", library, relative)
            try:
                if not folder_mode and Path(base, filename + path_filters.MARKER).is_file():
                    continue
                if folder_mode and data.is_relative_to(Path(base,filename)):
                    continue
                st = candidate_stat(fd, filename, options)
                now = time.time()
                if st is None or now - st.st_mtime < options["settle"]:
                    continue
                if folder_mode and not folder_input.directory_link(st) and (Path(base, filename)/path_filters.MARKER).is_file():
                    continue
                enqueue(con, data, wake, library, revision, relative.as_posix(), fd, filename, st,
                        expected_uid=options.get("library_uid"), scan_options=options, scan_admission=scan_admission)
            except FileNotFoundError:
                continue
            except (OSError, ValueError) as exc:
                issue = f"{relative}: {exc}"
    return issue


def scan_due(db, data, wake, *, respect_pause=False):
    with closing(db()) as con:
        scan_pending(con, data, wake, respect_pause=respect_pause)


def complete_scan(con, data, wake, library, path, options, revision, admission):
    try:
        issue = scan(con, data, wake, library, path, options, revision, scan_admission=admission)
    except OSError as exc:
        issue = str(exc)
    finished = time.time()
    with con:
        con.execute("""UPDATE libraries SET last_scan=?,issue=? WHERE id=? AND revision=?
            AND COALESCE(json_extract(options,'$.library_uid'),'')=?""",
            (finished, issue, library, revision, options.get("library_uid") or ""))
    return finished


def scan_if_current(con, data, wake, library, path, options, revision, *, respect_pause, due_only=False,
                    admission=None):
    current = con.execute("""SELECT last_scan,options FROM libraries WHERE id=? AND revision=? AND enabled=1
                             AND COALESCE(json_extract(options,'$.library_uid'),'')=?""",
                          (library, revision, options.get("library_uid") or "")).fetchone()
    if current is None:
        return None
    if due_only and admission is None and scheduled_scan_at(current[0], json.loads(current[1]), revision) > time.time():
        return None
    if respect_pause and scanning_paused(con):
        return None
    return complete_scan(con, data, wake, library, path, options, revision, admission)


def defer_busy_scan(db, data, wake, target, slot, respect_pause):
    deadline = time.monotonic() + SCAN_WAIT_SECONDS

    def resume():
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not slot.acquire(timeout=remaining):
            return
        try:
            with closing(db()) as con:
                scan_if_current(con, data, wake, *target, respect_pause=respect_pause)
        except (OSError, ValueError, sqlite3.Error):
            logging.exception("Deferred library scan failed for %s", target[0])
        finally:
            slot.release()

    threading.Thread(target=resume, name="library-rescan", daemon=True).start()


def scan_pending(con, data, wake, *, respect_pause=True, selected=None, startup_completions=None,
                 defer_busy_with=None):
    rows = [(id_, path, json.loads(raw), previous, revision)
            for id_, path, raw, previous, revision in con.execute("""
                SELECT id,path,options,last_scan,revision FROM libraries
                WHERE enabled=1 ORDER BY library_priority DESC,id""")]
    if startup_completions is not None:
        active_rows = {(id_, options.get("library_uid"), revision) for id_, _, options, _, revision in rows}
        for obsolete in startup_completions.keys() - active_rows:
            del startup_completions[obsolete]
    for id_, path, options, previous, revision in rows:
        identifier = options.get("library_uid")
        if selected is not None and identifier not in selected:
            continue
        if respect_pause and scanning_paused(con):
            return
        admission = None
        identity = id_, identifier, revision
        if startup_completions is not None:
            admission = library_events.startup_scan_admission(options, False)
            if admission is not None:
                previous = startup_completions.get(identity, 0)
        if selected is None and scheduled_scan_at(previous, options, revision) > time.time():
            continue
        scan_key = data, identifier or id_
        with _scan_slots_lock:
            slot = _scan_slots.get(scan_key)
            if slot is None:
                slot = _scan_slots[scan_key] = threading.Lock()
        if selected is not None and defer_busy_with is None:
            acquired = slot.acquire(timeout=SCAN_WAIT_SECONDS)
        else:
            acquired = slot.acquire(blocking=False)
        if not acquired:
            if selected is not None and defer_busy_with is not None:
                defer_busy_scan(defer_busy_with, data, wake, (id_, path, options, revision), slot, respect_pause)
            continue
        try:
            finished = scan_if_current(con, data, wake, id_, path, options, revision, respect_pause=respect_pause,
                                       due_only=selected is None, admission=admission)
            if admission is not None and finished is not None:
                startup_completions[identity] = finished
        finally:
            slot.release()


def start_periodic_scan_peers(db, data, wake, register_at):
    """Register independent timers for libraries already registered during startup."""
    def run_peer(library, identifier, due):
        while True:
            time.sleep(min(30, max(0, due - time.monotonic())))
            try:
                with closing(db()) as con:
                    row = con.execute("""SELECT path,options,revision,enabled FROM libraries
                                         WHERE id=?""", (library,)).fetchone()
                    if row is None:
                        return
                    path, raw, revision, enabled = row
                    options = json.loads(raw)
                    admission = library_events.startup_scan_admission(options, True)
                    if admission is None or options.get("library_uid") != identifier:
                        return
                    if time.monotonic() < due:
                        continue
                    if enabled and not scanning_paused(con):
                        complete_scan(con, data, wake, library, path, options, revision, admission)
                    due = time.monotonic() + options["interval"]
            except (OSError, sqlite3.Error):
                logging.exception("Startup library scan failed for %s", library)
                due = time.monotonic() + 1

    def register():
        time.sleep(max(0, register_at - time.monotonic()))
        while True:
            try:
                with closing(db()) as con:
                    rows = con.execute("SELECT id,options FROM libraries WHERE enabled=1").fetchall()
                break
            except (OSError, sqlite3.Error):
                logging.exception("Startup library scan registration failed")
                time.sleep(1)
        for library, raw in rows:
            options = json.loads(raw)
            if library_events.startup_scan_admission(options, True) is not None:
                args = (library, options.get("library_uid"), register_at + options["interval"])
                threading.Thread(target=run_peer, args=args, name=f"library-startup-scan-{library}", daemon=True).start()

    threading.Thread(target=register, name="library-startup-scan-registration", daemon=True).start()


def scanning_paused(con):
    return bool(con.execute("""SELECT 1 FROM settings WHERE scan_when_paused=0
        AND (paused<>0 OR paused_until>?)""", (time.time(),)).fetchone())


def queued_output_options(con, key):
    row = con.execute("""SELECT p.policy,d.destination FROM library_output_policy p
                         JOIN library_delivery d ON d.job_id=p.job WHERE p.job=?""", (key,)).fetchone()
    if not row:
        return {}
    policy, destination = json.loads(row[0]), row[1]
    return {
        "LibraryOutput": {
            "ReplaceOriginal": policy["output_mode"] == "replace",
            "OutputDestination": destination,
            "AlwaysMove": policy["unprocessed"] == "move",
            "OnCompletion": {"keep":0, "delete_file":1, "delete_folder":2}[policy["completion"]],
        },
        "LibraryExtensions": {
            "Extensions": policy["extensions"], "Filters": policy["include"], "ExclusionFilters": policy["exclude"],
            "ExcludeHidden": policy.get("exclude_hidden", True), "FilterSyntax": policy.get("filter_syntax", {}),
        },
    }


def has_delivery_checkpoint(con, folder, key):
    row = con.execute("SELECT generation FROM library_delivery WHERE job_id=?", (key,)).fetchone()
    if row:
        generation = row[0]
        return any((folder / f".{prefix}-{generation}.json").is_file()
                   for prefix in ("delivery", "output-policy"))
    return False


def delivered_location(data, key, generation):
    if generation is None:
        return None
    for filename, prefix in ((f".delivery-{generation}.json", "Saved output to "),
                             (f".output-policy-{generation}.json", "Replaced original with ")):
        try:
            details = json.loads((data / key / filename).read_bytes())
            message = details.get("message", "")
            if message.startswith(prefix):
                return message.removeprefix(prefix)
        except (OSError, ValueError, AttributeError):
            continue
    return None


def reset_delivery(con, key):
    con.execute("UPDATE library_delivery SET generation=generation+1 WHERE job_id=?", (key,))


@contextmanager
def destination_dir(root, subfolder):
    # Anchor each traversal at an open directory and refuse symlink substitutions.
    path = Path(root)
    sub = Path(subfolder)
    if not path.is_absolute() or sub.anchor or ".." in sub.parts or ".." in path.parts:
        raise ValueError("Invalid delivery folder")
    if os.name == "nt":
        with library_inputs.parent_directory(path) as directory, ExitStack() as stack:
            for name in sub.parts:
                child = library_inputs.child_path(directory, name)
                child.mkdir(exist_ok=True)
                directory = library_inputs.open_child(directory, name, stack)
            yield directory
        return
    flags = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW
    fd = os.open(path.anchor, flags)
    try:
        for name in path.parts[1:]:
            child = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        for name in sub.parts:
            created = False
            try:
                os.mkdir(name, dir_fd=fd)
                created = True
            except FileExistsError:
                pass
            child = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = child
            if created:
                agent_workspace.apply(fd,directory=True)
        yield fd
    finally:
        os.close(fd)


def save_receipt(receipt, record):
    pending = receipt.with_suffix(".pending")
    output = pending
    if os.name == "nt":
        from windows_files import extended_path, replace_receipt

        output = Path(extended_path(pending))
    with output.open("w", encoding="utf-8") as writer:
        json.dump(record, writer)
        writer.flush()
        os.fsync(writer.fileno())
    if os.name == "nt":
        replace_receipt(pending, receipt)
        return
    pending.replace(receipt)
    parent = os.open(receipt.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(parent)
    finally:
        os.close(parent)


def matches_stage(fd, name, record):
    try:
        st = library_inputs.stat_child(fd, name)
    except FileNotFoundError:
        return False
    return stat.S_ISREG(st.st_mode) and (st.st_dev, st.st_ino) == (record["device"], record["inode"])


@contextmanager
def delivery_lock(path):
    with path.open("ab") as lock:
        if os.name == "nt":
            from windows_files import lock_exclusive

            lock_exclusive(lock.fileno())
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def create_delivery_stage(folder, name):
    if isinstance(folder, Path):
        from windows_files import extended_path

        return Path(extended_path(library_inputs.child_path(folder, name))).open("xb")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    return os.fdopen(os.open(name, flags, 0o600, dir_fd=folder), "wb")


def publish_delivery_stage(folder, record, *, replace=False):
    stage, candidate = record["stage"], record["candidate"]
    if isinstance(folder, Path):
        from windows_files import extended_path, rename_open_file

        destination = library_inputs.child_path(folder, candidate)
        with library_inputs.open_file(folder, stage, delete=True) as source:
            st = os.fstat(source.fileno())
            if (st.st_dev, st.st_ino) != (record["device"], record["inode"]):
                raise ValueError("Delivery stage changed before publication")
            if replace and os.path.lexists(extended_path(destination)):
                entry = library_inputs.stat_child(folder, candidate)
                if not stat.S_ISREG(entry.st_mode):
                    raise ValueError("Destination is not a regular file")
            rename_open_file(source.fileno(), destination, replace=replace)
    elif replace:
        if not matches_stage(folder, stage, record):
            raise ValueError("Delivery stage changed before publication")
        try:
            at_destination = library_inputs.stat_child(folder, candidate)
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISREG(at_destination.st_mode):
                raise ValueError("Destination is not a regular file")
        os.replace(stage, candidate, src_dir_fd=folder, dst_dir_fd=folder)
        os.fsync(folder)
    else:
        import native_files

        # Falls back to an exclusive rename where the destination has no hard links.
        native_files.link_exclusive(folder, stage, folder, candidate)


def remove_delivery_stage(folder, record):
    stage = record["stage"]
    if isinstance(folder, Path):
        from windows_files import remove_open_file

        try:
            with library_inputs.open_file(folder, stage, delete=True) as source:
                st = os.fstat(source.fileno())
                if (st.st_dev, st.st_ino) == (record["device"], record["inode"]):
                    remove_open_file(source.fileno())
        except FileNotFoundError:
            pass
    elif matches_stage(folder, stage, record):
        os.unlink(stage, dir_fd=folder)


def stage_delivery(folder, output, name, checkpoint):
    with output.open("rb") as source:
        return stage_delivery_from_reader(folder, source, name, checkpoint)


def stage_delivery_from_reader(folder, source, name, checkpoint):
    suffix = ".fftemp" if isinstance(folder, Path) else ".part"
    stage = ".noctiflux-" + uuid.uuid4().hex + suffix
    target = create_delivery_stage(folder, stage)
    record = None
    try:
        st = os.fstat(target.fileno())
        record = dict(stage=stage, device=st.st_dev, inode=st.st_ino, candidate=name, index=0)
        with target:
            shutil.copyfileobj(source, target, 1024 * 1024)
            target.flush()
            agent_workspace.apply(target.fileno())
            os.fsync(target.fileno())
        checkpoint(record)
    except BaseException:
        target.close()
        if record is not None:
            remove_delivery_stage(folder, record)
        raise
    return record


def published_output_scope(con, key, location, *, delivery_only=False):
    path = Path(location)
    if path.is_absolute():
        delivery = con.execute("SELECT destination,subfolder FROM library_delivery WHERE job_id=?", (key,)).fetchone()
        source = job_provenance(con, key)
        roots = []
        if delivery and delivery[0]:
            roots.append(Path(*delivery))
        if source and source.get("root"):
            roots.append(Path(source["root"]))
        for root in roots:
            if root.is_absolute() and path != root and path.is_relative_to(root):
                return root, native_files.relative_parts(path.relative_to(root).as_posix())
    if delivery_only:
        raise ValueError("The published file is outside the queued delivery scope")
    root, parts = native_files.source_folder_mapping(location)
    if not parts:
        raise ValueError("The published path must name a file")
    return root, parts


def capture_live_output(con, key, location, snapshot=None, *, expected_signature=None):
    if snapshot is None and expected_signature is None:
        return None
    try:
        root, parts = published_output_scope(con, key, location)
        with library_inputs.parent_directory(root, parts[:-1]) as parent:
            with library_inputs.open_file(parent, parts[-1]) as file:
                observed = os.fstat(file.fileno())
                if expected_signature is not None:
                    if native_files.signature(observed) != expected_signature:
                        return None
                else:
                    with library_inputs.parent_directory(snapshot.parent) as owned:
                        with library_inputs.open_file(owned, snapshot.name) as staged:
                            if not library_output.same_bytes(file, staged):
                                return None
                if native_files.signature(os.fstat(file.fileno())) != native_files.signature(observed):
                    return None
                verified = native_files.provenance(root, "/".join(parts), observed, with_siblings=False)
        return {field: verified[field] for field in ("root", "relative", "directories")}
    except (OSError, ValueError):
        return None


def capture_integrated_output(con, key, location, snapshot, mappings):
    with native_files.agent_mappings(mappings):
        proof = capture_live_output(con, key, location, snapshot)
    if proof:
        return {**proof, "integrated_path": str(Path(location))}
    return None


def queued_selection_path(template, properties, *, original=None):
    """Resolve a file selection from saved values and the queued original."""
    from native_variables import TOKEN, expand

    if not isinstance(template, str):
        return None
    if "{" not in template or "}" not in template:
        return template.strip()
    remainder = TOKEN.sub("", template)
    if "{" in remainder and "}" in remainder:
        return None
    authored = properties.get("variables") if isinstance(properties, dict) else None
    authored = authored if isinstance(authored, dict) else {}
    original = original or {}
    values = {}
    for match in TOKEN.finditer(template):
        name = match[1]
        value = authored.get(name, original.get(name))
        if type(value) not in (str, int, float, bool) or ("{" in str(value) and "}" in str(value)):
            return None
        values[name] = value
    try:
        return expand(template, values)
    except (ArithmeticError, TypeError, ValueError):
        return None


def recover_selected_output(con, key, location, attempt, *, missing=False, confirmed_selection=False):
    """Recover a publication authorized by an executed file selection."""
    from job_events import legacy_local_completion

    pinned = None
    try:
        root, parts = published_output_scope(con, key, location)
    except ValueError:
        return None
    try:
        mapped_root, mapped_parts = native_files.source_folder_mapping(location)
    except ValueError:
        source = job_provenance(con, key) if missing else None
        if not source or source.get("input_type") == "folder" or Path(source["root"]) != root:
            return None
        original = native_files.relative_parts(source["relative"])
        pinned = source.get("directories")
        if not pinned or len(pinned) != len(original) or parts[:-1] != original[:-1]:
            return None
    else:
        if not mapped_parts or mapped_root.joinpath(*mapped_parts) != root.joinpath(*parts):
            return None

    saved = con.execute("SELECT steps,status FROM jobs WHERE id=?", (key,)).fetchone()
    states = ("Complete", "Failed") if missing else ("Complete",)
    if not saved or saved[1] not in states:
        return None
    legacy = not missing and legacy_local_completion(con, key, attempt)
    if not (legacy or confirmed_selection or executed_path_selection(con, key, attempt, json.loads(saved[0]), location)):
        return None

    try:
        with library_inputs.parent_directory(root) as parent, ExitStack() as stack:
            if pinned is not None:
                native_files.verified_source_directories(parent, parts[:-1], pinned, stack)
                directories = pinned
            else:
                directories = [native_files.identity(library_inputs.directory_stat(parent))]
                for name in parts[:-1]:
                    parent = library_inputs.open_child(parent, name, stack)
                    directories.append(native_files.identity(library_inputs.directory_stat(parent)))
    except (OSError, ValueError):
        return None
    return location, {"root": str(root), "relative": "/".join(parts), "directories": directories}


def queued_original_variables(con, key):
    """Load the immutable original path recorded at library admission."""
    facts = job_provenance(con, key)
    if not facts or not facts.get("directories"):
        return {}
    saved = con.execute("SELECT path,relative FROM job_sources WHERE job=?", (key,)).fetchone()
    if not saved or saved[1] != facts.get("relative"):
        return {}
    try:
        parts = native_files.relative_parts(saved[1])
        root = Path(facts["root"])
        source = Path(saved[0])
    except (KeyError, TypeError, ValueError):
        return {}
    if not root.is_absolute() or source != root.joinpath(*parts) or len(facts["directories"]) != len(parts):
        return {}
    if facts.get("input_type") == "folder":
        return {"folder.original.path": str(source), "folder.original.name": source.name,
                "folder.original_name": str(source)}
    values = {}
    graph.original_file_variables(values, source)
    return values


def executed_path_selection(con, key, attempt, plan, location):
    from agent_flow_plans import SCRIPT_SNAPSHOTS, queued_native_documents
    from interchange import CSHARP, SET_WORKING_FILE
    from native_csharp import authored_working_selection
    from native_javascript import name_from_element, saved_document
    from native_shell import approved
    from reporting import node_results

    if not isinstance(plan, dict) or ("{" in location and "}" in location):
        return False
    results = {}
    for node in node_results(con, key, attempt=attempt):
        if isinstance(node["step"], str) and type(node["output"]) is int and node["output"] > 0:
            results.setdefault((node["step"].casefold(), node["element"]), set()).add(node["output"])
    bundle = plan.get("scriptBundle") or {}
    pinned = {("Script:" + item["uid"]).casefold(): item for item in plan.get(SCRIPT_SNAPSHOTS, ())}
    original = queued_original_variables(con, key)
    for document in queued_native_documents(plan):
        properties = document.get("properties")
        for part in document.get("steps", ()):
            kind = part.get("element")
            ports = results.get(((part.get("id") or "").casefold(), "ScriptNode" if name_from_element(kind) else kind), ())
            if not ports:
                continue
            model = part.get("settings") or {}
            if kind == SET_WORKING_FILE and 1 in ports:
                if queued_selection_path(model.get("file"), properties, original=original) == location:
                    return True
            script = saved_document(kind, bundle) or pinned.get((kind or "").casefold())
            code = model.get("code") if kind == CSHARP else (script or {}).get("code")
            if kind != CSHARP and (script or {}).get("language") != 4:
                continue
            if not isinstance(code, str) or not (selection := authored_working_selection(code)):
                continue
            path, output, expand = selection
            if expand:
                path = queued_selection_path(path, properties, original=original)
            if path == location and output in ports and approved(code, 4):
                return True
    return False


def remember_live_output(con, key, path, facts):
    con.execute("""INSERT INTO library_live_outputs(job,path,facts) VALUES(?,?,?)
        ON CONFLICT(job) DO UPDATE SET path=excluded.path,facts=excluded.facts""",
        (key, path, json.dumps(facts)))


def remember_output_path(con, key, path, *, live_facts=None):
    con.execute("""INSERT INTO library_output_paths VALUES(?,?)
                   ON CONFLICT(job) DO UPDATE SET path=excluded.path""", (key, path))
    if live_facts is not None:
        remember_live_output(con, key, path, live_facts)
    else:
        con.execute("DELETE FROM library_live_outputs WHERE job=? AND path<>?", (key, path))


def record_cleanup_failure_publication(con, key, path, signature):
    if facts := capture_live_output(con, key, path, expected_signature=signature):
        facts["cleanup_failure_signature"] = signature
        remember_output_path(con, key, path, live_facts=facts)


def report_published_output(con, key, path, name, *, local_result=None, manual_selection=False,
                            published_snapshot=None, live_facts=None, reported_path=None):
    if path and con.execute("""SELECT 1 FROM library_queue WHERE job_id=?
        UNION ALL SELECT 1 FROM job_sources WHERE job=? AND (path=? OR ?=1)""",
                            (key, key, path, int(manual_selection))).fetchone():
        if len(path) > 4096:
            raise ValueError("Invalid published working file path")
        parsed = (native_files.agent_mapping_path(path) if os.name == "nt" or manual_selection
                  else native_files.absolute(path))
        if parsed.name != name:
            raise ValueError("Invalid published working file path")
        snapshot = published_snapshot or local_result
        original = con.execute("SELECT path FROM job_sources WHERE job=?", (key,)).fetchone()
        proof = live_facts
        if proof is None and snapshot is not None and (not original or path != original[0]):
            proof = capture_live_output(con, key, path, Path(snapshot))
        if proof is not None and reported_path != path and native_files.same_posix_path_spelling(path, reported_path):
            proof = {**proof, "reported_path": reported_path}
        remember_output_path(con, key, path, live_facts=proof)
        if local_result is not None:
            library_output.mark_local_replacement(con, key, Path(path), local_result)


def deliver(con,key,output,result_name,formula_folder="",*,on_publish=None):
    if formula_folder and not all(native_files.leaf(part) for part in native_files.relative_parts(formula_folder)):
        raise ValueError("Invalid formula output folder")
    def copy(con,key,output,name):
        return deliver_copy(con,key,output,name,formula_folder,on_publish=on_publish)
    policy=con.execute("SELECT policy FROM library_output_policy WHERE job=?",(key,)).fetchone()
    if policy:
        return library_output.finish(con,key,output,result_name,json.loads(policy[0]),
                                     job_provenance(con,key),copy,save_receipt,formula_folder,on_publish=on_publish)
    return copy(con,key,output,result_name)


def _plain_delivery(con, key, output, result_name, formula_folder):
    """Destination and receipt of a delivery that is a plain copy, or None."""
    if con.execute("SELECT 1 FROM library_output_policy WHERE job=?", (key,)).fetchone():
        return None
    delivery = con.execute("SELECT destination, subfolder, generation FROM library_delivery WHERE job_id=?",
                           (key,)).fetchone()
    if (not delivery or not isinstance(result_name, str) or Path(result_name).name != result_name
            or result_name in ("", ".", "..")):
        return None
    root, sub, generation = delivery
    if formula_folder:
        if not all(native_files.leaf(part) for part in native_files.relative_parts(formula_folder)):
            return None
        sub = str(Path(sub, formula_folder))
    return root, sub, output.parent / f".delivery-{generation}.json"


def prestage_delivery(con, key, output, result_name, formula_folder="", *, source=None):
    """Copy the result beside its destination before the caller takes the database write lock.

    deliver_copy finds the staged copy through its receipt and only has to publish it, so the
    lock is not held for the length of the copy. Returns whether a copy was staged here.
    ``source`` is where the result is now, when it has not been moved to ``output`` yet.
    """
    try:
        plan = _plain_delivery(con, key, output, result_name, formula_folder)
        if plan is None:
            return False
        root, sub, receipt = plan
        with delivery_lock(output.parent / ".delivery.lock"), destination_dir(root, sub) as fd:
            record = json.loads(receipt.read_text()) if receipt.exists() else {}
            if record.get("message") or record and (matches_stage(fd, record["stage"], record)
                                                    or matches_stage(fd, record["candidate"], record)):
                return False
            stage_delivery(fd, source or output, result_name, lambda data: save_receipt(receipt, data))
            return True
    except Exception:
        # Staging early is only a saving: deliver_copy repeats the attempt and reports a failure against the job.
        return False


def discard_prestaged_delivery(con, key, output, result_name, formula_folder=""):
    """Remove a staged copy that was never published, for a job that did not complete."""
    try:
        plan = _plain_delivery(con, key, output, result_name, formula_folder)
        if plan is None:
            return
        root, sub, receipt = plan
        with delivery_lock(output.parent / ".delivery.lock"), destination_dir(root, sub) as fd:
            record = json.loads(receipt.read_text()) if receipt.exists() else {}
            if record and not record.get("message") and not matches_stage(fd, record["candidate"], record):
                remove_delivery_stage(fd, record)
                receipt.unlink(missing_ok=True)
    except Exception:
        logging.getLogger(__name__).warning("Could not remove the staged delivery of job %s", key)


def deliver_copy(con, key, output, result_name, formula_folder="", *, on_publish=None):
    delivery = con.execute("SELECT destination, subfolder, collision, generation FROM library_delivery WHERE job_id=?",
                           (key,)).fetchone()
    if not delivery:
        return None
    if not isinstance(result_name, str) or Path(result_name).name != result_name or result_name in ("", ".", ".."):
        raise ValueError("Flow returned an invalid output filename")
    root, sub, collision, generation = delivery
    if formula_folder:
        sub = str(Path(sub,formula_folder))
    receipt = output.parent / f".delivery-{generation}.json"
    with delivery_lock(output.parent / ".delivery.lock"):
        with destination_dir(root, sub) as fd:
            if isinstance(fd, Path):
                library_inputs.child_path(fd, result_name)

            def publish_sidecars(record):
                if on_publish is None:
                    return
                filename = record["candidate"]
                try:
                    if not matches_stage(fd, filename, record):
                        return
                    with library_inputs.open_file(fd, filename, exclusive_writer=True) as published, output.open("rb") as source:
                        st = os.fstat(published.fileno())
                        if (native_files.identity(st) == [record["device"], record["inode"]]
                                and library_output.same_bytes(published, source)):
                            on_publish(fd, filename)
                except (OSError, ValueError) as error:
                    logging.getLogger(__name__).warning("Could not verify library thumbnail destination: %s", error)

            record = json.loads(receipt.read_text()) if receipt.exists() else {}
            if record.get("message"):
                publish_sidecars(record)
                remove_delivery_stage(fd, record)
                return record["message"]
            if (not record or not (matches_stage(fd, record["stage"], record)
                                   or matches_stage(fd, record["candidate"], record))):
                record = stage_delivery(fd, output, result_name, lambda data: save_receipt(receipt, data))
            while True:
                candidate = record["candidate"]
                path = Path(root, sub, candidate)
                try:
                    if not matches_stage(fd, candidate, record):
                        publish_delivery_stage(fd, record)
                    message = f"Saved output to {path}"
                except FileExistsError:
                    if matches_stage(fd, candidate, record):
                        message = f"Saved output to {path}"
                    elif collision == "skip":
                        message = f"Skipped existing output {path}"
                    else:
                        record["index"] += 1
                        name = Path(result_name)
                        record["candidate"] = f"{name.stem} ({record['index']}){name.suffix}"
                        save_receipt(receipt, record)
                        continue
                if not isinstance(fd, Path):
                    os.fsync(fd)
                publish_sidecars(record)
                record["message"] = message
                save_receipt(receipt, record)
                remove_delivery_stage(fd, record)
                return message

def start(db, data, wake, *, detail_names=None):
    import job_lifecycle

    with closing(db()) as con, con:
        con.execute("BEGIN IMMEDIATE")
        con.execute("UPDATE dispatch_library_sort SET epoch=NULL,registered_at=NULL,applied=0 WHERE id=1")
    register_at = library_events.start(db, Path(data).resolve(), wake, setup_delay=WATCHER_SETUP_DELAY)
    start_periodic_scan_peers(db, Path(data), wake, register_at)

    def refresh_catalog():
        reconcile = True
        register_at = time.monotonic() + WATCHER_SETUP_DELAY
        policies_registered = False
        while True:
            deadline = None
            try:
                with closing(db()) as con:
                    refresh_recorded_names(con, detail_names, reconcile=reconcile)
                    deadline = refresh_compact_savings(con, time.time())
                    if not policies_registered and time.monotonic() >= register_at:
                        register_watcher_dispatch_policies(con)
                        policies_registered = True
                    if policies_registered and apply_watcher_dispatch_policies(con):
                        wake.set()
                reconcile = False
            except (OSError, sqlite3.Error):
                logging.exception("Could not refresh library projections")
            wait = 1 if deadline is None else min(1, max(0, deadline - time.time()))
            _name_refresh_requested.wait(wait)
            _name_refresh_requested.clear()

    threading.Thread(target=refresh_catalog, name="library-catalog-refresh", daemon=True).start()
    def run():
        startup_completions = {}
        while True:
            try:
                with closing(db()) as con:
                    scan_pending(con, Path(data), wake, respect_pause=True, startup_completions=startup_completions)
                    job_lifecycle.reap(con, data)
            except (OSError, sqlite3.Error):
                logging.exception("Library scan failed")
            time.sleep(1)
    thread = threading.Thread(target=run, name="library-scanner", daemon=True)
    thread.start()
    return thread


def original_name(con, key, fallback):
    row = con.execute("SELECT path FROM job_sources WHERE job=?", (key,)).fetchone()
    return row[0] if row else fallback


def source_times(con,key,queued_input=None,*,recover_mode=False):
    row=con.execute("SELECT source_times,path,relative FROM job_sources WHERE job=?",(key,)).fetchone()
    if row and row[0]:
        times = json.loads(row[0])
        if recover_mode and "mode" not in times:
            tracked = tracked_source(con, key)
            if tracked and tracked.signature:
                source = tracked.path
                try:
                    with native_files.directory_fd(source.parent) as parent:
                        with native_files.checked_file(parent, source.name, tracked.signature) as reader:
                            times["mode"] = os.fstat(reader.fileno()).st_mode
                except (OSError, ValueError):
                    pass
        return times
    if queued_input is not None:
        facts = job_provenance(con,key) or {}
        if "modified_ns" in facts:
            return {k:facts[k] for k in ("created_ns","modified_ns","mode") if k in facts}
        try:
            st = queued_input.stat()
        except FileNotFoundError:
            return None
        return {"created_ns":native_files.creation_ns(st,queued_input),"modified_ns":st.st_mtime_ns,"mode":st.st_mode}
    return None


def drop_run_context(con,key,data):
    from drop import submission_details
    details=submission_details(con,key)
    if not details:
        return {}
    context={}
    owner=details["drop_user_id"]
    if owner:
        output=Path(data).resolve()/"file-drop-users"/owner/"processed"/str(uuid.UUID(key))
        context.update(FileDropUserUid=owner,fdUserUid=owner,FileDropUserOutputDir=str(output),fdOutput=str(output))
        if (details["short_name"] or "").strip():
            context["ShortName"]=details["short_name"]
    flow=details["drop_blueprint_id"]
    if flow and uuid.UUID(flow).int:
        context["FileDropFlowUid"]=str(uuid.UUID(flow))
    return context


def manual_file_source(con, key):
    return con.execute("""SELECT 1 FROM job_sources s WHERE s.job=? AND s.relative<>''
        AND NOT EXISTS (SELECT 1 FROM library_queue WHERE job_id=s.job)""", (key,)).fetchone() is not None


def watched_file_source(con, key):
    return con.execute("""SELECT 1 FROM job_sources s
        JOIN library_queue q ON q.job_id=s.job
        LEFT JOIN job_provenance p ON p.job=s.job
        WHERE s.job=? AND s.relative<>''
        AND COALESCE(json_extract(p.facts,'$.input_type'),'file')<>'folder'""", (key,)).fetchone() is not None


COPY_PENDING = "copy_pending"


def copy_pending(source_times):
    """The signature a scanned file had when it was queued, while its working copy is still to be made."""
    if isinstance(source_times, str):
        source_times = json.loads(source_times)
    stamp = (source_times or {}).get(COPY_PENDING)
    return stamp if isinstance(stamp, str) and stamp else None


def ensure_input(con, data, key):
    """Make the working copy of a scanned file. Answers False when the file is gone or has changed."""
    target = Path(data) / key / "input"
    if target.is_file():
        return True
    row = con.execute("SELECT source_times,path,relative FROM job_sources WHERE job=?", (key,)).fetchone()
    expected = copy_pending(row[0]) if row and row[0] else None
    if expected is None:
        return True
    partial = target.with_name("input." + uuid.uuid4().hex)
    try:
        path = Path(row[1])
        parts = native_files.relative_parts(row[2])
        if not path.is_absolute() or ".." in path.parts or len(path.parents) < len(parts):
            return False
        root = path.parents[len(parts) - 1]
        if root.joinpath(*parts) != path:
            return False
        with library_inputs.parent_directory(root, parts[:-1]) as parent:
            with library_inputs.open_file(parent, parts[-1], expected) as reader:
                with partial.open("xb") as writer:
                    shutil.copyfileobj(reader, writer, length=1024 * 1024)
                if signature(os.fstat(reader.fileno())) != expected:
                    return False
        os.replace(partial, target)
        return True
    except (OSError, ValueError):
        return False
    finally:
        partial.unlink(missing_ok=True)


def deferred_source_access(con, key):
    row = con.execute("SELECT source_times FROM job_sources WHERE job=?", (key,)).fetchone()
    return bool(row and row[0] and json.loads(row[0]).get("access_deferred") is True)


def deferred_original_size(con, key):
    if not deferred_source_access(con, key):
        return None
    source = tracked_source(con, key)
    if not source:
        return None
    try:
        parts = native_files.relative_parts(source.relative)
        fingerprint = source.signature
        with library_inputs.parent_directory(source.root, parts[:-1]) as parent:
            info = library_inputs.stat_child(parent, parts[-1])
            if not stat.S_ISREG(info.st_mode) or signature(info) != fingerprint:
                return None
            try:
                with library_inputs.open_file(parent, parts[-1], fingerprint):
                    return None
            except PermissionError:
                return info.st_size
    except (OSError, ValueError):
        return None


def original_relative(con,key):
    row=con.execute("SELECT relative FROM job_sources WHERE job=?",(key,)).fetchone()
    if row and row[0] is not None:
        return row[0]
    row=con.execute("SELECT relative_path FROM library_files WHERE job_id=?",(key,)).fetchone()
    if row:
        return row[0]
    row=con.execute("SELECT relative FROM drop_submissions WHERE job=?", (key,)).fetchone()
    return row[0] if row else None


def job_provenance(con,key):
    row=con.execute("SELECT facts FROM job_provenance WHERE job=?",(key,)).fetchone()
    return json.loads(row[0]) if row else None
