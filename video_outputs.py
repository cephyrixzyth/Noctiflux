"""Blueprint elements that make something from a video and leave the video itself alone: a clip, a sheet of pictures, files for a
web page, smaller versions, a comparison with the original, and a technical check."""
from contextlib import ExitStack
import os
from pathlib import Path
import re
import shutil
import tempfile

import child_process
import fit_size
import media_ops
import native_files
import native_tmdb
from native_variables import expand

CLIP, SHEET, STREAM = "video.save_clip", "video.save_contact_sheet", "video.save_web_stream"
VERSIONS, COMPARISON, CHECK = "video.save_versions", "video.save_comparison", "video.quality_check"
TYPES = {
    CLIP: ("Save Clip or GIF", 1, 2, 2, "fas fa-film"),
    SHEET: ("Save Contact Sheet", 1, 2, 2, "fas fa-th"),
    STREAM: ("Save for Web Streaming", 1, 2, 2, "fas fa-globe"),
    VERSIONS: ("Save Smaller Versions", 1, 2, 2, "fas fa-clone"),
    COMPARISON: ("Save Picture Comparison", 1, 2, 2, "fas fa-columns"),
    CHECK: ("Broadcast Check", 1, 2, 3, "fas fa-clipboard-check"),
}
CLIPS = {"mp4": ".mp4", "webm": ".webm", "gif": ".gif", "webp": ".webp"}
PICTURES = {"jpg": ".jpg", "png": ".png", "webp": ".webp"}
CODECS = {"h264": ("libx264", 21), "hevc": ("libx265", 24), "av1": ("libsvtav1", 32)}
SETTINGS = {
    CLIP: {"start": str, "seconds": int, "format": tuple(CLIPS), "width": int, "frame_rate": int, "sound": bool},
    SHEET: {"columns": int, "rows": int, "width": int, "times": bool, "heading": bool, "format": tuple(PICTURES)},
    STREAM: {"heights": str, "segment_seconds": int},
    VERSIONS: {"heights": str, "codec": tuple(CODECS), "quality": int},
    COMPARISON: {"rows": int, "width": int, "format": tuple(PICTURES)},
    CHECK: {"loudness": (int, float), "loudness_range": (int, float), "true_peak": (int, float), "black_seconds": (int, float),
            "frozen_seconds": (int, float), "silent_seconds": (int, float)},
}
LIMITS = {"seconds": (1, 3600), "width": (0, 7680), "frame_rate": (0, 60), "columns": (1, 20), "rows": (1, 50), "segment_seconds": (1, 30), "quality": (0, 63),
          "loudness": (-70, 0), "loudness_range": (0, 20), "true_peak": (-20, 6), "black_seconds": (0, 3600), "frozen_seconds": (0, 3600), "silent_seconds": (0, 3600)}
SDR = ("zscale=transfer=linear:npl=100,format=gbrpf32le,zscale=primaries=bt709,tonemap=tonemap=hable:desat=0,"
       "zscale=transfer=bt709:matrix=bt709:range=tv")
SQUARE = "scale=trunc(iw*sar/2)*2:trunc(ih/2)*2,setsar=1"  # Some videos have pixels that are wider than high.
OURS = re.compile(r" - \d{3,4}p$| - clip(?: \d+)?$", re.IGNORECASE)


def supports(kind, model):
    allowed = {**SETTINGS[kind], **({} if kind == CHECK else {"destination_path": str, "replace_existing": bool})}
    for name, value in model.items():
        if name not in allowed:
            return False
        wanted = allowed[name]
        if value is None:
            continue
        if isinstance(wanted, tuple) and isinstance(wanted[0], str):
            if value not in ("", *wanted):
                return False
        elif isinstance(value, bool) is not (wanted is bool) or not isinstance(value, wanted):
            return False
        elif name in LIMITS and not LIMITS[name][0] <= value <= LIMITS[name][1]:
            return False
    return True


def moment(text, seconds):
    """Where to start: seconds, a time such as 1:30, or a share such as 25%."""
    text = str(text or "").strip()
    if share := re.fullmatch(r"(\d+(?:\.\d+)?)\s*%", text):
        return seconds * min(100, float(share[1])) / 100
    if not re.fullmatch(r"(?:(?:\d+:)?\d+:)?\d+(?:\.\d+)?", text or "0"):
        raise ValueError(f"{text} is not a time. Enter seconds, a time such as 1:30, or a share such as 25%")
    value = 0
    for part in (text or "0").split(":"):
        value = value * 60 + float(part)
    return value


def heights(text, video):
    """The wanted heights, largest first, without those that the video does not reach."""
    found = {int(value) for value in re.findall(r"\d+", text or "")}
    if any(not 100 <= value <= 4320 for value in found):
        raise ValueError("Heights are numbers of lines from 100 to 4320, such as 1080, 720, 480")
    return sorted((value for value in found if value < video.height), reverse=True)


class Ffmpeg:
    """FFmpeg with one step's progress, log and cancel button."""

    def __init__(self, log, cancelled=None, progress=None):
        self.log, self.cancelled, self.progress = log, cancelled, progress
        self.program = shutil.which("ffmpeg")
        if not self.program:
            raise ValueError("FFmpeg is not installed on this worker")

    def __call__(self, *arguments, seconds=0, share=(0, 1), notes=False):
        def elapsed(microseconds):
            self.progress(min(99, 100 * (share[0] + share[1] * min(1, microseconds / 1e6 / seconds))))
        command = [self.program, "-hide_banner", "-v", "info" if notes else "error", "-y", "-nostdin", *map(str, arguments)]
        result = media_ops.ffmpeg_with_progress(command, elapsed=elapsed if self.progress and seconds else None, cancelled=self.cancelled, timeout=None)
        if result.returncode:
            raise ValueError((result.stderr or b"").decode("utf-8", "replace").strip()[-1000:] or "FFmpeg failed")
        return (result.stderr or b"").decode("utf-8", "replace")

    def has(self, name, what="filters"):
        return re.search(rf"\s{re.escape(name)}\s", child_process.run([self.program, "-v", "error", "-" + what], capture_output=True).stdout.decode("utf-8", "replace"))

    def needs(self, name):
        if not self.has(name, "encoders"):
            raise ValueError(f"Install an FFmpeg build with {name} on this worker")

    def normal(self, video):
        """Filters that every picture needs first."""
        if not video.hdr:
            return [SQUARE]
        if not self.has("zscale"):
            raise ValueError("Pictures from an HDR video need an FFmpeg build with zscale on this worker")
        return [SDR, SQUARE]


def source(path):
    return *media_ops.INPUT_OPTIONS, "-i", path


def main_audio(video):
    return next((stream for stream in video.audio if stream.get("disposition", {}).get("default")), video.audio[0])["index"] if video.audio else None


class Destination:
    """The folder that receives the results, and the name that they start with."""

    def __init__(self, stack, model, name, variables, source_name, provenance, what):
        self.folder, _, filename = native_tmdb.sidecar_folder(stack, name, expand(model.get("destination_path") or "", variables), source_name, provenance, what=what)
        self.stem = Path(filename or source_name or name).stem
        self.replace = bool(model.get("replace_existing"))

    def taken(self, name, log):
        from music_tools import exists

        if self.replace or not exists(self.folder, name):
            return False
        log(f"Info: {name} is already there")
        return True


# Clips

def save_clip(model, path, target, work, ffmpeg, variables):
    form = model.get("format") or "mp4"
    name = f"{target.stem} - clip{CLIPS[form]}"
    if target.taken(name, ffmpeg.log):
        return 2
    video = fit_size.examine(path)
    start, length = moment(expand(model.get("start") or "25%", variables), video.seconds), model.get("seconds") or 10
    if start >= video.seconds:
        ffmpeg.log("Info: The video ends before the clip starts")
        return 2
    length = min(length, video.seconds - start)
    moving = form in ("gif", "webp")
    width = model.get("width") or (480 if moving else 0)
    rate = model.get("frame_rate") or (12 if moving else 0)
    filters = ffmpeg.normal(video)
    if rate and rate < video.rate:
        filters.append(f"fps={rate}")
    if width:
        filters.append(f"scale='min({width},iw)':-2:flags=lanczos")
    made = work / name
    common = ["-ss", f"{start:.3f}", "-t", f"{length:.3f}", *source(path), "-map_metadata", "-1", "-map_chapters", "-1"]
    if form == "gif":  # A palette made from this clip looks far better than the standard one.
        graph = f"[0:{video.index}]{','.join(filters)},split[a][b];[a]palettegen=stats_mode=diff[p];[b][p]paletteuse=dither=bayer:bayer_scale=3:diff_mode=rectangle[v]"
        ffmpeg(*common, "-filter_complex", graph, "-map", "[v]", "-loop", 0, made, seconds=length)
    else:
        encoder = {"mp4": ["libx264", "-crf", 20, "-preset", "medium", "-pix_fmt", "yuv420p", "-movflags", "+faststart"],
                   "webm": ["libvpx-vp9", "-crf", 31, "-b:v", 0, "-row-mt", 1, "-cpu-used", 2, "-pix_fmt", "yuv420p"],
                   "webp": ["libwebp_anim" if ffmpeg.has("libwebp_anim", "encoders") else "libwebp", "-quality", 75, "-loop", 0]}[form]
        ffmpeg.needs(encoder[0])
        sound = main_audio(video) if not moving and model.get("sound", True) else None
        audio = ["-an"] if sound is None else ["-map", f"0:{sound}", "-ac", 2, "-c:a", *(["aac"] if form == "mp4" else ["libopus"]), "-b:a", "128k"]
        ffmpeg(*common, "-map", f"0:{video.index}", "-vf", ",".join(filters), "-c:v", *encoder, *audio, made, seconds=length)
    native_files.publish_sidecar(made, target.folder, name)
    ffmpeg.log(f"Info: Saved {name}, {made.stat().st_size / 1e6:.1f} MB")
    return 1


# Pictures

def frame(ffmpeg, path, video, seconds, size, made):
    """One picture of the video, or None behind its last one."""
    width, height = size
    ffmpeg("-ss", f"{seconds:.3f}", *source(path), "-map", f"0:{video.index}", "-frames:v", 1, "-vf", ",".join([*ffmpeg.normal(video), f"scale={width}:{height}:flags=area"]), "-pix_fmt", "rgb24", made)
    return made if made.is_file() and made.stat().st_size else None


def clock(seconds):
    seconds = int(seconds)
    return f"{seconds // 3600}:{seconds // 60 % 60:02d}:{seconds % 60:02d}"


def drawing():
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError as error:
        raise ValueError("Pictures need the Python package Pillow on this worker") from error
    return Image, ImageDraw, ImageFont


def draw_text(draw, font, place, text, anchor="la"):
    draw.text(place, text, font=font, fill="white", anchor=anchor, stroke_width=2, stroke_fill="black")


def shorten(draw, font, text, width):
    if draw.textlength(text, font=font) <= width:
        return text
    while text and draw.textlength(text + "…", font=font) > width:
        text = text[:-1]
    return text + "…"


def store(image, form, made):
    image.save(made, **({"quality": 88} if form != "png" else {"optimize": True}))


def save_sheet(model, path, target, work, ffmpeg, _variables):
    Image, ImageDraw, ImageFont = drawing()
    form = model.get("format") or "jpg"
    name = f"{target.stem} - sheet{PICTURES[form]}"
    if target.taken(name, ffmpeg.log):
        return 2
    video = fit_size.examine(path)
    columns, rows, width = model.get("columns") or 4, model.get("rows") or 5, model.get("width") or 320
    height = max(2, round(width * video.height / video.width))
    gap, font = 6, ImageFont.load_default(max(12, width // 16))
    head = 2 * gap + 2 * (font.size + 6) if model.get("heading", True) else 0
    size = gap + columns * (width + gap), head + gap + rows * (height + gap)
    if size[0] * size[1] > 120_000_000 or max(size) > (16383 if form == "webp" else 65500):
        raise ValueError("This contact sheet would be too large. Use fewer or smaller pictures")
    sheet = Image.new("RGB", size, "#181a1f")
    draw = ImageDraw.Draw(sheet)
    if head:
        draw.text((gap, gap), shorten(draw, font, target.stem, size[0] - 2 * gap), font=font, fill="white")
        facts = f"{video.width} x {video.height}   {clock(video.seconds)}   {video.rate:.4g} fps   {video.size / 1e6:,.0f} MB"
        draw.text((gap, gap + font.size + 6), shorten(draw, font, facts, size[0] - 2 * gap), font=font, fill="#b8bcc6")
    count = columns * rows
    for number in range(count):
        seconds = video.seconds * (number + .5) / count
        picture = frame(ffmpeg, path, video, seconds, (width, height), work / f"{number}.png")
        if not picture:
            continue
        place = gap + number % columns * (width + gap), head + gap + number // columns * (height + gap)
        with Image.open(picture) as opened:
            sheet.paste(opened.convert("RGB"), place)
        picture.unlink()
        if model.get("times", True):
            draw_text(draw, font, (place[0] + width - 6, place[1] + height - 5), clock(seconds), "rd")
        if ffmpeg.progress:
            ffmpeg.progress(99 * (number + 1) / count)
    store(sheet, form, work / name)
    native_files.publish_sidecar(work / name, target.folder, name)
    ffmpeg.log(f"Info: Saved {name}")
    return 1


def library_folder(provenance):
    """The folder of the original on this worker, and the original's name."""
    root, prefix = Path(provenance["root"]), ()
    if any(root.is_relative_to(key) for key in native_files.mappings()):
        root, prefix = native_files.mapping(str(root))
    *folders, name = native_files.relative_parts(provenance["relative"])
    return root.joinpath(*prefix, *folders), name


def original(provenance):
    """The untouched file in the library."""
    if not provenance:
        raise ValueError("A comparison needs a file from a library, because it looks at the original")
    folder, name = library_folder(provenance)
    path = folder / name
    if path.is_symlink() or native_files.signature(path.stat()) != provenance["signature"]:
        raise ValueError("The original has changed since this job started")
    return path


def save_comparison(model, path, target, work, ffmpeg, provenance):
    Image, ImageDraw, ImageFont = drawing()
    before = original(provenance)
    form = model.get("format") or "png"
    name = f"{target.stem} - comparison{PICTURES[form]}"
    if target.taken(name, ffmpeg.log):
        return 2
    if os.path.samefile(before, path):
        ffmpeg.log("Info: The video has not been changed yet")
        return 2
    videos = [(file, fit_size.examine(file)) for file in (before, path)]
    first, second = (video for _, video in videos)
    if abs(first.seconds - second.seconds) > max(1, first.seconds * .01):
        raise ValueError(f"The original is {clock(first.seconds)} long and the new video {clock(second.seconds)}, so their pictures do not match")
    rows, width = model.get("rows") or 4, model.get("width") or min(960, first.width)
    height = max(2, round(width * first.height / first.width))
    gap, font = 6, ImageFont.load_default(max(12, width // 30))
    head = 2 * gap + font.size
    sheet = Image.new("RGB", (3 * gap + 2 * width, head + rows * (height + gap)), "#181a1f")
    draw = ImageDraw.Draw(sheet)
    for column, (title, (_, video)) in enumerate(zip(("Original", "New"), videos)):
        draw.text((gap + column * (width + gap), gap), f"{title}   {video.width} x {video.height}   {video.size / 1e6:,.1f} MB", font=font, fill="white")
    for row in range(rows):
        seconds = min(first.seconds, second.seconds) * (row + .5) / rows
        for column, (file, video) in enumerate(videos):
            picture = frame(ffmpeg, file, video, seconds, (width, height), work / "picture.png")
            if picture:
                with Image.open(picture) as opened:
                    sheet.paste(opened.convert("RGB"), (gap + column * (width + gap), head + row * (height + gap)))
                picture.unlink()
        draw_text(draw, font, (gap + 6, head + row * (height + gap) + 6), clock(seconds))
        if ffmpeg.progress:
            ffmpeg.progress(99 * (row + 1) / rows)
    store(sheet, form, work / name)
    native_files.publish_sidecar(work / name, target.folder, name)
    ffmpeg.log(f"Info: Saved {name}. The new file has {100 * second.size / max(1, first.size):.0f}% of the original's size")
    return 1


# Smaller versions

def save_versions(model, path, target, work, ffmpeg, _variables):
    if OURS.search(target.stem):
        ffmpeg.log("Info: This file is a smaller version or a clip itself")
        return 2
    video = fit_size.examine(path)
    codec = model.get("codec") or "h264"
    encoder, quality = CODECS[codec]
    ffmpeg.needs(encoder)
    wanted = [height for height in heights(model.get("heights") or "720, 480", video) if not target.taken(f"{target.stem} - {height}p.mp4", ffmpeg.log)]
    if not wanted:
        ffmpeg.log("Info: There is no smaller version to make")
        return 2
    deep = codec != "h264" and video.deep and not video.hdr
    for number, height in enumerate(wanted):
        name = f"{target.stem} - {height}p.mp4"
        filters = [*ffmpeg.normal(video), f"scale=-2:{height}:flags=lanczos", "format=" + ("yuv420p10le" if deep else "yuv420p")]
        text = [part for stream in video.subtitles if stream.get("codec_name") not in fit_size.PICTURES for part in ("-map", f"0:{stream['index']}")]
        ffmpeg(*source(path), "-map", f"0:{video.index}", "-map", "0:a?", *text, "-vf", ",".join(filters), "-c:v", encoder, "-crf", model.get("quality") or quality,
               "-preset", "7" if codec == "av1" else "medium", *(["-tag:v", "hvc1", "-x265-params", "log-level=error"] if codec == "hevc" else []),
               "-c:a", "aac", "-b:a", "160k", "-ac", 2, "-c:s", "mov_text", "-map_metadata", 0, "-movflags", "+faststart", work / name,
               seconds=video.seconds, share=(number / len(wanted), 1 / len(wanted)))
        native_files.publish_sidecar(work / name, target.folder, name)
        ffmpeg.log(f"Info: Saved {name}, {(work / name).stat().st_size / 1e6:.1f} MB")
        (work / name).unlink()
    return 1


# Web streaming

PART = re.compile(r"(?:init|part)-\d+(?:-\d+)?\.m4s")


def save_stream(model, path, target, work, ffmpeg, _variables):
    folder = f"{target.stem} - web"
    video = fit_size.examine(path)
    ffmpeg.needs("libx264")
    steps = heights(model.get("heights") or "1080, 720, 480", video)
    # The largest one is the video itself, unless only smaller ones were asked for.
    asked = {int(value) for value in re.findall(r"\d+", model.get("heights") or "1080, 720, 480")}
    if not steps or max(asked) >= video.height:
        steps.insert(0, video.height // 2 * 2)
    with ExitStack() as stack:
        place = native_files.descend(target.folder, [folder], stack, create=True)[-1]
        inside = Destination.__new__(Destination)
        inside.folder, inside.replace = place, target.replace
        if inside.taken("manifest.mpd", ffmpeg.log):
            return 2
        length = model.get("segment_seconds") or 4
        sound = main_audio(video)
        base = ",".join([*ffmpeg.normal(video), "format=yuv420p"])
        graph = f"[0:{video.index}]{base},split={len(steps)}" + "".join(f"[s{n}]" for n in range(len(steps)))
        graph += "".join(f";[s{n}]scale=-2:{height}:flags=lanczos[v{n}]" for n, height in enumerate(steps))
        command = [*source(path), "-filter_complex", graph, "-map_metadata", -1, "-map_chapters", -1]
        for number, height in enumerate(steps):
            most = max(300, round(5000 * (height / 1080) ** 1.6 * (1.5 if video.rate > 40 else 1)))  # Kilobits per second.
            command += ["-map", f"[v{number}]", f"-crf:v:{number}", 21, f"-maxrate:v:{number}", f"{most}k", f"-bufsize:v:{number}", f"{2 * most}k"]
        # Every size starts a new part at the same time, so a player can change the size there.
        command += ["-c:v", "libx264", "-preset", "medium", "-sc_threshold", 0, "-force_key_frames", f"expr:gte(t,n_forced*{length})"]
        groups = "id=0,streams=v"
        if sound is not None:
            command += ["-map", f"0:{sound}", "-c:a", "aac", "-b:a", "160k", "-ac", 2]
            groups += " id=1,streams=a"
        output = work / "web"
        output.mkdir()
        ffmpeg(*command, "-f", "dash", "-seg_duration", length, "-use_template", 1, "-use_timeline", 1, "-hls_playlist", 1, "-adaptation_sets", groups,
               "-init_seg_name", "init-$RepresentationID$.m4s", "-media_seg_name", "part-$RepresentationID$-$Number%05d$.m4s", output / "manifest.mpd", seconds=video.seconds)
        made = sorted(output.iterdir(), key=lambda file: (file.suffix != ".m4s", file.name == "manifest.mpd", file.name))  # What points to other files goes last.
        for file in made:
            child_process.check_cancelled()
            native_files.publish_sidecar(file, place, file.name)
        if not isinstance(place, Path):
            for name in set(os.listdir(place)) - {file.name for file in made}:
                if PART.fullmatch(name):  # Left over from an earlier, longer stream.
                    os.unlink(name, dir_fd=place)
    ffmpeg.log(f"Info: Saved {folder} with {', '.join(f'{height}p' for height in steps)}. Players open master.m3u8 (HLS) or manifest.mpd (DASH)")
    return 1


# Technical check

def number(model, name, default):
    return default if model.get(name) is None else model[name]


def quality_check(model, path, variables, ffmpeg):
    video = fit_size.examine(path)
    problems = []
    picture, sound = [], []
    if black := number(model, "black_seconds", 2):
        picture.append(f"blackdetect=d={black}")
    if frozen := number(model, "frozen_seconds", 5):
        picture.append(f"freezedetect=n=-60dB:d={frozen}")
    track = main_audio(video)
    if track is not None:
        sound.append("ebur128=peak=true:framelog=verbose")
        if silent := number(model, "silent_seconds", 5):
            sound.append(f"silencedetect=n=-60dB:d={silent}")
    else:
        problems.append("There is no sound")
    command = [*source(path)]
    if picture:
        command += ["-map", f"0:{video.index}", "-vf", ",".join(picture)]
    if sound:
        command += ["-map", f"0:{track}", "-af", ",".join(sound)]
    text = ffmpeg(*command, "-f", "null", "-", seconds=video.seconds, notes=True) if picture or sound else ""
    for start, end in re.findall(r"black_start:\s*([\d.]+) black_end:\s*([\d.]+)", text):
        problems.append(f"Black picture from {clock(float(start))} to {clock(float(end))}")
    for what, title in (("freeze", "Frozen picture"), ("silence", "Silence")):
        starts = re.findall(rf"{what}_start: ?(-?[\d.]+)", text)
        ends = re.findall(rf"{what}_end: ?([\d.]+)", text)
        for index, start in enumerate(starts):
            problems.append(f"{title} from {clock(max(0, float(start)))} to {clock(float(ends[index]) if index < len(ends) else video.seconds)}")
    summary = text.rpartition("Summary:")[2]
    loud, peak = re.search(r"I:\s+(-?[\d.]+) LUFS", summary), re.search(r"Peak:\s+(-?[\d.]+|-inf) dBFS", summary)
    if sound and loud:
        target, spare, limit = number(model, "loudness", -23), number(model, "loudness_range", 1), number(model, "true_peak", -1)
        value = float(loud[1])
        variables["check.loudness"] = value
        if abs(value - target) > spare + .05:
            problems.append(f"Loudness is {value:g} LUFS instead of {target:g}")
        if peak and peak[1] != "-inf":
            variables["check.true_peak"] = float(peak[1])
            if float(peak[1]) > limit:
                problems.append(f"The loudest peak is {peak[1]} dBTP. At most {limit:g} is allowed")
    variables["check.problems"], variables["check.problem_count"] = "; ".join(problems), len(problems)
    for problem in problems[:100]:
        ffmpeg.log("Warning: " + problem)
    if not problems:
        ffmpeg.log("Info: No problems found")
    return 2 if problems else 1


MAKERS = {CLIP: save_clip, SHEET: save_sheet, STREAM: save_stream, VERSIONS: save_versions}


def evaluate(kind, model, path, name, variables, source_name=None, provenance=None, log=lambda message: None, cancelled=None, progress=None):
    """The number of the output to follow."""
    path, ffmpeg = Path(path), Ffmpeg(log, cancelled, progress)
    if kind == CHECK:
        return quality_check(model, path, variables, ffmpeg)
    with ExitStack() as stack:
        target = Destination(stack, model, name, variables, source_name, provenance, TYPES[kind][0].lower())
        work = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix=".outputs-", dir=path.parent)))
        if kind == COMPARISON:
            return save_comparison(model, path, target, work, ffmpeg, provenance)
        return MAKERS[kind](model, path, target, work, ffmpeg, variables)
