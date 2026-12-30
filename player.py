"""The Player page: films, series and music from the libraries, played in the browser.

What is there is kept in a file of its own beside the server's data. It can be deleted at any time and is then built
again. The settings and how far each account has come are in the server's database. `streams` converts what a browser
cannot play.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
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
from urllib.parse import parse_qs, urlsplit
from xml.etree import ElementTree

import audit_log
import auth
import child_process
import duplicates
import explore
import library_health
from native_files import signature
import shared_links
import streams

STORAGE_SCHEMAS = (
    ("player_settings", "CREATE TABLE player_settings(id INTEGER PRIMARY KEY CHECK(id=1), settings TEXT NOT NULL)"),
    ("player_progress", """CREATE TABLE player_progress(account TEXT NOT NULL, library_id INTEGER NOT NULL, path TEXT NOT NULL,
        position REAL NOT NULL, seconds REAL NOT NULL, finished INTEGER NOT NULL, changed REAL NOT NULL, PRIMARY KEY(account,library_id,path))"""),
)
VERSION = 1
SCHEMA = f"""
    CREATE TABLE files(id INTEGER PRIMARY KEY, library INTEGER NOT NULL, path TEXT NOT NULL, stamp TEXT NOT NULL, found REAL NOT NULL, section TEXT NOT NULL,
        title TEXT NOT NULL, sort TEXT NOT NULL, year INTEGER, genre TEXT NOT NULL, series TEXT, series_key TEXT, season INTEGER, episode INTEGER,
        artist TEXT, artist_key TEXT, album TEXT, album_key TEXT, disc INTEGER, track INTEGER, seconds REAL NOT NULL, facts TEXT NOT NULL, UNIQUE(library,path));
    CREATE INDEX files_section ON files(section,sort);
    CREATE INDEX files_series ON files(series_key,season,episode);
    CREATE INDEX files_album ON files(album_key,disc,track);
    CREATE TABLE pictures(name TEXT PRIMARY KEY, raw BLOB NOT NULL, made REAL NOT NULL);
    PRAGMA user_version={VERSION};
"""
FILM, EPISODE, VIDEO, TRACK = "film", "episode", "video", "track"
# Who may see a library, besides administrators and people named one by one.
EVERYONE, ADMINS = "everyone", "admins"
DEFAULTS = {"libraries": {}, "hardware": "none", "conversions": 2}
AGAIN = 3600
PAGE = 60
# From here on a film counts as seen, and so long has something to be for its place to be kept.
SEEN, WORTH_KEEPING = .93, 1200
LONG = 3600
TEXT_WORDS = frozenset(("subrip", "ass", "ssa", "webvtt", "mov_text", "text", "srt", "subviewer", "microdvd", "sami", "realtext"))
PICTURE_WORDS = frozenset(("hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub"))
SIDECARS = frozenset(("srt", "vtt", "ass", "ssa"))
SEASON = re.compile(r"(?:season|series|staffel|saison|temporada|s)[ ._-]?(\d{1,4})", re.I)
RELEASE = re.compile(r"(?<![a-z0-9])(?:\d{3,4}[pi]|4k|uhd|web(?:-?dl|-?rip)?|blu-?ray|b[dr]-?rip|hdtv|dvd(?:-?rip)?|remux|x26[45]|h\.?26[45]|hevc|av1|xvid|10bit|hdr10?|proper|repack|multi)(?![a-z0-9]).*", re.I)
EXTRA_NAME = re.compile(r"[-._ ](?:trailer|sample|teaser|featurette|behindthescenes|deleted|interview|scene|short|theme)\d*$|^(?:sample|trailer|theme)$", re.I)
VIEWER = re.compile(r"[A-Za-z0-9]{8,40}\Z")
NO_STORE = {"Cache-Control": "no-store"}

changed = threading.Event()
log = logging.getLogger(__name__)
_progress = {}
_drawing = threading.BoundedSemaphore(3)
_lock = threading.Lock()
_readings = {}


def setup(con):
    for _, schema in STORAGE_SCHEMAS:
        con.execute(schema.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))


def settings(con):
    row = con.execute("SELECT settings FROM player_settings WHERE id=1").fetchone()
    return {**DEFAULTS, **(json.loads(row[0]) if row else {})}


def forget(con, account):
    con.execute("DELETE FROM player_progress WHERE account=?", (account,))
    drop_name(con, account, None)


def rename(con, old, new):
    con.execute("DELETE FROM player_progress WHERE account=?", (new,))
    con.execute("UPDATE player_progress SET account=? WHERE account=?", (new, old))
    drop_name(con, old, new)


def drop_name(con, old, new):
    """An account that is gone must not leave its rights to the next one with the same name."""
    chosen = settings(con)
    for library, who in chosen["libraries"].items():
        if isinstance(who, list) and old in who:
            chosen["libraries"][library] = [name for name in who if name != old] + ([new] if new else [])
    if chosen != settings(con):
        store(con, chosen)


def store(con, chosen):
    con.execute("INSERT INTO player_settings(id,settings) VALUES(1,?) ON CONFLICT(id) DO UPDATE SET settings=excluded.settings", (json.dumps(chosen),))


def libraries_for(con, actor):
    """The libraries this account may play from: {id: (name, folder)}."""
    chosen = settings(con)["libraries"]
    return {id_: (name, path) for id_, name, path in con.execute("SELECT id,name,path FROM libraries ORDER BY name").fetchall()
            if (who := chosen.get(str(id_))) is not None and (actor[1] == "admin" or who == EVERYONE or isinstance(who, list) and actor[0] in who)}


def visible(con, actor):
    return actor[1] == "admin" or bool(libraries_for(con, actor))


def catalog(data):
    """What is there. Made again when it is missing, damaged or from another version."""
    path = Path(data, "player.db")
    for again in (False, True):
        con = sqlite3.connect(path, timeout=30)
        con.row_factory = sqlite3.Row
        try:
            con.execute("PRAGMA synchronous=NORMAL")
            version = con.execute("PRAGMA user_version").fetchone()[0]
            if version == VERSION:
                return con
            if version == 0 and not con.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
                try:
                    con.executescript("BEGIN IMMEDIATE;" + SCHEMA + "COMMIT;")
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
    raise sqlite3.DatabaseError("The list of movies and music could not be made")


# What a name says

def tidy(text):
    text = re.sub(r"[\[({][^\])}]*[\])}]", " ", text) if re.sub(r"[\[({][^\])}]*[\])}]", "", text).strip(" ._-") else text
    if " " not in text.strip():
        text = re.sub(r"[._]+", " ", text)
    return " ".join(RELEASE.sub("", text).replace("_", " ").split()).strip(" -.")


def with_year(text):
    """(name, year) of "Name (2001) 1080p", or (name, None)."""
    years = [found for found in duplicates.YEAR.finditer(text) if duplicates.plain(text[:found.start()])]
    return (tidy(text[:years[-1].start()].rstrip(" ([{._-")), int(years[-1][1])) if years else (tidy(text), None)


def guess(relative):
    """What a video is, going by its name and folders."""
    *folders, name = relative.split("/")
    stem = name.rpartition(".")[0]
    if found := duplicates.EPISODE.search(stem):
        if found[1]:
            season, episode = int(found[1]), int(found[2])
        else:
            season, episode = int(found[4]), int(found[5])
        series, year = with_year(stem[:found.start()].strip(" ._-")) if duplicates.plain(stem[:found.start()]) else ("", None)
        above = [folder for folder in folders if not SEASON.fullmatch(folder.strip()) and not duplicates.EPISODE.search(folder)]
        if above:
            other, other_year = with_year(above[-1])
            # The folder of a series is written with more care than its files. "Downloads" is no series.
            if not series or duplicates.plain(series).startswith(duplicates.plain(other)) or duplicates.plain(other).startswith(duplicates.plain(series)):
                series, year = other or series, other_year or year
        if series:
            title = tidy(stem[found.end():].strip(" ._-")) or f"Episode {episode}"
            return {"section": EPISODE, "title": title, "year": year, "series": series, "season": season, "episode": episode}
    title, year = with_year(stem)
    if year is None and folders:
        other, other_year = with_year(folders[-1])
        if other_year and other:
            title, year = other, other_year
    return {"section": FILM if year else VIDEO, "title": title or stem, "year": year}


def sorting(title):
    return re.sub(r"^(?:the|a|an|der|die|das|le|la|les|el|los|las) (?=.)", "", duplicates.plain(title)) or title.casefold()


def read_nfo(path):
    """Title, year and story from the file that Kodi, Jellyfin and others keep beside a film."""
    try:
        raw = path.read_bytes()[:1_000_000]
        if b"<!DOCTYPE" in raw or b"<!ENTITY" in raw:
            return {}
        root = ElementTree.fromstring(raw[:raw.rfind(b">") + 1])
    except (OSError, ElementTree.ParseError, ValueError, LookupError):
        return {}
    text = lambda name: " ".join((root.findtext(name) or "").split())
    year = re.match(r"\d{4}", text("year") or text("premiered") or text("aired") or text("releasedate"))
    found = {"title": text("title")[:300], "year": int(year[0]) if year else None, "plot": (text("plot") or text("outline"))[:4000], "genre": ", ".join(" ".join(entry.text.split()) for entry in root.findall("genre") if entry.text)[:300],
             "director": ", ".join(" ".join(entry.text.split()) for entry in root.findall("director") if entry.text)[:300]}
    return {"kind": root.tag, **{name: value for name, value in found.items() if value}}


# What is inside a file

def probe(path):
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise RuntimeError("FFmpeg is not installed")
    result = child_process.run([*library_health.low_priority(), ffprobe, "-v", "error", "-show_format", "-show_streams", "-show_chapters", "-of", "json", "file:" + str(path)],
                               stdin=subprocess.DEVNULL, capture_output=True, timeout=120)
    return understand(json.loads(result.stdout or b"{}"))


def understand(found):
    """The answer of ffprobe, as far as it matters for playing. None when nothing in the file can be played."""
    form, entries = found.get("format") or {}, found.get("streams") or []
    lower = lambda values: {key.lower(): str(value) for key, value in (values or {}).items()}
    seconds = float(form.get("duration") or 0)
    video, sounds, words = None, [], []
    for entry in entries:
        kind, tags, marks = entry.get("codec_type"), lower(entry.get("tags")), entry.get("disposition") or {}
        about = {"index": entry["index"], "codec": entry.get("codec_name") or "?", "language": tags.get("language", "")[:20], "name": tags.get("title", "")[:200], "default": bool(marks.get("default"))}
        if kind == "video" and video is None and not marks.get("attached_pic") and entry.get("width") and entry.get("height"):
            turned = next((abs(int(data["rotation"])) % 180 == 90 for data in entry.get("side_data_list") or [] if "rotation" in data), None)
            width, height = entry["width"], entry["height"]
            deep = re.search(r"p(10|12|14|16)|p01[026]", entry.get("pix_fmt") or "")
            video = {"index": entry["index"], "codec": about["codec"], "width": height if turned else width, "height": width if turned else height, "turned": turned is not None, "deep": bool(deep),
                     "plain": (entry.get("pix_fmt") or "yuv420p") in ("yuv420p", "yuvj420p", "yuv420p10le"), "interlaced": (entry.get("field_order") or "progressive") not in ("progressive", "unknown"),
                     "hdr": entry.get("color_transfer") if entry.get("color_transfer") in ("smpte2084", "arib-std-b67") else None}
        elif kind == "audio":
            sounds.append({**about, "channels": entry.get("channels") or 0})
        elif kind == "subtitle" and about["codec"] in TEXT_WORDS | PICTURE_WORDS:
            words.append({**about, "picture": about["codec"] in PICTURE_WORDS, "forced": bool(marks.get("forced"))})
    if not seconds or video is None and not sounds:
        return None
    tags = {**(lower(next((entry for entry in entries if entry.get("codec_type") == "audio"), {}).get("tags"))), **lower(form.get("tags"))}
    chapters = [{"start": float(chapter["start_time"]), "name": lower(chapter.get("tags")).get("title", "")[:200]} for chapter in (found.get("chapters") or [])[:500] if chapter.get("start_time")]
    return {"seconds": seconds, "start": float(form.get("start_time") or 0), "form": form.get("format_name") or "", "bits": int(form.get("bit_rate") or 0), "video": video, "sounds": sounds, "words": words,
            "chapters": chapters if len(chapters) > 1 else [], "tags": {name: tags[name][:500] for name in ("title", "artist", "album_artist", "album", "genre", "track", "disc", "date", "year") if tags.get(name)}}


def describe(relative, facts, notes):
    """The row of a file: which film, episode or piece of music it is. `notes` has what stood in the files beside it."""
    number = lambda text: int(found[0]) if (found := re.match(r"\d{1,5}", text or "")) else None
    if facts["video"] is None:
        *folders, name = relative.split("/")
        tags, stem = facts["tags"], name.rpartition(".")[0]
        track = number(tags.get("track")) if tags.get("track") else number(stem)
        title = tags.get("title") or tidy(re.sub(r"^\d{1,3}(?:[ ._-]+)(?=\D)", "", stem)) or stem
        artist = tags.get("artist") or tags.get("album_artist") or (folders[-2] if len(folders) > 1 else "Unknown artist")
        leader = tags.get("album_artist") or (folders[-2] if len(folders) > 1 and not tags.get("artist") else artist)
        album = tags.get("album") or (folders[-1] if folders else "Unknown album")
        # Without one artist for all of it, an album with guests would fall apart. Its folder keeps it together.
        together = duplicates.plain(leader) if tags.get("album_artist") else "/".join(folder for folder in folders if not re.fullmatch(r"(?:cd|disc|disk) ?\d+", folder, re.I))
        year = re.search(r"\b(1[89]\d\d|20\d\d)\b", tags.get("date") or tags.get("year") or "")
        return {"section": TRACK, "title": title, "sort": sorting(title), "year": int(year[1]) if year else None, "genre": tags.get("genre", ""), "artist": artist, "leader": leader, "artist_key": duplicates.plain(leader) or leader,
                "album": album, "album_key": f"{duplicates.plain(album) or album}|{together}", "disc": number(tags.get("disc")) or 1, "track": track or 0}
    found = guess(relative)
    own, series = notes.get("own") or {}, notes.get("series") or {}
    if found["section"] == EPISODE:
        name, year = series.get("title") or found["series"], series.get("year") or found["year"]
        return {**found, "title": own.get("title") if own.get("kind") == "episodedetails" and own.get("title") else found["title"], "sort": sorting(name), "year": year, "genre": series.get("genre", ""), "series": name,
                "series_key": f"{duplicates.plain(name) or name} {year or ''}".strip(), "plot": own.get("plot", ""), "series_plot": series.get("plot", "")}
    if own.get("kind") == "movie" or found["section"] == VIDEO and facts["seconds"] >= LONG:
        found["section"] = FILM
    title = own.get("title") or found["title"]
    return {**found, "title": title, "sort": sorting(title), "year": own.get("year") or found["year"], "genre": own.get("genre", ""), "plot": own.get("plot", ""), "director": own.get("director", "")}


COLUMNS = ("library", "path", "stamp", "found", "section", "title", "sort", "year", "genre", "series", "series_key", "season", "episode", "artist", "artist_key", "album", "album_key", "disc", "track", "seconds", "facts")


def is_extra(relative):
    *folders, name = relative.split("/")
    return bool(EXTRA_NAME.search(name.rpartition(".")[0])) or any(duplicates.plain(folder) in duplicates.EXTRAS - {"specials", "other"} for folder in folders)


def scan(database, data, stop=lambda: False):
    """Go through the libraries and read every file that is new or has changed."""
    with closing(database()) as con:
        chosen = settings(con)["libraries"]
        known = [row[0] for row in con.execute("SELECT id FROM libraries").fetchall()]
        roots = {id_: Path(path) for id_, path in con.execute("SELECT id,path FROM libraries").fetchall() if str(id_) in chosen}
        with con:
            for library, in con.execute("SELECT DISTINCT library_id FROM player_progress").fetchall():
                if library not in known:
                    con.execute("DELETE FROM player_progress WHERE library_id=?", (library,))
    with closing(catalog(data)) as con:
        with con:
            con.execute(f"DELETE FROM files WHERE library NOT IN ({','.join(map(str, roots)) or 'NULL'})" if roots else "DELETE FROM files")
            con.execute("DELETE FROM pictures WHERE made<?", (time.time() - 60 * 86400,))
        for library, root in roots.items():
            if stop():
                return
            if not root.is_dir():  # A share that is away for a moment has not lost its films.
                continue
            _progress["now"] = f"Going through {root}"
            before = {row["path"]: row["stamp"] for row in con.execute("SELECT path,stamp FROM files WHERE library=?", (library,))}
            media, notes = {}, {}
            for path, info in library_health.candidates(root, None, True):
                relative = path.relative_to(root).as_posix()
                try:
                    relative.encode()
                except UnicodeEncodeError:
                    continue
                suffix = relative.rpartition(".")[2].lower()
                if suffix == "nfo":
                    notes[relative] = signature(info)
                elif explore.KIND.get(suffix) in ("video", "audio") and not is_extra(relative):
                    media[relative] = signature(info)
            due = []
            for relative, stamp in media.items():
                beside = notes_for(relative, notes)
                stamp += "".join(notes[note] for note in beside.values())
                if before.get(relative) != stamp:
                    due.append((relative, stamp, beside))
            with con:
                con.executemany("DELETE FROM files WHERE library=? AND path=?", [(library, path) for path in before.keys() - media.keys()])
            read = lambda entry: None if stop() else look_into(root, *entry)
            with ThreadPoolExecutor(4) as pool:
                for number, ((relative, stamp, _), row) in enumerate(zip(due, pool.map(read, due)), 1):
                    if stop():
                        return
                    _progress["now"] = f"Reading {number:,} of {len(due):,}: {relative}"
                    with con:
                        write(con, library, relative, stamp, row)
        _progress["finished"] = time.time()


def notes_for(relative, notes):
    """Which .nfo files speak about a video: {"own": ..., "series": ...}."""
    folder, _, name = relative.rpartition("/")
    inside = lambda place, file: f"{place}/{file}" if place else file
    found = {}
    if explore.KIND.get(name.rpartition(".")[2].lower()) == "video":
        if own := next((note for note in (inside(folder, name.rpartition(".")[0] + ".nfo"), inside(folder, "movie.nfo") if folder else "") if note in notes), None):
            found["own"] = own
        places = [folder, folder.rpartition("/")[0]]
        if series := next((note for place in places if (note := inside(place, "tvshow.nfo")) in notes), None):
            found["series"] = series
    return found


def look_into(root, relative, stamp, beside):
    path = Path(root, *relative.split("/"))
    try:
        facts = probe(path)
        return facts and (describe(relative, facts, {name: read_nfo(Path(root, *note.split("/"))) for name, note in beside.items()}), facts)
    except (OSError, ValueError, TypeError, KeyError, subprocess.TimeoutExpired) as error:
        log.info("%s could not be read for the player: %s", path, error)
        return None


def write(con, library, relative, stamp, row):
    # A file that cannot be played stays in the list, out of sight, so that it is not read again each time.
    about, facts = row or ({"section": "none", "title": "", "sort": ""}, {"seconds": 0})
    kept = {**facts, **{name: about[name] for name in ("plot", "series_plot", "director", "leader") if about.get(name)}}
    values = {**dict.fromkeys(COLUMNS), "genre": "", **{name: value for name, value in about.items() if name in COLUMNS}, "library": library, "path": relative, "stamp": stamp, "found": time.time(),
              "seconds": facts["seconds"], "facts": json.dumps(kept, ensure_ascii=False)}
    con.execute(f"""INSERT INTO files({','.join(COLUMNS)}) VALUES({','.join('?' * len(COLUMNS))}) ON CONFLICT(library,path) DO UPDATE SET
        {','.join(f'{name}=excluded.{name}' for name in COLUMNS if name not in ('library', 'path', 'found'))}""", tuple(values[name] for name in COLUMNS))


def start(database, data):
    streams.start(Path(data, "player-streams"))

    def work():
        while True:
            changed.clear()
            try:
                scan(database, data, changed.is_set)
                _progress.pop("problem", None)
            except Exception as error:
                _progress["problem"] = f"The last round stopped early: {error}"
                log.warning("The player could not go through the libraries: %s", error)
            finally:
                _progress.pop("now", None)
            changed.wait(AGAIN)

    threading.Thread(target=work, name="player", daemon=True).start()


# Showing it

class Shelf:
    """The catalog as one account sees it."""

    def __init__(self, con, data, actor):
        self.con, self.data, self.actor = con, data, actor
        self.libraries = libraries_for(con, actor)
        self.catalog = catalog(data)
        self.mine = f"library IN ({','.join(map(str, self.libraries)) or 'NULL'})"
        self._places = None

    def close(self):
        self.catalog.close()

    def rows(self, rest, *values):
        return self.catalog.execute(f"SELECT * FROM files WHERE {self.mine} AND {rest}", values).fetchall()

    def file(self, id_, *sections):
        rows = self.rows("id=? AND section<>'none'", id_)
        return rows[0] if rows and (not sections or rows[0]["section"] in sections) else None

    @property
    def places(self):
        """How far this account has come: {(library, path): (position, seconds, finished, changed)}."""
        if self._places is None:
            self._places = {(row[0], row[1]): tuple(row[2:]) for row in self.con.execute(
                "SELECT library_id,path,position,seconds,finished,changed FROM player_progress WHERE account=? ORDER BY changed DESC", (self.actor[0],)).fetchall()}
        return self._places

    def path(self, row):
        return shared_links._path(self.con, {"library": row["library"], "path": row["path"]})

    def card(self, row):
        """One film, episode, video or piece of music for the page."""
        position, _, finished, _ = self.places.get((row["library"], row["path"]), (0, 0, 0, 0))
        result = {"id": row["id"], "kind": row["section"], "title": row["title"], "year": row["year"], "seconds": row["seconds"], "position": position, "seen": bool(finished)}
        if row["section"] == EPISODE:
            result.update(series=row["series"], season=row["season"], episode=row["episode"])
        elif row["section"] == TRACK:
            result.update(artist=row["artist"], album=row["album"], disc=row["disc"], track=row["track"])
        return result

    def groups(self, key, section, test="1=1", values=(), order="sort", limit=PAGE, offset=0):
        """Series or albums: one row for each, with the file that stands for it."""
        return self.catalog.execute(f"""SELECT MIN(id) AS id,COUNT(*) AS files,COUNT(DISTINCT season) AS seasons,MAX(found) AS found,MIN(sort) AS sort,MAX(year) AS year,MIN(series) AS series,MIN(album) AS album,
            MIN(json_extract(facts,'$.leader')) AS leader,SUM(seconds) AS seconds,{key} AS key FROM files WHERE {self.mine} AND section=? AND {test} GROUP BY {key}
            ORDER BY {order},{key} LIMIT ? OFFSET ?""", (section, *values, limit, offset)).fetchall()

    def series_card(self, row):
        return {"id": row["id"], "kind": "series", "title": row["series"], "year": row["year"], "files": row["files"], "seasons": row["seasons"]}

    def album_card(self, row):
        return {"id": row["id"], "kind": "album", "title": row["album"], "artist": row["leader"], "year": row["year"], "files": row["files"], "seconds": row["seconds"]}

    def after(self, row, step=1):
        """The next episode or, with -1, the one before."""
        if row["section"] != EPISODE:
            return None
        way, order = (">", "ASC") if step > 0 else ("<", "DESC")
        rows = self.rows(f"section='episode' AND series_key=? AND (season,episode,id) {way} (?,?,?) AND NOT (season=? AND episode=?) ORDER BY season {order},episode {order},id {order} LIMIT 1",
                         row["series_key"], row["season"], row["episode"], row["id"], row["season"], row["episode"])
        return rows[0] if rows else None

    def going_on(self, limit=20):
        """What was begun, and the next episode of each series, the latest first."""
        result, series = [], set()
        for (library, path), (position, seconds, finished, _) in list(self.places.items())[:300]:
            if len(result) >= limit:
                break
            row = next(iter(self.rows("library=? AND path=? AND section<>'none'", library, path)), None)
            if row is None or row["series_key"] and row["series_key"] in series:
                continue
            if row["section"] == EPISODE:
                series.add(row["series_key"])
                if finished:
                    row = self.after(row)
                    if row is None or self.places.get((row["library"], row["path"]), (0, 0, 0))[2]:
                        continue
            elif finished:
                continue
            result.append(self.card(row))
        return result


def home(shelf):
    con = shelf.catalog
    counts = {row[0]: row[1] for row in con.execute(f"""SELECT section,COUNT(DISTINCT CASE section WHEN 'episode' THEN series_key WHEN 'track' THEN album_key ELSE id END) FROM files
        WHERE {shelf.mine} AND section<>'none' GROUP BY section""")}
    newest = lambda section: [shelf.card(row) for row in shelf.rows("section=? ORDER BY found DESC,id DESC LIMIT 20", section)]
    result = {"counts": counts, "going": shelf.going_on(), "films": newest(FILM), "videos": newest(VIDEO),
              "series": [shelf.series_card(row) for row in shelf.groups("series_key", EPISODE, order="found DESC", limit=20)],
              "albums": [shelf.album_card(row) for row in shelf.groups("album_key", TRACK, order="found DESC", limit=20)], "now": _progress.get("now")}
    if shelf.actor[1] == "admin":
        chosen = settings(shelf.con)
        result["admin"] = {"hardware": chosen["hardware"], "conversions": chosen["conversions"], "problem": _progress.get("problem"), "finished": _progress.get("finished"), "card": streams.problem(),
                           "libraries": [{"id": id_, "name": name, "who": chosen["libraries"].get(str(id_))} for id_, name in shelf.con.execute("SELECT id,name FROM libraries ORDER BY name").fetchall()],
                           "accounts": sorted({row[0] for row in shelf.con.execute("SELECT name FROM users").fetchall()} | {name for who in chosen["libraries"].values() if isinstance(who, list) for name in who})}
    return result


def words_test(text, *columns):
    """Every word has to be somewhere in these columns."""
    words = duplicates.plain(text).split()[:8]
    return " AND ".join(["1=1", *("(" + " OR ".join(f"instr(plain({column}),?)>0" for column in columns) + ")" for _ in words)]), [word for word in words for _ in columns]


def listing(shelf, query):
    get = lambda name, default="": query.get(name, [default])[-1]
    section, text, offset = get("section"), get("search")[:200], get("offset", "0")
    offset = int(offset) if offset.isascii() and offset.isdigit() and len(offset) < 9 else 0
    shelf.catalog.create_function("plain", 1, lambda value: duplicates.plain(value) if value else "", deterministic=True)
    order = {"new": "found DESC", "year": "year DESC,sort"}.get(get("order"), "sort")
    genre, test, values = get("genre"), "1=1", []
    if genre:
        test, values = "instr(', '||lower(genre)||',',', '||lower(?)||',')>0", [genre]
    if section in ("films", "videos", "tracks"):
        kind = {"films": FILM, "videos": VIDEO, "tracks": TRACK}[section]
        match, more = words_test(text, "title", *(("artist", "album") if kind == TRACK else ("path",)))
        rows = shelf.rows(f"section=? AND {test} AND {match} ORDER BY {order},id LIMIT ? OFFSET ?", kind, *values, *more, PAGE + 1, offset)
        items = [shelf.card(row) for row in rows]
    elif section == "series":
        match, more = words_test(text, "series")
        items = [shelf.series_card(row) for row in shelf.groups("series_key", EPISODE, f"{test} AND {match}", (*values, *more), order, PAGE + 1, offset)]
    elif section == "albums":
        match, more = words_test(text, "album", "artist", "json_extract(facts,'$.leader')")
        items = [shelf.album_card(row) for row in shelf.groups("album_key", TRACK, f"{test} AND {match}", (*values, *more), {"sort": "MIN(album) COLLATE NOCASE"}.get(order, order), PAGE + 1, offset)]
    elif section == "artists":
        match, more = words_test(text, "json_extract(facts,'$.leader')")
        items = [{"id": row["id"], "kind": "artist", "title": row["leader"], "files": row["albums"]} for row in shelf.catalog.execute(f"""SELECT MIN(id) AS id,MIN(json_extract(facts,'$.leader')) AS leader,
            COUNT(DISTINCT album_key) AS albums FROM files WHERE {shelf.mine} AND section='track' AND {test} AND {match} GROUP BY artist_key ORDER BY artist_key LIMIT ? OFFSET ?""", (*values, *more, PAGE + 1, offset))]
    else:
        raise ValueError("Unknown section")
    genres = {}
    if not offset:
        kind = {"films": FILM, "videos": VIDEO, "series": EPISODE}.get(section, TRACK)
        for row in shelf.catalog.execute(f"SELECT DISTINCT genre FROM files WHERE {shelf.mine} AND section=? AND genre<>''", (kind,)):
            for name in re.split(r"\s*[,;/]\s*", row[0]):
                genres.setdefault(name.casefold(), name)
    return {"items": items[:PAGE], "more": len(items) > PAGE, "genres": sorted((name for name in genres.values() if name), key=str.casefold)[:200]}


def details(shelf, kind, id_):
    row = shelf.file(id_)
    if row is None:
        return None
    facts = json.loads(row["facts"])
    if kind == "series" and row["section"] == EPISODE:
        episodes = shelf.rows("section='episode' AND series_key=? ORDER BY season,episode,path", row["series_key"])
        plot = next((plot for entry in episodes if (plot := json.loads(entry["facts"]).get("series_plot"))), "")
        cards = [{**shelf.card(entry), "plot": json.loads(entry["facts"]).get("plot", "")} for entry in episodes]
        begun = [number for number, card in enumerate(cards) if card["seen"] or card["position"]]
        following = cards[begun[-1] + 1 if begun and cards[begun[-1]]["seen"] and begun[-1] + 1 < len(cards) else begun[-1] if begun else 0]
        return {"id": row["id"], "kind": "series", "title": row["series"], "year": row["year"], "genre": row["genre"], "plot": plot, "episodes": cards, "next": following["id"], "back": beside(shelf, row, "back") is not None}
    if kind == "album" and row["section"] == TRACK:
        tracks = shelf.rows("section='track' AND album_key=? ORDER BY disc,track,path", row["album_key"])
        return {"id": row["id"], "kind": "album", "title": row["album"], "artist": facts.get("leader") or row["artist"], "artistId": row["id"], "year": row["year"], "genre": row["genre"], "tracks": [shelf.card(track) for track in tracks]}
    if kind == "artist" and row["section"] == TRACK:
        albums = shelf.groups("album_key", TRACK, "artist_key=?", (row["artist_key"],), "year")
        return {"id": row["id"], "kind": "artist", "title": facts.get("leader") or row["artist"], "albums": [shelf.album_card(album) for album in albums]}
    if kind == "film" and row["section"] in (FILM, VIDEO, EPISODE):
        video = facts["video"]
        return {**shelf.card(row), "genre": row["genre"], "plot": facts.get("plot", ""), "director": facts.get("director", ""), "library": shelf.libraries[row["library"]][0], "path": row["path"], "back": beside(shelf, row, "back") is not None,
                "about": {"width": video["width"], "height": video["height"], "codec": video["codec"], "hdr": bool(video["hdr"])},
                "sounds": [sound_label(sound) for sound in facts["sounds"]], "words": [words["label"] for words in all_words(shelf, row, facts)]}
    return None


def find_title(con, data, title, year=None, kind=FILM, actor=("", "admin")):
    """The address of a film or series on the Player page, or None. `kind` is "film" or "series"."""
    shelf = Shelf(con, data, actor)
    try:
        column, section = ("series", EPISODE) if kind == "series" else ("title", FILM)
        shelf.catalog.create_function("plain", 1, lambda value: duplicates.plain(value) if value else "", deterministic=True)
        rows = shelf.rows(f"section=? AND plain({column})=? ORDER BY id", section, duplicates.plain(title))
        rows = [row for row in rows if not year or not row["year"] or abs(row["year"] - int(year)) <= 1]
        return f"#player/{'series' if kind == 'series' else 'film'}/{rows[0]['id']}" if rows else None
    finally:
        shelf.close()


# Pictures

def beside(shelf, row, what):
    """The picture that lies beside a film, series or album, or None."""
    root = Path(shelf.libraries[row["library"]][1])
    path = Path(root, *row["path"].split("/"))
    folder, stem = path.parent, path.stem
    if what == "album":
        names = [(folder, name) for name in ("cover", "folder", "front", "album")]
        if re.fullmatch(r"(?:cd|disc|disk) ?\d+", folder.name, re.I):
            names += [(folder.parent, name) for name in ("cover", "folder", "front", "album")]
    elif what == "series":
        above = folder.parent if SEASON.fullmatch(folder.name) else folder
        names = [(above, name) for name in ("poster", "folder", "cover", "show")] if above != root else []
        names += [(folder, name) for name in ("poster", "folder", "cover")] if folder != root else []
    elif what == "back":
        above = folder.parent if row["section"] == EPISODE and SEASON.fullmatch(folder.name) else folder
        names = [(folder, stem + "-fanart"), (folder, stem + "-backdrop"), *([(above, name) for name in ("fanart", "backdrop", "background")] if above != root else [])]
    elif row["section"] == EPISODE:
        names = [(folder, stem + "-thumb"), (folder, stem)]
    else:
        names = [(folder, stem + "-poster"), (folder, stem)]
        # A picture without a name of its own belongs to the only film in a folder.
        prefix = row["path"].rpartition("/")[0] + "/"
        if folder != root and shelf.catalog.execute("SELECT COUNT(*) FROM files WHERE library=? AND section<>'none' AND substr(path,1,?)=?", (row["library"], len(prefix), prefix)).fetchone()[0] < 2:
            names += [(folder, name) for name in ("poster", "folder", "cover", "movie")]
    real = root.resolve()
    for place, name in names:
        for suffix in (".jpg", ".jpeg", ".png", ".webp"):
            picture = place / (name + suffix)
            if picture.is_file() and picture.resolve().is_relative_to(real):
                return picture
    return None


def picture(shelf, what, id_):
    """The JPEG for a card, or None."""
    row = shelf.file(id_)
    if row is None or what not in ("film", "series", "album", "back"):
        return None
    source = beside(shelf, row, what)
    if source is None and what == "back":
        return None
    kind = "image" if source else "video"
    source = source or shelf.path(row)
    most = 1600 if what == "back" else 480
    name = hashlib.sha256(json.dumps([str(source), source.stat().st_mtime_ns, most]).encode()).hexdigest()
    kept = shelf.catalog.execute("SELECT raw FROM pictures WHERE name=?", (name,)).fetchone()
    if kept is None:
        with _drawing:
            try:
                raw = explore.small_picture(source, kind, {} if row["section"] == TRACK or kind == "image" else {"seconds": row["seconds"]}, most) or b""
            except (OSError, ValueError, subprocess.TimeoutExpired):
                raw = b""
        with shelf.catalog:
            shelf.catalog.execute("INSERT OR REPLACE INTO pictures VALUES(?,?,?)", (name, raw, time.time()))
        return raw or None
    return kept[0] or None


# Playing it

LANGUAGES = {code: row[-1].split(";")[0] for row in json.loads(Path(__file__).with_name("iso639.json").read_text(encoding="utf-8")) for code in row[:3] if code}


def language(code):
    """The name of a language for a list, or its code when nobody knows it."""
    return LANGUAGES.get(code.lower(), code) if code and code.lower() != "und" else ""


def sound_label(sound):
    loud = {1: "mono", 2: "stereo", 6: "5.1", 8: "7.1"}.get(sound["channels"], f"{sound['channels']} channels" if sound["channels"] else "")
    return " · ".join(part for part in (language(sound["language"]) or "Sound", sound["name"], sound["codec"].upper(), loud) if part)


def all_words(shelf, row, facts):
    """Every subtitle of a film: inside it ("e" and its number) and beside it ("s" and its place in the folder)."""
    result = [{"key": f"e{words['index']}", "language": words["language"], "picture": words["picture"], "forced": words["forced"],
               "label": " · ".join(part for part in (language(words["language"]) or "Subtitles", words["name"], "forced" if words["forced"] and "forced" not in words["name"].casefold() else "") if part)} for words in facts["words"]]
    for number, path in enumerate(sidecars(shelf, row)):
        middle = path.name[len(Path(row["path"]).stem):].rpartition(".")[0].strip(". _-")
        code = next((part for part in re.split(r"[. _-]+", middle) if language(part) != part and language(part)), "")
        result.append({"key": f"s{number}", "language": code, "picture": False, "forced": "forced" in middle.casefold(), "label": (language(code) if middle.casefold() == code.casefold() else middle) or "Subtitles"})
    return result


def sidecars(shelf, row):
    path = Path(shelf.libraries[row["library"]][1], *row["path"].split("/"))
    try:
        return sorted(entry for entry in path.parent.iterdir() if entry.suffix.lower().lstrip(".") in SIDECARS and re.match(re.escape(path.stem) + r"(?:[. _-]|$)", entry.stem) and entry.is_file())
    except OSError:
        return []


def container(facts, path):
    """The word for the wrapping of a file that the page uses when it says what its browser can play."""
    form, suffix = facts["form"], Path(path).suffix.lower().lstrip(".")
    if "matroska" in form:
        return "webm" if suffix == "webm" else "mkv"
    return "mp4" if "mp4" in form else form.split(",")[0]


def codec_name(video):
    return video["codec"] + ("10" if video["deep"] and video["codec"] == "hevc" else "")


def decide(facts, path, *, can=frozenset(), sound=None, burn=None, quality="", way="auto"):
    """How to play a file: "direct" as it is, "copy" in another wrapping, or "convert"."""
    video, sounds = facts["video"], facts["sounds"]
    chosen = next((entry for entry in sounds if entry["index"] == sound), None) or next((entry for entry in sounds if entry["default"]), sounds[0] if sounds else None)
    form = container(facts, path)
    if video is None:
        direct = way == "auto" and form in can and chosen["codec"] in can
        return {"way": "direct" if direct else "convert", "sound": chosen}
    limit = streams.QUALITIES.get(quality)
    fits = limit is None or video["height"] <= limit[1] and video["width"] <= limit[0] and 0 < facts["bits"] <= limit[2] * 1250
    # Eight bits are what every H.264 player knows.
    known = video["plain"] and not (video["deep"] and video["codec"] == "h264")
    if way == "auto" and burn is None and fits and known and form in can and codec_name(video) in can and (chosen is None or chosen["codec"] in can and chosen is sounds[0]):
        return {"way": "direct", "sound": chosen}
    if way in ("auto", "copy") and burn is None and fits and known and not video["turned"] and not video["interlaced"] and video["codec"] in ("h264", "hevc") and "stream-" + codec_name(video) in can:
        return {"way": "copy", "sound": chosen}
    return {"way": "convert", "sound": chosen}


def cutting(path, facts, way):
    """Where the pieces of a stream begin, or None when this way does not work for this file."""
    if way != "copy":
        return streams.cuts(facts["seconds"])
    return streams.cuts(facts["seconds"], streams.key_frames(path, facts["start"]))


def play(shelf, id_, query):
    """What the page needs to play a file."""
    row = shelf.file(id_)
    if row is None:
        return None
    path, facts = shelf.path(row), json.loads(row["facts"])
    get = lambda name: query.get(name, [""])[-1]
    can = frozenset(get("can").split(",")[:60])
    quality = get("quality") if get("quality") in streams.QUALITIES else ""
    way = get("way") if get("way") in ("auto", "copy", "convert") else "auto"
    words = all_words(shelf, row, facts)
    burn = next((int(entry["key"][1:]) for entry in words if entry["picture"] and entry["key"] == get("words")), None)
    chosen = decide(facts, path, can=can, sound=int(get("sound")) if re.fullmatch(r"\d{1,4}", get("sound")) else None, burn=burn, quality=quality, way=way)
    if chosen["way"] == "copy" and cutting(path, facts, "copy") is None:
        chosen["way"] = "convert"
    viewer = get("viewer")
    if chosen["way"] != "direct" and not VIEWER.match(viewer):
        raise ValueError("The page is out of date. Load it again")
    if chosen["way"] == "convert" and facts["video"] and not streams.free((shelf.actor[0], viewer), settings(shelf.con)["conversions"]):
        raise ValueError("The server is converting as many movies as it may at once. Try again later, or choose the quality Original")
    sound = chosen["sound"]
    if chosen["way"] == "direct":
        address = f"/player/file/{id_}"
    else:
        name = "-".join((chosen["way"], quality or "0", str(sound["index"]) if sound else "x", str(burn) if burn is not None else "x"))
        address = f"/player/stream/{viewer}/{id_}/{name}/index.m3u8"
    neighbours = {name: entry and shelf.card(entry) for name, entry in (("next", shelf.after(row)), ("previous", shelf.after(row, -1)))}
    return {**shelf.card(row), **neighbours, "way": chosen["way"], "address": address, "sound": sound and sound["index"], "sounds": [{"index": entry["index"], "language": entry["language"], "label": sound_label(entry)} for entry in facts["sounds"]],
            "words": [{**entry, "address": None if entry["picture"] else f"/player/words/{id_}/{entry['key']}.vtt"} for entry in words], "chapters": facts["chapters"],
            "height": facts["video"] and facts["video"]["height"]}


def stream_plan(shelf, id_, name):
    """The plan behind the address of a stream, or None."""
    parts = re.fullmatch(r"(copy|convert)-(0|1080|720|480|360)-(\d{1,4}|x)-(\d{1,4}|x)", name)
    row = shelf.file(id_) if parts else None
    if row is None:
        return None
    path, facts = shelf.path(row), json.loads(row["facts"])
    sound = next((entry for entry in facts["sounds"] if str(entry["index"]) == parts[3]), None)
    burn = next((entry["index"] for entry in facts["words"] if entry["picture"] and str(entry["index"]) == parts[4]), None)
    points = cutting(path, facts, parts[1])
    if points is None or sound is None and facts["video"] is None:
        return None
    return {"path": path, "points": points, "seconds": facts["seconds"], "video": facts["video"], "copy": parts[1] == "copy", "quality": parts[2], "sound": sound, "burn": burn,
            "copy_sound": bool(sound and sound["codec"] == "aac")}


def words_text(shelf, id_, key):
    """A subtitle as WebVTT, or None. Those inside a film are read once and kept, because the whole file has to be read for them."""
    row = shelf.file(id_)
    if row is None:
        return None
    facts, ffmpeg = json.loads(row["facts"]), os.environ.get("NOCTIFLUX_CONVERT_FFMPEG") or shutil.which("ffmpeg")
    if key[0] == "s":
        beside_it = sidecars(shelf, row)
        if int(key[1:]) >= len(beside_it):
            return None
        path = beside_it[int(key[1:])]
        kind = {"vtt": "webvtt", "srt": "srt"}.get(path.suffix.lower().lstrip("."), "ass")
        result = child_process.run([ffmpeg, "-v", "error", "-f", kind, "-i", "pipe:0", "-f", "webvtt", "-"], input=explore.read_text(path).encode(), capture_output=True, timeout=60)
        return result.stdout or None
    index = int(key[1:])
    texts = [words["index"] for words in facts["words"] if not words["picture"]]
    if index not in texts:
        return None
    path = shelf.path(row)
    folder = Path(shelf.data, "player-words", hashlib.sha256(f"{row['library']}\n{row['path']}\n{row['stamp']}".encode()).hexdigest()[:40])
    with _lock:
        reading = _readings.setdefault(folder.name, threading.Lock())
    with reading:
        if not folder.is_dir():
            keep_words(folder.parent)
            making = folder.with_name(folder.name + ".new")
            shutil.rmtree(making, ignore_errors=True)
            making.mkdir(parents=True)
            outputs = [part for number in texts for part in ("-map", f"0:{number}", "-f", "webvtt", str(making / f"{number}.vtt"))]
            child_process.run([ffmpeg, "-nostdin", "-v", "error", "-i", "file:" + str(path), *outputs], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1800)
            making.rename(folder)
        folder.touch()
    try:
        return (folder / f"{index}.vtt").read_bytes() or None
    except FileNotFoundError:
        return None


def keep_words(folder, most=2000):
    """Forget the subtitles that nobody has used for the longest time."""
    if folder.is_dir():
        for old in sorted(folder.iterdir(), key=lambda entry: entry.stat().st_mtime, reverse=True)[most:]:
            shutil.rmtree(old, ignore_errors=True)


# The answers of the server

def serve(handler, database, data):
    """GET /player and everything below it."""
    with closing(database()) as con:
        if not auth.authorize(handler, con):
            return
        address = urlsplit(handler.path)
        parts, query = address.path.removeprefix("/player").strip("/").split("/"), parse_qs(address.query, max_num_fields=20)
        shelf = Shelf(con, data, handler.actor)
        try:
            answer = respond(handler, shelf, parts, query)
            chosen = settings(con)
            con.rollback()
        except streams.Busy:
            return handler.reply({"error": "The server is converting as many movies as it may at once"}, code=503, headers=NO_STORE)
        except ValueError as error:
            return handler.reply({"error": str(error)}, code=409, headers=NO_STORE)
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            log.warning("%s could not be played: %s", address.path, error)
            return handler.reply({"error": "This file cannot be read at the moment" if isinstance(error, OSError) else str(error)}, code=502, headers=NO_STORE)
        finally:
            shelf.close()
    # A film can take hours. Until it ends nothing holds on to the database.
    if answer is None:
        return handler.send_error(404)
    if isinstance(answer, Path):
        return shared_links.send_file(handler, answer, "download" in query)
    if isinstance(answer, tuple) and answer[0] == "piece":
        _, viewer, name, number, plan = answer
        try:
            raw = streams.piece(viewer, name, number, plan, hardware=chosen["hardware"], most=chosen["conversions"])
        except streams.Busy:
            return handler.reply({"error": "The server is converting as many movies as it may at once"}, code=503, headers=NO_STORE)
        except (OSError, RuntimeError) as error:
            log.warning("%s could not be converted: %s", address.path, error)
            return handler.reply({"error": f"The conversion failed: {error}"}, code=502, headers=NO_STORE)
        return handler.reply(raw, "video/mp2t", headers=NO_STORE) if raw else handler.send_error(404)
    raw, kind, headers = answer if isinstance(answer, tuple) else (answer, "application/json", NO_STORE)
    return handler.reply(raw, kind, headers=headers)


def respond(handler, shelf, parts, query):
    if parts == [""]:
        return home(shelf)
    if parts == ["list"]:
        return listing(shelf, query)
    number = lambda text: int(text) if text.isascii() and text.isdigit() and len(text) < 16 else -1
    what, *rest = parts
    if what in ("film", "series", "album", "artist") and len(rest) == 1:
        return details(shelf, what, number(rest[0]))
    if what == "play" and len(rest) == 1:
        return play(shelf, number(rest[0]), query)
    if what == "art" and len(rest) == 2:
        raw = picture(shelf, rest[0], number(rest[1]))
        return raw and (raw, "image/jpeg", {"Cache-Control": "private, max-age=3600"})
    if what == "file" and len(rest) == 1:
        row = shelf.file(number(rest[0]))
        return row and shelf.path(row)
    if what == "words" and len(rest) == 2 and re.fullmatch(r"[es]\d{1,4}\.vtt", rest[1]):
        raw = words_text(shelf, number(rest[0]), rest[1][:-4])
        return raw and (raw, "text/vtt; charset=utf-8", {"Cache-Control": "private, max-age=300"})
    if what == "stream" and len(rest) == 4 and VIEWER.match(rest[0]):
        viewer, id_, name, piece = (shelf.actor[0], rest[0]), number(rest[1]), rest[2], rest[3]
        if piece == "index.m3u8":
            plan = stream_plan(shelf, id_, name)
            return plan and (streams.listing(plan["points"], plan["seconds"]).encode(), "application/vnd.apple.mpegurl", NO_STORE)
        # The rights are asked for each piece, so what an administrator takes back stops at once.
        if re.fullmatch(r"\d{1,6}\.ts", piece) and (row := shelf.file(id_)):
            plan = stream_plan(shelf, id_, name) if streams.needs(viewer, full := f"{id_}/{row['stamp']}/{name}") else None
            return "piece", viewer, full, int(piece[:-3]), lambda: plan
    return None


def act(con, data, obj, actor, ip):
    action = obj.get("action")
    if action in ("place", "seen"):
        return keep_place(con, data, obj, actor)
    if action == "stop":
        if VIEWER.match(str(obj.get("viewer"))):
            streams.stop((actor[0], obj["viewer"]))
        return {}
    if actor[1] != "admin":
        raise PermissionError
    if action == "look":
        changed.set()
        return {}
    if action != "configure":
        raise ValueError("Unknown action")
    known = {str(row[0]) for row in con.execute("SELECT id FROM libraries").fetchall()}
    chosen, hardware, conversions = obj.get("libraries"), obj.get("hardware"), obj.get("conversions")
    if not isinstance(chosen, dict) or not all(who in (EVERYONE, ADMINS) if isinstance(who, str) else isinstance(who, list) and len(who) <= 1000 and all(isinstance(name, str) and name for name in who) for who in chosen.values()):
        raise ValueError("Choose the libraries, and who may play from them")
    if hardware not in streams.HARDWARE:
        raise ValueError("Choose what converts the movies")
    if type(conversions) is not int or not 0 <= conversions <= 20:
        raise ValueError("Convert 0–20 movies at once")
    with con:
        store(con, {"libraries": {id_: who for id_, who in chosen.items() if id_ in known}, "hardware": hardware, "conversions": conversions})
        audit_log.observed(con, "System", "player", "Saved", "Settings of the player", *actor, ip)
    changed.set()
    return {}


def keep_place(con, data, obj, actor):
    """Note how far somebody has come, or that something was seen or not."""
    ids = obj.get("ids") if obj["action"] == "seen" else [obj.get("id")]
    if not isinstance(ids, list) or not 0 < len(ids) <= 2000 or not all(type(id_) is int for id_ in ids):
        raise ValueError("Choose what was played")
    shelf = Shelf(con, data, actor)
    try:
        rows = [row for id_ in ids if (row := shelf.file(id_))]
    finally:
        shelf.close()
    if not rows:
        raise ValueError("This is no longer in the libraries")
    if obj["action"] == "seen":
        if type(obj.get("seen")) is not bool:
            raise ValueError("Choose whether it was seen")
        position, finished = 0, obj["seen"]
    else:
        position = obj.get("position")
        if type(position) not in (int, float) or not 0 <= position < 10 ** 7:
            raise ValueError("Enter how far it was played")
        row = rows[0]
        if VIEWER.match(str(obj.get("viewer"))) and row["section"] != TRACK:
            streams.seen_playing((actor[0], obj["viewer"]), not obj.get("paused"))
        if row["section"] == TRACK and row["seconds"] < WORTH_KEEPING:
            return {}
        finished = position >= row["seconds"] * SEEN
        # Nobody wants to go on after the first few seconds. A second look at something seen does not make it unseen.
        if not finished and position < min(30, row["seconds"] * .05):
            return {}
    now = time.time()
    with con:
        for row in rows:
            key = actor[0], row["library"], row["path"]
            if obj["action"] == "seen" and not finished:
                con.execute("DELETE FROM player_progress WHERE account=? AND library_id=? AND path=?", key)
                continue
            con.execute("""INSERT INTO player_progress(account,library_id,path,position,seconds,finished,changed) VALUES(?,?,?,?,?,?,?) ON CONFLICT(account,library_id,path)
                DO UPDATE SET position=excluded.position,seconds=excluded.seconds,finished=excluded.finished,changed=excluded.changed""", (*key, 0 if finished else position, row["seconds"], int(finished), now))
    return {"seen": bool(finished)}
