"""People search for a film or a series and ask for it. An administrator approves or declines, and Radarr or Sonarr fetches it.

Titles come from TMDB, or from Radarr and Sonarr when there is no TMDB token. What is in the libraries already
is recognized by the names of the files.
"""
from collections import OrderedDict
from contextlib import closing
from http.client import HTTPException
import json
import logging
import os
from pathlib import Path
import re
import threading
import time
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request
from uuid import uuid4

import audit_log
import duplicates
import file_server_settings
import library_health
import media_connections
import native_email
import native_tmdb
import notification_delivery
import player
import plugin_settings
import torrents
from outbound_guard import reason, urlopen

FILM, SHOW = "film", "show"
KINDS = (FILM, SHOW)
SERVICE = {FILM: "Radarr", SHOW: "Sonarr"}
WAITING, APPROVED, GETTING, AVAILABLE, DECLINED = "Waiting", "Approved", "Getting", "Available", "Declined"
OPEN = (WAITING, APPROVED, GETTING)
STORAGE_SCHEMAS = (
    ("media_request_settings", """CREATE TABLE media_request_settings(
        id INTEGER PRIMARY KEY CHECK(id=1), settings TEXT NOT NULL)"""),
    ("media_requests", """CREATE TABLE media_requests(
        id INTEGER PRIMARY KEY, kind TEXT NOT NULL, tmdb INTEGER, tvdb INTEGER, status TEXT NOT NULL,
        created REAL NOT NULL, changed REAL NOT NULL, document TEXT NOT NULL)"""),
    # amount: how many films or seasons count towards the limit. It is 0 for who joined a request of somebody else.
    ("media_request_people", """CREATE TABLE media_request_people(
        request INTEGER NOT NULL, account TEXT NOT NULL, note TEXT NOT NULL, added REAL NOT NULL, amount INTEGER NOT NULL,
        PRIMARY KEY(request,account))"""),
    # An empty account stands for the service that tells the administrators.
    ("media_request_news", """CREATE TABLE media_request_news(
        id TEXT PRIMARY KEY, account TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL, created REAL NOT NULL,
        due REAL NOT NULL, tries INTEGER NOT NULL)"""),
)
DEFAULTS = {"automatic": [], "films": 0, "seasons": 0, "days": 7, "mail": False, "service": "", "language": "en-US", "folders": [],
            "Radarr": {"profile": 0, "folder": ""}, "Sonarr": {"profile": 0, "folder": ""}}
LISTS = {"trending": "/trending/all/week", "films": "/movie/popular", "shows": "/tv/popular", "cinema": "/movie/now_playing", "upcoming": "/movie/upcoming"}
LISTED = 300
REMEMBERED, REMEMBER_SECONDS = 300, 900
SHELF_SECONDS = 1800
ASK_AGAIN = 120
MOST_TORRENTS = 50
RETRY = (60, 300, 900, 3600)
NEWS_TRIES = 5
ANSWER = 32 * 1024 * 1024
PICTURE_BYTES = 4 * 1024 * 1024
PICTURES = {"tmdb": "https://image.tmdb.org/t/p/w342/", "tvdb": "https://artworks.thetvdb.com/"}
PICTURE_PATH = re.compile(r"(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+\.(?:jpg|jpeg|png|webp)", re.ASCII)
LANGUAGE = re.compile(r"[a-z]{2}(-[A-Z]{2})?")
CLIP = re.compile(r"(?<![a-z0-9])(sample|trailer|teaser|featurette|interview|scene|deleted|short|behind ?the ?scenes)(?![a-z0-9])")

changed = threading.Event()
_answers, _pictures = OrderedDict(), OrderedDict()
_lock = threading.Lock()
_shelf = {"made": 0, "films": {}, "shows": {}}
_asked_at = 0
log = logging.getLogger(__name__)


class ServiceError(ValueError):
    def __init__(self, text, code=None):
        super().__init__(text)
        self.code = code


class Lost(ValueError):
    """Somebody removed the title from Radarr or Sonarr, or its torrent. It is not added again without being told to."""


def setup(con):
    for _, schema in STORAGE_SCHEMAS:
        con.execute(schema.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))


def settings(con):
    row = con.execute("SELECT settings FROM media_request_settings WHERE id=1").fetchone()
    return {**DEFAULTS, **(json.loads(row[0]) if row else {})}


def store_settings(con, values):
    con.execute("""INSERT INTO media_request_settings(id,settings) VALUES(1,?)
        ON CONFLICT(id) DO UPDATE SET settings=excluded.settings""", (json.dumps(values),))


# ----- accounts

def forget(con, account):
    """An account is gone. What nobody wants any more and nobody approved yet goes with it."""
    con.execute("DELETE FROM media_request_people WHERE account=?", (account,))
    con.execute("DELETE FROM media_request_news WHERE account=?", (account,))
    con.execute("DELETE FROM media_requests WHERE status=? AND NOT EXISTS(SELECT 1 FROM media_request_people p WHERE p.request=media_requests.id)", (WAITING,))
    chosen = settings(con)
    if account in chosen["automatic"]:
        store_settings(con, {**chosen, "automatic": [name for name in chosen["automatic"] if name != account]})


def rename(con, old, new):
    con.execute("DELETE FROM media_request_people WHERE account=?", (new,))
    con.execute("UPDATE media_request_people SET account=? WHERE account=?", (new, old))
    con.execute("UPDATE media_request_news SET account=? WHERE account=?", (new, old))
    chosen = settings(con)
    if old in chosen["automatic"]:
        store_settings(con, {**chosen, "automatic": [new if name == old else name for name in chosen["automatic"]]})


# ----- Radarr and Sonarr

def connection(con, service):
    """The saved address and key, or None when the service is not set up."""
    saved = media_connections.settings(service, con)
    server, key = saved["server_url"].strip().rstrip("/"), saved["access_token"].strip()
    return {"service": service, "server": server, "key": key} if server and key else None


def call(link, endpoint, body=None, method=None):
    request = Request(f"{link['server']}/api/v3/{endpoint}", data=None if body is None else json.dumps(body).encode(), method=method,
                      headers={"X-Api-Key": link["key"], "Content-Type": "application/json", "Accept": "application/json"})
    service = link["service"]
    try:
        with urlopen(request, timeout=60) as response:
            raw = response.read(ANSWER + 1)
        if len(raw) > ANSWER:
            raise ServiceError(f"{service} sent too large an answer")
        return json.loads(raw) if raw.strip() else None
    except HTTPError as error:
        with error:
            raw = error.read(65536)
        if error.code in (401, 403):
            raise ServiceError(f"{service} refused the API key", error.code) from None
        raise ServiceError(f"{service} answered with {error.code}" + said(raw), error.code) from None
    except ServiceError:
        raise
    except (OSError, HTTPException, ValueError) as error:
        raise ServiceError(f"{service} did not answer: {reason(error)}") from error


def said(raw):
    """What the service has to say about a refused request."""
    try:
        answer = json.loads(raw)
        rows = answer if isinstance(answer, list) else [answer]
        texts = [str(row.get("errorMessage") or row.get("message") or "") for row in rows if isinstance(row, dict)]
    except ValueError:
        return ""
    text = " ".join(" ".join(texts).split())
    return ": " + text[:300] if text else ""


def choices(con, kind):
    """The quality profiles and folders an administrator can pick from."""
    link = connection(con, SERVICE[kind])
    if link is None:
        return {"service": SERVICE[kind], "connected": False, "profiles": [], "folders": []}
    con.commit()
    return {"service": link["service"], "connected": True,
            "profiles": [{"id": row["id"], "name": row["name"]} for row in call(link, "qualityprofile")],
            "folders": [{"path": row["path"], "free": row.get("freeSpace")} for row in call(link, "rootfolder")]}


# ----- what there is to ask for

def remembered(key, make):
    now = time.time()
    with _lock:
        kept = _answers.get(key)
        if kept and kept[0] > now:
            return kept[1]
    made = make()
    with _lock:
        _answers[key] = (now + REMEMBER_SECONDS, made)
        _answers.move_to_end(key)
        while len(_answers) > REMEMBERED:
            _answers.popitem(last=False)
    return made


def tmdb_settings(con):
    """What native_tmdb needs to sign in, or None."""
    saved = plugin_settings.values(con, "TMDB")
    ready = saved.get("access_token") or os.environ.get("NOCTIFLUX_TMDB_TOKEN") or os.environ.get("NOCTIFLUX_TMDB_API_KEY")
    return {"tmdb": saved} if ready else None


def sources(con):
    return {"tmdb": tmdb_settings(con) is not None, **{kind: connection(con, SERVICE[kind]) is not None for kind in KINDS}}


def tmdb(signed, endpoint, **values):
    def make():
        with plugin_settings.using(signed):
            return native_tmdb.fetch(endpoint, **values)
    return remembered(("tmdb", signed["tmdb"].get("access_token"), endpoint, json.dumps(values, sort_keys=True)), make)


def number(value):
    return value if type(value) is int and 0 < value < 2**31 else None


def picture_of(address):
    """A poster's address as this server hands it out. Anything from an unknown place is left out."""
    if not isinstance(address, str) or not address:
        return None
    parts = urlsplit(address)
    if not parts.netloc:
        place, path = "tmdb", parts.path.lstrip("/")
    elif parts.hostname == "image.tmdb.org":
        place, path = "tmdb", parts.path.rpartition("/")[2]
    elif parts.hostname == "artworks.thetvdb.com":
        place, path = "tvdb", parts.path.lstrip("/")
    else:
        return None
    return f"{place}/{path}" if PICTURE_PATH.fullmatch(path) else None


def year_of(date):
    return int(date[:4]) if isinstance(date, str) and re.match(r"\d{4}", date) else None


def from_tmdb(entry, kind=None):
    kind = kind or {"movie": FILM, "tv": SHOW}.get(entry.get("media_type"))
    if kind is None or number(entry.get("id")) is None:
        return None
    film = kind == FILM
    return {"kind": kind, "source": "tmdb", "id": entry["id"], "tmdb": entry["id"],
            "tvdb": number((entry.get("external_ids") or {}).get("tvdb_id")),
            "title": entry.get("title" if film else "name") or "", "original": entry.get("original_title" if film else "original_name") or "",
            "year": year_of(entry.get("release_date" if film else "first_air_date")), "overview": entry.get("overview") or "",
            "poster": picture_of(entry.get("poster_path"))}


def from_service(entry, kind):
    source = "tmdb" if kind == FILM else "tvdb"
    key = number(entry.get(source + "Id"))
    if key is None:
        return None
    images = entry.get("images") or []
    poster = entry.get("remotePoster") or next((image.get("remoteUrl") for image in images if image.get("coverType") == "poster"), None)
    return {"kind": kind, "source": source, "id": key, "tmdb": number(entry.get("tmdbId")), "tvdb": number(entry.get("tvdbId")),
            "title": entry.get("title") or "", "original": entry.get("originalTitle") or "", "year": number(entry.get("year")),
            "overview": entry.get("overview") or "", "poster": picture_of(poster)}


def cards(rows, make):
    return [card for card in map(make, rows or []) if card and card["title"]]


def search(con, text, kind, page):
    signed, language = tmdb_settings(con), settings(con)["language"]
    links = {name: connection(con, SERVICE[name]) for name in KINDS}
    con.commit()  # Hold nothing while a service answers.
    if signed:
        endpoint = {FILM: "/search/movie", SHOW: "/search/tv"}.get(kind, "/search/multi")
        found = tmdb(signed, endpoint, query=text, page=page, language=language, include_adult="false")
        return cards(found.get("results"), lambda row: from_tmdb(row, kind)), page < (found.get("total_pages") or 0)
    asked = [name for name in ([kind] if kind else KINDS) if links[name]]
    if not asked:
        raise ValueError("Requests are not set up yet. An administrator has to enter a TMDB access token, or connect Radarr or Sonarr.")
    result, problems = [], []
    for name in asked:
        endpoint = ("movie" if name == FILM else "series") + "/lookup?" + urlencode({"term": text})
        try:
            rows = remembered((links[name]["server"], endpoint), lambda: call(links[name], endpoint))
        except ServiceError as error:
            problems.append(error)
            continue
        result.append(cards(rows, lambda row: from_service(row, name))[:20])
    if problems and not result:
        raise problems[0]
    # One of each in turn, because either list has its best answer first.
    longest = max(map(len, result), default=0)
    return [rows[place] for place in range(longest) for rows in result if place < len(rows)], False


def browse(con, name, page):
    if name not in LISTS:
        raise ValueError("Choose one of the lists")
    signed, language = tmdb_settings(con), settings(con)["language"]
    con.commit()
    if not signed:
        raise ValueError("The lists need a TMDB access token")
    kind = {"trending": None, "shows": SHOW}.get(name, FILM)
    found = tmdb(signed, LISTS[name], page=page, language=language)
    return cards(found.get("results"), lambda row: from_tmdb(row, kind)), page < (found.get("total_pages") or 0)


def describe(con, kind, source, key):
    """One film, or one series with its seasons, asked from the service itself and never taken from the browser."""
    if kind not in KINDS or source not in ("tmdb", "tvdb") or number(key) is None or kind == FILM and source != "tmdb":
        raise ValueError("Choose a movie or a series")
    signed, link, language = tmdb_settings(con), connection(con, SERVICE[kind]), settings(con)["language"]
    con.commit()
    if source == "tmdb" and signed:
        entry = tmdb(signed, f"/{'movie' if kind == FILM else 'tv'}/{key}", language=language, append_to_response="external_ids")
        card = from_tmdb(entry, kind) if entry else None
        seasons = {row["season_number"]: row.get("episode_count") or 0 for row in entry.get("seasons") or []}
    elif link:
        endpoint = f"movie/lookup/tmdb?tmdbId={key}" if kind == FILM else f"series/lookup?term={source}:{key}"
        rows = remembered((link["server"], endpoint), lambda: call(link, endpoint))
        entry = next((row for row in (rows if isinstance(rows, list) else [rows]) if row and row.get(source + "Id") == key), None)
        card = from_service(entry, kind) if entry else None
        seasons = {row["seasonNumber"]: (row.get("statistics") or {}).get("totalEpisodeCount") or 0 for row in (entry or {}).get("seasons") or []}
    else:
        raise ValueError("Requests are not set up yet. An administrator has to enter a TMDB access token, or connect Radarr or Sonarr.")
    if card is None:
        raise ValueError("This title is not known any more")
    # Specials are not offered: most of them never appear anywhere.
    return {**card, "seasons": {str(season): count for season, count in sorted(seasons.items()) if season > 0}} if kind == SHOW else card


def picture(address):
    """The bytes of a poster and their type. The browser never contacts TMDB or TheTVDB itself."""
    place, _, path = address.partition("/")
    if place not in PICTURES or not PICTURE_PATH.fullmatch(path):
        return None
    with _lock:
        if address in _pictures:
            _pictures.move_to_end(address)
            return _pictures[address]
    try:
        with urlopen(Request(PICTURES[place] + path, headers={"User-Agent": "Noctiflux"}), timeout=20) as response:
            raw = response.read(PICTURE_BYTES + 1)
    except (OSError, HTTPException, ValueError):
        return None
    kind = ("image/jpeg" if raw.startswith(b"\xff\xd8\xff") else "image/png" if raw.startswith(b"\x89PNG\r\n") else
            "image/webp" if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP" else None)
    if kind is None or len(raw) > PICTURE_BYTES:
        return None
    with _lock:
        _pictures[address] = (raw, kind)
        while len(_pictures) > 100:
            _pictures.popitem(last=False)
    return raw, kind


# ----- what is in the libraries

def note_file(shelf, relative):
    """Files what a name says under its title. Names that say nothing go by their folder."""
    path = Path(relative)
    if path.suffix.lower().lstrip(".") not in library_health.VIDEO or CLIP.search(duplicates.plain(path.stem)):
        return
    found = duplicates.title(relative)
    if found is None and len(path.parts) > 1:
        found = duplicates.title(path.parts[-2] + ".mkv")
    if found is None:
        return
    if episode := re.match(r"(.+) s(\d+)e([\d-]+)", found):
        numbers = [int(part) for part in episode[3].split("-") if part]
        # Files of two episodes can say "e01-e02" or "e01-e03": everything between is in them.
        shelf["shows"].setdefault(episode[1], {}).setdefault(int(episode[2]), set()).update(range(min(numbers), min(max(numbers), min(numbers) + 50) + 1))
    elif film := re.match(r"(.+) \((\d{4})\)", found):
        shelf["films"].setdefault(film[1], set()).add(int(film[2]))


def take_stock(database):
    global _shelf
    with closing(database()) as con:
        roots = [path for path, in con.execute("SELECT path FROM libraries ORDER BY id").fetchall()] + settings(con)["folders"]
    shelf = {"films": {}, "shows": {}}
    for root in dict.fromkeys(roots):
        folder = Path(root)
        if not folder.is_dir():
            continue
        for path, _ in duplicates.candidates(folder):
            note_file(shelf, path.relative_to(folder).as_posix())
    _shelf = {"made": time.time(), **shelf}


def names_of(card):
    return {name for name in (duplicates.plain(card["title"]), duplicates.plain(card.get("original") or "")) if name}


def film_here(card):
    # The year of a festival and the year in the cinemas often differ by one.
    return any(card["year"] is None or abs(year - card["year"]) < 2 for name in names_of(card) for year in _shelf["films"].get(name, ()))


def episodes_here(card, more=()):
    """How many episodes of each season there are. ``more`` has the episodes found elsewhere, season by season."""
    found = {}
    for seasons in (*(_shelf["shows"].get(name, {}) for name in names_of(card)), *more):
        for season, episodes in seasons.items():
            found[int(season)] = found.get(int(season), set()) | set(episodes)
    return {str(season): len(episodes) for season, episodes in found.items()}


# ----- the requests

def read(con, where="", args=()):
    rows = con.execute(f"SELECT id,kind,tmdb,tvdb,status,created,changed,document FROM media_requests {where}", args).fetchall()
    return [{"id": id_, "kind": kind, "tmdb": tmdb_, "tvdb": tvdb, "status": status, "created": created, "changed": changed_, **json.loads(document)}
            for id_, kind, tmdb_, tvdb, status, created, changed_, document in rows]


def find(con, key):
    found = read(con, "WHERE id=?", (key,)) if number(key) else []
    if not found:
        raise ValueError("This request is no longer in the list")
    return found[0]


COLUMNS = ("id", "kind", "tmdb", "tvdb", "status", "created", "changed")


def write(con, entry, now=None):
    con.execute("UPDATE media_requests SET tmdb=?,tvdb=?,status=?,changed=?,document=? WHERE id=?",
                (entry["tmdb"], entry["tvdb"], entry["status"], now or time.time(),
                 json.dumps({name: value for name, value in entry.items() if name not in COLUMNS}), entry["id"]))


def same(entry, card):
    return entry["kind"] == card["kind"] and any(entry[key] and entry[key] == card.get(key) for key in ("tmdb", "tvdb"))


def people(con, key):
    return [name for name, in con.execute("SELECT account FROM media_request_people WHERE request=? ORDER BY added", (key,)).fetchall()]


def used(con, account, kind, days, now):
    # PostgreSQL adds whole numbers up to a decimal, which cannot be sent to the browser.
    return int(con.execute("""SELECT COALESCE(SUM(p.amount),0) FROM media_request_people p JOIN media_requests r ON r.id=p.request
        WHERE p.account=? AND p.added>? AND r.kind=? AND r.status<>?""", (account, now - days * 86400, kind, DECLINED)).fetchone()[0])


def limit(chosen, kind):
    return chosen["films" if kind == FILM else "seasons"]


def marked(con, found):
    """Say on each search result what is known about it here."""
    known = read(con, "WHERE status<>? ORDER BY id DESC", (DECLINED,))
    for card in found:
        entries = [entry for entry in known if same(entry, card)]
        # What is still going on says more than a season that arrived long ago.
        card["state"] = next((entry["status"] for status in (GETTING, APPROVED, WAITING, AVAILABLE) for entry in entries if entry["status"] == status), None)
        if card["state"] is None and (film_here(card) if card["kind"] == FILM else episodes_here(card)):
            card["state"] = AVAILABLE if card["kind"] == FILM else "Some episodes"
    return found


def season_states(con, card):
    here, states = episodes_here(card), {}
    known = [entry for entry in read(con, "WHERE kind=? AND status<>?", (SHOW, DECLINED)) if same(entry, card)]
    for season, count in card["seasons"].items():
        asked = next((entry["status"] for entry in known if int(season) in entry["seasons"]), None)
        have = here.get(season, 0)
        states[season] = {"episodes": count, "have": have, "state": asked or (AVAILABLE if count and have >= count else None)}
    return states


def player_address(con, data, card, actor):
    """Where this account can play it, or None. The player goes by the names of the files, which may use the original title."""
    for title in dict.fromkeys((card["title"], card.get("original"))):
        if title and (found := player.find_title(con, data, title, card["year"], "film" if card["kind"] == FILM else "series", actor)):
            return found
    return None


def look(con, data, obj, actor):
    card = describe(con, obj.get("kind"), obj.get("source"), obj.get("id"))
    card, = marked(con, [dict(card)])
    if card["kind"] == SHOW:
        card["seasons"] = season_states(con, card)
    card["play"] = player_address(con, data, card, actor)
    return card


def tell(con, chosen, accounts, title, body, *, service=False):
    now = time.time()
    names = list(accounts) if chosen["mail"] else []
    if service and chosen["service"]:
        names.append("")
    con.executemany("INSERT INTO media_request_news(id,account,title,body,created,due,tries) VALUES(?,?,?,?,?,?,0)",
                    [(uuid4().hex, name, title, body, now, now) for name in dict.fromkeys(names)])


def label(entry):
    text = entry["title"] + (f" ({entry['year']})" if entry["year"] else "")
    if entry["kind"] == SHOW:
        text += ", season" + ("s " if len(entry["seasons"]) > 1 else " ") + ", ".join(map(str, entry["seasons"]))
    return text


def note_text(value, most, what):
    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > most or any(ord(char) < 32 and char != "\n" for char in value):
        raise ValueError(f"Enter {what} of up to {most} characters")
    return value.strip()


def wanted_seasons(value, offered):
    if not isinstance(value, list) or not value or any(type(season) is not int or str(season) not in offered for season in value):
        raise ValueError("Choose the seasons")
    return sorted(set(value))


def join(con, entry, account, note, now, amount=0):
    return con.execute("INSERT OR IGNORE INTO media_request_people(request,account,note,added,amount) VALUES(?,?,?,?,?)",
                       (entry["id"], account, note, now, amount)).rowcount > 0


def ask(con, obj, actor, ip):
    """Ask for something, or join those who already did."""
    account, role = actor
    note = note_text(obj.get("note"), 500, "a note")
    card = describe(con, obj.get("kind"), obj.get("source"), obj.get("id"))
    film = card["kind"] == FILM
    seasons = [] if film else wanted_seasons(obj.get("seasons"), card["seasons"])
    now, joined = time.time(), False
    with con:
        con.execute("BEGIN IMMEDIATE")
        chosen = settings(con)
        for entry in read(con, "WHERE kind=? AND status<>? ORDER BY id", (card["kind"], DECLINED)):
            if not same(entry, card) or not film and not set(entry["seasons"]) & set(seasons):
                continue
            seasons = [season for season in seasons if season not in entry["seasons"]]
            if entry["status"] == AVAILABLE:
                if film:
                    raise ValueError("This movie is already available")
                continue
            joined = join(con, entry, account, note, now) or joined
            if film:
                return "You will hear about it too." if joined else "You have already asked for this."
        if film and film_here(card):
            raise ValueError("This movie is already in the library")
        if not film:
            here = episodes_here(card)
            seasons = [season for season in seasons if not card["seasons"][str(season)] or here.get(str(season), 0) < card["seasons"][str(season)]]
            if not seasons:
                return "You will hear about it too." if joined else "There is nothing left to ask for: these seasons are here or on their way."
        amount, most = 1 if film else len(seasons), limit(chosen, card["kind"])
        if role != "admin" and most:
            before = used(con, account, card["kind"], chosen["days"], now)
            if before + amount > most:
                what = "movies" if film else "seasons"
                raise ValueError(f"You can ask for {most} {what} in {chosen['days']} days, and {before} of them are used")
        automatic = role == "admin" or account in chosen["automatic"]
        document = {name: card[name] for name in ("title", "original", "year", "overview", "poster")}
        if not film:
            document.update(seasons=seasons, episodes={str(season): card["seasons"][str(season)] for season in seasons})
        key = con.execute("INSERT INTO media_requests(kind,tmdb,tvdb,status,created,changed,document) VALUES(?,?,?,?,?,?,?) RETURNING id",
                          (card["kind"], card["tmdb"], card["tvdb"], APPROVED if automatic else WAITING, now, now, json.dumps(document))).fetchone()[0]
        entry = find(con, key)
        join(con, entry, account, note, now, amount)
        audit_log.observed(con, "System", f"request-{key}", "Asked for a title", label(entry)[:300], *actor, ip)
        if not automatic:
            admins = [name for name, in con.execute("SELECT name FROM users WHERE role='admin'").fetchall()]
            tell(con, chosen, admins, f"{account} asks for {label(entry)}", (f"{note}\n\n" if note else "") + "Approve or decline it on the Requests page of Noctiflux.", service=True)
    changed.set()
    return "Approved. It will be fetched now." if automatic and connection(con, SERVICE[card["kind"]]) else "Approved." if automatic else "An administrator will look at it."


def withdraw(con, obj, actor, ip):
    with con:
        con.execute("BEGIN IMMEDIATE")
        entry = find(con, obj.get("id"))
        if actor[0] not in people(con, entry["id"]):
            raise ValueError("This request is no longer in the list")
        if entry["status"] != WAITING:
            raise ValueError("This request was answered already")
        con.execute("DELETE FROM media_request_people WHERE request=? AND account=?", (entry["id"], actor[0]))
        if not people(con, entry["id"]):
            con.execute("DELETE FROM media_requests WHERE id=?", (entry["id"],))
        audit_log.observed(con, "System", f"request-{entry['id']}", "Withdrew a request", label(entry)[:300], *actor, ip)


def options(value):
    value = value or {}
    if not isinstance(value, dict) or type(value.get("profile", 0)) is not int or not 0 <= value.get("profile", 0) < 2**31:
        raise ValueError("Choose a quality profile")
    folder = value.get("folder", "")
    if not isinstance(folder, str) or len(folder) > 4096 or any(ord(char) < 32 for char in folder):
        raise ValueError("Choose a folder")
    return {"profile": value.get("profile", 0), "folder": folder}


def add_torrent(con, data, obj, actor, ip):
    """Hand a link to the torrent client before the request is touched, because the address may take long to answer."""
    entry, action = find(con, obj.get("id")), obj["action"]
    if entry["status"] not in ((WAITING, DECLINED) if action == "approve" else (APPROVED, GETTING)):
        raise ValueError("This request was answered already" if action == "approve" else "Approve this request first")
    if action == "torrent" and len(entry.get("torrents") or ()) >= MOST_TORRENTS:
        raise ValueError(f"A request can have {MOST_TORRENTS} torrents at most")
    return torrents.add(con, data, obj.get("torrent"), label=label(entry), actor=actor, ip=ip)


def answer(con, data, obj, actor, ip):
    """What an administrator does with a request."""
    action = obj["action"]
    fetched = add_torrent(con, data, obj, actor, ip) if action == "torrent" or action == "approve" and obj.get("torrent") else None
    text = note_text(obj.get("reason"), 500, "a reason") if action == "decline" else ""
    picked = options(obj.get("options")) if action == "approve" else None
    with con:
        con.execute("BEGIN IMMEDIATE")
        entry, chosen = find(con, obj.get("id")), settings(con)
        others = [name for name in people(con, entry["id"]) if name != actor[0]]
        if action == "remove":
            for table, column in (("media_request_people", "request"), ("media_requests", "id")):
                con.execute(f"DELETE FROM {table} WHERE {column}=?", (entry["id"],))
            what = "Removed a request"
        else:
            for name in ("problem", "tries", "next"):
                entry.pop(name, None)
            if action == "approve":
                if entry["status"] not in (WAITING, DECLINED):
                    raise ValueError("This request was answered already")
                if entry["kind"] == SHOW and "seasons" in obj:
                    entry["seasons"] = wanted_seasons(obj["seasons"], entry["episodes"])
                for name in ("reason", "torrents", "progress"):
                    entry.pop(name, None)
                entry.update(status=APPROVED, options=picked)
                tell(con, chosen, others, f"Approved: {label(entry)}", "You will hear again when it is available.")
                what = "Approved a request"
            elif action == "decline":
                if entry["status"] not in (WAITING, APPROVED):
                    raise ValueError("This request can no longer be declined")
                entry.update(status=DECLINED, reason=text)
                tell(con, chosen, others, f"Declined: {label(entry)}", text or "No reason was given.")
                what = "Declined a request"
            elif action == "done":
                if entry["status"] not in OPEN:
                    raise ValueError("This request was answered already")
                arrive(con, chosen, entry, skip=actor[0])
                what = "Marked a request as available"
            elif action == "torrent":
                if entry["status"] not in (APPROVED, GETTING):
                    raise ValueError("This request was answered already")
                what = "Added a torrent to a request"
            else:  # Try again.
                if entry["status"] not in (APPROVED, GETTING):
                    raise ValueError("There is nothing to try again")
                if entry.pop("lost", False):
                    entry["torrents"] = [torrent for torrent in entry.get("torrents") or () if torrent["done"]]
                    entry["status"] = GETTING if entry["torrents"] else APPROVED
                what = "Tried a request again"
            if fetched is not None:
                entry["status"] = GETTING
                entry.pop("lost", None)
                if all(torrent["id"] != fetched for torrent in entry.setdefault("torrents", [])):
                    entry["torrents"].append({"id": fetched, "name": "", "done": False})
            write(con, entry)
        audit_log.observed(con, "System", f"request-{entry['id']}", what, label(entry)[:300], *actor, ip)
    changed.set()


def arrive(con, chosen, entry, skip=None):
    for name in ("problem", "tries", "next", "progress"):
        entry.pop(name, None)
    entry["status"] = AVAILABLE
    tell(con, chosen, [name for name in people(con, entry["id"]) if name != skip], f"Now available: {label(entry)}", "It has arrived. Enjoy!")


def configure(con, obj, data):
    values = {}
    for name, most, what in (("films", 1000, "films"), ("seasons", 1000, "seasons"), ("days", 365, "days")):
        value = obj.get(name)
        if type(value) is not int or not (1 if name == "days" else 0) <= value <= most:
            raise ValueError(f"Enter up to {most} {what}")
        values[name] = value
    if type(obj.get("mail")) is not bool:
        raise ValueError("Choose whether to send e-mail")
    if obj.get("service") not in ("", *notification_delivery.PROVIDERS):
        raise ValueError("Choose a service for the messages")
    if not isinstance(obj.get("language"), str) or not LANGUAGE.fullmatch(obj["language"]):
        raise ValueError("Enter a language such as en-US or de-DE")
    known = {name for name, in con.execute("SELECT name FROM users").fetchall()}
    names = obj.get("automatic")
    if not isinstance(names, list) or any(not isinstance(name, str) or name not in known for name in names):
        raise ValueError("Choose accounts from the list")
    folders = obj.get("folders")
    if not isinstance(folders, list) or len(folders) > 50 or any(not isinstance(folder, str) for folder in folders):
        raise ValueError("Enter up to 50 folders")
    for folder in folders:
        if not Path(folder).is_absolute() or not Path(folder).is_dir():
            raise ValueError(f"There is no folder {folder[:200]} on this server")
        if not file_server_settings.permitted_root(Path(folder).resolve(), data.resolve()):
            raise ValueError("Choose folders outside Noctiflux's own folders")
    return {**values, "mail": obj["mail"], "service": obj["service"], "language": obj["language"], "automatic": sorted(set(names)),
            "folders": list(dict.fromkeys(folders)), **{service: options(obj.get(service)) for service in SERVICE.values()}}


# ----- handing over to Radarr and Sonarr

def where(link, chosen, entry):
    """The quality profile and the folder: from the request, then from the settings, then the first there is."""
    picked, usual = entry.get("options") or {}, chosen[link["service"]]
    profile, folder = picked.get("profile") or usual["profile"], picked.get("folder") or usual["folder"]
    if not profile:
        profile = next((row["id"] for row in call(link, "qualityprofile")), None)
    if not folder:
        folder = next((row["path"] for row in call(link, "rootfolder")), None)
    if not profile or not folder:
        raise ValueError(f"{link['service']} has no quality profile or no root folder yet")
    return {"qualityProfileId": profile, "rootFolderPath": folder}


def send_film(link, chosen, entry):
    held = next((row for row in call(link, f"movie?tmdbId={entry['tmdb']}") or [] if row.get("tmdbId") == entry["tmdb"]), None)
    if held:
        if not held.get("hasFile"):
            if not held.get("monitored"):
                call(link, f"movie/{held['id']}", {**held, "monitored": True}, "PUT")
            call(link, "command", {"name": "MoviesSearch", "movieIds": [held["id"]]})
        return held["id"]
    found = call(link, f"movie/lookup/tmdb?tmdbId={entry['tmdb']}")
    if not found or found.get("tmdbId") != entry["tmdb"]:
        raise ValueError("Radarr does not know this movie")
    body = {name: found[name] for name in ("title", "titleSlug", "year", "images") if name in found}
    return call(link, "movie", {**body, "tmdbId": entry["tmdb"], **where(link, chosen, entry), "monitored": True,
                                "minimumAvailability": "released", "tags": [], "addOptions": {"searchForMovie": True}})["id"]


def send_show(link, chosen, entry):
    source = "tvdb" if entry["tvdb"] else "tmdb"
    found = next((row for row in call(link, f"series/lookup?term={source}:{entry[source]}") or [] if row.get(source + "Id") == entry[source]), None)
    if not found or not number(found.get("tvdbId")):
        raise ValueError("Sonarr does not know this series")
    tvdb, wanted = found["tvdbId"], set(entry["seasons"])
    entry["tvdb"] = tvdb
    held = next((row for row in call(link, f"series?tvdbId={tvdb}") or [] if row.get("tvdbId") == tvdb), None)
    if held:
        for season in held.get("seasons") or []:
            if season["seasonNumber"] in wanted:
                season["monitored"] = True
        call(link, f"series/{held['id']}", {**held, "monitored": True}, "PUT")
        for season in sorted(wanted):
            call(link, "command", {"name": "SeasonSearch", "seriesId": held["id"], "seasonNumber": season})
        return held["id"]
    body = {name: found[name] for name in ("title", "titleSlug", "year", "images", "seriesType") if name in found}
    try:
        # Sonarr 3 insists on one of these. Sonarr 4 has none any more.
        language = next((row["id"] for row in call(link, "languageprofile") or []), None)
    except ServiceError:
        language = None
    if language:
        body["languageProfileId"] = language
    return call(link, "series", {**body, "tvdbId": tvdb, **where(link, chosen, entry), "monitored": True, "seasonFolder": True, "tags": [],
                                 "seasons": [{"seasonNumber": row["seasonNumber"], "monitored": row["seasonNumber"] in wanted} for row in found.get("seasons") or []],
                                 "addOptions": {"ignoreEpisodesWithFiles": True, "searchForMissingEpisodes": True}})["id"]


def follow(link, entry):
    """Whether it has arrived, and how far it is."""
    film = entry["kind"] == FILM
    try:
        held = call(link, f"{'movie' if film else 'series'}/{entry['remote']}")
    except ServiceError as error:
        if error.code == 404:
            raise Lost(f"{link['service']} no longer lists this. Try again to add it once more.") from None
        raise
    if film:
        done = bool(held.get("hasFile"))
    else:
        counts = {row["seasonNumber"]: row.get("statistics") or {} for row in held.get("seasons") or []}
        entry["have"] = {str(season): [counts.get(season, {}).get("episodeFileCount") or 0, counts.get(season, {}).get("totalEpisodeCount") or 0] for season in entry["seasons"]}
        done = all(total and have >= total for have, total in entry["have"].values())
    entry.pop("progress", None)
    if not done:
        rows = [row for row in call(link, f"queue/details?{'movieId' if film else 'seriesId'}={entry['remote']}") or []
                if film or row.get("seasonNumber") in (None, *entry["seasons"])]
        if total := sum(row.get("size") or 0 for row in rows):
            entry["progress"] = round(min(1, max(0, 1 - sum(row.get("sizeleft") or 0 for row in rows) / total)), 3)
    return done


def episodes_in(path):
    """The episodes in a finished download, whatever its files call the series: an administrator chose it for this one."""
    shelf, top = {"films": {}, "shows": {}}, Path(path)
    files = [file for file, _ in duplicates.candidates(top)] if top.is_dir() else [top]
    for file in files:
        note_file(shelf, file.relative_to(top.parent).as_posix())
    found = {}
    for seasons in shelf["shows"].values():
        for season, episodes in seasons.items():
            found[season] = found.get(season, set()) | episodes
    return {str(season): sorted(episodes) for season, episodes in found.items()}


def follow_torrents(database, entry):
    """Whether everything has arrived that an administrator had fetched as torrents, and how far it is."""
    with closing(database()) as con:
        states = {torrent["id"]: torrents.status(con, torrent["id"]) for torrent in entry["torrents"] if not torrent["done"]}
    entry.pop("progress", None)
    problem, shares = None, []
    for torrent in entry["torrents"]:
        if torrent["done"]:
            shares.append(1)
            continue
        state = states[torrent["id"]]
        if state is None:
            problem = Lost("Its torrent was removed from the Torrents page. Add another one, or try again to go on without it.")
            continue
        torrent["name"] = state["name"] or torrent["name"]
        shares.append(state["progress"])
        if state["status"] == "complete":
            torrent["done"] = True
            if entry["kind"] == SHOW:
                torrent["episodes"] = episodes_in(state["path"])
        elif state["status"] == "failed":
            problem = problem or ValueError(state["error"] or "The torrent could not be downloaded")
    finished = all(torrent["done"] for torrent in entry["torrents"])
    if not finished and shares:
        entry["progress"] = round(sum(shares) / len(entry["torrents"]), 3)
    done = on_shelf(entry) or finished and entry["kind"] == FILM
    if problem and not done:
        raise problem
    return done


def on_shelf(entry):
    if entry["kind"] == FILM:
        return film_here(entry)
    here = episodes_here(entry, [torrent.get("episodes") or {} for torrent in entry.get("torrents") or ()])
    entry["have"] = {str(season): [here.get(str(season), 0), entry["episodes"].get(str(season), 0)] for season in entry["seasons"]}
    return all(total and have >= total for have, total in entry["have"].values())


def advance(database, key):
    """Take one request a step further. The services are asked without holding the database."""
    with closing(database()) as con:
        entry, chosen = find(con, key), settings(con)
        link = connection(con, SERVICE[entry["kind"]])
    before, now, status, done = entry["changed"], time.time(), entry["status"], False
    try:
        if entry.get("torrents"):
            done = follow_torrents(database, entry)
        # Radarr and Sonarr know better than the names of files what is complete.
        elif link and entry["status"] != WAITING:
            if entry["status"] == APPROVED:
                entry["remote"] = (send_film if entry["kind"] == FILM else send_show)(link, chosen, entry)
                entry["status"] = GETTING
            done = follow(link, entry)
        else:
            done = on_shelf(entry)
        for name in ("problem", "tries", "lost"):
            entry.pop(name, None)
        wait = 0 if any(not torrent["done"] for torrent in entry.get("torrents") or ()) else ASK_AGAIN
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        tries = entry.get("tries", 0)
        entry.update(problem=str(error) if isinstance(error, ValueError) else f"{SERVICE[entry['kind']]} sent an unexpected answer", tries=tries + 1,
                     lost=isinstance(error, Lost))
        wait = RETRY[min(tries, len(RETRY) - 1)]
    entry["next"] = now + wait
    with closing(database()) as con, con:
        con.execute("BEGIN IMMEDIATE")
        # Somebody may have declined or removed it in the meantime.
        if not con.execute("SELECT 1 FROM media_requests WHERE id=? AND changed=?", (key, before)).fetchone():
            return
        if done:
            arrive(con, settings(con), entry)
        write(con, entry, before if entry["status"] == status else None)


def send_news(database, now=None):
    now = now or time.time()
    with closing(database()) as con:
        due = con.execute("SELECT id,account,title,body,tries FROM media_request_news WHERE due<=? ORDER BY created LIMIT 20", (now,)).fetchall()
    for key, account, title, body, tries in due:
        with closing(database()) as con:
            chosen, config = settings(con), native_email.settings(con)
            provider = chosen["service"]
            saved = {provider.casefold(): plugin_settings.values(con, provider)} if provider else {}
            address = con.execute('SELECT email FROM forms_recovery_emails WHERE "user"=?', (account,)).fetchone() if account else None
        problem = None
        try:
            if not account and provider:
                with plugin_settings.using(saved):
                    status = notification_delivery.send(provider, title, body)
                problem = None if status == "Delivered" else status
            elif address:
                problem = None if native_email.send_configured(config, [address[0]], title, body + "\n") == 1 else "The e-mail was not accepted"
        except Exception as error:
            problem = type(error).__name__
        if problem:
            log.warning("A message about a request could not be sent: %s", problem)
        with closing(database()) as con, con:
            if problem and tries + 1 < NEWS_TRIES:
                con.execute("UPDATE media_request_news SET tries=tries+1,due=? WHERE id=?", (now + RETRY[min(tries, len(RETRY) - 1)], key))
            else:
                con.execute("DELETE FROM media_request_news WHERE id=?", (key,))


def tick(database, now=None):
    now = now or time.time()
    with closing(database()) as con:
        entries = read(con, "WHERE status IN (?,?,?) ORDER BY changed", OPEN)
    if (entries or _asked_at > now - SHELF_SECONDS) and _shelf["made"] < now - SHELF_SECONDS:
        take_stock(database)
    for entry in entries:
        if entry.get("next", 0) <= now:
            try:
                advance(database, entry["id"])
            except Exception:
                log.exception("A request could not be followed")
    send_news(database, now)


def start(database):
    def work():
        while True:
            changed.clear()
            try:
                tick(database)
            except Exception:
                log.exception("The requests could not be followed")
            changed.wait(20)
    threading.Thread(target=work, name="media-requests", daemon=True).start()


# ----- the console page

def waiting_count(con):
    return con.execute("SELECT COUNT(*) FROM media_requests WHERE status=?", (WAITING,)).fetchone()[0]


def details(con, actor):
    global _asked_at
    if _asked_at < time.time() - SHELF_SECONDS:
        _asked_at = time.time()
        changed.set()
    _asked_at = time.time()
    account, admin, chosen, now = actor[0], actor[1] == "admin", settings(con), time.time()
    mine = "" if admin else "WHERE id IN (SELECT request FROM media_request_people WHERE account=?)"
    entries = read(con, f"{mine} ORDER BY CASE status WHEN '{WAITING}' THEN 0 WHEN '{APPROVED}' THEN 1 WHEN '{GETTING}' THEN 1 ELSE 2 END, id DESC LIMIT {LISTED}",
                   () if admin else (account,))
    wanted = {}
    for request, name, note, added in con.execute("SELECT request,account,note,added FROM media_request_people ORDER BY added").fetchall():
        wanted.setdefault(request, []).append({"account": name, "note": note, "added": added})
    listed = []
    for entry in entries:
        who = wanted.get(entry["id"], [])
        shown = {name: entry.get(name) for name in ("id", "kind", "status", "title", "year", "poster", "created", "changed", "seasons", "episodes", "have", "progress", "reason")}
        shown.update(mine=any(row["account"] == account for row in who), people=who if admin else [row for row in who if row["account"] == account])
        if admin:
            shown["problem"] = entry.get("problem")
            shown["torrents"] = [{"name": torrent["name"], "done": torrent["done"]} for torrent in entry.get("torrents") or ()]
        listed.append(shown)
    result = {"me": account, "admin": admin, "sources": sources(con), "requests": listed, "player": bool(player.libraries_for(con, actor)), "stocked": _shelf["made"],
              "limits": {} if admin else {kind: {"used": used(con, account, kind, chosen["days"], now), "most": limit(chosen, kind), "days": chosen["days"]}
                                         for kind in KINDS if limit(chosen, kind)}}
    if admin:
        result.update(settings=chosen, torrents=torrents.enabled(con), services=list(notification_delivery.PROVIDERS), mail=bool(native_email.settings(con).get("HOST")),
                      accounts=[name for name, in con.execute("SELECT name FROM users WHERE role<>'admin' ORDER BY name").fetchall()])
    return result


def page_number(value):
    value = 1 if value is None else value
    if type(value) is not int or not 1 <= value <= 500:
        raise ValueError("Choose a page")
    return value


def act(con, data, obj, actor, ip):
    """Everything the page sends. Returns what to add to the state of the page, or an answer of its own under "answer"."""
    action = obj.get("action")
    if action == "search":
        text, kind = note_text(obj.get("text"), 200, "a title"), obj.get("kind")
        if not text or kind not in (None, *KINDS):
            raise ValueError("Enter a title")
        found, more = search(con, text, kind, page_number(obj.get("page")))
        return {"answer": {"results": marked(con, found), "more": more}}
    if action == "browse":
        found, more = browse(con, obj.get("list"), page_number(obj.get("page")))
        return {"answer": {"results": marked(con, found), "more": more}}
    if action == "look":
        return {"answer": look(con, data, obj, actor)}
    if action == "play":
        entry = find(con, obj.get("id"))
        if actor[1] != "admin" and actor[0] not in people(con, entry["id"]):
            raise ValueError("This request is no longer in the list")
        address = player_address(con, data, entry, actor)
        if address is None:
            raise ValueError("The Player page does not have this yet. It shows new files of its libraries after a while.")
        return {"answer": {"address": address}}
    if action == "ask":
        return {"message": ask(con, obj, actor, ip)}
    if action == "withdraw":
        withdraw(con, obj, actor, ip)
        return {}
    if actor[1] != "admin":
        raise PermissionError
    if action == "choices":
        if obj.get("kind") not in KINDS:
            raise ValueError("Choose movies or series")
        return {"answer": choices(con, obj["kind"])}
    if action == "settings":
        with con:
            con.execute("BEGIN IMMEDIATE")
            store_settings(con, configure(con, obj, data))
            audit_log.observed(con, "System", "media-requests", "Saved", "Request settings", *actor, ip)
        _shelf["made"] = 0
        changed.set()
        return {}
    if action in ("approve", "decline", "done", "retry", "remove", "torrent"):
        answer(con, data, obj, actor, ip)
        return {}
    raise ValueError("Unknown request")
