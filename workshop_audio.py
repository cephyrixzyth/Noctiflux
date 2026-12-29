"""Workshop audio analysis of the uploaded audio."""

import math
import os
from pathlib import Path
import re
import shutil
import subprocess

import loudness
from media_ops import INPUT_OPTIONS

MISSING_UPLOAD = "File not found or expired. Upload a file first and pass its GUID."
SCAN_TIMEOUT = 600


def normalization_filter(sound, targets):
    target, loudness_range, peak_limit = targets
    if (found := loudness.loudness(sound)) is None:
        raise ValueError("Nothing can be heard in this audio, so its loudness cannot be measured.")
    peak = sound.peak if math.isfinite(sound.peak) else -70.0
    return (
        f"loudnorm=print_format=summary:linear=false:I={target:.1f}:LRA={loudness_range:.1f}:TP={peak_limit:.1f}"
        f":measured_I={found:.2f}:measured_LRA={loudness_range:.2f}:measured_tp={peak:.2f}"
        f":measured_thresh={found - 10:.2f}:offset=0.0"
    )


def link_upload(source, name, folder):
    extension = Path(name).suffix
    if not re.fullmatch(r"\.[A-Za-z0-9]{1,16}", extension):
        extension = ""
    media = folder / (source.name + extension)
    try:
        os.link(source, media)
    except OSError:
        try:
            media.symlink_to(source.resolve(strict=True))
        except OSError:
            shutil.copyfile(source, media)
    return media


def measure(source, name, folder, targets, *, open_process=None):
    if not name or not source.is_file():
        raise ValueError(MISSING_UPLOAD)
    if any(type(value) not in (int, float) or not math.isfinite(value) for value in targets):
        raise ValueError("Invalid loudness target")
    media = link_upload(source, name, folder)
    command = loudness.command("ffmpeg", media, INPUT_OPTIONS)
    try:
        with (open_process or subprocess.Popen)(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
            try:
                stdout, stderr = process.communicate(timeout=SCAN_TIMEOUT)
            except subprocess.TimeoutExpired:
                process.kill()
                raise
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ValueError(f"Failed to analyze audio: {error}") from None
    if process.returncode:
        raise ValueError("Failed to analyze audio: " + stderr.decode(errors="replace").strip()[-500:])
    return normalization_filter(loudness.read(stdout, stderr), targets)
