from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import app
import explore
import libraries
import recycle_bin

ADMIN = ("Ann", "admin"), "::1"
wake = threading.Event()


def ffmpeg(*arguments):
    subprocess.run([shutil.which("ffmpeg"), "-v", "error", "-y", *map(str, arguments)], check=True)


class ExploreTests(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.data = base / "data"
        self.enterContext(patch.object(app, "DATA", self.data))
        app.setup()
        self.db = self.enterContext(closing(app.db()))
        self.enterContext(patch.dict(explore._progress, clear=True))
        self.roots, self.ids = [], []
        for name in ("Films", "Papers"):
            root = base / name
            root.mkdir()
            with self.db:
                libraries.create(self.db, {"name": name, "path": str(root), "flow": self.db.execute("SELECT id FROM flows").fetchone()[0], "enabled": False})
            self.roots.append(root)
            self.ids.append(self.db.execute("SELECT id FROM libraries WHERE name=?", (name,)).fetchone()[0])
        self.films, self.papers = self.roots

    def act(self, action, **values):
        return explore.act(self.db, self.data, wake, {"action": action, **values}, *ADMIN)

    def scan(self, **values):
        self.act("configure", **{"libraries": self.ids, "texts": True, "alike": True, **values})
        explore.scan(app.db, self.data)

    def find(self, text="", *conditions, **values):
        found = self.act("find", search={"text": text, "conditions": [dict(zip(("field", "how", "value"), condition)) for condition in conditions], **values})
        self.assertEqual(found["count"], len(found["files"]))
        return [file["path"] for file in found["files"]]

    def video(self, name, source="testsrc2=s=320x240:d=6:r=10", *more):
        path = self.films / name
        path.parent.mkdir(exist_ok=True)
        ffmpeg("-f", "lavfi", "-i", source, *more, "-c:v", "libx264", "-preset", "ultrafast", path)

    def test_names_and_texts_are_found(self):
        (self.papers / "Müller Vertrag.txt").write_text("Die Kündigungsfrist beträgt drei Monate.")
        (self.papers / "old.txt").write_bytes("Die Kündigung war gestern".encode("cp1252"))
        (self.papers / "page.html").write_text("<style>secretstyle</style><p>One<b>word</b> &amp; more</p>")
        with ZipFile(self.papers / "letter.docx", "w") as archive:
            archive.writestr("word/document.xml", "<w:p><w:r><w:t>Dear </w:t></w:r><w:r><w:t>Mad</w:t></w:r><w:r><w:t>am</w:t></w:r></w:p><w:p>second</w:p>")
        (self.papers / "broken.docx").write_bytes(b"PK no")
        (self.papers / "invoice_2024-Garden.xyz").write_bytes(b"x")
        self.scan()
        self.assertEqual(self.find("kundigung"), ["Müller Vertrag.txt", "old.txt"])
        self.assertEqual(self.find("kundigung", order="largest", libraries=self.ids[:1]), [])
        self.assertEqual(self.find('"drei monate"'), ["Müller Vertrag.txt"])
        self.assertEqual(self.find('"monate drei"'), [])
        self.assertEqual(self.find("madam"), ["letter.docx"])
        self.assertEqual(self.find("garden invo"), ["invoice_2024-Garden.xyz"])
        self.assertEqual(self.find("secretstyle"), [])
        for odd in ('"', "AND", "NEAR(", "a* OR", "name:x", "-", "'; --"):
            self.find(odd)
        excerpt = self.act("find", search={"text": "frist drei kundigungsfrist"})["files"]
        self.assertEqual(excerpt, [])
        self.assertIn("\u0002drei\u0003", self.act("find", search={"text": "drei monate"})["files"][0]["excerpt"])
        (self.papers / "old.txt").write_text("something else")
        (self.papers / "letter.docx").unlink()
        explore.scan(app.db, self.data)
        self.assertEqual((self.find("kundigung"), self.find("madam"), self.find("something")), (["Müller Vertrag.txt"], [], ["old.txt"]))

    @unittest.skipUnless(shutil.which("pdftotext"), "needs pdftotext")
    def test_a_pdf_is_read(self):
        import pikepdf

        with pikepdf.new() as document:
            document.add_blank_page()
            page = document.pages[0]
            page.Contents = document.make_stream(b"BT /F1 24 Tf 72 700 Td (Lighthouse keeper) Tj ET")
            page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=pikepdf.Dictionary(Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1, BaseFont=pikepdf.Name.Helvetica)))
            document.save(self.papers / "a.pdf")
        self.scan()
        self.assertEqual(self.find("lighthouse"), ["a.pdf"])

    def test_conditions(self):
        self.video("Deep/Film.mkv", "testsrc2=s=1920x800:d=2:r=5", "-f", "lavfi", "-i", "sine=d=2", "-f", "lavfi", "-i", "sine=d=2", "-map", "0", "-map", "1", "-map", "2", "-c:a:0", "ac3", "-c:a:1", "aac",
                   "-metadata:s:a:0", "language=eng", "-metadata:s:a:1", "language=ger")
        self.video("Small.MP4", "testsrc2=s=320x240:d=1:r=5")
        (self.papers / "a.txt").write_text("x" * 5000)
        os.utime(self.papers / "a.txt", (time.time() - 40 * 86400,) * 2)
        self.scan()
        for condition, expected in ((("height", "more", 700), ["Deep/Film.mkv"]), (("kind", "is", "Video"), ["Deep/Film.mkv", "Small.MP4"]), (("languages", "is", "ger"), ["Deep/Film.mkv"]), (("languages", "is", "ge"), []),
                                    (("sound", "not", "aac"), ["a.txt", "Small.MP4"]), (("extension", "is", ".mp4"), ["Small.MP4"]), (("folder", "is", "deep"), ["Deep/Film.mkv"]), (("name", "without", "film"), ["a.txt", "Small.MP4"]),
                                    (("changed", "more", 30), ["a.txt"]), (("size", "less", .0051), ["a.txt"]), (("minutes", "less", .02), ["Small.MP4"]), (("hdr", "is", "no"), ["Deep/Film.mkv", "Small.MP4"])):
            with self.subTest(condition):
                self.assertEqual(self.find("", condition), expected)
        for wrong in (("height", "is", "7"), ("height", "more", "7"), ("nothing", "is", "x"), ("name", "more", 7), ("name", "is", " ")):
            with self.subTest(wrong), self.assertRaises(ValueError):
                self.find("", wrong)

    def test_a_search_is_saved_played_and_processed(self):
        (self.papers / "a.txt").write_text("alpha")
        (self.papers / "b.txt").write_text("beta")
        self.scan()
        search = {"text": "alpha", "conditions": [], "libraries": [], "order": "name"}
        self.assertEqual(self.act("save-search", name=" First ", search=search)["searches"], [{"name": "First", "search": search}])
        self.assertEqual(explore.playlist(self.db, self.data, search), f"#EXTM3U\n#EXTINF:-1,a\n{self.papers / 'a.txt'}\n")
        with self.assertRaisesRegex(ValueError, "Papers is off"):
            self.act("process", search=search)
        with self.db:
            self.db.execute("UPDATE libraries SET enabled=1")
        self.assertEqual(self.act("process", search=search), {"queued": 1})
        self.assertEqual(self.db.execute("SELECT s.path FROM jobs j JOIN job_sources s ON s.job=j.id").fetchone()[0], str(self.papers / "a.txt"))
        with self.assertRaisesRegex(ValueError, "No files"):
            self.act("process", search={**search, "text": "gamma"})
        with patch.object(explore, "PER_ACTION", 1), self.assertRaisesRegex(ValueError, "Narrow"):
            self.act("process", search={**search, "text": ""})
        self.assertEqual(self.act("remove-search", name="First")["searches"], [])

    def test_chosen_blueprint(self):
        (self.papers / "a.txt").write_text("alpha")
        self.scan()
        uid = self.db.execute("SELECT id FROM flows ORDER BY id LIMIT 1").fetchone()[0]
        self.assertEqual(self.act("process", search={"text": "alpha"}, flow=uid), {"queued": 1})

    def test_statistics(self):
        (self.papers / "a").mkdir()
        (self.papers / "a" / "b").mkdir()
        for name, count in (("a/one.txt", 10), ("a/b/two.txt", 30), ("a/b/three.pdf", 20), ("four", 5)):
            (self.papers / name).write_bytes(b"x" * count)
        self.video("Film.mkv", "testsrc2=s=1280x720:d=1:r=5")
        self.scan()
        found = self.act("statistics")
        self.assertEqual([(row["name"], row["files"]) for row in found["kinds"]], [("video", 1), ("document", 3), ("other", 1)])
        self.assertEqual((found["resolutions"][0]["name"], found["codecs"][0]["name"], found["files"]), ("720p", "h264", 5))
        self.assertEqual([(row["name"], row["bytes"] > 0) for row in found["libraries"]], [("Films", True), ("Papers", True)])
        self.assertEqual(len(found["days"]), 1)
        found = self.act("statistics", library=self.ids[1])
        self.assertEqual([(row["name"], row["files"], row["bytes"]) for row in found["folders"]], [("a", 3, 60), ("", 1, 5)])
        found = self.act("statistics", library=self.ids[1], folder="a")
        self.assertEqual([(row["name"], row["bytes"]) for row in found["folders"]], [("b", 50), ("", 10)])
        self.assertEqual(self.act("statistics", library=self.ids[1], folder="%")["folders"], [])

    def test_pictures_and_videos_that_look_alike(self):
        ffmpeg("-f", "lavfi", "-i", "mandelbrot=s=1200x900", "-frames:v", "1", self.films / "big.png")
        ffmpeg("-i", self.films / "big.png", "-vf", "scale=400:300,eq=brightness=0.05", "-q:v", "8", self.films / "small.jpg")
        ffmpeg("-i", self.films / "big.png", "-vf", "hflip", self.films / "turned.png")
        ffmpeg("-f", "lavfi", "-i", "color=black:s=400x300", "-frames:v", "1", self.films / "black.png")
        ffmpeg("-f", "lavfi", "-i", "color=black:s=200x150", "-frames:v", "1", self.films / "black2.png")
        moving = "mandelbrot=s=640x480:r=10:end_scale=0.01:maxiter=200"
        ffmpeg("-f", "lavfi", "-i", moving, "-t", "8", "-c:v", "libx264", "-preset", "ultrafast", self.films / "one.mkv")
        ffmpeg("-i", self.films / "one.mkv", "-vf", "scale=320:240", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "30", self.films / "two.mp4")
        self.video("other.mkv", "testsrc2=s=640x480:d=8:r=10")
        self.scan()
        found = self.act("alike")
        self.assertEqual(sorted(sorted(file["path"] for file in group["files"]) for group in found["groups"]), [["big.png", "small.jpg"], ["one.mkv", "two.mp4"]])
        files = {file["path"]: file for group in found["groups"] for file in group["files"]}
        self.assertEqual([name for name, file in files.items() if file["keep"]].sort(), ["big.png", "one.mkv"].sort())
        for name in ("big.png", "one.mkv"):
            raw = explore.picture(self.db, self.data, files[name]["id"])
            self.assertTrue(raw.startswith(b"\xff\xd8") and len(raw) < 60000)
        self.assertIsNone(explore.picture(self.db, self.data, 999))
        with self.db:
            options = json.loads(self.db.execute("SELECT options FROM libraries WHERE id=?", (self.ids[0],)).fetchone()[0])
            self.db.execute("UPDATE libraries SET options=? WHERE id=?", (json.dumps({**options, recycle_bin.OPTION: 30}), self.ids[0]))
        found = self.act("remove", files=[files["small.jpg"]["id"]])
        self.assertEqual((found["removed"], found["problems"], len(found["groups"])), (1, [], 1))
        self.assertFalse((self.films / "small.jpg").exists())
        self.assertEqual([entry["path"] for entry in recycle_bin.details(self.db)["items"]], [str(self.films / "small.jpg")])
        (self.films / "one.mkv").unlink()
        found = self.act("remove", files=[files["two.mp4"]["id"]])
        self.assertEqual(found["removed"], 0)
        self.assertIn("gone or have changed", found["problems"][0])

    def test_every_close_pair_is_found(self):
        import random

        rnd = random.Random(1)
        base = [rnd.getrandbits(128) for _ in range(40)]
        entries = [(number, value) for number, value in enumerate(base)]
        for number, value in enumerate(base):
            for bit in rnd.sample(range(128), number % 14):
                value ^= 1 << bit
            entries.append((100 + number, value))
        self.assertEqual({(one, other) for one, other, _ in explore.pairs(entries)}, {(number, 100 + number) for number in range(40) if number % 14 <= explore.NEAR})

    def test_the_index_is_made_again_when_damaged(self):
        (self.papers / "a.txt").write_text("alpha")
        self.scan()
        (self.data / "explore.db").write_bytes(b"not a database at all" * 100)
        for suffix in ("-wal", "-shm"):
            (self.data / ("explore.db" + suffix)).unlink(missing_ok=True)
        self.assertEqual(explore.details(self.db, self.data)["files"], 0)
        explore.scan(app.db, self.data)
        self.assertEqual(self.find("alpha"), ["a.txt"])

    def test_a_library_that_is_not_chosen_leaves_the_index(self):
        (self.papers / "a.txt").write_text("alpha")
        self.scan()
        shutil.move(self.papers, self.papers.with_name("away"))
        explore.scan(app.db, self.data)
        self.assertEqual(self.find("alpha"), ["a.txt"])  # The share is only away.
        self.scan(libraries=self.ids[:1])
        self.assertEqual(self.find("alpha"), [])


if __name__ == "__main__":
    unittest.main()
