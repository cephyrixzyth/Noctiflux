"""Measure CPU video encode candidates with FFmpeg and libvmaf."""
import agent_workspace
import child_process
import video_looks
import compute
import json
import shlex
import math
import os
import re
import shutil
from fractions import Fraction
from functools import lru_cache, partial
from http.client import HTTPException
import logging
import subprocess
import sys
import time
from pathlib import Path

from compute import check_cancelled
from media_ops import INPUT_OPTIONS, encoder_device_args, planned_video_filters, burn_subtitle_file, burn_subtitle_filter, scoring_ffmpeg
from native_media import NativeMediaFailure, VideoTimeSpan, named_video_resolution
from native_plugins import kill_process_group
from native_variables import Single, lookup, parse_invariant_number, variable_text

INT32_MAX = 2**31 - 1
SINGLE_MAX = float.fromhex("0x1.fffffep127")
LEGACY_BITRATE = "max_bitrate"
BITRATES = ("max_bitrate_sd","max_bitrate720","max_bitrate1080","max_bitrate4k")
PRESETS = {-3:"veryslow",-2:"slower",-1:"slow",0:"medium",1:"fast",2:"faster",3:"veryfast"}
OPTIMIZED_CODECS = ("h264", "hevc", "hevc-8bit", "hevc-10bit", "av1", "av1-8bit", "av1-10bit", "vp9")
RANGES = {
    "max_size_percent": (1,100), "samples": (1,41), "samples_tested": (1,100),
    "sample_length_seconds": (1,42), "quality_lower_bound": (0,51),"quality_upper_bound": (0,51),
    "vmaf_fps": (0,INT32_MAX), "max_iterations": (1,10), "vmaf_threads": (0,100),
    "encoder_speed": (-3,3), "quality": (-2,2)
}
FIELDS = {"codec","encoder","mode","min_vmaf","force_codec",LEGACY_BITRATE,"disable_hardware_decoding",
          *BITRATES,*RANGES}
CUSTOM_DEFAULTS = dict(min_vmaf=95, samples=3, sample_length_seconds=20, samples_tested=1,
                       quality_lower_bound=0, quality_upper_bound=35, max_iterations=5)


# CPU automatic-mode constants for the video element set.
# ResolutionHelper classifies the longest dimension, including portrait video.
def resolution_class(width,height):
    side=max(width,height)
    for low,high,name in ((600,700,"sd"),(1220,1340,"720"),(1860,1980,"1080"),
                          (2500,2620,"1440"),(3780,3900,"4k")):
        if low<=side<=high:
            return name
    return "unknown"


def automatic_settings(model,width,height):
    resolution=resolution_class(width,height)
    index={"sd":0,"720":1,"4k":3}.get(resolution,2)
    targets=((80,82,85,87,99),(85,87,90,92,99),(88,90,94.5,96,99),(90,93,94.5,97,99))
    codec=model.get("codec","hevc")
    caps=(650,1400,2000,7000) if codec.startswith("av1") else (700,1500,2200,8000) if codec.startswith("hevc") else (1000,2400,4000 if resolution=="1080" else 6000,10000)
    samples,length,fps,iterations=((5,20,12,6),(3,12,6,5),(8,20,0,7))[model["mode"]]
    bounds=(5,35 if model.get("encoder")=="NVIDIA" else 30)
    if model.get("encoder")=="Mac VideoToolbox":
        bounds=(100,0) if model["mode"]==2 else (90,20)
        iterations=8 if model["mode"]==2 else 6
    quality=model.get("quality",0)
    target=targets[index][quality+2] if quality in range(-2,3) else (85,90,94.5,95.5)[index]
    if model.get("encoder")=="Mac VideoToolbox":
        target-=2
    return {"mode":3,"codec":codec,"encoder":model.get("encoder",""),"force_codec":model.get("force_codec",False),
            "disable_hardware_decoding":model.get("disable_hardware_decoding",False),
            "max_size_percent":model.get("max_size_percent",90),"min_vmaf":target,
            "samples":samples,"sample_length_seconds":length,"samples_tested":1,"vmaf_fps":fps,"max_iterations":iterations,
            "quality_lower_bound":bounds[0],"quality_upper_bound":bounds[1],"encoder_speed":-3 if model.get("encoder")=="Mac VideoToolbox" else -1,"max_bitrate":caps[index]}


def normalized_settings(model):
    settings = dict(model)
    if settings.get("codec") in (None,""):
        settings["codec"]="hevc"
    elif isinstance(settings.get("codec"), str):
        codec = settings["codec"].strip().lower()
        if codec in OPTIMIZED_CODECS:
            settings["codec"] = codec
    if "encoder" in settings:
        encoder=settings["encoder"]
        if encoder is None or isinstance(encoder,str):
            names={"cpu":"CPU","qsv":"Intel QSV","intel qsv":"Intel QSV","nvidia":"NVIDIA",
                   "vaapi":"VAAPI","amd":"AMD AMF","amf":"AMD AMF","amd amf":"AMD AMF",
                   "vulkan":"Vulkan","mac video toolbox":"Mac VideoToolbox",
                   "mac videotoolbox":"Mac VideoToolbox","videotoolbox":"Mac VideoToolbox"}
            settings["encoder"]=names.get((encoder or "").strip().lower(),"")
    if settings.get("codec") == "vp9" and isinstance(settings.get("encoder",""), str):
        # The shipped optimizer passes this codec to FFmpeg for every encoder selection.
        settings["encoder"] = "CPU"
    elif settings.get("codec") in ("av1","av1-10bit","av1-8bit") and settings.get("encoder") in ("Mac VideoToolbox","Vulkan"):
        settings["encoder"]="CPU"
    settings.setdefault("mode",0)
    size=settings.get("max_size_percent")
    if type(size) in (int,float) and math.isfinite(size):
        settings["max_size_percent"]=90 if size<1 else min(size,100)
    for suffix in ("_lower_bound","_upper_bound"):
        shipped = "compression" + suffix
        if shipped in settings:
            value = settings.pop(shipped)
            settings["quality"+suffix] = int(value) if type(value) is float and value.is_integer() else value
    if settings["mode"] == 3:
        settings = {**CUSTOM_DEFAULTS, **settings}
        if type(settings["samples_tested"]) is int:
            settings["samples_tested"]=max(1,settings["samples_tested"])
            if type(settings["samples"]) is int:
                settings["samples"]=max(settings["samples"],settings["samples_tested"])
        if type(settings["sample_length_seconds"]) is int and settings["sample_length_seconds"]<=2:
            settings["sample_length_seconds"]=10
        target=settings["min_vmaf"]
        if type(target) in (int,float) and target<=0:
            settings["min_vmaf"]=95
        lower=settings["quality_lower_bound"]
        if type(lower) in (int,float) and lower<=0:
            settings["quality_lower_bound"]=1
        iterations=settings["max_iterations"]
        if type(iterations) is int and not 1<=iterations<=10:
            settings["max_iterations"]=6
        if LEGACY_BITRATE not in settings or any(key in settings for key in BITRATES):
            for key, fallback in zip(BITRATES,(1000,2500,6000,11000)):
                value=settings.setdefault(key, fallback)
                if type(value) is int and value<=0:
                    settings[key]=fallback
    return settings


def validate(model, *, encoder_resolved=True, manual=False):
    model = normalized_settings(model)
    automatic=type(model.get("mode")) is int and model["mode"] in (0,1,2)
    unknown=set(model)-FIELDS-({"compression_lower_bound","compression_upper_bound","speed"} if automatic else set())
    if unknown:
        raise ValueError("Unsupported optimized encode settings: "+", ".join(sorted(unknown)))
    if automatic:
        if type(model.get("quality",0)) is not int:
            raise ValueError("Unknown VMAF quality level")
        return validate(automatic_settings(model,1920,1080),encoder_resolved=encoder_resolved,manual=manual)
    if type(model.get("mode")) is not int or model["mode"] != 3:
        raise ValueError("Unknown video optimization mode")
    if model.get("codec","hevc") not in OPTIMIZED_CODECS:
        raise ValueError("Choose AV1, HEVC, H.264 or VP9 for Custom optimization")
    mac=model.get("encoder")=="Mac VideoToolbox"
    if encoder_resolved and mac and sys.platform!="darwin":
        raise ValueError("Mac Video Toolbox optimization requires macOS and H.264 or HEVC")
    if not isinstance(model.get("encoder",""),str):
        raise ValueError("Encoder must be a name")
    if encoder_resolved and model.get("encoder","") not in ("","CPU","Mac VideoToolbox","NVIDIA","Intel QSV","AMD AMF","Vulkan","VAAPI"):
        raise ValueError("Unsupported optimization encoder")
    for key,(lo,hi) in RANGES.items():
        if key=="samples" and type(model.get("samples_tested")) is int:
            hi=max(hi,model["samples_tested"])
        if key in ("quality_lower_bound","quality_upper_bound"):
            if manual:
                hi = SINGLE_MAX
            elif mac or not encoder_resolved:
                hi = 100
        if key in model and (type(model[key]) not in ((int,float) if key in ("max_size_percent","quality_lower_bound","quality_upper_bound") else (int,)) or not lo<=model[key]<=hi):
            raise ValueError(f"Invalid {key}; expected an integer from {lo} to {hi}")
    for key in (LEGACY_BITRATE,*BITRATES):
        if key in model and (type(model[key]) is not int or not 1<=model[key]<=INT32_MAX):
            raise ValueError(f"Invalid {key} in Kbps")
    if any(key in model for key in BITRATES) and not set(BITRATES)<=set(model):
        raise ValueError("Supply all four resolution bitrate caps")
    if type(model["min_vmaf"]) not in (int,float) or not math.isfinite(model["min_vmaf"]) or model["min_vmaf"]<=0:
        raise ValueError("Minimum VMAF must be finite and positive")
    for key in ("force_codec","disable_hardware_decoding"):
        if key in model and type(model[key]) is not bool:
            raise ValueError(key+" must be boolean")


def run(args, *, cancelled=None, stdout=subprocess.PIPE, stderr=subprocess.PIPE):
    # One sample encode or score pass; slow encoders on large frames need far more than minutes.
    timeout = 3600
    if cancelled is None:
        proc = child_process.run(args, stdin=subprocess.DEVNULL, stdout=stdout,
                              stderr=stderr, timeout=timeout)
    else:
        check_cancelled(cancelled)
        deadline = time.monotonic() + timeout
        with subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
                              start_new_session=os.name == "posix") as process:
            try:
                while True:
                    check_cancelled(cancelled)
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(args, timeout)
                    try:
                        output, errors = process.communicate(timeout=min(0.15, remaining))
                    except subprocess.TimeoutExpired:
                        continue
                    check_cancelled(cancelled)
                    proc = subprocess.CompletedProcess(args, process.returncode, output, errors)
                    break
            except BaseException:
                kill_process_group(process)
                raise
    if proc.returncode:
        errors = proc.stdout if stderr == subprocess.STDOUT else proc.stderr
        raise ValueError("Custom video optimization failed: " + (errors or b"").decode(errors="replace")[-1300:])
    return proc


def source_video_bitrate(streams, container_rate, source_size):
    videos=[stream for stream in streams if stream["kind"]=="video" and not stream.get("picture")]
    for video in videos:
        declared = Single(video.get("source_bitrate") or 0)
        if declared > 0:
            return declared
    rate = Single(container_rate)
    if rate<=0:
        duration=videos[0].get("duration",0) if videos else 0
        if not duration or duration<1:
            return 0
        rate = Single(source_size * 8 / duration)
    unknown_audio_share = Single(0.05)
    for stream in streams:
        if stream["kind"]=="audio":
            audio_rate = Single(stream.get("source_bitrate") or 0)
            if audio_rate <= 0:
                audio_rate = Single(rate * unknown_audio_share)
            rate = Single(rate - audio_rate)
    return max(0, rate)


def vmaf_options(track, options, model):
    fps = model.get("vmaf_fps", 0)
    if not fps:
        source_fps = track.get("parsed_fps")
        if not source_fps:
            try:
                source_fps = float(Fraction(track.get("source_fps") or "0"))
            except (ValueError, ZeroDivisionError):
                source_fps = 0
        fps = round(source_fps)
    codec = model.get("codec", "hevc")
    svt = options.get("c") == "libsvtav1"
    pixel = "nv12"
    if codec.endswith("-10bit"):
        pixel = "yuv420p10le" if svt else "p010le"
    elif not codec.endswith("-8bit") and not svt and "10" in track.get("pix", ""):
        pixel = "p010le"
    four_k = named_video_resolution(track["width"], track["height"]) == "4k"
    return dict(fps=fps, threads=model.get("vmaf_threads", 0), four_k=four_k, pixel_format=pixel)


def encoder_executable(variables):
    configured = lookup(variables, "FFmpeg") or lookup(variables, "ffmpeg")
    if isinstance(configured, str) and configured.strip():
        configured = configured.strip()
        path = shutil.which(configured) or (configured if Path(configured).is_file() else None)
        if path is None:
            raise ValueError(f"FFmpeg does not exist: {configured}")
        return os.path.abspath(path)
    return "ffmpeg"


def vmaf_executable(variables, encoder):
    configured = lookup(variables, "FFmpegVMAF")
    if isinstance(configured, str) and configured.strip():
        return configured
    return scoring_ffmpeg(encoder)


def automatic_encoder(codec, variables, ffmpeg, gpu_index, *, cancelled=None, log=None):
    if codec in ("h264", "hevc") and sys.platform == "darwin":
        return "Mac VideoToolbox"
    from native_convert import hardware_available
    disabled = {str(key).casefold() for key, value in variables.items() if value is True}
    skip_amf = sys.platform == "darwin" or bool(disabled & {"noamf", "noamd"})
    candidates = [("Intel QSV", 3, "noqsv"), ("NVIDIA", 1, "nonvidia")]
    if not skip_amf:
        candidates.append(("AMD AMF", 2, "noamd"))
    if codec != "av1":
        candidates.extend((("Vulkan", 6, "novulkan"), ("VAAPI", 4, "novaapi")))
    elif not skip_amf:
        candidates.append(("VAAPI", 4, "novaapi"))
    offset = {"h264": 0, "hevc": 10, "av1": 20}[codec]
    log = log or (lambda message: None)
    for encoder, number, flag in candidates:
        if flag in disabled:
            continue
        check_cancelled(cancelled)
        extra = ("-global_quality", "28", "-load_plugin", "hevc_hw") if codec == "hevc" and number == 3 else ()
        usable = hardware_available(offset+number, variables, log, ffmpeg=ffmpeg, gpu_index=gpu_index,
                                    probe_options=extra)
        check_cancelled(cancelled)
        if usable:
            return encoder
    return "CPU"


@lru_cache(maxsize=128)
def qsv_quality_option(ffmpeg, encoder, gpu_index):
    device = f"/dev/dri/renderD{127 + max(1, gpu_index)}"
    args = [ffmpeg, "-init_hw_device", "qsv=gpu:hw_any,child_device=" + device,
            "-hwaccel", "qsv", "-hwaccel_output_format", "nv12", "-hide_banner",
            "-loglevel", "verbose", "-y", "-f", "lavfi", "-i", "color=c=black:s=1920x1080:r=30:d=1",
            "-c:v", encoder, "-global_quality:v", "20", "-frames:v", "1", "-f", "null", "-"]
    try:
        probe = child_process.run(args, stdin=subprocess.DEVNULL, capture_output=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return "q"
    output = (probe.stdout + probe.stderr).lower()
    rejected = (b"selected ratecontrol mode is unsupported", b"low power mode is unsupported",
                b"some encoding parameters are not supported by the qsv runtime",
                b"using the constant quantization parameter (cqp) by default")
    if probe.returncode or any(marker in output for marker in rejected):
        return "q"
    if b"ratecontrolmethod: icq" in output or b"intelligent constant quality" in output:
        return "global_quality"
    return "q"


def sample_device_options(track, options, filters, hardware_decoding):
    encoder = options.get("c", "")
    index = track.get("gpu_index", 1)
    device = track.get("device")
    pixel = options.get("pix_fmt") or track.get("pix", "nv12")
    if encoder.endswith(("_qsv", "_nvenc")):
        input_pixel = track.get("pix", "")
        depth_matches = ("10" in input_pixel) == ("10" in pixel)
        prepared_pixel = "p010le" if "10" in pixel else "nv12"
        if index <= 1:
            args = encoder_device_args([encoder], 1, device) if device and device != "NONE" else []
            return args, filters, index == 1 and depth_matches
        if encoder.endswith("_qsv"):
            render = device if device and device != "NONE" else f"/dev/dri/renderD{127+index}"
            selection = f"qsv=gpu:{index-1}" if sys.platform == "win32" else f"qsv=gpu:hw_any,child_device={render}"
            args = ["-init_hw_device", selection]
            if hardware_decoding and not filters and depth_matches and "444" not in input_pixel:
                args.extend(("-hwaccel", "qsv", "-hwaccel_output_format", prepared_pixel))
            else:
                args.extend(("-filter_hw_device", "gpu"))
                upload = f"format={prepared_pixel},hwupload=extra_hw_frames=64"
                filters = ",".join(filter(None, (filters, upload)))
            return args, filters, True
        if hardware_decoding and not filters:
            return ["-init_hw_device", f"cuda=gpu:{index-1}", "-hwaccel", "nvdec",
                    "-hwaccel_output_format", prepared_pixel], filters, True
        return [], filters, depth_matches
    if encoder.endswith("_vaapi"):
        render = device if device and device != "NONE" else f"/dev/dri/renderD{127+max(1,index)}"
        args = ["-vaapi_device", render]
        if hardware_decoding:
            args[:0] = ["-hwaccel", "vaapi"]
        return args, ",".join(filter(None, (filters, "format=nv12,hwupload"))), True
    return encoder_device_args([encoder], index, device), filters, False


def measure_candidate(source, track, seek, length, candidate, options, model, *,
                      size_only=False, encode_ffmpeg="ffmpeg", score_ffmpeg="ffmpeg", cancelled=None,
                      on_status=None, sample_source=None, custom_parameters=()):
    execute = partial(run, cancelled=cancelled)
    if on_status:
        on_status("Encoding Segment")
    if sample_source is None:
        clip=["-ss",str(seek),"-t",str(length),*INPUT_OPTIONS,"-i",str(source)]
    else:
        clip=[*INPUT_OPTIONS,"-i",str(sample_source)]
        track={**track,"index":0}
    cmd=[encode_ffmpeg,"-v","error","-y",*clip,"-map","0:"+str(track["index"])]
    filters=",".join(planned_video_filters(track,options))
    subtitle=track.get("sample_subtitle")
    if subtitle:
        overlay=burn_subtitle_filter(subtitle,seek)
        filters=",".join(filter(None,(filters,overlay)))
    looks=video_looks.late(track)
    if track.get("tone_map") or subtitle or looks:  # Compare with the picture that is wanted, not with the one that was filmed.
        source=candidate.with_name("filtered-reference.mkv")
        exe=encode_ffmpeg
        available=execute([exe,"-hide_banner","-filters"]).stdout
        if (track.get("tone_map") and b" zscale " not in available) or (subtitle and b" subtitles " not in available):
            from imageio_ffmpeg import get_ffmpeg_exe
            exe=get_ffmpeg_exe()
        colors=["-color_primaries","bt709","-color_trc","bt709","-colorspace","bt709"] if track.get("tone_map") else []
        execute([exe,"-v","error","-y",*clip,"-map",f"0:{track['index']}","-vf",filters,
             *colors,"-c:v","ffv1",str(source)])
        track={**track,"index":0}
        seek=0
        filters=""
        clip=[*INPUT_OPTIONS,"-i",str(source)]
        cmd=[encode_ffmpeg,"-v","error","-y",*clip,"-map","0:0"]
    hardware_decoding = not (model.get("disable_hardware_decoding") or track.get("tone_map") or subtitle or looks)
    device_args, encode_filters, omit_pixel_format = sample_device_options(track, options, filters, hardware_decoding)
    cmd[1:1]=device_args
    filter_args = ["-vf", encode_filters] if encode_filters else []
    if options.get("c", "").endswith("_vaapi"):
        cmd.extend((*custom_parameters, *filter_args))
    else:
        cmd.extend((*filter_args, *custom_parameters))
    for key,value in options.items():
        if key=="pix_fmt" and omit_pixel_format:
            continue
        cmd.extend(["-q:v" if key=="q" else "-"+key,value])
    execute([*cmd,"-f","matroska",str(candidate)])
    if size_only:
        return candidate.stat().st_size
    scoring = vmaf_options(track, options, model)
    reference_index, reference_filters = track["index"], filters
    if compute.configured():
        reference=candidate.with_name("reference.mkv")
        reference_cmd=[encode_ffmpeg,"-v","error","-y",*clip,"-map",f"0:{track['index']}"]
        if filters:
            reference_cmd.extend(["-vf",filters])
        try:
            execute([*reference_cmd,"-fps_mode","passthrough","-c:v","ffv1",str(reference)])
            clip = [*INPUT_OPTIONS, "-i", str(reference)]
            reference_index, reference_filters = 0, ""
            measured = compute.request("vmaf", scoring, reference, candidate).get("score")
            check_cancelled(cancelled)
            if type(measured) in (float, int) and math.isfinite(measured) and Single(measured) > Single(0.05):
                return Single(measured), candidate.stat().st_size
        except InterruptedError:
            raise
        except (OSError, ValueError, HTTPException, subprocess.TimeoutExpired) as error:
            logging.getLogger(__name__).warning("Workshop VMAF request failed: %s", error)
    if on_status:
        on_status("Computing VMAF for Segment")
    score_filter = compute.vmaf_filter(**scoring, reference_index=reference_index, reference_filters=reference_filters)
    result=execute([score_ffmpeg,"-hide_banner","-nostats",*INPUT_OPTIONS,"-i",str(candidate),*clip,
                "-filter_complex",score_filter,"-an","-sn","-f","null","-"],stderr=subprocess.STDOUT)
    match = re.search(r"VMAF score:\s*([0-9.]+)", result.stdout.decode(errors="replace"))
    if match:
        try:
            score = Single(match[1])
        except ValueError:
            pass
        else:
            return score, candidate.stat().st_size
    raise ValueError("Failed to parse VMAF score from ffmpeg output.")


def manual_options(template, compression, preset):
    rendered = re.sub(r"#(?:compression|quality)#",str(compression),template,flags=re.I)
    tokens = shlex.split(re.sub(r"#preset#",preset,rendered,flags=re.I))
    if tokens[:1] in (["-c:v"],["-codec:v"],["-vcodec"]):
        tokens = tokens[1:]
    if not tokens or not re.fullmatch(r"[A-Za-z0-9_]+",tokens[0]) or len(tokens)%2 != 1:
        raise ValueError("Expected a video encoder followed by encoder option/value pairs")
    options = {"c":tokens[0]}
    for flag,value in zip(tokens[1::2],tokens[2::2]):
        key = re.sub(r":v(?::0)?$","",flag.removeprefix("-"))
        videotoolbox_pass = key == "x265-params" and value == "pass=1" and tokens[0].endswith("_videotoolbox")
        if not flag.startswith("-") or (not videotoolbox_pass and key not in (
                "preset","crf","pix_fmt","tune","profile","level","b","maxrate","bufsize","q","cq","qp","global_quality")):
            raise ValueError("Unsupported manual optimization option: "+flag)
        options[key] = value
    return options


OPTIMIZE_MODES = dict(Balanced=0, FastScan=1, Thorough=2, Custom=3)
VMAF_TARGETS = dict(Acceptable=-2, Fair=-1, Good=0, Excellent=1, Lossless=2)
ENUMS = {"OptimizedMode": OPTIMIZE_MODES, "VmafTarget": VMAF_TARGETS}
BOOLEANS = {"true": True, "yes": True, "on": True, "1": True,
            "false": False, "no": False, "off": False, "0": False}
SETTERS = (
    ("SetVideoEncoder", "encoder", "String"),
    ("SetVideoCodec", "codec", "String"),
    ("SetOptimizeMode", "mode", "OptimizedMode"),
    ("SetOptimizeQuality", "quality", "VmafTarget"),
    ("SetOptimizeForceCodec", "force_codec", "bool"),
    ("SetOptimizeDisableHardwareDecoding", "disable_hardware_decoding", "bool"),
    ("SetOptimizeSpeed", "encoder_speed", "Int32"),
    ("SetOptimizeMaxSize", "max_size_percent", "Single"),
    ("SetOptimizeMaxBitrateSD", "max_bitrate_sd", "Int32"),
    ("SetOptimizeMaxBitrate720", "max_bitrate720", "Int32"),
    ("SetOptimizeMaxBitrate1080", "max_bitrate1080", "Int32"),
    ("SetOptimizeMaxBitrate4K", "max_bitrate4k", "Int32"),
    ("SetOptimizeMinVmaf", "min_vmaf", "Single"),
    ("SetOptimizeVmafFps", "vmaf_fps", "Int32"),
    ("SetOptimizeMaxIterations", "max_iterations", "Int32"),
    ("SetOptimizeVmafThreads", "vmaf_threads", "Int32"),
    ("SetOptimizeCompressionLower", "compression_lower_bound", "Single"),
    ("SetOptimizeCompressionUpper", "compression_upper_bound", "Single"),
    ("SetOptimizeSamples", "samples", "Int32"),
    ("SetOptimizeSampleLength", "sample_length_seconds", "Int32"),
    ("SetOptimizeSamplesTested", "samples_tested", "Int32"),
)


def _setter_value(raw, text, kind):
    if kind == "String":
        return text, text
    if kind == "bool":
        result = bool(raw) if isinstance(raw, (int, float)) else BOOLEANS[text.strip().casefold()]
        return result, str(result)
    if kind in ENUMS:
        enum = ENUMS[kind]
        values = {name.casefold(): number for name, number in enum.items()}
        text = text.strip()
        if re.fullmatch(r"[+-]?[0-9]+", text):
            result = int(text)
        else:
            result = 0
            for label in text.split(","):
                result |= values[label.strip().casefold()]
        return result, {value: name for name, value in enum.items()}[result]
    if isinstance(raw, bool):
        raise ValueError("Boolean is not numeric")
    number = parse_invariant_number(text)
    if kind == "Int32":
        value = 0 if math.isnan(number) else round(max(-INT32_MAX-1, min(INT32_MAX, number)))
        return value, str(value)
    try:
        value = Single(number)
    except OverflowError:
        value = Single(math.copysign(math.inf, number))
    return float(value), str(value).replace("Infinity", "∞")


def vmaf_thread_count(variables, explicit=0):
    if explicit > 0:
        return explicit
    cpu_count = getattr(os, "process_cpu_count", os.cpu_count)
    available = cpu_count() or 1
    if available == 1:
        available = 6
    configured = next((value for key, value in variables.items()
                       if isinstance(key, str) and key.casefold() == "cputhreads"), None)
    if configured is not None:
        try:
            number = parse_invariant_number(variable_text(configured))
            available = 0 if math.isnan(number) else int(max(-INT32_MAX-1, min(INT32_MAX, number)))
        except ValueError:
            pass
    environment = os.environ.get("CPU_THREADS", "").strip()
    if re.fullmatch(r"[+-]?[0-9]+", environment):
        try:
            override = int(environment)
            if -INT32_MAX-1 <= override <= INT32_MAX:
                available = override
        except ValueError:
            pass
    return max(1, round(Single(Single(available) / 4)))


def _apply_runtime_setters(model, variables, log=None):
    settings = dict(model)
    for name, key, kind in SETTERS:
        matched = next((item for item in variables if isinstance(item, str) and item.casefold()==name.casefold()), None)
        if matched is None:
            continue
        raw = variables.pop(matched)
        if raw is None:
            continue
        text = variable_text(raw)
        try:
            value, display = _setter_value(raw, text, kind)
        except (KeyError, ValueError):
            if log:
                log(f"Info: Failed to convert variable '{name}' with value '{text}' to {kind}.")
            continue
        if key in BITRATES:
            accepted = value > 0
        elif key == "min_vmaf":
            accepted = 0 < value <= 100
        elif key in RANGES:
            lo, hi = RANGES[key]
            accepted = lo <= value <= hi
        else:
            accepted = kind != "String" or bool(value.strip())
        if accepted:
            settings[key] = value
            if log:
                log(f"Info: {name}: {display}")
        elif log:
            log(f"Warning: Ignoring invalid value for '{name}': {display}")
    return settings


def runtime_settings(model, variables, log=None):
    return normalized_settings(_apply_runtime_setters(model, variables, log))


def sample_windows(duration,length,count):
    if duration<30:
        return [(0,duration)]
    if duration<60:
        return [((duration-20)/2,20)]
    if duration<180:
        starts=[duration*0.3,duration*0.6]
    else:
        span=duration*0.8-duration*0.2
        if count*length>span:
            return [(0,duration)]
        spacing=span/(count+1)
        starts=[duration*0.2+spacing*i for i in range(1,count+1)]
    return [(seek,length) for seek in starts]


def representative_samples(scores,count):
    scores = list(map(Single, scores))
    order = sorted(range(len(scores)), key=scores.__getitem__)
    if order and scores[order[0]] <= 93.5:
        middle = len(order) // 2
        center = scores[order[middle]]
        if len(order) % 2 == 0:
            center = Single(Single(scores[order[middle - 1]] + center) / 2)
        minimum = Single(center - 4)
        order = [index for index in order if scores[index] >= minimum]
    return order[:count]


def round_compression(value, step):
    return Single(round(Single(value / step)) * step)


def round_compression_bound(value, step):
    offset = Single(Single(value / step) + 0.5)
    return Single(math.floor(Single(offset - Single(0.000001))) * step)


def trial_rank(quality,score,size,source_size,size_limit,target,inverse):
    if size<size_limit:
        if score>=target:
            return (4,-quality if inverse else quality)
        return (3,score,quality)
    if size<=source_size:
        if score>=target:
            return (2,quality)
        return (1,score,quality)
    return (0,-size)


def extract_sample_files(source, stream_index, start, windows, folder, source_ext, *, ffmpeg="ffmpeg", cancelled=None):
    extension = source_ext if re.fullmatch(r"[a-zA-Z0-9]+", source_ext or "") else "mkv"
    samples = {}
    for index, (seek, length) in enumerate(windows):
        check_cancelled(cancelled)
        sample = folder / f"sample-{index}.{extension}"
        try:
            run([ffmpeg, "-v", "error", "-hide_banner", "-y", "-ss", str(start + seek), *INPUT_OPTIONS,
                 "-i", str(source), "-t", str(length), "-map", f"0:{stream_index}",
                 "-c:v", "copy", "-fflags", "+genpts", str(sample)], cancelled=cancelled)
        except InterruptedError:
            raise
        except (OSError, ValueError, subprocess.TimeoutExpired) as error:
            logging.getLogger(__name__).warning("Sample extraction at %s seconds failed: %s", start+seek, error)
            continue
        if sample.is_file():
            samples[(seek, length)] = sample
    return samples


def sampled_size_percent(samples, reference_sizes):
    percentages = []
    for window, encoded_size in samples:
        size = reference_sizes[window]
        percentage = Single(Single(Single(encoded_size) * 100) / Single(size)) if size else 0
        percentages.append(percentage)
    return Single(sum(percentages) / len(percentages))


def vmaf_statistic(trial, elapsed, size_percent, forced):
    fields = {
        "Vmaf": Single(trial["vmaf"]),
        "Encoder": trial["encoder"],
        "Forced": forced,
        "Quality": Single(trial["quality"]),
        "Time": VideoTimeSpan(elapsed),
        "EstimatedSizePercent": Single(size_percent),
        "Evaluations": trial["evaluations"],
        "Resolution": named_video_resolution(trial["width"], trial["height"]),
    }
    return "{" + ",".join(f"{json.dumps(key)}:{str(value) if isinstance(value, Single) else json.dumps(value)}"
                          for key, value in fields.items()) + "}"


def optimize(plan,model,variables,*,manual_template=None,cancelled=None,on_progress=None,on_step_info=None,log=None):
    check_cancelled(cancelled)
    model = runtime_settings(model,variables,log)
    encode_ffmpeg = encoder_executable(variables)
    manual = manual_template is not None
    validate(model, encoder_resolved=bool(model.get("encoder")), manual=manual)
    track=next((s for s in plan["streams"] if s["kind"]=="video" and not s["picture"]),None)
    if track is None:
        raise ValueError("No video stream")
    sample_plan, sample_track = plan, track
    if working := plan.get("draftboard_retry_sample"):
        from native_builder import start as probe

        sample_plan = probe(working, f"sample.{plan['ext']}")
        sample_track = next((item for item in sample_plan["streams"]
                             if item["kind"] == "video" and not item["picture"]), None)
        if sample_track is None:
            raise ValueError("No video stream in hourly retry input")
    if not model.get("encoder"):
        codec = model.get("codec", "hevc").split("-")[0]
        model["encoder"] = automatic_encoder(codec, variables, encode_ffmpeg, plan.get("gpu_index", 1),
                                             cancelled=cancelled, log=log)
        validate(model,manual=manual)
    explicit_threads = model.get("vmaf_threads", 0) if model["mode"] == 3 else 0
    if model["mode"]!=3:
        model=automatic_settings(model,sample_track["width"],sample_track["height"])
    model["vmaf_threads"] = vmaf_thread_count(variables, explicit_threads)
    try:
        minimum_vmaf = Single(model["min_vmaf"])
    except OverflowError:
        minimum_vmaf = math.inf
    start=sample_plan.get("start_time") or 0
    stream_duration=sample_track.get("duration") or sample_plan["duration"]
    available=stream_duration-start
    duration=min(available,sample_plan.get("trim_end") or available)
    if not duration>0 or not math.isfinite(duration):
        raise ValueError("Cannot optimize media with unknown duration")
    kind=model.get("codec","hevc")
    codec=kind.split("-")[0]
    ten_bit=kind.endswith("-10bit") or (kind in ("hevc","h264") and "10" in track["pix"])
    pix="yuv420p10le" if ten_bit else "yuv420p"
    codec_matches=track["codec"].lower()==codec
    pending_transform=any(track.get(key) for key in ("crop","scaling","tone_map","burn_subtitle"))
    force=pending_transform or (model.get("force_codec",False) and not codec_matches)
    resolution=resolution_class(track["width"],track["height"])
    bitrate_key={"sd":"max_bitrate_sd","720":"max_bitrate720","4k":"max_bitrate4k"}.get(resolution,"max_bitrate1080")
    limit=model.get(bitrate_key,model.get(LEGACY_BITRATE))
    preset = PRESETS[model.get("encoder_speed",0)]
    if codec == "vp9":
        base = {"c":"vp9","preset":preset}
    else:
        base = {"c":"libx264" if codec=="h264" else "libx265","pix_fmt":pix,"preset":preset}
    mac=model.get("encoder")=="Mac VideoToolbox"
    if mac:
        base.update(c=codec+"_videotoolbox",pix_fmt="p010le" if ten_bit else "nv12")
    if codec=="av1":
        base.update(c="libsvtav1",preset=str((0,2,4,5,6,8,10)[model.get("encoder_speed",0)+3]))
    nvidia=model.get("encoder")=="NVIDIA"
    qsv=model.get("encoder")=="Intel QSV"
    vaapi=model.get("encoder")=="VAAPI"
    if nvidia or qsv or vaapi:
        fps=track.get("source_fps") or "0"
        gop=0 if fps=="0/0" else round(5*Fraction(fps))
        base.update(g=str(gop),pix_fmt="p010le" if ten_bit else "nv12")
        if nvidia:
            base.update(c=codec+"_nvenc",preset=f"p{4-model.get('encoder_speed',0)}",rc="vbr")
        elif vaapi:
            base.update(c=codec+"_vaapi",preset=PRESETS[model.get("encoder_speed",0)])
        else:
            base.update(c=codec+"_qsv",preset=PRESETS[model.get("encoder_speed",0)])
            if codec!="av1":
                base.update(look_ahead="1",look_ahead_depth="40")
    amd=model.get("encoder")=="AMD AMF"
    vulkan=model.get("encoder")=="Vulkan"
    if amd:
        speed=model.get("encoder_speed",0)
        base={"c":codec+"_amf","rc":"cqp","quality":"quality" if speed<0 else "speed" if speed>0 else "balanced",
              "pix_fmt":"p010le" if ten_bit else "nv12"}
    if vulkan:
        base.update(c=codec+"_vulkan")
    if codec == "hevc" and (ten_bit or kind == "hevc-8bit"):
        base["profile"] = "main10" if ten_bit else "main"
    src=Path(sample_plan["path"])
    original=src.stat().st_size
    source_rate=sample_plan.get("optimizer_source_bitrate")
    if source_rate is None:
        source_rate=source_video_bitrate(sample_plan["streams"],sample_plan.get("container_bitrate",0),original)
    source_rate = Single(source_rate)
    if source_rate<=0:
        raise ValueError("Unable to determine video bitrate")
    if limit and codec_matches and not force:
        # The builder multiplies the configured Int32 limit before converting to Single.
        limit_bps = (limit * 1000 + 2**31) % 2**32 - 2**31
        if source_rate <= Single(limit_bps):
            if log:
                log(f"Bitrate ({source_rate}) and codec ({track['codec'].lower()}) acceptable, skipping encode.")
            return False
    from native_builder import encoder_custom_parameters

    sample_parameters = tuple(encoder_custom_parameters(plan))
    score_ffmpeg = vmaf_executable(variables, encode_ffmpeg)
    qsv_quality = None
    if qsv:
        check_cancelled(cancelled)
        qsv_quality = qsv_quality_option(encode_ffmpeg, base["c"], plan.get("gpu_index", 1))
        check_cancelled(cancelled)
        if qsv_quality == "q":
            base.pop("look_ahead", None)
            base.pop("look_ahead_depth", None)
    if on_step_info:
        on_step_info("Optimizing", "Extracting Samples")
    on_status = partial(on_step_info, "Status") if on_step_info else None
    windows=sample_windows(duration,model["sample_length_seconds"],model["samples"])
    started = time.monotonic()
    with agent_workspace.scratch(src) as directory:
        root=Path(directory)
        sample_sources=extract_sample_files(src,sample_track["index"],start,windows,root,sample_plan.get("source_ext"),
                                           ffmpeg=encode_ffmpeg,cancelled=cancelled)
        if not sample_sources:
            raise ValueError("No samples extracted.")
        windows=list(sample_sources)
        reference_sizes={window: path.stat().st_size for window,path in sample_sources.items()}
        track_for_sample={**sample_track,"gpu_index":plan.get("gpu_index",1),"device":plan.get("device")}
        if plan.get("draftboard_video_formula"):
            track_for_sample.pop("fps_filter", None)
        if track.get("burn_subtitle"):
            track_for_sample["sample_subtitle"]=burn_subtitle_file(
                plan,track["burn_subtitle"],root,execute=partial(run,cancelled=cancelled))
        step=1 if mac or amd or qsv else 0.5
        lower = round_compression_bound(Single(model["quality_lower_bound"]),step)
        upper = round_compression_bound(Single(model["quality_upper_bound"]),step)
        inverse = upper < lower
        inverse_origin = Single(lower + upper)
        lo, hi = sorted((lower, upper))
        trials=[]
        chosen=None
        previous=None
        best_rank=None
        additional_windows=[]
        has_acceptable_trial=False
        size_limit=Single(model.get("max_size_percent",90))
        def encode_sample(seek, length, options, *, size_only=False):
            # Subtitle timestamps refer to the original timeline. Stream copy can
            # retain frames before the requested seek, so decode that window directly.
            segment = None if track.get("burn_subtitle") else sample_sources[(seek, length)]
            return measure_candidate(src, track_for_sample, start+seek, length,
                root/"candidate.mkv", options, model, size_only=size_only, encode_ffmpeg=encode_ffmpeg, score_ffmpeg=score_ffmpeg,
                cancelled=cancelled, on_status=None if size_only else on_status, sample_source=segment,
                custom_parameters=sample_parameters)

        def measure_trial_samples(quality, options, preview):
            results = []
            total = len(windows)
            for index, (seek, length) in enumerate(windows, 1):
                check_cancelled(cancelled)
                if on_step_info:
                    detail = f"Testing Compression {quality:.1f}"
                    if total > 1:
                        detail += f" ({index} of {total})"
                    on_step_info("Optimizing", detail)
                if on_progress:
                    # The reference rounds the fraction before multiplying in single precision.
                    on_progress(float(Single(Single(index / total) * 100)))
                try:
                    score, size = encode_sample(seek, length, options)
                except InterruptedError:
                    raise
                except (ValueError, OSError, subprocess.TimeoutExpired) as error:
                    logging.getLogger(__name__).warning("VMAF sample at %s seconds failed: %s", start+seek, error)
                    if not preview:
                        break
                    if log:
                        log(f"Failed computing VMAF: {error}")
                    continue
                finally:
                    if on_status:
                        on_status(None)
                results.append(((seek, length), Single(score), size))
            return results

        for iteration in range(-1, model["max_iterations"]):
            preview = iteration == -1
            cached = None
            if preview:
                quality = round_compression(Single(inverse_origin / 2), step)
            else:
                if lo>hi:
                    break
                compression = round_compression(Single(Single(lo + hi) / 2), step)
                if previous is not None and abs(Single(compression - previous)) < Single(0.05):
                    break
                previous=compression
                quality=Single(inverse_origin - compression) if inverse else compression
                cached = next((trial for trial in trials
                               if abs(Single(trial[0] - quality)) < Single(step / 2)), None)
            if cached is None:
                quality_keys=("qp_i","qp_p","qp_b") if amd else ("qp",) if vulkan else ("q",) if mac or vaapi else ("cq",) if nvidia else (qsv_quality,) if qsv else ("crf",)
                options={**base,**dict.fromkeys(quality_keys,str(quality))}
                if manual_template is not None:
                    options = manual_options(manual_template,quality,base["quality"] if amd else base["preset"])
                results = measure_trial_samples(quality, options, preview)
                if not preview and len(results)!=len(windows):
                    hi=compression
                    continue
                if preview:
                    if not results:
                        error = NativeMediaFailure if manual_template is not None else ValueError
                        raise error("Failed to compute VMAF for the samples")
                    selected=representative_samples([score for _,score,_ in results],model.get("samples_tested",len(results)))
                    results=[results[index] for index in selected]
                    kept={window for window,_,_ in results}
                    additional_windows=[window for window in windows if window not in kept]
                    windows=[window for window,_,_ in results]
                score = Single(sum(score for _, score, _ in results) / len(results))
                meets_vmaf = score >= minimum_vmaf
                sample_sizes = [(window, size) for window, _, size in results]
                if not preview and (meets_vmaf or not has_acceptable_trial):
                    for seek,length in additional_windows:
                        try:
                            size=encode_sample(seek,length,options,size_only=True)
                        except InterruptedError:
                            raise
                        except (ValueError,OSError,subprocess.TimeoutExpired) as error:
                            logging.getLogger(__name__).warning("Size sample at %s seconds failed: %s",start+seek,error)
                            continue
                        sample_sizes.append(((seek, length), size))
                size_percent = sampled_size_percent(sample_sizes, reference_sizes)
                trial=(quality,size_percent,options,score)
                trials.append(trial)
                has_acceptable_trial |= meets_vmaf and size_percent<size_limit
                rank=trial_rank(quality,score,size_percent,100,size_limit,minimum_vmaf,inverse)
                if best_rank is None or rank>best_rank:
                    best_rank=rank
                    chosen=trial
            else:
                _, size_percent, _, score = cached
                meets_vmaf = score >= minimum_vmaf
            if preview:
                continue
            if meets_vmaf:
                lo=compression
            elif not force and size_percent>size_limit:
                break
            else:
                hi=compression
    check_cancelled(cancelled)
    if chosen is None:
        return False
    compression,size_percent,options,score=chosen
    forced = size_percent > size_limit or score < minimum_vmaf
    if forced:
        if not force:
            if log:
                log("❌ No acceptable quality found and forceEncoding is off.")
                log("Encoding will not produce a smaller file, skipping encoding")
            return False
        if log:
            log("⚠️ No acceptable result found for VMAF; using one based on size.")
    elif log:
        size_text = f"{size_percent:.2f}".rstrip("0").rstrip(".")
        score_text = f"{score:.2f}".rstrip("0").rstrip(".")
        log(f"🏁 Selected Quality: {compression} with size {size_text}% and VMAF {score_text}")
    if codec == "vp9" and manual_template is None:
        if "10" in track["pix"]:
            # The reference applies the source-depth flag only to the final encode.
            options = {**options,"pix_fmt":"p010le"}
        track["planned_codec"] = codec
    elapsed = time.monotonic() - started
    trial = dict(encoder=options["c"],width=track["width"],height=track["height"],
                 evaluations=len(trials),vmaf=score,quality=compression,
                 elapsed_seconds=elapsed,estimated_size_percent=float(size_percent),forced=forced)
    from file_properties import ACCESS
    if record := variables.get(ACCESS):
        statistic = vmaf_statistic(trial, elapsed, size_percent, forced)
        check_cancelled(cancelled)
        record("record-running-total", "VMAF", statistic)
    estimate = int(Single(Single(Single(original) * size_percent) / 100))
    video_duration=sample_plan.get("optimizer_video_duration",sample_track.get("duration")) or 0
    variables.update(OptimizedValue=compression,OptimizedEstimate=estimate,
                     OptimizedEstimatePerHour=int(estimate/(video_duration/3600)) if video_duration>0 else 0)
    track["optimizer_trial"] = options.copy(), trial
    track["opts"]=options
    return True
