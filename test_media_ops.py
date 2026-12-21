import io
import json
import shutil
import subprocess
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path

import media_ops


class MediaOperationsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def run_op(self, label, src, display_name=None):
        dst = self.root / "result"
        name = media_ops.apply(label, src, dst, display_name or src.name)
        return name, dst

    def test_windows_affinity_uses_positive_signed_decimal_masks(self):
        cases = {
            "1": 1, " \t+00065535\r\n\x00": 65535, "0"*80+"5": 5,
            "9223372036854775807": 9223372036854775807,
            "9223372036854775808": None, "0": None, "-1": None, "0xFFFF": None,
            "1,000": None, "1.0": None, "١": None, "1\x00 ": None,
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(media_ops.windows_affinity_mask(value), expected)

    def test_archives_list_members_without_extracting(self):
        zipped = self.root / "sample.zip"
        with zipfile.ZipFile(zipped, "w") as z:
            z.writestr("outer/", "")
            z.writestr("outer/a.txt", "abc")
        name, result = self.run_op(media_ops.ARCHIVE, zipped)
        self.assertEqual(name, "sample.zip.contents.json")
        self.assertEqual(json.loads(result.read_text()), [
            dict(path="outer/", kind="directory", bytes=0), dict(path="outer/a.txt", kind="file", bytes=3)])
        tarred = self.root / "sample.tgz"
        with tarfile.open(tarred, "w:gz") as t:
            info = tarfile.TarInfo("../never-extract")
            info.size = 2
            t.addfile(info, io.BytesIO(b"ok"))
        _, result = self.run_op(media_ops.ARCHIVE, tarred)
        self.assertEqual(json.loads(result.read_text())[0]['path'], "../never-extract")
        self.assertEqual(list(self.root.glob('outer')), [])
        bad = self.root / "broken"
        bad.write_bytes(b"plain text")
        with self.assertRaises(tarfile.TarError):
            self.run_op(media_ops.ARCHIVE, bad)
        self.assertFalse(result.exists())

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "Requires FFmpeg and FFprobe")
    def test_media_conversion_metadata_and_stream_selection(self):
        def generate(*args):
            subprocess.run(["ffmpeg","-nostdin","-hide_banner","-loglevel","error","-y",*args],check=True)
        def stream(path):
            metadata = self.root / "probe"
            media_ops.apply(media_ops.PROBE, path, metadata, path.name)
            return json.loads(metadata.read_bytes())["streams"][0]
        image = self.root / "image"
        generate("-f","lavfi","-i","color=c=red:s=1600x800,drawbox=x=0:y=0:w=800:h=400:color=blue:t=fill","-frames:v","1",
                 "-c:v","png","-f","image2pipe",str(image))
        for label, codec, width, height in [
            ("Convert image to JPEG", "mjpeg", 1600, 800), ("Convert image to PNG","png",1600,800),
            ("Fit image within 1280x720", "png", 1280, 640), ("Convert image to grayscale","png",1600,800),
            ("Flip image horizontally","png",1600,800), ("Flip image vertically","png",1600,800),
            ("Rotate image 90 degrees clockwise","png",800,1600)
        ]:
            with self.subTest(label=label):
                name, dst = self.run_op(label, image, "example.png")
                meta = stream(dst)
                self.assertEqual((meta["codec_name"],meta["width"],meta["height"]), (codec,width,height))
                if label.startswith(("Flip", "Rotate")):
                    decoded = subprocess.check_output(["ffmpeg","-v","error","-i",str(dst),
                        "-vf","scale=2:2:flags=neighbor","-pix_fmt","rgb24","-f","rawvideo","pipe:1"])
                    blue = [decoded[i+2] > decoded[i] for i in range(0,len(decoded),3)]
                    blue_corner = 2 if "vertically" in label else 1
                    self.assertEqual(blue, [i == blue_corner for i in range(4)])
                if "grayscale" in label:
                    self.assertEqual(meta["pix_fmt"], "gray")
        subtitle = self.root / "demo.srt"
        subtitle.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello Noctiflux\n")
        clip = self.root / "clip.mkv"
        generate("-f","lavfi","-i","color=c=blue:s=96x64:r=2:d=3","-f","lavfi","-i",
                 "sine=frequency=440:duration=3","-i",str(subtitle),"-map","0:v","-map","1:a",
                 "-map","2:s","-c:v","mpeg4","-c:a","pcm_s16le","-c:s","srt",str(clip))
        self.assertIn("Hello Noctiflux", self.run_op(media_ops.SUBTITLES,clip)[1].read_text())
        self.assertEqual(stream(self.run_op("Extract first video frame",clip)[1])["height"],64)
        for label,codec in [("Extract audio to WAV","pcm_s16le"),("Extract audio to FLAC","flac"),
                            ("Extract audio to AAC","aac"),("Extract audio to ALAC","alac"),
                            ("Normalize audio to -16 LUFS","pcm_s16le")]:
            with self.subTest(label=label):
                name, dst = self.run_op(label,clip)
                meta = stream(dst)
                self.assertEqual(meta["codec_name"], codec)
                if "Normalize" in label:
                    self.assertEqual(meta["sample_rate"],"48000")
                    measurement = subprocess.run(["ffmpeg","-hide_banner","-i",str(dst),"-af",
                        "loudnorm=print_format=json","-f","null","-"],capture_output=True,check=True)
                    log = measurement.stderr.decode()
                    values, _ = json.JSONDecoder().raw_decode(log[log.rindex("{"):])
                    self.assertAlmostEqual(float(values["input_i"]), -16, delta=1.0)


if __name__ == "__main__":
    unittest.main()
