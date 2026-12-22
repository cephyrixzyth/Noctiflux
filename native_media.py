"""Local evaluation of media and host elements."""
import child_process
import json
import math
import os
import re
import operator
import ctypes
from pathlib import Path
import stat
import shutil
import subprocess
import platform

from media_ops import INPUT_OPTIONS

VIDEO_FILE = "video.input"
READ_INFO = "video.read_info"
SIZE_PER_HOUR = "video.size_per_hour"
FILE_SIZE = "file.size_check"
SIZE_WITHIN = "file.size_within"
COMPARE_SIZE = "file.size_changed"
IS_DOCKER = "system.is_docker"
HOST_SYSTEMS = {"system." + kind: system for kind, system in
                (("is_linux", "Linux"), ("is_macos", "Darwin"), ("is_windows", "Windows"))}
HAS_AUDIO = "video.has_audio"
DURATION_COMPARE = "video.duration_changed"
DURATION = "video.duration"
TIME_SPAN = re.compile(r"(-)?(?:(\d+)\.)?(\d{2}):([0-5]\d):([0-5]\d)(?:\.(\d{1,7}))?")
DURATION_COMPARISONS = {"=":operator.eq, "!=":operator.ne, "<":operator.lt, "<=":operator.le,
                        ">":operator.gt, ">=":operator.ge}


def duration_ticks(text):
    match = TIME_SPAN.fullmatch(text)
    if not match or int(match[3]) > 23:
        raise ValueError("Expected a TimeSpan in days.hours:minutes:seconds format")
    seconds = int(match[2] or 0)*86400 + int(match[3])*3600 + int(match[4])*60 + int(match[5])
    ticks = seconds*10_000_000 + int((match[6] or "").ljust(7,"0"))
    return -ticks if match[1] else ticks


def duration_limit(text):
    ticks = duration_ticks(text)
    return (1 if ticks >= 0 else -1) * (abs(ticks)//10_000_000)


class VideoTimeSpan(str):
    def __new__(cls, seconds):
        return cls.from_ticks(round(seconds * 10_000_000))

    @classmethod
    def from_ticks(cls, ticks):
        total, fraction = divmod(abs(ticks),10_000_000)
        days, rest = divmod(total,86400)
        hours, rest = divmod(rest,3600)
        minutes, secs = divmod(rest,60)
        text = (("-" if ticks < 0 else "") + (f"{days}." if days else "") +
                f"{hours:02}:{minutes:02}:{secs:02}" + (f".{fraction:07}" if fraction else ""))
        return super().__new__(cls,text)


HDR = "video.is_hdr"
DOLBY_VISION = "video.is_dolby_vision"
ALREADY_PROCESSED = "video.already_processed"
VIDEO_TRAITS = object()
STREAM_METADATA = object()
FIRST_VIDEO_DURATION = object()
INTERLACED = "video.is_interlaced"
HAS_CODEC = "video.has_codec"
VIDEO_SNAPSHOT = object()
VIDEO_REPORT = object()
VIDEO_PROBE_LIMITS = object()
DEFAULT_VIDEO_PROBE_LIMITS = (25, 5_000_000)
STILL_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".jpe", ".png", ".bmp", ".tif", ".tiff", ".webp",
                        ".pbm", ".pgm", ".ppm", ".pam"}
BITRATE = "video.bitrate_above"
RESOLUTION = "video.resolution"
BIT_CHECK = "video.bit_check"
BIT_NODES = {"video.is_"+str(bits)+"bit": bits for bits in (8,10,12)}
COLOR_NODES = {HDR: ("HDR", "HDR"), DOLBY_VISION: ("DolbyVision", "Dolby Vision")}

def stream_bit_depth(description):
    if "p10le" in description or "main10" in description.replace(" ", ""):
        return 10
    if "p12le" in description:
        return 12
    if "yuv420p" in description or "nv12" in description:
        return 8
    return 0


CODEC_NODES = {
    "video.is_av1": "AV1",
    "video.is_h264": "H264",
    "video.is_hevc": "HEVC",
}
VIDEO_PROPERTY_NODES = {ALREADY_PROCESSED, BIT_CHECK, *BIT_NODES, *CODEC_NODES, *COLOR_NODES}
MEASUREMENT_NODES = {BITRATE, RESOLUTION, DURATION, DURATION_COMPARE, SIZE_PER_HOUR}
TRIM_END_CREDITS = "build.trim_end_credits"
REPORTED_FAILURE_NODES = {VIDEO_FILE, HAS_AUDIO, HAS_CODEC, TRIM_END_CREDITS,
                          "file.extension_is",
                          "file.date_check",
                          "folder.date_check",
                          "text.pattern_match",
                          *VIDEO_PROPERTY_NODES, *MEASUREMENT_NODES}


def codec_matches(codec, target):
    if codec is None:
        raise ValueError("Object reference not set to an instance of an object.")
    name = codec.lower()
    if target == "AV1":
        return "av1" in name
    if target == "H264":
        return name in ("h264", "h.264", "264")
    return name in ("hevc", "h265", "265", "h.265")


CONTAINER_SIGNATURES = {
    "video.is_avi": ("an AVI", 0, b"RIFF"),
    "video.is_mpeg": ("an MPEG", 0, bytes.fromhex("000001")),
    "video.is_mxf": ("an MXF", 0, bytes.fromhex("060e2b34")),
    "video.is_ts": ("a TS", 0, b"G"),
    "video.is_wmv": ("a WMV", 0, bytes.fromhex("3026b2758e66cf11")),
    "video.is_mkv": ("an MKV", 0, bytes.fromhex("1a45dfa3")),
    "video.is_webm": ("a WebM", 0, bytes.fromhex("1a45dfa3")),
    "video.is_mov": ("a MOV", 0, b"ftyp"),
    "video.is_mp4": ("an MP4", 4, b"ftyp"),
}
EMPTY_MODEL = {ALREADY_PROCESSED, HDR, DOLBY_VISION, RESOLUTION, BIT_CHECK, *BIT_NODES, *CODEC_NODES, *CONTAINER_SIGNATURES, VIDEO_FILE, READ_INFO, COMPARE_SIZE, IS_DOCKER, *HOST_SYSTEMS}


def supports(kind, model):
    if not isinstance(model, dict) or not isinstance(kind, str):
        return False
    if kind == VIDEO_FILE:
        return set(model) <= {"probe_size","analyze_duration"} and all(
            type(v) is int and -(2**31) <= v < 2**31 for v in model.values())
    if kind == INTERLACED:
        return set(model) <= {"threshold"} and type(model.get("threshold",0)) is int and -(2**31)<=model.get("threshold",0)<2**31
    if kind == HAS_CODEC:
        return (set(model) <= {"codec","check_deleted"} and (model.get("codec") is None or isinstance(model["codec"],str))
                and type(model.get("check_deleted",False)) is bool)
    if kind == BITRATE:
        return set(model) <= {"bitrate"} and type(model.get("bitrate",0)) is int and -(2**31)<=model.get("bitrate",0)<2**31
    if kind == DURATION_COMPARE:
        try:
            duration_ticks(model.get("allowed_difference","00:00:00"))
        except (TypeError,ValueError):
            return False
        return set(model) <= {"allowed_difference"}
    if kind == DURATION:
        if set(model) - {"match","value_low","value_high"} or not isinstance(model.get("match",""),str):
            return False
        try:
            for key in ("value_low","value_high"):
                duration_limit(model.get(key,"00:00:00"))
        except (ValueError,TypeError):
            return False
        return True
    if kind == HAS_AUDIO:
        return set(model) <= {"check_f_fmpeg_model","check_deleted"} and all(type(v) is bool for v in model.values())
    if kind == FILE_SIZE:
        return set(model) <= {"lower","upper"} and all(type(v) is int and -(2**31) <= v < 2**31 for v in model.values())
    if kind == SIZE_WITHIN:
        limit = model.get("value")
        return (set(model) == {"value"} and isinstance(limit,dict) and
                set(limit) <= {"Value","Percentage"} and type(limit.get("Value",0)) is int and
                -(2**31) <= limit.get("Value",0) < 2**31 and type(limit.get("Percentage",False)) is bool)
    if kind in EMPTY_MODEL:
        return not model
    if kind == SIZE_PER_HOUR and set(model) <= {"megabytes_per_hour"}:
        limit = model.get("megabytes_per_hour", 0)
        return (type(limit) is int and -(2**31) <= limit < 2**31
                or type(limit) is float and 0 < limit <= 2**53)
    return False


def stream_duration(stream, format_duration):
    tags=stream.get("tags",{})
    stamps=[value for key,value in tags.items() if key.upper()=="DURATION" or key.upper().startswith("DURATION-")]
    for raw in [stream.get("duration"),*stamps,format_duration]:
        try:
            parts=str(raw).split(":")
            value=sum(float(part)*60**i for i,part in enumerate(reversed(parts)))
        except (ValueError,TypeError,OverflowError):
            continue
        if math.isfinite(value) and value>0:
            return value
    return None


def probe_stream_blocks(output):
    blocks = re.split(r"(?m)^\s*(?=Stream #0:\d+)", output)
    return {int(re.match(r"Stream #0:(\d+)", block)[1]):block for block in blocks[1:]}


def parsed_stream_bitrate(block):
    header = block.partition("\n")[0]
    if ": Audio: " in header:
        kbps = re.search(r", (\d+) kb/s", header, re.I)
        if kbps:
            return ctypes.c_float(int(kbps[1])*1000).value
        bps = re.search(r"(?m)^\s+BPS[^:]+: (\d+)", block)
    else:
        bps = re.search(r"BPS(?:-\w+)?\s*:\s(\d+)", block)
        if not bps:
            kbps = re.search(r"(\d+)\s*kb/s", block, re.I)
            return ctypes.c_float(int(kbps[1])*1000).value if kbps else 0
    return ctypes.c_float(int(bps[1])).value if bps else 0


def tagged_stream_duration(block):
    match = re.search(r"^\s+DURATION(?:-\w+)?\s+:\s([\d:]+\.\d{1,7})", block, re.M)
    return stream_duration({},match[1]) if match else None


def parsed_video_duration(block, output):
    seconds = tagged_stream_duration(block)
    if seconds:
        return seconds
    match = re.search(r"^\s+Duration:\s([\d:]+\.\d{1,7})", output, re.M)
    return stream_duration({},match[1]) if match else None


def resolution_variable(width, height):
    longest = max(width, height)
    for low, high, label in ((600, 700, "480p"), (1220, 1340, "720p"),
                             (1860, 1980, "1080p"), (3780, 3900, "4K")):
        if low <= longest <= high:
            return label
    return "SD" if width < 900 and height < 800 else f"{width}x{height}"


NAMED_VIDEO_RESOLUTIONS = ((600,700,"SD"), (1220,1340,"720p"), (1860,1980,"1080p"),
                              (2500,2620,"1440p"), (3780,3900,"4k"))


def named_video_resolution(width, height):
    longest = max(width, height)
    for low, high, label in NAMED_VIDEO_RESOLUTIONS:
        if low <= longest <= high:
            return label
    return ""


def record_video_statistics(variables, original_name, record):
    streams, _ = variables[STREAM_METADATA]
    for key, codec in streams.items():
        if codec and key.endswith(" Codec") and key.startswith(("Video ", "Audio ")):
            record("record-running-total", "CODEC", codec)
            record("record-running-total", "VIDEO_CODEC" if key.startswith("Video ") else "AUDIO_CODEC", codec)
    resolution = named_video_resolution(variables["video.width"], variables["video.height"])
    if resolution and resolution != "1440p":
        record("record-running-total", "VIDEO_RESOLUTION", "480p" if resolution == "SD" else resolution)
    basename = str(original_name).replace("\\", "/").rsplit("/", 1)[-1]
    _, separator, extension = basename.rpartition(".")
    if separator and extension:
        aliases = {"MK3D":"MKV", "MPEG4":"MP4", "MP4V":"MP4", "M4V":"MP4", "MPG":"MPEG",
                   "QT":"MOV", "WMV":"ASF"}
        extension = extension.upper()
        record("record-running-total", "VIDEO_CONTAINER", aliases.get(extension, extension))


def video_traits(video, info):
    from native_variables import Single
    traits = [v.upper() for v in (info["video.video.codec"], info.get("video.audio.codec")) if v]
    channels = Single(info.get("video.audio.channels") or 0)
    if channels:
        label = next((name for value,name in ((1,"Mono"),(2,"Stereo"),(2.1,"2.1"),(4,"Quad"),
                                              (4.1,"4.1"),(6.1,"6.1"))
                      if abs(Single(channels-Single(value))) < Single(0.05)), None)
        if label is None:
            label = "5.1" if 5 <= channels <= 6 else "7.1" if 7 <= channels <= 8 else f"{channels} channels"
        traits.append(label)
    width, height = info["video.width"], info["video.height"]
    if min(width,height) >= 100:
        for w,h,label in ((7680,4320,"8K"),(3840,2160,"4K"),(1920,1080,"1080p"),(1280,720,"720p"),
                          (640,360,"360p"),(480,360,"480p"),(720,480,"SD"),(426,240,"240p")):
            if abs(width-w) <= w//10 or abs(height-h) <= h//10:
                traits.append(label)
                break
    if info["video.hdr"]:
        traits.append("HDR")
    for record in video.get("side_data_list", []):
        if "dovi configuration record" in record.get("side_data_type","").lower():
            profile, level = record.get("dv_profile",0), record.get("dv_level",0)
            version = float(f"{profile}.{level}") if profile > 0 and level > 0 else 0
            traits.extend(("Dolby Vision",f"DV{version:g}"))
            break
    return traits


def parsed_frame_rate(description):
    match = re.search(r"([\d]+(?:\.[\d]+)?)\s+fps\b", description)
    return ctypes.c_float(float(match[1])).value if match else 0


def decoder_pixel_format(pixel_format):
    for token in ("yuv444p10le", "yuv444p"):
        if token in pixel_format:
            return token
    if re.search(r"p(0)?10l(b)?e", pixel_format):
        return "p010le"
    if "nv12" in pixel_format or "yuv420p" in pixel_format:
        return "nv12"
    return None


def audio_channels(header):
    fields = header.split(",")
    layout = fields[2].strip() if len(fields) > 2 else ""
    if layout in ("mono","stereo"):
        return 1 if layout == "mono" else 2
    numeric = re.match(r"^\d+(?:\.\d+)?",layout)
    if numeric:
        return ctypes.c_float(float(numeric[0])).value
    for fallback in ("7.1","7.2","5.1","5.0","4.1"):
        if " " + fallback in header:
            return ctypes.c_float(float(fallback)).value
    return 0


def stream_metadata(streams, seconds, rate, frame_rates, descriptions):
    from native_variables import Single

    metadata = {"Duration": VideoTimeSpan(seconds)}
    types = {"Duration":"timespan"}
    counts = {}
    for stream in streams:
        kind = stream.get("codec_type")
        flags = stream.get("disposition", {})
        if kind not in ("video","audio","subtitle") or kind == "video" and flags.get("attached_pic"):
            continue
        counts[kind] = index = counts.get(kind, 0) + 1
        prefix = kind.title() + (f" {index} " if index > 1 else " ")
        metadata[prefix + "Codec"] = stream.get("codec_name")
        numbers = {}
        if kind == "video":
            width, height = stream.get("width",0), stream.get("height",0)
            if min(width,height) < 100:
                width = height = 0
            hdr = stream.get("color_transfer") in ("arib-std-b67","smpte2084")
            metadata[prefix + "Resolution"] = f"{width}x{height}" + (" (HDR)" if hdr else "")
            if hdr:
                metadata[prefix + "HDR"] = True
            record = next((item for item in stream.get("side_data_list", [])
                           if "dovi configuration record" in item.get("side_data_type","").lower()), None)
            if record is not None:
                profile, level = record.get("dv_profile",0), record.get("dv_level",0)
                version = float(f"{profile}.{level}") if profile > 0 and level > 0 else 0
                metadata[prefix + "DolbyVision"] = f"{version:.1f}"
            fmt = stream.get("pix_fmt")
            if fmt:
                decoded = decoder_pixel_format(fmt)
                if decoded:
                    metadata[prefix + "PixelFormat"] = decoded
            bits = stream_bit_depth(descriptions.get(stream.get("index"), ""))
            if bits:
                metadata[prefix + "Bits"] = f"{bits} Bit"
            fps = frame_rates.get(stream.get("index"),0)
            if fps > 0:
                numbers["FramesPerSecond"] = fps
        else:
            tags = stream.get("tags", {})
            for key in ("title","language"):
                if (tags.get(key) or "").strip():
                    metadata[prefix + key.title()] = tags[key]
            for key, label in (("default","Default"),("forced","Forced"),("hearing_impaired","Hearing Impaired")):
                if flags.get(key) and (kind == "subtitle" or key == "default"):
                    metadata[prefix + label] = True
            if kind == "audio":
                numbers["Channels"] = stream["parsed_channels"]
        if kind != "subtitle" and rate(stream) > 0:
            numbers["Bitrate"] = rate(stream)
        for label, value in numbers.items():
            metadata[prefix + label] = float(str(Single(value)))
            types[prefix + label] = "float"
    return metadata, types


def apply_track_labels(stream, block):
    tags = stream.setdefault("tags", {})
    if block is not None:
        title = re.search(r"(?m)^[ \t]+title[ \t]+:[ \t](.*)$", block)
        tags["title"] = title[1].strip() if title else ""
        flags = stream.setdefault("disposition", {})
        flags["default"] = "(default)" in block
        if stream["codec_type"] == "audio" and "(dts-hd" in block.partition("\n")[0].lower():
            stream["codec_name"] = "dts-hd"
        if stream["codec_type"] == "subtitle":
            flags["forced"] = "(forced)" in block.lower()
            flags["hearing_impaired"] = "(hearing impaired)" in block.lower()
    if "language" in tags:
        language = tags["language"].lower()
        tags["language"] = "" if language == "und" else language


class VideoReadError(ValueError):
    """FFmpeg identified an unreadable video container."""


class NativeMediaFailure(ValueError):
    """A failure reason reported by a native media element."""

    def __init__(self, message, *, reported_reason=None):
        super().__init__(message)
        self.reported_reason = message if reported_reason is None else reported_reason


class FlacSampleFormatFailure(NativeMediaFailure):
    def __init__(self, diagnostic):
        super().__init__(diagnostic, reported_reason="")


def report_streams(blocks):
    streams = []
    for index, block in blocks.items():
        header = block.partition("\n")[0]
        match = re.match(r"Stream #0:\d+(?:\[[^]]*\])?(?:\(([^)]*)\))?: (Video|Audio|Subtitle): (\S+)",
                         header)
        if not match:
            continue
        language, kind, codec = match.groups()
        codec = codec.rstrip(",").lower()
        kind = kind.lower()
        stream = {
            "index": index, "codec_type": kind, "codec_name": codec,
            "disposition": {"attached_pic": "(attached pic)" in header},
            "tags": {"language": language or ""},
        }
        if kind == "video":
            size = re.search(r"\b([1-9]\d*)x([1-9]\d*)\b", header)
            stream["width"], stream["height"] = tuple(map(int, size.groups())) if size else (0, 0)
            pixel = re.search(r": Video: [^,]+,\s*(\w+)", header)
            if pixel:
                stream["pix_fmt"] = pixel[1]
            tag = re.search(r"\(([^()]+) / 0x[0-9a-fA-F]+\)", header)
            if tag:
                stream["codec_tag_string"] = tag[1]
            transfer = re.search(r"\b(arib-std-b67|smpte2084)\b", block)
            if transfer:
                stream["color_transfer"] = transfer[1]
            record = re.search(r"DOVI configuration record[^\n]*", block, re.I)
            if record:
                profile = re.search(r"\bprofile:\s*(\d+)", record[0])
                level = re.search(r"\blevel:\s*(\d+)", record[0])
                stream["side_data_list"] = [{
                    "side_data_type": "DOVI configuration record",
                    "dv_profile": int(profile[1]) if profile else 0,
                    "dv_level": int(level[1]) if level else 0,
                }]
        streams.append(stream)
    return streams


def read_media_report(ffmpeg, path, size, duration):
    command = [ffmpeg, "-nostdin", "-hide_banner", "-v", "info"]
    source = ["-probesize", f"{size}M", "-analyzeduration", str(duration), "-i", str(path)]
    options = dict(stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                   stderr=subprocess.STDOUT, timeout=300)
    result = child_process.run([*command, *INPUT_OPTIONS, *source], **options)
    output = result.stdout.decode(errors="replace")
    single_image = "Format not on whitelist" in output and path.suffix.lower() in STILL_IMAGE_SUFFIXES
    if single_image:
        # Disable filename patterns so the image demuxer reads just the current file.
        image = ["-protocol_whitelist", "file,pipe", "-format_whitelist", "image2",
                 "-f", "image2", "-pattern_type", "none"]
        result = child_process.run([*command, *image, *source], **options)
        output = result.stdout.decode(errors="replace")
    return result.returncode, output, single_image


def builder_probe_from_report(output):
    """Build the stream inventory from the configured FFmpeg's input report."""
    from native_builder_model import COLOR_DESCRIPTION, report_chapters

    container = re.search(r"(?m)^Input #0, (.*?), from ", output)
    if not container:
        raise ValueError("FFmpeg Builder could not read the working media")
    blocks = probe_stream_blocks(output)
    streams = {row["index"]: row for row in report_streams(blocks)}
    for index, block in blocks.items():
        header = block.partition("\n")[0]
        tags = {key.lower(): value.strip() for key, value in re.findall(
            r"(?m)^[ \t]+([\w-]+)[ \t]+:[ \t]+([^\r\n]*)", block)}
        stream = streams.get(index)
        if stream is None:
            match = re.search(r": (Attachment|Data|Unknown): (\S+)", header)
            if not match:
                continue
            stream = streams[index] = {"index": index, "codec_type": match[1].lower(),
                                       "codec_name": match[2].rstrip(",").lower()}
        stream["tags"] = tags | stream.get("tags", {})
        flags = stream.setdefault("disposition", {})
        for label, name in (("default", "default"), ("forced", "forced"),
                            ("hearing impaired", "hearing_impaired"), ("comment", "comment"),
                            ("commentary", "comment")):
            if f"({label})" in header.casefold():
                flags[name] = True
        if stream["codec_type"] == "video":
            stream["avg_frame_rate"] = str(parsed_frame_rate(header))
            if color := COLOR_DESCRIPTION.search(header):
                stream["color_range"], space, primaries, transfer = color.groups()
                for name, value in (("color_space", space), ("color_primaries", primaries or space),
                                    ("color_transfer", transfer or space)):
                    if value and value not in ("unknown", "progressive", "top", "bottom"):
                        stream.setdefault(name, value)
        if stream["codec_type"] == "audio":
            layout = re.search(r",\s*(\d+) Hz,\s*([^,]+)", header, re.I)
            if layout:
                stream["sample_rate"], stream["channel_layout"] = layout[1], layout[2].strip()
                topology = re.match(r"\d+(?:\.\d+)*", layout[2])
                if topology:
                    stream["channels"] = sum(map(int, topology[0].split(".")))
                elif layout[2] in ("mono", "stereo"):
                    stream["channels"] = 1 if layout[2] == "mono" else 2
        if stream["codec_type"] == "subtitle" and stream["codec_name"] == "none" and (
                "Unknown/unsupported AVCodecID S_TEXT/WEBVTT" in output):
            stream["codec_name"] = "webvtt"
    bitrate = re.search(r"(?m)^\s*Duration:.*?bitrate: (\d+) kb/s", output)
    return {"streams": [streams[index] for index in blocks if index in streams],
            "chapters": report_chapters(output),
            "format": {"format_name": container[1], "duration": parsed_video_duration("", output),
                       "bit_rate": int(bitrate[1]) * 1000 if bitrate else 0}}


def media_info(path, *, audio_presence=False, bitrate_only=False, variables=None, probe_limits=None, log=None):
    from native_optimize import encoder_executable

    variables = variables if variables is not None else {}
    try:
        ffmpeg = encoder_executable(variables)
    except ValueError as error:
        selected = str(error).removeprefix("FFmpeg does not exist: ")
        raise VideoReadError(f"FFmpeg not found: {selected}") from error
    if ffmpeg == "ffmpeg" and shutil.which(ffmpeg) is None:
        raise VideoReadError("FFmpeg not found: ffmpeg")
    path = Path(path)
    if not path.is_file():
        raise VideoReadError(f"File not found: {path}")
    size, duration = probe_limits or variables.get(VIDEO_PROBE_LIMITS, DEFAULT_VIDEO_PROBE_LIMITS)
    code, output, single_image = read_media_report(ffmpeg, path, size, duration)
    # A header-only FFmpeg invocation exits without an output even for valid media.
    if code and "moov atom not found" in output:
        raise VideoReadError("The video file appears to be corrupted or incomplete. (moov atom not found)")
    if not re.search(r"(?m)^Input #0, (.*?), from ", output):
        return None
    descriptions_by_index = probe_stream_blocks(output)
    streams = report_streams(descriptions_by_index)
    video = next((s for s in streams if s["codec_type"] == "video"), None)
    if not video or (single_image and not (video.get("width") and video.get("height"))):
        return None
    stream_rates = {index:parsed_stream_bitrate(block) for index,block in descriptions_by_index.items()}

    def rate(track):
        return stream_rates.get(track["index"], 0)

    for stream in streams:
        block = descriptions_by_index.get(stream.get("index"))
        apply_track_labels(stream, block)
        if stream["codec_type"] == "audio":
            stream["parsed_channels"] = audio_channels((block or "").partition("\n")[0])
    container = re.search(r"(?m)^\s*Duration:.*?bitrate: (\d+(?:\.\d+)?) kb/s", output)
    container_rate = ctypes.c_float(float(container[1]) * 1000).value if container else 0
    if single_image and not container_rate:
        seconds = parsed_video_duration("", output)
        if seconds and (size_bytes := file_size(path)):
            container_rate = ctypes.c_float(int(size_bytes * 8 / seconds / 1000) * 1000).value
    rates = rate(video), container_rate, [rate(s) for s in streams if s["codec_type"] == "audio"]
    if bitrate_only:
        return rates
    descriptions = {int(index):line for index,line in re.findall(
        r"(?m)^\s*Stream #0:(\d+)[^\n]*?: Video: ([^\n]+)", output)}
    if audio_presence:
        return any(s.get("codec_type") == "audio" for s in streams)
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    # Native SizePerHour uses the longest video stream, not the longest audio track.
    durations = {s["index"]: parsed_video_duration(descriptions_by_index[s["index"]], output)
                 for s in streams if s["codec_type"] == "video"}
    first = durations[video["index"]] or 0
    seconds = max((duration for duration in durations.values() if duration is not None), default=None)
    frame_rates = {index:parsed_frame_rate(description) for index,description in descriptions.items()}
    fps = frame_rates.get(video.get("index"))
    from native_builder_model import source_model_from_report

    source = source_model_from_report(path, output, streams, descriptions_by_index,
                                      stream_rates, durations, frame_rates, container_rate, log=log)
    stream_rates[video["index"]] = source["VideoStreams"][0]["Bitrate"]
    info = {
        STREAM_METADATA: stream_metadata(streams, first, rate, frame_rates, descriptions),
        FIRST_VIDEO_DURATION: first,
        VIDEO_SNAPSHOT: (str(path), video.get("width",0), video.get("height",0), rates),
        VIDEO_REPORT: output,
        "video_info.details": source,
        "video.hdr": video.get("color_transfer") in ("arib-std-b67", "smpte2084"),
        "video.video.codec": video.get("codec_name"), "video.width": video.get("width"),
        "video.height": video.get("height"), "video.duration": seconds, "video.fps": fps,
    }
    if audio:
        info["video.audio.codecs"] = ", ".join(s["codec_name"] for s in audio if s.get("codec_name"))
        info["video.audio.languages"] = ", ".join(s["tags"]["language"] for s in audio if s.get("tags", {}).get("language"))
        info["video.audio.channels"] = audio[0]["parsed_channels"] or None
        info["video.audio.codec"] = audio[0].get("codec_name")
        info["video.audio.language"] = audio[0].get("tags", {}).get("language")
    info[VIDEO_TRAITS] = video_traits(video, info)
    return {k: v for k, v in info.items() if v is not None}


def in_docker():
    declared = os.environ.get("DOTNET_RUNNING_IN_CONTAINER", "").lower()
    if declared in ("true","1") or Path("/.dockerenv").is_file():
        return True
    try:
        return "docker" in Path("/proc/self/cgroup").read_text()
    except OSError:
        return False


def file_size(filename):
    if filename is not None:
        try:
            info = Path(filename).stat()
            if stat.S_ISREG(info.st_mode):
                return info.st_size
        except OSError:
            pass
    return None


def compare_file_sizes(original, current, values, log):
    if original is None:
        original = values.get("file.original.size")
        if type(original) is not int or not 0 < original < 2**63:
            raise ValueError("Original file does not exists, cannot check size")
    if current is None:
        current = values.get("file.size")
        if type(current) is not int or not 0 < current < 2**63:
            raise ValueError("Working file does not exists, cannot check size")
    log(f"Info: Original File Size: {original:,}")
    log(f"Info: Working File Size: {current:,}")
    values.update(fscOriginalSize=original, fscWorkingFileSize=current)
    if current > original:
        log("Info: Working file is larger than original")
        return 3
    if current == original:
        log("Info: Working file is same size as the original")
        return 2
    log("Info: Working file is smaller than original")
    return 1


def video_probe_limits(model):
    seconds = model.get("analyze_duration", 0)
    micros = (seconds if seconds > 1 else 5) * 1_000_000
    micros = (micros + 2**31) % 2**32 - 2**31
    return max(5, model.get("probe_size", 0)), max(32, micros)


def displayed_megabytes(value):
    # The reference rounds to one decimal place for logging. The comparison uses the unrounded values.
    rounded = math.copysign(round(abs(value) * 10) / 10, value)
    return f"{rounded:.1f}".removesuffix(".0")


def store_video_info(variables, info):
    # The shipped stream parser accepts dimensions with at least three digits per side.
    if min(info.get("video.width", 0), info.get("video.height", 0)) < 100:
        info["video.width"] = info["video.height"] = 0
    info["video.resolution"] = resolution_variable(info["video.width"], info["video.height"])
    info["video.codec"] = info["video.video.codec"]
    from native_variables import Double, Single
    info["video.fps"] = Single(info.get("video.fps") or 0)
    info["video.frames_per_second"] = info["video.fps"]
    info["video.duration"] = Double(info[FIRST_VIDEO_DURATION])
    if "video.audio.codec" in info:
        channels = info.get("video.audio.channels")
        info["video.audio.channels"] = Single(channels) if channels else None
        info["video.audio.language"] = info.get("video.audio.language") or None
    variables.update(info)
    variables.update({"video_info." + key[6:]: value for key, value in info.items()
                      if isinstance(key, str) and key.startswith("video.")})
    if "video_info.original_duration" not in variables:
        variables["video_info.original_duration"] = VideoTimeSpan(info[FIRST_VIDEO_DURATION])


def cached_video_info(path, variables, log):
    if VIDEO_SNAPSHOT not in variables:
        log("Warning: No codec information loaded, use a 'VideoFile' flow element first")
        return None
    snapshot = variables[VIDEO_SNAPSHOT]
    if snapshot is None:
        log("Warning: VideoInfo not found for file")
        return None
    if snapshot[0] == str(path):
        return variables
    working_name = variables.get("file.name", path.name)
    log(f"Info: File changed, refreshing video information\n\tOld File: {snapshot[0]}\n\tNew File: {working_name}")
    try:
        info = media_info(path, variables=variables, log=log)
    except VideoReadError as error:
        log("Error: " + str(error))
        return None
    if info:
        store_video_info(variables, info)
    return info


def codec_track_description(stream, kind, builder):
    parts = [str(stream.get("Index", 0))]
    if kind != "Video":
        parts.append(stream.get("Language"))
    parts.extend([stream.get("Codec"), stream.get("Title")])
    if kind == "Audio" and (channels := stream.get("Channels")):
        parts.append(f"{channels:.1f}")
    if kind != "Video" and stream.get("IsDefault" if builder else "Default"):
        parts.append("Default")
    if builder:
        if kind == "Subtitle":
            if stream.get("IsForced"):
                parts.append("Forced")
            if stream.get("IsHearingImpaired"):
                parts.append("Hearing Impaired")
        if stream.get("HasChange"):
            parts.append("Changed")
    if kind == "Video":
        source = stream.get("Stream") if builder else stream
        if source is not None:
            if (bitrate := source.get("Bitrate", 0)) > 0:
                parts.append(f"{bitrate / 1000:.1f} kbps")
            parts.append(f"{source.get('Width', 0)}x{source.get('Height', 0)}")
            parts.append(f"{source.get('FramesPerSecond', 0) or 0:.1f}")
    return " / ".join(part for part in parts if part and part.strip())


def video_has_codec(path, model, variables, log):
    from file_properties import string_matches
    from native_builder import STATE
    from native_builder_model import script_builder_model
    from native_variables import expand

    info = cached_video_info(Path(path), variables, log)
    if info is None:
        reason = "Failed to retrieve video info"
        log("Error: " + reason)
        raise NativeMediaFailure(reason)
    builder = variables.get("FfmpegBuilderModel")
    if not isinstance(builder, dict):
        plan = variables.get(STATE)
        builder = script_builder_model(plan) if plan and "script_source_info" in plan else None
    log("Info: FFmpeg Model found and will be used." if builder is not None
        else "Info: FFmpeg Model not found, using VideoInfo.")
    if builder is not None and model.get("check_deleted"):
        log("Info: Checking deleted, ignoring FFmpeg model")
        builder = None
    expression = expand(model.get("codec") or "", variables)
    log("Info: Codec to match: " + expression)
    streams = builder if builder is not None else info.get("video_info.details", {})
    for kind in ("Video", "Audio", "Subtitle"):
        for stream in streams.get(kind + "Streams", ()):
            if builder is not None and stream.get("Deleted"):
                continue
            fields = ("Codec",) if builder is not None else ("CodecTag", "Codec")
            for field in fields:
                value = stream.get(field) or ""
                if string_matches(expression, value, log=log):
                    detail = codec_track_description(stream, kind, builder is not None)
                    label = "Codec Tag" if field == "CodecTag" else "Codec"
                    log(f"Info: {label} does match: {value} - {detail}")
                    log(f"Info: Found matching stream with codec '{expression}': {detail}")
                    return 1
    log(f"Info: No matching stream with codec '{expression}' found")
    return 2


def video_has_audio(path, model, variables, log):
    if model.get("check_f_fmpeg_model"):
        from native_builder import STATE

        values = variables if variables is not None else {}
        builder = values.get("FfmpegBuilderModel")
        tracks = builder.get("AudioStreams") if isinstance(builder, dict) else None
        include_deleted = model.get("check_deleted", False)
        if isinstance(tracks, list):
            present = any(not track.get("Deleted") or include_deleted for track in tracks)
        elif (plan := values.get(STATE)) is not None:
            present = any(track["kind"] == "audio" for track in plan["streams"])
            present = present or bool(include_deleted and plan.get("deleted_audio"))
        else:
            reason = "FFmpeg Model is required."
            log("Error: " + reason)
            raise NativeMediaFailure(reason)
    elif variables is None:
        present = media_info(path, audio_presence=True)
    else:
        info = cached_video_info(Path(path), variables, log)
        source = info.get("video_info.details") if info is not None else None
        if isinstance(source, str):
            size = len(json.dumps(source, ensure_ascii=True).encode())
            log("Warning: VideoInfo could not be deserialized: The JSON value could not be converted to "
                f"Noctiflux.VideoNodes.VideoInfo. Path: $ | LineNumber: 0 | BytePositionInLine: {size}.")
        present = bool(source.get("AudioStreams")) if isinstance(source, dict) else None
    if present is None:
        reason = "No video info available."
        log("Error: " + reason)
        raise NativeMediaFailure(reason)
    log("Info: Audio found!" if present else "Info: No audio found!")
    return 1 if present else 2


def video_property(kind, path, variables, log):
    snapshot = cached_video_info(Path(path), variables, log)
    info = snapshot.get("video_info.details") if snapshot is not None else None
    if not isinstance(info, dict):
        reason = "Failed to retrieve video info"
        log("Error: " + reason)
        raise NativeMediaFailure(reason)
    streams = info.get("VideoStreams", ())
    if kind == ALREADY_PROCESSED:
        matched = bool(info.get("AlreadyProcessed"))
        log("Info: Video has already been processed by Noctiflux" if matched else
            "Info: Video has not been processed by Noctiflux")
    elif kind in CODEC_NODES:
        matched = any(codec_matches(stream.get("Codec"), CODEC_NODES[kind]) for stream in streams)
        log("Info: Codec is a match" if matched else "Info: Codec is not a match")
    elif kind in COLOR_NODES:
        field, label = COLOR_NODES[kind]
        matched = any(stream.get(field) for stream in streams)
        log(f"Info: {label} was {'' if matched else 'not '}detected.")
    else:
        depths = {stream.get("Bits") for stream in streams}
        if kind == BIT_CHECK:
            for port, bits in enumerate((8, 10, 12), 1):
                if bits in depths:
                    log(f"Info: Video is {bits} bit")
                    return port
            log("Info: Video Bits unknown")
            return 4
        bits = BIT_NODES[kind]
        matched = bits in depths
        log(f"Info: Video is {'' if matched else 'not '}{bits} bit")
    return 1 if matched else 2


def size_per_hour(path, model, variables, streams, log):
    ticks = max(duration_ticks(stream.get("Duration") or "00:00:00") for stream in streams)
    duration = VideoTimeSpan.from_ticks(ticks)
    log(f"Info: Duration: {duration}")
    size = (variables or {}).get("file.size", 0)
    if type(size) is not int or size < 1:
        size = file_size(path)
        if size is None:
            reason = "Failed to get file size: File does not exist"
            log("Error: " + reason)
            raise NativeMediaFailure(reason)

    allowed = model.get("megabytes_per_hour", 0) * (ticks / 36_000_000_000)
    actual = size / 1_000_000
    size_text = displayed_megabytes(actual)
    allowed_text = displayed_megabytes(allowed)
    if actual <= allowed:
        log(f"Info: File size is within the allowed limit: {size_text}MB <= {allowed_text}MB")
        return 1
    log(f"Info: File size exceeds the allowed limit: {size_text}MB > {allowed_text}MB")
    return 2


def video_bitrate(model, track, source, log):
    from native_variables import Single

    rate = Single(track.get("Bitrate") or 0)
    if rate < 1:
        total = Single(source.get("Bitrate") or 0)
        if total < 1:
            log("Warning: No bitrate information found in the video")
            return 0
        estimate = float(total)
        for audio in source.get("AudioStreams") or ():
            bitrate = Single(audio.get("Bitrate") or 0)
            estimate -= bitrate if bitrate > 0 else total * 0.05
        rate = Single(int(estimate))
        log(f"Info: Estimated Video Bitrate: {rate} BPS / {Single(rate / 1000)} KBps")
    limit = Single(model.get("bitrate", 0))
    matched = rate > Single(limit * 1000)
    log(f"Info: Bitrate '{Single(rate / 1000)} Kbps' is {'' if matched else 'not '}greater than '{limit} Kbps'")
    return 1 if matched else 2


def compare_video_duration(model, ticks, variables, log):
    original = variables.get("FmpegModelFinalDuration")
    if isinstance(original, VideoTimeSpan):
        log("Info: Using final duration from FFmpeg Builder")
    else:
        original = variables.get("video_info.original_duration")
        if not isinstance(original, VideoTimeSpan):
            reason = "Original duration for the video file not set"
            log("Error: " + reason)
            raise NativeMediaFailure(reason)
        log("Info: Using duration from video information.")
    allowed = duration_ticks(model.get("allowed_difference", "00:00:00"))
    difference = abs(ticks - duration_ticks(original))
    matched = difference <= allowed
    for label, value in (("Original Duration", original), ("Final Duration", VideoTimeSpan.from_ticks(ticks)),
                         ("Allowed Difference", VideoTimeSpan.from_ticks(allowed)),
                         ("Difference", VideoTimeSpan.from_ticks(difference))):
        log(f"Info: {label}: {value}")
    log("Info: Time difference is within the allowed difference" if matched else
        "Info: Time difference is greater than the allowed difference")
    return 1 if matched else 2


def match_video_duration(model, ticks, log):
    seconds = round(ticks / 10_000_000)
    method = model.get("match", "")
    low = duration_limit(model.get("value_low", "00:00:00"))
    high = duration_limit(model.get("value_high", "00:00:00"))
    log(f"Info: Total Seconds: {seconds}")
    log("Info: Match Method: " + method)
    if method in DURATION_COMPARISONS:
        log(f"Info: Match Value: {low}")
        matched = DURATION_COMPARISONS[method](seconds, low)
    elif method in ("||", "^|"):
        log(f"Info: {'Between' if method == '||' else 'Not Between'}: {low}")
        log(f"Info: And: {high}")
        matched = (low <= seconds <= high) == (method == "||")
    else:
        log("Error: Invalid match")
        return 2
    return 1 if matched else 2


def video_measurement(kind, model, path, variables, log):
    values = variables if variables is not None else {}
    snapshot = (media_info(path) if variables is None and kind == SIZE_PER_HOUR
                else cached_video_info(path, values, log))
    source = snapshot.get("video_info.details") if snapshot is not None else None
    streams = source.get("VideoStreams") if isinstance(source, dict) else None
    if not streams:
        if kind in (BITRATE, RESOLUTION):
            reason = ("No video info found, run the Video File flow element first." if source is None
                      else "No video stream detected")
            log("Error: " + reason)
            raise NativeMediaFailure(reason, reported_reason="")
        reason = "Failed to retrieve video info"
        log("Error: " + reason)
        raise NativeMediaFailure(reason)
    if kind == SIZE_PER_HOUR:
        return size_per_hour(path, model, values, streams, log)
    track = streams[0]
    if kind == BITRATE:
        return video_bitrate(model, track, source, log)
    if kind == RESOLUTION:
        width, height = track.get("Width", 0), track.get("Height", 0)
        for port, (min_width, min_height, label) in enumerate(
                ((3700, 2060, "4k"), (1800, 1000, "1080p"), (1200, 680, "720p")), 1):
            if width > min_width or height >= min_height:
                log(f"Info: {label} Video Detected: {width}x{height}")
                return port
        log(f"Info: SD Video Detected: {width}x{height}")
        return 4
    ticks = duration_ticks(track.get("Duration") or "00:00:00")
    if kind == DURATION_COMPARE:
        return compare_video_duration(model, ticks, values, log)
    return match_video_duration(model, ticks, log)


def video_is_interlaced(model, path, variables, log):
    from native_optimize import encoder_executable
    from native_variables import Single

    snapshot = cached_video_info(path, variables, log)
    source = snapshot.get("video_info.details") if snapshot is not None else None
    if source is not None:
        found = any(track.get("IsInterlaced") for track in source.get("VideoStreams") or ())
        log("Info: Video detected as " + ("" if found else "not ") + "interlaced from VideoInfo")
        return 1 if found else 2

    try:
        ffmpeg = encoder_executable(variables)
    except ValueError:
        ffmpeg = None
    if ffmpeg == "ffmpeg":
        ffmpeg = shutil.which(ffmpeg)
    if not ffmpeg:
        log("Error: FFmpeg tool not found.")
        return 2
    result = child_process.run([ffmpeg, "-hide_banner", *INPUT_OPTIONS, "-i", str(path), "-vf", "idet", "-f", "null", "-"],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                            text=True, errors="replace")
    # The idet filter reports its frame counts on the error stream.
    if not result.stderr:
        log("Error: Failed to get the frame report from FFmpeg")
        return 2

    counts = [sum(map(int, re.findall(label + r":\s*(\d+)", result.stderr)))
              for label in ("TFF", "BFF", "Progressive")]
    interlaced = ctypes.c_int32(counts[0] + counts[1]).value
    progressive = ctypes.c_int32(counts[2]).value
    total = ctypes.c_int32(interlaced + progressive).value
    threshold = max(1, model.get("threshold", 0))
    if total:
        percent = Single(Single(Single(interlaced) / Single(total)) * 100)
    else:
        percent = Single(math.copysign(math.inf, interlaced) if interlaced else math.nan)
    log(f"Info: Interlaced threshold percentage: {threshold}")
    log(f"Info: Total Interlaced Frames: {interlaced}")
    log(f"Info: Total Progressive Frames: {progressive}")
    log(f"Info: Total Frames: {total}")
    log(f"Info: Interlaced Percent: {percent}")
    found = percent >= Single(threshold)
    log(f"Info: Is interlaced: {found}")
    return 1 if found else 2


def container_read_error(path, error):
    location = os.path.abspath(path)
    if isinstance(error, (FileNotFoundError, NotADirectoryError)):
        detail = "file" if path.parent.is_dir() else "a part of the path"
        return f"Could not find {detail} '{location}'."
    if isinstance(error, (IsADirectoryError, PermissionError)):
        return f"Access to the path '{location}' is denied."
    return str(error)


def evaluate(kind, model, path, original_path=None, variables=None, log=lambda message: None, folder_size=None):
    """Return a one-based output port. The original path is the immutable input."""
    if not supports(kind, model):
        raise ValueError(f"Unsupported settings for {kind}")
    if kind in HOST_SYSTEMS:
        return 1 if platform.system() == HOST_SYSTEMS[kind] else 2
    if kind == IS_DOCKER:
        return 1 if in_docker() else 2
    path = Path(path)
    if kind in CONTAINER_SIGNATURES:
        label, offset, signature = CONTAINER_SIGNATURES[kind]
        length = offset + len(signature)
        try:
            with path.open("rb") as stream:
                header = stream.read(length)
                if label == "an AVI" and len(header) == length:
                    stream.seek(8)
                    avi_type = stream.read(4)
                    if len(avi_type) < 4:
                        return 2
        except OSError as exc:
            log("Error: Error reading file: " + container_read_error(path, exc))
            return 2
        if len(header) < length:
            log(f"Info: File is too small to be {label}.")
            return 2
        matched = header[offset:] == signature and (label != "an AVI" or avi_type == b"AVI ")
        log(f"Info: File is {'' if matched else 'not '}{label}.")
        return 1 if matched else 2
    if kind == FILE_SIZE:
        size = file_size(path) if folder_size is None else folder_size
        if size is None:
            reason = "Error getting size: File does not exist"
            log("Error: " + reason)
            raise ValueError(reason)
        lower = model.get("lower", 0) * 1_000_000
        upper = model.get("upper", 0) * 1_000_000
        def display(value):
            amount = float(value)
            for unit in ("B", "KB", "MB", "GB", "TB"):
                if abs(amount) < 1000 or unit == "TB":
                    return f"{amount:.2f} {unit}"
                amount /= 1000
        measured = display(size)
        log("Info: File Size: " + measured)
        log("Info: Lower Bound: " + display(lower))
        log("Info: Upper Bound: " + display(upper) if upper > 0 else "Info: Upper Bound is not set")
        if size < lower:
            log(f"Info: Size {measured} is smaller than {display(lower)}")
            return 2
        if upper > 0 and size > upper:
            log(f"Info: Size {measured} is larger than {display(upper)}")
            return 2
        log("Info: Size is within bounds")
        return 1
    if kind == SIZE_WITHIN:
        size_key = "folder.original.size" if folder_size is not None else "file.original.size"
        if variables is None:
            original = Path(original_path).stat().st_size if original_path else 0
        else:
            original = variables.get(size_key)
        if type(original) is not int or original <= 0:
            log("Error: Original file does not exists, cannot check size")
            raise ValueError("Original file does not exists, cannot check size")
        current = path.stat().st_size if folder_size is None else folder_size
        from native_variables import format_value
        def size_text(value):
            return format_value(str(value), "size")
        log("Info: Original Size: " + size_text(original))
        log("Info: Current Size: " + size_text(current))
        delta = abs(current - original)
        threshold = model["value"].get("Value",0)
        if model["value"].get("Percentage",False):
            percent = delta / original * 100
            within = percent <= threshold
            difference = f"{percent:.1f}%"
            allowed = f"{threshold}%"
        else:
            # The shipped node multiplies two Int32 operands before widening to Int64.
            threshold_bytes = (threshold * 1_000_000 + 2**31) % 2**32 - 2**31
            within = delta <= threshold_bytes
            difference = size_text(delta)
            spacing = " " if within else "  "
            allowed = f"{size_text(threshold_bytes)}{spacing}({threshold} MB)"
        relation = "within" if within else "exceeds"
        log(f"Info: Size difference {difference} {relation} allowed {allowed} of the original size")
        return 1 if within else 2
    if kind == COMPARE_SIZE:
        return compare_file_sizes(file_size(original_path), file_size(path),
                                  variables if variables is not None else {}, log)
    if kind == HAS_AUDIO:
        return video_has_audio(path, model, variables, log)
    if kind in VIDEO_PROPERTY_NODES:
        return video_property(kind, path, variables if variables is not None else {}, log)
    if kind == HAS_CODEC:
        return video_has_codec(path, model, variables if variables is not None else {}, log)
    if kind in MEASUREMENT_NODES:
        return video_measurement(kind, model, path, variables, log)
    if kind == INTERLACED:
        return video_is_interlaced(model, path, variables if variables is not None else {}, log)
    probe_limits = video_probe_limits(model) if kind == VIDEO_FILE else None
    try:
        info = media_info(path, variables=variables, probe_limits=probe_limits, log=log)
    except VideoReadError as error:
        log("Error: " + str(error))
        if kind == READ_INFO:
            return 2
        raise NativeMediaFailure(str(error)) from error
    if not info:
        reason = "No video streams detected."
        if kind == READ_INFO:
            log("Info: " + reason)
            return 2
        log("Error: " + reason)
        raise NativeMediaFailure(reason)
    if variables is not None:
        if kind == VIDEO_FILE:
            variables[VIDEO_PROBE_LIMITS] = probe_limits
        store_video_info(variables, info)
    return 1
