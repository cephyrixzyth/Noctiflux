"""Libraries that wait until others are finished."""
OPTION = "after"
STORAGE_SCHEMAS = (("library_order", """CREATE TABLE library_order(
    library_id INTEGER NOT NULL, earlier INTEGER NOT NULL, PRIMARY KEY(library_id,earlier))"""),)
# For the query that hands out files. Files that are on hold, wait for another attempt or belong to a library that is off do not count.
WAITS = """EXISTS(SELECT 1 FROM library_order first
    JOIN libraries before_library ON before_library.id=first.earlier AND before_library.enabled<>0
    JOIN library_queue before_queue ON before_queue.library_id=first.earlier
    JOIN jobs before_job ON before_job.id=before_queue.job_id
    LEFT JOIN reprocess_queue before_hold ON before_hold.job=before_job.id
    LEFT JOIN job_controls before_control ON before_control.job=before_job.id
    WHERE first.library_id=q.library_id AND before_control.status_override IS NULL
      AND (before_job.status IN ('Running','Stopping') OR before_job.status='Queued' AND (before_hold.ready IS NULL OR before_hold.ready<=claimant.claim_time)))"""


def setup(con):
    for _, schema in STORAGE_SCHEMAS:
        con.execute(schema.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))


def option(con, library, value):
    """The checked list. A circle would make every library in it wait for ever."""
    if not isinstance(value, list) or any(type(entry) is not int for entry in value):
        raise ValueError("Choose the libraries to wait for")
    known = {key for key, in con.execute("SELECT id FROM libraries").fetchall()}
    value = [entry for entry in dict.fromkeys(value) if entry in known]
    if library is None:
        return value
    earlier = {}
    for later, first in con.execute("SELECT library_id,earlier FROM library_order").fetchall():
        earlier.setdefault(later, set()).add(first)
    earlier[library] = set(value)
    seen, waiting = set(), list(value)
    while waiting:
        current = waiting.pop()
        if current == library:
            raise ValueError("These libraries would wait for each other")
        if current not in seen:
            seen.add(current)
            waiting += earlier.get(current, ())
    return value


def store(con, library, value):
    con.execute("DELETE FROM library_order WHERE library_id=? OR library_id NOT IN (SELECT id FROM libraries) OR earlier NOT IN (SELECT id FROM libraries)", (library,))
    con.executemany("INSERT INTO library_order(library_id,earlier) VALUES(?,?)", [(library, entry) for entry in value])
