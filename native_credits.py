"""Find sustained end credits from sampled video frames."""
import child_process
import re
import subprocess
import tempfile
from functools import partial
from pathlib import Path

from media_ops import INPUT_OPTIONS
from native_convert import imagemagick


def classify(frame, *, ffmpeg="ffmpeg"):
    tool = imagemagick()
    if tool:
        command = [tool, str(frame), "-colorspace", "Gray", "-threshold", "20%", "-depth", "8", "+set", "comment", "pgm:-"]
    else:
        command = [ffmpeg, "-nostdin", "-v", "error", "-i", str(frame),
                   "-frames:v", "1", "-c:v", "ppm", "-f", "image2pipe", "-"]
    result = child_process.run(command, capture_output=True, check=True)
    header = re.match(rb"P([56])\s+(\d+)\s+(\d+)\s+255\s", result.stdout)
    if not header:
        return 2
    width, height = map(int, header.groups()[1:])
    pixels = result.stdout[header.end():]
    if header[1] == b"5" and len(pixels) == width * height:
        mask = pixels.translate(bytes(int(value > 128) for value in range(256)))
    elif header[1] == b"6" and len(pixels) == width * height * 3:
        # ImageMagick converts sRGB into Rec. 709 luma for its Gray colorspace.
        mask = bytes(212656 * red + 715158 * green + 72186 * blue > 51000000
                     for red, green, blue in zip(pixels[::3], pixels[1::3], pixels[2::3]))
    else:
        return 2
    ratio = mask.count(1) / len(mask)
    if ratio < 0.001:
        return 0
    if ratio > 0.15:
        return 2
    lines = sum(mask.count(1, start, start + width) > width * 0.02
                for start in range(0, len(mask), width))
    return 1 if 5 <= lines <= height * 0.55 else 2


def candidate(classes):
    best_start, best_length = -1, 0
    for start, kind in enumerate(classes):
        if kind != 1:
            continue
        others = 0
        for length, item in enumerate(classes[start:], 1):
            others += item == 2
            if others / length > 0.05:
                break
        if length >= 2 and length > best_length:
            best_start, best_length = start, length
    return best_start, best_length


def trim(plan, model, *, variables=None, log=None, ffmpeg="ffmpeg"):
    log = log or (lambda _: None)
    path = Path(plan.get("working_path", plan["path"]))
    duration = plan["duration"]
    if plan.get("element_model"):
        from native_media import NativeMediaFailure, cached_video_info, duration_ticks

        snapshot = cached_video_info(path, variables if variables is not None else {}, log)
        source = snapshot.get("video_info.details") if snapshot is not None else None
        if source is None:
            reason = "No video info available."
            log("Error: " + reason)
            raise NativeMediaFailure(reason)
        if not path.is_file():
            reason = "Working file does not exist."
            log("Error: " + reason)
            raise NativeMediaFailure(reason)
        first = next(iter(source.get("VideoStreams") or ()), {})
        duration = duration_ticks(first.get("Duration") or "00:00:00") / 10_000_000
    minimum = model.get("min_credits_duration", 30)
    if duration < minimum + 30:
        log("Info: Video too short to analyze end credits.")
        return False
    start = max(0, duration - 600)
    classifier = partial(classify, ffmpeg=ffmpeg)

    def extract(at, options, output):
        child_process.run([ffmpeg, "-nostdin", "-v", "error", "-y", *INPUT_OPTIONS,
                        "-ss", f"{at:.2f}", "-i", str(path), *options,
                        "-qscale:v", "2", str(output)], capture_output=True, check=True)
    with tempfile.TemporaryDirectory() as work:
        directory = Path(work)
        try:
            extract(start, ["-vf", "fps=1/5,crop=in_w:in_h*0.6:0:in_h*0.2"], directory / "coarse_%04d.jpg")
            index, count = candidate([classifier(path) for path in sorted(directory.glob("coarse_*.jpg"))])
            if count < 2 or count * 5 < minimum:
                return False
            high = start + index * 5
            low = max(start, high - 5)
            while high - low > 0.5:
                middle = (low + high) / 2
                frame = directory / "sample.jpg"
                frame.unlink(missing_ok=True)
                extract(middle, ["-frames:v", "1"], frame)
                if frame.exists() and classifier(frame) <= 1:
                    high = middle
                else:
                    low = middle
        except (OSError, subprocess.CalledProcessError):
            return False
    cut = high + max(0, model.get("padding", 2))
    if duration - cut < minimum:
        return False
    plan.update(trim_end=cut, force_encode=True)
    return True
