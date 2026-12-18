import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import native_media as native


class NativeMediaTests(unittest.TestCase):
    def test_container_decision_reports_file_access_error(self):
        kind = "video.is_mp4"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cases = [
                (root / "missing.mp4", "Could not find file '{path}'."),
                (root / "missing-folder" / "video.mp4", "Could not find a part of the path '{path}'."),
                (root, "Access to the path '{path}' is denied."),
            ]
            for path, message in cases:
                with self.subTest(path=path):
                    logs = []
                    self.assertEqual(native.evaluate(kind, {}, path, log=logs.append), 2)
                    self.assertEqual(logs, ["Error: Error reading file: " + message.format(path=path)])

    def test_interlace_condition_uses_video_metadata_for_every_stream(self):
        state = {
            native.VIDEO_SNAPSHOT: ("sample", 160, 120, []),
            "video_info.details": {"VideoStreams": [{"IsInterlaced": False}, {"IsInterlaced": True}]},
        }
        with patch.object(native.subprocess, "run") as invoke:
            self.assertEqual(native.evaluate(native.INTERLACED, {"threshold": 100}, "sample",
                                             variables=state), 1)
            state["video_info.details"]["VideoStreams"] = []
            self.assertEqual(native.evaluate(native.INTERLACED, {}, "sample", variables=state), 2)
        invoke.assert_not_called()

    def test_interlace_fallback_uses_configured_tool_and_stdout(self):
        tool = "/fixture tools/ffmpeg"
        report = "TFF: 1 BFF: 0 Progressive: 2 Undetermined: 27"
        result = subprocess.CompletedProcess([], 65, report, "TFF: 100")
        logs = []
        with patch("native_optimize.encoder_executable", return_value=tool), \
             patch.object(native.subprocess, "run", return_value=result) as invoke:
            port = native.evaluate(native.INTERLACED, {"threshold": 34}, "sample with spaces.mov",
                                   variables={"FFmpeg": tool}, log=logs.append)
            self.assertEqual(port, 2)
        self.assertEqual(invoke.call_args.args[0],
                         [tool, "-hide_banner", *native.INPUT_OPTIONS, "-i", "sample with spaces.mov",
                          "-vf", "idet", "-f", "null", "-"])
        self.assertEqual(logs, [
            "Warning: No codec information loaded, use a 'VideoFile' flow element first",
            "Info: Interlaced threshold percentage: 34",
            "Info: Total Interlaced Frames: 1",
            "Info: Total Progressive Frames: 2",
            "Info: Total Frames: 3",
            "Info: Interlaced Percent: 33.333336",
            "Info: Is interlaced: False",
        ])

    def test_video_predicates_use_all_tracks_in_video_file_metadata(self):
        state = {
            native.VIDEO_SNAPSHOT: ("sample", 160, 120, []),
            "video_info.details": {"AlreadyProcessed": True, "VideoStreams": [
                {"Codec": "H.264", "Bits": 12},
                {"Codec": "libdav1d", "Bits": 8},
                {"Codec": "H.265", "Bits": 10, "HDR": True, "DolbyVision": True, "IsImage": True},
            ]},
        }
        cases = {kind: 1 for kind in (*native.CODEC_NODES, *native.BIT_NODES, *native.COLOR_NODES,
                                       native.BIT_CHECK, native.ALREADY_PROCESSED)}
        with patch.object(native, "media_info") as probe:
            for kind, port in cases.items():
                with self.subTest(kind=kind):
                    self.assertEqual(native.evaluate(kind, {}, "sample", variables=state), port)
                    logs = []
                    with self.assertRaisesRegex(native.NativeMediaFailure, "Failed to retrieve video info"):
                        native.evaluate(kind, {}, "sample", variables={}, log=logs.append)
                    self.assertEqual(logs, [
                        "Warning: No codec information loaded, use a 'VideoFile' flow element first",
                        "Error: Failed to retrieve video info",
                    ])
        probe.assert_not_called()

    def test_audio_presence_uses_primed_metadata_or_builder(self):
        state = {
            native.VIDEO_SNAPSHOT: ("sample", 160, 120, []),
            "video_info.details": {"AudioStreams": [{"Codec": "aac"}]},
            "FfmpegBuilderModel": {"AudioStreams": [{"Codec": "aac", "Deleted": True}]},
        }
        with patch.object(native, "media_info") as probe:
            self.assertEqual(native.evaluate(native.HAS_AUDIO, {}, "sample", variables=state), 1)
            settings = {"check_f_fmpeg_model": True}
            self.assertEqual(native.evaluate(native.HAS_AUDIO, settings, "sample", variables=state), 2)
            self.assertEqual(native.evaluate(native.HAS_AUDIO, {**settings, "check_deleted": True},
                                             "sample", variables=state), 1)
            log = []
            with self.assertRaisesRegex(ValueError, "No video info available"):
                native.evaluate(native.HAS_AUDIO, {}, "sample", variables={}, log=log.append)
            self.assertEqual(log, [
                "Warning: No codec information loaded, use a 'VideoFile' flow element first",
                "Error: No video info available.",
            ])
            self.assertEqual(native.evaluate(native.HAS_AUDIO, settings, "sample", variables={
                "FfmpegBuilderModel": {"AudioStreams": [{"Codec": "aac"}]},
            }), 1)
        probe.assert_not_called()

    def test_codec_condition_uses_builder_codecs_and_originals(self):
        from native_builder_model import track_model

        source = {"Index": 1, "TypeIndex": 0, "Codec": "aac", "Language": "eng", "Title": "Main",
                  "Channels": 2.0, "Default": True}
        plan = {"kind": "audio", "codec": "aac", "planned_codec": "ac3", "source_codec": "aac",
                "channels": 2, "opts": {"c": "ac3"}, "title": "Main", "lang": "eng", "default": True}
        active = track_model(plan, source, 0, False)
        self.assertEqual(active["Codec"], "ac3")
        self.assertEqual(active["Stream"]["Codec"], "aac")
        variables = {
            native.VIDEO_SNAPSHOT: ("sample", 160, 120, []),
            "video_info.details": {"AudioStreams": [source]},
            "FfmpegBuilderModel": {"AudioStreams": [active]},
        }
        cases = [("ac3", False, 1), ("aac", False, 2), ("aac", True, 1), ("ac3", True, 2)]
        for codec, original, expected in cases:
            with self.subTest(codec=codec, original=original):
                self.assertEqual(native.evaluate(native.HAS_CODEC, {"codec": codec, "check_deleted": original},
                                                 "sample", variables=variables), expected)
        logs = []
        self.assertEqual(native.evaluate(native.HAS_CODEC, {"codec": "ac3"}, "sample",
                                         variables=variables, log=logs.append), 1)
        self.assertEqual(logs[-1],
                         "Info: Found matching stream with codec 'ac3': 0 / eng / ac3 / Main / 2.0 / Default / Changed")

    def test_bitrate_threshold_and_audio_estimates(self):
        for rates,limit,port in [((100000,0,[]),100,2),((100001,0,[]),100,1),
                                 ((0,100000,[10000,0]),85,2),((0,100000,[10000,0]),84,1),
                                 ((0,0,[]),0,0)]:
            rate, total, audio = rates
            variables = {
                native.VIDEO_SNAPSHOT: ("sample", 640, 480, rates),
                "video_info.details": {"Bitrate": total, "VideoStreams": [{"Bitrate": rate}],
                                 "AudioStreams": [{"Bitrate": value} for value in audio]},
            }
            self.assertEqual(native.evaluate(native.BITRATE,{"bitrate":limit},"sample",
                                             variables=variables),port)
        with self.assertRaisesRegex(ValueError,"No video info"):
            native.evaluate(native.BITRATE,{},"sample",variables={})

    def test_video_file_publishes_the_primary_bitrate_estimate(self):
        report = """Input #0, matroska,webm, from 'sample.mkv':
  Duration: 00:00:01.02, start: 0.000000, bitrate: 443 kb/s
  Stream #0:0: Video: mpeg4, yuv420p, 160x120, 12 fps
  Stream #0:1: Audio: aac, 48000 Hz, 5.1, fltp
  Stream #0:2: Video: mpeg4, yuv420p, 160x120, 12 fps
"""
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "sample.mkv"
            source.touch()
            logs = []
            with patch.object(native.shutil, "which", return_value="/tools/ffmpeg"), patch.object(
                    native, "read_media_report", return_value=(1, report, False)):
                result = native.media_info(source, log=logs.append)
        metadata, types = result[native.STREAM_METADATA]
        video, other_video = result["video_info.details"]["VideoStreams"]
        self.assertEqual(metadata["Video Bitrate"], video["Bitrate"])
        self.assertEqual(metadata["Video Bitrate"], 116600)
        self.assertEqual(types["Video Bitrate"], "float")
        self.assertEqual(metadata["Audio Channels"], 5.1)
        self.assertNotIn("Audio Bitrate", metadata)
        self.assertNotIn("Video 2 Bitrate", metadata)
        self.assertEqual(other_video["Bitrate"], 0)
        self.assertEqual(logs, [
            "Info: Audio stream #0:1 bitrate missing. Estimated audio bitrate at 326 kbps (5.1 ch).",
            "Info: Primary video stream #0:0 bitrate not found in metadata. "
            "Estimated video bitrate: 117 kbps (Overall: 443 kbps, Audio Total: 326 kbps)",
        ])

    def test_resolution_thresholds_and_portrait_routing(self):
        cases = [(3701,128,1),(3700,128,2),(128,2060,1),(128,2059,2),
                 (1801,128,2),(1800,128,3),(128,1000,2),(128,999,3),
                 (1201,128,3),(1200,128,4),(128,680,3),(128,679,4)]
        for width,height,port in cases:
            state = {
                native.VIDEO_SNAPSHOT: ("fixture", width, height, (0, 0, [])),
                "video_info.details": {"VideoStreams": [{"Width": width, "Height": height}]},
            }
            self.assertEqual(native.evaluate(native.RESOLUTION,{},"fixture",variables=state),port)
        with self.assertRaisesRegex(ValueError,"No video info"):
            native.evaluate(native.RESOLUTION,{},"fixture",variables={})

    def test_shipped_container_header_offsets(self):
        from interchange import native_outputs
        headers = [b"", bytes.fromhex("1a45dfa3"), b"ftyp", b"1234ftyp", b"123ftyp"]
        ports = {"Mkv":[2,1,2,2,2], "WebM":[2,1,2,2,2],
                 "Mov":[2,2,1,2,2], "Mp4":[2,2,2,1,2]}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/"fixture.txt"
            for name, expected in ports.items():
                kind = "video.is_"+name.lower()
                self.assertEqual(native_outputs(kind, {}), 2)
                for header, port in zip(headers, expected):
                    path.write_bytes(header)
                    self.assertEqual(native.evaluate(kind, {}, path), port)

    def test_file_size_ports_and_original_comparison(self):
        import json
        import sqlite3
        import graph
        import runner
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder)/"input"
            work = Path(folder)/"work"
            source.write_bytes(bytes(100))
            for size,port in [(999999,2),(1000000,1),(2000000,1),(2000001,2)]:
                with work.open("wb") as f:
                    f.truncate(size)
                self.assertEqual(native.evaluate(native.FILE_SIZE,{"lower":1,"upper":2},work),port)
            for size,port in [(89,2),(90,1),(100,1),(110,1),(111,2)]:
                work.write_bytes(bytes(size))
                self.assertEqual(native.evaluate(native.SIZE_WITHIN,{"value":{"Value":10,"Percentage":True}},work,source),port)
            definition = {"start":"bounds","nodes":[
                {"id":"bounds","native":native.FILE_SIZE,"model":{"upper":1},"ports":{"1":"delta","2":"error"}},
                {"id":"delta","native":native.SIZE_WITHIN,"model":{"value":{"Value":0}},"ports":{"1":None,"2":"error"}},
                {"id":"error","fail":"Wrong size branch","next":None}]}
            graph.validate(definition,[])
            con=sqlite3.connect(":memory:")
            self.addCleanup(con.close)
            con.execute("CREATE TABLE flows(id,name,steps)")
            con.execute("INSERT INTO flows VALUES(1,'Check sizes',?)",(json.dumps(definition),))
            _,encoded=graph.snapshot(con,1)
            visited=[]
            messages=[]
            runner.run_with_outcome(json.loads(encoded),"test.bin",folder,"test.bin",
                                    lambda key,label:visited.append(key),on_log=lambda key,text:messages.append(text))
            self.assertEqual(len(messages),7)
            self.assertEqual(messages[3],"Info: Size is within bounds")
            self.assertIn("within allowed 0 B (0 MB)",messages[-1])
            self.assertEqual(visited,["bounds","delta"])
            self.assertEqual((Path(folder)/"output").read_bytes(),source.read_bytes())
            source.write_bytes(b"")
            with self.assertRaisesRegex(ValueError,"Original file"):
                native.evaluate(native.SIZE_WITHIN,{"value":{"Value":0}},work,source)

    def test_size_per_hour_uses_decimal_megabytes(self):
        with tempfile.TemporaryDirectory() as temp:
            out=Path(temp)/"hour.mkv"
            with out.open("wb") as file:
                file.truncate(1_020_000)
            source = {"video_info.details": {"VideoStreams": [{"Duration": "01:00:00"}]}}
            with patch.object(native,"media_info",return_value=source):
                self.assertEqual(native.evaluate(native.SIZE_PER_HOUR,{"megabytes_per_hour":1},out),2)
                with out.open("r+b") as file:
                    file.truncate(1_000_000)
                self.assertEqual(native.evaluate(native.SIZE_PER_HOUR,{"megabytes_per_hour":1},out),1)
        self.assertEqual(native.stream_duration({"tags":{"DURATION-eng":"00:00:59.125"}},96),59.125)

    def test_size_per_hour_uses_cached_longest_video_and_accepts_zero_limit(self):
        with tempfile.TemporaryDirectory() as temp:
            asset = Path(temp) / "sized.mkv"
            asset.touch()
            metadata = {
                native.VIDEO_SNAPSHOT: (str(asset), 160, 120, (0,0,[])),
                "video_info.details": {"VideoStreams": [{"Duration": "01:00:00"}, {"Duration": "02:00:00"}]},
                "video.duration":3600,
                "file.size":1700000,
            }
            with patch.object(native,"media_info") as probe:
                self.assertEqual(native.evaluate(native.SIZE_PER_HOUR,{"megabytes_per_hour":1},
                                                 asset,variables=metadata),1)
                messages=[]
                self.assertEqual(native.evaluate(native.SIZE_PER_HOUR,{},asset,
                                                 variables=metadata,log=messages.append),2)
                self.assertEqual(messages[-1],"Info: File size exceeds the allowed limit: 1.7MB > 0MB")
                probe.assert_not_called()
            metadata["video_info.details"]["VideoStreams"] = [{"Duration": "00:00:00"}]
            self.assertEqual(native.evaluate(native.SIZE_PER_HOUR,{"megabytes_per_hour":1},
                                             asset,variables=metadata),2)
            with self.assertRaisesRegex(ValueError,"Failed to retrieve video info"):
                native.evaluate(native.SIZE_PER_HOUR,{},asset,variables={})

    def test_refresh_preserves_original_duration_and_publishes_the_first_stream(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "replacement.mkv"
            variables = {
                native.VIDEO_SNAPSHOT: ("previous.mkv", 128, 96, (0, 0, [])),
                "video_info.original_duration": native.VideoTimeSpan(4),
                "file.size": 1700000,
            }
            refreshed = {
                native.VIDEO_SNAPSHOT: (str(path), 160, 120, (0, 0, [])),
                native.FIRST_VIDEO_DURATION: 3600,
                "video_info.details": {"VideoStreams": [{"Duration": "01:00:00"}, {"Duration": "02:00:00"}]},
                "video.video.codec": "mpeg4",
                "video.width": 160,
                "video.height": 120,
                "video.duration": 7200,
            }
            messages = []
            with patch.object(native, "media_info", return_value=refreshed) as probe:
                for _ in range(2):
                    self.assertEqual(native.evaluate(native.SIZE_PER_HOUR, {"megabytes_per_hour": 1}, path,
                                                     variables=variables, log=messages.append), 1)
            probe.assert_called_once_with(path, variables=variables, log=messages.append)
            self.assertEqual(variables["video_info.original_duration"], "00:00:04")
            self.assertEqual(variables["video.duration"], 3600)
            self.assertEqual(variables["video_info.duration"], 3600)
            self.assertEqual(sum("File changed, refreshing video information" in line for line in messages), 1)

    def test_original_size_ports_and_host(self):
        with tempfile.TemporaryDirectory() as temp:
            original, current = Path(temp)/"original", Path(temp)/"work"
            original.write_bytes(b"abc")
            for payload, port in [(b"a",1),(b"xyz",2),(b"abcd",3)]:
                current.write_bytes(payload)
                self.assertEqual(native.evaluate(native.COMPARE_SIZE,{},current,original),port)
        self.assertFalse(native.supports(native.COMPARE_SIZE,{"Unknown":False}))
        self.assertFalse(native.supports(native.SIZE_PER_HOUR,{"megabytes_per_hour":True}))
        with patch.dict(os.environ,{"DOTNET_RUNNING_IN_CONTAINER":"true"}):
            self.assertEqual(native.evaluate(native.IS_DOCKER,{},None),1)
        with patch.object(native, "in_docker", return_value=False):
            self.assertEqual(native.evaluate(native.IS_DOCKER,{},None),2)

    def test_graph_publishes_video_mime_from_working_name(self):
        import graph
        from file_properties import ACCESS
        from unittest.mock import Mock

        def run(kind, name, store):
            node = {"id":"video", "native":kind, "model":{}, "ports":{"1":None, "2":None}}
            path = Path("/scratch/input")
            variables = {graph._LOG:None, ACCESS:store}
            operation = graph._run_native(node, name, path, path, name, None, variables,
                                          None, None, None)
            with self.assertRaises(StopIteration) as result:
                next(operation)
            return result.exception.value

        with patch.object(native, "evaluate", return_value=1):
            for name, mime in [("sample.M4V","video/x-m4v"), (".mkv","video/x-matroska"),
                               ("sample.custom","video/custom")]:
                store = Mock()
                self.assertEqual(run(native.VIDEO_FILE, name, store), 1)
                store.assert_called_once_with("set-output-mime", None, mime)
            for name in ("sample","sample."):
                store = Mock()
                self.assertEqual(run(native.READ_INFO, name, store), 2)
                with self.assertRaisesRegex(ValueError, "Failed processing VideoFile"):
                    run(native.VIDEO_FILE, name, store)
                store.assert_not_called()

    @unittest.skipUnless(shutil.which("ffprobe") and shutil.which("ffmpeg"), "Requires FFmpeg")
    def test_audio_stream_bitrate_and_undefined_language(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "two-audio.mp4"
            subprocess.run(["ffmpeg","-nostdin","-v","error","-f","lavfi","-i","color=s=160x120:d=1",
                            "-f","lavfi","-i","sine=d=1","-map","0:v","-map","1:a","-map","1:a",
                            "-c:v","mpeg4","-c:a","aac","-metadata:s:a:0","language=und",
                            "-metadata:s:a:1","language=eng",str(path)],check=True)
            info = native.media_info(path)
            metadata, _ = info[native.STREAM_METADATA]
            self.assertNotIn("Audio Language",metadata)
            self.assertEqual(metadata["Audio 2 Language"],"eng")
            self.assertEqual(info["video.audio.languages"],"eng")
            self.assertEqual(metadata["Audio Bitrate"],metadata["Audio 2 Bitrate"])
            self.assertGreater(metadata["Audio Bitrate"],0)
            self.assertEqual(metadata["Audio Bitrate"] % 1000,0)
            from native_builder import start
            self.assertEqual([track["duration"] for track in start(path,path.name)["audio_order"]],[0,0])
            remux = path.with_suffix(".mkv")
            subprocess.run(["ffmpeg","-nostdin","-v","error","-i",str(path),"-map","0","-c","copy",
                            str(remux)],check=True)
            self.assertTrue(all(track["duration"] > 0 for track in start(remux,remux.name)["audio_order"]))


    def test_video_reader_uses_worker_ffmpeg_and_preserves_corrupt_container_error(self):
        variables = {}
        report = (
            b"Input #0, mov,mp4, from 'example.mp4':\n"
            b"  Duration: 00:00:02.40, start: 0.0, bitrate: 450 kb/s\n"
            b"  Stream #0:0[0x1](und): Video: mpeg4 (Simple Profile) (mp4v / 0x0000), "
            b"yuv420p, 160x120, 12 fps\n"
        )
        with patch("native_optimize.encoder_executable", return_value="/tools/worker ffmpeg"), \
             patch.object(Path, "is_file", return_value=True), \
             patch.object(native.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, report)) as run:
            model = {"probe_size":17,"analyze_duration":9}
            self.assertEqual(native.evaluate(native.VIDEO_FILE,model,"example.mp4",variables=variables),1)
            self.assertEqual(native.evaluate(native.READ_INFO,{},"example.mp4",variables=variables),1)
            self.assertEqual(variables["video.width"],160)
            self.assertEqual(variables["video.duration"],2.4)
            for call in run.call_args_list:
                command = call.args[0]
                self.assertEqual(command[0],"/tools/worker ffmpeg")
                self.assertEqual(command[-6:],["-probesize","17M","-analyzeduration","9000000","-i","example.mp4"])
            run.return_value = subprocess.CompletedProcess([], 1, b"moov atom not found")
            with self.assertRaisesRegex(ValueError, "corrupted or incomplete"):
                native.evaluate(native.VIDEO_FILE,{},"damaged.mp4",variables=variables)
            messages = []
            self.assertEqual(native.evaluate(native.READ_INFO,{},"damaged.mp4",variables=variables,log=messages.append),2)
            self.assertIn("moov atom not found", messages[0])
            self.assertEqual(variables["video.width"],160)

    def test_video_duration_uses_tag_then_printed_container_duration(self):
        output = "  Duration: 00:00:02.35, start: 0.000000"
        for block, expected in [("",2.35), ("      DURATION-eng    : 00:00:01.123456789",1.1234567),
                                ("      DURATION        : 00:00:00.000000000",2.35)]:
            self.assertEqual(native.parsed_video_duration(block,output),expected)
        self.assertIsNone(native.parsed_video_duration("","  Duration: N/A"))

    def test_resolution_variable(self):
        for width, height, expected in [(599,400,"SD"), (600,400,"480p"), (400,700,"480p"),
                                        (701,400,"SD"), (900,400,"900x400"), (400,800,"400x800"),
                                        (400,1220,"720p"), (1980,1080,"1080p"),
                                        (2560,1440,"2560x1440"), (2160,3900,"4K")]:
            with self.subTest(width=width, height=height):
                self.assertEqual(native.resolution_variable(width,height),expected)

    @unittest.skipUnless(shutil.which("ffprobe") and shutil.which("ffmpeg"), "Requires FFmpeg")
    def test_fixture_models_against_real_media(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            media = root / "input"
            subprocess.run([
                "ffmpeg","-nostdin","-v","error","-f","lavfi","-i","color=s=128x96:r=8:d=2",
                "-f","lavfi","-i","sine=d=2","-c:v","mpeg4","-c:a","aac","-metadata:s:a:0","language=eng",
                "-f","matroska",str(media)],check=True)
            values = {}
            self.assertEqual(native.evaluate(native.VIDEO_FILE,{},media,variables=values),1)
            self.assertEqual(values["video.width"],0)
            self.assertEqual(values["video.height"],0)
            self.assertEqual(values["video.audio.language"],"eng")
            self.assertEqual(values["video.video.codec"],"mpeg4")
            self.assertAlmostEqual(values["video.duration"],2,delta=0.1)
            info = values["video_info.details"]
            self.assertEqual(info["FileName"], str(media))
            self.assertEqual(info["VideoStreams"][0]["Duration"], "00:00:02")
            self.assertIsInstance(info["VideoStreams"][0]["Duration"], native.VideoTimeSpan)
            self.assertEqual(info["AudioStreams"][0]["Language"], "eng")
            self.assertEqual(native.evaluate(native.READ_INFO,{},media,variables=values),1)
            self.assertEqual(values["video_info.details"],info)
            import graph
            from file_properties import ACCESS
            traits = []
            def record(action, key, value):
                if action == "set-traits":
                    traits.append(value)
            state = {graph._LOG:None, graph._RUN_IDENTITIES:{}, ACCESS:record}
            for kind in (native.VIDEO_FILE, native.READ_INFO):
                node = {"id":"probe","native":kind,"model":{},"ports":{"1":None,"2":None}}
                run = graph._run_native(node,"sample.mkv",media,media,"sample.mkv",None,state,None,None,None)
                with self.assertRaises(StopIteration) as done:
                    next(run)
                self.assertEqual(done.exception.value,1)
            self.assertEqual(traits, [["MPEG4","AAC","Mono"]]*2)
            identities = state[graph._RUN_IDENTITIES]
            metadata = identities["OriginalMetadata"]
            self.assertEqual(identities["Metadata"],metadata)
            self.assertEqual(metadata["Video Codec"],"mpeg4")
            self.assertEqual(metadata["Audio Language"],"eng")
            self.assertEqual(metadata["Video FramesPerSecond"],8)
            self.assertIsInstance(metadata["Duration"],native.VideoTimeSpan)
            import native_csharp
            if native_csharp.sdk():
                from native_shell import digest
                code = ('Vars["probeDuration"] = Job.OriginalMetadata["Duration"]; '
                        'return Job.Metadata["Video FramesPerSecond"] is float '
                        '&& Vars["video_info.fps"] is float && Vars["video.frames_per_second"] is float '
                        '&& Vars["video_info.audio.channels"] is float && Vars["video.duration"] is double '
                        '&& Vars["video_info.width"] is int && Vars["video_info.original_duration"] is TimeSpan '
                        '&& Vars["probeDuration"] is TimeSpan ? 1 : 2;')
                with patch.dict(os.environ,HELLFILES_TRUSTED_SHELL_DIR=temp):
                    (root/(digest(code)+".cs")).write_text(code)
                    self.assertEqual(native_csharp.execute({"code":code,"outputs":2},state,temp,
                                                           lambda _:None,identities=identities),1)
                    self.assertIsInstance(state["probeDuration"],native.VideoTimeSpan)
            silent = root / "silent.mkv"
            subprocess.run(["ffmpeg","-nostdin","-v","error","-i",str(media),"-map","0:v",
                            "-c","copy",str(silent)],check=True)
            fresh = {}
            native.evaluate(native.VIDEO_FILE,{},silent,variables=fresh)
            self.assertFalse(any(isinstance(k,str) and ".Audio." in k for k in fresh))
            audio_variables = {k:v for k,v in values.items() if isinstance(k,str) and ".Audio." in k}
            native.evaluate(native.READ_INFO,{},silent,variables=values)
            self.assertEqual(audio_variables,{k:values[k] for k in audio_variables})
            self.assertNotIn("Audio Codec",values[native.STREAM_METADATA][0])
            # The 1500 setting occurs on TV Show Converter's SizePerHour node.
            self.assertEqual(native.evaluate(native.SIZE_PER_HOUR,{"megabytes_per_hour":1500},media),1)
            self.assertEqual(native.evaluate(native.SIZE_PER_HOUR,{"megabytes_per_hour":1},media),2)
            text=root/"notes.txt"
            text.write_text("unrelated input")
            self.assertEqual(native.evaluate(native.READ_INFO,{},text),2)
            with self.assertRaisesRegex(ValueError,"video stream"):
                native.evaluate(native.VIDEO_FILE,{},text)
            img=root/"still.png"
            subprocess.run(["ffmpeg","-nostdin","-v","error","-f","lavfi","-i","color=s=32x32",
                            "-frames:v","1",str(img)],check=True)
            self.assertEqual(native.evaluate(native.READ_INFO,{},img,variables=values),1)
            self.assertEqual(values["video_info.details"]["VideoStreams"][0]["Codec"],"png")
