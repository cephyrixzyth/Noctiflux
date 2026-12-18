"""Deliver native filesystem notifications to the library scanner."""

import json
import logging
import os
import sqlite3
import stat
import sys
import threading
import time
import uuid
from contextlib import closing
from pathlib import Path
from typing import NamedTuple

from ordinal_case import ORDINAL_CASE


CHANGE_DELAY_SECONDS = 5
FILE_ACCESS_RETRY_SECONDS = 3
FILE_ACCESS_ATTEMPTS = 20
DEBOUNCE_SECONDS = 10
STABILITY_SECONDS = 10
ADMISSION_DELAY_SECONDS = 5
BUSY_DIRECTORY_DELAY_SECONDS = 30
SUPPRESS_SECONDS = 60 * 60
REGISTRATION_FIELD = "_filesystem_watch_registration"
SCAN_REGISTRATION_FIELD = "_startup_scan_registration"
_registration_session = uuid.uuid4().hex
_registration_at = 0.0
_ignored = {}
_ignored_lock = threading.Lock()


class WatchModel(NamedTuple):
    root: Path | None
    folders: bool


def watch_model(options, path, enabled):
    root = Path(path) if enabled and not options.get("disable_filesystem_events", False) else None
    return WatchModel(root, options.get("input_type") == "folder")


def current_registration(options):
    saved = options.get(REGISTRATION_FIELD)
    if isinstance(saved, list) and len(saved) == 4 and saved[0] == _registration_session and isinstance(saved[2], bool):
        if saved[1] is None or isinstance(saved[1], str):
            return saved
    return None


def retain_registration(options, path, enabled, previous=None):
    """Keep the first watcher model in the same transaction as library settings."""
    scan_registered = previous is not None and previous[0].get(SCAN_REGISTRATION_FIELD) == _registration_session
    if scan_registered or (enabled and time.monotonic() < _registration_at):
        options[SCAN_REGISTRATION_FIELD] = _registration_session
    else:
        options.pop(SCAN_REGISTRATION_FIELD, None)
    original = options
    if previous is not None:
        prior, prior_path, prior_enabled = previous
        if (saved := current_registration(prior)) is not None:
            options[REGISTRATION_FIELD] = saved
            return
        if time.monotonic() >= _registration_at:
            original, path, enabled = prior, prior_path, prior_enabled
    root, folders = watch_model(original, path, enabled)
    options[REGISTRATION_FIELD] = [
        _registration_session, str(root) if root is not None else None, folders, time.monotonic() < _registration_at,
    ]


def startup_scan_admission(options, peer):
    if options.get(SCAN_REGISTRATION_FIELD) == _registration_session:
        return _registration_session, peer


def ignore_path(path):
    if not isinstance(path, str):
        raise ValueError("Expected a path string")
    if not path.strip():
        return
    now = time.monotonic()
    with _ignored_lock:
        for stale in [key for key, expiry in _ignored.items() if expiry <= now]:
            del _ignored[stale]
        _ignored[path.lower()] = now + SUPPRESS_SECONDS


def ignored_path(path):
    with _ignored_lock:
        return _ignored.get(str(path).lower(), 0) > time.monotonic()


class FileCheck(NamedTuple):
    due: float
    revision: int
    modified_ns: int | None = None


class ChangeCheck(NamedTuple):
    due: float
    attempts: int = 0


def check_changed_file(root, path):
    from library_inputs import child_path, open_file, parent_directory, stat_child

    relative = path.relative_to(root)
    with parent_directory(root, relative.parts[:-1]) as parent:
        name = relative.name
        if not stat.S_ISREG(stat_child(parent, name).st_mode):
            return False
        if isinstance(parent, Path):
            from windows_files import GENERIC_READ, OPEN_EXISTING, close_handle, open_handle

            close_handle(open_handle(child_path(parent, name), GENERIC_READ, OPEN_EXISTING,
                                     directory=False, share=0))
        else:
            import fcntl

            with open_file(parent, name) as reader:
                fcntl.flock(reader, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return True


def path_stem(value):
    parent, name = os.path.split(value)
    stem = name.rsplit(".", 1)[0]
    return parent.translate(ORDINAL_CASE), stem.translate(ORDINAL_CASE)


def active_paths(con):
    from reporting import active_working_paths

    rows = con.execute("""SELECT j.id, s.path, l.token FROM jobs j
                          LEFT JOIN job_sources s ON s.job=j.id
                          LEFT JOIN leases l ON l.job=j.id
                          WHERE j.status='Running' AND (l.token IS NULL OR l.expires>?)""",
                       (time.time(),)).fetchall()
    originals = tuple(path for _, path, _ in rows if path and os.path.isabs(path))
    working = active_working_paths((job, token) for job, _, token in rows)
    stems = {path_stem(path) for path in (*originals, *working) if os.path.isabs(path)}
    return originals, stems


class WatchHandler:
    def __init__(self, key, record):
        self.key = key
        self.record = record

    def dispatch(self, event):
        _, _, root, folders, _ = self.key
        event_type = event.event_type
        if folders:
            # A folder reaches the original watcher's debounce queue through a rename.
            if (event_type != "moved" or not event.src_path
                    or not Path(os.fsdecode(event.src_path)).is_relative_to(root)):
                return
        elif event.is_directory or event_type not in ("created", "modified", "moved"):
            return
        elif sys.platform in ("darwin", "win32", "linux") and getattr(event, "is_synthetic", False):
            # The native watcher reports the directory move. The scanner discovers its children later.
            return
        name = event.dest_path if event_type == "moved" else event.src_path
        if not name:
            return
        path = Path(os.fsdecode(name))
        if (path != root and path.is_relative_to(root) and (not folders or path.parent == root)
                and not path.name.lower().endswith(".fftemp")):
            renamed = (event_type == "moved" and event.src_path
                       and Path(os.fsdecode(event.src_path)).is_relative_to(root))
            self.record(self.key, path, changed=not renamed)


class LibraryEvents:
    def __init__(self, observer, data, wake, *, track_overlap=False, startup_peer=False):
        self.observer = observer
        self.data = data
        self.wake = wake
        self.handlers = {}
        self.watch_models = {}
        self.changes = {}
        self.pending = {}
        self.checks = {}
        self.deferred = {}
        self.lock = threading.Lock()
        self.track_overlap = track_overlap
        self.startup_peer = startup_peer
        self.overlapping = set()

    def record(self, key, path, *, changed=False):
        if not ignored_path(path):
            with self.lock:
                now = time.monotonic()
                if changed:
                    self.changes[key, path] = ChangeCheck(now + CHANGE_DELAY_SECONDS)
                else:
                    self.pending[key, path] = now + DEBOUNCE_SECONDS

    def sync(self, con):
        active = {}
        overlapping = set()
        catalog = set()
        starting = time.monotonic() < _registration_at
        for library, path, raw, revision, enabled in con.execute("SELECT id,path,options,revision,enabled FROM libraries"):
            options = json.loads(raw)
            identity = library, options.get("library_uid")
            catalog.add(identity)
            if not enabled:
                continue
            current = watch_model(options, path, enabled)
            saved = current_registration(options)
            if saved is not None:
                # A committed edit can register before the startup catalog is loaded.
                bound = WatchModel(Path(saved[1]) if saved[1] is not None else None, saved[2])
                self.watch_models[identity] = bound
            elif starting:
                continue
            else:
                bound = self.watch_models.setdefault(identity, current)
            root = bound.root
            if current.root is None or root is None or not root.is_dir() or root.is_symlink():
                continue
            overlap = self.track_overlap and not starting and saved is not None and saved[3] is True and bound == current
            if self.startup_peer and not overlap:
                continue
            # The native watcher holds its original input mode and includes subdirectories.
            # Each admission still uses the saved library's current filters.
            key = (*identity, root, bound.folders, True)
            active[key] = (options, revision)
            if overlap:
                overlapping.add(key)
        self.overlapping = overlapping
        for identity in self.watch_models.keys() - catalog:
            del self.watch_models[identity]

        live = {emitter.watch for emitter in self.observer.emitters if emitter.is_alive()}
        for key in list(self.handlers):
            handler, watch = self.handlers[key]
            if key in active and watch in live:
                continue
            del self.handlers[key]
            if any(other == watch for _, other in self.handlers.values()):
                self.observer.remove_handler_for_watch(handler, watch)
            else:
                self.observer.unschedule(watch)
        for key in active.keys() - self.handlers.keys():
            handler = WatchHandler(key, self.record)
            try:
                watch = self.observer.schedule(handler, str(key[2]), recursive=key[4])
            except OSError:
                continue  # The periodic scanner handles unavailable roots.
            self.handlers[key] = handler, watch
        return active

    def process(self, con, active):
        from libraries import filesystem_candidate, scanning_paused

        now = time.monotonic()
        paused = scanning_paused(con)
        for checks in (self.checks, self.deferred):
            for entry in list(checks):
                current = active.get(entry[0])
                if current is None or current[1] != checks[entry].revision:
                    del checks[entry]
        with self.lock:
            if paused:
                self.changes.clear()
                self.pending.clear()
                self.checks.clear()
                return
            changes = []
            for entry, attempt in list(self.changes.items()):
                if entry[0] not in active or entry in self.deferred:
                    del self.changes[entry]
                elif attempt.due <= now:
                    del self.changes[entry]
                    changes.append((entry, attempt))
        for entry, attempt in changes:
            key, path = entry
            if ignored_path(path):
                continue
            try:
                available = check_changed_file(key[2], path)
            except (FileNotFoundError, NotADirectoryError, ValueError):
                continue
            except OSError as error:
                sharing_error = getattr(error, "winerror", None) in (32, 33)
                if isinstance(error, PermissionError) and not sharing_error:
                    continue
                if attempt.attempts + 1 < FILE_ACCESS_ATTEMPTS:
                    with self.lock:
                        self.changes.setdefault(entry, ChangeCheck(now + FILE_ACCESS_RETRY_SECONDS,
                                                                   attempt.attempts + 1))
                continue
            if available:
                with self.lock:
                    self.pending[entry] = max(self.pending.get(entry, 0), now + DEBOUNCE_SECONDS)

        with self.lock:
            ready = []
            for entry, due in list(self.pending.items()):
                if entry[0] not in active or entry in self.deferred:
                    del self.pending[entry]
                elif due <= now:
                    del self.pending[entry]
                    if entry not in self.checks:
                        ready.append(entry)
        for entry in ready:
            key, path = entry
            if ignored_path(path):
                continue
            try:
                modified = path.lstat().st_mtime_ns
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError as exc:
                logging.warning("Library file event for %s: %s", path, exc)
                continue
            self.checks[entry] = FileCheck(now + STABILITY_SECONDS, active[key][1], modified)

        running = None
        for entry, check in list(self.checks.items()):
            if check.due > now:
                continue
            del self.checks[entry]
            key, path = entry
            if ignored_path(path):
                continue
            options, revision = active[key]
            try:
                if check.modified_ns is not None:
                    if path.lstat().st_mtime_ns != check.modified_ns:
                        self.deferred[entry] = check
                        continue
                    if running is None:
                        running = active_paths(con)
                    originals, stems = running
                    if path_stem(str(path)) in stems:
                        # The full scanner can reconsider this path once the runner releases it.
                        self.deferred[entry] = check
                        continue
                    busy = any(original.startswith(str(path.parent)) for original in originals)
                    delay = BUSY_DIRECTORY_DELAY_SECONDS if busy else ADMISSION_DELAY_SECONDS
                    self.checks[entry] = FileCheck(now + delay, revision)
                    continue
                admission = (_registration_session, self.startup_peer) if key in self.overlapping else None
                delay = filesystem_candidate(con, self.data, self.wake, key[0], key[2], options, revision, path,
                                             watcher_admission=admission)
            except (FileNotFoundError, NotADirectoryError):
                continue
            except (OSError, ValueError) as exc:
                logging.warning("Library file event for %s: %s", path, exc)
                continue
            if delay:
                self.checks[entry] = FileCheck(time.monotonic() + delay, revision)


def start(db, data, wake, *, setup_delay=0):
    global _registration_at
    _registration_at = time.monotonic() + setup_delay
    try:
        from watchdog.observers import Observer
    except ImportError:
        logging.info("Install requirements-library-events.txt to enable native library filesystem events")
        return _registration_at

    emitter_class = None
    if sys.platform == "darwin" and Observer.__module__ == "watchdog.observers.fsevents":
        from watchdog.observers.fsevents import FSEventsEmitter

        class LibraryFSEventsEmitter(FSEventsEmitter):
            def _is_historic_created_event(self, event):
                # FSEvents reports each new hard-link name with the same inode.
                # The library watcher debounces and admits those names by path.
                if event.is_file and event.is_hardlink and not (
                        event.is_symlink or event.is_removed or event.is_renamed):
                    return False
                return super()._is_historic_created_event(event)

        emitter_class = LibraryFSEventsEmitter

    track_overlap = sys.platform in {"darwin", "linux"}

    def run(events):
        while True:
            try:
                with closing(db()) as con:
                    events.process(con, events.sync(con))
            except (OSError, sqlite3.Error):
                logging.exception("Library filesystem event processing failed")
            time.sleep(1)

    def launch(startup_peer=False):
        observer = Observer()
        if emitter_class is not None:
            observer._emitter_class = emitter_class
        observer.start()
        events = LibraryEvents(observer, data, wake, track_overlap=track_overlap, startup_peer=startup_peer)
        name = "library-startup-watcher" if startup_peer else "library-events"
        threading.Thread(target=run, args=(events,), name=name, daemon=True).start()

    launch()
    if track_overlap:
        launch(startup_peer=True)
    return _registration_at
