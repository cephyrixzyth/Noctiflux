from contextlib import closing
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import app
import libraries
import native_files
import recycle_bin
import runner


class RecycleBinTests(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.data, self.media = base / "data", base / "media"
        self.media.mkdir()
        self.enterContext(patch.object(app, "DATA", self.data))
        self.enterContext(patch.dict(os.environ, {"NOCTIFLUX_NATIVE_PATH_MAP": json.dumps({str(self.media): str(self.media)})}))
        app.setup()
        self.db = self.enterContext(closing(app.db()))
        self.flow = self.db.execute("SELECT id FROM flows").fetchone()[0]

    def library(self, **options):
        with self.db:
            libraries.create(self.db, {"name": "Films", "path": str(self.media), "flow": self.flow,
                                       "recycle_days": 30, **options})
        id_, raw = self.db.execute("SELECT id,options FROM libraries").fetchone()
        return id_, json.loads(raw)

    def scan(self):
        for path in self.media.rglob("*"):
            if path.is_file() and recycle_bin.FOLDER not in path.parts:
                os.utime(path, (time.time() - 60,) * 2)
        with self.db:
            self.db.execute("UPDATE libraries SET last_scan=0")
        libraries.scan_due(app.db, self.data, app.wake)
        return self.db.execute("SELECT id FROM jobs WHERE status='Queued'").fetchall()

    def deliver(self, key, content, name):
        folder = self.data / key
        source = self.db.execute("SELECT path FROM job_sources WHERE job=?", (key,)).fetchone()[0]
        (folder / "input").write_bytes(Path(source).read_bytes())
        (folder / "output").write_bytes(content)
        with self.db:
            message = libraries.deliver(self.db, key, folder / "output", name)
            self.db.execute("UPDATE jobs SET status='Complete' WHERE id=?", (key,))
        return message

    def binned(self):
        return recycle_bin.details(self.db)["items"]

    def test_replaced_original_is_kept_and_exchanged_back_without_running_again(self):
        id_, _ = self.library(output_mode="replace")
        film = self.media / "a" / "film.mkv"
        film.parent.mkdir()
        film.write_bytes(b"original")
        (key,), = self.scan()
        self.deliver(key, b"small", "film.mkv")
        self.assertEqual(film.read_bytes(), b"small")
        entry, = self.binned()
        self.assertEqual((entry["path"], entry["bytes"], entry["reason"], entry["job"]),
                         (str(film), 8, "Replaced", key))
        self.assertEqual(self.scan(), [])

        record, exchanged = recycle_bin.restore(self.db, id_, entry["id"])
        self.assertTrue(exchanged)
        self.assertEqual(film.read_bytes(), b"original")
        entry, = self.binned()
        self.assertEqual(entry["bytes"], 5)
        self.assertEqual(self.scan(), [])

    def test_changed_extension_keeps_the_original_and_restores_beside_the_result(self):
        id_, _ = self.library(output_mode="replace")
        film = self.media / "film.avi"
        film.write_bytes(b"original")
        (key,), = self.scan()
        self.deliver(key, b"small", "film.mkv")
        self.assertFalse(film.exists())
        entry, = self.binned()
        _, exchanged = recycle_bin.restore(self.db, id_, entry["id"])
        self.assertFalse(exchanged)
        self.assertEqual((film.read_bytes(), (self.media / "film.mkv").read_bytes()), (b"original", b"small"))
        self.assertEqual(self.binned(), [])
        self.assertEqual(self.scan(), [])

    def test_undo_takes_the_result_away_and_brings_the_original_back(self):
        self.library(output_mode="replace")
        for original, result in (("film.avi", "film.mkv"), ("show.mkv", "show.mkv")):
            with self.subTest(result):
                path = self.media / original
                path.write_bytes(b"original")
                (key,), = self.scan()
                self.deliver(key, b"small", result)
                self.assertEqual(recycle_bin.undo(self.db, self.data, key), ([str(path)], str(self.media / result) if result != original else None, None))
                self.assertEqual({entry.name: entry.read_bytes() for entry in self.media.glob("*.*") if entry.is_file()}, {original: b"original"})
                self.assertIn(5, [entry["bytes"] for entry in self.binned()])
                self.assertEqual(self.scan(), [])
                path.unlink()
        with self.assertRaisesRegex(ValueError, "Nothing"):
            recycle_bin.undo(self.db, self.data, "0" * 32)
        with self.assertRaises(ValueError):
            recycle_bin.undo(self.db, self.data, "../x")

    def test_undo_leaves_other_files_alone(self):
        id_, _ = self.library(output_mode="replace")
        path = self.media / "film.avi"
        path.write_bytes(b"original")
        (key,), = self.scan()
        self.deliver(key, b"small", "film.mkv")
        (self.media / "film.mkv").write_bytes(b"something the user put there")
        with self.db:
            self.db.execute("UPDATE jobs SET status='Running' WHERE id=?", (key,))
        with self.assertRaisesRegex(ValueError, "not finished"):
            recycle_bin.undo(self.db, self.data, key)
        with self.db:
            self.db.execute("UPDATE jobs SET status='Complete' WHERE id=?", (key,))
        recycle_bin.undo(self.db, self.data, key)
        self.assertEqual(path.read_bytes(), b"original")
        self.assertIn(28, [entry["bytes"] for entry in self.binned()])

    def test_bin_that_cannot_be_written_leaves_the_original(self):
        self.library(output_mode="replace")
        film = self.media / "film.mkv"
        film.write_bytes(b"original")
        (key,), = self.scan()
        (self.media / recycle_bin.FOLDER).symlink_to(self.data)
        with self.assertRaises(OSError):
            self.deliver(key, b"small", "film.avi")
        self.assertEqual(film.read_bytes(), b"original")

    def test_off_by_default(self):
        with self.db:
            libraries.create(self.db, {"name": "Films", "path": str(self.media), "flow": self.flow,
                                       "output_mode": "replace"})
        (self.media / "film.mkv").write_bytes(b"original")
        (key,), = self.scan()
        self.deliver(key, b"small", "film.mkv")
        self.assertFalse((self.media / recycle_bin.FOLDER).exists())

    def facts(self, path, **extra):
        relative = path.relative_to(self.media).as_posix()
        return {**native_files.provenance(str(self.media), relative, path.stat(), with_siblings=True), **extra}

    def run_native(self, kind, model, path, working=b"new"):
        job = self.data / "job"
        job.mkdir()
        (job / "input").write_bytes(path.read_bytes())
        (job / "step").write_bytes(working)
        policy = {"root": str(self.media), "days": 3, "job": "j"}
        with recycle_bin.using(policy):
            return native_files.evaluate(kind, model, job / "step", job / "input", path.name, {}, self.facts(path),
                                         original_working=False, replacement_job="j", replacement_part="p")

    def test_blueprint_delete_and_replace_keep_the_original(self):
        id_, _ = self.library()
        for kind in (native_files.DELETE_ORIGINAL, native_files.REPLACE_ORIGINAL):
            with self.subTest(kind):
                film = self.media / "film.mkv"
                film.write_bytes(b"original")
                self.run_native(kind, {}, film)
                entry, = self.binned()
                self.assertEqual((entry["path"], entry["bytes"]), (str(film), 8))
                recycle_bin.erase(self.db, id_, entry["id"])
                __import__("shutil").rmtree(self.data / "job")

    def test_folder_is_kept_whole_and_restored(self):
        id_, _ = self.library()
        album = self.media / "album"
        album.mkdir()
        (album / "one.mp3").write_bytes(b"1234")
        with recycle_bin.using({"root": str(self.media), "days": 3, "job": None}):
            native_files.mapped_delete(str(album), self.data, {}, None)
        self.assertFalse(album.exists())
        entry, = self.binned()
        self.assertEqual((entry["folder"], entry["bytes"]), (True, 4))
        recycle_bin.restore(self.db, id_, entry["id"])
        self.assertEqual((album / "one.mp3").read_bytes(), b"1234")

    def test_sweep_follows_the_library_setting(self):
        id_, _ = self.library()
        film = self.media / "film.mkv"
        film.write_bytes(b"original")
        self.run_native(native_files.DELETE_ORIGINAL, {}, film)
        self.assertEqual(recycle_bin.sweep(self.db, time.time() + 29 * 86400), 0)
        self.assertEqual(recycle_bin.sweep(self.db, time.time() + 31 * 86400), 1)
        self.assertEqual([item.name for item in (self.media / recycle_bin.FOLDER).iterdir()], [".ignore"])


if __name__ == "__main__":
    unittest.main()
