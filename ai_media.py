"""Blueprint elements that use models on this computer: read a text aloud, take voices and music apart, and enlarge pictures and films.

Nothing leaves the computer. Each model is downloaded once, when an element first needs it.
"""
from contextlib import ExitStack
from html import unescape
import json
import math
import os
from pathlib import Path
import posixpath
import re
import shutil
import subprocess
import tempfile
from urllib.parse import unquote
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

import child_process
import explore
import local_models
import media_ops
import native_files
import native_tmdb
from ai_text import named
from native_files import FileOperation
from native_variables import expand
import subtitle_tools

SPEAK, SEPARATE, ENLARGE = "ai.read_aloud", "ai.separate_voices", "ai.enlarge"
TYPES = {
    SPEAK: ("Read Aloud", 1, 2, 2, "fas fa-headphones"),
    SEPARATE: ("Separate Voices and Music", 1, 2, 2, "fas fa-microphone-alt"),
    ENLARGE: ("Enlarge with AI", 1, 2, 2, "fas fa-expand-arrows-alt"),
}
VOICES = {"en-US": "English (US)", "en-GB": "English (UK)", "de": "German", "es": "Spanish", "fr": "French", "it": "Italian", "nl": "Dutch", "pl": "Polish", "pt-BR": "Portuguese (Brazil)"}
AUDIO = {"m4b": ("ipod", "aac", "96k"), "mp3": ("mp3", "libmp3lame", "128k"), "opus": ("opus", "libopus", "48k")}
LOSSLESS = {"flac": ("flac", "flac"), "mp3": ("mp3", "libmp3lame"), "wav": ("wav", "pcm_s16le")}
STYLES = {"fast": "enlarge-fast", "photo": "enlarge-photo", "drawing": "enlarge-drawing"}
SIZES = {"2x": 2, "4x": 4, "1080p": 1080, "1440p": 1440, "2160p": 2160}
SETTINGS = {
    SPEAK: {"voice": ("auto", *VOICES), "speed": float, "format": tuple(AUDIO), "replace_existing": bool, "destination_path": str},
    SEPARATE: {"keep": ("both", "voices", "music"), "format": tuple(LOSSLESS), "replace_existing": bool, "destination_path": str},
    ENLARGE: {"size": tuple(SIZES), "style": ("auto", *STYLES), "video_codec": ("hevc", "h264"), "quality": int},
}
PICTURES = {".jpg": "JPEG", ".jpeg": "JPEG", ".png": "PNG", ".webp": "WEBP", ".tif": "TIFF", ".tiff": "TIFF", ".bmp": "BMP"}
MOST_POINTS = 120_000_000
# A few very common words are enough to tell these languages apart.
COMMON = {"en-US": "the and of to is that it was with his her for not are this", "de": "der die und das ist nicht ein eine mit den von zu sich auf dem", "es": "el la que los las una por con para del se su como más pero",
          "fr": "le les des est une que dans pour pas qui sur il elle avec au", "it": "il che di non una per è sono della gli con si anche come nel", "nl": "de het een van en dat niet zijn voor met op te aan er ook",
          "pl": "i w na się nie że z jest to do jak ale po co tak", "pt-BR": "o que não uma os para com do da em você mais por se foi"}


def supports(kind, model):
    for name, value in model.items():
        wanted = SETTINGS[kind].get(name)
        if wanted is None:
            return False
        if value is None:
            continue
        if isinstance(wanted, tuple) and value not in ("", *wanted) or wanted is float and type(value) not in (int, float) or wanted in (bool, str, int) and type(value) is not wanted:
            return False
    return .5 <= (model.get("speed") or 1) <= 2 and 0 <= (model.get("quality") or 20) <= 40


def finished(command, what):
    result = child_process.run(command, stdin=subprocess.DEVNULL, capture_output=True, timeout=None)
    if result.returncode:
        raise ValueError(f"{what}: " + (result.stderr.decode("utf-8", "replace").strip()[-600:] or "the helper stopped"))
    return json.loads(result.stdout.decode().splitlines()[-1])


# Reading aloud

def book(path):
    """The chapters of an EPUB in reading order, as (title, text)."""
    found = []
    try:
        with ZipFile(path) as archive:
            def parts(name):
                info = archive.getinfo(name)
                if info.file_size > 20_000_000:
                    raise ValueError("This book is damaged")
                return archive.read(info)
            container = ElementTree.fromstring(parts("META-INF/container.xml"))
            package = next(node.get("full-path") for node in container.iter() if node.tag.endswith("}rootfile"))
            tree = ElementTree.fromstring(parts(package))
            files = {node.get("id"): node.get("href") for node in tree.iter() if node.tag.endswith("}item")}
            for node in tree.iter():
                if node.tag.endswith("}itemref") and node.get("linear") != "no" and files.get(node.get("idref")):
                    page = parts(posixpath.normpath(posixpath.join(posixpath.dirname(package), unquote(files[node.get("idref")])))).decode("utf-8", "replace")
                    page = re.sub(r"(?is)<(script|style|head)\b.*?</\1\s*>", " ", page)
                    heading = re.search(r"(?is)<h[1-3]\b[^>]*>(.*?)</h[1-3]\s*>", page)
                    text = re.sub(r"(?i)</(?:p|div|h\d|li|tr|blockquote)\s*>|<br\s*/?>", "\n\n", page)
                    text = unescape(re.sub(r"<[^<>]*>", "", text))
                    if text.strip():
                        found.append((" ".join(unescape(re.sub(r"<[^<>]*>", " ", heading[1])).split())[:100] if heading else "", text))
    except (BadZipFile, KeyError, StopIteration, ElementTree.ParseError, RuntimeError, TypeError):
        raise ValueError("This book cannot be read. It may be damaged or protected") from None
    return found


def paragraphs(text):
    """Pieces that are read in one go. Lines that were only wrapped are joined, and words that were split at a line end too."""
    text = re.sub(r"(\w)-\n(\w)", r"\1\2", text.replace("\r", ""))
    made = []
    for block in re.split(r"\n\s*\n", text):
        block = " ".join(block.split())
        while len(block) > 1200:
            cut = max(block.rfind(mark, 300, 1200) for mark in (". ", "! ", "? ", "; ", ", ", " "))
            cut = cut + 1 if cut > 0 else 1200
            made.append(block[:cut].strip())
            block = block[cut:].strip()
        if re.search(r"\w", block):
            made.append(block)
    return made


def language_of(text):
    words = re.findall(r"[^\W\d_]+", text[:20_000].lower())
    scores = {language: sum(word in known for word in words) for language, known in ((language, frozenset(words_.split())) for language, words_ in COMMON.items())}
    best = max(scores, key=scores.get)
    if not words or scores[best] < max(2, len(words) * .06):
        raise ValueError("The language of this text was not recognized. Choose a voice in the element")
    return best


def read_aloud(model, path, name, variables, source_name, provenance, log):
    from music_tools import exists

    form = model.get("format") or "m4b"
    with ExitStack() as stack:
        folder, _, filename = native_tmdb.sidecar_folder(stack, name, expand(model.get("destination_path") or "", variables), source_name, provenance, what="recording")
        target = f"{Path(filename or name).stem}.{form}"
        if not model.get("replace_existing") and exists(folder, target):
            log(f"Info: {target} is already there")
            return 2
        with named(path, name) as own:
            sections = book(own) if own.suffix == ".epub" else [("", explore.read_text(own))]
        sections = [(title, made) for title, text in sections if (made := paragraphs(text))]
        if not sections:
            log("Info: There is no text in this file")
            return 2
        voice = model.get("voice") or "auto"
        if voice == "auto":
            voice = language_of(" ".join(part for _, made in sections for part in made[:20]))
        command = local_models.helper("Read Aloud", "speak")
        voices = local_models.path("voice-" + voice.lower(), log)
        length = sum(len(part) for _, made in sections for part in made)
        log(f"Info: Reading {length:,} characters aloud with the voice {VOICES[voice]}")
        with tempfile.TemporaryDirectory(prefix=".speech-", dir=Path(path).parent) as work:
            texts, sound, marks, made = (Path(work) / part for part in ("texts.json", "sound.wav", "marks.txt", "made"))
            texts.write_text(json.dumps([parts for _, parts in sections]), encoding="utf-8")
            starts = finished([*command, str(voices), str(texts), str(sound), str(model.get("speed") or 1)], "The text could not be read aloud")
            title = Path(filename or name).stem
            lines = [";FFMETADATA1", "title=" + escaped(title), "genre=Audiobook"]
            if len(sections) > 1:
                for number, ((heading, _), start) in enumerate(zip(sections, starts), 1):
                    end = starts[number]
                    lines += ["[CHAPTER]", "TIMEBASE=1/1000", f"START={round(start * 1000)}", f"END={round(end * 1000)}", "title=" + escaped(heading or f"Part {number}")]
            marks.write_text("\n".join(lines) + "\n", encoding="utf-8")
            container, codec, rate = AUDIO[form]
            subtitle_tools.run(["-i", sound, "-f", "ffmetadata", "-i", marks, "-map", "0:a", "-map_metadata", "1", "-map_chapters", "1", "-c:a", codec, "-b:a", rate, "-f", container, made])
            native_files.publish_sidecar(made, folder, target)
        log(f"Info: Saved {target}, {round(starts[-1] / 60)} minutes long")
    return 1


def escaped(text):
    return re.sub(r"([=;#\\])", r"\\\1", " ".join(text.split()))


# Voices and music

def separate(model, path, name, variables, source_name, provenance, log):
    from music_tools import exists

    keep, form = model.get("keep") or "both", model.get("format") or "flac"
    wanted = [part for part in ("voices", "music") if keep in ("both", part)]
    with ExitStack() as stack:
        folder, _, filename = native_tmdb.sidecar_folder(stack, name, expand(model.get("destination_path") or "", variables), source_name, provenance, what="recording")
        targets = {part: f"{Path(filename or name).stem} ({part}).{form}" for part in wanted}
        if not model.get("replace_existing") and all(exists(folder, target) for target in targets.values()):
            log("Info: These files are already there")
            return 2
        command = local_models.helper("Separate Voices and Music", "separate")
        models = local_models.path("voices-and-music", log)
        with tempfile.TemporaryDirectory(prefix=".separate-", dir=Path(path).parent) as work:
            sound = Path(work) / "sound.wav"
            video = subtitle_tools.Video(path, name)
            stream = next((stream for stream in video.streams if stream.get("codec_type") == "audio"), None)
            if stream is None:
                log("Info: This file has no sound")
                return 2
            subtitle_tools.run(["-i", path, "-map", f"0:{stream['index']}", "-ac", "2", "-ar", "44100", "-c:a", "pcm_s16le", "-rf64", "auto", sound])
            log("Info: Taking voices and music apart")
            finished([*command, str(models), str(sound), work], "Voices and music could not be separated")
            for part, target in targets.items():
                if model.get("replace_existing") or not exists(folder, target):
                    container, codec = LOSSLESS[form]
                    made = Path(work) / "made"
                    subtitle_tools.run(["-i", Path(work) / f"{part}.wav", "-c:a", codec, *(["-q:a", "0"] if form == "mp3" else []), "-f", container, made])
                    native_files.publish_sidecar(made, folder, target)
                    log(f"Info: Saved {target}")
    return 1


# Enlarging

def helper():
    import importlib.util
    import sys

    if importlib.util.find_spec("ncnn") is None:
        raise ValueError("Enlarging needs the Python package ncnn on this worker. Install it with: python3 -m pip install -r requirements-pictures.txt")
    return [sys.executable, "-B", str(Path(__file__).with_name("picture_helper.py"))]


def ratio_for(size, width, height):
    """How much larger the result is, or 1 when the file is large enough."""
    wanted = SIZES[size]
    return wanted if size.endswith("x") else wanted / min(width, height)


class EnlargePicture(FileOperation):
    def __init__(self, ratio, style, log):
        self.ratio, self.style, self.log = ratio, style, log

    def run(self, src, dst, name):
        from PIL import Image, ImageOps

        with Image.open(src) as source:
            form, extra = PICTURES[Path(name).suffix.lower()], {}
            picture = ImageOps.exif_transpose(source)
            for key in ("icc_profile", "dpi"):
                if source.info.get(key):
                    extra[key] = source.info[key]
            if exif := picture.getexif().tobytes():
                extra["exif"] = exif
        size = round(picture.width * self.ratio), round(picture.height * self.ratio)
        see_through = picture.convert("RGBA").getchannel("A") if picture.has_transparency_data else None
        color = picture.convert("RGB")
        base, factor = local_models.path("enlarge", self.log), 2 if self.style == "fast" and self.ratio <= 2 else 4
        command = [*helper(), str(base / "models"), STYLES[self.style], str(factor), str(color.width), str(color.height)]
        result = child_process.run(command, input=color.tobytes(), capture_output=True, timeout=None)
        if result.returncode or len(result.stdout) != color.width * color.height * 3 * factor ** 2:
            raise ValueError("The picture could not be enlarged: " + result.stderr.decode("utf-8", "replace").strip()[-600:])
        large = Image.frombytes("RGB", (color.width * factor, color.height * factor), result.stdout)
        if large.size != size:
            large = large.resize(size, Image.Resampling.LANCZOS)
        if see_through is not None:
            large.putalpha(see_through.resize(size, Image.Resampling.LANCZOS))
        large.save(dst, form, **{"JPEG": {"quality": 93, "subsampling": 0}, "WEBP": {"quality": 92}}.get(form, {}), **extra)
        return name


class EnlargeVideo(FileOperation):
    def __init__(self, stream, ratio, style, codec, quality, log):
        self.stream, self.ratio, self.style, self.codec, self.quality, self.log = stream, ratio, style, codec, quality, log

    def run(self, src, dst, name):
        width, height = int(self.stream["width"]), int(self.stream["height"])
        base, factor = local_models.path("enlarge", self.log), 2 if self.style == "fast" and self.ratio <= 2 else 4
        size = [2 * round(value * self.ratio / 2) for value in (width, height)]
        rate = self.stream.get("avg_frame_rate") if self.stream.get("avg_frame_rate") not in (None, "0/0") else self.stream.get("r_frame_rate")
        index, ffmpeg = self.stream["index"], shutil.which("ffmpeg")
        suffix = Path(name).suffix.lower()
        form = subtitle_tools.CONTAINERS[suffix]
        shape = self.stream.get("sample_aspect_ratio") if re.fullmatch(r"[1-9]\d*:[1-9]\d*", self.stream.get("sample_aspect_ratio") or "") else "1:1"
        first = [ffmpeg, "-v", "error", "-nostdin", *media_ops.INPUT_OPTIONS, "-noautorotate", "-i", str(src), "-map", f"0:{index}", "-vf", f"bwdif=deint=interlaced,fps={rate}", "-pix_fmt", "rgb24", "-f", "rawvideo", "-"]
        middle = [*helper(), str(base / "models"), STYLES[self.style], str(factor), str(width), str(height)]
        encoder = ["-c:v:0", "libx265", "-x265-params", "log-level=error"] if self.codec == "hevc" else ["-c:v:0", "libx264"]
        start = float(self.stream.get("start_time") or 0)
        last = [ffmpeg, "-v", "error", "-y", "-nostdin", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{width * factor}x{height * factor}", "-r", rate, *(["-itsoffset", f"{start:.6f}"] if start else []), "-i", "-",
                *media_ops.INPUT_OPTIONS, "-i", str(src), "-map", "0:v:0", "-map", "1", "-map", f"-1:{index}", *(["-map", "-1:d"] if form != "matroska" else []), "-map_metadata", "1", "-map_chapters", "1", "-c", "copy", *encoder, "-crf", str(self.quality), "-preset", "medium",
                "-filter:v:0", f"scale={size[0]}:{size[1]}:flags=lanczos:out_color_matrix=bt709:out_range=tv,setsar={shape.replace(':', '/')},format=yuv420p", "-colorspace:v:0", "bt709", "-color_primaries:v:0", "bt709", "-color_trc:v:0", "bt709", *(["-tag:v:0", "hvc1"] if self.codec == "hevc" and form != "matroska" else []),
                "-max_interleave_delta", "0", "-f", form, str(dst)]
        with tempfile.TemporaryFile() as problems:
            running = []
            try:
                feed = None
                for command, out in ((first, subprocess.PIPE), (middle, subprocess.PIPE), (last, subprocess.DEVNULL)):
                    running.append(subprocess.Popen(command, stdin=feed or subprocess.DEVNULL, stdout=out, stderr=problems))
                    if feed:
                        feed.close()
                    feed = running[-1].stdout
                while running[-1].poll() is None:
                    child_process.check_cancelled()
                    try:
                        running[-1].wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        pass
                codes = [process.wait(timeout=30) for process in running]
            finally:
                for process in running:
                    if process.poll() is None:
                        process.kill()
                        process.wait()
            if any(codes):
                problems.seek(0)
                raise ValueError("The video could not be enlarged: " + problems.read().decode("utf-8", "replace").strip()[-800:])
        return name


def enlarge(model, path, name, variables, log):
    suffix, size, style = Path(name).suffix.lower(), model.get("size") or "2x", model.get("style") or "auto"
    if suffix in PICTURES:
        from PIL import Image, ImageOps

        with Image.open(path) as picture:
            if getattr(picture, "n_frames", 1) > 1:
                raise ValueError("Pictures that move or have several pages cannot be enlarged")
            width, height = picture.size
        style = "photo" if style == "auto" else style
    elif suffix in subtitle_tools.CONTAINERS:
        stream = next((stream for stream in subtitle_tools.Video(path, name).streams if stream.get("codec_type") == "video" and not stream.get("disposition", {}).get("attached_pic")), None)
        if stream is None:
            raise ValueError("This file has no picture")
        if stream.get("color_transfer") in ("smpte2084", "arib-std-b67"):
            raise ValueError("HDR videos cannot be enlarged without losing their colors")
        width, height = int(stream["width"]), int(stream["height"])
        style = "fast" if style == "auto" else style
    else:
        raise ValueError("Use this element with JPEG, PNG, WebP, TIFF and BMP pictures, or with MKV, MP4 and MOV videos")
    ratio = ratio_for(size, width, height)
    if ratio <= 1.05:
        log(f"Info: {width} x {height} is large enough")
        return 2
    if ratio > 4:
        log("Info: Enlarging by 4, which is the most this can do")
        ratio = 4
    if width * height * ratio ** 2 > MOST_POINTS or suffix not in PICTURES and max(width, height) * ratio > 8192:
        raise ValueError("The result would be too large")
    log(f"Info: Enlarging {width} x {height} to {round(width * ratio)} x {round(height * ratio)}. Without a graphics card this takes long")
    if suffix in PICTURES:
        return EnlargePicture(ratio, style, log)
    quality = model.get("quality")
    return EnlargeVideo(stream, ratio, style, model.get("video_codec") or "hevc", 20 if quality is None else quality, log)


def evaluate(kind, model, path, name, variables, source_name=None, provenance=None, log=lambda message: None):
    """The operation that changes the file, or the number of the output to follow."""
    if kind == ENLARGE:
        return enlarge(model, path, name, variables, log)
    return (read_aloud if kind == SPEAK else separate)(model, path, name, variables, source_name, provenance, log)
