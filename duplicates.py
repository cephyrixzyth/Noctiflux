"""Find files that are in the libraries more than once, and remove the ones the administrator picks.

Copies have the same content. Versions are different files of the same film or episode, going by their names.
Two names of one file on the disk (hard links) take no extra space, so they count as one file.
"""
from contextlib import closing
from hashlib import sha256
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
import unicodedata

import audit_log
import child_process
import library_health
import library_inputs
import path_filters
import recycle_bin
from native_files import agent_mappings, remove_verified, signature


STORAGE_SCHEMAS = (
    ("duplicate_settings", """CREATE TABLE duplicate_settings(
        id INTEGER PRIMARY KEY CHECK(id=1), settings TEXT NOT NULL)"""),
    ("duplicate_files", """CREATE TABLE duplicate_files(
        library_id INTEGER NOT NULL, path TEXT NOT NULL, signature TEXT NOT NULL, bytes INTEGER NOT NULL,
        modified REAL NOT NULL, digest TEXT, title TEXT, about TEXT, PRIMARY KEY(library_id,path))"""),
)
DEFAULTS = {"libraries": [], "versions": True, "finished": None}
LISTED = 300
AT_ONCE = 1000
SMALLEST = 1024  # Tiny files, such as empty markers, are often alike on purpose.
EDGE = 1024 * 1024
WAIT_SECONDS = 5
EPISODE = re.compile(r"(?<![a-z0-9])s(\d{1,4})[ ._-]*e(\d{1,4})((?:[ ._-]*-?[ ._-]*e\d{1,4})*)(?!\d)|(?<![a-z0-9])(\d{1,2})x(\d{2,3})(?!\d)", re.I)
YEAR = re.compile(r"(?<!\d)(?<!\dx)((?:19|20)\d\d)(?!\d|p|x\d)", re.I)
# Words that make it something else than another version of the same.
DISTINCT = re.compile(r"(?<![a-z0-9])(sample|trailer|teaser|featurette|interview|scene|deleted|short|behind ?the ?scenes|extended|unrated|uncut|"
                      r"theatrical|remastered|imax|3d|director'?s? ?cut|final cut|special edition|"
                      r"(?:cd|dis[ck]|part|pt) ?\d+)(?![a-z0-9])")
EXTRAS = frozenset(("extras", "featurettes", "trailers", "samples", "sample", "behind the scenes", "deleted scenes",
                    "interviews", "scenes", "shorts", "other", "specials"))

_progress = {}
_running = threading.Lock()
log = logging.getLogger(__name__)


def setup(con):
    for _, schema in STORAGE_SCHEMAS:
        con.execute(schema.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))


def settings(con):
    row = con.execute("SELECT settings FROM duplicate_settings WHERE id=1").fetchone()
    return {**DEFAULTS, **(json.loads(row[0]) if row else {})}


def save(con, values):
    con.execute("""INSERT INTO duplicate_settings(id,settings) VALUES(1,?)
        ON CONFLICT(id) DO UPDATE SET settings=excluded.settings""", (json.dumps(values),))


# What a name says

def plain(text):
    text = unicodedata.normalize("NFKD", text.casefold())
    text = "".join(char for char in text if not unicodedata.combining(char)).replace("&", " and ").replace("'", "")
    return " ".join(re.sub(r"[\W_]+", " ", text).split())


def title(relative):
    """The film or episode a video is, as far as its name tells. None when it doesn't."""
    *folders, name = relative.split("/")
    stem = name.rpartition(".")[0]
    if any(plain(folder) in EXTRAS for folder in folders):
        return None
    if episode := EPISODE.search(stem):
        show = plain(YEAR.sub(" ", stem[:episode.start()]))
        if not show:
            above = [folder for folder in folders if not re.fullmatch(r"(season|series|staffel|s) ?\d+", plain(folder))]
            show = plain(YEAR.sub(" ", above[-1])) if above else ""
        if not show:
            return None
        if episode[1]:
            numbers = [int(number) for number in re.findall(r"\d+", episode[2] + (episode[3] or ""))]
            season = int(episode[1])
        else:
            season, numbers = int(episode[4]), [int(episode[5])]
        key, rest = f"{show} s{season}e{'-'.join(map(str, numbers))}", stem[episode.end():]
    else:
        # The last year counts: a film can have one in its name.
        years = [found for found in YEAR.finditer(stem) if plain(stem[:found.start()])]
        if not years:
            return None
        key, rest = f"{plain(stem[:years[-1].start()])} ({years[-1][1]})", stem[years[-1].end():]
    marks = sorted({" ".join(mark.split()) for mark in DISTINCT.findall(plain(rest))})
    return " ".join([key, *marks])


# Looking

def candidates(root):
    for base, dirs, files, folder in library_inputs.walk(root, on_error=lambda error: None):
        dirs[:] = sorted(name for name in dirs if not path_filters.move_directory(name)
                         and not name.startswith(".noctiflux"))
        for name in sorted(files):
            if name.startswith(".noctiflux"):
                continue
            try:
                info = library_inputs.stat_child(folder, name)
            except FileNotFoundError:
                continue
            if stat.S_ISREG(info.st_mode) and info.st_size >= SMALLEST:
                yield Path(base, name), info


def fingerprint(path, expected, whole):
    """A digest of a file's content, or of its first and last megabyte."""
    digest = sha256()
    with library_inputs.parent_directory(path.parent) as parent, \
            library_inputs.open_file(parent, path.name, expected) as source:
        if whole:
            while block := source.read(EDGE):
                digest.update(block)
        else:
            digest.update(source.read(EDGE))
            source.seek(max(EDGE, os.fstat(source.fileno()).st_size - EDGE))
            digest.update(source.read(EDGE))
        if signature(os.fstat(source.fileno())) != expected:
            raise ValueError("The file changed while it was read")
    return digest.hexdigest()


def describe(path):
    """The picture size, codec and length of a video."""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return None
    try:
        result = child_process.run(
            [ffprobe, "-v", "error", "-select_streams", "V:0", "-show_entries", "stream=width,height,codec_name:format=duration",
             "-of", "json", "file:" + str(path)], stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
        found = json.loads(result.stdout or b"{}")
        stream = (found.get("streams") or [{}])[0]
        return {"width": stream.get("width"), "height": stream.get("height"), "codec": stream.get("codec_name"),
                "seconds": float((found.get("format") or {}).get("duration") or 0) or None}
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def groups(files, key):
    found = {}
    for file in files:
        if (value := key(file)) is not None:
            found.setdefault(value, []).append(file)
    return [group for group in found.values() if len(group) > 1]


def wait_for_turn(database):
    while True:
        with closing(database()) as con:
            if not library_health.busy(con):
                return
        time.sleep(WAIT_SECONDS)


def scan(database):
    """Go through the chosen libraries and replace the earlier findings."""
    with closing(database()) as con:
        chosen = settings(con)
        libraries = [(id_, Path(path)) for id_, path in con.execute("SELECT id,path FROM libraries ORDER BY id").fetchall()
                     if id_ in chosen["libraries"]]
        known = {stamp: (digest, json.loads(about) if about else None) for stamp, digest, about in
                 con.execute("SELECT signature,digest,about FROM duplicate_files").fetchall()}
    files, seen, problems = [], set(), []
    for library, root in libraries:
        _progress["now"] = f"Listing {root}"
        if not root.is_dir():
            problems.append(f"{root} cannot be reached")
            continue
        for path, info in candidates(root):
            if (info.st_dev, info.st_ino) in seen:
                continue
            seen.add((info.st_dev, info.st_ino))
            relative = path.relative_to(root).as_posix()
            files.append(dict(library=library, path=relative, full=path, stamp=signature(info), bytes=info.st_size,
                              modified=info.st_mtime, digest=None, title=None, about=None))

    def read(group, whole, field):
        for file in group:
            previous = known.get(file["stamp"], (None, None))[0]
            if previous:
                file["edge"] = file["digest"] = previous
                continue
            wait_for_turn(database)
            _progress["now"] = f"Reading {file['full']}"
            try:
                file[field] = fingerprint(file["full"], file["stamp"], whole)
            except (OSError, ValueError):
                file[field] = None  # It changed or went away. The next look finds it again.

    for size in groups(files, lambda file: file["bytes"]):
        if all(file["stamp"] in known and known[file["stamp"]][0] for file in size):
            read(size, True, "digest")
            continue
        for file in size:
            known.pop(file["stamp"], None)
        read(size, False, "edge")
        for alike in groups(size, lambda file: file.get("edge")):
            read(alike, True, "digest")
    found = {}
    for group in groups(files, lambda file: file["digest"]):
        found.update({(file["library"], file["path"]): file for file in group})
    alone = {id(file) for file in files if (file["library"], file["path"]) not in found}
    for file in files:
        if id(file) in alone:
            file["digest"] = None
    if chosen["versions"]:
        for file in files:
            if file["path"].rpartition(".")[2].lower() in library_health.VIDEO:
                file["title"] = title(file["path"])
        for group in groups(files, lambda file: file["title"]):
            if len({file["digest"] or file["stamp"] for file in group}) == 1:
                for file in group:
                    file["title"] = None  # The same content under each name is a copy, not a version.
                continue
            for file in group:
                previous = known.get(file["stamp"], (None, None))[1]
                _progress["now"] = f"Reading {file['full']}"
                file["about"] = previous or describe(file["full"])
                file["grouped"] = True
                found[file["library"], file["path"]] = file
    with closing(database()) as con, con:
        con.execute("DELETE FROM duplicate_files")
        con.executemany("INSERT INTO duplicate_files VALUES(?,?,?,?,?,?,?,?)", [
            (file["library"], file["path"], file["stamp"], file["bytes"], file["modified"], file["digest"],
             file["title"] if file.get("grouped") else None, json.dumps(file["about"]) if file["about"] else None)
            for file in found.values()])
        save(con, {**settings(con), "finished": time.time()})
    _progress["problem"] = ". ".join(problems) or None


def start_scan(database):
    if not _running.acquire(blocking=False):
        raise ValueError("The libraries are being searched already")
    _progress.clear()
    _progress["now"] = "Starting"

    def work():
        try:
            scan(database)
        except (OSError, sqlite3.Error, ValueError) as error:
            _progress["problem"] = f"The search stopped early: {error}"
            log.warning("The search for duplicates stopped: %s", error)
        finally:
            _progress.pop("now", None)
            _running.release()

    threading.Thread(target=work, name="duplicates", daemon=True).start()


# What the page shows

def best(kind, files):
    """The file to keep, unless the administrator picks another one."""
    if kind == "copies":
        return min(files, key=lambda file: (file["modified"], len(file["path"]), file["path"]))
    return max(files, key=lambda file: ((file["about"] or {}).get("height") or 0, file["bytes"]))


def found_groups(con):
    names = {id_: (name, path, bool(json.loads(raw).get(recycle_bin.OPTION, 0))) for id_, name, path, raw in
             con.execute("SELECT id,name,path,options FROM libraries").fetchall()}
    files = [dict(library=library, libraryName=names[library][0], path=path, bytes=size, modified=modified, digest=digest,
                  title=text, about=json.loads(about) if about else None, kept=names[library][2])
             for library, path, size, modified, digest, text, about in con.execute(
                 "SELECT library_id,path,bytes,modified,digest,title,about FROM duplicate_files ORDER BY library_id,path").fetchall()
             if library in names]
    result = []
    for kind, field in (("copies", "digest"), ("versions", "title")):
        for group in groups(files, lambda file: file[field]):
            keep = best(kind, group)
            result.append(dict(kind=kind, name=group[0][field] if kind == "versions" else keep["path"].rpartition("/")[2],
                               spare=sum(file["bytes"] for file in group) - keep["bytes"],
                               files=[{**{key: value for key, value in file.items() if key not in ("digest", "title")},
                                       "keep": file is keep} for file in group]))
    result.sort(key=lambda group: (group["kind"] != "copies", -group["spare"], group["name"]))
    return result


def details(con):
    everything = found_groups(con)
    totals = {kind: dict(groups=sum(group["kind"] == kind for group in everything),
                         bytes=sum(group["spare"] for group in everything if group["kind"] == kind))
              for kind in ("copies", "versions")}
    shown = [group for kind in totals for group in [one for one in everything if one["kind"] == kind][:LISTED]]
    return dict(settings=settings(con), totals=totals, groups=shown, now=_progress.get("now"), problem=_progress.get("problem"),
                libraries=[dict(id=id_, name=name) for id_, name in
                           con.execute("SELECT id,name FROM libraries ORDER BY name").fetchall()])


# Removing

def in_use(con, full):
    return con.execute("""SELECT 1 FROM job_sources s JOIN jobs j ON j.id=s.job
        WHERE s.path=? AND j.status NOT IN ('Complete','Failed','Cancelled') LIMIT 1""", (str(full),)).fetchone() is not None


def is_unchanged(full, stamp):
    try:
        with library_inputs.parent_directory(full.parent) as parent:
            return signature(library_inputs.current_file_stat(parent, full.name)) == stamp
    except (OSError, ValueError):
        return False


def remove(con, library, relative):
    """Remove one found file. Another file of its group has to be there still."""
    row = con.execute("""SELECT f.signature,f.digest,f.title,l.path,l.options FROM duplicate_files f
        JOIN libraries l ON l.id=f.library_id WHERE f.library_id=? AND f.path=?""", (library, relative)).fetchone()
    if row is None:
        raise ValueError(f"{relative} is not in the list any more. Look for duplicates again")
    stamp, digest, text, root, options = row
    full = Path(root, *relative.split("/"))
    others = con.execute("""SELECT l.path,f.path,f.signature FROM duplicate_files f JOIN libraries l ON l.id=f.library_id
        WHERE (f.digest=? OR f.title=?) AND NOT (f.library_id=? AND f.path=?)""", (digest, text, library, relative)).fetchall()
    if not any(is_unchanged(Path(base, *other.split("/")), seen) for base, other, seen in others):
        raise ValueError(f"{relative} was not removed, because its other files are gone or have changed")
    take_out(con, root, options, relative, stamp, "Duplicate")
    with con:
        con.execute("DELETE FROM duplicate_files WHERE library_id=? AND path=?", (library, relative))
    return str(full)


def take_out(con, root, options, relative, stamp, why):
    """Move a file of a library to its recycle bin, or delete it when there is none. Only the file that was looked at."""
    full = Path(root, *relative.split("/"))
    if in_use(con, full):
        raise ValueError(f"{relative} was not removed, because a job is using it")
    try:
        # The library is read under its own path here, so its bin is found there too.
        with agent_mappings({root: root}), recycle_bin.using(recycle_bin.context(json.loads(options), root, None)):
            with library_inputs.parent_directory(full.parent) as parent:
                remove_verified(parent, full.name, stamp, logical=full, reason=why)
    except FileNotFoundError:
        pass
    except ValueError as error:
        raise ValueError(f"{relative} was not removed: {error}") from error
    except OSError as error:
        raise ValueError(f"{relative} was not removed: {error.strerror or error}") from error
    return str(full)


def act(con, database, obj, actor, ip):
    action = obj.get("action")
    if action == "search":
        chosen, versions = obj.get("libraries"), obj.get("versions")
        known = {row[0] for row in con.execute("SELECT id FROM libraries").fetchall()}
        if not isinstance(chosen, list) or not chosen or not all(type(id_) is int for id_ in chosen) or not known >= set(chosen):
            raise ValueError("Choose the libraries to look in")
        if type(versions) is not bool:
            raise ValueError("Choose what to look for")
        with con:
            save(con, {**settings(con), "libraries": sorted(set(chosen)), "versions": versions})
        start_scan(database)
        return {}
    if action != "remove":
        raise ValueError("Unknown action")
    files = obj.get("files")
    if (not isinstance(files, list) or not 0 < len(files) <= AT_ONCE or not all(
            isinstance(file, dict) and type(file.get("library")) is int and isinstance(file.get("path"), str) for file in files)):
        raise ValueError(f"Choose 1–{AT_ONCE} files to remove")
    if not _running.acquire(blocking=False):
        raise ValueError("Wait until the search has finished")
    count, problems = 0, []
    try:
        for file in files:
            try:
                removed = remove(con, file["library"], file["path"])
            except ValueError as error:
                problems.append(str(error))
                continue
            count += 1
            with con:
                audit_log.observed(con, "System", "duplicates", "Removed a duplicate", removed, *actor, ip)
    finally:
        _running.release()
    return {"removed": count, "problems": problems[:20]}
