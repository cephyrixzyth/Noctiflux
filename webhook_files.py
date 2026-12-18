"""Watched-library metadata and directory enumeration for webhook JavaScript."""

from collections import deque
from contextlib import ExitStack, closing
from dataclasses import dataclass
import errno
from functools import partial
import os
from pathlib import Path
import stat

import library_inputs
import native_files


MISSING_DIRECTORY = (errno.ENOENT, errno.ENOTDIR, errno.ELOOP)
ACCESS_ERROR = (errno.EACCES, errno.EPERM, errno.EBADF)
MAX_INT = 2**31-1
READ_ONLY, HIDDEN, DIRECTORY, NORMAL = 1, 2, 16, 128


@dataclass(frozen=True)
class Enumeration:
    depth: int
    skip: int = 0
    ignore_inaccessible: bool = False
    win32: bool = True
    ignore_case: bool | None = None
    special: bool = False


def enumeration(option):
    if type(option) is int and option in (0, 1):
        return Enumeration(MAX_INT if option == 1 else 0)
    if not isinstance(option, dict):
        raise ValueError("Expected search option 0, 1, or EnumerationOptions")
    recurse = option.get("RecurseSubdirectories")
    ignore = option.get("IgnoreInaccessible")
    special = option.get("ReturnSpecialDirectories")
    depth = option.get("MaxRecursionDepth")
    attributes = option.get("AttributesToSkip")
    match_type = option.get("MatchType")
    casing = option.get("MatchCasing")
    if (any(type(flag) is not bool for flag in (recurse, ignore, special))
            or type(depth) is not int or not 0 <= depth <= MAX_INT
            or type(attributes) is not int or not -MAX_INT-1 <= attributes <= MAX_INT
            or type(match_type) is not int or match_type not in (0, 1)
            or type(casing) is not int or casing not in (0, 1, 2)):
        raise ValueError("Invalid EnumerationOptions")
    # Unix enumeration filters on these flags. Reparse points are excluded by the path scope.
    return Enumeration(depth if recurse else 0, attributes & (READ_ONLY | HIDDEN | DIRECTORY), ignore, match_type == 1,
                       None if casing == 0 else casing == 2, special)


def requested_path(value):
    if not isinstance(value, str) or not value or len(value) > 8192 or "\x00" in value:
        raise ValueError("Expected a filename")
    path = Path(value)
    if ".." in path.parts:
        raise ValueError("Invalid source path")
    if os.name == "nt":
        from windows_files import reserved_name

        if (path.anchor and not path.is_absolute() or path.drive.startswith(("\\\\?\\", "\\\\.\\"))
                or any(reserved_name(part) for part in path.parts[bool(path.anchor):])):
            raise ValueError("Invalid Windows filesystem path")
    return path


def watched_paths(db, data, requested):
    with closing(db()) as con:
        roots = [Path(row[0]) for row in con.execute("SELECT path FROM libraries WHERE enabled=1 ORDER BY id")]
    for root in roots:
        candidate = requested if requested.is_absolute() else root/requested
        if root.is_absolute() and candidate.is_relative_to(root) and not candidate.is_relative_to(data):
            yield root, root / candidate.relative_to(root)


def attributes_for(name, info):
    if os.name == "nt":
        return info.st_file_attributes
    directory = stat.S_ISDIR(info.st_mode)
    mode = info.st_mode
    user_readonly = (mode & 0o600) == 0o400
    group_readonly = (mode & 0o060) == 0o040
    other_readonly = (mode & 0o006) == 0o004
    if info.st_uid == os.geteuid() or user_readonly == group_readonly == other_readonly:
        readonly = user_readonly
    elif group_readonly == user_readonly or info.st_gid in (os.getegid(), *os.getgroups()):
        readonly = group_readonly
    else:
        readonly = other_readonly
    hidden = name.startswith(".") or bool(getattr(info, "st_flags", 0) & getattr(stat, "UF_HIDDEN", 0))
    return ((DIRECTORY if directory else 0) | (READ_ONLY if readonly else 0) | (HIDDEN if hidden else 0)) or NORMAL


def metadata(path, info=None, directory=False, attributes=None, *, birth_target=None):
    _, dot, suffix = path.name.rpartition(".")
    result = dict(Exists=False, Name=path.name or (path.anchor if directory else ""),
                  FullName=str(path), Extension=dot+suffix if dot else "",
                  DirectoryName=str(path.parent) if path.parent != path else None,
                  LinkTarget=None, UnixFileMode=-1, Attributes=-1)
    if info is None:
        return result
    actual_directory = stat.S_ISDIR(info.st_mode)
    permissions = stat.S_IMODE(info.st_mode) if os.name != "nt" else -1
    if attributes is None:
        attributes = attributes_for(path.name, info)
    created = native_files.creation_ns(info, birth_target)
    if created is None:
        created = info.st_mtime_ns
    result.update(Exists=actual_directory == directory, UnixFileMode=permissions, Attributes=attributes,
                  IsReadOnly=bool(attributes & READ_ONLY), CreationTime=created//1_000_000,
                  LastWriteTime=info.st_mtime_ns//1_000_000, LastAccessTime=info.st_atime_ns//1_000_000)
    if not actual_directory and not directory:
        result["Length"] = info.st_size
    return result


def info(db, data, directory, payload):
    filename = payload.get("filename")
    requested = requested_path(filename)
    path, result = requested, None
    for root, candidate in watched_paths(db, data.resolve(), requested):
        if path == requested:
            path = candidate
        relative = candidate.relative_to(root)
        try:
            with library_inputs.parent_directory(root, relative.parts[:-1]) as parent:
                if relative.parts:
                    found = library_inputs.stat_child(parent, relative.name)
                    birth_target = (parent, relative.name) if isinstance(parent, int) else None
                else:
                    found = library_inputs.directory_stat(parent)
                    birth_target = parent
                if stat.S_ISREG(found.st_mode) or stat.S_ISDIR(found.st_mode):
                    result = metadata(candidate, found, directory, birth_target=birth_target)
                    break
        except OSError:
            continue
    if result is None:
        result = metadata(path, directory=directory)
    if directory and filename.endswith("/") and not result["FullName"].endswith("/"):
        result["FullName"] += "/"
    return result


def special_directories(directory_fd, path, root_fd, root, matches):
    for name, target in ((".", path), ("..", path.parent)):
        if not target.is_relative_to(root) or not matches(name):
            continue
        if name == ".":
            info = os.fstat(directory_fd)
            item = metadata(target, info, True, attributes_for(name, info), birth_target=directory_fd)
        else:
            with ExitStack() as scope:
                parent = native_files.descend(root_fd, target.relative_to(root).parts, scope)[-1]
                info = os.fstat(parent)
                item = metadata(target, info, True, attributes_for(name, info), birth_target=parent)
        item.update(Name=name, FullName=f"{path}/{name}", Extension=".",
                    DirectoryName=str(path), LookupPath=str(target))
        yield item


def walk(base_fd, base, root_fd, root, data, kind, matches, options):
    pending = deque([()])
    results, visited, size = [], 0, 0

    def append(entry):
        nonlocal size
        size += len(entry["FullName"]) + len(entry["Name"]) + 320
        if len(results) == 4096 or size > 1024*1024:
            raise ValueError("Directory search result exceeds the webhook limit")
        results.append(entry)

    while pending:
        relative = pending.popleft()
        try:
            with ExitStack() as scope:
                directory_fd = native_files.descend(base_fd, relative, scope)[-1]
                folder = base.joinpath(*relative)
                if options.special and kind != "file":
                    for item in special_directories(directory_fd, folder, root_fd, root, matches):
                        append(item)
                for entry in scope.enter_context(os.scandir(directory_fd)):
                    visited += 1
                    if visited > 100_000:
                        raise ValueError("Directory search exceeds 100,000 entries")
                    path = folder/entry.name
                    if path.is_relative_to(data):
                        continue
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError as error:
                        if error.errno in MISSING_DIRECTORY or (options.ignore_inaccessible and error.errno in ACCESS_ERROR):
                            continue
                        raise
                    directory = stat.S_ISDIR(info.st_mode)
                    if not directory and not stat.S_ISREG(info.st_mode):
                        continue
                    attributes = attributes_for(entry.name, info)
                    if attributes & options.skip:
                        continue
                    if directory and len(relative) < options.depth:
                        pending.append((*relative, entry.name))
                    if kind in ("all", "directory" if directory else "file") and matches(entry.name):
                        append(metadata(path, info, directory, attributes, birth_target=(directory_fd, entry.name)))
        except OSError as error:
            if ((relative and error.errno in MISSING_DIRECTORY)
                    or (options.ignore_inaccessible and error.errno in ACCESS_ERROR)):
                continue
            raise
    return results


def entries(db, data, payload):
    from agent_fileserver import ordinal_chars, wildcard_matches, wildcard_tokens

    requested = requested_path(payload.get("filename"))
    pattern, option, kind = payload.get("pattern"), payload.get("option"), payload.get("kind")
    if not isinstance(pattern, str) or len(pattern) > 4096 or "\x00" in pattern:
        raise ValueError("Expected a directory search pattern")
    options = enumeration(option)
    if kind not in ("file", "directory", "all"):
        raise ValueError("Expected a directory entry type")
    prefix, _, mask = pattern.rpartition("/")
    search = Path(prefix)
    if pattern.startswith("/") or ".." in search.parts:
        raise ValueError("Expected a search pattern below the requested directory")
    tokens = ordinal_chars(wildcard_tokens(mask, win32=options.win32), options.ignore_case)
    matches = partial(wildcard_matches, tokens, ignore_case=options.ignore_case, win32=options.win32)
    data = data.resolve()
    for root, candidate in watched_paths(db, data, requested):
        base = candidate/search
        if base.is_relative_to(data):
            continue
        relative = base.relative_to(root)
        try:
            with native_files.directory_fd(root) as root_fd, ExitStack() as scope:
                base_fd = native_files.descend(root_fd, relative.parts, scope)[-1]
                return walk(base_fd, base, root_fd, root, data, kind, matches, options)
        except OSError as error:
            if options.ignore_inaccessible and error.errno in ACCESS_ERROR:
                return []
            if error.errno not in MISSING_DIRECTORY:
                raise ValueError(f"Cannot enumerate directory: {base}") from None
    raise ValueError(f"Could not find directory: {requested/search}")
