"""Turns the films of a disc, or of an image of one, into MKV files. Picture and sound are not encoded again."""
from contextlib import ExitStack
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

import child_process
import disc_image
import media_ops
import native_files
import native_tmdb
from native_files import FileOperation
from native_variables import expand

EXTRACT = "video.extract_disc"
TYPES = {EXTRACT: ("Extract Movies from Disc Image", 1, 2, 2, "fas fa-compact-disc")}
SETTINGS = {"titles": ("longest", "all"), "minutes": int, "replace_existing": bool, "destination_path": str}
# Streams that start late, such as subtitles, are found only when FFmpeg looks far enough.
LOOK = 200_000_000
FAR = ["-probesize", str(LOOK), "-analyzeduration", "200M"]
UNFIT = ("pcm_dvd", "pcm_bluray", "pcm_s16be", "pcm_s24be")  # Matroska takes them only in another form, which loses nothing.
CODES = {code: row[0] for row in json.loads(Path(__file__).with_name("iso639.json").read_text(encoding="utf-8")) for code in row[:3] if code}


def supports(kind, model):
    for name, value in model.items():
        wanted = SETTINGS.get(name)
        if wanted is None or value is not None and (value not in ("", *wanted) if isinstance(wanted, tuple) else type(value) is not wanted):
            return False
    return 0 <= (model.get("minutes") or 0) <= 600


def ffmpeg(arguments, feed=None):
    """Run FFmpeg, and give it ``feed`` block by block."""
    command = [shutil.which("ffmpeg"), "-v", "error", "-y", *([] if feed else ["-nostdin"]), *map(str, arguments)]
    if feed is None:
        result = child_process.run(command, stdin=subprocess.DEVNULL, capture_output=True, timeout=None)
        code, problems = result.returncode, result.stderr
    else:
        with tempfile.TemporaryFile() as errors:
            process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=errors)
            try:
                try:
                    for block in feed:
                        child_process.check_cancelled()
                        process.stdin.write(block)
                    process.stdin.close()
                except BrokenPipeError:
                    pass
                code = process.wait()
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
            errors.seek(0)
            problems = errors.read()
    if code:
        raise ValueError("The movie could not be saved: " + (problems.decode("utf-8", "replace").strip()[-600:] or "FFmpeg failed"))


def streams(source, raw=None):
    result = child_process.run([shutil.which("ffprobe"), "-v", "error", *FAR, *([] if raw is None else ["-f", "mpegts"]), "-show_streams", "-show_format", "-of", "json", "-i", "pipe:0" if raw is not None else str(source)],
                               **({"stdin": subprocess.DEVNULL} if raw is None else {"input": raw}), capture_output=True, timeout=900)
    return json.loads(result.stdout or b"{}")


def marks(chapters, seconds, name):
    lines = [";FFMETADATA1", "title=" + re.sub(r"([=;#\\])", r"\\\1", name)]
    for number, (start, end) in enumerate(zip(chapters, [*chapters[1:], seconds]), 1):
        lines += ["[CHAPTER]", "TIMEBASE=1/1000", f"START={round(start * 1000)}", f"END={round(max(end, start + .001) * 1000)}", f"title=Chapter {number}"]
    return "\n".join(lines) + "\n"


def described(tracks, present):
    """FFmpeg's options for the tracks of a disc that were found: which, with which language and name."""
    mapping, about, counts = [], [], {"audio": 0, "subtitle": 0}
    for track in tracks:
        for source, codec in present.get(track.number, ()):
            letter, place = track.kind[0], counts[track.kind]
            counts[track.kind] += 1
            mapping += ["-map", source]
            if language := CODES.get(track.language):
                about += [f"-metadata:s:{letter}:{place}", f"language={language}"]
            if track.note:
                about += [f"-metadata:s:{letter}:{place}", f"title={track.note}"]
            about += [f"-disposition:{letter}:{place}", "forced" if track.note == "Forced" else "default" if letter == "a" and place == 0 else "0"]
            if codec in UNFIT:
                about += [f"-c:a:{place}", "flac"]
    return mapping, about


def save(disc, kind, title, target, work, name, log, progress=lambda share: None):
    """Write one title of the disc to ``target`` as MKV."""
    (save_dvd if kind == "dvd" else save_bluray)(disc, title, target, Path(work), name, progress)
    seconds = float(streams(target).get("format", {}).get("duration") or 0)
    if seconds < title.seconds * .97 - 5:
        log(f"Warning: The disc says {clock(title.seconds)}, but only {clock(seconds)} could be read")


def clock(seconds):
    return f"{int(seconds) // 3600}:{int(seconds) // 60 % 60:02}:{int(seconds) % 60:02}"


def save_dvd(disc, title, target, work, name, progress):
    film = work / "film.vob"
    try:
        with film.open("wb") as file:
            copy = disc_image.DvdCopy(disc, title).run(file, lambda share: (child_process.check_cancelled(), progress(share * .7)))
        if not copy.size:
            raise ValueError("This movie is empty")
        found = streams(film).get("streams", [])
        video = next((stream for stream in found if stream.get("codec_type") == "video"), None)
        if video is None:
            raise ValueError("This movie has no picture")
        present, inputs = {}, []
        for stream in found:
            if stream.get("codec_type") == "audio" and stream.get("channels"):
                present.setdefault(int(stream["id"], 16), []).append((f"0:{stream['index']}", stream.get("codec_name")))
        for track in title.tracks:
            if track.kind == "subtitle" and copy.subtitles.get(track.number):
                index = work / f"{track.number}.idx"
                index.write_text(disc_image.index_of(copy, track, (video["width"], video["height"])), encoding="ascii")
                index.with_suffix(".sub").symlink_to(film.name)
                inputs += [*FAR, "-f", "vobsub", "-i", index]
                present[track.number] = [(f"{len(inputs) // 8}:0", "dvd_subtitle")]
        chapters = work / "chapters.txt"
        chapters.write_text(marks(copy.chapters, title.seconds, name), encoding="utf-8")
        known = {track.number for track in title.tracks}
        extra = [disc_image.Track(number, "audio", "") for number in present if number not in known]
        mapping, about = described([*title.tracks, *extra], present)
        ffmpeg(["-fflags", "+genpts", *FAR, "-f", "mpeg", "-i", film, *inputs, "-f", "ffmetadata", "-i", chapters, "-map", f"0:{video['index']}", *mapping, "-map_metadata", len(inputs) // 8 + 1, "-map_chapters", len(inputs) // 8 + 1,
                "-c", "copy", *about, "-max_interleave_delta", "0", "-f", "matroska", target])
        progress(1)
    finally:
        film.unlink(missing_ok=True)


def save_bluray(disc, title, target, work, name, progress):
    copy = disc_image.BlurayCopy(disc, title)
    found = streams(None, copy.start(LOOK // 192 * 192)).get("streams", [])
    video = next((stream for stream in found if stream.get("codec_type") == "video"), None)
    if video is None:
        raise ValueError("This movie has no picture")
    present = {}
    for stream in found:
        if stream.get("codec_type") == "subtitle" or stream.get("codec_type") == "audio" and stream.get("channels"):
            present.setdefault(int(stream["id"], 16), []).append((f"0:{stream['index']}", stream.get("codec_name")))
    chapters = work / "chapters.txt"
    chapters.write_text(marks(title.chapters, title.seconds, name), encoding="utf-8")
    mapping, about = described(title.tracks, present)

    def feed():
        read = 0
        for block in copy.blocks():
            yield block
            read += len(block)
            progress(read / copy.size)

    ffmpeg(["-fflags", "+genpts", *FAR, "-f", "mpegts", "-i", "pipe:0", "-f", "ffmetadata", "-i", chapters, "-map", f"0:{video['index']}", *mapping, "-map_metadata", 1, "-map_chapters", 1,
            "-c", "copy", *about, "-max_interleave_delta", "0", "-f", "matroska", target], feed())


# The element

class ExtractFilm(FileOperation):
    def __init__(self, title, name, log):
        self.title, self.name, self.log = title, name, log

    def run(self, src, dst, name):
        disc = disc_image.opened(src)
        try:
            with tempfile.TemporaryDirectory(prefix=".disc-", dir=Path(dst).parent) as work:
                save(disc, "dvd" if self.title.palette else "bluray", self.title, Path(dst), work, self.name, self.log)
        finally:
            disc.close()
        return f"{self.name}.mkv"


def evaluate(kind, model, path, name, variables, source_name=None, provenance=None, log=lambda message: None):
    from music_tools import exists

    disc = disc_image.opened(path)
    try:
        form, found = disc_image.titles(disc)
        which, minutes = model.get("titles") or "longest", model.get("minutes")
        chosen = disc_image.wanted(found, which, 20 if minutes is None else minutes)
        log(f"Info: {'DVD' if form == 'dvd' else 'Blu-ray'} {disc.label()} with {len(found)} titles: " + ", ".join(clock(title.seconds) for title in found[:40]))
        stem = Path(name).stem
        variables["disc.name"] = disc_image.tidy_label(disc.label()) or stem
        if not chosen:
            log("Info: No title is long enough")
            return 2
        if which == "longest":
            return ExtractFilm(chosen[0], stem, log)
        with ExitStack() as stack:
            folder, _, filename = native_tmdb.sidecar_folder(stack, name, expand(model.get("destination_path") or "", variables), source_name, provenance, what="film")
            stem, saved = Path(filename or name).stem, 0
            for number, title in enumerate(chosen, 1):
                target = f"{stem} - {number:02}.mkv"
                if exists(folder, target) and not model.get("replace_existing"):
                    log(f"Info: {target} is already there")
                    continue
                with tempfile.TemporaryDirectory(prefix=".disc-", dir=Path(path).parent) as work:
                    made = Path(work) / "made"
                    save(disc, form, title, made, work, f"{stem} - {number:02}", log)
                    native_files.publish_sidecar(made, folder, target)
                saved += 1
                log(f"Info: Saved {target}, {clock(title.seconds)}")
        return 1 if saved else 2
    finally:
        disc.close()
