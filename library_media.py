"""Media conditions evaluated against the opened library input."""

import os
import struct
import sys
import time
from pathlib import Path
from threading import Lock
from typing import NamedTuple


CODECS = ("video_codecs", "audio_codecs", "image_codecs")
LIMITS = {
    "video_duration": ("video_min_duration", "video_max_duration"),
    "audio_duration": ("audio_min_duration", "audio_max_duration"),
    "image_width": ("image_min_width", "image_max_width"),
    "image_height": ("image_min_height", "image_max_height"),
}
WIRE = {
    "VideoCodecs": "video_codecs", "VideoResolutions": "video_resolutions",
    "VideoMinDuration": "video_min_duration", "VideoMaxDuration": "video_max_duration",
    "SkipAlreadyProcessed": "skip_already_processed", "AudioCodecs": "audio_codecs",
    "AudioMinDuration": "audio_min_duration", "AudioMaxDuration": "audio_max_duration",
    "ImageCodecs": "image_codecs", "ImageMinWidth": "image_min_width", "ImageMaxWidth": "image_max_width",
    "ImageMinHeight": "image_min_height", "ImageMaxHeight": "image_max_height",
}
IMAGE_CODEC = {"mjpeg": "JPEG", "tiff": "TIFF", "webp": "WEBP",
               "bmp": "BMP", "gif": "GIF", "png": "PNG"}
ISO_IMAGE_BRANDS = {
    b"avif": "AVIF", b"mif1": "AVIF", b"miaf": "AVIF",
    b"heic": "HEIC", b"heix": "HEIC", b"hevc": "HEIC", b"hevx": "HEIC",
}
ISO_IMAGE_PROBE_FORMATS = {"mov", "heif", "heic", "avif"}
VIDEO_CONTAINER_FORMATS = {
    ".mp4": ("mov",), ".m4v": ("mov",), ".mov": ("mov",), ".qt": ("mov",), ".3gp": ("mov",),
    ".mkv": ("matroska",), ".webm": ("matroska",), ".avi": ("avi",),
    ".mpeg": ("mpeg", "mpegvideo"), ".mpg": ("mpeg", "mpegvideo"), ".mpv": ("mpeg", "mpegvideo"),
    ".wmv": ("asf",), ".flv": ("flv",), ".ogv": ("ogg",),
}
TRANSPORT_PACKETS = {".ts": (188, 0), ".m2ts": (192, 4)}
TRANSPORT_CLOCK_PACKETS = 2_000
MPEG_PROGRAM_SUFFIXES = {".mpeg", ".mpg", ".mpv"}
MPEG_FRAME_RATES = (0, 23.976, 24, 25, 29.97, 30, 50, 59.94, 60)
VIDEO_PROBE_SUFFIXES = (".avi", ".mpeg", ".mpg", ".mpv")
AVI_CODECS = {
    "h264": "h264", "avc1": "h264", "avc": "h264", "hev1": "hevc", "hvc1": "hevc",
    "hevc": "hevc", "h265": "hevc", "dvhe": "hevc", "dvh1": "hevc", "av1": "av1",
    "vp8": "vp8", "vp9": "vp9", "apch": "prores", "prores": "prores",
    "mpeg4": "mpeg4", "mp4v": "mpeg4", "divx": "mpeg4", "xvid": "mpeg4", "dx50": "mpeg4",
    "div4": "mpeg4", "div5": "mpeg4", "div6": "mpeg4",
    "mpeg1": "mpeg1", "mpeg2": "mpeg2", "mpeg1video": "mpeg1", "mpeg2video": "mpeg2",
    "vc1": "vc1", "wvc1": "vc1", "wmv3": "wmv3", "h263": "h263", "s263": "h263",
    "msmpeg4v3": "msmpeg4v3", "mp43": "msmpeg4v3", "div3": "msmpeg4v3",
    "flv1": "flv1", "vp6f": "vp6f", "theora": "theora", "ffv1": "ffv1", "ffvh": "ffv1",
    "dvvideo": "dvvideo",
}
MPEG_CODEC_LABELS = {"mpeg1video": "mpeg1", "mpeg2video": "mpeg2"}
PROCESSED_MARKER_SUFFIXES = {".mp4", ".m4v", ".mov", ".mkv", ".webm"}
PROCESSED_MARKER_BYTES = 5 * 1024 * 1024
# The scanner probes these fields when deciding admission.
OPTIONS = {
    "video": ("video_codecs", "video_resolutions", "skip_already_processed", *LIMITS["video_duration"]),
    "audio": ("audio_codecs", *LIMITS["audio_duration"]),
    "image": ("image_codecs", *LIMITS["image_width"], *LIMITS["image_height"]),
}
AUDIO_CODEC_NAMES = {"mp3": ("mpeg1 layer iii", "mpeg layer iii"), "aac": ("m4a",), "alac": ("m4a",),
                     "wmav1": ("wma",), "wmav2": ("wma",), "wmapro": ("wma",), "wmalossless": ("wma",)}
MEDIA_CACHE_SECONDS = 24 * 3600
_admission_cache = {}
_admission_cache_lock = Lock()
_prune_after = 0


class VideoFacts(NamedTuple):
    codec: str
    resolution: int
    duration_seconds: float
    width: int | None
    height: int | None
    already_processed: bool


class AudioFacts(NamedTuple):
    codec: str
    duration_seconds: float | None


class ImageFacts(NamedTuple):
    codec: str
    width: int
    height: int


def clear_admission_cache():
    global _prune_after
    with _admission_cache_lock:
        _admission_cache.clear()
        _prune_after = 0


def cached_facts(key):
    global _prune_after
    now = time.time()
    with _admission_cache_lock:
        if now >= _prune_after:
            for expired in [old for old, (expires, _) in _admission_cache.items() if expires <= now]:
                del _admission_cache[expired]
            _prune_after = now + 3600
        expires, facts = _admission_cache.get(key, (0, None))
        if expires > now:
            return facts
        _admission_cache.pop(key, None)


def default_for(field):
    if field == "skip_already_processed":
        return False
    if field in CODECS or field == "video_resolutions":
        return []
    return 0


def settings(obj, previous):
    options = {field: obj.get(field, previous.get(field, default_for(field))) for field in WIRE.values()}
    for field in CODECS:
        values = [] if options[field] is None else options[field]
        if not isinstance(values, list) or any(not isinstance(value, str) or not value.strip() for value in values):
            raise ValueError(f"Expected a list of codec names for {field}")
        options[field] = list(dict.fromkeys(value.strip() for value in values))
    values = [] if options["video_resolutions"] is None else options["video_resolutions"]
    if not isinstance(values, list) or any(type(value) is not int or not 0 <= value <= 5 for value in values):
        raise ValueError("Expected a list of valid video resolutions")
    options["video_resolutions"] = list(dict.fromkeys(values))
    if type(options["skip_already_processed"]) is not bool:
        raise ValueError("Expected a boolean for Skip Already Processed")
    for lower, upper in LIMITS.values():
        low, high = options[lower], options[upper]
        if any(type(value) is not int or not 0 <= value < 2**31 for value in (low, high)) or (high and low > high):
            raise ValueError("Invalid media detection range")
    return options


def measured(fd, path=None, *, video_admission_suffix=None, transport_probe=None):
    from reporting import _probe

    options = {"video_admission_suffix": video_admission_suffix} if video_admission_suffix else {}
    if transport_probe is not None:
        options["transport_probe"] = transport_probe
    if path is not None:
        return _probe(path, **options)
    descriptor_directory = "/proc/self/fd" if sys.platform.startswith("linux") else "/dev/fd"
    try:
        return _probe(Path(descriptor_directory) / str(fd), pass_fds=(fd,), **options)
    finally:
        os.lseek(fd, 0, os.SEEK_SET)


def within(value, options, name):
    low, high = (options.get(field, 0) for field in LIMITS[name])
    return (not low and not high) or (value is not None and value >= low and (not high or value <= high))


def audio_codec_allowed(codec, options):
    allowed = {name.casefold() for name in options.get("audio_codecs", ())}
    names = {codec, *AUDIO_CODEC_NAMES.get(codec, ()), *(["pcm", "wav"] if codec.startswith("pcm_") else [])}
    return not allowed or not allowed.isdisjoint(names)


def codec_allowed(codec, options, field):
    allowed = options.get(field, [])
    return not allowed or codec in allowed


def file_header(fd, size, *, offset=0):
    position = os.lseek(fd, 0, os.SEEK_CUR)
    try:
        os.lseek(fd, offset, os.SEEK_SET)
        return os.read(fd, size)
    finally:
        os.lseek(fd, position, os.SEEK_SET)


def iso_image_facts(header):
    if header[4:8] != b"ftyp":
        return None
    codec = ISO_IMAGE_BRANDS.get(header[8:12])
    if codec is None:
        return None

    # Only complete image extents in the scanner's first 64 KiB qualify.
    extent = header.find(b"ispe", 4)
    while extent != -1:
        start = extent - 4
        size = struct.unpack_from(">i", header, start)[0]
        if size >= 20 and start + size <= len(header):
            width, height = struct.unpack_from(">ii", header, extent + 8)
            return ImageFacts(codec, width, height) if width > 0 and height > 0 else None
        extent = header.find(b"ispe", extent + 1)
    return None


def primary_video(info):
    return next((stream for stream in info.get("streams", ()) if stream["kind"] == "video"
                 and not stream.get("attached_picture")), {})


def has_processed_marker(fd, suffix):
    if suffix not in PROCESSED_MARKER_SUFFIXES:
        return False
    try:
        return b"noctiflux" in file_header(fd, PROCESSED_MARKER_BYTES).lower()
    except OSError:
        return False


def transport_clock(sample, packet_size, sync_offset, *, reverse=False):
    packets = range(0, len(sample) - packet_size + 1, packet_size)
    for packet in reversed(packets) if reverse else packets:
        sync = packet + sync_offset
        if (sample[sync] == 0x47 and sample[sync + 3] & 0x20
                and sample[sync + 4] > 6 and sample[sync + 5] & 0x10):
            return int.from_bytes(sample[sync + 6:sync + 11], "big") >> 7
    return None


def single_precision(value):
    return struct.unpack("<f", struct.pack("<f", value))[0]


def transport_duration(fd, packet_size, sync_offset):
    length = os.fstat(fd).st_size
    size = min(TRANSPORT_CLOCK_PACKETS, length // packet_size) * packet_size
    first = transport_clock(file_header(fd, size), packet_size, sync_offset)
    last = transport_clock(file_header(fd, size, offset=length - size), packet_size, sync_offset, reverse=True)
    if first is None or last is None:
        return 0
    milliseconds = single_precision(single_precision(last - first) / 90)
    return int(milliseconds * 10_000) / 10_000_000


def mpeg_duration(fd):
    sample = file_header(fd, 4 * 1024 * 1024)
    # Each start code needs room for the rest of the sequence header.
    limit = max(0, len(sample) - 5)
    index = sample.rfind(b"\x00\x00\x01\xb3", 0, limit)
    while index >= 0:
        rate_code = sample[index + 7] & 15
        if 0 < rate_code < len(MPEG_FRAME_RATES):
            frames = sample.count(b"\x00\x00\x01\x00", 0, limit)
            seconds = frames / MPEG_FRAME_RATES[rate_code]
            if 1 <= seconds <= 36_000:
                return int(seconds * 10_000_000) / 10_000_000
            break
        index = sample.rfind(b"\x00\x00\x01\xb3", 0, index)
    estimate = os.fstat(fd).st_size / 625_000
    return int(estimate * 10_000_000) / 10_000_000 if 1 <= estimate <= 36_000 else 0


def video_facts(fd, suffix, info, *, path=None, transport_probe=None):
    from agents import video_resolution

    reported_format = info.get("format")
    formats = reported_format.split(",") if reported_format else ()
    duration = info.get("duration_seconds") or 0
    if suffix in TRANSPORT_PACKETS:
        size, offset = TRANSPORT_PACKETS[suffix]
        header = file_header(fd, size)
        if len(header) < size or suffix == ".m2ts" and header[offset] != 0x47:
            info = None
        elif header[offset] != 0x47 or "mpegts" not in formats:
            # The transport reader admitted the file as a packet stream with no known video.
            info = {}
        if info is not None:
            duration = transport_duration(fd, size, offset)
        if suffix == ".ts" and transport_probe:
            native_video = primary_video(info or {})
            if (not native_video.get("codec") or (native_video.get("width") or 0) < 2
                    or (native_video.get("height") or 0) < 2):
                fallback = measured(fd, path, transport_probe=transport_probe)
                fallback_video = primary_video(fallback)
                codec = fallback_video.get("codec")
                dimensions = (fallback_video.get("width"), fallback_video.get("height"))
                if isinstance(codec, str) and codec.strip() and all(type(n) is int and 0 < n < 2**31 for n in dimensions):
                    info = fallback
                    duration = fallback_video.get("duration_seconds") or fallback.get("duration_seconds") or 0
        if info is None:
            return None
    elif (info.get("status") != "measured"
          or formats and not any(kind in formats for kind in VIDEO_CONTAINER_FORMATS.get(suffix, formats))):
        # A failed container-specific scan leaves the extension decision in force.
        return None
    elif suffix in MPEG_PROGRAM_SUFFIXES:
        duration = mpeg_duration(fd)

    video = primary_video(info)
    codec = video.get("codec") or ""
    if suffix == ".avi":
        codec = AVI_CODECS.get((video.get("codec_tag_string") or "").strip().lower(), "")
    elif suffix == ".webm" and codec not in ("vp8", "vp9", "av1"):
        codec = ""
    else:
        codec = MPEG_CODEC_LABELS.get(codec, codec)
    width, height = video.get("width"), video.get("height")
    resolution = video_resolution(width, height) if width and height else 0
    return VideoFacts(codec, resolution, duration, width, height, has_processed_marker(fd, suffix))


def webp_dimensions(header):
    if len(header) < 32 or header[:4] != b"RIFF" or header[8:12] != b"WEBP":
        return None
    limit = min(len(header), 8 + struct.unpack_from("<i", header, 4)[0])
    offset = 12
    while offset + 8 <= limit:
        kind, size = struct.unpack_from("<4si", header, offset)
        start = offset + 8
        if kind == b"VP8 " and start + 10 <= limit:
            width, height = struct.unpack_from("<HH", header, start + 6)
            return width & 0x3fff, height & 0x3fff
        if kind == b"VP8L" and start + 5 <= limit:
            # A one-byte signature comes before the packed dimensions.
            first, second, third, fourth = header[start + 1:start + 5]
            width = 1 + (first | (second & 63) << 8)
            height = 1 + (second >> 6 | third << 2 | (fourth & 15) << 10)
            return width, height
        if kind == b"VP8X" and start + 10 <= limit:
            return (1 + int.from_bytes(header[start + 4:start + 7], "little"),
                    1 + int.from_bytes(header[start + 7:start + 10], "little"))
        if size < 0:
            break
        offset = start + size + (size & 1)
    return 0, 0


def image_facts(fd, info):
    formats = (info.get("format") or "").split(",")
    if info.get("status") != "measured" or ISO_IMAGE_PROBE_FORMATS.intersection(formats):
        # An unclassified image keeps the extension admission decision.
        return iso_image_facts(file_header(fd, 64 * 1024))
    if "ico" in formats:
        # An ICO may expose a BMP or PNG stream without being a recognized raster format.
        return None
    video = primary_video(info)
    codec = IMAGE_CODEC.get(video.get("codec"))
    if codec is not None:
        dimensions = video.get("width") or 0, video.get("height") or 0
        if codec == "PNG":
            header = file_header(fd, 25)
            if len(header) == 25 and header.startswith(b"\x89PNG"):
                dimensions = struct.unpack_from(">ii", header, 16)
        elif codec == "WEBP":
            dimensions = webp_dimensions(file_header(fd, 64 * 1024)) or dimensions
        return ImageFacts(codec, *dimensions)


def audio_facts(info):
    audio = next((stream for stream in info.get("streams", ()) if stream["kind"] == "audio"), None)
    if info.get("status") != "measured" or audio is None:
        return None
    return AudioFacts((audio.get("codec") or "").casefold(), info.get("duration_seconds"))


def inspect_media(fd, suffix, mode, *, path=None, info=None, transport_probe=None, cache_key=None):
    """Read what the filters need. A cache key names the exact version of the file."""
    if mode not in OPTIONS:
        return None
    facts = cached_facts(cache_key) if cache_key is not None else None
    if facts is None:
        if info is None:
            if mode == "video" and suffix in VIDEO_PROBE_SUFFIXES:
                info = measured(fd, path, video_admission_suffix=suffix)
            else:
                info = measured(fd) if path is None else measured(fd, path)
        if mode == "video":
            facts = video_facts(fd, suffix, info, path=path, transport_probe=transport_probe)
        else:
            facts = audio_facts(info) if mode == "audio" else image_facts(fd, info)
        if cache_key is not None and facts is not None:
            with _admission_cache_lock:
                _admission_cache[cache_key] = (time.time() + MEDIA_CACHE_SECONDS, facts)

    return facts


def filtered(mode, options):
    return any(options.get(field) for field in OPTIONS[mode])


def matches(facts, mode, options):
    if mode == "video" and isinstance(facts, VideoFacts):
        resolution = facts.resolution
        return (codec_allowed(facts.codec, options, "video_codecs")
                and (not resolution or not options.get("video_resolutions") or resolution in options["video_resolutions"])
                and within(facts.duration_seconds / 60, options, "video_duration")
                and not (facts.already_processed and options.get("skip_already_processed")))
    if mode == "audio" and isinstance(facts, AudioFacts):
        return (audio_codec_allowed(facts.codec, options)
                and (facts.duration_seconds is None or within(facts.duration_seconds / 60, options, "audio_duration")))
    if mode == "image" and isinstance(facts, ImageFacts):
        return (codec_allowed(facts.codec, options, "image_codecs")
                and (not facts.width or within(facts.width, options, "image_width"))
                and (not facts.height or within(facts.height, options, "image_height")))
    return True


def allows(fd, filename, mode, options, *, path=None, info=None, transport_probe=None, cache_key=None):
    suffix = Path(filename).suffix.lower()
    if mode not in OPTIONS or (
        cache_key is None and not filtered(mode, options)
        and not (mode == "video" and suffix == ".ts" and transport_probe)
    ):
        return True
    facts = inspect_media(fd, suffix, mode, path=path, info=info, transport_probe=transport_probe, cache_key=cache_key)
    return matches(facts, mode, options)


def discovered_media(facts, mode):
    if mode == "video" and isinstance(facts, VideoFacts):
        from native_media import VideoTimeSpan

        video = {"Width": facts.width or 0, "Height": facts.height or 0,
                 "AlreadyProcessed": facts.already_processed, "Duration": VideoTimeSpan(facts.duration_seconds)}
        if facts.codec:
            video["Codec"] = facts.codec
        if facts.resolution:
            video["Resolution"] = facts.resolution
        return {"status": "measured", "duration_seconds": facts.duration_seconds,
                "streams": [{"kind": "video", "codec": facts.codec, "width": facts.width, "height": facts.height}],
                "media_file_info": {"Type": 1, "Video": video}}
    if mode == "image" and isinstance(facts, ImageFacts):
        return {"status": "measured", "streams": [],
                "media_file_info": {"Type": 3, "Image": {"Width": facts.width, "Height": facts.height,
                                                        "Codec": facts.codec}}}
