import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import local_formulas as formulas


class DesktopFormulaTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"),"Requires FFmpeg tools")
    def test_desktop_audio_publishes_the_exact_selected_cover_for_each_codec(self):
        from native_convert import audio_helper

        try:
            dotnet,helper = audio_helper()
        except ValueError as exc:
            self.skipTest(str(exc))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source,cover = root/"source.wav",root/"front.png"
            subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","sine=duration=0.1",str(source)],check=True)
            subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","color=c=orange:s=32x32","-frames:v","1",
                            "-threads","1",str(cover)],check=True)
            for codec in formulas.AUDIO_CODECS:
                with self.subTest(codec=codec):
                    try:
                        output = formulas.audio(source,root/codec,codec,cover=cover)
                    except ValueError as exc:
                        if str(exc).startswith("Install an FFmpeg build"):
                            self.skipTest(str(exc))
                        raise
                    checked = root/(codec+"-cover.png")
                    kind = subprocess.check_output([dotnet,str(helper),"extract-cover",str(output),str(checked)],text=True)
                    self.assertEqual(kind.strip(),"png")
                    self.assertEqual(checked.read_bytes(),cover.read_bytes())

    def test_failed_or_repeated_conversions_preserve_existing_files(self):
        with tempfile.TemporaryDirectory() as directory:
            base=Path(directory).resolve()
            target=base/"existing.png"
            target.write_bytes(b"original")
            def fail(stage):
                stage.write_bytes(b"partial")
                raise ValueError("encoding failed")
            with self.assertRaisesRegex(ValueError,"encoding failed"):
                formulas.save_conversion(target,fail)
            self.assertEqual(list(base.iterdir()),[target])
            result=formulas.save_conversion(target,lambda stage:stage.write_bytes(b"complete"))
            self.assertEqual(result.read_bytes(),b"complete")
            self.assertEqual(target.read_bytes(),b"original")
            with self.assertRaises(ValueError):
                formulas.output_path(base,"{Title}",{"Title":"../outside"},".mp3")

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"),"Requires FFmpeg tools")
    def test_tagged_audio_rename_and_gif_frame_count(self):
        with tempfile.TemporaryDirectory() as directory:
            base=Path(directory).resolve()
            source=base/"input.mkv"
            subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","testsrc2=s=96x64:r=24:d=1.5",
                            "-f","lavfi","-i","sine=duration=1.5","-c:v","ffv1","-c:a","flac",
                            str(source)],check=True)
            out=formulas.animated_gif(source,base/"out")
            def stream(path):
                return json.loads(subprocess.check_output(["ffprobe","-v","error","-show_streams","-of","json",str(path)]))["streams"][0]
            gif=stream(out)
            self.assertEqual((gif["width"],gif["height"],gif["nb_frames"]),(96,64,"18"))
            music=base/"track.flac"
            subprocess.run(["ffmpeg","-v","error","-i",str(source),"-vn","-c:a","copy","-metadata","album=Album",
                            "-metadata","track=03/12","-metadata","title=Song",str(music)],check=True)
            encoded=formulas.audio(music,base/"out","aac",128,44100,"{Album}/{Track}. {Title}{ext}")
            self.assertEqual(encoded.relative_to(base/"out"),Path("Album/3. Song.m4a"))
            audio=stream(encoded)
            self.assertEqual((audio["codec_name"],audio["sample_rate"]),("aac","44100"))
