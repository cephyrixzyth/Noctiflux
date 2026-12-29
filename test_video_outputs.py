"""Clips, contact sheets, web streams, smaller versions, comparisons, the broadcast check, and finding intros, on real FFmpeg."""
from array import array
import json
import math
import os
from pathlib import Path
import random
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import wave

import blueprint
import episode_intros as intros
import interchange
import native_files
import operations
import rehearsal
import video_looks as looks
import video_outputs as outputs

FFMPEG = shutil.which("ffmpeg")
CHROMAPRINT = FFMPEG and b"chromaprint" in subprocess.run(["ffmpeg", "-hide_banner", "-muxers"], capture_output=True).stdout


def ffmpeg(*arguments):
    subprocess.run(["ffmpeg", "-v", "error", "-y", *map(str, arguments)], check=True)


class Base(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root, self.work = self.base / "library", self.base / "work"
        self.root.mkdir()
        self.work.mkdir()
        self.enterContext(patch.dict(os.environ, {"NOCTIFLUX_NATIVE_PATH_MAP": json.dumps({str(self.root): str(self.root)})}))
        self.log, self.variables = [], {}

    def film(self, name="Film.mkv", picture="testsrc2=s=320x240:r=10:d=6", sound="sine=d=6", *options):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        ffmpeg("-f", "lavfi", "-i", picture, *(["-f", "lavfi", "-i", sound] if sound else []), "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-shortest", *options, path)
        return path

    def provenance(self, source):
        folder = source.parent
        return {"root": str(self.root), "relative": source.relative_to(self.root).as_posix(), "signature": native_files.signature(source.stat()),
                "siblings": {entry.name: native_files.signature(entry.stat()) for entry in folder.iterdir() if entry.is_file() and entry != source},
                "directories": [native_files.identity(entry.stat()) for entry in reversed([entry for entry in source.parents if entry.is_relative_to(self.root)])]}

    def do(self, kind, source, working=None, **model):
        self.assertTrue(interchange.native_outputs(kind, model))
        before = source.read_bytes()
        port = outputs.evaluate(kind, model, working or source, source.name, self.variables, str(source), self.provenance(source), self.log.append)
        self.assertEqual(source.read_bytes(), before)
        self.assertEqual(list(self.root.rglob(".outputs-*")), [])
        return port

    def probe(self, path):
        return json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-show_format", "-show_streams", "-show_chapters", "-of", "json", path]))


@unittest.skipUnless(FFMPEG, "FFmpeg is required")
class OutputTests(Base):
    def test_clips_in_every_format(self):
        source = self.film()
        for form, suffix in outputs.CLIPS.items():
            self.assertEqual(self.do(outputs.CLIP, source, format=form, seconds=2, start="50%", width=160), 1)
            made = self.root / f"Film - clip{suffix}"
            if form == "webp":
                self.assertEqual((made.read_bytes()[8:12], b"ANIM" in made.read_bytes()), (b"WEBP", True))
                continue
            data = self.probe(made)
            self.assertEqual(data["streams"][0]["width"], 160)
            self.assertAlmostEqual(float(data["format"]["duration"]), 2, delta=.2)
            self.assertEqual(len(data["streams"]), 1 if form == "gif" else 2)
        self.assertEqual(self.do(outputs.CLIP, source), 2)
        self.assertEqual(self.do(outputs.CLIP, source, start="0:59", replace_existing=True), 2)
        with self.assertRaisesRegex(ValueError, "not a time"):
            self.do(outputs.CLIP, source, start="soon", replace_existing=True)
        self.assertEqual([outputs.moment(text, 200) for text in ("", "1:30", "1:00:01.5", "25%", "7")], [0, 90, 3601.5, 50, 7])

    def test_a_contact_sheet(self):
        from PIL import Image

        source = self.film()
        for form, suffix in outputs.PICTURES.items():
            self.assertEqual(self.do(outputs.SHEET, source, columns=3, rows=2, width=200, format=form), 1)
            with Image.open(self.root / f"Film - sheet{suffix}") as sheet:
                self.assertEqual(sheet.width, 6 + 3 * 206)
                self.assertGreater(sheet.height, 2 * 156)
                self.assertGreater(len(sheet.convert("RGB").getcolors(1 << 24)), 200)

    def test_web_streaming_in_several_sizes(self):
        source = self.film()
        self.assertEqual(self.do(outputs.STREAM, source, heights="1080, 120", segment_seconds=2), 1)
        folder = self.root / "Film - web"
        for manifest in ("master.m3u8", "manifest.mpd"):
            streams = self.probe(folder / manifest)["streams"]
            self.assertEqual({stream.get("height") for stream in streams if stream["codec_type"] == "video"}, {240, 120})
            self.assertTrue(any(stream["codec_type"] == "audio" for stream in streams))
        self.assertAlmostEqual(float(self.probe(folder / "master.m3u8")["format"]["duration"]), 6, delta=.3)
        (folder / "part-0-00099.m4s").write_bytes(b"old")
        (folder / "mine.txt").write_bytes(b"mine")
        self.assertEqual(self.do(outputs.STREAM, source), 2)
        self.assertEqual(self.do(outputs.STREAM, source, heights="120", replace_existing=True), 1)
        self.assertFalse((folder / "part-0-00099.m4s").exists())
        self.assertTrue((folder / "mine.txt").exists())
        self.assertEqual({stream["height"] for stream in self.probe(folder / "master.m3u8")["streams"] if stream["codec_type"] == "video"}, {120})

    def test_smaller_versions(self):
        subtitles = self.base / "words.srt"
        subtitles.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello\n")
        source = self.film("a.mkv", "testsrc2=s=320x240:r=10:d=2", "sine=d=2")
        ffmpeg("-i", source, "-i", subtitles, "-map", 0, "-map", 1, "-c", "copy", self.root / "Film.mkv")
        source = self.root / "Film.mkv"
        for codec in outputs.CODECS:
            self.assertEqual(self.do(outputs.VERSIONS, source, heights="1080, 180, 120", codec=codec, replace_existing=True), 1)
            for height in (180, 120):
                data = self.probe(self.root / f"Film - {height}p.mp4")["streams"]
                self.assertEqual((data[0]["codec_name"], data[0]["height"], [stream["codec_type"] for stream in data[1:]]), (codec, height, ["audio", "subtitle"]))
        self.assertFalse((self.root / "Film - 1080p.mp4").exists())
        self.assertEqual(self.do(outputs.VERSIONS, source, heights="180"), 2)
        self.assertEqual(self.do(outputs.VERSIONS, self.root / "Film - 180p.mp4", heights="120"), 2)

    def test_a_comparison_with_the_original(self):
        from PIL import Image

        source, working = self.film(), self.work / "input"
        self.assertEqual(self.do(outputs.COMPARISON, source), 2)
        ffmpeg("-i", source, "-vf", "scale=160:120,hue=s=0", "-c:v", "libx264", "-f", "matroska", working)
        self.assertEqual(self.do(outputs.COMPARISON, source, working, rows=2), 1)
        with Image.open(self.root / "Film - comparison.png") as sheet:
            self.assertEqual(sheet.width, 3 * 6 + 2 * 320)
            def color(x):
                return max(max(pixel) - min(pixel) for pixel in [sheet.convert("RGB").getpixel((x + offset, 100)) for offset in range(0, 300, 7)])
            self.assertGreater(color(10), 100)
            self.assertLess(color(340), 10)
        ffmpeg("-i", source, "-t", 3, "-f", "matroska", working)
        with self.assertRaisesRegex(ValueError, "do not match"):
            self.do(outputs.COMPARISON, source, working, replace_existing=True)

    def test_the_broadcast_check(self):
        good = self.film("good.mkv", "testsrc2=s=320x240:r=10:d=8", "sine=d=8,volume=-14dB,aresample=48000")
        self.do(outputs.CHECK, good)
        measured = self.variables["check.loudness"]
        self.assertEqual(self.do(outputs.CHECK, good, loudness=measured), 1)
        self.assertEqual((self.variables["check.problems"], self.variables["check.problem_count"]), ("", 0))
        bad = self.film("bad.mkv", "color=black:s=320x240:r=10:d=4[a];testsrc2=s=320x240:r=10:d=4[b];[a][b]concat,loop=70:1:75,setpts=N/10/TB", "sine=d=8,volume=20dB,aresample=48000,afade=t=out:st=5:d=0.1,apad=pad_dur=6")
        self.assertEqual(self.do(outputs.CHECK, bad), 2)
        for part in ("Black picture from 0:00:00 to 0:00:04", "Frozen picture", "Silence from 0:00:05", "Loudness is", "loudest peak"):
            self.assertIn(part, self.variables["check.problems"])
        self.assertEqual(self.do(outputs.CHECK, self.film("silent.mkv", sound=None)), 2)
        self.assertEqual(self.variables["check.problems"], "There is no sound")

    def test_hdr_becomes_sdr_and_wide_pixels_become_square(self):
        from PIL import Image

        wide = self.film("wide.mkv", "testsrc2=s=180x144:r=5:d=2,setsar=64/45", "sine=d=2")
        self.do(outputs.CLIP, wide, seconds=1)
        self.assertEqual(self.probe(self.root / "wide - clip.mp4")["streams"][0]["width"], 256)
        hdr = self.root / "hdr.mkv"
        ffmpeg("-f", "lavfi", "-i", "testsrc2=s=320x240:r=5:d=2", "-c:v", "libx265", "-pix_fmt", "yuv420p10le", "-color_primaries", "bt2020", "-color_trc", "smpte2084", "-colorspace", "bt2020nc",
               "-x265-params", "log-level=error:colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc", hdr)
        self.assertEqual(self.do(outputs.SHEET, hdr, columns=1, rows=1), 1)
        with Image.open(self.root / "hdr - sheet.jpg") as sheet:
            self.assertTrue(sheet.width)
        self.assertEqual(self.do(outputs.CLIP, hdr, seconds=1), 1)
        self.assertEqual(self.probe(self.root / "hdr - clip.mp4")["streams"][0].get("color_transfer"), "bt709")


@unittest.skipUnless(CHROMAPRINT, "FFmpeg with chromaprint is required")
class IntroTests(Base):
    def episode(self, name, seed, before, suffix=".mkv", chapters=None):
        """Own sound, a shared tune of 20 seconds, own sound, and 25 seconds of shared credits."""
        def tune(seed, seconds, rate=11025):
            notes, sound = random.Random(seed), array("h")
            while len(sound) < seconds * rate:
                chord = [2 * math.pi * 110 * 2 ** (notes.randrange(36) / 12) / rate for _ in range(3)]
                sound.extend(int(7000 * sum(math.sin(tone * step) for tone in chord)) for step in range(int(rate * notes.uniform(.15, .5))))
            return sound[:int(seconds * rate)]
        sound = tune(seed, before) + tune(3, 20) + tune(seed + 1, 60) + tune(7, 25)
        with wave.open(str(self.base / "sound.wav"), "wb") as writer:
            writer.setnchannels(1), writer.setsampwidth(2), writer.setframerate(11025), writer.writeframes(sound.tobytes())
        path = self.root / (name + suffix)
        extra = []
        if chapters:
            notes = self.base / "chapters"
            notes.write_text(";FFMETADATA1\n" + "".join(f"[CHAPTER]\nTIMEBASE=1/1\nSTART={start}\nEND={end}\ntitle={title}\n" for start, end, title in chapters))
            extra = ["-i", notes, "-map_chapters", "2"]
        ffmpeg("-f", "lavfi", "-i", f"color=s=64x64:r=2:d={before + 105}", "-i", self.base / "sound.wav", *extra, "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-preset", "ultrafast", path)
        return path

    def find(self, source, **model):
        working = self.work / ("input" + source.suffix)
        shutil.copyfile(source, working)
        result = intros.prepare(model, working, source.name, self.variables, str(source), self.provenance(source), self.log.append)
        if isinstance(result, int):
            return result
        operations.apply(result, working, self.work / "result", source.name)
        return self.probe(self.work / "result")

    def test_intro_and_credits(self):
        self.episode("Show S01E01", 20, 12)
        two = self.episode("Show S01E02", 30, 31)
        self.episode("Show S01E10", 40, 5)
        data = self.find(two)
        self.assertAlmostEqual(self.variables["intro.start"], 31, delta=.8)
        self.assertAlmostEqual(self.variables["intro.end"], 51, delta=.8)
        self.assertAlmostEqual(self.variables["credits.start"], 111, delta=.8)
        self.assertAlmostEqual(self.variables["credits.end"], 136, delta=.1)
        self.assertEqual([chapter["tags"]["title"] for chapter in data["chapters"]], ["Before the intro", "Intro", "Episode", "Credits"])
        self.assertEqual(len(data["streams"]), 2)
        self.assertEqual(self.find(two, save_as="edl"), 1)
        lines = [line.split("\t") for line in (self.root / "Show S01E02.edl").read_text().splitlines()]
        self.assertEqual([line[2] for line in lines], ["3", "3"])
        self.assertEqual(self.find(two, save_as="nothing", credits=False), 1)
        self.assertNotIn("credits.start", self.variables)
        self.assertEqual(self.find(two, shortest_seconds=60), 2)

    def test_old_chapters_stay_in_mp4(self):
        one = self.episode("E1", 20, 12, ".mp4", [(0, 60, "One"), (60, 117, "Two; = #")])
        self.assertEqual(self.find(one), 2)  # Alone in its folder.
        self.episode("E2", 30, 31, ".mp4")
        self.assertEqual([chapter["tags"]["title"] for chapter in self.find(one)["chapters"]], ["One", "Intro", "One", "Two; = #", "Credits"])
        shutil.copyfile(self.work / "result", one)
        self.assertEqual(self.find(one), 2)


class ElementTests(unittest.TestCase):
    def test_defaults_and_labels(self):
        data = json.loads(Path(__file__).with_name("element_data.json").read_text(encoding="utf-8"))
        for kind, shape in {**looks.TYPES, **outputs.TYPES, **intros.TYPES}.items():
            element = next(element for element in data["elements"] if element["id"] == kind)
            self.assertEqual(element["outputs"], shape[2])
            self.assertEqual(len(element["outcomes"]), shape[2])
            self.assertTrue(interchange.native_outputs(kind, element["defaults"]), kind)
            document = blueprint.decode({"format": blueprint.FORMAT, "name": "x", "kind": "process", "enabled": True, "steps": [
                {"id": "in", "element": "file.input", "settings": {}, "routes": {"Done": "it"}}, {"id": "it", "element": kind, "settings": element["defaults"]}]})
            self.assertIsNone(interchange.from_native(document)["steps"].get("diagnostics"), kind)
            self.assertEqual({setting["name"] for setting in element["settings"]}, set(element["defaults"]))

    def test_what_a_trial_run_leaves_out(self):
        for kind in (*outputs.MAKERS, outputs.COMPARISON):
            self.assertFalse(rehearsal.is_private(kind, {}, {}))
        self.assertTrue(rehearsal.is_private(outputs.CHECK, {}, {}))
        self.assertTrue(rehearsal.is_private(intros.INTRO, {"save_as": "chapters"}, {}))
        self.assertFalse(rehearsal.is_private(intros.INTRO, {"save_as": "both"}, {}))

    def test_settings(self):
        for kind, model in ((outputs.CLIP, {"format": "avi"}), (outputs.CLIP, {"seconds": True}), (outputs.CLIP, {"sound": 1}), (outputs.SHEET, {"columns": 0}), (outputs.CHECK, {"destination_path": "x"}),
                            (outputs.CHECK, {"loudness": 3})):
            self.assertFalse(outputs.supports(kind, model))
        self.assertFalse(intros.supports(intros.INTRO, {"save_as": "x"}))


if __name__ == "__main__":
    unittest.main()
