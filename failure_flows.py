"""Default failure handler and persistent operator notifications."""
import elements
import native_notifications as native
import native_javascript
import native_shell
import native_web_request
from native_variables import Double, Single
import json
from string import Formatter
from contextlib import ExitStack, closing, contextmanager, nullcontext
from pathlib import Path, PurePosixPath
import os
import time
import threading
import shutil
import sqlite3
import subprocess
import tempfile
import logging
import file_properties
import re
from interchange import LOG_CONTAINS, LOG_IMAGE, PATTERN_MATCH, TYPES, normalize_part_names
import notification_delivery as outgoing

BATCH_SIZE = 40
handlers_ready = threading.Event()
ACTION_LEASE_SECONDS = 3600
ACTION_WORKERS = 3
DEFERRED_READY = """r.status IN ('Request pending','Function pending')
    OR (r.status IN ('Request sending','Function running') AND s.wake<=?)"""
SUSPENDED_ACTIONS = {
    "Request pending": ("NativeWebRequest",),
    "Request sending": ("NativeWebRequest",),
    "Function pending": ("NativeFunction", "NativeCommand"),
    "Function running": ("NativeFunction", "NativeCommand"),
    "Awaiting delivery": ("NativeNotification",),
    "Rendering": ("NativeCondition",),
}
FIELDS={"FailedElement","FlowName","FailureReason","Filename","JobId"}
WORKING_FILE = object()
LEGACY_NAMED_COMMAND_ERROR = "Failure Flow saved scripts require JavaScript"
ASSIGNMENTS_TABLE = "assigned_failure_runs"
ASSIGNMENTS_SCHEMA = """CREATE TABLE assigned_failure_runs(
    job TEXT PRIMARY KEY, run INTEGER NOT NULL UNIQUE, agent TEXT NOT NULL,
    handling_failure INTEGER NOT NULL DEFAULT 0, fields TEXT NOT NULL)"""
DISPATCH_GUARD_TABLE = "failure_dispatch_guard"
DISPATCH_GUARD_SCHEMA = "CREATE TABLE failure_dispatch_guard(job TEXT PRIMARY KEY)"
SCRATCH_COLUMNS = ("runner_context TEXT", "scratch_owned INTEGER NOT NULL DEFAULT 0")
RUN_COLUMNS = (*SCRATCH_COLUMNS, "owns_terminal_tasks INTEGER NOT NULL DEFAULT 0", "active_step TEXT")
ENTRY_STEP_COLUMN = "entry_step TEXT"
SCRATCH_CLEANUP_PREDICATE = "scratch_owned=1 AND status IN ('Complete','Failed','Cancelled')"
SCRATCH_CLEANUP_INDEX = f"""CREATE INDEX failure_scratch_cleanup ON failure_runs(id)
                   WHERE {SCRATCH_CLEANUP_PREDICATE}"""
TERMINAL_TASK_INDEX = "CREATE INDEX failure_task_ownership ON failure_runs(job, owns_terminal_tasks)"
RETIRED_SCRATCH_TABLE = "retired_failure_scratch"
RETIRED_SCRATCH_SCHEMA = """CREATE TABLE retired_failure_scratch(
                   job TEXT NOT NULL, runner TEXT NOT NULL, PRIMARY KEY(job,runner))"""
RETIRED_SCRATCH_TRIGGER = """CREATE TRIGGER retain_retired_failure_scratch
                   AFTER DELETE ON failure_runs WHEN OLD.scratch_owned=1 BEGIN
                       INSERT OR IGNORE INTO retired_failure_scratch VALUES
                            (OLD.job,json_extract(OLD.runner_context,'$.RunnerUid'));
                   END"""
MARKED_DEFAULTS = """SELECT f.id FROM failure_flows f
    JOIN flow_creation_order o ON o.kind=1 AND o.flow=f.id
    WHERE f.is_default=1"""
DEFAULT_FOR_EXECUTION = MARKED_DEFAULTS + " ORDER BY o.id LIMIT 1"
DEFAULT_FOR_LOOKUP = MARKED_DEFAULTS + " AND f.enabled=1 ORDER BY o.id LIMIT 1"
DEFAULT_DISPATCH_GUARDS = """NOT EXISTS (SELECT 1 FROM assigned_failure_runs WHERE job=NEW.id)
AND NOT EXISTS (SELECT 1 FROM failure_dispatch_guard WHERE job=NEW.id)"""
ACTIVE_DEFAULT_HANDLER = """
    SELECT COALESCE(pending.active_step, 'Startup')
    FROM failure_runs pending WHERE pending.job=j.id AND pending.owns_terminal_tasks=1
    AND pending.status NOT IN ('Complete','Failed','Cancelled')
"""
DEFAULT_TRIGGER = f"""CREATE TRIGGER on_job_failure AFTER UPDATE OF status ON jobs
WHEN NEW.status='Failed' AND OLD.status!='Failed'
AND {DEFAULT_DISPATCH_GUARDS} BEGIN
    INSERT INTO failure_runs(job,handler,steps,element,flow,reason,filename,owns_terminal_tasks,active_step)
    SELECT NEW.id,name,steps,OLD.stage,NEW.flow,NEW.stage,NEW.name,1,COALESCE(entry_step,'Flow Failure')
    FROM failure_flows
    WHERE id=({DEFAULT_FOR_EXECUTION});
END"""


def setup_assignment_storage(con):
    con.execute(ASSIGNMENTS_SCHEMA.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))


def setup(con):
    from flow_lifecycle import setup_creation_order, setup_type_links
    from job_events import setup as setup_events

    setup_events(con)
    file_properties.setup_workflow_metadata(con)
    outgoing.setup(con)
    setup_type_links(con)
    setup_assignment_storage(con)
    con.execute(DISPATCH_GUARD_SCHEMA.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))
    con.executescript("""
      CREATE TABLE IF NOT EXISTS failure_flows(id INTEGER PRIMARY KEY,name TEXT NOT NULL,steps TEXT NOT NULL,is_default INTEGER NOT NULL);
      CREATE TABLE IF NOT EXISTS failure_export_ids(handler INTEGER PRIMARY KEY,uid TEXT NOT NULL UNIQUE);
      INSERT OR IGNORE INTO failure_export_ids SELECT id,lower(hex(randomblob(16))) FROM failure_flows;
      CREATE TRIGGER IF NOT EXISTS assign_failure_export_id AFTER INSERT ON failure_flows BEGIN
        INSERT OR REPLACE INTO failure_export_ids VALUES(NEW.id,lower(hex(randomblob(16))));
      END;
      CREATE TRIGGER IF NOT EXISTS clear_failure_export_id AFTER DELETE ON failure_flows BEGIN
        DELETE FROM failure_export_ids WHERE handler=OLD.id;
      END;
      DROP INDEX IF EXISTS default_failure;
      CREATE TABLE IF NOT EXISTS failure_runs(id INTEGER PRIMARY KEY,job TEXT,handler TEXT,steps TEXT,element TEXT,
        flow TEXT,reason TEXT,filename TEXT,status TEXT DEFAULT 'Pending',created TEXT DEFAULT CURRENT_TIMESTAMP);
      CREATE TABLE IF NOT EXISTS failure_sleeps(run INTEGER PRIMARY KEY,wake REAL NOT NULL,
        next_position INTEGER,fields TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS failure_images(run INTEGER PRIMARY KEY, position INTEGER NOT NULL,
        arguments TEXT NOT NULL, result TEXT);
      CREATE TABLE IF NOT EXISTS notifications(id INTEGER PRIMARY KEY,job TEXT,message TEXT,seen INTEGER DEFAULT 0,
        created TEXT DEFAULT CURRENT_TIMESTAMP);
    """)
    columns = {row[1] for row in con.execute("PRAGMA table_info(failure_flows)")}
    if "enabled" not in columns:
        con.execute("ALTER TABLE failure_flows ADD COLUMN enabled INTEGER NOT NULL DEFAULT 1")
    if "entry_step" not in columns:
        con.execute(f"ALTER TABLE failure_flows ADD COLUMN {ENTRY_STEP_COLUMN}")
    columns = {row[1] for row in con.execute("PRAGMA table_info(failure_runs)")}
    for definition in RUN_COLUMNS:
        if definition.split()[0] not in columns:
            con.execute(f"ALTER TABLE failure_runs ADD COLUMN {definition}")
    con.execute(SCRATCH_CLEANUP_INDEX.replace("CREATE INDEX ", "CREATE INDEX IF NOT EXISTS ", 1))
    con.execute(TERMINAL_TASK_INDEX.replace("CREATE INDEX ", "CREATE INDEX IF NOT EXISTS ", 1))
    con.execute(RETIRED_SCRATCH_SCHEMA.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))
    con.execute(RETIRED_SCRATCH_TRIGGER.replace("CREATE TRIGGER ", "CREATE TRIGGER IF NOT EXISTS ", 1))
    setup_creation_order(con,"failure_flows")
    con.execute("DROP TRIGGER IF EXISTS on_job_failure")
    con.execute(DEFAULT_TRIGGER)
    columns={row[1] for row in con.execute("PRAGMA table_info(notifications)")}
    if "title" not in columns:
        con.execute("ALTER TABLE notifications ADD COLUMN title TEXT")
    if "severity" not in columns:
        con.execute("ALTER TABLE notifications ADD COLUMN severity TEXT")
    if "actions" not in columns:
        con.execute("ALTER TABLE notifications ADD COLUMN actions TEXT NOT NULL DEFAULT '{}'")


def validate(steps):
    if not isinstance(steps,list) or not steps:
        raise ValueError("Provide at least one failure action")
    script_parts = set()
    for position,step in enumerate(steps):
        if isinstance(step,dict) and "routes" in step:
            routes=step["routes"]
            if not isinstance(routes,dict) or any((port != "-1" and not str(port).isdigit()) or type(target) is not int
                    or not position < target < len(steps) for port,target in routes.items()):
                raise ValueError("Invalid failure action route")
        if isinstance(step,dict) and step.get("action") in ("NativeNotification","NativeLog","NativeSetVariable","NativeCondition","NativeTag","NativeSleep","NativeTerminal","NativeWebRequest","NativeFunction","NativeCommand"):
            native.validate(step)
            if step.get("action") == "NativeFunction" and native_javascript.name_from_element(step["kind"]):
                part = step["part"]
                if part in script_parts:
                    raise ValueError("Saved script nodes require distinct part identities")
                script_parts.add(part)
            continue
        if not isinstance(step,dict) or step.get("action") not in ("Log","Notify",*outgoing.PROVIDERS):
            raise ValueError("Choose a supported failure action")
        if "title" in step and (not isinstance(step["title"],str) or not 1<=len(step["title"])<=200):
            raise ValueError("Enter a failure notification title of 1 to 200 characters")
        text=step.get("message")
        if not isinstance(text,str) or not 1<=len(text)<=4096:
            raise ValueError("Enter a failure message")
        for _,key,spec,conversion in Formatter().parse(text):
            if key is not None and (key not in FIELDS or spec or conversion):
                raise ValueError("Unsupported failure variable or format")


def archive_handler(con,handler):
    name,steps,default,enabled=con.execute("SELECT name,steps,is_default,enabled FROM failure_flows WHERE id=?",(handler,)).fetchone()
    export_uid=con.execute("SELECT uid FROM failure_export_ids WHERE handler=?",(handler,)).fetchone()[0]
    imported=con.execute("SELECT uid,document,revisions FROM native_failure_imports WHERE handler=?",(handler,)).fetchone()
    working=con.execute("SELECT document FROM failure_working_documents WHERE handler=?",(handler,)).fetchone()
    revisions=con.execute("SELECT name,steps,document FROM failure_local_revisions WHERE handler=? ORDER BY id",(handler,))
    snapshot=dict(steps=steps,default=default,enabled=enabled,export_uid=export_uid,imported=list(imported) if imported else None,
                  working=working[0] if working else None,revisions=[list(row) for row in revisions])
    con.execute("INSERT INTO deleted_failure_flows(name,snapshot) VALUES(?,?)",(name,json.dumps(snapshot)))


def remove_handler(con, handler):
    from flow_lifecycle import Conflict
    from flow_packages import failure_catalog
    from public_workflows import failure_flow_callers

    if not con.in_transaction:
        con.execute("BEGIN IMMEDIATE")
    if document := failure_catalog(con).get(handler):
        if failure_flow_callers(con, {handler:document}).get(handler):
            raise Conflict("You cannot delete a blueprint that is in use.")
    archive_handler(con, handler)
    detach_handler(con, handler)


def detach_handler(con, handler):
    for table in ("failure_working_documents", "failure_local_revisions", "native_failure_imports"):
        con.execute(f"DELETE FROM {table} WHERE handler=?", (handler,))
    con.execute("DELETE FROM failure_flows WHERE id=?", (handler,))


def recover_handler(con,deleted_id):
    from flow_lifecycle import linked_id
    from uuid import UUID

    row=con.execute("SELECT name,snapshot FROM deleted_failure_flows WHERE id=?",(deleted_id,)).fetchone()
    if not row:
        raise ValueError("Unknown deleted failure handler")
    name,encoded=row
    saved=json.loads(encoded)
    imported=saved["imported"]
    public_uid=imported[0] if imported else saved["export_uid"]
    canonical=public_uid.replace("-","").lower()
    flow = linked_id(con, str(UUID(public_uid)))
    if flow is not None and con.execute("SELECT 1 FROM flows WHERE id=?", (flow,)).fetchone():
        raise native.RevisionConflict("A blueprint with this Noctiflux identifier already exists.")
    if con.execute("""SELECT 1 FROM native_failure_imports WHERE lower(replace(uid,'-',''))=?
                      UNION ALL SELECT 1 FROM failure_export_ids WHERE lower(replace(uid,'-',''))=?""",
                   (canonical,canonical)).fetchone():
        raise native.RevisionConflict("A handler with this Noctiflux identifier already exists.")
    default=saved["default"] and not con.execute("SELECT 1 FROM failure_flows WHERE is_default=1").fetchone()
    handler,=con.execute("INSERT INTO failure_flows(name,steps,is_default,enabled) VALUES(?,?,?,?) RETURNING id",
                         (name,saved["steps"],default,saved.get("enabled",1))).fetchone()
    con.execute("UPDATE failure_export_ids SET uid=? WHERE handler=?",(saved["export_uid"],handler))
    if imported:
        uid,doc,revisions=imported
        con.execute("INSERT INTO native_failure_imports VALUES(?,?,?,?)",(uid,handler,doc,revisions))
    if saved["working"]:
        native.store_working_document(con, handler, saved["working"])
    elif imported:
        native.store_entry_step(con, handler, json.loads(doc))
    for state in saved["revisions"]:
        native.record_revision(con,handler,state)
    con.execute("DELETE FROM deleted_failure_flows WHERE id=?",(deleted_id,))


def editor_state(con, handler):
    from hashlib import sha256
    from flow_packages import failure_catalog

    doc = failure_catalog(con).get(handler)
    if doc is None:
        raise ValueError("This failure handler has no editable graph.")
    stamp = sha256(json.dumps(doc,sort_keys=True,separators=(",",":")).encode()).hexdigest()
    return {"document":doc,"stamp":stamp}


def save_graph(con, obj):
    from flow_lifecycle import Conflict, linked_id
    from flow_packages import EMPTY_UID, failure_catalog
    import public_workflows as workflows

    doc = obj.get("document")
    if not isinstance(doc,dict) or doc.get("kind") != "failure":
        raise ValueError("Choose a failure blueprint.")
    identifier = workflows.uid(doc.get("id"))
    if identifier == EMPTY_UID:
        raise ValueError("Choose a failure handler identifier.")
    handler = obj.get("id")
    if handler is not None and (type(handler) is not int or handler < 1):
        raise ValueError("Unknown failure handler")
    con.execute("BEGIN IMMEDIATE")
    if handler is None:
        imported = con.execute("SELECT 1 FROM native_failure_imports WHERE uid=?", (identifier,)).fetchone()
        if imported or linked_id(con,identifier) is not None or any(
            existing["id"] == identifier for existing in (
                *failure_catalog(con).values(), *workflows.flow_catalog(con).values()
            )
        ):
            raise Conflict("A workflow already uses this identifier.")
        previous = None
        change = {**workflows.FLOW_DEFAULTS,"kind": "failure","id":identifier}
    else:
        state = editor_state(con,handler)
        previous = state["document"]
        if obj.get("stamp") != state["stamp"] or identifier != previous["id"]:
            raise Conflict("This handler changed. Reopen the graph to make your edits.")
        if previous["read_only"]:
            raise ValueError("This blueprint is read-only.")
        change = dict(previous)

    for key in ("name","description","tags","properties","steps","enabled","default"):
        if key in doc:
            change[key] = doc[key]
    if any(type(change[key]) is not bool for key in ("enabled","default")):
        raise ValueError("Choose valid failure handler settings.")
    tags = change.get("tags", [])
    if not isinstance(tags,list) or any(not isinstance(tag,str) for tag in tags):
        raise ValueError("Blueprint tags must be a list of strings.")
    description = change.get("description")
    if description is not None and not isinstance(description, str):
        raise ValueError("Enter a valid blueprint description.")
    properties = change.get("properties")
    if properties is not None and not isinstance(properties,dict):
        raise ValueError("Enter valid blueprint properties.")
    change["name"] = workflows.save_flow_name(con,workflows.valid_name(change.get("name")),
                                             handler,True,unique=False)
    change = workflows.flow_revision(normalize_part_names(change, authored=True),
                                     previous, bump_revision=True)
    return native.save_handler(con,handler,change)


def configure(con,obj):
    if obj.get("action")=="save-graph":
        return save_graph(con,obj)
    if obj.get("action")=="import":
        doc=obj.get("document")
        if not isinstance(doc,dict) or not isinstance(doc.get("name"),str) or not 1<=len(doc["name"].strip())<=200:
            raise ValueError("A named native failure handler is required")
        import uuid
        try:
            uuid.UUID(doc.get("id",""))
        except (ValueError,AttributeError,TypeError):
            raise ValueError("Native failure handler requires a valid Uid") from None
        con.execute("BEGIN IMMEDIATE")
        from flow_lifecycle import linked_id

        if linked_id(con, str(uuid.UUID(doc["id"]))) is not None:
            return "local edits; default update deferred"
        return native.import_handler(con,doc,None)
    if obj.get("action")=="recover":
        con.execute("BEGIN IMMEDIATE")
        return recover_handler(con,obj["id"])
    if obj.get("action")=="restore":
        con.execute("BEGIN IMMEDIATE")
        target = native.restore_revision(con,obj["id"],obj["index"],obj["stamp"])
        if target is not None:
            from public_workflows import restore_processing_revision

            restore_processing_revision(con, obj["id"], target)
        return
    if obj.get("action")=="read":
        con.execute("UPDATE notifications SET seen=1 WHERE id=?",(obj["id"],))
        return
    if obj.get("action") == "duplicate":
        con.execute("BEGIN IMMEDIATE")
        return native.duplicate_handler(con,obj["id"])
    if obj.get("action") in ("delete","default"):
        handler = obj["id"]
        con.execute("BEGIN IMMEDIATE")
        if not con.execute("SELECT 1 FROM failure_flows WHERE id=?",(handler,)).fetchone():
            raise ValueError("Unknown failure handler")
        if obj["action"] == "delete":
            remove_handler(con, handler)
        else:
            con.execute("UPDATE failure_flows SET is_default=0 WHERE is_default=1")
            con.execute("UPDATE failure_flows SET is_default=1 WHERE id=?",(handler,))
        return
    name=obj["name"].strip()
    if not 1<=len(name)<=200 or type(obj["default"]) is not bool:
        raise ValueError("Invalid failure handler settings")
    validate(obj["steps"])
    con.execute("BEGIN IMMEDIATE")
    if obj["default"]:
        con.execute("UPDATE failure_flows SET is_default=0 WHERE is_default=1")
    values=(name,json.dumps(obj["steps"]),obj["default"])
    if "id" in obj:
        current = native.handler_state(con,obj["id"])
        if current[0] != name or json.loads(current[1]) != obj["steps"]:
            native.record_revision(con,obj["id"],current)
        if not con.execute("UPDATE failure_flows SET name=?,steps=?,is_default=? WHERE id=?",(*values,obj["id"])).rowcount:
            raise ValueError("Unknown failure handler")
    else:
        con.execute("INSERT INTO failure_flows(name,steps,is_default) VALUES(?,?,?)",values)


def condition_output(step, fields, log=lambda message: None):
    from interchange import EXTENSION, FAIL_MATCH, MATCH, RANDOM
    from native_variables import SET, evaluate, expand
    kind = step.get("kind", SET)
    model = step["model"]
    if kind == EXTENSION:
        from graph import file_extension_output
        return file_extension_output(model,fields.get("file.path") or fields["Filename"],
                                     fields.get("file.original.path") or fields["Filename"])
    if kind == FAIL_MATCH:
        from graph import failure_match_output
        return failure_match_output(model,fields,fields.get("FailureReason"))
    if kind == RANDOM:
        from graph import random_output
        return random_output(model["outputs"])
    filename = PurePosixPath(str(fields["Filename"] or "").replace(chr(92),"/")).name
    if kind == MATCH:
        from file_properties import string_matches
        return 1 if string_matches(expand(model["value"],fields),filename) else 2
    return evaluate(kind,model,fields,log)


def local_notification_fields(fields):
    reason = fields.get("FailureReason")
    if isinstance(reason,str):
        return dict(fields,FailureReason=native.render(reason,fields))
    return fields


def failure_variables(filename, flow, element, lines):
    tail = "\n".join(lines) or "No log available"
    undated = re.sub(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d+ - ", "",
                     tail.replace("\r\n", "\n"), flags=re.MULTILINE)
    flow = flow if isinstance(flow, str) else "Unknown"
    element = element if isinstance(element, str) else "Unknown"
    prefix = f"Failed processing file {filename}\nFlow: {flow}\nNode: {element}\n"
    return {"fail.step": element, "fail.blueprint": flow, "fail.log": tail,
            "fail.log_plain": undated, "fail.message": prefix + tail,
            "fail.message_plain": prefix + undated}



def function_node(step):
    kind = step["kind"]
    count = native_javascript.output_count(kind,step["model"],step.get("outputs"))
    return {"id":step.get("part"), "native":kind, "model":step["model"], "ports":range(count)}


def named_script_bundle(con, steps):
    functions = [function_node(step) for step in steps if step["action"] == "NativeFunction"]
    if not any(native_javascript.name_from_element(node["native"]) for node in functions):
        return None
    try:
        return native_javascript.queue_bundle(con,[{"nodes":functions}],record_inline=True)
    except ValueError as error:
        return {"error":str(error)}

def library_plan(con, flow):
    from flow_lifecycle import failure_reference

    row = failure_reference(con, flow=flow)
    if row is None:
        return None
    uid, handler, name, steps = row
    actions = json.loads(steps)
    definition = {"assignedFailure":actions,"blueprint":{"id":uid,"kind": "failure","name":name}}
    if bundle := named_script_bundle(con,actions):
        definition["failureScriptBundle"] = bundle
    try:
        document = native.export_handler(con,handler)
    except ValueError:
        pass
    else:
        from agent_flow_plans import pin_failure_assignment

        definition = pin_failure_assignment(definition,{**document,"id":uid,"name":name})
    return name, json.dumps(definition)


def assignment(definition):
    return definition.get("assignedFailure") if isinstance(definition, dict) else None


def upgrade_saved_plans(con):
    native.refresh_step_names(con)
    restore_suspended_runner_steps(con)
    upgrade_assignment_plans(con)


def upgrade_assignment_plans(con):
    from agent_flow_plans import MARKER, pin_failure_assignment

    candidates = con.execute(f"""SELECT id,steps FROM jobs
        WHERE json_extract(steps,'$.assignedFailure') IS NOT NULL
        AND json_extract(steps,'$.{MARKER}') IS NULL""").fetchall()
    for job,encoded in candidates:
        definition = json.loads(encoded)
        root = definition["blueprint"]
        try:
            document = native.encode_handler(root["id"],root["name"],definition["assignedFailure"])
        except ValueError:
            continue
        bundle = definition.get("failureScriptBundle")
        if bundle is None or bundle.get("error")==LEGACY_NAMED_COMMAND_ERROR:
            if resolved := named_script_bundle(con,definition["assignedFailure"]):
                definition["failureScriptBundle"] = resolved
        updated = pin_failure_assignment(definition,document)
        if updated != json.loads(encoded):
            con.execute("UPDATE jobs SET steps=? WHERE id=?", (json.dumps(updated),job))


def record_native_execution(con, job, handler, steps, reason, element, status):
    con.execute("""INSERT INTO failure_runs(job,handler,steps,element,flow,reason,filename,status)
        SELECT id,COALESCE(?,flow),?,?,flow,?,name,? FROM jobs WHERE id=?""",
        (handler,json.dumps(steps),element,reason,status,job))


@contextmanager
def suppress_dispatch(con, job):
    added = con.execute("INSERT OR IGNORE INTO failure_dispatch_guard(job) VALUES(?)", (job,)).rowcount
    try:
        yield
    finally:
        if added:
            con.execute("DELETE FROM failure_dispatch_guard WHERE job=?", (job,))


def fail_without_dispatch(con, job, reason, result=""):
    with suppress_dispatch(con, job):
        con.execute("UPDATE jobs SET status='Failed',stage=?,result=? WHERE id=?", (reason,result,job))


def record_retained_source(con, job, *, size=None):
    from libraries import remember_output_path

    original = con.execute("SELECT path FROM job_sources WHERE job=?", (job,)).fetchone()
    if original:
        con.execute("UPDATE report_jobs SET output_bytes=COALESCE(?,input_bytes) WHERE job=?", (size,job))
        remember_output_path(con,job,original[0])


def record_explicit_failure(con, job, reason, *, retained=False, path=None, size=None, missing_working=False):
    from graph import valid_working_reference
    from libraries import remember_output_path
    from native_files import reported_file_path
    from reporting import record_folder_failure, record_missing_result

    if retained:
        retained_size = size if type(size) is int and 0 <= size < 2**63 else None
        record_retained_source(con, job, size=retained_size)
        size = None
    elif isinstance(path, str) and 0 < len(path) <= 4096 and type(size) is int and 0 <= size < 2**63:
        try:
            if not valid_working_reference(path):
                reported_file_path(path, relative=True)
        except ValueError:
            size = None
        else:
            remember_output_path(con, job, path)
            if missing_working and con.execute("""SELECT 1 FROM library_queue q
                    JOIN job_sources s ON s.job=q.job_id WHERE q.job_id=? AND q.library_id IS NOT NULL""",
                    (job,)).fetchone():
                record_missing_result(con, job, (path, size))
    else:
        size = None
    record_folder_failure(con, job, size, reason[:1200])


def record_command_output_failure(con, job, reason, path, size):
    from graph import valid_reported_working_file
    from reporting import record_missing_result

    record_explicit_failure(con, job, reason, path=path, size=size)
    if (valid_reported_working_file(path) and type(size) is int and 0 <= size < 2**63
            and con.execute("""SELECT 1 FROM job_sources s
                JOIN job_provenance p ON p.job=s.job WHERE s.job=? AND s.relative<>''
                AND COALESCE(json_extract(p.facts,'$.input_type'),'file')<>'folder'
                AND NOT EXISTS(SELECT 1 FROM drop_owners WHERE job=s.job)""", (job,)).fetchone()):
        # The worker's path is descriptive. Signed downloads reopen the queued
        # server original through its recorded directory identities.
        record_missing_result(con, job, (path, size), recover_selection=False)


def folder_source(con, job):
    row = con.execute("""SELECT s.path FROM job_provenance p JOIN job_sources s ON s.job=p.job
        WHERE p.job=? AND json_extract(p.facts,'$.input_type')='folder'""", (job,)).fetchone()
    return row[0] if row else None


def reject_folder(con, job, source):
    from reporting import publish_folder_original_size

    con.execute("INSERT INTO events(job,message) VALUES(?,?)",
                (job,"Library file does not exist: "+source))
    fail_without_dispatch(con,job,"")
    con.execute("UPDATE report_jobs SET input_bytes=0,output_bytes=NULL WHERE job=?", (job,))
    publish_folder_original_size(con, job, 0)


def script_scratch_path(folder, runner):
    from uuid import UUID

    return folder / (".failure-scratch-" + UUID(runner["RunnerUid"]).hex)


def bind_script_context(con, job, context, *, staged=None):
    if context := native_javascript.read_runner_context(context):
        pending = """SELECT id FROM failure_runs WHERE job=? AND status='Pending' ORDER BY id DESC LIMIT 1"""
        encoded = json.dumps(context)
        if getattr(con, "native_dml_returning", True):
            row = con.execute(f"""UPDATE failure_runs SET runner_context=? WHERE id=({pending})
                                  RETURNING id""", (encoded, job)).fetchone()
        else:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute(pending, (job,)).fetchone()
            if row:
                con.execute("UPDATE failure_runs SET runner_context=? WHERE id=?", (encoded, row[0]))
        if row and staged is not None:
            destination = script_scratch_path(staged.parent, context)
            try:
                staged.replace(destination)
            except OSError as error:
                logging.warning("Failure Flow scratch directory could not be moved: %s", error)
            else:
                try:
                    con.execute("UPDATE failure_runs SET scratch_owned=1,runner_context=? WHERE id=?",
                                (json.dumps({**context, "SplitScratch": True}), row[0]))
                except sqlite3.Error:
                    shutil.rmtree(destination, ignore_errors=True)
                    raise
                return destination
    return None


@contextmanager
def script_scratch_transaction():
    moved = []
    try:
        yield moved
    except BaseException:
        for path in moved:
            shutil.rmtree(path, ignore_errors=True)
        raise


def clean_script_scratch(con, data):
    rows = con.execute(f"""SELECT id,job,json_extract(runner_context,'$.RunnerUid') FROM failure_runs
        WHERE {SCRATCH_CLEANUP_PREDICATE} LIMIT ?""", (BATCH_SIZE,)).fetchall()
    retired = con.execute("SELECT job,runner FROM retired_failure_scratch LIMIT ?", (BATCH_SIZE,)).fetchall()
    for run, job, uid in rows + [(None, job, uid) for job, uid in retired]:
        if not job or Path(job).name != job or job in (".", ".."):
            continue
        try:
            folder = data / job
            path = script_scratch_path(folder, {"RunnerUid":uid})
            if folder.is_symlink():
                continue
            shutil.rmtree(path)
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
            logging.warning("Failure Flow scratch directory could not be removed: %s", error)
            continue
        with con:
            if run is None:
                con.execute("DELETE FROM retired_failure_scratch WHERE job=? AND runner=?", (job,uid))
            else:
                con.execute("UPDATE failure_runs SET scratch_owned=0 WHERE id=?", (run,))


def start_assignment(con, data, job, filename, encoded, agent, agent_name, message):
    if not encoded or '"assignedFailure"' not in encoded:
        return False
    definition = json.loads(encoded)
    steps = assignment(definition)
    if steps is None:
        return False

    from agents import path_overrides, profile, script_path_overrides, workflow_context
    from native_files import agent_mappings
    from libraries import original_relative, workflow_library_context
    from reporting import record_sizes
    from uuid import uuid4

    con.execute("UPDATE jobs SET status='Running',stage='' WHERE id=?", (job,))
    con.execute("UPDATE report_jobs SET agent=? WHERE job=?", (agent_name,job))
    con.execute("INSERT INTO events(job,message) VALUES(?,?)", (job,message))
    if source := folder_source(con,job):
        reject_folder(con,job,source)
        return True

    name, = con.execute("SELECT flow FROM jobs WHERE id=?", (job,)).fetchone()
    run, = con.execute("""INSERT INTO failure_runs(job,handler,steps,element,flow,reason,filename)
        VALUES(?,?,?,'Startup',?,'',?) RETURNING id""", (job,name,json.dumps(steps),name,filename)).fetchone()
    config = profile(con, agent)
    context = workflow_context(config, agent, workflow_library_context(con, job, filename))
    fields = dict(context.pop("globalVariables",{}))
    fields.update(context.pop("agentVariables",{}))
    fields.update(context.pop("customVariables",{}))
    for internal in ("RecycleBin", "Rehearsal"):
        context.pop(internal, None)
    fields.update(context)
    runner_name = "Internal Agent" if agent_name == "Local" else agent_name
    fields.update(AgentName=runner_name,NodeName=runner_name)
    if bundle := definition.get("failureScriptBundle"):
        fields[native_javascript.SCRIPTS] = bundle
    relative = original_relative(con,job)
    fields["libraryFile.RelativePath"] = fields["file.original.relative_name"] = relative
    from agent_workspace import stage_script_scratch

    folder = data / job
    with agent_mappings(path_overrides(config), script=script_path_overrides(config)):
        context = native_javascript.runner_context(str(uuid4()), folder, fields.get("library.path"), relative,
            plugin_names=["Basic"])
    with ExitStack() as guard:
        try:
            scratch = stage_script_scratch(guard, folder)
        except OSError as error:
            logging.warning("Failure Flow scratch directory could not be prepared: %s", error)
            scratch = None
        bind_script_context(con, job, context, staged=scratch)
    con.execute("INSERT INTO assigned_failure_runs(job,run,agent,fields) VALUES(?,?,?,?)",
                (job,run,agent,encode_fields(fields)))
    record_sizes(con,job,data/job)
    return True


def discard_assignment(con, job):
    row = con.execute("SELECT run FROM assigned_failure_runs WHERE job=?", (job,)).fetchone()
    if row is None:
        return False
    run, = row
    con.execute("UPDATE failure_runs SET status='Cancelled' WHERE id=?", (run,))
    con.execute("DELETE FROM failure_sleeps WHERE run=?", (run,))
    con.execute("DELETE FROM failure_images WHERE run=?", (run,))
    con.execute("""UPDATE outgoing_notifications SET status='Cancelled'
        WHERE run=? AND status='Pending'""", (run,))
    con.execute("DELETE FROM assigned_failure_runs WHERE job=?", (job,))
    return True


def finish_assignments(con):
    terminal = con.execute("""SELECT a.job,j.status,a.handling_failure,r.element,r.reason,r.filename,
           r.runner_context,r.scratch_owned,r.id
        FROM assigned_failure_runs a
        JOIN failure_runs r ON r.id=a.run LEFT JOIN jobs j ON j.id=a.job
        WHERE j.status IS NULL OR j.status!='Running' OR r.status IN ('Complete','Failed')""").fetchall()
    for job,state,handling_failure,element,reason,filename,runner_context,scratch_owned,previous_run in terminal:
        if state != "Running":
            if state == "Stopping":
                con.execute("UPDATE jobs SET status='Cancelled',stage='' WHERE id=?", (job,))
            discard_assignment(con,job)
            continue
        if not handling_failure:
            default = con.execute(f"SELECT name,steps FROM failure_flows WHERE id=({DEFAULT_FOR_EXECUTION})").fetchone()
            if default:
                handler, steps = default
                run, = con.execute("""INSERT INTO failure_runs(job,handler,steps,element,flow,reason,filename,runner_context,scratch_owned)
                    SELECT ?,?,?,?,flow,?,?,?,? FROM jobs WHERE id=? RETURNING id""",
                    (job,handler,steps,element,reason,filename,runner_context,scratch_owned,job)).fetchone()
                if scratch_owned:
                    con.execute("UPDATE failure_runs SET scratch_owned=0 WHERE id=?", (previous_run,))
                snapshot, = con.execute("SELECT fields FROM assigned_failure_runs WHERE job=?", (job,)).fetchone()
                fields = decode_fields(snapshot)
                fields.pop(native_javascript.SCRIPTS,None)
                con.execute("UPDATE assigned_failure_runs SET run=?,handling_failure=1,fields=? WHERE job=?",
                            (run,encode_fields(fields),job))
                continue
        con.execute("UPDATE jobs SET status='Failed',stage=?,result='' WHERE id=?", (reason,job))
        con.execute("UPDATE report_jobs SET output_bytes=COALESCE(output_bytes,input_bytes) WHERE job=?", (job,))
        con.execute("DELETE FROM assigned_failure_runs WHERE job=?", (job,))


def pattern_result(pattern, path, name):
    from graph import pattern_match

    messages, fields = [], {"file.path": path}
    try:
        port = pattern_match({"pattern": pattern}, fields, name, messages.append)
    except (OSError,ValueError,subprocess.SubprocessError) as exc:
        return {"error":str(exc),"messages":messages}
    return {"port":port,"messages":messages,"match":fields.get("PatternMatch")}


def render_pending_images(con):
    """Read images and match patterns, which can take long, while nothing holds the write lock."""
    from graph import image_log_entries
    pending = con.execute("SELECT run,position,arguments FROM failure_images WHERE result IS NULL ORDER BY run LIMIT ?",
                          (BATCH_SIZE,)).fetchall()
    for run,position,arguments in pending:
        arguments = json.loads(arguments)
        try:
            if isinstance(arguments,dict):
                result = pattern_result(**arguments)
            else:
                port,messages = image_log_entries(*arguments)
                result = {"port":port,"messages":messages}
        except (OSError,ValueError,subprocess.SubprocessError) as exc:
            result = {"error":str(exc)}
        with con:
            saved = con.execute("""UPDATE failure_images SET result=? WHERE run=? AND position=?
                                   AND result IS NULL""",(json.dumps(result),run,position))
            if saved.rowcount:
                con.execute("UPDATE failure_runs SET status='Sleeping' WHERE id=? AND status='Rendering'",(run,))


def encode_fields(fields):
    from graph import _RUN_IDENTITIES
    from native_plugins import metadata_payload

    metadata = metadata_payload(fields[_RUN_IDENTITIES]) if _RUN_IDENTITIES in fields else None
    if metadata and metadata["original"] is None and metadata["current"] is None:
        metadata = None
    parameters = fields.get(native_javascript.PARAMETERS)
    bundle = fields.get(native_javascript.SCRIPTS)
    selected = fields.get(WORKING_FILE)
    values = {key: value for key, value in fields.items() if isinstance(key,str)}
    web = {key: value for key, value in values.items()
           if isinstance(value, (Double, native_web_request.ResponseArray, native_web_request.ResponseObject))}
    script = {key: value for key, value in values.items()
              if isinstance(value, (native_javascript.ScriptArray, native_javascript.ScriptObject))}
    if not web and not script and parameters is None and bundle is None and selected is None and metadata is None:
        return json.dumps(values)
    regular = {key: value for key, value in values.items() if key not in web and key not in script}
    # Deserialize typed objects separately from legacy Single-precision variables.
    snapshot = [regular, json.dumps(web), json.dumps(script), json.dumps(parameters), json.dumps(bundle)]
    if selected is not None or metadata is not None:
        snapshot.append(selected)
    if metadata is not None:
        snapshot.append(metadata)
    return json.dumps(snapshot)


def decode_fields(encoded):
    snapshot = json.loads(encoded)
    if isinstance(snapshot, dict):
        return json.loads(encoded, parse_float=Single)
    regular, web = snapshot[:2]
    fields = json.loads(json.dumps(regular), parse_float=Single)
    fields.update({key: native_web_request.response_value(value)
                   for key, value in json.loads(web, parse_float=Double, parse_constant=Double).items()})
    if len(snapshot) >= 4:
        script, parameters = snapshot[2:4]
        fields.update({key: native_javascript.script_value(value) for key, value in json.loads(script).items()})
        if (parameters := json.loads(parameters)) is not None:
            fields[native_javascript.PARAMETERS] = parameters
    if len(snapshot) >= 5 and (bundle := json.loads(snapshot[4])) is not None:
        fields[native_javascript.SCRIPTS] = bundle
    if len(snapshot) >= 6 and snapshot[5] is not None:
        fields[WORKING_FILE] = snapshot[5]
    if len(snapshot) >= 7:
        from graph import _RUN_IDENTITIES
        from native_plugins import save_metadata_snapshot

        metadata = snapshot[6]
        identities = {"OriginalMetadataRevision":metadata["originalRevision"],
                      "MetadataRevision":metadata["currentRevision"]}
        save_metadata_snapshot(identities,metadata)
        fields[_RUN_IDENTITIES] = identities
    return fields


def execute_function(con, data, job, step, fields, log, *, properties=None, runner=None, scratch_owned=False):
    if not job or Path(job).name != job or job in (".",".."):
        raise ValueError("Job input is unavailable")
    original = data / job / "input"
    node = function_node(step)
    pinned = native_javascript.SCRIPTS in fields
    if not pinned:
        with con:
            fields[native_javascript.SCRIPTS] = native_javascript.queue_bundle(con,[{"nodes":[node]}]) or {}
    if properties is not None:
        fields[file_properties.ACCESS] = properties
    try:
        if error := fields[native_javascript.SCRIPTS].get("error"):
            raise ValueError(error)
        original_size = 0
        if original.is_file():
            original_size = original.stat().st_size
            fields.setdefault("file.size",original_size)
            fields.setdefault("file.original.size",original_size)
        selected = fields.get(WORKING_FILE)
        working = Path(selected["path"]) if selected and selected["path"] else original
        reference = selected["location"] if selected and selected["path"] is None else None
        from graph import JavaScriptWorkingFile

        from agent_workspace import SCRIPT_CWD, SCRIPT_TEMP

        scratch = script_scratch_path(original.parent, runner) if scratch_owned else None
        cwd = None
        if scratch is not None and runner.get("SplitScratch"):
            cwd = scratch / SCRIPT_CWD
            scratch = scratch / SCRIPT_TEMP
        changes = JavaScriptWorkingFile(working, original, fields, workspace=original.parent,
                                        last_valid_size=last_working_size(original_size, selected),
                                        temp=scratch, cwd=cwd, log=log, scratch_aliases=(runner["TempPath"], runner["TempPathHost"]) if scratch else (),
                                        path_mappings=runner.get("PathMappings") if runner is not None else None,
                                        path_separator=(chr(92) if runner["IsWindows"] else "/") if runner else None)
        try:
            port = native_javascript.evaluate(node, fields, working, original, log,
                                              working_reference=reference, failure_flow=True,
                                              working_file_access=changes.request, runner=runner)
        finally:
            if changes.changed:
                if changes.size is None:
                    selected = {"path": None, "location": changes.target, "size": 0}
                else:
                    target = str(original) if changes.target is None else changes.target
                    selected = select_working_file(original, target, fields)
                    if changes.scratch_target:
                        selected["location"] = changes.scratch_target
                selected["last_valid_size"] = changes.last_valid_size
                fields[WORKING_FILE] = selected
                set_working_fields(fields, selected)
        return port, changes.keep_previous
    finally:
        if properties is not None:
            fields.pop(file_properties.ACCESS, None)
        if not pinned:
            fields.pop(native_javascript.SCRIPTS,None)


def command_action(step, bundle):
    if step["action"] == "NativeCommand":
        return step
    script = native_javascript.saved_document(step.get("kind"),bundle)
    if script and script["language"]:
        return {"action":"NativeCommand","kind":native_shell.SAVED_SCRIPT_TYPES[script["language"]],
                "model":{"code":script["code"],"outputs":len(script["outputs"])},
                "script_name":script["name"]}
    return None


def command_readiness(step):
    language = native_shell.COMMAND_TYPES[step["kind"]]
    if language == 1 and os.name == "nt":
        return "Cannot run a shell file on Windows"
    if language in (2, 3) and os.name != "nt":
        script = ".bat" if language == 2 else "PowerShell"
        return f"Cannot run a {script} file on a non Windows system"
    if not native_shell.approved(step["model"]["code"], language):
        if name := step.get("script_name"):
            return f"Flow script needs an identical operator-installed copy: {name}"
        return "Script requires an identical operator-installed copy on this worker"
    return None


def set_working_fields(fields, selected):
    if selected["path"] is None:
        return
    name = Path(selected["location"])
    fields.update({
        "file.path": str(name), "file.name": name.name, "file.file_name": name.name,
        "file.stem": name.stem, "file.file_stem": name.stem,
        "file.path_stem": str(name.with_suffix("")), "file.extension": name.suffix,
        "ext": name.suffix, "file.size": selected["size"],
        "folder.name": name.parent.name, "folder.path": str(name.parent),
    })


def discard_working_copy(folder, selected):
    from native_files import leaf

    if selected is None or selected["path"] is None:
        return
    path = Path(selected["path"])
    if (path.parent.parent != folder or not path.parent.name.startswith(".failure-selected-")
            or not leaf(path.name) or path.parent.is_symlink()):
        return
    try:
        path.unlink(missing_ok=True)
        path.parent.rmdir()
    except OSError:
        pass


def last_working_size(original_size, selected):
    if selected:
        size = selected.get("last_valid_size",selected["size"])
        if size > 1:
            return size
    return original_size if original_size > 1 else 0


def select_working_file(original, target, fields):
    from graph import WORKING_REFERENCE, valid_working_reference
    from native_files import ScriptWorkingFile, leaf

    current = fields.get(WORKING_FILE)
    original_size = original.stat().st_size if original.is_file() else 0
    last_valid = last_working_size(original_size,current)
    target = str(target)
    if WORKING_REFERENCE.match(target):
        if not valid_working_reference(target):
            raise ValueError("Invalid logical working file")
        return {"path":None,"location":target,"size":0,"last_valid_size":last_valid}
    target = Path(target)
    if not target.is_absolute():
        target = original.parent / target
    if target == original:
        path, location, size = original, fields.get("file.original.path") or str(original), original.stat().st_size
    elif current and current["path"] and target == Path(current["path"]):
        path, location, size = target, current["location"], target.stat().st_size
    else:
        if not leaf(target.name):
            raise ValueError("Expected a regular working file")
        directory = Path(tempfile.mkdtemp(prefix=".failure-selected-",dir=original.parent))
        path = directory / target.name
        try:
            ScriptWorkingFile(str(target),True,False).run(original,path,target.name)
            location = path if target.is_relative_to(original.parent) else target
            size = path.stat().st_size
        except (OSError,ValueError):
            discard_working_copy(original.parent,{"path":str(path)})
            raise
    return {"path":str(path),"location":str(location),"size":size,
            "last_valid_size":size if size > 1 else last_valid}


def execute_command(data, job, step, fields, log):
    if data is None or not job or Path(job).name != job or job in (".",".."):
        raise ValueError("Job input is unavailable")
    if error := command_readiness(step):
        raise ValueError(error)
    model = step["model"]
    language = native_shell.COMMAND_TYPES[step["kind"]]
    folder = (data / job).resolve()
    original = folder / "input"
    current = fields.get(WORKING_FILE)
    working = Path(current["path"]) if current and current["path"] else original
    reference = current["location"] if current and current["path"] is None else None
    name = fields.get("file.name") or working.name
    fields.setdefault("temp",str(folder))
    original_size = original.stat().st_size if original.is_file() else 0
    fields.setdefault("file.size",original_size)
    fields.setdefault("file.original.size",original_size)
    origin = fields.get("file.original.path")
    if origin:
        original_name = PurePosixPath(origin.replace(chr(92),"/"))
        fields.setdefault("file.original.file_name",original_name.name)
        fields.setdefault("file.original.file_stem",original_name.stem)
    physical = (native_shell.script_input(working,original,name,model,)
                if reference is None and working.is_file() else nullcontext((working,None)))
    target, keep_previous = None, False
    with physical as (script_input,_):
        prepared = fields.copy()
        if not str(prepared.get("FailureReason") or "").strip():
            prepared.pop("FailureReason",None)
        port,target = native_shell.execute(language,model,script_input,original,prepared,
                                           source_name=origin,log=log,named=True,logical_working=reference is not None)
        if not 0 <= port <= model["outputs"]:
            raise ValueError(f"Unexpected output: {port}")
        if target is not None:
            selected = select_working_file(original,target,fields)
            fields[WORKING_FILE] = selected
            set_working_fields(fields,selected)
    return port, keep_previous


def current_failure_job(con, job, run):
    return con.execute("""
        SELECT 1 FROM jobs j WHERE j.id=? AND (
            (j.status='Failed' AND NOT EXISTS (
                 SELECT 1 FROM failure_runs newer WHERE newer.job=j.id AND newer.id>?))
            OR (j.status='Running' AND EXISTS (
                 SELECT 1 FROM assigned_failure_runs a WHERE a.job=j.id AND a.run=?))
        )""", (job,run,run)).fetchone() is not None


def owns_terminal_outcome(con, job, run):
    return con.execute("""
        SELECT 1 FROM jobs j WHERE j.id=? AND (
            (j.status='Failed' AND EXISTS (
                 SELECT 1 FROM failure_runs r WHERE r.id=? AND r.job=j.id AND r.owns_terminal_tasks=1))
            OR (j.status='Running' AND EXISTS (
                 SELECT 1 FROM assigned_failure_runs a WHERE a.job=j.id AND a.run=?))
        )""", (job, run, run)).fetchone() is not None


def published_step_name(label):
    if label in TYPES:
        return native.runner_step_title(label)
    return label


def runner_step_name(step):
    if isinstance(label := step.get("display_name"), str) and label.strip():
        return native.runner_label_text(label)
    kind = native.action_element(step)
    if kind is None:
        return step["action"]
    if script := native_javascript.name_from_element(kind):
        return "Script: " + script
    return native.runner_step_title(kind)


def suspended_runner_step(steps, status, wake, position, image_position):
    if status == "Sleeping" and wake > 0:
        # Old timers kept the destination, which can be shared by multiple Sleep nodes.
        names = set()
        for index, step in enumerate(steps):
            if step.get("action") != "NativeSleep":
                continue
            routes = step.get("routes")
            if position == (index + 1 if routes is None else routes.get("1")):
                names.add(runner_step_name(step))
        if names:
            return next(iter(names)) if len(names) == 1 else "Sleep"
        return None
    # Image rendering can finish before the runner consumes its saved result.
    if status == "Sleeping" and position is not None and position == image_position:
        status = "Rendering"
    if status not in SUSPENDED_ACTIONS or type(position) is not int or not 0 <= position < len(steps):
        return None
    step = steps[position]
    if step.get("action") not in SUSPENDED_ACTIONS[status]:
        return None
    if status == "Rendering" and step.get("kind") != LOG_IMAGE:
        return None
    return runner_step_name(step)


def restore_suspended_runner_steps(con):
    saved = con.execute("""SELECT r.id,r.steps,r.status,s.wake,s.next_position,i.position
        FROM failure_runs r JOIN failure_sleeps s ON s.run=r.id JOIN jobs j ON j.id=r.job
        LEFT JOIN failure_images i ON i.run=r.id
        WHERE r.owns_terminal_tasks=1 AND r.active_step IS NULL AND j.status='Failed'""").fetchall()
    for run, steps, status, wake, position, image_position in saved:
        name = suspended_runner_step(json.loads(steps), status, wake, position, image_position)
        if name is not None:
            con.execute("UPDATE failure_runs SET active_step=? WHERE id=? AND active_step IS NULL", (name, run))


def report_working_selection(con, job, run, selected):
    from libraries import remember_output_path

    if not current_failure_job(con, job, run):
        return
    remember_output_path(con, job, selected["location"])
    size = selected.get("last_valid_size", selected["size"])
    con.execute("UPDATE report_jobs SET output_bytes=? WHERE job=?", (size, job))


def write_handler_diagnostics(con, job, run, messages, reason="", *, source="runner"):
    if not messages and not reason:
        return
    created, incoming_reason = con.execute("SELECT created,reason FROM failure_runs WHERE id=?", (run,)).fetchone()
    boundary = created
    if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='report_jobs'").fetchone():
        attempt = con.execute("SELECT started FROM report_jobs WHERE job=?", (job,)).fetchone()
        if attempt and attempt[0]:
            # Runner events can still have whole-second timestamps.
            boundary = attempt[0].partition(".")[0]
    summary = None
    if incoming_reason:
        text = "Final Failure Reason: " + incoming_reason
        summary = con.execute("""SELECT rowid,message FROM events WHERE job=? AND source='runner' AND stamp>=?
            AND (message=? OR substr(message,1,?)=?) ORDER BY rowid DESC LIMIT 1""",
            (job, boundary, text, len(text)+2, text+" [")).fetchone()
    final = None
    if summary:
        con.execute("DELETE FROM events WHERE rowid=?", (summary[0],))
        final = summary[1]
    if reason:
        final = "Final Failure Reason: " + reason
    rows = [(job, message, source) for message in messages]
    if final:
        rows.append((job, final, "runner"))
    con.executemany("INSERT INTO events(job,message,source) VALUES(?,?,?)", rows)


def dispatch_deferred_action(con, data, *, db=None):
    from graph import ScriptFlowFailure, _RUN_IDENTITIES
    from native_plugins import metadata_payload

    now = time.time()
    with con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute(f"""SELECT r.id,r.job,r.handler,r.steps,r.status,s.next_position,s.fields,r.runner_context,r.scratch_owned
            FROM failure_runs r JOIN failure_sleeps s ON s.run=r.id
            WHERE {DEFERRED_READY} ORDER BY r.id LIMIT 1""", (now,)).fetchone()
        if row is None:
            return False
        run, job, handler, steps, status, position, snapshot, runner_context, scratch_owned = row
        function = status.startswith("Function ")
        running = "Function running" if function else "Request sending"
        lease = now + ACTION_LEASE_SECONDS
        con.execute("UPDATE failure_sleeps SET wake=? WHERE run=?", (lease,run))
        con.execute("UPDATE failure_runs SET status=? WHERE id=?", (running,run))

    def property_access(action, name, value):
        with closing(db()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            active = connection.execute("""SELECT 1 FROM failure_sleeps s JOIN failure_runs r ON r.id=s.run
                WHERE s.run=? AND s.wake=? AND r.status=?""", (run, lease, running)).fetchone()
            if not active or not current_failure_job(connection, job, run):
                raise ValueError("The failure handler action is no longer active")
            return file_properties.access(connection, job, action, name, value)

    step = json.loads(steps)[position]
    fields = decode_fields(snapshot)
    bundle = fields.get(native_javascript.SCRIPTS)
    command = command_action(step,bundle)
    previous = fields.get(WORKING_FILE)
    keep_previous = True
    messages = []
    script_messages = []
    failure_detail = None
    script_reason = ""
    script_failed = False
    port = -1
    if status == running:
        # An abandoned action may have had effects before the worker stopped.
        messages.append(("Function" if function else "Web Request") + " outcome is unknown")
    else:
        try:
            if (function and native_javascript.name_from_element(step.get("kind"))
                    and (bundle is None or bundle.get("error")==LEGACY_NAMED_COMMAND_ERROR)):
                with con:
                    bundle = named_script_bundle(con,[step])
                fields[native_javascript.SCRIPTS] = bundle
                command = command_action(step,bundle)
            if command:
                port,keep_previous = execute_command(data,job,command,fields,messages.append)
            elif function:
                port,keep_previous = execute_function(con,data,job,step,fields,script_messages.append,
                                                       properties=property_access if db else None,
                                                       runner=json.loads(runner_context) if runner_context else None,
                                                       scratch_owned=bool(scratch_owned))
            else:
                request_fields = dict(fields)
                if not str(request_fields.get("FailureReason") or "").strip():
                    request_fields.pop("FailureReason", None)
                try:
                    port = native_web_request.execute(step["model"], request_fields, messages.append)
                finally:
                    fields.update(request_fields)
        except (ValueError, OverflowError, OSError, subprocess.SubprocessError) as exc:
            if function:
                failure_detail = str(exc)
            if isinstance(exc, ScriptFlowFailure):
                script_reason = exc.reported_reason
                script_failed = True
            elif not messages or messages[-1] != "Error: "+str(exc):
                messages.append(str(exc))

    selected = fields.get(WORKING_FILE)
    routes = step.get("routes")
    next_position = routes.get(str(port)) if routes is not None else (position+1 if port == 1 else None)
    new_status = "Failed" if port == -1 and next_position is None else "Sleeping"
    if script_failed and new_status == "Failed":
        name = "ScriptNode" if native_javascript.name_from_element(step.get("kind")) else "Function"
        script_messages.append("Flow Element returned error code: " + name)
    with con:
        con.execute("BEGIN IMMEDIATE")
        current = con.execute("""SELECT 1 FROM failure_sleeps s JOIN failure_runs r ON r.id=s.run
            WHERE s.run=? AND s.wake=? AND r.status=?""", (run,lease,running)).fetchone()
        if current:
            if function and status != running and _RUN_IDENTITIES in fields and current_failure_job(con, job, run):
                metadata = metadata_payload(fields[_RUN_IDENTITIES])
                file_properties.store_workflow_metadata(
                    con, job, metadata["original"], metadata["current"], context=metadata,
                )
            if function and selected is not None and selected != previous:
                report_working_selection(con, job, run, selected)
            if script_failed or script_messages:
                if current_failure_job(con, job, run):
                    write_handler_diagnostics(con, job, run, script_messages, script_reason)
                    if script_reason:
                        con.execute("UPDATE failure_runs SET reason=? WHERE id=?", (script_reason, run))
                        con.execute("UPDATE jobs SET stage=? WHERE id=? AND status='Failed'", (script_reason, job))
                        from reporting import record_folder_failure

                        record_folder_failure(con, job, None, script_reason[:1200])
                        con.execute("INSERT INTO events(job,message) VALUES(?,?)", (job, script_reason))
            con.executemany("INSERT INTO events(job,message) VALUES(?,?)",
                            [(job,handler+" · "+message) for message in messages])
            if new_status == "Failed":
                con.execute("DELETE FROM failure_sleeps WHERE run=?", (run,))
            else:
                con.execute("UPDATE failure_sleeps SET wake=0,next_position=?,fields=? WHERE run=?",
                            (next_position,encode_fields(fields),run))
            con.execute("UPDATE failure_runs SET status=? WHERE id=?", (new_status,run))
            if failure_detail and command:
                con.execute("UPDATE failure_runs SET reason=? WHERE id=?", (failure_detail,run))
                con.execute("UPDATE jobs SET stage=? WHERE id=? AND status='Failed'", (failure_detail,job))
            if new_status == "Failed" and failure_detail:
                if not command and not script_reason:
                    con.execute("""UPDATE failure_runs SET reason=? WHERE id=? AND EXISTS(
                        SELECT 1 FROM assigned_failure_runs WHERE run=? AND handling_failure=0)""",
                        (failure_detail,run,run))
                con.execute("UPDATE assigned_failure_runs SET fields=? WHERE run=? AND handling_failure=0",
                            (encode_fields(fields),run))
    if function and selected is not None and (previous is None or selected["path"] != previous["path"]):
        folder = (data / job).resolve()
        if not current:
            discard_working_copy(folder,selected)
        elif not keep_previous:
            discard_working_copy(folder,previous)
    return True


def tick(con):
    from graph import _RUN_IDENTITIES
    from native_plugins import save_metadata_snapshot

    render_pending_images(con)
    with con:
        con.execute("BEGIN IMMEDIATE")
        finish_assignments(con)
        pending=con.execute("""SELECT r.id,r.job,r.handler,r.steps,r.element,r.flow,r.reason,r.filename,
            s.run,s.next_position,s.fields,d.status,a.handling_failure,a.fields,r.owns_terminal_tasks
            FROM failure_runs r LEFT JOIN failure_sleeps s ON s.run=r.id
            LEFT JOIN assigned_failure_runs a ON a.run=r.id
            LEFT JOIN outgoing_notifications d ON r.status='Awaiting delivery' AND d.run=r.id AND d.step=s.next_position
            WHERE (r.status='Awaiting delivery' AND d.status NOT IN ('Pending','Sending')) OR r.status='Pending' OR (r.status='Sleeping' AND s.wake<=?) ORDER BY r.id LIMIT ?""",
            (time.time(),BATCH_SIZE)).fetchall()
        for (id_,job,handler,steps,element,flow,reason,filename,sleep_run,resume,saved_fields,
             delivery_status,handling_failure,assignment_fields,owns_tasks) in pending:
            actions=json.loads(steps)
            if sleep_run is not None:
                fields=decode_fields(saved_fields)
                next_position=resume
                if delivery_status is not None:
                    port = "1" if delivery_status == "Delivered" else "2"
                    routes = actions[resume].get("routes")
                    next_position = routes.get(port) if routes is not None else (resume+1 if port=="1" else None)
                con.execute("DELETE FROM failure_sleeps WHERE run=?",(id_,))
            else:
                fields=decode_fields(assignment_fields) if assignment_fields is not None else {}
                if _RUN_IDENTITIES not in fields:
                    metadata = file_properties.read_workflow_metadata_context(con, job)
                    if metadata is not None:
                        identities = {"OriginalMetadataRevision": metadata["originalRevision"],
                                      "MetadataRevision": metadata["currentRevision"]}
                        save_metadata_snapshot(identities, metadata)
                        fields[_RUN_IDENTITIES] = identities
                selected = fields.get(WORKING_FILE)
                carried = {}
                if selected and selected["path"] is None:
                    carried = {key:value for key,value in fields.items() if isinstance(key,str)
                               and (key == "ext" or key.startswith(("file.","folder."))
                                    and not key.startswith(("file.original.","folder.original.")))}
                if native_javascript.SCRIPTS not in fields:
                    if bundle := named_script_bundle(con,actions):
                        fields[native_javascript.SCRIPTS] = bundle
                fields.update(JobId=job,Filename=filename,FailedElement=element,FlowName=flow,FailureReason=reason)
                if assignment_fields is not None and not reason:
                    fields["FailureReason"] = " "
                has_sources=con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='job_sources'").fetchone()
                source=con.execute("SELECT path FROM job_sources WHERE job=?",(job,)).fetchone() if has_sources else None
                fields["file.path"]=fields["file.original.path"]=source[0] if source else filename
                current = PurePosixPath(str(fields["file.path"]).replace(chr(92),"/"))
                for prefix in ("file.","file.original."):
                    fields[prefix+"name"] = current.name
                    fields[prefix+"stem"] = current.stem
                    fields[prefix+"extension"] = current.suffix
                    if assignment_fields is not None:
                        fields[prefix+"file_name"] = current.name
                        fields[prefix+"file_stem"] = current.stem
                        fields[prefix+"path_stem"] = str(current).removesuffix(current.suffix)
                if assignment_fields is not None:
                    size, = con.execute("SELECT input_bytes FROM report_jobs WHERE job=?", (job,)).fetchone()
                    fields["file.size"] = fields["file.original.size"] = size
                    for prefix in ("folder.","folder.original."):
                        fields[prefix+"name"] = current.parent.name
                        fields[prefix+"path"] = str(current.parent)
                if selected:
                    set_working_fields(fields,selected)
                    fields.update(carried)
                history = con.execute("SELECT message FROM events WHERE job=? ORDER BY rowid DESC LIMIT 10", (job,)).fetchall()
                lines = "\n".join(row[0] for row in reversed(history)).split("\n")[-10:]
                fields.update(failure_variables(filename, flow, element, lines))
                fields["FailedNode"] = element
                next_position=0
            for position,step in enumerate(actions):
                if position != next_position:
                    continue
                if owns_tasks and step["action"] != "NativeLinkExit":
                    con.execute("UPDATE failure_runs SET active_step=? WHERE id=?", (runner_step_name(step), id_))
                if handling_failure == 0:
                    kind = step.get("kind",step["action"])
                    script = native_javascript.saved_document(kind,fields.get(native_javascript.SCRIPTS))
                    element = "Script: "+script["name"] if script else elements.short(kind)
                routes=step.get("routes")
                next_position=position+1 if routes is None else routes.get("1")

                if step["action"] == "NativeLinkExit":
                    status = step["result"]
                    if owns_terminal_outcome(con, job, id_):
                        write_handler_diagnostics(con, job, id_, (handler + " · " + step["diagnostic"],),
                                                  source="legacy")
                        if status == "Complete":
                            con.execute("DELETE FROM assigned_failure_runs WHERE job=? AND run=?", (job, id_))
                            con.execute("""UPDATE jobs SET status='Complete',
                                stage=CASE WHEN status='Running' THEN ? ELSE stage END WHERE id=?""", (reason, job))
                            con.execute("UPDATE report_jobs SET output_bytes=COALESCE(output_bytes,input_bytes) WHERE job=?",
                                        (job,))
                    con.execute("UPDATE failure_runs SET status=? WHERE id=?", (status, id_))
                    break
                if step["action"]=="NativeTerminal":
                    from interchange import FAIL
                    status = "Complete"
                    if step["kind"] == FAIL:
                        status = "Failed"
                        from native_variables import expand
                        reason = step["model"].get("reason") or "Flow failed"
                        detail = expand(reason,fields)
                        if detail != reason:
                            con.execute("INSERT INTO events(job,message) VALUES(?,?)",
                                        (job,handler+" · Info: Failing flow: "+detail))
                        con.execute("INSERT INTO events(job,message) VALUES(?,?)",(job,handler+" · "+reason))
                    if handling_failure == 0 and status == "Failed":
                        con.execute("UPDATE failure_runs SET status=?,reason=? WHERE id=?",
                                    (status,reason,id_))
                    else:
                        con.execute("UPDATE failure_runs SET status=? WHERE id=?",(status,id_))
                    break
                if step["action"]=="NativeSleep":
                    delay=step["model"].get("milliseconds",0)
                    if not 1 <= delay <= 3600000:
                        con.execute("INSERT INTO events(job,message) VALUES(?,?)",
                                    (job,handler+" · Milliseconds must be between 1 and 3,600,000"))
                        if routes is not None and "-1" in routes:
                            next_position=routes["-1"]
                            continue
                        con.execute("UPDATE failure_runs SET status='Failed' WHERE id=?",(id_,))
                        break
                    wake=time.time()+delay/1000
                    con.execute("INSERT INTO failure_sleeps VALUES(?,?,?,?)",(id_,wake,next_position,encode_fields(fields)))
                    con.execute("UPDATE failure_runs SET status='Sleeping' WHERE id=?",(id_,))
                    break
                if step["action"] in ("NativeWebRequest","NativeFunction","NativeCommand"):
                    pending_status = "Request pending" if step["action"] == "NativeWebRequest" else "Function pending"
                    con.execute("INSERT INTO failure_sleeps VALUES(?,0,?,?)",(id_,position,encode_fields(fields)))
                    con.execute("UPDATE failure_runs SET status=? WHERE id=?",(pending_status,id_))
                    break
                if step["action"]=="NativeTag":
                    model=step["model"]
                    file_properties.access(con,job,"replace-tags" if model.get("replace") else "append-tags",
                                           None,model.get("tags") or [])
                    continue
                if step["action"] in ("NativeSetVariable","NativeCondition"):
                    try:
                        if step.get("kind")==PATTERN_MATCH and not step["model"].get("pattern"):
                            port=1
                        elif step.get("kind") in (LOG_IMAGE,PATTERN_MATCH):
                            saved = con.execute("SELECT result FROM failure_images WHERE run=? AND position=?",
                                                (id_,position)).fetchone()
                            if saved is None:
                                if step["kind"]==PATTERN_MATCH:
                                    name = PurePosixPath(str(fields["Filename"] or "").replace(chr(92),"/")).name
                                    args = {"pattern":step["model"]["pattern"],"path":fields["file.path"],"name":name}
                                else:
                                    from native_variables import expand
                                    db_file = con.execute("PRAGMA database_list").fetchone()[2]
                                    if not db_file or not job or Path(job).name != job or job in (".",".."):
                                        raise ValueError("Job input is unavailable")
                                    original = Path(db_file).parent/job/"input"
                                    target = expand(step["model"].get("image_file") or "",fields)
                                    args = [target,str(original),str(original),fields["file.original.path"],fields["file.path"]]
                                con.execute("INSERT INTO failure_images VALUES(?,?,?,NULL)",(id_,position,json.dumps(args)))
                                con.execute("INSERT INTO failure_sleeps VALUES(?,0,?,?)",(id_,position,encode_fields(fields)))
                                con.execute("UPDATE failure_runs SET status='Rendering' WHERE id=?",(id_,))
                                break
                            result = json.loads(saved[0])
                            con.execute("DELETE FROM failure_images WHERE run=?",(id_,))
                            if step["kind"]==PATTERN_MATCH:
                                for detail in result.get("messages",()):
                                    con.execute("INSERT INTO events(job,message) VALUES(?,?)",(job,handler+" · "+detail))
                                if result.get("match") is not None:
                                    fields["PatternMatch"] = result["match"]
                            if "error" in result:
                                raise ValueError(result["error"])
                            port = result["port"]
                            for detail in result["messages"] if step["kind"]==LOG_IMAGE else ():
                                message = detail+" ["+handler+"]" if port==1 else handler+" · "+detail
                                con.execute("INSERT INTO events(job,message) VALUES(?,?)",(job,message))
                        elif step.get("kind")==LOG_CONTAINS:
                            from graph import log_contains
                            history=con.execute("SELECT message FROM events WHERE job=? ORDER BY rowid",(job,))
                            lines=(line for (message,) in history
                                   for line in re.sub(r" \[[^\[\]\n]+\]$","",message.removeprefix(handler+" · ")).splitlines())
                            port,detail=log_contains(step["model"],fields,lines)
                            con.execute("INSERT INTO events(job,message) VALUES(?,?)",(job,handler+" · "+detail))
                        else:
                            def log_condition(message):
                                con.execute("INSERT INTO events(job,message) VALUES(?,?)",(job,handler+" · "+message))
                            port=condition_output(step,fields,log_condition)
                        if routes is not None:
                            next_position=routes.get(str(port))
                    except (ValueError,OverflowError,OSError,subprocess.SubprocessError) as exc:
                        con.execute("INSERT INTO events(job,message) VALUES(?,?)",(job,handler+" · "+str(exc)))
                        if routes is not None and "-1" in routes:
                            next_position=routes["-1"]
                            continue
                        con.execute("UPDATE failure_runs SET status='Failed' WHERE id=?",(id_,))
                        break
                    continue
                if step["action"]=="NativeLog":
                    from interchange import LOG_VARIABLES
                    from native_variables import expand, log_variables
                    model=step["model"]
                    if step["kind"]==LOG_VARIABLES:
                        message="Info: "+log_variables(fields,model.get("recursive",False))
                    else:
                        level=("Error","Warning","Info","Debug",None)[model.get("log_type",0)]
                        if level is None:
                            continue
                        message=level+": "+expand(model.get("message") or "",fields)
                elif step["action"]=="NativeNotification":
                    model=step["model"]
                    if step["provider"]=="Email":
                        import native_email
                        if not model.get("recipients"):
                            con.execute("INSERT INTO events(job,message) VALUES(?,?)",(job,handler+" · No recipients configured"))
                            if routes and "-1" in routes:
                                next_position=routes["-1"]
                                continue
                            con.execute("UPDATE failure_runs SET status='Failed' WHERE id=?",(id_,))
                            break
                        title,message = native_email.content(model,fields)
                    else:
                        notification_fields = local_notification_fields(fields) if step["provider"] == "Local" else fields
                        message=native.render(model.get("message") or "",notification_fields)
                        title=native.render(model.get("title",""),notification_fields)
                    if step["provider"]=="Local":
                        severity=file_properties.NOTIFICATION_LEVELS[model.get("notification_type",0)]
                        con.execute("INSERT INTO notifications(job,title,message,severity) VALUES(?,?,?,?)",
                                    (job,title,message,severity))
                    else:
                        outgoing.enqueue(con,id_,position,step["provider"],title,message)
                        con.execute("INSERT OR IGNORE INTO native_notification_payloads VALUES(?,?,?)",(id_,position,json.dumps(model)))
                else:
                    message_fields = local_notification_fields(fields) if step["action"] == "Notify" else fields
                    message = step["message"].format_map(message_fields)
                if step["action"] in outgoing.PROVIDERS:
                    outgoing.enqueue(con,id_,position,step["action"],step.get("title",handler),message)
                if step["action"]=="Notify":
                    title = native.render(step.get("title",handler),message_fields)
                    con.execute("INSERT INTO notifications(job,title,message,severity) VALUES(?,?,?,?)",
                                (job,title,message,file_properties.NOTIFICATION_LEVELS[0]))
                text = handler + " · " + message
                if step["action"] == "NativeLog" and current_failure_job(con, job, id_):
                    write_handler_diagnostics(con, job, id_, (text,), source="legacy")
                else:
                    con.execute("INSERT INTO events(job,message) VALUES(?,?)", (job, text))
                if step["action"]=="NativeNotification" and step["provider"]!="Local":
                    con.execute("INSERT INTO failure_sleeps(run,wake,next_position,fields) VALUES(?,0,?,?)",
                                (id_,position,encode_fields(fields)))
                    con.execute("UPDATE failure_runs SET status='Awaiting delivery' WHERE id=?",(id_,))
                    break
            else:
                con.execute("UPDATE failure_runs SET status='Complete' WHERE id=?",(id_,))
            if handling_failure == 0:
                con.execute("UPDATE failure_runs SET element=? WHERE id=?", (element,id_))
                con.execute("UPDATE assigned_failure_runs SET fields=? WHERE run=?", (encode_fields(fields),id_))
        finish_assignments(con)
    return len(pending)


def snapshot(con,include_admin=False,*,documents=None):
    from flow_packages import failure_catalog
    from public_workflows import failure_flow_callers

    callers = failure_flow_callers(con, failure_catalog(con) if documents is None else documents)
    def rows(sql):
        cursor=con.execute(sql)
        keys=[c[0] for c in cursor.description]
        return [dict(zip(keys,row)) for row in cursor]
    flows=rows(f"""SELECT f.id,f.name,f.steps,f.is_default,f.enabled,
                  EXISTS(SELECT 1 FROM native_failure_imports i WHERE i.handler=f.id) AS imported,
                  f.id=({DEFAULT_FOR_EXECUTION}) AS active_default
                  FROM failure_flows f ORDER BY name""")
    for flow in flows:
        flow["steps"]=json.loads(flow["steps"])
        flow["used_by"]=callers.get(flow["id"], [])
        settings = {}
        for step in flow["steps"]:
            if step["action"] == "NativeNotification":
                settings.update(dict.fromkeys(native.CONFIG[step["provider"]]))
            elif step["action"] in outgoing.PROVIDERS:
                settings.update(dict.fromkeys(outgoing.configuration(step["action"])))
        flow["configuration"] = list(settings)
    deleted=rows("SELECT id,name,deleted FROM deleted_failure_flows ORDER BY id DESC") if include_admin else []
    return dict(flows=flows,deleted=deleted,deliveries=rows("SELECT id,run,provider,status FROM outgoing_notifications ORDER BY id DESC LIMIT 100"),notifications=rows("SELECT * FROM notifications ORDER BY id DESC LIMIT 100"),
                runs=rows("SELECT id,job,handler,status,created FROM failure_runs ORDER BY id DESC LIMIT 100"))


def release_interrupted_actions(con):
    """Let actions that the previous server process left running continue now, not when their lease ends."""
    con.execute("""UPDATE failure_sleeps SET wake=0 WHERE run IN
        (SELECT id FROM failure_runs WHERE status IN ('Request sending','Function running'))""")


def start(db, data):
    with closing(db()) as con, con:
        release_interrupted_actions(con)
    delivery_ready = threading.Event()
    action_ready = threading.Event()

    def run_handlers():
        while True:
            delay = 2
            try:
                with closing(db()) as con:
                    if tick(con) == BATCH_SIZE:
                        delay = 0
                    clean_script_scratch(con, data)
                    if con.execute("SELECT 1 FROM failure_images WHERE result IS NULL LIMIT 1").fetchone():
                        delay = 0
                    wake = con.execute("SELECT MIN(s.wake) FROM failure_sleeps s JOIN failure_runs r ON s.run=r.id WHERE r.status='Sleeping'").fetchone()[0]
                    if wake is not None:
                        delay = min(delay,max(0,wake-time.time()))
                    if con.execute("SELECT 1 FROM outgoing_notifications WHERE status='Pending' LIMIT 1").fetchone():
                        delivery_ready.set()
                    if con.execute(f"""SELECT 1 FROM failure_runs r JOIN failure_sleeps s ON s.run=r.id
                        WHERE {DEFERRED_READY} LIMIT 1""",
                        (time.time(),)).fetchone():
                        action_ready.set()
            except Exception:
                logging.exception("Failure handler could not complete")
            handlers_ready.wait(delay)
            handlers_ready.clear()

    def deliver():
        while True:
            delivery_ready.wait(2)
            delivery_ready.clear()
            try:
                while outgoing.dispatch(db):
                    pass
            except Exception:
                logging.exception("Failure notification dispatch could not complete")

    def deferred_actions():
        while True:
            action_ready.wait()
            action_ready.clear()
            try:
                with closing(db()) as con:
                    while dispatch_deferred_action(con, data, db=db):
                        pass
            except Exception:
                logging.exception("Failure action dispatch could not complete")

    # One slow script or request must not hold up the actions of other jobs.
    for number in range(ACTION_WORKERS):
        threading.Thread(target=deferred_actions,name=f"failure-actions-{number+1}",daemon=True).start()
    threading.Thread(target=deliver,name="failure-notifications",daemon=True).start()
    threading.Thread(target=run_handlers,name="failure-flows",daemon=True).start()
