"""Blueprint elements for text subtitles: clean them up, put two languages together, and say who speaks."""
from contextlib import ExitStack
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from typing import NamedTuple

import child_process
import media_ops
import native_files
import native_tmdb
from native_files import FileOperation
from native_variables import expand

CLEAN, COMBINE, SPEAKERS = "subtitle.clean", "subtitle.combine_languages", "subtitle.label_speakers"
TYPES = {
    CLEAN: ("Clean Up Subtitles", 1, 2, 2, "fas fa-broom"),
    COMBINE: ("Combine Two Languages", 1, 2, 2, "fas fa-language"),
    SPEAKERS: ("Label Speakers", 1, 2, 2, "fas fa-users"),
}
TEXT = {"subrip": "srt", "srt": "srt", "ass": "ass", "ssa": "ass", "webvtt": "vtt", "mov_text": "srt", "text": "srt"}
FILES = {".srt": "srt", ".vtt": "vtt", ".ass": "ass", ".ssa": "ass"}
CONTAINERS = {".mkv": "matroska", ".mp4": "mp4", ".m4v": "mp4", ".mov": "mov"}
LARGEST = 32 * 1024 * 1024
COLORS = ("ffff66", "66ffff", "ff99cc", "99ff99", "ffbb66", "bb99ff", "ff7777", "77aaff")
SETTINGS = {
    CLEAN: {"remove_ads": bool, "remove_descriptions": bool, "remove_music": bool, "remove_formatting": bool, "fix_text": bool, "fix_times": bool, "line_length": int, "remove_containing": str},
    COMBINE: {"first_language": str, "second_language": str, "layout": ("below", "top"), "save_as": ("track", "file"), "replace_existing": bool, "destination_path": str},
    SPEAKERS: {"language": str, "style": ("names", "dashes", "colors"), "speakers": int, "names": str, "save_as": ("track", "file"), "replace_existing": bool, "destination_path": str},
}


def supports(kind, model):
    for name, value in model.items():
        wanted = SETTINGS[kind].get(name)
        if wanted is None:
            return False
        if value is not None and (value not in ("", *wanted) if isinstance(wanted, tuple) else type(value) is not wanted):
            return False
    length = model.get("line_length") or 0
    return (length == 0 or 20 <= length <= 120) and 0 <= (model.get("speakers") or 0) <= 20


# Reading and writing

class Cue(NamedTuple):
    start: float
    end: float
    text: str  # Lines are separated by \n in every format.
    extra: tuple = ()


class Script(NamedTuple):
    form: str
    head: str
    cues: list


ARROW = re.compile(r"\s*((?:\d+:)?\d{1,3}:\d{1,2}[.,]\d{1,3})\s*-->\s*((?:\d+:)?\d{1,3}:\d{1,2}[.,]\d{1,3})([^\n]*)")
EVENT = re.compile(r"Dialogue:\s*([^,]*),([^,]*),([^,]*),((?:[^,]*,){6})(.*)", re.IGNORECASE)


def seconds(text):
    value = 0
    for part in text.strip().replace(",", ".").split(":"):
        value = value * 60 + float(part)
    return round(value, 3)


def stamp(value, form="srt"):
    if form == "ass":
        value = max(0, round(value * 100))
        return f"{value // 360000}:{value // 6000 % 60:02d}:{value // 100 % 60:02d}.{value % 100:02d}"
    value = max(0, round(value * 1000))
    return f"{value // 3600000:02d}:{value // 60000 % 60:02d}:{value // 1000 % 60:02d}{'.' if form == 'vtt' else ','}{value % 1000:03d}"


def decode(raw):
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16", "replace")
    for name in ("utf-8-sig", "cp1252"):
        try:
            return raw.decode(name)
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1")


def parse(text, form):
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if form == "ass":
        head, cues = [], []
        for line in text.split("\n"):
            if match := EVENT.match(line):
                layer, start, end, middle, words = match.groups()
                try:
                    cues.append(Cue(seconds(start), seconds(end), words.replace(r"\N", "\n"), (layer.strip(), middle)))
                    continue
                except ValueError:
                    pass
            if not cues:
                head.append(line)
        return Script(form, "\n".join(head).rstrip("\n") + "\n", cues)
    head, cues, blocks = "", [], re.split(r"\n[ \t]*\n+", text.strip("\ufeff\n"))
    for block in blocks:
        lines = block.split("\n")
        at = next((index for index, line in enumerate(lines[:2]) if ARROW.match(line)), None)
        if at is None:
            if cues and form == "srt" and not lines[0].strip().isdigit():  # An empty line inside a caption.
                cues[-1] = cues[-1]._replace(text=cues[-1].text + "\n" + block)
            elif form == "vtt" and not cues:
                head += block + "\n\n"
            continue
        start, end, place = ARROW.match(lines[at]).groups()
        cues.append(Cue(seconds(start), seconds(end), "\n".join(lines[at + 1:]).strip("\n"), (place.rstrip(),)))
    return Script(form, head, cues)


def render(script):
    if script.form == "ass":
        return script.head + "".join(f"Dialogue: {cue.extra[0]},{stamp(cue.start, 'ass')},{stamp(cue.end, 'ass')},{cue.extra[1]}" + cue.text.replace("\n", r"\N") + "\n" for cue in script.cues)
    head = (script.head or "WEBVTT\n\n") if script.form == "vtt" else ""
    return head + "".join((f"{number}\n" if script.form == "srt" else "") + f"{stamp(cue.start, script.form)} --> {stamp(cue.end, script.form)}{cue.extra[0] if cue.extra else ''}\n{cue.text}\n\n"
                          for number, cue in enumerate(script.cues, 1))


# Cleaning

AD = re.compile(r"""opensubtitles|addic7ed|subscene|podnapisi|yify|\byts\.|subdl\.|tvsubtitles|
    \badvertise\ your\ (?:product|brand) | become\ (?:a\ )?vip\ member | \bsubtitles?\ (?:by|downloaded\ from)\b""", re.IGNORECASE | re.VERBOSE)
# These also occur in what people say, so they count only where credits stand: in the first and the last captions.
CREDIT = re.compile(r"""(?:https?://|www\.)\S+ | \b[\w-]+\.(?:com|org|net|tv)\b | \bsubs?\ by\b |
    ^\W*(?:sync(?:ed|hroni[sz]ed)?|corrected|corrections|encoded|ripped|captioned|captioning|translated|translation)\b[^.!?]*\bby\b |
    \buntertitel(?:ung)?\b.*(?:\b(?:von|der|im\ auftrag)\b|:) | \bsous-titr\w+\ (?:par|:) | \bsubt[ií]tulos\ (?:por|de)\b""", re.IGNORECASE | re.VERBOSE | re.MULTILINE)
CREDITS = 5
TAG = r"(?:<[^<>]*>|\{[^{}]*\})"
DESCRIPTION = re.compile(r"\[[^\[\]]*\]|\([^()]*\)|（[^（）]*）|【[^【】]*】", re.DOTALL)
NAME = re.compile(rf"^((?:{TAG}|[-–‐\s])*)(?=[^:\n]*[^\W\d_])[^\W\d_a-zß-ÿ][^:\na-zß-ÿ]{{1,30}}:(?!\d)\s*", re.MULTILINE)
MUSIC = re.compile(r"[♪♫♬♩]|^[-\s]*#\s")
ENGLISH = [(re.compile(pattern), change) for pattern, change in (
    (r"\bl(?='(?:m|ll|ve|d|s)\b)|(?<![\w'’-])l(?![\w'’-])", "I"), (r"(?<![\w'])lt(?=(?:'s)?\s)", "It"), (r"(?<![\w'])ls(?=\s)", "Is"), (r"(?<![\w'])ln(?=\s)", "In"), (r"(?<![\w'])lf(?=\s)", "If"),
    (r"(?<=[a-z])I(?=[a-z])", "l"), (r"(?<=\w)''|''(?=\w)", '"'))]


def bare(text):
    return re.sub(TAG, "", text)


def tidy(text, english):
    text = re.sub(r"[ \t\u00a0]{2,}", " ", text)
    text = re.sub(r"(?m)^[ \t]+|[ \t]+$", "", text)
    text = re.sub(r"\.{4,}", "...", text)
    if english:
        text = re.sub(r" +([,.!?;:])(?=[\s\"<{]|$)", r"\1", text)  # French puts a space before some of these.
        text = re.sub(r"(?<=[a-z][,!?;])(?=[A-Za-z])", " ", text)
        for pattern, change in ENGLISH:
            text = pattern.sub(change, text)
    return text


def wrap(text, length):
    """Two lines of about the same length instead of one that is too long. Lines in several voices stay."""
    lines = text.split("\n")
    if all(len(bare(line)) <= length for line in lines) or any(re.match(rf"(?:{TAG})*[-–]", line) for line in lines) or re.search(r"\{[^}]*\\(?:pos|move|an[4-9])", text):
        return text
    words = " ".join(lines).split(" ")
    sizes, best = [len(bare(word)) for word in words], None
    count = max(2, -(-(sum(sizes) + len(sizes)) // length))
    if count == 2:
        total = sum(sizes) + len(sizes) - 1
        for at in range(1, len(words)):
            left = sum(sizes[:at]) + at - 1
            pause = 6 if re.search(r"[,.!?;:…]$", bare(words[at - 1])) else 0
            cost = max(left, total - left - 1) - pause
            if best is None or cost < best[0]:
                best = cost, at
        return " ".join(words[:best[1]]) + "\n" + " ".join(words[best[1]:]) if best else text
    made, size = [[]], 0
    for word, width in zip(words, sizes):
        if made[-1] and size + 1 + width > length:
            made.append([])
            size = 0
        made[-1].append(word)
        size += width + 1
    return "\n".join(" ".join(line) for line in made)


def fix_times(cues):
    """No caption overlaps the next one or is gone before it can be read."""
    ordered = sorted((cue for cue in cues if cue.end > cue.start), key=lambda cue: (cue.start, cue.end))
    made = []
    for index, cue in enumerate(ordered):
        after = next((other.start for other in ordered[index + 1:] if other.start > cue.start + .01), None)
        needed = max(1, min(7, len(bare(cue.text)) / 20))
        end = max(cue.end, cue.start + needed) if cue.end - cue.start < needed else cue.end
        if after is not None:
            # A real overlap, such as two people at once, is kept when it is long.
            end = min(end, max(after - .04, cue.start + .3)) if end <= after or cue.end - after < 1 else cue.end
        made.append(cue._replace(end=round(end, 3)))
    return made


def clean(script, model, language):
    english = language in ("eng", "")
    on = lambda name, default=True: model.get(name, default)
    unwanted = [word.strip().casefold() for word in (model.get("remove_containing") or "").split(",") if word.strip()]
    kept = []
    for number, cue in enumerate(script.cues):
        # Signs and karaoke are drawings, not speech.
        if script.form == "ass" and re.search(r"\\p[1-9]|\\k", cue.text):
            kept.append(cue)
            continue
        text, plain = cue.text, bare(cue.text)
        edge = number < CREDITS or number >= len(script.cues) - CREDITS
        if on("remove_ads") and (AD.search(plain) or edge and CREDIT.search(plain)) or any(word in plain.casefold() for word in unwanted):
            continue
        if on("remove_music", False):
            text = "\n".join(line for line in text.split("\n") if not MUSIC.search(bare(line)))
        if on("remove_descriptions", False):
            text = NAME.sub(r"\1", DESCRIPTION.sub("", text))
            text = "\n".join(line for line in text.split("\n") if re.search(r"\w", bare(line)) or MUSIC.search(line) or line in cue.text.split("\n"))
        if on("remove_formatting", False):
            text = bare(text)
        if on("fix_text"):
            text = tidy(text, english)
        text = "\n".join(line for line in text.split("\n") if bare(line).strip(" -–\t"))
        if not bare(text).strip():
            continue
        if model.get("line_length"):
            text = wrap(text, model["line_length"])
        kept.append(cue._replace(text=text))
    if on("fix_times") and script.form != "ass":
        kept = fix_times(kept)
    return script._replace(cues=kept)


# Finding subtitles

def key(language):
    from native_builder import canon, original_language_codes

    return canon(original_language_codes(str(language or "").strip())[0]) if language else ""


class Source(NamedTuple):
    script: Script
    language: str
    index: int | None  # The track in the video, or None for a file beside it.
    title: str


class Video:
    def __init__(self, path, name):
        self.path, self.name = Path(path), name
        ffprobe = shutil.which("ffprobe")
        if not ffprobe or not shutil.which("ffmpeg"):
            raise ValueError("FFmpeg is not installed on this worker")
        result = child_process.run([ffprobe, "-v", "error", *media_ops.INPUT_OPTIONS, "-show_streams", "-of", "json", "-i", str(path)], capture_output=True, timeout=300)
        if result.returncode:
            raise ValueError("This file cannot be read: " + result.stderr.decode("utf-8", "replace").strip()[-500:])
        self.streams = json.loads(result.stdout).get("streams", [])
        self.subtitles = [stream for stream in self.streams if stream.get("codec_type") == "subtitle"]
        self.text = [stream for stream in self.subtitles if stream.get("codec_name") in TEXT]

    def read(self, streams):
        """The scripts of these tracks. One pass over the video for all of them."""
        if not streams:
            return []
        with tempfile.TemporaryDirectory(prefix="noctiflux-subtitles-") as work:
            made = [Path(work) / f"{stream['index']}.{TEXT[stream['codec_name']]}" for stream in streams]
            run(["-i", self.path, *(part for stream, file in zip(streams, made) for part in
                                    ("-map", f"0:{stream['index']}", "-c:s", {"srt": "srt", "ass": "ass", "vtt": "webvtt"}[TEXT[stream["codec_name"]]], file))])
            return [Source(parse(decode(file.read_bytes()), file.suffix[1:]), key(stream.get("tags", {}).get("language")), stream["index"], stream.get("tags", {}).get("title") or "")
                    for stream, file in zip(streams, made)]


def run(arguments):
    command = [shutil.which("ffmpeg"), "-v", "error", "-y", "-nostdin", *media_ops.INPUT_OPTIONS, *map(str, arguments)]
    result = child_process.run(command, stdin=subprocess.DEVNULL, capture_output=True, timeout=None)
    if result.returncode:
        raise ValueError(result.stderr.decode("utf-8", "replace").strip()[-1000:] or "FFmpeg failed")


def beside(provenance):
    """Subtitle files that belong to the original: Film.srt, Film.en.srt and so on."""
    if not provenance:
        return []
    from video_outputs import library_folder

    folder, name = library_folder(provenance)
    stem, found = Path(name).stem, []
    for other, known in sorted(provenance["siblings"].items()):
        form = FILES.get(Path(other).suffix.lower())
        rest = Path(other).stem[len(stem):]
        if not form or not other.startswith(stem) or rest and not rest.startswith("."):
            continue
        path = folder / other
        if path.is_symlink() or native_files.signature(path.stat()) != known or path.stat().st_size > LARGEST:
            continue
        parts = [part for part in rest.split(".") if part]
        language = next((key(part) for part in parts if len(part) in (2, 3, 5) and part.lower() not in ("sdh", "cc", "hi")), "")
        found.append(Source(parse(decode(path.read_bytes()), form), language, None, other))
    return found


def pick(sources, language):
    """The fullest subtitles in a language: forced ones hold only a few captions."""
    fitting = [source for source in sources if source.script.cues and (not language or source.language == key(language))]
    return max(fitting, key=lambda source: len(source.script.cues), default=None)


# Writing into a video

class Added(NamedTuple):
    script: Script
    language: str
    title: str


class ChangeTracks(FileOperation):
    def __init__(self, changed=None, added=()):
        self.changed, self.added = changed or {}, added

    def run(self, src, dst, name):
        video = Video(src, name)
        form = CONTAINERS[Path(name).suffix.lower()]
        inputs, maps, details, number = [], [], [], 0
        with tempfile.TemporaryDirectory(prefix="noctiflux-subtitles-") as work:
            def attach(script):
                file = Path(work) / f"{len(inputs)}.{script.form}"
                file.write_text(render(script), encoding="utf-8")
                inputs.extend(("-i", file))
                return len(inputs) // 2
            for stream in video.streams:
                if stream.get("codec_type") == "data" and form != "matroska":
                    continue
                if stream["index"] in self.changed:
                    script = self.changed[stream["index"]]
                    if not script.cues:
                        continue
                    maps += ["-map", f"{attach(script)}:0"]
                    details += [f"-map_metadata:s:s:{number}", f"0:s:{stream['index']}"]
                    flags = [flag for flag in ("default", "forced", "hearing_impaired", "comment") if stream.get("disposition", {}).get(flag)]
                    details += [f"-disposition:s:{number}", "+".join(flags) or "0"]
                else:
                    maps += ["-map", f"0:{stream['index']}"]
                number += stream.get("codec_type") == "subtitle"
            for item in self.added:
                maps += ["-map", f"{attach(item.script)}:0"]
                details += [f"-metadata:s:s:{number}", f"language={item.language or 'und'}", f"-metadata:s:s:{number}", f"title={item.title}", f"-disposition:s:{number}", "0"]
                number += 1
            codec = ["-c:s", "mov_text"] if form != "matroska" else []
            run(["-i", src, *inputs, *maps, "-map_metadata", "0", "-map_chapters", "0", *details, "-c", "copy", *codec, "-max_interleave_delta", "0", "-f", form, dst])
        return name


def deliver(script, language, title, suffix, model, video, name, variables, source_name, provenance, log):
    """A new track in the video, or a file beside the original."""
    if (model.get("save_as") or "track") == "track":
        if Path(name).suffix.lower() not in CONTAINERS:
            raise ValueError("Subtitle tracks need an MKV, MP4 or MOV file. Save a file instead, or change the container first")
        log(f"Info: Added the subtitle track {title}")
        return ChangeTracks(added=[Added(script, language, title)])
    from music_tools import exists

    with ExitStack() as stack:
        folder, _, filename = native_tmdb.sidecar_folder(stack, name, expand(model.get("destination_path") or "", variables), source_name, provenance, what="subtitle")
        target = f"{Path(filename or name).stem}.{suffix}.{script.form}"
        if not model.get("replace_existing") and exists(folder, target):
            log(f"Info: {target} is already there")
            return 2
        with tempfile.TemporaryDirectory(prefix="noctiflux-subtitles-") as work:
            made = Path(work) / "made"
            made.write_text(render(script), encoding="utf-8")
            native_files.publish_sidecar(made, folder, target)
        log(f"Info: Saved {target}")
    return 1


# The elements

class WriteText(FileOperation):
    def __init__(self, text):
        self.text = text

    def run(self, src, dst, name):
        Path(dst).write_text(self.text, encoding="utf-8")
        return name


def clean_up(model, path, name, log):
    form = FILES.get(Path(name).suffix.lower())
    if form:
        if Path(path).stat().st_size > LARGEST:
            raise ValueError("This subtitle file is too large")
        raw = Path(path).read_bytes()
        before = parse(decode(raw), form)
        parts = Path(name).stem.split(".")
        after = clean(before, model, key(parts[-1]) if len(parts) > 1 and len(parts[-1]) in (2, 3) else "")
        if not before.cues:
            raise ValueError("No subtitles found in this file")
        if after == before:
            log("Info: These subtitles are clean")
            return 2
        log(f"Info: {len(before.cues) - len(after.cues)} of {len(before.cues)} captions removed")
        return WriteText(render(after))
    if Path(name).suffix.lower() not in CONTAINERS:
        raise ValueError("Use this element with an SRT, VTT or ASS file, or with an MKV, MP4 or MOV video")
    video = Video(path, name)
    changed = {}
    for source in video.read(video.text):
        after = clean(source.script, model, source.language)
        if after != source.script:
            changed[source.index] = after
            log(f"Info: Track {source.index} ({source.language or 'unknown language'}): {len(source.script.cues) - len(after.cues)} of {len(source.script.cues)} captions removed")
    if not changed:
        log("Info: The subtitles are clean" if video.text else "Info: This video has no text subtitles")
        return 2
    return ChangeTracks(changed)


STYLES = """[Script Info]
ScriptType: v4.00+
PlayResX: 1920
PlayResY: 1080
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: First,Arial,58,&H00FFFFFF,&H000000FF,&H00000000,&H80000000,0,0,0,0,100,100,0,0,1,3,1,2,60,60,50,1
Style: Second,Arial,48,&H00B4F0FF,&H000000FF,&H00000000,&H80000000,0,0,0,0,100,100,0,0,1,3,1,8,60,60,50,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def simple(text):
    """The words with nothing but italics, which SRT and ASS both know."""
    text = re.sub(r"\{\\i1\}|<i>", "\x01", re.sub(r"\{\\i0\}|</i>", "\x02", text, flags=re.IGNORECASE), flags=re.IGNORECASE)
    return bare(text)


def combine(first, second, layout):
    def words(cue, form):
        text = simple(cue.text)
        return text.replace("\x01", "{\\i1}" if form == "ass" else "<i>").replace("\x02", "{\\i0}" if form == "ass" else "</i>")
    if layout == "top":
        cues = [Cue(cue.start, cue.end, words(cue, "ass"), ("0", f"{style},,0,0,0,,")) for style, script in (("First", first), ("Second", second)) for cue in script.cues]
        return Script("ass", STYLES, sorted(cues, key=lambda cue: (cue.start, cue.extra[1])))
    made, spare = [], sorted(second.cues)
    groups = {}
    ours = sorted(first.cues)
    for other in spare:
        shares = [(min(cue.end, other.end) - max(cue.start, other.start), -index) for index, cue in enumerate(ours) if cue.start < other.end and other.start < cue.end]
        share, index = max(shares, default=(0, 0))
        groups.setdefault(-index if share > .3 * (other.end - other.start) else None, []).append(other)
    for index, cue in enumerate(ours):
        partners = groups.get(index, [])
        made.append(Cue(cue.start, max([cue.end, *(min(other.end, cue.end + 1) for other in partners)]), "\n".join([words(cue, "srt").replace("\n", " "), *(words(other, "srt").replace("\n", " ") for other in partners)]), ("",)))
    made.extend(Cue(other.start, other.end, words(other, "srt"), ("",)) for other in groups.get(None, []))
    made.sort()
    return Script("srt", "", [cue._replace(end=min(cue.end, after.start) if after and after.start > cue.start else cue.end) for cue, after in zip(made, [*made[1:], None])])


def combine_languages(model, path, name, variables, source_name, provenance, log):
    languages = [expand(model.get(setting) or "", variables).strip() for setting in ("first_language", "second_language")]
    if not all(languages) or key(languages[0]) == key(languages[1]):
        raise ValueError("Enter two different languages, such as en and es")
    video = Video(path, name)
    sources = beside(provenance) + video.read(video.text)
    found = [pick(sources, language) for language in languages]
    for language, source in zip(languages, found):
        if source is None:
            log(f"Info: No text subtitles found in {language}")
    if None in found:
        return 2
    title = " + ".join(language.upper() for language in languages)
    if any((stream.get("tags", {}).get("title") or "") == title for stream in video.subtitles) and (model.get("save_as") or "track") == "track":
        log(f"Info: The track {title} is already there")
        return 2
    script = combine(found[0].script, found[1].script, model.get("layout") or "below")
    # An MP4 file cannot hold positions, so both languages would lie on top of each other there.
    if script.form == "ass" and (model.get("save_as") or "track") == "track" and Path(name).suffix.lower() != ".mkv":
        raise ValueError("The second language at the top needs an MKV file. Choose below, or save a file")
    return deliver(script, found[0].language, title, "-".join(language.lower() for language in languages), model, video, name, variables, source_name, provenance, log)


def who_speaks(video, count, log):
    import local_models

    stream = next((stream for stream in video.streams if stream.get("codec_type") == "audio" and stream.get("disposition", {}).get("default")),
                  next((stream for stream in video.streams if stream.get("codec_type") == "audio"), None))
    if stream is None:
        raise ValueError("This video has no sound")
    command = local_models.helper("Label Speakers", "speakers")
    parts, voices = local_models.path("speech-parts", log), local_models.path("speaker-voices", log)
    with tempfile.TemporaryDirectory(prefix=".speakers-", dir=video.path.parent) as work:
        sound = Path(work) / "sound.wav"
        run(["-i", video.path, "-map", f"0:{stream['index']}", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", sound])
        log("Info: Listening for different voices")
        result = child_process.run([*command, str(sound), str(parts / "model.onnx"), str(voices), str(count)], stdin=subprocess.DEVNULL, capture_output=True, timeout=None)
    if result.returncode:
        raise ValueError("The voices could not be told apart: " + result.stderr.decode("utf-8", "replace").strip()[-500:])
    return json.loads(result.stdout.decode().splitlines()[-1])


def label(script, spans, style, names):
    """Each caption gets the voice that speaks for the longest part of it. Numbers follow the order of appearance."""
    order, made, before = {}, [], None
    for cue in script.cues:
        shares = {}
        for start, end, voice in spans:
            if (share := min(end, cue.end) - max(start, cue.start)) > 0:
                shares[voice] = shares.get(voice, 0) + share
        if not shares:
            made.append(cue)
            continue
        voice = order.setdefault(max(shares, key=shares.get), len(order))
        text = cue.text
        if style == "colors":
            color = COLORS[voice % len(COLORS)]
            text = "{\\c&H" + color[4:] + color[2:4] + color[:2] + "&}" + text if script.form == "ass" else f'<font color="#{color}">{text}</font>'
        elif voice != before:
            text = f"{names[voice] if voice < len(names) else f'Speaker {voice + 1}'}: {text}" if style == "names" else "- " + text
        before = voice
        made.append(cue._replace(text=text))
    return script._replace(cues=made), len(order)


def label_speakers(model, path, name, variables, source_name, provenance, log):
    video = Video(path, name)
    language = expand(model.get("language") or "", variables).strip()
    source = pick(video.read(video.text) + beside(provenance), language)
    if source is None:
        log("Info: This video has no text subtitles" + (f" in {language}" if language else "") + ". Transcribe the speech first")
        return 2
    style = model.get("style") or "names"
    spans = who_speaks(video, model.get("speakers") or 0, log)
    script = source.script if source.script.form != "vtt" else source.script._replace(form="srt", head="", cues=[cue._replace(extra=("",)) for cue in source.script.cues])
    script, count = label(script, spans, style, [part.strip() for part in expand(model.get("names") or "", variables).split(",") if part.strip()])
    variables["subtitle.speakers"] = count
    log(f"Info: Found {count} speakers")
    if count < 2:
        log("Info: Only one voice, so there is nothing to label")
        return 2
    if (model.get("save_as") or "track") == "track" and source.index is not None and Path(name).suffix.lower() in CONTAINERS:
        return ChangeTracks({source.index: script})
    return deliver(script, source.language, "Speakers", ".".join(part for part in (language or source.language, "speakers") if part), model, video, name, variables, source_name, provenance, log)


def evaluate(kind, model, path, name, variables, source_name=None, provenance=None, log=lambda message: None):
    """The operation that changes the file, or the number of the output to follow."""
    if kind == CLEAN:
        return clean_up(model, path, name, log)
    return (combine_languages if kind == COMBINE else label_speakers)(model, path, name, variables, source_name, provenance, log)
