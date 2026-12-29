"""Encoding scene by scene: the same pictures at the same times, and going on after an interruption."""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import blueprint
import interchange
import operations
import scene_encode as scenes

READY = all(map(shutil.which, ("ffmpeg", "ffprobe", "mkvmerge")))


def ffmpeg(*arguments):
    subprocess.run(["ffmpeg", "-v", "error", "-y", *map(str, arguments)], check=True, stdin=subprocess.DEVNULL)


class PartTests(unittest.TestCase):
    def test_parts(self):
        times = [number / 10 for number in range(600)]
        self.assertEqual(scenes.parts(times, [5, 5.5, 12.04, 59]), [(0, 50), (50, 121), (121, 321), (321, 521), (521, 600)])
        self.assertEqual(scenes.parts(times[:15], [1]), [(0, 15)])

    def test_settings(self):
        document = blueprint.decode({"format": blueprint.FORMAT, "name": "x", "kind": "process", "enabled": True, "steps": [
            {"id": "in", "element": "file.input", "settings": {}, "routes": {"Done": "it"}}, {"id": "it", "element": scenes.SCENES, "settings": {}}]})
        self.assertIsNone(interchange.from_native(document)["steps"].get("diagnostics"))
        self.assertFalse(scenes.supports(scenes.SCENES, {"codec": "vp6"}))
        self.assertFalse(scenes.supports(scenes.SCENES, {"number": 80}))


@unittest.skipUnless(READY, "FFmpeg and MKVToolNix are required")
class SceneTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.work = self.root / "work"
        self.work.mkdir()
        self.enterContext(patch.dict("os.environ", {"NOCTIFLUX_UNFINISHED": str(self.root / "unfinished")}))
        self.log = []

    def film(self, name, *options, rate=24, video=("-c:v", "libx264", "-preset", "veryfast", "-crf", "12")):
        path = self.root / name
        parts = [f"testsrc2=s=320x180:r={rate}:d=3", f"mandelbrot=s=320x180:r={rate}", f"testsrc=s=320x180:r={rate}:d=3", "sine=d=9"]
        inputs = [word for part in parts for word in ("-f", "lavfi", "-i", part)]
        ffmpeg(*inputs, "-filter_complex", "[1:v]trim=duration=3,format=yuv420p[m];[0:v]format=yuv420p[a];[2:v]format=yuv420p[c];[a][m][c]concat=n=3[v]",
               "-map", "[v]", "-map", "3:a", *video, "-c:a", "aac", *options, path)
        return path

    def do(self, source, **model):
        shutil.copyfile(source, self.work / "current")
        model = {"speed": "fast", **model}
        self.assertTrue(scenes.supports(scenes.SCENES, model))
        operation = scenes.prepare(model, self.work / "current", self.log.append)
        if operation is None:
            return None
        self.assertEqual(operations.apply(operation, self.work / "current", self.work / "result.mkv", source.name), Path(source.name).stem + ".mkv")
        return self.work / "result.mkv"

    def times(self, path):
        """When the pictures are shown, counted from the first sound."""
        sound = json.loads(subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a", "-read_intervals", "%+3", "-show_entries", "packet=pts_time", "-of", "json", str(path)], capture_output=True, check=True).stdout)
        return [moment - float(sound["packets"][0]["pts_time"]) for moment in scenes.look(path).times]

    def check(self, source, result, least=.96):
        before, after = self.times(source), self.times(result)
        self.assertEqual(len(before), len(after))
        self.assertLess(max(abs(one - two) for one, two in zip(before, after)), .0025)
        picture = scenes.look(source)
        self.assertGreater(scenes.likeness(source, picture, 0, len(before), result), least)
        seen = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "frame=pts_time", "-of", "json", str(result)], capture_output=True, check=True)
        self.assertEqual(seen.stderr, b"")
        shown = [float(frame["pts_time"]) for frame in json.loads(seen.stdout)["frames"]]  # In the order in which they are drawn.
        self.assertTrue(all(one < two for one, two in zip(shown, shown[1:])))
        self.assertEqual(len(shown), len(before))

    def test_every_codec(self):
        source = self.film("Film.mkv")
        for codec in scenes.CODECS:
            with self.subTest(codec):
                if codec == "h264":
                    source = self.film("mpeg.mkv", video=("-c:v", "mpeg4", "-q:v", "2"))
                result = self.do(source, codec=codec, quality="number", number={"av1": 25, "hevc": 18, "h264": 16}[codec])
                self.check(source, result)
                streams = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(result)], capture_output=True, check=True).stdout)["streams"]
                self.assertEqual([stream["codec_name"] for stream in streams], [codec, "aac"])
        self.assertIsNone(self.do(result, codec="h264"))
        self.assertEqual(list((self.root / "unfinished").iterdir()), [])
        self.assertIn("scenes", self.log[0])
        self.assertGreaterEqual(int(self.log[0].split()[1]), 3)

    def test_containers_and_uneven_times(self):
        cases = {"late.ts": ("-output_ts_offset", "100"), "Film.mp4": ()}
        for name, options in cases.items():
            with self.subTest(name):
                source = self.film(name, *options)
                self.check(source, self.do(source, codec="hevc", quality="number", number=18))
        uneven = self.root / "uneven.mkv"
        ffmpeg("-i", self.root / "Film.mp4", "-vf", "select='not(eq(mod(n,5),3))'", "-fps_mode", "passthrough", "-c:v", "libx264", "-crf", "12", "-c:a", "copy", uneven)
        self.check(uneven, self.do(uneven, codec="hevc", quality="number", number=18))

    def test_open_groups_of_pictures(self):
        source = self.film("open.mkv", video=("-c:v", "libx265", "-x265-params", "open-gop=1:keyint=30:log-level=error", "-crf", "12"))
        self.check(source, self.do(source, codec="h264", quality="number", number=16))

    def test_quality_for_each_scene(self):
        source = self.film("Film.mp4")
        sizes = {}
        for quality, least in (("high", .985), ("small", .95)):
            result = self.do(source, codec="hevc", quality=quality)
            self.check(source, result, least - .005)
            sizes[quality] = result.stat().st_size
        self.assertLess(sizes["small"], sizes["high"])

    def test_going_on_after_an_interruption(self):
        source, real, made = self.film("Film.mkv"), scenes.encode_part, []

        def failing(*arguments):
            if len(made) == 2:
                raise OSError("power cut")
            made.append(arguments[2:4])
            return real(*arguments)
        with patch.object(scenes, "encode_part", failing), self.assertRaises(OSError):
            self.do(source, codec="hevc", quality="number", number=18, at_once=1)
        kept, = (self.root / "unfinished").iterdir()
        self.assertEqual(len(list(kept.glob("0*.mp4"))), 2)
        again = []
        with patch.object(scenes, "encode_part", lambda *arguments: (again.append(arguments[2:4]), real(*arguments))), patch.object(scenes, "cuts", side_effect=AssertionError):
            self.check(source, self.do(source, codec="hevc", quality="number", number=18, at_once=1))
        self.assertFalse(set(again) & set(made))
        self.assertIn("2 were finished", self.log[-1])
        self.assertEqual(list((self.root / "unfinished").iterdir()), [])

    def test_what_is_left_alone(self):
        source = self.film("Film.mp4", "-t", "2")
        with patch.object(scenes, "look", return_value=scenes.look(source)._replace(vision=True)):
            self.assertIsNone(self.do(source))
        with patch.object(scenes, "look", return_value=scenes.look(source)._replace(interlaced=True)):
            self.assertIsNone(self.do(source))
        ffmpeg("-i", source, "-vn", "-c", "copy", self.root / "song.m4a")
        self.assertIsNone(self.do(self.root / "song.m4a"))

    def test_brightness_of_hdr_is_kept(self):
        source = self.film("hdr.mkv", video=("-pix_fmt", "yuv420p10le", "-c:v", "libx265", "-crf", "12", "-color_primaries", "bt2020", "-color_trc", "smpte2084", "-colorspace", "bt2020nc", "-x265-params",
                                             "log-level=error:hdr10=1:master-display=G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,50):max-cll=1000,400"))
        result = self.do(source, quality="number", number=30)
        self.check(source, result, .9)
        before, after = scenes.look(source), scenes.look(result)
        self.assertEqual({name: value for name, value in after.colors.items() if name != "color_range"}, {name: value for name, value in before.colors.items() if name != "color_range"})
        light = {side["side_data_type"]: side for side in after.light}
        self.assertEqual(light["Content light level metadata"]["max_content"], 1000)
        self.assertAlmostEqual(scenes.fit_size.fraction(light["Mastering display metadata"]["max_luminance"]), 1000, 0)

    def test_old_leftovers_are_removed(self):
        root = self.root / "unfinished"
        for name in ("a" * 32, "b" * 32, "something else"):
            (root / name).mkdir(parents=True)
        __import__("os").utime(root / ("a" * 32), (1, 1))
        __import__("os").utime(root / "something else", (1, 1))
        scenes.tidy(root)
        self.assertEqual({entry.name for entry in root.iterdir()}, {"b" * 32, "something else"})


if __name__ == "__main__":
    unittest.main()
