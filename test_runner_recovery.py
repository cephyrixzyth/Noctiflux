import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import app


class RunnerRecoveryTests(unittest.TestCase):
    def test_runner_survives_an_error_and_releases_its_job(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(app, "DATA", Path(folder)):
            app.setup()
            with closing(app.db()) as con, con:
                con.execute("INSERT INTO jobs(id,name,flow,steps,status) VALUES('k','a.txt','f','[]','Running')")
            calls = []
            resumed = threading.Event()

            def process(slot):
                calls.append(slot)
                if len(calls) == 1:
                    app.running_jobs[slot] = "k"
                    raise RuntimeError("database is locked")
                resumed.set()
                threading.Event().wait()

            with patch.object(app, "process", process), patch.object(app.time, "sleep", lambda seconds: None):
                threading.Thread(target=app.keep_processing, args=(0,), daemon=True).start()
                self.assertTrue(resumed.wait(10))
            with closing(app.db()) as con:
                status, stage = con.execute("SELECT status,stage FROM jobs WHERE id='k'").fetchone()
            self.assertEqual(status, "Failed")
            self.assertIn("database is locked", stage)
            self.assertNotIn(0, app.running_jobs)

    def test_job_is_released_once_the_database_is_back(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(app, "DATA", Path(folder)):
            app.setup()
            with closing(app.db()) as con, con:
                con.execute("INSERT INTO jobs(id,name,flow,steps,status) VALUES('k','a.txt','f','[]','Running')")
            app.running_jobs[0] = "k"
            real, outcomes = app.db, [sqlite3.OperationalError("gone"), sqlite3.OperationalError("gone")]

            def database():
                if outcomes:
                    raise outcomes.pop()
                return real()

            with patch.object(app, "db", database), patch.object(app.time, "sleep", lambda seconds: None):
                app.release_abandoned_job(0, RuntimeError("connection lost"))
            with closing(app.db()) as con:
                self.assertEqual(con.execute("SELECT status FROM jobs WHERE id='k'").fetchone(), ("Failed",))


if __name__ == "__main__":
    unittest.main()
