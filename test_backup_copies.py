"""Copies of the server backups in a second folder."""
from contextlib import closing
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import app
import backup_copies
import server_backups
import server_database
from test_desk_security import DeskCase

DAY = 86400
NOW = 1_800_000_000


class BackupCopyTests(DeskCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(backup_copies, "in_container", return_value=False))
        self.second = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.target = self.second / backup_copies.FOLDER
        self.db = self.enterContext(closing(app.db()))

    def choose(self, folder=None, **settings):
        chosen = backup_copies.prepare(self.db, str(folder or self.second), self.data)
        with self.db:
            backup_copies.save(self.db, chosen)
            if settings:
                server_backups.configure(self.db, settings)

    def make(self, day):
        return server_backups.run(self.db, self.data, manual=True, now=NOW + day * DAY)["id"]

    def sync(self, now=NOW):
        backup_copies.sync(self.db, self.data, now=now)
        return backup_copies.details(self.db)

    def kept(self):
        return {path.stem[-32:] for path in self.target.iterdir()}

    def test_existing_and_new_backups_are_copied_and_old_copies_leave_with_the_keep_count(self):
        first = self.make(0)
        self.choose(enabled=True, frequencyDays=1, keep=2)
        self.assertTrue(backup_copies.details(self.db)["checking"])
        state = self.sync()
        self.assertEqual((state["count"], state["error"], state["checking"], state["copied"]), (1, None, False, NOW))
        copied = next(self.target.iterdir())
        self.assertEqual(copied.name, backup_copies.file_name(first, NOW))
        self.assertEqual(copied.read_bytes(), (self.data / "backups" / (first + ".zip")).read_bytes())
        self.assertEqual(copied.stat().st_mode & 0o777, 0o600)
        foreign = self.target / backup_copies.file_name("f" * 32, NOW - 900 * DAY)
        foreign.write_bytes(b"another server")

        second, third = self.make(1), self.make(2)
        self.sync()
        self.assertEqual(self.kept(), {second, third, "f" * 32})
        self.assertEqual(foreign.read_bytes(), b"another server")

    def test_deleting_a_backup_or_losing_the_data_folder_keeps_the_copies(self):
        self.choose(enabled=True, frequencyDays=1, keep=5)
        first = self.make(0)
        self.sync()
        server_backups.erase(self.data, first)
        second = self.make(1)
        self.sync()
        self.assertEqual(self.kept(), {first, second})

    def test_a_missing_disk_is_reported_and_caught_up_later(self):
        self.choose()
        first = self.make(0)
        away = self.second.with_name(self.second.name + "-away")
        self.second.rename(away)
        self.addCleanup(lambda: away.exists() and away.rename(self.second))
        self.assertIn("not available", self.sync()["error"])
        # An empty mount point must not be filled.
        self.second.mkdir()
        self.assertIn("no longer holds", self.sync(NOW + 601)["error"])
        self.assertEqual(list(self.second.iterdir()), [])
        # Other settings can be saved meanwhile.
        self.second.rmdir()
        self.choose(enabled=True, frequencyDays=3, keep=4)
        self.assertEqual(backup_copies.policy(self.db)["folder"], str(self.second))
        self.assertIn("not available", self.sync(NOW + 700)["error"])
        away.rename(self.second)
        with patch.object(backup_copies, "copy", side_effect=AssertionError("retried too soon")):
            self.sync(NOW + 701)
        self.assertIsNone(self.sync(NOW + 1400)["error"])
        self.assertEqual(self.kept(), {first})

    def test_a_replaced_disk_is_filled_again_after_saving(self):
        first = self.make(0)
        self.choose()
        self.sync()
        for path in self.target.iterdir():
            path.unlink()
        self.target.rmdir()
        self.choose()
        self.sync()
        self.assertEqual(self.kept(), {first})

    def test_a_failed_write_keeps_the_backup_and_leaves_no_partial_copy(self):
        self.choose()
        first = self.make(0)
        with patch("backup_copies.os.fsync", side_effect=OSError(28, "No space left on device")):
            self.assertIn("No space left on device", self.sync()["error"])
        self.assertEqual(list(self.target.iterdir()), [])
        self.assertEqual([row["id"] for row in server_backups.list_backups(self.data)], [first])
        with patch.object(ZipFile, "testzip", return_value="queue.sqlite"):
            self.assertIn("read back", self.sync(NOW + 601)["error"])
        self.assertEqual(list(self.target.iterdir()), [])

    def test_unsuitable_folders_are_refused(self):
        plain = self.second / "file"
        plain.write_text("x")
        for folder in ("relative/path", str(self.data), str(self.data / "backups"), str(self.second / "absent"), str(plain), "/a\nb", 7):
            with self.subTest(folder=folder), self.assertRaises(ValueError):
                backup_copies.prepare(self.db, folder, self.data)
        self.assertIsNone(backup_copies.prepare(self.db, "  ", self.data))
        with patch.object(backup_copies, "in_container", return_value=True), \
                patch.object(Path, "stat", return_value=os.stat("/")), \
                self.assertRaisesRegex(ValueError, "inside the container"):
            backup_copies.check(self.second)

    def test_the_desk_saves_the_folder_and_shows_problems_to_administrators(self):
        self.serve()
        settings = {"action": "settings", "enabled": False, "frequencyDays": 1, "keep": 10}
        status, _, body = self.call("POST", "/backups", document={**settings, "copyFolder": str(self.second)})
        self.assertEqual((status, json.loads(body)["copies"]["folder"]), (200, str(self.second)))
        status, _, body = self.call("POST", "/backups", document={**settings, "copyFolder": str(self.data)})
        self.assertEqual(status, 400, body)
        # A client that does not know the setting leaves it alone.
        self.assertEqual(self.call("POST", "/backups", document=settings)[0], 200)
        self.assertEqual(backup_copies.policy(self.db)["folder"], str(self.second))
        self.make(0)
        self.target.rmdir()
        self.sync()
        problems = json.loads(self.call("GET", "/api?jobs=view&dashboard=1")[2])["dashboard"]["backups"]
        self.assertEqual(len(problems), 1)
        self.assertEqual(self.call("POST", "/backups", document={**settings, "copyFolder": ""})[0], 200)
        self.assertEqual(backup_copies.details(self.db)["folder"], "")

    def test_an_older_external_database_gets_the_table(self):
        with self.db as con:
            con.execute(f"DROP TABLE {backup_copies.TABLE}")
            manifest = {"schema": [list(row) for row in con.execute(
                "SELECT type,name,tbl_name,sql FROM sqlite_schema WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%'")]}
            con.execute(f"CREATE TABLE {server_database.MANIFEST}(snapshot TEXT NOT NULL)")
            con.execute(f"INSERT INTO {server_database.MANIFEST} VALUES(?)", (json.dumps(manifest),))
            created = []

            def create(_, table, schema, definition):
                created.append(table)
                con.execute(schema)

            server_database.migrate_runtime_storage(con, manifest, create, drop_default_index=lambda: None)
            self.assertEqual(created, [backup_copies.TABLE])


# The imported base class holds no tests of its own.
del DeskCase


if __name__ == "__main__":
    unittest.main()
