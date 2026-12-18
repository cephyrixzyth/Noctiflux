"""Convert a desktop video formula using the local FFmpeg tools."""
import json
import math
from functools import partial
from pathlib import Path

from local_formulas import (
    MEDIA_CROP, MEDIA_JOB, ConversionCancelled, animated_gif, run_media, run_media_encode,
    save_conversion, video_metadata, video_output_path,
)
import desktop_media_extras
from desktop_video_encoder import executable, input_options, output_filters, rate_options, resolve_encoder
from desktop_video_tracks import ALL_SUBTITLE_TYPES, metadata_args, subtitle_matches_types
from media_subtitle_codecs import subtitle_output_codec

AUDIO_CODECS = {"mp3":"libmp3lame", "lame":"libmp3lame", "libmp3lame":"libmp3lame",
                "aac":"aac", "ac3":"ac3", "eac3":"eac3", "dts":"dca", "flac":"flac",
                "opus":"libopus", "ogg":"libvorbis", "vorbis":"libvorbis", "wav":"pcm_s16le",
                "pcm":"pcm_s16le", "copy":"copy"}
WEBM_VIDEO_CODECS = ("vp8", "vp9", "av1")
WEBM_AUDIO_ENCODERS = {"opus", "libopus", "vorbis", "libvorbis"}
OPUS_SAMPLE_RATES = {8_000, 12_000, 16_000, 24_000, 48_000}
CONTAINERS = {"MKV": "mkv", "MP4": "mp4", "MOV": "mov", "WebM": "webm", "Animated GIF": "gif"}
HEIGHTS = {"Automatic":0, "Sd":480, "Hd720p":720, "FullHd1080p":1080, "Qhd1440p":1440, "Uhd4k":2160}


def profile_for(data):
    settings = data.get("Video") or {}
    if not isinstance(settings,dict):
        raise ValueError("Choose a formula with video settings")
    profiles = settings.get("Profiles") or [{}]
    if not isinstance(profiles,list) or not isinstance(profiles[0],dict):
        raise ValueError("Choose a formula with a video profile")
    return profiles[0]


def audio_selection(streams, settings):
    if settings.get("CopyAudio"):
        return [(i,None) for i in range(len(streams))]
    profiles = settings.get("Profiles") or []
    if not isinstance(profiles,list) or any(not isinstance(p,dict) for p in profiles):
        raise ValueError("Choose a formula with valid audio profiles")
    if not profiles:
        return [(0,None)] if streams else []
    selected = []
    for profile in profiles:
        wanted = [lang.lower() for lang in profile.get("Languages") or []]
        for index, stream in enumerate(streams):
            language = stream.get("tags",{}).get("language","").lower()
            if not wanted or not wanted[0] or "*" in wanted or language in wanted:
                selected.append((index,profile))
                break
    return selected or [(i,None) for i in range(len(streams))]


def webm_audio_codec(codec, stream, allow_conversion):
    effective = stream.get("codec_name", "") if codec == "copy" else codec
    if effective in WEBM_AUDIO_ENCODERS:
        return codec
    if allow_conversion:
        return "libopus"
    raise ValueError("WebM supports Opus and Vorbis audio. Choose a compatible profile or allow conversion to Opus.")


def audio_args(streams, settings, container=None, *, allow_webm_audio_conversion=False):
    args = []
    for output,(index,profile) in enumerate(audio_selection(streams,settings)):
        requested = str(profile.get("Codec") or "aac") if profile else "copy"
        original = AUDIO_CODECS.get(requested.strip().lower(), requested)
        stream = streams[index]
        codec = webm_audio_codec(original, stream, allow_webm_audio_conversion) if container == "webm" else original
        args.extend(["-map", f"0:a:{index}", f"-c:a:{output}", codec])
        if profile and original != "copy":
            if codec == "dca":
                args.extend([f"-strict:a:{output}", "-2"])
            layout = float(profile.get("ChannelLayout") or 0)
            if not math.isfinite(layout) or layout < 0:
                raise ValueError("Choose a finite, nonnegative audio channel layout.")
            fractional = str(layout).partition(".")[2]
            extra = int(fractional) if fractional.isdecimal() else 0
            channels = max(1, math.trunc(layout) + extra) if layout >= 0.5 else 2
            if layout > 0.1:
                args.extend([f"-ac:a:{output}",str(channels)])
            bitrate = int(profile.get("BitratePerChannel") or 0)
            if bitrate > 0:
                args.extend([f"-b:a:{output}",f"{channels*bitrate}k"])
            rate = int(profile.get("SampleRate") or 0)
            if container == "webm" and codec == "libopus" and rate > 0 and rate not in OPUS_SAMPLE_RATES:
                if original == codec:
                    raise ValueError("Choose an Opus sample rate of 8, 12, 16, 24 or 48 kHz.")
                rate = 48_000
            if rate > 0:
                args.extend([f"-ar:a:{output}", str(rate)])
        args.extend(metadata_args(stream, settings, "a", output))
    return args


def subtitle_args(streams, settings, container):
    if settings.get("KeepLocalSubtitles") is False:
        return []
    languages = settings.get("WantedLanguages", settings.get("Languages")) or []
    if not isinstance(languages, list) or any(not isinstance(language, str) for language in languages):
        raise ValueError("Choose a formula with a list of subtitle languages.")
    wanted = {lang.casefold() for lang in languages}
    args = []
    output = 0
    destination = "mp4" if container == "mov" else container
    types = int(settings.get("LocalSubtitleTypes", ALL_SUBTITLE_TYPES))
    for index, stream in enumerate(streams):
        if wanted and stream.get("tags", {}).get("language", "").casefold() not in wanted:
            continue
        if types != ALL_SUBTITLE_TYPES and not subtitle_matches_types(stream, types):
            continue
        codec = subtitle_output_codec(stream.get("codec_name", ""), "", destination)
        if codec is None:
            continue
        args.extend(["-map", f"0:s:{index}", f"-c:s:{output}", codec])
        args.extend(metadata_args(stream, settings, "s", output))
        output += 1
    return args


def detect_crop(source, picture, duration, program):
    from native_builder import clustered_crop, scan_filter

    try:
        seconds = float(duration or 0)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(seconds) or seconds < 1 or not picture.get("width") or not picture.get("height"):
        return None
    track = dict(kind="video", picture=False, index=picture["index"], width=picture["width"],
                 height=picture["height"], duration=seconds)
    log, cancelled = MEDIA_JOB.get()
    try:
        found = clustered_crop({"path": source, "streams": [track]}, {},
                               scan=partial(scan_filter, ffmpeg=program, cancelled=cancelled), required_frames=8)
    except InterruptedError:
        raise ConversionCancelled() from None
    if not found:
        return None
    crop = track["crop"]
    width, height = map(int, crop.removeprefix("crop=").split(":")[:2])
    if log:
        log(f"Black bars detected, cropping to {crop.removeprefix('crop=')}", "Info")
    if on_crop := MEDIA_CROP.get():
        on_crop(width, height)
    return crop


def video(source, destination, data, pattern="", *, deliver_extras=True):
    source = Path(source).resolve(strict=True)
    container = (data.get("Container") or "mkv").lower()
    if container not in CONTAINERS.values():
        raise ValueError("Choose an MP4, MKV, MOV, WebM or Animated GIF container")
    profile = profile_for(data)
    if container == "gif":
        resolution = profile.get("ScaledResolution", "Automatic")
        if resolution not in HEIGHTS:
            raise ValueError("Unsupported GIF resolution")
        return animated_gif(source, destination, HEIGHTS[resolution],
                            float(profile.get("FrameRate") or 0), pattern)
    codec = str(profile.get("Codec") or "hevc").lower()
    video_encoder, device = resolve_encoder(codec, profile.get("Encoder"))
    info = json.loads(run_media(["ffprobe","-v","error","-show_streams","-show_format",
                                 "-show_chapters","-of","json",str(source)]).stdout)
    streams = info["streams"]
    source_format = info.get("format", {})
    picture = next((s for s in streams if s["codec_type"]=="video"),None)
    if not picture:
        raise ValueError("The selected file has no video stream")
    if container == "webm":
        effective = picture.get("codec_name", "") if codec == "copy" else codec
        if effective not in WEBM_VIDEO_CODECS:
            raise ValueError("WebM supports VP8, VP9 and AV1 video. Choose a compatible video codec.")
    program = executable(video_encoder)
    args = [program, "-nostdin", "-v", "error", *input_options(device), "-i", str(source),
            "-map", "0:v:0", "-c:v:0", video_encoder]
    if video_encoder != "copy":
        args.extend(rate_options(video_encoder, device, profile))
        rate = float(profile.get("FrameRate") or 0)
        if not math.isfinite(rate):
            raise ValueError("Choose a finite video frame rate")
        if rate > 0:
            args.extend(["-r", format(rate, "g")])
        resolution = profile.get("ScaledResolution", "Automatic")
        if resolution not in HEIGHTS:
            raise ValueError("Unsupported video resolution")
        height = HEIGHTS[resolution]
        crop = detect_crop(source, picture, source_format.get("duration"), program) if profile.get("CropBlackBars") else None
        filters = [crop] if crop else []
        if height:
            width = -2
            if crop is None:
                width = round(height * picture["width"] / picture["height"])
                width = (width + 1) // 2 * 2
            filters.append(f"scale={width}:{height}")
        filters.extend(output_filters(device))
        if filters:
            args.extend(["-filter:v:0", ",".join(filters)])
    # Flux indexes attachment codec options from zero, even after the primary video.
    for idx,attachment in enumerate(s for s in streams if s["codec_type"]=="attachment"):
        args.extend(["-map",f"0:{attachment['index']}",f"-c:v:{idx}","copy"])
        if container in ("mp4","mov"):
            args.extend([f"-disposition:v:{idx}","attached_pic"])
    audio = [stream for stream in streams if stream["codec_type"] == "audio"]
    args.extend(audio_args(audio, data.get("Audio") or {}, container,
                           allow_webm_audio_conversion=data.get("ConvertIncompatibleWebMAudio") is True))
    args.extend(subtitle_args([s for s in streams if s["codec_type"]=="subtitle"],data.get("Subtitle") or {},container))
    args.extend(["-map_metadata","0"])
    if info.get("chapters"):
        args.extend(["-map_chapters","0"])
    values = video_metadata(source, source_format, picture)
    target = video_output_path(Path(destination), pattern, values, "." + container)
    duration = source_format.get("duration")
    output = save_conversion(target, lambda stage: run_media_encode(
        [*args, str(stage)], duration, track_frames=True, preview_copy=video_encoder == "copy"))
    if deliver_extras:
        try:
            desktop_media_extras.generate(output, data.get("Extras"), duration, ffmpeg=program)
        except ConversionCancelled:
            raise
        except (OSError, ValueError, OverflowError) as exc:
            log, _ = MEDIA_JOB.get()
            if log:
                log(f"Could not save thumbnails: {exc}", "Warning")
    return output
