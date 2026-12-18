"""Open watched inputs under their configured library roots."""

from contextlib import ExitStack, contextmanager
import os
from pathlib import Path
import stat

import native_files


@contextmanager
def parent_directory(root, parts=()):
    with ExitStack() as stack:
        if os.name == "nt":
            from windows_files import hold_directory

            root = Path(root)
            for directory in reversed(root.parents):
                stack.enter_context(hold_directory(directory))
            stack.enter_context(hold_directory(root))
            parent = root
            for name in parts:
                parent = open_child(parent, name, stack)
        else:
            base = stack.enter_context(native_files.directory_fd(root))
            parent = native_files.descend(base, parts, stack)[-1]
        yield parent


def child_path(parent, name):
    from windows_files import reserved_name

    if name in ("", ".", "..") or any(char in name for char in "/\\\0") or reserved_name(name):
        raise ValueError("Invalid Windows source filename")
    return parent / name


def open_child(parent, name, stack, *, create=False):
    if isinstance(parent, Path):
        from windows_files import extended_path, hold_directory

        path = child_path(parent, name)
        if create:
            Path(extended_path(path)).mkdir(exist_ok=True)
        stack.enter_context(hold_directory(path))
        return path
    return native_files.descend(parent, (name,), stack, create=create)[-1]


def stat_child(parent, name):
    if isinstance(parent, Path):
        from windows_files import extended_path

        path = child_path(parent, name)
        info = os.lstat(extended_path(path))
        if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise FileNotFoundError(path)
        return info
    return os.stat(name, dir_fd=parent, follow_symlinks=False)


def directory_stat(parent):
    if isinstance(parent, Path):
        from windows_files import extended_path

        return os.stat(extended_path(parent))
    return os.fstat(parent)


def list_directory(directory):
    if isinstance(directory, Path):
        from windows_files import extended_path

        directory = extended_path(directory)
    return os.listdir(directory)


def current_file_stat(parent, name):
    if isinstance(parent, Path):
        # NTFS can return a stale change timestamp in the directory entry.
        with open_file(parent, name) as reader:
            return os.fstat(reader.fileno())
    return stat_child(parent, name)


def open_file(parent, name, expected=None, *, exclusive_writer=False, delete=False):
    if isinstance(parent, Path):
        from windows_files import open_regular

        handle = open_regular(child_path(parent, name), exclusive_writer=exclusive_writer, delete=delete)
        try:
            info = os.fstat(handle)
            if not stat.S_ISREG(info.st_mode) or (expected is not None and native_files.signature(info) != expected):
                raise ValueError("Source identity changed since enqueue")
            return os.fdopen(handle, "rb")
        except BaseException:
            os.close(handle)
            raise
    return native_files.checked_file(parent, name, expected)


def windows_walk(root):
    with os.scandir(root) as children:
        dirs, files = [], []
        for entry in children:
            try:
                info = stat_child(root, entry.name)
            except FileNotFoundError:
                continue
            if stat.S_ISDIR(info.st_mode):
                dirs.append(entry.name)
            elif stat.S_ISREG(info.st_mode):
                files.append(entry.name)
    yield root, dirs, files, root
    for name in dirs:
        with ExitStack() as stack:
            try:
                child = open_child(root, name, stack)
            except FileNotFoundError:
                continue
            yield from windows_walk(child)


def walk(root, *, folder_candidates=False, on_error=None):
    if folder_candidates:
        with parent_directory(root) as directory:
            with os.scandir(directory) as entries:
                names = [entry.name for entry in entries if (entry.is_dir(follow_symlinks=False)
                         or entry.is_symlink() or os.name == "nt" and entry.is_junction())]
            yield root, names, [], directory
        return
    if os.name == "nt":
        with parent_directory(root):
            yield from windows_walk(root)
        return

    def raise_error(error):
        raise error

    yield from os.fwalk(root, onerror=on_error or raise_error, follow_symlinks=False)


def hidden(info):
    return bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_HIDDEN
                or getattr(info, "st_flags", 0) & getattr(stat, "UF_HIDDEN", 0))


def hidden_name(name):
    return os.name != "nt" and name.startswith(".")


def hidden_ancestor(path):
    parents = (path, *path.parents)
    return any(hidden_name(parent.name) or hidden(os.lstat(parent))
               for parent in parents[:21] if parent != parent.parent)
