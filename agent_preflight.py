"""Reserve a queued job while its agent evaluates a saved System script."""
from hashlib import sha256
import json
import secrets
import time

import task_scripts
import agent_workspace

SYSTEM_MODULE_CAPABILITY = "systemJavaScriptModules"
SYSTEM_MODULE_HEADER = "X-System-JavaScript-Modules"
SHARED_REVISION_PREFIX = '["shared",'
RESERVATION_TTL = 45


def shared_snapshot(con, script):
    if script and script.get("language", 0) == 0 and task_scripts.system_script_modules(script["code"]):
        return task_scripts.shared_modules(con)
    return None


def revision_key(script, path, modules):
    fields = [script and script["dateModified"], path]
    if modules is not None:
        digest = sha256(json.dumps(modules, sort_keys=True).encode()).hexdigest()
        fields = ["shared", *fields, digest]
    return json.dumps(fields)


def check_key(profile):
    return profile.get("preExecuteScript") or ("" if profile.get("tempPath") else None)


def worker_compatible(con, profile, metadata):
    if profile.get("tempPath") and not (metadata.get("workspace") and metadata.get("preflight")):
        return False
    script = profile.get("preExecuteScript")
    if not script:
        return True
    if not metadata.get("preflight"):
        return False
    document = task_scripts.get(con,script)
    if not document:
        return True
    if document.get("language", 0):
        return metadata.get("nativeChecks", False)
    if metadata.get(SYSTEM_MODULE_CAPABILITY):
        return True
    try:
        modules = shared_snapshot(con, document)
        return not task_scripts.needs_system_module_runtime(document["code"], modules or {})
    except ValueError:
        return False


def original_check_settings(profile):
    return profile.get("preExecuteScript") or None, profile.get("tempPath") or None


def setup(con):
    con.executescript("""
        CREATE TABLE IF NOT EXISTS agent_preflight(
            job TEXT NOT NULL, agent TEXT NOT NULL, owner TEXT NOT NULL,
            token TEXT UNIQUE, script TEXT NOT NULL, revision TEXT NOT NULL, attempt INTEGER NOT NULL,
            expires REAL NOT NULL,
            PRIMARY KEY(job,agent));
        CREATE INDEX IF NOT EXISTS agent_preflight_expiry ON agent_preflight(expires);
        CREATE INDEX IF NOT EXISTS agent_preflight_script ON agent_preflight(script);
        CREATE TRIGGER IF NOT EXISTS agent_preflight_job_delete AFTER DELETE ON jobs BEGIN
            DELETE FROM agent_preflight WHERE job=OLD.id;
        END;
        DELETE FROM agent_preflight;
    """)


def reserve(con, job, agent, owner, uid, script, path, modules, now, *, token=None):
    token = token or secrets.token_urlsafe(32)
    attempt = con.execute("SELECT attempt FROM report_jobs WHERE job=?", (job,)).fetchone()[0]
    con.execute("INSERT INTO agent_preflight VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(job,agent) DO UPDATE SET "
                "owner=excluded.owner,token=excluded.token,script=excluded.script,revision=excluded.revision,"
                "attempt=excluded.attempt,expires=excluded.expires",
                (job, agent, owner, token, uid, revision_key(script, path, modules), attempt, now + RESERVATION_TTL))
    return token


def prepare(con, job, agent, owner, profile, now):
    uid = check_key(profile)
    if uid is None:
        return None
    script = task_scripts.get(con,uid) if uid else None
    path = profile.get("tempPath")
    if not (script or path):
        return None
    from public_api import status, workflow_variables

    try:
        modules = shared_snapshot(con, script)
    except ValueError:
        modules = None
    token = reserve(con, job, agent, owner, uid, script, path, modules, now)
    check = dict(token=token,tempPath=path)
    if script:
        check.update(code=script["code"],language=script.get("language",0))
        if check["language"] in (0,4):
            check["notificationAccess"] = True
        if not check["language"]:
            check.update(variables=workflow_variables(con),modules=modules or {},status=status(con))
    return check


def evaluate(check, *, cache_access=None, notification_access=None):
    if "code" not in check:
        result = {"ok":True}
        approved = True
    elif language := check.get("language",0):
        import system_script_runtime
        result = system_script_runtime.run(language,check["code"],notification_access=notification_access)
        approved = bool(result.get("ok") and result.get("value")==1)
    else:
        try:
            result = task_scripts.run_engine(check["code"],check["variables"],check["status"],
                                            mode="AgentPreflight",modules=check["modules"],cache_access=cache_access,
                                            notification_access=notification_access)
        except ValueError as error:
            result = dict(ok=False,error=str(error))
        approved = bool(result.get("ok") and result.get("value") is True)
    log = result.get("log") or []
    if not result.get("ok"):
        log = [*log,result.get("error","Script failed")]
    if approved and check.get("tempPath"):
        try:
            with agent_workspace.temporary(check["tempPath"]):
                pass
        except (ValueError,OSError,RuntimeError) as error:
            log = [*log,f"Could not use the temporary directory: {error}"]
            approved = False
    return dict(approved=approved,detail="\n".join(log)[:4000])


def reservation(con, agent, owner, profile, token):
    now = time.time()
    row = con.execute("""SELECT p.job,p.script,p.revision,j.status,r.attempt=p.attempt
                         FROM agent_preflight p JOIN jobs j ON j.id=p.job JOIN report_jobs r ON r.job=p.job
                         WHERE p.token=? AND p.agent=? AND p.owner=? AND p.expires>?""",
                      (token,agent,owner,now)).fetchone()
    if not row:
        return None
    job, uid, revision, state, same_attempt = row
    current = task_scripts.get(con,uid) if uid and check_key(profile)==uid else None
    try:
        modules = shared_snapshot(con, current)
    except ValueError:
        modules = None
    expected = revision_key(current, profile.get("tempPath"), modules)
    if state!="Queued" or not same_attempt or check_key(profile)!=uid or expected!=revision:
        con.execute("DELETE FROM agent_preflight WHERE token=?",(token,))
        return None
    return job, uid, current


def script_reservation(con, agent, owner, profile, token, *, languages):
    pending = reservation(con, agent, owner, profile, token)
    return bool(pending and pending[2] and pending[2].get("language", 0) in languages)


def finish(con, agent, owner, profile, token, verdict, *, source="runner", workspace=False):
    """Consume a check exactly once and reject stale or superseded approvals."""
    pending = reservation(con, agent, owner, profile, token)
    if pending is None:
        return None
    job, uid, _ = pending
    approved = verdict["approved"]
    if approved:
        con.execute("DELETE FROM agent_preflight WHERE token=?",(token,))
    else:
        con.execute("UPDATE agent_preflight SET token=NULL,expires=? WHERE token=?",(time.time()+30,token))
    subject = "Agent pre-execution script" if uid and not workspace else "Agent workspace check"
    banner = subject + (" allowed processing" if approved else " deferred processing")
    detail = verdict["detail"].strip()
    message = banner + ("\n"+detail if detail else "")
    con.execute("INSERT INTO events(job,message,source) VALUES(?,?,?)", (job, message, source))
    return job if approved else None
