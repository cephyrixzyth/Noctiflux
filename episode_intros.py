"""Find the opening and the closing credits of an episode by comparing its sound with other episodes in the folder."""
from collections import Counter
from contextlib import ExitStack
from pathlib import Path
import re
import statistics
import struct
import tempfile

import child_process
import fit_size
import media_ops
import native_files
import native_tmdb
from native_files import FileOperation

INTRO = "video.find_intro"
TYPES = {INTRO: ("Find Intro and Credits", 1, 2, 2, "fas fa-forward")}
SAVES = ("chapters", "edl", "both", "nothing")
STEP = 4096 / 3 / 11025  # Seconds between two values of a fingerprint.
WINDOW = 2.6  # Seconds of sound behind one value.
EARLY, LATE = .7, 1.5
ALIKE = 6  # Of 32 bits, this many may differ.
GAP = round(3.5 / STEP)
OPENING, CLOSING = 600, 600  # Seconds at the start and at the end that are compared.
LONGEST = {"intro": 150, "credits": 480}
OTHERS = 4
SUFFIXES = frozenset((".mkv", ".mp4", ".m4v", ".mov", ".avi", ".ts", ".m2ts", ".webm", ".wmv"))
WITH_CHAPTERS = {".mkv": "matroska", ".webm": "webm", ".mp4": "mp4", ".m4v": "mp4", ".mov": "mov"}


def supports(kind, model):
    shortest = model.get("shortest_seconds")
    return (set(model) <= {"save_as", "credits", "shortest_seconds"} and model.get("save_as") in (None, "", *SAVES)
            and type(model.get("credits", True)) is bool and (shortest is None or type(shortest) is int and 5 <= shortest <= 120))


def fingerprint(ffmpeg, path, video, start, seconds):
    from video_outputs import main_audio, source

    with tempfile.TemporaryDirectory(prefix="noctiflux-intro-") as work:
        made = Path(work) / "sound"
        ffmpeg("-ss", f"{start:.3f}", "-t", f"{seconds:.3f}", *source(path), "-map", f"0:{main_audio(video)}", "-ac", 1, "-f", "chromaprint", "-fp_format", "raw", made)
        raw = made.read_bytes()
    return struct.unpack(f"={len(raw) // 4}I", raw[:len(raw) // 4 * 4])


def shared(one, two, shortest, longest):
    """The longest part that both have: (start in one, start in two, length), counted in values."""
    counts, places = Counter(one), {}
    others = Counter(two)
    for index, value in enumerate(two):
        if others[value] <= 5:
            places.setdefault(value, []).append(index)
    votes = Counter(index - other for index, value in enumerate(one) if counts[value] <= 5 for other in places.get(value, ()))
    best = None
    for shift in {near for shift, _ in votes.most_common(12) for near in (shift - 1, shift, shift + 1)}:
        begin, last = None, None
        for index in range(max(0, shift), min(len(one), len(two) + shift) + 1):
            alike = index < len(one) and index - shift < len(two) and (one[index] ^ two[index - shift]).bit_count() <= ALIKE
            if alike:
                begin, last = index if begin is None else begin, index
            if begin is not None and (index - last > GAP or index == min(len(one), len(two) + shift)):
                length = last - begin + 1
                # Silence and a steady hum are alike in every episode, and hardly change.
                if shortest <= length <= longest and len(set(one[begin:last + 1])) > length / 3 and (best is None or length > best[2]):
                    best = begin, begin - shift, length
                begin = last = None
    return best


def natural(name):
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", name.casefold())]


def neighbours(provenance):
    """The episodes that lie closest to this one in the list."""
    from video_outputs import library_folder

    folder, own = library_folder(provenance)
    names = sorted((name for name in {*provenance["siblings"], own} if Path(name).suffix.lower() in SUFFIXES and not name.startswith(".")), key=natural)
    here = names.index(own) if own in names else 0
    for name in sorted((name for name in names if name != own), key=lambda name: abs(names.index(name) - here)):
        path = folder / name
        try:
            if not path.is_symlink() and native_files.signature(path.stat()) == provenance["siblings"][name]:
                yield path
        except OSError:
            continue


def agree(found):
    """What most comparisons say, as (start, end) in seconds."""
    if not found:
        return None
    groups = [[other for other in found if abs(other[0] - one[0]) < 4 and abs(other[1] - one[1]) < 4] for one in found]
    group = max(groups, key=lambda group: (len(group), group[0][1] - group[0][0]))
    return statistics.median(start for start, _ in group), statistics.median(end for _, end in group)


def search(ffmpeg, path, video, provenance, model, log):
    limits = max(5, model.get("shortest_seconds") or 15)
    places = {"intro": (0, min(OPENING, video.seconds / 2))}
    if model.get("credits", True):
        length = min(CLOSING, video.seconds / 2)
        places["credits"] = video.seconds - length, length
    own = {part: fingerprint(ffmpeg, path, video, *place) for part, place in places.items()}
    found, compared = {part: [] for part in places}, 0
    for other in neighbours(provenance):
        child_process.check_cancelled()
        try:
            episode = fit_size.examine(other)
            if not episode.audio or not .5 <= episode.seconds / video.seconds <= 2:
                continue
            for part, (start, _) in places.items():
                length = min(OPENING if part == "intro" else CLOSING, episode.seconds / 2)
                theirs = fingerprint(ffmpeg, other, episode, 0 if part == "intro" else episode.seconds - length, length)
                if match := shared(own[part], theirs, max(1, (limits - WINDOW) / STEP), LONGEST[part] / STEP):
                    begin, end = start + match[0] * STEP, start + (match[0] + match[2] - 1) * STEP + WINDOW
                    # A value is alike already when only a part of its window is, so the edges are a little too wide.
                    found[part].append((begin + EARLY if begin > 1 else 0, end - LATE if end < video.seconds - 2 else video.seconds))
        except ValueError as error:
            log(f"Info: {other.name} cannot be compared: {error}")
            continue
        compared += 1
        if ffmpeg.progress:
            ffmpeg.progress(min(99, 100 * compared / OTHERS))
        if compared == OTHERS:
            break
    if not compared:
        log("Info: There is no other episode in this folder to compare with")
    return {part: span for part, spans in found.items() if (span := agree(spans))}


def outline(spans, chapters, seconds):
    """The old chapters, or none, with room made for what was found. Items are (start, end, title)."""
    named = [(*spans[part], part.title()) for part in ("intro", "credits") if part in spans]
    pieces = chapters or [(0, seconds, None)]
    for start, end, _ in named:
        pieces = [piece for old in pieces for piece in ((old[0], min(old[1], start), old[2]), (max(old[0], end), old[1], old[2])) if piece[1] - piece[0] >= 1]
    credits = spans.get("credits", (seconds,))[0]
    intro = spans.get("intro", (0,))[0]
    labels = [(start, end, title if title is not None else "After the credits" if start > credits else "Before the intro" if "intro" in spans and start < intro else "Episode")
              for start, end, title in pieces]
    return sorted(labels + named)


def escape(text):
    return re.sub(r"([=;#\\\n])", r"\\\1", text)


class AddChapters(FileOperation):
    def __init__(self, ffmpeg, chapters):
        self.ffmpeg, self.chapters = ffmpeg, chapters

    def run(self, src, dst, name):
        from video_outputs import source

        form = WITH_CHAPTERS[Path(name).suffix.lower()]
        with tempfile.TemporaryDirectory(prefix="noctiflux-intro-") as work:
            notes = Path(work) / "chapters"
            notes.write_text(";FFMETADATA1\n" + "".join(f"[CHAPTER]\nTIMEBASE=1/1000\nSTART={round(start * 1000)}\nEND={round(end * 1000)}\ntitle={escape(title)}\n"
                                                        for start, end, title in self.chapters), encoding="utf-8")
            # An MP4 file keeps its old chapters as a text track. The new ones bring their own.
            drop = ["-map", "-0:d"] if form in ("mp4", "mov") else ["-copy_unknown"]
            self.ffmpeg(*source(src), "-f", "ffmetadata", "-i", notes, "-map", "0", *drop, "-map_metadata", "0", "-map_chapters", "1", "-c", "copy", "-f", form, dst)
        return name


def old_chapters(path):
    import json
    import shutil

    raw = child_process.run([shutil.which("ffprobe"), "-v", "error", *media_ops.INPUT_OPTIONS, "-show_chapters", "-of", "json", "-i", str(path)], capture_output=True, timeout=300).stdout
    return [(float(chapter["start_time"]), float(chapter["end_time"]), chapter.get("tags", {}).get("title") or f"Chapter {number}")
            for number, chapter in enumerate(json.loads(raw or b"{}").get("chapters", []), 1)]


def prepare(model, path, name, variables, source_name, provenance, log, cancelled=None, progress=None):
    """The operation that adds chapters, or the number of the output to follow."""
    from video_outputs import Ffmpeg

    if not provenance:
        raise ValueError("Finding the intro needs a file from a library, because it looks at the other episodes in the folder")
    ffmpeg = Ffmpeg(log, cancelled, progress)
    if not ffmpeg.has("chromaprint", "muxers"):
        raise ValueError("Finding the intro needs an FFmpeg build with chromaprint on this worker")
    save = model.get("save_as") or "chapters"
    chapters = old_chapters(path)
    if save in ("chapters", "both"):
        if Path(name).suffix.lower() not in WITH_CHAPTERS:
            raise ValueError("Chapters need an MKV, WebM, MP4 or MOV file. Save an EDL file instead, or change the container first")
        if any(title.casefold() in ("intro", "credits") for *_, title in chapters):
            log("Info: This file has its intro marked already")
            return 2
    video = fit_size.examine(path)
    if not video.audio:
        log("Info: This video has no sound to compare")
        return 2
    spans = search(ffmpeg, path, video, provenance, model, log)
    for part in ("intro", "credits"):
        variables.pop(part + ".start", None), variables.pop(part + ".end", None)
    if not spans:
        log("Info: No shared intro or credits found")
        return 2
    from video_outputs import clock

    for part, (start, end) in spans.items():
        variables[part + ".start"], variables[part + ".end"] = round(start, 2), round(end, 2)
        log(f"Info: {part.title()} from {clock(start)} to {clock(end)}")
    if save in ("edl", "both"):
        with ExitStack() as stack:
            folder, _, filename = native_tmdb.sidecar_folder(stack, name, "", source_name, provenance, what="EDL")
            with tempfile.TemporaryDirectory(prefix="noctiflux-intro-") as work:
                made = Path(work) / "list"
                made.write_text("".join(f"{start:.2f}\t{end:.2f}\t3\n" for start, end in sorted(spans.values())))
                target = Path(filename or name).stem + ".edl"
                native_files.publish_sidecar(made, folder, target)
                log(f"Info: Saved {target}")
    return AddChapters(ffmpeg, outline(spans, chapters, video.seconds)) if save in ("chapters", "both") else 1
