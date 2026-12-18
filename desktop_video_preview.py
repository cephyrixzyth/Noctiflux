"""Read seek-independent JPEG previews from the active FFmpeg conversion."""

from functools import lru_cache
import subprocess
from time import monotonic

SCALE = "scale=320:trunc(320/dar/2)*2,setsar=1"
FORMAT = ("-fps_mode", "passthrough", "-c:v", "mjpeg", "-q:v", "5", "-f", "image2pipe", "pipe:1")
START = b"\xff\xd8"
END = b"\xff\xd9"
MAX_FRAME = 2 * 1024 * 1024
DISPLAY_INTERVAL = 3


@lru_cache(maxsize=16)
def supported(program):
    try:
        result = subprocess.run(
            [program, "-nostdin", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
             "color=size=64x64:duration=0.2", "-map", "0:v", "-c:v", "mjpeg", "-f", "null", "-",
             "-dec", "0:0", "-filter_complex", "[dec:0]null[p]", "-map", "[p]", "-f", "null", "-"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=4)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def arguments(command, copy):
    """Add a second output for the first mapped video without changing the movie."""
    mappings = [command[index + 1] for index, value in enumerate(command[:-1]) if value == "-map"]
    video = next(((index, mapping) for index, mapping in enumerate(mappings) if ":v" in mapping), None)
    if video is None or "-i" not in command:
        return None
    index, mapping = video
    args = list(command)
    if copy:
        first_input = args.index("-i")
        args[first_input:first_input] = ["-skip_frame", "nokey"]
        args.extend(("-map", mapping, "-vf", SCALE))
    else:
        args.extend(("-skip_frame", "nokey", "-dec", f"0:{index}", "-filter_complex",
                     f"[dec:0]{SCALE}[preview]", "-map", "[preview]"))
    args.extend(FORMAT)
    return args


class JpegFrames:
    """Split arbitrary pipe chunks into bounded, complete JPEG previews."""

    def __init__(self):
        self.pending = b""

    def feed(self, chunk):
        self.pending += chunk
        while self.pending:
            start = self.pending.find(START)
            if start < 0:
                self.pending = self.pending[-1:] if self.pending.endswith(START[:1]) else b""
                return
            end = self.pending.find(END, start + 2)
            next_start = self.pending.find(START, start + 2)
            if next_start >= 0 and (end < 0 or next_start < end):
                self.pending = self.pending[next_start:]
            elif end < 0:
                self.pending = self.pending[start:]
                if len(self.pending) > MAX_FRAME:
                    self.pending = self.pending[-1:] if self.pending.endswith(START[:1]) else b""
                return
            else:
                frame = self.pending[start:end + 2]
                self.pending = self.pending[end + 2:]
                if len(frame) <= MAX_FRAME:
                    yield frame


class PreviewReader:
    """Decode display-sized images on the media reader thread."""

    def __init__(self, program, show):
        self.program = program
        self.show = show
        self.frames = JpegFrames()
        self.last_frame = None
        self.received = False

    def feed(self, chunk):
        for jpeg in self.frames.feed(chunk):
            self.received = True
            now = monotonic()
            if self.last_frame is not None and now - self.last_frame < DISPLAY_INTERVAL:
                continue
            self.last_frame = now
            try:
                output = subprocess.run(
                    [self.program, "-nostdin", "-v", "error", "-f", "mjpeg", "-i", "pipe:0", "-frames:v", "1",
                     "-vf", "scale=192:108:force_original_aspect_ratio=decrease",
                     "-c:v", "ppm", "-f", "image2pipe", "pipe:1"],
                    input=jpeg, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=3)
            except (OSError, subprocess.TimeoutExpired):
                continue
            if output.returncode == 0 and output.stdout.startswith(b"P6\n"):
                self.show(output.stdout)
