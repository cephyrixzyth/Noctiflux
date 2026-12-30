"""Hold new files back while a disk is nearly full or somebody is watching a media server.

A monitor turns the settings into rows of ``processing_holds``. The query that hands files to runners and
workers skips every library with such a row, so all machines follow the same decision. Files that are already
being processed always finish.
"""
from contextlib import closing
from http.client import HTTPException
import json
import logging
from pathlib import Path
import re
import shutil
import sqlite3
import ssl
import subprocess
import threading
import time
from urllib.request import Request
from xml.etree import ElementTree

import media_connections
import streams
import transfer_limits
from outbound_guard import reason, urlopen


EVERY_LIBRARY = 0
SPACE, WATCHING, LOAD, HEAT = "space", "watching", "load", "heat"
WATCHABLE = ("Plex", "Jellyfin", "Emby")
DEFAULTS = {"space": False, "minimumGb": 10, "watching": False, "resumeMinutes": 5, "load": False, "maximumLoad": 85, "heat": False, "maximumHeat": 85,
            "downloadLimit": 0, "uploadLimit": 0}
COOLER = 5  # Percent or degrees below the limit before files start again.
GIGABYTE = 1024 ** 3
# A disk has to gain this share on top of the limit before its files start again, so that it does not flap.
RECOVERY = 1.05
SECONDS = 20
# A person can start a single file by hand while somebody watches, but not on a full disk.
HELD = """EXISTS(SELECT 1 FROM processing_holds hold
    WHERE (hold.library_id=0 OR hold.library_id=q.library_id)
      AND (hold.kind='space' OR COALESCE(c.forced,0)=0))"""

changed = threading.Event()
log = logging.getLogger(__name__)


STORAGE_SCHEMAS = (
    ("processing_guards", """CREATE TABLE processing_guards(
        id INTEGER PRIMARY KEY CHECK(id=1), settings TEXT NOT NULL, state TEXT NOT NULL)"""),
    ("processing_holds", """CREATE TABLE processing_holds(
        library_id INTEGER NOT NULL, kind TEXT NOT NULL, reason TEXT NOT NULL, since REAL NOT NULL,
        PRIMARY KEY(library_id,kind))"""),
)


def setup(con):
    for _, schema in STORAGE_SCHEMAS:
        con.execute(schema.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))


def settings(con):
    row = con.execute("SELECT settings FROM processing_guards WHERE id=1").fetchone()
    return {**DEFAULTS, **(json.loads(row[0]) if row else {})}


def state(con):
    row = con.execute("SELECT state FROM processing_guards WHERE id=1").fetchone()
    return json.loads(row[0]) if row else {}


def store(con, chosen, current):
    con.execute("""INSERT INTO processing_guards(id,settings,state) VALUES(1,?,?)
        ON CONFLICT(id) DO UPDATE SET settings=excluded.settings,state=excluded.state""",
                (json.dumps(chosen), json.dumps(current)))


def configure(con, obj):
    saved = settings(con)
    for name in ("space", "watching", "load", "heat"):
        saved[name] = obj.get(name, saved[name])
        if type(saved[name]) is not bool:
            raise ValueError("Turn each pause rule on or off")
    for name, lowest, highest, label in (("minimumGb", 1, 1_000_000, "free space of 1–1,000,000 GB"),
                                         ("resumeMinutes", 0, 1440, "wait of 0–1440 minutes"), ("maximumLoad", 10, 100, "processor use of 10–100 percent"),
                                         ("maximumHeat", 40, 120, "temperature of 40–120 °C"), ("downloadLimit", 0, 100_000, "download speed of 0–100,000 MB/s"),
                                         ("uploadLimit", 0, 100_000, "upload speed of 0–100,000 MB/s")):
        saved[name] = obj.get(name, saved[name])
        if type(saved[name]) is not int or not lowest <= saved[name] <= highest:
            raise ValueError("Choose a " + label)
    store(con, saved, state(con))


def watched_servers(con):
    result = []
    for service in WATCHABLE:
        config = media_connections.settings(service, con)
        if (config.get("server_url") or "").strip() and (config.get("access_token") or "").strip():
            result.append((service, config))
    return result


def holds(con):
    names = dict(con.execute("SELECT id,name FROM libraries").fetchall())
    return [dict(library=names.get(library), kind=kind, reason=why, since=since)
            for library, kind, why, since in con.execute(
                "SELECT library_id,kind,reason,since FROM processing_holds ORDER BY library_id,kind").fetchall()
            if library == EVERY_LIBRARY or library in names]


def details(con):
    return dict(settings=settings(con), holds=holds(con), servers=[service for service, _ in watched_servers(con)],
                problems=state(con).get("problems", []))


# Free space

def existing(path):
    """The folder itself, or the nearest one above it that is there."""
    path = Path(path)
    for candidate in (path, *path.parents):
        if candidate.exists():
            return candidate
    raise FileNotFoundError(path)


def free_space(path):
    return shutil.disk_usage(existing(path)).free


def space_holds(con, data, minimum, held, temporary=None):
    """Which libraries cannot work safely, each with the first folder that is short of space."""
    limit = minimum * GIGABYTE
    result, problems = {}, []

    def short(library, path, label):
        try:
            free = free_space(path)
        except OSError as error:
            problems.append(f"Could not read the free space of {path}: {error.strerror or error}")
            return False
        if free >= limit * (RECOVERY if library in held else 1):
            return False
        result[library] = f"{label} has {free / GIGABYTE:.1f} GB free, less than {minimum} GB"
        return True

    if short(EVERY_LIBRARY, data, "The data folder") or temporary and short(
            EVERY_LIBRARY, temporary, "The temporary folder"):
        return result, problems
    for library, path, raw in con.execute("SELECT id,path,options FROM libraries WHERE enabled<>0").fetchall():
        destination = json.loads(raw).get("destination")
        # A library folder that is missing is already reported by its scan.
        if Path(path).is_dir() and not short(library, path, "The library's disk") and destination:
            short(library, destination, "The output folder's disk")
    return result, problems


# Playback

def playing(service, config):
    """How many streams a media server is playing now. Paused ones do not count."""
    server, token = config["server_url"].strip().rstrip("/"), config["access_token"].strip()
    if service == "Plex":
        tls = {}
        if server.lower().startswith("https://") and config.get("ignore_certificate_errors"):
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
            tls["context"] = context
        request = Request(server + "/status/sessions", headers={"X-Plex-Token": token, "Accept": "application/xml"})
        with urlopen(request, timeout=10, **tls) as response:
            sessions = ElementTree.fromstring(response.read())
        return sum(any(player.get("state") != "paused" for player in item.findall("Player"))
                   for item in sessions if item.find("Player") is not None)
    headers = ({"X-Emby-Token": token} if service == "Emby"
               else {"Authorization": f'MediaBrowser Token="{token}"'})
    with urlopen(Request(server + "/Sessions", headers={**headers, "Accept": "application/json"}),
                 timeout=10) as response:
        sessions = json.loads(response.read())
    if not isinstance(sessions, list):
        raise ValueError("Unexpected answer")
    return sum(1 for session in sessions if isinstance(session, dict) and session.get("NowPlayingItem")
               and not (session.get("PlayState") or {}).get("IsPaused"))


def watching(servers, problems):
    active = []
    if count := streams.playing():
        active.append(f"The Player page is playing {count} {'movie' if count == 1 else 'movies'}")
    for service, config in servers:
        try:
            if count := playing(service, config):
                active.append(f"{service} is playing {count} {'stream' if count == 1 else 'streams'}")
        except (OSError, HTTPException, ValueError, ElementTree.ParseError) as error:
            # A server that is off is not showing anything to anybody.
            problems.append(f"Could not ask {service} what is playing: {reason(error)}")
    return ", ".join(active)


# Load and heat

_sampler = None


def busy():
    """How much of the processor was in use since the last call, in percent. None the first time and where nobody can tell."""
    global _sampler
    import resource_sampler

    _sampler = _sampler or resource_sampler.Sampler("/")
    return _sampler.sample()["cpuusage"]


def temperatures(root=Path("/sys/class")):
    """Every temperature of the processor and the graphics cards that Linux knows, in degrees Celsius, by name."""
    found = {}

    def read(path):
        try:
            return path.read_text().strip()
        except (OSError, ValueError):
            return ""
    for chip in sorted(root.glob("hwmon/hwmon*")):
        name = read(chip / "name")
        if name in ("coretemp", "k10temp", "zenpower", "cpu_thermal", "soc_thermal", "amdgpu", "nouveau", "xe", "i915"):
            for sensor in chip.glob("temp*_input"):
                if (value := read(sensor)).lstrip("-").isdigit():
                    label = "The graphics card" if name in ("amdgpu", "nouveau", "xe", "i915") else "The processor"
                    found[label] = max(found.get(label, -273), int(value) / 1000)
    if not found:
        for zone in root.glob("thermal/thermal_zone*"):
            if re.search(r"cpu|soc|pkg|x86", read(zone / "type"), re.I) and (value := read(zone / "temp")).lstrip("-").isdigit():
                found["The processor"] = max(found.get("The processor", -273), int(value) / 1000)
    if program := shutil.which("nvidia-smi"):
        try:
            answer = subprocess.run([program, "--query-gpu=temperature.gpu", "--format=csv,noheader,nounits"], stdin=subprocess.DEVNULL, capture_output=True, timeout=10, text=True)
            values = [int(value) for value in answer.stdout.split() if value.isdigit()]
        except (OSError, subprocess.SubprocessError):
            values = []
        if values:
            found["The graphics card"] = max(found.get("The graphics card", -273), *values)
    return found


def machine_holds(chosen, held, problems):
    """Whether this computer is too busy or too hot for another file."""
    result = {}
    if chosen["load"]:
        used = busy()
        if used is not None and used >= chosen["maximumLoad"] - (COOLER if (EVERY_LIBRARY, LOAD) in held else 0):
            result[EVERY_LIBRARY, LOAD] = f"The processor is busy. New files start below {chosen['maximumLoad']}%"
    if chosen["heat"]:
        found = temperatures()
        if not found:
            problems.append("This computer does not tell its temperature")
        for name, degrees in found.items():
            if degrees >= chosen["maximumHeat"] - (COOLER if (EVERY_LIBRARY, HEAT) in held else 0):
                result[EVERY_LIBRARY, HEAT] = f"{name} is hot. New files start below {chosen['maximumHeat']} °C"
    return result


def check(database, data, *, temporary=None, now=None):
    """Bring the holds up to date. Returns whether any file may start that could not before."""
    now = time.time() if now is None else now
    with closing(database()) as con:
        chosen, previous = settings(con), state(con)
        held = {(library, kind): why for library, kind, why in
                con.execute("SELECT library_id,kind,reason FROM processing_holds").fetchall()}
        wanted, problems = {}, []
        if chosen["space"]:
            short, problems = space_holds(con, data, chosen["minimumGb"],
                                          {library for library, kind in held if kind == SPACE}, temporary)
            wanted.update({(library, SPACE): why for library, why in short.items()})
        servers = watched_servers(con) if chosen["watching"] else []
    transfer_limits.set_limits(chosen["downloadLimit"], chosen["uploadLimit"])
    wanted.update(machine_holds(chosen, held, problems))
    # Without a connection open: a media server can take seconds to answer.
    last_playing = previous.get("lastPlaying") if chosen["watching"] else None
    if chosen["watching"]:
        if active := watching(servers, problems):
            last_playing = now
            wanted[EVERY_LIBRARY, WATCHING] = active
        elif last_playing is not None and now < last_playing + chosen["resumeMinutes"] * 60:
            wanted[EVERY_LIBRARY, WATCHING] = "Playback stopped a moment ago"
    current = {"lastPlaying": last_playing, "problems": problems}
    if held == wanted and current == previous:
        return False
    with closing(database()) as con, con:
        con.execute("BEGIN IMMEDIATE")
        for library, kind in held.keys() - wanted.keys():
            con.execute("DELETE FROM processing_holds WHERE library_id=? AND kind=?", (library, kind))
        for (library, kind), why in wanted.items():
            con.execute("""INSERT INTO processing_holds(library_id,kind,reason,since) VALUES(?,?,?,?)
                ON CONFLICT(library_id,kind) DO UPDATE SET reason=excluded.reason""", (library, kind, why, now))
        store(con, settings(con), current)
    for key in wanted.keys() - held.keys():
        log.info("New files wait: %s", wanted[key])
    return bool(held.keys() - wanted.keys())


def start(database, data, wake, *, temporary=lambda: None):
    def work():
        while True:
            changed.clear()
            try:
                if check(database, data, temporary=temporary()):
                    wake.set()
            except (OSError, sqlite3.Error, ValueError) as error:
                log.warning("The pause rules could not be checked: %s", error)
            changed.wait(SECONDS)

    threading.Thread(target=work, name="processing-guards", daemon=True).start()
