"""Local FFmpeg video encoder selection and encoding options."""

from functools import lru_cache
import shutil
import subprocess
import sys

from native_convert import encoder


VIDEO_CODECS = {
    "h264": "libx264", "hevc": "libx265", "h265": "libx265", "av1": "libaom-av1",
    "vp8": "libvpx", "vp9": "libvpx-vp9", "copy": "copy",
}
DEVICES = {
    "NVIDIA (NVENC)": "nvenc",
    "Intel QSV": "qsv",
    "AMD (AMF)": "amf",
    "VAAPI": "vaapi",
    "Apple VideoToolbox": "videotoolbox",
    "Vulkan": "vulkan",
}
QUALITY_FLAGS = {
    "videotoolbox": ("-q:v", 90, 70),
    "nvenc": ("-cq", 35, 30),
    "qsv": ("-q", 51, 33),
    "vaapi": ("-qp", 51, 33),
    "amf": ("-quality", 51, 33),
    "vulkan": ("-q", 51, 33),
}
CPU_NAMES = ("Automatic", "CPU")
SOFTWARE_PRESETS = {"libx264", "libx265", "libaom-av1", "libvpx", "libvpx-vp9"}


def device_choice(value):
    key = str(value or "").lower()
    for option, suffix in DEVICES.items():
        if any(part in key for part in (suffix, option.split()[0].lower())):
            return option
    if key in ("cpu", "software", "cpu / software"):
        return "CPU"
    return "Automatic" if key in ("", "automatic", "auto") else str(value)


def resolve_encoder(codec, selection):
    codec = {"avc": "h264", "h.264": "h264", "h.265": "hevc", "x265": "hevc"}.get(codec, codec)
    if codec not in VIDEO_CODECS:
        raise ValueError(f"Unsupported local video codec {codec}.")
    if codec == "copy":
        return "copy", None
    choice = device_choice(selection)
    if choice in CPU_NAMES:
        return VIDEO_CODECS[codec], None
    if choice not in DEVICES:
        raise ValueError(f"Unknown local video encoder {choice}.")
    device = DEVICES[choice]
    return f"{'hevc' if codec == 'h265' else codec}_{device}", device


def available_encoders(codec):
    choices = list(CPU_NAMES)
    if codec == "copy":
        return ("Automatic",)
    for choice, device in DEVICES.items():
        if (device == "videotoolbox" and sys.platform != "darwin") or (device == "vaapi" and not sys.platform.startswith("linux")):
            continue
        try:
            name, _ = resolve_encoder(codec, choice)
            program = encoder(name)
        except (OSError, ValueError, subprocess.SubprocessError):
            continue
        if can_encode(program, name, device):
            choices.append(choice)
    return tuple(choices)


@lru_cache(maxsize=48)
def can_encode(program, name, device):
    args = [program, "-nostdin", "-hide_banner", "-v", "error", *input_options(device),
            "-f", "lavfi", "-i", "color=s=128x128:r=1", "-frames:v", "1", "-an",
            "-c:v", name, "-b:v", "250k"]
    filters = output_filters(device)
    if filters:
        args.extend(("-vf", ",".join(filters)))
    try:
        result = subprocess.run([*args, "-f", "null", "-"], stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=4)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def input_options(device):
    if device == "vaapi":
        return ["-vaapi_device", "/dev/dri/renderD128"]
    if device == "vulkan":
        return ["-init_hw_device", "vulkan=hellfiles", "-filter_hw_device", "hellfiles"]
    return []


def output_filters(device):
    return ["format=nv12", "hwupload"] if device in ("vaapi", "vulkan") else []


def executable(name):
    if name == "copy":
        return shutil.which("ffmpeg") or "ffmpeg"
    return encoder(name)


def quality_options(device, rating):
    flag, start, span = QUALITY_FLAGS.get(device, ("-crf", 51, 33))
    rating = min(9, max(1, rating))
    return [flag, str(start - round((rating-1)*span/8))]


def rate_options(name, device, profile):
    method = profile.get("EncodingMethod", "Optimized")
    args = []
    if method == "Bitrate" or method == 1:
        bitrate = int(profile.get("Bitrate", 5000))
        if bitrate > 0:
            args.extend(["-b:v", f"{bitrate}k"])
    else:
        quality = int(profile.get("Quality", 7))
        if quality > 0:
            args.extend(quality_options(device, quality))
    if name in SOFTWARE_PRESETS:
        args.extend(["-preset", "fast"])
    return args
