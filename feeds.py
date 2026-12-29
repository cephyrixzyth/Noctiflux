"""Follow podcasts, other RSS and Atom feeds, video channels and playlists, and fetch what is new."""
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import hashlib
from http.client import HTTPException
import json
import logging
from pathlib import Path
import re
import sqlite3
import subprocess
import time
from urllib.parse import unquote, urlsplit
from urllib.request import Request
from xml.etree import ElementTree

import arrivals
import audit_log
import child_process
import maintenance
import native_url
import outbound_guard
import torrents

KINDS = ("feed", "video")
STORAGE_SCHEMAS = (
    ("feeds", "CREATE TABLE feeds(id INTEGER PRIMARY KEY, settings TEXT NOT NULL, state TEXT NOT NULL)"),
    ("feed_items", """CREATE TABLE feed_items(
        feed INTEGER NOT NULL, item TEXT NOT NULL, done INTEGER NOT NULL, tries INTEGER NOT NULL,
        PRIMARY KEY(feed,item))"""),
)
LARGEST_FEED = 20 * 1024 * 1024
MOST_ITEMS = 5000
CHANNEL_ITEMS = 200
A_ROUND = 20
TRIES = 5
FAILURES = 3  # Then the site itself is probably the problem, and the rest waits.
RETRY_SECONDS = 1800
HEIGHTS = (0, 2160, 1440, 1080, 720, 480)
AGENT = {"User-Agent": "Noctiflux"}
rounds = arrivals.Rounds("feeds")
log = logging.getLogger(__name__)


def setup(con):
    for _, schema in STORAGE_SCHEMAS:
        con.execute(schema.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))


def feeds(con):
    return [{"id": key, **json.loads(settings), "state": json.loads(state)}
            for key, settings, state in con.execute("SELECT id,settings,state FROM feeds ORDER BY id").fetchall()]


def find(con, key):
    entry = next((entry for entry in feeds(con) if entry["id"] == key and type(key) is int), None)
    if entry is None:
        raise ValueError("This feed is no longer in the list")
    return entry


def web_address(value):
    parsed = urlsplit(value)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or any(ord(letter) <= 32 for letter in value):
        raise ValueError("Enter an HTTP or HTTPS address")
    return value


# ----- what a feed or channel offers, newest first

def tag(element):
    return element.tag.rpartition("}")[2] if isinstance(element.tag, str) else ""


def moment(text):
    text = (text or "").strip()
    try:
        value = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        try:
            value = datetime.fromisoformat(text)
        except ValueError:
            return 0
    return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).timestamp()


def read_feed(raw):
    """The attached files of an RSS or Atom feed. Entries without a file, such as plain articles, are left out."""
    if b"<!ENTITY" in raw.upper():
        raise ValueError("This is not a feed Noctiflux can read")
    try:
        root = ElementTree.fromstring(raw)
    except (ElementTree.ParseError, LookupError, ValueError):
        raise ValueError("This address is not an RSS or Atom feed") from None
    if tag(root) not in ("rss", "RDF", "feed"):
        raise ValueError("This address is not an RSS or Atom feed")
    name, items = "", []
    for element in root.iter():
        if tag(element) in ("channel", "feed") and not name:
            name = next(((child.text or "").strip() for child in element if tag(child) == "title"), "")
        if tag(element) not in ("item", "entry"):
            continue
        texts, links = {}, []
        for child in element.iter():
            kind = tag(child)
            if kind in ("guid", "id", "title", "pubDate", "published", "updated", "date"):
                texts.setdefault(kind, (child.text or "").strip())
            elif kind == "enclosure" and child.get("url"):
                links.append((0, child.get("url"), child.get("type")))
            elif kind == "link" and child.get("rel") == "enclosure" and child.get("href"):
                links.append((0, child.get("href"), child.get("type")))
            elif kind in ("link", "magnetURI") and torrents.is_link(link := (child.text or "").strip()):
                links.append((0, link, torrents.TYPE))  # Torrent sites often name no attachment.
            elif kind == "content" and child.get("url"):  # Media RSS
                links.append((1, child.get("url"), child.get("type")))
        if not links:
            continue
        _, address, media = min(links, key=lambda link: link[0])
        items.append({"key": texts.get("guid") or texts.get("id") or address, "url": address.strip(), "type": media or "",
                      "title": texts.get("title", ""), "date": moment(texts.get("pubDate") or texts.get("published")
                                                                       or texts.get("updated") or texts.get("date"))})
    items.sort(key=lambda item: -item["date"])  # Keeps the feed's own order where there are no dates.
    return name, items[:MOST_ITEMS]


def problem(result):
    lines = [line for line in result.stderr.decode("utf-8", "replace").splitlines() if line.startswith("ERROR:")]
    return lines[-1].removeprefix("ERROR:").strip()[:300] if lines else "yt-dlp could not read this address"


def downloader(address):
    # yt-dlp makes its own connections, so only the address itself can be checked, and only sites it knows are allowed.
    parsed = urlsplit(address)
    outbound_guard.checked_addresses(parsed.hostname, parsed.port or 443)
    return [native_url.tool("NOCTIFLUX_YTDLP", "yt-dlp"), "--ignore-config", "--no-plugin-dirs", "--no-cache-dir",
            "--no-warnings", "--ies", "default,-generic", "--ffmpeg-location", native_url.tool("NOCTIFLUX_FFMPEG", "ffmpeg")]


def read_channel(address):
    limit = MOST_ITEMS if "list=" in address or "playlist" in address else CHANNEL_ITEMS
    try:
        result = child_process.run([*downloader(address), "--flat-playlist", "--playlist-end", str(limit),
                                    "--dump-single-json", "--", address], stdin=subprocess.DEVNULL, capture_output=True, timeout=900)
    except subprocess.TimeoutExpired:
        raise ValueError("The site took too long to answer") from None
    if result.returncode:
        raise ValueError(problem(result))
    answer = json.loads(result.stdout)
    items, seen = [], set()

    def collect(entry, depth=0):
        if entry.get("entries") is not None and depth < 4:  # A channel can hold videos, shorts and streams.
            for inner in entry["entries"]:
                if inner:
                    collect(inner, depth + 1)
            return
        link = entry.get("url") or entry.get("webpage_url")
        if not entry.get("id") or not link or entry.get("live_status") in ("is_live", "is_upcoming"):
            return  # A stream is taken once it is over.
        key = f"{entry.get('ie_key') or entry.get('extractor_key') or ''}:{entry['id']}"
        if key not in seen and urlsplit(link).scheme in ("http", "https"):
            seen.add(key)
            items.append({"key": key, "url": link, "title": entry.get("title") or "", "type": "", "date": 0})

    collect(answer)
    return answer.get("title") or "", items


def read(settings):
    if settings["kind"] == "video":
        return read_channel(settings["url"])
    try:
        with outbound_guard.urlopen(Request(settings["url"], headers=AGENT), timeout=60) as response:
            raw = response.read(LARGEST_FEED + 1)
    except (OSError, HTTPException) as error:
        raise ValueError(f"The feed could not be read: {outbound_guard.reason(error)}") from None
    if len(raw) > LARGEST_FEED:
        raise ValueError("The feed is too large")
    return read_feed(raw)


# ----- fetching

def file_name(title, date, suffix):
    title = re.sub(r'[\\<>|?*\t]', "", native_url.safe_title(title)).strip(" .") or "Untitled"
    while len(title.encode()) > 180:
        title = title[:-1]
    return (datetime.fromtimestamp(date, timezone.utc).strftime("%Y-%m-%d ") if date else "") + title.strip() + suffix


def suffix_of(address, media):
    found = re.fullmatch(r"\.[A-Za-z0-9]{1,5}", Path(unquote(urlsplit(address).path)).suffix)
    media = media.partition(";")[0].strip().lower()
    return found[0].lower() if found else native_url.DOWNLOAD_EXTENSIONS.get(media) or {
        "audio/mp4": ".m4a", "audio/x-m4a": ".m4a", "audio/ogg": ".ogg", "video/quicktime": ".mov"}.get(media, "")


def fetch_file(item, own, folder):
    with (outbound_guard.urlopen(Request(web_address(item["url"]), headers=AGENT), timeout=60) as response,
          (own / "file").open("xb") as writer):
        expected = response.headers.get("Content-Length") or ""
        total = outbound_guard.save(response, writer, folder=folder)
        if expected.isdigit() and int(expected) != total:
            raise ValueError("The download broke off")
        media = item["type"] or response.headers.get("Content-Type") or ""
    if not total:
        raise ValueError("The file is empty")
    suffix = suffix_of(item["url"], media)
    return own / "file", item["title"] or Path(unquote(urlsplit(item["url"]).path)).stem, item["date"], suffix


def fetch_video(item, settings, own):
    form = (["--extract-audio"] if settings["audio"] else ["--merge-output-format", "mkv"])
    if settings["height"] and not settings["audio"]:
        form += ["--format-sort", f"res:{settings['height']}"]
    try:
        result = child_process.run([*downloader(item["url"]), "--no-playlist", "--embed-metadata", "--no-simulate", "--match-filters", "!is_live",
                                    "--print", "after_move:%(.{title,upload_date})j", *form, "-o", "file.%(ext)s", "--", item["url"]],
                                   cwd=own, stdin=subprocess.DEVNULL, capture_output=True, timeout=4 * 3600)
    except subprocess.TimeoutExpired:
        raise ValueError("The download took too long") from None
    files = [path for path in own.glob("file.*") if path.is_file() and not path.is_symlink() and path.stat().st_size]
    if result.returncode or len(files) != 1:
        raise ValueError(problem(result))
    try:
        about = json.loads(result.stdout.decode("utf-8", "replace").strip().splitlines()[-1])
        date = datetime.strptime(about.get("upload_date") or "", "%Y%m%d").replace(tzinfo=timezone.utc).timestamp()
    except (ValueError, IndexError, AttributeError):
        about, date = {}, 0
    return files[0], (about.get("title") if isinstance(about, dict) else "") or item["title"], date, files[0].suffix


def fetch(item, settings, folder):
    arrivals.room(folder)
    with arrivals.staging(folder) as own:
        try:
            partial, title, date, suffix = (fetch_video(item, settings, own) if settings["kind"] == "video"
                                            else fetch_file(item, own, folder))
        except HTTPException as error:
            raise ValueError(outbound_guard.reason(error)) from None
        for number in range(1, 100):  # Two episodes can have the same title.
            name = file_name(title, date, (f" ({number})" if number > 1 else "") + suffix)
            if arrivals.place(partial, folder / name, folder):
                return name
    raise ValueError(f"Too many files are called {title}")


def take(con, item, settings, folder):
    if settings["kind"] == "feed" and torrents.is_link(item["url"], item["type"]):
        if torrents.enabled(con):
            torrents.add(con, None, item["url"], str(folder), label=item["title"])
            return
        if torrents.is_magnet(item["url"]):
            raise ValueError("This is a torrent. Turn on torrents to download it")
    fetch(item, settings, folder)


def matches(title, words):
    wanted = [word.strip().casefold() for word in words.split(",") if word.strip()]
    return not wanted or any(word in title.casefold() for word in wanted)


def current(con, entry):
    row = con.execute("SELECT settings FROM feeds WHERE id=?", (entry["id"],)).fetchone()
    con.commit()
    return row and json.loads(row[0]) == stored(entry) and not maintenance.draining.is_set()


def stored(entry):
    return {name: value for name, value in entry.items() if name not in ("id", "state")}


def identity(item):
    return item["key"] if len(item["key"]) <= 300 else hashlib.sha256(item["key"].encode()).hexdigest()


def run(con, entry):
    """Fetch what is new. Answers the feed's name, how many files came, whether more wait, and the last problem."""
    key, folder = entry["id"], Path(entry["folder"])
    arrivals.available(folder)
    name, items = read(entry)
    known = {item: (done, tries) for item, done, tries in con.execute(
        "SELECT item,done,tries FROM feed_items WHERE feed=?", (key,)).fetchall()}
    con.commit()
    new = [item for item in items if not known.get(identity(item), (0, 0))[0]]
    if not entry["state"].get("started"):
        # At the start only the newest ones are wanted. The others count as known from now on.
        wanted = [item for item in new if matches(item["title"], entry["words"])][:entry["first"]]
        remember(con, key, [item for item in new if item not in wanted], 1)
        new = wanted
        started(con, entry)
    count, failed, failure, more = 0, 0, None, False
    for item in reversed(new):  # Oldest first, so that a series arrives in order.
        if not matches(item["title"], entry["words"]):
            remember(con, key, [item], 1)
            continue
        if count >= A_ROUND:
            more = True
            break
        if failed >= FAILURES or not current(con, entry):
            break
        rounds.running[key] = item["title"] or item["url"]
        try:
            take(con, item, entry, folder)
        except (OSError, ValueError) as error:
            arrivals.available(folder)
            arrivals.room(folder)
            tries = known.get(identity(item), (0, 0))[1] + 1
            reason = outbound_guard.reason(error)
            log.warning("Could not fetch %r: %s", item["title"], reason)
            remember(con, key, [item], int(tries >= TRIES), tries)
            failure = f"{item['title'] or item['url']}: {reason}" + (". Given up after several tries." if tries >= TRIES else "")
            failed += 1
            continue
        count += 1
        remember(con, key, [item], 1)
    return name, count, more, failure


def started(con, entry):
    entry["state"]["started"] = True
    with con:
        con.execute("UPDATE feeds SET state=? WHERE id=?", (json.dumps(entry["state"]), entry["id"]))


def remember(con, key, items, done, tries=0):
    with con:
        con.executemany("""INSERT INTO feed_items(feed,item,done,tries) VALUES(?,?,?,?)
            ON CONFLICT(feed,item) DO UPDATE SET done=excluded.done,tries=excluded.tries""",
                        [(key, identity(item), done, tries) for item in items])


def attempt(con, entry, *, now=None):
    now, state = time.time() if now is None else now, entry["state"]
    try:
        name, count, more, failure = run(con, entry)
        state = {**entry["state"], "name": name, "fetched": state.get("fetched", 0) + count, "failure": failure,
                 "next": now if more else now + (min(RETRY_SECONDS, entry["minutes"] * 60) if failure else entry["minutes"] * 60)}
        state.pop("error", None)
    except (OSError, ValueError, sqlite3.Error) as error:
        con.rollback()
        log.warning("Could not read the feed %s: %s", urlsplit(entry["url"]).hostname, error)
        state = {**entry["state"], "error": str(error) if isinstance(error, ValueError) else outbound_guard.reason(error),
                 "next": now + min(RETRY_SECONDS, entry["minutes"] * 60)}
    state["checked"] = now
    with con:
        con.execute("UPDATE feeds SET state=? WHERE id=? AND settings=?", (json.dumps(state), entry["id"], json.dumps(stored(entry))))
    return state


def start(database):
    rounds.start(database, feeds, attempt)


# ----- the console page

def read_settings(data, obj):
    def text(name, limit=2048):
        value = obj.get(name)
        if not isinstance(value, str) or len(value) > limit or any(ord(letter) < 32 for letter in value):
            raise ValueError(f"Enter a valid text for {name}")
        return value.strip()

    kind = obj.get("kind")
    if kind not in KINDS:
        raise ValueError("Choose a feed or a video channel")
    numbers = {name: obj.get(name) for name in ("minutes", "first", "height")}
    if any(type(value) is not int for value in numbers.values()):
        raise ValueError("Enter whole numbers")
    if not 15 <= numbers["minutes"] <= 10080:
        raise ValueError("Enter between 15 and 10080 minutes")
    if not 0 <= numbers["first"] <= MOST_ITEMS:
        raise ValueError(f"Enter between 0 and {MOST_ITEMS} existing items")
    if numbers["height"] not in HEIGHTS:
        raise ValueError("Choose one of the listed picture sizes")
    if type(obj.get("audio")) is not bool or type(obj.get("enabled")) is not bool:
        raise ValueError("Invalid settings for the feed")
    return {"kind": kind, "url": web_address(text("url")), "folder": str(arrivals.check_folder(text("folder", 4096), data)),
            "words": text("words", 500), **numbers, "audio": obj["audio"], "enabled": obj["enabled"]}


def save(con, data, obj):
    settings = read_settings(data, obj)
    previous = find(con, obj["id"]) if obj.get("id") is not None else None
    con.commit()  # Hold nothing while the site answers.
    if settings["enabled"] and (previous is None or (previous["kind"], previous["url"]) != (settings["kind"], settings["url"])):
        _, items = read(settings)
        if not items:
            raise ValueError("There is nothing to download at this address" + (
                ". It may be a feed of articles without files." if settings["kind"] == "feed" else ""))
    with con:
        if previous is None:
            return con.execute("INSERT INTO feeds(settings,state) VALUES(?,'{}') RETURNING id", (json.dumps(settings),)).fetchone()[0]
        same = previous["url"] == settings["url"]
        if not same:
            con.execute("DELETE FROM feed_items WHERE feed=?", (previous["id"],))
        state = {**previous["state"], "next": 0} if same else {}
        con.execute("UPDATE feeds SET settings=?,state=? WHERE id=?", (json.dumps(settings), json.dumps(state), previous["id"]))
        return previous["id"]


def has_downloader():
    try:
        return bool(native_url.tool("NOCTIFLUX_YTDLP", "yt-dlp"))
    except ValueError:
        return False


def details(con):
    return {"feeds": [{**entry, "running": entry["id"] in rounds.running, "current": rounds.running.get(entry["id"]) or None}
                      for entry in feeds(con)], "downloader": has_downloader(), "heights": HEIGHTS}


def problems(con):
    return [{"name": entry["state"].get("name") or entry["url"], "reason": entry["state"]["error"]}
            for entry in feeds(con) if entry["enabled"] and entry["state"].get("error")]


def act(con, data, obj, actor, ip):
    action = obj.get("action")

    def note(key, what):
        audit_log.observed(con, "System", f"feed-{key}", what, "Feed", *actor, ip)

    if action == "save":
        key = save(con, data, obj)
        with con:
            note(key, "Saved")
    elif action == "remove":
        with con:
            key = find(con, obj.get("id"))["id"]
            con.execute("DELETE FROM feed_items WHERE feed=?", (key,))
            con.execute("DELETE FROM feeds WHERE id=?", (key,))
            note(key, "Removed")
    elif action == "check":
        with con:
            entry = find(con, obj.get("id"))
            con.execute("UPDATE feeds SET state=? WHERE id=?", (json.dumps({**entry["state"], "next": 0}), entry["id"]))
    else:
        raise ValueError("Unknown action")
    rounds.changed.set()
