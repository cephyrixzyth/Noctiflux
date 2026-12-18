"""Persist job measurements and expose the latest attempt for each file."""
import elements
import json
import math
import shutil
import sqlite3
import stat
import subprocess
import threading
import time
from collections import Counter
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from media_ops import INPUT_OPTIONS, MEDIA_FORMATS


_progress_lock = threading.Lock()
_active_progress = {}
_integrated_manual_runs = {}
_script_aborts = {}
_original_polling_cancellations = {}
STEP_INFO_TTL = 60
MISSING_OUTPUT_TABLE = "reported_missing_outputs"
MISSING_OUTPUT_SCHEMA = f"""CREATE TABLE {MISSING_OUTPUT_TABLE}(
    job TEXT PRIMARY KEY, path TEXT NOT NULL, bytes INTEGER NOT NULL)"""
MISSING_OUTPUT_TRIGGERS = {
    "remove_reported_missing_output": """CREATE TRIGGER remove_reported_missing_output AFTER DELETE ON jobs BEGIN
    DELETE FROM reported_missing_outputs WHERE job=OLD.id;
END""",
    "reset_reported_missing_output": """CREATE TRIGGER reset_reported_missing_output AFTER UPDATE OF status ON jobs
WHEN NEW.status!='Complete' BEGIN
    DELETE FROM reported_missing_outputs WHERE job=NEW.id;
END""",
}
FOLDER_FAILURE_REASON_TABLE = "reported_folder_failure_reasons"
FOLDER_FAILURE_REASON_SCHEMA = f"""CREATE TABLE {FOLDER_FAILURE_REASON_TABLE}(
    job TEXT PRIMARY KEY, reason TEXT NOT NULL)"""
FOLDER_FAILURE_REASON_TRIGGERS = {
    "remove_reported_folder_failure_reason": """CREATE TRIGGER remove_reported_folder_failure_reason AFTER DELETE ON jobs BEGIN
    DELETE FROM reported_folder_failure_reasons WHERE job=OLD.id;
END""",
    "reset_reported_folder_failure_reason": """CREATE TRIGGER reset_reported_folder_failure_reason AFTER UPDATE OF status ON jobs
WHEN OLD.status='Failed' AND NEW.status!='Failed' BEGIN
    DELETE FROM reported_folder_failure_reasons WHERE job=NEW.id;
END""",
}
FOLDER_ORIGINAL_SIZE_TABLE = "reported_folder_original_sizes"
FOLDER_ORIGINAL_SIZE_SCHEMA = f"""CREATE TABLE {FOLDER_ORIGINAL_SIZE_TABLE}(
    job TEXT PRIMARY KEY, bytes INTEGER NOT NULL)"""
FOLDER_ORIGINAL_SIZE_TRIGGERS = {
    "remove_reported_folder_original_size": """CREATE TRIGGER remove_reported_folder_original_size
    AFTER DELETE ON jobs BEGIN DELETE FROM reported_folder_original_sizes WHERE job=OLD.id; END""",
}
FILE_DETECTION_TABLE = "report_file_detection"
JOB_CLOCK_SQL = "strftime('%Y-%m-%d %H:%M:%f','now')"
FILE_DETECTION_SCHEMA = f"""CREATE TABLE {FILE_DETECTION_TABLE}(
    job TEXT PRIMARY KEY, detected TEXT NOT NULL)"""
FILE_DETECTION_TRIGGERS = {
    "record_report_file_detection": f"""CREATE TRIGGER record_report_file_detection AFTER INSERT ON jobs BEGIN
    INSERT INTO report_file_detection(job,detected) VALUES(NEW.id,{JOB_CLOCK_SQL});
END""",
    "remove_report_file_detection": """CREATE TRIGGER remove_report_file_detection AFTER DELETE ON jobs BEGIN
    DELETE FROM report_file_detection WHERE job=OLD.id;
END""",
}
PREVIOUS_JOB_TIMES_TABLE = "report_previous_job_times"
PREVIOUS_JOB_TIMES_SCHEMA = f"""CREATE TABLE {PREVIOUS_JOB_TIMES_TABLE}(
    job TEXT PRIMARY KEY, started TEXT, finished TEXT)"""
PREVIOUS_JOB_TIMES_TRIGGERS = {
    "remove_report_previous_job_times": """CREATE TRIGGER remove_report_previous_job_times AFTER DELETE ON jobs BEGIN
    DELETE FROM report_previous_job_times WHERE job=OLD.id;
END""",
}
POSTGRES_TRANSFER_CLOCK_TABLE = "report_postgres_transfer_clocks"
POSTGRES_TRANSFER_CLOCK_SCHEMA = f"""CREATE TABLE {POSTGRES_TRANSFER_CLOCK_TABLE}(
    job TEXT PRIMARY KEY, attempt INTEGER NOT NULL, queued TEXT, finished TEXT, detected TEXT)"""
POSTGRES_TRANSFER_CLOCK_DELETE = "remove_report_postgres_transfer_clocks"
POSTGRES_TRANSFER_CLOCK_TRIGGER = f"""CREATE TRIGGER {POSTGRES_TRANSFER_CLOCK_DELETE}
    AFTER DELETE ON jobs BEGIN DELETE FROM {POSTGRES_TRANSFER_CLOCK_TABLE} WHERE job=OLD.id; END"""
RETAIN_JOB_TIMES = """  INSERT INTO report_previous_job_times(job,started,finished)
  SELECT job,started,finished FROM report_jobs
  WHERE job=NEW.id AND NEW.status='Queued' AND finished IS NOT NULL
  ON CONFLICT(job) DO UPDATE SET started=excluded.started, finished=excluded.finished;
"""
JOB_CLOCK_TRIGGERS = {
    "record_report_file_detection": FILE_DETECTION_TRIGGERS["record_report_file_detection"],
    "report_insert": f"""CREATE TRIGGER report_insert AFTER INSERT ON jobs BEGIN
  INSERT INTO report_jobs(job,queued) VALUES(NEW.id,{JOB_CLOCK_SQL});
END""",
    "report_status": f"""CREATE TRIGGER report_status AFTER UPDATE OF status ON jobs
WHEN OLD.status != NEW.status BEGIN
{RETAIN_JOB_TIMES}  UPDATE report_jobs SET
    queued=CASE WHEN NEW.status='Queued' THEN {JOB_CLOCK_SQL} ELSE queued END,
    started=CASE WHEN NEW.status='Queued' THEN NULL
                 WHEN NEW.status='Running' THEN {JOB_CLOCK_SQL} ELSE started END,
    finished=CASE WHEN NEW.status IN ('Complete','Failed','Cancelled')
                 THEN {JOB_CLOCK_SQL} ELSE NULL END,
    output_bytes=CASE WHEN NEW.status='Queued' THEN NULL ELSE output_bytes END
  WHERE job=NEW.id;
END""",
}
FOLDER_ORIGINAL_SIZE_SQL = """COALESCE(
    (SELECT bytes FROM original_size_overrides WHERE job=j.id),
    (SELECT bytes FROM reported_folder_original_sizes WHERE job=j.id), 0)"""


def publish_folder_original_size(con, key, size):
    con.execute("""INSERT INTO reported_folder_original_sizes(job,bytes) VALUES(?,?)
                   ON CONFLICT(job) DO UPDATE SET bytes=excluded.bytes""", (key, size))


def legacy_job_clock_trigger(name, ddl):
    expected = JOB_CLOCK_TRIGGERS.get(name)
    return expected is not None and " ".join(ddl.split()) == " ".join(
        expected.replace(RETAIN_JOB_TIMES, "").replace(JOB_CLOCK_SQL, "CURRENT_TIMESTAMP").split())


def install_job_clock(con):
    for name, ddl in JOB_CLOCK_TRIGGERS.items():
        row = con.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?", (name,)).fetchone()
        if row:
            if not legacy_job_clock_trigger(name, row[0]):
                continue
            con.execute(f"DROP TRIGGER {name}")
        con.execute(ddl)


def backfill_file_detection_times(con):
    con.execute("""INSERT OR IGNORE INTO report_file_detection(job, detected)
                   SELECT job, queued FROM report_jobs WHERE queued IS NOT NULL""")


def backfill_folder_original_sizes(con):
    con.execute("""INSERT OR IGNORE INTO reported_folder_original_sizes(job,bytes)
                   SELECT r.job,r.input_bytes FROM report_jobs r
                   JOIN jobs j ON j.id=r.job JOIN job_provenance p ON p.job=r.job
                   WHERE json_extract(p.facts,'$.input_type')='folder' AND r.input_bytes IS NOT NULL
                     AND (j.status IN ('Complete','Failed') OR (j.status='Cancelled' AND r.started IS NOT NULL)
                          OR r.attempt>0)""")


@dataclass
class ActiveStep:
    attempt: object
    part: object
    stage: str
    percent: float
    info: dict = field(default_factory=dict)
    total_parts: int | None = None
    part_number: int | None = None
    working_path: str | None = None
    javascript: bool = False
    signed_title: str | None = None


@dataclass(frozen=True)
class ScriptAbort:
    job: str
    part: str
    expires: float
    awaiting_status: bool = False


def mark_remote_function(job, lease, part, active):
    with _progress_lock:
        step = _active_progress.get(job)
        if step is None or (step.attempt, step.part) != (lease, part):
            return False
        step.javascript = active
        return True


def detach_script_abort(job, lease, expires):
    with _progress_lock:
        step = _active_progress.get(job)
        if step is None or step.attempt != lease or not step.javascript:
            return False
        _script_aborts[lease] = ScriptAbort(job, step.part, expires)
        return True


def script_abort(lease):
    with _progress_lock:
        abort = _script_aborts.get(lease)
        return abort if abort is not None and abort.expires > time.monotonic() else None


def script_abort_pending(job):
    with _progress_lock:
        return any(abort.job == job for abort in _script_aborts.values())


def expired_script_aborts():
    with _progress_lock:
        now = time.monotonic()
        return [(lease, abort.job) for lease, abort in _script_aborts.items() if abort.expires <= now]


def finish_script_abort(lease, *, await_status=False):
    with _progress_lock:
        if await_status and (abort := _script_aborts.get(lease)) is not None:
            _script_aborts[lease] = ScriptAbort(abort.job, abort.part, abort.expires, awaiting_status=True)
        else:
            _script_aborts.pop(lease, None)


def retire_script_abort(lease):
    with _progress_lock:
        abort = _script_aborts.get(lease)
        if abort is None or not abort.awaiting_status or abort.expires <= time.monotonic():
            return False
        del _script_aborts[lease]
        return True


def awaiting_polling_cancellation(job):
    with _progress_lock:
        now = time.monotonic()
        for key, (owner, deadline) in list(_original_polling_cancellations.items()):
            if deadline <= now:
                del _original_polling_cancellations[key]
        return any(owner == job for owner, _ in _original_polling_cancellations.values())


def valid_step_percent(value):
    return type(value) in (int, float) and 0 <= value <= 100


def begin_step(job, attempt, part, stage, percent=0, *, info=None, total_parts=None, part_number=None,
               working_path=None, signed_title=None):
    with _progress_lock:
        now = time.monotonic()
        previous = _active_progress.get(job)
        if info is not None:
            active = {name:(value,now + (STEP_INFO_TTL if expiry is None else expiry),1)
                      for name,(value,expiry) in info.items()}
        elif previous is not None and previous.attempt == attempt:
            active = {name:(value,expires,steps - 1) for name,(value,expires,steps) in previous.info.items()
                      if steps > 1 and expires > now}
        else:
            active = {}
        _active_progress[job] = ActiveStep(attempt, part, stage, percent if valid_step_percent(percent) else 0,
                                           active, total_parts, part_number, working_path, signed_title=signed_title)


def active_working_paths(jobs):
    with _progress_lock:
        return tuple(state.working_path for job, lease in jobs
                     if (state := _active_progress.get(job)) and state.working_path
                     and state.attempt == lease)


def begin_manual_run(data, job, attempt, name, relative, started, epoch):
    with _progress_lock:
        _integrated_manual_runs[data, job] = (attempt, name, relative, started, epoch)


def finish_manual_run(data, job, attempt):
    with _progress_lock:
        state = _integrated_manual_runs.get((data, job))
        if state is not None and state[0] is attempt:
            del _integrated_manual_runs[data, job]
        step = _active_progress.get(job)
        if step is not None and step.attempt is attempt:
            del _active_progress[job]


def manual_runs(data, retired):
    with _progress_lock:
        active = {}
        for job, in retired:
            if row := _integrated_manual_runs.get((data, job)):
                step = _active_progress.get(job)
                stage = step.stage if step is not None and step.attempt is row[0] else "Startup"
                active[job] = (*row[1:], stage)
        return active


def active_visit(job, attempt, part, part_number):
    with _progress_lock:
        state = _active_progress.get(job)
        return state is not None and (state.attempt, state.part, state.part_number) == (attempt, part, part_number)


def update_step(job, attempt, part, percent):
    with _progress_lock:
        state = _active_progress.get(job)
        if state is not None and (state.attempt, state.part) == (attempt, part) and valid_step_percent(percent):
            state.percent = percent


def update_step_info(job, attempt, part, name, value, steps=1, expiry=None):
    with _progress_lock:
        state = _active_progress.get(job)
        if state is not None and (state.attempt, state.part) == (attempt, part):
            if value is None:
                state.info.pop(name, None)
            else:
                duration = STEP_INFO_TTL if expiry is None else expiry
                state.info[name] = (value, time.monotonic() + duration, steps)


def clear_step(job, attempt=None):
    with _progress_lock:
        state = _active_progress.get(job)
        if state is not None and (attempt is None or state.attempt == attempt):
            del _active_progress[job]


def step_percent(job, status, stage):
    if status != "Running":
        return 0
    with _progress_lock:
        state = _active_progress.get(job)
        return state.percent if state is not None and state.stage == stage else 0


def step_info(job, status, stage):
    return step_details(job, status, stage)[1]


def step_details(job, status, stage):
    _, percent, info, overall = step_snapshot(job, status, stage)
    return percent, info, overall


def step_snapshot(job, status, stage):
    if status != "Running":
        return None, 0, {}, None
    with _progress_lock:
        state = _active_progress.get(job)
        if state is None or state.stage != stage:
            return None, 0, {}, None
        now = time.monotonic()
        info = {name: value for name, (value, expires, _) in state.info.items() if expires > now}
        overall = None
        number = state.part if state.part_number is None else state.part_number
        if (type(number) is int and type(state.total_parts) is int
                and 0 < state.total_parts <= 2**31 - 1):
            part = min(state.total_parts, max(0, number))
            overall = min(100, (part + state.percent / 100) / state.total_parts * 100)
        return state.signed_title, state.percent, info, overall


def _duration(raw):
    try:
        seconds = float(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


def _probe(path, *, pass_fds=(), video_admission_suffix=None, transport_probe=None):
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            return {"status": "missing"}
    except OSError:
        return {"status": "missing"}
    binary = transport_probe or shutil.which("ffprobe")
    if not binary:
        return {"status": "tool unavailable"}
    include_codec_tags = video_admission_suffix == ".avi"
    codec_tags = ",codec_tag_string" if include_codec_tags else ""
    input_options = INPUT_OPTIONS
    probe_limits = []
    if transport_probe is not None:
        probe_limits = ["-analyzeduration", "250000", "-probesize", "32768", "-select_streams", "v:0"]
    if video_admission_suffix in (".mpeg", ".mpg", ".mpv"):
        input_options = [*INPUT_OPTIONS[:-1], MEDIA_FORMATS + ",mpegvideo"]
    args = [binary, "-v", "error", *input_options, *probe_limits, "-show_entries",
            f"format=format_name,duration:stream=index,codec_type,codec_name,width,height,duration{codec_tags}:"
            "stream_tags=language:stream_disposition=attached_pic",
            "-of", "json", "-i", str(path)]
    try:
        result = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=12, pass_fds=pass_fds)
        if result.returncode:
            return {"status": "unrecognized"}
        info = json.loads(result.stdout)
        streams = []
        for item in info.get("streams", []):
            stream = dict(index=item.get("index"), kind=item.get("codec_type"), codec=item.get("codec_name"),
                          language=item.get("tags", {}).get("language"), duration_seconds=_duration(item.get("duration")))
            if stream["kind"] == "video":
                stream.update(width=item.get("width"), height=item.get("height"),
                              attached_picture=bool(item.get("disposition", {}).get("attached_pic")))
                if include_codec_tags:
                    stream["codec_tag_string"] = item.get("codec_tag_string")
            streams.append(stream)
        if not streams:
            return {"status": "unrecognized"}
        fmt = info.get("format", {})
        return dict(status="measured", format=fmt.get("format_name"), duration_seconds=_duration(fmt.get("duration")),
                    streams=streams)
    except subprocess.TimeoutExpired:
        return {"status": "timeout"}
    except (OSError, ValueError, TypeError, AttributeError):
        return {"status": "probe failed"}


def measure_media(input_path, output_path=None, *, input_metadata=None):
    """Call outside any SQLite write transaction. Non-media inputs are valid jobs."""
    return {"input": _probe(Path(input_path)) if input_metadata is None else input_metadata,
            "output": _probe(Path(output_path)) if output_path else None}


def record_sizes(con, key, folder, media=None, *, folder_output_bytes=None, working_output_bytes=None,
                 csharp_edited_size=None, shell_edited_size=None, shell_original_size=None, current_original_size=None,
                 tagged_source_size=None):
    def size(filename):
        try:
            return (folder / filename).stat().st_size
        except OSError:
            return None

    original_archive, output = size("input"), size("output")
    original = original_archive
    folder_source = False
    if con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='job_provenance'"
    ).fetchone():
        from libraries import job_provenance
        from library_output import same_bytes

        facts = job_provenance(con, key)
        if facts and facts.get("input_type") == "folder":
            from folder_input import payload_size

            folder_source = True
            physical = payload_size(facts["entries"])
            original = physical
            if "folder_size" in facts:
                saved = con.execute("SELECT input_bytes FROM report_jobs WHERE job=?", (key,)).fetchone()
                original = saved[0] if saved and saved[0] is not None else facts["folder_size"]
            try:
                folder_publication = facts.get("folder_root_link") or con.execute(
                    "SELECT 1 FROM library_output_paths WHERE job=?", (key,)).fetchone()
                if output is not None and facts.get("windows_source_links"):
                    from folder_input import is_retained_archive

                    if is_retained_archive(folder, output):
                        output = 0
                if output is not None and (output == original_archive or folder_publication):
                    with (folder / "input").open("rb") as queued, (folder / "output").open("rb") as delivered:
                        if same_bytes(queued, delivered):
                            output = (folder_output_bytes if "folder_size" in facts
                                      and type(folder_output_bytes) is int
                                      and (0 if facts.get("folder_root_link") else physical) <= folder_output_bytes < 2**63
                                      else physical)
                        elif folder_publication:
                            output = 0
            except OSError:
                pass

    if not folder_source:
        edited_size = csharp_edited_size if csharp_edited_size is not None else shell_edited_size
        if edited_size is None:
            edited_size = tagged_source_size
        if type(shell_original_size) is int and 0 <= shell_original_size < 2**63:
            original = shell_original_size
        elif current_original_size is not None:
            original = current_original_size
        if output is not None and type(edited_size) is int and 0 <= edited_size < 2**63:
            output = edited_size
        elif output in (0, 1) and type(working_output_bytes) is int and 0 <= working_output_bytes < 2**63:
            output = working_output_bytes

    con.execute("""
        UPDATE report_jobs SET input_bytes=COALESCE((SELECT bytes FROM original_size_overrides WHERE job=report_jobs.job),?,input_bytes), output_bytes=CASE
          WHEN (SELECT status FROM jobs WHERE id=?)='Complete' THEN CAST(? AS BIGINT) END
        WHERE job=?
    """, (original, key, output, key))
    if folder_source and con.execute("""SELECT 1 FROM jobs
            WHERE id=? AND status IN ('Complete','Failed','Cancelled')""", (key,)).fetchone():
        publish_folder_original_size(con, key, original)

    if media is not None:
        input_media = json.dumps(media["input"])
        if media["input"]["status"] != "measured":
            row = con.execute("SELECT input_media FROM report_jobs WHERE job=?", (key,)).fetchone()
            if row and row[0] is not None:
                previous = json.loads(row[0])
                prior_status = previous.get("status") if isinstance(previous, dict) else None
                if prior_status in (None, "measured"):
                    input_media = row[0]
        con.execute("""
            UPDATE report_jobs SET input_media=?, output_media=CASE
              WHEN (SELECT status FROM jobs WHERE id=?)='Complete' THEN ? END WHERE job=?
        """, (input_media, key, json.dumps(media["output"]) if media["output"] else None, key))
        con.execute("DELETE FROM report_backfill WHERE job=?", (key,))


def record_missing_result(con, key, report, *, recover_selection=True, confirmed_selection=False):
    if report is not None:
        from libraries import recover_selected_output, remember_output_path

        path, size = report
        con.execute("""INSERT INTO reported_missing_outputs(job,path,bytes) VALUES(?,?,?)
                       ON CONFLICT(job) DO UPDATE SET path=excluded.path,bytes=excluded.bytes""",
                    (key, path, size))
        if not recover_selection:
            return
        attempt, = con.execute("SELECT attempt FROM report_jobs WHERE job=?", (key,)).fetchone()
        if selected := recover_selected_output(con, key, path, attempt, missing=True,
                                               confirmed_selection=confirmed_selection):
            location, facts = selected
            remember_output_path(con, key, location, live_facts=facts)


def record_folder_failure(con, key, size, reason):
    if size is not None:
        con.execute("UPDATE report_jobs SET output_bytes=? WHERE job=?", (size,key))
    if reason is not None:
        con.execute("""INSERT INTO reported_folder_failure_reasons(job,reason) VALUES(?,?)
                       ON CONFLICT(job) DO UPDATE SET reason=excluded.reason""", (key,reason))


def setup(con, data):
    import report_transfer_order

    report_transfer_order.setup(con)
    con.execute(MISSING_OUTPUT_SCHEMA.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))
    con.execute(FOLDER_FAILURE_REASON_SCHEMA.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))
    con.executescript("\n".join(
        ddl.replace("CREATE TRIGGER ", "CREATE TRIGGER IF NOT EXISTS ", 1) + ";"
        for ddl in (*MISSING_OUTPUT_TRIGGERS.values(), *FOLDER_FAILURE_REASON_TRIGGERS.values())
    ))
    con.executescript("""
        CREATE TABLE IF NOT EXISTS original_size_overrides(job TEXT PRIMARY KEY,bytes INTEGER NOT NULL);
        CREATE TRIGGER IF NOT EXISTS remove_original_size_override AFTER DELETE ON jobs BEGIN
          DELETE FROM original_size_overrides WHERE job=OLD.id;
        END;
        CREATE TABLE IF NOT EXISTS report_jobs(
            job TEXT PRIMARY KEY, queued TEXT, started TEXT, finished TEXT,
            input_bytes INTEGER, output_bytes INTEGER);
        CREATE TRIGGER IF NOT EXISTS report_delete AFTER DELETE ON jobs BEGIN
          DELETE FROM report_jobs WHERE job=OLD.id;
        END;
    """)
    con.executescript("""
        CREATE TABLE IF NOT EXISTS report_library(job TEXT PRIMARY KEY,uid TEXT NOT NULL,name TEXT);
        CREATE TRIGGER IF NOT EXISTS remove_report_library AFTER DELETE ON jobs BEGIN
            DELETE FROM report_library WHERE job=OLD.id;
        END;
    """)
    if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='library_queue'").fetchone():
        source = """SELECT q.job_id,q.library_uid,l.name FROM library_queue q
                    LEFT JOIN libraries l ON l.id=q.library_id AND json_extract(l.options,'$.library_uid')=q.library_uid
                    JOIN jobs j ON j.id=q.job_id WHERE q.library_uid IS NOT NULL"""
        con.execute("INSERT OR IGNORE INTO report_library "+source)
        con.execute("""CREATE TRIGGER IF NOT EXISTS record_report_library AFTER INSERT ON library_queue BEGIN
                       INSERT OR IGNORE INTO report_library """+source+" AND q.job_id=NEW.job_id; END")
    columns = {col[1] for col in con.execute("PRAGMA table_info(report_jobs)")}
    for column in ("input_media", "output_media", "agent", "optimization", "discovered_media"):
        if column not in columns:
            con.execute(f"ALTER TABLE report_jobs ADD COLUMN {column} TEXT")
    if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='leases'").fetchone():
        con.executescript("""
            CREATE TRIGGER IF NOT EXISTS report_agent_claim AFTER UPDATE OF status ON jobs
            WHEN NEW.status='Running' AND OLD.status!=NEW.status BEGIN
                UPDATE report_jobs SET agent=COALESCE((SELECT node FROM leases WHERE job=NEW.id),'Local')
                WHERE job=NEW.id;
            END;
            CREATE TRIGGER IF NOT EXISTS report_agent_reset AFTER UPDATE OF status ON jobs
            WHEN NEW.status='Queued' AND OLD.status!=NEW.status BEGIN
                UPDATE report_jobs SET agent=NULL WHERE job=NEW.id;
            END;
        """)
    if "attempt" not in columns:
        con.execute("ALTER TABLE report_jobs ADD COLUMN attempt INTEGER NOT NULL DEFAULT 0")
    with con:
        if not con.in_transaction:
            con.execute("BEGIN IMMEDIATE")
        if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                           (FOLDER_ORIGINAL_SIZE_TABLE,)).fetchone():
            con.execute(FOLDER_ORIGINAL_SIZE_SCHEMA)
            if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='job_provenance'").fetchone():
                backfill_folder_original_sizes(con)
        for ddl in FOLDER_ORIGINAL_SIZE_TRIGGERS.values():
            con.execute(ddl.replace("CREATE TRIGGER ", "CREATE TRIGGER IF NOT EXISTS ", 1))
        if not con.execute("SELECT 1 FROM sqlite_master WHERE name=? AND type='table'",
                           (FILE_DETECTION_TABLE,)).fetchone():
            con.execute(FILE_DETECTION_SCHEMA)
            backfill_file_detection_times(con)
        con.execute(PREVIOUS_JOB_TIMES_SCHEMA.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))
        con.execute(POSTGRES_TRANSFER_CLOCK_SCHEMA.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))
        con.execute(POSTGRES_TRANSFER_CLOCK_TRIGGER.replace("CREATE TRIGGER ", "CREATE TRIGGER IF NOT EXISTS ", 1))
        for name, ddl in (FILE_DETECTION_TRIGGERS | PREVIOUS_JOB_TIMES_TRIGGERS).items():
            if name not in JOB_CLOCK_TRIGGERS:
                con.execute(ddl.replace("CREATE TRIGGER ", "CREATE TRIGGER IF NOT EXISTS ", 1))
        install_job_clock(con)
    # Historical jobs have no reliable enqueue time. Preserve the unknown field.
    missing = con.execute("""
        SELECT id FROM jobs WHERE NOT EXISTS (SELECT 1 FROM report_jobs WHERE job=jobs.id)
    """).fetchall()
    for (key,) in missing:
        con.execute("INSERT INTO report_jobs(job) VALUES(?)", (key,))
        if len(key) == 32 and all(c in '0123456789abcdef' for c in key):
            record_sizes(con, key, Path(data) / key)
    con.executescript("""
        CREATE TRIGGER IF NOT EXISTS reset_report_optimization AFTER UPDATE OF status ON jobs
        WHEN NEW.status='Queued' BEGIN UPDATE report_jobs SET optimization=NULL WHERE job=NEW.id; END;
        CREATE TABLE IF NOT EXISTS node_results(job TEXT, part TEXT, output INTEGER, depth INTEGER, duration_ns INTEGER);
        CREATE INDEX IF NOT EXISTS node_results_job ON node_results(job);
        CREATE TRIGGER IF NOT EXISTS delete_node_results AFTER DELETE ON jobs BEGIN
            DELETE FROM node_results WHERE job=OLD.id;
        END;
        CREATE TABLE IF NOT EXISTS report_elements(job TEXT,element TEXT,stamp INTEGER,visits INTEGER NOT NULL,
            part TEXT NOT NULL DEFAULT '',attempt INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(job,element,stamp,part,attempt));
        CREATE INDEX IF NOT EXISTS report_elements_period ON report_elements(stamp);
        CREATE TABLE IF NOT EXISTS report_backfill(job TEXT PRIMARY KEY);
        CREATE TRIGGER IF NOT EXISTS report_media_reset AFTER UPDATE OF status ON jobs
        WHEN NEW.status='Queued' AND OLD.status!=NEW.status BEGIN
            UPDATE report_jobs SET output_media=NULL, attempt=attempt+1 WHERE job=NEW.id;
        END;
        CREATE TRIGGER IF NOT EXISTS reset_report_input_media AFTER UPDATE OF status ON jobs
        WHEN NEW.status='Queued' AND OLD.status!=NEW.status BEGIN
            UPDATE report_jobs SET input_media=NULL WHERE job=NEW.id;
            DELETE FROM report_backfill WHERE job=NEW.id;
        END;
        CREATE TRIGGER IF NOT EXISTS report_media_delete AFTER DELETE ON jobs BEGIN
            DELETE FROM report_backfill WHERE job=OLD.id;
        END;
    """)
    result_columns = {row[1] for row in con.execute("PRAGMA table_info(node_results)")}
    if "attempt" not in result_columns:
        with con:
            con.execute("BEGIN IMMEDIATE")
            con.execute("ALTER TABLE node_results ADD COLUMN attempt INTEGER NOT NULL DEFAULT 0")
            con.execute("UPDATE node_results SET attempt=COALESCE((SELECT attempt FROM report_jobs WHERE job=node_results.job),0)")
    for column in ("node_uid", "node_name"):
        if column not in result_columns:
            con.execute(f"ALTER TABLE node_results ADD COLUMN {column} TEXT")
    element_columns = {r[1] for r in con.execute("PRAGMA table_info(report_elements)")}
    if "attempt" not in element_columns:
        with con:
            con.execute("BEGIN IMMEDIATE")
            con.execute("ALTER TABLE report_elements RENAME TO report_elements_old")
            con.execute("""CREATE TABLE report_elements(job TEXT,element TEXT,stamp INTEGER,visits INTEGER NOT NULL,
                           part TEXT NOT NULL DEFAULT '',attempt INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(job,element,stamp,part,attempt))""")
            part = "old.part" if "part" in element_columns else "''"
            con.execute(f"""INSERT INTO report_elements(job,element,stamp,visits,part,attempt)
                            SELECT old.job,old.element,old.stamp,old.visits,{part},COALESCE(r.attempt,0)
                            FROM report_elements_old old LEFT JOIN report_jobs r ON r.job=old.job""")
            con.execute("DROP TABLE report_elements_old")
            con.execute("CREATE INDEX report_elements_period ON report_elements(stamp)")
    con.execute("""INSERT OR IGNORE INTO report_backfill(job)
        SELECT r.job FROM report_jobs r JOIN jobs j ON j.id=r.job WHERE j.status IN ('Complete','Failed','Cancelled')
        AND (r.input_media IS NULL OR (j.status='Complete' AND r.output_media IS NULL))""")


def backfill(db, data):
    """Claim one startup migration item at a time, probing outside the transaction."""
    with closing(db()) as con:
        while True:
            row = con.execute("""SELECT b.job,j.status,r.attempt FROM report_backfill b
                JOIN jobs j ON j.id=b.job JOIN report_jobs r ON r.job=b.job ORDER BY b.rowid LIMIT 1""").fetchone()
            if not row:
                return
            key, status, attempt = row
            folder = Path(data) / key
            valid_id = isinstance(key, str) and len(key) == 32 and all(c in "0123456789abcdef" for c in key)
            if valid_id:
                measured = measure_media(folder / "input", folder / "output" if status == "Complete" else None)
            else:
                measured = {"input": {"status": "missing"}, "output": {"status": "missing"} if status == "Complete" else None}
            with con:
                con.execute("BEGIN IMMEDIATE")
                current = con.execute("""SELECT j.status,r.attempt FROM jobs j JOIN report_jobs r ON j.id=r.job
                    JOIN report_backfill b ON r.job=b.job WHERE j.id=?""", (key,)).fetchone()
                if current and tuple(current) == (status,attempt):
                    con.execute("""UPDATE report_jobs SET input_media=COALESCE(input_media,?),
                        output_media=COALESCE(output_media,?) WHERE job=?""",
                        (json.dumps(measured["input"]),json.dumps(measured["output"]) if measured["output"] else None,key))
                    con.execute("DELETE FROM report_backfill WHERE job=?", (key,))


def start_backfill(db, data):
    def run():
        while True:
            try:
                backfill(db,data)
                return
            except sqlite3.OperationalError as exc:
                if getattr(exc,"sqlite_errorcode",None) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise
                time.sleep(1)
    worker = threading.Thread(target=run, name="report-migration", daemon=True)
    worker.start()
    return worker


STILL_FORMATS = {"apng", "gif", "ico", "image2", "image2pipe", "jpegxl", "jxl", "wbmp"}


DETECTED_MEDIA_KINDS = ("video", "audio", "image")


def detected_codecs(raw, imported):
    try:
        media = json.loads(imported or raw) if imported or raw else None
    except (TypeError, ValueError):
        return {}
    if not isinstance(media, dict):
        return {}
    if imported:
        additional = media.get("additional") or {}
        media = additional.get("MediaFileInfo")
        if not isinstance(media, dict):
            return {}
        primary = {}
        for kind in DETECTED_MEDIA_KINDS:
            item = media.get(kind.title())
            if isinstance(item, dict):
                primary[kind] = item.get("Codec")
        return primary
    formats = set((media.get("format") or "").split(","))
    still = bool(formats & STILL_FORMATS) or any(item.endswith("_pipe") for item in formats)
    primary = {}
    for stream in media.get("streams") or ():
        kind = stream.get("kind")
        if kind == "video":
            if stream.get("attached_picture"):
                continue
            if still:
                kind = "image"
        if kind in DETECTED_MEDIA_KINDS:
            primary.setdefault(kind, stream.get("codec"))
    return primary


def postgres_report_clock(timestamp, column):
    attempt = "" if column == "detected" else " AND copied.attempt=r.attempt"
    return f"""(CASE WHEN EXISTS (SELECT 1 FROM {POSTGRES_TRANSFER_CLOCK_TABLE} copied
        WHERE copied.job=r.job AND copied.{column}={timestamp}{attempt})
        THEN substr({timestamp},1,23) ELSE {timestamp} END)"""


def exact_rolling_bounds(since, until, *, whole_seconds):
    since_second, since_millisecond = divmod(round(since * 1000), 1000)
    until_second, until_millisecond = divmod(round(until * 1000), 1000)
    first, last = (datetime.fromtimestamp(value, timezone.utc).replace(tzinfo=None).isoformat(sep=" ")
                   for value in (since_second, until_second))
    if whole_seconds:
        return first, last + ".0000001"
    if since_millisecond:
        first += f".{since_millisecond:03d}"
    # Include the precise last millisecond and its equivalent zero-padding.
    return first, last + f".{until_millisecond:03d}0001"


SERVER_CALENDAR_PERIOD = "calendar"


def oracle_mysql_calendar_clock(con, timestamp):
    from server_mysql_runtime import Connection as MySQLServerConnection

    if not isinstance(con, MySQLServerConnection) or "mariadb" in con.connection.get_server_info().casefold():
        return None
    # Oracle MySQL stores the licensed catalog's calendar timestamps at
    # second precision, rounding half a second up during history transfer.
    return f"""TIMESTAMPADD(SECOND, CASE WHEN SUBSTR({timestamp},21,1)>='5'
        THEN 1 ELSE 0 END, CAST(SUBSTR({timestamp},1,19) AS DATETIME))"""


def oracle_mysql_calendar_window(con, timestamp, since, until):
    rounded = oracle_mysql_calendar_clock(con, timestamp)
    if rounded is None:
        return None
    bounds = tuple(datetime.fromtimestamp(value, timezone.utc).replace(tzinfo=None).isoformat(sep=" ")
                   for value in (since, math.ceil(until)))
    return f"{rounded}>=? AND {rounded}<?", bounds


def report_time_window(con, since, until, period_id, *, detection=False, inclusive_end=True):
    if period_id == SERVER_CALENDAR_PERIOD:
        # The scheduler supplies the preceding day's final millisecond.
        until = math.ceil(until)
    timestamp = "r.finished"
    epoch = "unixepoch(r.finished)"
    if detection:
        timestamp = "(CASE WHEN h.document IS NOT NULL THEN r.queued ELSE d.detected END)"
        epoch = "(CASE WHEN h.document IS NOT NULL THEN unixepoch(r.queued) ELSE unixepoch(d.detected) END)"
    if period_id == SERVER_CALENDAR_PERIOD and not isinstance(con, sqlite3.Connection):
        if window := oracle_mysql_calendar_window(con, timestamp, since, until):
            return window
    cutoff_fraction = None
    if period_id:
        sqlite = isinstance(con, sqlite3.Connection)
        if sqlite:
            cutoff_fraction = ".0000001"
        else:
            from server_database import PostgresConnection
            if isinstance(con, PostgresConnection):
                # The licensed PostgreSQL picker keeps milliseconds for presets
                # and uses the final whole second for a custom ending minute.
                cutoff_fraction = ".0000001" if period_id == "custom" else ".9990001"
                if detection:
                    queued = postgres_report_clock("r.queued", "queued")
                    detected = postgres_report_clock("d.detected", "detected")
                    timestamp = f"(CASE WHEN h.document IS NOT NULL THEN {queued} ELSE {detected} END)"
                else:
                    timestamp = postgres_report_clock("r.finished", "finished")
            elif period_id == "rolling":
                from server_mysql_runtime import Connection as MySQLServerConnection
                if isinstance(con, MySQLServerConnection):
                    # The licensed MariaDB history stores timestamps to the second.
                    timestamp = f"substr({timestamp},1,19)"
        if period_id == "rolling":
            return f"{timestamp}>=? AND {timestamp}<?", exact_rolling_bounds(since, until, whole_seconds=sqlite)
    if cutoff_fraction:
        first, last = (datetime.fromtimestamp(value, timezone.utc).replace(tzinfo=None).isoformat(sep=" ")
                       for value in (since, until - 1))
        return f"{timestamp}>=? AND {timestamp}<?", (first, last + cutoff_fraction)
    operator = "<=" if inclusive_end and not period_id else "<"
    return f"{epoch}>=? AND {epoch}{operator}?", (since, until)


def detected_file_types(con, since, until, *, period_id=None):
    from report_transfer_order import apply_positions, detection_rank

    window, bounds = report_time_window(con, since, until, period_id, detection=True, inclusive_end=False)
    rank = detection_rank(con)
    rows = con.execute(f"""SELECT {rank},r.input_media,h.document FROM report_jobs r
        LEFT JOIN report_file_detection d ON d.job=r.job LEFT JOIN native_job_history h ON h.job=r.job
        WHERE {window} ORDER BY r.rowid""", bounds)
    if rank != "NULL":
        rows = apply_positions(rows, lambda row: row[0])
    totals = {kind: {} for kind in DETECTED_MEDIA_KINDS}
    undetermined = dict.fromkeys(totals, 0)
    count = 0
    for _, entry, imported in rows:
        count += 1
        for kind, codec in detected_codecs(entry, imported).items():
            if isinstance(codec, str) and codec.strip():
                counts = totals[kind]
                counts[codec] = counts.get(codec, 0) + 1
            else:
                undetermined[kind] += 1
    result = {"totalFiles": count}
    for kind, counts in totals.items():
        result[kind] = [{"codec": codec, "count": total} for codec, total in
                        sorted(counts.items(), key=lambda item: -item[1])]
        if undetermined[kind]:
            result[kind].append({"codec": "Undetermined", "count": undetermined[kind]})
    return result


def file_filter(con, filters, column="j.id"):
    if not filters:
        return "", ()
    from public_files import file_query

    clauses, values = [], []
    for name, field in (("agents", "agent_uid"), ("libraries", "library_uid"), ("flows", "flow_uid")):
        if chosen := filters.get(name):
            slots = ",".join("?" for _ in chosen)
            clauses.append(f"LOWER({field}) IN ({slots})")
            values.extend(chosen)
    for tag in filters.get("tags", ()):
        clauses.append("EXISTS (SELECT 1 FROM file_tags WHERE job=files.id AND LOWER(uid)=?)")
        values.append(tag)
    if not clauses:
        return "", ()
    query, parameters = file_query(con, "SELECT id FROM files WHERE " + " AND ".join(clauses), values,
                                   identities=bool(filters.get("agents")), identity_only=True)
    return f" AND {column} IN ({query})", parameters


def element_counts(con,since,until,*,filters=None):
    selected, values = file_filter(con, filters, "report_elements.job")
    rows=con.execute(f"""SELECT element,sum(visits) FROM report_elements WHERE stamp>=? AND stamp<?{selected}
                         GROUP BY element ORDER BY sum(visits) DESC,element""",(since,until,*values))
    return [{"element":name,"count":int(count)} for name,count in rows]



def completed_element_counts(con, since, until, *, filters=None, period_id=None, calendar=False):
    selected, values = file_filter(con, filters)
    if calendar:
        period_id = SERVER_CALENDAR_PERIOD
        name = "n.node_name"
        available = ""
        existing = ""
    else:
        name = "coalesce(nullif(n.node_name,''),nullif(n.node_uid,''))"
        available = " WHERE element IS NOT NULL"
        existing = " AND n.element IS NOT NULL"
    window, bounds = report_time_window(con, since, until, period_id)
    rows = con.execute(f"""WITH period AS (
        SELECT j.id,j.rowid AS file_order,r.attempt FROM jobs j JOIN report_jobs r ON r.job=j.id
        WHERE j.status='Complete' AND {window}{selected}
    ), receipts AS (
        SELECT p.id,p.file_order,n.rowid AS receipt_order,
               {name} AS element
        FROM period p JOIN node_results n ON n.job=p.id AND n.attempt=p.attempt
    ), visits AS (
        SELECT file_order,receipt_order,element,1 AS visits FROM receipts{available}
        UNION ALL
        SELECT p.file_order,r.rowid,r.element,r.visits
        FROM period p JOIN report_elements r ON r.job=p.id AND r.attempt=p.attempt
        WHERE NOT EXISTS(SELECT 1 FROM receipts n WHERE n.id=p.id{existing})
    ) SELECT element,visits FROM visits ORDER BY file_order,receipt_order""", (*bounds,*values))
    counts = Counter()
    for name, visits in rows:
        counts[name] += visits
    return [{"element":name,"count":count} for name,count in sorted(counts.items(),key=lambda pair: -pair[1])]


def job_elements(con,job):
    rows=con.execute("""SELECT part,element,sum(visits) FROM report_elements WHERE job=?
                        AND attempt=COALESCE((SELECT attempt FROM report_jobs WHERE job=?),0)
                        GROUP BY part,element ORDER BY min(rowid)""",(job,job))
    return [{"part":part or None,"name":name,"visits":int(count)} for part,name,count in rows]


def record_element(con,job,element,part):
    con.execute("""INSERT INTO report_elements(job,element,stamp,visits,part,attempt)
                   VALUES(?,?,?,1,?,COALESCE((SELECT attempt FROM report_jobs WHERE job=?),0))
                   ON CONFLICT(job,element,stamp,part,attempt) DO UPDATE SET visits=report_elements.visits+1""",
                (job,element,int(time.time()),part,job))


def snapshot(con):
    has_library = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='report_library'").fetchone()
    library_uid,library_name = ("l.uid","l.name") if has_library else ("NULL","NULL")
    library_join = "LEFT JOIN report_library l ON l.job=j.id" if has_library else ""
    has_provenance = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='job_provenance'").fetchone()
    provenance_join = "LEFT JOIN job_provenance p ON p.job=j.id" if has_provenance else ""
    input_bytes = (f"CASE WHEN json_extract(p.facts,'$.input_type')='folder' THEN {FOLDER_ORIGINAL_SIZE_SQL} "
                   "ELSE r.input_bytes END" if has_provenance else "r.input_bytes")
    rows = con.execute(f"""
        SELECT j.id, j.name, j.flow, j.status, r.agent, r.queued, r.started, r.finished,
               {input_bytes} AS input_bytes, r.output_bytes, r.input_media, r.output_media, r.optimization,
               {library_uid} AS library_uid,{library_name} AS library_name
        FROM jobs j LEFT JOIN report_jobs r ON j.id=r.job {library_join} {provenance_join} ORDER BY j.rowid DESC
    """)
    fields = [col[0] for col in rows.description]
    result = []
    for row in rows:
        job = dict(zip(fields, row))
        for field in ("input_media","output_media","optimization"):
            job[field] = json.loads(job[field]) if job[field] is not None else None
        result.append(job)
    return result


def export(con):
    """Portable, database-only JSON payload, including individual stream measurements."""
    return {"schema": "hellfiles.reporting.v1", "jobs": snapshot(con)}


if __name__ == "__main__":
    import argparse
    import sys

    parser = argparse.ArgumentParser(description="Export persisted Hellfiles measurements to standard output")
    parser.add_argument("--database", type=Path, required=True, help="Path to the Hellfiles queue.sqlite file")
    args = parser.parse_args()
    with closing(sqlite3.connect(args.database.resolve().as_uri() + "?mode=ro", uri=True)) as database:
        json.dump(export(database), sys.stdout, ensure_ascii=True, indent=2)
        print()

def record_result(con, job, part, output, depth, duration_ns, node_uid=None, node_name=None):
    con.execute("""INSERT INTO node_results(job,part,output,depth,duration_ns,node_uid,node_name,attempt)
                   VALUES(?,?,?,?,?,?,?,COALESCE((SELECT attempt FROM report_jobs WHERE job=?),0))""",
                (job, part, output, depth, duration_ns, node_uid, node_name, job))


def failed_working_file_selection(kind, reason):
    from interchange import SET_WORKING_FILE

    return (kind == SET_WORKING_FILE and reason.startswith("File or Folder '")
            and reason.endswith("' does not exist"))


def failed_native_element(con, job, reason, *, saved_script=False, script_part=None):
    from interchange import CHECKSUMS, FAIL, GOTO_FLOW, RENAMER
    from agent_flow_plans import goto_transfer_parts
    from native_files import MISSING_DESTINATION_REASONS
    from native_media import REPORTED_FAILURE_NODES

    results = con.execute("""SELECT node_uid,node_name,output,part FROM node_results
        WHERE job=? AND attempt=COALESCE((SELECT attempt FROM report_jobs WHERE job=?),0)
        ORDER BY rowid DESC""", (job,job))
    failure_targets = subflow_targets = None
    for kind, name, output, part in results:
        if output != -1:
            break
        if saved_script and kind == "ScriptNode":
            return (name or "ScriptNode") if script_part in (None, part) else None
        if script_part is not None and kind != GOTO_FLOW:
            break
        if kind == FAIL:
            return name or elements.short(kind)
        transfer_reason = MISSING_DESTINATION_REASONS.get(kind)
        recognized = (kind in REPORTED_FAILURE_NODES or failed_working_file_selection(kind, reason) or
                      kind in CHECKSUMS and reason.startswith("Could not find file '")) or (
            transfer_reason is not None and reason == (transfer_reason or "Flow failed"))
        if not saved_script and recognized:
            return name or elements.short(kind)
        if kind == RENAMER and reason == "File does not exist":
            from failure_flows import folder_source

            return (name or elements.short(kind)) if folder_source(con, job) else None
        if kind != GOTO_FLOW:
            break
        if failure_targets is None:
            encoded, = con.execute("SELECT steps FROM jobs WHERE id=?", (job,)).fetchone()
            plan = json.loads(encoded)
            failure_targets = goto_transfer_parts(plan, 1)
            subflow_targets = goto_transfer_parts(plan, 2)
        part = part.casefold()
        if part in failure_targets:
            return (name or elements.short(GOTO_FLOW)) if script_part is None else None
        if part not in subflow_targets:
            break


def failed_command_output(con, job, part, reason):
    from native_shell import command_output_failure

    row = con.execute("""SELECT j.steps, n.node_uid, n.node_name FROM jobs j
        JOIN report_jobs r ON r.job=j.id
        JOIN node_results n ON n.job=j.id AND n.attempt=r.attempt
        WHERE j.id=? AND n.part=? AND n.output=-1
        ORDER BY n.rowid DESC LIMIT 1""", (job, part)).fetchone()
    if row and command_output_failure(json.loads(row[0]), part, row[1], reason):
        return row[2] or elements.short(row[1])


def node_results(con, job, *, attempt=None):
    rows = con.execute("""SELECT part,output,depth,duration_ns,node_uid,node_name FROM node_results
                          WHERE job=? AND attempt=COALESCE(?,(SELECT attempt FROM report_jobs WHERE job=?),0)
                          ORDER BY rowid""", (job,attempt,job))
    return [dict(part=part, output=output, depth=depth, durationNs=duration,nodeUid=uid,nodeName=name) for part,output,depth,duration,uid,name in rows]


def executed_nodes(results):
    """Serialize job history with ExecutedNode field names and 100 ns ticks."""
    return [
        {
            "NodeName": row["nodeName"],
            "NodeUid": row["nodeUid"],
            "FlowPartUid": row["part"],
            "ProcessingTime": row["durationNs"] // 100,
            "Output": row["output"],
            "Depth": row["depth"],
        }
        for row in results
    ]
