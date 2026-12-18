"""Persistent file activity and restart recovery for the desktop processor."""
import json
import math
import os
import sqlite3
from contextlib import closing
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from uuid import uuid4


from desktop_jobs import STATES, matches_media


TERMINAL = STATES["Finished"]
INTERRUPTED = "Processing was interrupted by an unexpected application crash or shutdown."
UPLOAD_INTERRUPTED = "The upload stopped before the server confirmed receipt."
LOG_LIMIT = 512 * 1024


def file_size(path):
    try:
        return Path(path).stat().st_size
    except OSError:
        return None


class DesktopActivity:
    def __init__(self, directory=None):
        folder = Path(directory if directory is not None else os.environ.get(
            "HELLFILES_DESKTOP_DATA", Path.home() / ".local/share/hellfiles/desktop"))
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.database = folder / "activity.sqlite"
        self.lease = (folder / "activity.lock").open("a+b")
        try:
            if os.name == "nt":
                import msvcrt

                self.lease.seek(0)
                msvcrt.locking(self.lease.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.lease.close()
            raise RuntimeError("This desktop activity store is already open.") from None
        try:
            with closing(self.connect()) as connection, connection:
                connection.execute("""CREATE TABLE IF NOT EXISTS activity (
                    id TEXT PRIMARY KEY, source TEXT NOT NULL, mode TEXT NOT NULL,
                    destination TEXT NOT NULL, options TEXT NOT NULL, state TEXT NOT NULL,
                    original_bytes INTEGER, final_bytes INTEGER, output TEXT, error TEXT,
                    created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, finished TEXT
                )""")
                fields = {row["name"] for row in connection.execute("PRAGMA table_info(activity)")}
                for name, definition in (
                    ("server", "TEXT"), ("server_job", "TEXT"),
                    ("server_delivery", "INTEGER NOT NULL DEFAULT 0"), ("result_label", "TEXT"),
                    ("media_type", "TEXT"), ("progress", "INTEGER"), ("progress_label", "TEXT"), ("fps", "REAL"),
                ):
                    if name not in fields:
                        connection.execute(f"ALTER TABLE activity ADD COLUMN {name} {definition}")
                connection.execute("""CREATE TABLE IF NOT EXISTS desktop_settings (
                    singleton INTEGER PRIMARY KEY CHECK (singleton=1), server TEXT NOT NULL
                )""")
                connection.execute("""CREATE TABLE IF NOT EXISTS desktop_preferences (
                    name TEXT PRIMARY KEY, value TEXT NOT NULL
                )""")
                connection.execute("""CREATE TABLE IF NOT EXISTS dvd_matches (
                    disc_key TEXT PRIMARY KEY, match TEXT NOT NULL
                )""")
                connection.execute("""CREATE TABLE IF NOT EXISTS dvd_movies (
                    movie_id INTEGER PRIMARY KEY, details TEXT NOT NULL
                )""")
                connection.execute("""CREATE TABLE IF NOT EXISTS activity_logs (
                    activity_id TEXT PRIMARY KEY REFERENCES activity(id) ON DELETE CASCADE, content TEXT NOT NULL
                )""")
                connection.execute("""CREATE TABLE IF NOT EXISTS activity_covers (
                    digest TEXT PRIMARY KEY, image BLOB NOT NULL
                )""")
                connection.execute("""CREATE TABLE IF NOT EXISTS activity_cover_refs (
                    job TEXT PRIMARY KEY REFERENCES activity(id) ON DELETE CASCADE,
                    digest TEXT NOT NULL REFERENCES activity_covers(digest)
                )""")
        except BaseException:
            self.lease.close()
            raise

    def connect(self):
        connection = sqlite3.connect(self.database, timeout=8)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        return connection

    def restore(self):
        with closing(self.connect()) as connection, connection:
            connection.execute("""UPDATE activity SET state='Failed', error=?, finished=CURRENT_TIMESTAMP, progress=NULL, progress_label=NULL, fps=NULL
                WHERE mode!='Server' AND server IS NULL AND state='Processing'""", (INTERRUPTED,))
            connection.execute("""UPDATE activity SET state='Failed', error=?, finished=CURRENT_TIMESTAMP, progress=NULL, progress_label=NULL, fps=NULL
                WHERE server IS NOT NULL AND server_job IS NULL
                AND state IN ('Queued','Preparing','Uploading')""", (UPLOAD_INTERRUPTED,))
            return [dict(row) for row in connection.execute("SELECT * FROM activity ORDER BY rowid")]

    def rows(self):
        with closing(self.connect()) as connection:
            return [dict(row) for row in connection.execute("SELECT * FROM activity ORDER BY rowid")]

    def last_server(self):
        with closing(self.connect()) as connection:
            row = connection.execute("SELECT server FROM desktop_settings WHERE singleton=1").fetchone()
            return row[0] if row else None

    def save_server(self, server):
        with closing(self.connect()) as connection, connection:
            connection.execute("""INSERT INTO desktop_settings VALUES (1,?)
                ON CONFLICT(singleton) DO UPDATE SET server=excluded.server""", (server,))

    def dvd_image_format(self):
        with closing(self.connect()) as connection:
            row = connection.execute("SELECT value FROM desktop_preferences WHERE name='dvd_image_format'").fetchone()
        return row[0] if row and row[0] in (".iso", ".cue") else ".iso"

    def save_dvd_image_format(self, suffix):
        if suffix not in (".iso", ".cue"):
            raise ValueError("Choose ISO or BIN/CUE.")
        with closing(self.connect()) as connection, connection:
            connection.execute("""INSERT INTO desktop_preferences VALUES ('dvd_image_format', ?)
                ON CONFLICT(name) DO UPDATE SET value=excluded.value""", (suffix,))

    def dvd_match(self, disc_key):
        with closing(self.connect()) as connection:
            row = connection.execute("SELECT match FROM dvd_matches WHERE disc_key=?", (disc_key,)).fetchone()
            return json.loads(row[0]) if row else None

    def save_dvd_match(self, disc_key, match):
        with closing(self.connect()) as connection, connection:
            if match is None:
                connection.execute("DELETE FROM dvd_matches WHERE disc_key=?", (disc_key,))
            else:
                connection.execute("""INSERT INTO dvd_matches VALUES (?,?)
                    ON CONFLICT(disc_key) DO UPDATE SET match=excluded.match""", (disc_key, json.dumps(match)))

    def dvd_movie(self, movie_id):
        with closing(self.connect()) as connection:
            row = connection.execute("SELECT details FROM dvd_movies WHERE movie_id=?", (movie_id,)).fetchone()
            return json.loads(row[0]) if row else None

    def save_dvd_movie(self, movie_id, details):
        with closing(self.connect()) as connection, connection:
            connection.execute("""INSERT INTO dvd_movies VALUES (?,?)
                ON CONFLICT(movie_id) DO UPDATE SET details=excluded.details""", (movie_id, json.dumps(details)))

    def enqueue(self, files, mode, destination, options=(), *, server=None, server_delivery=False, media_type=None):
        return self.enqueue_items(((path,options,file_size(path)) for path in files),mode,destination,
                                  server=server,server_delivery=server_delivery, media_type=media_type)

    def enqueue_items(self, items, mode, destination, *, server=None, server_delivery=False, cover=None, media_type=None):
        jobs = [dict(id=uuid4().hex, source=str(path), mode=mode, destination=str(destination),
                     options=json.dumps(options), state="Queued", original_bytes=size,
                     final_bytes=None, output=None, error=None, result_label=None,
                     server=server, server_delivery=server_delivery, media_type=media_type) for path,options,size in items]
        with closing(self.connect()) as connection, connection:
            connection.executemany("""INSERT INTO activity
                (id,source,mode,destination,options,state,original_bytes,server,server_delivery,media_type)
                VALUES (:id,:source,:mode,:destination,:options,:state,:original_bytes,:server,:server_delivery,:media_type)""", jobs)
            if cover and jobs:
                digest = sha256(cover).hexdigest()
                connection.execute("INSERT OR IGNORE INTO activity_covers VALUES (?,?)",(digest,cover))
                connection.executemany("INSERT INTO activity_cover_refs VALUES (?,?)",
                                       ((job["id"],digest) for job in jobs))
        return jobs

    def update(self, job, state, *, output=None, error=None, job_id=None, final_bytes=None, result_label=None):
        finished = state in TERMINAL
        result = dict(job, state=state, output=str(output) if output is not None else None,
                      final_bytes=file_size(output) if output is not None else final_bytes,
                      error=error, result_label=result_label)
        with closing(self.connect()) as connection, connection:
            connection.execute("""UPDATE activity SET state=:state, output=:output,
                final_bytes=:final_bytes, error=:error, result_label=:result_label,
                server_job=COALESCE(:job_id, server_job),
                progress=CASE WHEN :state='Completed' THEN 100 ELSE NULL END, progress_label=NULL, fps=NULL,
                finished=CASE WHEN :finished THEN CURRENT_TIMESTAMP ELSE NULL END WHERE id=:id""",
                {**result, "finished": finished, "job_id": job_id})
        return result

    def set_progress(self, identifier, state, percent, label=None, fps=None):
        if type(percent) not in (int, float) or not 0 <= percent <= 100:
            return False
        percent = int(percent)
        if type(fps) not in (int, float) or not math.isfinite(fps) or fps <= 0:
            fps = None
        with closing(self.connect()) as connection, connection:
            updated = connection.execute("""UPDATE activity SET progress=?, progress_label=?, fps=?
                WHERE id=? AND state=? AND (progress IS NOT ? OR progress_label IS NOT ? OR fps IS NOT ?)""",
                (percent, label, fps, identifier, state, percent, label, fps))
            return bool(updated.rowcount)

    def pending_server(self, server):
        with closing(self.connect()) as connection:
            return [dict(row) for row in connection.execute("""SELECT * FROM activity
                WHERE server=? AND server_job IS NOT NULL AND state NOT IN (?,?) ORDER BY rowid""",
                (server, *TERMINAL))]

    def job(self, identifier):
        with closing(self.connect()) as connection:
            row = connection.execute("SELECT * FROM activity WHERE id=?", (identifier,)).fetchone()
            return dict(row) if row else None

    def append_log(self, identifier, message, severity="Info"):
        stamp = datetime.now().isoformat(sep=" ",timespec="milliseconds")
        entry = f"{stamp} [{severity}] {message}\n"[:LOG_LIMIT]
        with closing(self.connect()) as connection, connection:
            connection.execute("""INSERT INTO activity_logs VALUES (?,?)
                ON CONFLICT(activity_id) DO UPDATE
                SET content=substr(activity_logs.content || excluded.content, -?)""",
                (identifier, entry, LOG_LIMIT))

    def read_log(self, identifier):
        with closing(self.connect()) as connection:
            row = connection.execute("SELECT content FROM activity_logs WHERE activity_id=?", (identifier,)).fetchone()
            return row[0] if row else ""

    def cover(self, identifier):
        with closing(self.connect()) as connection:
            row = connection.execute("""SELECT image FROM activity_covers JOIN activity_cover_refs USING(digest)
                WHERE job=?""",(identifier,)).fetchone()
            return row[0] if row else None

    def clear_finished(self, media="All media"):
        with closing(self.connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                "SELECT id, source, mode, media_type FROM activity WHERE state IN (?,?)", TERMINAL)
            selected = [row["id"] for row in rows if matches_media(dict(row), media)]
            connection.executemany("DELETE FROM activity WHERE id=?", ((key,) for key in selected))
            connection.execute("""DELETE FROM activity_covers WHERE NOT EXISTS
                (SELECT 1 FROM activity_cover_refs WHERE digest=activity_covers.digest)""")
        return selected

    def close(self):
        self.lease.close()
