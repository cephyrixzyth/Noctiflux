"""An index of what is in the libraries: search in names and texts, statistics, saved searches and pictures that look alike.

The index is a file of its own beside the server's data. It can be deleted at any time and is then built again,
so it is in no backup and does not move to PostgreSQL. Only the settings and saved searches are in the server's database.
"""
from contextlib import closing
from html import unescape
import io
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import threading
import time
from zipfile import BadZipFile, LargeZipFile, ZipFile
import zlib

import audit_log
import child_process
import duplicates
import library_health
from native_files import signature
import picture_contents
import processing_guards

STORAGE_SCHEMAS = (
    ("explore_settings", "CREATE TABLE explore_settings(id INTEGER PRIMARY KEY CHECK(id=1), settings TEXT NOT NULL)"),
    ("explore_searches", "CREATE TABLE explore_searches(name TEXT PRIMARY KEY, search TEXT NOT NULL)"),
    ("explore_people", "CREATE TABLE explore_people(name TEXT PRIMARY KEY, marks TEXT NOT NULL)"),
)
VERSION = 2
SCHEMA = f"""
    PRAGMA journal_mode=WAL;
    CREATE TABLE files(id INTEGER PRIMARY KEY, library INTEGER NOT NULL, path TEXT NOT NULL, stamp TEXT NOT NULL, bytes INTEGER NOT NULL,
        modified REAL NOT NULL, found REAL NOT NULL, kind TEXT NOT NULL, facts TEXT, texted INTEGER NOT NULL DEFAULT 0, pictured INTEGER NOT NULL DEFAULT 0,
        thinged INTEGER NOT NULL DEFAULT 0, faced INTEGER NOT NULL DEFAULT 0,
        UNIQUE(library,path));
    CREATE VIRTUAL TABLE words USING fts5(name, body, tokenize="unicode61 remove_diacritics 2");
    CREATE TABLE looks(file INTEGER NOT NULL, spot INTEGER NOT NULL, look BLOB NOT NULL, PRIMARY KEY(file,spot)) WITHOUT ROWID;
    CREATE TABLE alike(place INTEGER NOT NULL, file INTEGER NOT NULL, near INTEGER NOT NULL, PRIMARY KEY(place,file)) WITHOUT ROWID;
    CREATE TABLE pictures(file INTEGER PRIMARY KEY, raw BLOB);
    CREATE TABLE days(day TEXT NOT NULL, library INTEGER NOT NULL, files INTEGER NOT NULL, bytes INTEGER NOT NULL, PRIMARY KEY(day,library)) WITHOUT ROWID;
    {picture_contents.SCHEMA}
    PRAGMA user_version={VERSION};
"""
RAW = frozenset("cr2 cr3 nef nrw arw srf sr2 dng raf orf rw2 pef srw 3fr erf kdc mrw x3f iiq".split())
KINDS = {"video": library_health.VIDEO, "audio": library_health.AUDIO, "image": library_health.IMAGE | {"jxl", "heic", "heif", "avif", "svg"} | RAW,
         "document": frozenset("pdf doc docx odt rtf txt md xls xlsx ods csv ppt pptx odp htm html".split()),
         "book": frozenset("epub mobi azw azw3 cbz cbr fb2".split()), "subtitle": frozenset("srt vtt ass ssa sub idx sup".split()),
         "archive": frozenset("zip rar 7z tar gz bz2 xz zst iso".split())}
KIND = {suffix: kind for kind, suffixes in KINDS.items() for suffix in suffixes}
PLAIN = frozenset("txt md csv srt vtt ass ssa htm html".split())
PACKED = {"docx": r"word/(document|header\d*|footer\d*|footnotes|comments)\.xml", "pptx": r"ppt/(slides|notesSlides)/[^/]+\.xml", "xlsx": r"xl/sharedStrings\.xml",
          "odt": r"content\.xml", "ods": r"content\.xml", "odp": r"content\.xml", "epub": r".*\.x?html?"}
# Finding things and faces is the choice of the administrator.
DEFAULTS = {"libraries": [], "texts": True, "alike": True, "things": False, "faces": False}
AGAIN = 6 * 3600
LONGEST_TEXT = 2_000_000
LISTED, GROUPS, PER_ACTION = 200, 200, 1000
FRAMES = 10
# How many of the 128 marks of a picture may differ, and how many pictures of a video have to be alike.
NEAR, ENOUGH = 10, .7
TEXTS = {"name": None, "folder": None, "extension": None, "kind": None, "codec": "codec", "sound": "sound", "languages": "languages", "subtitles": "subtitles", "hdr": "hdr",
         "camera": "camera", "artist": "artist", "album": "album", "genre": "genre", "title": "title", "shows": None, "person": None}
NUMBERS = {"size": "f.bytes/1000000.0", "height": "json_extract(f.facts,'$.height')", "width": "json_extract(f.facts,'$.width')", "minutes": "json_extract(f.facts,'$.seconds')/60.0",
           "bitrate": "f.bytes*8/1000000.0/json_extract(f.facts,'$.seconds')", "channels": "json_extract(f.facts,'$.channels')", "year": "CAST(json_extract(f.facts,'$.year') AS INTEGER)",
           "changed": "(:now-f.modified)/86400.0", "found": "(:now-f.found)/86400.0"}
ORDERS = {"name": "f.path COLLATE NOCASE", "largest": "f.bytes DESC", "smallest": "f.bytes", "newest": "f.modified DESC", "oldest": "f.modified", "found": "f.found DESC,f.path"}

changed = threading.Event()
log = logging.getLogger(__name__)
_progress = {}


def setup(con):
    for _, schema in STORAGE_SCHEMAS:
        con.execute(schema.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))


def settings(con):
    row = con.execute("SELECT settings FROM explore_settings WHERE id=1").fetchone()
    return {**DEFAULTS, **(json.loads(row[0]) if row else {})}


def index(data):
    """The index, made again when it is missing, damaged or from another version."""
    path = Path(data, "explore.db")
    for again in (False, True):
        con = sqlite3.connect(path, timeout=30)
        try:
            con.execute("PRAGMA synchronous=NORMAL")
            version = con.execute("PRAGMA user_version").fetchone()[0]
            if version == VERSION:
                return con
            if version == 0 and not con.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
                try:
                    con.executescript("BEGIN IMMEDIATE;" + SCHEMA.replace("PRAGMA journal_mode=WAL;", "") + "COMMIT;")
                except sqlite3.OperationalError:
                    if con.execute("PRAGMA user_version").fetchone()[0] != VERSION:  # Otherwise somebody else made it at the same time.
                        raise
                con.execute("PRAGMA journal_mode=WAL")
                return con
        except sqlite3.DatabaseError as error:
            con.close()
            if again or isinstance(error, sqlite3.OperationalError):
                raise
        con.close()
        for suffix in ("", "-wal", "-shm"):
            Path(str(path) + suffix).unlink(missing_ok=True)
    raise sqlite3.DatabaseError("The index could not be made")


# Reading a file

def probe(path):
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return {}
    result = child_process.run([*library_health.low_priority(), ffprobe, "-v", "error", "-show_format", "-show_streams", "-of", "json", "file:" + str(path)],
                               stdin=subprocess.DEVNULL, capture_output=True, timeout=120)
    found = json.loads(result.stdout or b"{}")
    streams, form = found.get("streams") or [], found.get("format") or {}
    video = next((entry for entry in streams if entry.get("codec_type") == "video" and not (entry.get("disposition") or {}).get("attached_pic")), {})
    sound = [entry for entry in streams if entry.get("codec_type") == "audio"]
    lower = lambda values: {key.lower(): value for key, value in (values or {}).items()}
    language = lambda kind: ", ".join(dict.fromkeys(lower(entry.get("tags")).get("language", "und") for entry in streams if entry.get("codec_type") == kind))
    tags = {**(lower(sound[0].get("tags")) if sound else {}), **lower(form.get("tags"))}
    data = {entry.get("side_data_type") for entry in video.get("side_data_list") or []}
    year = re.search(r"\b(1[89]\d\d|20\d\d)\b", str(tags.get("date") or tags.get("year") or tags.get("creation_time") or ""))
    facts = {"codec": video.get("codec_name") or (sound[0].get("codec_name") if sound else None), "width": video.get("width"), "height": video.get("height"),
             "seconds": float(form.get("duration") or 0) or None, "sound": ", ".join(dict.fromkeys(entry.get("codec_name") or "?" for entry in sound)) if video else None,
             "channels": max((entry.get("channels") or 0 for entry in sound), default=None), "languages": language("audio") if video else None, "subtitles": language("subtitle"),
             "hdr": ("Dolby Vision" if "DOVI configuration record" in data else {"smpte2084": "HDR", "arib-std-b67": "HLG"}.get(video.get("color_transfer"), "no")) if video else None,
             **{name: str(tags[name])[:300] for name in ("artist", "album", "genre", "title") if tags.get(name)}, "year": int(year[1]) if year else None}
    return {name: value for name, value in facts.items() if value not in (None, "")}


def camera(make, model):
    make, model = str(make or "").strip("\0 "), str(model or "").strip("\0 ")
    return model if make and model.casefold().startswith(make.split()[0].casefold()) else f"{make} {model}".strip()


def picture_facts(path, suffix):
    if suffix not in RAW:
        try:
            from PIL import Image

            with Image.open(path) as picture:
                details = picture.getexif()
                width, height = picture.size
                if details.get(0x0112) in (5, 6, 7, 8):
                    width, height = height, width
                taken = str(details.get_ifd(0x8769).get(0x9003) or details.get(0x0132) or "")
                facts = {"codec": (picture.format or suffix).lower(), "width": width, "height": height, "camera": camera(details.get(0x010F), details.get(0x0110)), "taken": taken[:10].replace(":", "-")}
                return {**{name: value for name, value in facts.items() if value}, **({"year": int(taken[:4])} if taken[:4].isdigit() and int(taken[:4]) else {})}
        except (ImportError, OSError, ValueError, SyntaxError, Warning, *decompression()):
            pass
    if tool := shutil.which("exiftool"):
        result = child_process.run([tool, "-config", "", "-j", "-n", "-ImageWidth", "-ImageHeight", "-Make", "-Model", "-DateTimeOriginal", str(path)], stdin=subprocess.DEVNULL, capture_output=True, timeout=120)
        found = (json.loads(result.stdout or b"[]") or [{}])[0]
        taken = str(found.get("DateTimeOriginal") or "")
        facts = {"codec": suffix, "width": found.get("ImageWidth"), "height": found.get("ImageHeight"), "camera": camera(found.get("Make"), found.get("Model")), "taken": taken[:10].replace(":", "-"),
                 "year": int(taken[:4]) if taken[:4].isdigit() and int(taken[:4]) else None}
        return {name: value for name, value in facts.items() if value}
    return {}


def decompression():
    try:
        from PIL import Image

        return (Image.DecompressionBombError,)
    except ImportError:
        return ()


def read_facts(path, kind):
    suffix = path.suffix.lower().lstrip(".")
    if kind in ("video", "audio"):
        return probe(path)
    return picture_facts(path, suffix) if kind == "image" and suffix != "svg" else {}


def without_marks(text):
    text = re.sub(r"(?is)<(script|style)\b.*?</\1\s*>", " ", text)
    return unescape(re.sub(r"<[^<>]*>", " ", text))


def read_text(path):
    """What is written in a document, as far as it can be read without converting it."""
    suffix = path.suffix.lower().lstrip(".")
    if suffix == "pdf":
        if not (tool := shutil.which("pdftotext")):
            return ""
        result = child_process.run([*library_health.low_priority(), tool, "-q", "-enc", "UTF-8", str(path), "-"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=300)
        return result.stdout[:LONGEST_TEXT].decode("utf-8", "ignore")
    if suffix in PLAIN:
        with path.open("rb") as source:
            raw = source.read(LONGEST_TEXT)
        if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
            text = raw.decode("utf-16", "ignore")
        else:
            try:
                text = raw.decode("utf-8-sig")
            except UnicodeDecodeError as error:
                text = raw.decode("utf-8-sig", "ignore") if error.start > len(raw) - 4 else raw.decode("cp1252", "ignore")
        return without_marks(text) if suffix in ("htm", "html") else text
    if suffix in PACKED:
        texts, left = [], LONGEST_TEXT * 5
        try:
            with ZipFile(path) as archive:
                for entry in archive.infolist():
                    if left > 0 and re.fullmatch(PACKED[suffix], entry.filename, re.I):
                        with archive.open(entry) as source:
                            raw = source.read(left)
                        left -= len(raw)
                        # Words of one paragraph can be spread over several marks.
                        text = re.sub(r"</(?:w:p|a:p|text:p|text:h|si|p|div|h\d|li|td)>|<(?:w:tab|w:br|br)\b[^<>]*>", "\n", raw.decode("utf-8", "ignore"))
                        texts.append(unescape(re.sub(r"<[^<>]*>", "", re.sub(r"(?is)<(script|style)\b.*?</\1\s*>", " ", text))))
        except (BadZipFile, LargeZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError):
            return ""
        return "\n".join(texts)[:LONGEST_TEXT]
    return ""


# What pictures look like

def marks(grey):
    """128 marks for a grey picture of 9 by 9 points: where it gets brighter to the right, and where downwards."""
    value = 0
    for row in range(8):
        for column in range(8):
            here = grey[row * 9 + column]
            value = value << 2 | (grey[row * 9 + column + 1] > here) << 1 | (grey[(row + 1) * 9 + column] > here)
    # An even picture, such as a black one, says nothing.
    return value.to_bytes(16, "big") if max(grey) - min(grey) > 12 and 8 <= value.bit_count() <= 120 else None


def ffmpeg_picture(path, *output, start=None, limit=8_000_000):
    ffmpeg = os.environ.get("NOCTIFLUX_CONVERT_FFMPEG") or shutil.which("ffmpeg")
    if not ffmpeg:
        return b""
    result = child_process.run([*library_health.low_priority(), ffmpeg, "-nostdin", "-v", "error", "-threads", "1", *(("-ss", f"{start:.3f}") if start else ()), "-i", "file:" + str(path),
                                "-map", "0:v:0", "-frames:v", "1", *output, "-"], stdin=subprocess.DEVNULL, capture_output=True, timeout=120)
    return result.stdout[:limit]


def opened(path, most=320):
    """A picture as Pillow sees it. For RAW photos it is the picture that the camera put inside."""
    from PIL import Image, ImageOps

    source = path
    if path.suffix.lower().lstrip(".") in RAW:
        from photo_tools import camera_picture

        source = io.BytesIO(camera_picture(path))
    with Image.open(source) as picture:
        picture.draft("RGB", (most, most))
        return ImageOps.exif_transpose(picture).convert("RGB")


def looks(path, kind, facts):
    """(spot, marks) for each picture that stands for the file."""
    if kind == "image":
        try:
            grey = opened(path).convert("L").resize((9, 9), 4).tobytes()
        except (ImportError, OSError, ValueError, SyntaxError, *decompression()):
            grey = ffmpeg_picture(path, "-vf", "scale=9:9:flags=area,format=gray", "-f", "rawvideo", limit=81)
        return [(0, found)] if len(grey) == 81 and (found := marks(grey)) else []
    seconds, result = facts.get("seconds") or 0, []
    if seconds < 3:
        return []
    for spot in range(FRAMES):
        grey = ffmpeg_picture(path, "-vf", "scale=9:9:flags=area,format=gray", "-f", "rawvideo", start=seconds * (spot + .5) / FRAMES, limit=81)
        if len(grey) == 81 and (found := marks(grey)):
            result.append((spot, found))
    return result


def small_picture(path, kind, facts, most=320):
    """A JPEG of at most so many points on its longer side. It carries nothing else of the original."""
    if kind == "image":
        try:
            picture = opened(path, most)
            picture.thumbnail((most, most))
            made = io.BytesIO()
            picture.save(made, "JPEG", quality=80)
            return made.getvalue()
        except (ImportError, OSError, ValueError, SyntaxError, *decompression()):
            pass
    return ffmpeg_picture(path, "-vf", f"scale='min({most},iw)':'min({most},ih)':force_original_aspect_ratio=decrease", "-c:v", "mjpeg", "-q:v", "5", "-f", "image2pipe", start=(facts.get("seconds") or 0) * .15 or None)


def pairs(entries):
    """Entries (file, marks) that differ in at most NEAR marks. At least one of NEAR + 1 pieces is then the same."""
    pieces, width = NEAR + 1, 128 / (NEAR + 1)
    cuts = [(round(number * width), round((number + 1) * width)) for number in range(pieces)]
    for low, high in cuts:
        same = {}
        for entry in entries:
            same.setdefault(entry[1] >> low & (1 << high - low) - 1, []).append(entry)
        for bucket in same.values():
            for number, (file, value) in enumerate(bucket):
                for other, compared in bucket[number + 1:]:
                    if file != other and (distance := (value ^ compared).bit_count()) <= NEAR:
                        yield file, other, distance


def find_alike(con):
    """Put files together that look alike. The first of each group is what the others are compared with."""
    details = {id_: (kind, json.loads(facts or "{}"), size, stamp) for id_, kind, facts, size, stamp in con.execute("SELECT id,kind,facts,bytes,stamp FROM files WHERE pictured=1 AND kind IN ('image','video')")}
    found = {}
    entries = [(file, int.from_bytes(raw, "big")) for file, raw in con.execute("SELECT file,look FROM looks WHERE spot=0") if details.get(file, (None,))[0] == "image"]
    shape = lambda file: (details[file][1].get("width") or 1) / (details[file][1].get("height") or 1)
    for one, other, distance in pairs(entries):
        if abs(shape(one) / shape(other) - 1) < .04:
            found[min(one, other), max(one, other)] = distance
    counts, total = {}, {}
    for spot in range(FRAMES):
        entries = [(file, int.from_bytes(raw, "big")) for file, raw in con.execute("SELECT file,look FROM looks WHERE spot=?", (spot,)) if details.get(file, (None,))[0] == "video"]
        for file, _ in entries:
            total[file] = total.get(file, 0) + 1
        for one, other, distance in {(min(one, other), max(one, other), distance) for one, other, distance in pairs(entries)}:
            count, sum_ = counts.get((one, other), (0, 0))
            counts[one, other] = count + 1, sum_ + distance
    for (one, other), (count, sum_) in counts.items():
        lengths = [details[file][1]["seconds"] for file in (one, other)]
        if count >= max(3, ENOUGH * max(total[one], total[other])) and abs(lengths[0] - lengths[1]) <= max(2, .02 * max(lengths)):
            found[one, other] = round(sum_ / count)
    near = {}
    for (one, other), distance in found.items():
        near.setdefault(one, {})[other] = near.setdefault(other, {})[one] = distance
    # The best picture leads its group: the most points, then the most bytes.
    rank = lambda file: ((details[file][1].get("width") or 0) * (details[file][1].get("height") or 0), details[file][2], -file)
    rows, used = [], set()
    for lead in sorted(near, key=rank, reverse=True):
        others = [(other, distance) for other, distance in near[lead].items() if other not in used] if lead not in used else []
        if others:
            used.update((lead, *(other for other, _ in others)))
            rows += [(lead, lead, 0), *((lead, other, distance) for other, distance in others)]
    with con:
        con.execute("DELETE FROM alike")
        con.executemany("INSERT INTO alike VALUES(?,?,?)", rows)


# Going through the libraries

def forget(con, ids):
    for table, field in (("files", "id"), ("words", "rowid"), ("looks", "file"), ("alike", "file"), ("pictures", "file"), ("things", "file"), ("faces", "file")):
        con.executemany(f"DELETE FROM {table} WHERE {field}=?", ids)


def take_stock(con, library, root, now):
    """Write down every file of a library with its size. Files that changed are read again later."""
    known = {path: (id_, stamp) for id_, path, stamp in con.execute("SELECT id,path,stamp FROM files WHERE library=?", (library,)).fetchall()}
    seen, new = set(), []
    for path, info in library_health.candidates(root, None, True):
        relative = path.relative_to(root).as_posix()
        try:
            relative.encode()
        except UnicodeEncodeError:
            continue
        seen.add(relative)
        stamp = signature(info)
        previous = known.get(relative)
        if previous and previous[1] == stamp:
            continue
        kind = KIND.get(relative.rpartition(".")[2].lower(), "other") if "." in relative.rpartition("/")[2] else "other"
        new.append((library, relative, stamp, info.st_size, info.st_mtime, now, kind))
    with con:
        for row in new:
            id_ = con.execute("""INSERT INTO files(library,path,stamp,bytes,modified,found,kind) VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(library,path) DO UPDATE SET stamp=excluded.stamp,bytes=excluded.bytes,modified=excluded.modified,kind=excluded.kind,facts=NULL,texted=0,pictured=0,thinged=0,faced=0
                RETURNING id""", row).fetchone()[0]
            for table, field in (("words", "rowid"), ("looks", "file"), ("pictures", "file"), ("things", "file"), ("faces", "file")):
                con.execute(f"DELETE FROM {table} WHERE {field}=?", (id_,))
            con.execute("INSERT INTO words(rowid,name,body) VALUES(?,?,'')", (id_, row[1]))
        forget(con, [(known[path][0],) for path in known.keys() - seen])
        con.execute("""INSERT INTO days SELECT ?,?,COUNT(*),COALESCE(SUM(bytes),0) FROM files WHERE library=?
            ON CONFLICT(day,library) DO UPDATE SET files=excluded.files,bytes=excluded.bytes""", (time.strftime("%Y-%m-%d", time.localtime(now)), library, library))


def scan(database, data, stop=lambda: False):
    with closing(database()) as con:
        chosen = settings(con)
        roots = {id_: Path(path) for id_, path in con.execute("SELECT id,path FROM libraries").fetchall() if id_ in chosen["libraries"]}
    now = time.time()
    with closing(index(data)) as con:
        gone = [row for row in con.execute("SELECT DISTINCT library FROM files").fetchall() if row[0] not in roots]
        for library, in gone:
            with con:
                forget(con, con.execute("SELECT id FROM files WHERE library=?", (library,)).fetchall())
                con.execute("DELETE FROM days WHERE library=?", (library,))
        for library, root in roots.items():
            if stop():
                return
            _progress["now"] = f"Going through {root}"
            if root.is_dir():  # A share that is away for a moment has not lost its files.
                take_stock(con, library, root, now)
        work = [("facts", "facts IS NULL", True), ("texted", "texted=0 AND kind IN ('document','book','subtitle')", chosen["texts"]),
                ("pictured", "pictured=0 AND kind IN ('image','video')", chosen["alike"])]
        new_pictures = False
        for step, due, wanted in work:
            ids = [row[0] for row in con.execute(f"SELECT id FROM files WHERE {due} ORDER BY id")] if wanted else []
            for number, id_ in enumerate(ids):
                waiting_for_viewers(database, stop)
                if stop():
                    return
                row = con.execute("SELECT library,path,stamp,kind,facts FROM files WHERE id=?", (id_,)).fetchone()
                library, relative, stamp, kind, facts = row
                path = roots[library] / relative
                _progress["now"] = f"{ {'facts': 'Reading details', 'texted': 'Reading texts', 'pictured': 'Comparing pictures'}[step]}, {number + 1:,} of {len(ids):,}: {relative}"
                try:
                    if signature(path.stat()) != stamp:
                        continue
                    result = (read_facts(path, kind) if step == "facts" else read_text(path) if step == "texted" else looks(path, kind, json.loads(facts or "{}")))
                except FileNotFoundError:
                    continue
                except (OSError, ValueError, TypeError, subprocess.TimeoutExpired) as error:
                    log.info("%s could not be read for the index: %s", path, error)
                    result = {} if step == "facts" else "" if step == "texted" else []
                with con:
                    if step == "facts":
                        con.execute("UPDATE files SET facts=? WHERE id=?", (json.dumps(result, ensure_ascii=False), id_))
                    elif step == "texted":
                        con.execute("UPDATE words SET body=? WHERE rowid=?", (result.replace("\0", " "), id_))
                        con.execute("UPDATE files SET texted=1 WHERE id=?", (id_,))
                    else:
                        con.executemany("INSERT OR REPLACE INTO looks VALUES(?,?,?)", [(id_, spot, value) for spot, value in result])
                        con.execute("UPDATE files SET pictured=1 WHERE id=?", (id_,))
                        new_pictures = True
        if chosen["alike"] and (new_pictures or gone):
            _progress["now"] = "Comparing pictures"
            find_alike(con)
        elif not chosen["alike"]:
            with con:
                con.execute("DELETE FROM alike")
        recognize(database, con, roots, chosen, stop, bool(gone))
        if stop():
            return
        _progress["finished"] = time.time()


def waiting_for_viewers(database, stop):
    while not stop():
        with closing(database()) as server:
            if not library_health.busy(server):
                return
        _progress["now"] = "Waiting, because somebody is watching"
        time.sleep(processing_guards.SECONDS)


def recognize(database, con, roots, chosen, stop, gone):
    """Look for things and faces, as far as that was turned on. What was turned off is forgotten."""
    wanted = [name for name in ("things", "faces") if chosen[name]]
    with con:
        for name, done in (("things", "thinged"), ("faces", "faced")):
            if name not in wanted:
                con.execute(f"DELETE FROM {name}")
                con.execute(f"UPDATE files SET {done}=0 WHERE {done}=1")
        if "faces" not in wanted:
            con.execute("DELETE FROM people")
    if not wanted:
        return
    due = " OR ".join({"things": "thinged=0", "faces": "faced=0"}[name] for name in wanted)
    ids = [row[0] for row in con.execute(f"SELECT id FROM files WHERE ({due}) AND kind IN ('image','video') AND facts IS NOT NULL ORDER BY id")]
    if ids:
        _progress["now"] = "Getting ready to recognize what is in the pictures"
        with picture_contents.viewer("things" in wanted, "faces" in wanted, lambda message: _progress.update(now=message.removeprefix("Info: "))) as viewer:
            for number, id_ in enumerate(ids, 1):
                waiting_for_viewers(database, stop)
                if stop():
                    return
                library, relative, stamp, kind, facts = con.execute("SELECT library,path,stamp,kind,facts FROM files WHERE id=?", (id_,)).fetchone()
                path = roots[library] / relative
                _progress["now"] = f"Recognizing what is in the pictures, {number:,} of {len(ids):,}: {relative}"
                things, faces = {}, []
                try:
                    if signature(path.stat()) != stamp:
                        continue
                    things, faces = picture_contents.recognize(viewer, path, kind, json.loads(facts))
                except FileNotFoundError:
                    continue
                except (OSError, ValueError, TypeError, subprocess.TimeoutExpired) as error:
                    log.info("%s could not be looked at: %s", path, error)
                with con:
                    picture_contents.write(con, id_, things, faces)
                    con.execute("UPDATE files SET thinged=?,faced=? WHERE id=?", ("things" in wanted, "faces" in wanted, id_))
    if "faces" in wanted and (gone or ids or con.execute("SELECT 1 FROM faces WHERE person IS NULL LIMIT 1").fetchone()):
        _progress["now"] = "Putting faces together"
        with closing(database()) as server:
            picture_contents.group_faces(con, server)


def start(database, data):
    def work():
        while True:
            changed.clear()
            try:
                scan(database, data, changed.is_set)
                _progress.pop("problem", None)
            except (OSError, sqlite3.Error, ValueError, RuntimeError) as error:
                _progress["problem"] = f"The last round stopped early: {error}"
                log.warning("The index of the libraries stopped: %s", error)
            _progress.pop("now", None)
            changed.wait(AGAIN)

    threading.Thread(target=work, name="explore", daemon=True).start()


# Searching

def query(text):
    """What somebody typed, for the full-text index: all words, the last one may be unfinished."""
    words = [part or word for part, word in re.findall(r'"([^"]+)"|([^\s"]+)', text)]
    words = [re.sub(r"[^\w]+", " ", word).strip() for word in words]
    words = [f'"{word}"' for word in words if word]
    if words and not text.rstrip().endswith('"'):
        words[-1] += "*"
    return " ".join(words)


def read_search(obj, libraries):
    """Check a search. The conditions are the ones of the page: a field, a comparison and a value."""
    if not isinstance(obj, dict):
        raise ValueError("Enter a search")
    text, chosen, order, conditions = obj.get("text", ""), obj.get("libraries", []), obj.get("order", "name"), obj.get("conditions", [])
    if not isinstance(text, str) or len(text) > 500 or "\0" in text:
        raise ValueError("Enter fewer words")
    if not isinstance(chosen, list) or not all(type(id_) is int for id_ in chosen) or order not in ORDERS:
        raise ValueError("Choose where to search")
    if not isinstance(conditions, list) or len(conditions) > 20:
        raise ValueError("Use at most 20 conditions")
    checked = []
    for condition in conditions:
        field, how, value = (condition.get(name) for name in ("field", "how", "value")) if isinstance(condition, dict) else (None,) * 3
        if field in NUMBERS and how in ("more", "less") and type(value) in (int, float) and 0 <= value < 10 ** 12:
            pass
        elif field in TEXTS and how in ("is", "not", "has", "without") and isinstance(value, str) and 0 < len(value.strip()) <= 300:
            value = value.strip()
        else:
            raise ValueError("Complete each condition")
        checked.append({"field": field, "how": how, "value": value})
    return {"text": text.strip(), "libraries": sorted(set(chosen) & set(libraries)), "order": order, "conditions": checked}


def fold(text):
    return text.casefold() if text is not None else ""


def where(search, now):
    """The search as SQL, with its values by name."""
    parts, values = ["1=1"], {"now": now}
    if words := query(search["text"]):
        parts.append("f.id IN (SELECT rowid FROM words WHERE words MATCH :words)")
        values["words"] = words
    elif search["text"]:
        parts.append("0")
    if search["libraries"]:
        parts.append(f"f.library IN ({','.join(map(str, search['libraries']))})")
    for number, condition in enumerate(search["conditions"]):
        field, how, name = condition["field"], condition["how"], f"v{number}"
        values[name] = condition["value"]
        if field in NUMBERS:
            parts.append(f"{NUMBERS[field]} {'>=' if how == 'more' else '<='} :{name}")
            continue
        values[name] = fold(condition["value"])
        if field in ("shows", "person"):
            table = "things t" if field == "shows" else "faces t JOIN people p ON p.id=t.person"
            column = "fold(t.name)" if field == "shows" else "fold(p.name)"
            test = f"EXISTS(SELECT 1 FROM {table} WHERE t.file=f.id AND " + (f"{column}=:{name})" if how in ("is", "not") else f"instr({column},:{name})>0)")
            parts.append(f"NOT {test}" if how in ("not", "without") else test)
            continue
        if field == "folder":
            values[name] = values[name].strip("/")
            test = f"(instr(fold(f.path),:{name}||'/')=1)" if how in ("is", "not") else f"instr(fold(folder(f.path)),:{name})>0"
        else:
            column = {"name": "filename(f.path)", "extension": "suffix(f.path)", "kind": "f.kind"}.get(field) or f"json_extract(f.facts,'$.{TEXTS[field]}')"
            if field == "extension":
                values[name] = values[name].lstrip(".")
            # Languages and kinds of sound are lists.
            listed = field in ("sound", "languages", "subtitles")
            test = (f"instr(', '||fold({column})||',',', '||:{name}||',')>0" if listed else f"fold({column})=:{name}") if how in ("is", "not") else f"instr(fold({column}),:{name})>0"
        parts.append(f"NOT {test}" if how in ("not", "without") else test)
    return " AND ".join(parts), values


def ready(con):
    con.create_function("fold", 1, fold, deterministic=True)
    con.create_function("filename", 1, lambda path: path.rpartition("/")[2], deterministic=True)
    con.create_function("folder", 1, lambda path: path.rpartition("/")[0], deterministic=True)
    con.create_function("suffix", 1, lambda path: path.rpartition("/")[2].rpartition(".")[2] if "." in path.rpartition("/")[2] else "", deterministic=True)
    return con


def shown(row, names):
    id_, library, path, size, modified, kind, facts = row
    return {"id": id_, "library": library, "libraryName": names.get(library, ""), "path": path, "bytes": size, "modified": modified, "kind": kind, "facts": json.loads(facts or "{}")}


COLUMNS = "f.id,f.library,f.path,f.bytes,f.modified,f.kind,f.facts"


def find(con, data, obj, *, limit=LISTED):
    names = dict(con.execute("SELECT id,name FROM libraries").fetchall())
    search = read_search(obj, names)
    test, values = where(search, time.time())
    with closing(ready(index(data))) as found:
        count, size = found.execute(f"SELECT COUNT(*),COALESCE(SUM(f.bytes),0) FROM files f WHERE {test}", values).fetchone()
        files = [shown(row, names) for row in found.execute(f"SELECT {COLUMNS} FROM files f WHERE {test} ORDER BY {ORDERS[search['order']]} LIMIT {int(limit)}", values)]
        picture_contents.beside(found, files)
        if "words" in values and files:
            ids = ",".join(str(file["id"]) for file in files)
            texts = dict(found.execute(f"SELECT rowid,snippet(words,1,'\u0002','\u0003',' … ',18) FROM words WHERE words MATCH :words AND rowid IN ({ids})", values))
            for file in files:
                text = " ".join((texts.get(file["id"]) or "").split())
                if "\u0002" in text:
                    file["excerpt"] = text
    return {"count": count, "bytes": size, "files": files, "search": search}


def playlist(con, data, obj):
    """The files of a search as M3U, with their full paths."""
    roots = dict(con.execute("SELECT id,path FROM libraries").fetchall())
    lines = ["#EXTM3U"]
    for file in find(con, data, obj, limit=100_000)["files"]:
        if not re.search(r"[\r\n]", file["path"]):
            lines += [f"#EXTINF:{round(file['facts'].get('seconds') or -1)},{Path(file['path']).stem}", str(Path(roots[file["library"]], *file["path"].split("/")))]
    return "\n".join(lines) + "\n"


# Statistics

def statistics(con, data, library=None, folder=""):
    libraries = {id_: (name, path) for id_, name, path in con.execute("SELECT id,name,path FROM libraries ORDER BY name").fetchall()}
    names = {id_: name for id_, (name, _) in libraries.items()}
    if library is not None and library not in libraries or not isinstance(folder, str):
        raise ValueError("This library is no longer there")
    only, values = ("f.library=:library", {"library": library}) if library is not None else ("1=1", {})
    with closing(ready(index(data))) as found:
        def split(column, extra="1=1", limit=12):
            rows = found.execute(f"SELECT {column},COUNT(*),SUM(f.bytes) FROM files f WHERE {only} AND {extra} GROUP BY 1 ORDER BY 3 DESC", values).fetchall()
            result = [{"name": str(name), "files": count, "bytes": size} for name, count, size in rows if name not in (None, "")]
            return result[:limit] + ([{"name": "Others", "files": sum(row["files"] for row in result[limit:]), "bytes": sum(row["bytes"] for row in result[limit:])}] if len(result) > limit else [])

        height, width = "json_extract(f.facts,'$.height')", "json_extract(f.facts,'$.width')"
        resolution = f"""CASE WHEN {height} IS NULL THEN NULL WHEN {width}>=7000 OR {height}>=4000 THEN '8K' WHEN {width}>=3200 OR {height}>=1800 THEN '4K' WHEN {width}>=2400 OR {height}>=1300 THEN '1440p'
            WHEN {width}>=1800 OR {height}>=1000 THEN '1080p' WHEN {width}>=1200 OR {height}>=700 THEN '720p' ELSE 'SD' END"""
        count, size, seconds = found.execute(f"SELECT COUNT(*),COALESCE(SUM(bytes),0),COALESCE(SUM(json_extract(facts,'$.seconds')),0) FROM files f WHERE {only}", values).fetchone()
        result = {"files": count, "bytes": size, "seconds": seconds, "kinds": split("f.kind"), "codecs": split("json_extract(f.facts,'$.codec')", "f.kind='video'"), "resolutions": split(resolution, "f.kind='video'"),
                  "hdr": split("json_extract(f.facts,'$.hdr')", "f.kind='video'"), "sounds": split("json_extract(f.facts,'$.codec')", "f.kind='audio'"), "extensions": split("lower(suffix(f.path))"),
                  "years": sorted(split("json_extract(f.facts,'$.year')", "f.kind='image'", 40), key=lambda row: row["name"]), "cameras": split("json_extract(f.facts,'$.camera')", "f.kind='image'"),
                  "largest": [shown(row, names) for row in found.execute(f"SELECT {COLUMNS} FROM files f WHERE {only} ORDER BY f.bytes DESC LIMIT 20", values)],
                  "days": [{"day": day, "files": files, "bytes": total} for day, files, total in found.execute(
                      f"SELECT day,SUM(files),SUM(bytes) FROM days f WHERE {only} GROUP BY day ORDER BY day DESC LIMIT 400", values)][::-1]}
        if library is not None:
            prefix = "/".join(part for part in folder.split("/") if part)
            prefix += "/" if prefix else ""
            start = len(prefix)
            rows = found.execute("""SELECT CASE instr(substr(path,:cut),'/') WHEN 0 THEN '' ELSE substr(path,:cut,instr(substr(path,:cut),'/')-1) END,COUNT(*),SUM(bytes)
                FROM files WHERE library=:library AND substr(path,1,:start)=:prefix GROUP BY 1 ORDER BY 3 DESC LIMIT 200""", {**values, "cut": start + 1, "start": start, "prefix": prefix}).fetchall()
            result.update(folder=prefix.rstrip("/"), folders=[{"name": name, "files": files, "bytes": total} for name, files, total in rows])
        sizes = {id_: (files, total) for id_, files, total in found.execute("SELECT library,COUNT(*),SUM(bytes) FROM files GROUP BY library")}
    disks = []
    for id_, (name, path) in libraries.items():
        try:
            disk = shutil.disk_usage(path)
        except OSError:
            disk = None
        files, total = sizes.get(id_, (0, 0))
        disks.append({"id": id_, "name": name, "files": files, "bytes": total, "disk": disk and disk.total, "free": disk and disk.free})
    return {**result, "libraries": disks}


# Pictures that look alike

def groups(con, data):
    names = dict(con.execute("SELECT id,name FROM libraries").fetchall())
    with closing(index(data)) as found:
        total = found.execute("SELECT COUNT(DISTINCT place) FROM alike").fetchone()[0]
        rows = found.execute(f"""SELECT a.place,a.near,{COLUMNS} FROM alike a JOIN files f ON f.id=a.file WHERE a.place IN (
            SELECT a.place FROM alike a JOIN files f ON f.id=a.file GROUP BY a.place HAVING COUNT(*)>1 ORDER BY SUM(f.bytes)-MAX(f.bytes) DESC LIMIT {GROUPS})
            ORDER BY a.place,a.near,f.path""").fetchall()
    result = {}
    for place, near, *row in rows:
        result.setdefault(place, []).append({**shown(row, names), "near": near, "keep": row[0] == place})
    listed = [{"files": files, "spare": sum(file["bytes"] for file in files) - next((file["bytes"] for file in files if file["keep"]), files[0]["bytes"])} for files in result.values()]
    return {"groups": sorted(listed, key=lambda group: -group["spare"]), "total": total}


def picture(con, data, id_):
    """The small picture of a file for the page, or None."""
    with closing(index(data)) as found:
        row = found.execute("SELECT f.library,f.path,f.kind,f.facts,p.raw FROM files f LEFT JOIN pictures p ON p.file=f.id WHERE f.id=?", (id_,)).fetchone()
        if row is None or row[2] not in ("image", "video"):
            return None
        if row[4] is not None:
            return row[4] or None
        root = con.execute("SELECT path FROM libraries WHERE id=?", (row[0],)).fetchone()
        if root is None:
            return None
        try:
            raw = small_picture(Path(root[0], *row[1].split("/")), row[2], json.loads(row[3] or "{}"))
        except (OSError, ValueError, subprocess.TimeoutExpired):
            raw = b""
        with found:
            found.execute("INSERT OR REPLACE INTO pictures SELECT id,? FROM files WHERE id=?", (raw, id_))
        return raw or None


def face(data, id_):
    with closing(index(data)) as found:
        return picture_contents.face(found, id_)


def remove(con, data, ids):
    """Remove pictures of a group. Another one that is alike has to be there still."""
    removed, problems = [], []
    with closing(index(data)) as found:
        for id_ in ids:
            row = found.execute("SELECT f.library,f.path,f.stamp,a.place FROM files f JOIN alike a ON a.file=f.id WHERE f.id=?", (id_,)).fetchone()
            library = row and con.execute("SELECT path,options FROM libraries WHERE id=?", (row[0],)).fetchone()
            if not library:
                problems.append("A file is not in the list any more")
                continue
            number, relative, stamp, place = row
            others = found.execute("SELECT f.library,f.path,f.stamp FROM alike a JOIN files f ON f.id=a.file WHERE a.place=? AND f.id<>?", (place, id_)).fetchall()
            roots = dict(con.execute("SELECT id,path FROM libraries").fetchall())
            try:
                if not any(other in roots and duplicates.is_unchanged(Path(roots[other], *path.split("/")), seen) for other, path, seen in others):
                    raise ValueError(f"{relative} was not removed, because the files that look like it are gone or have changed")
                removed.append(duplicates.take_out(con, *library, relative, stamp, "Looks like another file"))
            except ValueError as error:
                problems.append(str(error))
                continue
            with found:
                forget(found, [(id_,)])
    return removed, problems


# The console page

def searches(con):
    return [{"name": name, "search": json.loads(search)} for name, search in con.execute("SELECT name,search FROM explore_searches ORDER BY lower(name)").fetchall()]


def details(con, data):
    with closing(index(data)) as found:
        waiting = found.execute("SELECT COUNT(*) FROM files WHERE facts IS NULL").fetchone()[0]
        count = found.execute("SELECT COUNT(*) FROM files").fetchone()[0]
    return {"settings": settings(con), "files": count, "waiting": waiting, "now": _progress.get("now"), "problem": _progress.get("problem"), "finished": _progress.get("finished"), "searches": searches(con),
            "libraries": [{"id": id_, "name": name} for id_, name in con.execute("SELECT id,name FROM libraries ORDER BY name").fetchall()]}


def act(con, data, wake, obj, actor, ip):
    action = obj.get("action")
    known = {row[0] for row in con.execute("SELECT id FROM libraries").fetchall()}

    def note(what, name):
        audit_log.observed(con, "System", "explore", what, name, *actor, ip)

    if action == "find":
        return find(con, data, obj.get("search"))
    if action == "statistics":
        return statistics(con, data, obj.get("library"), obj.get("folder", ""))
    if action == "alike":
        return groups(con, data)
    if action == "configure":
        chosen = obj.get("libraries")
        if not isinstance(chosen, list) or not all(type(id_) is int for id_ in chosen) or not all(type(obj.get(name, False)) is bool for name in ("texts", "alike", "things", "faces")):
            raise ValueError("Choose the libraries to go through")
        with con:
            con.execute("INSERT INTO explore_settings(id,settings) VALUES(1,?) ON CONFLICT(id) DO UPDATE SET settings=excluded.settings",
                        (json.dumps({"libraries": sorted(known & set(chosen)), "texts": obj.get("texts", False), "alike": obj.get("alike", False), "things": obj.get("things", False), "faces": obj.get("faces", False)}),))
            if not obj.get("faces"):
                con.execute("DELETE FROM explore_people")
            note("Saved", "Settings of the index")
        changed.set()
        return details(con, data)
    if action == "look":
        changed.set()
        return details(con, data)
    if action == "save-search":
        name = obj.get("name")
        if not isinstance(name, str) or not 0 < len(name.strip()) <= 80:
            raise ValueError("Enter a name of up to 80 characters")
        search = read_search(obj.get("search"), known)
        with con:
            con.execute("INSERT INTO explore_searches(name,search) VALUES(?,?) ON CONFLICT(name) DO UPDATE SET search=excluded.search", (name.strip(), json.dumps(search)))
        return details(con, data)
    if action == "remove-search":
        with con:
            if not con.execute("DELETE FROM explore_searches WHERE name=?", (str(obj.get("name")),)).rowcount:
                raise ValueError("This search is no longer in the list")
        return details(con, data)
    if action in ("people", "name-person", "forget-person"):
        with closing(index(data)) as found:
            if action == "name-person":
                note("Named a person", picture_contents.name_person(found, con, obj.get("id"), obj.get("name")))
            elif action == "forget-person":
                picture_contents.forget_name(found, con, obj.get("name"))
                note("Removed the name of a person", str(obj.get("name")))
            con.commit()
            return {"people": picture_contents.people(found)}
    if action == "remove":
        ids = obj.get("files")
        if not isinstance(ids, list) or not 0 < len(ids) <= PER_ACTION or not all(type(id_) is int for id_ in ids):
            raise ValueError(f"Choose 1–{PER_ACTION} files to remove")
        removed, problems = remove(con, data, ids)
        with con:
            for path in removed:
                note("Removed a file that looks like another", path)
        return {**groups(con, data), "removed": len(removed), "problems": problems[:20]}
    if action == "process":
        return process(con, data, wake, obj, actor, ip)
    raise ValueError("Unknown action")


def process(con, data, wake, obj, actor, ip):
    """Send the files of a search through a blueprint, or through the one of their library."""
    import graph
    import job_lifecycle
    import public_files

    found = find(con, data, obj.get("search"), limit=PER_ACTION + 1)
    if not found["files"] or found["count"] > PER_ACTION:
        raise ValueError(f"Narrow the search down to at most {PER_ACTION:,} files" if found["files"] else "No files were found")
    roots = dict(con.execute("SELECT id,path FROM libraries").fetchall())
    paths = [str(Path(roots[file["library"]], *file["path"].split("/"))) for file in found["files"]]
    con.commit()
    flow = obj.get("flow")
    if flow:
        if type(flow) is not int or not con.execute("SELECT 1 FROM flows WHERE id=?", (flow,)).fetchone():
            raise ValueError("Choose a blueprint")
        job_lifecycle.add_manual(con, data, paths, graph.snapshot(con, flow), None, None,
                                 lambda db, key, what: public_files.log_action(db, ip, key, what, actor=actor[0], actor_type="user"))
    else:
        for id_, name in con.execute("SELECT id,name FROM libraries WHERE enabled=0").fetchall():
            if any(file["library"] == id_ for file in found["files"]):
                raise ValueError(f"The library {name} is off. Turn it on, or choose a blueprint for these files")
        public_files.prepare_queries(con, data)
        for path in paths:
            public_files.process_file(con, data, wake, ip, path, None, actor=actor[0], actor_type="user")
    wake.set()
    return {"queued": len(paths)}
