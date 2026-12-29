"""Fitting a video into a number of megabytes, with the real FFmpeg."""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import blueprint
import fit_size
import interchange
import operations
import rehearsal

ENCODERS = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True).stdout if shutil.which("ffmpeg") else ""


@unittest.skipUnless("libx264" in ENCODERS and shutil.which("ffprobe"), "FFmpeg with libx264 is required")
class FitTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.said, self.shown = [], []

    def video(self, name="a.mkv", *options, seconds=12, size="640x360"):
        """Moving noise, which needs a lot of room, with two languages and subtitles."""
        words = self.root / "words.srt"
        words.write_text("1\n00:00:01,000 --> 00:00:03,000\nHello\n")
        path = self.root / name
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=s={size}:d={seconds}:r=25,noise=alls=30:allf=t", "-f", "lavfi", "-i", f"sine=440:d={seconds}",
                        "-i", words, "-map", "0", "-map", "1", "-map", "1", "-map", "2", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18",
                        "-c:s", "mov_text" if path.suffix == ".mp4" else "copy", "-metadata:s:a:1", "language=nld", *options, path], check=True)
        words.unlink()
        return path

    def fit(self, source, **model):
        operation = fit_size.prepare(model, source, self.said.append, lambda: False, self.shown.append)
        if operation is None:
            return None
        before = source.read_bytes()
        name = operations.apply(operation, source, self.root / "working", source.name)
        self.assertEqual({path.name for path in self.root.iterdir()}, {source.name, "working"})
        self.assertEqual(source.read_bytes(), before)
        return (self.root / "working").rename(self.root / ("new-" + name))

    def streams(self, path):
        return json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-of", "json", path], check=True, capture_output=True).stdout)["streams"]

    def test_the_file_fits_and_uses_the_room(self):
        for codec, encoder in (("h264", "libx264"), ("hevc", "libx265"), ("vp9", "libvpx-vp9")):
            if encoder not in ENCODERS:
                continue
            with self.subTest(codec):
                source = self.video()
                self.assertGreater(source.stat().st_size, 3_000_000)
                result = self.fit(source, megabytes=2, codec=codec, lower_resolution=False)
                self.assertLessEqual(result.stat().st_size, 2_000_000)
                self.assertGreater(result.stat().st_size, 1_700_000)
                streams = self.streams(result)
                self.assertEqual([stream["codec_name"] for stream in streams], [codec, "aac", "subrip"])
                self.assertEqual(streams[0]["height"], 360)
                self.assertEqual(self.shown, sorted(self.shown)) if len(self.said) == 3 else None
                self.assertIsNone(self.fit(result, megabytes=2))
                result.unlink()
                self.said.clear()
                self.shown.clear()

    def test_mp4_keeps_its_kind_and_every_track(self):
        result = self.fit(self.video("a.mp4"), megabytes=1, all_audio=True, audio_kilobits=64)
        self.assertEqual((result.name, [stream["codec_name"] for stream in self.streams(result)]), ("new-a.mp4", ["h264", "aac", "aac", "mov_text"]))
        self.assertLessEqual(result.stat().st_size, 1_000_000)

    def test_little_room_makes_the_picture_smaller(self):
        result = self.fit(self.video(size="1920x1080", seconds=8), megabytes=1)
        self.assertEqual((self.streams(result)[0]["height"], self.streams(result)[0]["width"]), (540, 960))

    def test_what_cannot_fit_is_explained(self):
        with self.assertRaisesRegex(ValueError, "does not fit into 1 MB"):
            self.fit(self.video(seconds=70, size="320x180"), megabytes=1, audio_kilobits=320)
        with self.assertRaisesRegex(ValueError, "Enter how many"):
            self.fit(self.root / "a.mkv")
        with self.assertRaisesRegex(ValueError, "HDR"):
            self.fit(self.video("h.mkv", "-color_trc", "smpte2084", "-x264-params", "transfer=smpte2084"), megabytes=1)


class ModelTests(unittest.TestCase):
    def test_blueprint(self):
        document = blueprint.decode({"format": blueprint.FORMAT, "name": "x", "kind": "process", "enabled": True, "steps": [
            {"id": "in", "element": "file.input", "settings": {}, "routes": {"Done": "it"}}, {"id": "it", "element": fit_size.FIT, "settings": {"megabytes": 25}}]})
        self.assertIsNone(interchange.from_native(document)["steps"].get("diagnostics"))
        self.assertIsNone(interchange.native_outputs(fit_size.FIT, {"codec": "x"}))
        self.assertTrue(rehearsal.is_private(fit_size.FIT))

    def test_height(self):
        video = fit_size.Video(0, 60, 0, 3840, 2160, 24, False, False, [], [])
        self.assertEqual([fit_size.lines(video, bits, "h264") for bits in (9_000_000, 2_300_000, 1_000_000, 1)], [2160, 1080, 720, 240])


if __name__ == "__main__":
    unittest.main()
