"""Verified server installation using the existing drain and restart path."""

import hashlib
import http.client
import json
import logging
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
from contextlib import closing, contextmanager
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from urllib.request import build_opener
from zipfile import BadZipFile

import maintenance
import server_backups
import worker_updates as packages


PENDING = "HELLFILES_PENDING_SERVER_RELEASE"
controller = None
configuration_error = None


def setup(con):
    con.execute("""CREATE TABLE IF NOT EXISTS server_update_policy(
                   id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL)""")
    con.execute("INSERT OR IGNORE INTO server_update_policy VALUES(1,0)")


def enabled(con):
    return bool(con.execute("SELECT enabled FROM server_update_policy WHERE id=1").fetchone()[0])


def configure(con, value):
    if type(value) is not bool:
        raise ValueError("Choose whether to enable automatic server updates")
    con.execute("UPDATE server_update_policy SET enabled=? WHERE id=1", (value,))


def policy_changed():
    if controller:
        controller.changed.set()


def status(con, channel=None):
    channel = channel or maintenance.update_channel(con)
    relevant = controller and controller.channel == channel
    return {"enabled": enabled(con), "channel": channel,
            "configured": bool(controller and maintenance.release_source(channel)),
            "phase": controller.phase if relevant else "idle",
            "error": controller.error if relevant else configuration_error}


@contextmanager
def open_release(source, *, archive=False):
    origin = urlsplit(source)
    if not origin.scheme:
        path = Path(source).expanduser()
        with (path.with_name("Hellfiles.zip") if archive else path).open("rb") as file:
            yield file
        return
    local = origin.hostname in ("localhost", "127.0.0.1", "::1")
    if (origin.scheme != "https" and not (origin.scheme == "http" and local)
            or not origin.hostname or origin.username is not None or origin.password is not None
            or origin.fragment):
        raise ValueError("Use a local file or an HTTPS URL for signed server releases")
    target = urljoin(source, "Hellfiles.zip") if archive else source
    with build_opener(packages.NoRedirect()).open(target, timeout=20) as response:
        yield response


class Controller:
    def __init__(self, directory, key, database, data):
        self.database = database
        self.data = data.resolve()
        namespace = hashlib.sha256(os.fsencode(self.data)).hexdigest()[:24]
        self.directory = directory.expanduser().resolve() / namespace
        if self.directory.is_relative_to(self.data):
            raise ValueError("Place server releases outside the Hellfiles data directory")
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.active = self.directory / "active.json"
        self.key = packages.load_key(key.expanduser())
        self.key_digest = hashlib.sha256(self.key.public_bytes_raw()).hexdigest()
        self.channel = None
        self.phase = "idle"
        self.error = None
        self.pending = None
        self.requested = None
        self.request_lock = threading.Lock()
        self.changed = threading.Event()

    def entry(self, document):
        return packages.location(self.directory, document) / "app.py"

    def selected(self):
        try:
            document = packages.read_document(self.active)
            packages.verify_document(self.key, document)
            if maintenance.components(document["version"]) > maintenance.components(maintenance.VERSION):
                entry = self.entry(document)
                if entry.is_file():
                    return entry
        except FileNotFoundError:
            pass
        except (OSError, ValueError, RecursionError) as error:
            logging.warning("Ignoring the selected server release: %s", error)
        return None

    def confirm_start(self, current_entry):
        if pending := os.environ.pop(PENDING, None):
            document = json.loads(pending)
            packages.verify_document(self.key, document)
            if self.entry(document) != current_entry or document["version"] != maintenance.VERSION:
                raise ValueError("Running server does not match the staged release")
            packages.write_selection(self.active, document)

    def exec(self, entry, pending=None):
        env = {**os.environ, "HELLFILES_DATA": str(self.data)}
        if pending is not None:
            env[PENDING] = json.dumps(pending)
        os.execve(sys.executable, [sys.executable, str(entry), *sys.argv[1:]], env)

    def check_entry(self, directory, version):
        with tempfile.TemporaryDirectory(prefix="server-preflight-", dir=self.directory) as sandbox:
            snapshot = Path(sandbox) / "queue.sqlite"
            with closing(self.database()) as source:
                config = getattr(source, "config", None)
            server_backups.snapshot_database(self.data, snapshot, config)
            probe = "import app, maintenance, server_updates; app.setup(); print(maintenance.VERSION)"
            result = subprocess.run([sys.executable, "-c", probe], cwd=directory,
                                    env={**os.environ, "HELLFILES_DATA": sandbox},
                                    capture_output=True, timeout=60, check=False)
            if result.returncode or result.stdout.splitlines()[-1:] != [version.encode("ascii")]:
                raise ValueError("The signed server release failed its database startup check")

    def manifest(self, source):
        with open_release(source) as stream:
            raw = stream.read(packages.MANIFEST_LIMIT + 1)
        if len(raw) > packages.MANIFEST_LIMIT:
            raise ValueError("Server release manifest is too large")
        document = json.loads(raw)
        packages.verify_document(self.key, document)
        return document

    def prepare(self, source):
        document = self.manifest(source)
        if maintenance.components(document["version"]) <= maintenance.components(maintenance.VERSION):
            return None
        with open_release(source, archive=True) as stream:
            packages.stage_release(self.entry(document).parent, document, stream, self.check_entry, publish=True)
        return document

    def request(self, channel):
        with self.request_lock:
            self.requested = channel
            if self.channel == channel:
                self.error = None
        self.changed.set()

    def monitor(self):
        while not maintenance.draining.is_set():
            self.changed.clear()
            try:
                with self.request_lock:
                    requested, self.requested = self.requested, None
                with closing(self.database()) as con:
                    channel = maintenance.update_channel(con)
                    automatic = enabled(con)
                source = maintenance.release_source(channel)
                manual = requested == channel
                if source and (automatic or manual):
                    self.channel = channel
                    self.phase, self.error = "preparing", None
                    document = self.prepare(source)
                    if document and maintenance.begin_update(
                            self.database, document, self,
                            permitted=lambda con: maintenance.update_channel(con) == channel and (manual or enabled(con))):
                        return
                    if manual and not document:
                        self.error = "No newer signed server release is available."
                    self.phase = "idle"
            except (OSError, ValueError, BadZipFile, RecursionError, sqlite3.Error, http.client.HTTPException,
                    subprocess.SubprocessError) as error:
                self.error = str(error)
                self.phase = "idle"
                logging.warning("Server update preparation failed: %s", error)
            self.changed.wait(packages.CHECK_INTERVAL)


def startup(database, data):
    global controller, configuration_error
    directory = os.environ.get("HELLFILES_SERVER_UPDATE_DIR")
    key = os.environ.get("HELLFILES_SERVER_UPDATE_KEY")
    if directory and key:
        try:
            controller = Controller(Path(directory), Path(key), database, data)
            if PENDING not in os.environ and (selected := controller.selected()):
                controller.exec(selected)
        except (ImportError, OSError, ValueError) as error:
            configuration_error = str(error)
            if controller:
                controller.error = configuration_error
            logging.warning("Server update configuration could not be loaded: %s", error)


def confirm_start(entry):
    if controller:
        controller.confirm_start(entry)


def start_monitor():
    if controller and maintenance.release_configured():
        threading.Thread(target=controller.monitor, name="server-release-install", daemon=True).start()


def request_install(con, expected_channel=None):
    channel = maintenance.update_channel(con)
    if expected_channel is not None and expected_channel != channel:
        raise ValueError("The update channel changed. Check for updates again.")
    if not controller or not maintenance.release_source(channel):
        raise ValueError("Configure the signed server release source, public key and installation directory")
    if not maintenance.draining.is_set():
        controller.request(channel)


def restart():
    if controller and controller.pending:
        controller.exec(controller.entry(controller.pending), controller.pending)
