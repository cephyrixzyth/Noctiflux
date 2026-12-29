"""Durable local automation for processing events and weekly quarter-hour slots."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
from functools import partial
import json
import logging
from pathlib import Path
import re
import threading
import time
from uuid import UUID, uuid4, uuid5
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import cron_text
import event_hooks
import queue_controls
from maintenance import UPDATE_TRIGGER, UPDATING_TRIGGER, VERSION
from public_api import DuplicateGlobalVariable, unique_global_variables
from reporting import JOB_CLOCK_SQL

TRIGGERS = ("Schedule", "File added", "File processing", "File processed",
            "File process success", "File process failure", UPDATE_TRIGGER, UPDATING_TRIGGER)
ACTIONS = ("Pause queue", "Resume queue", "Rescan library", "Run script", event_hooks.ACTION)
BUILTIN_SCRIPTS = {
    str(uuid5(UUID("d2ba34c9-4d0c-414b-8992-673b468f6f0b"), action)): action
    for action in ACTIONS[:3]
}
TASK_JOB_CHANGE_NAME = "task_job_change"
FAILED_JOB_TRIGGERS = "trigger IN ('File processed','File process failure')"
JOB_TASK_INSERT = """INSERT INTO task_runs(task,name,action,library,cause,job,script,library_filter,job_status)"""


def job_change_trigger(*, failure_handlers):
    retire = defer = ""
    if failure_handlers:
        from failure_flows import DEFAULT_DISPATCH_GUARDS, DEFAULT_FOR_EXECUTION

        retire = """UPDATE failure_runs SET owns_terminal_tasks=0
            WHERE OLD.status='Failed' AND job=OLD.id AND owns_terminal_tasks=1;"""
        defer = f"""AND NOT (NEW.status='Failed' AND {DEFAULT_DISPATCH_GUARDS}
            AND EXISTS ({DEFAULT_FOR_EXECUTION}))"""
    return f"""CREATE TRIGGER {TASK_JOB_CHANGE_NAME} AFTER UPDATE OF status ON jobs
        WHEN OLD.status!=NEW.status BEGIN
            {retire}
            {JOB_TASK_INSERT}
                SELECT id,name,action,library,trigger,NEW.id,script,library_filter,NEW.status FROM system_tasks
                WHERE enabled=1 AND (
                    (NEW.status='Running' AND trigger='File processing') OR
                    (NEW.status='Complete' AND trigger IN ('File processed','File process success')) OR
                    (NEW.status='Failed' AND {FAILED_JOB_TRIGGERS}) OR
                    (NEW.status='Cancelled' AND OLD.status IN ('Running','Stopping') AND
                     {FAILED_JOB_TRIGGERS})
                ) {defer} ORDER BY system_tasks.id;
        END"""


TASK_JOB_CHANGE = job_change_trigger(failure_handlers=True)
FAILURE_TASK_TRIGGERS = {
    "task_failure_handler_finished": ("failure_runs", f"""CREATE TRIGGER task_failure_handler_finished
        AFTER UPDATE OF status ON failure_runs
        WHEN OLD.status NOT IN ('Complete','Failed','Cancelled') AND NEW.status IN ('Complete','Failed')
        AND NEW.owns_terminal_tasks=1
        AND EXISTS (SELECT 1 FROM jobs WHERE id=NEW.job AND status='Failed') BEGIN
            UPDATE report_jobs SET finished={JOB_CLOCK_SQL} WHERE job=NEW.job;
            {JOB_TASK_INSERT}
                SELECT id,name,action,library,trigger,NEW.job,script,library_filter,'Failed' FROM system_tasks
                WHERE enabled=1 AND {FAILED_JOB_TRIGGERS} ORDER BY system_tasks.id;
        END"""),
    "release_deleted_job_terminal_tasks": ("jobs", """CREATE TRIGGER release_deleted_job_terminal_tasks
        AFTER DELETE ON jobs WHEN OLD.status='Failed' BEGIN
            UPDATE failure_runs SET owns_terminal_tasks=0 WHERE job=OLD.id AND owns_terminal_tasks=1;
        END"""),
}


def setup(con, *, failure_handlers=False):
    from task_scripts import setup as setup_scripts

    con.executescript("""
        CREATE TABLE IF NOT EXISTS system_tasks(
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, enabled INTEGER NOT NULL,
            trigger TEXT NOT NULL, action TEXT NOT NULL, library INTEGER, schedule TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS task_runs(
            id INTEGER PRIMARY KEY AUTOINCREMENT, task INTEGER NOT NULL, name TEXT NOT NULL,
            action TEXT NOT NULL, library INTEGER, cause TEXT NOT NULL, job TEXT, slot TEXT,
            queued TEXT DEFAULT CURRENT_TIMESTAMP, finished TEXT, status TEXT DEFAULT 'Pending',
            detail TEXT DEFAULT '', UNIQUE(task,slot));
        CREATE INDEX IF NOT EXISTS pending_task_runs ON task_runs(id) WHERE status='Pending';
        CREATE INDEX IF NOT EXISTS task_run_history ON task_runs(task,id);
    """)
    for table, additions in {
        "system_tasks": {"uid":"TEXT", "script":"TEXT", "library_filter":"TEXT NOT NULL DEFAULT '[]'",
                         "created":"TEXT", "modified":"TEXT"},
        "task_runs": {"script":"TEXT", "library_filter":"TEXT NOT NULL DEFAULT '[]'", "result":"TEXT", "run_at":"TEXT", "job_status":"TEXT"},
    }.items():
        columns = {row[1] for row in con.execute(f"PRAGMA table_info({table})")}
        for key, declared in additions.items():
            if key not in columns:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {key} {declared}")
    setup_scripts(con)
    queue_controls.setup_pause(con)
    for key, in con.execute("SELECT id FROM system_tasks WHERE uid IS NULL").fetchall():
        stamp = utc_now()
        con.execute("UPDATE system_tasks SET uid=?,created=?,modified=? WHERE id=?", (str(uuid4()),stamp,stamp,key))
    con.executescript(f"""
        CREATE UNIQUE INDEX IF NOT EXISTS system_task_uid ON system_tasks(uid);
        DROP TRIGGER IF EXISTS task_job_insert;
        DROP TRIGGER IF EXISTS {TASK_JOB_CHANGE_NAME};
        CREATE TRIGGER task_job_insert AFTER INSERT ON jobs
        WHEN NEW.status NOT IN ('Complete','Failed','Cancelled') BEGIN
            INSERT INTO task_runs(task,name,action,library,cause,job,script,library_filter,job_status)
                SELECT id,name,action,library,trigger,NEW.id,script,library_filter,NEW.status FROM system_tasks
                WHERE enabled=1 AND trigger='File added' ORDER BY id;
        END;
        {TASK_JOB_CHANGE if failure_handlers else job_change_trigger(failure_handlers=False)};
    """)
    if failure_handlers:
        for name, (_, ddl) in FAILURE_TASK_TRIGGERS.items():
            con.execute(f"DROP TRIGGER IF EXISTS {name}")
            con.execute(ddl)
    with con:
        con.execute("""UPDATE task_runs SET status='Failed', detail='Server restarted during execution',
                       finished=CURRENT_TIMESTAMP WHERE status IN ('Running','Reserved')""")


def utc_now():
    return datetime.now(timezone.utc).isoformat().replace("+00:00","Z")


def schedule(value, *, wire=False):
    if not isinstance(value, dict):
        raise ValueError("Choose a weekly schedule")
    if "quarters" in value:
        quarters = value["quarters"]
        if wire:
            if quarters is not None and not isinstance(quarters, str):
                raise ValueError("The schedule must be a string or null")
            return {"quarters": quarters}
        if not isinstance(quarters,str) or len(quarters)!=672 or set(quarters)-{"0","1"}:
            raise ValueError("A schedule needs 672 quarter-hour settings")
        return {"quarters":quarters}
    tz = value.get("timezone")
    try:
        ZoneInfo(tz)
    except (ZoneInfoNotFoundError, TypeError, ValueError):
        raise ValueError("Choose a valid IANA time zone") from None
    if "cron" in value:
        return dict(timezone=tz, cron=cron_text.check(value["cron"]))
    days, slots = value.get("days"), value.get("times")
    if not isinstance(days, list) or not days or any(type(d) != int or not 0 <= d <= 6 for d in days):
        raise ValueError("Select at least one weekday")
    if not isinstance(slots,list) or not slots or any(not isinstance(s,str) or
            not re.fullmatch(r"(?:[01]\d|2[0-3]):(?:00|15|30|45)", s) for s in slots):
        raise ValueError("Use quarter-hour times such as 09:00 or 16:45")
    return dict(timezone=tz, days=sorted(set(days)), times=sorted(set(slots)))


def set_enabled(con, key, enabled):
    if type(enabled) is not bool:
        raise ValueError("Choose an enabled or disabled state")
    modified = utc_now()
    changed = con.execute("UPDATE system_tasks SET enabled=?,modified=? WHERE id=? AND enabled<>?",
                          (enabled, modified, key, enabled))
    return modified if changed.rowcount else None


def save(con, obj, *, uid=None, wire_schedule=False):
    key = obj.get("id")
    previous = None
    if key is not None:
        if type(key) is int:
            previous = con.execute("SELECT schedule FROM system_tasks WHERE id=?", (key,)).fetchone()
        if previous is None:
            raise ValueError("Unknown task")
    if obj.get("remove") is True:
        if key is None:
            raise ValueError("Select a task")
        con.execute("DELETE FROM system_tasks WHERE id=?", (key,))
        return key
    if "toggleEnabled" in obj:
        if key is None:
            raise ValueError("Select a task")
        set_enabled(con, key, obj["toggleEnabled"])
        return key
    trigger, action, enabled = obj.get("trigger"), obj.get("action"), obj.get("enabled", True)
    name = obj.get("name", "")
    if not isinstance(name,str) or not 1 <= len(name.strip()) <= 200 or any(ord(c)<32 for c in name):
        raise ValueError("Choose a task name up to 200 characters")
    name = name.strip()
    if any(other.lower()==name.lower() and task_id!=key for task_id,other in
           con.execute("SELECT id,name FROM system_tasks")):
        raise ValueError("Task name already exists")
    if trigger not in TRIGGERS or action not in ACTIONS or type(enabled) != bool:
        raise ValueError("Choose a supported task trigger and action")
    target = None
    if action == "Rescan library":
        target = obj.get("library")
        if type(target) != int or not con.execute("SELECT 1 FROM libraries WHERE id=?", (target,)).fetchone():
            raise ValueError("Choose an existing library")
    script = obj.get("script") if action=="Run script" else None
    if action=="Run script" and (not isinstance(script,str) or not con.execute(
            "SELECT 1 FROM task_scripts WHERE uid=? AND json_extract(document,'$.type')=1", (script,)).fetchone()):
        raise ValueError("Choose an existing System script")
    if action == event_hooks.ACTION:
        script = obj.get("script")
        if not event_hooks.exists(con, script):
            raise ValueError("Choose the address to send to. Add one on the Webhooks page")
    filters = obj.get("libraryFilter", [])
    if not isinstance(filters,list) or any(not isinstance(value,str) for value in filters):
        raise ValueError("Choose watched libraries")
    filters = list(dict.fromkeys(str(UUID(value)) for value in filters))
    sched = {}
    requested = obj.get("schedule")
    if trigger == "Schedule" or (wire_schedule and requested != {"quarters": None}):
        if not wire_schedule and previous and requested and requested == json.loads(previous[0]):
            sched = requested
        else:
            sched = schedule(requested, wire=wire_schedule)
    fields = (name, enabled, trigger, action, target, json.dumps(sched), script, json.dumps(filters), utc_now())
    if key is None:
        return con.execute("""INSERT INTO system_tasks(name,enabled,trigger,action,library,schedule,script,
            library_filter,modified,uid,created) VALUES(?,?,?,?,?,?,?,?,?,?,?) RETURNING id""",
            (*fields,uid or str(uuid4()),fields[-1])).fetchone()[0]
    con.execute("""UPDATE system_tasks SET name=?,enabled=?,trigger=?,action=?,library=?,schedule=?,script=?,
                   library_filter=?,modified=? WHERE id=?""", (*fields,key))
    return key


def cron_slot(config, now, since):
    """The last fitting minute after ``since``, so that none is missed while a script keeps the scheduler busy."""
    times, zone, moment = cron_text.parse(config["cron"]), ZoneInfo(config["timezone"]), now.replace(second=0, microsecond=0)
    for _ in range(60):
        local = moment.astimezone(zone)
        if cron_text.fits(times, local):
            return local.strftime("%Y-%m-%d %H:%M")+" "+config["timezone"]
        moment -= timedelta(minutes=1)
        if since is None or moment <= since:
            break


def active_slot(config,now,since=None):
    if "cron" in config:
        return cron_slot(config, now, since)
    server_time = "quarters" in config
    local = now.astimezone() if server_time else now.astimezone(ZoneInfo(config["timezone"]))
    slot = local.replace(minute=local.minute//15*15,second=0,microsecond=0)
    if server_time:
        day = (slot.weekday()+1)%7
        index = day*96+slot.hour*4+slot.minute//15
        mask = config["quarters"] or ""
        position = index*2
        active = mask.encode("utf-16-le", "surrogatepass")[position:position+2] == b"1\x00"
        timezone_key = "server-local"
    else:
        active = slot.weekday() in config["days"] and slot.strftime("%H:%M") in config["times"]
        timezone_key = config["timezone"]
    if active:
        return slot.strftime("%Y-%m-%d %H:%M")+" "+timezone_key


def result(stamp,success,log,returned=None):
    return dict(runAt=stamp,log=log,returnValue=returned,success=success)


def finish(con,key,outcome):
    finished = datetime.now(timezone.utc).isoformat(sep=" ", timespec="milliseconds").removesuffix("+00:00")
    con.execute("UPDATE task_runs SET status=?,detail=?,finished=?,result=? WHERE id=?",
                ("Complete" if outcome["success"] else "Failed",outcome["log"],finished,json.dumps(outcome),key))


def script_variables(con,job,cause,data,job_status):
    import file_api
    import library_api
    from public_files import file_row, full, prepare_queries
    from public_workflows import library_doc, library_flows
    from libraries import MANUAL_LIBRARY_UID, snapshot as library_snapshot

    variables = unique_global_variables(con)
    if not job:
        return variables
    row = con.execute("""SELECT COALESCE(s.path,j.name),COALESCE(s.relative,d.relative,j.name),
                          j.status,l.uid,l.name,q.library_uid,r.agent
                        FROM jobs j
                        LEFT JOIN job_sources s ON s.job=j.id
                        LEFT JOIN drop_submissions d ON d.job=j.id
                        LEFT JOIN report_library l ON l.job=j.id
                        LEFT JOIN library_queue q ON q.job_id=j.id
                        LEFT JOIN report_jobs r ON r.job=j.id
                        WHERE j.id=?""", (job,)).fetchone()
    if row is None:
        return variables
    filename,relative,current_status,library_uid,library_name,watched,agent = row
    library_uid = watched or library_uid or MANUAL_LIBRARY_UID
    if library_uid == MANUAL_LIBRARY_UID:
        library_name = "Manually Added"
        library = dict(id=library_uid, name=library_name, path=None, enabled=False)
    else:
        library = dict(id=library_uid, name=library_name)
    status = {"Queued":"queued","Running":"processing","Complete":"done","Failed":"failed",
              "Cancelled":"failed"}.get(job_status or current_status,"queued")
    try:
        file_uid = str(UUID(job))
    except ValueError:
        file_uid = None
    file = dict(id=file_uid, path=filename, relative_path=relative,
                library=dict(id=library_uid, name=library_name), status=status, output_path=None)
    record = None
    if data is not None and file_uid:
        prepare_queries(con, data, named_rows=False)
        record = file_row(con, job, data=data)
    if record is not None:
        file = file_api.publish(full(con, record, data))
        file["status"] = status
        if status in ("queued", "processing"):
            # The receipt can be dispatched after the workflow has already completed.
            file.update(output_path=None, final_bytes=0, finished=None, seconds=0, failure=None,
                        source_missing=False, steps=[], metadata={"original": {}, "final": {}})
            if status == "queued":
                file.update(started=None, worker=None, modified=file["created"])
            else:
                file["modified"] = file["started"]
        if watched:
            saved = next((item for item in library_snapshot(con) if item["library_uid"] == watched), None)
            if saved:
                library = library_api.publish(library_doc(con, saved, library_flows(con)))
    if job_status == "Cancelled" and agent == "Local":
        file.update(failure=queue_controls.CANCELLATION_REASON, output_path=file["path"])
    variables.update(file_name=filename, library=library, file=file)
    if cause in ("File processed", "File process success") and file["output_path"]:
        variables["output_path"] = file["output_path"]
    return variables


def system_script_result(stamp, execution, code, data):
    from task_diagnostics import message as diagnostic

    logs = []
    if data is not None:
        logs.append(f"[INFO] Shared Directory for scripts: {Path(data) / 'shared-scripts'}")
    levels = {"INFO":"INFO", "WARN":"WARN", "ERROR":"ERRR", "DEBUG":"DBUG"}
    for row in execution.get("log", ()):
        severity, _, message = row.partition(" ")
        logs.append(f"[{levels.get(severity, severity)}] {message}")
    if not execution.get("ok"):
        message = diagnostic(execution, code)
        source = [f"{line:03}: {text}" for line, text in enumerate(code.strip().split("\n"), 1)]
        logs.extend(["[DBUG] Code: ", *source, f"[ERRR] Failed executing script: {message}"])
        scalar = False
    else:
        scalar = execution.get("taskScalar")
        if scalar is not None:
            logs.append(f"[INFO] Script result: {scalar}")
    return result(stamp, scalar is not False, "\n".join(logs).replace("\\n", "\n"),
                  True if scalar is None else scalar)


def dispatch(con,run_id=None,*,data=None,db=None):
    """Claim one receipt atomically and run JavaScript outside the write transaction."""
    from libraries import MANUAL_LIBRARY_UID
    from task_scripts import get, run_engine, shared_modules, system_script_modules
    ready = None
    with con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("""SELECT id,action,library,cause,job,script,library_filter,job_status,slot FROM task_runs
             WHERE ((CAST(? AS BIGINT) IS NULL AND status='Pending') OR (id=? AND status='Reserved'))
             ORDER BY id LIMIT 1""", (run_id,run_id)).fetchone()
        if row is None:
            return None
        key,action,target,cause,job,script,raw_filter,job_status,slot = row
        stamp = utc_now()
        filters = json.loads(raw_filter)
        if job and filters:
            current = con.execute("""SELECT COALESCE(q.library_uid,l.uid,?)
                FROM jobs j LEFT JOIN library_queue q ON q.job_id=j.id
                LEFT JOIN report_library l ON l.job=j.id WHERE j.id=?""", (MANUAL_LIBRARY_UID, job)).fetchone()
            if current is None or current[0] not in filters:
                con.execute("DELETE FROM task_runs WHERE id=?", (key,))
                return result(stamp,False,"")
        con.execute("UPDATE task_runs SET run_at=?,status='Running' WHERE id=?", (stamp,key))
        if action in ("Pause queue","Resume queue"):
            changed = queue_controls.set_paused(con, action=="Pause queue")
            ok = changed.rowcount==1 or con.execute("SELECT 1 FROM settings WHERE id=1").fetchone() is not None
            detail = "Queue paused" if action=="Pause queue" else "Queue resumed"
        elif action=="Rescan library":
            changed = con.execute("UPDATE libraries SET last_scan=0,revision=revision+1 WHERE id=?", (target,))
            ok = changed.rowcount==1
            detail = "Rescan requested"
        elif action == event_hooks.ACTION:
            ok = event_hooks.exists(con, script)
            if ok:
                try:
                    variables = script_variables(con, job, cause, data, job_status)
                except DuplicateGlobalVariable:
                    variables = {}
                event_hooks.record(con, script, cause, variables, slot)
            detail = "Event handed over for sending"
        elif action=="Run script" and (document := get(con,script)):
            try:
                variables = script_variables(con,job,cause,data,job_status)
            except DuplicateGlobalVariable:
                if run_id is not None:
                    raise
                if slot is None:
                    con.execute("DELETE FROM task_runs WHERE id=?", (key,))
                else:
                    con.execute("UPDATE task_runs SET status='Suppressed',run_at=NULL WHERE id=?", (key,))
                return result(stamp,False,"")
            if cause in (UPDATE_TRIGGER, UPDATING_TRIGGER) and slot and slot.startswith("release:"):
                _, offered, *event = slot.split(":")
                variables.update(Version=offered, CurrentVersion=event[0] if event else VERSION)
            code = document["code"].strip()
            try:
                modules = shared_modules(con) if system_script_modules(code) else {}
            except ValueError:
                modules = {}
            ready = (code, variables, modules, bool(job and "file" in variables))
        else:
            outcome = result(stamp,False,"System script is unavailable")
            finish(con,key,outcome)
            return outcome
        if ready is None:
            outcome = result(stamp,ok,detail if ok else "Target is unavailable")
            finish(con,key,outcome)
            return outcome
    from agent_workflow_services import record_script_notification
    from public_api import status
    code, variables, modules, file_event = ready
    try:
        flow = {"task_file_event": True} if file_event else None
        notify = partial(record_script_notification,db) if db is not None else None
        result_doc = run_engine(code,variables,status(con),modules=modules,flow=flow,
                                notification_access=notify)
    except ValueError as error:
        result_doc = dict(ok=False,error=str(error))
    outcome = system_script_result(stamp, result_doc, code, data)
    with con:
        finish(con,key,outcome)
    return outcome


def run_now(con,key,*,data=None,db=None,include_script_logs=True):
    if key is None:
        return result(utc_now(),False,"Task not found")
    with con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("SELECT name,action,library,script FROM system_tasks WHERE id=?", (key,)).fetchone()
        if not row:
            return result(utc_now(),False,"Task not found")
        run, = con.execute("""INSERT INTO task_runs(task,name,action,library,script,cause,status)
                             VALUES(?,?,?,?,?,'Manual','Reserved') RETURNING id""", (key,*row)).fetchone()
    try:
        outcome = dispatch(con,run,data=data,db=db)
    except DuplicateGlobalVariable:
        with con:
            con.execute("BEGIN IMMEDIATE")
            con.execute("DELETE FROM task_runs WHERE id=? AND status='Reserved'", (run,))
        raise
    if outcome is not None and row[1] == "Run script" and not include_script_logs:
        outcome["log"] = ""
    return outcome


_unusable_schedules = set()
_last_tick = None


def tick(con, now=None, *, data=None, db=None):
    global _last_tick
    now = now or datetime.now(timezone.utc)
    since, _last_tick = _last_tick, now
    with con:
        con.execute("BEGIN IMMEDIATE")
        for key,name,action,library,raw,script,modified in con.execute("""
                SELECT id,name,action,library,schedule,script,modified FROM system_tasks WHERE enabled<>0 AND trigger='Schedule'
        """):
            config = json.loads(raw)
            try:
                # A schedule that was saved just now does not make up for earlier times.
                saved = datetime.fromisoformat(modified) if modified and "cron" in config else None
                slot = active_slot(config, now, max(since, saved) if since and saved else None)
            except (KeyError, TypeError, ValueError, OSError) as error:
                # One unusable schedule must not hold up the others.
                if (key,raw) not in _unusable_schedules:
                    _unusable_schedules.add((key,raw))
                    logging.error("Task %s has an unusable schedule: %r", name, error)
                continue
            if slot:
                con.execute("""INSERT OR IGNORE INTO task_runs(task,name,action,library,cause,slot,script)
                    VALUES(?,?,?,?,'Schedule',?,?)""", (key,name,action,library,slot,script))
    changed = False
    for _ in range(100):
        outcome = dispatch(con,data=data,db=db)
        if outcome is None:
            break
        changed |= outcome["success"]
    return changed


def snapshot(con, *, include_script_logs=True):
    from libraries import MANUAL_LIBRARY_UID

    def records(sql, args=()):
        cursor=con.execute(sql,args)
        fields=[d[0] for d in cursor.description]
        return [dict(zip(fields,row)) for row in cursor]
    definitions=records("SELECT * FROM system_tasks ORDER BY name,id")
    for definition in definitions:
        definition["schedule"]=json.loads(definition["schedule"])
        definition["enabled"]=bool(definition["enabled"])
        definition["libraryFilter"]=json.loads(definition.pop("library_filter"))
    return dict(definitions=definitions, runs=records("""
        SELECT id,name,action,cause,job,slot,queued,finished,status,
               CASE WHEN action='Run script' AND ?=0 THEN '' ELSE detail END AS detail
        FROM task_runs WHERE status!='Suppressed' ORDER BY id DESC LIMIT 100
    """, (include_script_logs,)),triggers=TRIGGERS,actions=ACTIONS,
        manualLibrary=dict(name="Manually Added",uid=MANUAL_LIBRARY_UID))


def start(db,wake,*,data=None):
    def run():
        first_tick = True
        while True:
            try:
                with closing(db()) as con:
                    if first_tick:
                        with con:
                            con.execute("BEGIN IMMEDIATE")
                            # A collision consumes the quarter for this scheduler run.
                            con.execute("DELETE FROM task_runs WHERE cause='Schedule' AND status='Suppressed'")
                        first_tick = False
                    if tick(con,data=data,db=db):
                        wake.set()
            except Exception:
                logging.exception("System task scheduler failed")
            time.sleep(2)
    thread=threading.Thread(target=run,daemon=True,name="system-tasks")
    thread.start()
    return thread
