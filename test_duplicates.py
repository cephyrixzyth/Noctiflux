from contextlib import closing
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import app
import duplicates
import libraries
import recycle_bin

ADMIN = ("Ann", "admin"), "::1"


class TitleTests(unittest.TestCase):
    def test_names_of_the_same_thing(self):
        same = (
            ("The.Film.2019.1080p.BluRay.x264.mkv", "The Film (2019)/The Film (2019) - 2160p.mkv", "the film (2019).avi"),
            ("Show/Season 1/Show - S01E02 - Name.mkv", "Show/Season 01/s01e02.mp4", "Show.1x02.720p.mkv", "Show (2010) S1E2.mkv"),
            ("Blade Runner 2049 (2017).mkv", "Blade.Runner.2049.2017.1080p.mkv"),
            ("Pokémon & Co S01E01-E02.mkv", "pokemon and co s01e01e02.mkv"),
            ("2012 (2009).mkv", "2012.2009.mkv"),
        )
        for names in same:
            with self.subTest(names):
                self.assertEqual(len({duplicates.title(name) for name in names}), 1)
                self.assertIsNotNone(duplicates.title(names[0]))

    def test_names_of_different_things(self):
        different = (
            ("Film (2019).mkv", "Film (2020).mkv", "Film (2019) Extended.mkv", "Film (2019) cd1.mkv", "Film (2019) cd2.mkv",
             "Film (2019)-trailer.mkv", "Film 2 (2019).mkv", "Film (2019) Director's Cut.mkv"),
            ("Show S01E01.mkv", "Show S01E02.mkv", "Show S01E01-E02.mkv", "Show S02E01.mkv", "Other S01E01.mkv"),
        )
        for names in different:
            self.assertEqual(len({duplicates.title(name) for name in names}), len(names))
        for name in ("Holiday.mkv", "1080p.mkv", "2012.mkv", "S01E01.mkv", "Film (2019)/Extras/Film (2019).mkv", "video 1920x1080.mkv"):
            self.assertIsNone(duplicates.title(name), name)


class DuplicateTests(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(app, "DATA", base / "data"))
        app.setup()
        self.db = self.enterContext(closing(app.db()))
        self.roots, self.ids = [], []
        for name in ("Films", "Other"):
            root = base / name
            root.mkdir()
            with self.db:
                libraries.create(self.db, {"name": name, "path": str(root), "flow": self.db.execute("SELECT id FROM flows").fetchone()[0]})
            self.roots.append(root)
            self.ids.append(self.db.execute("SELECT id FROM libraries WHERE name=?", (name,)).fetchone()[0])

    def write(self, name, content, library=0, age=1000):
        path = self.roots[library] / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        os.utime(path, (time.time() - age,) * 2)
        return path

    def scan(self, **values):
        with self.db:
            duplicates.save(self.db, {**duplicates.settings(self.db), "libraries": self.ids, **values})
        duplicates.scan(app.db)
        return [(group["kind"], [file["path"] for file in group["files"]], next(file["path"] for file in group["files"] if file["keep"]))
                for group in duplicates.details(self.db)["groups"]]

    def remove(self, *files):
        return duplicates.act(self.db, app.db, {"action": "remove", "files": [
            {"library": self.ids[library], "path": path} for library, path in files]}, *ADMIN)

    def bin(self, library, days):
        with self.db:
            row = self.db.execute("SELECT options FROM libraries WHERE id=?", (self.ids[library],)).fetchone()
            self.db.execute("UPDATE libraries SET options=? WHERE id=?",
                            (json.dumps({**json.loads(row[0]), recycle_bin.OPTION: days}), self.ids[library]))

    def test_copies_are_found_by_content(self):
        big = os.urandom(3 * duplicates.EDGE)
        self.write("a.bin", big, age=10)
        self.write("deep/b.bin", big, library=1, age=5000)
        middle = bytearray(big)
        middle[len(big) // 2] ^= 1  # Alike at both ends.
        self.write("c.bin", bytes(middle))
        os.link(self.roots[0] / "a.bin", self.roots[0] / "link.bin")
        self.write("one.txt", b"small")
        self.write("two.txt", b"small")
        self.assertEqual(self.scan(), [("copies", ["a.bin", "deep/b.bin"], "deep/b.bin")])
        # Files that did not change are not read again.
        with patch.object(duplicates, "fingerprint", side_effect=AssertionError):
            (self.roots[0] / "c.bin").unlink()
            self.assertEqual(len(self.scan()), 1)
        self.write("a.bin", big[:-1] + b"?")
        self.assertEqual(self.scan(), [])

    def test_versions_are_found_by_name(self):
        self.write("Film (2019) 720p.mkv", b"a" * 5000)
        self.write("Film (2019) 1080p.mkv", b"b" * 4000)
        self.write("Copy (2019).mkv", b"c" * 3000)
        self.write("x/Copy (2019).mkv", b"c" * 3000)
        heights = {"Film (2019) 720p.mkv": 720, "Film (2019) 1080p.mkv": 1080}
        with patch.object(duplicates, "describe", side_effect=lambda path: {"height": heights[path.name]}):
            self.assertEqual(self.scan(), [
                ("copies", ["Copy (2019).mkv", "x/Copy (2019).mkv"], "Copy (2019).mkv"),
                ("versions", ["Film (2019) 1080p.mkv", "Film (2019) 720p.mkv"], "Film (2019) 1080p.mkv")])
            self.assertEqual(len(self.scan(versions=False)), 1)

    def test_one_file_always_stays(self):
        for name in ("a.bin", "b.bin", "c.bin"):
            self.write(name, b"x" * 2000)
        self.scan()
        answer = self.remove((0, "a.bin"), (0, "b.bin"), (0, "c.bin"), (0, "zz"))
        self.assertEqual((answer["removed"], os.listdir(self.roots[0])), (2, ["c.bin"]))
        self.assertIn("c.bin was not removed, because its other files are gone", answer["problems"][0])
        self.assertIn("not in the list", answer["problems"][1])

    def test_changed_files_are_not_touched(self):
        self.write("a.bin", b"x" * 2000)
        self.write("b.bin", b"x" * 2000)
        self.scan()
        self.write("b.bin", b"y" * 2000)
        self.assertEqual([self.remove((0, name))["removed"] for name in ("a.bin", "b.bin")], [0, 0])
        self.assertEqual(sorted(os.listdir(self.roots[0])), ["a.bin", "b.bin"])

    def test_the_recycle_bin_keeps_what_is_removed(self):
        self.bin(0, 7)
        self.write("f/a.bin", b"x" * 2000)
        self.write("b.bin", b"x" * 2000, library=1)
        self.scan()
        self.assertTrue(all(file["kept"] == (file["path"] == "f/a.bin") for file in duplicates.details(self.db)["groups"][0]["files"]))
        self.assertEqual(self.remove((0, "f/a.bin")), {"removed": 1, "problems": []})
        entry = recycle_bin.details(self.db)["items"][0]
        self.assertEqual((entry["path"], entry["reason"]), (str(self.roots[0] / "f/a.bin"), "Duplicate"))
        self.assertEqual(self.scan(), [])  # What is in the bin does not count.
        recycle_bin.restore(self.db, self.ids[0], entry["id"])
        self.assertEqual(len(self.scan()), 1)

    def test_a_file_of_a_waiting_job_stays(self):
        path = self.write("a.bin", b"x" * 2000)
        self.write("b.bin", b"x" * 2000)
        self.scan()
        with patch.object(duplicates, "in_use", side_effect=lambda con, full: full == path):
            self.assertIn("a job is using it", self.remove((0, "a.bin"))["problems"][0])
        self.assertFalse(duplicates.in_use(self.db, path))

    def test_requests_are_checked(self):
        for obj in ({}, {"action": "search", "libraries": [], "versions": True}, {"action": "search", "libraries": [99], "versions": True},
                    {"action": "search", "libraries": self.ids, "versions": 1}, {"action": "remove", "files": []},
                    {"action": "remove", "files": [{"library": 1}]}):
            with self.subTest(obj), self.assertRaises(ValueError):
                duplicates.act(self.db, app.db, obj, *ADMIN)


if __name__ == "__main__":
    unittest.main()
