"""Terminal jobs imported without their input and output snapshots."""

from collections import Counter
from datetime import datetime, timezone
import json
import re
from uuid import UUID

import reporting
import native_job_logs


TERMINAL = {1: "Complete", 4: "Failed"}
READ_ONLY = "Imported history has no processing snapshot. Add the source file to run it again."


def setup(con):
    con.execute("""CREATE TABLE IF NOT EXISTS native_job_history(
        job TEXT PRIMARY KEY, document TEXT)""")
    con.execute("""CREATE TRIGGER IF NOT EXISTS retire_native_job_history AFTER DELETE ON jobs
        BEGIN UPDATE native_job_history SET document=NULL WHERE job=OLD.id; END""")
    native_job_logs.setup(con)


def read(con, key):
    row = con.execute("SELECT document FROM native_job_history WHERE job=?", (key,)).fetchone()
    return json.loads(row[0]) if row and row[0] else None


def require_live(con, key):
    if con.execute("SELECT 1 FROM native_job_history WHERE job=? AND document IS NOT NULL", (key,)).fetchone():
        raise ValueError(READ_ONLY)
