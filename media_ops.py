"""Local media and archive flow operations with explicit output containers."""

import child_process
from contextlib import ExitStack, contextmanager
import tempfile
import json
import math
import os
import re
import shutil
import sys
import stat
import subprocess
import tarfile
import time
import zipfile
from pathlib import Path
from threading import Thread


@contextmanager
def preview_directory(prefix, log):
    directory = tempfile.mkdtemp(prefix=prefix)
    try:
        yield Path(directory)
    finally:
        try:
            shutil.rmtree(directory)
        except FileNotFoundError:
            pass
        except OSError as error:
            if log:
                log(f"Warning: Failed to delete temporary directory: {error}")


MEDIA_FORMATS = (
    "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,mpeg,mpegts,mxf,flv,"
    "ogg,mp3,wav,flac,aac,aiff,ac3,opus,asf,w64,caf,"
    "ico,jpeg_pipe,png_pipe,webp_pipe,bmp_pipe,tiff_pipe,gif,gif_pipe,ppm_pipe,pgm_pipe"
)
INPUT_OPTIONS = ["-protocol_whitelist", "file,pipe", "-format_whitelist", MEDIA_FORMATS]
STATIC_VMAF_BINARIES = ("/app/common/ffmpeg-static/ffmpeg", "/opt/ffmpeg-static/bin/ffmpeg")


def scoring_ffmpeg(fallback):
    """The FFmpeg installed for VMAF scoring, which the main FFmpeg may lack, or the fallback."""
    return next((path for path in STATIC_VMAF_BINARIES if Path(path).is_file()), fallback)


def scoring_rate(fps):
    """Filters that thin both videos to the same frames before VMAF compares them.

    Matroska rounds times to milliseconds. At 24 fps thinned to 12, every other frame sits exactly halfway
    between two output frames, so that rounding alone made the two videos keep different frames. The small
    shift moves such frames clear of the halfway point.
    """
    return ["setpts=PTS-STARTPTS+0.002/TB", f"fps={fps}"] if fps else []


def windows_affinity_mask(text):
    if not re.fullmatch(r"[ \t\r\n\v\f]*[+-]?[0-9]+[ \t\r\n\v\f]*\x00*", text):
        return None
    token = text.rstrip("\x00").strip(" \t\r\n\v\f")
    digits = token.lstrip("+-").lstrip("0")
    if token.startswith("-") or not digits or len(digits) > 19:
        return None
    mask = int(digits)
    return mask if mask <= 2**63-1 else None


def ffmpeg_affinity_options(variables, log):
    if sys.platform != "win32" or variables.get("FFmpegInfinity") is None:
        return {}
    from native_variables import variable_text

    configured = variable_text(variables["FFmpegInfinity"])
    log("Got FFmpeg Infinity: " + configured)
    mask = windows_affinity_mask(configured)
    return {} if mask is None else dict(processor_affinity=mask, affinity_log=log)


def apply_windows_affinity(process, mask, log):
    import ctypes
    from ctypes import wintypes

    if log:
        log(f"Using Infinity '{mask}' for process")
    try:
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        apply = kernel.SetProcessAffinityMask
        apply.argtypes = (wintypes.HANDLE, ctypes.c_size_t)
        apply.restype = wintypes.BOOL
        if mask > ctypes.c_size_t(-1).value:
            raise ValueError("Processor affinity mask exceeds this worker's pointer size")
        if not apply(int(process._handle), mask):
            raise ctypes.WinError(ctypes.get_last_error())
    except (OSError, ValueError, OverflowError) as error:
        if log:
            log(f"Failed getting infinity: {error}")


def ffmpeg_with_progress(cmd, *, elapsed=None, status_line=None, cancelled=None, input_data=None, timeout=300,
                         stats_period=None, error_tail=None, telemetry=None, stdout_chunk=None,
                         processor_affinity=None, affinity_log=None, open_process=None):
    """Run FFmpeg with optional timestamps, frame rates or CLI status lines."""
    # A flow can configure its own progress destination through custom arguments.
    report_time = elapsed if "-progress" not in cmd else None
    report_telemetry = telemetry if "-progress" not in cmd else None
    affinity = processor_affinity if sys.platform == "win32" else None
    if open_process is None and all(
            callback is None for callback in (elapsed, status_line, cancelled, telemetry, stdout_chunk)):
        if affinity is None:
            return child_process.run(cmd, input=input_data, stdin=None if input_data is not None else subprocess.DEVNULL,
                                  capture_output=True, timeout=timeout)
        stdin = subprocess.PIPE if input_data is not None else subprocess.DEVNULL
        with subprocess.Popen(cmd, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
            apply_windows_affinity(process, affinity, affinity_log)
            try:
                stdout, stderr = process.communicate(input=input_data, timeout=timeout)
            except subprocess.TimeoutExpired as error:
                process.kill()
                error.stdout, error.stderr = process.communicate()
                raise
            return subprocess.CompletedProcess(cmd, process.returncode, stdout, stderr)
    with ExitStack() as handles:
        stdin = subprocess.DEVNULL
        if input_data is not None:
            stdin = handles.enter_context(tempfile.TemporaryFile())
            stdin.write(input_data)
            stdin.seek(0)
        progress_args = []
        if report_time or report_telemetry or status_line:
            directory = handles.enter_context(tempfile.TemporaryDirectory(prefix="noctiflux-ffmpeg-"))
        if report_time or report_telemetry:
            path = Path(directory) / "progress"
            path.touch()
            records = handles.enter_context(path.open("rb"))
            progress_args += ["-progress", str(path)]
        if status_line:
            path = Path(directory) / "stderr"
            errors = handles.enter_context(path.open("w+b"))
            status_records = handles.enter_context(path.open("rb"))
            progress_args.append("-stats")
        else:
            errors = handles.enter_context(tempfile.TemporaryFile())
        if progress_args and stats_period is not None:
            progress_args += ["-stats_period", str(stats_period)]
        args = [cmd[0], *progress_args, *cmd[1:]]
        if cancelled and cancelled():
            raise InterruptedError("Processing cancelled")
        deadline = time.monotonic() + timeout if timeout is not None else None
        stream = subprocess.PIPE if stdout_chunk is not None else subprocess.DEVNULL
        popen = open_process or subprocess.Popen
        with popen(args, stdin=stdin, stdout=stream, stderr=errors) as process:
            if affinity is not None:
                apply_windows_affinity(process, affinity, affinity_log)
            reader = None
            if stdout_chunk is not None:
                def read_output():
                    while chunk := process.stdout.read1(65536):
                        stdout_chunk(chunk)

                reader = Thread(target=read_output, name="ffmpeg-preview", daemon=True)
                reader.start()
            last = None
            telemetry_offset = 0
            pending = b""
            try:
                while True:
                    status = process.poll()
                    if cancelled and cancelled():
                        raise InterruptedError("Processing cancelled")
                    if report_time:
                        records.seek(max(0, os.fstat(records.fileno()).st_size - 4096))
                        times = re.findall(rb"(?m)^out_time_us=(\d+)\r?\n", records.read())
                        if times and times[-1] != last:
                            last = times[-1]
                            report_time(int(last))
                    if report_telemetry:
                        records.seek(telemetry_offset)
                        # The terminating line ties each timestamp to its own FPS sample.
                        samples = re.split(rb"(?m)^progress=(?:continue|end)\r?\n", records.read(65536))
                        if len(samples) > 1:
                            telemetry_offset = records.tell() - len(samples[-1])
                            sample = samples[-2]
                            timestamp = re.search(rb"(?m)^out_time_us=(\d+)\r?$", sample)
                            rate = re.search(rb"(?m)^fps=([^\r\n]+)", sample)
                            try:
                                fps = float(rate[1]) if rate else None
                            except ValueError:
                                fps = None
                            if fps is not None and (not math.isfinite(fps) or fps <= 0):
                                fps = None
                            if timestamp:
                                report_telemetry(int(timestamp[1]), fps)
                    if status_line:
                        chunk = status_records.read(65536)
                        while chunk:
                            lines = re.split(rb"[\r\n]", pending + chunk)
                            pending = lines.pop()[-4096:]
                            for line in lines:
                                if line:
                                    status_line(line)
                            if status is None:
                                break
                            chunk = status_records.read(65536)
                    if status is not None:
                        break
                    if deadline is not None and time.monotonic() >= deadline:
                        raise subprocess.TimeoutExpired(cmd, timeout)
                    time.sleep(.15)
            finally:
                if process.poll() is None:
                    process.kill()
                if reader is not None:
                    reader.join()
        errors.seek(0 if error_tail is None else max(0, os.fstat(errors.fileno()).st_size - error_tail))
        return subprocess.CompletedProcess(cmd, status, stderr=errors.read())


IMAGE_OPTIONS = {
    "Convert image to PNG": ("png", "png", []),
    "Convert image to JPEG": ("jpg", "mjpeg", ["-q:v", "2"]),
    "Fit image within 1280x720": (
        "png", "png", ["-vf", "scale=w='min(iw,1280)':h='min(ih,720)':force_original_aspect_ratio=decrease"]
    ),
    "Convert image to grayscale": ("png", "png", ["-vf", "format=gray"]),
    "Flip image horizontally": ("png", "png", ["-vf", "hflip"]),
    "Flip image vertically": ("png", "png", ["-vf", "vflip"]),
    "Rotate image 90 degrees clockwise": ("png", "png", ["-vf", "transpose=clock"]),
    "Extract first video frame": ("png", "png", []),
}
AUDIO_OPTIONS = {
    "Extract audio to WAV": ("wav", "wav", "pcm_s16le", []),
    "Extract audio to FLAC": ("flac", "flac", "flac", []),
    "Extract audio to AAC": ("m4a", "ipod", "aac", ["-b:a", "192k"]),
    "Extract audio to ALAC": ("m4a", "ipod", "alac", []),
    "Normalize audio to -16 LUFS": (
        "wav", "wav", "pcm_s16le", ["-af", "loudnorm=I=-16:TP=-1.5:LRA=11", "-ar", "48000"]
    ),
}
PROBE = "Read media metadata"
ARCHIVE = "List archive contents"
SUBTITLES = "Extract first text subtitle to SRT"
OPS = [ARCHIVE]
if shutil.which("ffprobe"):
    OPS.append(PROBE)
if shutil.which("ffmpeg"):
    OPS.extend([*IMAGE_OPTIONS, *AUDIO_OPTIONS, SUBTITLES])


def run_media(args, output):
    result = child_process.run(args, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.PIPE,
                            timeout=300, check=False)
    if result.returncode:
        detail = result.stderr.decode("utf-8", "replace").strip()
        raise ValueError(detail[-1200:] or f"Media tool exited with code {result.returncode}")


def archive_entries(src):
    if zipfile.is_zipfile(src):
        with zipfile.ZipFile(src) as archive:
            for member in archive.infolist():
                mode = member.external_attr >> 16
                kind = "directory" if member.is_dir() else "symlink" if stat.S_ISLNK(mode) else "file"
                yield dict(path=member.filename, kind=kind, bytes=member.file_size)
        return
    with tarfile.open(src, "r|*") as archive:
        for member in archive:
            if member.isfile():
                kind = "file"
            elif member.isdir():
                kind = "directory"
            elif member.issym():
                kind = "symlink"
            elif member.islnk():
                kind = "hardlink"
            else:
                kind = "special"
            yield dict(path=member.name, kind=kind, bytes=member.size)


def apply(op, src, dst, name):
    """Write the operation's output and return its display filename."""
    if op not in OPS:
        raise ValueError(f"Unavailable media operation: {op}")
    if op == ARCHIVE:
        try:
            with Path(dst).open("w", encoding="utf-8") as output:
                output.write('[\n')
                for index, member in enumerate(archive_entries(src)):
                    if index:
                        output.write(',\n')
                    json.dump(member, output, ensure_ascii=True)
                output.write('\n]\n')
        except (tarfile.TarError, zipfile.BadZipFile, OSError, EOFError):
            Path(dst).unlink(missing_ok=True)
            raise
        return name + ".contents.json"
    if op == PROBE:
        cmd = ["ffprobe", "-v", "error", *INPUT_OPTIONS, "-show_format", "-show_streams",
               "-show_chapters", "-print_format", "json", "-i", str(src)]
        with Path(dst).open("wb") as output:
            run_media(cmd, output)
        return name + ".media.json"
    if op in IMAGE_OPTIONS:
        extension, codec, settings = IMAGE_OPTIONS[op]
        args = ["-map", "0:v:0", "-frames:v", "1", *settings, "-c:v", codec, "-f", "image2pipe"]
    elif op in AUDIO_OPTIONS:
        extension, container, codec, settings = AUDIO_OPTIONS[op]
        args = ["-map", "0:a:0", *settings, "-c:a", codec, "-f", container]
    else:
        extension = "srt"
        args = ["-map", "0:s:0", "-c:s", "srt", "-f", "srt"]
    run_media(["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
               *INPUT_OPTIONS, "-i", str(src), *args, str(dst)], subprocess.DEVNULL)
    return Path(name).stem + "." + extension

def planned_video_filters(track, options):
    import video_looks

    filters=[track["deinterlace"]] if track.get("deinterlace") else []
    filters.extend(video_looks.early(track))
    if track.get("denoise"):
        filters.append(track["denoise"])
    if track.get("tone_map"):
        output_format=options.get("pix_fmt",track["pix"])
        mapped_format="yuv420p10le" if "10" in output_format else "yuv420p"
        filters.append(track["tone_map"]+",format="+mapped_format)
    filters.extend(track[key] for key in ("crop","scaling","fps_filter") if track.get(key))
    filters.extend(video_looks.late(track))
    return filters


def subtitle_input(plan, stream):
    if "external_input" not in stream:
        return plan["path"], f'0:{stream["index"]}'
    import native_files
    filename, signature = plan["additional_inputs"][stream["external_input"] - 1]
    path = Path(filename)
    if path.is_symlink() or native_files.signature(path.stat()) != signature:
        raise ValueError("Subtitle sidecar changed after selection")
    return filename, "0:s:0"


def burn_subtitle_file(plan,burn,folder,*,execute=None):
    extension = "ass" if burn["codec"] == "ass" else "srt"
    text = burn.get("subtitle_text")
    subtitle = Path(folder)/("subtitle."+extension)
    if text is not None:
        subtitle.write_text(text,encoding="utf-8")
    else:
        source, mapping = subtitle_input(plan, burn)
        command = ["ffmpeg","-nostdin","-v","error","-i",source,"-map",mapping,str(subtitle)]
        if execute is None:
            child_process.run(command, capture_output=True, check=True)
        else:
            execute(command)
    return subtitle


def burn_subtitle_filter(subtitle,start):
    # The path is read twice, as an option value and as part of a filter chain.
    name=re.sub(r"([\\':])",r"\\\1",str(subtitle).replace(chr(92),"/") if os.name=="nt" else str(subtitle))
    overlay="subtitles=filename="+re.sub(r"([\\'\[\],;])",r"\\\1",name)
    if start:
        return f"setpts=PTS+{start}/TB,{overlay},setpts=PTS-{start}/TB"
    return overlay


def encoder_device_args(encoders,index,device):
    gpu=index-1
    if not device or device=="NONE":
        device=f"/dev/dri/renderD{128+gpu}" if gpu else None
    if any(codec.endswith("_vaapi") for codec in encoders):
        hardware="vaapi=gpu:"+(device or "/dev/dri/renderD128")
    elif device and sys.platform!="win32" and any(codec.endswith("_qsv") for codec in encoders):
        hardware="qsv=gpu:hw_any,child_device="+device
    elif gpu and any(codec.endswith("_nvenc") for codec in encoders):
        hardware=f"cuda=gpu:{gpu}"
    else:
        return []
    return ["-init_hw_device",hardware,"-filter_hw_device","gpu"]
