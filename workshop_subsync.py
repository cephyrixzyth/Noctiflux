"""Run the Workshop subtitle synchronization task."""

from contextlib import nullcontext
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from uuid import UUID

import subtitle_timing
from media_ops import INPUT_OPTIONS

MISSING_AUDIO = "Reference audio not found or expired. Upload a file first and pass its GUID."


def cue_count(text, format_):
    lines = text.split("\n")
    if format_ == "srt":
        return sum("-->" in line for line in lines)
    return sum(line.lstrip().lower().startswith("dialogue:") for line in lines)


def reference(root, value):
    try:
        audio = root / str(UUID(value))
        if audio.is_file():
            return audio
    except (AttributeError, TypeError, ValueError):
        pass
    raise ValueError(MISSING_AUDIO)


def synchronize(fields, root, settings, workspace=None):
    text = fields.get("subtitlecontent")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Subtitle content must not be empty.")
    if len(text.encode("utf-8")) > 16 * 1024**2:
        raise ValueError("Subtitle text exceeds 16 MiB")
    supplied = fields.get("format") or ""
    format_ = supplied.strip().lstrip(".").lower() if supplied.strip() else "srt"
    if format_ not in ("srt", "ass", "ssa"):
        raise ValueError(f"Unsupported subtitle format '{supplied}'. Supported formats: srt, ass, ssa.")
    audio = reference(root, fields.get("fileguid"))
    offset = fields.get("maxoffsetseconds", 0)
    fix_framerate = fields.get("fixframerate", True)
    if type(offset) is not int or type(fix_framerate) is not bool:
        raise ValueError("Invalid subtitle synchronization inputs")
    max_offset = offset if offset > 0 else settings["offset"]
    ffmpeg_dir = os.environ.get("NOCTIFLUX_WORKSHOP_FFMPEG_DIR") or os.environ.get("WORKSHOP_FFMPEG_DIR")
    ffmpeg = str(Path(ffmpeg_dir) / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")) if ffmpeg_dir else "ffmpeg"
    try:
        directory = nullcontext(workspace) if workspace else TemporaryDirectory(prefix="noctiflux-workshop-sync-")
        with directory as folder:
            wav = Path(folder) / "reference.wav"
            decoded = subprocess.run([ffmpeg, "-nostdin", "-v", "error", "-y", *INPUT_OPTIONS, "-i", audio, "-map", "0:a:0",
                                      "-ac", "1", "-ar", str(subtitle_timing.RATE), "-c:a", "pcm_s16le", wav],
                                     stdin=subprocess.DEVNULL, capture_output=True, timeout=600)
            if decoded.returncode:
                raise ValueError("The reference audio could not be read.")
            output, shift, scale = subtitle_timing.synchronize(wav, text, format_, max_offset, fix_framerate)
    except (OSError, EOFError, subprocess.TimeoutExpired):
        raise ValueError("Failed to synchronize subtitle.") from None
    count = cue_count(output, format_)
    if settings.get("verbose"):
        print("Synchronized subtitle:\n" + output, file=sys.stderr, flush=True)
    return {"syncedSubtitle": output, "format": format_, "offsetSeconds": shift,
            "framerateScaleFactor": scale, "cueCount": count}
