"""The Forge scoring task and its process-local cache."""

from dataclasses import dataclass
from hashlib import file_digest
import os
from pathlib import Path
import re
from struct import Struct
import subprocess
from threading import Lock
from time import monotonic
from uuid import UUID

from media_ops import INPUT_OPTIONS, ffmpeg_with_progress

CACHE_LIFETIME = 86400
SCORE = re.compile(rb"VMAF score:\s*([0-9.]+)")
SINGLE = Struct("=f")
MISSING_SCORE = "Failed to parse VMAF score from ffmpeg output."


@dataclass(frozen=True)
class Request:
    source: Path
    transcoded: Path
    fps: int
    pixel_format: str
    four_k: bool

    def cache_key(self):
        checksums = []
        for file in (self.source, self.transcoded):
            with file.open("rb") as stream:
                checksums.append(file_digest(stream, "sha256").hexdigest())
        return ":".join([*checksums, str(self.fps), self.pixel_format.strip().lower(), str(self.four_k)])

    def filter_graph(self, threads):
        size, model = ("3840x2160", "vmaf_4k_v0.6.1") if self.four_k else ("1920x1080", "vmaf_v0.6.1")
        prepare = ",".join([
            *([f"fps={self.fps}"] if self.fps else []), f"scale={size}:flags=bicubic",
            *([f"format={self.pixel_format}"] if self.pixel_format.strip() else []),
            "setpts=PTS-STARTPTS,settb=AVTB"])
        return (f"[0:v]{prepare}[dist];[1:v]{prepare}[ref];"
                f"[dist][ref]libvmaf=shortest=true:ts_sync_mode=nearest:n_threads={threads}:model=version={model}")


def uploaded_file(root, value, label):
    try:
        file = root / str(UUID(value))
        if file.is_file():
            return file
    except (AttributeError, TypeError, ValueError):
        pass
    raise ValueError(f"{label} file not found or expired. Upload a file first and pass its GUID.")


def parse(fields, root):
    source = uploaded_file(root, fields.get("sourcefileguid"), "Source")
    transcoded = uploaded_file(root, fields.get("transcodedfileguid"), "Transcoded")
    fps = fields.get("vmaffps", 0)
    pixel_format = fields.get("pixelformat")
    if pixel_format is None:
        pixel_format = ""
    four_k = fields.get("fourk", False)
    if type(fps) is not int or not 0 <= fps <= 240 or type(four_k) is not bool:
        raise ValueError(MISSING_SCORE)
    if not isinstance(pixel_format, str) or not re.fullmatch(r"[A-Za-z0-9_ |\t]{0,128}", pixel_format):
        raise ValueError(MISSING_SCORE)
    return Request(source, transcoded, fps, pixel_format, four_k)


class ScoreCache:
    def __init__(self):
        self.lock = Lock()
        self.results = {}

    def get(self, key):
        with self.lock:
            if key in self.results:
                expires, result = self.results[key]
                if expires > monotonic():
                    return result
                self.results.pop(key)
        return None

    def store(self, key, result):
        with self.lock:
            self.results[key] = (monotonic() + CACHE_LIFETIME, result)


def single_precision_score(value):
    binary = SINGLE.pack(float(value))
    rounded, = SINGLE.unpack(binary)
    for digits in range(1, 10):
        compact = float(format(rounded, f".{digits}g"))
        if SINGLE.pack(compact) == binary:
            return compact
    return rounded


def configured_threads():
    try:
        threads = int(os.environ.get("NOCTIFLUX_FORGE_VMAF_THREADS", "1"))
    except ValueError:
        return 1
    return threads if 1 <= threads <= 100 else 1


def measure(request, threads, progress=None, total=None, *, open_process=None, task_log=None):
    executable = os.environ.get("NOCTIFLUX_FORGE_FFMPEG", "ffmpeg")
    threads = threads or configured_threads()
    stdout = bytearray()
    observe = None
    if progress:
        progress(0, total, "seconds")

        def observe(microseconds):
            elapsed = round(microseconds / 1_000_000, 3)
            progress(elapsed if total is None else min(elapsed, total), total, "seconds")

    transcoded = ["-i", str(request.transcoded)]
    source = ["-i", str(request.source)]
    outputs = ["-lavfi", request.filter_graph(threads), "-f", "null", "-"]
    if task_log:
        task_log("Executing FFmpeg: " + subprocess.list2cmdline(
            [executable, "-hide_banner", *transcoded, *source, *outputs]))
    command = [executable, "-hide_banner", "-nostdin", *INPUT_OPTIONS, *transcoded, *INPUT_OPTIONS, *source, *outputs]
    try:
        result = ffmpeg_with_progress(command, elapsed=observe, timeout=86400, stats_period=.25, error_tail=65536,
                                      stdout_chunk=stdout.extend, open_process=open_process)
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError("Failed to compute VMAF") from None
    if task_log and result.stderr.strip():
        task_log("VMAF Error:\n" + result.stderr.decode(errors="replace"))
    match = SCORE.search(stdout + b"\n" + result.stderr)
    if not match:
        raise ValueError(MISSING_SCORE)
    try:
        return single_precision_score(match[1])
    except (OverflowError, ValueError):
        raise ValueError(MISSING_SCORE) from None
