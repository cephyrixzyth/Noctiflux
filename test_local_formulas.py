import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import local_formulas as formulas


class DesktopFormulaTests(unittest.TestCase):
    def test_disc_image_export_supports_volumes_without_hard_links(self):
        import errno
        from unittest.mock import patch
        from disc_audio import AUDIO_SECTOR,open_cue,save_image

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root/"source.bin").write_bytes(bytes(AUDIO_SECTOR))
            original = root/"source.cue"
            original.write_text('FILE "source.bin" BINARY\nTRACK 01 AUDIO\nINDEX 01 00:00:00\n')
            target = root/"copy.cue"
            with patch("disc_audio.os.link",side_effect=OSError(errno.ENOTSUP,"hard links unavailable")):
                toc, data = save_image(open_cue(original),target)
            self.assertEqual(open_cue(toc).lead_out,1)
            self.assertEqual(data.read_bytes(),(root/"source.bin").read_bytes())
            self.assertFalse(any(root.glob(".hellfiles-disc-*")))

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

    def test_disc_search_quotes_lucene_syntax_and_leaves_blank_fields_out(self):
        from disc_metadata import MusicBrainz
        from unittest.mock import patch

        client = MusicBrainz()
        with patch.object(client, "get", return_value={"releases":[]}) as request:
            self.assertEqual(client.search("  ", 'Group + Name [Live]'), ())
        request.assert_called_once_with("/release/", {
            "query":r"artist:(Group \+ Name \[Live\])", "limit":40, "fmt":"json",
        })

    def test_disc_lookup_uses_the_medium_with_the_matching_identifier(self):
        from disc_metadata import albums

        unrelated = {"position":1,"track-count":1,"tracks":[{"position":1,"title":"Other medium"}]}
        recording = {"title":"Matched track","artist-credit":[{"name":"Singer","joinphrase":" & "},{"name":"Pianist"}]}
        matching = {"position":2,"track-count":1,"discs":[{"id":"disc-id"}],
                    "tracks":[{"position":1,"recording":recording}]}
        data = {"releases":[{"id":"album-id","title":"Album","media":[unrelated,matching]}]}
        match, = albums(data,"disc-id",1)
        self.assertEqual(match.disc_number,2)
        self.assertEqual(match.tracks,((1,"Matched track","Singer & Pianist"),))

    def test_disc_cue_rejects_image_references_outside_the_selected_directory(self):
        from disc_audio import open_cue

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "outside.bin"
            source.write_bytes(bytes(2352))
            selected = root / "selected"
            selected.mkdir()
            cue = selected / "album.cue"
            cue.write_text('FILE "../outside.bin" BINARY\nTRACK 01 AUDIO\nINDEX 01 00:00:00\n')
            with self.assertRaisesRegex(ValueError, "inside its folder"):
                open_cue(cue)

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


class DesktopVideoTests(unittest.TestCase):
    def test_audio_profile_order_and_unmatched_fallback(self):
        import desktop_video
        streams=[{"tags":{"language":language}} for language in ("eng","fra")]
        profiles=[{"Languages":["FRA"]},{"Languages":["*"]}]
        self.assertEqual(desktop_video.audio_selection(streams,{"Profiles":profiles}),
                         [(1,profiles[0]),(0,profiles[1])])
        self.assertEqual(desktop_video.audio_selection(streams,{"Profiles":[{"Languages":["ita"]}]}),
                         [(0,None),(1,None)])
        self.assertEqual(desktop_video.audio_selection(streams,{}),[(0,None)])

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"),"Requires FFmpeg tools")
    def test_mp4_desktop_preset_maps_one_audio_and_converts_subtitles(self):
        import desktop_video
        defaults=json.loads(Path(__file__).with_name("formula_defaults.json").read_text())
        doc=next(d for d in defaults if d["Name"]=="Video: MP4 Maximum Compatibility")
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory).resolve()
            sub=root/"captions.srt"
            sub.write_text("1\n00:00:00,050 --> 00:00:00,300\nHello\n")
            source=root/"movie.mkv"
            subprocess.run(["ffmpeg","-nostdin","-v","error","-f","lavfi","-i","testsrc2=s=96x64:d=0.4",
                            "-f","lavfi","-i","sine=f=440:duration=0.4","-i",str(sub),
                            "-map","0:v","-map","1:a","-map","1:a","-map","2:s","-c:v","ffv1",
                            "-c:a","flac","-c:s","srt","-metadata:s:a:0","language=eng",
                            "-metadata:s:a:1","language=fra",str(source)],check=True)
            out=desktop_video.video(source,root/"out",doc["Data"],"{Width}x{Height}/{FileName}")
            self.assertEqual(out.relative_to(root/"out"),Path("96x64/movie.mp4"))
            def probe(path):
                return json.loads(subprocess.check_output(["ffprobe","-v","error","-show_streams",
                                                          "-of","json",str(path)]))["streams"]
            streams=probe(out)
            self.assertEqual([s["codec_name"] for s in streams],["h264","aac","mov_text"])
            self.assertEqual((streams[1]["channels"],streams[1]["tags"]["language"]),(2,"eng"))
            data=doc["Data"]
            data["Video"]["Profiles"][0].update(EncodingMethod="Optimized",Quality=4,FrameRate=12,ScaledResolution="Sd")
            data["Audio"]["Profiles"][0].update(Languages=["fra"],ChannelLayout=1,SampleRate=32000)
            data["Subtitle"]["Languages"]=["deu"]
            edited=probe(desktop_video.video(source,root/"edited",data))
            self.assertEqual(len(edited),2)
            self.assertEqual((edited[0]["width"],edited[0]["height"],edited[0]["r_frame_rate"]),(720,480,"12/1"))
            self.assertEqual((edited[1]["tags"]["language"],edited[1]["sample_rate"]),("fra","32000"))
