"""Extract a selected audio stream using the native Video Extract Audio settings."""
import child_process
import json
import math
import re
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

import library_inputs
import native_files
from media_ops import INPUT_OPTIONS
from native_builder import audio_source_layout, start
from native_optimize import encoder_executable
from native_variables import expand

KIND = "video.extract_audio"


def supports(model):
    strings = ("title", "language", "codec", "output_file", "output_codec")
    channels = model.get("channels", 0)
    return (set(model) <= {*strings, "channels", "not_matching", "output_bitrate", "set_working_file"}
            and all(model.get(k) is None or isinstance(model[k], str) for k in strings)
            and type(channels) in (int, float) and math.isfinite(channels)
            and all(type(model.get(k, False)) is bool for k in ("not_matching", "set_working_file"))
            and type(model.get("output_bitrate", 0)) is int)


def match_tracks(model, streams):
    patterns = [model.get(k) for k in ("title", "language", "codec")]
    if not streams or not any(patterns):
        return [True] * len(streams)
    from native_convert import image_helper
    rows = [[track.get(k) for k in ("title", "lang", "codec")] for track in streams]
    dotnet, helper = image_helper()
    result = child_process.run([dotnet, str(helper), "audio-track-match"], capture_output=True,
                            text=True, input=json.dumps([patterns, *rows]), timeout=30)
    if result.returncode:
        raise ValueError("Audio track matcher failed: " + result.stderr[:500])
    return json.loads(result.stdout)


def output_name(original, configured, codec, variables):
    if configured:
        target = expand(configured, variables)
    else:
        # Path.GetExtension treats a leading dot as an extension and a trailing dot as empty.
        name = str(original)
        dot = name.rfind(".")
        target = name[:dot] if name.rfind("/") < dot < len(name) - 1 else name
    if not re.search(r"\.[a-zA-Z0-9]{3,6}$", target):
        target += "." + codec
    return target


def extract(model, path, original_name, variables, log):
    ffmpeg = encoder_executable(variables)
    streams = start(path, original_name)["audio_order"]
    channels = model.get("channels", 0)
    for index, (track, selected) in enumerate(zip(streams, match_tracks(model, streams), strict=True)):
        selected = selected and (channels <= 0 or abs(audio_source_layout(track) - channels) <= 0.05)
        if (not any(model.get(k) for k in ("title", "language", "codec")) and channels <= 0
                or selected != model.get("not_matching", False)):
            break
    else:
        log("Warning: Unable to find matching audio track to extract")
        return None

    codec = model.get("output_codec") or "mp3"
    if not codec.strip():
        codec = "mp3"
    target = output_name(original_name, model.get("output_file"), codec, variables)
    try:
        root, parts = native_files.sidecar_destination(Path(path).parent, target)
        with library_inputs.parent_directory(root, parts[:-1]) as parent:
            with TemporaryDirectory(dir=Path(path).parent) as temp:
                output = Path(temp) / parts[-1]
                args = [ffmpeg, "-nostdin", "-v", "error", *INPUT_OPTIONS, "-i", str(path),
                        "-map", f"0:a:{index}", "-c:a:0", codec]
                if model.get("output_bitrate"):
                    args.extend(["-b:a:0", f"{model['output_bitrate']}k"])
                result = child_process.run([*args, str(output)], capture_output=True)
                if result.returncode:
                    log("Error: FFMPEG process failed to extract audio track")
                    return None
                native_files.publish_sidecar(output, parent, parts[-1])
    except (OSError, ValueError) as error:
        log("Error: Failed extracted audio track: " + str(error))
        return None
    variables["ExtractedAudioFile"] = target
    return target
