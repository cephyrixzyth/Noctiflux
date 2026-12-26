"""The database locks that keep a second server out must survive a PostgreSQL restart."""
from contextlib import closing, ExitStack
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import server_database
import workshop_db

PG = os.environ.get("NOCTIFLUX_TEST_SERVER_POSTGRES", "")


@unittest.skipUnless(PG, "Set NOCTIFLUX_TEST_SERVER_POSTGRES")
class OwnerLockTests(unittest.TestCase):
    def setUp(self):
        import psycopg

        name = "owner_" + uuid4().hex
        admin = psycopg.connect(PG, autocommit=True)
        self.addCleanup(admin.close)
        admin.execute(f"CREATE DATABASE {name}")
        self.addCleanup(admin.execute, f"DROP DATABASE {name} WITH (FORCE)")
        self.admin, self.name = admin, name
        self.url = urlunsplit(urlsplit(PG)._replace(path="/" + name))

    def disconnect_everyone(self):
        self.admin.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname=%s", (self.name,))

    def test_workshop_takes_its_lock_again(self):
        database = workshop_db.Database(Path("unused"), self.url)
        rival = workshop_db.Database(Path("unused"), self.url)
        self.addCleanup(rival.close)
        self.addCleanup(database.close)
        with self.assertRaises(workshop_db.DatabaseError):
            database.connect()
        database.acquire()
        self.disconnect_everyone()
        with closing(database.connect()) as con:
            self.assertEqual(con.execute("SELECT 1").fetchone(), (1,))
        with self.assertRaisesRegex(workshop_db.DatabaseError, "Another Workshop"):
            rival.acquire()

        self.disconnect_everyone()
        rival.acquire()
        with patch.object(workshop_db, "RECLAIM_SECONDS", 0):
            database.next_claim = 0
            with self.assertRaisesRegex(workshop_db.DatabaseError, "Another Workshop"):
                database.connect()
            rival.close()
            database.connect().close()
        database.close()
        with self.assertRaises(workshop_db.DatabaseError):
            database.connect()

    def test_server_takes_its_lock_again(self):
        with TemporaryDirectory() as folder, patch.object(server_database, "OWNER_CHECK_SECONDS", 0.05), \
                self.assertLogs(server_database.LOG, "WARNING") as logs:
            with ExitStack() as guard:
                server_database.open_server(self.url, Path(folder), guard)
                first = self.lock_holder()
                self.disconnect_everyone()
                deadline = time.monotonic() + 20
                while self.lock_holder() in (None, first):
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.05)
                with self.assertRaisesRegex(ValueError, "already owns"), ExitStack() as other:
                    server_database.open_server(self.url, Path(folder), other)
                server_database.LOG.warning("done")
            self.assertIsNone(self.lock_holder())
        self.assertIn("done", logs.output[-1])

    def lock_holder(self):
        row = self.admin.execute("""SELECT l.pid FROM pg_locks l JOIN pg_database d ON d.oid=l.database
                                     WHERE l.locktype='advisory' AND d.datname=%s""", (self.name,)).fetchone()
        return row and row[0]


if __name__ == "__main__":
    unittest.main()
