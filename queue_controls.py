import json
import time
from uuid import uuid4

import native_job_history
import failure_flows
import reporting


CANCELLATION_REASON = "Aborted by user"
STATUS_EDIT_STAGE = "Status set by signed API"
RENAMED_REPROCESS_COLUMN = "renamed_reprocess_attempt INTEGER"
ORIGINAL_CANCEL_SOURCE_COLUMN = "original_cancel_source INTEGER NOT NULL DEFAULT 0"
ORIGINAL_CANCEL_OUTPUT_COLUMN = "original_cancel_output TEXT"
PROCESSING_ORDER_COLUMN = "processing_order INTEGER"
RUNNING_STATUS_COLUMN = "running_status_override INTEGER"
SIGNED_STATUS_METADATA_COLUMN = "signed_status_metadata TEXT"
SIGNED_WORKFLOW_METADATA_COLUMN = "signed_workflow_metadata TEXT"
SIGNED_WORKFLOW_METADATA_FIELDS = ("originalMetadata", "finalMetadata")
SIGNED_QUEUE_STATUS_COLUMN = "signed_queue_status INTEGER"
SIGNED_DETAIL_FORCED_COLUMN = "signed_detail_forced INTEGER"
SIGNED_FILEDROP_HOLD_CACHE_COLUMN = "signed_filedrop_hold_cache INTEGER"
SIGNED_WORKER_CLOCK_COLUMN = "signed_worker_clock TEXT"
SIGNED_REPROCESS_WORKER_CLOCK_COLUMN = "signed_reprocess_worker_clock TEXT"
FORCE_BEFORE_ACTIVE_EDIT_COLUMN = "force_before_active_edit INTEGER"
SIGNED_WORKER_CLOCK_GENERATION = uuid4().hex
JOB_CONTROL_COLUMNS = (RENAMED_REPROCESS_COLUMN, ORIGINAL_CANCEL_SOURCE_COLUMN,
                       ORIGINAL_CANCEL_OUTPUT_COLUMN, PROCESSING_ORDER_COLUMN, RUNNING_STATUS_COLUMN,
                       SIGNED_STATUS_METADATA_COLUMN, SIGNED_QUEUE_STATUS_COLUMN, SIGNED_DETAIL_FORCED_COLUMN,
                       SIGNED_FILEDROP_HOLD_CACHE_COLUMN, SIGNED_WORKFLOW_METADATA_COLUMN, SIGNED_WORKER_CLOCK_COLUMN,
                       SIGNED_REPROCESS_WORKER_CLOCK_COLUMN, FORCE_BEFORE_ACTIVE_EDIT_COLUMN)
STATUS_EDIT_TRIGGERS = {
    "clear_signed_worker_clock_after_claim": ("jobs", """CREATE TRIGGER clear_signed_worker_clock_after_claim
        AFTER UPDATE OF status ON jobs WHEN NEW.status='Running' AND OLD.status!='Running'
        BEGIN UPDATE job_controls SET signed_worker_clock=NULL
            WHERE job=NEW.id AND signed_worker_clock IS NOT NULL; END"""),
    "clear_running_status_after_exit": ("jobs", """CREATE TRIGGER clear_running_status_after_exit
        AFTER UPDATE OF status ON jobs WHEN OLD.status='Running' AND NEW.status!='Running'
        BEGIN UPDATE job_controls SET running_status_override=NULL
            WHERE job=NEW.id AND running_status_override IS NOT NULL; END"""),
    "clear_signed_status_metadata_after_execution": ("jobs", """CREATE TRIGGER clear_signed_status_metadata_after_execution
        AFTER UPDATE OF status ON jobs
        WHEN OLD.status IN ('Running','Stopping') AND NEW.status NOT IN ('Running','Stopping')
        BEGIN UPDATE job_controls SET signed_status_metadata=NULL
            WHERE job=NEW.id AND signed_status_metadata IS NOT NULL; END"""),
    "clear_signed_queue_detail_after_claim": ("jobs", """CREATE TRIGGER clear_signed_queue_detail_after_claim
        AFTER UPDATE OF status ON jobs WHEN OLD.status='Queued' AND NEW.status='Running'
        BEGIN UPDATE job_controls SET signed_queue_status=NULL,signed_detail_forced=NULL,signed_filedrop_hold_cache=NULL
            WHERE job=NEW.id AND (signed_queue_status IS NOT NULL OR signed_detail_forced IS NOT NULL
                OR signed_filedrop_hold_cache IS NOT NULL); END"""),
    "restore_worker_force_after_execution": ("jobs", """CREATE TRIGGER restore_worker_force_after_execution
        AFTER UPDATE OF status ON jobs
        WHEN OLD.status IN ('Running','Stopping') AND NEW.status NOT IN ('Running','Stopping')
        BEGIN UPDATE job_controls SET
            forced=CASE WHEN NEW.status IN ('Complete','Failed') THEN force_before_active_edit ELSE forced END,
            signed_detail_forced=CASE WHEN NEW.status IN ('Complete','Failed') THEN NULL ELSE signed_detail_forced END,
            force_before_active_edit=NULL
            WHERE job=NEW.id AND force_before_active_edit IS NOT NULL; END"""),
}
REPROCESS_ATTEMPTS_TABLE = "workflow_reprocess_attempts"
REPROCESS_ATTEMPTS_SCHEMA = """CREATE TABLE workflow_reprocess_attempts(
    job TEXT PRIMARY KEY, attempt INTEGER NOT NULL, targeted INTEGER NOT NULL DEFAULT 0)"""
REPROCESS_TARGET_COLUMN = "targeted INTEGER NOT NULL DEFAULT 0"
REPROCESS_ATTEMPTS_TRIGGERS = {
    "clear_workflow_reprocess_after_start": ("jobs", """CREATE TRIGGER clear_workflow_reprocess_after_start
        AFTER UPDATE OF status ON jobs WHEN NEW.status!='Queued'
        BEGIN DELETE FROM workflow_reprocess_attempts WHERE job=NEW.id; END"""),
    "clear_workflow_reprocess_after_removal": ("reprocess_queue", """CREATE TRIGGER clear_workflow_reprocess_after_removal
        AFTER DELETE ON reprocess_queue BEGIN DELETE FROM workflow_reprocess_attempts WHERE job=OLD.job; END"""),
    "clear_workflow_reprocess_after_job_removal": ("jobs", """CREATE TRIGGER clear_workflow_reprocess_after_job_removal
        AFTER DELETE ON jobs BEGIN DELETE FROM workflow_reprocess_attempts WHERE job=OLD.id; END"""),
}


def backfill_workflow_reprocess_targets(con):
    con.execute("""UPDATE workflow_reprocess_attempts SET targeted=1 WHERE EXISTS (
                   SELECT 1 FROM reprocess_queue WHERE job=workflow_reprocess_attempts.job AND target IS NOT NULL)""")


def setup_pause(con):
    columns = {row[1] for row in con.execute("PRAGMA table_info(settings)")}
    if "paused_until" not in columns:
        con.execute("ALTER TABLE settings ADD COLUMN paused_until REAL")
    if "scan_when_paused" not in columns:
        con.execute("ALTER TABLE settings ADD COLUMN scan_when_paused INTEGER NOT NULL DEFAULT 0")


def set_paused(con, paused):
    return con.execute("UPDATE settings SET paused=?,paused_until=NULL WHERE id=1", (paused,))


def setup(con):
    native_job_history.setup(con)
    failure_flows.setup_assignment_storage(con)
    con.execute("CREATE TABLE IF NOT EXISTS reprocess_queue(job TEXT PRIMARY KEY,ready REAL,target TEXT)")
    con.execute(REPROCESS_ATTEMPTS_SCHEMA.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))
    if "targeted" not in {row[1] for row in con.execute("PRAGMA table_info(workflow_reprocess_attempts)")}:
        con.execute(f"ALTER TABLE workflow_reprocess_attempts ADD COLUMN {REPROCESS_TARGET_COLUMN}")
        backfill_workflow_reprocess_targets(con)
    for _, ddl in REPROCESS_ATTEMPTS_TRIGGERS.values():
        con.execute(ddl.replace("CREATE TRIGGER ", "CREATE TRIGGER IF NOT EXISTS ", 1))
    con.execute("""CREATE TABLE IF NOT EXISTS job_controls(job TEXT PRIMARY KEY,
        priority INTEGER DEFAULT 0, forced INTEGER DEFAULT 0, stop INTEGER DEFAULT 0)""")
    columns = {row[1] for row in con.execute("PRAGMA table_info(job_controls)")}
    if "queue_order" not in columns:
        con.execute("ALTER TABLE job_controls ADD COLUMN queue_order INTEGER NOT NULL DEFAULT 0")
    if "status_override" not in columns:
        con.execute("ALTER TABLE job_controls ADD COLUMN status_override INTEGER")
    for definition in JOB_CONTROL_COLUMNS:
        if definition.split()[0] not in columns:
            con.execute(f"ALTER TABLE job_controls ADD COLUMN {definition}")
    if "signed_workflow_metadata" not in columns:
        backfill_signed_workflow_metadata(con)
    backfill_processing_order(con)
    for _, ddl in STATUS_EDIT_TRIGGERS.values():
        con.execute(ddl.replace("CREATE TRIGGER ", "CREATE TRIGGER IF NOT EXISTS ", 1))
    con.execute("UPDATE jobs SET status='Cancelled',stage='' WHERE status='Stopping'")


def populated_workflow_metadata(document):
    return {field: document[field] for field in SIGNED_WORKFLOW_METADATA_FIELDS if document.get(field)}


def backfill_signed_workflow_metadata(con):
    rows = con.execute("""SELECT job,signed_status_metadata FROM job_controls
        WHERE signed_workflow_metadata IS NULL AND signed_status_metadata IS NOT NULL""").fetchall()
    values = [(json.dumps(metadata), key) for key, snapshot in rows
              if (metadata := populated_workflow_metadata(json.loads(snapshot)))]
    if values:
        con.executemany("UPDATE job_controls SET signed_workflow_metadata=? WHERE job=?", values)


def mark_library_reprocess(con, key):
    # This column was originally introduced for jobs that had run Renamer.
    con.execute("""INSERT INTO job_controls(job,renamed_reprocess_attempt)
        SELECT q.job_id,r.attempt FROM library_queue q JOIN report_jobs r ON r.job=q.job_id
        JOIN library_files f ON f.job_id=q.job_id AND f.library_id=q.library_id
        WHERE q.job_id=?
        ON CONFLICT(job) DO UPDATE SET renamed_reprocess_attempt=excluded.renamed_reprocess_attempt""", (key,))


def clear_cached_edits(con):
    con.execute("""UPDATE job_controls
        SET status_override=CASE WHEN status_override=signed_queue_status THEN NULL ELSE status_override END,
            signed_queue_status=NULL,signed_detail_forced=NULL,signed_filedrop_hold_cache=NULL
        WHERE signed_queue_status IS NOT NULL OR signed_detail_forced IS NOT NULL OR signed_filedrop_hold_cache IS NOT NULL""")


def expire_hold(con, key, *, signed=False):
    if signed:
        con.execute("""INSERT INTO reprocess_queue(job,ready) VALUES(?,1)
            ON CONFLICT(job) DO UPDATE SET ready=excluded.ready""", (key,))
    else:
        con.execute("UPDATE reprocess_queue SET ready=0 WHERE job=?", (key,))


def cache_filedrop_hold(con, key):
    con.execute("""UPDATE job_controls SET signed_filedrop_hold_cache=1
        WHERE job=? AND EXISTS(SELECT 1 FROM drop_submissions WHERE job=?)""", (key,key))


def apply(con,key,action,value=None,*,signed_unhold=False,retain_signed_status=False):
    row=con.execute("SELECT status FROM jobs WHERE id=?",(key,)).fetchone()
    if not row:
        raise ValueError("Unknown job")
    status=row[0]
    if action=="retry":
        native_job_history.require_live(con,key)
    con.execute("INSERT OR IGNORE INTO job_controls(job) VALUES(?)",(key,))
    if action=="priority" and status=="Queued" and type(value) is int and -100<=value<=100:
        con.execute("UPDATE job_controls SET priority=? WHERE job=?",(value,key))
    elif action=="force" and status=="Queued":
        force_processing(con, key, release_hold=True)
    elif action=="unhold" and status=="Queued":
        expire_hold(con, key, signed=signed_unhold)
        if retain_signed_status:
            con.execute("""UPDATE job_controls SET status_override=NULL
                WHERE job=? AND status_override=-3 AND signed_queue_status IS NULL""", (key,))
        else:
            con.execute("""UPDATE job_controls SET status_override=NULL,signed_queue_status=NULL
                WHERE job=? AND status_override=-3""", (key,))
            if signed_unhold:
                cache_filedrop_hold(con, key)
    elif (action, status) in (("cancel", "Queued"), ("cancel", "Running"), ("cancel-queued", "Queued")):
        original = False
        lease = con.execute("SELECT token FROM leases WHERE job=?", (key,)).fetchone()
        remote = con.execute("DELETE FROM leases WHERE job=?", (key,)).rowcount
        assigned=failure_flows.discard_assignment(con,key)
        script_abort = False
        if status == "Running" and lease and not original and not assigned:
            from task_scripts import FLOW_ABORT_GRACE, FLOW_ABORT_POLL_INTERVAL

            expires = time.monotonic() + FLOW_ABORT_GRACE + 2 * FLOW_ABORT_POLL_INTERVAL
            script_abort = reporting.detach_script_abort(key, lease[0], expires)
        new = "Cancelled" if status == "Queued" or assigned or (remote and not (original or script_abort)) else "Stopping"
        con.execute("""UPDATE job_controls SET stop=1,original_cancel_source=0,original_cancel_output=NULL
                       WHERE job=?""", (key,))
        con.execute("UPDATE jobs SET status=?,stage='' WHERE id=?",(new,key))
        reporting.clear_step(key)
        return original or script_abort
    elif action=="retry" and status in ("Cancelled","Failed","Complete"):
        con.execute("DELETE FROM reprocess_queue WHERE job=?", (key,))
        con.execute("""UPDATE job_controls SET forced=0,stop=0,queue_order=0,status_override=NULL,
                       original_cancel_source=0,original_cancel_output=NULL,signed_status_metadata=NULL,
                       signed_queue_status=NULL,signed_reprocess_worker_clock=NULL
                       WHERE job=?""", (key,))
        con.execute("UPDATE jobs SET status='Queued',stage='',result='' WHERE id=?",(key,))
    else:
        raise ValueError("Action unavailable for this job state")


def stopped(con,key):
    return con.execute("SELECT 1 FROM job_controls WHERE job=? AND stop=1",(key,)).fetchone() is not None


def original_abort_pending(con, key):
    return False


def expire_script_aborts(con):
    for lease, job in reporting.expired_script_aborts():
        con.execute("UPDATE jobs SET status='Cancelled',stage=? WHERE id=? AND status='Stopping'",
                    (CANCELLATION_REASON, job))
        reporting.finish_script_abort(lease)


def ranked_queue(con):
    return [key for key, in con.execute("""SELECT c.job FROM job_controls c JOIN jobs j ON j.id=c.job
        WHERE j.status='Queued' AND c.queue_order<0 ORDER BY c.queue_order,j.rowid""")]


def backfill_processing_order(con):
    legacy = {key: -rank for key, rank in con.execute("""SELECT job,queue_order FROM job_controls
        WHERE queue_order<0 AND processing_order IS NULL""")}
    if not legacy:
        return
    for rank, key in enumerate(ranked_queue(con), 1):
        if key in legacy:
            legacy[key] = rank
    con.executemany("UPDATE job_controls SET processing_order=? WHERE job=? AND processing_order IS NULL",
                    ((rank, key) for key, rank in legacy.items()))


def move_to_top(con, keys, *, rerank_existing=False):
    if not keys and not rerank_existing:
        return []
    ranked = list(dict.fromkeys([*keys, *ranked_queue(con)]))
    count = len(ranked)
    con.executemany("""INSERT INTO job_controls(job,queue_order,processing_order) VALUES(?,?,?)
        ON CONFLICT(job) DO UPDATE SET queue_order=excluded.queue_order,processing_order=excluded.processing_order""",
        ((key, rank - count - 1, rank) for rank, key in enumerate(ranked, 1)))
    return ranked


def remember_force_before_active_edit(con, key):
    con.execute("""INSERT INTO job_controls(job,force_before_active_edit)
        SELECT id,0 FROM jobs WHERE id=? AND status='Running'
        ON CONFLICT(job) DO UPDATE SET force_before_active_edit=
            COALESCE(job_controls.force_before_active_edit,job_controls.forced,0)""", (key,))


def force_processing(con, key, *, release_hold=False, signed=False):
    native_job_history.require_live(con, key)
    remember_force_before_active_edit(con, key)
    con.execute("""INSERT INTO job_controls(job,forced) VALUES(?,1)
        ON CONFLICT(job) DO UPDATE SET forced=1,signed_detail_forced=NULL""", (key,))
    if release_hold:
        con.execute("UPDATE reprocess_queue SET ready=0 WHERE job=? AND ready>1", (key,))
    if signed:
        cache_filedrop_hold(con, key)


def toggle_force(con, key, *, cache_detail=False):
    native_job_history.require_live(con,key)
    remember_force_before_active_edit(con, key)
    con.execute("""INSERT INTO job_controls(job,forced,signed_detail_forced) VALUES(?,1,?)
        ON CONFLICT(job) DO UPDATE SET
        signed_detail_forced=CASE WHEN excluded.signed_detail_forced IS NOT NULL
            AND job_controls.force_before_active_edit IS NULL
            THEN COALESCE(job_controls.signed_detail_forced,job_controls.forced,0) END,
        forced=1-COALESCE(job_controls.forced,0)""", (key, 0 if cache_detail else None))


def move_to_bottom(con, key):
    last = con.execute("SELECT MAX(queue_order) FROM job_controls c JOIN jobs j ON j.id=c.job WHERE j.status='Queued'").fetchone()[0]
    order = max(last or 0, 0) + 1
    con.execute("""INSERT INTO job_controls(job,queue_order) VALUES(?,?)
        ON CONFLICT(job) DO UPDATE SET queue_order=excluded.queue_order""", (key,order))


def set_running_status(con, key, desired):
    """Edit the signed record while leaving ownership of the execution with its runner."""
    native_job_history.require_live(con, key)
    visible = None if desired == 2 else desired
    con.execute("""INSERT INTO job_controls(job,running_status_override) VALUES(?,?)
        ON CONFLICT(job) DO UPDATE SET running_status_override=excluded.running_status_override""", (key, visible))


def set_status(con, key, current, desired, *, stage=STATUS_EDIT_STAGE, signed=False):
    """Apply a manual file status without dispatching a synthetic processing event."""
    native_job_history.require_live(con,key)
    if current in ("Running","Stopping"):
        if desired != 2:
            raise ValueError("Stop running jobs before changing their status")
        return
    con.execute("INSERT OR IGNORE INTO job_controls(job) VALUES(?)", (key,))
    con.execute("UPDATE job_controls SET status_override=NULL,signed_queue_status=NULL,stop=0 WHERE job=?", (key,))
    if signed and desired < 0:
        con.execute("UPDATE jobs SET status='Queued',stage='' WHERE id=?", (key,))
        con.execute("UPDATE job_controls SET status_override=?,signed_queue_status=? WHERE job=?", (desired,desired,key))
    elif desired in (-3,-2,-1,2):
        con.execute("UPDATE jobs SET status='Queued',stage='' WHERE id=?", (key,))
        con.execute("UPDATE job_controls SET status_override=?,forced=0 WHERE job=?", (desired,key))
    elif desired == 0:
        expire_hold(con, key, signed=signed)
        if current != "Queued":
            prior = con.execute("SELECT ready,target FROM reprocess_queue WHERE job=?", (key,)).fetchone()
            forced = con.execute("SELECT forced FROM job_controls WHERE job=?", (key,)).fetchone()[0]
            apply(con, key, "retry")
            if prior and (prior[1] or signed and prior[0] == 1):
                con.execute("INSERT INTO reprocess_queue VALUES(?,?,?)", (key,prior[0],prior[1]))
            if signed and forced:
                con.execute("UPDATE job_controls SET forced=? WHERE job=?", (forced,key))
        if signed and getattr(con, "data", None) is None:
            cache_filedrop_hold(con, key)
    else:
        # Triggers see the regular terminal state, while file status editing
        # does not dispatch failure-flow or processing-task executions.
        failure_before = con.execute("SELECT COALESCE(MAX(id),0) FROM failure_runs").fetchone()[0]
        tasks_before = con.execute("SELECT COALESCE(MAX(id),0) FROM task_runs").fetchone()[0]
        report = con.execute("SELECT finished FROM report_jobs WHERE job=?", (key,)).fetchone()
        label = "Complete" if desired == 1 else "Failed"
        con.execute("UPDATE jobs SET status=?,stage=? WHERE id=?", (label,stage,key))
        if report is not None:
            con.execute("UPDATE report_jobs SET finished=? WHERE job=?", (report[0],key))
        con.execute("DELETE FROM failure_runs WHERE id>? AND job=?", (failure_before,key))
        con.execute("DELETE FROM task_runs WHERE id>? AND job=?", (tasks_before,key))
