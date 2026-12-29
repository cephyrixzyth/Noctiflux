"""Keep the originals that a blueprint replaces or deletes until an admin's chosen number of days has passed.

Every kept entry has its own folder below ``.noctiflux-recycle`` in the library folder, holding the entry as
``content`` and a small ``item.json`` that says where it came from. Workers write the same layout, so the
server finds what they kept without a database row, and a restored database backup loses nothing.
"""
from contextlib import ExitStack, closing, contextmanager
import file_clone
import contextvars
import errno
import functools
import json
import logging
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shutil
import sqlite3
import stat
import threading
import time
import uuid

import library_inputs
import path_filters


FOLDER = path_filters.RECYCLE_FOLDER
CONTENT = "content"
RECORD = "item.json"
CONTEXT = "RecycleBin"
HEADER = "X-Recycle-Bin"  # A worker without it would delete what it should keep.
OPTION = "recycle_days"
MAX_DAYS = 3650
KEY = re.compile(r"[0-9a-f]{32}\Z")
SWEEP_SECONDS = 3600
# A record without its content is an entry another thread is just moving in, until it is this old.
ABANDONED_SECONDS = 3600

_policy = contextvars.ContextVar("recycle_bin", default=None)
changed = threading.Event()
log = logging.getLogger(__name__)


def days(value):
    if type(value) is not int or not 0 <= value <= MAX_DAYS:
        raise ValueError(f"Keep replaced and deleted originals for 0–{MAX_DAYS} days")
    return value


def context(options, path, job):
    """What a run needs to know to keep the originals of this library, or None when the bin is off."""
    kept = options.get(OPTION, 0)
    return {"root": path, "days": kept, "job": job} if kept else None


@contextmanager
def using(policy):
    token = _policy.set(policy or None)
    try:
        yield
    finally:
        _policy.reset(token)


@contextmanager
def for_job(con, key):
    """Apply the bin of the library a job came from to the file changes the server makes itself."""
    row = con.execute("""SELECT l.options,l.path FROM library_queue q JOIN libraries l ON l.id=q.library_id
                         WHERE q.job_id=?""", (key,)).fetchone()
    with using(context(json.loads(row[0]), row[1], key) if row else None):
        yield


def for_library(position):
    """Run a function of (connection, …) under the bin of the job whose key is its argument at ``position``."""
    def decorate(function):
        @functools.wraps(function)
        def run(*args, **kwargs):
            with for_job(args[0], args[position]):
                return function(*args, **kwargs)
        return run
    return decorate


def for_run(function):
    """Run a job under the bin named in its library context."""
    @functools.wraps(function)
    def run(*args, **kwargs):
        with using((kwargs.get("library_context") or {}).get(CONTEXT)):
            return function(*args, **kwargs)
    return run


def used_by(con, key):
    return con.execute("""SELECT 1 FROM library_queue q JOIN libraries l ON l.id=q.library_id
        WHERE q.job_id=? AND COALESCE(json_extract(l.options,'$.recycle_days'),0)>0""", (key,)).fetchone() is not None


def active():
    return _policy.get() is not None


def original_path(source):
    """The library path of the source described by enqueue provenance."""
    kind = PureWindowsPath if re.match(r"[A-Za-z]:|\\\\", str(source["root"])) else PurePosixPath
    return kind(source["root"], source["relative"])


@contextmanager
def _new_item(policy, logical, reason, size, directory):
    """Yield the open folder of a new entry whose record is already on disk."""
    from native_files import source_folder_mapping

    root, prefix = source_folder_mapping(policy["root"])
    key = uuid.uuid4().hex
    record = dict(id=key, path=str(logical), reason=reason, job=policy.get("job"), days=policy["days"],
                  removed=time.time(), bytes=size, folder=directory)
    with library_inputs.parent_directory(root, prefix) as library, ExitStack() as stack:
        folder = library_inputs.open_child(library, FOLDER, stack, create=True)
        hide(folder)
        try:
            item = library_inputs.open_child(folder, key, stack, create=True)
            write_record(item, record)
            sync(folder)
            yield item
        except BaseException:
            discard_record(folder, key)
            raise
        sync(item)


def hide(folder):
    """Media servers that look into hidden folders skip one with this file in it."""
    try:
        if isinstance(folder, Path):
            open(library_inputs.child_path(folder, ".ignore"), "x").close()
        else:
            os.close(os.open(".ignore", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=folder))
    except FileExistsError:
        pass


def sync(folder):
    if not isinstance(folder, Path):
        os.fsync(folder)


def write_record(item, record):
    if isinstance(item, Path):
        writer = open(library_inputs.child_path(item, RECORD), "x", encoding="utf-8")
    else:
        writer = os.fdopen(os.open(RECORD, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644,
                                   dir_fd=item), "w", encoding="utf-8")
    with writer:
        json.dump(record, writer)
        writer.flush()
        os.fsync(writer.fileno())


def discard_record(folder, key):
    """Drop an entry that never received its content. One that did is left for the bin's list."""
    try:
        with ExitStack() as stack:
            item = library_inputs.open_child(folder, key, stack)
            if set(library_inputs.list_directory(item)) - {RECORD}:
                return
            if isinstance(item, Path):
                os.unlink(library_inputs.child_path(item, RECORD))
            else:
                os.unlink(RECORD, dir_fd=item)
        if isinstance(folder, Path):
            os.rmdir(library_inputs.child_path(folder, key))
        else:
            os.rmdir(key, dir_fd=folder)
    except OSError:
        pass


def discard(parent, name, logical, reason):
    """Remove a verified file from ``parent``, keeping it when the running job's library has a bin.

    Nothing is removed when it cannot be kept: the caller sees the error and still has its file.
    """
    policy = _policy.get()
    if policy is None:
        os.unlink(name, dir_fd=parent)
        return
    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode):
        os.unlink(name, dir_fd=parent)  # A link: the file it names is not touched.
        return
    with _new_item(policy, logical, reason, info.st_size, False) as item:
        try:
            os.rename(name, CONTENT, src_dir_fd=parent, dst_dir_fd=item)
        except OSError as error:
            if error.errno != errno.EXDEV:
                raise
            copy_across(parent, name, item, info)
            os.unlink(name, dir_fd=parent)


def copy_across(parent, name, item, info):
    """Keep a file from another filesystem than the library's."""
    from native_files import checked_file

    try:
        with checked_file(parent, name) as source, os.fdopen(os.open(
                CONTENT, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=item), "wb") as kept:
            file_clone.copy(source, kept)
            kept.flush()
            after = os.fstat(source.fileno())
            if (kept.tell(), after.st_size, after.st_mtime_ns) != (info.st_size, info.st_size, info.st_mtime_ns):
                raise ValueError("The original changed while it was moved to the recycle bin")
            os.fchmod(kept.fileno(), stat.S_IMODE(info.st_mode) & 0o777)
            os.utime(kept.fileno(), ns=(info.st_atime_ns, info.st_mtime_ns))
            os.fsync(kept.fileno())
    except BaseException:
        try:
            os.unlink(CONTENT, dir_fd=item)
        except FileNotFoundError:
            pass
        raise


def discard_open(handle, logical, reason):
    """The same for a verified Windows file that is open with delete access."""
    from windows_files import remove_open_file, rename_open_file

    policy = _policy.get()
    if policy is None:
        remove_open_file(handle.fileno())
        return
    with _new_item(policy, logical, reason, os.fstat(handle.fileno()).st_size, False) as item:
        rename_open_file(handle.fileno(), library_inputs.child_path(item, CONTENT))


def keep_folder(parent, name, logical, reason, *, handle=None):
    """Move a verified folder into the bin. Returns whether there is a bin to move it to."""
    policy = _policy.get()
    if policy is None:
        return False
    if isinstance(parent, Path):
        size = folder_size(library_inputs.child_path(parent, name))
    else:
        with ExitStack() as stack:
            size = folder_size(library_inputs.open_child(parent, name, stack))
    with _new_item(policy, logical, reason, size, True) as item:
        try:
            if handle is not None:
                from windows_files import rename_handle

                rename_handle(handle, library_inputs.child_path(item, CONTENT))
            elif isinstance(parent, Path):
                from windows_files import mutable_directory, rename_handle

                with mutable_directory(library_inputs.child_path(parent, name)) as opened:
                    rename_handle(opened, library_inputs.child_path(item, CONTENT))
            else:
                os.rename(name, CONTENT, src_dir_fd=parent, dst_dir_fd=item)
        except OSError as error:
            if error.errno == errno.EXDEV:
                raise ValueError("This folder is on another disk than its library, so the recycle bin "
                                 "cannot keep it. It was not deleted") from error
            raise
    return True


def folder_size(folder):
    total = 0
    walk = os.walk(folder) if isinstance(folder, Path) else os.fwalk(dir_fd=folder)
    for entry in walk:
        for name in entry[2]:
            try:
                info = (os.lstat(Path(entry[0], name)) if isinstance(folder, Path)
                        else os.stat(name, dir_fd=entry[3], follow_symlinks=False))
            except FileNotFoundError:
                continue
            total += info.st_size
    return total


# The server's side: listing, restoring and emptying.

def libraries_with_bins(con):
    for id_, name, path, raw in con.execute("SELECT id,name,path,options FROM libraries ORDER BY name").fetchall():
        yield dict(id=id_, name=name, path=path, options=json.loads(raw))


def bin_folder(library):
    folder = Path(library["path"], FOLDER)
    return None if folder.is_symlink() or not folder.is_dir() else folder


def read_item(folder, key):
    with library_inputs.parent_directory(folder / key) as item:
        with library_inputs.open_file(item, RECORD) as source:
            record = json.loads(source.read(65536))
        content = library_inputs.stat_child(item, CONTENT)
    if (not isinstance(record, dict) or record.get("id") != key or not isinstance(record.get("path"), str)
            or type(record.get("removed")) not in (int, float) or type(record.get("bytes")) is not int
            or type(record.get("days")) is not int
            or bool(record.get("folder")) != stat.S_ISDIR(content.st_mode)
            or not (stat.S_ISDIR(content.st_mode) or stat.S_ISREG(content.st_mode))):
        raise ValueError("Unrecognized recycle bin entry")
    return record


def items(library):
    folder = bin_folder(library)
    if folder is None:
        return []
    result = []
    for entry in sorted(os.listdir(folder)):
        if not KEY.fullmatch(entry):
            continue
        try:
            record = read_item(folder, entry)
        except (OSError, ValueError, TypeError):
            continue
        # A bin that was turned off keeps each entry for as long as it was promised.
        kept = library["options"].get(OPTION, 0) or record["days"]
        result.append(dict(id=entry, library=library["id"], libraryName=library["name"], path=record["path"],
                           reason=record.get("reason") or "", job=record.get("job"), removed=record["removed"],
                           expires=record["removed"] + kept * 86400, bytes=record["bytes"],
                           folder=bool(record.get("folder"))))
    return result


def details(con):
    entries, unavailable, settings = [], [], []
    for library in libraries_with_bins(con):
        settings.append(dict(id=library["id"], name=library["name"], days=library["options"].get(OPTION, 0)))
        try:
            entries.extend(items(library))
        except OSError:
            unavailable.append(library["name"])
    entries.sort(key=lambda row: (row["removed"], row["id"]), reverse=True)
    return dict(items=entries, bytes=sum(row["bytes"] for row in entries), libraries=settings,
                unavailable=unavailable)


def find(con, library_id, key):
    if type(library_id) is not int or not isinstance(key, str) or not KEY.fullmatch(key):
        raise ValueError("Choose an entry from the recycle bin")
    for library in libraries_with_bins(con):
        if library["id"] == library_id and (folder := bin_folder(library)) is not None:
            try:
                return library, folder, read_item(folder, key)
            except (OSError, ValueError) as error:
                raise ValueError("That entry is no longer in the recycle bin") from error
    raise ValueError("That entry is no longer in the recycle bin")


def erase(con, library_id, key):
    _, folder, record = find(con, library_id, key)
    remove_item(folder, key)
    return record


def remove_item(folder, key):
    """Delete an entry for good. Its record goes last, so an interrupted deletion can be repeated."""
    item = folder / key
    content = item / CONTENT
    if content.is_dir() and not content.is_symlink():
        shutil.rmtree(content)
    else:
        content.unlink(missing_ok=True)
    (item / RECORD).unlink(missing_ok=True)
    item.rmdir()


def restore(con, library_id, key):
    """Put an entry back. A file that now has its name takes its place in the bin."""
    from native_files import rename_exclusive

    library, folder, record = find(con, library_id, key)
    root, target = Path(library["path"]), Path(record["path"])
    if ".." in target.parts or not target.is_relative_to(root) or target == root:
        raise ValueError(f"This came from outside the library folder: {target}. "
                         f"Copy it from {folder / key / CONTENT} instead")
    relative = target.relative_to(root)
    policy = dict(root=library["path"], days=library["options"].get(OPTION, 0) or record["days"], job=None)
    with ExitStack() as stack:
        parent = stack.enter_context(library_inputs.parent_directory(root))
        for part in relative.parts[:-1]:
            parent = library_inputs.open_child(parent, part, stack, create=True)
        item = stack.enter_context(library_inputs.parent_directory(folder / key))
        try:
            current = library_inputs.stat_child(parent, target.name)
        except FileNotFoundError:
            current = None
        if current is not None:
            if record.get("folder") or not stat.S_ISREG(current.st_mode):
                raise ValueError(f"{target} exists again. Move it away first")
            with using(policy):
                if isinstance(parent, Path):
                    with library_inputs.open_file(parent, target.name, delete=True) as opened:
                        discard_open(opened, target, "Exchanged for a restored original")
                else:
                    discard(parent, target.name, target, "Exchanged for a restored original")
        if isinstance(item, Path):
            os.rename(library_inputs.child_path(item, CONTENT), library_inputs.child_path(parent, target.name))
        else:
            rename_exclusive(item, CONTENT, parent, target.name)
        sync(parent)
        if not record.get("folder"):
            remember_restored(con, library, target, library_inputs.stat_child(parent, target.name))
    remove_item(folder, key)
    return record, current is not None


def undo(con, data, job):
    """Put back everything that one job replaced or deleted, and take its result away.

    Answers the restored paths, the result that is in the bin now, and a result that was left where it is.
    """
    from libraries import delivered_location

    if not isinstance(job, str) or not KEY.fullmatch(job):
        raise ValueError("Choose the job to undo")
    state = con.execute("SELECT status FROM jobs WHERE id=?", (job,)).fetchone()
    if state and state[0] in ("Queued", "Running", "Stopping"):
        raise ValueError("This job is not finished. Cancel it first")
    entries = [(row, library) for library in libraries_with_bins(con) if bin_folder(library) is not None for row in items(library) if row["job"] == job]
    if not entries:
        raise ValueError("Nothing of this job is in the recycle bin any more")
    entries.sort(key=lambda entry: entry[0]["removed"], reverse=True)  # The first original of a path comes last and stays.
    originals = {row["path"] for row, _ in entries}
    known = con.execute("SELECT path FROM library_output_paths WHERE job=?", (job,)).fetchone()
    generation = con.execute("SELECT generation FROM library_delivery WHERE job_id=?", (job,)).fetchone()
    output = known[0] if known else delivered_location(data, job, generation[0]) if generation else None
    removed = left = None
    if output and output not in originals and os.path.lexists(output):
        if any(discard_result(library, Path(output)) for library in {library["id"]: library for _, library in entries}.values()):
            removed = output
        else:
            left = output
    for row, library in entries:
        restore(con, library["id"], row["id"])
    return sorted(originals), removed, left


def discard_result(library, target):
    """Move the result of a job to the bin. A result outside the library folder is left where it is."""
    root = Path(library["path"])
    if ".." in target.parts or not target.is_relative_to(root) or target == root:
        return False
    relative = target.relative_to(root)
    try:
        with ExitStack() as stack, using(dict(root=library["path"], days=library["options"].get(OPTION, 0) or 30, job=None)):
            parent = stack.enter_context(library_inputs.parent_directory(root))
            for part in relative.parts[:-1]:
                parent = library_inputs.open_child(parent, part, stack)
            if not stat.S_ISREG(library_inputs.stat_child(parent, target.name).st_mode):
                return False
            if isinstance(parent, Path):
                with library_inputs.open_file(parent, target.name, delete=True) as opened:
                    discard_open(opened, target, "Result of an undone job")
            else:
                discard(parent, target.name, target, "Result of an undone job")
    except FileNotFoundError:
        return False
    return True


def remember_restored(con, library, target, info):
    """Mark the restored file as seen. Without this the next scan would process it again."""
    from libraries import tracking_path
    from native_files import signature

    path = tracking_path(library["path"], target)
    with con:
        con.execute("""INSERT INTO library_files(library_id,relative_path,signature,job_id) VALUES(?,?,?,'')
            ON CONFLICT(library_id,relative_path) DO UPDATE SET signature=excluded.signature""",
                    (library["id"], path, signature(info)))
        if library["options"].get("downloads_directory"):
            # These libraries take a finished name again, unless it has no finished job.
            con.execute("UPDATE library_files SET job_id='' WHERE library_id=? AND relative_path=?",
                        (library["id"], path))


def empty(con, library_id=None):
    count = 0
    for library in libraries_with_bins(con):
        if library_id is None or library["id"] == library_id:
            for entry in items(library):
                remove_item(bin_folder(library), entry["id"])
                count += 1
    return count


def sweep(con, now=None):
    """Delete what has been kept long enough, and leftovers of interrupted moves."""
    now = time.time() if now is None else now
    removed = 0
    for library in libraries_with_bins(con):
        try:
            for entry in items(library):
                if entry["expires"] <= now:
                    remove_item(bin_folder(library), entry["id"])
                    removed += 1
            clear_abandoned(bin_folder(library), now)
        except OSError as error:
            log.warning("Could not clean the recycle bin of %s: %s", library["name"], error)
    return removed


def clear_abandoned(folder, now):
    if folder is None:
        return
    for name in os.listdir(folder):
        item = folder / name
        if (KEY.fullmatch(name) and not item.is_symlink() and item.is_dir() and not os.path.lexists(item / CONTENT)
                and now - item.stat().st_mtime > ABANDONED_SECONDS):
            (item / RECORD).unlink(missing_ok=True)
            item.rmdir()


def start(database):
    def work():
        while True:
            changed.clear()
            try:
                with closing(database()) as con:
                    sweep(con)
            except (OSError, sqlite3.Error, ValueError) as error:
                log.warning("The recycle bin could not be cleaned: %s", error)
            changed.wait(SWEEP_SECONDS)

    threading.Thread(target=work, name="recycle-bin", daemon=True).start()
