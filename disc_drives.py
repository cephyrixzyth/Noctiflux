"""The Discs page: reads DVDs, Blu-ray discs and music CDs as they are put into a drive. Copy-protected discs are left alone."""
import base64
from contextlib import closing
from datetime import date
import glob
import hashlib
from http.client import HTTPException
import json
import logging
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import threading
import time
from urllib.request import Request

import arrivals
import audit_log
import child_process
import disc_films
import disc_image
import feeds
import music_tools
import outbound_guard

STORAGE_SCHEMAS = (
    ("disc_settings", "CREATE TABLE disc_settings(id INTEGER PRIMARY KEY CHECK(id=1), settings TEXT NOT NULL)"),
    ("disc_history", "CREATE TABLE disc_history(id INTEGER PRIMARY KEY, disc TEXT NOT NULL, about TEXT NOT NULL)"),
)
DEFAULTS = {"on": False, "films": "", "music": "", "titles": "longest", "minutes": 20, "format": "flac", "lookup": True, "eject": True}
FORMATS = {"flac": ("flac", ["-c:a", "flac"]), "mp3": ("mp3", ["-c:a", "libmp3lame", "-b:a", "320k", "-id3v2_version", "3"])}
MUSICBRAINZ, COVERS = "https://musicbrainz.org/ws/2", "https://coverartarchive.org"
SECONDS, KEPT = 5, 100
# What a drive says about itself, from linux/cdrom.h.
EJECT, DRIVE_STATUS, DISC_STATUS = 0x5309, 0x5326, 0x5327
EMPTY, OPEN, NOT_READY, LOADED = 1, 2, 3, 4
AUDIO, MIXED = 100, 105

changed = threading.Event()
log = logging.getLogger(__name__)
_lock = threading.Lock()
_running = {}  # What happens to the disc in each drive, by the drive.
_seen = {}  # The drives whose disc has been dealt with.


def setup(con):
    for _, schema in STORAGE_SCHEMAS:
        con.execute(schema.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))


def settings(con):
    row = con.execute("SELECT settings FROM disc_settings WHERE id=1").fetchone()
    return {**DEFAULTS, **(json.loads(row[0]) if row else {})}


# The drives

def drives():
    chosen = os.environ.get("NOCTIFLUX_DISC_DRIVES", "")
    return [path.strip() for path in chosen.split(",") if path.strip()] if chosen else sorted(path for path in glob.glob("/dev/sr*") if stat.S_ISBLK(os.stat(path).st_mode))


def control(drive, request, value=0):
    import fcntl  # Not on Windows, where no drives are found either.

    handle = os.open(drive, os.O_RDONLY | os.O_NONBLOCK)
    try:
        return fcntl.ioctl(handle, request, value)
    finally:
        os.close(handle)


def state_of(drive):
    return control(drive, DRIVE_STATUS, 0x7FFFFFFF)


def has_sound(drive):
    return control(drive, DISC_STATUS) in (AUDIO, MIXED)


def eject(drive):
    control(drive, EJECT)


# Music CDs

def contents(drive):
    """[(first sector, sectors)] of the songs of a CD."""
    if not (tool := shutil.which("cd-paranoia") or shutil.which("cdparanoia")):
        raise ValueError("Reading music CDs needs cd-paranoia, which is not installed")
    result = child_process.run([tool, "-d", drive, "-Q"], stdin=subprocess.DEVNULL, capture_output=True, timeout=300)
    rows = re.findall(r"(?m)^\s*(\d+)\.\s+(\d+) \[[\d:.]+\]\s+(\d+) \[", (result.stderr + result.stdout).decode("utf-8", "replace"))
    if not rows:
        raise ValueError("The songs of this CD cannot be read")
    return tool, [(int(number), int(begin), int(length)) for number, length, begin in rows]


def disc_id(tracks):
    """The name under which MusicBrainz knows a CD: where its songs start, and where the last one ends."""
    starts = {number: begin + 150 for number, begin, _ in tracks}
    text = f"{min(starts):02X}{max(starts):02X}{tracks[-1][1] + tracks[-1][2] + 150:08X}" + "".join(f"{starts.get(number, 0):08X}" for number in range(1, 100))
    return base64.b64encode(hashlib.sha1(text.encode()).digest()).decode().translate(str.maketrans("+/=", "._-"))


def credit(entry):
    return "".join(str(part.get("name", "")) + str(part.get("joinphrase", "")) for part in entry.get("artist-credit") or [] if isinstance(part, dict))


def look_up(key):
    """What MusicBrainz says about a CD, or None when it is not known there."""
    answer = music_tools.ask("MusicBrainz", Request(f"{MUSICBRAINZ}/discid/{key}?inc=artist-credits+recordings&fmt=json", headers=music_tools.agent()))
    for release in (answer or {}).get("releases") or []:
        for medium in release.get("media") or []:
            if any(disc.get("id") == key for disc in medium.get("discs") or []):
                return {"album": release.get("title") or "", "artist": credit(release), "year": str(release.get("date") or "")[:4], "release": release.get("id") or "",
                        "disc": medium.get("position") or 1, "discs": len(release["media"]),
                        "songs": {track.get("position"): (track.get("title") or "", credit(track) or credit(release)) for track in medium.get("tracks") or []}}
    return None


def cover(release, target):
    if not re.fullmatch(r"[0-9a-f-]{36}", release):
        return False
    try:
        with outbound_guard.build_opener().open(Request(f"{COVERS}/release/{release}/front-500", headers=music_tools.agent()), timeout=60) as response:
            raw = response.read(5_000_000)
    except (OSError, HTTPException, ValueError):  # Many releases have no picture.
        return False
    if raw[:3] != b"\xff\xd8\xff" and raw[:8] != b"\x89PNG\r\n\x1a\n":
        return False
    target.write_bytes(raw)
    return True


def clean(text):
    return feeds.file_name(str(text), 0, "")


def save_music(drive, chosen, folder, say, note):
    tool, tracks = contents(drive)
    about = None
    if chosen["lookup"]:
        say("Asking MusicBrainz for the names")
        try:
            about = look_up(disc_id(tracks))
        except ValueError as error:
            note(f"{error}. The songs have only numbers")
        else:
            if about is None:
                note("MusicBrainz does not know this CD. The songs have only numbers")
    about = about or {"album": f"Music CD {date.today().isoformat()}", "artist": "", "year": "", "release": "", "disc": 1, "discs": 1, "songs": {}}
    suffix, coding = FORMATS[chosen["format"]]
    with arrivals.staging(folder) as own:
        arrivals.room(folder, sum(length for _, _, length in tracks) * 2352)
        picture = own / "cover"
        pictured = cover(about["release"], picture)
        base = Path(clean(about["artist"]), clean(about["album"])) if about["artist"] else Path(clean(about["album"]))
        base, files = free_folder(folder, base), []
        for place, (number, _, length) in enumerate(tracks, 1):
            title, artist = about["songs"].get(number) or (f"Track {number:02}", about["artist"])
            say(f"Reading song {place} of {len(tracks)}: {title}")
            sound, made = own / "song.wav", own / "song"
            result = child_process.run([tool, "-q", "-d", drive, str(number), str(sound)], stdin=subprocess.DEVNULL, capture_output=True, timeout=6 * 3600)
            if result.returncode or not sound.is_file() or sound.stat().st_size < length * 2352 * .98:
                raise ValueError(f"Song {number} cannot be read. The CD may be scratched")
            tags = {"title": title, "artist": artist, "album": about["album"], "album_artist": about["artist"], "date": about["year"], "track": f"{number}/{len(tracks)}",
                    "disc": f"{about['disc']}/{about['discs']}" if about["discs"] > 1 else "", "MUSICBRAINZ_ALBUMID": about["release"]}
            disc_films.ffmpeg(["-i", sound, *(["-i", picture, "-map", "0", "-map", "1", "-c:v", "copy", "-disposition:v", "attached_pic", "-metadata:s:v", "comment=Cover (front)"] if pictured else []), *coding,
                               *(part for name, value in tags.items() if value for part in ("-metadata", f"{name}={value}")), "-f", suffix, made])
            sound.unlink()
            name = clean(f"{about['disc']}-{number:02} {title}" if about["discs"] > 1 else f"{number:02} {title}") + "." + suffix
            keep(made, folder / base / name, folder)
            files.append(str(base / name))
    return " - ".join(filter(None, (about["artist"], about["album"]))), files


# Films

def keep(made, target, folder):
    if not arrivals.place(made, target, folder):
        raise ValueError(f"{target.name} is there already")
    made.unlink(missing_ok=True)


def free_folder(folder, wanted):
    """A folder of this name that is not there yet, so that nothing is mixed up."""
    for number in range(1, 100):
        base = wanted if number == 1 else wanted.with_name(f"{wanted.name} ({number})")
        if not os.path.lexists(folder / base):
            return base
    raise ValueError(f"Too many folders are called {wanted.name}")


def save_films(drive, chosen, folder, say, note):
    disc = disc_image.opened(drive)
    try:
        form, found = disc_image.titles(disc)
        titles = disc_image.wanted(found, chosen["titles"], chosen["minutes"])
        if not titles:
            raise ValueError(f"No movie on this disc is {chosen['minutes']} minutes long")
        name = clean(disc_image.tidy_label(disc.label()) or f"{'DVD' if form == 'dvd' else 'Blu-ray'} {date.today().isoformat()}")
        base, files = free_folder(folder, Path(name)), []
        with arrivals.staging(folder) as own:
            for number, title in enumerate(titles, 1):
                size = sum(cell.last - cell.first + 1 for cell in title.parts[1]) * disc_image.SECTOR * 2 if form == "dvd" else disc_image.BlurayCopy(disc, title).size
                arrivals.room(folder, size)
                text = name if len(titles) == 1 else f"{name} - {number:02}"
                about = f"Reading {text}, {disc_films.clock(title.seconds)}"
                say(about)
                disc_films.save(disc, form, title, own / "film", own, text, lambda line: note(line.partition(": ")[2]), lambda share: say(f"{about}: {share:.0%}"))
                keep(own / "film", folder / base / f"{text}.mkv", folder)
                files.append(str(base / f"{text}.mkv"))
        return name, files
    finally:
        disc.close()


# Going through the drives

def remember(database, disc, about):
    with closing(database()) as con, con:
        con.execute("INSERT INTO disc_history(disc,about) VALUES(?,?)", (disc, json.dumps(about)))
        con.execute("DELETE FROM disc_history WHERE id NOT IN (SELECT id FROM disc_history ORDER BY id DESC LIMIT ?)", (KEPT,))


def mark(drive, sound):
    """Something that is the same whenever this disc is put in."""
    if sound:
        return disc_id(contents(drive)[1])
    disc = disc_image.opened(drive)
    try:
        return hashlib.sha256(repr((disc.label(), [(title.key, title.seconds, title.parts) for title in disc_image.titles(disc)[1]])).encode()).hexdigest()
    finally:
        disc.close()


def read(database, drive, stop, again=False):
    say = lambda text: _running[drive].update(now=text)
    notes, about, disc = [], {"at": time.time(), "drive": drive, "name": "", "files": []}, ""
    try:
        with child_process.watching(stop.is_set):
            with closing(database()) as con:
                chosen = settings(con)
            say("Looking at the disc")
            sound = has_sound(drive)
            about["kind"] = "music" if sound else "film"
            disc = mark(drive, sound)
            with closing(database()) as con:
                row = con.execute("SELECT about FROM disc_history WHERE disc=? ORDER BY id DESC LIMIT 1", (disc,)).fetchone()
            if row and not again and json.loads(row[0]).get("files") and not json.loads(row[0]).get("problem"):
                return  # The server was started again with the disc still in the drive, or somebody put it in twice.
            where = chosen["music" if sound else "films"]
            if not where:
                raise ValueError(f"Choose a folder for {'music' if sound else 'movies'} first")
            folder = Path(where)
            arrivals.available(folder)
            about["name"], about["files"] = (save_music if sound else save_films)(drive, chosen, folder.resolve(), say, notes.append)
    except InterruptedError:
        about["problem"] = "Stopped"
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        about["problem"] = "The disc cannot be read. It may be scratched or copy-protected" if isinstance(error, OSError) and error.errno == 5 else str(error)
    except Exception:
        log.exception("The disc in %s could not be read", drive)
        about["problem"] = "This disc led to an unexpected error. See the server's log"
    about.update(notes=notes[:10], seconds=round(time.time() - about["at"]))
    remember(database, disc, about)
    if chosen["eject"] and not about.get("problem"):
        try:
            eject(drive)
        except OSError as error:
            log.info("%s could not be opened: %s", drive, error)


def begin(database, drive, again=False):
    with _lock:
        if drive in _running:
            raise ValueError("This drive is busy")
        stop = threading.Event()
        _running[drive] = {"now": "Starting", "stop": stop}
    _seen[drive] = True

    def work():
        try:
            read(database, drive, stop, again)
        except Exception:
            log.exception("The disc in %s could not be written down", drive)
        finally:
            with _lock:
                _running.pop(drive, None)

    thread = threading.Thread(target=work, name="disc", daemon=True)
    thread.start()
    return thread


def look(database):
    """Start with each disc that was put in since the last look."""
    found = drives()
    for drive in found:
        if drive in _running:
            continue
        try:
            loaded = state_of(drive) == LOADED
        except OSError:
            loaded = False
        if not loaded:
            _seen.pop(drive, None)
        elif drive not in _seen:
            with closing(database()) as con:
                on = settings(con)["on"]
            if on:
                begin(database, drive)


def start(database):
    def work():
        while True:
            try:
                look(database)
            except Exception:
                log.exception("The disc drives could not be looked at")
            changed.wait(SECONDS if drives() else 60)
            changed.clear()
    threading.Thread(target=work, name="discs", daemon=True).start()


# The page

def details(con):
    found = []
    for drive in drives():
        entry = {"drive": drive, "now": (_running.get(drive) or {}).get("now")}
        try:
            entry["state"] = {EMPTY: "empty", OPEN: "open", NOT_READY: "getting ready", LOADED: "a disc is in"}.get(state_of(drive), "unknown")
        except PermissionError:
            entry["problem"] = "Noctiflux may not use this drive. In Docker, add the group that owns it"
        except OSError as error:
            entry["problem"] = str(error.strerror or error)
        found.append(entry)
    return {"settings": settings(con), "drives": found, "history": [json.loads(about) for about, in con.execute("SELECT about FROM disc_history ORDER BY id DESC LIMIT 30").fetchall()]}


def read_settings(data, obj):
    chosen = {}
    for name in ("films", "music"):
        if not isinstance(obj.get(name), str) or len(obj[name]) > 4096:
            raise ValueError("Choose a folder")
        chosen[name] = str(arrivals.check_folder(obj[name].strip(), data)) if obj[name].strip() else ""
    if any(type(obj.get(name)) is not bool for name in ("on", "lookup", "eject")) or obj.get("titles") not in ("longest", "all") or obj.get("format") not in FORMATS:
        raise ValueError("Complete the settings")
    if type(obj.get("minutes")) is not int or not 0 <= obj["minutes"] <= 600:
        raise ValueError("Enter between 0 and 600 minutes")
    if obj["on"] and not chosen["films"] and not chosen["music"]:
        raise ValueError("Choose a folder for movies or for music")
    return {**chosen, **{name: obj[name] for name in ("on", "lookup", "eject", "titles", "format", "minutes")}}


def act(con, database, data, obj, actor, ip):
    action, drive = obj.get("action"), obj.get("drive")
    if action == "save":
        chosen = read_settings(data, obj)
        with con:
            con.execute("INSERT INTO disc_settings(id,settings) VALUES(1,?) ON CONFLICT(id) DO UPDATE SET settings=excluded.settings", (json.dumps(chosen),))
            audit_log.observed(con, "System", "discs", "Saved", "Settings for discs", *actor, ip)
        _seen.clear()
        changed.set()
        return
    if drive not in drives():
        raise ValueError("This drive is no longer there")
    if action == "read":
        con.commit()
        begin(database, drive, again=True)
    elif action == "stop":
        if running := _running.get(drive):
            running["stop"].set()
    elif action == "eject":
        if drive in _running:
            raise ValueError("This drive is busy")
        try:
            eject(drive)
        except OSError as error:
            raise ValueError(f"The drive did not open: {error.strerror or error}") from None
    else:
        raise ValueError("Unknown action")
