"""Blueprint elements for music: recognize a song by its sound, add ReplayGain, find lyrics, and split an album into tracks."""
from contextlib import ExitStack
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import time
from typing import NamedTuple
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request

import child_process
import loudness
import native_files
import native_tmdb
import outbound_guard
import plugin_settings
from media_ops import MEDIA_FORMATS
from native_variables import expand

RECOGNIZE, GAIN = "audio.recognize", "audio.add_replay_gain"
LYRICS, SPLIT = "lyrics.download", "audio.split_tracks"
TYPES = {
    RECOGNIZE: ("Recognize Song", 1, 2, 2, "fas fa-music"),
    GAIN: ("Add ReplayGain", 1, 2, 2, "fas fa-volume-up"),
    LYRICS: ("Download Lyrics", 1, 2, 2, "fas fa-align-left"),
    SPLIT: ("Split Into Tracks", 1, 2, 2, "fas fa-cut"),
}
PROVIDER = "AcoustID"
ACOUSTID, LRCLIB = "https://api.acoustid.org/v2/lookup", "https://lrclib.net/api/get"
INPUT = ("-protocol_whitelist", "file,pipe", "-format_whitelist", MEDIA_FORMATS + ",ape,wv,tta,dsf")
HEARD = 120  # Seconds that AcoustID compares.
LARGEST_REPLY = 4 * 1024 * 1024
TIMEOUT = 3600
ALBUM_FILES = 200
LOSSLESS = re.compile(r"flac|alac|ape|wavpack|tta|pcm_.+|dsd_.+|truehd|mlp|shorten|wmalossless")
KEPT = {"mp3": ".mp3", "aac": ".m4a", "vorbis": ".ogg", "opus": ".opus"}  # Lossy tracks are cut without encoding them again.
WITH_COVER = (".flac", ".mp3", ".m4a")
SECTOR = 75  # A cue sheet counts in frames of a CD, 75 in a second.
_turn, _last = threading.Lock(), 0.0


def supports(kind, model):
    allowed = {RECOGNIZE: {"write_tags": bool, "certainty": int}, GAIN: {"loudness": int, "album": bool, "replace_existing": bool},
               LYRICS: {"timed_only": bool, "replace_existing": bool, "destination_path": str},
               SPLIT: {"replace_existing": bool, "destination_path": str}}[kind]
    if any(name not in allowed or value is not None and type(value) is not allowed[name] for name, value in model.items()):
        return False
    return 1 <= (model.get("certainty") or 80) <= 100 and -30 <= (model.get("loudness") or -18) <= -5


def tool(name, purpose, setting=None):
    if not (found := setting and os.environ.get(setting) or shutil.which(name)):
        raise ValueError(f"{purpose} needs {name}, which is not installed on this worker")
    return found


def run(command):
    result = child_process.run([str(part) for part in command], stdin=subprocess.DEVNULL, capture_output=True, timeout=TIMEOUT)
    if result.returncode:
        lines = (result.stderr or result.stdout).decode("utf-8", "replace").strip().splitlines()
        raise ValueError(f"{Path(command[0]).name} failed: {lines[-1] if lines else f'code {result.returncode}'}")
    return result.stdout


class Sound(NamedTuple):
    codec: str
    rate: int
    seconds: float
    tags: dict
    chapters: list


def examine(path):
    data = json.loads(run([tool("ffprobe", "Reading music"), "-v", "error", *INPUT, "-show_format", "-show_streams", "-show_chapters", "-of", "json", "-i", path]))
    stream = next((stream for stream in data["streams"] if stream.get("codec_type") == "audio"), None)
    if stream is None:
        raise ValueError("This file has no sound")
    tags = {name.casefold(): value for part in (stream, data["format"]) for name, value in part.get("tags", {}).items()}
    return Sound(stream["codec_name"], int(stream.get("sample_rate") or 0), float(data["format"].get("duration") or stream.get("duration") or 0),
                 tags, data.get("chapters") or [])


def ask(service, request):
    """The JSON reply, or None when the service knows nothing about it."""
    for attempt in range(4):
        child_process.check_cancelled()
        try:
            with outbound_guard.build_opener().open(request, timeout=30) as response:
                answer = json.loads(response.read(LARGEST_REPLY))
            if not isinstance(answer, dict):
                raise ValueError("unexpected reply")
            return answer
        except HTTPError as error:
            with error:
                if error.code == 404:
                    return None
                if error.code in (429, 502, 503, 504) and attempt < 3:
                    wait = error.headers.get("Retry-After") or ""
                    time.sleep(min(int(wait) if wait.isdigit() else 2 ** attempt, 60))
                    continue
                try:
                    detail = json.loads(error.read(64 * 1024))
                    detail = (detail.get("error") or {}).get("message") or detail.get("message") or ""
                except (OSError, HTTPException, ValueError, AttributeError):
                    detail = ""
                raise ValueError(f"{service} answered with HTTP {error.code}" + (f": {str(detail)[:300]}" if detail else "")) from None
        except (OSError, HTTPException, ValueError) as error:
            raise ValueError(f"{service} could not be reached: {outbound_guard.reason(error)}") from None


def agent():
    from maintenance import VERSION

    return {"User-Agent": f"Noctiflux v{VERSION} (https://github.com/cephyrixzyth/noctiflux)", "Accept": "application/json"}


# Recognize a song

def fingerprint(path):
    raw = run([tool("ffmpeg", "Recognizing music"), "-v", "error", "-nostdin", *INPUT, "-i", path, "-map", "0:a:0", "-t", HEARD, "-f", "chromaprint", "-fp_format", "base64", "-"])
    return raw.decode("ascii").strip()


def plain(text):
    return re.sub(r"[\W_]+", "", str(text or "").casefold())


def choose(results, certainty, sound):
    """The best recording. Several can share one sound, so what the file says about itself decides between them."""
    found = []
    for result in results if isinstance(results, list) else []:
        score = float(result.get("score") or 0)
        for recording in result.get("recordings") or []:
            if score * 100 < certainty or not recording.get("title") or not recording.get("artists"):
                continue
            artist = "".join(str(part.get("name", "")) + str(part.get("joinphrase", "")) for part in recording["artists"])
            groups = recording.get("releasegroups") or []
            album = max(groups, key=lambda group: (plain(group.get("title")) == plain(sound.tags.get("album")), group.get("type") == "Album",
                                                   not group.get("secondarytypes")), default={})
            fits = ((plain(recording["title"]) == plain(sound.tags.get("title"))) + (plain(artist) == plain(sound.tags.get("artist")))
                    + (bool(album) and plain(album.get("title")) == plain(sound.tags.get("album"))))
            apart = abs(float(recording.get("duration") or sound.seconds) - sound.seconds)
            found.append(((round(score, 2), fits, apart < 7, len(groups)), {
                "title": recording["title"], "artist": artist, "album": album.get("title") or "", "music_brainz_track_id": recording.get("id") or "",
                "music_brainz_release_group_id": album.get("id") or ""}, score))
    return max(found, key=lambda entry: entry[0], default=None)


def recognize(model, path, variables, log):
    global _last
    key = (plugin_settings.current(PROVIDER).get("api_key") or "").strip()
    if not key:
        raise ValueError(f"Enter an API key for {PROVIDER} under Integrations")
    sound = examine(path)
    if sound.seconds < 10:
        log("Info: This is too short to recognize")
        return 2
    body = {"client": key, "format": "json", "duration": int(sound.seconds), "fingerprint": fingerprint(path), "meta": "recordings releasegroups compress"}
    with _turn:  # The service allows three requests in a second.
        time.sleep(max(0, _last + .4 - time.monotonic()))
        _last = time.monotonic()
    answer = ask(PROVIDER, Request(ACOUSTID, urlencode(body).encode(), agent())) or {}
    best = choose(answer.get("results"), model.get("certainty") or 80, sound)
    if best is None:
        log("Info: This song is not known")
        return 2
    _, fields, score = best
    fields = {name: value for name, value in fields.items() if value}
    log(f"Info: {fields['artist']} - {fields['title']}" + (f" ({fields['album']})" if "album" in fields else "") + f", {score:.0%} certain")
    variables.update({"audio." + name: fields.get(name, "") for name in ("title", "artist", "album")})
    if model.get("write_tags") is False:
        return 1
    from native_convert import AUDIO_TAGGER, ConvertOperation
    return ConvertOperation(AUDIO_TAGGER, fields)


# ReplayGain

def hear(path):
    result = child_process.run(loudness.command(tool("ffmpeg", "Adding ReplayGain"), str(path), INPUT), capture_output=True, timeout=TIMEOUT)
    if result.returncode:
        raise ValueError("The loudness could not be measured: " + result.stderr.decode("utf-8", "replace").strip()[-300:])
    return loudness.read(result.stdout, result.stderr)


def write_gain(path, tags):
    from native_convert import audio_helper

    result = child_process.run([*map(str, audio_helper()), "replay-gain", str(path)], input=json.dumps(tags).encode(), capture_output=True, timeout=TIMEOUT)
    if result.returncode:
        raise ValueError("ReplayGain cannot be added to this kind of file")


class AddReplayGain(native_files.FileOperation):
    def __init__(self, target, others=None):
        self.target, self.others = target, others

    def run(self, src, dst, name):
        with tempfile.TemporaryDirectory(prefix=".gain-", dir=Path(dst).parent) as work:
            own = Path(work) / ("0" + Path(name).suffix.lower())
            shutil.copyfile(src, own)
            album = self.others(Path(work)) if self.others else []
            sounds = [hear(song) for song in (own, *album)]
            song = loudness.gain(self.target, sounds[0])
            if song is None:
                raise ValueError("Nothing can be heard in this song, so its loudness cannot be measured")
            tags = {"ReplayGainTrackGain": song, "ReplayGainTrackPeak": 10 ** (sounds[0].peak / 20)}
            if self.others:
                tags |= {"ReplayGainAlbumGain": loudness.gain(self.target, *sounds), "ReplayGainAlbumPeak": 10 ** (max(sound.peak for sound in sounds) / 20)}
            write_gain(own, tags)
            os.replace(own, dst)
        return name


def neighbours(provenance, name, log):
    """Copies of the other files of the album. They stay as they are while they are measured."""
    suffix = Path(name).suffix.lower()

    def copies(work):
        local, prefix = native_files.mapping(provenance["root"])
        parts = native_files.relative_parts(provenance["relative"])
        others = {other: known for other, known in sorted(provenance["siblings"].items())
                  if Path(other).suffix.lower() == suffix and other != parts[-1]}
        if len(others) > ALBUM_FILES:
            raise ValueError(f"This folder holds more than {ALBUM_FILES} songs, so it is not an album")
        made = []
        with native_files.directory_fd(local) as base, ExitStack() as stack:
            library = native_files.descend(base, prefix, stack)[-1]
            folder = native_files.descend(library, parts[:-1], stack)[-1]
            for number, (other, known) in enumerate(others.items(), 1):
                child_process.check_cancelled()
                copy = work / f"{number}{suffix}"
                try:
                    with native_files.checked_file(folder, other, known) as reader, copy.open("wb") as output:
                        shutil.copyfileobj(reader, output)
                    made.append(copy)
                except (OSError, ValueError):
                    log(f"Info: {other} has changed or is gone, so it does not count for the album")
        log(f"Info: Measuring an album of {len(made) + 1} songs")
        return made
    return copies


def add_gain(model, path, name, provenance, log):
    album = bool(model.get("album"))
    if album and not provenance:
        raise ValueError("Album gain needs a file from a library, because it looks at the other songs in the folder")
    if not model.get("replace_existing"):
        tags = examine(path).tags
        if "replaygain_track_gain" in tags and (not album or "replaygain_album_gain" in tags):
            log("Info: This file has ReplayGain already")
            return 2
    return AddReplayGain(model.get("loudness") or -18, neighbours(provenance, name, log) if album else None)


# Lyrics

def find_lyrics(model, path, name, variables, source_name, provenance, log):
    sound = examine(path)
    title = sound.tags.get("title") or variables.get("audio.title")
    artist = sound.tags.get("artist") or variables.get("audio.artist")
    album = sound.tags.get("album") or variables.get("audio.album")
    if not title or not artist:
        log("Info: This file does not say which song it is")
        return 2
    original = Path(provenance["relative"] if provenance else source_name or name)
    with ExitStack() as stack:
        folder, _, _ = native_tmdb.sidecar_folder(stack, name, expand(model.get("destination_path") or "", variables), source_name, provenance, what="lyrics")
        if not model.get("replace_existing"):
            for target in (original.stem + ".lrc", original.stem + ".txt"):
                if exists(folder, target):
                    log(f"Info: {target} is already there")
                    return 2
        search = {"track_name": str(title), "artist_name": str(artist)}
        if 1 <= sound.seconds <= 3600:
            search["duration"] = round(sound.seconds)
        answer = None
        for extra in ([{"album_name": str(album)}] if album else []) + [{}]:
            answer = answer or ask("LRCLIB", Request(LRCLIB + "?" + urlencode({**search, **extra}), headers=agent()))
        answer = answer or {}
        timed, words = answer.get("syncedLyrics"), None if model.get("timed_only") else answer.get("plainLyrics")
        if not (timed or words):
            log("Info: This song has no words" if answer.get("instrumental") else "Info: No lyrics found")
            return 2
        target = original.stem + (".lrc" if timed else ".txt")
        save(folder, target, str(timed or words).strip().encode() + b"\n")
        log(f"Info: Saved {target}")
        return 1


def exists(folder, name):
    try:
        os.stat(name, dir_fd=folder, follow_symlinks=False)
        return True
    except FileNotFoundError:
        return False


def save(folder, name, raw):
    if not native_files.leaf(name):
        raise ValueError("The file name cannot be used for lyrics")
    from subtitle_download import write
    write(folder, name, raw)


# Split an album

class Track(NamedTuple):
    number: int
    title: str
    artist: str
    start: float
    end: float | None


class Album(NamedTuple):
    title: str
    artist: str
    date: str
    genre: str
    tracks: list


def decode(raw):
    for encoding in ("utf-16",) if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ValueError("This cue sheet cannot be read")


def read_cue(text, name):
    """The part of a cue sheet that describes the file ``name``."""
    about, files = {}, []
    for line in text.splitlines():
        command, _, rest = line.strip().partition(" ")
        command, rest = command.upper(), rest.strip()
        quoted = re.match(r'"(.*?)"(?:\s|$)', rest)
        value = quoted[1] if quoted else rest
        if command == "FILE":
            files.append((quoted[1] if quoted else rest.rpartition(" ")[0] or rest, []))
        elif command == "TRACK" and files:
            number, _, kind = rest.partition(" ")
            if not number.isdigit():
                raise ValueError("This cue sheet is damaged")
            files[-1][1].append({"number": int(number), "sound": kind.strip().upper() in ("", "AUDIO")})
        elif command == "INDEX" and files and files[-1][1]:
            place = re.fullmatch(r"0*1\s+(\d+):(\d{1,2}):(\d{1,2})", rest)
            if place:
                minutes, seconds, frames = map(int, place.groups())
                files[-1][1][-1]["start"] = minutes * 60 + seconds + frames / SECTOR
        elif command in ("TITLE", "PERFORMER"):
            (files[-1][1][-1] if files and files[-1][1] else about)[command] = value
        elif command == "REM" and (remark := re.match(r'(DATE|GENRE)\s+"?([^"]*)"?$', rest, re.I)):
            about[remark[1].upper()] = remark[2].strip()
    named = [entry for entry in files if Path(entry[0].replace("\\", "/")).name.casefold() == name.casefold()]
    chosen = named or (files if len(files) == 1 else [])
    if not chosen:
        return None
    rows = [row for row in chosen[0][1] if "start" in row]
    if any(after["start"] <= before["start"] for before, after in zip(rows, rows[1:])):
        raise ValueError("The tracks of this cue sheet are not in order")
    ends = [row["start"] for row in rows[1:]] + [None]
    tracks = [Track(row["number"], row.get("TITLE", ""), row.get("PERFORMER") or about.get("PERFORMER", ""), row["start"], end)
              for row, end in zip(rows, ends) if row["sound"]]
    return Album(about.get("TITLE", ""), about.get("PERFORMER", ""), about.get("DATE", ""), about.get("GENRE", ""), tracks)


def find_album(path, name, source_fd, filename, log):
    if source_fd is not None:
        from library_inputs import list_directory
        names = [entry for entry in sorted(list_directory(source_fd)) if entry.lower().endswith(".cue")]
        own = [entry for entry in names if entry.casefold() in (f"{Path(filename).stem}.cue".casefold(), f"{filename}.cue".casefold())]
        for entry in [*own, *(entry for entry in names if entry not in own)]:
            with os.fdopen(os.open(entry, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=source_fd), "rb") as reader:
                text = decode(reader.read(1024 * 1024))
            # A sheet with another name only counts when it names this file.
            if entry in own or Path(filename).name.casefold() in text.casefold():
                if album := read_cue(text, filename):
                    log(f"Info: Using {entry}")
                    return album
    sound = examine(path)
    if sheet := sound.tags.get("cuesheet"):
        log("Info: Using the cue sheet inside the file")
        return read_cue("FILE \"\" WAVE\n" + sheet if "FILE" not in sheet else sheet, name)
    log("Info: Using the chapters of this file" if sound.chapters else "Info: No cue sheet or chapters found")
    tracks = [Track(number, chapter.get("tags", {}).get("title", ""), sound.tags.get("artist", ""), float(chapter["start_time"]), float(chapter["end_time"]))
              for number, chapter in enumerate(sound.chapters, 1)]
    return Album(sound.tags.get("album") or sound.tags.get("title", ""), sound.tags.get("album_artist") or sound.tags.get("artist", ""),
                 sound.tags.get("date", ""), sound.tags.get("genre", ""), tracks)


def file_name(track, count, suffix):
    title = re.sub(r'[\x00-\x1f<>:"/\\|?*{}]+', "_", track.title).strip(" .")[:120]
    return f"{track.number:0{max(2, len(str(count)))}d}" + (f" - {title}" if title else "") + suffix


def cut(path, target, sound, album, track):
    lossless = bool(LOSSLESS.fullmatch(sound.codec))
    command = [tool("ffmpeg", "Splitting music"), "-v", "error", "-nostdin"]
    tags = {"title": track.title, "artist": track.artist, "album": album.title, "album_artist": album.artist, "date": album.date, "genre": album.genre,
            "track": f"{track.number}/{max(track.number for track in album.tracks)}"}
    # What describes the whole file is wrong for a part of it.
    gone = ("cuesheet", "encoder", "tracktotal", "totaltracks", "log", *(name for name in sound.tags if name.startswith(("replaygain_", "r128_"))))
    if lossless:
        start = round(track.start * sound.rate)
        end = "" if track.end is None else f":end_sample={round(track.end * sound.rate)}"
        command += [*INPUT, "-i", path, "-map", "0:a:0", "-af", f"atrim=start_sample={start}{end},asetpts=PTS-STARTPTS", "-c:a", "flac"]
        if sound.codec.startswith("dsd"):
            command += ["-ar", 176400]
    else:
        length = [] if track.end is None else ["-t", f"{track.end - track.start:.6f}"]
        command += ["-ss", f"{track.start:.6f}", *length, *INPUT, "-i", path, "-map", "0:a:0", "-c:a", "copy"]
    if target.suffix in WITH_COVER:
        command += ["-map", "0:v?", "-c:v", "copy", "-disposition:v", "attached_pic"]
    where = "-metadata:s:a:0" if target.suffix in (".ogg", ".opus") else "-metadata"
    command += ["-map_chapters", "-1", *(part for name in gone for part in (where, f"{name}=")),
                *(part for name, value in tags.items() if value for part in (where, f"{name}={value}"))]
    run([*command, "-y", target])


def split(model, path, name, variables, source_name, provenance, log):
    with ExitStack() as stack:
        folder, source_fd, filename = native_tmdb.sidecar_folder(stack, name, expand(model.get("destination_path") or "", variables),
                                                                 source_name, provenance, what="track")
        album = find_album(path, name, source_fd, filename, log)
        if album is None or len(album.tracks) < 2:
            log("Info: There is nothing to split")
            return 2
        sound = examine(path)
        if sound.seconds and album.tracks[-1].start >= sound.seconds:
            raise ValueError("The cue sheet belongs to a longer file than this one")
        suffix = ".flac" if LOSSLESS.fullmatch(sound.codec) else KEPT.get(sound.codec)
        if not suffix:
            raise ValueError(f"Files with {sound.codec} sound cannot be split. Convert the file to FLAC or MP3 first")
        written = 0
        with tempfile.TemporaryDirectory(prefix=".tracks-", dir=Path(path).parent) as work:
            for track in album.tracks:
                target = file_name(track, len(album.tracks), suffix)
                if exists(folder, target) and not model.get("replace_existing"):
                    log(f"Info: {target} is already there")
                    continue
                made = Path(work) / ("track" + suffix)
                cut(path, made, sound, album, track)
                native_files.publish_sidecar(made, folder, target)
                made.unlink()
                written += 1
                log(f"Info: Saved {target}")
        return 1 if written else 2


def evaluate(kind, model, path, name, variables, source_name=None, provenance=None, log=lambda message: None):
    """The operation that changes the file, or the number of the output to follow."""
    path = Path(path)
    if kind == RECOGNIZE:
        return recognize(model, path, variables, log)
    if kind == GAIN:
        return add_gain(model, path, name, provenance, log)
    return (find_lyrics if kind == LYRICS else split)(model, path, name, variables, source_name, provenance, log)
