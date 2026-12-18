import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

import backup


class DatabaseCopyTests(unittest.TestCase):
    def test_server_command_copies_committed_wal_data_into_a_private_single_file(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "source #?.sqlite"
            target = Path(folder) / "copied.sqlite"
            with closing(sqlite3.connect(source)) as db:
                self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
                db.execute("PRAGMA wal_autocheckpoint=0")
                db.execute("CREATE TABLE data(id INTEGER PRIMARY KEY, payload BLOB)")
                db.execute("INSERT INTO data VALUES(1,?)", (b"\x00\xff",))
                db.commit()
                db.execute("INSERT INTO data VALUES(2,?)", (b"uncommitted",))
                self.assertTrue(source.with_name(source.name + "-wal").stat().st_size)

                app = Path(__file__).with_name("app.py")
                command = [sys.executable, str(app), "--copy-db", "--src", str(source), "--dest", str(target)]
                subprocess.run(command, check=True, capture_output=True, timeout=10)
                with closing(sqlite3.connect(target.as_uri() + "?mode=ro", uri=True)) as copied:
                    self.assertEqual(copied.execute("PRAGMA journal_mode").fetchone(), ("delete",))
                    self.assertEqual(copied.execute("SELECT * FROM data").fetchall(), [(1, b"\x00\xff")])
                original_copy = target.read_bytes()
                self.assertEqual(target.stat().st_mode & 0o777, 0o600)
                self.assertFalse(target.with_name(target.name + "-wal").exists())
                self.assertFalse(target.with_name(target.name + "-shm").exists())
                db.commit()
                retry = subprocess.run(command, capture_output=True, timeout=10)
                self.assertEqual(retry.returncode, 1)
                self.assertEqual(target.read_bytes(), original_copy)
                self.assertEqual(db.execute("SELECT count(*) FROM data").fetchone(), (2,))

    def test_invalid_databases_do_not_publish_a_copy(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "invalid.sqlite"
            target = Path(folder) / "copied.sqlite"
            source.write_text("invalid")
            with self.assertRaises(sqlite3.DatabaseError):
                backup.copy_database(source, target)
            self.assertEqual(list(Path(folder).iterdir()), [source])
