from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import app
import server_backups


class ServerBackupsTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.data = Path(folder) / "data"
        self.enterContext(patch.object(app, "DATA", self.data))
        app.setup()
        self.db = self.enterContext(closing(app.db()))

    def test_daily_boundary_counts_and_retention_survive_reopening(self):
        now = datetime(2026, 10, 21, 16, tzinfo=timezone.utc).timestamp()
        first = server_backups.run(self.db, self.data, manual=True, now=now-86400)
        second = server_backups.run(self.db, self.data, manual=True, now=now)
        unrelated = self.data / "backups" / "other.zip"
        unrelated.write_bytes(b"external")
        with self.db:
            server_backups.configure(self.db, {"enabled": True, "frequencyDays": 7, "keep": 2})
        due = server_backups.details(self.db, self.data)["nextDue"]
        self.assertEqual(due, datetime(2026, 10, 28, tzinfo=timezone.utc).timestamp())
        self.assertIsNone(server_backups.run(self.db, self.data, now=due-1))
        record = server_backups.run(self.db, self.data, now=due)
        self.assertEqual(record["kind"], "Automatic")
        self.assertEqual(record["counts"], {"files": 0, "flows": 2, "libraries": 0})

        with closing(app.db()) as reopened:
            self.assertIsNone(server_backups.run(reopened, self.data, now=due+1))
            kept = server_backups.details(reopened, self.data)["backups"]
        self.assertEqual([entry["id"] for entry in kept], [record["id"], second["id"]])
        self.assertFalse((unrelated.parent / (first["id"]+".zip")).exists())
        self.assertEqual(unrelated.read_bytes(), b"external")

        archive = unrelated.parent / (record["id"]+".zip")
        self.assertEqual(archive.stat().st_mode & 0o777, 0o600)
        with ZipFile(archive) as bundle:
            snapshot = self.data.parent / "queue.sqlite"
            snapshot.write_bytes(bundle.read("queue.sqlite"))
        with closing(sqlite3.connect(snapshot)) as con:
            self.assertEqual(con.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            self.assertEqual(con.execute("SELECT COUNT(*) FROM flows").fetchone(), (2,))

    def test_failed_scheduled_snapshot_retains_previous_archive(self):
        now = datetime(2026, 10, 21, tzinfo=timezone.utc).timestamp()
        previous = server_backups.run(self.db, self.data, manual=True, now=now-86400)
        with self.db:
            server_backups.configure(self.db, {"enabled": True, "frequencyDays": 1, "keep": 1})
        with patch("server_backups.snapshot_archive", side_effect=OSError("disk fixture")) as snapshot:
            with self.assertRaisesRegex(ValueError, "Could not write"):
                server_backups.run(self.db, self.data, now=now)
            self.assertIsNone(server_backups.run(self.db, self.data, now=now+1))
            snapshot.assert_called_once()
        self.assertIsNotNone(server_backups.policy(self.db)["error"])
        self.assertEqual(server_backups.list_backups(self.data), [previous])
