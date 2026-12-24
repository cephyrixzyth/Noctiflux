"""File operations that scripts ask the server to carry out.

A webhook script may only touch paths inside an enabled watched library, and never the data folder.
A blueprint script may only touch its job's working folder and the enabled watched libraries,
as the worker that runs the job sees them.
"""

import base64
from contextlib import closing
from fnmatch import fnmatchcase
import os
from pathlib import Path
import shutil
import stat
import time
import uuid


LIMIT = 8 * 1024 * 1024
LIST_LIMIT = 10000
OPERATIONS = ("read_text", "write_text", "read_bytes", "write_bytes", "exists", "info", "list",
              "copy", "move", "remove", "make_folder")


OUTSIDE = "Expected a path inside a folder that is open to this script"


def library_roots(db):
    with closing(db()) as con:
        rows = con.execute("SELECT path FROM libraries WHERE enabled=1 ORDER BY id").fetchall()
    return [Path(os.path.realpath(row[0])) for row in rows if row[0] and Path(row[0]).is_absolute()]


def requested(value):
    if not isinstance(value, str) or not value or len(value) > 8192 or "\x00" in value:
        raise ValueError("Expected a path")
    path = Path(value)
    if ".." in path.parts:
        raise ValueError("A path cannot contain '..'")
    return path


def locate(roots, data, value, *, changing=False, entry=False):
    """Answer the real location of a path a script named, or refuse it.

    With ``entry`` a link named last is answered itself instead of what it points to, so moving or
    removing the link leaves the file behind it alone."""
    path = requested(value)
    if not roots:
        raise ValueError("No folder is open to this script")
    if not path.is_absolute():
        path = roots[0] / path
    # Links are followed before the check, so a link that leaves the library is refused.
    real = Path(os.path.realpath(path))
    if entry and path.is_symlink():
        real = Path(os.path.realpath(path.parent)) / path.name
    inside = [root for root in roots if real == root or real.is_relative_to(root)]
    if not inside or (data is not None and (real == data or real.is_relative_to(data))):
        raise ValueError(OUTSIDE)
    target = Path(os.path.realpath(path))
    if changing and any(place is not None and (place.is_relative_to(real) or place.is_relative_to(target))
                        for place in (data, *roots)):
        raise ValueError("Cannot change a folder that is open to scripts itself")
    return real


def check_time(deadline):
    if deadline is not None and time.monotonic() >= deadline:
        raise ValueError("The file operation ran out of time")


def details(path):
    try:
        found = path.stat()
    except OSError:
        return None
    return {"path": str(path), "name": path.name, "size": 0 if stat.S_ISDIR(found.st_mode) else found.st_size,
            "modified": found.st_mtime, "is_folder": stat.S_ISDIR(found.st_mode)}


def read(path):
    try:
        if path.stat().st_size > LIMIT:
            raise ValueError("The file is larger than 8 MiB")
        return path.read_bytes()
    except IsADirectoryError:
        raise ValueError(f"Expected a file: {path}") from None
    except FileNotFoundError:
        raise ValueError(f"File not found: {path}") from None


def write(path, content):
    if len(content) > LIMIT:
        raise ValueError("The content is larger than 8 MiB")
    if path.is_dir():
        raise ValueError(f"Expected a file: {path}")
    if not path.parent.is_dir():
        raise ValueError(f"Folder not found: {path.parent}")
    # Write beside the target and swap it in, so a reader never sees half a file.
    partial = path.with_name(".noctiflux-" + uuid.uuid4().hex)
    try:
        partial.write_bytes(content)
        os.replace(partial, path)
    finally:
        partial.unlink(missing_ok=True)


def listing(path, recursive, pattern, data, deadline):
    if not isinstance(pattern, str) or not pattern or len(pattern) > 1024 or "/" in pattern or "\x00" in pattern:
        raise ValueError("Expected a name pattern such as *.mkv")
    if not path.is_dir():
        raise ValueError(f"Folder not found: {path}")
    found = []
    pending = [path]
    while pending:
        check_time(deadline)
        folder = pending.pop()
        try:
            entries = sorted(os.scandir(folder), key=lambda entry: entry.name)
        except OSError:
            continue
        for entry in entries:
            location = Path(entry.path)
            # Links are listed by name but never followed out of the folder being listed.
            is_folder = entry.is_dir(follow_symlinks=False)
            if location == data:
                continue
            if fnmatchcase(entry.name, pattern):
                item = details(location)
                if item:
                    found.append(item)
                    if len(found) > LIST_LIMIT:
                        raise ValueError("The folder holds more than 10,000 matching entries")
            if recursive and is_folder:
                pending.append(location)
    return sorted(found, key=lambda item: item["path"])


def remove(path, recursive):
    if not path.exists() and not path.is_symlink():
        return False
    if path.is_dir() and not path.is_symlink():
        if recursive:
            shutil.rmtree(path)
        else:
            try:
                path.rmdir()
            except OSError:
                raise ValueError(f"The folder is not empty: {path}") from None
    else:
        path.unlink()
    return True


def transfer(operation, source, target, overwrite):
    linked = source.is_symlink()
    if not linked and not source.exists():
        raise ValueError(f"Not found: {source}")
    if target.exists() and not overwrite:
        raise ValueError(f"Already exists: {target}")
    if not target.parent.is_dir():
        raise ValueError(f"Folder not found: {target.parent}")
    if source.is_dir() and not linked:
        if target == source or target.is_relative_to(source):
            raise ValueError("Cannot place a folder inside itself")
        if target.exists():
            raise ValueError(f"Already exists: {target}")
        if operation == "copy":
            shutil.copytree(source, target, symlinks=True)
        else:
            shutil.move(source, target)
    elif operation == "copy":
        partial = target.with_name(".noctiflux-" + uuid.uuid4().hex)
        try:
            shutil.copy2(source, partial)
            os.replace(partial, target)
        finally:
            partial.unlink(missing_ok=True)
    elif target.is_dir():
        raise ValueError(f"Expected a file: {target}")
    else:
        try:
            os.replace(source, target)
        except OSError:
            shutil.move(source, target)


def on_this_worker(folders):
    """Turn library folders as the server names them into the folders this worker sees."""
    import native_files

    try:
        rules = sorted(native_files.mappings().items(), key=lambda rule: len(str(rule[0])), reverse=True)
    except ValueError:
        rules = []
    found = []
    for folder in folders if isinstance(folders, list) else []:
        if not isinstance(folder, str):
            continue
        for source, target in rules:
            if Path(folder) == Path(source) or Path(folder).is_relative_to(source):
                folder = str(Path(target) / Path(folder).relative_to(source))
                break
        found.append(folder)
    return found


def job_roots(*folders):
    """The folders a blueprint script may use: its job's working folder first, then the libraries."""
    roots = []
    for folder in folders:
        if isinstance(folder, str) and folder and Path(folder).is_absolute():
            root = Path(os.path.realpath(folder))
            # A whole drive is never opened, whatever a job reports as its folder.
            if root.parent != root and root not in roots:
                roots.append(root)
    return roots


def run(db, data, payload, *, deadline=None, roots=None):
    """Carry out one request from the `files` object a script sees."""
    operation = payload.get("operation")
    if operation not in OPERATIONS:
        raise ValueError("Unknown file operation")
    check_time(deadline)
    if roots is None:
        roots = library_roots(db)
    data = None if data is None else Path(os.path.realpath(data))
    # Reading a library folder itself is allowed. Replacing or removing one is not.
    path = locate(roots, data, payload.get("path"), changing=operation in ("move", "remove", "write_text", "write_bytes"),
                  entry=operation in ("move", "remove"))
    try:
        if operation == "exists":
            return path.exists()
        if operation == "info":
            return details(path)
        if operation == "read_text":
            return read(path).decode("utf-8-sig", errors="replace")
        if operation == "read_bytes":
            return base64.b64encode(read(path)).decode("ascii")
        if operation == "write_text":
            text = payload.get("text")
            if not isinstance(text, str):
                raise ValueError("Expected text to write")
            return write(path, text.encode("utf-8"))
        if operation == "write_bytes":
            try:
                content = base64.b64decode(payload.get("bytes"), validate=True)
            except (TypeError, ValueError):
                raise ValueError("Expected bytes to write") from None
            return write(path, content)
        if operation == "list":
            return listing(path, payload.get("recursive") is True, payload.get("pattern", "*"), data, deadline)
        if operation == "make_folder":
            path.mkdir(parents=True, exist_ok=True)
            return None
        if operation == "remove":
            return remove(path, payload.get("recursive") is True)
        target = locate(roots, data, payload.get("to"), changing=True)
        return transfer(operation, path, target, payload.get("overwrite") is True)
    except OSError as error:
        raise ValueError(f"The file operation failed: {error.strerror or 'system error'}") from None
