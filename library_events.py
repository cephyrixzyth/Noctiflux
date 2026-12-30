"""Deliver native filesystem notifications to the library scanner."""

import json
import logging
import os
import sqlite3
import stat
import sys
import threading
import time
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
_ignored = {}
_ignored_lock = threading.Lock()


class WatchModel(NamedTuple):
    root: Path | None
    folders: bool


def watch_model(options, path):
    root = Path(path) if not options.get("disable_filesystem_events", False) else None
    return WatchModel(root, options.get("input_type") == "folder")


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
        _, _, root, folders = self.key
        event_type = event.event_type
        if folders:
            # A folder is complete once it has been renamed into place.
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
    def __init__(self, observer, data, wake):
        self.observer = observer
        self.data = data
        self.wake = wake
        self.handlers = {}
        self.changes = {}
        self.pending = {}
        self.checks = {}
        self.lock = threading.Lock()

    def record(self, key, path, *, changed=False):
        if not ignored_path(path):
            with self.lock:
                now = time.monotonic()
                if changed:
                    self.changes[key, path] = ChangeCheck(now + CHANGE_DELAY_SECONDS)
                else:
                    self.pending[key, path] = now + DEBOUNCE_SECONDS

    def sync(self, con):
        """Watch the folders that the enabled libraries use now."""
        active = {}
        for library, path, raw, revision in con.execute(
                "SELECT id,path,options,revision FROM libraries WHERE enabled=1"):
            options = json.loads(raw)
            root, folders = watch_model(options, path)
            if root is None or not root.is_dir() or root.is_symlink():
                continue
            active[library, options.get("library_uid"), root, folders] = options, revision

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
                watch = self.observer.schedule(handler, str(key[2]), recursive=True)
            except OSError:
                continue  # The periodic scanner handles unavailable roots.
            self.handlers[key] = handler, watch
        return active

    def process(self, con, active):
        from libraries import filesystem_candidate, scanning_paused

        now = time.monotonic()
        paused = scanning_paused(con)
        for entry in list(self.checks):
            current = active.get(entry[0])
            if current is None or current[1] != self.checks[entry].revision:
                del self.checks[entry]
        with self.lock:
            if paused:
                self.changes.clear()
                self.pending.clear()
                self.checks.clear()
                return
            changes = []
            for entry, attempt in list(self.changes.items()):
                if entry[0] not in active:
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
                if entry[0] not in active:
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
                    modified = path.lstat().st_mtime_ns
                    if modified != check.modified_ns:
                        self.checks[entry] = FileCheck(now + STABILITY_SECONDS, revision, modified)
                        continue
                    if running is None:
                        running = active_paths(con)
                    originals, stems = running
                    if path_stem(str(path)) in stems:
                        # A job is using this path. Look again once it may have finished.
                        self.checks[entry] = FileCheck(now + BUSY_DIRECTORY_DELAY_SECONDS, revision, check.modified_ns)
                        continue
                    busy = any(original.startswith(str(path.parent)) for original in originals)
                    delay = BUSY_DIRECTORY_DELAY_SECONDS if busy else ADMISSION_DELAY_SECONDS
                    self.checks[entry] = FileCheck(now + delay, revision)
                    continue
                delay = filesystem_candidate(con, self.data, self.wake, key[0], key[2], options, revision, path)
            except (FileNotFoundError, NotADirectoryError):
                continue
            except (OSError, ValueError) as exc:
                logging.warning("Library file event for %s: %s", path, exc)
                continue
            if delay:
                self.checks[entry] = FileCheck(time.monotonic() + delay, revision)


def observer_class():
    if sys.platform == "linux":
        from folder_watch import Observer
    else:
        from watchdog.observers import Observer
    return Observer


def start(db, data, wake):
    try:
        Observer = observer_class()
    except ImportError:
        logging.info("Install requirements-library-events.txt to enable native library filesystem events")
        return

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

    def run(events):
        while True:
            try:
                with closing(db()) as con:
                    events.process(con, events.sync(con))
            except (OSError, sqlite3.Error):
                logging.exception("Library filesystem event processing failed")
            time.sleep(1)

    observer = Observer()
    if emitter_class is not None:
        observer._emitter_class = emitter_class
    observer.start()
    events = LibraryEvents(observer, data, wake)
    threading.Thread(target=run, args=(events,), name="library-events", daemon=True).start()
