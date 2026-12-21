"""Forge audio analysis using the uploaded audio and the configured rsgain scanner."""

import math
import os
from pathlib import Path
import re
import shutil
import subprocess

from media_ops import INPUT_OPTIONS

MISSING_UPLOAD = "File not found or expired. Upload a file first and pass its GUID."
SCAN_TIMEOUT = 600
UNSUPPORTED_AUDIO = ("not of a supported type", "No valid files were specified")


def scanner_executable():
    if configured := os.environ.get("NOCTIFLUX_RSGAIN"):
        return configured
    command = "rsgain.exe" if os.name == "nt" else "rsgain"
    installed = Path.home() / ".local/share/noctiflux/tools" / command
    if installed.is_file():
        return str(installed)
    if tool := shutil.which(command):
        return tool
    raise ValueError("Forge Audio Normalization requires rsgain. Install it or set NOCTIFLUX_RSGAIN.")


def normalization_filter(report, targets):
    target, loudness_range, peak_limit = targets
    for row in report.split("\n"):
        fields = row.split("\t")
        if len(fields) < 5 or fields[0].strip().casefold() == "filename":
            continue
        try:
            loudness = float(fields[1].replace(" LUFS", "").strip())
        except ValueError:
            continue
        if not math.isfinite(loudness):
            continue
        try:
            peak = float(fields[4].replace(" dB", "").strip())
        except ValueError:
            peak = -70.0
        if not math.isfinite(peak):
            peak = -70.0
        return (
            f"loudnorm=print_format=summary:linear=false:I={target:.1f}:LRA={loudness_range:.1f}:TP={peak_limit:.1f}"
            f":measured_I={loudness:.2f}:measured_LRA={loudness_range:.2f}:measured_tp={peak:.2f}"
            f":measured_thresh={loudness - 10:.2f}:offset=0.0"
        )
    raise ValueError("Failed to parse rsgain output:\n" + report)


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


def run_tool(command, open_process, task_log, *, input_options=()):
    if task_log:
        task_log("Executing: " + subprocess.list2cmdline([os.fspath(value) for value in command]))
    if input_options:
        command = [*command[:2], *input_options, *command[2:]]
    popen = open_process or subprocess.Popen
    with popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
        try:
            stdout, stderr = process.communicate(timeout=SCAN_TIMEOUT)
        except subprocess.TimeoutExpired:
            process.kill()
            raise
    report = stdout.decode(errors="replace") + "\n" + stderr.decode(errors="replace")
    if task_log:
        task_log("Output:\n" + report)
    return report


def scan(scanner, path, open_process, task_log):
    return run_tool([scanner, "custom", "-s", "s", "-O", "-q", path], open_process, task_log)


def measure(source, name, folder, targets, *, open_process=None, task_log=None):
    if not name or not source.is_file():
        raise ValueError(MISSING_UPLOAD)
    if any(type(value) not in (int, float) or not math.isfinite(value) for value in targets):
        raise ValueError("Invalid loudness target")
    scanner = scanner_executable()
    media = link_upload(source, name, folder)
    try:
        if task_log:
            task_log("Running rsgain scan...")
        report = scan(scanner, media, open_process, task_log)
        if any(indicator in report for indicator in UNSUPPORTED_AUDIO):
            if task_log:
                task_log("rsgain rejected source format, retrying with temporary FLAC...")
            flac = folder / "normalized-source.flac"
            run_tool(["ffmpeg", "-hide_banner", "-i", media, "-vn", "-sn", "-dn", "-map", "0:a:0",
                      "-c:a", "flac", "-y", flac], open_process, task_log,
                     input_options=("-nostdin", *INPUT_OPTIONS))
            if not flac.is_file():
                raise ValueError("Failed to create FLAC fallback for rsgain analysis.")
            report = scan(scanner, flac, open_process, task_log)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ValueError(f"Failed to analyze audio: {error}") from None
    normalized = normalization_filter(report, targets)
    if task_log:
        task_log("Loudnorm filter: " + normalized)
    return normalized
