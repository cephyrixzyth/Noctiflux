"""Standalone desktop media conversions."""
import json
import math
import os
import re
import shlex
import subprocess
import tempfile
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from datetime import datetime, timedelta
from fractions import Fraction

from native_media import VideoTimeSpan
from native_variables import Double, Int64, expand, format_value


AUDIO_CODECS = {
    "mp3": ("libmp3lame", ".mp3"), "aac": ("aac", ".m4a"),
    "flac": ("flac", ".flac"), "opus": ("libopus", ".opus"),
    "vorbis": ("libvorbis", ".ogg"), "wav": ("pcm_s16le", ".wav"),
}
MEDIA_JOB = ContextVar("desktop_media_job", default=(None, None))
MEDIA_PROGRESS = ContextVar("desktop_media_progress", default=None)
MEDIA_FRAME_PROGRESS = ContextVar("desktop_frame_progress", default=None)
MEDIA_CROP = ContextVar("desktop_media_crop", default=None)
MEDIA_PREVIEW = ContextVar("desktop_media_preview", default=None)


class ConversionCancelled(ValueError):
    def __init__(self):
        super().__init__("Job canceled by user.")


@contextmanager
def capture_media_job(writer, cancelled, progress=None, *, frame_progress=None, on_crop=None, on_preview=None):
    token = MEDIA_JOB.set((writer, cancelled))
    progress_token = MEDIA_PROGRESS.set(progress)
    frame_token = MEDIA_FRAME_PROGRESS.set(frame_progress)
    crop_token = MEDIA_CROP.set(on_crop)
    preview_token = MEDIA_PREVIEW.set(on_preview)
    try:
        yield
    finally:
        MEDIA_PREVIEW.reset(preview_token)
        MEDIA_CROP.reset(crop_token)
        MEDIA_FRAME_PROGRESS.reset(frame_token)
        MEDIA_PROGRESS.reset(progress_token)
        MEDIA_JOB.reset(token)


def check_cancelled(cancelled):
    if cancelled is not None and cancelled():
        raise ConversionCancelled()


def run_cancellable(args, cancelled):
    check_cancelled(cancelled)
    with subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
        while True:
            try:
                stdout, stderr = process.communicate(timeout=.2)
                check_cancelled(cancelled)
                return subprocess.CompletedProcess(args, process.returncode, stdout, stderr)
            except subprocess.TimeoutExpired:
                if not cancelled():
                    continue
                process.terminate()
                try:
                    process.communicate(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.communicate()
                raise ConversionCancelled() from None


def run_media(args):
    log, cancelled = MEDIA_JOB.get()
    if log:
        log(shlex.join(map(str,args)), "Debug")
    result = (run_cancellable(args,cancelled) if cancelled is not None else
              subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True))
    return check_media_result(log, result)


def check_media_result(log, result):
    diagnostic = result.stderr.decode(errors="replace").strip()
    if log and diagnostic:
        log(diagnostic, "Error" if result.returncode else "Warning")
    if result.returncode:
        raise ValueError(diagnostic or "Media conversion failed")
    return result


def run_media_encode(args, duration, *, start=0, end=99, label=None, track_frames=False, preview_copy=None):
    progress = MEDIA_PROGRESS.get()
    frame_progress = MEDIA_FRAME_PROGRESS.get() if track_frames else None
    show_preview = MEDIA_PREVIEW.get() if preview_copy is not None else None
    try:
        seconds = float(duration)
    except (TypeError, ValueError):
        seconds = 0
    timed = bool(progress or frame_progress) and math.isfinite(seconds) and seconds > 0
    if not timed and show_preview is None:
        return run_media(args)

    from media_ops import ffmpeg_with_progress

    log, cancelled = MEDIA_JOB.get()
    check_cancelled(cancelled)
    if log:
        log(shlex.join(map(str, args)), "Debug")

    started = False

    def notify(microseconds, fps=None):
        nonlocal started
        started = True
        fraction = min(1, microseconds / (seconds * 1_000_000))
        percent = start + (end - start) * fraction
        if frame_progress is not None:
            frame_progress(percent, label, fps)
        else:
            progress(percent, label)

    def execute(command, reader=None):
        return ffmpeg_with_progress(command, elapsed=notify if timed and frame_progress is None else None,
                                    telemetry=notify if timed and frame_progress is not None else None,
                                    cancelled=cancelled, timeout=None, stats_period=.25,
                                    stdout_chunk=reader.feed if reader is not None else None)

    try:
        if show_preview is not None:
            import desktop_video_preview as preview

            command = preview.arguments(args, preview_copy)
            if command and preview.supported(args[0]):
                reader = preview.PreviewReader(args[0], show_preview)
                result = execute(command, reader)
                if result.returncode == 0 or started or reader.received:
                    return check_media_result(log, result)
                if log:
                    log("FFmpeg could not start the live preview. Retrying the conversion.", "Warning")
                # The previous attempt may have created our private conversion output.
                args = [args[0], "-y", *args[1:]]
        return check_media_result(log, execute(args)) if timed else run_media(args)
    except InterruptedError:
        raise ConversionCancelled() from None


def audio_metadata(source):
    result = run_media(["ffprobe","-v","error","-of","json","-show_format","-show_streams",str(source)])
    data = json.loads(result.stdout)
    stream = next((s for s in data["streams"] if s.get("codec_type") == "audio"), None)
    if not stream:
        raise ValueError("The selected file has no audio stream")
    container = data.get("format", {})
    values = {"FileName": source.stem, "Extension": source.suffix.lstrip("."),
              "SampleRate": stream.get("sample_rate"), "ChannelCount": stream.get("channels"),
              "Duration": container.get("duration") or stream.get("duration"),
              "BitRate": container.get("bit_rate") or stream.get("bit_rate")}
    if values["BitRate"]:
        values["BitRate"] = Int64(values["BitRate"])
    if values["SampleRate"]:
        values["SampleRate"] = int(values["SampleRate"])
    if values["Duration"]:
        values["Duration"] = timedelta(seconds=float(values["Duration"]))
    aliases = {"artistname":"ArtistName", "album_artist":"AlbumArtist", "albumartist":"AlbumArtist",
               "tracknumber":"Track", "discnumber":"Disc", "date":"Year"}
    for tags in (container.get("tags", {}), stream.get("tags", {})):
        for key, value in tags.items():
            field = aliases.get(key.lower(), key.title())
            if field in ("Track", "Disc", "Year"):
                first = re.split(r"[/\-]", str(value), maxsplit=1)[0].strip()
                if first.isdecimal():
                    value = int(first)
            values.setdefault(field, value)
    for key, other in (("Artist","ArtistName"),("ArtistName","Artist")):
        if other in values:
            values.setdefault(key, values[other])
    return {k:v for k,v in values.items() if v is not None}


def output_path(destination, pattern, values, extension):
    rendered = expand(pattern, values) if pattern.strip() else values["FileName"]
    return safe_output_path(destination, rendered + extension)


def video_output_path(destination, pattern, values, extension):
    if not pattern.strip():
        return safe_output_path(destination, values["FileName"] + extension)
    rendered = expand(pattern, {**values, "ext": extension.lstrip(".")}, case_insensitive=True)
    if pattern.rstrip().lower().endswith(".{ext}"):
        return safe_output_path(destination, rendered)
    return safe_output_path(destination, rendered + extension)


def video_frame_rate(picture):
    for field in ("avg_frame_rate", "r_frame_rate"):
        try:
            rate = float(Fraction(picture.get(field) or "0"))
        except (ValueError, ZeroDivisionError):
            continue
        if rate > 0:
            return rate
    return 0


def video_metadata(source, container, picture):
    tags = {key.lower(): value for key, value in container.get("tags", {}).items()}
    for key, value in picture.get("tags", {}).items():
        tags.setdefault(key.lower(), value)
    if not tags.get("year"):
        date = tags.get("date_released") or tags.get("date") or ""
        year = re.match(r"^([0-9]{4})(?:[-/]|$)", date)
        if year:
            tags["year"] = int(year[1])
    values = {**tags, "FileName": source.stem, "Extension": source.suffix.lstrip("."),
              "Width": picture["width"], "Height": picture["height"], "PixelFormat": picture.get("pix_fmt", "")}
    if container.get("duration") not in (None, "", "N/A"):
        values["Duration"] = VideoTimeSpan(float(container["duration"]))
    if container.get("bit_rate") not in (None, "", "N/A"):
        values["BitRate"] = Int64(container["bit_rate"])
    frame_rate = video_frame_rate(picture)
    if frame_rate:
        values["FrameRate"] = Double(frame_rate)
    return values


def safe_output_path(destination, filename):
    parts = []
    for component in re.split(r"[\\/]", filename):
        if not component:
            continue
        if component in (".", ".."):
            raise ValueError("The rename pattern must stay inside the output directory")
        safe = format_value(component, "filename")
        if not safe:
            raise ValueError("The rename pattern produced an empty path component")
        parts.append(safe)
    base = destination.resolve()
    target = base.joinpath(*parts)
    try:
        target.parent.resolve().relative_to(base)
    except ValueError:
        raise ValueError("The output path leaves the chosen directory") from None
    return target


def save_conversion(target, encode):
    _, cancelled = MEDIA_JOB.get()
    check_cancelled(cancelled)
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".noctiflux-", dir=target.parent) as work:
        stage = Path(work) / ("output" + target.suffix)
        encode(stage)
        check_cancelled(cancelled)
        candidate = target
        number = 1
        while True:
            try:
                with candidate.open("xb"):
                    pass
                break
            except FileExistsError:
                number += 1
                candidate = target.with_name(f"{target.stem} ({number}){target.suffix}")
        try:
            check_cancelled(cancelled)
            os.replace(stage, candidate)
        except (OSError, ConversionCancelled):
            candidate.unlink(missing_ok=True)
            raise
        return candidate


def audio(source, destination, codec, bitrate=0, sample_rate=0, pattern="", *, tags=None, cover=None):
    from native_convert import encoder

    source = Path(source).resolve(strict=True)
    codec_name, extension = AUDIO_CODECS[codec]
    if bitrate < 0 or sample_rate < 0:
        raise ValueError("Bitrate and sample rate must be zero or positive")
    values = audio_metadata(source)
    duration = values.get("Duration")
    if tags:
        values.update(tags)
    target = output_path(Path(destination), pattern, values, extension)
    args = [encoder(codec_name), "-v", "error", "-nostdin", "-i", str(source), "-map_metadata", "0"]
    if extension == ".mp3":
        args += ["-c:v", "copy", "-id3v2_version", "3"]
    elif extension == ".m4a":
        args += ["-c:v", "copy", "-disposition:v", "attached_pic"]
    elif extension == ".flac":
        args += ["-c:v", "copy"]
    else:
        args.append("-vn")
    args += ["-c:a", codec_name]
    if bitrate:
        args += ["-b:a", f"{bitrate}k"]
    if sample_rate:
        args += ["-ar", str(sample_rate)]
    if tags:
        for field, name in (("Album", "album"),("AlbumArtist", "album_artist"),("Artist", "artist"),
                            ("Title", "title"),("Track", "track"),("Year","date"),("Disc","disc"),("Genre","genre")):
            if tags.get(field):
                args += ["-metadata", f"{name}={tags[field]}"]

    def encode(stage):
        run_media_encode([*args, str(stage)], duration.total_seconds() if duration else None)
        if cover:
            from native_convert import audio_helper

            dotnet, helper = audio_helper()
            run_media([dotnet,str(helper),"embed-cover",str(stage),str(cover)])

    return save_conversion(target, encode)


IMAGE_FORMATS = {"JPEG":".jpg", "PNG":".png", "WebP":".webp", "ICO":".ico", "ICNS":".icns",
                 "AVIF":".avif", "GIF":".gif", "BMP":".bmp", "TIFF":".tiff"}
RESIZE_MODES = ("Off", "Contain", "Cover", "Pad", "Fill")


def image(source, destination, output_format, quality=85, resize="Off", width=0, height=0, pattern=""):
    from native_convert import image_helper

    dotnet,_ = image_helper()
    helper = Path(os.environ.get("NOCTIFLUX_DESKTOP_IMAGE",
                  Path.home()/".local/share/noctiflux/tools/desktop-image/DesktopImage.dll"))
    if not helper.is_file():
        raise ValueError("Build desktop_image/DesktopImage.csproj and set NOCTIFLUX_DESKTOP_IMAGE to its published DLL.")
    if not 1 <= quality <= 100:
        raise ValueError("Choose a quality from 1 to 100")
    if resize not in RESIZE_MODES or (resize != "Off" and min(width,height) < 1):
        raise ValueError("Choose a resize mode and positive dimensions")
    source = Path(source).resolve(strict=True)
    extension = IMAGE_FORMATS[output_format]
    stem = source.stem
    if pattern.strip():
        values = json.loads(run_media([dotnet,str(helper),"info",str(source)]).stdout)
        if values.get("DateTaken"):
            values["DateTaken"] = datetime.fromisoformat(values["DateTaken"])
        stem = expand(pattern,{k:v for k,v in values.items() if v is not None})
        stem = str(Path(stem).with_suffix("")) if Path(stem).suffix else stem
    target = output_path(Path(destination), "", {"FileName":stem}, extension)

    def encode(stage):
        run_media([dotnet,str(helper),"encode",str(source),str(stage),output_format,resize,
             str(width),str(height),str(quality)])

    return save_conversion(target,encode)


def animated_gif(source, destination, height=480, frame_rate=12, pattern=""):
    from native_convert import INPUT_OPTIONS

    if height not in (0, 480, 720, 1080, 1440, 2160) or not math.isfinite(frame_rate) or frame_rate < 0:
        raise ValueError("Choose a target resolution and a nonnegative frame rate")
    source = Path(source).resolve(strict=True)
    info = json.loads(run_media(["ffprobe","-v","error",*INPUT_OPTIONS,
                                "-show_format","-show_streams","-of","json","-i",str(source)]).stdout)
    video = next((s for s in info["streams"] if s.get("codec_type")=="video"
                  and not s.get("disposition",{}).get("attached_pic")),None)
    if not video:
        raise ValueError("The selected file has no video stream")
    height = min(height or video["height"], video["height"])
    frame_rate = frame_rate or video_frame_rate(video) or 12
    filters = f"fps={frame_rate:g},scale=-2:{height}:flags=lanczos"
    values = video_metadata(source, info.get("format", {}), video)
    target = video_output_path(Path(destination), pattern, values, ".gif")

    def encode(stage):
        palette = stage.with_name("palette.png")
        args = ["ffmpeg","-nostdin","-v","error","-i",str(source)]
        duration = info.get("format", {}).get("duration")
        run_media_encode([*args, "-vf", filters + ",palettegen=stats_mode=diff", str(palette)],
                         duration, end=40, label="Preparing palette")
        run_media_encode([*args, "-i", str(palette), "-filter_complex",
                          filters+"[x];[x][1:v]paletteuse=dither=bayer:bayer_scale=5", str(stage)],
                         duration, start=40, label="Encoding GIF")

    return save_conversion(target,encode)
