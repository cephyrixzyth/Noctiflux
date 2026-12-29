"""Look for damaged files in libraries, without changing any of them.

One file at a time is read by FFmpeg at the lowest priority. A result is kept with the file's identity, so a
file is read again only when it has changed or its last check is older than the chosen number of days.
"""
from contextlib import closing
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import threading
import time
from zipfile import BadZipFile, LargeZipFile, ZipFile
import zlib

import child_process
import library_inputs
import path_filters
import processing_guards
from native_files import signature


VIDEO = frozenset("mp4 avi mov mkv mpeg mpg mpv m2ts ts wmv webm flv m4v 3gp ogv".split())
AUDIO = frozenset("mp3 wav aac flac ogg m4a m4b wma opus aax".split())
IMAGE = frozenset("jpg jpeg png bmp gif tif tiff webp".split())
ARCHIVE = frozenset("cbz epub zip".split())
CHECKED = VIDEO | AUDIO | IMAGE | ARCHIVE
DEFAULTS = {"libraries": [], "mode": "quick", "days": 90, "sums": False}
# A quick check reads this much at the start, in the middle and at the end.
SAMPLE_SECONDS = 20
LONGEST_CHECK = 12 * 3600
LISTED = 500
IDLE_SECONDS = 600
# Complaints about writing the discarded result, or about timing that players correct by themselves.
HARMLESS = re.compile(r"non[- ]monoton|Application provided invalid|Queue input is backward in time|"
                      r"deprecated pixel format|Last message repeated|co located POCs unavailable|"
                      r"mmco: unref short failure|^Error opening input files? |^Error opening input files: |Could not find codec parameters for stream .*(Attachment|Subtitle)",
                      re.IGNORECASE)

changed = threading.Event()
log = logging.getLogger(__name__)


STORAGE_SCHEMAS = (
    ("library_health_settings", """CREATE TABLE library_health_settings(
        id INTEGER PRIMARY KEY CHECK(id=1), settings TEXT NOT NULL)"""),
    ("library_health", """CREATE TABLE library_health(
        library_id INTEGER NOT NULL, path TEXT NOT NULL, signature TEXT NOT NULL, mode TEXT NOT NULL,
        damaged INTEGER NOT NULL, message TEXT NOT NULL, checked REAL NOT NULL, PRIMARY KEY(library_id,path))"""),
    ("library_health_sums", """CREATE TABLE library_health_sums(
        library_id INTEGER NOT NULL, path TEXT NOT NULL, bytes TEXT NOT NULL, modified TEXT NOT NULL,
        digest TEXT NOT NULL, made REAL NOT NULL, PRIMARY KEY(library_id,path))"""),
)


def setup(con):
    for _, schema in STORAGE_SCHEMAS:
        con.execute(schema.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))


def settings(con):
    row = con.execute("SELECT settings FROM library_health_settings WHERE id=1").fetchone()
    return {**DEFAULTS, **(json.loads(row[0]) if row else {})}


def configure(con, obj):
    saved = settings(con)
    known = {row[0] for row in con.execute("SELECT id FROM libraries").fetchall()}
    chosen = obj.get("libraries", saved["libraries"])
    if not isinstance(chosen, list) or not all(type(id_) is int for id_ in chosen):
        raise ValueError("Choose the libraries to check")
    saved["libraries"] = sorted(known & set(chosen))
    saved["mode"] = obj.get("mode", saved["mode"])
    if saved["mode"] not in ("quick", "full"):
        raise ValueError("Choose a quick or a full check")
    saved["days"] = obj.get("days", saved["days"])
    if type(saved["days"]) is not int or not 1 <= saved["days"] <= 3650:
        raise ValueError("Check each file again after 1–3650 days")
    saved["sums"] = obj.get("sums", saved["sums"])
    if type(saved["sums"]) is not bool:
        raise ValueError("Choose whether to compare checksums")
    con.execute("""INSERT INTO library_health_settings(id,settings) VALUES(1,?)
        ON CONFLICT(id) DO UPDATE SET settings=excluded.settings""", (json.dumps(saved),))


def recheck(con, library, path=None):
    """Forget results, so that the files are read again. Without a path, all of a library's."""
    if type(library) is not int or path is not None and not isinstance(path, str):
        raise ValueError("Choose what to check again")
    for table in ("library_health", "library_health_sums"):
        con.execute(f"DELETE FROM {table} WHERE library_id=?" + (" AND path=?" if path is not None else ""),
                    (library, path) if path is not None else (library,))


def details(con):
    totals = {id_: (count, int(damaged or 0), last) for id_, count, damaged, last in con.execute(
        "SELECT library_id,COUNT(*),SUM(damaged),MAX(checked) FROM library_health GROUP BY library_id").fetchall()}
    libraries, names = [], {}
    for id_, name, path in con.execute("SELECT id,name,path FROM libraries ORDER BY name").fetchall():
        count, damaged, last = totals.get(id_, (0, 0, None))
        names[id_] = name
        libraries.append(dict(id=id_, name=name, path=path, checked=count, damaged=damaged, last=last))
    rows = con.execute("""SELECT library_id,path,message,mode,checked FROM library_health
        WHERE damaged=1 AND library_id IN (SELECT id FROM libraries)
        ORDER BY checked DESC,path LIMIT ?""", (LISTED,)).fetchall()
    return dict(settings=settings(con), libraries=libraries, current=_current.get("file"), problem=_current.get("problem"),
                damaged=[dict(library=id_, libraryName=names[id_], path=path, message=message, mode=mode,
                              checked=checked) for id_, path, message, mode, checked in rows])


def damaged_count(con):
    return con.execute("""SELECT COUNT(*) FROM library_health
        WHERE damaged=1 AND library_id IN (SELECT id FROM libraries)""").fetchone()[0]


_current = {}


# Reading one file

def low_priority():
    """Arguments that let every other program on this machine go first."""
    command = []
    if nice := shutil.which("nice"):
        command += [nice, "-n", "19"]
    if ionice := shutil.which("ionice"):
        command += [ionice, "-c", "3"]
    return command


def decode(path, *, options=(), output=(), timeout=LONGEST_CHECK):
    """What FFmpeg complains about while it decodes the picture and sound of a file."""
    ffmpeg = os.environ.get("NOCTIFLUX_CONVERT_FFMPEG") or shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("FFmpeg is not installed")
    result = child_process.run(
        [*low_priority(), ffmpeg, "-nostdin", "-hide_banner", "-v", "error", "-threads", "1", *options, "-i",
         "file:" + str(path), "-map", "0:v?", "-map", "0:a?", *output, "-f", "null", "-"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=timeout)
    lines = [line.strip() for line in result.stderr[-65536:].decode("utf-8", "replace").splitlines()]
    found = [re.sub(r" @ 0x[0-9a-f]+", "", line) for line in lines if line and not HARMLESS.search(line)]
    if result.returncode and not found:
        found = [f"FFmpeg stopped with code {result.returncode}"]
    return list(dict.fromkeys(found))


def duration(path):
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return None
    result = child_process.run([ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0",
                                "file:" + str(path)], stdin=subprocess.DEVNULL, capture_output=True, timeout=120)
    try:
        return float(result.stdout)
    except ValueError:
        return None


def inspect(path, mode):
    """The complaints about a file. None at all means that it could be read."""
    suffix = path.suffix.lower().lstrip(".")
    if suffix in ARCHIVE:
        try:
            with ZipFile(path) as archive:
                broken = archive.testzip()
        except (BadZipFile, LargeZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError) as error:
            return [f"The archive cannot be read: {error}"]
        return [f"{broken} inside the archive is damaged"] if broken else []
    length = None if mode == "full" or suffix in IMAGE else duration(path)
    if length is None or length <= SAMPLE_SECONDS * 4:
        return decode(path)
    found = []
    for start in (0, length / 2, length - SAMPLE_SECONDS):
        options = ("-ss", f"{start:.3f}") if start else ()
        found += decode(path, options=options, output=("-t", str(SAMPLE_SECONDS)))
    return list(dict.fromkeys(found))


def checksum(path, stop):
    digest = hashlib.blake2b(digest_size=32)
    with path.open("rb") as reader:
        while chunk := reader.read(4 * 1024 * 1024):
            if stop():
                return None
            digest.update(chunk)
        try:  # What was read here should not push other files out of the memory.
            os.posix_fadvise(reader.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
        except (AttributeError, OSError):
            pass
    return digest.hexdigest()


def compare(database, library, relative, path, info, stop):
    """Complain when a file differs from what it was, although nobody has written to it since."""
    found = checksum(path, stop)
    if found is None:
        return []
    size, modified = str(info.st_size), str(info.st_mtime_ns)
    with closing(database()) as con, con:
        known = con.execute("SELECT bytes,modified,digest,made FROM library_health_sums WHERE library_id=? AND path=?", (library, relative)).fetchone()
        if known and tuple(known[:2]) == (size, modified):
            if known[2] != found:
                return [f"The contents have changed since {time.strftime('%Y-%m-%d', time.localtime(known[3]))}, but the file was not saved since then. The disk may be failing. Restore this file from a backup"]
            return []
        con.execute("""INSERT INTO library_health_sums(library_id,path,bytes,modified,digest,made) VALUES(?,?,?,?,?,?)
            ON CONFLICT(library_id,path) DO UPDATE SET bytes=excluded.bytes,modified=excluded.modified,digest=excluded.digest,made=excluded.made""",
                    (library, relative, size, modified, found, time.time()))
    return []


# Going through the libraries

def candidates(root, options, everything=False):
    """Every readable media file of a library, whatever its filters say about processing."""
    for base, dirs, files, folder in library_inputs.walk(root, on_error=lambda error: None):
        dirs[:] = sorted(name for name in dirs if not path_filters.move_directory(name)
                         and not name.startswith(".noctiflux"))
        for name in sorted(files):
            if not everything and name.rpartition(".")[2].lower() not in CHECKED or name.startswith(".noctiflux"):
                continue
            try:
                info = library_inputs.stat_child(folder, name)
            except FileNotFoundError:
                continue
            if stat.S_ISREG(info.st_mode):
                yield Path(base, name), info


def busy(con):
    """Somebody is watching, or the server is about to restart."""
    import maintenance

    return maintenance.draining.is_set() or con.execute(
        "SELECT 1 FROM processing_holds WHERE kind=? LIMIT 1", (processing_guards.WATCHING,)).fetchone() is not None


def being_written(info, now):
    return now - info.st_mtime < 60


def scan_library(database, library, chosen, stop):
    """Check what is due. Returns False when the scan was interrupted and has to be repeated."""
    root = Path(library["path"])
    if not root.is_dir():
        return True
    with closing(database()) as con:
        known = {path: (stamp, mode, checked) for path, stamp, mode, checked in con.execute(
            "SELECT path,signature,mode,checked FROM library_health WHERE library_id=?", (library["id"],)).fetchall()}
    seen = set()
    for path, info in candidates(root, library["options"], chosen["sums"]):
        relative = path.relative_to(root).as_posix()
        seen.add(relative)
        now, stamp = time.time(), signature(info)
        previous = known.get(relative)
        mode = chosen["mode"] + ("+sums" if chosen["sums"] else "")
        if previous and previous[0] == stamp and now - previous[2] < chosen["days"] * 86400 and (
                previous[1].startswith("full") or chosen["mode"] == "quick") and (not chosen["sums"] or previous[1].endswith("+sums")):
            continue
        if being_written(info, now):
            continue
        while not stop():
            with closing(database()) as con:
                if not busy(con):
                    break
            time.sleep(processing_guards.SECONDS)
        if stop():
            return False
        _current["file"] = str(path)
        try:
            found = inspect(path, chosen["mode"]) if path.suffix.lower().lstrip(".") in CHECKED else []
            if chosen["sums"]:
                found = compare(database, library["id"], relative, path, info, stop) + found
                if stop():
                    return False
            if signature(path.stat()) != stamp:
                continue  # It changed while it was read. The next round looks at the new file.
        except FileNotFoundError:
            continue
        except subprocess.TimeoutExpired:
            found = ["The check took too long and was stopped"]
        except OSError as error:
            found = [f"The file cannot be read: {error.strerror or error}"]
        finally:
            _current.pop("file", None)
        with closing(database()) as con, con:
            con.execute("""INSERT INTO library_health(library_id,path,signature,mode,damaged,message,checked)
                VALUES(?,?,?,?,?,?,?) ON CONFLICT(library_id,path) DO UPDATE SET signature=excluded.signature,
                mode=excluded.mode,damaged=excluded.damaged,message=excluded.message,checked=excluded.checked""",
                        (library["id"], relative, stamp, mode, int(bool(found)),
                         "\n".join(found[:5])[:1000], time.time()))
        if found:
            log.warning("%s may be damaged: %s", path, found[0])
    if gone := known.keys() - seen:
        with closing(database()) as con, con:
            for table in ("library_health", "library_health_sums"):
                con.executemany(f"DELETE FROM {table} WHERE library_id=? AND path=?", [(library["id"], path) for path in gone])
    return True


def scan(database, stop=lambda: False):
    with closing(database()) as con:
        chosen = settings(con)
        libraries = [dict(id=id_, path=path, options=json.loads(raw)) for id_, path, raw in
                     con.execute("SELECT id,path,options FROM libraries ORDER BY id").fetchall()
                     if id_ in chosen["libraries"]]
        for table in ("library_health", "library_health_sums"):
            con.execute(f"DELETE FROM {table} WHERE library_id NOT IN (SELECT id FROM libraries)")
        con.commit()
    return all([scan_library(database, library, chosen, stop) for library in libraries])


def start(database):
    def work():
        while True:
            changed.clear()
            try:
                scan(database, changed.is_set)
                _current.pop("problem", None)
            except RuntimeError as error:
                _current["problem"] = str(error)
            except (OSError, sqlite3.Error, ValueError) as error:
                _current["problem"] = f"The last round stopped early: {error}"
                log.warning("The library health scan stopped: %s", error)
            changed.wait(IDLE_SECONDS)

    threading.Thread(target=work, name="library-health", daemon=True).start()
