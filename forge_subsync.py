"""Run the Forge subtitle synchronization task with ffsubsync."""

from contextlib import nullcontext
from importlib.util import find_spec
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from uuid import UUID

from media_ops import INPUT_OPTIONS

MISSING_TOOL = "ffsubsync is not installed in the Forge runtime."
MISSING_AUDIO = "Reference audio not found or expired. Upload a file first and pass its GUID."
OFFSET = re.compile(r"offset seconds:\s*(-?[0-9]+(?:\.[0-9]+)?)", re.IGNORECASE)
SCALE = re.compile(r"framerate scale factor:\s*(-?[0-9]+(?:\.[0-9]+)?)", re.IGNORECASE)
ENTRYPOINT = "import sys; from ffsubsync.ffsubsync import main; sys.exit(main())"


def tool_command():
    configured = os.environ.get("NOCTIFLUX_FORGE_SUBSYNC_PYTHON") or os.environ.get("FORGE_PYTHON")
    if configured:
        return [configured, "-c", ENTRYPOINT]
    tools = Path.home() / ".local/share/noctiflux/tools"
    executable = "Scripts/python.exe" if os.name == "nt" else "bin/python"
    installed = tools / "subsync-313" / executable
    if installed.is_file():
        return [str(installed), "-c", ENTRYPOINT]
    if find_spec("ffsubsync") is not None:
        return [sys.executable, "-c", ENTRYPOINT]
    if tool := shutil.which("ffsubsync"):
        return [tool]
    raise ValueError(MISSING_TOOL)


def timing(log):
    offsets = OFFSET.findall(log)
    scales = SCALE.findall(log)
    return float(offsets[-1]) if offsets else 0.0, float(scales[-1]) if scales else 1.0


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


def run_synchronizer(args, task_log):
    if task_log is None:
        result = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, timeout=600)
        return result.returncode, (result.stdout + b"\n" + result.stderr).decode("utf-8", errors="replace")

    task_log("Executing: " + subprocess.list2cmdline(args))
    with subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, encoding="utf-8", errors="replace") as process:
        lines = []

        def capture():
            for line in process.stdout:
                lines.append(line)
                if line.strip():
                    task_log("[process] " + line.rstrip("\n"))

        reader = Thread(target=capture, name="forge-subtitle-sync-output")
        reader.start()
        try:
            code = process.wait(timeout=600)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
            raise
        finally:
            reader.join()
    task_log(f"Process exited with code {code}.")
    return code, "".join(lines)


def synchronize(fields, root, settings, workspace=None, *, task_log=None):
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
    vad = settings["vad"].strip().lower() or "webrtc"
    if task_log:
        task_log(f"SubtitleSync config: format={format_}, maxOffsetSeconds={max_offset}, "
                 f"fixFramerate={fix_framerate}, vad={vad}")
    command = tool_command()
    ffmpeg_dir = os.environ.get("NOCTIFLUX_FORGE_FFMPEG_DIR") or os.environ.get("FORGE_FFMPEG_DIR")
    ffprobe = str(Path(ffmpeg_dir) / ("ffprobe.exe" if os.name == "nt" else "ffprobe")) if ffmpeg_dir else "ffprobe"
    try:
        probe = subprocess.run([ffprobe, "-v", "error", *INPUT_OPTIONS, "-show_entries", "format=format_name", "-i", audio],
                               stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
        if probe.returncode:
            raise ValueError("ffsubsync failed with exit code 1.")
        directory = nullcontext(workspace) if workspace else TemporaryDirectory(prefix="noctiflux-forge-sync-")
        with directory as folder:
            original = Path(folder) / f"input.{format_}"
            synced = Path(folder) / f"synced.{format_}"
            original.write_bytes(text.encode("utf-8"))
            args = [*command, str(audio), "-i", str(original), "-o", str(synced), "--encoding", "utf-8",
                    "--output-encoding", "utf-8", "--max-offset-seconds", str(max_offset), "--vad", vad]
            if not fix_framerate:
                args.append("--no-fix-framerate")
            if ffmpeg_dir:
                args.extend(("--ffmpeg-path", ffmpeg_dir))
            if task_log:
                task_log(f"Synchronizing {cue_count(text, format_)} cue(s) against reference audio...")
            code, log = run_synchronizer(args, task_log)
            if code:
                if "No module named" in log and "ffsubsync" in log:
                    raise ValueError(MISSING_TOOL)
                raise ValueError(f"ffsubsync failed with exit code {code}.")
            if not synced.is_file():
                raise ValueError("ffsubsync did not produce an output subtitle.")
            output = synced.read_bytes().decode("utf-8-sig")
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError("Failed to synchronize subtitle.") from None
    if not output.strip():
        raise ValueError("ffsubsync produced an empty subtitle.")
    shift, scale = timing(log)
    count = cue_count(output, format_)
    if task_log:
        task_log(f"Subtitle synchronized: offset={str(shift).removesuffix('.0')}s, "
                 f"framerate scale={str(scale).removesuffix('.0')}, cues={count}")
    if settings.get("verbose"):
        message = "Synchronized subtitle:\n" + output
        if task_log:
            task_log(message)
        else:
            print(message, file=sys.stderr, flush=True)
    return {"syncedSubtitle": output, "format": format_, "offsetSeconds": shift,
            "framerateScaleFactor": scale, "cueCount": count}
