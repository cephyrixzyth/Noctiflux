import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import libraries
import reporting


class DeliveryStagingTests(unittest.TestCase):
    def prepared(self, root):
        base = Path(root)
        watch, finished, data = base / "watch", base / "finished", base / "data"
        for folder in (watch, finished, data):
            folder.mkdir()
        (watch / "original.txt").write_text("original")

        def db():
            return sqlite3.connect(data / "queue.sqlite", timeout=1)

        with closing(db()) as con, con:
            con.executescript("""CREATE TABLE jobs(id,name,flow,steps,status,stage,result);
                CREATE TABLE flows(id INTEGER PRIMARY KEY,name,steps);
                INSERT INTO flows VALUES(1,'Copy','["Copy file"]');""")
            libraries.setup(con)
            reporting.setup(con, data)
            libraries.create(con, dict(name="Media", path=str(watch), flow=1, settle=0, destination=str(finished),
                                       collision="unique", file_type="ebook", extensions=["txt"]))
        libraries.scan_due(db, data, threading.Event())
        with closing(db()) as con:
            [(key,)] = con.execute("SELECT id FROM jobs").fetchall()
        output = data / key / "output"
        output.write_bytes(b"finished")
        return db, key, output, finished

    def test_copy_runs_before_the_write_lock_and_is_not_repeated(self):
        with tempfile.TemporaryDirectory() as root:
            db, key, output, finished = self.prepared(root)
            with closing(db()) as con, closing(db()) as other:
                copies = []
                original = libraries.stage_delivery

                def stage(*args):
                    # No write lock is held during the copy: another connection can write.
                    with other:
                        other.execute("BEGIN IMMEDIATE")
                        other.execute("UPDATE jobs SET stage='busy'")
                    copies.append(1)
                    return original(*args)

                with patch.object(libraries, "stage_delivery", stage):
                    self.assertTrue(libraries.prestage_delivery(con, key, output, "original.txt"))
                    self.assertFalse(con.in_transaction)
                    self.assertFalse(libraries.prestage_delivery(con, key, output, "original.txt"))
                    with con:
                        con.execute("BEGIN IMMEDIATE")
                        message = libraries.deliver(con, key, output, "original.txt")
                self.assertEqual(copies, [1])
                self.assertIn("Saved output to", message)
                self.assertEqual([path.read_bytes() for path in finished.rglob("*") if path.is_file()], [b"finished"])

    def test_unpublished_copy_is_removed(self):
        with tempfile.TemporaryDirectory() as root:
            db, key, output, finished = self.prepared(root)
            with closing(db()) as con:
                self.assertTrue(libraries.prestage_delivery(con, key, output, "original.txt"))
                self.assertEqual(len([path for path in finished.rglob("*") if path.is_file()]), 1)
                libraries.discard_prestaged_delivery(con, key, output, "original.txt")
                self.assertEqual([path for path in finished.rglob("*") if path.is_file()], [])
                with con:
                    self.assertIn("Saved output to", libraries.deliver(con, key, output, "original.txt"))


if __name__ == "__main__":
    unittest.main()
