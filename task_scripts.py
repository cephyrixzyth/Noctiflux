"""Version-compatible script records shared by tasks, workers and blueprints."""
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar, copy_context
from pathlib import Path
from queue import Empty, SimpleQueue
import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
from time import monotonic
from uuid import UUID, uuid4

import script_documents
import audit_log

ENGINE = Path(__file__).with_name("webhook_engine.mjs")
TIMEOUT = 10
FLOW_ABORT_GRACE = 20
FLOW_ABORT_POLL_INTERVAL = 5
FLOW_NO_OUTPUT_TIMEOUT = 600
FILE_TRANSFER_HOST_TIMEOUT = 30
SOURCE_LIMIT = 128*1024
AUDIT_FIELDS = {
    "name": None, "code": None, "type": audit_log.INT, "language": audit_log.INT,
    "description": None, "help": None, "author": None, "outputs": None, "parameters": None,
    "repository": audit_log.BOOL, "path": None,
}
ENGINE_MESSAGE_LIMIT = 16 * 1024 * 1024
SYSTEM_PROMISE_SYNTAX = re.compile(r"\b(?:Promise|async|queueMicrotask)\b")
_file_job = ContextVar("javascript_file_job", default=None)
_remote_function = ContextVar("javascript_remote_function", default=None)
_active_functions = set()
_active_functions_lock = threading.Lock()


@contextmanager
def local_file_workflow(job):
    token = _file_job.set(job)
    try:
        yield
    finally:
        _file_job.reset(token)


@contextmanager
def remote_file_workflow(function, revoked):
    token = _remote_function.set((function, revoked))
    try:
        yield
    finally:
        _remote_function.reset(token)


@contextmanager
def track_file_function():
    if (remote := _remote_function.get()) and remote[0] is not None:
        with remote[0]():
            yield
        return
    job = _file_job.get()
    if job is None:
        yield
        return
    with _active_functions_lock:
        _active_functions.add(job)
    try:
        yield
    finally:
        with _active_functions_lock:
            _active_functions.discard(job)


def file_function_running(job):
    with _active_functions_lock:
        return job in _active_functions


def script_environment():
    env = {"PATH": os.defpath}
    # Windows uses SystemRoot to load system components, including Node's CSPRNG.
    if os.name == "nt" and (system_root := os.environ.get("SystemRoot")):
        env["SystemRoot"] = system_root
    if "TZ" in os.environ:
        env["TZ"] = os.environ["TZ"]
    return env


def setup(con):
    con.execute("""
        CREATE TABLE IF NOT EXISTS task_scripts(
          uid TEXT PRIMARY KEY, name_key TEXT NOT NULL UNIQUE, document TEXT NOT NULL)
    """)


def scripts(con, kind=None):
    return [json.loads(row[0]) for row in con.execute("""
        SELECT document FROM task_scripts WHERE CAST(? AS INTEGER) IS NULL OR json_extract(document,'$.type')=?
        ORDER BY name_key
    """,(kind,kind))]


def shared_modules(con):
    return {"Shared/"+item["name"]:item["code"] for item in scripts(con,2)}


def system_script_modules(code):
    """Whether a System script can load Shared sources."""
    references, dynamic, _ = script_documents.module_references(code, flow=True)
    return bool(references or dynamic)


def needs_system_module_runtime(code, modules):
    """Detect scripts which need the extended System JavaScript worker."""
    from native_javascript import shared_key

    references, dynamic, _ = script_documents.module_references(code, flow=True)
    if dynamic or SYSTEM_PROMISE_SYNTAX.search(code) or script_documents.requires_extended_imports(code, references):
        return True
    pending = [shared_key(ref.specifier) for ref in references]
    seen = set()
    while pending:
        key = pending.pop()
        if key in seen or key not in modules:
            continue
        seen.add(key)
        source = modules[key]
        references, dynamic, _ = script_documents.module_references(source)
        if dynamic or SYSTEM_PROMISE_SYNTAX.search(source):
            return True
        pending.extend(shared_key(ref.specifier, key) for ref in references)
    return False


def invalidate_shared_checks(con):
    if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_preflight'").fetchone():
        from agent_preflight import SHARED_REVISION_PREFIX

        con.execute("DELETE FROM agent_preflight WHERE revision LIKE ?", (SHARED_REVISION_PREFIX + "%",))


def get(con, uid):
    row = con.execute("SELECT document FROM task_scripts WHERE uid=?", (uid,)).fetchone()
    return json.loads(row[0]) if row else None


def validate(code, *, kind=1, require_entry=False, language=0):
    if not isinstance(code,str) or len(code.encode())>SOURCE_LIMIT:
        raise ValueError("Supply script source up to 128 KiB")
    if language:
        return
    flow_program = kind == 0 and not require_entry
    if require_entry and not script_documents.has_flow_entry(code):
        raise ValueError("A Flow script needs a Script function")
    if kind == 2 or flow_program:
        program = code
    else:
        imports, body = script_documents.split_flow_imports(code)
        program = imports + "\n(function(){\n" + body + "\n});\n"
    try:
        result = subprocess.run([shutil.which("node") or "node", "--check", "--input-type=module"],
                                input=program.encode(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                timeout=TIMEOUT, env=script_environment())
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError("JavaScript syntax checker is unavailable") from error
    if result.returncode:
        lines = result.stderr.decode(errors="replace").splitlines()
        error = next((line for line in lines if line.startswith("SyntaxError:")), "Invalid JavaScript")
        if flow_program and lines and (location := re.fullmatch(r"\[stdin\]:(\d+)", lines[0])):
            line_number = min(int(location[1]), len(code.splitlines()))
            diagnostic = error.removeprefix("SyntaxError: ")
            if diagnostic == "Illegal return statement" and line_number > 0:
                statement = code.splitlines()[line_number - 1]
                if re.match(r"^\s*return\b", statement):
                    # The reference syntax check accepts return when it starts a source line.
                    validate(code)
                    return
            raise ValueError(f"Line {line_number}: {diagnostic}")
        raise ValueError(error)


def run_engine(code, variables=None, status=None, *, mode="SystemTask",
               modules=None, parameters=None, flow=None, entry=False, script_parameters=None, cache_access=None,
               ffmpeg_args=None, parameter_names=None, dynamic_imports=False, retain_on_error=False,
               variable_time_spans=None, working_file_access=None, file_property_access=None, flow_processes=None,
               variable_access=None, notification_access=None, file_access=None, http_access=None,
               cancelled=None, on_log=None):
    from agent_workflow_services import script_cache

    try:
        imports, code = script_documents.split_flow_imports(code)
    except script_documents.ModuleReferenceError as error:
        if mode != "SystemTask":
            raise
        return dict(ok=False,error=str(error),taskErrorType="SyntaxError")
    # File-flow functions belong to the cancellable runner's lifetime.
    script_timeout = None if mode == "FlowScript" else TIMEOUT
    args = dict(code=code, imports=imports, modules=modules or {}, variables=variables or {},
                status=status or {}, mode=mode, timeout=script_timeout,
                parameters=parameters or [], flow=flow or {}, entry=entry, scriptParameters=script_parameters or {})
    if mode == "FlowScript" and on_log is not None:
        args["streamFlowLog"] = True
    if dynamic_imports:
        args["dynamicImports"] = True
    if retain_on_error:
        args["retainOnError"] = True
    if parameter_names:
        args["parameterNames"] = parameter_names
    if ffmpeg_args is not None:
        args["ffmpegArgs"] = ffmpeg_args
    if variable_time_spans:
        args["variableTimeSpans"] = variable_time_spans
    access = cache_access if cache_access is not None else script_cache
    handlers = {"cache": access}
    if notification_access is not None:
        args["notificationAccess"] = True
        handlers["notify"] = notification_access
    for name, access_function in (("files", file_access), ("http", http_access)):
        if access_function is not None:
            args.setdefault("helpers", []).append(name)
            handlers[name] = access_function
    host_time = 0
    if working_file_access is not None:
        args["workingFileAccess"] = True
        host_time = FILE_TRANSFER_HOST_TIMEOUT
        args["fileTransferHostTime"] = host_time
        context = copy_context()
        handlers["workingFile"] = lambda payload: context.run(working_file_access, payload)
    if file_property_access is not None:
        args["filePropertyAccess"] = True
        handlers["fileProperty"] = file_property_access
    if variable_access is not None:
        args["variableAccess"] = True
        handlers["flowVariables"] = variable_access
    if flow_processes is not None:
        from native_shell import PROCESS_TIMEOUT

        args["flowProcessHostTime"] = PROCESS_TIMEOUT
        host_time += PROCESS_TIMEOUT
        handlers["flowProcess"] = flow_processes.request
    timeout = None if script_timeout is None else script_timeout + host_time + 2
    remote = _remote_function.get() if mode == "FlowScript" else None
    with track_file_function() if mode == "FlowScript" else nullcontext():
        return run_channel(args,"--script-cache",handlers,timeout,cancelled=cancelled,
                           revoked=remote[1] if remote else None,
                           teardown=flow_processes.close if flow_processes is not None else None,
                           stop=flow_processes.stop if flow_processes is not None else None,
                           on_log=on_log if args.get("streamFlowLog") else None)


class TerminalFlowScriptError(ValueError):
    """A managed Flow API error that ends the script."""


class FlowScriptKilled(InterruptedError):
    """The running script did not exit during the workflow abort grace period."""

    def __init__(self, code):
        self.exit_code = 128 - code if code < 0 and os.name == "posix" else code
        super().__init__(f"Unexpected exit code: {self.exit_code}")


class FlowRunnerNoOutput(InterruptedError):
    """The workflow engine stopped reporting activity."""

    def __init__(self, timeout):
        hours, remainder = divmod(timeout, 3600)
        minutes, seconds = divmod(remainder, 60)
        super().__init__(f"Process terminated due to no output received in {hours:02}:{minutes:02}:{seconds:02}.")


def wait_for_engine(process, timeout, cancelled, revoked, drain_log=None, last_output=None):
    if cancelled is None and revoked is None and drain_log is None and last_output is None:
        return process.wait(timeout=timeout)
    deadline = float("inf") if timeout is None else monotonic() + timeout
    abort_deadline = float("inf")
    while process.poll() is None:
        if drain_log is not None:
            drain_log()
        if revoked is not None and revoked():
            raise InterruptedError("Processing cancelled")
        now = monotonic()
        if abort_deadline == float("inf") and cancelled is not None and cancelled():
            abort_deadline = now + FLOW_ABORT_GRACE
        idle_deadline = last_output() + FLOW_NO_OUTPUT_TIMEOUT if last_output is not None else float("inf")
        remaining = min(deadline, abort_deadline, idle_deadline) - now
        if remaining <= 0:
            if idle_deadline < min(deadline, abort_deadline):
                raise FlowRunnerNoOutput(FLOW_NO_OUTPUT_TIMEOUT)
            if abort_deadline <= deadline:
                process.kill()
                raise FlowScriptKilled(process.wait())
            raise subprocess.TimeoutExpired(process.args, timeout)
        try:
            return process.wait(timeout=min(0.1 if drain_log else 0.25, remaining))
        except subprocess.TimeoutExpired:
            continue
    return process.returncode


def run_channel(args, flag, handlers, timeout, *, teardown=None, stop=None, cancelled=None, revoked=None, on_log=None):
    """Exchange requests and results with the confined JavaScript host."""
    result = None
    logs = SimpleQueue() if on_log is not None else None
    monitor_flow = args.get("mode") == "FlowScript"
    last_output_at = monotonic()

    def drain_log():
        # Call runner hooks on the thread that owns the current workflow step.
        while True:
            try:
                message = logs.get_nowait()
            except Empty:
                return
            on_log(message)

    def exchange(process, args):
        nonlocal result, last_output_at

        def write(message):
            process.stdin.write(json.dumps(message, ensure_ascii=True, allow_nan=False).encode() + b"\n")
            process.stdin.flush()

        try:
            write(args)
            while line := process.stdout.readline(ENGINE_MESSAGE_LIMIT + 1):
                if len(line) > ENGINE_MESSAGE_LIMIT or not line.endswith(b"\n"):
                    return
                message = json.loads(line)
                if not isinstance(message, dict):
                    return
                if monitor_flow:
                    last_output_at = monotonic()
                if "result" in message:
                    result = message["result"]
                    return
                if len(message)!=1:
                    return
                operation,payload = next(iter(message.items()))
                if operation == "flowHeartbeat" and monitor_flow and payload is True:
                    continue
                if operation == "flowLog" and logs is not None:
                    if not isinstance(payload, str) or len(payload) > 1010:
                        return
                    logs.put(payload)
                    continue
                if operation not in handlers or not isinstance(payload,dict):
                    return
                try:
                    reply = {"value": handlers[operation](payload)}
                except TerminalFlowScriptError as error:
                    reply = {"error":str(error), "terminal":True}
                except ValueError as error:
                    reply = {"error": str(error)}
                except (OSError,sqlite3.Error):
                    errors = {"cache": "Script cache is unavailable",
                              "workingFile": "Working file metadata is unavailable",
                              "fileProperty": "File properties are unavailable",
                              "flowVariables": "Flow variables are unavailable",
                              "flowProcess": "Worker process is unavailable",
                              "processFile": "Processing queue is unavailable",
                              "fileInfo": "File metadata is unavailable",
                              "directoryInfo": "Directory metadata is unavailable",
                              "directoryEntries": "Directory listing is unavailable",
                              "filesystemMutation": "Filesystem operation is unavailable",
                              "filesystemStream": "File stream operation is unavailable",
                              "http": "Outbound HTTP is unavailable",
                              "notify": "Notifications are unavailable"}
                    reply = {"error": errors[operation]}
                write(reply)
        except (OSError, ValueError, RecursionError):
            pass
        finally:
            if teardown is not None:
                teardown()

    try:
        command = [shutil.which("node") or "node", "--max-old-space-size=64", str(ENGINE), flag]
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              env=script_environment()) as process:
            pipe = threading.Thread(target=exchange, args=(process, args), daemon=True)
            pipe.start()
            try:
                completed = wait_for_engine(process, timeout, cancelled, revoked,
                                            drain_log if logs is not None else None,
                                            (lambda: last_output_at) if monitor_flow else None)
            except BaseException:
                if process.returncode is None:
                    process.kill()
                    process.wait()
                raise
            finally:
                if stop is not None:
                    stop()
                pipe.join(timeout=1)
                if logs is not None:
                    drain_log()
            if completed == 0 and isinstance(result, dict):
                return result
    except subprocess.TimeoutExpired:
        return dict(ok=False, timeout=True, error="Script timed out")
    except FlowRunnerNoOutput as error:
        if on_log:
            on_log(str(error))
        raise
    except InterruptedError:
        raise
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return dict(ok=False,error="JavaScript engine failed")


def used_flows(con, name, uid=None):
    if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='flows'").fetchone():
        return []
    references = {("Script:"+value).lower() for value in (name,uid) if value}
    rows = con.execute("SELECT id,name,steps FROM flows WHERE LOWER(steps) LIKE '%script:%'")
    result = []
    for key,title,encoded in rows:
        plan = json.loads(encoded)
        if not isinstance(plan,dict):
            continue
        parts = (plan.get("blueprint") or {}).get("steps") or ()
        if any(isinstance(part,dict) and str(part.get("element") or "").lower() in references
               for part in parts):
            result.append((key,title,encoded))
    return result



def used_failure_flows(con, name, uid=None):
    if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='failure_flows'").fetchone():
        return []
    references = {("Script:"+value).lower() for value in (name,uid) if value}
    rows = con.execute("""SELECT f.id,f.name,COALESCE(i.uid,e.uid),f.steps FROM failure_flows f
        JOIN failure_export_ids e ON e.handler=f.id LEFT JOIN native_failure_imports i ON i.handler=f.id
        WHERE f.steps LIKE '%NativeFunction%' ORDER BY f.id""")
    return [(key,title,identity) for key,title,identity,encoded in rows
            if any(step.get("action") == "NativeFunction" and step["kind"].lower() in references
                   for step in json.loads(encoded))]


def usage(con, doc):
    if doc["type"]==0:
        references = [dict(uid=item["id"],name=name,type="Noctiflux.Shared.Models.Flow")
                      for _,name,steps in used_flows(con,doc["name"],doc["uid"])
                      if (item:=json.loads(steps).get("blueprint",{})).get("id")]
        references.extend(dict(uid=str(UUID(uid)),name=name,type="Noctiflux.Shared.Models.Flow")
                          for _,name,uid in used_failure_flows(con,doc["name"],doc["uid"]))
    elif doc["type"]==1:
        references = [dict(uid=uid,name=name,type="Noctiflux.Shared.Models.NoctifluxTask")
                      for uid,name in con.execute("SELECT uid,name FROM system_tasks WHERE script=?",
                                                  (doc["uid"],))]
        references.extend(dict(uid=uid,name=name,type="Noctiflux.Shared.Models.Agent")
                          for uid,name in con.execute("SELECT uid,json_extract(document,'$.name') FROM agent_profiles "
                                                      "WHERE json_extract(document,'$.preExecuteScript')=?",(doc["uid"],)))
    else:
        references = []
    return {**doc,"usedBy":references or None}


def rename_flow_parts(con, old, name):
    import flow_lifecycle
    import interchange

    for key, flow_name, encoded in used_flows(con,old):
        doc = json.loads(encoded)["blueprint"]
        for part in doc["steps"]:
            if str(part.get("element","")).lower()==("Script:"+old).lower():
                part["element"] = "Script:"+name
        if type(doc.get("revision")) is int and doc["revision"]<2**31-1:
            doc["revision"] += 1
        flow_lifecycle.update(con,key,flow_name,json.dumps(interchange.from_native(doc)["steps"]))

    import native_notifications

    original = ("Script:"+old).lower()
    updated = "Script:"+name
    for handler, _, _ in used_failure_flows(con,old):
        current = native_notifications.handler_state(con,handler)
        native_notifications.record_revision(con,handler,current)
        steps = json.loads(current[1])
        for step in steps:
            if step.get("action") == "NativeFunction" and step["kind"].lower() == original:
                step["kind"] = updated
        con.execute("UPDATE failure_flows SET steps=? WHERE id=?",(json.dumps(steps),handler))
        if current[2]:
            doc = json.loads(current[2])
            for part in doc["steps"]:
                if str(part.get("element","")).lower() == original:
                    part["element"] = updated
            if type(doc.get("revision")) is int and doc["revision"]<2**31-1:
                doc["revision"] += 1
            native_notifications.store_working_document(con,handler,json.dumps(doc))


def unique_name(con,name):
    for number in range(1,1001):
        suffix = "" if number==1 else f" ({number})"
        selected = name[:200-len(suffix)] + suffix
        if not con.execute("SELECT 1 FROM task_scripts WHERE name_key=?",(selected.lower(),)).fetchone():
            return selected
    raise ValueError("Too many scripts use this name")


def save(con, model, *, actor=None, address=None, unique=False, check_flow_entry=True, audit_parameters=None):
    name, code = model.get("name"),model.get("code")
    if not isinstance(name,str) or not 1 <= len(name.strip()) <= 200 or any(ord(c)<32 for c in name):
        raise ValueError("Choose a script name up to 200 characters")
    if not isinstance(code,str):
        raise ValueError("Supply script source up to 128 KiB")
    kind = script_documents.script_type(model.get("type",1))
    language = script_documents.script_language(model.get("language",0))
    if kind not in (0,1,2) or language and kind==2:
        raise ValueError("Choose a supported language for the script type")
    if not (kind == 0 and language) and not code.strip():
        raise ValueError("Supply script source up to 128 KiB")
    validate(code, kind=kind, require_entry=kind == 0 and check_flow_entry, language=language)
    parameters,outputs = script_documents.normalized_fields(model,kind)
    raw_uid = model.get("uid")
    if raw_uid is not None and not isinstance(raw_uid,str):
        raise ValueError("Expected a GUID")
    uid = UUID(raw_uid) if raw_uid else UUID(int=0)
    uid = str(uid if uid.int and not unique else uuid4())
    metadata = {key:model.get(key) for key in ("description","help","author")}
    if any(value is not None and (not isinstance(value,str) or len(value)>16384) for value in metadata.values()):
        raise ValueError("Invalid script metadata")
    from tasks import utc_now
    transaction = con if not con.in_transaction else nullcontext()
    with transaction:
        if not con.in_transaction:
            con.execute("BEGIN IMMEDIATE")
        old = get(con,uid)
        name = unique_name(con,name.strip()) if unique else name.strip()
        if con.execute("SELECT 1 FROM task_scripts WHERE name_key=? AND uid!=?",(name.lower(),uid)).fetchone():
            raise ValueError("Script name already exists")
        if old and old["type"]!=kind:
            raise ValueError("A saved script keeps its script type")
        now = utc_now()
        doc = dict(uid=uid,name=name,code=code,repository=False,type=kind,language=language,path=None,
                   **metadata,outputs=outputs,parameters=parameters,usedBy=None,
                   dateCreated=old["dateCreated"] if old else now,dateModified=now)
        con.execute("""INSERT INTO task_scripts VALUES(?,?,?) ON CONFLICT(uid) DO UPDATE
                      SET name_key=excluded.name_key,document=excluded.document""",
                    (uid,name.lower(),json.dumps(doc,ensure_ascii=False)))
        if old and kind==0 and old["name"]!=name:
            rename_flow_parts(con,old["name"],name)
        if old and kind==1:
            con.execute("DELETE FROM agent_preflight WHERE script=?",(uid,))
        if kind == 2 and (old is None or (old["name"], old["code"]) != (name, code)):
            invalidate_shared_checks(con)
        if actor and (changes := audit_log.document_delta(old, doc, AUDIT_FIELDS)):
            audit_log.record(con,"Script",uid,"Updated" if old else "Created",changes,*actor,address,
                             stable_uid=uid,parameters=audit_parameters)
    return usage(con,doc)


def delete(con, identifiers, actor, address, *, audit_parameters=None):
    with con:
        con.execute("BEGIN IMMEDIATE")
        for uid in identifiers:
            doc = get(con,uid)
            if doc and doc["type"]==0 and (
                used_flows(con,doc["name"],doc["uid"]) or used_failure_flows(con,doc["name"],doc["uid"])
            ):
                raise ValueError("A flow still uses this script")
            if con.execute("SELECT 1 FROM system_tasks WHERE script=?", (uid,)).fetchone():
                raise ValueError("A task still uses this script")
            if con.execute("SELECT 1 FROM agent_profiles WHERE json_extract(document,'$.preExecuteScript')=?",(uid,)).fetchone():
                raise ValueError("An agent still uses this script")
            if con.execute("DELETE FROM task_scripts WHERE uid=?", (uid,)).rowcount:
                if doc and doc["type"] == 2:
                    invalidate_shared_checks(con)
                audit_log.record(con,"Script",uid,"Removed",audit_log.document_delta(doc,None,AUDIT_FIELDS),
                                 *actor,address,stable_uid=uid,parameters=audit_parameters)
