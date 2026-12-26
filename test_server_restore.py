from contextlib import closing
from io import BytesIO
from pathlib import Path
import os
import tempfile
import time
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import app
import backup
import maintenance
import server_backups
import server_restore


class ServerRestoreTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.data = self.root / "data"
        self.enterContext(patch.object(app, "DATA", self.data))
        self.enterContext(patch.object(maintenance, "restart_supported", True))
        self.addCleanup(maintenance.draining.clear)
        app.setup()

    def rename_flow(self, name):
        with closing(app.db()) as con, con:
            con.execute("UPDATE flows SET name=? WHERE id=1", (name,))

    def flow_name(self):
        with closing(app.db()) as con:
            return con.execute("SELECT name FROM flows WHERE id=1").fetchone()[0]

    def test_preflight_and_startup_failure_leave_prior_data_and_rollback_receipt(self):
        self.rename_flow("Backed up flow")
        with closing(app.db()) as con:
            selected = server_backups.run(con, self.data, manual=True)
        self.rename_flow("Previous flow")
        with closing(app.db()) as con:
            result = server_restore.stage(con, self.data, ("admin", "admin"), "127.0.0.1", key=selected["id"])
        self.assertEqual(self.flow_name(), "Previous flow")
        self.assertTrue(server_restore.state(self.data)["pending"])
        started = []

        def startup():
            started.append(self.flow_name())
            if len(started) == 1:
                raise RuntimeError("Injected first-start failure")
            app.setup()

        with self.assertLogs(server_restore.LOG, "ERROR"):
            with backup.exclusive(self.data):
                server_restore.initialize(self.data, startup)
        self.assertEqual(started, ["Backed up flow", "Previous flow"])
        self.assertEqual(server_restore.state(self.data)["last"]["outcome"], "Rolled back")
        self.assertEqual(server_restore.state(self.data)["last"]["id"], result["id"])
        self.assertFalse(server_restore.state(self.data)["pending"])

    def test_online_restore_swaps_the_key_and_rolls_it_back_with_the_database(self):
        import credential_store
        import plugin_settings

        key_file = self.data / credential_store.KEY_NAME
        archived, previous = {"access_token":"archived-plugin-token"}, {"access_token":"live-plugin-token"}
        with closing(app.db()) as con, con:
            plugin_settings.store(con, "Gotify", archived)
        archived_key = key_file.read_bytes()
        record, content = self.online_archive()
        with ZipFile(BytesIO(content)) as archive:
            self.assertIn(credential_store.KEY_NAME, archive.namelist())
            self.assertNotIn(archived["access_token"].encode(), archive.read("queue.sqlite"))

        with closing(app.db()) as con, con:
            plugin_settings.clear(con, "Gotify")
            key_file.unlink()
            plugin_settings.store(con, "Gotify", previous)
        previous_key = key_file.read_bytes()
        self.assertNotEqual(previous_key, archived_key)
        with closing(app.db()) as con:
            server_restore.stage(con, self.data, ("admin","admin"), "127.0.0.1", key=record["id"])
        starts = []
        def startup():
            with closing(app.db()) as con:
                starts.append((key_file.read_bytes(), plugin_settings.values(con, "Gotify")))
            if len(starts) == 1:
                raise RuntimeError("Injected candidate failure")
            app.setup()
        with self.assertLogs(server_restore.LOG, "ERROR"), backup.exclusive(self.data):
            server_restore.initialize(self.data, startup)
        self.assertEqual(starts, [(archived_key, archived), (previous_key, previous)])
        maintenance.draining.clear()

        damaged = BytesIO()
        with ZipFile(BytesIO(content)) as archive, ZipFile(damaged, "w") as invalid:
            for name in archive.namelist():
                if name != credential_store.KEY_NAME:
                    invalid.writestr(name, archive.read(name))
        with self.assertRaisesRegex(ValueError, "key is missing"):
            self.upload(damaged.getvalue())
        self.assertFalse(server_restore.state(self.data)["pending"])
        with closing(app.db()) as con:
            server_restore.stage(con, self.data, ("admin","admin"), "127.0.0.1", key=record["id"])
        self.restart()
        self.assertEqual(key_file.read_bytes(), archived_key)
        with closing(app.db()) as con:
            self.assertEqual(plugin_settings.values(con, "Gotify"), archived)

    def test_interrupted_full_replacement_restores_preexisting_entries(self):
        restore = server_restore.directory(self.data)
        ident = "f" * 32
        work = restore / ident
        candidate = work / "candidate"
        candidate.mkdir(parents=True)
        (work / "previous").mkdir()
        (self.data / "media").mkdir()
        (self.data / "media" / "picture").write_bytes(b"previous media")
        (candidate / "new").write_bytes(b"uploaded contents")
        with closing(app.db()) as con:
            con.execute("PRAGMA journal_mode=WAL")
        names = ["media", "new", "queue.sqlite"]
        document = dict(id=ident, mode="full", phase="applying", names=names,
                        original=["media", "queue.sqlite"], source="upload")
        server_restore.write_document(restore / "pending.json", document)
        server_restore.apply_plan(self.data, work, names[:2])
        with backup.exclusive(self.data):
            server_restore.initialize(self.data, app.setup)
        self.assertEqual((self.data / "media" / "picture").read_bytes(), b"previous media")
        self.assertFalse((self.data / "new").exists())
        self.assertEqual(self.flow_name(), "Archive a file")
        self.assertEqual(server_restore.state(self.data)["last"]["outcome"], "Rolled back")
        with backup.exclusive(self.data):
            server_restore.initialize(self.data, app.setup)
            self.assertTrue(work.is_dir())
            os.utime(work, (time.time() - server_restore.KEEP_REPLACED_SECONDS - 60,) * 2)
            server_restore.initialize(self.data, app.setup)
        self.assertFalse(work.exists())
        self.assertEqual(server_restore.state(self.data)["last"]["outcome"], "Rolled back")

    def test_invalid_archive_cannot_queue_restart_or_modify_data(self):
        stream = BytesIO()
        with ZipFile(stream, "w") as archive:
            archive.writestr("../escaped", b"bytes")
            archive.write(self.data / "queue.sqlite", "queue.sqlite")
        size = stream.tell()
        stream.seek(0)
        with closing(app.db()) as con, self.assertRaisesRegex(ValueError, "Invalid backup archive entry"):
            server_restore.stage(con, self.data, ("admin", "admin"), "127.0.0.1", stream=stream, size=size)
        self.assertFalse((self.data / "escaped").exists())
        self.assertFalse(maintenance.draining.is_set())
        self.assertFalse(server_restore.state(self.data)["pending"])
        self.assertEqual(list(server_restore.directory(self.data).iterdir()), [])
        self.assertEqual(server_backups.list_backups(self.data), [])

    def online_archive(self):
        with closing(app.db()) as con:
            record = server_backups.run(con, self.data, manual=True)
        with server_backups.open_saved(self.data, record["id"]) as (archive, _):
            archive.seek(0)
            return record, archive.read()

    def upload(self, content, **options):
        with closing(app.db()) as con:
            return server_restore.stage(con, self.data, ("admin", "admin"), "127.0.0.1",
                                        stream=BytesIO(content), size=len(content), **options)["id"]

    def restart(self):
        with backup.exclusive(self.data):
            server_restore.initialize(self.data, app.setup)
        maintenance.draining.clear()

    def test_imported_online_archive_is_exportable_and_restorable_under_new_id(self):
        self.rename_flow("Backed up flow")
        original, content = self.online_archive()
        self.rename_flow("Changed flow")
        key = self.upload(content)
        self.assertNotEqual(key, original["id"])
        self.assertEqual(server_backups.list_backups(self.data), [original])
        self.restart()
        self.assertEqual(self.flow_name(), "Backed up flow")
        self.assertEqual(server_restore.state(self.data)["last"]["backupId"], key)
        with server_backups.open_saved(self.data, key) as (archive, record):
            self.assertEqual(archive.read(), content)
            self.assertEqual(record["kind"], "Imported")
            self.assertEqual(record["version"], original["version"])
            self.assertEqual(record["counts"], original["counts"])
        self.rename_flow("Changed again")
        with closing(app.db()) as con:
            server_restore.stage(con, self.data, ("admin", "admin"), "127.0.0.1", key=key)
        self.restart()
        self.assertEqual(self.flow_name(), "Backed up flow")
        with closing(app.db()) as con:
            server_backups.configure(con, {"enabled": True, "frequencyDays": 1, "keep": 1})
            recent = server_backups.run(con, self.data, manual=True, now=record["created"] + 1)
        self.assertEqual(server_backups.list_backups(self.data), [recent])
        self.assertFalse((self.data / "backups" / key).exists())

    def test_import_publication_failure_unwinds_data_switch_and_archive(self):
        self.rename_flow("Backed up flow")
        original, content = self.online_archive()
        self.rename_flow("Changed flow")
        key = self.upload(content)
        sync = server_restore.sync_directory
        published = self.data / "backups" / key

        def interrupt_after_publication(path):
            if Path(path).resolve() == published.parent.resolve() and published.exists():
                raise OSError("Backup publication failure")
            sync(path)

        with patch.object(server_restore, "sync_directory", side_effect=interrupt_after_publication):
            with self.assertLogs(server_restore.LOG, "ERROR"):
                self.restart()
        self.assertEqual(self.flow_name(), "Changed flow")
        self.assertEqual(server_backups.list_backups(self.data), [original])
        self.assertEqual(server_restore.state(self.data)["last"]["outcome"], "Rolled back")
        self.assertFalse(published.exists())
