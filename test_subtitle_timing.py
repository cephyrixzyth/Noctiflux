"""Subtitles are moved to where the sound rises and falls like speech."""
import importlib.util
from pathlib import Path
import random
import tempfile
import unittest
import wave

import subtitle_timing as timing


def clock(seconds):
    value = round(seconds * 1000)
    return f"{value // 3600000:02}:{value // 60000 % 60:02}:{value // 1000 % 60:02},{value % 1000:03}"


def subtitles(spans):
    return "".join(f"{number}\n{clock(start)} --> {clock(end)}\nLine {number}\n\n" for number, (start, end) in enumerate(spans, 1))


class TextTests(unittest.TestCase):
    def test_only_times_change(self):
        srt = "\ufeff1\r\n00:00:01,000 --> 00:00:02,500 X1:10\r\n<i>At 00:00:09,000</i>\r\n\r\n2\r\n01:00:00,000 --> 01:00:01,000\r\nB\r\n"
        self.assertEqual(timing.move(srt, "srt", -1.5, 1), srt.replace("00:00:01,000", "00:00:00,000").replace("00:00:02,500", "00:00:01,000").replace("01:00:01,000", "00:59:59,500").replace("01:00:00,000", "00:59:58,500"))
        self.assertIn("01:02:30,000 --> 01:02:31,042", timing.move(srt, "srt", 0, 25 / 24))
        for kind in ("Dialogue: 0", "Dialogue: Marked=0"):
            ass = f"[Events]\nFormat: Layer, Start, End, Style\n{kind},0:00:01.00,0:00:02.50,Default,,0,0,0,,Hello, 0:00:01.00, you\n"
            self.assertEqual(timing.move(ass, "ass", 2, 1), ass.replace(",0:00:01.00,0:00:02.50", ",0:00:03.00,0:00:04.50"))

    def test_what_counts_as_spoken(self):
        srt = subtitles([(1, 2), (3, 4), (5, 40)]).replace("Line 2", "[door slams]")
        self.assertEqual(timing.spoken(srt, "srt"), [(1, 2), (5, 15)])
        self.assertEqual(timing.spoken(subtitles([(1, 2)]).replace("Line 1", "♪ la ♪"), "srt"), [(1, 2)])
        ass = "".join(f"{kind},0:00:0{number}.00,0:00:0{number + 1}.00,Default,,0,0,0,,{text}\n" for number, (kind, text) in enumerate(
            (("Dialogue: 0", "Hi, there"), ("Comment: 0", "Note"), ("Dialogue: 0", "{\\pos(1,2)}Shop"), ("Dialogue: 0", "{\\i1}Yes"))))
        self.assertEqual(timing.spoken(ass, "ass"), [(0, 1), (3, 4)])


@unittest.skipUnless(importlib.util.find_spec("numpy"), "Requires NumPy")
class SoundTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import numpy as np

        chance, noise = random.Random(4), np.random.default_rng(4)
        cls.spans, place = [], 20.0
        while place < 560:
            cls.spans.append((round(place, 3), round(place + chance.uniform(1, 4), 3)))
            place = cls.spans[-1][1] + chance.choice((.3, 1, 3, 12)) * chance.uniform(.5, 1.5)
        at = np.arange(600 * timing.RATE) / timing.RATE
        # A steady tone and noise all along, and noise that rises and falls four times a second where somebody speaks.
        sound = .05 * np.sin(at * 2 * np.pi * 440) + .02 * noise.standard_normal(len(at))
        for start, end in cls.spans:
            part = slice(int(start * timing.RATE), int(end * timing.RATE))
            sound[part] += .2 * noise.standard_normal(len(at[part])) * np.sin(at[part] * np.pi * 4) ** 2
        cls.path = Path(cls.enterClassContext(tempfile.TemporaryDirectory()), "sound.wav")
        with wave.open(str(cls.path), "wb") as file:
            file.setnchannels(1)
            file.setsampwidth(2)
            file.setframerate(timing.RATE)
            file.writeframes((np.clip(sound, -1, 1) * 32767).astype("<i2").tobytes())

    def test_shifts_and_speeds(self):
        for shift, scale in ((0, 1), (12.3, 1), (-17, 1), (5, 25 / 24), (-8, 24000 / 1001 / 25), (0, 25 / (24000 / 1001))):
            with self.subTest(shift=shift, scale=scale):
                wrong = subtitles([((start - shift) / scale, (end - shift) / scale) for start, end in self.spans])
                text, found, speed = timing.synchronize(self.path, wrong, "srt", 60)
                self.assertAlmostEqual(found, shift, delta=.15)
                self.assertAlmostEqual(speed, scale, places=6)
                self.assertTrue(all(abs(own[0] - true[0]) < .2 for own, true in zip(timing.spoken(text, "srt"), self.spans)))

    def test_one_line(self):
        start, end = max(self.spans, key=lambda span: span[1] - span[0])
        _, shift, scale = timing.synchronize(self.path, subtitles([(start - 1, end - 1)]), "srt", 2)
        self.assertAlmostEqual(shift, 1, delta=.3)
        self.assertEqual(scale, 1)

    def test_what_does_not_fit(self):
        chance = random.Random(1)
        others = sorted(chance.uniform(0, 590) for _ in self.spans)
        for text in (subtitles([(start, start + 2) for start in others]), "", "no times"):
            with self.subTest(text[:20]), self.assertRaises(ValueError):
                timing.synchronize(self.path, text, "srt", 60)
        silent = self.path.with_name("silent.wav")
        for seconds in (0, 30):
            with wave.open(str(silent), "wb") as file:
                file.setnchannels(1)
                file.setsampwidth(2)
                file.setframerate(timing.RATE)
                file.writeframes(bytes(seconds * timing.RATE * 2))
            with self.assertRaisesRegex(ValueError, "no speech"):
                timing.synchronize(silent, subtitles(self.spans), "srt", 60)


if __name__ == "__main__":
    unittest.main()
