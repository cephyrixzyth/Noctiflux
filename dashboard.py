"""What the console's Dashboard page shows: current work, recent results and the state of each library."""
import backup_copies
import public_agents
import public_files
import feeds
import media_requests
import torrents
import safeguards
import storage
import server_backups

DAYS = 14
# Fine enough for the browser to sort results into days of any time zone.
SLOT_SECONDS = 900
RECENT = 6

VISIBLE_JOB = "NOT EXISTS(SELECT 1 FROM replaced_library_jobs replaced WHERE replaced.job=j.id)"


def recent(con, status):
    """The latest jobs that ended in one state, with their times and sizes."""
    rows = con.execute(f"""
        SELECT j.id, unixepoch(r.finished) AS finished, r.input_bytes, r.output_bytes, l.name AS library
        FROM jobs j JOIN report_jobs r ON r.job=j.id LEFT JOIN report_library l ON l.job=j.id
        WHERE j.status=? AND r.finished IS NOT NULL AND {VISIBLE_JOB}
        ORDER BY r.finished DESC LIMIT ?""", (status, RECENT))
    return [dict(id=key, finished=finished, input_bytes=before, output_bytes=after, library=library)
            for key, finished, before, after, library in rows]


def running(con):
    rows = con.execute(f"""
        SELECT j.id, unixepoch(r.started) AS started, l.name AS library
        FROM jobs j LEFT JOIN report_jobs r ON r.job=j.id LEFT JOIN report_library l ON l.job=j.id
        WHERE j.status IN ('Running','Stopping') AND {VISIBLE_JOB} ORDER BY j.rowid LIMIT 100""")
    return [dict(id=key, started=started, library=library) for key, started, library in rows]


def activity(con, now):
    since = int(now) // SLOT_SECONDS * SLOT_SECONDS - DAYS * 86400
    totals = {}
    for finished, status, count in con.execute(f"""
            SELECT unixepoch(r.finished) AS finished, j.status, COUNT(*) FROM jobs j JOIN report_jobs r ON r.job=j.id
            WHERE j.status IN ('Complete','Failed') AND unixepoch(r.finished)>=? AND {VISIBLE_JOB}
            GROUP BY unixepoch(r.finished), j.status""", (since,)):
        slot = totals.setdefault(int(finished) // SLOT_SECONDS * SLOT_SECONDS, [0, 0])
        slot[status == "Failed"] += count
    return [dict(at=at, finished=done, failed=failed) for at, (done, failed) in sorted(totals.items())]


def savings(con):
    files, before, after = con.execute(f"""
        SELECT COUNT(*), COALESCE(SUM(r.input_bytes),0), COALESCE(SUM(r.output_bytes),0)
        FROM jobs j JOIN report_jobs r ON r.job=j.id
        WHERE j.status='Complete' AND r.input_bytes>0 AND r.output_bytes>0 AND {VISIBLE_JOB}""").fetchone()
    return dict(files=files, before=int(before), after=int(after))


def snapshot(con, data, now, *, files, libraries, reports, agents, server=False):
    """Leave out every part that belongs to an area the account cannot open."""
    result = {"days": DAYS}
    if files:
        result.update(running=running(con), finished=recent(con, "Complete"), failed=recent(con, "Failed"),
                      activity=activity(con, now))
        result["cancelled"] = con.execute(
            f"SELECT COUNT(*) FROM jobs j WHERE j.status='Cancelled' AND {VISIBLE_JOB}").fetchone()[0]
    if files or libraries:
        # The same states as the Queue page's lists, so that the numbers agree.
        public_files.prepare_queries(con, data)
        counts, per_library = {}, {}
        for uid, status, count in public_files.query_files(
                con, "SELECT library_uid, status, COUNT(*) FROM files GROUP BY library_uid, status"):
            counts[status] = counts.get(status, 0) + count
            per_library.setdefault(uid, {})[status] = count
        if files:
            result["counts"] = counts
        if libraries:
            result["libraries"] = per_library
    if server:
        result["backups"] = [error for error in (server_backups.policy(con)["error"], backup_copies.policy(con)["error"])
                             if error]
        result["safeguards"] = safeguards.notices(con)
        result["storage"] = storage.problems(con)
        result["feeds"] = feeds.problems(con)
        result["requests"] = media_requests.waiting_count(con)
        result["torrents"] = torrents.problems(con)
    if reports:
        result["saved"] = savings(con)
    if agents:
        result["agents"] = [{key: worker[key] for key in ("uid", "name", "status", "flowRunners")}
                            for worker in public_agents.list_agents(con)]
    return result


def job_ids(part):
    return [job["id"] for group in ("running", "failed", "finished") for job in part.get(group, ())]
