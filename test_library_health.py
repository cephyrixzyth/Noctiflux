from contextlib import closing
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import app
import libraries
import library_health as health


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg is required")
class LibraryHealthTests(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.media = base / "media"
        self.media.mkdir()
        self.enterContext(patch.object(app, "DATA", base / "data"))
        app.setup()
        self.db = self.enterContext(closing(app.db()))
        with self.db:
            libraries.create(self.db, {"name": "Films", "path": str(self.media),
                                       "flow": self.db.execute("SELECT id FROM flows").fetchone()[0]})
        self.library = self.db.execute("SELECT id FROM libraries").fetchone()[0]

    def video(self, name, seconds):
        path = self.media / name
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"testsrc2=s=160x120:r=10:d={seconds}",
                        "-f", "lavfi", "-i", f"sine=d={seconds}", "-g", "20", "-c:v", "mpeg4", "-c:a", "aac", str(path)],
                       check=True)
        os.utime(path, (time.time() - 3600,) * 2)
        return path

    def scan(self, **values):
        with self.db:
            health.configure(self.db, {"libraries": [self.library], **values})
        self.assertTrue(health.scan(app.db))
        return {row["path"]: row["message"] for row in health.details(self.db)["damaged"]}

    def test_damage_is_found_and_good_files_are_left_alone(self):
        self.video("good.mkv", 3)
        self.video("long.mkv", 120)
        cut = self.video("cut.mkv", 120)
        os.truncate(cut, cut.stat().st_size * 2 // 3)
        broken = self.video("broken.mp4", 5)
        os.truncate(broken, broken.stat().st_size // 2)
        with ZipFile(self.media / "good.cbz", "w") as archive:
            archive.writestr("1.txt", "page" * 100)
        shutil.copy(self.media / "good.cbz", self.media / "bad.cbz")
        with open(self.media / "bad.cbz", "r+b") as archive:
            archive.seek(60)
            archive.write(b"XX")
        for path in self.media.iterdir():
            os.utime(path, (time.time() - 3600,) * 2)
        before = {path.name: path.read_bytes() for path in self.media.iterdir()}
        for mode in ("quick", "full"):
            with self.subTest(mode):
                self.assertEqual(set(self.scan(mode=mode)), {"cut.mkv", "broken.mp4", "bad.cbz"})
        self.assertEqual(before, {path.name: path.read_bytes() for path in self.media.iterdir()})

    def test_only_new_changed_and_old_files_are_read(self):
        first = self.video("one.mkv", 1)
        with patch.object(health, "inspect", return_value=[]) as inspect:
            self.scan()
            self.scan()
            self.assertEqual(inspect.call_count, 1)
            os.utime(first, (time.time() - 1800,) * 2)
            self.scan()
            self.assertEqual(inspect.call_count, 2)
            inspect.reset_mock()
            with self.db:
                self.db.execute("UPDATE library_health SET checked=0")
            health.scan(app.db)
            health.scan(app.db)
            self.assertEqual(inspect.call_count, 1)
            first.unlink()
            health.scan(app.db)
        self.assertEqual(health.details(self.db)["libraries"][0]["checked"], 0)

    def test_stopping_and_playback_leave_the_rest_for_later(self):
        self.video("one.mkv", 1)
        with self.db:
            health.configure(self.db, {"libraries": [self.library]})
        os.utime(self.media / "one.mkv", (1, 1))
        self.assertFalse(health.scan(app.db, stop=lambda: True))
        self.assertEqual(health.details(self.db)["libraries"][0]["checked"], 0)

    def test_silent_changes_are_found_by_their_checksum(self):
        (self.media / "notes.txt").write_bytes(b"a" * 5000)
        (self.media / "edited.txt").write_bytes(b"b" * 5000)
        past = time.time() - 3600
        for path in self.media.iterdir():
            os.utime(path, (past, past))
        self.assertEqual(self.scan(sums=True), {})
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM library_health_sums").fetchone()[0], 2)
        (self.media / "edited.txt").write_bytes(b"c" * 5000)
        os.utime(self.media / "edited.txt", (past + 60,) * 2)
        stamp = (self.media / "notes.txt").stat().st_mtime_ns
        with (self.media / "notes.txt").open("r+b") as writer:
            writer.write(b"X")
        os.utime(self.media / "notes.txt", ns=(stamp, stamp))
        with self.db:
            self.db.execute("UPDATE library_health SET checked=0")
        found = self.scan()
        self.assertEqual(list(found), ["notes.txt"])
        self.assertIn("contents have changed", found["notes.txt"])
        with self.db:
            self.db.execute("UPDATE library_health SET checked=0")
        self.assertEqual(list(self.scan()), ["notes.txt"])
        with self.db:
            health.recheck(self.db, self.library, "notes.txt")
        self.assertEqual(self.scan(), {})
        (self.media / "notes.txt").unlink()
        self.scan()
        self.assertEqual(self.db.execute("SELECT path FROM library_health_sums").fetchall(), [("edited.txt",)])

    def test_turning_checksums_on_reads_the_known_files_again(self):
        self.video("one.mkv", 1)
        self.scan()
        self.scan(sums=True)
        self.assertEqual(self.db.execute("SELECT path FROM library_health_sums").fetchall(), [("one.mkv",)])
        with patch.object(health, "inspect") as inspect:
            self.scan(sums=False)
        inspect.assert_not_called()


if __name__ == "__main__":
    unittest.main()
