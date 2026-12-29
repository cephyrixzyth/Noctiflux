"""Find films and episodes that were watched, going by a media server or Trakt, and remove them when the administrator wants that."""
from calendar import timegm
from contextlib import closing
from http.client import HTTPException
import json
import logging
import os
from pathlib import Path
import re
import ssl
import threading
import time
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request
from xml.etree import ElementTree

import audit_log
import duplicates
import library_health
import media_connections
import plugin_settings
import recycle_bin
from native_arr import mapped_path
from native_files import signature
from outbound_guard import reason, urlopen

CHECK = "watched.check"
TYPES = {CHECK: ("Watched Check", 1, 2, 3, "fas fa-eye")}
SERVERS = ("Plex", "Jellyfin", "Emby")
TRAKT = "Trakt"
SERVICES = (*SERVERS, TRAKT)
STORAGE_SCHEMAS = (
    ("watched_rules", "CREATE TABLE watched_rules(library_id INTEGER PRIMARY KEY, rule TEXT NOT NULL, state TEXT NOT NULL)"),
    ("watched_files", """CREATE TABLE watched_files(
        library_id INTEGER NOT NULL, path TEXT NOT NULL, signature TEXT NOT NULL, bytes INTEGER NOT NULL, watched REAL NOT NULL,
        people TEXT NOT NULL, kept INTEGER NOT NULL, PRIMARY KEY(library_id,path))"""),
)
LISTED, AT_ONCE = 500, 1000
PAGE = 500
AGAIN = 12 * 3600
ANSWER = 64 * 1024 * 1024
changed = threading.Event()
_running = threading.Lock()
_progress = {}
_recent = {}
log = logging.getLogger(__name__)


def setup(con):
    for _, schema in STORAGE_SCHEMAS:
        con.execute(schema.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))


def supports(kind, model):
    days, people = model.get("days", 0), model.get("people")
    return (set(model) <= {"service", "people", "days"} and model.get("service", SERVERS[0]) in SERVICES
            and type(days) is int and 0 <= days <= 3650 and (people is None or isinstance(people, str)))


def provider(node):
    """The connection a blueprint step needs, or None."""
    return (node.get("model") or {}).get("service", SERVERS[0]) if node.get("native") == CHECK else None


def names(text):
    return [name.strip() for name in (text or "").split(",") if name.strip()]


# Asking the servers

def ask(address, headers, **tls):
    request = Request(address, headers={"Accept": "application/json", **headers})
    try:
        with urlopen(request, timeout=60, **tls) as response:
            raw = response.read(ANSWER + 1)
            if len(raw) > ANSWER:
                raise ValueError("The answer is too large")
            return raw, response.headers
    except HTTPError as error:
        error.close()
        raise ValueError("The sign-in was refused" if error.code in (401, 403) else f"The server answered with {error.code}") from error


def moment(text):
    try:
        return timegm(time.strptime((text or "")[:19], "%Y-%m-%dT%H:%M:%S"))
    except ValueError:
        return None


def note(found, key, at, person, favorite=False):
    entry = found.setdefault(key, {"at": None, "people": set(), "favorite": False})
    if favorite:
        entry["favorite"] = True
    if at is not None:
        entry["at"] = max(entry["at"] or 0, at)
        entry["people"].add(person)


def plex(config):
    server, headers, tls = config["server_url"].strip().rstrip("/"), {"X-Plex-Token": config["access_token"], "Accept": "application/xml"}, {}
    if server.lower().startswith("https://") and config.get("ignore_certificate_errors"):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
        tls["context"] = context
    found = {}
    sections = ElementTree.fromstring(ask(server + "/library/sections", headers, **tls)[0])
    for section in sections.findall("Directory"):
        kind = {"movie": 1, "show": 4}.get(section.get("type"))
        start = 0
        while kind:
            query = urlencode({"type": kind, "X-Plex-Container-Start": start, "X-Plex-Container-Size": PAGE})
            page = ElementTree.fromstring(ask(f"{server}/library/sections/{quote(section.get('key', ''), safe='')}/all?{query}", headers, **tls)[0])
            videos = page.findall("Video")
            for video in videos:
                if int(video.get("viewCount") or 0) and video.get("lastViewedAt"):
                    for part in video.iterfind("Media/Part"):
                        if part.get("file"):
                            note(found, part.get("file"), int(video.get("lastViewedAt")), "The server's owner")
            start += len(videos)
            if len(videos) < PAGE:
                break
    return found, ["The server's owner"]


def jellyfin(service, config):
    """Jellyfin and Emby: every account has its own list."""
    server, token = config["server_url"].strip().rstrip("/"), config["access_token"]
    headers = {"X-Emby-Token": token} if service == "Emby" else {"Authorization": f'MediaBrowser Token="{token}"'}
    users = json.loads(ask(server + "/Users", headers)[0])
    if not isinstance(users, list):
        raise ValueError("Unexpected answer")
    found = {}
    for user in users:
        for only in ("IsPlayed", "IsFavorite"):
            start = 0
            while True:
                query = urlencode({"Recursive": "true", "IncludeItemTypes": "Movie,Episode", "Filters": only, "Fields": "Path", "EnableUserData": "true",
                                   "SortBy": "SortName", "StartIndex": start, "Limit": PAGE})
                items = json.loads(ask(f"{server}/Users/{quote(str(user['Id']), safe='')}/Items?{query}", headers)[0]).get("Items") or []
                for item in items:
                    seen = item.get("UserData") or {}
                    if item.get("Path"):
                        # Something marked as watched by hand has no date. It counts from the first time it is found.
                        at = (moment(seen.get("LastPlayedDate")) or 0) if seen.get("Played") else None
                        note(found, item["Path"], at, user["Name"], bool(seen.get("IsFavorite")))
                start += len(items)
                if len(items) < PAGE:
                    break
    return found, [user["Name"] for user in users]


def trakt(config):
    """https://github.com/trakt/trakt-api/discussions/775: at most 100 shows with their episodes on a page"""
    client, user = config.get("client_id"), config.get("user")
    if not client or not user:
        raise ValueError("Enter the client ID and the user name under Integrations")
    headers = {"trakt-api-version": "2", "trakt-api-key": client, "User-Agent": "Noctiflux"}
    found = {}

    def pages(kind, **values):
        number = 1
        while True:
            query = urlencode({"page": number, "limit": 100, **values})
            raw, answer = ask(f"https://api.trakt.tv/users/{quote(user, safe='')}/watched/{kind}?{query}", headers)
            yield from json.loads(raw)
            if number >= int(answer.get("X-Pagination-Page-Count") or 1):
                return
            number += 1
    for entry in pages("movies"):
        movie = entry["movie"]
        note(found, f"{duplicates.plain(movie['title'])} ({movie['year']})", moment(entry["last_watched_at"]), user)
    for entry in pages("shows", extended="progress"):
        for season in entry.get("seasons") or []:
            for episode in season["episodes"]:
                note(found, f"{duplicates.plain(entry['show']['title'])} s{season['number']}e{episode['number']}", moment(episode["last_watched_at"]), user)
    return found, [user]


def everything(service, config):
    """What was watched, by path or by title, and whose lists there are."""
    try:
        return trakt(config) if service == TRAKT else plex(config) if service == "Plex" else jellyfin(service, config)
    except (OSError, HTTPException, ElementTree.ParseError, KeyError, TypeError, AttributeError) as error:
        raise ValueError(f"{service} did not answer as expected: {reason(error)}") from error
    except ValueError as error:
        raise ValueError(f"{service}: {error}") from error


def connection(service, con=None):
    if service == TRAKT:
        saved = plugin_settings.values(con, TRAKT) if con is not None else plugin_settings.current(TRAKT)
        return saved or {"client_id": os.environ.get("NOCTIFLUX_TRAKT_CLIENT_ID"), "user": os.environ.get("NOCTIFLUX_TRAKT_USER")}
    config = media_connections.settings(service, con) if con is not None else media_connections.current(service)
    if not config["server_url"].strip() or not config["access_token"].strip():
        raise ValueError(f"Enter the {service} server under Media connections")
    return config


def lookup(found, config, service, path, relative):
    """The entry of one file."""
    if service != TRAKT:
        return found.get(mapped_path(str(path), config.get("mapping") or []))
    key = duplicates.title(relative)
    if key is None:
        return None
    if episode := re.fullmatch(r"(.+ s\d+e)([\d-]+)", key):
        # A file with two episodes was watched when both were.
        parts = [found.get(episode[1] + str(int(number))) for number in episode[2].split("-") if number]
        return {**parts[0], "at": max(part["at"] for part in parts)} if parts and all(parts) else None
    return found.get(key)


def fits(entry, wanted, days, now):
    """Whether everybody who has to has watched it, long enough ago."""
    if not entry or not entry["people"]:
        return False
    seen = {name.casefold() for name in entry["people"]}
    return all(name.casefold() in seen for name in wanted) and entry["at"] <= now - days * 86400


def checked_people(wanted, known):
    missing = [name for name in wanted if name.casefold() not in {other.casefold() for other in known}]
    if missing:
        raise ValueError("Nobody is called " + ", ".join(missing) + ". There are: " + ", ".join(known))


def run(model, path, log=lambda message: None):
    """The blueprint step. 1 is watched, 2 is not."""
    service = model.get("service", SERVERS[0])
    config, now = connection(service), time.time()
    key = json.dumps([service, config], sort_keys=True)
    kept = _recent.get(key)
    if kept is None or kept[0] < now - 300:
        _recent.clear()
        kept = _recent[key] = (now, *everything(service, config))
    wanted = names(model.get("people")) if service in ("Jellyfin", "Emby") else []
    checked_people(wanted, kept[2])
    entry = lookup(kept[1], config, service, path, "/".join(Path(path).parts[-3:]))
    if fits(entry, wanted, model.get("days", 0), now):
        log(f"Info: Watched by {', '.join(sorted(entry['people']))}")
        return 1
    log("Info: Not watched" if not entry or not entry["people"] else "Info: Not watched by everybody, or not long enough ago")
    return 2


# The rules of the libraries

def rules(con):
    return {library: (json.loads(rule), json.loads(state)) for library, rule, state in
            con.execute("SELECT r.library_id,r.rule,r.state FROM watched_rules r JOIN libraries l ON l.id=r.library_id ORDER BY l.name").fetchall()}


def has_bin(con, library):
    row = con.execute("SELECT options FROM libraries WHERE id=?", (library,)).fetchone()
    return bool(row and json.loads(row[0]).get(recycle_bin.OPTION, 0))


def configure(con, obj):
    library = obj.get("library")
    if type(library) is not int or not con.execute("SELECT 1 FROM libraries WHERE id=?", (library,)).fetchone():
        raise ValueError("Choose a library")
    if obj.get("off") is True:
        con.execute("DELETE FROM watched_rules WHERE library_id=?", (library,))
        con.execute("DELETE FROM watched_files WHERE library_id=?", (library,))
        return
    rule = {name: obj.get(name) for name in ("service", "people", "days", "favorites", "automatic")}
    if not supports(CHECK, {name: rule[name] for name in ("service", "people", "days")}) or type(rule["days"]) is not int:
        raise ValueError("Choose a service and 0–3650 days")
    if type(rule["favorites"]) is not bool or type(rule["automatic"]) is not bool:
        raise ValueError("Expected a checkbox value")
    if rule["automatic"] and not has_bin(con, library):
        raise ValueError("Turn on the library's recycle bin first, under Output destination. Without it, nothing is removed by itself")
    connection(rule["service"], con)
    con.execute("""INSERT INTO watched_rules(library_id,rule,state) VALUES(?,?,'{}')
        ON CONFLICT(library_id) DO UPDATE SET rule=excluded.rule,state='{}'""", (library, json.dumps(rule)))
    # What an earlier rule found may not fit the new one.
    con.execute("DELETE FROM watched_files WHERE library_id=? AND kept=0", (library,))


def look(database, library, now=None):
    """Bring the list of one library up to date, and remove what may be removed by itself."""
    now = now or time.time()
    with closing(database()) as con:
        rule = rules(con)[library][0]
        root, name = con.execute("SELECT path,name FROM libraries WHERE id=?", (library,)).fetchone()
        config = connection(rule["service"], con)
        first = {path: watched for path, watched in con.execute("SELECT path,watched FROM watched_files WHERE library_id=?", (library,)).fetchall()}
        kept = {path for path, in con.execute("SELECT path FROM watched_files WHERE library_id=? AND kept=1", (library,)).fetchall()}
    _progress["now"] = f"Asking {rule['service']}"
    found, known = everything(rule["service"], config)
    wanted = names(rule["people"]) if rule["service"] in ("Jellyfin", "Emby") else []
    checked_people(wanted, known)
    root = Path(root)
    if not root.is_dir():
        raise ValueError(f"{root} cannot be reached")
    _progress["now"] = f"Listing {name}"
    rows, matched = [], 0
    for path, info in duplicates.candidates(root):
        relative = path.relative_to(root).as_posix()
        if path.suffix.lower().lstrip(".") not in library_health.VIDEO:
            continue
        entry = lookup(found, config, rule["service"], path, relative)
        matched += entry is not None
        if entry and entry["people"] and not (rule["favorites"] and entry["favorite"]):
            at = entry["at"] or first.get(relative) or now
            entry = {**entry, "at": at}
            if fits(entry, wanted, 0, now):
                rows.append((library, relative, signature(info), info.st_size, at, ", ".join(sorted(entry["people"])), int(relative in kept)))
    with closing(database()) as con:
        with con:
            if con.execute("SELECT rule FROM watched_rules WHERE library_id=?", (library,)).fetchone() != (json.dumps(rule),):
                return  # It was changed in the meantime, and looks again by itself.
            con.execute("DELETE FROM watched_files WHERE library_id=?", (library,))
            con.executemany("INSERT INTO watched_files VALUES(?,?,?,?,?,?,?)", rows)
            state = {"finished": now, "problem": None}
            if not matched and found:
                state["problem"] = f"No file of this library is known to {rule['service']}" + ("" if rule["service"] == TRAKT else ". Check the path mapping under Media connections")
            con.execute("UPDATE watched_rules SET state=? WHERE library_id=?", (json.dumps(state), library))
        if rule["automatic"] and has_bin(con, library):
            for path in due(con, library, rule["days"], now):
                try:
                    removed = remove(con, library, path)
                except ValueError as error:
                    log.warning("%s", error)
                    continue
                with con:
                    audit_log.observed(con, "System", "watched", "Removed a watched file", removed, "Noctiflux", "admin", "")


def due(con, library, days, now):
    return [path for path, in con.execute("SELECT path FROM watched_files WHERE library_id=? AND kept=0 AND watched<=? ORDER BY path",
                                          (library, now - days * 86400)).fetchall()]


def look_at_all(database, only_due=False):
    if not _running.acquire(blocking=False):
        return
    try:
        with closing(database()) as con:
            chosen = [library for library, (_, state) in rules(con).items() if not only_due or (state.get("finished") or state.get("tried") or 0) < time.time() - AGAIN]
        for library in chosen:
            try:
                look(database, library)
            except (OSError, ValueError) as error:
                with closing(database()) as con, con:
                    con.execute("UPDATE watched_rules SET state=? WHERE library_id=?", (json.dumps({"tried": time.time(), "problem": str(error)}), library))
    finally:
        _progress.clear()
        _running.release()


def start(database):
    def work():
        while True:
            try:
                look_at_all(database, only_due=True)
            except Exception:
                log.exception("The watched files could not be looked up")
            changed.wait(1800)
            changed.clear()
    threading.Thread(target=work, name="watched", daemon=True).start()


# The page

def details(con):
    now, result = time.time(), []
    everything_ruled = rules(con)
    for library, name in con.execute("SELECT id,name FROM libraries ORDER BY name").fetchall():
        rule, state = everything_ruled.get(library, (None, {}))
        entry = {"id": library, "name": name, "rule": rule, "state": state, "bin": has_bin(con, library), "files": [], "count": 0, "bytes": 0, "later": 0}
        if rule:
            rows = con.execute("SELECT path,bytes,watched,people,kept FROM watched_files WHERE library_id=? ORDER BY watched", (library,)).fetchall()
            ready = [row for row in rows if not row[4] and row[2] <= now - rule["days"] * 86400]
            entry.update(count=len(ready), bytes=sum(row[1] for row in ready), later=sum(not row[4] for row in rows) - len(ready),
                         files=[dict(path=path, bytes=size, watched=at, people=people, kept=bool(kept)) for path, size, at, people, kept in
                                [*ready[:LISTED], *[row for row in rows if row[4]][:LISTED]]])
        result.append(entry)
    return {"libraries": result, "services": SERVICES, "now": _progress.get("now")}


def remove(con, library, relative):
    row = con.execute("""SELECT f.signature,l.path,l.options FROM watched_files f JOIN libraries l ON l.id=f.library_id
        WHERE f.library_id=? AND f.path=? AND f.kept=0""", (library, relative)).fetchone()
    if row is None:
        raise ValueError(f"{relative} is not in the list any more")
    stamp, root, options = row
    full = duplicates.take_out(con, root, options, relative, stamp, "Watched")
    with con:
        con.execute("DELETE FROM watched_files WHERE library_id=? AND path=?", (library, relative))
    return full


def act(con, database, obj, actor, ip):
    action = obj.get("action")
    if action == "save":
        with con:
            configure(con, obj)
            audit_log.observed(con, "System", "watched", "Saved the rule for watched files", str(obj["library"]), *actor, ip)
        changed.set()
        return {}
    if action == "look":
        with con:
            con.execute("UPDATE watched_rules SET state='{}'")
        changed.set()
        return {}
    files = obj.get("files")
    if (action not in ("remove", "keep", "release") or not isinstance(files, list) or not 0 < len(files) <= AT_ONCE or not all(
            isinstance(file, dict) and type(file.get("library")) is int and isinstance(file.get("path"), str) for file in files)):
        raise ValueError(f"Choose 1–{AT_ONCE} files")
    if action != "remove":
        with con:
            for file in files:
                con.execute("UPDATE watched_files SET kept=? WHERE library_id=? AND path=?", (int(action == "keep"), file["library"], file["path"]))
        return {}
    count, problems = 0, []
    for file in files:
        try:
            removed = remove(con, file["library"], file["path"])
        except ValueError as error:
            problems.append(str(error))
            continue
        count += 1
        with con:
            audit_log.observed(con, "System", "watched", "Removed a watched file", removed, *actor, ip)
    return {"removed": count, "problems": problems[:20]}
