"""Turn a film or a piece of music into something a browser can play, while it is being played.

A stream is a list of short pieces (HLS). FFmpeg makes them in order, a little ahead of the viewer, and starts again
elsewhere when the viewer jumps. The addresses of the pieces say everything about them, so a stream that was put away
during a long break simply goes on when the next piece is asked for.
"""
from bisect import bisect_left
import atexit
import logging
import os
from pathlib import Path
import shutil
import signal
import struct
import subprocess
import threading
import time

import child_process

PIECE = 6
# A picture can only be taken over as it is when a viewer never has to wait for much more than this.
LONGEST_PIECE = 20
AHEAD, RESUME, BEHIND = 90, 45, 60
IDLE, WAIT = 120, 60
# All times in a piece are later by this, so that none is ever below zero.
SHIFT = 1.0
QUALITIES = {"1080": (1920, 1080, 8000), "720": (1280, 720, 4000), "480": (854, 480, 1500), "360": (640, 360, 700)}
UNLIMITED = 25000
HARDWARE = ("none", "nvidia", "vaapi")
SDR = ("zscale=primariesin=bt2020:transferin={}:matrixin=bt2020nc:transfer=linear:npl=100,format=gbrpf32le,zscale=primaries=bt709,tonemap=tonemap=hable:desat=0,"
       "zscale=transfer=bt709:matrix=bt709:range=tv")
log = logging.getLogger(__name__)


class Busy(Exception):
    """Too many movies are being converted already."""


# Where a picture can be cut without converting it

def mkv_number(raw, at, keep=False):
    first = raw[at]
    size = 9 - first.bit_length()
    if size > 8:
        raise ValueError("Not a Matroska file")
    value = first if keep else first & (0xFF >> size)
    for byte in raw[at + 1:at + size]:
        value = value << 8 | byte
    return value, at + size


def mkv_parts(raw):
    at = 0
    while at < len(raw):
        name, at = mkv_number(raw, at, True)
        size, at = mkv_number(raw, at)
        yield name, raw[at:at + size]
        at += size


def mkv_key_frames(source, end):
    """The times in the index of a Matroska or WebM file, in seconds."""
    def header(at):
        source.seek(at)
        raw = source.read(12)
        if len(raw) < 2:
            raise ValueError("The file ends early")
        name, start = mkv_number(raw, 0, True)
        size, start = mkv_number(raw, start)
        return name, size, at + start

    def body(at, wanted):
        name, size, start = header(at)
        if name != wanted or size > 64 * 1024 * 1024:
            raise ValueError("Not where the file says it is")
        source.seek(start)
        return source.read(size)

    name, size, at = header(0)
    if name != 0x1A45DFA3:
        raise ValueError("Not a Matroska file")
    name, _, base = header(at + size)
    if name != 0x18538067:
        raise ValueError("Not a Matroska file")
    places, at = {}, base
    for _ in range(50):
        if at >= end:
            break
        name, size, start = header(at)
        if name == 0x1F43B675:  # The first cluster. What comes behind it has to be in the table of contents.
            break
        places.setdefault(name, at)
        if name == 0x114D9B74:
            source.seek(start)
            for part, entry in mkv_parts(source.read(min(size, 1 << 20))):
                if part == 0x4DBB:
                    values = dict(mkv_parts(entry))
                    places.setdefault(int.from_bytes(values[0x53AB], "big"), base + int.from_bytes(values[0x53AC], "big"))
        at = start + size
    scale = int.from_bytes(dict(mkv_parts(body(places[0x1549A966], 0x1549A966))).get(0x2AD7B1, b"\x0f\x42\x40"), "big")
    video = None
    for part, entry in mkv_parts(body(places[0x1654AE6B], 0x1654AE6B)):
        values = dict(mkv_parts(entry)) if part == 0xAE else {}
        if video is None and int.from_bytes(values.get(0x83, b""), "big") == 1:
            video = int.from_bytes(values[0xD7], "big")
    times = set()
    for part, entry in mkv_parts(body(places[0x1C53BB6B], 0x1C53BB6B)):
        if part == 0xBB:
            point = list(mkv_parts(entry))
            if any(name == 0xB7 and int.from_bytes(dict(mkv_parts(track)).get(0xF7, b""), "big") == video for name, track in point):
                times.add(int.from_bytes(dict(point)[0xB3], "big") * scale / 1e9)
    return sorted(times)


def mp4_key_frames(source, end):
    """The times of the pictures that stand by themselves in an MP4 or MOV file, in seconds."""
    def boxes(start, stop):
        while start + 8 <= stop:
            source.seek(start)
            size, name = struct.unpack(">I4s", source.read(8))
            inside = start + 8
            if size == 1:
                size, inside = struct.unpack(">Q", source.read(8))[0], start + 16
            elif size == 0:
                size = stop - start
            if size < inside - start:
                raise ValueError("Not an MP4 file")
            yield name, inside, start + size
            start += size

    def find(place, *names):
        for name in names:
            place = next(((inside, stop) for found, inside, stop in boxes(*place) if found == name), None)
            if place is None:
                return None
        return place

    def table(place, width):
        """The rows behind the version, the flags and the number of rows."""
        source.seek(place[0])
        raw = source.read(place[1] - place[0])
        count = struct.unpack(">I", raw[4:8])[0]
        return raw[0], [struct.unpack_from(f">{width}I", raw, 8 + number * width * 4) for number in range(count)]

    movie = find((0, end), b"moov")
    source.seek(find(movie, b"mvhd")[0])
    raw = source.read(32)
    movie_scale = struct.unpack(">I", raw[20:24] if raw[0] else raw[12:16])[0]
    for name, *track in boxes(*movie):
        if name != b"trak":
            continue
        source.seek(find(track, b"mdia", b"hdlr")[0])
        if source.read(12)[8:] != b"vide":
            continue
        source.seek(find(track, b"mdia", b"mdhd")[0])
        raw = source.read(32)
        scale = struct.unpack(">I", raw[20:24] if raw[0] else raw[12:16])[0]
        samples = find(track, b"mdia", b"minf", b"stbl")
        keys = find(samples, b"stss")
        if keys is None:
            raise ValueError("Every picture stands by itself")
        keys = [row[0] - 1 for row in table(keys, 1)[1]]
        shift = 0
        if edits := find(track, b"edts", b"elst"):
            source.seek(edits[0])
            raw = source.read(edits[1] - edits[0])
            row = struct.Struct(">Qqi" if raw[0] else ">Iii")
            for number in range(struct.unpack(">I", raw[4:8])[0]):
                length, start, _ = row.unpack_from(raw, 8 + number * row.size)
                if start != -1:
                    shift -= start / scale
                    break
                shift += length / movie_scale
        offsets = find(samples, b"ctts")
        late, first = {}, 0
        if offsets:
            _, rows = table(offsets, 2)
            wanted = iter(keys)
            key = next(wanted, None)
            for count, offset in rows:
                while key is not None and key < first + count:
                    late[key] = offset - (1 << 32) if offset >= 1 << 31 else offset
                    key = next(wanted, None)
                first += count
        result, first, begins, at = [], 0, 0, 0
        for count, step in table(find(samples, b"stts"), 2)[1]:
            while at < len(keys) and keys[at] < first + count:
                result.append((begins + (keys[at] - first) * step + late.get(keys[at], 0)) / scale + shift)
                at += 1
            first, begins = first + count, begins + count * step
        return result
    raise ValueError("No picture")


def key_frames(path, start=0.0):
    """Where the picture can be cut, counted from the start of the film, or [] when that can't be told quickly."""
    try:
        with Path(path).open("rb") as source:
            end = os.fstat(source.fileno()).st_size
            head = source.read(12)
            if head[:4] == b"\x1a\x45\xdf\xa3":
                times = mkv_key_frames(source, end)
            elif head[4:8] in (b"ftyp", b"moov", b"wide", b"mdat", b"free"):
                times = mp4_key_frames(source, end)
            else:
                return []
    except (OSError, ValueError, KeyError, IndexError, TypeError, struct.error, ZeroDivisionError):
        return []
    return [time - start for time in times if time - start > -.5]


def cuts(seconds, keys=None):
    """Where each piece begins. None when the picture has to be converted to be cut."""
    if keys is None:
        points = [float(at) for at in range(0, max(1, int(seconds + .999)), PIECE)]
    else:
        if not keys or keys[0] > 1:
            return None
        points, at = [0.0], bisect_left(keys, PIECE)
        while at < len(keys) and keys[at] < seconds:
            points.append(keys[at])
            at = bisect_left(keys, keys[at] + PIECE)
        if max(end - start for start, end in zip(points, [*points[1:], seconds])) > LONGEST_PIECE:
            return None
    # The end of the sound and of the picture are seldom the same: no piece may be so short that nothing is in it.
    if len(points) > 1 and seconds - points[-1] < 2:
        points.pop()
    return points


def listing(points, seconds, name="{}.ts"):
    lengths = [end - start for start, end in zip(points, [*points[1:], max(seconds, points[-1] + .1)])]
    lines = ["#EXTM3U", "#EXT-X-VERSION:3", f"#EXT-X-TARGETDURATION:{int(max(lengths) + .999)}", "#EXT-X-MEDIA-SEQUENCE:0", "#EXT-X-PLAYLIST-TYPE:VOD"]
    for number, length in enumerate(lengths):
        lines += [f"#EXTINF:{length:.6f},", name.format(number)]
    return "\n".join([*lines, "#EXT-X-ENDLIST", ""])


# How FFmpeg is called

def size_for(video, quality):
    """The size of the picture that is sent. Never larger than the original, and even."""
    width, height = video["width"], video["height"]
    most_wide, most_high, _ = QUALITIES.get(quality, (3840, 2160, 0))
    factor = min(1, most_wide / width, most_high / height)
    return max(2, round(width * factor / 2) * 2), max(2, round(height * factor / 2) * 2)


def command(plan, folder, first, hardware="none"):
    """Everything FFmpeg has to know to make the pieces from this one on."""
    ffmpeg = os.environ.get("NOCTIFLUX_CONVERT_FFMPEG") or shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("FFmpeg is not installed")
    points, video = plan["points"], plan.get("video")
    converts = video and not plan["copy"]
    # To copy a picture FFmpeg looks for the last whole picture before a moment that lies a little earlier than what it is told.
    begin = points[first] + (.15 if first and not converts and video else 0)
    before, after = [], []
    if converts and hardware == "nvidia":
        before += ["-hwaccel", "cuda"]
    elif converts and hardware == "vaapi":
        device = os.environ.get("NOCTIFLUX_PLAYER_DEVICE", "/dev/dri/renderD128")
        before += ["-hwaccel", "vaapi", "-vaapi_device", device]
    if first:
        before += ["-ss", f"{begin:.6f}", *(() if converts or not video else ("-noaccurate_seek",))]
    times = [point - begin for point in points[first + 1:]]
    if converts:
        width, height = size_for(video, plan["quality"])
        chain = ["bwdif=mode=send_frame:deint=interlaced"] if video.get("interlaced") else []
        chain.append(f"scale={width}:{height}")
        if video.get("hdr"):
            chain.append(SDR.format(video["hdr"]))
        chain.append("format=yuv420p")
        upload = ",format=nv12,hwupload" if hardware == "vaapi" else ""
        if plan.get("burn") is not None:
            graph = (f"[0:{video['index']}]{','.join(chain)}[film];[0:{plan['burn']}]scale={width}:{height}[words];"
                     f"[film][words]overlay=eof_action=pass:format=auto,format=yuv420p{upload}[shown]")
            after += ["-filter_complex", graph, "-map", "[shown]"]
        else:
            after += ["-map", f"0:{video['index']}", "-vf", ",".join(chain) + upload]
        rate = QUALITIES.get(plan["quality"], (0, 0, UNLIMITED))[2]
        limit = ["-maxrate", f"{rate}k", "-bufsize", f"{rate * 2}k"]
        after += {"nvidia": ["-c:v", "h264_nvenc", "-preset", "p4", "-rc", "vbr", "-cq", "23", "-b:v", "0", *limit, "-forced-idr", "1"],
                  "vaapi": ["-c:v", "h264_vaapi", "-b:v", f"{min(rate, 12000)}k", *limit],
                  "none": ["-c:v", "libx264", "-preset", "veryfast", "-crf", "22", *limit]}[hardware]
        after += ["-profile:v", "high"]
        if times:
            after += ["-force_key_frames", ",".join(f"{at:.3f}" for at in times)]
    elif video:
        after += ["-map", f"0:{video['index']}", "-c:v", "copy"]
    if (sound := plan.get("sound")) is not None:
        after += ["-map", f"0:{sound['index']}"]
        # What has several channels is mixed down: most browsers play through two loudspeakers.
        after += ["-c:a", "copy"] if plan["copy_sound"] else ["-c:a", "aac", "-b:a", "256k" if not video else "192k", "-ac", "2", "-ar", "48000"]
    return [ffmpeg, "-nostdin", "-hide_banner", "-v", "error", *before, "-i", "file:" + str(plan["path"]), *after, "-sn", "-dn", "-map_metadata", "-1", "-map_chapters", "-1",
            "-max_muxing_queue_size", "4096", "-avoid_negative_ts", "disabled", "-muxdelay", "0", "-muxpreload", "0", "-f", "segment", "-segment_format", "mpegts",
            *(("-segment_times", ",".join(f"{at - .01:.3f}" for at in times)) if times else ("-segment_time", "1000000")), "-segment_start_number", str(first),
            "-segment_format_options", f"output_ts_offset={begin + SHIFT:.6f}:avoid_negative_ts=disabled:max_delay=0", str(folder / "%d.ts")]


class Stream:
    """The pieces of one film for one viewer."""

    def __init__(self, folder, plan, hardware):
        self.folder, self.plan, self.hardware = folder, plan, hardware
        self.lock = threading.RLock()
        self.process = self.complaints = None
        self.first = self.wanted = 0
        self.paused = False
        self.used = time.monotonic()
        self.closed = False

    @property
    def converts(self):
        return bool(self.plan.get("video") and not self.plan["copy"])

    def running(self):
        return self.process is not None and self.process.poll() is None

    def made(self):
        """The last piece that is finished, or the one before the first when there is none."""
        last = max((int(path.stem) for path in self.folder.glob("*.ts") if int(path.stem) >= self.first), default=self.first - 1)
        # FFmpeg still writes to the last one as long as it runs.
        return last - 1 if self.running() and last >= self.first else last

    def pause(self, value):
        if value != self.paused and self.running() and hasattr(signal, "SIGSTOP"):
            self.process.send_signal(signal.SIGSTOP if value else signal.SIGCONT)
            self.paused = value

    def halt(self):
        if self.process is not None:
            child_process.stop(self.process)
            self.process.wait()
        if self.complaints is not None:
            self.complaints.close()
        self.process = self.complaints = None
        self.paused = False

    def begin(self, first):
        self.halt()
        shutil.rmtree(self.folder, ignore_errors=True)
        self.folder.mkdir(parents=True)
        self.first = first
        self.complaints = (self.folder / "ffmpeg.txt").open("w+b")
        self.process = subprocess.Popen(command(self.plan, self.folder, first, self.hardware), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=self.complaints)

    def why(self):
        self.complaints.seek(0)
        lines = self.complaints.read()[-4000:].decode("utf-8", "replace").strip().splitlines()
        return lines[-1] if lines else "FFmpeg stopped"

    def piece(self, number):
        """The finished piece, made now if need be. None when the film ends before it."""
        path, deadline, tried = self.folder / f"{number}.ts", time.monotonic() + WAIT, False
        while time.monotonic() < deadline:
            with self.lock:
                if self.closed:
                    return None
                self.used, self.wanted = time.monotonic(), number
                last = self.made()
                if self.first <= number <= last and path.exists():
                    return path.read_bytes()
                ended = self.process is not None and not self.running()
                if ended and self.first <= number and self.process.returncode == 0 and number > last:
                    return None
                if ended and self.process.returncode and not tried:
                    problem = self.why()
                    if self.hardware == "none":
                        raise RuntimeError(problem)
                    log.warning("The graphics card could not convert %s, so the processor does it: %s", self.plan["path"], problem)
                    _problems["hardware"] = problem
                    self.hardware, tried = "none", True
                    self.begin(number)
                # Waiting for the next few pieces is faster than starting again.
                elif not self.running() or not self.first <= number <= last + 4:
                    self.begin(number)
                self.pause(False)
            time.sleep(.05)
        raise RuntimeError("The conversion takes too long")

    def tidy(self):
        """Stop when enough is there, go on when it runs out, and clear away what was played."""
        with self.lock:
            if self.closed or self.process is None:
                return
            points, last = self.plan["points"], self.made()
            ahead = points[min(last + 1, len(points) - 1)] - points[min(self.wanted, len(points) - 1)] if last >= self.wanted else 0
            if ahead > AHEAD:
                self.pause(True)
            elif ahead < RESUME:
                self.pause(False)
            for path in self.folder.glob("*.ts"):
                if points[int(path.stem)] < points[min(self.wanted, len(points) - 1)] - BEHIND:
                    path.unlink(missing_ok=True)

    def close(self):
        with self.lock:
            self.closed = True
            self.halt()
            shutil.rmtree(self.folder, ignore_errors=True)


_streams, _viewers = {}, {}
_lock = threading.Lock()
_problems = {}
_folder = None


def problem():
    """Why the graphics card could not be used the last time, or None."""
    return _problems.get("hardware")


def converting(besides=None):
    return sum(1 for key, stream in list(_streams.items()) if key != besides and stream.converts)


def free(viewer, most):
    """Whether this viewer may start a conversion now."""
    with _lock:
        return converting(viewer) < most


def needs(viewer, name):
    """Whether the plan of this stream has to be made first."""
    stream = _streams.get(viewer)
    return stream is None or stream.name != name


def piece(viewer, name, number, plan, *, hardware="none", most=2):
    """One piece of the stream `name` for a viewer, who has one stream at a time. `plan` is asked only when it is new."""
    old, stream = None, _streams.get(viewer)
    if stream is None or stream.name != name:
        made = plan()
        if made is None:
            return None
        with _lock:
            old = _streams.get(viewer)
            if old is not None and old.name == name:  # Another request for the same film was faster.
                old, stream = None, old
            else:
                stream = Stream(_folder / f"{time.time_ns():x}", made, hardware)
                stream.name = name
                if stream.converts and converting(viewer) >= most:
                    raise Busy
                _streams[viewer] = stream
    if old:
        old.close()
    if not 0 <= number < len(stream.plan["points"]):
        return None
    return stream.piece(number)


def seen_playing(viewer, runs):
    """A page says that it plays a film, or that the film is paused."""
    _viewers[viewer] = time.monotonic(), runs


def playing():
    """How many films are running at the moment. Paused ones and music do not count."""
    for viewer, (at, _) in list(_viewers.items()):
        if time.monotonic() - at > 45:
            _viewers.pop(viewer, None)
    return sum(1 for _, runs in list(_viewers.values()) if runs)


def stop(viewer):
    _viewers.pop(viewer, None)
    with _lock:
        stream = _streams.pop(viewer, None)
    if stream:
        stream.close()


def stop_all():
    for viewer in list(_streams):
        stop(viewer)


def look_after():
    now = time.monotonic()
    for viewer, stream in list(_streams.items()):
        if now - stream.used > IDLE:
            stop(viewer)
        else:
            stream.tidy()


def start(folder):
    """Clear away what an earlier run left, and keep an eye on the streams from now on."""
    global _folder
    _folder = Path(folder)
    shutil.rmtree(_folder, ignore_errors=True)
    atexit.register(stop_all)

    def work():
        while True:
            try:
                look_after()
            except OSError as error:
                log.warning("The streams could not be tidied: %s", error)
            time.sleep(1)

    threading.Thread(target=work, name="player-streams", daemon=True).start()
