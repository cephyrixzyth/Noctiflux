"""Cleaning up subtitles, two languages together, and labels for speakers."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
from threading import Thread

import app
import blueprint
import interchange
import libraries
import local_models
import native_files
import operations
import rehearsal
import subtitle_tools as tools

FFMPEG = shutil.which("ffmpeg")
SRT = """1
00:00:00,500 --> 00:00:02,000
Subtitles by <i>Someone</i>

2
00:00:02,000 --> 00:00:02,300
[door slams]  <i>l'm  here ,</i> l think.

3
00:00:04,000 --> 00:00:06,500
JOHN: Is it 12:30?
- (sighs)
- It's late...

4
00:00:06,000 --> 00:00:08,000
♪ La la la ♪
"""


def clean(text, form="srt", language="eng", **model):
    return tools.clean(tools.parse(text, form), model, language).cues


class TextTests(unittest.TestCase):
    def test_formats_survive_a_round_trip(self):
        self.assertEqual(tools.render(tools.parse(SRT, "srt")).strip(), SRT.strip())
        vtt = "WEBVTT - x\n\nSTYLE\n::cue { color: red }\n\n00:01.000 --> 00:02.000 line:0\nHello\n"
        script = tools.parse(vtt, "vtt")
        self.assertIn("STYLE", tools.render(script))
        self.assertIn("00:00:01.000 --> 00:00:02.000 line:0\nHello", tools.render(script))
        ass = tools.STYLES + "Dialogue: 0,0:00:01.00,0:00:02.50,First,,0,0,0,,{\\i1}Hi, you{\\i0}\\Nthere\nComment: 0,0:00:01.00,0:00:02.50,First,,0,0,0,,no\n"
        script = tools.parse(ass, "ass")
        self.assertEqual(script.cues[0].text, "{\\i1}Hi, you{\\i0}\nthere")
        self.assertEqual(tools.render(script), ass.replace("Comment: 0,0:00:01.00,0:00:02.50,First,,0,0,0,,no\n", ""))
        self.assertEqual(tools.decode("é".encode("cp1252")), "é")

    def test_what_is_removed_and_repaired(self):
        cues = clean(SRT)
        self.assertEqual([cue.text for cue in cues], ["[door slams] <i>I'm here,</i> I think.", "JOHN: Is it 12:30?\n- (sighs)\n- It's late...", "♪ La la la ♪"])
        self.assertGreaterEqual(cues[0].end - cues[0].start, 1)
        self.assertLessEqual(cues[1].end, cues[2].start)
        cues = clean(SRT, remove_descriptions=True, remove_music=True, remove_formatting=True, remove_ads=False)
        self.assertEqual([cue.text for cue in cues], ["Subtitles by Someone", "I'm here, I think.", "Is it 12:30?\n- It's late..."])
        self.assertEqual(clean(SRT, remove_containing="LATE, door")[0].text, "♪ La la la ♪")

    def test_what_people_say_stays(self):
        said = ["It was translated by monks.", "Look at google.com!", "Wait...", "...", "NASA is here: now", "- No!\n- Yes!", "He won #1.", "Bill will tell Al all."]
        many = "".join(f"{n}\n00:{n:02d}:00,000 --> 00:{n:02d}:05,000\n{text}\n\n" for n, text in enumerate(["x"] * 5 + said + ["x"] * 5))
        self.assertEqual([cue.text for cue in clean(many, remove_descriptions=True, remove_music=True)][5:13], said)
        self.assertEqual(clean("1\n00:00:01,000 --> 00:00:05,000\nQuoi ? l y a\n", language="fra")[0].text, "Quoi ? l y a")

    def test_long_lines(self):
        text = tools.wrap("This is a rather long caption, and it should become two lines.", 42)
        self.assertEqual(text, "This is a rather long caption,\nand it should become two lines.")
        self.assertTrue(all(len(line) <= 20 for line in tools.wrap("one two three four five six seven eight nine ten eleven twelve", 20).split("\n")))
        self.assertEqual(tools.wrap("- Short\n- " + "x" * 60, 42), "- Short\n- " + "x" * 60)

    def test_two_languages(self):
        first = tools.parse("1\n00:00:01,000 --> 00:00:03,000\n<i>Hello</i>\nyou\n\n2\n00:00:05,000 --> 00:00:06,000\nBye\n", "srt")
        second = tools.parse("1\n00:00:01,200 --> 00:00:03,300\nHola\n\n2\n00:00:09,000 --> 00:00:10,000\nSolo\n", "srt")
        self.assertEqual([cue.text for cue in tools.combine(first, second, "below").cues], ["<i>Hello</i> you\nHola", "Bye", "Solo"])
        script = tools.combine(first, second, "top")
        self.assertIn("Dialogue: 0,0:00:01.20,0:00:03.30,Second,,0,0,0,,Hola", tools.render(script))
        self.assertIn(r"{\i1}Hello{\i0}\Nyou", tools.render(script))

    def test_labels(self):
        script = tools.parse("".join(f"{n}\n00:00:0{n},000 --> 00:00:0{n},900\nLine {n}\n\n" for n in range(1, 6)), "srt")
        spans = [[1, 2.95, 7], [3, 4, 2], [4, 4.5, 7], [4.5, 4.6, 2]]
        made, count = tools.label(script, spans, "names", ["Anna"])
        self.assertEqual((count, [cue.text for cue in made.cues]), (2, ["Anna: Line 1", "Line 2", "Speaker 2: Line 3", "Anna: Line 4", "Line 5"]))
        self.assertEqual(tools.label(script, spans, "dashes", [])[0].cues[2].text, "- Line 3")
        self.assertIn("<font color=", tools.label(script, spans, "colors", [])[0].cues[0].text)

    def test_elements(self):
        data = json.loads(Path(__file__).with_name("element_data.json").read_text(encoding="utf-8"))
        for kind in tools.TYPES:
            element = next(element for element in data["elements"] if element["id"] == kind)
            self.assertEqual({setting["name"] for setting in element["settings"]}, set(tools.SETTINGS[kind]))
            document = blueprint.decode({"format": blueprint.FORMAT, "name": "x", "kind": "process", "enabled": True, "steps": [
                {"id": "in", "element": "file.input", "settings": {}, "routes": {"Done": "it"}}, {"id": "it", "element": kind, "settings": element["defaults"]}]})
            self.assertIsNone(interchange.from_native(document)["steps"].get("diagnostics"), kind)
        self.assertFalse(tools.supports(tools.CLEAN, {"line_length": 5}))
        self.assertTrue(rehearsal.is_private(tools.CLEAN, {}, {}))
        self.assertTrue(rehearsal.is_private(tools.COMBINE, {}, {}))
        self.assertFalse(rehearsal.is_private(tools.COMBINE, {"save_as": "file"}, {}))


@unittest.skipUnless(FFMPEG, "FFmpeg is required")
class VideoTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root, self.work = self.base / "library", self.base / "work"
        self.root.mkdir(), self.work.mkdir()
        self.enterContext(patch.dict(os.environ, {"NOCTIFLUX_NATIVE_PATH_MAP": json.dumps({str(self.root): str(self.root)})}))
        self.log, self.variables = [], {}

    def film(self, name="Film.mkv", texts=((SRT, "eng"), (SRT.replace("late", "tarde"), "spa")), sound="sine=d=10"):
        files = []
        for number, (text, _) in enumerate(texts):
            files.append(self.base / f"{number}.srt")
            files[-1].write_text(text, encoding="utf-8")
        path = self.root / name
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=s=64x64:r=5:d=10", *(["-f", "lavfi"] if "=" in str(sound) else []), "-i", sound, *(part for file in files for part in ("-i", file)), "-map", "0", "-map", "1",
                        *(part for number in range(len(files)) for part in ("-map", str(number + 2))), "-c:v", "libx264", "-c:a", "aac", "-c:s", "mov_text" if name.endswith("mp4") else "srt",
                        *(part for number, (_, language) in enumerate(texts) for part in (f"-metadata:s:s:{number}", "language=" + language)), "-metadata:s:s:0", "title=Full", "-disposition:s:0", "default+forced", path], check=True)
        return path

    def do(self, kind, source, **model):
        self.assertTrue(interchange.native_outputs(kind, model))
        provenance = {"root": str(self.root), "relative": source.name, "signature": native_files.signature(source.stat()),
                      "siblings": {entry.name: native_files.signature(entry.stat()) for entry in self.root.iterdir() if entry != source}, "directories": [native_files.identity(self.root.stat())]}
        for old in self.work.iterdir():
            old.unlink()
        working = self.work / ("input" + source.suffix)
        shutil.copyfile(source, working)
        result = tools.evaluate(kind, model, working, source.name, self.variables, str(source), provenance, self.log.append)
        if isinstance(result, int):
            return result
        operations.apply(result, working, self.work / "result", source.name)
        self.assertEqual({entry.name for entry in self.work.iterdir()}, {working.name, "result"})
        return self.work / "result"

    def tracks(self, path):
        found = [stream for stream in tools.Video(path, path.name).streams if stream["codec_type"] == "subtitle"]
        return [(stream.get("tags", {}).get("language"), stream.get("tags", {}).get("title") or stream.get("tags", {}).get("handler_name")) for stream in found]

    def test_tracks_are_cleaned_in_their_place(self):
        for name in ("Film.mkv", "Film.mp4"):
            made = self.do(tools.CLEAN, self.film(name))
            video = tools.Video(made, name)
            self.assertEqual([stream["codec_type"] for stream in video.streams], ["video", "audio", "subtitle", "subtitle"])
            self.assertEqual([language for language, _ in self.tracks(made)], ["eng", "spa"])
            self.assertEqual((video.subtitles[0]["disposition"]["default"], video.subtitles[0]["disposition"]["forced"]), (1, 1))
            english, spanish = video.read(video.text)
            self.assertIn("I'm here,", english.script.cues[0].text)
            self.assertIn("l'm here", spanish.script.cues[0].text)
        self.assertEqual(self.tracks(self.do(tools.CLEAN, self.film()))[0][1], "Full")
        shutil.copyfile(self.work / "result", self.root / "Again.mkv")
        self.assertEqual(self.do(tools.CLEAN, self.root / "Again.mkv"), 2)

    def test_a_subtitle_file(self):
        source = self.root / "Film.en.srt"
        source.write_text(SRT, encoding="utf-8")
        self.assertNotIn("Subtitles by", self.do(tools.CLEAN, source).read_text(encoding="utf-8"))

    def test_two_languages_as_track_and_file(self):
        source = self.film()
        made = self.do(tools.COMBINE, source, first_language="en", second_language="es", layout="top")
        self.assertEqual(self.tracks(made)[2], ("eng", "EN + ES"))
        self.assertEqual(self.do(tools.COMBINE, source, first_language="en", second_language="fr"), 2)
        (self.root / "Film.fr.srt").write_text(SRT.replace("late", "tard"), encoding="utf-8")
        self.assertEqual(self.do(tools.COMBINE, source, first_language="en", second_language="fr", save_as="file"), 1)
        self.assertIn("tard", (self.root / "Film.en-fr.srt").read_text(encoding="utf-8"))
        self.assertEqual(self.do(tools.COMBINE, source, first_language="en", second_language="fr", save_as="file"), 2)
        with self.assertRaisesRegex(ValueError, "MKV"):
            self.do(tools.COMBINE, self.film("Film.mp4"), first_language="en", second_language="es", layout="top")

    def test_speakers(self):
        helper = self.base / "helper.py"
        helper.write_text("import sys, wave, json\nassert wave.open(sys.argv[2]).getframerate() == 16000\nprint(json.dumps([[0, 3, 1], [3, 9, 0]]))\n")
        with patch.object(local_models, "helper", lambda purpose, *arguments: [sys.executable, str(helper), *arguments]), patch.object(local_models, "path", lambda name, log: Path("/x")):
            made = tools.Video(self.do(tools.SPEAKERS, self.film(), names="Ann"), "x.mkv")
            self.assertEqual([source.script.cues[0].text[:5] for source in made.read(made.text)], ["Ann: ", "Subti"])
            self.assertEqual(self.do(tools.SPEAKERS, self.film(), language="es", save_as="file"), 1)
            self.assertIn("Speaker 2: ", (self.root / "Film.es.speakers.srt").read_text(encoding="utf-8"))

    @unittest.skipUnless(os.environ.get("NOCTIFLUX_TEST_SPEECH"), "Set NOCTIFLUX_TEST_SPEECH to a recording of four people, and install requirements-voice.txt")
    def test_speakers_with_the_real_models(self):
        text = "1\n00:00:01,000 --> 00:00:06,000\nA\n\n2\n00:00:07,500 --> 00:00:10,000\nB\n\n3\n00:00:14,000 --> 00:00:16,000\nC\n\n4\n00:00:23,000 --> 00:00:24,500\nA again\n"
        source = self.film(texts=((text, "eng"),), sound=os.environ["NOCTIFLUX_TEST_SPEECH"])
        made = tools.Video(self.do(tools.SPEAKERS, source), "x.mkv")
        self.assertEqual([cue.text for cue in made.read(made.text)[0].script.cues], ["Speaker 1: A", "Speaker 2: B", "Speaker 3: C", "Speaker 1: A again"])
        self.assertEqual(self.variables["subtitle.speakers"], 3)


class LibraryTests(unittest.TestCase):
    def test_a_library_tells_every_such_element_where_the_original_is(self):
        """A library that leaves files in place records their folder only for blueprints that need it."""
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        media = base / "media"
        media.mkdir()
        self.enterContext(patch.object(app, "DATA", base / "data"))
        app.setup()
        db = self.enterContext(closing(app.db()))
        for number, kind in enumerate((*native_files.BESIDE_ORIGINAL, *native_files.WITH_NEIGHBOURS)):
            with self.subTest(kind=kind):
                self.assertIn(kind, interchange.NATIVE_TYPES)
                folder = media / str(number)
                folder.mkdir()
                (folder / "one.mkv").write_bytes(b"one")
                document = blueprint.decode({"format": blueprint.FORMAT, "name": kind, "kind": "process", "enabled": True, "steps": [
                    {"id": "in", "element": "file.input", "settings": {}, "routes": {"Done": "it"}}, {"id": "it", "element": kind, "settings": {"save_as": "file"} if kind in tools.TYPES else {"question": "Is it?"} if kind == "ai.decide" else {}}]})
                with db:
                    flow, = db.execute("SELECT id FROM flows").fetchone()
                    db.execute("UPDATE flows SET steps=? WHERE id=?", (json.dumps(interchange.from_native(document)["steps"]), flow))
                    libraries.create(db, {"name": kind, "path": str(folder), "flow": flow, "settle": 0})
                library = next(library for library in libraries.snapshot(db) if library["path"] == str(folder))
                libraries.scan(db, base / "data", threading.Event(), library["id"], folder, library, 1)
                facts = db.execute("SELECT facts FROM job_provenance JOIN job_sources USING(job) WHERE path=?", (str(folder / "one.mkv"),)).fetchone()
                self.assertEqual(json.loads(facts[0])["relative"], "one.mkv")


class ModelTests(unittest.TestCase):
    def test_a_model_is_downloaded_once_and_checked(self):
        served = []

        class Files(BaseHTTPRequestHandler):
            def do_GET(self):
                served.append(self.path)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"model")

            def log_message(self, *_):
                pass
        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Files))
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        address = f"http://127.0.0.1:{server.server_port}/x"
        good = local_models.Model(address, hashlib.sha256(b"model").hexdigest(), 1)
        with patch.dict(os.environ, {"NOCTIFLUX_MODELS": str(folder)}), patch.dict(local_models.MODELS, {"good": good, "bad": good._replace(digest="0" * 64)}):
            self.assertEqual(local_models.path("good").read_bytes(), b"model")
            local_models.path("good")
            self.assertEqual(served, ["/x"])
            with self.assertRaisesRegex(ValueError, "damaged"):
                local_models.path("bad")
            self.assertEqual([entry.name for entry in folder.iterdir()], ["good"])


if __name__ == "__main__":
    unittest.main()
