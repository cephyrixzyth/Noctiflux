"""Run the live SQLite database with a write-ahead log, so readers and the writer do not wait for each other."""

from contextlib import closing, contextmanager, suppress
import logging
import os
import sqlite3


SETTING = "NOCTIFLUX_SQLITE_JOURNAL"
MODES = ("wal", "delete")
SIDECARS = ("-wal", "-shm", "-journal")
LOG = logging.getLogger(__name__)


def requested():
    mode = os.environ.get(SETTING, "").strip().casefold() or "wal"
    if mode not in MODES:
        raise ValueError(f"{SETTING} must be wal or delete")
    return mode


def choose(con, mode):
    """Switch the journal and return the mode SQLite really uses."""
    try:
        return con.execute(f"PRAGMA journal_mode={mode}").fetchone()[0].casefold()
    except sqlite3.OperationalError as error:
        # Some network and FUSE file systems cannot share the memory a write-ahead log needs.
        LOG.warning("Could not set the SQLite journal to %s (%s)", mode, error)
        return None


@contextmanager
def keep_open(path):
    """Hold one idle connection while the server runs.

    SQLite folds the log into the database and deletes it whenever the last connection closes. The server opens a
    connection for each request, so without this one it would do that after nearly every request.
    """
    mode = requested()
    with closing(sqlite3.connect(path, timeout=10, check_same_thread=False)) as con:
        if choose(con, mode) != mode and mode == "wal":
            LOG.warning("SQLite runs without a write-ahead log on this file system")
            with suppress(sqlite3.Error):
                con.execute("PRAGMA journal_mode=DELETE").fetchone()
        # SQLite counts a connection as using the log only after its first read.
        con.execute("SELECT count(*) FROM sqlite_schema").fetchone()
        yield con


def set_aside(path, target):
    """Rename a closed database, if there is one, together with its journals.

    A journal left at the old name would be replayed into whatever database is put there next.
    """
    for suffix in SIDECARS:
        if os.path.lexists(f"{path}{suffix}"):
            os.replace(f"{path}{suffix}", f"{target}{suffix}")
    if os.path.lexists(path):
        os.replace(path, target)
