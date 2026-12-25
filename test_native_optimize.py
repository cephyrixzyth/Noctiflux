from contextlib import closing
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import native_builder as builder

MOVIE=dict(codec="hevc",encoder="",mode=0,max_size_percent=90,min_vmaf=93,max_bitrate=10000,
           samples=3,sample_length_seconds=20,quality_lower_bound=15,quality_upper_bound=25,vmaf_fps=0,
           max_iterations=5,encoder_speed=-1,force_codec=True,quality=1)
TV={**MOVIE,"codec":"hevc-10bit","quality":-1}
YOUTUBE=dict(codec="hevc",force_codec=True,encoder="",mode=0,max_size_percent=90,max_bitrate_sd=1000,
             max_bitrate720=2500,max_bitrate1080=7500,max_bitrate4k=12000,min_vmaf=90,vmaf_fps=15,
             max_iterations=2,quality_lower_bound=17,quality_upper_bound=25,samples=1,sample_length_seconds=6,encoder_speed=0)


def mock_sample_extraction():
    def extract(source, stream, start, windows, folder, extension, *, ffmpeg="ffmpeg", cancelled=None):
        return dict.fromkeys(windows, source)

    return patch("native_optimize.extract_sample_files", side_effect=extract)


class OptimizedEncodeTests(unittest.TestCase):
    def test_optimizer_resolves_separate_encoding_and_scoring_tools(self):
        from native_optimize import encoder_executable, vmaf_executable

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            encoder = root / "custom FFmpeg"
            encoder.touch()
            scorer = root / "specified scorer"
            variables = {"FFmpeg": f" {encoder} ", "FFmpegVMAF": str(scorer)}
            self.assertEqual(encoder_executable(variables), str(encoder))
            self.assertEqual(vmaf_executable(variables, str(encoder)), str(scorer))
            with self.assertRaisesRegex(ValueError, "FFmpeg does not exist"):
                encoder_executable({"FFmpeg": str(root / "missing encoder")})
            with patch("media_ops.STATIC_VMAF_BINARIES", (str(root / "missing static"),)):
                self.assertEqual(vmaf_executable({}, str(encoder)), str(encoder))

    def test_vmaf_automatic_threads_follow_worker_overrides_and_custom_threads(self):
        from native_optimize import vmaf_thread_count

        with (patch("os.process_cpu_count", return_value=8, create=True), patch.dict(os.environ, {"CPU_THREADS": ""})):
            self.assertEqual(vmaf_thread_count({}), 2)
            self.assertEqual(vmaf_thread_count({"cputhreads": "18.9"}), 4)
            with patch.dict(os.environ, {"CPU_THREADS": "26"}):
                self.assertEqual(vmaf_thread_count({"CpuThreads": 48}), 6)
                self.assertEqual(vmaf_thread_count({"CpuThreads": 48}, 7), 7)

    def test_vmaf_scoring_uses_the_rounded_source_rate_and_reference_pixel_formats(self):
        from native_optimize import vmaf_options
        track = dict(parsed_fps=29.97, source_fps="30000/1001", width=2160, height=3840, pix="yuv420p10le")
        cases = (
            ("hevc", "libx265", 0, 30, "p010le"),
            ("hevc-8bit", "libx265", 15, 15, "nv12"),
            ("av1", "libsvtav1", 0, 30, "nv12"),
            ("av1-10bit", "libsvtav1", 0, 30, "yuv420p10le"),
        )
        for codec, encoder, override, fps, pixel in cases:
            with self.subTest(codec=codec):
                self.assertEqual(vmaf_options(track, {"c":encoder}, {"codec":codec,"vmaf_fps":override}),
                                 dict(fps=fps,threads=0,four_k=True,pixel_format=pixel))

    def test_low_workshop_score_uses_local_scoring_without_staging_the_sample_again(self):
        from types import SimpleNamespace
        from native_optimize import measure_candidate
        with tempfile.TemporaryDirectory() as folder:
            candidate = Path(folder) / "candidate.mkv"
            reference = Path(folder) / "reference.mkv"
            track = dict(index=2, width=160, height=90, parsed_fps=24, pix="yuv420p")
            def run(args, *, cancelled=None, stderr=subprocess.PIPE):
                if args[-1] in (str(candidate), str(reference)):
                    Path(args[-1]).write_bytes(b"sample")
                return SimpleNamespace(stdout=b"VMAF score: 98.5\n", stderr=b"")
            with (patch("native_optimize.run", side_effect=run) as invoke,
                  patch("native_optimize.planned_video_filters", return_value=[]),
                  patch("compute.configured", return_value=True),
                  patch("compute.request", return_value={"score":0.05}) as request):
                statuses = []
                result = measure_candidate(Path("original.mkv"), track, 2, 1, candidate,
                                           {"c":"libx264"}, {}, encode_ffmpeg="/opt/encoder", score_ffmpeg="/opt/scorer",
                                           on_status=statuses.append)
            self.assertEqual(result, (98.5, 6))
            self.assertEqual(statuses, ["Encoding Segment", "Computing VMAF for Segment"])
            request.assert_called_once_with("vmaf", dict(fps=24,threads=0,four_k=False,pixel_format="nv12"),
                                            reference, candidate)
            commands = [call.args[0] for call in invoke.call_args_list]
            self.assertEqual(len(commands), 3)
            self.assertEqual([command[0] for command in commands[:-1]], ["/opt/encoder", "/opt/encoder"])
            self.assertEqual(commands[-1][0], "/opt/scorer")
            self.assertIn(str(reference), commands[-1])
            self.assertNotIn("original.mkv", commands[-1])
            self.assertEqual(invoke.call_args.kwargs["stderr"], subprocess.STDOUT)

    def test_optimizer_reports_unparseable_vmaf_from_the_scoring_executable(self):
        from types import SimpleNamespace
        from native_optimize import measure_candidate

        with tempfile.TemporaryDirectory() as directory:
            candidate = Path(directory) / "sample.mkv"
            track = dict(index=0, width=160, height=96, pix="yuv420p")
            for output in (b"No score", b"VMAF score: 1.2.3"):
                with self.subTest(output=output):
                    def run(command, **kwargs):
                        if command[-1] != "-":
                            Path(command[-1]).write_bytes(bytes(1024))
                        return SimpleNamespace(stdout=output)

                    with (patch("native_optimize.run", side_effect=run),
                          patch("native_optimize.compute.configured", return_value=False),
                          self.assertRaisesRegex(ValueError, "^Failed to parse VMAF score from ffmpeg output\\.$")):
                        measure_candidate(Path("source.mkv"), track, 0, 2, candidate, {"c": "libx264"}, {})

    def test_vmaf_statistic_serializes_the_shipped_field_shape(self):
        from native_optimize import vmaf_statistic
        trial = dict(vmaf=98.06196594238281, encoder="libx264", quality=22, evaluations=2,
                     width=1440, height=2560)
        self.assertEqual(vmaf_statistic(trial, 1.2345678, 24.404081344604492, True),
                         '{"Vmaf":98.061966,"Encoder":"libx264","Forced":true,"Quality":22,'
                         '"Time":"00:00:01.2345678","EstimatedSizePercent":24.404081,'
                         '"Evaluations":2,"Resolution":"1440p"}')

    def test_vmaf_size_statistic_averages_the_selected_sample_ratios(self):
        from native_optimize import extract_sample_files, sampled_size_percent
        output_sizes = iter((100, None, 300))

        def remux(command, *, cancelled=None):
            size = next(output_sizes)
            if size is None:
                raise ValueError("Sample could not be remuxed")
            Path(command[-1]).write_bytes(bytes(size))

        windows = [(0, 1), (2, 1), (5, 3)]
        with tempfile.TemporaryDirectory() as directory, patch("native_optimize.run", side_effect=remux) as run:
            samples = extract_sample_files(Path("fixture.mp4"), 1, 3, windows, Path(directory), "mp4")
            self.assertEqual(list(samples), [windows[0], windows[2]])
            self.assertTrue(all(path.suffix == ".mp4" for path in samples.values()))
            score = sampled_size_percent([(windows[0], 50), (windows[2], 30)],
                                         {window: path.stat().st_size for window, path in samples.items()})
        self.assertEqual(score, 30)
        commands = [call.args[0] for call in run.call_args_list]
        self.assertEqual([command[command.index("-ss") + 1] for command in commands], ["3", "5", "8"])
        self.assertTrue(all(command[command.index("-map") + 1] == "0:1" for command in commands))

    def test_compression_search_rounds_bounds_and_the_vmaf_acceptance_score(self):
        from native_optimize import optimize

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "input.mkv"
            source.write_bytes(bytes(10_000))
            for lower, upper, expected in ((19.1, 19.1, [19]), (20.25, 19.1, [20, 19.5])):
                with self.subTest(lower=lower, upper=upper):
                    track = dict(kind="video", picture=False, index=0, duration=200, codec="ffv1",
                                 pix="yuv420p", width=640, height=360)
                    plan = dict(path=str(source), streams=[track], duration=200, optimizer_source_bitrate=4000)
                    model = dict(mode=3, codec="h264", encoder="CPU", min_vmaf=95, max_iterations=1,
                                 compression_lower_bound=lower, compression_upper_bound=upper,
                                 samples=2, samples_tested=2)
                    variables = {}
                    with (mock_sample_extraction(),
                          patch("native_optimize.measure_candidate",
                                side_effect=[(95, 50), (94.99999237060547, 50)] * len(expected)) as measure):
                        self.assertTrue(optimize(plan, model, variables))
                    self.assertEqual(variables["OptimizedValue"], expected[-1])
                    self.assertEqual(track["optimizer_trial"][1]["vmaf"], 95)
                    self.assertEqual([float(call.args[5]["crf"]) for call in measure.call_args_list],
                                     [quality for quality in expected for _ in range(2)])

    def test_qsv_fallback_uses_the_same_quality_option_for_trials_and_output(self):
        from native_optimize import optimize

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "input.mkv"
            source.write_bytes(bytes(10_000))
            for mode in ("q", "global_quality"):
                with self.subTest(mode=mode):
                    track = dict(kind="video", picture=False, index=0, duration=2, codec="ffv1",
                                 pix="yuv420p", width=640, height=360, source_fps="24")
                    plan = dict(path=str(source), streams=[track], duration=2,
                                optimizer_source_bitrate=4000, gpu_index=2)
                    model = dict(mode=3, codec="h264", encoder="Intel QSV", min_vmaf=95, max_iterations=1,
                                 compression_lower_bound=18, compression_upper_bound=18)
                    with (mock_sample_extraction(),
                          patch("native_optimize.qsv_quality_option", return_value=mode) as probe,
                          patch("native_optimize.measure_candidate", return_value=(98, 1000)) as measure):
                        self.assertTrue(optimize(plan, model, {}))
                    probe.assert_called_once_with("ffmpeg", "h264_qsv", 2)
                    self.assertEqual(measure.call_args.args[5], track["opts"])
                    self.assertEqual(track["opts"][mode], "18")
                    self.assertEqual("look_ahead" in track["opts"], mode=="global_quality")
                    self.assertEqual("look_ahead_depth" in track["opts"], mode=="global_quality")

    def test_secondary_qsv_sample_commands_choose_the_platform_device_and_preserve_filters(self):
        from native_optimize import sample_device_options

        track = dict(gpu_index=2, pix="yuv420p")
        options = dict(c="h264_qsv", pix_fmt="nv12")
        with patch("native_optimize.sys.platform", "linux"):
            args, filters, omit_format = sample_device_options(track, options, "", True)
            self.assertEqual(args, ["-init_hw_device", "qsv=gpu:hw_any,child_device=/dev/dri/renderD129",
                                    "-hwaccel", "qsv", "-hwaccel_output_format", "nv12"])
            self.assertEqual(filters, "")
            self.assertTrue(omit_format)
            args, filters, omit_format = sample_device_options(track, options, "crop=640:360:0:0", True)
            self.assertEqual(args[-2:], ["-filter_hw_device", "gpu"])
            self.assertNotIn("-hwaccel", args)
            self.assertEqual(filters, "crop=640:360:0:0,format=nv12,hwupload=extra_hw_frames=64")
            self.assertTrue(omit_format)
        with patch("native_optimize.sys.platform", "win32"):
            args, _, _ = sample_device_options(track, options, "", True)
            self.assertEqual(args[:2], ["-init_hw_device", "qsv=gpu:1"])

    def test_vaapi_sample_upload_uses_nv12_and_preserves_final_ten_bit_format(self):
        from native_optimize import sample_device_options

        track = dict(gpu_index=2, pix="yuv420p10le")
        options = dict(c="hevc_vaapi", pix_fmt="p010le", profile="main10")
        args, filters, omit_format = sample_device_options(track, options, "crop=640:360:0:0", True)
        self.assertEqual(args, ["-hwaccel", "vaapi", "-vaapi_device", "/dev/dri/renderD129"])
        self.assertEqual(filters, "crop=640:360:0:0,format=nv12,hwupload")
        self.assertTrue(omit_format)
        self.assertEqual(options["pix_fmt"], "p010le")
        self.assertEqual(options["profile"], "main10")

        track.update(gpu_index=0, device="/dev/dri/renderD141")
        args, filters, omit_format = sample_device_options(track, options, "", False)
        self.assertEqual(args, ["-vaapi_device", "/dev/dri/renderD141"])
        self.assertEqual(filters, "format=nv12,hwupload")
        self.assertTrue(omit_format)

    def test_optimizer_automatic_encoder_probes_in_reference_order(self):
        from native_optimize import automatic_encoder

        with (patch("native_optimize.sys.platform", "linux"),
              patch("native_convert.hardware_available", side_effect=[False, True]) as probe):
            self.assertEqual(automatic_encoder("hevc", {"noNVIDIA": True}, "/tools/ffmpeg", 3), "AMD AMF")
        self.assertEqual([call.args[0] for call in probe.call_args_list], [13, 12])
        self.assertEqual(probe.call_args_list[0].kwargs["probe_options"],
                         ("-global_quality", "28", "-load_plugin", "hevc_hw"))
        self.assertTrue(all(call.kwargs["gpu_index"]==3 and call.kwargs["ffmpeg"]=="/tools/ffmpeg"
                            for call in probe.call_args_list))

    def test_vmaf_preview_logs_each_failure_and_reports_when_no_samples_score(self):
        from native_optimize import optimize

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "input.mkv"
            source.write_bytes(bytes(1024))
            for failures in [("sample encoder failed",), ("sample encoder failed", "sample scorer failed")]:
                with self.subTest(samples=len(failures)):
                    track = dict(kind="video", picture=False, index=0, width=192, height=128,
                                 duration=210, codec="ffv1", pix="yuv420p")
                    plan = dict(path=str(source), streams=[track], duration=210, optimizer_source_bitrate=4000)
                    model = dict(mode=3, codec="h264", encoder="CPU", force_codec=True,
                                 samples=len(failures), sample_length_seconds=2)
                    messages = []
                    variables = {}
                    with (mock_sample_extraction(),
                          patch("native_optimize.measure_candidate", side_effect=[ValueError(message) for message in failures]),
                          self.assertLogs("native_optimize", level="WARNING"),
                          self.assertRaisesRegex(ValueError, "^Failed to compute VMAF for the samples$")):
                        optimize(plan, model, variables, log=messages.append)
                    self.assertEqual([message for message in messages if message.startswith("Failed computing VMAF:")],
                                     [f"Failed computing VMAF: {message}" for message in failures])
                    self.assertEqual(variables, {})
                    self.assertNotIn("opts", track)

    def test_compression_search_reuses_the_preview_at_the_rounded_midpoint(self):
        from native_optimize import optimize

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "input.mkv"
            source.write_bytes(bytes(10_000))
            track = dict(kind="video", picture=False, index=0, duration=2, codec="ffv1",
                         pix="yuv420p", width=640, height=360)
            plan = dict(path=str(source), streams=[track], duration=2, optimizer_source_bitrate=4000)
            model = dict(mode=3, codec="h264", encoder="CPU", min_vmaf=95, max_iterations=2,
                         compression_lower_bound=19.25, compression_upper_bound=20.25)
            variables = {}
            with (mock_sample_extraction(),
                  patch("native_optimize.measure_candidate",
                        return_value=(96, 50)) as measure):
                self.assertTrue(optimize(plan, model, variables))
            self.assertEqual([float(call.args[5]["crf"]) for call in measure.call_args_list], [20])
            self.assertEqual(variables["OptimizedValue"], 20)
            self.assertEqual(track["optimizer_trial"][1]["evaluations"], 1)

    def test_manual_optimizer_accepts_a_descending_bitrate_range(self):
        from native_optimize import manual_options

        template = "libx264 -b:v {compression}k"
        model = dict(mode=3, codec="h264", encoder="CPU", force_codec=True, min_vmaf=90, samples=1,
                     compression_lower_bound=14000, compression_upper_bound=1000, max_iterations=2)
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "input.mkv"
            source.write_bytes(bytes(1024))
            track = dict(kind="video", picture=False, index=0, duration=2, codec="ffv1",
                         pix="yuv420p", width=640, height=360)
            plan = dict(path=str(source), streams=[track], duration=2, optimizer_source_bitrate=4000, dirty=False)
            variables = {builder.STATE: plan}
            with (mock_sample_extraction(),
                  patch("native_optimize.measure_candidate", return_value=(96, 100)) as measure):
                self.assertEqual(
                    builder.prepare(builder.OPTIMIZED_MANUAL, {**model, "encoding_parameters": template},
                                    source, source.name, variables),
                    (1, None),
                )
            self.assertEqual([call.args[5]["b"] for call in measure.call_args_list], ["7500k", "4250k"])
            self.assertEqual(track["opts"]["b"], "4250k")
        rendered = manual_options("hevc_videotoolbox -b:v #compression#k -x265-params pass=1", 7500, "medium")
        self.assertEqual(rendered["x265-params"], "pass=1")

    def test_cancelled_size_measurement_leaves_optimization_uncommitted(self):
        from file_properties import ACCESS
        from native_optimize import optimize
        from unittest.mock import Mock
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "original.mkv"
            source.write_bytes(bytes(1000))
            track = dict(kind="video", picture=False, index=0, duration=2, codec="ffv1",
                         pix="yuv420p", width=640, height=360, opts={"c":"copy"})
            plan = dict(path=str(source), duration=2, streams=[track], optimizer_source_bitrate=4000)
            record = Mock()
            variables = {ACCESS:record, "OptimizedValue":91}
            model = dict(mode=3, codec="h264", encoder="CPU", min_vmaf=85, max_iterations=1)
            with (mock_sample_extraction(), patch("native_optimize.measure_candidate", return_value=(95, 100)),
                  patch("native_optimize.sampled_size_percent", side_effect=InterruptedError)):
                with self.assertRaises(InterruptedError):
                    optimize(plan, model, variables, cancelled=lambda:False)
            self.assertEqual(track["opts"], {"c":"copy"})
            self.assertNotIn("optimizer_trial", track)
            self.assertEqual(variables, {ACCESS:record, "OptimizedValue":91})
            record.assert_not_called()

    def test_progress_uses_the_selected_sample_count_for_each_trial(self):
        from native_optimize import optimize
        from reporting import valid_step_percent
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "original.mkv"
            source.write_bytes(bytes(1000))
            track = dict(kind="video", picture=False, index=0, duration=205, codec="ffv1",
                         pix="yuv420p", width=640, height=360)
            plan = dict(path=str(source), duration=205, streams=[track], optimizer_source_bitrate=4000)
            model = dict(mode=3, codec="h264", encoder="CPU", min_vmaf=85, max_iterations=2,
                         quality_lower_bound=16, quality_upper_bound=24, samples=3, samples_tested=2)
            details, progress = [], []

            def measure(*args, size_only=False, on_status=None, **kwargs):
                if size_only:
                    return 10
                on_status("Encoding Segment")
                return 95, 10

            with (mock_sample_extraction(),
                  patch("native_optimize.measure_candidate", side_effect=measure)):
                self.assertTrue(optimize(plan, model, {}, on_progress=progress.append,
                                         on_step_info=lambda name,value: details.append((name,value))))
            self.assertTrue(all(map(valid_step_percent, progress)))
            self.assertEqual(progress, [33.333335876464844, 66.66667175292969, 100, 50, 100])
            self.assertEqual([value for name,value in details if name=="Optimizing"], [
                "Extracting Samples", "Testing Compression 20.0 (1 of 3)",
                "Testing Compression 20.0 (2 of 3)", "Testing Compression 20.0 (3 of 3)",
                "Testing Compression 22.0 (1 of 2)", "Testing Compression 22.0 (2 of 2)",
            ])
            self.assertEqual([value for name,value in details if name=="Status"], ["Encoding Segment", None] * 5)

    def test_representative_samples(self):
        from native_optimize import representative_samples
        self.assertEqual(representative_samples([81,92,95,97],2),[1,2])
        self.assertEqual(representative_samples([99,93.6,99,99],1),[1])
        self.assertEqual(representative_samples([99,93.5,99,99],1),[0])
        self.assertEqual(representative_samples([90,94,95],3),[0,1,2])
        self.assertEqual(representative_samples([92, 96, 96.00000762939453, 100], 3), [0, 1, 2])

    def test_reference_sample_windows(self):
        from native_optimize import sample_windows
        for duration,count,length,expected in [
            (29,4,5,[(0,29)]),(30,4,5,[(5,20)]),(59,1,5,[(19.5,20)]),
            (60,1,30,[(18,30),(36,30)]),(180,3,40,[(0,180)]),
            (200,3,20,[(70,20),(100,20),(130,20)])]:
            self.assertEqual(sample_windows(duration,length,count),expected)

    def test_reference_trial_preference(self):
        from native_optimize import trial_rank
        def selected(trials,inverse=False):
            return max(trials,key=lambda t:trial_rank(*t,1000,900,95,inverse))
        trials=[(20,96,850),(25,95,870),(30,99,970)]
        self.assertEqual(selected(trials),trials[1])
        self.assertEqual(selected(trials,True),trials[0])
        trials=[(20,92,840),(25,94,880),(30,98,900)]
        self.assertEqual(selected(trials),trials[1])
        trials=[(20,92,950),(25,94,980),(30,98,1010)]
        self.assertEqual(selected(trials),trials[1])
        self.assertEqual(selected([(20,99,1100),(30,96,1050)]),(30,96,1050))

    def test_imported_size_and_quality_values(self):
        from native_optimize import automatic_settings,normalized_settings,validate
        for size,expected in [(0,90),(0.5,90),(99.5,99.5),(105,100)]:
            self.assertEqual(normalized_settings({"max_size_percent":size})["max_size_percent"],expected)
        self.assertEqual(normalized_settings({"mode":3,"min_vmaf":0})["min_vmaf"],95)
        validate({"mode":3,"min_vmaf":101})
        for spelling in ("Mac Video Toolbox","Mac VideoToolbox"):
            self.assertEqual(normalized_settings({"encoder":spelling})["encoder"],"Mac VideoToolbox")
        for width,target in [(640,85),(1280,90),(1920,94.5),(3840,95.5)]:
            model={"mode":0,"quality":7}
            validate(model)
            self.assertEqual(automatic_settings(model,width,360)["min_vmaf"],target)
            model["encoder"]="Mac VideoToolbox"
            self.assertEqual(automatic_settings(model,width,360)["min_vmaf"],target-2)

    def test_runtime_cpu_override_for_an_imported_hardware_flow(self):
        from native_optimize import runtime_settings,validate
        for mode in (0,3):
            model={"mode":mode,"codec":"h264","encoder":"VAAPI"}
            self.assertTrue(builder.supports(builder.OPTIMIZED,model))
            validate(model)
            variables={"SetVideoEncoder":"CPU"}
            resolved=runtime_settings(model,variables)
            self.assertEqual(resolved["encoder"],"CPU")
            validate(resolved)
            self.assertEqual(variables,{})

    def test_named_optimizer_overrides_consume_first_case_insensitive_key_and_log_results(self):
        from native_optimize import runtime_settings, validate

        variables = {
            "setoptimizemode": " cUsToM ",
            "SetOptimizeMode": "Balanced",
            "SetOptimizeQuality": "Excellent",
            "SetOptimizeForceCodec": "on",
            "SetOptimizeSamples": 2.5,
            "SetOptimizeMaxSize": 101,
            "SetOptimizeVmafFps": "241",
            "SetOptimizeSpeed": "2.0",
            "SetOptimizeVmafThreads": True,
        }
        log = []
        model = {"codec": "h264", "encoder": "CPU", "mode": 0, "max_size_percent": 88}
        resolved = runtime_settings(model, variables, log.append)
        self.assertEqual((resolved["mode"], resolved["quality"], resolved["force_codec"]), (3, 1, True))
        self.assertEqual((resolved["samples"], resolved["max_size_percent"], resolved["vmaf_fps"],
                          resolved["encoder_speed"]), (2, 88, 241, 2))
        self.assertEqual(variables, {"SetOptimizeMode": "Balanced"})
        self.assertEqual(log, [
            "Info: SetOptimizeMode: Custom",
            "Info: SetOptimizeQuality: Excellent",
            "Info: SetOptimizeForceCodec: True",
            "Info: SetOptimizeSpeed: 2",
            "Warning: Ignoring invalid value for 'SetOptimizeMaxSize': 101",
            "Info: SetOptimizeVmafFps: 241",
            "Info: Failed to convert variable 'SetOptimizeVmafThreads' with value 'True' to Int32.",
            "Info: SetOptimizeSamples: 2",
        ])
        validate(resolved)

    def test_blank_imported_codec_defaults_to_hevc(self):
        from native_optimize import runtime_settings
        for mode in (0,3):
            for codec in ("",None):
                model={"mode":mode,"codec":codec,"encoder":"CPU"}
                self.assertTrue(builder.supports(builder.OPTIMIZED,model))
                self.assertEqual(runtime_settings(model,{})["codec"],"hevc")
                self.assertEqual(runtime_settings(model,{"SetVideoCodec":"h264"})["codec"],"h264")

    def test_encoder_aliases_from_runtime_variables(self):
        from native_optimize import runtime_settings
        for raw,expected in [("  cPu ","CPU"),(" VIDEOTOOLBOX ","Mac VideoToolbox"),("aMf","AMD AMF"),
                             ("QSV","Intel QSV"),("vulkan","Vulkan"),("unrecognized","")]:
            variables={"SetVideoEncoder":raw}
            self.assertEqual(runtime_settings({"encoder":"CPU"},variables)["encoder"],expected)
            self.assertEqual(variables,{})

    def test_custom_sample_fallbacks(self):
        from native_optimize import normalized_settings,validate
        for count,tested,length,expected in [(0,0,0,(1,1,10)),(1,5,2,(5,5,10)),(1,60,3,(60,60,3))]:
            settings=normalized_settings(dict(mode=3,samples=count,samples_tested=tested,sample_length_seconds=length))
            validate(settings)
            self.assertEqual(tuple(settings[k] for k in ("samples","samples_tested","sample_length_seconds")),expected)

    def test_custom_fallbacks(self):
        from native_optimize import normalized_settings
        model=normalized_settings({"mode":3,"compression_lower_bound":0,"max_iterations":11,"max_bitrate_sd":0})
        self.assertEqual((model["quality_lower_bound"],model["max_iterations"],model["max_bitrate_sd"]),(1,6,1000))

    def test_optimizer_source_rate_with_missing_stream_metadata(self):
        from native_optimize import source_video_bitrate
        streams=[dict(kind="video",duration=8),dict(kind="audio",source_bitrate=100000),
                 dict(kind="audio"),dict(kind="audio")]
        self.assertEqual(source_video_bitrate(streams,1100000,0),902500)
        self.assertEqual(source_video_bitrate(streams,0,1100000),902500)
        streams[0]["source_bitrate"]=800000
        self.assertEqual(source_video_bitrate(streams,1100000,0),800000)

    def test_bitrate_classes_for_portrait_and_nonstandard_frames(self):
        from native_optimize import automatic_settings
        for width,height,expected in [(640,480,1000),(720,1280,2400),(1080,1920,4000),
                                      (2560,1440,6000),(192,128,6000),(2160,3840,10000)]:
            with self.subTest(width=width,height=height):
                settings=automatic_settings({"mode":0,"codec":"h264"},width,height)
                self.assertEqual(settings["max_bitrate"],expected)

    def test_optimizer_bitrate_rounds_before_the_codec_skip_check(self):
        from native_optimize import optimize, source_video_bitrate

        stream = dict(kind="video", picture=False, index=0, width=640, height=360,
                      duration=23.9999998, codec="h264", pix="yuv420p", source_bitrate=0)
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "input.mkv"
            with source.open("wb") as output:
                output.truncate(3_000_000)
            plan = dict(path=str(source), streams=[stream], duration=stream["duration"])
            model = dict(mode=3, codec="h264", encoder="CPU", max_bitrate=1000)
            with patch("native_optimize.extract_sample_files", return_value={}) as extract:
                self.assertFalse(optimize(plan, model, {}))
                extract.assert_not_called()
                with self.assertRaisesRegex(ValueError, "^No samples extracted"):
                    optimize(plan, {**model, "max_bitrate": 2_147_484}, {})
                extract.assert_called_once()
        streams = [stream, {"kind": "audio", "source_bitrate": 48_000}, {"kind": "audio", "source_bitrate": -100}]
        self.assertEqual(source_video_bitrate(streams, 1_100_000, 0), 999_400)

    def test_optimizer_exposes_the_quality_decision_to_the_flow_log(self):
        from native_optimize import optimize

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "input.mkv"
            source.write_bytes(bytes(1000))
            cases = [
                (False, 98, 850, "🏁 Selected Quality: 18 with size 85% and VMAF 98", True),
                (True, 70, 850, "⚠️ No acceptable result found for VMAF; using one based on size.", True),
                (False, 70, 850, "❌ No acceptable quality found and forceEncoding is off.", False),
            ]
            for force, score, size, message, accepted in cases:
                with self.subTest(force=force, score=score):
                    track = dict(kind="video", picture=False, index=0, width=640, height=360,
                                 duration=2, codec="ffv1", pix="yuv420p")
                    plan = dict(path=str(source), streams=[track], duration=2, optimizer_source_bitrate=8000)
                    model = dict(mode=3, codec="h264", encoder="CPU", force_codec=force, min_vmaf=90,
                                 samples=1, quality_lower_bound=18, quality_upper_bound=18, max_iterations=1)
                    messages = []
                    with (mock_sample_extraction(),
                          patch("native_optimize.measure_candidate", return_value=(score, size))):
                        self.assertEqual(optimize(plan, model, {}, log=messages.append), accepted)
                    self.assertIn(message, messages)

    def test_optimizer_sample_includes_custom_parameters_before_encoder_options(self):
        from native_optimize import measure_candidate

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "sample.mkv"
            track = dict(index=0, pix="yuv420p", width=160, height=96)
            options = dict(c="libx264", preset="medium", crf="18")
            parameters = ("-threads:v", "2", "-metadata", "title=Test sample")

            def encode(args, **kwargs):
                Path(args[-1]).write_bytes(bytes(1024))

            with patch("native_optimize.run", side_effect=encode) as process:
                self.assertEqual(measure_candidate(Path("source.mkv"), track, 0, 2, output, options, {},
                                                   size_only=True, custom_parameters=parameters), 1024)
            command = process.call_args.args[0]
            first_option = command.index("-threads:v")
            self.assertEqual(tuple(command[first_option:command.index("-c")]), parameters)

            with patch("native_optimize.run", side_effect=encode) as process:
                vaapi = {**options, "c": "hevc_vaapi"}
                measure_candidate(Path("source.mkv"), track, 0, 2, output, vaapi, {},
                                  size_only=True, custom_parameters=parameters)
            command = process.call_args.args[0]
            first_option = command.index("-threads:v")
            self.assertEqual(tuple(command[first_option:command.index("-vf")]), parameters)

    def test_optimizer_uses_the_bitrate_limit_for_skipping_and_keeps_manual_encoder_limits(self):
        from native_optimize import optimize

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "input.mkv"
            source.write_bytes(bytes(1024))
            video = dict(kind="video", picture=False, index=0, width=640, height=360,
                         duration=2, codec="ffv1", pix="yuv420p")
            plan = dict(path=str(source), streams=[video], duration=2, optimizer_source_bitrate=8000)
            model = dict(mode=3, codec="h264", encoder="CPU", force_codec=True, max_bitrate=25,
                         samples=1, quality_lower_bound=18, quality_upper_bound=18, max_iterations=1)
            template = "libx264 -crf #quality# -preset #preset# -maxrate 325k -bufsize 650k"
            for manual, expected in [(None, (None, None)), (template, ("325k", "650k"))]:
                with self.subTest(manual=bool(manual)):
                    with (mock_sample_extraction(),
                          patch("native_optimize.measure_candidate", return_value=(98, 768)) as measure):
                        self.assertTrue(optimize(plan, model, {}, manual_template=manual))
                    for options in [measure.call_args.args[5], video["opts"]]:
                        self.assertEqual((options.get("maxrate"), options.get("bufsize")), expected)

    def test_automatic_presets_are_not_custom_values(self):
        for source in (MOVIE,TV,YOUTUBE):
            with self.subTest(codec=source["codec"],quality=source.get("quality")):
                self.assertTrue(builder.supports(builder.OPTIMIZED,source))
                import native_optimize
                settings=native_optimize.automatic_settings(source,1920,1080)
                self.assertEqual((settings["samples"],settings["vmaf_fps"],settings["max_iterations"]),(5,12,6))
                self.assertTrue(builder.supports(builder.OPTIMIZED,{**source,"mode":3}))

    def test_vp9_optimizer_uses_the_codec_alias_and_preserves_source_depth(self):
        from native_optimize import optimize

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "input.mkv"
            source.write_bytes(bytes(10_000))
            for pixel, final_pixel in (("yuv420p",None),("yuv420p10le","p010le")):
                with self.subTest(pixel=pixel):
                    track = dict(kind="video", picture=False, index=0, width=192, height=128,
                                 duration=2, codec="ffv1", pix=pixel)
                    plan = dict(path=str(source), streams=[track], duration=2, optimizer_source_bitrate=10_000_000)
                    model = dict(codec="vp9", encoder="Intel QSV", force_codec=True)
                    with mock_sample_extraction(), patch(
                            "native_optimize.measure_candidate", return_value=(98, 1000)) as measure:
                        self.assertTrue(optimize(plan, model, {}))
                    for call in measure.call_args_list:
                        options = call.args[5]
                        self.assertEqual(options["c"],"vp9")
                        self.assertNotIn("pix_fmt", options)
                    self.assertEqual(track["planned_codec"],"vp9")
                    self.assertEqual(track["opts"].get("pix_fmt"),final_pixel)

    def test_optimizer_plans_hevc_profiles_for_requested_and_source_depth(self):
        from native_optimize import optimize

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "input.mkv"
            source.write_bytes(bytes(10_000))
            for codec, pixel, expected in [
                ("hevc-8bit", "yuv420p10le", "main"),
                ("hevc-10bit", "yuv420p", "main10"),
                ("hevc", "yuv420p10le", "main10"),
                ("hevc", "yuv420p", None),
            ]:
                with self.subTest(codec=codec, pixel=pixel):
                    track = dict(kind="video", picture=False, index=0, width=192, height=128,
                                 duration=2, codec="ffv1", pix=pixel)
                    plan = dict(path=str(source), streams=[track], duration=2, optimizer_source_bitrate=10_000_000)
                    model = dict(mode=3, codec=codec, encoder="CPU", force_codec=True, min_vmaf=90,
                                 compression_lower_bound=18, compression_upper_bound=18, max_iterations=1)
                    with mock_sample_extraction(), patch(
                            "native_optimize.measure_candidate", return_value=(98, 1000)):
                        self.assertTrue(optimize(plan, model, {}))
                    self.assertEqual(track["opts"].get("profile"), expected)

    @unittest.skipUnless(shutil.which("ffmpeg"), "Requires FFmpeg")
    def test_scoring_keeps_the_same_frames_from_mp4_and_matroska(self):
        from media_ops import scoring_rate

        with tempfile.TemporaryDirectory() as directory:
            source, copy = Path(directory, "source.mp4"), Path(directory, "copy.mkv")
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=64x64:r=24:d=4",
                            "-c:v", "mpeg4", str(source)], check=True)
            subprocess.run(["ffmpeg", "-v", "error", "-i", str(source), "-c", "copy", str(copy)], check=True)
            for fps in (6, 12):
                kept = []
                for video in (source, copy):
                    listing = subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(video), "-vf",
                                                       ",".join(scoring_rate(fps)), "-f", "framemd5", "-"], text=True)
                    kept.append([line.split(",")[-1] for line in listing.splitlines() if line[0] != "#"])
                self.assertEqual(*kept)
                self.assertGreaterEqual(len(kept[0]), 4 * fps - 1)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"),"Requires FFmpeg")
    def test_real_vmaf_score_and_ports(self):
        if "libvmaf" not in subprocess.check_output(["ffmpeg","-hide_banner","-filters"],text=True):
            self.skipTest("libvmaf unavailable")
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            src=root/"source"
            subprocess.run(["ffmpeg","-hide_banner","-v","error","-f","lavfi","-i","testsrc2=s=192x128:r=10:d=2",
                            "-c:v","mpeg4","-f","matroska",str(src)],check=True)
            state={}
            builder.prepare(builder.START,{},src,"clip.mkv",state)
            model={**YOUTUBE,"mode":3,"codec":"hevc-10bit","encoder":"CPU","min_vmaf":30,"vmaf_fps":0,
                   "samples":2,"sample_length_seconds":1,"quality_lower_bound":17,"quality_upper_bound":19,
                   "max_iterations":2,"encoder_speed":3}
            rejected={**model,"max_size_percent":1,"force_codec":False}
            state.update(OptimizedValue=91,OptimizedEstimate=92,OptimizedEstimatePerHour=93)
            self.assertEqual(builder.prepare(builder.OPTIMIZED,rejected,src,"clip.mkv",state),(2,None))
            self.assertEqual([state[k] for k in ("OptimizedValue","OptimizedEstimate","OptimizedEstimatePerHour")],[91,92,93])
            port,_=builder.prepare(builder.OPTIMIZED,model,src,"clip.mkv",state)
            self.assertEqual(port,1)
            self.assertGreater(state["OptimizedEstimate"],0)
            self.assertAlmostEqual(state["OptimizedEstimatePerHour"]/state["OptimizedEstimate"],1800,delta=1)
            self.assertGreaterEqual(state["OptimizedValue"],17)
            port,operation=builder.prepare(builder.EXECUTOR,{},src,"clip.mkv",state)
            self.assertEqual(port,1)
            out=root/"output"
            operation.run(src,out,"clip.mkv")
            measured=operation.optimization
            self.assertEqual((measured["width"],measured["height"]),(192,128))
            self.assertEqual(measured["encoder"],"libx265")
            self.assertGreaterEqual(measured["vmaf"],30)
            self.assertEqual(measured["quality"],state["OptimizedValue"])
            self.assertTrue(1<=measured["evaluations"]<=2)
            probe=subprocess.check_output(["ffprobe","-v","error","-show_streams","-of","json",str(out)])
            stream=json.loads(probe)["streams"][0]
            self.assertEqual((stream["codec_name"],stream["pix_fmt"]),("hevc","yuv420p10le"))
            builder.prepare(builder.START,{},out,"clip.mkv",state)
            state.pop("OptimizedValue",None)
            skip={**model,"max_size_percent":1,"force_codec":False,"samples":1}
            self.assertEqual(builder.prepare(builder.OPTIMIZED,skip,out,"clip.mkv",state),(2,None))
            self.assertNotIn("OptimizedValue",state)
            self.assertEqual(builder.prepare(builder.EXECUTOR,{},out,"clip.mkv",state),(2,None))

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"),"Requires FFmpeg")
    def test_optimizer_follows_start_only_trim(self):
        from unittest.mock import patch
        import native_optimize
        if "libvmaf" not in subprocess.check_output(["ffmpeg","-hide_banner","-filters"],text=True):
            self.skipTest("libvmaf unavailable")
        with tempfile.TemporaryDirectory() as directory:
            src=Path(directory)/"source.mkv"
            subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","testsrc2=s=160x96:r=10:d=3","-c:v","ffv1",src],check=True)
            state={}
            builder.prepare(builder.START,{},src,src.name,state)
            self.assertEqual(builder.prepare(builder.TRIM_CLIP,{"trim_start":"00:00:01"},src,src.name,state),(1,None))
            model={"mode":3,"codec":"h264","force_codec":True,"samples":2,"sample_length_seconds":1,
                   "min_vmaf":30,"max_iterations":1}
            with patch.object(native_optimize,"measure_candidate",wraps=native_optimize.measure_candidate) as measure:
                self.assertEqual(builder.prepare(builder.OPTIMIZED,model,src,src.name,state),(1,None))
                self.assertEqual([(call.args[2],call.args[3]) for call in measure.call_args_list],[(1,2)])
                sample = measure.call_args.kwargs["sample_source"]
                self.assertEqual(sample.suffix, ".mkv")
                self.assertFalse(sample.exists())
            _,op=builder.prepare(builder.EXECUTOR,{},src,src.name,state)
            output=src.with_name("trimmed.mkv")
            op.run(src,output,src.name)
            duration=subprocess.check_output(["ffprobe","-v","error","-show_entries","format=duration",
                                              "-of","csv=p=0",output],text=True)
            self.assertAlmostEqual(float(duration),2,places=1)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"),"Requires FFmpeg")
    def test_optimizer_applies_the_size_limit_to_video_samples(self):
        if "libvmaf" not in subprocess.check_output(["ffmpeg","-hide_banner","-filters"], text=True):
            self.skipTest("libvmaf unavailable")
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "clip-with-audio.mkv"
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=192x128:r=24:d=3",
                            "-f", "lavfi", "-i", "anoisesrc=d=3:r=48000:seed=2405",
                            "-ac", "8", "-c:a", "pcm_s16le", "-c:v", "ffv1", source], check=True)
            state = {}
            builder.prepare(builder.START, {}, source, source.name, state)
            model = dict(mode=3, codec="h264", encoder="CPU", min_vmaf=25, max_size_percent=50,
                         compression_lower_bound=18, compression_upper_bound=18, max_iterations=1)
            self.assertEqual(builder.prepare(builder.OPTIMIZED, model, source, source.name, state), (1, None))
            self.assertGreater(state["OptimizedEstimate"], 0)
            self.assertLess(state["OptimizedEstimate"], source.stat().st_size * 0.5)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"),"Requires FFmpeg")
    def test_optimizer_keeps_secondary_video(self):
        if "libvmaf" not in subprocess.check_output(["ffmpeg","-hide_banner","-filters"],text=True):
            self.skipTest("libvmaf unavailable")
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            src=root/"two.mkv"
            subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","testsrc2=s=128x96:r=10:d=1",
                            "-f","lavfi","-i","testsrc2=s=128x96:r=10:d=5",
                            "-map","0:v","-map","1:v","-c:v","ffv1",src],check=True)
            state={}
            builder.prepare(builder.START,{},src,src.name,state)
            model={"mode":3,"codec":"h264","force_codec":True,"samples":1,"sample_length_seconds":1,
                   "min_vmaf":30,"max_iterations":1,"compression_lower_bound":15.5,"compression_upper_bound":15.5}
            self.assertEqual(builder.prepare(builder.OPTIMIZED,model,src,src.name,state),(1,None))
            self.assertIn(state["OptimizedValue"], (15, 16) if sys.platform=="darwin" else (15.5,))
            port,op=builder.prepare(builder.EXECUTOR,{},src,src.name,state)
            self.assertEqual(port,1)
            output=root/"result.mkv"
            op.run(src,output,src.name)
            codecs=subprocess.check_output(["ffprobe","-v","error","-select_streams","v","-show_entries",
                "stream=codec_name","-of","csv=p=0",output],text=True).splitlines()
            self.assertEqual(codecs,["h264","ffv1"])
            frames=subprocess.check_output(["ffprobe","-v","error","-count_frames","-select_streams","v",
                "-show_entries","stream=nb_read_frames","-of","csv=p=0",output],text=True).splitlines()
            self.assertEqual(frames,["10","50"])

    @unittest.skipUnless(os.environ.get("NOCTIFLUX_REFERENCE_DB"),"Requires seeded reference database")
    def test_real_seed_optimizer_outputs(self):
        import sqlite3
        import graph
        import interchange
        from operations import apply
        with closing(sqlite3.connect(Path(os.environ["NOCTIFLUX_REFERENCE_DB"]).as_uri()+"?mode=ro",uri=True)) as db:
            rows=db.execute("select Name,Uid,Data from DbObject where Type='Noctiflux.Shared.Models.Flow' and Name in ('Optimize To AV1','Optimize To HEVC','Convert to AV1','Convert to HEVC')").fetchall()
        self.assertEqual(len(rows),4)
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            src=root/"source.mkv"
            subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","testsrc2=s=192x128:r=24:d=2","-c:v","ffv1",src],check=True)
            for title,uid,raw in rows:
                steps=interchange.from_native({**json.loads(raw),"Uid":uid,"Name":title})["steps"]
                self.assertFalse(graph.is_native_draft(steps))
                work,name=src,src.name
                for i,op in enumerate(graph.iterate(steps,lambda:name,lambda:work,
                                         library_context={"LibraryOutput":{"ReplaceOriginal":True}})):
                    dest=root/(title+str(i))
                    name=apply(op,work,dest,name)
                    work=dest
                codec=subprocess.check_output(["ffprobe","-v","error","-select_streams","v:0","-show_entries",
                    "stream=codec_name","-of","csv=p=0",work],text=True).strip()
                self.assertEqual(codec,title.split()[-1].lower())
                if title.startswith("Optimize"):
                    self.assertLess(work.stat().st_size,src.stat().st_size*.9)
                else:
                    self.assertEqual(list(graph.iterate(steps,lambda:name,lambda:work,
                                         library_context={"LibraryOutput":{"ReplaceOriginal":True}})),[])
