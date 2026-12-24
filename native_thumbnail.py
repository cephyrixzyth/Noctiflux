"""Video Create Thumbnail sidecar and job preview."""
import child_process
import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

import library_inputs
import native_files
from media_ops import INPUT_OPTIONS
from native_convert import ConvertOperation, RESIZE, image_helper
from native_media import FIRST_VIDEO_DURATION, VideoTimeSpan, duration_ticks
from native_optimize import encoder_executable
from native_variables import expand

KIND = "video.thumbnail"


def supports(model):
    if set(model) - {"width","height","resize_mode","time","use_percent","percent","output_file","skip_black_frames"}:
        return False
    try:
        duration_ticks(model.get("time", "00:00:00"))
    except (ValueError, TypeError):
        return False
    return (all(type(model.get(k, 0)) is int and -(2**31) <= model.get(k, 0) < 2**31 for k in ("width","height","resize_mode","percent"))
            and all(type(model.get(k, False)) is bool for k in ("use_percent","skip_black_frames"))
            and (model.get("output_file") is None or isinstance(model["output_file"], str)))


def capture_positions(model, duration_ticks_value, log):
    ticks_per_second = 10_000_000
    requested = duration_ticks(model.get("time", "00:00:00"))
    if model.get("use_percent"):
        seconds = (duration_ticks_value / ticks_per_second) * (model.get("percent", 0) / 100)
        requested = int(seconds * ticks_per_second)
        log(f"Info: Percent time: {VideoTimeSpan(requested / ticks_per_second)} seconds")
    position = (int(duration_ticks_value * (requested / ticks_per_second))
                if requested < ticks_per_second else min(requested, duration_ticks_value))
    offset = max(int(duration_ticks_value * 0.1), 10 * ticks_per_second)
    retry = position + offset if position + offset < duration_ticks_value else max(0, position - offset)
    return position, retry


def create(model, path, original, variables, log):
    ffmpeg = encoder_executable(variables)
    duration = variables.get(FIRST_VIDEO_DURATION, variables["video.duration"])
    positions = capture_positions(model, round(duration * 10_000_000), log)
    target = expand(model.get("output_file") or "", variables)
    if not target.strip():
        target = str(Path(original).with_suffix(".jpg"))
    dotnet, helper = image_helper()
    with TemporaryDirectory(dir=Path(path).parent) as tmp:
        frame = Path(tmp)/"frame.png"
        for attempt, position in enumerate(positions):
            # The reference retries the same PNG path and accepts an existing capture.
            result = child_process.run([ffmpeg,"-nostdin","-n","-v","error","-ss",str(int(position / 10_000_000)),*INPUT_OPTIONS,
                                     "-i",str(path),"-frames:v","1","-update","1",str(frame)],capture_output=True)
            if not frame.is_file():
                log(f"Error: FFmpeg failed to capture thumbnail: {result.returncode}")
                log("Warning: Failed to generate a thumbnail" + (" 2" if attempt else ""))
                return None
            if attempt or not model.get("skip_black_frames", True):
                break
            score = child_process.run([dotnet, str(helper), "darkness", str(frame)], capture_output=True)
            if score.returncode:
                log("Warning: Falied to calculate darkness: " + score.stderr.decode(errors="replace").strip())
                break
            darkness = int(score.stdout)
            log(f"Info: Darkness level detected: {darkness}")
            if darkness <= 90:
                break
        output = Path(tmp)/"thumbnail.png"
        width, height = model.get("width", 0), model.get("height", 0)
        if min(width, height) < 0 or width == height == 0:
            log("Error: Failed to resize thumbnail: Width and height must be positive values, or one dimension must be 0 to maintain aspect ratio.")
            return None
        magick = os.environ.get("NOCTIFLUX_THUMBNAIL_IMAGEMAGICK")
        if magick:
            settings = {"Format":"png", "Quality":100, "imagemagick_path":magick,
                        "dimensions":(width, height, model.get("resize_mode", 2))}
            try:
                ConvertOperation(RESIZE, settings).run(frame, output, frame.name)
            except (ValueError, OSError, RuntimeError):
                log("Info: Failed to resize using ImageMagick, falling back to the Noctiflux image helper")
        if not output.is_file():
            result = child_process.run([dotnet,str(helper),str(frame),str(output),"100","png",f"resize:{width}:{height}"],capture_output=True)
            if result.returncode:
                log("Error: Failed to resize thumbnail: " + result.stderr.decode(errors="replace").strip())
                return None
        try:
            root, parts = native_files.sidecar_destination(Path(path).parent, target)
            with library_inputs.parent_directory(root, parts[:-1]) as parent:
                native_files.publish_sidecar(output, parent, parts[-1])
        except (OSError,ValueError) as error:
            log("Warning: Failed to move file: " + str(error))
            return None
        log("Info: Thumbnail Path: " + target)
        variables["ThumbnailPath"] = target
        with output.open("rb") as stream:
            return subprocess.check_output([dotnet,str(helper),"thumbnail"],stdin=stream)
