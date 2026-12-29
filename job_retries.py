"""Try a failed file again by itself, waiting longer after every attempt.

The job goes straight from running back to the queue with a hold, so failure blueprints, tasks and reports
only see a failure once no attempt is left.
"""
import json
import time

import rehearsal

RETRIES, MINUTES = "retries", "retry_minutes"
MOST, LONGEST = 10, 24 * 60
STORAGE_SCHEMAS = (("job_retries", "CREATE TABLE job_retries(job TEXT PRIMARY KEY, tries INTEGER NOT NULL)"),)
TRIGGERS = {
    "forget_job_retries": ("jobs", """CREATE TRIGGER forget_job_retries AFTER UPDATE OF status ON jobs
        WHEN NEW.status IN ('Complete','Failed','Cancelled') BEGIN DELETE FROM job_retries WHERE job=NEW.id; END"""),
    "remove_job_retries": ("jobs", """CREATE TRIGGER remove_job_retries AFTER DELETE ON jobs
        BEGIN DELETE FROM job_retries WHERE job=OLD.id; END"""),
}


def setup(con):
    for _, schema in STORAGE_SCHEMAS:
        con.execute(schema.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))
    for _, schema in TRIGGERS.values():
        con.execute(schema.replace("CREATE TRIGGER ", "CREATE TRIGGER IF NOT EXISTS ", 1))


def options(obj, stored):
    """The checked library options."""
    retries, minutes = obj.get(RETRIES, stored.get(RETRIES, 0)), obj.get(MINUTES, stored.get(MINUTES, 5))
    if type(retries) is not int or not 0 <= retries <= MOST:
        raise ValueError(f"Choose 0 to {MOST} new attempts after a failure")
    if type(minutes) is not int or not 1 <= minutes <= LONGEST:
        raise ValueError(f"Choose 1 to {LONGEST} minutes before the first new attempt")
    return {RETRIES: retries, MINUTES: minutes}


def pause(minutes, tries):
    return min(minutes * 2 ** tries, LONGEST)


def postpone(con, job, reason):
    """Put a job that has just failed back in the queue. Answers what to show for it, or None when it stays failed."""
    from interchange import FAIL

    row = con.execute("SELECT l.options FROM library_queue q JOIN libraries l ON l.id=q.library_id WHERE q.job_id=?", (job,)).fetchone()
    chosen = json.loads(row[0] or "{}") if row else {}
    if not chosen.get(RETRIES) or rehearsal.mode(con, job) == rehearsal.TRIAL:
        return None
    if con.execute("""SELECT 1 FROM node_results WHERE job=? AND output=-1 AND node_uid=?
            AND attempt=(SELECT attempt FROM report_jobs WHERE job=?)""", (job, FAIL, job)).fetchone():
        return None  # The blueprint said that this file has to fail.
    row = con.execute("SELECT tries FROM job_retries WHERE job=?", (job,)).fetchone()
    tries = row[0] if row else 0
    if tries >= chosen[RETRIES]:
        return None
    minutes = pause(chosen.get(MINUTES, 5), tries)
    con.execute("INSERT INTO job_retries(job,tries) VALUES(?,?) ON CONFLICT(job) DO UPDATE SET tries=excluded.tries", (job, tries + 1))
    con.execute("""INSERT INTO reprocess_queue(job,ready,target) VALUES(?,?,NULL)
                   ON CONFLICT(job) DO UPDATE SET ready=excluded.ready""", (job, time.time() + 60 * minutes))
    con.execute("UPDATE library_delivery SET generation=generation+1 WHERE job_id=?", (job,))
    return (f"New attempt {tries + 1} of {chosen[RETRIES]} in {minutes} minute{'s' * (minutes != 1)}. " + (reason or "Processing failed"))[:1200]
