import json
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import agents
import app
import libraries


class ScanCopyTests(unittest.TestCase):
    """Scanning records a file. The working copy is made when a runner takes the job."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.data = root / "data"
        self.data.mkdir()
        self.watch = root / "watch"
        self.watch.mkdir()
        self.source = self.watch / "film.txt"
        self.source.write_bytes(b"first contents")
        patcher = patch.object(app, "DATA", self.data)
        patcher.start()
        self.addCleanup(patcher.stop)
        app.setup()
        with closing(app.db()) as con:
            flow, = con.execute("SELECT id FROM flows LIMIT 1").fetchone()
            with con:
                libraries.create(con, dict(name="Films", path=str(self.watch), flow=flow, settle=0))
        libraries.scan_due(app.db, self.data, threading.Event())
        with closing(app.db()) as con:
            self.job, = con.execute("SELECT id FROM jobs").fetchone()

    def copy(self):
        return self.data / self.job / "input"

    def claim(self):
        with closing(app.db()) as con, con:
            con.execute("BEGIN IMMEDIATE")
            selected, _ = agents.claim(con, app.CLAIM, self.data, agents.local_uid(), 0, time.time(), local=True)
            return selected

    def test_scan_records_the_file_without_copying_it(self):
        self.assertFalse(self.copy().exists())
        with closing(app.db()) as con:
            times, = con.execute("SELECT source_times FROM job_sources WHERE job=?", (self.job,)).fetchone()
            self.assertEqual(json.loads(times)[libraries.COPY_PENDING], libraries.signature(self.source.stat()))
            size, = con.execute("SELECT input_bytes FROM report_jobs WHERE job=?", (self.job,)).fetchone()
            self.assertEqual(size, len(b"first contents"))

    def test_claim_leaves_the_copy_to_the_runner(self):
        self.assertEqual(self.claim()[0], self.job)
        self.assertFalse(self.copy().exists())
        with closing(app.db()) as con:
            self.assertTrue(libraries.ensure_input(con, self.data, self.job))
            self.assertEqual(self.copy().read_bytes(), b"first contents")
            self.assertTrue(libraries.ensure_input(con, self.data, self.job))
        self.assertEqual([entry.name for entry in self.copy().parent.iterdir() if entry.name.startswith("input")], ["input"])

    def test_a_file_changed_before_the_claim_is_copied_as_it_is_now(self):
        self.source.write_bytes(b"second contents, longer")
        self.assertEqual(self.claim()[0], self.job)
        with closing(app.db()) as con:
            self.assertTrue(libraries.ensure_input(con, self.data, self.job))
        self.assertEqual(self.copy().read_bytes(), b"second contents, longer")

    def test_a_file_changed_after_the_claim_is_not_copied(self):
        self.assertEqual(self.claim()[0], self.job)
        self.source.write_bytes(b"changed while waiting for the runner")
        with closing(app.db()) as con:
            self.assertFalse(libraries.ensure_input(con, self.data, self.job))
        self.assertFalse(self.copy().exists())
        self.assertEqual(list(self.copy().parent.glob("input*")), [])

    def test_a_removed_file_is_not_copied(self):
        self.source.unlink()
        with closing(app.db()) as con:
            self.assertFalse(libraries.ensure_input(con, self.data, self.job))

    def test_jobs_with_a_copy_or_without_a_pending_one_are_left_alone(self):
        with closing(app.db()) as con:
            self.assertTrue(libraries.ensure_input(con, self.data, "0" * 32))
            self.copy().write_bytes(b"already here")
            self.source.unlink()
            self.assertTrue(libraries.ensure_input(con, self.data, self.job))
        self.assertEqual(self.copy().read_bytes(), b"already here")


if __name__ == "__main__":
    unittest.main()
