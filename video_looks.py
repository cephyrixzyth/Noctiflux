"""Encode steps that change how a video looks: color looks, smooth motion, film grain and a steady picture."""
from pathlib import Path
import re

import child_process

LOOK, MOTION = "build.color_look", "build.smooth_motion"
GRAIN, STEADY = "build.film_grain", "build.stabilize"
TYPES = {
    LOOK: ("FFmpeg Builder: Color Look", 1, 1, 6, "fas fa-palette"),
    MOTION: ("FFmpeg Builder: Smooth Motion", 1, 2, 6, "fas fa-running"),
    GRAIN: ("FFmpeg Builder: Film Grain", 1, 1, 6, "fas fa-braille"),
    STEADY: ("FFmpeg Builder: Stabilize", 1, 2, 6, "fas fa-hand-paper"),
}
FIELDS = {LOOK: ("look", "file", "strength"), MOTION: ("fps", "method"), GRAIN: ("strength", "colored"), STEADY: ("strength", "edges")}
LOOKS = {
    "black_and_white": "hue=s=0",
    "sepia": "colorchannelmixer=.393:.769:.189:0:.349:.686:.168:0:.272:.534:.131",
    "warm": "colorbalance=rs=.08:gs=.02:bs=-.08:rm=.06:bm=-.06:rh=.04:bh=-.04",
    "cool": "colorbalance=rs=-.08:bs=.08:rm=-.05:bm=.06:rh=-.03:bh=.04",
    "vintage": "curves=preset=vintage",
    "vivid": "eq=saturation=1.35:contrast=1.06",
    "faded": "eq=saturation=.75:contrast=.9:brightness=.03",
}
LOOK_FILES = frozenset((".cube", ".3dl", ".dat", ".m3d", ".csp"))
LARGEST_LOOK = 64 * 1024 * 1024
METHODS = {"motion": "mi_mode=mci:mc_mode=aobmc:me_mode=bidir:vsbmc=1", "blend": "mi_mode=blend"}


def validate(kind, model):
    strength = model.get("strength")
    if strength is not None and (type(strength) is not int or not 1 <= strength <= 100):
        raise ValueError("Strength must be between 1 and 100")
    if kind == LOOK and (model.get("look") not in (None, "", "file", *LOOKS) or not isinstance(model.get("file") or "", str)):
        raise ValueError("Unsupported color look")
    if kind == MOTION:
        fps = model.get("fps")
        if fps is not None and (type(fps) not in (int, float) or not 1 <= fps <= 240) or model.get("method") not in (None, "", *METHODS):
            raise ValueError("Smooth motion needs between 1 and 240 frames per second")
    if kind == GRAIN and type(model.get("colored", False)) is not bool:
        raise ValueError("Unsupported film grain settings")
    if kind == STEADY and model.get("edges") not in (None, "", "zoom", "black"):
        raise ValueError("Unsupported stabilize settings")


def quoted(path):
    """A path as a filter option: once escaped for the option, once more for the list of filters."""
    text = re.sub(r"([\\':])", r"\\\1", str(path).replace("\\", "/") if Path(path).drive else str(path))
    return re.sub(r"([\\'\[\],;])", r"\\\1", text)


def look_file(model, path, variables):
    import native_files
    from native_variables import expand

    filename = expand(model.get("file") or "", variables)
    if not filename:
        raise ValueError("Choose a look, or the file that describes one")
    file = Path(filename)
    if file.is_absolute() and any(file.is_relative_to(key) for key in native_files.mappings()):
        root, parts = native_files.mapping(filename)
        file = root.joinpath(*parts)
    elif not file.is_absolute():
        file = Path(path).parent / file
    if file.suffix.lower() not in LOOK_FILES:
        raise ValueError("A color look is a .cube, .3dl, .dat, .m3d or .csp file")
    if file.is_symlink() or not file.is_file():
        raise ValueError("The color look file is unavailable")
    if file.stat().st_size > LARGEST_LOOK:
        raise ValueError("The color look file is too large")
    return "lut3d=file=" + quoted(file)


def prepare(kind, model, plan, path, variables, log):
    video = next((track for track in plan["streams"] if track["kind"] == "video" and not track["picture"]), None)
    if video is None:
        raise ValueError("No video stream found")
    looks = video.setdefault("looks", {})
    dark = (video.get("hdr") or video.get("dolby_vision")) and not video.get("tone_map")
    if kind == LOOK:
        if dark:
            raise ValueError("Color looks are made for SDR. Put HDR to SDR before this step")
        chosen = model.get("look") or ("file" if model.get("file") else "black_and_white")
        value = look_file(model, path, variables) if chosen == "file" else LOOKS[chosen]
        strength = model.get("strength") or 100
        if strength < 100:
            value = (f"format=gbrp10le,split[look_a][look_b];[look_b]{value},format=gbrp10le[look_c];"
                     f"[look_c][look_a]blend=all_mode=normal:all_opacity={strength / 100:g}")
        looks["look"] = value
    elif kind == MOTION:
        target = float(model.get("fps") or 60)
        current = video.get("parsed_fps") or 0
        if current > 200:
            current /= 100
        if target <= current + .05:
            log(f"Info: The video has {current:g} frames per second already")
            return 2
        looks["motion"] = f"minterpolate=fps={target:g}:" + METHODS[model.get("method") or "motion"]
    elif kind == GRAIN:
        strength = max(1, round((model.get("strength") or 20) * .4))
        looks["grain"] = f"noise={'all' if model.get('colored') else 'c0'}s={strength}:{'all' if model.get('colored') else 'c0'}f=t+u"
    else:
        if dark:
            log("Info: An HDR video would lose its fine shades, so it is not stabilized")
            return 2
        looks["steady"] = (model.get("strength") or 30, model.get("edges") or "zoom")
    plan["dirty"] = True
    return 1


def early(track):
    """Filters that need the picture as it was filmed."""
    return [value] if (value := (track.get("looks") or {}).get("steady_filter")) else []


def late(track):
    """Filters for the finished picture, below the subtitles."""
    looks = track.get("looks") or {}
    return [looks[name] for name in ("motion", "look", "grain") if looks.get(name)]


def wanted(plan):
    return next((track for track in plan["streams"] if (track.get("looks") or {}).get("steady")), None)


def study(command, plan, track, folder, log, run):
    """Measure how the camera shakes. ``command`` reads the same part of the video as the encoder will."""
    available = child_process.run([command[0], "-v", "error", "-filters"], capture_output=True).stdout
    if b"vidstabdetect" not in available:
        raise ValueError("Stabilize needs an FFmpeg build with vid.stab on this worker")
    strength, edges = track["looks"]["steady"]
    notes = Path(folder) / "shake"
    before = [track["deinterlace"]] if track.get("deinterlace") else []
    shake = min(10, 3 + strength // 10)
    log("Info: Measuring how the camera shakes")
    result = run([*command, "-map", f"0:{track['index']}", "-vf", ",".join([*before, f"vidstabdetect=shakiness={shake}:accuracy=15:result={quoted(notes)}"]),
                  "-an", "-sn", "-dn", "-f", "null", "-"])
    if result.returncode or not notes.is_file():
        raise ValueError("The shake could not be measured: " + (result.stderr or b"").decode("utf-8", "replace").strip()[-500:])
    crop = "crop=black:optzoom=0" if edges == "black" else "optzoom=1"
    # Without tripod the camera still follows the action. Sharpen a little, because turning and moving softens the picture.
    track["looks"]["steady_filter"] = f"vidstabtransform=input={quoted(notes)}:smoothing={strength}:{crop},unsharp=5:5:.6:3:3:.3"
