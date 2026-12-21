import json
from copy import deepcopy
from pathlib import Path
import shutil
import subprocess
import tempfile
import sys
import unittest
from unittest.mock import patch

import native_builder as b


def ffmpeg(*args):
    subprocess.run(["ffmpeg","-hide_banner","-nostdin","-v","error","-y",*args],check=True)


def info(path):
    return json.loads(subprocess.check_output(["ffprobe","-v","error","-show_streams","-show_format",
                                               "-of","json",str(path)]))


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"),"Requires FFmpeg")
class BuilderTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        self.src=self.root/"original"
        self.name="episode.mkv"
        self.state={}
        srt=self.root/"test.srt"
        srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nfixture\n")
        ffmpeg("-f","lavfi","-i","color=c=green:s=64x48:r=4:d=2","-f","lavfi","-i","sine=d=2",
               "-i",str(srt),"-map","0:v","-map","1:a","-map","2:s","-map","2:s",
               "-c:v","mpeg4","-c:a","pcm_s16le","-c:s","srt","-metadata:s:s:0","language=eng",
               "-metadata:s:s:1","language=spa","-f","matroska",str(self.src))

    def step(self,kind,model=None):
        return b.prepare(kind,model or {},self.src,self.name,self.state)

    def test_live_stats_estimate_time_when_ffmpeg_omits_the_timestamp(self):
        missing = b"frame=   30 fps=6.0 q=-1.0 size=  32KiB time=N/A bitrate=N/A speed=N/A"
        self.assertEqual(b.ffmpeg_status(missing,4), (5.0, {"FPS":"6.0","Speed":"1.50x"}))
        known = missing.replace(b"time=N/A", b"time=00:00:01.25").replace(b"bitrate=N/A", b"bitrate= 90.0kbits/s")
        self.assertEqual(b.ffmpeg_status(known,4), (1.25, {"FPS":"6.0","Speed":"1.50x","Bitrate":"90.0kbits"}))
        self.assertEqual(b.ffmpeg_status(missing.replace(b"fps=6.0",b"fps=0.0"),None), (None, {"FPS":"0.0"}))
        self.assertEqual(b.ffmpeg_status(b"non-stat output with time=00:00:07.00",4), (None, {}))

    def test_new_command_renders_a_cpu_filter_with_source_tracks_preserved(self):
        self.state["UseFFmpegCommand"] = "TrUe"
        self.step(b.START)
        self.step(b.VIDEO_ENCODE, {"encoder":"CPU","codec":"h264","speed":"ultrafast"})
        self.step(b.CUSTOM_VIDEO_FILTER, {"filter":"scale=32:24"})
        _, operation = self.step(b.EXECUTOR, {"hardware_decoding":"auto","refresh_metadata":False})
        destination = self.root / "filtered.mkv"
        command, *_ = operation.command(self.src, destination, None, None)
        self.assertNotIn("-hwaccel", command)
        self.assertIn("scale=32:24", command)
        operation.run(self.src, destination, self.name)
        streams = info(destination)["streams"]
        self.assertEqual([(s["codec_type"],s["codec_name"]) for s in streams],
                         [("video","h264"),("audio","pcm_s16le"),("subtitle","subrip"),("subtitle","subrip")])
        self.assertEqual((streams[0]["width"],streams[0]["height"]), (32,24))

    def test_legacy_executor_decoding_uses_the_selected_encoder(self):
        cpu = {"encoder":"CPU", "codec":"h264"}
        toolbox = {"encoder":"Mac Video Toolbox", "codec":"h264"}
        cases = (
            (b.VIDEO_ENCODE, cpu, False, True, "", False),
            (b.VIDEO_ENCODE, cpu, False, "auto", "", False),
            (b.VIDEO_ENCODE, toolbox, True, True, "", False),
            (b.VIDEO_ENCODE, toolbox, 1, "auto", "", False),
            (b.VIDEO_ENCODE, toolbox, "1", "auto", "", False),
            (b.VIDEO_ENCODE, toolbox, "true", "auto", "", True),
            (b.VIDEO_ENCODE, toolbox, False, "auto", "1", False),
            (b.MANUAL_VIDEO, {"parameters":"h264_videotoolbox"}, True, "auto", "", True),
        )
        for kind, model, override, decoding, environment, expected in cases:
            with self.subTest(kind=kind, model=model, override=override, decoding=decoding, environment=environment):
                self.state = {"HW_OFF": override}
                with patch.object(b.sys, "platform", "darwin"), patch.dict("os.environ", HW_OFF=environment):
                    self.step(b.START)
                    self.step(kind, model)
                    _, operation = self.step(b.EXECUTOR, {"hardware_decoding":decoding})
                    command, *_ = operation.command(self.src, self.root / "encoded.mkv", None, None)
                self.assertEqual("-hwaccel" in command, expected)

    def test_track_flag_catalog_defaults_and_legacy_nulls_leave_dispositions(self):
        from flow_editor_catalog import packaged

        defaults = next(row["model"] for row in packaged()["plugins"] if row["uid"] == b.TRACK_FLAGS)
        self.assertIsNone(defaults["stream_type"])
        flags = ("default","forced","hearing_impaired")
        self.assertEqual([defaults[key] for key in flags], [None] * 3)
        self.step(b.START)
        for model in (defaults, {"stream_type": "Subtitle", **dict.fromkeys(flags, "Leave")}):
            self.assertEqual(self.step(b.TRACK_FLAGS,model),(2,None))
            self.assertFalse(self.state[b.STATE]["dirty"])
        self.assertEqual(self.step(b.TRACK_FLAGS,{"forced":"Set"}),(1,None))
        self.assertTrue(self.state[b.STATE]["dirty"])
        model = self.state["FfmpegBuilderModel"]
        self.assertFalse(model["force_encode"])
        self.assertTrue(all(track["IsForced"] and track["ForcedChange"] for track in model["SubtitleStreams"]))
        self.assertTrue(all(not track["Forced"] for track in model["VideoInfo"]["SubtitleStreams"]))

    def test_prores_catalog_defaults_compile_and_force_encoding(self):
        from flow_editor_catalog import packaged

        model = next(row["model"] for row in packaged()["plugins"] if row["uid"] == b.PRORES)
        self.assertEqual(model, {"encoder": 4, "profile": 3, "pixel_format": "yuva444p10le", "quality": 9})
        for encoder, expected in ((4, "4"), (0, "0"), (4.5, "4.5"), ("prores_ks", "prores_ks")):
            with self.subTest(encoder=encoder):
                self.step(b.START)
                self.assertEqual(self.step(b.PRORES, {**model, "encoder": encoder}), (1, None))
                plan = self.state[b.STATE]
                self.assertTrue(plan["force_encode"])
                self.assertEqual(plan["streams"][0]["opts"],
                                 {"c": expected, "profile": "3", "qscale": "9", "vendor": "apl0",
                                  "pix_fmt": "yuva444p10le"})
        self.step(b.START)
        self.assertEqual(self.step(b.PRORES, {"encoder": None, "profile": 0, "pixel_format": None, "quality": 0}), (1, None))
        self.assertEqual(self.state[b.STATE]["streams"][0]["opts"],
                         {"c": "prores", "profile": "0", "qscale": "0", "vendor": "apl0"})

    def test_command_probe_limits_follow_the_video_input_and_expand_for_incomplete_audio(self):
        from native_media import VIDEO_FILE, VIDEO_PROBE_LIMITS, evaluate

        self.state["UseFFmpegCommand"] = True
        self.assertEqual(evaluate(VIDEO_FILE,{"probe_size":7,"analyze_duration":12},self.src,variables=self.state),1)
        self.assertEqual(self.state[VIDEO_PROBE_LIMITS],(7,12_000_000))
        self.step(b.START)
        self.step(b.VIDEO_ENCODE,{"codec":"h264","encoder":"CPU","speed":"ultrafast"})
        plan = self.state[b.STATE]
        _, operation = self.step(b.EXECUTOR,{"refresh_metadata":False})
        output = self.root / "probed.mkv"
        arguments, *_ = operation.command(self.src,output,None,None)
        self.assertEqual(arguments[arguments.index("-probesize")+1],"7M")
        self.assertEqual(arguments[arguments.index("-analyzeduration")+1],"12000000")
        plan["incomplete_source_audio"] = True
        expanded, *_ = operation.command(self.src,output,None,None)
        self.assertEqual(expanded[expanded.index("-probesize")+1],"100M")
        self.assertEqual(expanded[expanded.index("-analyzeduration")+1],"30000000")
        operation.run(self.src,output,self.name)
        self.assertEqual([s["codec_type"] for s in info(output)["streams"]],["video","audio","subtitle","subtitle"])

    def test_new_command_uses_reference_transfer_in_hlg_tone_mapping(self):
        from native_builder_hardware import plan_video

        self.step(b.START)
        video = self.state[b.STATE]["streams"][0]
        video.update(hdr=True, transfer="arib-std-b67", color_space="bt2020nc",
                     color_primaries="bt2020", color_range="tv", pix="yuv420p10le")
        self.assertEqual(self.step(b.HDR_TO_SDR), (1, None))
        self.step(b.VIDEO_ENCODE, {"encoder":"CPU","codec":"h264"})
        _, placement = plan_video([video],1,None,False,frozenset())
        tags, tone_map = placement[id(video)]["filters"]
        self.assertIn("color_trc=arib-std-b67", tags)
        self.assertIn("transferin=smpte2084", tone_map)
        self.assertIn("transferin=arib-std-b67", video["tone_map"])

    def test_new_command_rebuilds_qsv_upload_after_a_decode_format_error(self):
        self.state["UseFFmpegCommand"] = True
        self.step(b.START)
        self.state[b.STATE]["streams"][0]["source_codec"] = "hevc"
        self.step(b.GPU_SELECTOR, {"index":2})
        self.step(b.VIDEO_ENCODE, {"codec":"h265","encoder":"Intel QSV"})
        self.step(b.CUSTOM_VIDEO_FILTER, {"filter":"scale_qsv=w=32:h=24","hardware_filter":True})
        _, operation = self.step(b.EXECUTOR, {"hardware_decoding":"auto","refresh_metadata":False})
        failure = subprocess.CompletedProcess([],1,b"",b"Impossible to convert between the formats; Error reinitializing filters")
        success = subprocess.CompletedProcess([],0,b"",b"")
        with patch.object(b.sys,"platform","win32"), patch("native_builder.ffmpeg_with_progress",side_effect=(failure,success)) as encode:
            operation.run(self.src, self.root / "filtered.mkv", self.name)
        self.assertEqual(encode.call_count, 2)
        first, second = (call.args[0] for call in encode.call_args_list)
        self.assertEqual(first[first.index("-hwaccel")+1], "qsv")
        self.assertNotIn("-hwaccel", second)
        self.assertIn("qsv=gpu:1", first)
        self.assertIn("qsv=gpu:1", second)
        self.assertIn("format=nv12,hwupload=extra_hw_frames=64,scale_qsv=w=32:h=24", second)

    def test_simple_cpu_encode_resolves_omitted_sliders_like_the_shipped_node(self):
        for codec,encoder,crf in (("h264","libx264","25"), ("h265","libx265","30")):
            with self.subTest(codec=codec):
                self.step(b.START)
                self.step(b.SIMPLE,{"codec":codec,"encoder":"CPU"})
                _, operation = self.step(b.EXECUTOR)
                self.assertEqual(operation.plan["streams"][0]["opts"], {"c":encoder,"crf":crf,"preset":"slow"})

    def test_vp9_quality_encoder_dispatch(self):
        cases = [
            ("CPU", True, {}, "libvpx-vp9"),
            ("", False, {}, "libvpx-vp9"),
            ("", True, {}, "vp9_qsv"),
            ("Intel QSV", False, {}, "vp9_qsv"),
            ("Intel QSV", True, {"HW_OFF": True}, "libvpx-vp9"),
        ]
        for encoder, available, variables, expected in cases:
            with self.subTest(encoder=encoder, available=available, variables=variables):
                self.state = dict(variables)
                self.step(b.START)
                with patch.dict("os.environ", HW_OFF=""), patch("native_convert.hardware_available", return_value=available):
                    self.assertEqual(self.step(b.SIMPLE, dict(codec="vp9", encoder=encoder, quality=4, speed=2)), (1, None))
                plan = self.state[b.STATE]
                self.assertTrue(plan["force_encode"])
                video = plan["streams"][0]
                self.assertEqual(video["planned_codec"], "vp9")
                quality_arg = "global_quality" if expected == "vp9_qsv" else "crf"
                self.assertEqual(video["opts"], {"c": expected, quality_arg: "26", "preset": "slow"})

    def test_quality_encoder_probes_in_codec_order_and_explicit_selection_bypasses_probes(self):
        cases = (
            ("darwin","h264",[5,1,3,2,4]),
            ("linux","h265",[11,13,12,14]),
            ("darwin","av1",[21,23,22,24]),
            ("linux","vp9",[13]),
        )
        for platform, family, order in cases:
            with self.subTest(platform=platform, family=family):
                with patch.object(b.sys,"platform",platform), patch.dict("os.environ",HW_OFF=""), patch(
                        "native_convert.hardware_available", return_value=False) as probe:
                    self.assertEqual(b.quality_encoder_device(family,"",{"gpu_index":3},{},None),"cpu")
                self.assertEqual([call.args[0] for call in probe.call_args_list],order)
                self.assertTrue(all(call.kwargs["gpu_index"]==3 for call in probe.call_args_list))

        with patch.dict("os.environ",HW_OFF=""), patch("native_convert.hardware_available") as probe:
            self.assertEqual(b.quality_encoder_device("av1","InTeL QsV",{},{"noqsv":True},None),"qsv")
            self.assertEqual(b.quality_encoder_device("av1","Intel QSV",{},{"HW_OFF":"1"},None),"cpu")
            probe.assert_not_called()

    def test_builder_start_uses_worker_gpu_index_until_selector_overrides(self):
        self.state["gpuIndex"] = " +003 "
        logs = []
        self.assertEqual(b.prepare(b.START,{},self.src,self.name,self.state,log=logs.append),(1,None))
        plan = self.state[b.STATE]
        self.assertEqual(plan["gpu_index"],3)
        self.assertEqual(self.state["FfmpegBuilderModel"]["GpuIndex"],3)
        self.assertIn("GPU index to from variables: 3",logs[0])
        with patch.dict("os.environ",HW_OFF=""), \
             patch("native_convert.hardware_available",return_value=False) as available:
            self.step(b.VIDEO_ENCODE,{"codec":"h264"})
        self.assertTrue(available.call_args_list)
        self.assertTrue(all(call.kwargs["gpu_index"]==3 for call in available.call_args_list))
        self.step(b.GPU_SELECTOR,{"index":1})
        self.assertEqual(plan["gpu_index"],1)
        self.assertEqual(self.state["FfmpegBuilderModel"]["GpuIndex"],1)

    def test_advanced_automatic_encoder_uses_configured_ffmpeg_and_gpu(self):
        with patch.object(b.sys, "platform", "darwin"), patch.dict("os.environ", HW_OFF=""):
            for codec, order in (("h264", [5,1,3]), ("h265", [15,11,13]), ("av1", [21,23,22]), ("vp9", [13])):
                with self.subTest(codec=codec):
                    self.state = {"ffmpeg": sys.executable}
                    self.step(b.START)
                    plan = self.state[b.STATE]
                    plan["gpu_index"] = 2
                    with patch("native_convert.hardware_available", side_effect=lambda probe, *args, **kwargs: probe in (3,13)) as probe, \
                            patch("native_optimize.qsv_quality_option", return_value="global_quality"):
                        self.assertEqual(self.step(b.VIDEO_ENCODE, {"codec":codec}), (1, None))
                    self.assertEqual([call.args[0] for call in probe.call_args_list],order)
                    self.assertTrue(all(call.kwargs==dict(ffmpeg=sys.executable,gpu_index=2) for call in probe.call_args_list))
                    expected = {"h264":"h264_qsv", "h265":"hevc_qsv", "av1":"libsvtav1", "vp9":"vp9_qsv"}[codec]
                    self.assertEqual(plan["streams"][0]["opts"]["c"], expected)

    def test_advanced_qsv_quality_probe_and_av1_failure(self):
        cases = (("h264", "h264_qsv", "q"), ("h265 10BIT", "hevc_qsv", "q"),
                 ("av1 10BIT", "av1_qsv", None), ("vp9", "vp9_qsv", "global_quality"))
        for codec, encoder, option in cases:
            with self.subTest(codec=codec):
                self.state = {"FFmpeg": sys.executable}
                self.step(b.START)
                plan = self.state[b.STATE]
                plan["gpu_index"] = 3
                model = {"codec":codec,"encoder":"Intel QSV","quality":27}
                with patch.dict("os.environ", HW_OFF=""), patch("native_convert.hardware_available") as available, \
                        patch("native_optimize.qsv_quality_option", return_value="q") as probe:
                    self.assertEqual(self.step(b.VIDEO_ENCODE, model), (1, None))
                available.assert_not_called()
                if codec == "vp9":
                    probe.assert_not_called()
                else:
                    probe.assert_called_once_with(sys.executable, encoder, 3)
                opts = plan["streams"][0]["opts"]
                if option:
                    self.assertEqual(opts["c"], encoder)
                    self.assertEqual(opts[option], "27")
                else:
                    self.assertEqual(opts["pix_fmt"], "yuv420p10le")
                    _, operation = self.step(b.EXECUTOR)
                    with self.assertRaisesRegex(ValueError, "AV1 Intel QSV fallback did not select an encoder"):
                        operation.run(self.src, self.root / "rejected.mkv", self.name)
                    self.assertFalse((self.root / "rejected.mkv").exists())

    def test_simple_av1_defaults_to_source_depth_and_accepts_an_explicit_ten_bit_profile(self):
        for codec, pixel, target in (("av1","yuv420p",None),("av1","yuv420p10le","yuv420p10le"),
                                      ("av1 10BIT","yuv420p","yuv420p10le")):
            with self.subTest(codec=codec, pixel=pixel):
                self.step(b.START)
                plan=self.state[b.STATE]
                track=plan["streams"][0]
                track["pix"]=pixel
                model=dict(codec=codec,encoder="CPU",quality=5,speed=3)
                self.assertEqual(self.step(b.SIMPLE,model),(1,None))
                self.assertEqual(track["opts"].get("pix_fmt"),target)
                self.assertEqual(track["opts"]["c"],"libsvtav1")
                self.assertTrue(plan["force_encode"])

    def test_simple_encoder_consumes_case_insensitive_setters_once(self):
        self.state.update(setvideocodec="vp9", SetVideoCodec="av1", SetVideoEncoder="cpu",
                          SETVIDEOQUALITY="8.9", SetVideoSpeed="4+", Unrelated="keep")
        self.state[None] = "reserved"
        self.step(b.START)
        with patch("native_convert.hardware_available", return_value=True) as available:
            result = self.step(b.SIMPLE,{"codec":"h264","encoder":"CPU","quality":5,"speed":3})
        self.assertEqual(result,(1,None))
        available.assert_not_called()
        track = self.state[b.STATE]["streams"][0]
        self.assertEqual(track["opts"],{"c":"libvpx-vp9","crf":"20","preset":"fast"})
        self.assertNotIn("setvideocodec",self.state)
        self.assertNotIn("SetVideoEncoder",self.state)
        self.assertNotIn("SETVIDEOQUALITY",self.state)
        self.assertNotIn("SetVideoSpeed",self.state)
        self.assertEqual(self.state["SetVideoCodec"],"av1")
        self.assertEqual(self.state["Unrelated"],"keep")
        self.assertEqual(self.state[None],"reserved")

        self.state.update(SetVideoQuality=True, SetVideoSpeed=6)
        self.assertEqual(self.step(b.SIMPLE,{"codec":"h264","encoder":"CPU","quality":5,"speed":3}),(1,None))
        self.assertEqual(track["opts"],{"c":"libsvtav1","crf":"5","preset":"6"})
        self.assertNotIn("SetVideoCodec",self.state)
        self.assertNotIn("SetVideoQuality",self.state)
        self.assertNotIn("SetVideoSpeed",self.state)

        self.state["SetVideoCodec"] = "VP9"
        self.assertEqual(self.step(b.SIMPLE,{"codec":"h264","encoder":"CPU"}),(2,None))
        self.assertEqual(track["opts"],{})
        self.assertNotIn("SetVideoCodec",self.state)

    def test_pre_execute_uses_replaced_arguments_and_the_flow_cache(self):
        from agent_workflow_services import script_cache
        from file_properties import ACCESS

        key = self.root.name
        self.state["HookKey"] = key
        self.state[ACCESS] = lambda action, _, message: script_cache(message) if action == "script-cache" else None
        cases = (
            ("in-place", """
              const index=FFmpeg.Args.indexOf('title=after');
              if (index<0 || FFmpeg.Args.Count!==FFmpeg.Args.length) return -1;
              FFmpeg.Args.AddRange(['temporary-a','temporary-b']);
              FFmpeg.Args.RemoveAt(FFmpeg.Args.IndexOf('temporary-a'));
              if (!FFmpeg.Args.Remove('temporary-b') || FFmpeg.Args.Contains('temporary-a')) return -1;
              FFmpeg.Args[index]='title=edited';
              vars.set("HookSeen", job.working_file_name);
              CacheStore.SetJson(vars.get("HookKey"),'saved');
            """, "edited", 1),
            ("replacement", "FFmpeg.Args=Array.from(FFmpeg.Args,a=>a==='title=after'?'title=new':a); return 0;", "new", 0),
            ("fallback", "FFmpeg.Args=[];", "after", 1),
            ("negative", "log.info('before failure'); return -1;", None, -1),
            ("exception", "log.info('before failure'); throw Error('hook fixture');", None, -1),
        )
        for name, code, title, exit_code in cases:
            with self.subTest(name=name):
                self.step(b.START)
                self.step(b.CUSTOM_PARAMETERS, {"parameters": "-metadata title=before", "force_encode": True})
                self.step(b.REPLACE_PARAMETERS, {"replacements": [{"Key": "title=before", "Value": "title=after"}]})
                self.step(b.PRE_EXECUTE, {"code": code})
                _, operation = self.step(b.EXECUTOR, {"refresh_metadata": False})
                messages = []
                operation.log = messages.append
                output = self.root / (name + ".mkv")
                if title is None:
                    with self.assertRaisesRegex(ValueError, "negative exit code|hook fixture"):
                        operation.run(self.src, output, self.name)
                    self.assertFalse(output.exists())
                    self.assertIn("Info: before failure", messages)
                else:
                    operation.run(self.src, output, self.name)
                    self.assertEqual(info(output)["format"]["tags"]["title"], title)
                self.assertIn(f"PreExecute Exit Code: {exit_code}", messages)
                self.assertEqual("Pre-Executor updated FFmpeg Arguments!" in messages, name == "replacement")
        self.assertEqual(self.state["HookSeen"], self.src.name)
        self.assertEqual(script_cache({"operation": "get", "key": key}), "saved")

    def test_bitrate_encoder_consumes_overrides_and_changes_only_the_primary_video(self):
        from copy import deepcopy
        self.step(b.START)
        plan = self.state[b.STATE]
        primary = plan["streams"][0]
        other = deepcopy(primary)
        plan["streams"].append(other)
        for codec,encoder in (("av1","libsvtav1"),("vp9","libvpx-vp9"),("hevc","libx265")):
            with self.subTest(codec=codec):
                self.state.update(setvideocodec=codec,SetVideoEncoder="CPU",SETVIDEOBITRATE="640.9")
                self.step(b.VIDEO,{"codec":"h264","encoder":"","bitrate":1000})
                self.assertEqual(primary["opts"]["c"],encoder)
                self.assertTrue(self.state["FfmpegBuilderModel"]["VideoStreams"][0]["ForcedChange"])
                self.assertEqual(primary["opts"]["b"],"640k")
                if codec!="av1":
                    self.assertEqual(primary["opts"]["maxrate"],"640k")
                    self.assertEqual(primary["opts"]["bufsize"],"1280k")
                self.assertFalse(other["opts"])
                self.assertFalse(any(k in self.state for k in ("setvideocodec","SetVideoEncoder","SETVIDEOBITRATE")))

    def test_track_remover_indexes_remaining_subtitles_and_ignores_attachments(self):
        attachment = self.root / "notes.txt"
        attachment.write_text("attachment fixture")
        source = self.root / "attached.mkv"
        ffmpeg("-i", str(self.src), "-map", "0", "-c", "copy", "-attach", str(attachment),
               "-metadata:s:t", "mimetype=text/plain", str(source))
        self.src = source
        self.step(b.START)
        self.assertEqual(self.step(b.TRACK_REMOVER, {"stream_type": "attachment"})[0], 2)
        first = {"stream_type": "Subtitle", "custom_track_selection": True,
                 "track_selection_options": [{"Key": "index", "Value": "0"}]}
        self.assertEqual([self.step(b.TRACK_REMOVER, first)[0] for _ in range(3)], [1, 1, 2])
        _, operation = self.step(b.EXECUTOR, {"refresh_metadata": False})
        output = self.root / "remaining.mkv"
        operation.run(source, output, self.name)
        self.assertEqual([s["codec_type"] for s in info(output)["streams"]],
                         ["video", "audio", "attachment"])

    def test_channel_sorter_uses_parsed_layout_for_quad(self):
        source = self.root / "layouts.mkv"
        ffmpeg("-i",str(self.src),"-f","lavfi","-i","anullsrc=cl=5.1","-f","lavfi","-i","anullsrc=cl=quad",
               "-map","0:v","-map","1:a","-map","2:a","-t","1","-c:v","copy","-c:a","flac",str(source))
        self.src = source
        self.step(b.START)
        self.assertEqual(self.step(b.TRACK_SORTER,{"stream_type":"Audio","sorters":[{"Key":"Channels","Value":"<1"}]}),(1,None))
        _, operation = self.step(b.EXECUTOR,{"refresh_metadata":False})
        dest = self.root / "sorted.mkv"
        operation.run(source,dest,self.name)
        counts = [s["channels"] for s in info(dest)["streams"] if s["codec_type"] == "audio"]
        self.assertEqual(counts,[4,6])

    def test_localized_stream_bitrates(self):
        source = self.root / "localized.mkv"
        ffmpeg("-i",str(self.src),"-map","0:v","-map","0:a","-c:v","copy","-c:a","aac",
               "-metadata:s:v","BPS-eng=123456","-metadata:s:a","BPS-eng=65432",str(source))
        tracks = b.start(source,source.name)["streams"]
        self.assertEqual([(s["bitrate"],s["source_bitrate"]) for s in tracks],
                         [(123456,123456),(65432,65432)])

    def test_clear_default_preserves_original_forced_disposition_after_flag_edit(self):
        source = self.root / "forced.mkv"
        ffmpeg("-i", str(self.src), "-map", "0", "-c", "copy",
               "-disposition:s:0", "default+forced", "-disposition:s:1", "0", str(source))
        self.src = source
        self.step(b.START)
        self.step(b.TRACK_FLAGS, {"stream_type": "Subtitle", "forced": "Clear"})
        self.assertEqual(self.step(b.CLEAR_DEFAULT, {"leave_forced": True})[0], 2)
        _, operation = self.step(b.EXECUTOR, {"refresh_metadata": False})
        output = self.root / "cleared.mkv"
        operation.run(source, output, self.name)
        flags = [s["disposition"] for s in info(output)["streams"] if s["codec_type"] == "subtitle"]
        self.assertEqual([(f["default"], f["forced"]) for f in flags], [(1, 0), (0, 0)])

    def test_audio_reset_retry_targets_the_second_source_audio_track(self):
        encoders = subprocess.check_output(["ffmpeg", "-hide_banner", "-encoders"], stderr=subprocess.DEVNULL)
        if b" dca " not in encoders:
            self.skipTest("Requires the DTS encoder")
        source = self.root / "dual-audio.mkv"
        ffmpeg("-i", str(self.src), "-map", "0:v", "-map", "0:a", "-map", "0:a", "-c", "copy",
               "-c:a:1", "dca", "-strict", "-2", "-ar:a:1", "48000", str(source))
        self.src = source
        self.step(b.START)
        self.step(b.AUDIO, {"codec": "flac", "custom_track_selection": True,
                            "track_selection_options": [{"Key": "codec", "Value": "dts"}]})
        _, operation = self.step(b.EXECUTOR, {"refresh_metadata": False})
        output = self.root / "recovered.mkv"
        real_run = subprocess.run
        attempts = []

        def simulate_audio_reset(command, **kwargs):
            if command[-1] == str(output):
                attempts.append(command)
                if len(attempts) == 1:
                    diagnostic = b"Reconfiguring filter graph because audio parameters changed\nError submitting audio frame to the encoder"
                    return subprocess.CompletedProcess(command, 1, stderr=diagnostic)
            return real_run(command, **kwargs)

        with patch.object(b.subprocess, "run", side_effect=simulate_audio_reset):
            operation.run(source, output, self.name)
        self.assertEqual(len(attempts), 2)
        self.assertIn("-core_only:a:1", attempts[1])
        self.assertNotIn("-core_only:a:0", attempts[1])
        audio = [s["codec_name"] for s in info(output)["streams"] if s["codec_type"] == "audio"]
        self.assertEqual(audio, ["pcm_s16le", "flac"])

    def test_new_command_audio_retry_reapplies_pre_execute_on_the_configured_encoder(self):
        import native_javascript

        executable = shutil.which("ffmpeg")
        self.state.update(UseFFmpegCommand=True, FFmpeg=executable)
        self.step(b.START)
        self.step(b.ADJUST_VOLUME, {"volume_percent":50})
        self.step(b.PRE_EXECUTE, {"code":"return 0;"})
        _, operation = self.step(b.EXECUTOR, {"refresh_metadata":False})
        output = self.root / "recovered-new.mkv"
        execute = b.ffmpeg_with_progress
        observed = []
        run = subprocess.run

        def fail_first(command, **kwargs):
            observed.append(command)
            if len(observed) == 1:
                return subprocess.CompletedProcess(command, 1, stderr=(
                    b"Reconfiguring filter graph because audio parameters changed\nNaN"))
            return execute(command, **kwargs)

        def inspect_help(command, **kwargs):
            if command[-2:] == ["-h", "long"]:
                self.assertEqual(command[0],executable)
                return subprocess.CompletedProcess(command,0,stdout=b"-drop_changed[:<stream_spec>] flag",stderr=b"")
            return run(command, **kwargs)

        def pre_execute(*args, ffmpeg_args):
            return dict(value=0, changed=False, ffmpegArgs=ffmpeg_args)

        with patch.object(b, "ffmpeg_with_progress", side_effect=fail_first), \
                patch.object(b.subprocess,"run",side_effect=inspect_help), \
                patch.object(native_javascript, "run_flow_code", side_effect=pre_execute) as hook:
            operation.run(self.src, output, self.name)
        self.assertEqual(len(observed),2)
        self.assertEqual(hook.call_count,2)
        self.assertIn("-drop_changed:a",observed[1][:observed[1].index("-i")])
        self.assertNotIn("-drop_changed:a",observed[0])
        self.assertEqual([s["codec_type"] for s in info(output)["streams"]], ["video","audio","subtitle","subtitle"])

    def test_new_command_audio_retry_retains_the_software_decoder_after_a_gpu_retry(self):
        self.state["UseFFmpegCommand"] = "1"
        self.step(b.START)
        self.state[b.STATE]["streams"][0]["source_codec"] = "hevc"
        self.step(b.GPU_SELECTOR,{"index":2})
        self.step(b.VIDEO_ENCODE,{"codec":"h265","encoder":"Intel QSV"})
        self.step(b.CUSTOM_VIDEO_FILTER,{"filter":"scale_qsv=w=32:h=24","hardware_filter":True})
        self.step(b.ADJUST_VOLUME,{"volume_percent":50})
        _, operation = self.step(b.EXECUTOR,{"refresh_metadata":False})
        failure = subprocess.CompletedProcess([],1,b"",b"Impossible to convert between the formats; Error reinitializing filters")
        audio_failure = subprocess.CompletedProcess([],1,b"",b"Reconfiguring filter graph because audio parameters changed\nNaN")
        success = subprocess.CompletedProcess([],0,b"",b"")
        with patch.object(b.sys,"platform","win32"), \
                patch("native_builder.probe_audio_format_fix",return_value=b.AudioFormatFix(False,True,True)), \
                patch("native_builder.ffmpeg_with_progress",side_effect=(failure,audio_failure,success)) as encode:
            operation.run(self.src,self.root/"retry-chain.mkv",self.name)
        self.assertEqual(encode.call_count,3)
        first, second, third = (call.args[0] for call in encode.call_args_list)
        self.assertIn("-hwaccel",first)
        self.assertNotIn("-hwaccel",second)
        self.assertNotIn("-hwaccel",third)
        self.assertIn("qsv=gpu:1",third)
        self.assertIn("format=nv12,hwupload=extra_hw_frames=64,scale_qsv=w=32:h=24",third)
        self.assertIn("-drop_changed:a",third[:third.index("-i")])

    def test_executor_retries_hardware_frame_failure_once_using_software(self):
        self.step(b.START)
        self.step(b.MANUAL_VIDEO, {"parameters":"h264_videotoolbox"})
        _, operation = self.step(b.EXECUTOR, {"hardware_decoding":True, "refresh_metadata":False})
        output = self.root / "retried.mkv"
        real_run = subprocess.run
        calls = []

        def fail_hardware(command, **kwargs):
            calls.append(command)
            if "-hwaccel" in command:
                return subprocess.CompletedProcess(command, 1, stderr=b"Impossible to convert between the formats\nError reinitializing filters")
            # Supply a portable encoder for the successful software-decoder attempt.
            portable = ["libx264" if value == "h264_videotoolbox" else value for value in command]
            return real_run(portable, **kwargs)

        with patch.object(b.subprocess, "run", side_effect=fail_hardware):
            operation.run(self.src, output, self.name)
        self.assertEqual(len(calls), 2)
        self.assertIn("h264_videotoolbox", calls[1])
        self.assertNotIn("-hwaccel", calls[1])
        self.assertEqual(info(output)["streams"][0]["codec_name"], "h264")

    def test_crop_distinguishes_no_video_from_no_black_bars(self):
        full_frame = self.root / "full-frame.mkv"
        ffmpeg("-f", "lavfi", "-i", "color=white:s=64x64:r=25:d=4", "-c:v", "mpeg4", str(full_frame))
        self.src = full_frame
        self.step(b.START)
        self.assertEqual(self.step(b.CROP), (2, None))
        self.assertFalse(self.state[b.STATE]["dirty"])
        self.assertNotIn("crop", self.state[b.STATE]["streams"][0])
        self.assertEqual(self.step(b.TRIM), (2, None))

        audio = self.root / "audio.mka"
        ffmpeg("-f", "lavfi", "-i", "sine=duration=2", "-c:a", "pcm_s16le", str(audio))
        self.src = audio
        self.step(b.START)
        with self.assertRaisesRegex(ValueError, "No Video streams found"):
            self.step(b.CROP)

    def test_crop_scans_the_default_video_stream(self):
        self.src = self.root / "bars-on-default.mkv"
        ffmpeg("-f", "lavfi", "-i", "testsrc2=s=320x240:r=10:d=12",
               "-f", "lavfi", "-i", "testsrc2=s=320x192:r=10:d=12,pad=320:240:0:24:black",
               "-map", "0:v", "-map", "1:v", "-c:v", "ffv1",
               "-disposition:v:0", "0", "-disposition:v:1", "default", str(self.src))
        for kind in (b.CROP, b.CLUSTER_CROP):
            with self.subTest(kind=kind):
                self.step(b.START)
                self.assertEqual(self.step(kind), (1, None))
                first, second = self.state[b.STATE]["streams"]
                self.assertEqual(first["crop"], "crop=320:192:0:24")
                self.assertNotIn("crop", second)

    def test_deinterlace_uses_the_stream_description(self):
        probe = dict(streams=[dict(index=0, codec_type="video", codec_name="mpeg2video",
                                   width=160, height=120, field_order="tb")],
                     format=dict(duration="2"))
        for field_order, expected in (("top coded first (swapped)", 2), ("progressive", 2),
                                      ("top first", 1), ("bottom first", 1), ("interlaced", 1)):
            with self.subTest(field_order=field_order):
                description = f"  Stream #0:0: Video: mpeg2video, yuv420p({field_order}), 160x120, 10 fps\n"
                result = subprocess.CompletedProcess([], 0, json.dumps(probe).encode(), description.encode())
                with patch.object(b.subprocess, "run", return_value=result):
                    self.step(b.START)
                port, operation = self.step(b.DEINTERLACE, {"mode": 1})
                self.assertEqual((port, operation), (expected, None))
                track, = self.state[b.STATE]["streams"]
                self.assertEqual(track.get("deinterlace"), "yadif=1" if expected == 1 else None)

    def test_builder_script_can_edit_nullable_denoise_strength(self):
        self.step(b.START)
        initial = self.state["FfmpegBuilderModel"]["VideoStreams"][0]
        self.assertIsNone(initial["Denoise"])
        self.assertFalse(initial["HasChange"])
        self.assertEqual(self.step(b.DENOISE, {"strength": 17}), (1, None))
        _, operation = self.step(b.EXECUTOR, {"keep_model": True})
        command, *_ = operation.command(self.src, self.root / "output.mkv", None, None)
        self.assertFalse(any("hqdn3d" in argument for argument in command))
        self.state["UseFFmpegCommand"] = True
        with self.assertRaisesRegex(b.NativeMediaFailure, "Video encoding is needed"):
            operation.command(self.src, self.root / "output.mkv", None, None)
        del self.state["UseFFmpegCommand"]
        for strength in (67, 0, None):
            with self.subTest(strength=strength):
                previous = self.state["FfmpegBuilderModel"]
                revised = deepcopy(previous)
                revised["VideoStreams"][0]["Denoise"] = strength
                self.assertTrue(b.apply_script_model_edits(self.state, previous, revised))
                track = self.state["FfmpegBuilderModel"]["VideoStreams"][0]
                self.assertEqual(track["Denoise"], strength)
                self.assertEqual(track["HasChange"], strength is not None)
        self.assertEqual(self.step(b.EXECUTOR), (2, None))

    def test_only_first_video_codec_removes_second_video_on_unchanged_branch(self):
        source = self.root / "two-videos.mkv"
        ffmpeg("-i", str(self.src), "-map", "0:v", "-map", "0:v", "-map", "0:a",
               "-map", "0:s", "-c", "copy", str(source))
        self.src = source
        for force, port in [(False, 2), (True, 1)]:
            with self.subTest(force=force):
                self.step(b.START)
                model = {"video_codec": "XVID", "video_codec_parameters": "mpeg4",
                         "disable_other_video_streams": True, "force": force}
                self.assertEqual(self.step(b.LEGACY_VIDEO_CODEC, model), (port, None))
                _, operation = self.step(b.EXECUTOR)
                output = self.root / f"only-first-{force}.mkv"
                operation.run(source, output, self.name)
                streams = info(output)["streams"]
                self.assertEqual([s["codec_type"] for s in streams], ["video", "audio", "subtitle", "subtitle"])
                self.assertEqual(streams[0]["codec_name"], "mpeg4")

    def test_video_bitrate_rounds_single_precision_and_uses_container_fallback(self):
        self.step(b.START)
        plan = self.state[b.STATE]
        video = plan["streams"][0]
        for source, percent, expected in [(50_000, 59, "29k"), (750_000, 15, "113k"), (850_000, 59, "501k")]:
            video["source_bitrate"] = source
            self.step(b.VIDEO_BITRATE, {"percent": True, "bitrate": percent})
            self.assertEqual(video["opts"]["b"], expected)
        video["source_bitrate"] = 800
        plan["container_bitrate"] = 200_000
        self.step(b.VIDEO_BITRATE, {"percent": True, "bitrate": 50})
        self.assertEqual((video["opts"]["bufsize"], video["opts"]["b"]), ("200k", "100k"))

    def test_comskip_chapters_uses_shipped_edl_and_millisecond_rules(self):
        self.step(b.START)
        plan = self.state[b.STATE]
        video = next(track for track in plan["streams"] if track["kind"] == "video")
        video["duration"] = 120.00001
        self.src.with_suffix(".edl").write_text("3,6 44\r\n٣٦ 51\n65.123999 70.75\n")
        self.assertEqual(self.step(b.COMSKIP)[0], 1)
        _, operation = self.step(b.EXECUTOR, {"hardware_decoding":False,"refresh_metadata":False})
        args, *result = operation.command(self.src,self.root/"result.mkv",None,None)
        ffmetadata = next(item for item in result if isinstance(item, bytes))
        self.assertIn(b"START=0\nEND=36000", ffmetadata)
        self.assertIn(b"START=44000\nEND=65124", ffmetadata)
        self.assertIn(b"START=70750\nEND=120000", ffmetadata)
        self.assertEqual([arg for arg in args if arg.startswith("title=Chapter ")],
                         ["title=Chapter 1","title=Chapter 2","title=Chapter 3"])

    def test_auto_chapters_passes_the_configured_ffmpeg_to_the_scene_scan(self):
        configured = str(Path(shutil.which("ffmpeg")).absolute())
        self.state["FFmpeg"] = configured
        self.step(b.START)
        with patch.object(b, "scan_filter", return_value="") as scan:
            self.assertEqual(self.step(b.AUTO_CHAPTERS, {"hardware_decoding":False}), (2, None))
        self.assertEqual(scan.call_args.kwargs["ffmpeg"], configured)

    def test_auto_chapters_scan_failure_keeps_previous_plan(self):
        self.step(b.START)
        plan = self.state[b.STATE]
        plan["chapter_intervals"] = [(0, 1)]
        plan["chapter_titles"] = ["Existing"]
        # The builder already read the stream info before the working file became unreadable.
        self.src.write_bytes(b"invalid media")
        for hardware in (False, True):
            self.assertEqual(self.step(b.AUTO_CHAPTERS, {"hardware_decoding": hardware}), (2, None))
            self.assertEqual(plan["chapter_intervals"], [(0, 1)])
            self.assertEqual(plan["chapter_titles"], ["Existing"])

    def test_auto_chapters_uses_absolute_scene_gaps(self):
        for points, expected in (("pts_time:48.5\npts_time:13.25", [(0, 48.5), (48.5, 13.25), (13.25, 63.5)]),
                                 ("pts_time:100.5", [(0, 100.5), (100.5, 63.5)])):
            with self.subTest(points=points):
                self.step(b.START)
                self.state[b.STATE]["streams"][0]["duration"] = 63.5
                with patch.object(b, "chapter_scene_log", return_value=points):
                    self.assertEqual(self.step(b.AUTO_CHAPTERS, {"minimum_length": 30}), (1, None))
                self.assertEqual(self.state[b.STATE]["chapter_intervals"], expected)

    def test_mapped_extra_inputs_preserve_generated_chapter_index(self):
        import native_files
        library = self.root.resolve() / "library"
        library.mkdir()
        original = library / self.name
        shutil.copyfile(self.src, original)
        for language in ("eng", "spa"):
            shutil.copyfile(self.root / "test.srt", library / f"{language}.srt")
        original.with_suffix(".edl").write_text("0.5 1.0 0\n")
        source = native_files.provenance(library, self.name, original.stat())
        source["root"] = "/media/example"
        mapping = json.dumps({source["root"]: str(library)})
        self.step(b.START)
        with patch.dict("os.environ", NOCTIFLUX_NATIVE_PATH_MAP=mapping):
            for kind, model in ((b.ADD_INPUT, {"use_source_directory": True, "pattern": r"\.srt$"}),
                                (b.COMSKIP, {})):
                branch, _ = b.prepare(kind, model, self.src, self.name, self.state, provenance=source)
                self.assertEqual(branch, 1)
        _, operation = self.step(b.EXECUTOR)
        self.assertEqual(len(operation.plan["additional_inputs"]), 2)
        output = self.root / "chapter-output.mkv"
        operation.run(self.src, output, self.name)
        chapters = b.start(output, output.name)["chapters"]
        self.assertEqual([(c["tags"]["title"], float(c["start_time"])) for c in chapters],
                         [("Chapter 1", 0.0), ("Chapter 2", 1.0)])

    def test_existing_chapter_rename_preserves_boundaries_and_is_idempotent(self):
        metadata = self.root / "chapters.txt"
        boundaries = [0, 215, 830, 1110, 2000]
        metadata.write_text(";FFMETADATA1\n" + "".join(
            f"[CHAPTER]\nTIMEBASE=1/1000\nSTART={start}\nEND={end}\ntitle=Old {i}\n"
            for i, (start, end) in enumerate(zip(boundaries, boundaries[1:]))))
        source = self.root / "chaptered.mkv"
        ffmpeg("-i", str(self.src), "-f", "ffmetadata", "-i", str(metadata), "-map", "0",
               "-map_chapters", "1", "-c", "copy", str(source))
        self.src = source
        self.step(b.START)
        self.assertEqual(self.step(b.AUTO_CHAPTERS), (2, None))
        model = {"rename_existing": True, "chapter_name_format": "Part {number}"}
        self.assertEqual(self.step(b.AUTO_CHAPTERS, model), (1, None))
        _, operation = self.step(b.EXECUTOR)
        output = self.root / "renamed.mkv"
        operation.run(source, output, self.name)
        self.src = output
        self.step(b.START)
        chapters = self.state[b.STATE]["chapters"]
        self.assertEqual([(c["tags"]["title"], float(c["start_time"]), float(c["end_time"])) for c in chapters],
                         [(f"Part {i+1}", start/1000, end/1000)
                          for i, (start, end) in enumerate(zip(boundaries, boundaries[1:]))])
        self.assertEqual(self.step(b.AUTO_CHAPTERS, model), (2, None))

    @unittest.skipUnless(sys.platform == "darwin", "Requires macOS VideoToolbox")
    def test_watermark_with_videotoolbox_encoders(self):
        self.src = self.root / "black.mkv"
        logo = self.root / "logo.png"
        ffmpeg("-f","lavfi","-i","color=black:s=320x240:r=10:d=1","-c:v","libx264",str(self.src))
        ffmpeg("-f","lavfi","-i","color=white:s=32x24","-frames:v","1",str(logo))
        for codec, pixel_format in (("h264","yuv420p"), ("h265 10BIT","yuv420p10le")):
            with self.subTest(codec=codec):
                self.step(b.START)
                self.step(b.WATERMARK, {"image":str(logo),"position":3,"opacity":50})
                self.step(b.VIDEO_ENCODE, {"codec":codec,"encoder":"Mac Video Toolbox"})
                _, operation = self.step(b.EXECUTOR)
                output = self.root / (codec + ".mkv")
                operation.run(self.src, output, self.name)
                self.assertEqual(info(output)["streams"][0]["pix_fmt"], pixel_format)
                frame = subprocess.check_output(["ffmpeg","-v","error","-i",str(output),
                    "-frames:v","1","-pix_fmt","gray","-f","rawvideo","-"])
                self.assertTrue(110 < frame[228*320+304] < 145)
                self.assertLess(frame[120*320+160], 10)

    def test_aspect_ratio_branches_and_output_geometry(self):
        for mode, size in [("Crop", 48), ("Stretch", 64), ("AddBlackBars", 64)]:
            with self.subTest(mode=mode):
                self.step(b.START)
                self.assertEqual(self.step(b.ASPECT_RATIO, {"aspect_ratio": "4:3"}), (2, None))
                model = {"aspect_ratio": "Custom", "custom_width": 1, "custom_height": 1,
                         "adjustment_mode": mode}
                self.assertEqual(self.step(b.ASPECT_RATIO, model), (1, None))
                _, operation = self.step(b.EXECUTOR)
                output = self.root / mode
                operation.run(self.src, output, self.name)
                video = info(output)["streams"][0]
                self.assertEqual((video["width"], video["height"]), (size, size))
                self.assertEqual(video["sample_aspect_ratio"], "4:3" if mode == "Stretch" else "1:1")

    def test_native_aspect_ratio_uses_dimensions_from_video_info(self):
        from flow_editor_catalog import packaged
        from native_media import VIDEO_FILE, evaluate

        self.assertEqual(evaluate(VIDEO_FILE, {}, self.src, variables=self.state), 1)
        self.assertEqual((self.state["video_info.width"], self.state["video_info.height"]), (0, 0))
        defaults = next(row["model"] for row in packaged()["plugins"] if row["uid"] == b.ASPECT_RATIO)
        self.assertEqual(defaults, {"aspect_ratio": None, "adjustment_mode": None, "custom_width": 16, "custom_height": 9})
        self.assertTrue(b.supports(b.ASPECT_RATIO, defaults))
        b.prepare(b.START, {}, self.src, self.name, self.state, require_video_info=True)
        with self.assertRaisesRegex(b.NativeMediaFailure, "Object reference not set"):
            self.step(b.ASPECT_RATIO, defaults)
        self.assertEqual(self.step(b.ASPECT_RATIO, {**defaults, "aspect_ratio": "Custom"}), (1, None))
        for mode, expected in (("Crop", "crop=0:0"), ("Stretch", "scale=0:0"),
                               ("AddBlackBars", "scale=0:0,pad=0:0:(ow-iw)/2:(oh-ih)/2")):
            with self.subTest(mode=mode):
                b.prepare(b.START, {}, self.src, self.name, self.state, require_video_info=True)
                requested = {"aspect_ratio": "1:1", "adjustment_mode": mode}
                self.assertEqual(self.step(b.ASPECT_RATIO, requested), (1, None))
                self.step(b.VIDEO, {"codec": "h264", "encoder": "CPU", "bitrate": 480})
                _, operation = self.step(b.EXECUTOR)
                output = self.root / (mode + ".mkv")
                command, *_ = operation.command(self.src, output, None, None)
                self.assertIn(expected, command)
                if mode == "Crop":
                    with self.assertRaises(b.NativeMediaFailure) as failure:
                        operation.run(self.src, output, self.name)
                    self.assertEqual(failure.exception.reported_reason, "Video encoding failed. See the log for details.")
                else:
                    operation.run(self.src, output, self.name)
                    video = info(output)["streams"][0]
                    self.assertEqual((video["width"], video["height"], video["sample_aspect_ratio"]), (64, 48, "1:1"))

        self.state["UseFFmpegCommand"] = True
        b.prepare(b.START, {}, self.src, self.name, self.state, require_video_info=True)
        self.assertEqual(self.step(b.ASPECT_RATIO, {"aspect_ratio": "1:1", "adjustment_mode": "Stretch"}), (1, None))
        self.step(b.VIDEO, {"codec": "h264", "encoder": "CPU", "bitrate": 480})
        _, operation = self.step(b.EXECUTOR, {"hardware_decoding": "auto", "strictness": "experimental"})
        output = self.root / "command-stretch.mkv"
        operation.run(self.src, output, self.name)
        video = info(output)["streams"][0]
        self.assertEqual((video["width"], video["height"], video["sample_aspect_ratio"]), (2, 2, "4:3"))

    def test_matroska_stream_layout_ignores_display_matrix_side_data(self):
        description = {"streams": [
            {"codec_type": "video", "side_data_list": [{"side_data_type": "Display Matrix", "rotation": 90}]},
            {"codec_type": "audio"},
        ]}
        probe = subprocess.CompletedProcess([], 0, stdout=json.dumps(description))
        with patch.object(b.shutil, "which", return_value="/fixtures/ffprobe"), \
             patch.object(b.subprocess, "run", return_value=probe) as run:
            self.assertEqual(b.builder_stream_kinds(self.src, "ffmpeg"), ["video", "audio"])
            self.assertIn("json", run.call_args.args[0])
            probe.stdout = "{"
            self.assertIsNone(b.builder_stream_kinds(self.src, "ffmpeg"))

    def test_native_builder_reuses_the_ffmpeg_report_without_ffprobe(self):
        from native_media import VIDEO_FILE, VIDEO_REPORT, evaluate

        expected = b.start(self.src, self.name)
        state = {"ffmpeg": shutil.which("ffmpeg")}
        if mkvmerge := shutil.which("mkvmerge"):
            (self.root / "mkvmerge").symlink_to(mkvmerge)
        output = self.root / "without-ffprobe.mkv"
        with patch.dict("os.environ", PATH=str(self.root)):
            self.assertIsNone(shutil.which("ffprobe"))
            self.assertEqual(evaluate(VIDEO_FILE, {}, self.src, variables=state), 1)
            with patch("native_media.read_media_report", side_effect=AssertionError("Report was already read")):
                self.assertEqual(b.prepare(b.START, {}, self.src, self.name, state, require_video_info=True), (1, None))
            fields = ("index", "kind", "codec", "source_language", "source_default", "width", "height", "channels", "rate")
            tracks = lambda plan: [[row[key] for key in fields] for row in plan["streams"]]
            self.assertEqual(tracks(state[b.STATE]), tracks(expected))
            self.assertEqual(state[b.STATE]["script_source_info"], expected["script_source_info"])
            state.pop(VIDEO_REPORT)
            state.pop(b.START_PLAN_CACHE)
            self.assertEqual(b.prepare(b.START, {}, self.src, self.name, state, require_video_info=True), (1, None))
            self.assertEqual(tracks(state[b.STATE]), tracks(expected))
            self.assertEqual(b.prepare(b.VIDEO, {"codec": "h264", "encoder": "CPU", "bitrate": 480},
                                       self.src, self.name, state), (1, None))
            _, operation = b.prepare(b.EXECUTOR, {}, self.src, self.name, state)
            operation.run(self.src, output, self.name)
            self.assertEqual(state["video_info.video.codec"], "h264")
        result = [(row["codec_type"], row["codec_name"]) for row in info(output)["streams"]]
        self.assertEqual(result, [("video", "h264"), ("audio", "pcm_s16le"), ("subtitle", "subrip"), ("subtitle", "subrip")])

    def test_native_builder_preserves_audio_and_subtitle_dispositions(self):
        from native_media import VIDEO_FILE, evaluate

        base_source = self.src
        for second_default in (False, True):
            with self.subTest(second_default=second_default):
                source = self.root / f"audio-{second_default}.mkv"
                output = self.root / f"output-{second_default}.mkv"
                ffmpeg("-i", str(base_source), "-map", "0:v:0", "-map", "0:a:0", "-map", "0:a:0",
                       "-map", "0:s:0", "-map", "0:s:1", "-c", "copy",
                       "-disposition:a:0", "0", "-disposition:a:1", "default" if second_default else "0",
                       "-disposition:s:0", "default+forced", "-disposition:s:1", "0", str(source))
                self.src = source
                self.state = {"UseFFmpegCommand": second_default}
                self.assertEqual(evaluate(VIDEO_FILE, {}, source, variables=self.state), 1)
                b.prepare(b.START, {}, source, self.name, self.state, require_video_info=True)
                self.step(b.VIDEO, {"codec": "h264", "encoder": "CPU", "bitrate": 480})
                _, operation = self.step(b.EXECUTOR, {"hardware_decoding": "auto", "strictness": "experimental"})
                operation.run(source, output, self.name)
                streams = info(output)["streams"]
                self.assertEqual([s["disposition"]["default"] for s in streams if s["codec_type"] == "audio"],
                                 [0, int(second_default)])
                self.assertEqual([(s["disposition"]["default"], s["disposition"]["forced"])
                                  for s in streams if s["codec_type"] == "subtitle"], [(1, 1), (0, 0)])

    def test_native_text_subtitle_sidecars_reach_the_encoder_without_ffprobe(self):
        from native_media import VIDEO_FILE, evaluate

        destination = self.root / "merged.mkv"
        valid = self.root / "episode.fra.sdh.txt"
        valid.write_text("1\n00:00:00,300 --> 00:00:01,200\nSidecar cue\n\n")
        invalid = self.root / "episode.eng.sub"
        invalid.write_text("Unrecognized subtitle text.\n")
        attachment = self.root / "attachment.md"
        attachment.write_text("Fixture attachment")
        video = self.root / "source-with-attachment.mkv"
        ffmpeg("-i", str(self.src), "-map", "0", "-c", "copy", "-attach", str(attachment),
               "-metadata:s:t:0", "mimetype=text/markdown", str(video))
        self.src = video
        ffmpeg_path = shutil.which("ffmpeg")
        if mkvmerge := shutil.which("mkvmerge"):
            (self.root / "mkvmerge").symlink_to(mkvmerge)
        with patch.dict("os.environ", PATH=str(self.root)):
            self.assertIsNone(shutil.which("ffprobe"))
            for source in (valid, invalid):
                self.state = {"ffmpeg": ffmpeg_path}
                self.assertEqual(evaluate(VIDEO_FILE, {}, self.src, variables=self.state), 1)
                b.prepare(b.START, {}, self.src, self.name, self.state, require_video_info=True)
                model = {"subtitles": [source.suffix[1:]], "match_filename": True}
                self.assertEqual(self.step(b.MERGE_SUBTITLE, model)[0], 1)
                _, operation = self.step(b.EXECUTOR)
                if source == invalid:
                    with self.assertRaisesRegex(b.NativeMediaFailure, "FFmpeg Builder failed") as error:
                        operation.run(self.src, self.root / "invalid-output.mkv", self.name)
                    self.assertEqual(error.exception.reported_reason, "Video encoding failed. See the log for details.")
                else:
                    operation.run(self.src, destination, self.name)
        streams = info(destination)["streams"]
        self.assertEqual([stream["codec_type"] for stream in streams],
                         ["video", "audio", "subtitle", "subtitle", "subtitle", "attachment"])
        track = streams[-2]
        if mkvmerge:
            self.assertIn("mkvmerge", track["tags"]["_STATISTICS_WRITING_APP"])
        self.assertEqual(track["codec_name"], "subrip")
        self.assertEqual(track["tags"]["title"], "fre (SDH)")
        self.assertEqual(track["tags"]["language"], "fre")
        self.assertEqual(track["disposition"]["hearing_impaired"], 1)
        self.assertTrue(valid.is_file() and invalid.is_file())

    def test_native_text_sidecars_autodetect_webvtt_and_pjs(self):
        from native_media import VIDEO_FILE, evaluate

        source = self.root / "compatible-source.mkv"
        ffmpeg("-i", str(self.src), "-map", "0:v:0", "-map", "0:a:0", "-c:v", "copy", "-c:a", "aac", str(source))
        self.src = source
        converter = shutil.which("ffmpeg")
        cases = {
            "txt": "WEBVTT\n\n00:00:00.400 --> 00:00:01.200\nWebVTT cue\n\n",
            "sub": '4,12,"PJS cue"\n18,25,"Second cue"\n',
        }
        for extension, text in cases.items():
            with self.subTest(extension=extension):
                sidecar = self.root / f"episode.eng.{extension}"
                sidecar.write_text(text)
                output = self.root / f"merged-{extension}.mp4"
                self.state = {"ffmpeg": converter}
                with patch.dict("os.environ", PATH=str(self.root)):
                    self.assertIsNone(shutil.which("ffprobe"))
                    self.assertEqual(evaluate(VIDEO_FILE, {}, source, variables=self.state), 1)
                    b.prepare(b.START, {}, source, self.name, self.state, require_video_info=True)
                    self.assertEqual(self.step(b.MERGE_SUBTITLE, {"subtitles": [extension], "match_filename": True})[0], 1)
                    self.assertEqual(self.step("build.remux_to_mp4")[0], 1)
                    _, operation = self.step(b.EXECUTOR, {"refresh_metadata": False})
                    operation.run(source, output, self.name)
                stream = info(output)["streams"][-1]
                self.assertEqual((stream["codec_name"], stream["tags"]["language"]), ("mov_text", "eng"))
                cues = subprocess.check_output([converter, "-v", "error", "-i", str(output),
                                                "-map", "0:s:0", "-f", "srt", "-"], text=True)
                self.assertIn("00:00:00,400 --> 00:00:01,200", cues)
                self.assertIn("WebVTT cue" if extension == "txt" else "PJS cue", cues)

    def test_native_sidecar_labels_follow_working_names_and_configured_precedence(self):
        metadata = b.native_sidecar_metadata
        model = {"match_filename": True, "language": "spa"}
        self.assertEqual(metadata("Old.eng", "Old", "New", model, {}), ("eng", "English", set()))
        self.assertEqual(metadata("New (en) (HI)", "Old", "New", model, {}),
                         ("eng", "English (HI)", {"hearing_impaired"}))
        self.assertEqual(metadata("Old.eng.forced.sdh", "Old", "Old", {"match_filename": True}, {}),
                         ("", "", {"forced"}))
        self.assertEqual(metadata("New.en.commentary", "Old", "New", {**model, "match_filename": False}, {}),
                         ("spa", "spa (Commentary)", {"commentary"}))
        self.assertIsNone(metadata("Other.eng", "Old", "New", model, {}))

    def test_native_scaler_preserves_model_options_and_requires_a_video_encoder(self):
        from native_media import VIDEO_FILE, evaluate

        self.assertEqual(evaluate(VIDEO_FILE, {}, self.src, variables=self.state), 1)
        b.prepare(b.START, {}, self.src, self.name, self.state, require_video_info=True)
        self.state["SetVideoResolution"] = "SD"
        self.assertEqual(self.step(b.SCALER, {"resolution": "1280:-2", "only_if_larger": True}), (1, None))
        self.assertNotIn("SetVideoResolution", self.state)
        track, = self.state["FfmpegBuilderModel"]["VideoStreams"]
        self.assertEqual(track["Scaling"], {"ScaleWidth": 854, "ScaleHeight": -2, "ScaleFlags": "lanczos",
                                           "PadWidth": None, "PadHeight": None})
        self.assertTrue(track["HasChange"])

        port, operation = self.step(b.EXECUTOR, {"keep_model": True})
        self.assertEqual(port, 1)
        output = self.root / "scaled.mkv"
        with self.assertRaisesRegex(b.NativeMediaFailure, "Video encoding is needed"):
            operation.command(self.src, output, None, None)
        self.step(b.VIDEO_ENCODE, {"codec": "h264", "encoder": "CPU", "speed": "ultrafast"})
        _, operation = self.step(b.EXECUTOR, {"keep_model": True})
        command, *_ = operation.command(self.src, output, None, None)
        self.assertIn("scale=854:640", command)
        self.state["UseFFmpegCommand"] = True
        _, operation = self.step(b.EXECUTOR, {"strictness": "experimental"})
        command, *_ = operation.command(self.src, output, None, None)
        self.assertIn("scale=854:640:flags=lanczos", command)

    def test_native_language_change_updates_metadata_and_only_writes_when_processing(self):
        from native_media import VIDEO_FILE, evaluate

        tagged = self.root / "tagged.mkv"
        ffmpeg("-i", str(self.src), "-map", "0", "-c", "copy",
               "-metadata:s:v:0", "language=eng", "-metadata:s:a:0", "language=eng", str(tagged))
        self.src = tagged
        self.name = tagged.name
        self.assertEqual(evaluate(VIDEO_FILE, {}, self.src, variables=self.state), 1)
        b.prepare(b.START, {}, self.src, self.name, self.state, require_video_info=True)
        self.assertEqual(self.step(b.CHANGE_LANGUAGE, {"replacements": [
            {"Key": "eng", "Value": "deu"}, {"Key": "deu", "Value": "fra"},
        ]}), (1, None))
        builder = self.state["FfmpegBuilderModel"]
        self.assertEqual(builder["AudioStreams"][0]["Language"], "fra")
        self.assertEqual(builder["VideoInfo"]["AudioStreams"][0]["Language"], "fra")
        self.assertEqual(self.state["video_info.details"]["AudioStreams"][0]["Language"], "fra")
        self.assertEqual(self.step(b.EXECUTOR, {"keep_model": True}), (2, None))

        self.step(b.CUSTOM_PARAMETERS, {"parameters": "-threads:v 1", "force_encode": True})
        port, operation = self.step(b.EXECUTOR)
        self.assertEqual(port, 1)
        destination = self.root / "updated.mkv"
        operation.run(self.src, destination, self.name)
        streams = info(destination)["streams"]
        self.assertEqual(streams[0]["tags"]["language"], "eng")
        self.assertEqual(streams[1]["tags"]["language"], "fre")

    def test_native_volume_uses_the_container_encoder_without_an_explicit_codec(self):
        from native_media import VIDEO_FILE, evaluate

        self.assertEqual(evaluate(VIDEO_FILE, {}, self.src, variables=self.state), 1)
        b.prepare(b.START, {}, self.src, self.name, self.state, require_video_info=True)
        self.assertEqual(self.step(b.ADJUST_VOLUME, {"volume_percent": 50}), (1, None))
        track, = self.state["FfmpegBuilderModel"]["AudioStreams"]
        self.assertEqual(track["Filter"], ["volume=.5"])
        port, operation = self.step(b.EXECUTOR)
        self.assertEqual(port, 1)
        destination = self.root / "volume.mkv"
        command, *_ = operation.command(self.src, destination, None, None)
        self.assertNotIn("-c:1", command)
        self.assertEqual(command[command.index("-c:0") + 1], "copy")
        operation.run(self.src, destination, self.name)
        streams = info(destination)["streams"]
        self.assertEqual([(stream["codec_type"], stream["codec_name"]) for stream in streams],
                         [("video", "mpeg4"), ("audio", "ac3"), ("subtitle", "subrip"), ("subtitle", "subrip")])

    def test_audio_convert_selects_language_without_exposing_track_index(self):
        src = self.root / "two-audio.mkv"
        ffmpeg("-i", str(self.src), "-map", "0:v", "-map", "0:a", "-map", "0:a", "-c", "copy",
               "-metadata:s:a:0", "language=eng", "-metadata:s:a:1", "language=spa", str(src))
        self.src = src
        self.step(b.START)
        for key, value, port in [("Index", "=0", 2), ("Language", "Spanish", 1)]:
            model = {"codec": "aac", "custom_track_selection": True,
                     "track_selection_options": [{"Key": key, "Value": value}]}
            self.assertEqual(self.step(b.AUDIO, model), (port, None))
        _, operation = self.step(b.EXECUTOR)
        dst = self.root / "converted"
        operation.run(src, dst, self.name)
        audio = [(s["tags"]["language"], s["codec_name"]) for s in info(dst)["streams"]
                 if s["codec_type"] == "audio"]
        self.assertEqual(audio, [("eng", "pcm_s16le"), ("spa", "aac")])

    def test_language_converter_reuses_removed_source_in_consecutive_conversions(self):
        self.step(b.START)
        self.step(b.LANGUAGE, {"stream_type": "Audio", "language": "eng"})
        self.step(b.REMOVE, {"stream_type": "Audio", "languages": ["eng"]})
        for codec in ("flac", "aac"):
            port, _ = self.step(b.AUDIO_LANGUAGE, {"languages": ["eng"], "codec": codec, "channels": 1})
            self.assertEqual(port, 1)
        _, operation = self.step(b.EXECUTOR)
        dst = self.root / "reconverted"
        operation.run(self.src, dst, self.name)
        streams = info(dst)["streams"]
        self.assertEqual([s["codec_type"] for s in streams], ["video", "audio", "subtitle", "subtitle"])
        self.assertEqual((streams[1]["codec_name"], streams[1]["tags"]["title"]), ("aac", "English (Mono)"))

    def test_repeated_normalization_matches_ffmpeg_filter_chain(self):
        self.step(b.START)
        for target in (1, 2):
            self.assertEqual(self.step(b.NORMALIZE, {"target": target}), (1, None))
        _, operation = self.step(b.EXECUTOR)
        dst = self.root / "normalized"
        operation.run(self.src, dst, self.name)

        def audio_hash(path, *filters):
            return subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:a:0",
                                            *filters, "-ar", "44100", "-f", "hash", "-"])

        chain = "loudnorm=I=-28:LRA=4:TP=-3,loudnorm=I=-24:LRA=11:TP=-2"
        self.assertEqual(audio_hash(dst), audio_hash(self.src, "-af", chain))
        self.assertNotEqual(audio_hash(dst), audio_hash(self.src, "-af", chain.split(",")[1]))

    def test_limited_normalization_measures_each_audio_tracks_duration(self):
        from unittest.mock import patch
        self.step(b.START)
        plan = self.state[b.STATE]
        video, audio = plan["streams"][:2]
        video["duration"] = 1000
        observed = {"input_i": "-20", "input_lra": "5", "input_tp": "-4",
                    "input_thresh": "-30", "target_offset": "0"}
        for duration, expected in [(300, 0), (400, 80), (4000, 600), (1, 200), (2, 0)]:
            audio["duration"] = duration
            with patch.object(b.compute, "configured", return_value=True), patch.object(
                    b.compute, "request", return_value=observed) as request:
                self.step(b.NORMALIZE, {"mode": 2})
            self.assertEqual(request.call_args.args[1]["length"], expected)

    def test_two_pass_dynamic_filter_and_silence_fallback(self):
        for silent in (False, True):
            with self.subTest(silent=silent):
                if silent:
                    path = self.root / "silent.mkv"
                    ffmpeg("-i", str(self.src), "-map", "0", "-c", "copy", "-c:a", "pcm_s16le",
                           "-af", "volume=0", str(path))
                    self.src = path
                self.step(b.START)
                self.assertEqual(self.step(b.NORMALIZE, {"mode": 1}), (1, None))
                audio = next(s for s in self.state[b.STATE]["streams"] if s["kind"] == "audio")
                applied, = audio["audio_filters"]
                if silent:
                    self.assertEqual(applied, "loudnorm=I=-14:LRA=8:TP=-1")
                else:
                    self.assertIn("linear=false", applied)
                    self.assertIn("measured_I=", applied)
                _, operation = self.step(b.EXECUTOR)
                dst = self.root / f"normalized-{silent}"
                operation.run(self.src, dst, self.name)
                self.assertEqual(info(dst)["streams"][1]["codec_name"], "pcm_s16le")

    def test_normalize_keeps_removed_audio_index(self):
        src = self.root / "two-tracks.mkv"
        ffmpeg("-i", str(self.src), "-map", "0:v", "-map", "0:a", "-map", "0:a", "-c", "copy",
               "-metadata:s:a:0", "language=eng", "-metadata:s:a:1", "language=spa", str(src))
        self.src = src
        self.step(b.START)
        self.step(b.REMOVE, {"stream_type": "Audio", "languages": ["eng"]})
        self.assertEqual(self.step(b.NORMALIZE, {"pattern": "<1"}), (2, None))
        self.assertEqual(self.step(b.NORMALIZE, {"pattern": ">=1"}), (1, None))
        _, operation = self.step(b.EXECUTOR)
        dst = self.root / "remaining"
        operation.run(src, dst, self.name)
        audio = [s for s in info(dst)["streams"] if s["codec_type"] == "audio"]
        self.assertEqual([s["tags"]["language"] for s in audio], ["spa"])

    def test_inferred_language_is_selectable_by_short_code(self):
        src = self.root / "untagged.mkv"
        ffmpeg("-i", str(self.src), "-map", "0", "-c", "copy", "-metadata:s:a:0", "title=Swahili / PCM", str(src))
        self.src = src
        self.step(b.START)
        self.assertEqual(self.step(b.LANGUAGE_FROM_TITLE, {"stream_type": "Audio"}), (1, None))
        self.assertEqual(self.step(b.AUDIO_LANGUAGE, {"languages": ["sw"], "codec": "flac",
                                                       "remove_others": True}), (1, None))
        _, operation = self.step(b.EXECUTOR)
        dst = self.root / "tagged"
        operation.run(src, dst, self.name)
        audio = next(s for s in info(dst)["streams"] if s["codec_type"] == "audio")
        self.assertEqual((audio["codec_name"], audio["tags"]["language"], audio["tags"]["title"]),
                         ("flac", "swa", "Swahili (Mono)"))

    def test_sdh_cleanup_preserves_line_endings_and_speaker_order(self):
        source = "NOTE\r\n08\r\n00:01-->00:02\r\n[door] BOB: Hello\r\n- JANE: Welcome\r\n"
        self.assertEqual(b.clean_sdh_text(source),"1\r\n00:01-->00:02\r\nBOB: Hello\r\n- Welcome\r\n")
        self.assertEqual(b.clean_sdh_text("00:01-->00:02\n[door]"),"")

    def test_sync_uses_builder_order_and_prefers_noncommentary_audio(self):
        import array
        import wave
        src = self.root/"commentary.mkv"
        ffmpeg("-i",str(self.src),"-f","lavfi","-i","sine=frequency=880:d=2",
               "-map","0:a","-map","1:a","-map","0:s","-c:a","pcm_s16le","-c:s","copy",
               "-metadata:s:a:0","title=Director Commentary","-metadata:s:a:0","language=eng",
               "-metadata:s:a:1","language=spa","-disposition:a:0","default",str(src))
        self.src = src
        self.step(b.START)
        plan = self.state[b.STATE]
        plan["subtitle_order"].reverse()
        for track in plan["subtitle_order"]:
            track["subtitle_text"] = f"1\n00:00:00,000 --> 00:00:01,000\n{track['lang']}\n"
        processed = []
        def align(wav,original,synced,options):
            with wave.open(str(wav)) as audio:
                samples = array.array("h",audio.readframes(16000))
            self.assertAlmostEqual(sum(a <= 0 < b for a,b in zip(samples,samples[1:])),880,delta=2)
            text = original.read_text()
            processed.append(text.strip().splitlines()[-1])
            return text
        with patch.object(b,"sync_subtitle_files",side_effect=align):
            self.assertEqual(self.step(b.SYNC_SUBTITLE),(1,None))
        self.assertEqual(processed,["spa","eng"])

    def test_sync_reads_subtitle_before_requiring_reference_audio(self):
        self.step(b.START)
        plan = self.state[b.STATE]
        audio = next(s for s in plan["streams"] if s["kind"] == "audio")
        audio["index"] = 99
        english = plan["subtitle_order"][0]
        english["subtitle_text"] = ""
        model = {"sync_all":False,"languages":["eng"]}
        logs = []
        route,_ = b.prepare(b.SYNC_SUBTITLE,model,self.src,self.name,self.state,log=logs.append)
        self.assertEqual(route,2)
        self.assertTrue(any("Failed to read subtitle track" in line for line in logs))
        del english["subtitle_text"]
        with self.assertRaisesRegex(ValueError,"Failed extracting audio for subtitle sync"):
            self.step(b.SYNC_SUBTITLE,model)
        self.assertEqual(plan["subtitle_order"],[s for s in plan["streams"] if s["kind"]=="subtitle"])

    def test_sync_replaces_selected_track_in_its_original_position(self):
        installed = Path(b.__file__).resolve().parent.parent/"tools/subsync-313/bin/ffsubsync"
        if not (shutil.which("ffsubsync") or installed.is_file()):
            self.skipTest("Install ffsubsync")
        if not shutil.which("say"):
            self.skipTest("Speech fixture requires macOS say")
        speech = self.root/"speech.aiff"
        subprocess.run(["say","-v","Samantha","-o",speech,"The quick brown fox jumps over the lazy dog."],check=True)
        cue = self.root/"spoken.srt"
        cue.write_text("1\n00:00:01,000 --> 00:00:03,000\nThe quick brown fox jumps over the lazy dog.\n")
        self.src = self.root/"spoken.mkv"
        ffmpeg("-i",str(speech),"-i",str(cue),"-af","adelay=1000:all=1,apad=pad_dur=2","-map","0:a","-map","1:s",
               "-map","1:s","-c:s","srt","-metadata:s:s:0","language=eng","-metadata:s:s:1","language=spa",str(self.src))
        self.step(b.START)
        plan = self.state[b.STATE]
        english,spanish = plan["subtitle_order"]
        english.update(title="Dialogue",forced=True)
        self.assertEqual(self.step(b.SYNC_SUBTITLE,{"sync_all":False,"languages":["English"]}),(1,None))
        original,synced,other = plan["subtitle_order"]
        self.assertIs(original,english)
        self.assertIs(other,spanish)
        self.assertIn(original,plan["deleted_subtitles"])
        self.assertEqual(synced["title"],"Dialogue")
        _,op = self.step(b.EXECUTOR)
        output = self.root/"synced.mkv"
        op.run(self.src,output,self.name)
        tracks = [s for s in info(output)["streams"] if s["codec_type"] == "subtitle"]
        self.assertEqual([(s["tags"]["language"],s["disposition"]["forced"]) for s in tracks],[("eng",1),("spa",0)])
        self.assertEqual(tracks[0]["tags"]["title"],"Dialogue")

    def test_translator_matches_original_language_and_uses_builder_order_for_fallback(self):
        self.step(b.START)
        plan = self.state[b.STATE]
        plan["subtitle_order"].reverse()
        spanish,english = plan["subtitle_order"]
        spanish.update(lang="deu",subtitle_text="1\n00:00:00,000 --> 00:00:01,000\nHola\n")
        english.update(subtitle_text="1\n00:00:00,000 --> 00:00:01,000\nHello\n")
        for preference,dialogue in (("^sp.","Hola"),("missing","Hola"),("English","Hello")):
            with patch("subtitle_ops.translate_text",return_value=spanish["subtitle_text"]) as translate:
                self.assertEqual(self.step(b.TRANSLATE_SUBTITLE,{"source_language":preference,"target_language":"French"}),(1,None))
            self.assertIn(dialogue,translate.call_args.args[0])
            self.assertEqual(plan["subtitle_order"][-1]["lang"],"fre")
        spanish["subtitle_text"] = " "
        with self.assertRaisesRegex(ValueError,"Extracted subtitle file is empty"):
            self.step(b.TRANSLATE_SUBTITLE,{"source_language":"^sp.","target_language":"French"})

    def test_resolver_replaces_sdh_source_with_standard_french_track(self):
        cue = self.root/"sdh.srt"
        cue.write_text("1\n00:00:00,000 --> 00:00:01,000\nALICE: Bonjour [porte]\n")
        self.src = self.root/"hearing-impaired.mkv"
        ffmpeg("-f","lavfi","-i","color=s=64x48:d=1","-i",str(cue),"-map","0:v","-map","1:s",
               "-metadata:s:s:0","language=fra","-disposition:s:0","hearing_impaired",str(self.src))
        self.step(b.START)
        self.assertEqual(self.step(b.RESOLVE_SUBTITLE,{"languages":["French"],"type_sdh":True}),(1,None))
        plan = self.state[b.STATE]
        self.assertEqual(len(plan["deleted_subtitles"]),1)
        _,op = self.step(b.EXECUTOR)
        output = self.root/"standard.mkv"
        op.run(self.src,output,self.name)
        tracks = [s for s in info(output)["streams"] if s["codec_type"]=="subtitle"]
        self.assertEqual([(s["tags"]["language"],s["tags"]["title"],s["disposition"]["hearing_impaired"])
                          for s in tracks],[("fre","French",0)])
        text = subprocess.check_output(["ffmpeg","-v","error","-i",output,"-map","0:s","-f","srt","-"],text=True)
        self.assertEqual(text.strip().splitlines()[-1],"Bonjour")

    def test_resolver_orders_tracks_by_first_matching_language_expression(self):
        self.step(b.START)
        settings = {"languages":["^sp.","English"]}
        self.assertEqual(self.step(b.RESOLVE_SUBTITLE,settings),(1,None))
        self.assertEqual(self.step(b.RESOLVE_SUBTITLE,settings),(2,None))
        _, op = self.step(b.EXECUTOR)
        output = self.root / "ordered.mkv"
        op.run(self.src,output,self.name)
        subtitles = [s for s in info(output)["streams"] if s["codec_type"] == "subtitle"]
        self.assertEqual([s["tags"]["language"] for s in subtitles],["spa","eng"])

    def test_resolver_preserves_requested_language_name_in_deduplication(self):
        self.step(b.START)
        tracks = self.state[b.STATE]["subtitle_order"]
        for track in tracks:
            track["lang"] = "eng"
        logs = []
        model = {"languages":[None,"  English ","ENGLISH"," "]}
        result = b.prepare(b.RESOLVE_SUBTITLE,model,self.src,self.name,self.state,log=logs.append)
        self.assertEqual(result,(1,None))
        self.assertIn("Info: Removed duplicate standard subtitle track for language 'english' (title=).",logs)

    def test_resolver_continues_after_missing_translation_model(self):
        self.step(b.START)
        logs = []
        model = {"languages":["unavailable","Spanish"],"default_track":True,"default_language":["Spanish"]}
        self.assertEqual(b.prepare(b.RESOLVE_SUBTITLE,model,self.src,self.name,self.state,log=logs.append),(1,None))
        self.assertTrue(any(line.startswith("Error: Master track translation failed:") for line in logs))
        _, op = self.step(b.EXECUTOR)
        output = self.root / "remaining-language.mkv"
        op.run(self.src,output,self.name)
        tracks = [s for s in info(output)["streams"] if s["codec_type"] == "subtitle"]
        self.assertEqual([(s["tags"]["language"],s["disposition"]["default"]) for s in tracks],[("spa",1)])

    def test_resolver_reuses_transcription_after_unavailable_translation(self):
        self.step(b.START)
        plan = self.state[b.STATE]
        plan["streams"] = [s for s in plan["streams"] if s["kind"] != "subtitle"]
        plan["subtitle_order"].clear()
        speech = {"language":"en","srt":"1\n00:00:00,000 --> 00:00:01,000\nHello\n"}
        logs = []
        model = {"languages":["missing-first","missing-second"]}
        with patch.object(b.compute,"configured",return_value=True), patch.object(
                b.compute,"request",side_effect=[speech,ValueError("missing translation model"),ValueError("missing translation model")]) as worker:
            result = b.prepare(b.RESOLVE_SUBTITLE,model,self.src,self.name,self.state,log=logs.append)
        self.assertEqual(result,(2,None))
        self.assertEqual([call.args[0] for call in worker.call_args_list],
                         ["subtitle-speech","subtitle-translation","subtitle-translation"])
        self.assertFalse(plan.get("force_encode"))
        self.assertEqual(plan["subtitle_order"],[])
        self.assertEqual(sum("missing translation model" in line for line in logs),2)

    def test_resolver_selects_master_in_builder_subtitle_order(self):
        self.step(b.START)
        plan = self.state[b.STATE]
        plan["subtitle_order"].reverse()
        with patch.object(b,"translate_subtitle",return_value=False) as translate:
            self.step(b.RESOLVE_SUBTITLE,{"languages":["German","French"],"remove_others":False})
        self.assertEqual([call.args[1:3] for call in translate.call_args_list],[("spa","deu"),("spa","fre")])

    def test_resolver_transcribes_when_master_text_is_empty(self):
        self.step(b.START)
        plan = self.state[b.STATE]
        plan["subtitle_order"][0]["subtitle_text"] = "  "
        speech = {"language":"de","srt":"1\n00:00:00,000 --> 00:00:01,000\nHallo\n"}
        with patch.object(b.compute,"configured",return_value=True), patch.object(
                b.compute,"request",return_value=speech) as worker:
            self.assertEqual(self.step(b.RESOLVE_SUBTITLE,{"languages":["German"],"remove_others":False}),(1,None))
        self.assertEqual(worker.call_count,1)
        self.assertEqual([s["lang"] for s in plan["subtitle_order"]],["deu","eng","spa"])

    def test_resolver_excludes_removed_languages_before_selecting_master(self):
        self.step(b.START)
        speech = {"language":"de","srt":"1\n00:00:00,000 --> 00:00:01,000\nHallo\n"}
        with patch.object(b.compute,"configured",return_value=True), patch.object(
                b.compute,"request",return_value=speech) as worker:
            self.assertEqual(self.step(b.RESOLVE_SUBTITLE,{"languages":["German"]}),(1,None))
        self.assertEqual(worker.call_count,1)
        _, op = self.step(b.EXECUTOR)
        output = self.root / "replacement.mkv"
        op.run(self.src,output,self.name)
        tracks = [s for s in info(output)["streams"] if s["codec_type"] == "subtitle"]
        language = "ger" if shutil.which("mkvmerge") else "deu"
        self.assertEqual([s["tags"]["language"] for s in tracks], [language])

    def test_resolver_recognizes_transcribed_language_by_requested_name(self):
        self.step(b.START)
        plan = self.state[b.STATE]
        plan["streams"] = [s for s in plan["streams"] if s["kind"] != "subtitle"]
        plan["subtitle_order"].clear()
        transcription = {"language":"fr","srt":"1\n00:00:00,000 --> 00:00:01,000\nALICE: Hello [door closes]\n"}
        with patch.object(b.compute,"configured",return_value=True), patch.object(
                b.compute,"request",return_value=transcription) as worker:
            self.assertEqual(self.step(b.RESOLVE_SUBTITLE,{"languages":["French"]}),(1,None))
        self.assertEqual([call.args[0] for call in worker.call_args_list],["subtitle-speech"])
        self.assertEqual([s["lang"] for s in plan["subtitle_order"]],["fre"])

        self.assertEqual(plan["subtitle_order"][0]["subtitle_text"].splitlines()[-1],"Hello")
        _, op = self.step(b.EXECUTOR)
        output = self.root / "transcribed.mkv"
        op.run(self.src,output,self.name)
        subtitles = [s["tags"] for s in info(output)["streams"] if s["codec_type"] == "subtitle"]
        self.assertEqual([(s["language"],s["title"]) for s in subtitles],[("fre","French")])

    def test_resolver_keeps_first_standard_track_matching_language_pattern(self):
        self.step(b.START)
        logs = []
        model = {"languages":["^(eng|spa)$"]}
        self.assertEqual(b.prepare(b.RESOLVE_SUBTITLE,model,self.src,self.name,self.state,log=logs.append),(1,None))
        self.assertIn("Info: Removed duplicate standard subtitle track for language '^(eng|spa)$' (title=).",logs)
        _, op = self.step(b.EXECUTOR)
        output = self.root / "first-match.mkv"
        op.run(self.src,output,self.name)
        subtitles = [s for s in info(output)["streams"] if s["codec_type"] == "subtitle"]
        self.assertEqual([s["tags"]["language"] for s in subtitles],["eng"])

    def test_subtitle_resolver_matches_default_language_in_preference_order(self):
        self.step(b.START)
        model = {"languages":["eng","spa"],"default_track":True}
        for preferences, forced, expected in [(["missing","^sp."],False,"spa"),(["English"],False,"eng"),
                                             (["missing"],False,None),(["eng"],True,None)]:
            logs = []
            options = {**model,"default_language":preferences,"default_forced":forced}
            b.prepare(b.RESOLVE_SUBTITLE,options,self.src,self.name,self.state,log=logs.append)
            tracks = self.state[b.STATE]["subtitle_order"]
            defaults = [s["lang"] for s in tracks if s["default"]]
            self.assertEqual(defaults,[expected] if expected else [])
            if expected:
                self.assertIn(f"Info: Set subtitle track as default: language={expected}, title=, forced=False",logs)

    def test_subtitle_resolver_language_codec_and_default_overrides(self):
        self.step(b.START)
        self.state.update(setsubtitlelanguages=["spa"],SetSubtitleCodec="ass",SetSubtitleTypeStandard=True,
                          SetSubtitleTypeForced="false",SetSubtitleTypeSDH=False,SetConvertImageSubtitles=False,
                          SetSubtitleDefaultTrack=True,SetSubtitleDefaultLanguage=["spa"],SetSubtitleDefaultForced=False)
        keys = [key for key in self.state if isinstance(key,str) and key.lower().startswith("set")]
        self.assertEqual(self.step(b.RESOLVE_SUBTITLE,{"languages":["eng"]}),(1,None))
        self.assertTrue(set(keys).isdisjoint(self.state))
        _, operation = self.step(b.EXECUTOR)
        out = self.root / "resolved.mkv"
        operation.run(self.src,out,self.name)
        tracks = [s for s in info(out)["streams"] if s["codec_type"] == "subtitle"]
        self.assertEqual([(s["codec_name"],s["tags"]["language"],s["disposition"]["default"]) for s in tracks],
                         [("ass","spa",1)])

    def test_language_remover_consumes_subtitle_override(self):
        self.step(b.START)
        self.state["setSubtitleLanguages"] = ["spa"]
        model = {"stream_type":"Audio","languages":[]}
        logs = []
        self.assertEqual(b.prepare(b.REMOVE,model,self.src,self.name,self.state,log=logs.append),(1,None))
        self.assertNotIn("setSubtitleLanguages",self.state)
        self.assertEqual(logs[-1],"Info: Changes: 1")
        self.assertEqual(self.step(b.REMOVE,model),(2,None))
        _, op = self.step(b.EXECUTOR)
        out = self.root / "spanish.mkv"
        op.run(self.src,out,self.name)
        streams = info(out)["streams"]
        self.assertEqual([s["codec_type"] for s in streams],["video","audio","subtitle"])
        self.assertEqual(streams[-1]["tags"]["language"],"spa")

    def test_language_fallback_logs_and_removed_audio(self):
        self.step(b.START)
        self.step(b.REMOVE,{"stream_type":"Audio","languages":["eng"],"not_matching":True})
        logs = []
        def set_language(language):
            model = {"stream_type":"Audio","language":language}
            return b.prepare(b.LANGUAGE,model,self.src,self.name,self.state,log=logs.append)[0]
        self.assertEqual(set_language("{missing}"),2)
        self.assertEqual(logs,["Warning: No language set"])
        self.assertEqual(set_language("orig"),2)
        self.assertEqual(logs[-1],"Info: OriginalLanguage not found in variables.")
        self.state["OriginalLanguage"] = "English"
        self.assertEqual(set_language("orig"),1)
        self.assertEqual(logs[-1],"Info: Using original language:eng")
        self.assertEqual(set_language("orig"),2)
        self.assertFalse(any(s["kind"] == "audio" for s in self.state[b.STATE]["streams"]))

    def test_deferred_language_fallback_with_fixture_models(self):
        raw=self.src.read_bytes()
        self.assertEqual(self.step(b.START),(1,None))
        self.assertEqual(self.step(b.MKV),(1,None))
        remove={"stream_type":"Subtitle","languages":["eng"],"not_matching":True}
        self.assertEqual(self.step(b.REMOVE,remove),(1,None))
        self.assertEqual(self.step(b.REMOVE,remove),(2,None))
        language={"stream_type":"Both","language":"eng"}
        self.assertEqual(self.step(b.LANGUAGE,language),(1,None))
        self.assertEqual(self.step(b.LANGUAGE,language),(2,None))
        self.assertEqual(self.step(b.NORMALIZE,{"mode":2}),(1,None))
        convert={"languages":["eng","orig"],"remove_others":True,"codec":"aac","channels":6,"bitrate":64}
        self.assertEqual(self.step(b.AUDIO_LANGUAGE,convert),(2,None))
        fallback={"languages":["eng","orig"],"codec":"aac","channels":0,"bitrate":64}
        self.assertEqual(self.step(b.AUDIO_LANGUAGE,fallback),(1,None))
        port,operation=self.step(b.EXECUTOR,{"hardware_decoding":"auto","strictness":"experimental"})
        self.assertEqual(port,1)
        self.assertEqual(raw,self.src.read_bytes())
        self.assertIsInstance(operation,str)
        dst=self.root/"after"
        self.assertEqual(operation.run(self.src,dst,self.name),self.name)
        streams=info(dst)["streams"]
        self.assertEqual([s["codec_name"] for s in streams],["mpeg4","aac","subrip"])
        self.assertEqual([s["tags"]["language"] for s in streams[1:]],["eng","eng"])
        command, *_ = operation.command(self.src, dst, None, None)
        self.assertFalse(any("loudnorm=" in argument for argument in command))
        self.assertEqual(raw,self.src.read_bytes())

    def test_processed_comment_after_builder_execution(self):
        from native_media import ALREADY_PROCESSED, evaluate
        for flags, expected in [((), 1), ((True,), 2), ((True, False), 1)]:
            with self.subTest(flags=flags):
                self.step(b.START)
                for flag in flags:
                    self.assertEqual(self.step(b.DISABLE_METADATA, {"disable": flag}), (1, None))
                self.step(b.REMOVE, {"stream_type": "Subtitle", "languages": ["spa"]})
                port, operation = self.step(b.EXECUTOR)
                self.assertEqual(port, 1)
                dst = self.root / "output"
                operation.run(self.src, dst, self.name)
                self.assertEqual(evaluate(ALREADY_PROCESSED, {}, dst, variables=self.state), expected)
                dst.unlink()

    def test_subtitle_presence_filters_before_and_after_removal(self):
        self.step(b.START)
        model = {"languages":["eng"],"subtitle_type":"Text"}
        self.assertEqual(self.step(b.HAS_SUBTITLES,model),(1,None))
        self.assertEqual(self.step(b.HAS_SUBTITLES,{**model,"subtitle_type":"Image"}),(2,None))
        self.step(b.REMOVE,{"stream_type":"Subtitle","languages":["eng"]})
        self.assertEqual(self.step(b.HAS_SUBTITLES,model),(2,None))
        self.assertEqual(self.step(b.HAS_SUBTITLES,{**model,"include_deleted":True}),(1,None))
        self.assertEqual(self.step(b.HAS_SUBTITLES,{"languages":["spa"]}),(1,None))

    def test_metadata_remover_drops_cover_only(self):
        cover = self.root/"cover.jpg"
        ffmpeg("-f","lavfi","-i","color=red:s=64x64","-frames:v","1",str(cover))
        src = self.root/"covered.mp4"
        ffmpeg("-i",str(self.src),"-i",str(cover),"-map","0:v:0","-map","0:a:0","-map","1:v:0",
               "-c:v","copy","-c:a","aac","-disposition:v:1","attached_pic",str(src))
        streams = info(src)["streams"]
        self.assertEqual(sum(s["disposition"]["attached_pic"] for s in streams),1)
        variables = {}
        def step(kind,model):
            return b.prepare(kind,model,src,src.name,variables)
        step(b.START,{})
        self.assertEqual(step(b.METADATA_REMOVER,{"remove_images":True}),(1,None))
        port,operation = step(b.EXECUTOR,{})
        self.assertEqual(port,1)
        dst = self.root/"without-cover.mp4"
        operation.run(src,dst,src.name)
        self.assertEqual([s["codec_type"] for s in info(dst)["streams"]],["video","audio"])
        def packet_hashes(path,stream):
            return subprocess.check_output(["ffprobe","-v","error","-select_streams",stream,
                "-show_packets","-show_data_hash","sha256","-show_entries","packet=data_hash",
                "-of","csv=p=0",str(path)]).splitlines()
        for stream in ("v:0","a:0"):
            original = packet_hashes(src,stream)
            self.assertTrue(original)
            self.assertEqual(original,packet_hashes(dst,stream))

    def test_remux_with_and_without_attachment_mapping(self):
        attachment = self.root/"notes.txt"
        attachment.write_text("fixture notes")
        source = self.root/"attached.mkv"
        ffmpeg("-i",str(self.src),"-map","0","-c","copy","-attach",str(attachment),
               "-metadata:s:t:0","mimetype=text/plain",str(source))
        for remove in (False,True):
            variables = {}
            def step(kind):
                return b.prepare(kind,{},source,"source.avi",variables)
            step(b.START)
            if remove:
                self.assertEqual(step(b.REMOVE_ATTACHMENTS),(1,None))
            step(b.MKV)
            _,operation = step(b.EXECUTOR)
            dst = self.root/"remux"
            operation.run(source,dst,"source.avi")
            kinds = [s["codec_type"] for s in info(dst)["streams"]]
            expected = ["video","audio","subtitle","subtitle"]
            self.assertEqual(kinds,expected if remove else expected+["attachment"])

    def test_executor_can_reuse_retained_model_after_remux(self):
        self.step(b.START)
        self.assertEqual(self.step(b.EXECUTOR,{"keep_model":True}),(2,None))
        self.step(b.REMOVE,{"stream_type":"Subtitle","languages":["eng"]})
        _,first = self.step(b.EXECUTOR,{"keep_model":True})
        intermediate = self.root/"intermediate"
        name = first.run(self.src,intermediate,self.name)
        self.assertEqual([s["codec_type"] for s in info(intermediate)["streams"]],["video","audio","subtitle"])
        b.prepare(b.REMOVE,{"stream_type":"Subtitle","languages":["spa"]},intermediate,name,self.state)
        _,second = b.prepare(b.EXECUTOR,{},intermediate,name,self.state)
        final = self.root/"final"
        second.run(intermediate,final,name)
        self.assertEqual([s["codec_type"] for s in info(final)["streams"]],["video","audio"])
        self.assertNotIn(b.STATE,self.state)

    def test_executor_refreshes_audio_codec_after_conversion(self):
        for refresh in (None,False,True):
            self.state = {"video.audio.codec":"pcm_s16le"}
            self.step(b.START)
            self.step(b.AUDIO,{"codec":"aac","channels":0,"bitrate":64})
            model = {} if refresh is None else {"refresh_metadata":refresh}
            _,operation = self.step(b.EXECUTOR,model)
            output = self.root/"converted"
            operation.run(self.src,output,self.name)
            self.assertEqual(info(output)["streams"][1]["codec_name"],"aac")
            self.assertEqual(self.state["video.audio.codec"],"pcm_s16le" if refresh is False else "aac")

    def test_set_fps_publishes_track_state_and_filters_only_after_encoder_selection(self):
        self.step(b.START)
        self.assertEqual(self.step(b.SET_FPS, {"fps": 2}), (1, None))
        track, = self.state["FfmpegBuilderModel"]["VideoStreams"]
        self.assertEqual((track["Fps"], track["HasChange"]), (2, True))
        port, operation = self.step(b.EXECUTOR, {"keep_model": True})
        self.assertEqual(port, 1)
        destination = self.root / "fps.mkv"
        command, *_ = operation.command(self.src, destination, None, None)
        self.assertNotIn("fps=fps=2", command)
        self.assertEqual(self.step(b.SET_FPS, {"fps": -1}), (1, None))
        track, = self.state["FfmpegBuilderModel"]["VideoStreams"]
        self.assertEqual((track["Fps"], track["HasChange"]), (-1, False))
        self.assertEqual(self.step(b.EXECUTOR, {"keep_model": True}), (2, None))
        self.step(b.SET_FPS, {"fps": 2})
        self.step(b.VIDEO_ENCODE, {"codec": "h264", "encoder": "CPU", "speed": "ultrafast"})
        port, operation = self.step(b.EXECUTOR)
        self.assertEqual(port, 1)
        command, *_ = operation.command(self.src, destination, None, None)
        self.assertIn("fps=fps=2", command)

    def test_nonzero_start_selects_source_frames(self):
        src = self.root/"changing.mkv"
        ffmpeg("-f","lavfi","-i","testsrc2=s=64x48:r=4:d=3","-c:v","ffv1","-g","1",str(src))
        def frames(path):
            return subprocess.check_output(["ffmpeg","-v","error","-i",str(path),
                "-map","0:v:0","-f","rawvideo","-pix_fmt","yuv420p","-"])
        source = frames(src)
        frame_size = 64*48*3//2
        self.assertEqual(len(source),12*frame_size)
        for duration,count in [(None,8),("00:00:01",4)]:
            variables = {}
            b.prepare(b.START,{},src,src.name,variables)
            model = {"start":"00:00:01"}
            if duration:
                model["duration"] = duration
            self.assertEqual(b.prepare(b.DURATION_START,model,src,src.name,variables),(1,None))
            self.assertEqual(b.prepare(b.EXECUTOR, {"keep_model": True}, src, src.name, variables), (2, None))
            b.prepare(b.CUSTOM_PARAMETERS, {"parameters": "-threads:v 1", "force_encode": True}, src, src.name, variables)
            _,operation = b.prepare(b.EXECUTOR,{},src,src.name,variables)
            output = self.root/"offset.mkv"
            operation.run(src,output,src.name)
            self.assertEqual(frames(output),source[4*frame_size:(4+count)*frame_size])
            self.assertEqual(str(variables["FmpegModelFinalDuration"]),f"00:00:0{count//4}")

    def test_duration_compare_uses_builder_duration_after_cut(self):
        import native_media as media
        self.assertEqual(media.evaluate(media.VIDEO_FILE, {}, self.src, variables=self.state), 1)
        self.step(b.START)
        self.state["video_info.original_duration"] = media.VideoTimeSpan(2)
        self.assertEqual(self.step(b.DURATION_START,{}),(2,None))
        self.assertEqual(self.step(b.DURATION_START,{"duration":"00:00:02"}),(2,None))
        self.assertEqual(self.step(b.DURATION_START, {"start": "-00:00:01"}), (1, None))
        model = self.state["FfmpegBuilderModel"]
        self.assertEqual((model["StartTime"], model["CutDuration"]), ("-00:00:01", "00:00:00"))
        self.assertEqual(self.step(b.EXECUTOR, {"keep_model": True}), (2, None))
        self.assertEqual(self.step(b.DURATION_START,{"duration":"00:00:01"}),(1,None))
        self.step(b.CUSTOM_PARAMETERS, {"parameters": "-threads:v 1", "force_encode": True})
        _,operation = self.step(b.EXECUTOR)
        output = self.root/"shortened"
        progress = []
        operation.on_progress = progress.append
        operation.run(self.src,output,self.name)
        self.assertEqual(progress[0],0)
        self.assertAlmostEqual(progress[-1],50,delta=2)
        self.assertEqual(str(self.state["FmpegModelFinalDuration"]),"00:00:01")
        self.assertEqual(media.evaluate(media.DURATION_COMPARE,{},output,variables=self.state),1)
        del self.state["FmpegModelFinalDuration"]
        self.assertEqual(media.evaluate(media.DURATION_COMPARE,{},output,variables=self.state),2)

    def test_native_trim_clamps_a_prior_negative_start_and_keeps_original_durations(self):
        from native_media import VIDEO_FILE, evaluate

        self.src = self.root / "source-tracks.mkv"
        self.name = self.src.name
        ffmpeg("-f", "lavfi", "-i", "testsrc2=s=160x120:r=4:d=1.5",
               "-f", "lavfi", "-i", "smptebars=s=160x120:r=4:d=3",
               "-map", "0:v", "-map", "1:v", "-c:v", "ffv1",
               "-metadata:s:v:1", "title=Long", str(self.src))
        self.assertEqual(evaluate(VIDEO_FILE, {}, self.src, variables=self.state), 1)
        b.prepare(b.START, {}, self.src, self.name, self.state, require_video_info=True)
        self.assertEqual(self.step(b.DURATION_START, {"start": "-00:00:01", "duration": "00:00:01"}), (1, None))
        self.assertEqual(self.step(b.TRIM_CLIP, {"trim_start": "00:00:00.5"}), (1, None))
        model = self.state["FfmpegBuilderModel"]
        self.assertEqual((model["StartTime"], model["CutDuration"], model["force_encode"]),
                         ("00:00:00.5000000", "00:00:00.5000000", True))

        b.prepare(b.START, {}, self.src, self.name, self.state, require_video_info=True)
        self.assertEqual(self.step(b.LEGACY_TRACK_REMOVER, {"stream_type": "Video", "pattern": "^Long$"}),
                         (1, None))
        self.assertEqual(self.step(b.TRIM_CLIP, {"trim_end": "00:00:02"}), (1, None))
        model = self.state["FfmpegBuilderModel"]
        self.assertEqual((model["StartTime"], model["CutDuration"], model["force_encode"]),
                         ("00:00:00", "00:00:01", True))

    def test_duration_start_still_uses_the_first_source_video_after_track_removal(self):
        source = self.root / "unequal-tracks.mkv"
        ffmpeg("-f", "lavfi", "-i", "testsrc2=s=160x120:r=4:d=1",
               "-f", "lavfi", "-i", "smptebars=s=160x120:r=4:d=3",
               "-map", "0:v", "-map", "1:v", "-c:v", "ffv1",
               "-metadata:s:v:0", "title=Short", str(source))
        self.src, self.name = source, source.name
        self.step(b.START)
        self.assertEqual(self.step(b.LEGACY_TRACK_REMOVER, {"stream_type": "Video", "pattern": "^Short$"}),
                         (1, None))
        self.assertEqual(self.step(b.DURATION_START, {"duration": "00:00:02"}), (2, None))
        self.assertIsNone(self.state["FfmpegBuilderModel"]["CutDuration"])

    def test_native_command_executor_distinguishes_missing_and_empty_strictness(self):
        from native_media import VIDEO_FILE, evaluate

        self.state["UseFFmpegCommand"] = True
        self.assertEqual(evaluate(VIDEO_FILE, {}, self.src, variables=self.state), 1)
        b.prepare(b.START, {}, self.src, self.name, self.state, require_video_info=True)
        self.step(b.DURATION_START, {"duration": "00:00:01"})
        self.assertEqual(self.step(b.EXECUTOR, {"keep_model": True}), (2, None))
        self.step(b.CUSTOM_PARAMETERS, {"parameters": "-threads:v 1", "force_encode": True})
        destination = self.root / "strictness.mkv"
        for settings in ({}, {"strictness": None}):
            with self.subTest(settings=settings):
                _, operation = self.step(b.EXECUTOR, settings)
                with self.assertRaisesRegex(b.NativeMediaFailure, "Object reference not set"):
                    operation.run(self.src, destination, self.name)
                self.assertFalse(destination.exists())
        _, operation = self.step(b.EXECUTOR, {"strictness": ""})
        command, *_ = operation.command(self.src, destination, None, None)
        self.assertEqual(command[command.index("-strict") + 1], "")
        with self.assertRaises(b.NativeMediaFailure) as failure:
            operation.run(self.src, destination, self.name)
        self.assertEqual(failure.exception.reported_reason, "Video encoding failed. See the log for details.")
        _, operation = self.step(b.EXECUTOR, {"strictness": "experimental"})
        operation.run(self.src, destination, self.name)
        self.assertTrue(destination.is_file())

    def test_audio_presence_before_and_after_builder_removal(self):
        from native_media import evaluate, HAS_AUDIO
        self.step(b.START)
        def audio(check_deleted):
            return evaluate(HAS_AUDIO, {"check_f_fmpeg_model":True,"check_deleted":check_deleted},
                            self.src, variables=self.state)
        self.assertEqual((audio(False),audio(True)), (1,1))
        self.step(b.LANGUAGE, {"stream_type":"Audio","language":"eng"})
        self.assertEqual(self.step(b.REMOVE, {"stream_type":"Audio","languages":["eng"]}), (1,None))
        self.assertEqual((audio(False),audio(True)), (2,1))
        self.assertEqual(evaluate(HAS_AUDIO, {}, self.src), 1)
        port, operation = self.step(b.EXECUTOR, {"hardware_decoding":"auto","strictness":"experimental"})
        self.assertEqual(port,1)
        output = self.root/"without-audio"
        operation.run(self.src,output,self.name)
        self.assertEqual(evaluate(HAS_AUDIO, {}, output), 2)

    def test_bit_depth_remux_and_no_change_branch(self):
        self.step(b.START)
        self.step(b.MKV)
        self.assertEqual(self.step(b.EXECUTOR,{"hardware_decoding":False,"strictness":"experimental"}),(2,None))
        with self.assertRaisesRegex(ValueError,"Start"):
            self.step(b.MKV)
        self.step(b.START)
        self.assertEqual(self.step(b.VIDEO,{"codec":"h265 10BIT","encoder":"","bitrate":2500}),(1,None))
        self.assertEqual(self.step(b.AUDIO,{"codec":"aac","pcm_format":"pcm_s16le","channels":0,"bitrate":0,
            "bitrate_per_channel":False,"sample_rate":0,"custom_track_selection":False,"track_selection_options":[]}),(1,None))
        _,operation=self.step(b.EXECUTOR,{"hardware_decoding":"auto","strictness":"experimental","keep_model":False})
        out=self.root/"encoded"
        operation.run(self.src,out,self.name)
        streams=info(out)["streams"]
        self.assertEqual(streams[0]["codec_name"],"hevc")
        self.assertEqual(streams[0]["pix_fmt"],"yuv420p10le")
        self.assertEqual(streams[1]["codec_name"],"aac")
        self.assertFalse(b.supports(b.EXECUTOR,{"keep_model":"true"}))
        self.assertTrue(b.supports(b.AUDIO,{"codec":"aac","custom_track_selection":True}))
        self.assertFalse(b.supports(b.MKV,{"Inject":["-i","/tmp/another-file"]}))

    def test_mp4_remux_no_video_reencode(self):
        source=self.root/"movie.mp4"
        ffmpeg("-i",str(self.src),"-map","0:v:0","-c","copy",str(source))
        self.src,self.name=source,"movie.mp4"
        self.step(b.START)
        self.step(b.MKV)
        _,action=self.step(b.EXECUTOR,{})
        out=self.root/"remuxed"
        self.assertEqual(action.run(source,out,self.name),"movie.mkv")
        self.assertIn("matroska",info(out)["format"]["format_name"])
        def hash_video(path):
            return subprocess.check_output(["ffmpeg","-v","error","-i",str(path),"-map","0:v:0","-c","copy","-f","hash","-"])
        self.assertEqual(hash_video(source),hash_video(out))

    def test_commercial_codec_title_formats(self):
        self.step(b.START)
        model = {"stream_type": "Both", "format": "codec-cc / !codec-cc / codec-cc!"}
        self.step(b.AUDIO, {"codec": "ac3"})
        self.assertEqual(self.step(b.TITLES, model), (1, None))
        _, operation = self.step(b.EXECUTOR)
        dst = self.root / "commercial-codecs"
        operation.run(self.src, dst, self.name)
        streams = info(dst)["streams"]
        self.assertEqual(streams[1]["tags"]["title"], "Dolby Digital / dolby digital / DOLBY DIGITAL")
        self.assertEqual(streams[2]["tags"]["title"], "SUBRIP / subrip / SUBRIP")

    def test_accessibility_titles_survive_intermediate_rename(self):
        src = self.root / "subtitles.mkv"
        ffmpeg("-i", str(self.src), "-map", "0", "-c", "copy", "-metadata:s:s:0", "title=HI SDH",
               "-metadata:s:s:1", "title=Closed Captions", str(src))
        self.src = src
        self.step(b.START)
        self.step(b.TITLES, {"stream_type": "Subtitle", "format": "lang"})
        self.step(b.TITLES, {"stream_type": "Subtitle", "format": "lang / hi / sdh / cc", "separator": " / "})
        _, op = self.step(b.EXECUTOR)
        dst = self.root / "renamed"
        op.run(src, dst, self.name)
        self.assertEqual([s["tags"]["title"] for s in info(dst)["streams"] if s["codec_type"] == "subtitle"],
                         ["English / HI / SDH", "Spanish / CC"])

    def test_title_delimiters_after_empty_field_replacement(self):
        values = {"codec":"H264","fps":"23.98FPS"}
        for template, expected in [("codec/lang/fps","H264 / 23.98FPS"),("codec//fps","H264 / 23.98FPS"),
                                   ("codec/ /fps","H264 / 23.98FPS"),("codec/fps","H264/23.98FPS"),
                                   ("/codec/","/H264/"),("lang / codec / lang","H264"),
                                   ("codec - lang - fps","H264 - - 23.98FPS")]:
            self.assertEqual(b.format_track_title(template," / ",values),expected)

    def test_title_separator_whitespace(self):
        fields = {"codec":"H264","fps":"23.98FPS"}
        for sep, template, expected in [(" ","codec   fps","H264   23.98FPS"),(" ","codec  lang   fps","H264 23.98FPS"),
                                        (" / ","x\t\ty","x\t\ty"),(" -","-codec-","H264-"),("- ","-codec-","-H264")]:
            self.assertEqual(b.format_track_title(template,sep,fields),expected)

    def test_adjacent_title_fields_follow_replacement_order(self):
        fields = {"codec":"H264","fps":"23.98FPS"}
        for template, expected in [("codeclangfps","codeclang23.98FPS"),("codeclang/fps","H264/23.98FPS"),
                                   ("codec/langfps","H264/lang23.98FPS")]:
            self.assertEqual(b.format_track_title(template," / ",fields),expected)

    def test_mixed_frame_rate_title_tokens(self):
        for template, expected in [("fps / !fps","fps / 23.98fps"), ("!fps / fps","23.98fps / fps"),
                                   ("FPS / fps","23.98FPS / 23.98FPS"), ("!FPS / fps","!23.98FPS / 23.98FPS"),
                                   ("FPS","FPS"), ("FPS / !fps / fps","FPS / 23.98fps / fps")]:
            with self.subTest(template=template):
                self.assertEqual(b.format_track_title(template," / ",{"fps":"23.98FPS"}),expected)

    def test_portrait_hdr_resolution_title(self):
        src = self.root / "portrait.mkv"
        ffmpeg("-f", "lavfi", "-i", "color=size=96x1280:rate=24000/1001", "-frames:v", "2",
               "-c:v", "libx264", "-x264-params", "colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc", str(src))
        self.src = src
        self.step(b.START)
        model = {"stream_type": "Video", "format": "resolution / !resolution / dynamicrange / dimensions / fps / pixelformat", "separator":" / "}
        self.assertEqual(self.step(b.TITLES, model), (1, None))
        _, op = self.step(b.EXECUTOR)
        dst = self.root / "portrait-title"
        op.run(src, dst, self.name)
        video = info(dst)["streams"][0]
        self.assertEqual(video["color_transfer"], "smpte2084")
        self.assertEqual(video["tags"]["title"], "HDR / 0x0 / 23.98FPS / NV12")

    def test_commentary_titles_use_original_metadata_after_rename(self):
        source = self.root / "commentary.mkv"
        ffmpeg("-i", str(self.src), "-map", "0", "-c", "copy",
               "-metadata:s:a:0", "title=Director Comments",
               "-metadata:s:s:0", "title=Film TRIVIA",
               "-disposition:s:1", "comment", str(source))
        self.src = source
        self.step(b.START)
        self.step(b.TITLES, {"stream_type": "Both", "format": "renamed"})
        self.step(b.TITLES, {"stream_type": "Both", "format": "main", "commentary_format": "Commentary"})
        _, operation = self.step(b.EXECUTOR)
        output = self.root / "titles.mkv"
        operation.run(source, output, self.name)
        titles = [s.get("tags", {}).get("title") for s in info(output)["streams"]]
        self.assertEqual(titles, [None, "Commentary", "Commentary", "main"])

    def test_mixed_case_title_tokens_require_a_literal_lowercase_field(self):
        self.step(b.START)
        self.step(b.TITLES, {"stream_type": "Subtitle", "format": "lang / LANG / CoDeC",
                             "separator": " / "})
        _, operation = self.step(b.EXECUTOR)
        output = self.root / "case.mkv"
        operation.run(self.src, output, self.name)
        titles = [s["tags"]["title"] for s in info(output)["streams"] if s["codec_type"] == "subtitle"]
        self.assertEqual(titles, ["English / English / CoDeC", "Spanish / Spanish / CoDeC"])

    def test_titles_visit_removed_subtitles_without_restoring_them(self):
        self.step(b.START)
        self.assertEqual(self.step(b.REMOVE,{"stream_type":"Subtitle","languages":["eng","spa"]}),(1,None))
        model = {"stream_type":"Subtitle","format":"Removed"}
        self.assertEqual(self.step(b.TITLES,model),(1,None))
        self.assertEqual(self.step(b.TITLES,model),(2,None))
        _, op = self.step(b.EXECUTOR)
        out = self.root / "without-subtitles.mkv"
        op.run(self.src,out,self.name)
        self.assertEqual([s["codec_type"] for s in info(out)["streams"]],["video","audio"])

    def test_title_logs_include_replacement_and_outcome(self):
        self.step(b.START)
        logs = []
        model = {"stream_type":"Audio","format":"codec"}
        for port in (1,2):
            self.assertEqual(b.prepare(b.TITLES,model,self.src,self.name,self.state,log=logs.append),(port,None))
        self.assertIn("Info: Replaced field 'codec' in 'codec' with 'PCM_S16LE'",logs)
        self.assertIn("Info: Title changed from '' to 'PCM_S16LE'",logs)
        self.assertIn("Info: Changes were made",logs)
        self.assertEqual(logs[-1],"Info: No changes made")

    def test_override_trims_unicode_space_after_removing_empty_groups(self):
        self.assertEqual(b.clean_override_title(",H264,\u3000[]"),"H264")

    def test_title_overrides_are_consumed_one_at_a_time(self):
        self.step(b.START)
        self.state.update(setaudiotitleformat=42, SETSUBTITLETITLEFORMAT="Second")
        self.assertEqual(self.step(b.TITLES,{}),(1,None))
        self.assertNotIn("setaudiotitleformat",self.state)
        self.assertIn("SETSUBTITLETITLEFORMAT",self.state)
        self.state["SetAudioTitleFormat"] = None
        self.assertEqual(self.step(b.TITLES,{}),(1,None))
        self.assertNotIn("SetAudioTitleFormat",self.state)
        self.assertNotIn("SETSUBTITLETITLEFORMAT",self.state)
        _, op = self.step(b.EXECUTOR)
        output = self.root / "overrides.mkv"
        op.run(self.src,output,self.name)
        titles = [s["tags"]["title"] for s in info(output)["streams"] if s["codec_type"] in ("audio","subtitle")]
        self.assertEqual(titles,["42","Second","Second"])

    def test_audio_override_formats_codec_name_and_full_numeric_bitrate(self):
        source = self.root / "audio-codecs.mkv"
        ffmpeg("-i", str(self.src), "-map", "0:v", "-map", "0:a", "-map", "0:a", "-c", "copy",
               "-c:a:0", "ac3", "-b:a:0", "192k", "-c:a:1", "pcm_s24le", "-ar:a:1", "96000",
               str(source))
        self.src = source
        self.step(b.START)
        self.state["SetAudioTitleFormat"] = "{codec} - {bitrate}"
        self.assertEqual(self.step(b.TITLES, {})[0], 1)
        _, operation = self.step(b.EXECUTOR)
        output = self.root / "named.mkv"
        operation.run(source, output, self.name)
        titles = [s["tags"]["title"] for s in info(output)["streams"] if s["codec_type"] == "audio"]
        self.assertEqual(titles, ["Dolby Digital - 192000", "PCM_S24LE - 2304000"])

    def test_clear_default_preserves_subtitle_marked_forced_in_title(self):
        source = self.root / "titled.mkv"
        ffmpeg("-i",str(self.src),"-map","0","-c","copy",
               "-metadata:s:s:0","title= English (FORCED) ","-disposition:s:0","default",
               "-disposition:s:1","0",str(source))
        self.src = source
        self.step(b.START)
        self.assertEqual(self.step(b.CLEAR_DEFAULT,{"leave_forced":True}),(2,None))
        self.assertEqual(self.step(b.CLEAR_DEFAULT,{}),(1,None))

    def test_custom_subtitle_dispositions_preserve_unselected_flags(self):
        source = self.root / "marked.mkv"
        ffmpeg("-i", str(self.src), "-map", "0", "-c", "copy", "-disposition:s:0", "default",
               "-disposition:s:1", "hearing_impaired+default", str(source))
        self.src = source
        self.step(b.START)
        self.step(b.CUSTOM_PARAMETERS, {"parameters": "-disposition:s:1 +forced-default", "force_encode": True})
        _, operation = self.step(b.EXECUTOR)
        output = self.root / "updated.mkv"
        operation.run(source, output, self.name)
        flags = [s["disposition"] for s in info(output)["streams"] if s["codec_type"] == "subtitle"]
        self.assertEqual([(f["default"], f["forced"], f["hearing_impaired"]) for f in flags],
                         [(1, 0, 0), (0, 1, 1)])

    def test_custom_video_options_target_second_video(self):
        source = self.root / "two-video.mkv"
        ffmpeg("-i", str(self.src), "-map", "0:v", "-map", "0:v", "-c", "copy", str(source))
        self.src = source
        self.step(b.START)
        parameters = "-c:v:1 libx264 -pix_fmt:v:1 yuv444p -profile:v:1 high444 -crf:v:1 20.5 -preset:v:1 fast"
        self.step(b.CUSTOM_PARAMETERS, {"parameters": parameters, "force_encode": True})
        _, operation = self.step(b.EXECUTOR)
        output = self.root / "encoded.mkv"
        operation.run(source, output, self.name)
        video = [(s["codec_name"], s["pix_fmt"]) for s in info(output)["streams"]]
        self.assertEqual(video, [("mpeg4", "yuv420p"), ("h264", "yuv444p")])

    def test_custom_parameters_convert_only_second_audio_stream(self):
        source = self.root / "two-audio.mkv"
        ffmpeg("-i", str(self.src), "-map", "0:v", "-map", "0:a", "-map", "0:a", "-c", "copy", str(source))
        self.src = source
        self.step(b.START)
        parameters = "-c:a:1 aac -ar:a:1 32000 -b:a:1 64k"
        self.step(b.CUSTOM_PARAMETERS, {"parameters": parameters, "force_encode": True})
        _, operation = self.step(b.EXECUTOR)
        output = self.root / "converted.mkv"
        operation.run(source, output, self.name)
        audio = [(s["codec_name"], s["sample_rate"]) for s in info(output)["streams"] if s["codec_type"] == "audio"]
        self.assertEqual(audio, [("pcm_s16le", "44100"), ("aac", "32000")])

    def test_native_custom_parameters_precede_generated_track_options(self):
        from native_media import VIDEO_FILE, evaluate

        source = self.root / "native-custom-input.mkv"
        ffmpeg("-i", str(self.src), "-map", "0:v", "-map", "0:a", "-map", "0:a",
               "-map", "0:s", "-c", "copy", "-disposition:s:0", "forced",
               "-disposition:s:1", "default+hearing_impaired", str(source))
        self.src = source
        self.assertEqual(evaluate(VIDEO_FILE, {}, source, variables=self.state), 1)
        self.assertEqual(b.prepare(b.START, {}, source, self.name, self.state, require_video_info=True), (1, None))
        parameters = ('-metadata "title=Pair custom title" -c:a:1 aac -ar:a:1 32000 '
                      '-disposition:s:1 +forced-default')
        self.step(b.CUSTOM_PARAMETERS, {"parameters": parameters, "force_encode": True})
        port, operation = self.step(b.EXECUTOR, {"strictness": "experimental", "refresh_metadata": False})
        self.assertEqual(port, 1)
        output = self.root / "native-custom-output.mkv"
        args, *_ = operation.command(source, output, None, None)
        self.assertLess(args.index("-c:a:1"), args.index("-map"))
        self.assertLess(args.index("-disposition:s:1"), args.index("-disposition:4"))
        operation.run(source, output, self.name)
        result = info(output)
        self.assertEqual(result["format"]["tags"]["title"], "Pair custom title")
        self.assertEqual([(stream["codec_name"], stream["sample_rate"]) for stream in result["streams"]
                          if stream["codec_type"] == "audio"], [("pcm_s16le", "44100")] * 2)
        subtitles = [stream["disposition"] for stream in result["streams"] if stream["codec_type"] == "subtitle"]
        self.assertEqual([(flags["default"], flags["forced"], flags["hearing_impaired"]) for flags in subtitles],
                         [(0, 1, 0), (1, 0, 1)])

    def test_attached_metadata_quotes_defer_failure_until_encoding(self):
        parameters = '-metadata title="Pair first title"'
        with self.assertRaisesRegex(ValueError, "requires a value"):
            b.parse_custom_parameters(parameters)
        with self.assertRaisesRegex(ValueError, "Unsupported custom output option"):
            b.builder_custom_parameters(parameters + " -map 0")
        self.assertEqual(b.builder_custom_parameters('-metadata "title=Pair first title"'),
                         (["-metadata", "title=Pair first title"], False))

        self.step(b.START)
        for force in (True, False):
            self.assertEqual(self.step(b.CUSTOM_PARAMETERS, {"parameters": parameters, "force_encode": force}), (1, None))
        self.assertEqual(self.state["FfmpegBuilderModel"]["CustomParameters"],
                         ["-metadata", "title=", "Pair first title"] * 2)
        self.assertEqual(self.step(b.EXECUTOR, {"keep_model": True}), (2, None))

        self.step(b.CUSTOM_PARAMETERS, {"parameters": "-threads 1", "force_encode": True})
        _, operation = self.step(b.EXECUTOR, {"keep_model": True})
        output = self.root / "invalid-metadata.mkv"
        with patch.object(b, "ffmpeg_with_progress") as render:
            with self.assertRaisesRegex(b.NativeMediaFailure, "quote the complete custom metadata") as failed:
                operation.run(self.src, output, self.name)
            render.assert_not_called()
        self.assertEqual(failed.exception.reported_reason, "Video encoding failed. See the log for details.")
        self.assertFalse(output.exists())

        previous = self.state["FfmpegBuilderModel"]
        corrected = {**previous, "CustomParameters": ["-metadata", "title=Corrected title"]}
        self.assertTrue(b.apply_script_model_edits(self.state, previous, corrected))
        _, operation = self.step(b.EXECUTOR)
        operation.run(self.src, output, self.name)
        self.assertEqual(info(output)["format"]["tags"]["title"], "Corrected title")

    def test_empty_and_detached_metadata_quotes_defer_failure(self):
        cases = (('-metadata title=""', ""), ('-metadata title= "Pair title"', "Pair title"))
        for parameters, value in cases:
            with self.subTest(parameters=parameters):
                with self.assertRaisesRegex(ValueError, "requires a value"):
                    b.parse_custom_parameters(parameters)
                self.assertEqual(b.builder_custom_parameters(parameters), (["-metadata", "title=", value], True))
                with self.assertRaisesRegex(ValueError, "Unsupported custom output option"):
                    b.builder_custom_parameters(parameters + " -map 0")
        self.assertEqual(b.builder_custom_parameters('-metadata "title="'), (["-metadata", "title="], False))

    def test_normalization_matches_source_fields_after_audio_rename(self):
        self.step(b.START)
        self.step(b.TITLES, {"stream_type": "Audio", "format": "Renamed"})
        self.assertEqual(self.step(b.NORMALIZE, {"pattern": "^Renamed:"})[0], 2)
        self.assertEqual(self.step(b.NORMALIZE, {"pattern": "^::pcm_s16le$"})[0], 1)

    def test_six_channel_eac3_already_matches_requested_eight_channels(self):
        source = self.root / "six.mkv"
        ffmpeg("-f", "lavfi", "-i", "anullsrc=r=48000:cl=5.1", "-t", "1", "-c:a", "eac3", str(source))
        self.src = source
        self.step(b.START)
        self.assertEqual(self.step(b.AUDIO, {"codec": "eac3", "channels": 8}), (2, None))
        self.assertEqual(self.step(b.EXECUTOR), (2, None))

    def test_title_uses_selected_codec_with_encoder_override(self):
        self.step(b.START)
        self.state["ac3_codec"] = "ac3_fixed"
        self.step(b.AUDIO, {"codec": "ac3"})
        self.step(b.TITLES, {"stream_type": "Audio", "format": "codec / codec-cc", "separator": " / "})
        _, operation = self.step(b.EXECUTOR)
        audio = next(s for s in operation.plan["streams"] if s["kind"] == "audio")
        self.assertEqual(audio["opts"]["c"], "ac3_fixed")
        self.assertEqual(audio["new_title"], "AC3 / Dolby Digital")

    def test_language_converter_excludes_original_commentary_after_title_change(self):
        source = self.root / "commentary-only.mkv"
        ffmpeg("-i", str(self.src), "-map", "0", "-c", "copy", "-metadata:s:a:0", "language=eng",
               "-metadata:s:a:0", "title=Director comments", str(source))
        self.src = source
        self.step(b.START)
        self.step(b.TITLES, {"stream_type": "Audio", "format": "English"})
        self.assertEqual(self.step(b.AUDIO_LANGUAGE, {"languages": ["eng"], "codec": "flac"}), (2, None))

    def test_five_point_zero_source_qualifies_for_five_point_one_conversion(self):
        source = self.root / "five.mkv"
        ffmpeg("-f", "lavfi", "-i", "anullsrc=r=48000:cl=5.0", "-t", "1", "-c:a", "wavpack",
               "-metadata:s:a:0", "language=eng", str(source))
        self.src = source
        self.step(b.START)
        self.assertEqual(self.step(b.AUDIO_LANGUAGE, {"languages": ["eng"], "codec": "ac3",
                                                     "channels": 6, "remove_others": True})[0], 1)
        _, operation = self.step(b.EXECUTOR)
        output = self.root / "surround.mkv"
        operation.run(source, output, self.name)
        self.assertEqual(info(output)["streams"][0]["channels"], 6)

    def test_distinct_language_requests_can_select_same_source(self):
        self.step(b.START)
        self.step(b.LANGUAGE, {"stream_type": "Audio", "language": "eng"})
        model = {"languages": ["en", "eng", "en"], "codec": "flac", "remove_others": True}
        self.assertEqual(self.step(b.AUDIO_LANGUAGE, model)[0], 1)
        _, operation = self.step(b.EXECUTOR)
        output = self.root / "aliases.mkv"
        operation.run(self.src, output, self.name)
        audio = [s for s in info(output)["streams"] if s["codec_type"] == "audio"]
        self.assertEqual([(s["codec_name"], s["tags"]["language"]) for s in audio], [("flac", "eng")] * 2)

    def test_original_language_aliases_resolve_and_deduplicate(self):
        self.step(b.START)
        self.step(b.LANGUAGE, {"stream_type": "Audio", "language": "spa"})
        model = {"languages": ["{OriginalLanguage}", " ORIGINAL ", "{Orig}"], "codec": "flac", "remove_others": True}
        self.assertEqual(self.step(b.AUDIO_LANGUAGE, model)[0], 2)
        self.state["OriginalLanguage"] = "Spanish"
        self.assertEqual(self.step(b.AUDIO_LANGUAGE, model)[0], 1)
        _, operation = self.step(b.EXECUTOR)
        output = self.root / "original.mkv"
        operation.run(self.src, output, self.name)
        audio = [s for s in info(output)["streams"] if s["codec_type"] == "audio"]
        self.assertEqual([(s["codec_name"], s["tags"]["language"]) for s in audio], [("flac", "spa")])

    def test_language_converter_uses_reference_english_display_name(self):
        source = self.root / "maori.mkv"
        ffmpeg("-i", str(self.src), "-map", "0:a", "-c", "copy", "-metadata:s:a", "language=mri", str(source))
        self.src = source
        self.step(b.START)
        self.step(b.AUDIO_LANGUAGE, {"languages": ["mri"], "codec": "flac", "remove_others": True})
        _, operation = self.step(b.EXECUTOR)
        output = self.root / "converted.mkv"
        operation.run(source, output, self.name)
        tags = info(output)["streams"][0]["tags"]
        language = "mao" if shutil.which("mkvmerge") else "mri"
        self.assertEqual((tags["language"], tags["title"]), (language, "Māori (Mono)"))

    def test_end_credits_color_threshold_matches_rec709_luma(self):
        import native_credits

        width, height = 200, 100
        for name, color, expected in (("red", (179, 0, 0), 0), ("green", (0, 87, 0), 1)):
            frame = self.root / (name + ".ppm")
            pixels = bytearray(width * height * 3)
            for row in range(15, 27):
                start = (row * width + 22) * 3
                pixels[start:start + 90] = bytes(color) * 30
            frame.write_bytes(f"P6\n{width} {height}\n255\n".encode() + pixels)
            with self.subTest(color=name, decoder="configured"):
                self.assertEqual(native_credits.classify(frame), expected)
            with self.subTest(color=name, decoder="ffmpeg"), patch.object(native_credits, "imagemagick", return_value=None):
                self.assertEqual(native_credits.classify(frame), expected)

    def test_end_credits_trims_at_refined_transition_with_padding(self):
        self.src = self.root / "credits.mkv"
        ffmpeg("-f", "lavfi", "-i", "color=black:s=160x120:r=2:d=90,"
               "drawbox=color=white:t=fill:enable='lt(t,30)',drawbox=x=50:y=50:w=60:h=8:color=white:t=fill",
               "-c:v", "ffv1", str(self.src))
        self.step(b.START)
        self.assertEqual(self.step(b.CREDITS, {"min_credits_duration": 61})[0], 2)
        self.assertEqual(self.step(b.CREDITS)[0], 1)
        _, operation = self.step(b.EXECUTOR)
        output = self.root / "shortened.mkv"
        operation.run(self.src, output, self.name)
        self.assertAlmostEqual(float(info(output)["format"]["duration"]), 32, delta=1)

    def test_end_credits_coarse_candidate_counts_last_examined_frame(self):
        from native_credits import candidate

        self.assertEqual(candidate([0, 2]), (-1, 0))
        self.assertEqual(candidate([1, 2]), (0, 2))
        self.assertEqual(candidate([1] * 18 + [2, 0]), (0, 19))

    def test_numeric_channel_title_preserves_unknown_language(self):
        track = {"kind": "audio", "added": False, "source_language": "qzz",
                 "source_title": "", "commentary": False, "codec": "flac",
                 "channels": 10, "layout": "10.0", "index": 0}
        plan = {"streams": [track], "audio_order": [track]}
        model = {"languages": ["qzz"], "codec": "flac", "remove_others": True}
        self.assertTrue(b.add_languages(plan, model, {}))
        self.assertEqual(plan["streams"][0]["new_title"], "qzz (10)")

    def test_same_as_source_preserves_stereo_title_on_language_conversion(self):
        source = self.root / "stereo.mkv"
        ffmpeg("-i", str(self.src), "-map", "0:a", "-ac", "2", "-c:a", "pcm_s16le",
               "-metadata:s:a", "language=eng", str(source))
        self.src = source
        self.step(b.START)
        self.step(b.AUDIO_LANGUAGE, {"languages": ["eng"], "codec": "flac", "channels": 0})
        _, operation = self.step(b.EXECUTOR)
        output = self.root / "stereo-flac.mkv"
        operation.run(source, output, self.name)
        audio = info(output)["streams"]
        self.assertEqual([(s["codec_name"], s["channels"], s["tags"]["title"]) for s in audio if s["codec_name"] == "flac"],
                         [("flac", 2, "English (Stereo)")])

    def test_mono_language_conversion_prefers_two_point_one_over_surround(self):
        source = self.root / "competing.mkv"
        ffmpeg("-f", "lavfi", "-i", "anullsrc=r=48000:cl=5.1",
               "-f", "lavfi", "-i", "anullsrc=r=48000:cl=2.1",
               "-map", "0:a", "-map", "1:a", "-t", "1", "-c:a:0", "ac3", "-c:a:1", "wavpack",
               "-metadata:s:a:0", "language=eng", "-metadata:s:a:1", "language=eng", str(source))
        self.src = source
        self.step(b.START)
        self.step(b.AUDIO_LANGUAGE, {"languages": ["eng"], "codec": "ac3", "channels": 1, "remove_others": True})
        _, operation = self.step(b.EXECUTOR)
        audio = next(s for s in operation.plan["streams"] if s["kind"] == "audio")
        self.assertEqual(audio["index"], 1)
        output = self.root / "mono.mkv"
        operation.run(source, output, self.name)
        stream = info(output)["streams"][0]
        self.assertEqual((stream["codec_name"], stream["channels"]), ("ac3", 1))

    def test_language_converter_added_track_matches_selected_codec(self):
        source = self.root / "stereo-source.mkv"
        ffmpeg("-i", str(self.src), "-map", "0", "-c", "copy", "-c:a", "pcm_s16le", "-ac", "2", str(source))
        self.src = source
        self.step(b.START)
        self.step(b.LANGUAGE, {"stream_type": "Audio", "language": "eng"})
        self.assertEqual(self.step(b.AUDIO_LANGUAGE, {"languages": ["eng"], "codec": "flac", "channels": 1})[0], 1)
        model = {"codec": "aac", "custom_track_selection": True,
                 "track_selection_options": [{"Key": "codec", "Value": "flac"}]}
        self.assertEqual(self.step(b.AUDIO, model)[0], 1)
        _, operation = self.step(b.EXECUTOR)
        output = self.root / "added-track.mkv"
        operation.run(self.src, output, self.name)
        codecs = [s["codec_name"] for s in info(output)["streams"] if s["codec_type"] == "audio"]
        self.assertCountEqual(codecs, ["pcm_s16le", "aac"])

    def test_track_conditions_see_converted_audio_before_executor(self):
        self.step(b.START)
        self.step(b.AUDIO, {"codec": "flac", "channels": 2})
        model = {"codec": "aac", "custom_track_selection": True,
                 "track_selection_options": [{"Key": "codec", "Value": "flac"}, {"Key": "channels", "Value": "2"}]}
        self.assertEqual(self.step(b.AUDIO, model)[0], 1)
        self.assertEqual(self.step(b.AUDIO, model)[0], 2)
        _, operation = self.step(b.EXECUTOR)
        output = self.root / "selected.mkv"
        operation.run(self.src, output, self.name)
        audio = next(s for s in info(output)["streams"] if s["codec_type"] == "audio")
        self.assertEqual((audio["codec_name"], audio["channels"]), ("aac", 2))

    def test_second_audio_conversion_keeps_previously_requested_rate_and_channels(self):
        self.step(b.START)
        self.step(b.AUDIO, {"codec": "flac", "channels": 2, "sample_rate": 32000})
        self.step(b.AUDIO, {"codec": "aac"})
        _, operation = self.step(b.EXECUTOR)
        output = self.root / "chained.mkv"
        operation.run(self.src, output, self.name)
        audio = next(s for s in info(output)["streams"] if s["codec_type"] == "audio")
        self.assertEqual((audio["codec_name"], audio["channels"], audio["sample_rate"]), ("aac", 2, "32000"))

    def test_audio_conversion_writes_effective_per_channel_bitrate_tag(self):
        self.step(b.START)
        self.step(b.AUDIO, {"codec": "ac3", "channels": 2, "bitrate": 96, "bitrate_per_channel": True})
        _, operation = self.step(b.EXECUTOR, {"refresh_metadata": False})
        output = self.root / "bitrate.mkv"
        operation.run(self.src, output, self.name)
        audio = next(s for s in info(output)["streams"] if s["codec_type"] == "audio")
        self.assertEqual((audio["channels"], audio["tags"]["BPS"]), (2, "192000"))

    @unittest.skipUnless(shutil.which("mkvmerge"), "Requires mkvmerge")
    def test_executor_refreshes_matroska_statistics_after_audio_filter(self):
        self.src = self.root / "audio-only.mkv"
        ffmpeg("-f", "lavfi", "-i", "sine=frequency=700:sample_rate=48000:duration=2",
               "-c:a", "pcm_s16le", "-metadata:s:a:0", "language=fra", str(self.src))
        for refresh in (True, False):
            with self.subTest(refresh=refresh):
                self.step(b.START)
                self.assertEqual(self.step(b.NORMALIZE), (1, None))
                _, operation = self.step(b.EXECUTOR, {"refresh_metadata": refresh})
                output = self.root / f"normalized-{refresh}.mkv"
                operation.run(self.src, output, self.name)
                audio, = info(output)["streams"]
                self.assertEqual(audio["codec_name"], "pcm_s16le")
                self.assertEqual(audio["tags"]["language"], "fre" if refresh else "fra")
                if refresh:
                    self.assertEqual(audio["tags"]["NUMBER_OF_BYTES"], "192000")
                    self.assertAlmostEqual(int(audio["tags"]["BPS"]), 768000, delta=1000)
                else:
                    self.assertNotIn("NUMBER_OF_BYTES", audio["tags"])

    def test_automatic_ac3_channels_on_five_channel_audio(self):
        source = self.root / "surround.mkv"
        ffmpeg("-f", "lavfi", "-i", "anullsrc=r=48000:cl=5.0", "-t", "1", "-c:a", "pcm_s16le", str(source))
        self.src = source
        self.step(b.START)
        self.step(b.AUDIO, {"codec": "ac3", "channels": 1000})
        _, operation = self.step(b.EXECUTOR)
        output = self.root / "automatic.mkv"
        operation.run(source, output, self.name)
        audio = info(output)["streams"][0]
        self.assertEqual((audio["codec_name"], audio["channels"]), ("ac3", 4))

    def test_audio_convert_uses_configured_ac3_encoder(self):
        self.step(b.START)
        self.state["ac3_codec"] = "ac3_fixed"
        self.step(b.AUDIO, {"codec": "ac3", "bitrate": 192})
        _, operation = self.step(b.EXECUTOR)
        audio = next(s for s in operation.plan["streams"] if s["kind"] == "audio")
        self.assertEqual(audio["opts"]["c"], "ac3_fixed")
        encoders = subprocess.check_output(["ffmpeg", "-hide_banner", "-encoders"], stderr=subprocess.DEVNULL)
        if b" ac3_fixed " not in encoders:
            self.skipTest("Requires the fixed-point AC3 encoder")
        output = self.root / "fixed.mkv"
        operation.run(self.src, output, self.name)
        audio = next(s for s in info(output)["streams"] if s["codec_type"] == "audio")
        self.assertEqual(audio["codec_name"], "ac3")

    def test_missing_audio_codec_is_checked_after_track_selection(self):
        self.step(b.START)
        unmatched = {"custom_track_selection": True, "track_selection_options": [{"Key": "codec", "Value": "opus"}]}
        self.assertEqual(self.step(b.AUDIO, unmatched), (2, None))
        with self.assertRaisesRegex(ValueError, "requires a codec"):
            self.step(b.AUDIO, {})
        self.step(b.TRACK_REMOVER, {"stream_type": "Audio"})
        self.assertEqual(self.step(b.AUDIO, {"codec": None}), (2, None))

    def test_audio_convert_accepts_mixed_case_codec_in_imported_model(self):
        self.step(b.START)
        model = {"codec": "FlAc", "sample_rate": 32000}
        self.assertEqual(self.step(b.AUDIO, model)[0], 1)
        self.assertEqual(model["codec"], "FlAc")
        _, operation = self.step(b.EXECUTOR)
        output = self.root / "mixed-case.mkv"
        operation.run(self.src, output, self.name)
        audio = next(s for s in info(output)["streams"] if s["codec_type"] == "audio")
        self.assertEqual((audio["codec_name"], audio["sample_rate"]), ("flac", "32000"))

    def test_documented_track_title_example(self):
        self.step(b.START)
        self.step(b.LANGUAGE,{"stream_type":"Both","language":"eng"})
        model={"stream_type":"Both","format":"lang / codec / channels","separator":" / ","commentary_format":"Commentary"}
        self.assertEqual(self.step(b.TITLES,model),(1,None))
        self.assertEqual(self.step(b.TITLES,model),(2,None))
        _,operation=self.step(b.EXECUTOR)
        out=self.root/"titles"
        operation.run(self.src,out,self.name)
        titles=[s.get("tags",{}).get("title") for s in info(out)["streams"]]
        self.assertEqual(titles,[None,"English / PCM_S16LE / Mono","English / SUBRIP","Spanish / SUBRIP"])

    def test_deferred_black_bars_and_silence(self):
        source=self.root/"bars"
        ffmpeg("-f","lavfi","-i","color=red:s=96x64:r=2:d=65","-f","lavfi","-i","sine=d=58",
               "-vf","pad=96:96:0:16:black","-af","apad=pad_dur=7","-c:v","mpeg4","-c:a","pcm_s16le",
               "-f","matroska",str(source))
        self.src=source
        self.step(b.START)
        self.assertEqual(self.step(b.CROP,{"cropping_threshold":100}),(2,None))
        self.assertEqual(self.step(b.CROP,{"cropping_threshold":10}),(1,None))
        self.assertEqual(self.step(b.TRIM,{"minimum_silence_duration":5,"silence_threshold_db":-30}),(1,None))
        _,operation=self.step(b.EXECUTOR)
        dst=self.root/"cropped"
        operation.run(source,dst,self.name)
        data=info(dst)
        self.assertEqual((data["streams"][0]["width"],data["streams"][0]["height"]),(96,64))
        self.assertAlmostEqual(float(data["format"]["duration"]),58,delta=0.6)

    def test_trim_silence_uses_the_default_audio_stream(self):
        self.src = self.root / "silence-on-default.mkv"
        ffmpeg("-f", "lavfi", "-i", "color=red:s=160x120:r=2:d=12",
               "-f", "lavfi", "-i", "sine=r=8000:d=12",
               "-f", "lavfi", "-i", "sine=r=8000:d=6,apad=pad_dur=6",
               "-map", "0:v", "-map", "1:a", "-map", "2:a", "-c:v", "ffv1", "-c:a", "pcm_s16le",
               "-disposition:a:0", "0", "-disposition:a:1", "default", str(self.src))
        self.step(b.START)
        self.assertEqual(self.step(b.TRIM), (1, None))
        self.assertAlmostEqual(self.state["video_info.duration"], 6, places=2)

    def test_normalize_standard_target_and_legacy_two_pass(self):
        for settings in ({"all_audio":False,"pattern":None,"not_matching":False,"mode":2},
                         {"all_audio":False,"TwoPass":True,"pattern":None,"not_matching":False}):
            with self.subTest(settings=settings):
                self.step(b.START)
                self.assertEqual(self.step(b.NORMALIZE,settings),(1,None))
                _,operation=self.step(b.EXECUTOR)
                out=self.root/"normalized"
                operation.run(self.src,out,self.name)
                measurement=subprocess.run(["ffmpeg","-nostdin","-hide_banner","-i",str(out),"-map","0:a:0","-af",
                      "loudnorm=print_format=json","-f","null","-"],capture_output=True,check=True)
                log=measurement.stderr.decode()
                observed,_=json.JSONDecoder().raw_decode(log[log.rindex("{"):])
                self.assertAlmostEqual(float(observed["input_i"]),-14,delta=1)

    def test_cpu_simple_presets_in_three_elements(self):
        cases=[("h265",6,2,22,"slow","Main"),("h265",4,3,26,"medium","Main"),
               ("h265 10BIT",2,3,28,"medium","Main 10")]
        for codec,quality,speed,crf,preset,profile in cases:
            with self.subTest(codec=codec,quality=quality,speed=speed):
                self.step(b.START)
                model=dict(codec=codec,encoder="CPU",quality=quality,speed=speed)
                self.assertEqual(self.step(b.SIMPLE,model),(1,None))
                _,op=self.step(b.EXECUTOR)
                opts=op.plan["streams"][0]["opts"]
                self.assertEqual((opts["c"],opts["crf"],opts["preset"]),("libx265",str(crf),preset))
                out=self.root/"simple"
                op.run(self.src,out,self.name)
                stream=info(out)["streams"][0]
                self.assertEqual((stream["codec_name"],stream["profile"]),("hevc",profile))
                encoded=out.read_bytes()
                if b"x265 (build " in encoded:
                    self.assertIn(f"rc=crf crf={crf}.0 ".encode(),encoded)
