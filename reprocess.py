"""Native reprocessing requests and durable claim restrictions."""
import time
import uuid

KIND = "flow.reprocess"


def agent_uid(name, configured=None):
    return uuid.UUID(configured) if configured else uuid.uuid5(uuid.NAMESPACE_URL, "noctiflux:agent:" + name)


def settings(model):
    if not isinstance(model, dict) or set(model) - {"worker", "hold_minutes"}:
        raise ValueError("Unsupported reprocess settings")
    minutes = model.get("hold_minutes")
    if minutes is not None and (type(minutes) is not int or not -(2**31) <= minutes < 2**31):
        raise ValueError("Invalid hold minutes")
    node = model.get("worker") or {}
    if not isinstance(node, dict):
        raise ValueError("Invalid reprocess agent")
    uid = node.get("Uid") or node.get("uid")
    target = uuid.UUID(str(uid)) if uid else None
    return max(0, minutes or 0), str(target) if target and target.int else None


class Request(Exception):
    def __init__(self, minutes, target):
        self.minutes = minutes
        self.target = target
        super().__init__("Reprocess requested")


def execute(model, current):
    minutes, target = settings(model)
    if not minutes and not target:
        raise ValueError("Must select at least one of Hold Minutes or Reprocess Agent.")
    if not minutes and target == str(current):
        raise ValueError("Cannot reprocess on the same agent without holding.")
    raise Request(minutes, target)


def schedule(con, job, request, *, ready=None):
    former = con.execute("SELECT target FROM reprocess_queue WHERE job=?", (job,)).fetchone()
    target = request.target or (former[0] if former else None)
    if ready is None:
        ready = time.time() + 60 * request.minutes if request.minutes else 0
    con.execute("""INSERT INTO reprocess_queue(job,ready,target) VALUES(?,?,?)
                   ON CONFLICT(job) DO UPDATE SET ready=excluded.ready,target=excluded.target""", (job, ready, target))
    con.execute("""INSERT INTO workflow_reprocess_attempts(job,attempt,targeted)
                   SELECT job,attempt,? FROM report_jobs WHERE job=?
                   ON CONFLICT(job) DO UPDATE SET attempt=excluded.attempt,targeted=excluded.targeted""",
                (int(bool(request.target)), job))
    con.execute("UPDATE jobs SET status='Queued',stage='',result='' WHERE id=?", (job,))
    con.execute("INSERT INTO events(job,message) VALUES(?,?)",
                (job, f"Reprocess requested after {request.minutes} minutes on {request.target or 'any agent'}"))
