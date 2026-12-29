"""Estimate what a blueprint would save in a whole library, from trial runs on a few of its files."""
from contextlib import closing
import json
from pathlib import Path
import time
import uuid

import library_health
import rehearsal

ESTIMATE = "estimate"
FEWEST, MOST = 3, 20


def request(con, obj):
    library, flow, count = obj.get("library"), obj.get("flow"), obj.get("count", 6)
    row = con.execute("SELECT name FROM libraries WHERE id=?", (library,)).fetchone() if type(library) is int else None
    if not row:
        raise ValueError("Choose a library")
    chosen = con.execute("SELECT name FROM flows WHERE id=?", (flow,)).fetchone() if type(flow) is int else None
    if not chosen:
        raise ValueError("Choose a blueprint")
    if type(count) is not int or not FEWEST <= count <= MOST:
        raise ValueError(f"Choose {FEWEST} to {MOST} files")
    key = uuid.uuid4().hex
    with con:
        con.execute("INSERT INTO rehearsals VALUES(?,?,'counting',?,?)",
                    (key, ESTIMATE, time.time(), json.dumps(dict(library=library, name=row[0], flow=flow, flowName=chosen[0], count=count))))
    rehearsal.changed.set()
    return key


def pick(files, count):
    """Files that stand for equal shares of the space: the one in the middle of each share, ordered by size."""
    files = sorted(files, key=lambda entry: (entry[1], entry[0]))
    total, passed, chosen = sum(size for _, size in files), 0, []
    marks = [total * (number + .5) / count for number in range(count)]
    for path, size in files:
        passed += size
        if marks and passed >= marks[0]:
            chosen.append(path)
            while marks and passed >= marks[0]:
                marks.pop(0)
    return chosen


def prepare(database, data):
    """Look through the libraries of new estimates and start their trial runs."""
    with closing(database()) as con:
        for key, raw in con.execute("SELECT job,details FROM rehearsals WHERE kind=? AND state='counting' ORDER BY created", (ESTIMATE,)).fetchall():
            details = json.loads(raw)
            state = "ready"
            try:
                row = con.execute("SELECT path,options FROM libraries WHERE id=?", (details["library"],)).fetchone()
                if not row or not Path(row[0]).is_dir():
                    raise ValueError("The library's folder is not there")
                root = Path(row[0])
                finished = {path for path, in con.execute("""SELECT f.relative_path FROM library_files f JOIN jobs j ON j.id=f.job_id
                    WHERE f.library_id=? AND j.status='Complete'""", (details["library"],)).fetchall()}
                files = [(path, info.st_size) for path, info in library_health.candidates(root, json.loads(row[1]))
                         if path.suffix.lower().lstrip(".") in library_health.VIDEO | library_health.AUDIO and path.relative_to(root).as_posix() not in finished]
                details.update(files=len(files), bytes=sum(size for _, size in files), finished=len(finished))
                if not files:
                    raise ValueError("This library has no video or sound that is still to be processed")
                for path in pick(files, details["count"]):
                    rehearsal.request_trial(con, data, {"path": str(path), "flow": details["flow"], "seconds": rehearsal.SAMPLES[0]}, estimate=key)
            except (OSError, ValueError) as error:
                details["error"], state = str(error), "failed"
            with con:
                con.execute("UPDATE rehearsals SET state=?,details=? WHERE job=? AND state='counting'", (state, json.dumps(details), key))


def total(details, trials):
    """What the finished trials say about the whole library."""
    done = [entry for entry in trials if entry["state"] == "done" and entry["before"] and entry["after"] is not None]
    shares = sorted(entry["after"] / entry["before"] for entry in done)
    result = dict(tried=len(trials), done=len(done), failed=sum(entry["state"] == "failed" for entry in trials))
    if shares:
        middle = sum(shares) / len(shares)
        result.update(after=round(details["bytes"] * middle), best=round(details["bytes"] * shares[0]), worst=round(details["bytes"] * shares[-1]))
        if all(entry.get("took") for entry in done):
            result["seconds"] = round(sum(entry["took"] / entry["before"] for entry in done) / len(done) * details["bytes"])
    return result


def listed(con):
    by_estimate = {}
    for state, raw in con.execute("SELECT state,details FROM rehearsals WHERE kind=? AND state<>'removed'", (rehearsal.TRIAL,)).fetchall():
        details = json.loads(raw)
        if details.get("estimate"):
            by_estimate.setdefault(details["estimate"], []).append({"state": state, **{name: details.get(name) for name in ("before", "after", "took")}})
    result = []
    for key, state, created, raw in con.execute("SELECT job,state,created,details FROM rehearsals WHERE kind=? AND state<>'removed' ORDER BY created DESC", (ESTIMATE,)).fetchall():
        details = json.loads(raw)
        trials = by_estimate.get(key, [])
        if state == "ready":
            state = "done" if all(entry["state"] in ("done", "failed") for entry in trials) else "running"
        result.append({"id": key, "state": state, "created": created, **{name: details.get(name) for name in ("name", "flowName", "files", "bytes", "finished", "error")},
                       **(total(details, trials) if details.get("bytes") else {})})
    return result


def remove(con, data, key):
    with con:
        if not isinstance(key, str) or not con.execute("UPDATE rehearsals SET state='removed' WHERE job=? AND kind=?", (key, ESTIMATE)).rowcount:
            raise ValueError("That estimate is gone")
        jobs = [job for job, raw in con.execute("SELECT job,details FROM rehearsals WHERE kind=? AND state<>'removed'", (rehearsal.TRIAL,)).fetchall()
                if json.loads(raw).get("estimate") == key]
    for job in jobs:
        rehearsal.remove_trial(con, data, job)
    rehearsal.changed.set()
