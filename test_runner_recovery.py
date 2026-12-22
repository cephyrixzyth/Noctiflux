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


if __name__ == "__main__":
    unittest.main()
