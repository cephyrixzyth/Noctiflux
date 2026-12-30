"""What Linux tells about changes in a folder."""
from pathlib import Path
import shutil
import sys
import tempfile
import time
import unittest

if sys.platform != "linux":
    raise unittest.SkipTest("inotify is part of Linux")

import folder_watch


class Record:
    def __init__(self):
        self.events = []

    def dispatch(self, event):
        self.events.append(event)


class FolderWatchTests(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root, self.outside = base / "library", base / "outside"
        (self.root / "old" / "deep").mkdir(parents=True)
        self.outside.mkdir()
        self.observer, self.record = folder_watch.Observer(), Record()
        self.watch = self.observer.schedule(self.record, str(self.root))
        self.addCleanup(self.observer.unschedule, self.watch)
        self.until(lambda: len(self.emitter().numbers) == 3)

    def emitter(self):
        return next(iter(self.observer.emitters))

    def until(self, ready):
        end = time.monotonic() + 10
        while not ready():
            self.assertLess(time.monotonic(), end, self.record.events)
            time.sleep(.02)

    def heard(self, kind, path, after=""):
        self.until(lambda: any(event[:3] == (kind, str(path), str(after) if after else "") for event in self.record.events))

    def test_files_at_every_depth(self):
        for path in (self.root / "a é.txt", self.root / "old" / "deep" / "b.txt"):
            path.write_text("x")
            self.heard("created", path)
            self.heard("modified", path)
        (self.root / "a é.txt").rename(self.root / "old" / "c.txt")
        self.heard("moved", self.root / "a é.txt", self.root / "old" / "c.txt")
        (self.outside / "d.txt").write_text("x")
        (self.outside / "d.txt").rename(self.root / "d.txt")
        self.heard("created", self.root / "d.txt")

    def test_new_folders(self):
        new = self.root / "one" / "two" / "three"
        new.mkdir(parents=True)
        for number in range(20):
            (new / f"{number}.txt").write_text("x")
        for number in range(20):
            self.heard("created", new / f"{number}.txt")
        time.sleep(.1)
        (new / "later.txt").write_text("x")
        self.heard("created", new / "later.txt")

    def test_a_renamed_folder_keeps_its_right_name(self):
        (self.root / "old").rename(self.root / "new")
        self.heard("moved", self.root / "old", self.root / "new")
        (self.root / "new" / "deep" / "e.txt").write_text("x")
        self.heard("created", self.root / "new" / "deep" / "e.txt")

    def test_a_folder_that_left_is_forgotten(self):
        (self.root / "old").rename(self.outside / "old")
        self.until(lambda: len(self.emitter().numbers) == 1)
        (self.outside / "old" / "f.txt").write_text("x")
        (self.outside / "old").rename(self.root / "back")
        self.heard("created", self.root / "back")
        self.until(lambda: len(self.emitter().numbers) == 3)
        (self.root / "back" / "deep" / "g.txt").write_text("x")
        self.heard("created", self.root / "back" / "deep" / "g.txt")
        self.assertFalse([event for event in self.record.events if "f.txt" in event.src_path or "outside" in event.src_path])

    def test_a_deleted_library_ends_its_watch(self):
        shutil.rmtree(self.root)
        emitter = self.emitter()
        emitter.join(10)
        self.assertFalse(emitter.is_alive())
        with self.assertRaises(OSError):
            self.observer.schedule(self.record, str(self.root))
        self.root.mkdir()
        self.observer.schedule(self.record, str(self.root))
        (self.root / "h.txt").write_text("x")
        self.heard("created", self.root / "h.txt")

    def test_two_handlers_share_a_folder(self):
        other = Record()
        self.assertEqual(self.observer.schedule(other, str(self.root)), self.watch)
        self.observer.remove_handler_for_watch(self.record, self.watch)
        (self.root / "i.txt").write_text("x")
        self.until(lambda: other.events)
        self.assertEqual(self.record.events, [])


if __name__ == "__main__":
    unittest.main()
