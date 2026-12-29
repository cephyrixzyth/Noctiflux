"""Encode steps for color looks, smooth motion, film grain and a steady picture, on real FFmpeg."""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import native_builder as builder
import video_looks as looks

FFMPEG = shutil.which("ffmpeg")


@unittest.skipUnless(FFMPEG, "FFmpeg is required")
class LookTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.video, self.variables, self.log = self.root / "in.mkv", {}, []

    def film(self, source="testsrc2=s=160x120:r=10:d=1", *options):
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", source, "-c:v", "libx264", "-qp", "0", "-pix_fmt", "yuv420p", *options, self.video], check=True)

    def step(self, kind, **model):
        return builder.prepare(kind, model, self.video, self.video.name, self.variables, log=self.log.append)

    def encode(self, *steps, planner=False, **options):
        self.variables = {"UseFFmpegCommand": "true"} if planner else {}
        self.step(builder.START)
        if planner:  # The planner wants to be told which encoder to use.
            steps = *steps, (builder.VIDEO_ENCODE, {"encoder": "CPU", "codec": "h264", "quality": 5})
        for kind, model in steps:
            self.assertEqual(self.step(kind, **model)[0], 1)
        port, operation = self.step(builder.EXECUTOR, **options)
        self.assertEqual(port, 1)
        operation.log = self.log.append
        made = self.root / "out.mkv"
        operation.run(self.video, made, self.video.name)
        return made

    def frames(self, path, size="1:1", pixels="rgb24"):
        raw = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-vf", f"scale={size}:flags=area", "-f", "rawvideo", "-pix_fmt", pixels, "-"], check=True, capture_output=True).stdout
        return raw

    def rate(self, path):
        return json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-show_streams", "-of", "json", path]))["streams"][0]["avg_frame_rate"]

    def test_built_in_looks_with_strength(self):
        self.film("color=c=0xC04040:s=64x64:r=5:d=1")
        for planner in (False, True):
            with self.subTest(planner=planner):
                spread = [max(color) - min(color) for color in (tuple(self.frames(self.encode((looks.LOOK, {"look": "black_and_white", "strength": strength}), planner=planner))[:3])
                                                                for strength in (1, 50, 100))]
                self.assertGreater(spread[0], 110)
                self.assertAlmostEqual(spread[1], spread[0] / 2, delta=8)
                self.assertLess(spread[2], 4)
        for name in looks.LOOKS:
            self.assertTrue(self.encode((looks.LOOK, {"look": name})).stat().st_size)

    def test_a_look_from_a_file_with_an_awkward_name(self):
        self.film("color=c=0xC04020:s=64x64:r=5:d=1")
        folder = self.root / "it's [my], looks: a;b"
        folder.mkdir()
        # Swaps red and blue.
        (folder / "swap.cube").write_text("LUT_3D_SIZE 2\n" + "".join(f"{b} {g} {r}\n" for b in (0, 1) for g in (0, 1) for r in (0, 1)))
        for strength in (100, 99):
            red, _, blue = self.frames(self.encode((looks.LOOK, {"look": "file", "file": str(folder / "swap.cube"), "strength": strength})))[:3]
            self.assertLess(red, 60)
            self.assertGreater(blue, 160)
        self.step(builder.START)
        for file, message in (("", "Choose a look"), (str(self.video), r"\.cube"), (str(folder / "gone.cube"), "unavailable")):
            with self.assertRaisesRegex(ValueError, message):
                self.step(looks.LOOK, look="file", file=file)

    def test_smooth_motion_raises_the_frame_rate_only(self):
        self.film()
        for method in looks.METHODS:
            self.assertEqual(self.rate(self.encode((looks.MOTION, {"fps": 20, "method": method}))), "20/1")
        self.step(builder.START)
        self.assertEqual(self.step(looks.MOTION, fps=10)[0], 2)

    def test_grain_changes_from_frame_to_frame(self):
        self.film("color=c=gray:s=64x64:r=5:d=1")
        made = self.frames(self.encode((looks.GRAIN, {"strength": 50}), (builder.VIDEO_ENCODE, {"encoder": "CPU", "codec": "h264", "quality": 5})), "64:64", "gray")
        first, second = made[:4096], made[4096:8192]
        self.assertGreater(max(first) - min(first), 8)
        self.assertNotEqual(first, second)

    def test_a_shaking_picture_becomes_steady(self):
        shake = ("testsrc2=s=400x300:r=25:d=0.04,loop=74:1:0,setpts=N/25/TB,crop=320:240:40+18*sin(n*2.3):30+14*cos(n*1.7)")
        self.film(shake)
        def movement(path):
            raw = self.frames(path, "160:120", "gray")
            size = 160 * 120
            whole = [raw[start:start + size] for start in range(0, len(raw), size)]
            middle = [frame[size // 4:size * 3 // 4] for frame in whole[10:60]]
            return sum(abs(a - b) for one, two in zip(middle, middle[1:]) for a, b in zip(one[::7], two[::7]))
        before = movement(self.video)
        for planner in (False, True):
            after = movement(self.encode((looks.STEADY, {}), planner=planner))
            self.assertLess(after, before / 3)
        cut = self.encode((builder.DURATION_START, {"start": "00:00:01", "duration": "00:00:01"}), (looks.STEADY, {"edges": "black"}))
        self.assertLess(movement(cut), before / 3)

    def test_hdr_is_left_alone(self):
        self.film("testsrc2=s=64x64:r=5:d=1", "-c:v", "libx265", "-pix_fmt", "yuv420p10le", "-x265-params", "log-level=error:colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc", "-color_trc", "smpte2084")
        self.step(builder.START)
        self.assertEqual(self.step(looks.STEADY)[0], 2)
        with self.assertRaisesRegex(ValueError, "SDR"):
            self.step(looks.LOOK, look="warm")

    def test_settings_are_checked(self):
        for kind, model in ((looks.LOOK, {"look": "x"}), (looks.LOOK, {"strength": 0}), (looks.MOTION, {"fps": 500}), (looks.MOTION, {"method": "x"}),
                            (looks.GRAIN, {"colored": 1}), (looks.STEADY, {"edges": "x"}), (looks.STEADY, {"size": 1})):
            with self.assertRaises(ValueError):
                builder.validate(kind, model)


if __name__ == "__main__":
    unittest.main()
