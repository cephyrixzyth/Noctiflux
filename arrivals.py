"""What everything that fetches files by itself shares: safe arrival in a folder, and checks at set times."""
from contextlib import closing, contextmanager, suppress
import logging
import os
from pathlib import Path
import shutil
import threading
import time
from uuid import uuid4

import file_server_settings
import maintenance
import path_filters

SPARE_BYTES = 2**30
AT_ONCE = 4
log = logging.getLogger(__name__)


def check_folder(raw, data):
    """The folder on this server that a person chose for the files."""
    folder = Path(raw)
    if not raw or not folder.is_absolute() or not folder.is_dir():
        raise ValueError("Choose an existing folder on the server for the files")
    folder = folder.resolve()
    if not file_server_settings.permitted_root(folder, data.resolve()):
        raise ValueError("Choose a folder outside Noctiflux's own folders")
    return folder


def available(folder):
    if not folder.is_dir():
        raise ValueError(f"{folder} is not available. Check that its disk or share is connected.")


def room(folder, size=0):
    if shutil.disk_usage(folder).free < size + SPARE_BYTES:
        raise ValueError("Not enough free space in " + str(folder))


@contextmanager
def staging(folder):
    """A private folder on the same disk for downloads that are not complete yet. Library scans pass over it."""
    parent = folder / path_filters.FETCH_FOLDER
    parent.mkdir(exist_ok=True)
    own = parent / uuid4().hex
    own.mkdir()
    try:
        yield own
    finally:
        shutil.rmtree(own, ignore_errors=True)
        with suppress(OSError):
            parent.rmdir()


def place(partial, target, folder):
    """Give a finished file its name without ever replacing another one. Answers False when the name is taken."""
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.parent.resolve().is_relative_to(folder):
        raise ValueError(f"{target.parent} leads out of the folder")
    try:
        os.link(partial, target)
    except FileExistsError:
        return False
    except OSError:  # Some shares have no hard links.
        if os.path.lexists(target):
            return False
        os.rename(partial, target)
    return True


class Rounds:
    """Runs each entry when it is due, in a thread of its own, so that a slow server does not hold up the others."""

    def __init__(self, name):
        self.name, self.changed = name, threading.Event()
        self.running, self.lock = {}, threading.Lock()  # What each entry is doing now, by its id.

    def start(self, database, entries, attempt):
        def one(entry):
            try:
                with closing(database()) as con:
                    attempt(con, entry)
            except Exception:
                log.exception("%s: could not fetch files", self.name)
            finally:
                with self.lock:
                    self.running.pop(entry["id"], None)

        def work():
            while True:
                self.changed.clear()
                try:
                    if not maintenance.draining.is_set():
                        with closing(database()) as con:
                            due = [entry for entry in entries(con)
                                   if entry["enabled"] and entry["state"].get("next", 0) <= time.time()]
                        for entry in due:
                            with self.lock:
                                if entry["id"] in self.running or len(self.running) >= AT_ONCE:
                                    continue
                                self.running[entry["id"]] = ""
                            threading.Thread(target=one, args=(entry,), name=self.name, daemon=True).start()
                except Exception:
                    log.exception("%s: could not read what to fetch", self.name)
                self.changed.wait(10)

        threading.Thread(target=work, name=self.name + "-rounds", daemon=True).start()
