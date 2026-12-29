"""Encode a video scene by scene. Several scenes run side by side, and after an interruption the finished ones are kept.

Every scene is read from the original by its time, encoded on its own, and saved in a folder that belongs to this file and
these settings. At the end they are put together, and every picture gets the time that it has in the original.
"""
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import time
from typing import NamedTuple

import child_process
import fit_size
import media_ops
from native_files import FileOperation

SCENES = "video.encode_scenes"
TYPES = {SCENES: ("Encode in Scenes", 1, 2, 2, "fas fa-th-list")}
# Encoder, the lowest and highest useful quality number, and the default.
CODECS = {"av1": ("libsvtav1", 15, 55, 30), "hevc": ("libx265", 12, 36, 22), "h264": ("libx264", 12, 34, 20)}
PRESETS = {"av1": {"fast": "8", "medium": "6", "slow": "4"}, "hevc": {"fast": "fast", "medium": "medium", "slow": "slow"},
           "h264": {"fast": "fast", "medium": "medium", "slow": "slow"}}
# How alike a scene has to look (SSIM of the brightness) in each choice.
EVEN = {"high": .985, "good": .975, "small": .96}
LONGEST, SHORTEST = 20, 2  # Seconds. A very long shot is cut as well, so that an interruption never costs much.
KEPT_DAYS = 14
HDR_SIDES = {"Mastering display metadata", "Content light level metadata"}


def supports(kind, model):
    number = model.get("number")
    return (set(model) <= {"codec", "quality", "number", "speed", "at_once"} and model.get("codec") in (None, "", *CODECS)
            and model.get("quality") in (None, "", "number", *EVEN) and model.get("speed") in (None, "", *PRESETS["av1"])
            and (number is None or type(number) is int and 0 <= number <= 63) and (model.get("at_once") is None or type(model["at_once"]) is int and 0 <= model["at_once"] <= 64))


def tool(name):
    found = shutil.which(name)
    if not found:
        raise ValueError(f"{name} is not installed on this worker")
    return found


def run(command, timeout=None):
    result = child_process.run([str(part) for part in command], stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
    if result.returncode:
        lines = result.stderr.decode("utf-8", "replace").strip().splitlines()
        raise ValueError(f"{Path(command[0]).name} failed: {lines[-1][-400:] if lines else f'code {result.returncode}'}")
    return result


class Picture(NamedTuple):
    index: int
    codec: str
    matroska: bool
    start: float  # Where the file begins, in seconds.
    rate: str  # Pictures in a second as a fraction, when they are evenly spaced.
    times: list  # When each picture is shown, in seconds, in the order in which they are shown.
    interlaced: bool
    vision: bool
    deep: bool
    colors: dict
    light: list


def even_times(stream, times):
    """The frame rate and the exact times of evenly spaced pictures. Many files round them to milliseconds, which would give a wrong frame rate."""
    if rate := fit_size.fraction(stream.get("r_frame_rate")):
        exact = [times[0] + number / rate for number in range(len(times))] if times else []
        if all(abs(one - two) < .0025 for one, two in zip(times, exact)):
            return stream["r_frame_rate"], exact
    return "", times


def look(path):
    data = json.loads(run([tool("ffprobe"), "-v", "error", *media_ops.INPUT_OPTIONS, "-show_format", "-show_streams", "-of", "json", "-i", path], 300).stdout)
    stream = next((stream for stream in data.get("streams", []) if stream.get("codec_type") == "video" and not stream.get("disposition", {}).get("attached_pic")), None)
    if stream is None:
        return None
    index = stream["index"]
    rows = run([tool("ffprobe"), "-v", "error", *media_ops.INPUT_OPTIONS, "-select_streams", str(index), "-show_entries", "packet=pts_time,flags", "-of", "csv=p=0", "-i", path], 3600).stdout.decode()
    times = sorted(float(row.split(",")[0]) for row in rows.splitlines() if row and row[0] in "-0123456789" and "D" not in row.partition(",")[2])
    first = json.loads(run([tool("ffprobe"), "-v", "error", *media_ops.INPUT_OPTIONS, "-select_streams", str(index), "-read_intervals", "%+#1", "-show_frames", "-of", "json", "-i", path], 300).stdout)
    frame = (first.get("frames") or [{}])[0]
    sides = [*stream.get("side_data_list", []), *frame.get("side_data_list", [])]
    return Picture(index, stream.get("codec_name", ""), "matroska" in data["format"].get("format_name", ""), float(data["format"].get("start_time") or 0), *even_times(stream, times),
                   stream.get("field_order", "progressive") not in ("progressive", "unknown") or bool(int(frame.get("interlaced_frame") or 0)),
                   any("DOVI" in side.get("side_data_type", "") for side in sides), "10" in stream.get("pix_fmt", "") or "12" in stream.get("pix_fmt", ""),
                   {name: stream[name] for name in ("color_primaries", "color_transfer", "color_space", "color_range") if stream.get(name) not in (None, "unknown", "reserved")},
                   [side for side in sides if side.get("side_data_type") in HDR_SIDES])


def first_times(path):
    """When the first picture and the first sound are shown, in seconds. None stands for a missing one."""
    rows = run([tool("ffprobe"), "-v", "error", *media_ops.INPUT_OPTIONS, "-read_intervals", "%+4", "-show_entries", "packet=codec_type,pts_time", "-of", "csv=p=0", "-i", path], 300).stdout.decode()
    found = {}
    for row in rows.splitlines():
        kind, _, moment = row.strip(",").partition(",")
        if re.fullmatch(r"-?[\d.]+", moment):
            found[kind] = min(float(moment), found.get(kind, float(moment)))
    return found.get("video"), found.get("audio")


# Scenes

def cuts(path, picture, cancelled=None, progress=None):
    """When a new scene begins, in seconds, going by how much the picture changes."""
    with tempfile.NamedTemporaryFile(prefix="scenes-", suffix=".txt") as notes:
        quoted = notes.name.replace("\\", "/").replace(":", "\\:")
        command = [tool("ffmpeg"), "-v", "error", "-nostdin", *media_ops.INPUT_OPTIONS, "-copyts", "-i", str(path), "-map", f"0:{picture.index}",
                   "-vf", f"scale=320:-2:flags=fast_bilinear,select='gt(scene,0.3)',metadata=print:file={quoted}", "-an", "-sn", "-f", "null", os.devnull]
        result = media_ops.ffmpeg_with_progress(command, elapsed=None, cancelled=cancelled, timeout=None)
        if result.returncode:
            raise ValueError("The scenes could not be found: " + (result.stderr or b"").decode("utf-8", "replace").strip()[-400:])
        return [float(value) for value in re.findall(r"pts_time:(-?[\d.]+)", Path(notes.name).read_text())]


def parts(times, found):
    """The first and the last picture (not included) of every part."""
    result, start, marks = [], 0, deque(sorted(found))
    for number, moment in enumerate(times):
        length, begins = moment - times[start], False
        while marks and marks[0] <= moment + .0005:
            marks.popleft()
            begins = True
        if number > start and (begins and length >= SHORTEST or length >= LONGEST) and times[-1] - moment >= SHORTEST:
            result.append((start, number))
            start = number
    result.append((start, len(times)))
    return result


# Encoding

def encoder(codec, number, speed, picture, threads):
    name, *_ = CODECS[codec]
    command = ["-c:v", name, "-crf", str(number), "-preset", PRESETS[codec][speed], "-pix_fmt", "yuv420p10le" if picture.deep or codec == "av1" else "yuv420p"]
    if codec == "hevc":
        command += ["-x265-params", f"log-level=error:pools={threads}:open-gop=0"]
    elif codec == "h264":  # The scenes have to share one description of the video.
        command += ["-threads", str(threads), "-x264-params", "stitchable=1:open-gop=0"]
    elif threads < (os.cpu_count() or 1):
        command += ["-svtav1-params", f"lp={threads}"]
    for option, field in (("-color_primaries", "color_primaries"), ("-color_trc", "color_transfer"), ("-colorspace", "color_space"), ("-color_range", "color_range")):
        if field in picture.colors:
            command += [option, picture.colors[field]]
    return command


def reading(source, picture, first, last):
    """Input options that start at exactly this picture."""
    times = picture.times
    gap = times[first] - times[first - 1] if first else 0
    start = max(0, times[first] - picture.start - gap / 2) if first else 0
    return [*media_ops.INPUT_OPTIONS, *(["-ss", f"{start:.6f}"] if first else []), "-i", str(source)], ["-map", f"0:{picture.index}", "-frames:v", str(last - first), "-vf", "setpts=PTS-STARTPTS", "-fps_mode", "passthrough",
                                                                                *(() if picture.rate else ("-enc_time_base", "1:90000"))]


def encode_part(source, picture, first, last, codec, number, speed, threads, target):
    before, after = reading(source, picture, first, last)
    run([tool("ffmpeg"), "-v", "error", "-y", "-nostdin", *before, *after, *encoder(codec, number, speed, picture, threads), "-an", "-sn", "-map_metadata", "-1", "-video_track_timescale", "90000", "-f", "mp4", target])


def likeness(source, picture, first, last, made):
    """SSIM of the brightness of a part, from 0 to 1."""
    before, _ = reading(source, picture, first, last)
    graph = f"[0:{picture.index}]settb=1/1000,setpts=N,format=yuv420p10le[a];[1:v:0]settb=1/1000,setpts=N,format=yuv420p10le[b];[a][b]ssim=shortest=1"
    result = run([tool("ffmpeg"), "-v", "info", "-nostats", "-nostdin", *before, "-i", made, "-lavfi", graph, "-frames:v", str(last - first), "-f", "null", os.devnull])
    found = re.search(rb"SSIM Y:([\d.]+)", result.stderr)
    if not found:
        raise ValueError("The quality of a scene could not be measured")
    return float(found[1])


def choose_number(source, picture, first, last, codec, speed, threads, wanted, work):
    """The highest number at which this scene still looks alike enough, going by a second from its middle."""
    _, low, high, middle = CODECS[codec]
    sample = min(last - first, max(12, round((last - first) / max(picture.times[last - 1] - picture.times[first], .001))))
    begin = first + (last - first - sample) // 2
    known, best = {}, low
    for _ in range(4):
        made = work / "try.mp4"
        encode_part(source, picture, begin, begin + sample, codec, middle, speed, threads, made)
        known[middle] = likeness(source, picture, begin, begin + sample, made)
        if known[middle] >= wanted:
            low, best = middle, max(best, middle)
        else:
            high = middle
        if high - low <= 2:
            break
        middle = (low + high) // 2
        if middle in known:
            break
    return best


# Unfinished work

def shelf():
    data = os.environ.get("NOCTIFLUX_UNFINISHED")
    if data:
        return Path(data)
    data = os.environ.get("NOCTIFLUX_DATA")
    return Path(data) / "unfinished" if data else Path.home() / ".local/share/noctiflux/unfinished"


def fingerprint(path, settings):
    """The same for the same file and settings, without reading a film from start to end."""
    size = Path(path).stat().st_size
    digest = hashlib.blake2b(json.dumps([size, settings, 1], sort_keys=True).encode(), digest_size=16)
    with Path(path).open("rb") as reader:
        for place in {0, size // 4, size // 2, size * 3 // 4, max(0, size - 2 ** 20)}:
            reader.seek(place)
            digest.update(reader.read(2 ** 20))
    return digest.hexdigest()


def tidy(root, now=None):
    now = now or time.time()
    for folder in root.iterdir() if root.is_dir() else ():
        try:
            if re.fullmatch(r"[0-9a-f]{32}", folder.name) and now - folder.stat().st_mtime > KEPT_DAYS * 86400:
                shutil.rmtree(folder, ignore_errors=True)
        except OSError:
            pass


_busy, _turn = set(), threading.Lock()


class EncodeScenes(FileOperation):
    def __init__(self, model, picture, log, cancelled=None, progress=None):
        self.codec, self.speed = model.get("codec") or "av1", model.get("speed") or "medium"
        self.quality, self.number = model.get("quality") or "good", min(model.get("number") or CODECS[self.codec][3], 63 if self.codec == "av1" else 51)
        self.at_once, self.picture = model.get("at_once") or 0, picture
        self.log, self.cancelled, self.progress = log, cancelled, progress

    def run(self, src, dst, name):
        root = shelf()
        root.mkdir(parents=True, exist_ok=True)
        tidy(root)
        key = fingerprint(src, [self.codec, self.speed, self.quality, self.number if self.quality == "number" else None])
        with _turn:
            alone = key not in _busy
            _busy.add(key)
        folder = root / (key if alone else key[:24] + os.urandom(4).hex())
        try:
            folder.mkdir(exist_ok=True)
            os.utime(folder)
            with child_process.watching(self.cancelled):
                self.encode(Path(src), Path(dst), folder)
            shutil.rmtree(folder, ignore_errors=True)
        finally:
            if alone:
                with _turn:
                    _busy.discard(key)
            else:
                shutil.rmtree(folder, ignore_errors=True)
        return Path(name).stem + ".mkv"

    def scenes(self, source, folder):
        saved = folder / "scenes.json"
        try:
            found = [tuple(part) for part in json.loads(saved.read_text())]
            if found and found[-1][1] == len(self.picture.times):
                return found
        except (OSError, ValueError, TypeError, IndexError):
            pass
        found = parts(self.picture.times, cuts(source, self.picture, self.cancelled))
        saved.with_suffix(".new").write_text(json.dumps(found))
        os.replace(saved.with_suffix(".new"), saved)
        return found

    def encode(self, source, dst, folder):
        found = self.scenes(source, folder)
        cores = os.cpu_count() or 1
        workers = min(len(found), self.at_once or max(1, min(cores // 4, 8)))
        threads = max(1, -(-cores // workers))
        targets = [folder / f"{number:05d}.mp4" for number in range(len(found))]
        total, done = len(self.picture.times), sum(last - first for (first, last), target in zip(found, targets) if target.exists())
        ready = sum(target.exists() for target in targets)
        self.log(f"Info: {len(found)} scenes, {workers} at the same time" + (f". {ready} were finished before the interruption" if ready else ""))
        stop = threading.Event()

        def work(number):
            if stop.is_set():
                return 0
            first, last = found[number]
            with child_process.watching(lambda: stop.is_set() or bool(self.cancelled and self.cancelled())), tempfile.TemporaryDirectory(prefix=".part-", dir=folder) as place:
                place = Path(place)
                chosen = self.number
                if self.quality != "number":
                    chosen = choose_number(source, self.picture, first, last, self.codec, self.speed, threads, EVEN[self.quality], place)
                encode_part(source, self.picture, first, last, self.codec, chosen, self.speed, threads, place / "part.mp4")
                os.replace(place / "part.mp4", targets[number])
            return last - first
        with ThreadPoolExecutor(workers) as pool:
            running = {pool.submit(work, number) for number, target in enumerate(targets) if not target.exists()}
            try:
                while running:
                    finished, running = wait(running, return_when=FIRST_COMPLETED)
                    for one in finished:
                        done += one.result()
                    if self.progress:
                        self.progress(min(99, 100 * done / total))
            except BaseException:
                stop.set()
                for one in running:
                    one.cancel()
                raise
        self.join(source, dst, folder, targets, found)

    def join(self, source, dst, folder, targets, found):
        picture = self.picture
        video = folder / "video.mkv"
        lines = ["ffconcat version 1.0"]
        starts = [picture.times[first] for first, _ in found]
        for number, target in enumerate(targets):
            lines.append(f"file {target.name}")
            if number + 1 < len(targets):
                lines.append(f"duration {starts[number + 1] - starts[number]:.6f}")
        (folder / "list.txt").write_text("\n".join(lines) + "\n")
        run([tool("ffmpeg"), "-v", "error", "-y", "-nostdin", "-f", "concat", "-i", folder / "list.txt", "-map", "0:v:0", "-c", "copy", "-f", "matroska", video])
        # mkvmerge takes the times of a Matroska file as they are, and lets every other file begin at 0 with its first track.
        _, sound = first_times(source)
        begin = 0 if picture.matroska else min(picture.times[0], picture.start, picture.start if sound is None else sound)
        self.merge(source, dst, folder, video, begin)
        if sound is not None:
            seen, heard = first_times(dst)
            if heard is not None and abs(off := (seen - heard) - (picture.times[0] - sound)) > .005:
                self.merge(source, dst, folder, video, begin + off)
                seen, heard = first_times(dst)
                if abs((seen - heard) - (picture.times[0] - sound)) > .02:
                    raise ValueError("The picture and the sound could not be put together in time, so the result was thrown away")
        rows = run([tool("ffprobe"), "-v", "error", "-select_streams", "v:0", "-count_packets", "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", dst]).stdout
        if int(rows.split()[0].strip(b",")) != len(picture.times):
            raise ValueError("The result has another number of pictures than the original, so it was thrown away")

    def merge(self, source, dst, folder, video, begin):
        picture = self.picture
        options = ["--sync", f"0:{round((picture.times[0] - begin) * 1000)}", "--no-global-tags", "--no-track-tags"]
        for side in picture.light:
            if side["side_data_type"].startswith("Content"):
                options += ["--max-content-light", f"0:{side['max_content']}", "--max-frame-light", f"0:{side['max_average']}"]
            elif all(name in side for name in ("red_x", "white_point_x", "max_luminance")):
                values = {name: fit_size.fraction(side[name]) for name in side if name != "side_data_type"}
                options += ["--chromaticity-coordinates", "0:" + ",".join(f"{values[name]:.5f}" for name in ("red_x", "red_y", "green_x", "green_y", "blue_x", "blue_y")),
                            "--white-colour-coordinates", f"0:{values['white_point_x']:.5f},{values['white_point_y']:.5f}",
                            "--max-luminance", f"0:{values['max_luminance']:.4f}", "--min-luminance", f"0:{values['min_luminance']:.4f}"]
        command = [tool("mkvmerge"), "-q", "-o", str(dst), *options, str(video), "-D", str(source)]
        result = child_process.run(command, stdin=subprocess.DEVNULL, capture_output=True, timeout=None)
        if result.returncode not in (0, 1):  # 1 is a warning.
            raise ValueError("The scenes could not be put together: " + (result.stdout or result.stderr).decode("utf-8", "replace").strip()[-500:])


def prepare(model, path, log, cancelled=None, progress=None):
    """The operation, or None when this video is left alone."""
    tool("mkvmerge")
    picture = look(path)
    if picture is None or len(picture.times) < 2:
        log("Info: This file has no video")
        return None
    if picture.vision:
        log("Info: Dolby Vision would be lost, so this video is left as it is")
        return None
    if picture.interlaced:
        log("Info: This video is interlaced. Deinterlace it first")
        return None
    if picture.codec == (model.get("codec") or "av1"):
        log(f"Info: This video is in {picture.codec} already")
        return None
    if len(set(picture.times)) != len(picture.times):
        log("Info: The times in this video are damaged, so it cannot be cut into scenes")
        return None
    return EncodeScenes(model, picture, log, cancelled, progress)
