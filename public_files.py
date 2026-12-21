"""Library-file contracts projected from the Noctiflux queue."""
import json
import os
import re
import sqlite3
import stat
import time
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from itertools import groupby
from operator import itemgetter
from pathlib import Path
from random import shuffle
from typing import NamedTuple
from urllib.parse import quote
from uuid import UUID

import graph
import agents
import drop_retention
from failure_flows import ACTIVE_DEFAULT_HANDLER
import job_records
import job_lifecycle
import libraries
import library_inputs
from native_collation import culture_contains, invariant_lower, invariant_sort_key
import native_files
import native_job_history
import native_job_logs
import job_events
import public_metadata
import public_statistics
import queue_controls
import reporting
import reprocess
import server_formulas
import task_scripts


STATUS = {"unprocessed": 0, "processed": 1, "processing": 2, "processingfailed": 4,
          "onhold": -3, "disabled": -2, "outofschedule": -1}
SORT = {1: "original_size ASC", 2: "original_size DESC", 3: "savings ASC",
        4: "savings DESC", 5: "duration_ticks ASC", 6: "duration_ticks DESC"}
MANUAL_PATH_SOURCE = "(s.job IS NOT NULL AND q.job_id IS NULL)"
MIN_DATE = "0001-01-01T00:00:00"
EPOCH_DATE = "1970-01-01T00:00:00Z"
SIGNED_LIST_STATUS = "CASE WHEN external_queued_claim=1 THEN 0 ELSE signed_status END"
TICKS_PER_SECOND = 10_000_000
LOCAL_AGENT = "Internal Processing Node"
SOURCE_CREATION_NS = """COALESCE(json_extract(s.source_times,'$.created_ns'),
                                 json_extract(p.facts,'$.created_ns'))"""
FILE_DETECTION_TIME = """CASE WHEN historical.document IS NULL THEN COALESCE(detection.detected,r.queued)
                         ELSE r.queued END"""

FILE_ROWS_TEMPLATE = """
WITH facts AS (
    SELECT j.rowid AS seq, {heap_position} AS heap_position, j.id, j.name, j.flow AS flow_name,
           {native_queue_rules} AS native_queue_rules, '{worker_clock_provider}' AS worker_clock_provider,
           j.result, j.stage, j.status AS job_status,
           r.queued, r.started, r.finished, r.agent, COALESCE(folder_reason.reason, j.stage) AS failure_reason,
           {detection_time} AS detected, {detection_ticks} AS detection_ticks,
           previous_times.started AS previous_started, previous_times.finished AS previous_finished,
           CASE WHEN historical.document IS NULL AND json_extract(p.facts,'$.input_type')='folder'
                THEN {folder_original_size}
                ELSE COALESCE(r.input_bytes, (SELECT bytes FROM original_size_overrides WHERE job=j.id), {snapshot_size})
           END AS original_size,
           COALESCE(missing.bytes, r.output_bytes, 0) AS final_size,
           COALESCE(CAST(json_extract(c.signed_status_metadata,'$.finalSize') AS BIGINT),
                    missing.bytes,r.output_bytes,0) AS signed_final_size,
           c.signed_status_metadata, c.signed_workflow_metadata, c.signed_worker_clock, c.signed_reprocess_worker_clock,
           CASE WHEN r.output_bytes IS NOT NULL AND (
                     json_extract(j.steps,'$.assignedFailure') IS NOT NULL OR lp.path=s.path)
                THEN 1 ELSE 0 END AS retained_source_output,
           missing.path AS reported_missing_path,
           CASE WHEN json_extract(p.facts,'$.input_type')='folder' THEN 1 ELSE 0 END AS folder_source,
           {start_ticks} AS start_ticks, {finish_ticks} AS finish_ticks, {modified_ticks} AS modified_ticks,
           CASE WHEN historical.document IS NULL THEN {source_creation_ticks}
                ELSE {archived_creation_ticks} END AS source_creation_ticks,
           COALESCE(json_extract(historical.document,'$.name'),s.path,j.name) AS source,
           COALESCE(json_extract(historical.document,'$.relativePath'),s.relative,d.relative,j.name) AS relative,
           COALESCE(rl.uid,?) AS library_uid, COALESCE(rl.name,'Manually Added') AS library_name,
           COALESCE(f.uid,json_extract(j.steps,'$.blueprint.Uid'), {child_flow},
                    json_extract(j.steps,'$.formulaDocument.Uid')) AS flow_uid,
           CASE WHEN historical.document IS NULL THEN {agent_identity}
                ELSE json_extract(historical.document,'$.agentUid') END AS agent_uid, v.config AS custom_variables,
           {queue_override} AS status_override, c.signed_queue_status, c.signed_detail_forced,
           c.signed_filedrop_hold_cache,
           COALESCE(c.forced,0) AS forced, COALESCE(c.queue_order,0) AS queue_order,
           CASE WHEN j.status='Running' THEN c.running_status_override
                WHEN j.status='Failed' AND EXISTS ({active_default_handler}) THEN 2 END AS active_status,
           CASE WHEN {native_queue_rules}=1 AND j.status='Running'
                     AND (c.running_status_override IS NULL OR c.running_status_override IN (-3,4))
                THEN NULL
           END AS external_lease_transport,
           COALESCE(c.processing_order,0) AS processing_order,
           COALESCE(c.processing_order,CASE WHEN q.job_id IS NOT NULL THEN -1 ELSE 0 END) AS signed_file_order,
           COALESCE(c.original_cancel_source,0) AS original_cancel_source, c.original_cancel_output,
           l.id AS queue_library_id, COALESCE(l.library_priority,0) AS library_priority,
           COALESCE(c.priority,0)+COALESCE(l.library_priority,0) AS queue_priority,
           l.enabled AS watched_library_enabled,
           h.ready, h.target, wra.targeted AS workflow_reprocess,
           CASE WHEN {manual_path_source} THEN 1 ELSE 0 END AS manual_path_source,
           CASE WHEN l.id IS NULL AND (s.job IS NOT NULL OR EXISTS(SELECT 1 FROM flux_jobs x WHERE x.job=j.id))
                THEN 1 ELSE 0 END AS unmanaged_source,
           EXISTS(SELECT 1 FROM file_thumbnails t WHERE t.job=j.id) AS thumbnail,
           EXISTS(SELECT 1 FROM drop_submissions x WHERE x.job=j.id) AS filedrop,
           drop_owner.user AS drop_owner,
           drop_previous.name AS previous_drop_output,
           n.name AS display_name, traits.traits, l.options AS library_options,
           ld.generation AS delivery_generation, lp.path AS delivered_path, lo.facts AS live_output_facts,
           COALESCE(r.attempt,0) AS report_attempt,
           historical.document AS history,
           CASE
             WHEN j.status='Complete' THEN 1
             WHEN j.status IN ('Running','Stopping') THEN 2
             WHEN j.status IN ('Failed','Cancelled') THEN 4
             ELSE COALESCE({queue_override},0)
           END AS stored_status,
           CASE WHEN h.ready>? THEN 1 ELSE 0 END AS hold_active,
           CASE WHEN l.id IS NOT NULL AND {inactive} THEN 1 ELSE 0 END AS library_outside_schedule
      FROM jobs j
      LEFT JOIN report_jobs r ON r.job=j.id
      LEFT JOIN report_file_detection detection ON detection.job=j.id
      LEFT JOIN report_previous_job_times previous_times ON previous_times.job=j.id
      LEFT JOIN reported_missing_outputs missing ON missing.job=j.id
      LEFT JOIN reported_folder_failure_reasons folder_reason ON folder_reason.job=j.id
      LEFT JOIN native_job_history historical ON historical.job=j.id
      LEFT JOIN job_provenance p ON p.job=j.id
      LEFT JOIN nodes a ON a.name=r.agent AND r.agent!='Local'
      LEFT JOIN job_run_variables v ON v.job=j.id
      LEFT JOIN report_library rl ON rl.job=j.id
      LEFT JOIN job_sources s ON s.job=j.id
      LEFT JOIN drop_submissions d ON d.job=j.id
      LEFT JOIN drop_owners drop_owner ON drop_owner.job=j.id
      LEFT JOIN drop_previous_outputs drop_previous ON drop_previous.job=j.id
      LEFT JOIN file_display_names n ON n.job=j.id
      LEFT JOIN file_traits traits ON traits.job=j.id
      LEFT JOIN file_flow_used f ON f.job=j.id
      LEFT JOIN job_controls c ON c.job=j.id
      LEFT JOIN reprocess_queue h ON h.job=j.id
      LEFT JOIN workflow_reprocess_attempts wra ON wra.job=j.id
      LEFT JOIN library_queue q ON q.job_id=j.id
      LEFT JOIN library_delivery ld ON ld.job_id=j.id
      LEFT JOIN library_output_paths lp ON lp.job=j.id
      LEFT JOIN library_live_outputs lo ON lo.job=j.id AND lo.path=lp.path
      LEFT JOIN libraries l ON l.id=q.library_id
      WHERE NOT EXISTS(SELECT 1 FROM replaced_library_jobs replaced WHERE replaced.job=j.id)
), file_states AS (
    SELECT *, CASE WHEN unmanaged_source=1 OR filedrop OR watched_library_enabled=0
                   THEN 1 ELSE 0 END AS disabled_library,
           CASE WHEN external_lease_transport='polling' AND COALESCE(active_status,0)<>4
                THEN 1 ELSE 0 END AS external_queued_claim,
           CASE WHEN stored_status<>0 OR status_override IS NOT NULL THEN stored_status
                   WHEN hold_active=1 THEN -3
                   WHEN forced=0 AND watched_library_enabled=0 THEN -2
                   WHEN forced=0 AND library_outside_schedule=1 THEN -1
                   ELSE 0 END AS status
      FROM facts
), files AS (
    SELECT *, CASE WHEN final_size>0 THEN original_size-final_size ELSE 0 END AS savings,
           COALESCE(COALESCE(finish_ticks,0)-start_ticks,0) AS duration_ticks,
           CASE WHEN COALESCE(finish_ticks,0)>COALESCE(start_ticks,0)
                THEN finish_ticks ELSE COALESCE(start_ticks,0) END AS latest_processing_ticks,
           COALESCE(active_status,stored_status) AS signed_stored_status,
           CASE WHEN active_status<0 THEN NULL
                WHEN native_queue_rules=1 AND active_status IS NULL AND stored_status=0 AND forced=0
                     AND disabled_library=1 THEN -2
                WHEN COALESCE(active_status,status)=0 AND forced=0 AND (unmanaged_source=1 OR filedrop) THEN -2
                WHEN active_status IS NOT NULL THEN active_status
                WHEN status<0 AND status=status_override THEN NULL
                ELSE status END AS signed_status
      FROM file_states
)
"""

def file_time_columns(seconds, fraction):
    def ticks(column):
        return (f"({seconds.format(column=column)} * {TICKS_PER_SECOND}"
                f" + {fraction.format(column=column)})")

    modified = """CASE WHEN historical.document IS NULL THEN COALESCE(r.finished,r.started,r.queued)
                       ELSE json_extract(historical.document,'$.dateModified') END"""
    return {
        "detection_time": FILE_DETECTION_TIME,
        "detection_ticks": ticks(FILE_DETECTION_TIME),
        "start_ticks": ticks("COALESCE(r.started,previous_times.started)"),
        "finish_ticks": ticks("COALESCE(r.finished,previous_times.finished)"),
        "modified_ticks": ticks(modified),
        "archived_creation_ticks": ticks("json_extract(historical.document,'$.creationTime')"),
    }


FILE_ROWS = FILE_ROWS_TEMPLATE.format(
    manual_path_source=MANUAL_PATH_SOURCE,
    heap_position="j.rowid",
    active_default_handler=ACTIVE_DEFAULT_HANDLER,
    native_queue_rules=0,
    worker_clock_provider="sqlite",
    queue_override="c.status_override",
    folder_original_size=reporting.FOLDER_ORIGINAL_SIZE_SQL,
    snapshot_size="snapshot_bytes(j.id)",
    child_flow="""json_extract(j.steps,'$.definitions."'||json_extract(j.steps,'$.root')||'".blueprint.Uid')""",
    agent_identity="COALESCE(a.uid,agent_guid(r.agent))",
    source_creation_ticks=f"CAST({SOURCE_CREATION_NS} AS INTEGER) / 100",
    inactive="NOT library_active(l.options)",
    **file_time_columns(
        "unixepoch(substr({column},1,19))",
        "CAST(substr(substr({column},21,7) || '0000000',1,7) AS INTEGER)",
    ),
)

SQLITE_FILE_ID_ROWS = FILE_ROWS.replace("snapshot_bytes(j.id)", "0")
PERSISTED_QUEUE_OVERRIDE = "CASE WHEN c.signed_queue_status IS NULL THEN c.status_override END"

POSTGRES_FILE_ROWS = FILE_ROWS_TEMPLATE.format(
    manual_path_source=MANUAL_PATH_SOURCE,
    heap_position="j.ctid",
    active_default_handler=ACTIVE_DEFAULT_HANDLER,
    native_queue_rules=1,
    worker_clock_provider="postgres",
    queue_override=PERSISTED_QUEUE_OVERRIDE,
    folder_original_size=reporting.FOLDER_ORIGINAL_SIZE_SQL,
    snapshot_size="(?::jsonb ->> j.id)::bigint",
    child_flow="(j.steps::json #>> ARRAY['definitions',j.steps::json ->> 'root','blueprint','Uid'])",
    agent_identity="COALESCE(a.uid, ?::jsonb ->> r.agent)",
    source_creation_ticks=f"CAST({SOURCE_CREATION_NS} AS bigint) / 100",
    inactive="""(l.options::json ->> 'schedule') IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM json_array_elements(l.options::json -> 'schedule' -> CAST(? AS integer)) AS slot
        WHERE CAST(? AS integer) >= (slot ->> 0)::integer AND CAST(? AS integer) < (slot ->> 1)::integer
    )""",
    **file_time_columns(
        "EXTRACT(EPOCH FROM LEFT({column},19)::timestamp)::bigint",
        "CAST(LEFT(SUBSTRING({column},21,7) || '0000000',7) AS bigint)",
    ),
)


@lru_cache(maxsize=2)
def mysql_file_rows(collation):
    def lookup(column, path):
        return f"(CONVERT(JSON_UNQUOTE(JSON_EXTRACT({column},{path})) USING utf8mb4) COLLATE {collation})"

    def path(prefix, key, suffix=""):
        # JSON_QUOTE has its own collation on MariaDB.
        return f"CONCAT('{prefix}',JSON_QUOTE({key}) COLLATE {collation},'{suffix}')"

    child_uid = lookup("j.steps", path("$.definitions.", "JSON_UNQUOTE(JSON_EXTRACT(j.steps,'$.root'))",
                                       ".blueprint.Uid"))
    snapshot_size = lookup("?", path("$.", "j.id"))
    agent_uid = lookup("?", path("$.", "r.agent"))
    return FILE_ROWS_TEMPLATE.format(
        manual_path_source=MANUAL_PATH_SOURCE,
        heap_position="j.rowid",
        active_default_handler=ACTIVE_DEFAULT_HANDLER,
        native_queue_rules=1,
        worker_clock_provider="mariadb" if collation == "utf8mb4_nopad_bin" else "mysql",
        queue_override=PERSISTED_QUEUE_OVERRIDE,
        folder_original_size=reporting.FOLDER_ORIGINAL_SIZE_SQL,
        snapshot_size=f"CAST({snapshot_size} AS SIGNED)",
        child_flow=f"NULLIF({child_uid},'null')",
        agent_identity=f"COALESCE(a.uid,{agent_uid})",
        source_creation_ticks=f"CAST({SOURCE_CREATION_NS} AS SIGNED) DIV 100",
        inactive="""CAST(JSON_TYPE(JSON_EXTRACT(l.options,'$.schedule')) AS BINARY)=_binary'ARRAY' AND NOT EXISTS (
            SELECT 1 FROM JSON_TABLE(COALESCE(JSON_EXTRACT(l.options,CONCAT('$.schedule[',?,']')),'[]'),
                '$[*]' COLUMNS(first_minute INT PATH '$[0]', last_minute INT PATH '$[1]')) AS slot
            WHERE ?>=slot.first_minute AND ?<slot.last_minute
        )""",
        **file_time_columns(
            "TIMESTAMPDIFF(SECOND,'1970-01-01 00:00:00',LEFT({column},19))",
            "CAST(LEFT(CONCAT(SUBSTRING({column},21,7),'0000000'),7) AS SIGNED)",
        ),
    )


def fields(body):
    model = json.loads(body)
    if not isinstance(model, dict):
        raise ValueError("Expected a JSON object")
    return {key.casefold(): value for key, value in model.items()}


def guid(value):
    if not isinstance(value, str):
        raise ValueError("Expected a GUID")
    return UUID(value)


def identifiers(model, *, preserve_duplicates=False):
    ids = model.get("uids")
    if not isinstance(ids, list):
        raise ValueError("Expected a list of UIDs")
    keys = [guid(uid).hex for uid in ids]
    return keys if preserve_duplicates else list(dict.fromkeys(keys))


def number(value, label, *, minimum=0, maximum=2**31 - 1):
    if type(value) not in (int, str):
        raise ValueError(f"Invalid {label}")
    try:
        n = int(value)
    except ValueError as error:
        raise ValueError(f"Invalid {label}") from error
    if not minimum <= n <= maximum:
        raise ValueError(f"Invalid {label}")
    return n


def status_value(value):
    if isinstance(value, str) and value.casefold() in STATUS:
        return STATUS[value.casefold()]
    status = number(value, "file status", minimum=-3, maximum=4)
    if status not in STATUS.values():
        raise ValueError("Unknown file status")
    return status


def optional_guid(value):
    if value in (None, ""):
        return None
    uid = guid(value)
    return str(uid) if uid.int else None


def agent_guid(name):
    if not name:
        return None
    if name == "Local":
        return str(reprocess.agent_uid(LOCAL_AGENT, os.environ.get("NOCTIFLUX_AGENT_UID") or None))
    return str(reprocess.agent_uid(name))


def snapshot_bytes(data, key):
    try:
        info = (data / UUID(key).hex / "input").stat(follow_symlinks=False)
        return info.st_size if stat.S_ISREG(info.st_mode) else 0
    except (ValueError, OSError):
        return 0


def file_query(con, select, values=(), *, sizes=False, identities=False, identity_only=False):
    now = time.time()
    data = getattr(con, "data", None)
    if data is None:
        con.create_function("agent_guid", 1, agent_guid)
        con.create_function("fold_text", 1, lambda value: value.casefold() if value else "")
        rows = SQLITE_FILE_ID_ROWS if identity_only else FILE_ROWS
        return rows + select, (libraries.MANUAL_LIBRARY_UID, now, *values)

    snapshots = {}
    if sizes:
        missing = con.execute("""SELECT j.id FROM jobs j LEFT JOIN report_jobs r ON r.job=j.id
            WHERE r.input_bytes IS NULL AND NOT EXISTS(SELECT 1 FROM original_size_overrides s WHERE s.job=j.id)""")
        snapshots = {key: snapshot_bytes(data, key) for key, in missing}
    uids = {}
    if identities:
        names = con.execute("""SELECT DISTINCT r.agent FROM report_jobs r LEFT JOIN nodes a ON a.name=r.agent
            WHERE r.agent IS NOT NULL AND r.agent<>'' AND (r.agent='Local' OR a.uid IS NULL)""")
        uids = {name: agent_guid(name) for name, in names}
    local = time.localtime(now)
    minute = local.tm_hour * 60 + local.tm_min
    from server_mysql_runtime import Connection as MySQLConnection

    rows = mysql_file_rows(con.collation) if isinstance(con, MySQLConnection) else POSTGRES_FILE_ROWS
    return rows + select, (json.dumps(snapshots), libraries.MANUAL_LIBRARY_UID, json.dumps(uids),
                          now, local.tm_wday, minute, minute, *values)


def query_files(con, select, values=()):
    return con.execute(*file_query(con, select, values))


def complete_file_row(data, record):
    if record["original_size"] is None:
        record["original_size"] = snapshot_bytes(data, record["id"])
    if record["agent_uid"] is None and not record["history"]:
        record["agent_uid"] = agent_guid(record["agent"])
    return record


def file_row(con, key, *, data=None):
    cursor = query_files(con, "SELECT * FROM files WHERE id=?", (key,))
    row = cursor.fetchone()
    if data is None:
        data = getattr(con, "data", None)
    if row is None or data is None:
        return row
    return complete_file_row(data, dict(zip((column[0] for column in cursor.description), row)))


def database_date(value, *, without_zone=False):
    if not value:
        return MIN_DATE
    if "." in value:
        value = value.rstrip("0").removesuffix(".")
    return value.replace(" ", "T") + ("" if without_zone else "Z")


def timestamp_date(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00", "Z") if value else MIN_DATE


def ticks_date(value):
    if not value:
        return MIN_DATE
    seconds, nanoseconds = divmod(value, 10**9)
    base = datetime.fromtimestamp(seconds, timezone.utc).replace(tzinfo=None).isoformat(sep=" ")
    return database_date(f"{base}.{nanoseconds // 100:07d}")


def timespan(ticks):
    sign = "-" if ticks < 0 else ""
    seconds, fraction = divmod(abs(ticks), TICKS_PER_SECOND)
    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    return (sign + (f"{days}." if days else "") + f"{hours:02d}:{minutes:02d}:{seconds:02d}"
            + (f".{fraction:07d}" if fraction else ""))


def date_ticks(value):
    whole, _, fraction = value.partition(".")
    second = int(datetime.fromisoformat(whole).replace(tzinfo=timezone.utc).timestamp())
    return second * TICKS_PER_SECOND + int(fraction[:7].ljust(7, "0"))


class WorkerClock(NamedTuple):
    started: str | None = None
    finished: str | None = None
    storage: str | None = None


def clock_precision(value, storage):
    if not value or storage is None:
        return value
    if storage == "postgres":
        return value[:23]
    second = value[:19]
    if storage == "mysql" and len(value) > 20 and value[19] == "." and value[20] in "56789":
        # Oracle MySQL rounds fractional DATETIME input to the column's whole-second precision.
        instant = datetime.fromisoformat(second)
        if instant < datetime.max.replace(microsecond=0):
            return (instant + timedelta(seconds=1)).isoformat(timespec="seconds")
    return second


def signed_worker_clock(row, *, previous=False, persisted=False):
    value = row["signed_reprocess_worker_clock" if previous else "signed_worker_clock"]
    if not value:
        return WorkerClock()
    clock = json.loads(value)
    started, finished = clock.get("started"), clock.get("finished")
    if not started or not finished:
        return WorkerClock()
    provider = row["worker_clock_provider"]
    live = clock.get("generation") == queue_controls.SIGNED_WORKER_CLOCK_GENERATION
    external = provider in ("postgres", "mariadb", "mysql")
    if live and not (persisted and external):
        return WorkerClock(started, clock.get("published") or finished)
    storage = provider if external or provider == "sqlite" else None
    return WorkerClock(clock_precision(started, storage), clock_precision(finished, storage), storage)


def external_claim_clock(row, started, finished, previous):
    if row["external_lease_transport"] == "polling":
        return previous.started, previous.finished
    provider = row["worker_clock_provider"]
    return clock_precision(started, provider), clock_precision(finished, provider)


def failed_edit_duration(started, finished):
    if started and finished and started[:4] >= "2000" and finished[:4] >= "2000":
        return timespan(date_ticks(finished) - date_ticks(started))
    return timespan(0)


def processing_time(row, *, signed=False, clock=WorkerClock()):
    retained = signed and row["signed_status_metadata"]
    started = clock.started or row["started"] or (row["previous_started"] if retained else None)
    if not started:
        return timespan(0)
    status = reported_status(row, signed=True) if retained or signed and awaiting_failure_handler(row) else row["status"]
    if status == 2:
        return timespan(max(0, time.time_ns() // 100 - date_ticks(started)))
    finished = clock.finished or row["finished"] or (row["previous_finished"] if retained else None)
    if finished and (status in (1, 4) or retained and status < 0):
        return timespan(max(0, date_ticks(finished) - date_ticks(started)))
    return timespan(0)


def file_tags(con, key):
    from file_properties import tag_list

    return tag_list(con,key)


def output_path(con, row, data):
    if row["job_status"] != "Complete" and row["previous_drop_output"] is not None:
        if retained := drop_retention.retained_path(con, data, row["drop_owner"], row["id"], row["previous_drop_output"]):
            return retained
    if row["job_status"] == "Cancelled" and row["started"]:
        if row["agent"] == "Local" or row["original_cancel_source"]:
            return row["source"]
        return row["original_cancel_output"]
    if row["job_status"] == "Failed":
        return row["delivered_path"] or (row["source"] if row["retained_source_output"] else None)
    if row["job_status"] != "Complete":
        return None
    if row["reported_missing_path"]:
        return row["reported_missing_path"]
    delivered = row["delivered_path"] or libraries.delivered_location(data, row["id"], row["delivery_generation"])
    if delivered:
        if row["delivered_path"] and (raw := row["live_output_facts"]):
            reported = json.loads(raw).get("reported_path")
            if reported and native_files.same_posix_path_spelling(delivered, reported):
                return reported
        return delivered
    if row["drop_owner"]:
        if published := drop_retention.published_path(data,row["drop_owner"],row["id"],row["result"]):
            return published
    staged = data / row["id"] / "output"
    return str(staged) if staged.is_file() else None


def signed_output_path(con, row, data):
    if awaiting_failure_handler(row):
        return None
    if stored := row["history"] or row["signed_status_metadata"]:
        return json.loads(stored)["outputPath"]
    path = output_path(con, row, data)
    if path is None and (downloads_watched_source(row)
                         or (row["job_status"] == "Complete" and row["reported_missing_path"] == "")):
        return ""
    return path


def downloads_watched_source(row):
    return (row["job_status"] in ("Queued", "Failed") and row["queue_library_id"] is not None
            and not row["folder_source"] and not row["filedrop"]
            and row["delivered_path"] in (None, row["source"]) and not row["signed_status_metadata"])


def reported_source_path(con, row, data):
    if row["drop_owner"] and (upload := drop_retention.owned_upload(con, data, row["id"])):
        return str(upload.path)
    return row["source"]


def captured_status_metadata(con, data, key):
    """Capture signed metadata before changing a file's processing state."""
    row = file_row(con, key)
    if row["signed_status_metadata"]:
        snapshot = json.loads(row["signed_status_metadata"])
        return snapshot, queue_controls.populated_workflow_metadata(snapshot)
    if row["job_status"] not in ("Complete", "Failed") or row["history"]:
        return None, None
    detail = job_records.details(con, data, key)
    fields = workflow_metadata(detail, row, signed=True)
    snapshot = None
    if row["job_status"] == "Complete" and row["started"] and row["finished"]:
        snapshot = {"outputPath": output_path(con, row, data), "finalSize": row["final_size"],
                    "dateModified": row["finished"], **fields}
    return snapshot, queue_controls.populated_workflow_metadata(fields)


def save_status_metadata(con, key, snapshot, workflow):
    if not snapshot and not workflow:
        return
    values = tuple(json.dumps(value) if value else None for value in (snapshot, workflow))
    con.execute("""INSERT INTO job_controls(job,signed_status_metadata,signed_workflow_metadata) VALUES(?,?,?)
        ON CONFLICT(job) DO UPDATE SET signed_status_metadata=excluded.signed_status_metadata,
            signed_workflow_metadata=COALESCE(excluded.signed_workflow_metadata,job_controls.signed_workflow_metadata)""",
                (key, *values))


def agent_name(row):
    return LOCAL_AGENT if row["agent"] == "Local" else row["agent"]


def reported_status(row, *, signed=False):
    if signed and row["active_status"] is not None:
        return row["active_status"]
    if row["workflow_reprocess"] is not None and row["status"] in (-3, -2, -1, 0):
        return 1 if row["workflow_reprocess"] else 0
    if signed and row["native_queue_rules"] and row["stored_status"] == 0 and row["hold_active"]:
        return 0
    if row["status_override"] is None:
        if row["status"] == -1 or (row["status"] in (-3, -2) and row["library_options"] is not None):
            return 0  # The watched library affects current eligibility, while the stored status stays unprocessed.
    return row["status"]


def awaiting_failure_handler(row):
    return row["active_status"] == 2 and row["job_status"] == "Failed"


def reported_failure_reason(row, *, signed=False):
    if signed and awaiting_failure_handler(row):
        return ""
    if row["status"] == 4:
        reason = row["failure_reason"]
        if row["job_status"] == "Cancelled" and row["started"] and row["agent"] == "Local":
            if reason and reason.startswith("Unexpected exit code: "):
                return reason
            return queue_controls.CANCELLATION_REASON
        return "" if signed and reason in (None, queue_controls.STATUS_EDIT_STAGE) else reason
    drop_retry = row["previous_drop_output"] is not None or (row["filedrop"] and row["previous_finished"] is not None)
    if signed or row["status"] == 1 or (row["status"] == 0 and drop_retry):
        return ""


def source_extension(source):
    filename = (source or "").replace("\\", "/").rsplit("/", 1)[-1]
    dot = filename.rfind(".")
    return filename[dot:] if 0 <= dot < len(filename) - 1 else ""


def reference(identifier, name, kind):
    return {"uid": identifier, "name": name, "type": f"Noctiflux.Shared.Models.{kind}"} if identifier else None


def projected_final_metadata(detail):
    if detail.get("workflowMetadata") is not None:
        return detail["workflowMetadata"]
    metadata = detail.get("mediaMetadata")
    additional = detail.get("Additional")
    if not detail.get("archived") and isinstance(metadata, dict) and additional and "MetaId" in additional:
        return public_metadata.project(metadata)
    return metadata


def workflow_metadata(detail, row, *, signed):
    current = {"originalMetadata": detail.get("originalMetadata"), "finalMetadata": projected_final_metadata(detail)}
    if signed and row["signed_workflow_metadata"]:
        for field, value in json.loads(row["signed_workflow_metadata"]).items():
            if not current[field]:
                current[field] = value
    return current


def full(con, row, data, *, signed=False, library_name=None, cached_detail=False, queue_list=False,
         projected_rank=None):
    key = row["id"]
    detail = job_records.details(con, data, key)
    dates = libraries.source_times(con, key, data / key / "input") or {}
    name = agent_name(row)
    additional = detail.get("Additional")
    queued_reprocess = row["status"] == 0 and bool(row["signed_reprocess_worker_clock"])
    clock = signed_worker_clock(row, persisted=queued_reprocess) if signed else WorkerClock()
    previous_clock = signed_worker_clock(row, previous=True, persisted=True) if signed else WorkerClock()
    started = clock.started or row["started"] or row["previous_started"]
    retained_end = previous_clock.finished if not clock.finished and not row["finished"] else None
    ended = clock.finished or row["finished"] or retained_end or row["previous_finished"]
    processing_start = database_date(started, without_zone=clock.storage == "sqlite") if started or row["history"] else EPOCH_DATE
    bare_end = clock.storage == "sqlite" or bool(retained_end and previous_clock.storage == "sqlite")
    processing_end = database_date(ended, without_zone=bare_end) if ended or row["history"] else EPOCH_DATE
    date_storage = clock.storage or previous_clock.storage
    queued_claim = queue_list and row["external_queued_claim"]
    if queue_list and row["external_lease_transport"] is not None:
        date_storage = row["worker_clock_provider"]
        started, ended = external_claim_clock(row, started, ended, previous_clock)
        processing_start = database_date(started) if started else EPOCH_DATE
        processing_end = database_date(ended) if ended else EPOCH_DATE
    if signed and row["active_status"] == 4:
        duration = failed_edit_duration(started, ended)
    else:
        duration = timespan(0) if queued_claim else processing_time(row, signed=signed, clock=clock)
    if library_name is None:
        library_name = row["library_name"]
    hold_until = timestamp_date(row["ready"])
    if row["workflow_reprocess"] and row["ready"] == 0:
        hold_until = EPOCH_DATE
    if signed and row["filedrop"]:
        use_cache = cached_detail or getattr(con, "data", None) is None
        if use_cache and row["signed_filedrop_hold_cache"]:
            hold_until = EPOCH_DATE.removesuffix("Z")
        elif not row["ready"] or row["ready"] == 1 and cached_detail:
            hold_until = EPOCH_DATE
    rank = row["signed_file_order" if signed else "processing_order"]
    if projected_rank is not None:
        rank = projected_rank
    result = dict(
        uid=str(UUID(key)), name=reported_source_path(con, row, data),
        relativePath="" if row["manual_path_source"] else row["relative"],
        outputPath=signed_output_path(con, row, data) if signed else output_path(con, row, data),
        failureReason=reported_failure_reason(row, signed=signed),
        flow=reference(row["flow_uid"], row["flow_name"], "Flow"), flowUid=row["flow_uid"], flowName=row["flow_name"],
        library=reference(row["library_uid"], library_name, "Library"),
        libraryUid=row["library_uid"], libraryName=library_name,
        originalSize=detail["OriginalSize"] or 0, finalSize=detail["FinalSize"] or 0,
        agent=reference(row["agent_uid"], name, "Agent"), agentUid=row["agent_uid"], agentName=name,
        workerUid=None, processOnAgentUid=row["target"],
        processingStarted=processing_start, processingEnded=processing_end,
        status=0 if queued_claim else reported_status(row, signed=signed),
        order=rank,
        noLongerExistsAfterProcessing=(row["job_status"] == "Complete" and not row["delivered_path"]
                                       and not row["reported_missing_path"]
                                       and Path(row["source"]).is_absolute()
                                       and not Path(row["source"]).exists()),
        isDirectory=detail["IsDirectory"], flags=int(bool(row["forced"])),
        processingTime=duration,
        holdUntil=hold_until, creationTime=ticks_date(dates.get("created_ns")),
        lastWriteTime=ticks_date(dates.get("modified_ns")), executedNodes=detail["ExecutedNodes"],
        customVariables=json.loads(row["custom_variables"]) if row["custom_variables"] else None,
        additional={
            (key if signed and key == "MediaFileInfo" else key[:1].lower() + key[1:]): value
            for key, value in additional.items()
        } if additional else None,
        tags=detail["tags"],
        dateCreated=database_date(clock_precision(row["detected"], date_storage), without_zone=date_storage == "sqlite"),
        dateModified=database_date(row["finished"] or row["started"] or row["queued"]),
        **workflow_metadata(detail, row, signed=signed),
    )
    if signed and row["signed_status_metadata"]:
        retained = json.loads(row["signed_status_metadata"])
        modified = row["started"] if row["job_status"] == "Running" else retained["dateModified"]
        result.update(finalSize=retained["finalSize"], dateModified=database_date(modified))
        for field in queue_controls.SIGNED_WORKFLOW_METADATA_FIELDS:
            if field in retained:
                result[field] = retained[field]
    if row["history"]:
        history = json.loads(row["history"])
        for field in ("outputPath","workerUid","processOnAgentUid","order","noLongerExistsAfterProcessing",
                      "flags","originalMetadata","finalMetadata","customVariables"):
            result[field] = history[field]
        for field in ("dateModified","holdUntil","creationTime","lastWriteTime"):
            result[field] = database_date(history[field])
    elif cached_detail:
        if row["signed_queue_status"] is not None and row["job_status"] == "Queued":
            result["status"] = row["signed_queue_status"]
        if row["signed_detail_forced"] is not None:
            result["flags"] = row["signed_detail_forced"]
    if signed:
        if awaiting_failure_handler(row):
            result.update(finalSize=0, processingEnded=EPOCH_DATE)
        for field in queue_controls.SIGNED_WORKFLOW_METADATA_FIELDS:
            if result[field] is None:
                result[field] = {}
    result["isForcedProcessing"] = bool(result["flags"] & 1) and (not signed or result["status"] == 0)
    return result


def select_files(con, filters, values, order, limit, *, offset=0, text=None,
                 count=False, identities=False, match=None, input_order=None):
    data = getattr(con, "data", None)
    external = data is not None
    sizes = "original_size" in order or order.startswith("savings")
    if text and not external:
        column, needle = text
        if match:
            con.create_function("file_text_matches", 2, match)
        predicate = f"file_text_matches({column},?)" if match else f"instr(fold_text({column}),?)>0"
        filters = [*filters, predicate]
        values = [*values, needle]
    where = " WHERE " + " AND ".join(filters) if filters else ""
    source = " FROM files" + where
    if input_order:
        source = f" FROM (SELECT *{source} ORDER BY {input_order}) AS input_files"
    tail = source + f" ORDER BY {order}"
    if text and external:
        column, needle = text
        sql = f"SELECT *, {column} AS match_text" + tail
        arguments = file_query(con, sql, values, sizes=sizes, identities=identities)
        rows = []
        matched = 0
        with con.stream(*arguments) as cursor:
            for row in cursor:
                candidate = row["match_text"] or ""
                if not (match(candidate, needle) if match else needle in candidate.casefold()):
                    continue
                matched += 1
                if matched > offset and (limit is None or len(rows) < limit):
                    rows.append(row)
                if not count and limit is not None and len(rows) == limit:
                    break
        total = matched if count else None
    else:
        from server_mysql_runtime import Connection as MySQLConnection

        bound = 2**64 - 1 if isinstance(con, MySQLConnection) else None if external else -1
        arguments = (*values, bound if limit is None else limit, offset)
        query = file_query(con, "SELECT *" + tail + " LIMIT ? OFFSET ?", arguments,
                           sizes=sizes, identities=identities)
        rows = con.execute(*query).fetchall()
        total = None
        if count:
            query = file_query(con, "SELECT COUNT(*) FROM files" + where, values, identities=identities)
            total = con.execute(*query).fetchone()[0]
    if external:
        rows = [complete_file_row(data, dict(row)) for row in rows]
    return rows, total


def queue_path_matches(source, term):
    path = (source or "").replace("\\", "/").casefold()
    if term.startswith(".") and "/" not in term:
        return path.endswith(term)
    return path == term or path.endswith("/" + term)


def list_integer(value):
    if value is None:
        return None
    try:
        return public_statistics.integer(value, "List parameter")
    except ValueError:
        return None


def list_status(raw_status, compact):
    default = 0 if compact else None
    if raw_status is None:
        return default
    name = raw_status.strip().casefold()
    if name in STATUS:
        return STATUS[name]
    code = list_integer(raw_status)
    if code is None:
        return default
    return code if compact or code in STATUS.values() else None


def compact_offset(query):
    page = list_integer(query.get("page")) or 0
    return (page * 500 + 2**31) % 2**32 - 2**31


def list_guid(value):
    if value is None:
        return None
    try:
        return str(guid(value.strip()))
    except ValueError:
        return None


def list_text_case(value):
    if value.isascii():
        return value.upper()
    mapped = []
    for character in value:
        uppercase = character.upper()
        if len(uppercase) != 1:
            uppercase = character.title()
        if len(uppercase) != 1 or (uppercase.isascii() and not character.isascii()):
            uppercase = character
        mapped.append(uppercase)
    return "".join(mapped)


def list_text_matches(source, pattern):
    return pattern in list_text_case(source or "")


def queue_library_group(row):
    library = row["queue_library_id"]
    if library is None and not row["unmanaged_source"] and not row["filedrop"]:
        return -row["queue_priority"], 0
    return -row["library_priority"], library or 0


def order_signed_queue(rows, explicit_sort):
    ranked = sorted((row for row in rows if row["signed_file_order"] > 0),
                    key=itemgetter("signed_file_order"))
    waiting = sorted((row for row in rows if row["signed_file_order"] <= 0), key=queue_library_group)
    for _, members in groupby(waiting, key=queue_library_group):
        group = list(members)
        options = json.loads(group[0]["library_options"] or "{}")
        mode = options.get("processing_order", 0)
        if mode == 1:
            shuffle(group)
        elif mode in (2, 3):
            group.sort(key=lambda row: row["original_size"] or 0, reverse=mode == 3)
        elif mode in (4, 5):
            group.sort(key=lambda row: row["source_creation_ticks"] or 0, reverse=mode == 4)
        elif mode == 6:
            group.sort(key=lambda row: invariant_sort_key(row["source"]))
        ranked.extend(group)
    if explicit_sort in SORT:
        field = ("original_size", "savings", "duration_ticks")[(explicit_sort - 1) // 2]
        ranked.sort(key=lambda row: row[field] or 0, reverse=explicit_sort % 2 == 0)
    return ranked


def native_default_list_order(mysql):
    mode = "CAST(json_extract(library_options,'$.processing_order') AS INTEGER)"
    eligible = f"""EXISTS (SELECT 1 FROM files WHERE stored_status=0 AND
                          disabled_library=0 AND library_outside_schedule=0 AND {mode}<>0)"""
    created = "detection_ticks"
    source_seconds = f"(CAST(source_creation_ticks AS DECIMAL(27,7)) / {TICKS_PER_SECOND})"
    if mysql:
        created = f"FLOOR({created} / {TICKS_PER_SECOND})"
        source_seconds = f"FLOOR({source_seconds})"
    random_key = "CAST(RAND() AS DECIMAL)" if mysql else "RANDOM()"
    return f"""
        CASE WHEN signed_file_order>0 THEN signed_file_order ELSE 1000000000 END ASC,
        library_priority DESC,
        CASE WHEN {eligible} THEN
            CASE {mode}
                WHEN 1 THEN {random_key}
                WHEN 2 THEN original_size
                WHEN 3 THEN -original_size
                WHEN 4 THEN -{source_seconds}
                WHEN 5 THEN {source_seconds}
            END
        END,
        CASE WHEN {eligible} AND {mode}=6 THEN relative END,
        {created} ASC
    """


def native_signed_list_order(status, sort_code, *, mysql):
    def clock(column):
        # The MySQL-family table stores DATETIME values at whole seconds.
        return f"FLOOR(CAST({column} AS DECIMAL(27,7)) / {TICKS_PER_SECOND})" if mysql else column

    modified = clock("modified_ticks")
    tie = ", id ASC" if mysql else ""
    if status == -2:
        return f"{modified} ASC{tie}"
    if status == -3:
        deadline = "FLOOR(ready)" if mysql else "ready"
        return f"{deadline} ASC, {modified} ASC{tie}"
    if status not in (1, 2, 4):
        return None
    started = clock("COALESCE(start_ticks,0)")
    ended = clock("COALESCE(finish_ticks,0)")
    fallback = f"{modified} DESC{tie}" if mysql else "modified_ticks DESC NULLS LAST"
    if status != 2:
        fallback = f"GREATEST({started},{ended}) DESC, {fallback}"
    ordering = {
        1: "original_size ASC",
        2: "original_size DESC",
        3: "CASE WHEN signed_final_size>0 THEN original_size-signed_final_size ELSE 9223372036854775807 END ASC",
        4: "CASE WHEN signed_final_size>0 THEN original_size-signed_final_size ELSE 0 END DESC",
        5: f"{ended}-{started} ASC",
        6: f"{ended}-{started} DESC",
    }.get(sort_code)
    return f"{ordering}, {fallback}" if ordering else fallback


def native_compact_list(con, filters, values, ordering, limit, offset, name, *, status, library, identities, mysql,
                        input_order):
    # The signed page filters on RelativePath. The total reports matches
    # against the stored Name, which includes the path of a manual file.
    relative_filter, name_filter, pattern = [], [], ()
    if name:
        if mysql:
            comparison = f"LIKE (LOWER(CONVERT(? USING utf8mb4)) COLLATE {con.collation}) ESCAPE ?"
            pattern = (f"%{name}%", "\\")
        else:
            comparison = "LIKE LOWER(CAST(? AS TEXT))"
            pattern = (f"%{name}%",)
        relative = "CASE WHEN manual_path_source=1 THEN '' ELSE COALESCE(relative,'') END"
        relative_filter.append(f"LOWER({relative}) {comparison}")
        name_filter.append(f"LOWER(source) {comparison}")
    rows, _ = select_files(con, [*filters, *relative_filter], (*values, *pattern),
                           ordering, limit, offset=offset, identities=identities, input_order=input_order)
    if mysql and status in (-3, -2):
        # The licensed MySQL-family count queries return the fallback total of zero.
        return rows, 0
    if status in (-3, -2):
        # PostgreSQL counts by library eligibility and stored name. The
        # force flag, agent and flow conditions apply only to the page.
        eligibility = "disabled_library=1" if status == -2 else "disabled_library=0 AND hold_active=1"
        filters = ["stored_status=0", eligibility]
        values = ()
        if library:
            filters.append("lower(library_uid)=?")
            values = (library,)
    count = " AND ".join([*filters, *name_filter])
    total, = con.execute(*file_query(con, f"SELECT COUNT(*) FROM files WHERE {count}", (*values, *pattern),
                                     identities=identities)).fetchone()
    return rows, total


def filtered_rows(con, query, *, compact, console=False, loaded_list=False):
    filters, values = [], []
    raw_status = query.get("status")
    external_signed = not console and getattr(con, "data", None) is not None
    if console:
        status = status_value(raw_status) if raw_status else None
    else:
        status = list_status(raw_status, compact)
    external_default = external_signed and status is None
    if external_default:
        filters.append("(forced=1 OR (disabled_library=0 AND library_outside_schedule=0))")
    elif status is not None:
        filters.append("status=?" if console else f"({SIGNED_LIST_STATUS})=?")
        values.append(status)
    read_guid = optional_guid if console else list_guid
    agent, library, flow = (read_guid(query.get(key)) for key in ("agent", "library", "flow"))
    for identifier, column in ((agent, "agent_uid"), (library, "library_uid"), (flow, "flow_uid")):
        if identifier:
            filters.append(f"lower({column})=?")
            values.append(identifier)
    tag = read_guid(query.get("tag"))
    if tag:
        filters.append("EXISTS(SELECT 1 FROM file_tags WHERE job=files.id AND uid=?)")
        values.append(tag)
    if console and query.get("flowname"):
        filters.append("flow_name=?")
        values.append(query["flowname"])
    name = query.get("filter", "").strip()
    if console:
        pattern = name.casefold().replace("\\", "/").removeprefix("./")
        match = queue_path_matches
    else:
        pattern = list_text_case(name)
        match = list_text_matches
    text = ("source", pattern) if pattern else None
    if compact:
        limit = 500
        offset = max(0, compact_offset(query))
    else:
        if console:
            top = number(query.get("top", "0"), "top")
            offset = number(query.get("skip", "0"), "skip")
        else:
            top = max(0, list_integer(query.get("top")) or 0)
            offset = max(0, list_integer(query.get("skip")) or 0)
        limit = top if top or offset else None
    raw_sort = query.get("sortby", "0")
    sort_names = ("size", "sizedesc", "savings", "savingsdesc", "time", "timedesc")
    sort_code = next((i for i, name in enumerate(sort_names,1) if name == raw_sort.casefold()), None)
    if sort_code is None:
        sort_code = number(raw_sort, "sort order", maximum=6) if console else list_integer(raw_sort)
    sort = SORT.get(sort_code)
    count = compact and any((text, agent, library, flow))
    if not console and status == 0:
        if len(filters) > 1:
            selection = " AND ".join(filters[1:])
            filters = [filters[0], f"(forced=1 OR ({selection}))"]
        rows, _ = select_files(con, filters, values, "seq ASC", None, identities=bool(agent))
        if text:
            rows = [row for row in rows if row["forced"] or list_text_matches(row["source"], pattern)]
        ordered = order_signed_queue(rows, sort_code)
        end = None if limit is None else offset + limit
        return ordered[offset:end], len(rows) if count else None
    if status == 2:
        ordering = "detected ASC, seq ASC"
    elif status in (1, 4):
        ordering = "latest_processing_ticks DESC, modified_ticks IS NULL, modified_ticks DESC, seq DESC"
    elif not sort and status == 0:
        ordering = "forced DESC, queue_order ASC, queue_priority DESC, seq ASC"
    elif not console and status in (None, -2):
        ordering = "seq ASC"
    else:
        ordering = "seq DESC"
    if loaded_list and status is None:
        loaded = "signed_loaded_list_file(id)"
        created = (f"CASE WHEN {loaded} THEN unixepoch(substr(detected,1,19)) * {TICKS_PER_SECOND} "
                   "ELSE detection_ticks END")
        rank = f"CASE WHEN {loaded} THEN signed_search_rank(id) ELSE seq END"
        ordering = f"{created} ASC, {loaded} DESC, {rank} ASC, seq ASC"
    if sort:
        ordering = f"{sort}, {ordering}"
    input_order = None
    if external_signed:
        from server_mysql_runtime import Connection as MySQLConnection

        mysql = isinstance(con, MySQLConnection)
        if external_default:
            ordering = native_default_list_order(mysql)
        native_order = native_signed_list_order(status, sort_code, mysql=mysql)
        if native_order:
            ordering = native_order
            # PostgreSQL uses the heap as input to its own sort, including
            # bounded sorts that can reorder rows whose keys compare equal.
            if not mysql:
                input_order = "heap_position"
        native_count = (name and status in (-3, -2, 1, 2, 4)) or (not mysql and status in (-3, -2))
        if compact and count and native_count:
            return native_compact_list(con, filters, values, ordering, limit, offset, name,
                                       status=status, library=library, identities=bool(agent), mysql=mysql,
                                       input_order=input_order)
    return select_files(con, filters, values, ordering, limit, offset=offset, text=text,
                        count=count, identities=bool(agent), match=match, input_order=input_order)


def signed_status_counts(con):
    grouped = con.execute(*file_query(con, f"""
        SELECT 0 AS queue_group,signed_stored_status,COUNT(*) AS tally,MIN(seq) AS first_seen FROM files
        WHERE external_queued_claim=0 AND (signed_stored_status>0 OR signed_status IS NULL) GROUP BY signed_stored_status
        UNION ALL
        SELECT 1,({SIGNED_LIST_STATUS}),COUNT(*),MIN(seq) FROM files
        WHERE ({SIGNED_LIST_STATUS})<=0 GROUP BY ({SIGNED_LIST_STATUS})
        ORDER BY queue_group,first_seen
    """, identity_only=True))
    stored, queue = [], {}
    for is_queue, status, count, _ in grouped:
        if is_queue:
            queue[status] = count
        else:
            stored.append({"Status": status, "Count": count})
    return stored + [{"Status": status, "Count": queue.get(status, 0)}
                     for status in (-2, -1, -3, 0) if status != -1 or status in queue]


def search_date_value(text):
    if not isinstance(text, str):
        raise ValueError("Expected an ISO 8601 date")
    parsed = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


SIGNED_SEARCH_QUEUE_FILTERS = {
    -3: "hold_active=1",
    -2: "COALESCE(watched_library_enabled,0)=0",
    # The pinned Search endpoint excludes libraries with closed schedule slots for -1.
    -1: "library_outside_schedule=0",
}


def search_paths(con, data, filters, values):
    # Resolve the same published, retained and imported fields returned to the
    # caller. Pending files without any output or owned upload need no lookup.
    clause = " AND ".join(["""(history IS NOT NULL OR signed_status_metadata IS NOT NULL
                 OR previous_drop_output IS NOT NULL OR drop_owner IS NOT NULL
                 OR job_status IN ('Complete','Failed','Cancelled'))""", *filters])
    rows = query_files(con, f"""SELECT id,source,history,signed_status_metadata,drop_owner,
             previous_drop_output,job_status,active_status,started,agent,original_cancel_source,
             original_cancel_output,delivered_path,live_output_facts,retained_source_output,reported_missing_path,
             delivery_generation,result FROM files WHERE {clause}""", values).fetchall()
    sources, outputs = {}, {}
    for row in rows:
        name = reported_source_path(con, row, data)
        if name != row["source"]:
            sources[row["id"]] = name
        if output := signed_output_path(con, row, data):
            outputs[row["id"]] = output
    return sources, outputs


@contextmanager
def search_path_predicate(con, data, path, filters, values):
    from server_mysql_runtime import Connection as MySQLConnection

    sources, outputs = search_paths(con, data, filters, values)
    needle = invariant_lower(path)
    if getattr(con, "data", None) is not None:
        lookup = "(?::jsonb ->> id)"
        comparison = "LIKE ?"
        pattern = (f"%{needle}%",)
        if isinstance(con, MySQLConnection):
            collation = con.collation
            key = f"CONCAT('$.',JSON_QUOTE(id) COLLATE {collation})"
            lookup = f"(CONVERT(JSON_UNQUOTE(JSON_EXTRACT(?,{key})) USING utf8mb4) COLLATE {collation})"
            comparison = f"LIKE (CONVERT(? USING utf8mb4) COLLATE {collation}) ESCAPE ?"
            pattern = (*pattern, "\\")
        yield (f"(lower(COALESCE({lookup},source)) {comparison} OR lower({lookup}) {comparison})",
               (json.dumps(sources), *pattern, json.dumps(outputs), *pattern))
        return

    def matches(job, source):
        return culture_contains(sources.get(job, source), needle) or culture_contains(outputs.get(job), needle)

    con.create_function("signed_search_path_matches", 2, matches)
    try:
        yield "signed_search_path_matches(id,source)", ()
    finally:
        con.create_function("signed_search_path_matches", 2, None)


@contextmanager
def search_path_snapshot(con):
    from server_mysql_runtime import Connection as MySQLConnection

    with con:
        if isinstance(con, MySQLConnection):
            con.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            con.execute("START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY")
        elif getattr(con, "data", None) is not None:
            con.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        else:
            con.execute("BEGIN")
        yield


def oracle_savings_rows(con, filters, values, limit):
    # MySQL chooses its LIMIT strategy from the declared sort record width.
    # Preserve the native file layout here and use Noctiflux rows for the reply.
    charset = "CHARACTER SET utf8mb3"
    path, uid, label = (f"VARCHAR({length}) {charset}" for length in (1024, 36, 100))
    metadata = f"TEXT {charset}"
    compact_id = "CHAR_LENGTH(matched_files.id)=32"
    dashed_id = """CASE WHEN CHAR_LENGTH(matched_files.id)=32 THEN
        CONCAT_WS('-', SUBSTRING(matched_files.id,1,8), SUBSTRING(matched_files.id,9,4),
            SUBSTRING(matched_files.id,13,4), SUBSTRING(matched_files.id,17,4),
            SUBSTRING(matched_files.id,21,12))
        ELSE matched_files.id END"""
    columns = (
        ("id", uid, dashed_id),
        # Account for JSON_TABLE's five-byte null bitmap in both the maximum
        # row width and the packed payload. The full source stays in files.
        ("source_name", "VARBINARY(3067)",
         "REPEAT('x',GREATEST(OCTET_LENGTH(CONVERT(COALESCE(source,'') USING utf8mb3))-5,0))"),
        ("relative_name", path, "CASE WHEN manual_path_source=1 THEN '' ELSE COALESCE(relative,'') END"),
        ("output_name", path, "COALESCE(json_extract(history,'$.outputPath'),delivered_path,'')"),
        ("failure", f"VARCHAR(512) {charset}", "COALESCE(failure_reason,'')"),
        ("library_key", uid, "COALESCE(library_uid,'')"),
        ("flow_key", uid, "COALESCE(flow_uid,'')"),
        ("agent_key", uid, "COALESCE(agent_uid,'')"),
        ("worker_key", uid, "COALESCE(json_extract(history,'$.workerUid'),'')"),
        ("target_key", uid, "COALESCE(target,'')"),
        ("library_label", label, "COALESCE(library_name,'')"),
        ("flow_label", label, "COALESCE(flow_name,'')"),
        ("agent_label", label, "COALESCE(agent,'')"),
        ("source_metadata", metadata, "COALESCE(json_extract(history,'$.originalMetadata'),"
         "json_extract(signed_workflow_metadata,'$.originalMetadata'),'')"),
        ("output_metadata", metadata, "COALESCE(json_extract(history,'$.finalMetadata'),"
         "json_extract(signed_workflow_metadata,'$.finalMetadata'),'')"),
        ("executed_nodes", metadata, "''"),
        ("variables", metadata, "COALESCE(json_extract(history,'$.customVariables'),custom_variables,'')"),
        ("additional", metadata, "COALESCE(json_extract(history,'$.additional'),traits,'')"),
        ("tags", metadata, "''"),
        ("file_status", "INT", "signed_stored_status"),
        ("file_flags", "INT", "COALESCE(forced,0)"),
        ("file_order", "INT", "COALESCE(signed_file_order,0)"),
        ("folder", "TINYINT", "folder_source"),
        ("compact_id", "TINYINT", compact_id),
        ("detected_at", "DATETIME", "COALESCE(detected,'1970-01-01 00:00:00')"),
        ("changed_at", "DATETIME", "COALESCE(finished,started,detected,'1970-01-01 00:00:00')"),
        ("created_at", "DATETIME", "COALESCE(json_extract(history,'$.creationTime'),detected,'1970-01-01 00:00:00')"),
        ("modified_at", "DATETIME", "COALESCE(json_extract(history,'$.lastWriteTime'),detected,'1970-01-01 00:00:00')"),
        ("hold_until", "DATETIME", "'1970-01-01 00:00:00'"),
        ("started_at", "DATETIME", "COALESCE(started,'1970-01-01 00:00:00')"),
        ("finished_at", "DATETIME", "COALESCE(finished,'1970-01-01 00:00:00')"),
        ("input_size", "BIGINT", "COALESCE(original_size,0)"),
        ("output_size", "BIGINT", "COALESCE(signed_final_size,0)"),
    )
    fields = ", ".join(f"{name} {kind} PATH '$.{name}'" for name, kind, _ in columns)
    payload = ", ".join(f"'{name}', {value}" for name, _, value in columns)
    where = " AND ".join(filters)
    bindings = tuple(values)
    catalog_limit = "LIMIT 18446744073709551615"
    result_limit = ""
    if limit is not None:
        result_limit = "LIMIT ?"
        buffer_size, = con.execute("SELECT @@session.sort_buffer_size").fetchone()
        # MySQL's fixed sort record is 405,615 bytes plus one row pointer.
        # Only a buffer with room beyond the requested rows can use the
        # catalog estimate to choose a top-results priority queue.
        available = buffer_size // (405_615 + 8)
        if available > limit + 1:
            catalog_rows, = con.execute("""SELECT COUNT(*) FROM (
                SELECT 1 FROM jobs j WHERE NOT EXISTS (
                    SELECT 1 FROM replaced_library_jobs old WHERE old.job=j.id
                ) LIMIT ?
            ) AS admitted""", (available,)).fetchone()
            if catalog_rows == 0:
                return []
            if catalog_rows < available:
                # At most one projected record per admitted job. This bound
                # corrects the estimate from the joined projections in small catalogs.
                catalog_limit = "LIMIT ?"
                bindings += (catalog_rows,)
        bindings += (limit,)
    statements = file_query(con, f"""
        , matched_files AS (
            SELECT * FROM files WHERE {where} ORDER BY id LIMIT 18446744073709551615
        ),
        projected AS (
            SELECT shaped.* FROM matched_files
            JOIN JSON_TABLE(JSON_OBJECT({payload}), '$' COLUMNS ({fields})) AS shaped
            {catalog_limit}
        )
        SELECT /*+ NO_MERGE(projected) */ * FROM projected
        ORDER BY COALESCE(input_size-output_size,0) DESC {result_limit}
        """, bindings, sizes=True)
    with con.stream(*statements) as cursor:
        order = [row["id"].replace("-", "") if row["compact_id"] else row["id"] for row in cursor]
    if not order:
        return []
    records = file_query(con, f"""
        SELECT files.* FROM
            JSON_TABLE(?, '$[*]' COLUMNS (file_id CHAR(36) PATH '$', position FOR ORDINALITY)) AS matched
            JOIN files ON files.id=matched.file_id COLLATE {con.collation}
        ORDER BY matched.position
        """, (json.dumps(order),))
    return [complete_file_row(con.data, dict(row)) for row in con.execute(*records).fetchall()]


def search(con, model, *, signed=False, cached_order=False, data=None):
    filters, values = [], []
    if signed:
        for key, column, operator in (("fromdate", "source_creation_ticks", ">="), ("todate", "source_creation_ticks", "<="),
                                      ("finishedprocessingfrom", "finish_ticks", ">="), ("finishedprocessingto", "finish_ticks", "<=")):
            bound = model.get(key)
            if bound is not None:
                ticks, year = bound
                if key == "todate" and year <= 2000:
                    continue
                filters.append(f"COALESCE({column},0){operator}?")
                values.append(ticks)
    else:
        for key, column, operator in (("fromdate", "queued", ">="), ("todate", "queued", "<="),
                                      ("finishedprocessingfrom", "finished", ">="), ("finishedprocessingto", "finished", "<=")):
            if model.get(key) and model[key] != MIN_DATE:
                filters.append(f"unixepoch({column}){operator}?")
                values.append(search_date_value(model[key]).timestamp())
    path = model.get("path")
    if path and not isinstance(path, str):
        raise ValueError("Expected file path")
    if identifier := optional_guid(model.get("library")):
        filters.append("lower(library_uid)=?")
        values.append(identifier)
    status = model.get("status")
    if status is not None:
        status = status_value(status)
        queue_filter = SIGNED_SEARCH_QUEUE_FILTERS.get(status) if signed else None
        if queue_filter is not None:
            filters.extend(("signed_stored_status<=0", queue_filter))
        else:
            filters.append("signed_stored_status=?" if signed else "status=?")
            values.append(status)
    raw_order = model.get("orderby") or 0
    order = 1 if isinstance(raw_order, str) and raw_order.casefold() == "savings" else number(raw_order, "search order", maximum=1)
    database_order = signed and getattr(con, "data", None) is not None
    ordering = "seq DESC"
    if cached_order:
        ordering = "signed_search_rank(id), seq DESC"
    elif database_order:
        ordering = "detection_ticks IS NULL, detection_ticks DESC"
    if order and (not signed or status == STATUS["processed"]):
        savings = "original_size-signed_final_size" if signed else "savings"
        ordering = f"{savings} DESC" if database_order else f"{savings} DESC, {ordering}"
    limit = number(model.get("limit", 0), "limit") or (None if signed else 500)
    input_order = None
    oracle_savings = False
    if database_order:
        from server_database import PostgresConnection
        from server_mysql_runtime import Connection as MySQLConnection

        if isinstance(con, PostgresConnection):
            input_order = "heap_position"
        oracle_savings = (order and status == STATUS["processed"]
                          and isinstance(con, MySQLConnection)
                          and "mariadb" not in con.connection.get_server_info().casefold())
    if signed and path:
        if database_order and "\0" in path:
            return []
        with search_path_predicate(con, data, path, filters, values) as (predicate, bindings):
            path_filters, path_values = [*filters, predicate], [*values, *bindings]
            if oracle_savings:
                return oracle_savings_rows(con, path_filters, path_values, limit)
            rows, _ = select_files(con, path_filters, path_values, ordering, limit,
                                   input_order=input_order)
    elif oracle_savings:
        with search_path_snapshot(con):
            return oracle_savings_rows(con, filters, values, limit)
    else:
        text = ("source", path.casefold()) if path else None
        rows, _ = select_files(con, filters, values, ordering, limit, text=text, input_order=input_order)
    return rows


def console_queue(con, data, query, *, can_filter):
    prepare_queries(con, data)
    counts = dict(query_files(con, "SELECT status, COUNT(*) FROM files GROUP BY status"))
    library_names = {}
    agent_names = {}
    flow_names = {}
    if can_filter:
        library_names = dict(con.execute("""SELECT uid, MAX(name) FROM report_library
            WHERE uid IS NOT NULL AND name IS NOT NULL GROUP BY uid"""))
        library_names.update((uid, name) for uid, name in con.execute(
            "SELECT json_extract(options,'$.library_uid'),name FROM libraries") if uid)
        library_names[libraries.MANUAL_LIBRARY_UID] = "Manually added"
        for uid, configured, observed in agents.roster(con):
            agent_names[uid] = configured.get("name") or observed.get("name") or (
                LOCAL_AGENT if uid == agents.local_uid() else uid)
        flow_names = {name: name for name, in con.execute("""SELECT name FROM flows UNION
            SELECT DISTINCT flow FROM jobs WHERE flow IS NOT NULL AND flow<>''""")}

    def choices(names):
        return [{"uid": uid, "name": name} for uid, name in sorted(
            names.items(), key=lambda item: (item[1].casefold(), item[0]))]

    status = query.get("status", "0")
    if can_filter and query.get("advanced") == "1":
        model = {"path": query.get("path"), "library": query.get("library"),
                 "fromdate": query.get("fromdate"), "todate": query.get("todate"),
                 "limit": number(query.get("limit", "1000"), "limit", minimum=1)}
        if status != "":
            model["status"] = status
        if model["fromdate"] and model["todate"] and search_date_value(model["fromdate"]) > search_date_value(model["todate"]):
            raise ValueError("Choose an end date on or after the start date")
        rows = search(con, model)
    else:
        keys = ("filter", "library", "sortby", "agent", "flowname")
        scoped = {key: query[key] for key in keys if key in query} if can_filter else {}
        scoped["status"] = status or "0"
        rows, _ = filtered_rows(con, scoped, compact=False, console=True)
    return {"rows": [{"id": row["id"], "status": row["status"]} for row in rows],
            "counts": counts, "libraries": choices(library_names), "agents": choices(agent_names),
            "flows": choices(flow_names)}


def log_text(con, key, source, lines, *, final_newline=False, after_event=None):
    archived = native_job_logs.text(con,key,source) if after_event is None else None
    if archived is not None:
        return "\n".join(archived.splitlines()[-lines:]) if lines else archived
    if source == "runner":
        sources = ("runner", "legacy")
    else:
        sources = ("server", "legacy")
    condition = "" if after_event is None else "AND rowid>?"
    arguments = (key, *sources) if after_event is None else (key, *sources, after_event)
    rows = con.execute(f"""SELECT stamp,message,message_bytes FROM events WHERE job=? AND source IN (?,?)
                           {condition} ORDER BY rowid DESC""", arguments).fetchall()
    output = "\n".join(f"[{stamp}] {job_events.log_message(text, exact)}" for stamp, text, exact in reversed(rows))
    if final_newline and output and not output.endswith("\n"):
        output += "\n"
    return "\n".join(output.splitlines()[-lines:]) if lines else output


def send_download(handler, content, disposition, test):
    from agent_fileserver import file_chunks

    if test:
        return handler.reply(b"")
    size = os.fstat(content.fileno()).st_size
    handler.send_response(200)
    handler.send_header("Content-Type", "application/octet-stream")
    handler.send_header("Content-Length", str(size))
    handler.send_header("Content-Disposition", disposition)
    handler.end_headers()
    try:
        for chunk in file_chunks(content, size):
            handler.wfile.write(chunk)
    except OSError:
        handler.close_connection = True


def open_live_original(con, row, stack, *, incomplete=False):
    if (row["job_status"] != "Complete" and not incomplete) or row["folder_source"]:
        raise FileNotFoundError
    saved = con.execute("SELECT path, relative FROM job_sources WHERE job=?", (row["id"],)).fetchone()
    if not saved or not saved[1] or (row["source"], row["relative"]) != tuple(saved):
        raise FileNotFoundError
    source = Path(saved[0])
    parts = native_files.relative_parts(saved[1])
    if not source.is_absolute() or source.parts[-len(parts):] != tuple(parts):
        raise FileNotFoundError
    facts = libraries.job_provenance(con, row["id"])
    if facts is None:
        parent = stack.enter_context(library_inputs.parent_directory(source.parent))
    else:
        root = Path(facts["root"])
        identities = facts.get("directories") or ()
        if (not root.is_absolute() or source != root.joinpath(*parts)
                or saved[1] != facts["relative"] or len(identities) != len(parts)):
            raise FileNotFoundError
        base = stack.enter_context(library_inputs.parent_directory(root))
        parent = native_files.verified_source_directories(base, parts[:-1], identities, stack)[-1]
    return stack.enter_context(library_inputs.open_file(parent, parts[-1])), parts[-1]


def live_output_location(con, row, data):
    key = row["id"]
    published = row["delivered_path"]
    if published and published != row["source"]:
        raw = row["live_output_facts"]
        if raw:
            facts = json.loads(raw)
            if facts.get("download_from_snapshot") is True:
                return None
            return published, facts
        attempt = row["report_attempt"]
        proof = libraries.capture_live_output(con, key, published, data.resolve() / key / "output")
        if proof is None:
            recovered = libraries.recover_selected_output(con, key, published, attempt)
            if recovered is None:
                return None
            published, proof = recovered
        if proof is not None:
            with con:
                con.execute("BEGIN IMMEDIATE")
                con.execute("""INSERT OR IGNORE INTO library_live_outputs(job,path,facts)
                    SELECT j.id, lp.path, ? FROM jobs j JOIN library_output_paths lp ON lp.job=j.id
                    LEFT JOIN report_jobs r ON r.job=j.id
                    WHERE j.id=? AND lp.path=? AND j.status='Complete' AND COALESCE(r.attempt,0)=?""",
                    (json.dumps(proof), key, published, attempt))
        return published, proof
    elif not published:
        delivered = libraries.delivered_location(data, key, row["delivery_generation"])
        if delivered:
            return delivered, None
    elif published == row["source"]:
        return published, None
    return None


def open_live_output(con, row, path, facts, stack):
    mapped = facts is not None and facts.get("mapped") is True
    integrated_path = facts.get("integrated_path") if facts is not None else None
    if mapped or integrated_path or (facts is not None and facts.get("explicit_path") is True):
        root = Path(facts["root"])
        parts = native_files.relative_parts(facts["relative"])
        published = Path(integrated_path) if integrated_path else root.joinpath(*parts)
        if not root.is_absolute() or not published.is_absolute() or published != Path(path):
            raise FileNotFoundError
    else:
        root, parts = libraries.published_output_scope(con, row["id"], path, delivery_only=facts is None)
    base = stack.enter_context(library_inputs.parent_directory(root))
    if facts is not None:
        identities = facts["directories"]
        if (root != Path(facts["root"]) or tuple(parts) != tuple(native_files.relative_parts(facts["relative"]))
                or not 1 <= len(identities) <= len(parts) or (not mapped and len(identities) != len(parts))):
            raise FileNotFoundError
        pinned = len(identities) - 1
        parent = native_files.verified_source_directories(base, parts[:pinned], identities, stack)[-1]
        for name in parts[pinned:-1]:
            parent = library_inputs.open_child(parent, name, stack)
    else:
        parent = base
        for name in parts[:-1]:
            parent = library_inputs.open_child(parent, name, stack)
    signature = (facts.get("verified_result_signature") or facts.get("cleanup_failure_signature")) if facts else None
    return stack.enter_context(library_inputs.open_file(parent, parts[-1], signature)), parts[-1]


def download_live_result(handler, con, row, path, facts, test, *, incomplete=False):
    from agent_fileserver import attachment_disposition

    with ExitStack() as stack:
        if path and path != row["source"]:
            try:
                content, name = open_live_output(con, row, path, facts, stack)
            except (OSError, ValueError):
                pass
            else:
                return send_download(handler, content, attachment_disposition(name), test)
        try:
            content, name = open_live_original(con, row, stack, incomplete=incomplete)
        except (OSError, ValueError) as error:
            if isinstance(error, PermissionError) and libraries.deferred_source_access(con, row["id"]):
                return handler.reply({"error": "Could not read the library file."}, code=500)
            return handler.reply({"error": "File not found."}, code=404)
        return send_download(handler, content, attachment_disposition(name), test)


def download(handler, con, row, data, test):
    if row["history"]:
        return handler.reply({"error": "File not found."}, code=404)
    if row["reported_missing_path"]:
        path = row["reported_missing_path"]
        raw = row["live_output_facts"] if row["delivered_path"] == path else None
        return download_live_result(handler, con, row, path if raw else None, json.loads(raw) if raw else None,
                                    test, incomplete=row["job_status"] == "Failed")
    if row["drop_owner"] and row["job_status"] == "Complete" and row["delivered_path"]:
        try:
            upload = drop_retention.owned_upload(con, data, row["id"])
            selected = (upload.open_source()
                        if upload and row["delivered_path"] == str(upload.path) else None)
        except (OSError, ValueError):
            return handler.reply({"error": "File not found."}, code=404)
        if selected is not None:
            from agent_fileserver import attachment_disposition

            with selected:
                return send_download(handler, selected, attachment_disposition(upload.storage.name), test)
    if row["job_status"] == "Failed" and row["delivered_path"] and row["live_output_facts"]:
        facts = json.loads(row["live_output_facts"])
        if facts.get("verified_result_signature") or facts.get("cleanup_failure_signature"):
            return download_live_result(handler, con, row, row["delivered_path"], facts, test)
    if row["job_status"] == "Complete" and (live := live_output_location(con, row, data)):
        live_path, facts = live
        if not row["folder_source"] or live_path != row["source"]:
            return download_live_result(handler, con, row, live_path, facts, test)
    if downloads_watched_source(row):
        return download_live_result(handler, con, row, None, None, test, incomplete=True)
    key = row["id"]
    published = (row["result"] or None) if row["job_status"] == "Complete" else row["previous_drop_output"]
    if row["drop_owner"] and published is not None:
        try:
            content, filename = drop_retention.open_retained_output(con, data, row["drop_owner"], key, published)
        except (OSError, ValueError):
            pass
        else:
            from agent_fileserver import attachment_disposition

            with content:
                return send_download(handler, content, attachment_disposition(filename), test)
    if row["folder_source"]:
        if row["job_status"] != "Complete":
            return handler.reply({"error": "File not found."}, code=404)
        files = ("output",)
    else:
        files = ("output", "input") if row["job_status"] == "Complete" else ("input",)
    try:
        with library_inputs.parent_directory(data.resolve() / key) as directory:
            for name in files:
                try:
                    with library_inputs.open_file(directory, name) as content:
                        if row["folder_source"]:
                            # The transport's copy of a directory is an internal snapshot.
                            # Completed folder flows may also produce a real file.
                            from library_output import same_bytes

                            if row["result"] == Path(row["relative"]).name:
                                try:
                                    with library_inputs.open_file(directory, "input") as snapshot:
                                        if same_bytes(snapshot, content):
                                            break
                                    content.seek(0)
                                except FileNotFoundError:
                                    pass
                        label = row["result"] if name == "output" and row["result"] else Path(row["relative"]).name
                        disposition = "attachment; filename*=UTF-8''" + quote(label, safe="")
                        return send_download(handler, content, disposition, test)
                except FileNotFoundError:
                    continue
    except (FileNotFoundError, NotADirectoryError):
        pass
    return handler.reply({"error": "File not found."}, code=404)


def boolean(value):
    if isinstance(value, str) and value.casefold() in ("true","false"):
        return value.casefold() == "true"
    raise ValueError("Expected true or false")


def signed_log_lines(value):
    digits = value.strip().removeprefix("+")
    if not re.fullmatch(r"[0-9]+", digits):
        return 0
    digits = digits.lstrip("0") or "0"
    if len(digits) > 10:
        return 0
    count = int(digits)
    return count if count <= 2**31 - 1 else 0


def missing_retry_logs(con, key):
    """Capture the previous attempt's visible logs before missing-source retirement."""
    if not con.execute("SELECT 1 FROM report_previous_job_times WHERE job=? AND finished IS NOT NULL",
                       (key,)).fetchone():
        return {}
    boundary = native_job_logs.runner_boundary(con, key)
    runner = log_text(con, key, "runner", 0, final_newline=True, after_event=boundary)
    runner = job_events.project_signed_runner_log(con, key, boundary, runner)
    logs = {"runner": runner, "server": log_text(con, key, "server", 0, final_newline=True)}
    plain = job_events.signed_polling_log(con, key, boundary)
    if plain is not None:
        plain = job_events.project_recovered_runner_log(con, key, plain, polling=True)
    if plain is not None and plain != runner:
        logs["runner-plain"] = plain
    if boundary is None:
        logs["runner-html"] = native_job_logs.text(con, key, "runner-html")
    return logs


def signed_job_log(handler, con, data, key, action, query):
    record = con.execute("SELECT status FROM jobs WHERE id=?", (key,)).fetchone()
    source = "server" if action == "server-log" else "runner"
    boundary = native_job_logs.runner_boundary(con, key) if record and source == "runner" else None
    plain_request = action == "log/download" or (action == "log" and query.get("html", "").strip().casefold() == "false")
    if record:
        content = job_events.signed_polling_log(con, key, boundary) if plain_request else None
        if content is None:
            content = log_text(con, key, source, 0, final_newline=True, after_event=boundary)
            if source == "runner":
                if record[0] == "Running":
                    pass
                elif plain_request:
                    content = job_events.project_recovered_runner_log(con, key, content)
                else:
                    content = job_events.project_signed_runner_log(con, key, boundary, content)
        else:
            content = job_events.project_recovered_runner_log(con, key, content, polling=True)
    else:
        content = native_job_logs.text(con, key, "retired-runner-plain") if plain_request else None
        if content is None:
            content = native_job_logs.text(con, key, "retired-" + source) or ""
    if action == "log/download":
        filename = f"{UUID(key)}.log"
        return handler.reply(content.encode(), kind="application/octet-stream",
                             headers={"Content-Disposition": f"attachment; filename={filename}; filename*=UTF-8''{filename}"})
    if action == "log" and query.get("html", "").strip().casefold() != "false":
        lines = signed_log_lines(query.get("lines", ""))
        archived_html = (None if boundary is not None else
                         native_job_logs.text(con, key, "runner-html" if record else "retired-runner-html"))
        if archived_html is not None:
            content = native_job_logs.html_prefix(archived_html, lines)
        else:
            completed = bool(lines and record and record[0] in ("Complete", "Failed", "Cancelled") and
                             (boundary is not None or not con.execute(
                                 "SELECT 1 FROM native_job_logs WHERE job=? AND kind='runner'", (key,)).fetchone()))
            content = native_job_logs.render_html(content, lines, completed=completed)
    return text_result(handler, content)


def text_result(handler, content, *, code=200):
    if "application/json" in handler.headers.get("Accept", ""):
        return handler.reply(content, code=code)
    return handler.reply(content.encode(), kind="text/plain; charset=utf-8", code=code)


def object_uid(value, label):
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError(f"Expected a {label} reference")
    fields = {key.casefold(): item for key, item in value.items()}
    return optional_guid(fields.get("uid"))


def selected_flow(con, identifier, *, missing_ok=False):
    from public_workflows import flow_catalog, find_flow, Missing
    if con.execute("SELECT 1 FROM formulas WHERE uid=?", (identifier,)).fetchone():
        return server_formulas.snapshot(con, identifier)
    try:
        key, _ = find_flow(flow_catalog(con), identifier)
    except Missing:
        if missing_ok:
            return None
        raise ValueError("Flow not found") from None
    return graph.snapshot(con, key)


def current_library_flow(con, key):
    row = con.execute("""
        SELECT l.flow_id,l.options FROM library_queue q JOIN libraries l ON l.id=q.library_id WHERE q.job_id=?
    """, (key,)).fetchone()
    if not row:
        return None
    return libraries.processing_plan(con,row[0],json.loads(row[1]))


def manual_target(con, value):
    target = optional_guid(value)
    if target:
        agents.require_registered(con, target)
    return target


def update_options(con, key, state, action, model, replacement, target, *, keep_rank=False, preserve_force=False):
    native_job_history.require_live(con,key)
    custom = model.get("customvariables")
    raw_mode = model.get("mode", 0)
    mode = {"original":0, "merge":1, "replace":2}.get(str(raw_mode).casefold(), raw_mode)
    mode = number(mode, "custom variable mode", maximum=2)
    bottom = model.get("bottomofqueue", False)
    if type(bottom) is not bool:
        raise ValueError("Expected BottomOfQueue to be boolean")
    if custom is not None and not isinstance(custom, dict):
        raise ValueError("Expected custom variables to be an object")
    if mode == 2 or (mode == 1 and custom):
        old = con.execute("SELECT config FROM job_run_variables WHERE job=?", (key,)).fetchone()
        variables = json.loads(old[0]) if mode == 1 and old else {}
        variables.update(custom or {})
        con.execute("""INSERT INTO job_run_variables VALUES(?,?)
            ON CONFLICT(job) DO UPDATE SET config=excluded.config""", (key, json.dumps(variables,allow_nan=False)))
    if action == "reprocess":
        old_target, old_rank, old_forced = con.execute("""SELECT h.target,c.queue_order,c.forced FROM jobs j
            LEFT JOIN reprocess_queue h ON h.job=j.id LEFT JOIN job_controls c ON c.job=j.id
            WHERE j.id=?""", (key,)).fetchone()
        if target is None:
            target = old_target
        if state == "Queued":
            con.execute("DELETE FROM reprocess_queue WHERE job=?", (key,))
            con.execute("""UPDATE job_controls SET status_override=NULL,signed_queue_status=NULL,stop=0
                           WHERE job=?""", (key,))
        else:
            queue_controls.apply(con, key, "retry")
            if preserve_force and old_forced:
                queue_controls.force_processing(con, key)
            if keep_rank and old_rank is not None and old_rank < 0:
                con.execute("UPDATE job_controls SET queue_order=? WHERE job=?", (old_rank, key))
            elif bottom:
                queue_controls.move_to_bottom(con, key)
        queue_controls.mark_library_reprocess(con, key)
        libraries.reset_delivery(con, key)
        if replacement is None:
            replacement = current_library_flow(con, key)
    if replacement:
        plan = json.loads(replacement[1])
        if isinstance(plan, dict) and plan.get("blueprint", {}).get("Type") == 0:
            plan["libraryFlowExplicit"] = model.get("flow") is not None
            replacement = replacement[0], json.dumps(plan)
        con.execute("UPDATE jobs SET flow=?,steps=? WHERE id=?", (*replacement,key))
    if target:
        con.execute("""INSERT INTO reprocess_queue(job,ready,target) VALUES(?,0,?)
            ON CONFLICT(job) DO UPDATE SET target=excluded.target""", (key,target))


def perform_action(con, ip, action, model, *, actor="Signed API", actor_type="api", signed_data=None, signed=False,
                   abort_fallback=None, rank_cache=None):
    requested = identifiers(model, preserve_duplicates=action == "toggle-force" or rank_cache is not None)
    keys = list(dict.fromkeys(requested)) if rank_cache is not None else requested
    external_signed = signed and getattr(con, "data", None) is not None
    stopping = set()
    with con:
        con.execute("BEGIN IMMEDIATE")
        existing = [(key, con.execute("SELECT status FROM jobs WHERE id=?", (key,)).fetchone())
                    for key in keys if not libraries.is_replaced(con, key)]
        target = replacement = None
        if action in ("reprocess", "set-process-options"):
            if (agent_reference := model.get("agent")) is not None:
                target = object_uid(agent_reference, "Agent")
                if target not in agents.registered_ids(con):
                    return
            if (flow_reference := model.get("flow")) is not None:
                flow = object_uid(flow_reference, "Flow")
                if not flow or (replacement := selected_flow(con, flow, missing_ok=True)) is None:
                    return
        if action == "move-to-top":
            selected = [key for key, row in existing if row and row[0] == "Queued"]
            if rank_cache is not None and requested:
                rank_cache.refresh(con)
                before = {row["id"]: row for row in query_files(con, """SELECT id,status,signed_file_order
                         FROM files WHERE job_status='Queued' AND
                         (queue_order<0 OR id IN (SELECT value FROM json_each(?)))""", (json.dumps(selected),))}
                ranked = queue_controls.move_to_top(con, selected, rerank_existing=True)
                rank_cache.promote_ranks(con, before, ranked, requested)
            else:
                queue_controls.move_to_top(con, selected)
        for key, row in existing:
            if not row:
                continue
            state = row[0]
            if action == "abort" and signed:
                if (state in ("Running", "Stopping")
                        and (task_scripts.file_function_running(key) or reporting.script_abort_pending(key))):
                    stopping.add(key)
                elif state == "Stopping" and queue_controls.original_abort_pending(con, key):
                    stopping.add(key)
                elif state == "Cancelled" and reporting.awaiting_polling_cancellation(key):
                    stopping.add(key)
                if abort_fallback is not None and state != "Running":
                    if key not in stopping:
                        abort_fallback.append(key)
                    continue
            if action == "abort" and state in ("Queued", "Running"):
                if queue_controls.apply(con, key, "cancel") and signed:
                    stopping.add(key)
            elif action in ("reprocess", "set-process-options") and state not in ("Running", "Stopping"):
                signed_reprocess = action == "reprocess" and signed_data is not None
                snapshot, workflow = (captured_status_metadata(con, signed_data, key)
                                      if signed_reprocess else (None, None))
                previous_clock = (con.execute("SELECT signed_worker_clock FROM job_controls WHERE job=?", (key,)).fetchone()
                                  if signed_reprocess and state in ("Complete", "Failed") else None)
                update_options(con, key, state, action, model, replacement, target, keep_rank=True,
                               preserve_force=signed_data is not None)
                if previous_clock and previous_clock[0]:
                    con.execute("UPDATE job_controls SET signed_reprocess_worker_clock=? WHERE job=?", (previous_clock[0], key))
                if snapshot:
                    snapshot["dateModified"] = datetime.now(timezone.utc).isoformat(
                        sep=" ", timespec="milliseconds").removesuffix("+00:00")
                save_status_metadata(con, key, snapshot, workflow)
            elif action == "force-processing":
                queue_controls.force_processing(con, key, release_hold=state == "Queued", signed=signed)
            elif action == "toggle-force":
                queue_controls.toggle_force(con,key,cache_detail=external_signed)
            elif action == "unhold" and state == "Queued":
                queue_controls.apply(con, key, "unhold", signed_unhold=signed, retain_signed_status=external_signed)
            elif action != "move-to-top" or state != "Queued":
                continue
            log_action(con, ip, key, action, event=not (signed_data is not None and action == "reprocess"),
                       actor=actor, actor_type=actor_type)
    return stopping


def log_action(con, ip, key, action, *, event=True, actor="Signed API", actor_type="api"):
    if event:
        con.execute("INSERT INTO events(job,message) VALUES(?,?)", (key, actor + ": " + action))
    con.execute("""INSERT INTO audit_events(actor,actor_type,ip,action,kind,object_key)
                   VALUES(?,?,?,?,'Library file',?)""", (actor,actor_type,ip,action,key))


def process_file(con, data, wake, ip, filename, library, *, actor="Signed API", actor_type="api"):
    if not isinstance(filename,str) or not filename.strip() or "\x00" in filename:
        raise ValueError("Filename not set")
    def record(db,key):
        log_action(db,ip,key,"process-file",actor=actor,actor_type=actor_type)

    if Path(filename).is_absolute():
        path = Path(filename)
        filename = str(path.parent.resolve() / path.name)
        match = "source=?"
    else:
        match = "(relative=? OR name=?)"
    values = (filename,) if match == "source=?" else (filename,filename)
    with con:
        con.execute("BEGIN IMMEDIATE")
        library_filter = " AND library_uid=?" if library else ""
        if library:
            values = (*values, library)
        row = query_files(con, f"""SELECT id,job_status FROM files WHERE history IS NULL AND {match}
                            {library_filter} ORDER BY seq LIMIT 1""", values).fetchone()
        if row:
            key, state = row
            if state not in ("Running","Stopping"):
                update_options(con, key, state, "reprocess", {}, None, None)
                record(con,key)
            return
    job_lifecycle.enqueue_library_file(con,data,wake,filename,library,record)


def append_manually(con, data, ip, model):
    paths = model.get("files")
    variables = model.get("customvariables")
    if not isinstance(paths, list) or not paths:
        raise ValueError("No items")
    if variables is not None and not isinstance(variables, dict):
        raise ValueError("Expected custom variables to be an object")
    flow = optional_guid(model.get("flowuid"))
    if not flow:
        raise ValueError("Unknown flow")
    target = manual_target(con, model.get("agentuid"))
    plan = selected_flow(con, flow)
    job_lifecycle.add_manual(con, data, paths, plan, target, variables,
                             lambda db,key,action: log_action(db,ip,key,action))


def set_status(con, ip, keys, desired, *, actor="Signed API", actor_type="api",
               stage=queue_controls.STATUS_EDIT_STAGE, allow_running=False, signed_data=None, abort_fallback=False):
    with con:
        con.execute("BEGIN IMMEDIATE")
        selected = [(key,con.execute("SELECT status FROM jobs WHERE id=?", (key,)).fetchone())
                    for key in keys if not libraries.is_replaced(con, key)]
        if abort_fallback:
            selected = [(key, row) for key, row in selected if row and row[0] in ("Queued", "Running", "Complete")
                        and not native_job_history.read(con, key)]
        protected = ("Stopping",) if allow_running else ("Running", "Stopping")
        if desired != 2 and any(row and row[0] in protected for _, row in selected):
            raise job_lifecycle.Busy("Stop running jobs before changing their status")
        manual_failures = [(key,) for key, row in selected if row and desired == 4 and row[0] != "Running"
                           and (not abort_fallback or row[0] == "Complete")]
        if manual_failures:
            con.executemany("INSERT INTO drop_manual_failures(job) VALUES(?)", manual_failures)
        for key, row in selected:
            if row:
                if abort_fallback and row[0] == "Queued":
                    queue_controls.apply(con, key, "cancel-queued")
                elif allow_running and row[0] == "Running":
                    queue_controls.set_running_status(con, key, desired)
                else:
                    snapshot, workflow = (captured_status_metadata(con, signed_data, key)
                                          if signed_data is not None and row[0] != "Stopping" else (None, None))
                    queue_controls.set_status(con, key, row[0], desired, stage=stage, signed=signed_data is not None)
                    if desired == 0 and row[0] != "Queued":
                        libraries.reset_delivery(con, key)
                    save_status_metadata(con, key, snapshot, workflow)
                action = "abort" if abort_fallback else f"set-status {desired}"
                log_action(con, ip, key, action, actor=actor, actor_type=actor_type)
        if manual_failures:
            con.executemany("DELETE FROM drop_manual_failures WHERE job=?", manual_failures)


def prepare_queries(con, data, *, named_rows=True):
    if named_rows:
        con.row_factory = sqlite3.Row
    if getattr(con, "data", None) is None:
        con.create_function("snapshot_bytes", 1, lambda key: snapshot_bytes(data, key))
