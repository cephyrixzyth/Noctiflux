from contextlib import closing
import sqlite3
import time
import unittest
import zlib

import job_events
import native_job_logs


class JobLogRetentionTests(unittest.TestCase):
    def test_live_pages_follow_committed_log_replacement(self):
        with closing(sqlite3.connect(":memory:")) as con, con:
            con.execute("CREATE TABLE jobs(id TEXT PRIMARY KEY,status TEXT)")
            con.execute("CREATE TABLE replaced_library_jobs(job TEXT PRIMARY KEY)")
            con.executemany("INSERT INTO jobs VALUES(?,'Running')", [("live",), ("other",)])
            job_events.setup(con)
            con.execute("INSERT INTO events(job,source,message) VALUES('live','server','server')")
            messages = [f"line {index}" for index in range(job_events.PAGE_SIZE+1)]
            con.executemany("INSERT INTO events(job,source,message) VALUES('live','runner',?)",
                            [(message,) for message in messages])
            first = job_events.page(con, "live", "runner", 0)
            self.assertTrue(first["more"])
            self.assertFalse(first["reset"])
            self.assertEqual([row[2] for row in first["events"]], messages[:-1])
            second = job_events.page(con, "live", "runner", first["after"])
            self.assertEqual([row[2] for row in second["events"]], messages[-1:])
            self.assertFalse(second["more"])
            self.assertEqual(job_events.page(con, "live", "runner", second["after"])["events"], [])

            con.execute("DELETE FROM events WHERE job='live' AND source='runner'")
            con.execute("INSERT INTO events(job,source,message) VALUES('live','runner','complete transcript')")
            con.execute("UPDATE jobs SET status='Complete' WHERE id='live'")
            complete = job_events.page(con, "live", "runner", second["after"])
            self.assertTrue(complete["reset"])
            self.assertEqual(complete["status"], "Complete")
            self.assertEqual([row[2] for row in complete["events"]], ["complete transcript"])
            self.assertEqual([row[2] for row in job_events.page(con, "live", "server", 0)["events"]], ["server"])
            self.assertTrue(job_events.page(con, "other", "runner", complete["after"])["reset"])
            con.execute("INSERT INTO replaced_library_jobs VALUES('live')")
            self.assertIsNone(job_events.page(con, "live", "runner", 0))

    def test_retention_uses_the_newest_entry_and_preserves_in_progress_logs(self):
        now = int(time.time())
        with closing(sqlite3.connect(":memory:")) as con, con:
            con.execute("CREATE TABLE jobs(id TEXT PRIMARY KEY, status TEXT, result TEXT)")
            con.execute("CREATE TABLE failure_runs(job TEXT, status TEXT)")
            con.executemany("INSERT INTO jobs VALUES(?,?,'output')", [
                ("missing", "Failed"), ("split", "Complete"), ("current", "Complete"),
                ("boundary", "Complete"), ("held", "Queued"), ("running", "Running"), ("stopping", "Stopping"),
            ])
            con.execute("INSERT INTO failure_runs VALUES('missing','Sleeping')")
            job_events.setup(con)
            native_job_logs.setup(con)
            rows = [
                ("split", "runner", 90_000, "old runner"),
                ("split", "server", 20_000, "new server"),
                ("current", "runner", 90_000, "older context"),
                ("current", "runner", 20_000, "new runner"),
                ("boundary", "runner", 86_400, "exactly one day"),
                ("held", "runner", 90_000, "held job"),
                ("running", "runner", 90_000, "active lease"),
                ("stopping", "runner", 90_000, "cancellation requested"),
                ("missing", "server", 90_000, "pending failure flow"),
                ("orphan", "runner", 3600, "retired log"),
                ("recent orphan", "runner", 3599, "recent log"),
            ]
            con.executemany("INSERT INTO events(job,source,stamp,message) VALUES(?,?,datetime(?,'unixepoch'),?)",
                            [(job, source, now-age, text) for job,source,age,text in rows])
            con.executemany("INSERT INTO native_job_logs VALUES(?,?,?,?)", [
                ("split", "runner", zlib.compress(b"archived old"), now - 90_000),
                ("split", "server", zlib.compress(b"archived recent"), now - 20_000),
            ])
            job_events.prune(con, 0, now=now)
            self.assertEqual(con.execute("SELECT count(*) FROM events").fetchone(), (len(rows)-1,))
            self.assertEqual(native_job_logs.text(con, "split", "runner"), "archived old")
            job_events.prune(con, 1, now=now)
            self.assertEqual([row[0] for row in con.execute("SELECT message FROM events ORDER BY rowid")],
                             [text for *_,text in rows if text not in ("old runner", "retired log")])
            self.assertIsNone(native_job_logs.text(con, "split", "runner"))
            self.assertEqual(native_job_logs.text(con, "split", "server"), "archived recent")
            self.assertEqual(con.execute("SELECT status,result FROM jobs WHERE id='split'").fetchone(),
                             ("Complete", "output"))
            con.execute("UPDATE failure_runs SET status='Complete'")
            job_events.prune(con, 1, now=now+1)
            self.assertFalse(con.execute("SELECT 1 FROM events WHERE job IN ('missing','boundary')").fetchone())

    def test_legacy_imported_artifacts_receive_a_retention_clock_once(self):
        with closing(sqlite3.connect(":memory:")) as con, con:
            con.execute("CREATE TABLE jobs(id TEXT PRIMARY KEY)")
            con.execute("CREATE TABLE native_job_logs(job TEXT, kind TEXT, content BLOB, PRIMARY KEY(job,kind))")
            con.execute("INSERT INTO native_job_logs VALUES('job','runner',?)", (zlib.compress(b"original"),))
            native_job_logs.setup(con)
            written_at, = con.execute("SELECT written_at FROM native_job_logs").fetchone()
            self.assertLessEqual(abs(written_at - time.time()), 2)
            con.execute("UPDATE native_job_logs SET written_at=?", (written_at - 90_000,))
            native_job_logs.setup(con)
            self.assertEqual(con.execute("SELECT written_at FROM native_job_logs").fetchone(), (written_at - 90_000,))
            self.assertEqual(native_job_logs.text(con, "job", "runner"), "original")
