"""Encode a video so that the file just fits into a given number of megabytes."""
import json
import os
from pathlib import Path
import shutil
import tempfile
from typing import NamedTuple

import child_process
import media_ops
from native_files import FileOperation

FIT = "video.fit_to_size"
TYPES = {FIT: ("Fit Video to Size", 1, 2, 2, "fas fa-compress-arrows-alt")}
MEGABYTE = 1_000_000  # The smaller of the two meanings, so that the file fits either way.
# Encoder, its two-pass settings, and the bits that a pixel needs to look decent.
CODECS = {"h264": ("libx264", .045), "hevc": ("libx265", .028), "vp9": ("libvpx-vp9", .032)}
HEIGHTS = (2160, 1440, 1080, 720, 540, 480, 360, 240)
LEAST = 40_000  # Bits per second. Below this a video is not worth watching.
ATTEMPTS = 4
SPARE = .995
PICTURES = frozenset(("hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub"))
HDR = frozenset(("smpte2084", "arib-std-b67"))


def supports(kind, model):
    size, sound = model.get("megabytes"), model.get("audio_kilobits", 128)
    return (set(model) <= {"megabytes", "codec", "audio_kilobits", "all_audio", "lower_resolution"}
            and (size is None or type(size) is int and 0 <= size <= 10_000_000)
            and model.get("codec") in (None, *CODECS) and type(sound) is int and 32 <= sound <= 640
            and all(type(model.get(name, False)) is bool for name in ("all_audio", "lower_resolution")))


class Video(NamedTuple):
    size: int
    seconds: float
    index: int
    width: int
    height: int
    rate: float
    deep: bool
    hdr: bool
    audio: list
    subtitles: list


def fraction(text):
    above, _, below = str(text or "").partition("/")
    try:
        return float(above) / float(below or 1)
    except (ValueError, ZeroDivisionError):
        return 0.0


def examine(path):
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise ValueError("ffprobe is not installed on this worker")
    result = child_process.run([ffprobe, "-v", "error", *media_ops.INPUT_OPTIONS, "-show_format", "-show_streams", "-of", "json", "-i", str(path)],
                               capture_output=True, timeout=300)
    if result.returncode:
        raise ValueError(result.stderr.decode("utf-8", "replace").strip()[-1000:] or "This video cannot be read")
    data = json.loads(result.stdout)
    streams = data.get("streams", [])
    picture = next((stream for stream in streams if stream.get("codec_type") == "video" and not stream.get("disposition", {}).get("attached_pic")), None)
    seconds = float(data.get("format", {}).get("duration") or 0)
    if picture is None or seconds <= 0:
        raise ValueError("This file has no video of a known length")
    width, height = picture["width"], picture["height"]
    turned = next((abs(int(side.get("rotation", 0))) % 180 == 90 for side in picture.get("side_data_list", []) if "rotation" in side), False)
    return Video(Path(path).stat().st_size, seconds, picture["index"], *((height, width) if turned else (width, height)),
                 fraction(picture.get("avg_frame_rate")) or fraction(picture.get("r_frame_rate")) or 25,
                 any(mark in picture.get("pix_fmt", "") for mark in ("p10", "p12")), picture.get("color_transfer") in HDR,
                 [stream for stream in streams if stream.get("codec_type") == "audio"], [stream for stream in streams if stream.get("codec_type") == "subtitle"])


def lines(video, bits, codec):
    """The largest height at which this many bits in a second look decent."""
    for height in (video.height, *(height for height in HEIGHTS if height < video.height)):
        if bits >= CODECS[codec][1] * height * height * video.width / video.height * video.rate:
            return height
    return min(video.height, HEIGHTS[-1])


class FitToSize(FileOperation):
    def __init__(self, video, target, codec, sound, all_audio, lower, log, cancelled=None, progress=None):
        self.video, self.target, self.codec, self.sound = video, target, codec, sound
        self.all_audio, self.lower, self.log = all_audio, lower, log
        self.cancelled, self.progress = cancelled, progress

    def bits(self):
        """What is left for the picture, in bits per second."""
        tracks = len(self.video.audio) if self.all_audio else min(1, len(self.video.audio))
        return self.target * SPARE * 8 / self.video.seconds - tracks * self.sound * 1000 - 3000

    def encode(self, src, output, work, bits, height, first, share):
        """One pass over the video. The first only takes notes."""
        video, name = self.video, CODECS[self.codec][0]
        number, notes = 1 if first else 2, work / "notes"
        scale = [f"scale=-2:{height}:flags=lanczos"] if height != video.height else ["scale=trunc(iw/2)*2:trunc(ih/2)*2"]
        depth = "yuv420p10le" if self.codec == "hevc" and video.deep else "yuv420p"
        command = [shutil.which("ffmpeg"), "-v", "error", "-y", "-nostdin", *media_ops.INPUT_OPTIONS, "-i", str(src), "-map", f"0:{video.index}", "-c:v", name,
                   "-b:v", str(int(bits)), "-vf", ",".join([*scale, "format=" + depth])]
        if self.codec == "hevc":
            quoted = str(notes).replace("\\", "/").replace(":", "\\:")
            command += ["-x265-params", f"pass={number}:stats={quoted}:log-level=error", "-tag:v", "hvc1"]
        else:
            command += ["-pass", str(number), "-passlogfile", str(notes)]
        if self.codec == "vp9":
            command += ["-row-mt", "1", "-deadline", "good", "-cpu-used", "4" if first else "2"]
        else:
            command += ["-preset", "medium"]
            if self.codec == "h264":  # A short burst may not take more than players and phones accept.
                command += ["-maxrate", str(int(bits * 4)), "-bufsize", str(int(bits * 8))]
        if first:
            command += ["-an", "-sn", "-f", "null", os.devnull]
        else:
            mp4 = output.suffix == ".mp4"
            if video.audio:
                command += ["-map", "0:a" if self.all_audio else f"0:{self.main_audio()}", "-c:a", "aac", "-b:a", f"{self.sound}k", "-ac", "2"]
            for stream in video.subtitles:
                if not mp4 or stream.get("codec_name") not in PICTURES:
                    command += ["-map", f"0:{stream['index']}"]
            command += ["-c:s", "mov_text" if mp4 else "copy", "-map_metadata", "0", "-map_chapters", "0", *(("-movflags", "+faststart") if mp4 else ()), str(output)]
        done, part = share

        def elapsed(microseconds):
            self.progress(min(99, 100 * (done + part * min(1, microseconds / 1e6 / video.seconds))))
        result = media_ops.ffmpeg_with_progress(command, elapsed=elapsed if self.progress else None, cancelled=self.cancelled, timeout=None)
        if result.returncode:
            raise ValueError((result.stderr or b"").decode("utf-8", "replace").strip()[-1000:] or "The video could not be encoded")

    def main_audio(self):
        return next((stream for stream in self.video.audio if stream.get("disposition", {}).get("default")), self.video.audio[0])["index"]

    def run(self, src, dst, name):
        suffix = ".mp4" if Path(name).suffix.lower() in (".mp4", ".m4v", ".mov") else ".mkv"
        bits = self.bits()
        with tempfile.TemporaryDirectory(prefix=".fit-", dir=Path(dst).parent) as work:
            work = Path(work)
            output = work / ("result" + suffix)
            for attempt in range(ATTEMPTS):
                if bits < LEAST:
                    raise ValueError(f"This video of {self.video.seconds / 60:.0f} minutes does not fit into {self.target / MEGABYTE:g} MB. "
                                     "Allow more megabytes or less sound")
                height = lines(self.video, bits, self.codec) if self.lower else self.video.height
                self.log(f"Info: Encoding with {bits / 1000:.0f} kbit/s" + (f" at {height} lines" if height != self.video.height else ""))
                self.encode(src, output, work, bits, height, True, (0, .35))
                self.encode(src, output, work, bits, height, False, (.35, .65))
                size = output.stat().st_size
                if size <= self.target:
                    break
                self.log(f"Info: {size / MEGABYTE:.2f} MB is too much, so it is encoded again")
                bits -= max((size - self.target * SPARE) * 8 / self.video.seconds, bits * .01)
            else:
                raise ValueError(f"This video could not be made to fit into {self.target / MEGABYTE:g} MB")
            self.log(f"Info: The video now has {size / MEGABYTE:.2f} MB")
            shutil.move(output, dst)
        return Path(name).stem + suffix


def prepare(model, path, log, cancelled=None, progress=None):
    """The operation that encodes the video, or None when it fits already."""
    target = (model.get("megabytes") or 0) * MEGABYTE
    if not target:
        raise ValueError("Enter how many megabytes the video may have")
    if Path(path).stat().st_size <= target:
        log("Info: This file fits already")
        return None
    codec = model.get("codec") or "h264"
    from native_convert import encoders
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or CODECS[codec][0] not in encoders(ffmpeg):
        raise ValueError(f"Install an FFmpeg build with {CODECS[codec][0]} on this worker")
    video = examine(path)
    if video.hdr and codec != "hevc":
        raise ValueError("This is an HDR video. Choose HEVC to keep its colors, or convert it to SDR first")
    if len(video.audio) > 1 and not model.get("all_audio"):
        log("Info: Only the main audio track is kept")
    return FitToSize(video, target, codec, model.get("audio_kilobits", 128), model.get("all_audio", False), model.get("lower_resolution", True), log, cancelled, progress)
