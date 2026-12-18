"""Server restart coordination and release discovery for Hellfiles."""
import http.client
import json
import logging
import os
import re
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import urlopen
from uuid import uuid4

import audit_log

VERSION_FILE = Path(__file__).with_name("release.json")
RELEASE = json.loads(VERSION_FILE.read_text())
VERSION = RELEASE["version"]
CHANNELS = ("stable", "latest")
DEFAULT_CHANNEL = RELEASE["channel"] if RELEASE.get("channel") in CHANNELS else "stable"
CHANNEL_TABLE = "server_update_channel"
CHANNEL_SCHEMA = f"""CREATE TABLE {CHANNEL_TABLE}(
    id INTEGER PRIMARY KEY CHECK(id=1), channel TEXT NOT NULL)"""
CHANNEL_CREATE = CHANNEL_SCHEMA.replace("CREATE TABLE", "CREATE TABLE IF NOT EXISTS", 1)
VERSION_SYNTAX = re.compile(r"[0-9]{1,9}(?:\.[0-9]{1,9}){1,3}")
BOOT_ID = str(uuid4())
release_lock = threading.Lock()
restart_lock = threading.Lock()
draining = threading.Event()
restart_ready = threading.Event()
restart_supported = False
DISCOVERY_INTERVAL = 15 * 60
RETRY_INTERVAL = 60
UPDATE_TRIGGER = "Server update available"
UPDATING_TRIGGER = "Server updating"
announced_release = None
update_slot = None


def setup(con):
    con.execute("""CREATE TABLE IF NOT EXISTS server_release(
        source TEXT PRIMARY KEY, latest TEXT, checked REAL NOT NULL, error TEXT)""")
    con.execute(CHANNEL_CREATE)
    seed_channel(con)


def seed_channel(con):
    con.execute("INSERT OR IGNORE INTO server_update_channel VALUES(1,?)", (DEFAULT_CHANNEL,))


def update_channel(con):
    row = con.execute("SELECT channel FROM server_update_channel WHERE id=1").fetchone()
    return row[0] if row and row[0] in CHANNELS else DEFAULT_CHANNEL


def set_channel(con, channel):
    if channel not in CHANNELS:
        raise ValueError("Choose Stable or Latest as the update channel")
    con.execute("""INSERT INTO server_update_channel VALUES(1,?)
        ON CONFLICT(id) DO UPDATE SET channel=excluded.channel""", (channel,))


def components(value):
    if not isinstance(value, str) or VERSION_SYNTAX.fullmatch(value) is None:
        raise ValueError("Release version must have two to four numeric components")
    nums = tuple(int(part) for part in value.split("."))
    return nums + (0,) * (4 - len(nums))


def release_source(channel):
    named = os.environ.get("HELLFILES_RELEASE_MANIFEST_" + channel.upper(), "").strip()
    if named:
        return named
    return os.environ.get("HELLFILES_RELEASE_MANIFEST", "").strip()


def release_configured():
    return any(release_source(channel) for channel in CHANNELS)


def latest_version(source):
    url = urlsplit(source)
    if url.scheme in ("https", "http"):
        if not url.hostname or url.username is not None or url.password is not None:
            raise ValueError("Invalid release manifest URL")
        if url.scheme == "http" and url.hostname not in ("localhost", "127.0.0.1", "::1"):
            raise ValueError("Use HTTPS for a remote release manifest")
        with urlopen(source, timeout=5) as document:
            content = document.read(16_385)
    elif not url.scheme:
        with Path(source).expanduser().open("rb") as document:
            content = document.read(16_385)
    else:
        raise ValueError("Use a release manifest file or an HTTPS URL")
    if len(content) > 16_384:
        raise ValueError("Release manifest is too large")
    document = json.loads(content)
    if not isinstance(document, dict):
        raise ValueError("Release manifest must be an object")
    return ".".join(str(number) for number in components(document.get("version")))


def is_unannounced_offer(version):
    return version is not None and version != announced_release and components(version) > components(VERSION)


def observe(con, *, force=False, source=None):
    import server_updates

    global announced_release
    if source is None:
        source = release_source(update_channel(con))
    if not source:
        return None, None, None
    controller = server_updates.controller
    cache_key = f"signed:{controller.key_digest}:{source}" if controller else source
    with release_lock:
        row = con.execute("SELECT latest,checked,error FROM server_release WHERE source=?", (cache_key,)).fetchone()
        if row and not force:
            age = time.time() - row[1]
            if row[2] and age < RETRY_INTERVAL:
                return row
            if not row[2] and age < DISCOVERY_INTERVAL and not is_unannounced_offer(row[0]):
                return row
        latest, error = None, None
        try:
            if controller:
                version = controller.manifest(source)["version"]
                latest = ".".join(str(number) for number in components(version))
            else:
                latest = latest_version(source)
        except (OSError, ValueError, RecursionError, http.client.HTTPException):
            error = "Could not read the release manifest."
            if row:
                latest = row[0]
        checked = time.time()
        announce = not error and is_unannounced_offer(latest)
        with con:
            con.execute("BEGIN IMMEDIATE")
            con.execute("""INSERT INTO server_release VALUES(?,?,?,?)
                ON CONFLICT(source) DO UPDATE SET latest=excluded.latest,checked=excluded.checked,error=excluded.error""",
                (cache_key, latest, checked, error))
            if announce:
                con.execute("""INSERT OR IGNORE INTO task_runs(task,name,action,library,cause,slot,script,library_filter)
                    SELECT id,name,action,library,trigger,?,script,library_filter
                    FROM system_tasks WHERE enabled=1 AND trigger=? ORDER BY id""",
                    (f"release:{latest}:{VERSION}:{uuid4()}", UPDATE_TRIGGER))
        if announce:
            announced_release = latest
        return latest, checked, error


def details(con, *, force=False):
    import server_updates
    import worker_updates

    channel = update_channel(con)
    source = release_source(channel)
    latest, checked, error = observe(con, force=force, source=source)
    return dict(version=VERSION, latestVersion=latest, checkedAt=checked, checkError=error, channelConfigured=bool(source),
                updateAvailable=bool(latest and components(latest) > components(VERSION)), restartPending=draining.is_set(),
                bootId=BOOT_ID, workerUpdates=worker_updates.status(con), serverUpdates=server_updates.status(con, channel))


def begin_update(database, document, controller, *, permitted=None):
    global update_slot
    with restart_lock:
        if draining.is_set():
            return False
        slot = "release:" + document["version"]
        with closing(database()) as con, con:
            con.execute("BEGIN IMMEDIATE")
            if permitted is not None and not permitted(con):
                return False
            con.execute("""INSERT OR IGNORE INTO task_runs(task,name,action,library,cause,slot,script,library_filter)
                           SELECT id,name,action,library,trigger,?,script,library_filter
                           FROM system_tasks WHERE enabled=1 AND trigger=? ORDER BY id""", (slot, UPDATING_TRIGGER))
        update_slot = slot
        controller.pending = document
        controller.phase = "draining"
        draining.set()
        restart_ready.set()
        return True


def request_restart(handler, con, actor):
    if not restart_supported:
        return handler.reply({"error": "Restart is unavailable for this server process"}, code=503)
    with restart_lock:
        if not draining.is_set():
            with con:
                con.execute("BEGIN IMMEDIATE")
                audit_log.observed(con, "System", "restart", "Requested", "Server restart", *actor,
                                   handler.client_address[0])
            draining.set()
    try:
        return handler.reply(b"")
    finally:
        restart_ready.set()


def start(database, server, reap, wake):
    def check_releases():
        while True:
            try:
                with closing(database()) as con:
                    observe(con)
            except sqlite3.Error:
                logging.getLogger(__name__).exception("Release discovery failed")
            time.sleep(RETRY_INTERVAL)

    def wait_to_restart():
        import server_backups

        restart_ready.wait()
        wake.set()
        while True:
            try:
                with closing(database()) as con, con:
                    con.execute("BEGIN IMMEDIATE")
                    reap(con)
                    active = con.execute("SELECT 1 FROM jobs WHERE status IN ('Running','Stopping') LIMIT 1").fetchone()
                    if not active and update_slot:
                        active = con.execute("""SELECT 1 FROM task_runs WHERE cause=? AND slot=?
                                                AND status IN ('Pending','Running') LIMIT 1""",
                                             (UPDATING_TRIGGER, update_slot)).fetchone()
            except sqlite3.OperationalError:
                logging.getLogger(__name__).exception("Could not check jobs before restart")
                time.sleep(1)
                continue
            if not active and not server_backups.gate.locked():
                server.shutdown()
                return
            time.sleep(0.2)

    global restart_supported
    restart_supported = True
    if release_configured():
        threading.Thread(target=check_releases, name="release-discovery", daemon=True).start()
    threading.Thread(target=wait_to_restart, name="server-restart", daemon=True).start()
