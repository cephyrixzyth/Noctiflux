"""Hear from Linux when files in folders and everything below them change (inotify)."""
import ctypes
import errno
import logging
import os
import select
import struct
import threading
import time
from typing import NamedTuple

MODIFY, MOVED_FROM, MOVED_TO, CREATE, DELETE_SELF = 0x2, 0x40, 0x80, 0x100, 0x400
UNMOUNT, OVERFLOW, IGNORED, FOLDER = 0x2000, 0x4000, 0x8000, 0x40000000
ONLY_FOLDERS, NO_LINKS = 0x1000000, 0x2000000
ASKED = MODIFY | MOVED_FROM | MOVED_TO | CREATE | DELETE_SELF | ONLY_FOLDERS | NO_LINKS
HEADER = struct.Struct("iIII")
PAIR_SECONDS = 1  # Both halves of a move arrive together. A first half alone left the folder.
log = logging.getLogger(__name__)
libc = ctypes.CDLL(None, use_errno=True)


class Event(NamedTuple):
    event_type: str  # created, modified or moved
    src_path: str
    dest_path: str = ""
    is_directory: bool = False


def failure(path=None):
    number = ctypes.get_errno()
    return OSError(number, os.strerror(number), path)


class Emitter(threading.Thread):
    """Watches one folder and hands its events to the handlers."""

    def __init__(self, root):
        super().__init__(name="folder-watch", daemon=True)
        self.watch, self.root, self.handlers = root, os.fsencode(root), []
        self.places, self.numbers, self.left = {}, {}, {}  # Watch number to folder, folder to number, move to its first half.
        self.stopped, self.full = threading.Event(), False
        self.queue = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if self.queue < 0:
            raise failure()
        try:
            self.add(self.root)
        except OSError:
            os.close(self.queue)
            raise

    def add(self, folder):
        number = libc.inotify_add_watch(self.queue, folder, ASKED)
        if number < 0:
            raise failure(os.fsdecode(folder))
        if (old := self.places.get(number)) is not None:
            self.numbers.pop(old, None)
        self.places[number], self.numbers[folder] = folder, number

    def descend(self, folder, tell=False):
        """Watch everything below a folder, and tell of the files that were there before the watch was."""
        waiting = [folder]
        while waiting and not self.stopped.is_set():
            folder = waiting.pop()
            try:
                if folder not in self.numbers:
                    self.add(folder)
                with os.scandir(folder) as entries:
                    for entry in entries:
                        if entry.is_dir(follow_symlinks=False):
                            waiting.append(entry.path)
                        elif tell:
                            self.tell(Event("created", os.fsdecode(entry.path)))
            except OSError as error:
                if error.errno == errno.ENOSPC:
                    if not self.full:
                        log.warning("Linux allows no more watched folders. The regular scan finds changes in the rest of %s. Raise fs.inotify.max_user_watches to hear of them at once", self.watch)
                    self.full = True
                    return
                # The folder is gone again or may not be read.

    def forget(self, folder):
        for place in [place for place in self.numbers if place == folder or place.startswith(folder + b"/")]:
            number = self.numbers.pop(place)
            del self.places[number]
            libc.inotify_rm_watch(self.queue, number)

    def rename(self, before, after):
        self.forget(after)
        for place in [place for place in self.numbers if place == before or place.startswith(before + b"/")]:
            number = self.numbers.pop(place)
            new = after + place[len(before):]
            self.places[number], self.numbers[new] = new, number

    def tell(self, event):
        for handler in tuple(self.handlers):
            try:
                handler.dispatch(event)
            except Exception:
                log.exception("A change in %s could not be handled", self.watch)

    def run(self):
        try:
            self.descend(self.root)
            waiting = select.poll()
            waiting.register(self.queue, select.POLLIN)
            while not self.stopped.is_set():
                if waiting.poll(500):
                    data, place = os.read(self.queue, 1 << 18), 0
                    while place < len(data):
                        number, mask, cookie, length = HEADER.unpack_from(data, place)
                        place += HEADER.size + length
                        if not self.handle(number, mask, cookie, data[place - length:place].rstrip(b"\0")):
                            return
                now = time.monotonic()
                for cookie, (path, folder, since) in list(self.left.items()):
                    if now - since > PAIR_SECONDS:
                        del self.left[cookie]
                        if folder:
                            self.forget(path)
        except OSError:
            log.exception("Watching %s stopped", self.watch)
        finally:
            os.close(self.queue)

    def handle(self, number, mask, cookie, name):
        """Work through one event. False when the watched folder itself is gone."""
        if mask & OVERFLOW:
            log.warning("Too many changes at once in %s. The regular scan finds the rest", self.watch)
            return True
        parent = self.places.get(number)
        if parent is None:
            return True
        if mask & (DELETE_SELF | UNMOUNT | IGNORED):
            if mask & IGNORED:
                self.numbers.pop(self.places.pop(number), None)
            return parent != self.root
        path, folder = os.path.join(parent, name), bool(mask & FOLDER)
        if mask & MOVED_FROM:
            self.left[cookie] = path, folder, time.monotonic()
        elif mask & MOVED_TO and cookie in self.left:
            before, _, _ = self.left.pop(cookie)
            if folder:
                self.rename(before, path)
            self.tell(Event("moved", os.fsdecode(before), os.fsdecode(path), folder))
        elif mask & (CREATE | MOVED_TO):
            self.tell(Event("created", os.fsdecode(path), "", folder))
            if folder:
                self.forget(path)
                # A whole folder that was moved here is left to the regular scan, as its files may be many.
                self.descend(path, tell=bool(mask & CREATE))
        elif mask & MODIFY:
            self.tell(Event("modified", os.fsdecode(path), "", folder))
        return True


class Observer:
    """The part of watchdog's observer that the library events use."""

    def __init__(self):
        self.watching = {}

    @property
    def emitters(self):
        return set(self.watching.values())

    def start(self):
        pass

    def schedule(self, handler, path, *, recursive=True):
        emitter = self.watching.get(path)
        if emitter is None or not emitter.is_alive():
            emitter = Emitter(path)
            emitter.handlers.append(handler)
            emitter.start()
            self.watching[path] = emitter
        else:
            emitter.handlers.append(handler)
        return path

    def remove_handler_for_watch(self, handler, watch):
        if watch in self.watching:
            self.watching[watch].handlers.remove(handler)

    def unschedule(self, watch):
        if emitter := self.watching.pop(watch, None):
            emitter.stopped.set()
