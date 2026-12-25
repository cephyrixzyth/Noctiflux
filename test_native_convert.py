import json
import variable_names
import os
from contextlib import closing
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import graph
import interchange
import native_convert as native
from operations import apply


EXPECTED={
    "Audio to AAC":("m4a","aac"),"Audio to FLAC":("flac","flac"),"Audio to MP3":("mp3","mp3"),
    "Audio to OGG":("ogg","vorbis"),"Convert Image to JPEG":("jpg","mjpeg"),
    "Convert Image to PNG":("png","png"),"Convert Image to WEBP":("webp","webp")
}


class VideoHasStreamTests(unittest.TestCase):
    def test_filters_use_active_source_tracks_and_original_tracks_on_request(self):
        from native_builder import STATE
        from native_media import VIDEO_SNAPSHOT

        path = Path("/fixtures/stream-check.mkv")
        original = {"AudioStreams": [
            {"Index": 1, "IndexString": "0:1", "Codec": "aac", "Language": "eng",
             "Channels": 2, "Default": True, "Title": "Main"},
            {"Index": 2, "IndexString": "0:2", "Codec": "opus", "Language": "fra",
             "Channels": 5.1, "Title": "Commentary"},
        ], "VideoStreams": [], "SubtitleStreams": [
            {"Codec": "subrip", "Language": "eng", "Default": True, "Forced": True},
        ]}
        variables = {
            VIDEO_SNAPSHOT: (str(path), 160, 120, []), "video_info.details": original,
            "Commentary": "Commentary",
            STATE: {"script_source_info": original, "streams": [
                {"kind": "audio", "index": 1, "title": "Renamed"},
                {"kind": "audio", "index": 3, "codec": "ac3", "source_language": "eng", "added": True},
            ]},
        }
        cases = [
            ({"stream": "Audio", "title": "Main", "language": "English", "channels": ">=2"}, 1),
            ({"stream": "Audio", "title": "Renamed", "codec": "aac"}, 2),
            ({"stream": "Audio", "codec": "opus"}, 2),
            ({"stream": "Audio", "codec": "opus", "check_deleted": True, "title": "={Commentary}",
              "language": "French", "channels": "5.1", "default": "Not Default"}, 1),
            ({"stream": "Audio", "codec": "ac3"}, 1),
            ({"stream": "Audio", "codec": "ac3", "check_deleted": True}, 2),
            ({"stream": "Subtitle", "forced": "Forced", "default": "Default", "check_deleted": True}, 1),
            ({"stream": "Subtitle", "check_deleted": True, "forced": "Not Forced", "invert": True}, 1),
        ]
        for fields, expected in cases:
            with self.subTest(fields=fields):
                self.assertEqual(native.prepare(native.VIDEO_HAS_STREAM, fields, path, path.name, variables),
                                 (expected, None))
        entries = []
        with self.assertRaisesRegex(ValueError, "Failed to retrieve video info"):
            native.prepare(native.VIDEO_HAS_STREAM, {"stream": "Audio", "invert": True},
                           path, path.name, {}, log=entries.append)
        self.assertEqual(entries, [
            "Warning: No codec information loaded, use a 'VideoFile' flow element first",
            "Error: Failed to retrieve video info",
        ])


class VideoHasErrorsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.path = root / "test video.mkv"
        self.ffmpeg = root / "test ffmpeg"
        self.path.touch()
        self.ffmpeg.touch()
        self.enterContext(patch.dict(os.environ, NOCTIFLUX_CONVERT_FFMPEG=str(self.ffmpeg)))
        from native_media import VIDEO_SNAPSHOT
        self.variables = {
            VIDEO_SNAPSHOT: (str(self.path), 160, 120, []),
            "video_info.details": {"VideoStreams": [{"Codec": "h264", "PixelFormat": "yuv420p"}]},
        }

    def test_reports_error_text_and_preserves_other_ffmpeg_diagnostics(self):
        cases = [(4, b"", 2), (0, b"Unexpected packet", 2), (1, b"Invalid data", 2),
                 (0, b"eRrOr decoding frame", 1)]
        for exit_code, stderr, expected in cases:
            with self.subTest(stderr=stderr, exit_code=exit_code):
                result = subprocess.CompletedProcess([], exit_code, b"", stderr)
                entries = []
                with patch.object(native, "ffmpeg_with_progress", return_value=result) as scan:
                    actual = native.prepare(native.VIDEO_ERRORS, {}, self.path, self.path.name,
                                            self.variables, log=entries.append)
                self.assertEqual(actual, (expected, None))
                self.assertEqual(scan.call_args.args[0], [
                    str(self.ffmpeg), "-v", "error", "-i", str(self.path), "-f", "null", "-",
                ])
                if stderr:
                    level = "Warning" if expected == 1 else "Info"
                    self.assertEqual(entries[-1], f"{level}: {stderr.decode()}")

    def test_uses_the_selected_decoder_for_one_full_scan(self):
        self.variables["NoVideoToolbox"] = True
        probe = subprocess.CompletedProcess([], 0, b"", b"")
        failed = subprocess.CompletedProcess([], 1, b"", b"Error in full scan")
        with patch.object(native, "ffmpeg_with_progress", side_effect=[probe, failed]) as scans:
            outcome = native.prepare(native.VIDEO_ERRORS, {"hardware_decoding": True},
                                     self.path, self.path.name, self.variables)
        self.assertEqual(outcome, (1, None))
        decoder = ["-hwaccel", "cuda", "-hwaccel_output_format", "yuv420p"]
        self.assertEqual([call.args[0] for call in scans.call_args_list], [
            [str(self.ffmpeg), "-y", *decoder, "-i", str(self.path), "-frames:v", "1", "-f", "null", "-"],
            [str(self.ffmpeg), "-v", "error", *decoder, "-i", str(self.path), "-f", "null", "-"],
        ])


def source_docs():
    db_path=os.environ.get("NOCTIFLUX_REFERENCE_DB")
    if not db_path:
        return []
    path=Path(db_path).resolve()
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True)) as con:
        rows=con.execute(("""SELECT Name,Uid,Data FROM DbObject WHERE Type='Noctiflux.Shared.Models.Flow'""")).fetchall()
    return [{**json.loads(data),"Name":name,"Uid":uid} for name,uid,data in rows if name in EXPECTED]


class SeededConversionTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        self.png=self.root/"source.png";self.bmp=self.root/"source.bmp";self.wav=self.root/"source.wav"
        def run(*args):
            subprocess.run(["ffmpeg","-v","error","-nostdin","-y",*args],check=True)
        run("-f","lavfi","-i","smptebars=s=64x48","-frames:v","1","-pix_fmt","rgb24",str(self.png))
        run("-i",str(self.png),"-frames:v","1",str(self.bmp))
        run("-f","lavfi","-i","sine=frequency=440:sample_rate=44100:duration=1","-ac","1","-c:a","pcm_s16le",str(self.wav))

    def test_comskip_preserves_short_clips_and_removes_ad_from_long_clip(self):
        from native_media import VIDEO_SNAPSHOT
        video = self.root/"broadcast.mp4"
        subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i",
                        "testsrc2=s=64x48:r=2:d=100","-c:v","libx264","-g","2",str(video)],check=True)
        info = {VIDEO_SNAPSHOT:(str(video),64,48,[]),"video.duration":100}
        with self.assertRaisesRegex(ValueError,"No codec information"):
            native.prepare(native.REMOVE_ADS,{},video,video.name,{})
        self.assertEqual(native.prepare(native.REMOVE_ADS,{},video,video.name,info),(2,None))
        edl = video.with_suffix(".edl")
        edl.write_text("5 95 0\n")
        self.assertEqual(native.prepare(native.REMOVE_ADS,{},video,video.name,info),(2,None))
        edl.write_text("36 44 0\n")
        port,operation = native.prepare(native.REMOVE_ADS,{},video,video.name,info)
        self.assertEqual(port,1)
        output = self.root/"result"
        self.assertEqual(apply(operation,video,output,video.name),video.name)
        self.assertAlmostEqual(float(native.probe(output)["format"]["duration"]),92,delta=2)

    def test_comskip_keeps_a_thirty_second_tail_on_fractional_video(self):
        from native_media import FIRST_VIDEO_DURATION, VIDEO_SNAPSHOT

        video = self.root/"broadcast.mp4"
        subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i",
                        "testsrc2=s=64x48:r=2:d=62.5","-c:v","libx264","-g","1",str(video)], check=True)
        video.with_suffix(".edl").write_text("0 32.5 0\n")
        variables = {VIDEO_SNAPSHOT:(str(video),64,48,[]), FIRST_VIDEO_DURATION:62.5, "video.duration":62}
        port, operation = native.prepare(native.REMOVE_ADS,{},video,video.name,variables)
        self.assertEqual(port,1)
        output = self.root/"result"
        self.assertEqual(apply(operation,video,output,video.name),video.name)
        self.assertEqual(float(native.probe(output)["format"]["duration"]),30)

    def test_comskip_uses_generated_frame_report_before_saved_edl(self):
        import native_builder
        import native_files
        from unittest.mock import patch
        source = self.root/"broadcast.ts"
        source.touch()
        frame_report = "FILE PROCESSING COMPLETE   8373 FRAMES AT  2500\n3764 4538\n"
        edit_list = "150.52 181.48 0\n"
        def detect(args,**kwargs):
            folder = Path(kwargs["cwd"])
            (folder/"input.txt").write_text(frame_report)
            (folder/"input.edl").write_text(edit_list)
        root = self.root.resolve()
        with patch.dict(os.environ,NOCTIFLUX_NATIVE_PATH_MAP=json.dumps({str(root):str(root)})):
            provenance = native_files.provenance(root,source.name,source.stat())
            with patch("shutil.which",return_value="comskip"),patch("subprocess.run",side_effect=detect) as run:
                staged = self.root/"input"
                first = native_builder.comskip_edl(staged,True,provenance,{},publish_results=True)
                second = native_builder.comskip_edl(staged,True,provenance,{},publish_results=True)
                run.assert_called_once()
        self.assertEqual(first,frame_report)
        self.assertEqual(second,edit_list)
        self.assertEqual(source.with_suffix(".txt").read_text(),frame_report)

    def test_comskip_uses_configured_ini_after_an_empty_flow_override(self):
        import native_builder

        worker_ini = "detect_method=1\r\nverbose=0\r\n"
        variables = {"CoMsKiPiNi":"", native_builder.COMSKIP_TOOLS:{"comskipini":worker_ini}}
        source = self.root/"broadcast.mp4"
        source.with_name("comskip.ini").write_text("detect_method=0\n")
        with tempfile.TemporaryDirectory() as temp:
            log = []
            ini = native_builder.comskip_config(source,None,variables,temp,log.append)
            self.assertEqual(ini.read_bytes(),worker_ini.encode("utf-8"))
            self.assertEqual(log,["Using comskip.ini variable contents"])

    def test_audio_to_video_hardware_selection_and_cpu_fallback(self):
        from unittest.mock import patch

        variables = {"NoVideoToolbox": True}
        model = dict(codec="h264", resolution="96x64", container="mkv", visualization=2,
                     hardware_encoding=True)
        for available, expected in ((True, "h264_nvenc"), (False, "libx264")):
            with self.subTest(available=available), patch.dict(os.environ, {"HW_OFF": ""}), \
                 patch.object(native, "hardware_available", side_effect=lambda value, *args, **kw: available and value == 1):
                port, operation = native.prepare(native.AUDIO_TO_VIDEO, model, self.wav, self.wav.name, variables)
                self.assertEqual(port, 1)
                self.assertEqual(operation.video_options[0], expected)

    def test_hardware_check_uses_configured_worker_executable(self):
        from unittest.mock import patch

        tool = self.root.resolve() / "worker FFmpeg.exe"
        tool.touch(mode=0o755)
        variables = {"FFmpeg": str(tool)}
        completed = subprocess.CompletedProcess([], 0, b"")
        with patch.dict(os.environ, {"NOCTIFLUX_CONVERT_FFMPEG": ""}), \
             patch.object(subprocess, "run", return_value=completed) as call:
            self.assertTrue(native.hardware_available(1, variables, self.fail))
            self.assertEqual(call.call_args.args[0][0], str(tool))
            call.reset_mock()
            self.assertFalse(native.hardware_available(1, {**variables, "NoNvidia": True}, self.fail))
            call.assert_not_called()

    def test_audio_codec_supplied_by_workflow(self):
        for model in ({},{"codec":None},{"codec":""}):
            with self.subTest(model=model):
                self.assertTrue(native.supports(native.AUDIO_CONVERT,model))
                variables={"SetAudioCodec":"FLAC"}
                port,operation=native.prepare(native.AUDIO_CONVERT,model,self.wav,self.wav.name,variables)
                self.assertEqual(port,1)
                output=self.root/"converted"
                self.assertEqual(apply(operation,self.wav,output,self.wav.name),"source.flac")
                self.assertEqual(native.probe(output)["streams"][0]["codec_name"],"flac")
                with self.assertRaisesRegex(ValueError,"requires a codec"):
                    native.prepare(native.AUDIO_CONVERT,model,self.wav,self.wav.name,variables)

    def test_is_image_reads_content_and_resolves_alternate_path(self):
        from unittest.mock import patch
        disguised=self.root/"image.txt"
        disguised.write_bytes(self.png.read_bytes())
        fake=self.root/"sound.png"
        fake.write_bytes(self.wav.read_bytes())
        for path,expected in ((disguised,1),(fake,2)):
            self.assertEqual(native.prepare(native.IS_IMAGE,{},path,path.name,{}),(expected,None))
        with patch.dict(os.environ,NOCTIFLUX_NATIVE_PATH_MAP=json.dumps({"/pictures":str(self.root.resolve())})):
            self.assertEqual(native.prepare(native.IS_IMAGE,{"file":"/pictures/{name}"},fake,fake.name,
                                            {"name":disguised.name}),(1,None))
            with self.assertRaises(FileNotFoundError):
                native.prepare(native.IS_IMAGE,{"file":"/pictures/missing"},fake,fake.name,{})

    def test_rotation_preserves_png_pixels_and_output_name(self):
        helper = Path(os.environ.get("NOCTIFLUX_IMAGE_ENCODER",
                                    Path.home()/".local/share/noctiflux/tools/image-encoder/ImageEncoder.dll"))
        if not helper.is_file():
            self.skipTest("The image helper is required for rotation")
        for angle, filters in [(0, "null"), (90, "transpose=clock"),
                               (180, "hflip,vflip"), (270, "transpose=cclock")]:
            with self.subTest(angle=angle):
                port, operation = native.prepare(native.ROTATE, {"angle": angle},
                                                 self.png, self.png.name, {})
                self.assertEqual(port, 1)
                output = self.root / f"working-{angle}"
                self.assertEqual(apply(operation, self.png, output, self.png.name), "source.png")
                def pixels(path, transform):
                    return subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(path),
                                                    "-vf", transform, "-pix_fmt", "rgb24",
                                                    "-f", "rawvideo", "pipe:1"])
                self.assertEqual(pixels(output, "null"), pixels(self.png, filters))
                stream = native.probe(output)["streams"][0]
                dimensions = (48, 64) if angle in (90, 270) else (64, 48)
                self.assertEqual((stream["width"], stream["height"]), dimensions)

    def test_resize_follows_the_chosen_mode_without_imagemagick(self):
        dotnet, helper = native.image_helper()
        if not helper.is_file() or not Path(dotnet).is_file():
            self.skipTest("The image helper is required for resizing")
        # The source is 64x48. Fill, contain, cover, pad, shrink only, fill at least.
        for mode, sizes in ((1, {(22, 7)}), (2, {(9, 7)}), (3, {(22, 7)}), (4, {(22, 7)}),
                            (5, {(9, 7)}), (6, {(22, 16), (22, 17)})):
            with self.subTest(mode=mode):
                model = {"width": {"Value": 22}, "height": {"Value": 7}, "mode": mode, "format": "Png"}
                port, operation = native.prepare(native.RESIZE, model, self.png, self.png.name, {})
                self.assertEqual(port, 1)
                output = self.root / f"resized-{mode}.png"
                with patch.object(native, "imagemagick", side_effect=AssertionError("Unconfigured ImageMagick selected")):
                    self.assertEqual(apply(operation, self.png, output, self.png.name), "source.png")
                stream = native.probe(output)["streams"][0]
                self.assertIn((stream["width"], stream["height"]), sizes)
                if mode == 4:
                    pixels = subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(output), "-pix_fmt", "rgb24",
                                                      "-f", "rawvideo", "pipe:1"])
                    self.assertEqual(pixels[:3], b"\0\0\0")

    def test_image_helper_refuses_what_is_not_a_picture(self):
        dotnet, helper = native.image_helper()
        if not helper.is_file() or not Path(dotnet).is_file():
            self.skipTest("The image helper is required")
        vector = self.root / "vector.png"
        vector.write_text('<svg xmlns="http://www.w3.org/2000/svg" width="9" height="9"/>')
        for arguments in (["identify", str(vector)], [str(vector), str(self.root / "out.png"), "90", "png"]):
            result = subprocess.run([dotnet, str(helper), *arguments], capture_output=True, text=True)
            self.assertEqual(result.returncode, 1)
            self.assertIn("supported format", result.stderr)

    def test_image_file_uses_exif_capture_date_and_working_extension(self):
        import struct
        if not native.image_helper()[1].is_file():
            self.skipTest("The image helper is required")
        photo = self.root/"photo.jpeg"
        subprocess.run(["ffmpeg","-v","error","-i",str(self.png),str(photo)],check=True)
        jpeg = photo.read_bytes()
        # TIFF IFD0 points to an EXIF IFD containing DateTimeOriginal.
        tiff = (b"II" + struct.pack("<HI",42,8) + struct.pack("<HHHIII",1,0x8769,4,1,26,0)
                + struct.pack("<HHHIII",1,0x9003,2,20,44,0) + b"2021:04:09 15:16:17\0")
        payload = b"Exif\0\0" + tiff
        photo.write_bytes(jpeg[:2]+b"\xff\xe1"+struct.pack(">H",len(payload)+2)+payload+jpeg[2:])
        state = {}
        native.prepare(native.IMAGE_FILE,{},photo,photo.name,state)
        self.assertEqual(state["image.date_taken"],"2021-04-09T15:16:17")
        self.assertEqual((state["image.date_year"],state["image.date_month"]),(2021,2021))
        self.assertEqual(state["image.format"],"JPEG")
        native.prepare(native.IMAGE_FILE,{},self.png,"untitled",state)
        self.assertNotIn("image.date_taken",state)
        self.assertNotIn("image.format",state)
        self.assertEqual(state["image.date_year"],2021)

    def test_downstream_image_variables_follow_output_and_consume_overrides(self):
        steps = {"start":"rotate","nodes":[
            {"id":"rotate","native":native.ROTATE,"model":{"angle":90},"ports":{"1":"inspect"}},
            {"id":"inspect","native":interchange.LOG,"ports":{"1":None},
             "model":{"message":"{image.width}x{image.height} {image.format} {image.is_portrait} [{SetImageFormat}]"}}],
            "blueprint":{"properties":{"variables":{"SetImageFormat":"Jpeg","SetImageQuality":"80"}}}}
        working = self.png
        name = working.name
        messages = []
        for op in graph.iterate(steps,lambda:name,lambda:working,on_log=lambda _,msg:messages.append(msg)):
            destination = self.root/"result"
            name = apply(op,working,destination,name)
            working = destination
        self.assertEqual(name,"source.jpg")
        self.assertEqual([msg.strip() for msg in messages],["Error: 48x64 JPG True"])

    def test_seed_model_validation_and_skip_ports(self):
        with self.assertRaisesRegex(ValueError,"quality"):
            native.validate(native.IMAGE_CONVERT,dict(format="Jpeg",quality=101))
        with self.assertRaisesRegex(ValueError,"loudness"):
            native.validate(native.AUDIO_CONVERT,dict(codec="mp3",Normalize=True,true_peak="invalid"))
        self.assertEqual(native.prepare(native.IMAGE_CONVERT,dict(format="Png",quality=100),self.png,self.png.name,{}),(2,None))
        vars={}
        self.assertEqual(native.prepare(native.AUDIO_FILE,{},self.wav,self.wav.name,vars),(1,None))
        self.assertNotIn("media.codec",vars)
        self.assertEqual(vars["audio.codec"],"wav")
        self.assertEqual((vars["audio.track"],vars["audio.disc"],vars["audio.total_discs"]),(0,1,1))
        self.assertEqual(native.prepare(native.VARIABLE,{"variable_name":"media.codec","input":"mp3"},self.wav,self.wav.name,vars),(2,None))
        vars["media.codec"]="MP3"
        self.assertEqual(native.prepare(native.VARIABLE,{"variable_name":"media.codec","input":"mp3"},self.wav,self.wav.name,vars),(1,None))

    def test_audio_metadata_from_library_path(self):
        variables={}
        port,operation = native.prepare(native.AUDIO_FILE,{},self.wav,"07 - First Light.wav",variables,
                       original_name="/music/Ensemble, The/Live (2004)/07 - First Light.wav")
        self.assertEqual(port,1)
        output=self.root/"tagged.wav"
        operation.run(self.wav,output,"07 - First Light.wav")
        tags=native.read_audio_tags(output,"tagged.wav")
        self.assertEqual((tags["track"],tags["title"],tags["album_artist"]),("7","First Light","Ensemble, The"))
        for field,value in {"title":"First Light","album":"Live","artist":"The Ensemble",
                            "album_artist":"Ensemble, The","track":7,"year":2004}.items():
            self.assertEqual(variables["audio."+variable_names.snake(field)],value)

    def test_inferred_tags_preserve_existing_metadata_and_audio(self):
        for extension,codec in (("mp3","libmp3lame"),("flac","flac"),("m4a","aac")):
            with self.subTest(extension=extension):
                source=self.root/("source."+extension)
                output=self.root/("tagged."+extension)
                subprocess.run(["ffmpeg","-v","error","-i",self.wav,"-c:a",codec,
                                "-metadata","artist=Session Singer","-metadata","comment=Original notes",source],check=True)
                logical=Path("/music/Collection/Album (2007)")/("03 - Song."+extension)
                _,operation=native.prepare(native.AUDIO_FILE,{},source,logical.name,{},original_name=str(logical))
                operation.run(source,output,logical.name)
                tags={key.lower():value for key,value in native.probe(output)["format"]["tags"].items()}
                for key,value in {"artist":"Session Singer","album_artist":"Session Singer","comment":"Original notes",
                                  "title":"Song","album":"Album"}.items():
                    self.assertEqual(tags[key],value)
                self.assertEqual(int(tags["track"]),3)
                def decoded(path):
                    return subprocess.check_output(["ffmpeg","-v","error","-i",path,"-map","0:a:0","-f","s16le","-"])
                self.assertEqual(decoded(source),decoded(output))

    def test_draftboard_audio_metadata_keeps_release_month_and_day(self):
        source = {"format": {"tags": {"title": "Night Shuttle"}}}
        for year, date, expected in (
            (1984, None, 1984),
            (1984, "1984-01-01", 1984),
            (1984, "1984-01-17", "1984-1-17"),
            (1984, "1984-06-01", "1984-6-1"),
            (1984, "1984-06-17T00:00:00", "1984-6-17"),
            (1900, "1900-01-01", None),
        ):
            with self.subTest(date=date):
                metadata = native.draftboard_audio_metadata(source, {}, {"audio.year": year, "audio.date": date})
                self.assertEqual(metadata.get("DATE"), expected)
                self.assertEqual(metadata["TITLE"], "Night Shuttle")

    def test_tag_normalizer_aliases_keep_literal_punctuation(self):
        model = {"tags_to_keep": ["artist", "album_artist"]}
        for artist, album_artist, expected in (
            ("P. J. Harvey", "  AC / DC  ", ("P. J. Harvey", "AC/DC")),
            ("p j harvey", "P.i.n.k.", ("PJ Harvey", "P.i.n.k.")),
            ("Pink", "P J Harvey", ("P!nk", "PJ Harvey")),
        ):
            with self.subTest(artist=artist, album_artist=album_artist):
                with patch.object(native, "read_audio_tags", return_value={"artist": artist, "album_artist": album_artist}):
                    port, operation = native.prepare(native.TAG_NORMALIZER, model, self.wav, self.wav.name, {})
                self.assertEqual(port, 1)
                self.assertEqual((operation.model["artist"], operation.model["album_artist"]), expected)

    def test_mp3_container_bitrate_can_trigger_reencode(self):
        tagged=self.root/"tagged.mp3"
        subprocess.run(["ffmpeg","-v","error","-i",self.wav,"-c:a","libmp3lame","-b:a","192k",
                        "-metadata","date=2020-02-29","-metadata","genre=Soul; Funk,Jazz","-metadata","track=04/12","-metadata","disc=2/3","-metadata","comment="+"x"*512,tagged],check=True)
        state={}
        native.prepare(native.AUDIO_FILE,{},tagged,tagged.name,state)
        self.assertEqual(state["audio.genres"],["Soul","Funk","Jazz"])
        self.assertEqual((state["audio.date"],state["audio.year"]),("2020-02-29T00:00:00",2020))
        self.assertEqual((state["audio.track"],state["audio.disc"],state["audio.total_discs"]),(4,2,3))
        self.assertEqual(native.prepare(native.VARIABLE,{"variable_name":"media.codec","input":"mp3"},tagged,tagged.name,state),(2,None))
        port,op=native.prepare(native.AUDIO_CONVERT,{"codec":"mp3","bitrate":192},tagged,tagged.name,state)
        self.assertEqual(port,1)
        self.assertIsInstance(op,native.ConvertOperation)

    def test_attached_cover_and_tags_survive_mp3_and_m4a(self):
        input_file=self.root/"cover.flac"
        subprocess.run(["ffmpeg","-v","error","-i",str(self.wav),"-i",str(self.png),"-map","0:a","-map","1:v",
                        "-c:a","flac","-c:v","copy","-disposition:v:0","attached_pic","-metadata","title=Example",
                        str(input_file)],check=True)
        for codec in ("aac","mp3"):
            _,op=native.prepare(native.AUDIO_CONVERT,{"codec":codec,"bitrate":192},input_file,input_file.name,{})
            out=self.root/codec
            op.run(input_file,out,input_file.name)
            data=native.probe(out)
            self.assertEqual(data["format"]["tags"]["title"],"Example")
            self.assertTrue(any(s.get("disposition",{}).get("attached_pic") for s in data["streams"]))

    def test_remote_draftboard_selects_cover_by_output_container(self):
        source = self.root / "two-covers.flac"
        large = self.root / "large.jpg"
        subprocess.run(["ffmpeg", "-v", "error", "-i", str(self.png), "-vf", "scale=96:72",
                        "-frames:v", "1", str(large)], check=True)
        subprocess.run(["ffmpeg", "-v", "error", "-i", str(self.wav), "-i", str(self.png), "-i", str(large),
                        "-map", "0:a", "-map", "1:v", "-map", "2:v", "-c:a", "flac", "-c:v", "copy",
                        "-disposition:v:0", "attached_pic", "-disposition:v:1", "attached_pic",
                        str(source)], check=True)
        for codec, expected in (("aac", ("mjpeg", 64, 48)), ("mp3", ("png", 96, 72))):
            with self.subTest(codec=codec):
                variables = {native.DRAFTBOARD_AUDIO_FORMULA: True}
                port, op = native.prepare(native.AUDIO_CONVERT, {"codec": codec, "bitrate": 128},
                                          source, source.name, variables)
                self.assertEqual(port, 1)
                output = self.root / codec
                op.run(source, output, source.name)
                cover, = [stream for stream in native.probe(output)["streams"]
                          if stream["disposition"]["attached_pic"]]
                self.assertEqual(tuple(cover[key] for key in ("codec_name", "width", "height")), expected)
                self.assertEqual(list(self.root.glob("draftboard-audio-cover-*")), [])


    def test_seven_untouched_seed_documents(self):
        docs=source_docs()
        if not docs:
            self.skipTest("Point NOCTIFLUX_REFERENCE_DB at the initialized Noctiflux.sqlite fixture")
        self.assertEqual({d["Name"] for d in docs},set(EXPECTED))
        for doc in docs:
            with self.subTest(flow=doc["Name"]):
                ext,codec=EXPECTED[doc["Name"]]
                source=(self.wav if doc["Name"].startswith("Audio") else self.bmp if ext=="png" else self.png)
                original_bytes=source.read_bytes()
                steps=interchange.from_native(doc)["steps"]
                self.assertFalse(graph.is_native_draft(steps))
                self.assertEqual(steps["blueprint"],doc)
                name,working=source.name,source
                visited=[]
                for index,op in enumerate(graph.iterate(steps,lambda:name,lambda:working,
                                 library_context={"LibraryOutput":{"ReplaceOriginal":True}},
                                 on_node=lambda key,label:visited.append(key))):
                    dest=self.root/(ext+str(index))
                    name=apply(op,working,dest,name)
                    working=dest
                self.assertEqual(visited[-1],next(n["Uid"] for n in doc["steps"] if n["element"]==native.LIBRARY_OUTPUT))
                self.assertEqual(name,"source."+ext)
                meta=native.probe(working)
                stream=meta["streams"][0]
                self.assertEqual(stream["codec_name"],codec)
                if source==self.wav:
                    self.assertEqual((stream["channels"],stream["sample_rate"]),(1,"44100"))
                    if ext=="mp3":
                        self.assertEqual(int(stream["bit_rate"]),192000)
                else:
                    self.assertEqual((stream["width"],stream["height"]),(64,48))
                if ext in ("flac","png"):
                    def decoded(path):
                        options=["-f","s16le"] if ext=="flac" else ["-pix_fmt","rgb24","-f","rawvideo"]
                        return subprocess.check_output(["ffmpeg","-v","error","-i",str(path),*options,"pipe:1"])
                    self.assertEqual(decoded(source),decoded(working))
                self.assertEqual(original_bytes,source.read_bytes())

if __name__=="__main__":
    unittest.main()
