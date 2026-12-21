from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import app
import backup
import credential_store
import media_connections
import plugin_settings


class CredentialStoreTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.data = self.root / "data"
        self.database = self.data / "queue.sqlite"
        self.enterContext(patch.object(app, "DATA", self.data))
        app.setup()

    def test_migration_compacts_legacy_credentials_and_preserves_values(self):
        active = {"server_url":"http://localhost", "access_token":"legacy-active-plugin-credential"}
        media = {"server_url":"https://plex.example.test", "access_token":"legacy-active-media-credential", "mapping":[]}
        deleted = b"legacy-freelist-credential"
        with closing(app.db()) as old:
            old.execute("PRAGMA journal_mode=WAL")
            old.execute("PRAGMA wal_autocheckpoint=0")
            old.execute("PRAGMA secure_delete=OFF")
            with old:
                old.execute("INSERT INTO plugin_settings VALUES(?,?)", ("Gotify", json.dumps(active)))
                old.execute("INSERT INTO media_connections VALUES(?,?)", ("Plex", json.dumps(media)))
                old.execute("INSERT INTO plugin_settings VALUES(?,?)", ("Unused", json.dumps({"token":deleted.decode()*200})))
            with old:
                old.execute("DELETE FROM plugin_settings WHERE package='Unused'")
            journal = self.database.with_name(self.database.name + "-wal")
            self.assertIn(deleted, journal.read_bytes())
            app.setup()
            for credential in (deleted, active["access_token"].encode(), media["access_token"].encode()):
                self.assertNotIn(credential, journal.read_bytes())
            self.assertEqual(plugin_settings.values(old, "Gotify"), active)
            self.assertEqual(media_connections.settings("Plex", old), media)
            self.assertFalse(old.execute("SELECT 1 FROM plugin_credential_cleanup").fetchone())
        self.assertEqual((self.data / credential_store.KEY_NAME).stat().st_mode & 0o777, 0o600)
        raw = self.database.read_bytes()
        for credential in (deleted, active["access_token"].encode(), media["access_token"].encode()):
            self.assertNotIn(credential, raw)

    def test_readable_copy_requires_matching_key_and_authenticates_identities(self):
        values = {"access_token":"protected-api-credential"}
        with closing(app.db()) as con, con:
            plugin_settings.store(con,"Gotify",values)
        copy = self.root / "copied.sqlite"
        backup.copy_database(self.database, copy)
        key = credential_store.key_path(copy)
        self.assertEqual(key.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(values["access_token"].encode(), copy.read_bytes())
        with closing(sqlite3.connect(copy)) as con, con:
            self.assertEqual(plugin_settings.values(con,"Gotify"), values)
            raw, = con.execute("SELECT document FROM plugin_settings WHERE package='Gotify'").fetchone()
            con.execute("INSERT INTO plugin_settings VALUES('Other',?)", (raw,))
            with self.assertRaisesRegex(ValueError, "failed authentication"):
                plugin_settings.values(con,"Other")
            key.unlink()
            with self.assertRaisesRegex(ValueError, "key is missing"):
                plugin_settings.values(con,"Gotify")
            with self.assertRaisesRegex(ValueError, "key is missing"):
                plugin_settings.store(con,"Apprise",{"access_token":"another-credential"})
            self.assertFalse(key.exists())

    def test_cold_backup_extracts_credentials_and_verifies_the_key(self):
        with closing(app.db()) as con, con:
            plugin_settings.store(con, "Gotify", {"access_token":"cold-backup-token"})
        archive = self.root / "cold.zip"
        backup.backup(self.data, archive)
        restored = self.root / "restored"
        backup.restore(archive, restored)
        with closing(sqlite3.connect(restored / self.database.name)) as con:
            self.assertEqual(plugin_settings.values(con, "Gotify"), {"access_token":"cold-backup-token"})
        self.assertEqual((restored / credential_store.KEY_NAME).stat().st_mode & 0o777, 0o600)
