"""FileInfo and DirectoryInfo changes below enabled watched library roots."""

from contextlib import ExitStack, closing
import errno
import os
from pathlib import Path
import stat
import sys
import threading
import time

import native_files as fs
from webhook_files import HIDDEN, READ_ONLY, attributes_for, metadata, requested_path


METADATA_LOCK = threading.Lock()


def check_time(deadline):
    if time.monotonic() >= deadline:
        raise ValueError("Filesystem operation exceeded the webhook deadline")


def scope(path, roots, data, *, base=None, destructive=False):
    if not path.is_absolute():
        path = (base or next((root for root, enabled in roots if enabled), Path("/")))/path
    allowed = [root for root, enabled in roots if enabled and path.is_relative_to(root)]
    if not allowed or path.is_relative_to(data):
        raise ValueError("Expected a path inside an enabled watched library")
    if destructive and (data.is_relative_to(path) or any(root.is_relative_to(path) for root, _ in roots)):
        raise ValueError("Cannot change a watched library root or a protected ancestor")
    root = max(allowed, key=lambda item: len(item.parts))
    return root, root / path.relative_to(root)


def descend(stack, root, path, *, create=False):
    base = stack.enter_context(fs.directory_fd(root))
    return fs.descend(base, path.relative_to(root).parts, stack, create=create)[-1]


def entry(parent, name):
    try:
        return os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return None


def require_type(info, directory):
    if info is None:
        raise ValueError("Could not find the source path")
    valid = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    if not valid:
        raise ValueError("Expected a directory" if directory else "Expected a regular file")


def set_times(target, source, field, milliseconds):
    if type(milliseconds) is not int or not -62135596800000 <= milliseconds <= 253402300799999:
        raise ValueError("Expected a valid .NET date")
    parent, name = target
    stamp = milliseconds * 1_000_000
    darwin = sys.platform == "darwin"
    if darwin and field == "CreationTime":
        try:
            fs.set_darwin_creation_ns(target, stamp)
            return
        except OSError as error:
            if error.errno != errno.ENOTSUP:
                raise
    created = fs.creation_ns(source, target) if darwin and field != "CreationTime" else None
    access = stamp if field == "LastAccessTime" else source.st_atime_ns
    write = source.st_mtime_ns if field == "LastAccessTime" else stamp
    os.utime(name, ns=(access, write), dir_fd=parent, follow_symlinks=False)
    if created is not None and write < created:
        try:
            fs.set_darwin_creation_ns(target, created)
        except OSError as error:
            if error.errno != errno.ENOTSUP:
                raise


def set_mode(target, source, mode):
    parent, name = target
    if not sys.platform.startswith("linux"):
        os.chmod(name, mode, dir_fd=parent, follow_symlinks=False)
        return
    # O_PATH pins even a mode-000 entry. The procfs descriptor link permits chmod
    # on that inode without reopening the watched filename or following a user link.
    fd = os.open(name, os.O_PATH | os.O_NOFOLLOW, dir_fd=parent)
    try:
        if fs.identity(os.fstat(fd)) != fs.identity(source):
            raise ValueError("The filesystem entry changed before chmod")
        os.chmod(f"/proc/self/fd/{fd}", mode)
    finally:
        os.close(fd)


def set_attributes(target, source, field, value):
    _, name = target
    old_mode = stat.S_IMODE(source.st_mode)
    if field == "UnixFileMode":
        if type(value) is not int or not 0 <= value <= 0o7777:
            raise ValueError("Invalid Unix file mode")
        if value & ~old_mode & (stat.S_ISUID | stat.S_ISGID):
            raise ValueError("Webhook scripts cannot add set-user-ID or set-group-ID permissions")
        set_mode(target, source, value)
        return
    if field == "IsReadOnly":
        if type(value) is not bool:
            raise ValueError("Expected a boolean for IsReadOnly")
        attributes = attributes_for(name, source)
        value = attributes | READ_ONLY if value else attributes & ~READ_ONLY
    if type(value) is not int or value < 0 or value & ~0x2FFF7:
        raise ValueError("Invalid file attributes")
    mode = old_mode
    if value & READ_ONLY:
        mode &= ~0o222
    elif mode & stat.S_IRUSR:
        mode |= stat.S_IWUSR
    hidden_flag = getattr(stat, "UF_HIDDEN", 0)
    original_flags = getattr(source, "st_flags", 0)
    flags = original_flags | hidden_flag if value & HIDDEN else original_flags & ~hidden_flag
    changed = sys.platform == "darwin" and original_flags != flags
    if changed:
        fs.set_darwin_flags(target, flags)
    try:
        if mode != old_mode:
            set_mode(target, source, mode)
    except OSError:
        if changed:
            fs.set_darwin_flags(target, original_flags)
        raise


def set_metadata(parent, path, source, directory, payload):
    field, value = payload.get("field"), payload.get("value")
    target = (parent, path.name)
    latest = entry(parent, path.name)
    if latest is None or fs.identity(latest) != fs.identity(source):
        raise ValueError("The filesystem entry changed before the metadata update")
    source = latest
    if not directory and source.st_nlink > 1:
        raise ValueError("Cannot change metadata on a shared hard link")
    if field in ("CreationTime", "LastWriteTime", "LastAccessTime"):
        set_times(target, source, field, value)
    elif field in ("Attributes", "UnixFileMode") or (not directory and field == "IsReadOnly"):
        set_attributes(target, source, field, value)
    else:
        raise ValueError("Unsupported filesystem metadata property")
    updated = entry(parent, path.name)
    require_type(updated, directory)
    if fs.identity(updated) != fs.identity(source):
        raise ValueError("The filesystem entry changed during the metadata update")
    return metadata(path, updated, directory, birth_target=target)


def copy_file(old_parent, old_name, parent, name, source, overwrite, deadline):
    temporary = fs.fresh()
    with fs.checked_file(old_parent, old_name, fs.signature(source)) as reader:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
        try:
            with os.fdopen(fd, "wb") as writer:
                while chunk := reader.read(1024 * 1024):
                    check_time(deadline)
                    writer.write(chunk)
                writer.flush()
                os.fchmod(writer.fileno(), stat.S_IMODE(source.st_mode) & 0o777)
                os.utime(writer.fileno(), ns=(source.st_atime_ns, source.st_mtime_ns))
                os.fsync(writer.fileno())
            check_time(deadline)
            if fs.signature(os.fstat(reader.fileno())) != fs.signature(source):
                raise ValueError("The source changed during the copy")
            if overwrite:
                os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
            else:
                fs.rename_exclusive(parent, temporary, parent, name)
        finally:
            try:
                os.unlink(temporary, dir_fd=parent)
            except FileNotFoundError:
                pass


def delete_tree(parent, name, expected, deadline):
    check_time(deadline)
    folder = os.open(name, fs.DIRECTORY, dir_fd=parent)
    try:
        if fs.identity(os.fstat(folder)) != fs.identity(expected):
            raise ValueError("The directory changed during removal")
        names = []
        with os.scandir(folder) as children:
            for child in children:
                check_time(deadline)
                names.append(child.name)
        for child in names:
            check_time(deadline)
            info = entry(folder, child)
            if info is None:
                continue
            if stat.S_ISDIR(info.st_mode):
                if info.st_dev != expected.st_dev:
                    raise ValueError("Recursive removal cannot cross a mounted filesystem")
                delete_tree(folder, child, info, deadline)
            else:
                try:
                    os.unlink(child, dir_fd=folder)
                except FileNotFoundError:
                    continue
        remaining = entry(parent, name)
        if remaining is None or fs.identity(remaining) != fs.identity(expected):
            raise ValueError("The directory changed during removal")
        os.rmdir(name, dir_fd=parent)
    finally:
        os.close(folder)


def mutate(db, data, payload, *, deadline):
    operation = payload.get("operation")
    directory = payload.get("directory")
    overwrite = payload.get("overwrite", False)
    recursive = payload.get("recursive", False)
    if (operation not in ("create", "create-subdirectory", "copy", "move", "delete", "metadata")
            or any(type(flag) is not bool for flag in (directory, overwrite, recursive))
            or directory and operation == "copy"
            or not directory and (operation in ("create", "create-subdirectory") or recursive)
            or directory and overwrite):
        raise ValueError("Invalid filesystem operation")
    check_time(deadline)
    requested = requested_path(payload.get("filename"))
    data = data.resolve()
    with closing(db()) as con:
        roots = [(Path(path), enabled) for path, enabled in con.execute("SELECT path,enabled FROM libraries ORDER BY id")
                 if Path(path).is_absolute()]
    root, path = scope(requested, roots, data, destructive=operation in ("delete", "move", "metadata"))
    try:
        with ExitStack() as stack:
            if operation in ("create", "create-subdirectory"):
                if operation == "create-subdirectory":
                    sub = requested_path(payload.get("destination"))
                    if sub.is_absolute():
                        raise ValueError("Expected a relative subdirectory path")
                    target_root, target = scope(path/sub, roots, data)
                else:
                    target_root, target = root, path
                fd = descend(stack, target_root, target, create=True)
                return metadata(target, os.fstat(fd), True, birth_target=fd)

            parent = None
            try:
                parent = descend(stack, root, path.parent if path != root else path)
            except FileNotFoundError:
                if operation != "delete" or directory:
                    raise
            source = entry(parent, path.name) if parent is not None and path != root else None
            if operation == "delete" and not directory and source is None:
                return metadata(path)
            require_type(source, directory)
            if operation == "metadata":
                if not METADATA_LOCK.acquire(timeout=max(0, deadline-time.monotonic())):
                    raise ValueError("Filesystem operation exceeded the webhook deadline")
                try:
                    check_time(deadline)
                    return set_metadata(parent, path, source, directory, payload)
                finally:
                    METADATA_LOCK.release()
            if operation == "delete":
                check_time(deadline)
                if directory and recursive:
                    if source.st_dev != os.fstat(parent).st_dev:
                        raise ValueError("Recursive removal cannot cross a mounted filesystem")
                    delete_tree(parent, path.name, source, deadline)
                elif directory:
                    os.rmdir(path.name, dir_fd=parent)
                else:
                    os.unlink(path.name, dir_fd=parent)
                return metadata(path, directory=directory)

            target_root, target = scope(requested_path(payload.get("destination")), roots, data,
                                        base=root, destructive=True)
            target_parent = descend(stack, target_root, target.parent)
            existing = entry(target_parent, target.name)
            if existing and fs.identity(existing) == fs.identity(source):
                if operation == "copy" or (directory and path == target):
                    raise ValueError("Source and destination refer to the same filesystem entry")
                if path == target:
                    return metadata(target, source, birth_target=(parent, path.name))
                # An exclusive rename can update spelling on a case-insensitive volume.
            elif existing:
                if not overwrite:
                    raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(target))
                require_type(existing, False)
                if operation == "copy":
                    target_fd = os.open(target.name, os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                                        dir_fd=target_parent)
                    try:
                        if fs.identity(os.fstat(target_fd)) != fs.identity(existing):
                            raise ValueError("The destination changed before the copy")
                    finally:
                        os.close(target_fd)
            check_time(deadline)
            if operation == "copy":
                copy_file(parent, path.name, target_parent, target.name, source, overwrite, deadline)
            else:
                rename = os.replace if overwrite else fs.rename_exclusive
                try:
                    if overwrite:
                        rename(path.name, target.name, src_dir_fd=parent, dst_dir_fd=target_parent)
                    else:
                        rename(parent, path.name, target_parent, target.name)
                except OSError as error:
                    if directory or error.errno != errno.EXDEV:
                        raise
                    copy_file(parent, path.name, target_parent, target.name, source, overwrite, deadline)
                    try:
                        fs.remove_verified(parent, path.name, fs.signature(source))
                    except (OSError, ValueError) as failure:
                        raise ValueError("The destination was copied but the original could not be removed") from failure
            written = entry(target_parent, target.name)
            require_type(written, directory)
            result = metadata(target, written, directory, birth_target=(target_parent, target.name))
            if directory and operation == "move":
                result["FullName"] += "/"
            return result
    except OSError as error:
        raise ValueError(error.strerror or "Filesystem operation failed") from None
