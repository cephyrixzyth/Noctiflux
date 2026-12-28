"""Portable directory snapshots for file-oriented job transports."""
import errno
import hashlib
from io import BytesIO
import json
import os
import shutil
import stat
import time
import zipfile
from contextlib import ExitStack, contextmanager
from pathlib import Path, PurePosixPath

import native_files as fs
import library_inputs
import recycle_bin
from native_files import checked_file, descend, signature
from native_move import entry_info as posix_entry_info, fingerprint as entry_fingerprint, locked_directory, save_record
from source_recovery import holding_name


def inventory_and_size(fd, *, links=None):
    entries = {}
    size = _collect(fd, (), entries, links=links)
    return entries, size


def entry_info(parent, name):
    if not isinstance(parent, Path):
        return posix_entry_info(parent, name)
    from windows_files import extended_path

    path = library_inputs.child_path(parent, name)
    try:
        entry = os.lstat(extended_path(path))
    except FileNotFoundError:
        return None
    if entry.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        if entry.st_reparse_tag == stat.IO_REPARSE_TAG_SYMLINK:
            return entry
        if (entry.st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT
                and not os.readlink(extended_path(path)).casefold().startswith(("\\\\?\\volume{", "\\??\\volume{"))):
            return entry
        raise ValueError("A reparse point blocks source folder cleanup")
    if stat.S_ISREG(entry.st_mode):
        current = library_inputs.current_file_stat(parent, name)
        if fs.identity(entry) != fs.identity(current):
            raise ValueError("Source entry changed during cleanup")
        return current
    return entry


def physical_directory(info):
    return stat.S_ISDIR(info.st_mode) and not getattr(info, "st_reparse_tag", 0)


def removal_member(info):
    record = [info.st_mode, signature(info), info.st_nlink]
    if tag := getattr(info, "st_reparse_tag", 0):
        record.extend((tag, bool(info.st_file_attributes & stat.FILE_ATTRIBUTE_DIRECTORY)))
    return record


def member_directory(record):
    return stat.S_ISDIR(record[0]) and len(record) == 3


def member_junction(record):
    return len(record) > 3 and record[3] == getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", None)


def junction_ancestors(junctions):
    parents = set()
    for name in junctions:
        parts = name.split("/")
        parents.update("/".join(parts[:depth]) for depth in range(1, len(parts)))
    return parents


def retained_entries(progress):
    return {name + "/": progress["entries"][name + "/"] for name in junction_ancestors(progress["junctions"])}


def retained_archive(entries, output):
    with zipfile.ZipFile(output, "w") as archive:
        for name in sorted(entries):
            directory = zipfile.ZipInfo(name)
            directory.create_system = 3
            directory.external_attr = (0o40755 << 16) | 0x10
            directory.CRC = 0
            archive.mkdir(directory)


class RetainedFolderSnapshot(fs.SelectWorkingFile):
    def __init__(self, folder, identity, entries):
        super().__init__(folder, keep_previous=False, catch_error=False)
        self.identity = identity
        self.entries = entries

    def run(self, src, dst, name):
        with library_inputs.parent_directory(self.target) as folder:
            if fs.identity(library_inputs.directory_stat(folder)) != self.identity:
                raise ValueError("Retained source folder changed")
            entries = removal_inventory(folder)
            if entries.keys() != self.entries.keys() or not fs.same_source_folder_members(entries, self.entries):
                raise ValueError("Retained source folder contents changed")
            with Path(dst).open("xb") as target:
                retained_archive(self.entries, target)
        self.output_path = Path(dst)
        return name


def is_retained_archive(folder, output_size):
    from source_recovery import RECEIPT, read_checkpoints

    for record in read_checkpoints(folder / RECEIPT).values():
        progress = record.get("prune", {})
        if progress.get("retained") is True:
            expected = BytesIO()
            retained_archive(retained_entries(progress), expected)
            if len(expected.getbuffer()) == output_size and (folder / "output").read_bytes() == expected.getvalue():
                return True
    return False


def _collect(fd, prefix, entries, removal=None, *, links=None):
    size = 0
    for name in sorted(library_inputs.list_directory(fd)):
        try:
            info = entry_info(fd, name) if removal is not None and isinstance(fd, Path) else library_inputs.stat_child(fd, name)
        except FileNotFoundError:
            if isinstance(fd, Path):
                if links is not None:
                    try:
                        info = entry_info(fd, name)
                    except (OSError, ValueError):
                        info = None
                    if info is not None and getattr(info, "st_reparse_tag", 0) and (
                            info.st_file_attributes & stat.FILE_ATTRIBUTE_DIRECTORY):
                        links["/".join((*prefix, name))] = signature(info)
                continue
            raise
        if info is None:
            raise ValueError("Source folder changed while collecting its identity")
        if removal is None and isinstance(fd, Path) and stat.S_ISREG(info.st_mode):
            current = library_inputs.current_file_stat(fd, name)
            if fs.identity(info) != fs.identity(current):
                raise ValueError("Folder member changed while collecting its identity")
            info = current
        path = (*prefix,name)
        if removal is not None:
            device, members = removal
            if info.st_dev != device:
                raise ValueError("Cannot delete across a filesystem boundary inside the source folder")
            members["/".join(path)] = removal_member(info)
        if physical_directory(info):
            entries["/".join(path)+"/"] = signature(info)
            with ExitStack() as stack:
                child = library_inputs.open_child(fd, name, stack)
                if removal is not None and signature(library_inputs.directory_stat(child)) != signature(info):
                    raise ValueError("Source folder contents changed during deletion")
                size += _collect(child, path, entries, removal, links=links)
        elif stat.S_ISREG(info.st_mode):
            entries["/".join(path)] = signature(info)
            size += info.st_size
        elif stat.S_ISLNK(info.st_mode):
            size += info.st_size
            if links is not None:
                links["/".join(path)] = signature(info)
    return size


def inventory(fd):
    return inventory_and_size(fd)[0]


def payload_size(entries):
    return sum(int(stamp.split(":")[2]) for name, stamp in entries.items() if not name.endswith("/"))


def linked_payload_size(link, scope, ancestors, cancelled=None):
    from windows_files import extended_path

    def scan(folder):
        if cancelled and cancelled():
            raise InterruptedError("Processing cancelled")
        identity = tuple(fs.identity(library_inputs.directory_stat(folder)))
        if identity in ancestors:
            return 0
        ancestors.add(identity)
        try:
            size = 0
            for name in library_inputs.list_directory(folder):
                path = library_inputs.child_path(folder, name)
                try:
                    info = os.lstat(extended_path(path))
                    if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                        if (info.st_file_attributes & stat.FILE_ATTRIBUTE_DIRECTORY) and entry_info(folder, name) is not None:
                            size += linked_payload_size(path, scope, ancestors, cancelled)
                    elif stat.S_ISDIR(info.st_mode):
                        with ExitStack() as stack:
                            size += scan(library_inputs.open_child(folder, name, stack))
                    elif stat.S_ISREG(info.st_mode):
                        size += info.st_size
                except InterruptedError:
                    raise
                except (OSError, ValueError):
                    continue
            return size
        finally:
            ancestors.remove(identity)

    try:
        root, parts = fs.linked_directory_location(link, scope)
        with library_inputs.parent_directory(root, parts) as folder:
            return scan(folder)
    except InterruptedError:
        raise
    except (OSError, ValueError):
        return 0


def posix_link_target(parent, path, name, scope, stack):
    target = path / os.readlink(name, dir_fd=parent)
    remaining_links = 40
    while remaining_links:
        if target.is_relative_to(scope):
            root, parts = scope, target.relative_to(scope).parts
        else:
            approved = fs.mappings()
            mapping = max((prefix for prefix in approved if target.is_relative_to(prefix)),
                          key=lambda prefix: len(prefix.parts), default=None)
            if mapping is None:
                return None
            root, parts = approved[mapping], target.relative_to(mapping).parts
        with ExitStack() as opened:
            folder = opened.enter_context(library_inputs.parent_directory(root))
            location = root
            for index, part in enumerate(parts):
                if part == "..":
                    # Resolve parent components after opening their preceding directory.
                    while index < len(parts) and parts[index] == "..":
                        location = location.parent
                        index += 1
                    target = location.joinpath(*parts[index:])
                    break
                info = entry_info(folder, part)
                if info is None:
                    return None
                if stat.S_ISLNK(info.st_mode):
                    target = (location / os.readlink(part, dir_fd=folder)).joinpath(*parts[index + 1:])
                    remaining_links -= 1
                    break
                if not stat.S_ISDIR(info.st_mode):
                    return None
                folder = library_inputs.open_child(folder, part, opened)
                location /= part
            else:
                stack.enter_context(opened.pop_all())
                return folder, location
    return None


def directory_link(metadata):
    if metadata is None:
        return False
    if tag := getattr(metadata, "st_reparse_tag", 0):
        return (tag in (stat.IO_REPARSE_TAG_SYMLINK, stat.IO_REPARSE_TAG_MOUNT_POINT)
                and bool(metadata.st_file_attributes & stat.FILE_ATTRIBUTE_DIRECTORY))
    return stat.S_ISLNK(metadata.st_mode)


def folder_candidate(parent, name):
    try:
        metadata = entry_info(parent, name)
    except ValueError:
        return None  # Unsupported Windows reparse point.
    if metadata is not None and (physical_directory(metadata) or directory_link(metadata)):
        return metadata
    return None


def open_linked_root(parent, path, scope, stamp, stack, *, excluded=None):
    observed = entry_info(parent, path.name)
    if observed is None:
        raise FileNotFoundError(path)
    if not directory_link(observed) or signature(observed) != stamp:
        raise ValueError("Linked folder entry changed since it was observed")
    if isinstance(parent, Path):
        try:
            root, parts = fs.linked_directory_location(library_inputs.child_path(parent, path.name), scope)
        except ValueError as error:
            raise FileNotFoundError(path) from error
        location = root.joinpath(*parts)
        directory = stack.enter_context(library_inputs.parent_directory(root, parts))
    else:
        target = posix_link_target(parent, path.parent, path.name, scope, stack)
        if target is None:
            raise FileNotFoundError(path)
        directory, location = target
    if excluded is not None and (location.is_relative_to(excluded) or excluded.is_relative_to(location)):
        raise FileNotFoundError(path)
    current = entry_info(parent, path.name)
    if current is None or signature(current) != stamp:
        raise ValueError("Linked folder entry changed while opening its target")
    return directory, location


def checked_root(parent, path, scope, stamp, directory, *, excluded=None):
    with ExitStack() as stack:
        current, _ = open_linked_root(parent, path, scope, stamp, stack, excluded=excluded)
        return signature(library_inputs.directory_stat(current)) == signature(library_inputs.directory_stat(directory))


def posix_link_size(parent, location, name, info, scope, ancestors, cancelled):
    with ExitStack() as stack:
        try:
            target = posix_link_target(parent, location, name, scope, stack)
        except (OSError, ValueError):
            return info.st_size
        if target is None:
            return info.st_size
        current = entry_info(parent, name)
        if current is None or signature(current) != signature(info):
            return 0
        return posix_directory_size(*target, scope, ancestors, cancelled)


def posix_directory_size(folder, location, scope, ancestors, cancelled):
    if cancelled and cancelled():
        raise InterruptedError("Processing cancelled")
    identity = tuple(fs.identity(library_inputs.directory_stat(folder)))
    if identity in ancestors:
        return 0
    size = 0
    ancestors.add(identity)
    try:
        for name in library_inputs.list_directory(folder):
            if cancelled and cancelled():
                raise InterruptedError("Processing cancelled")
            try:
                info = entry_info(folder, name)
                if info is None:
                    continue
                if stat.S_ISLNK(info.st_mode):
                    size += posix_link_size(folder, location, name, info, scope, ancestors, cancelled)
                elif stat.S_ISDIR(info.st_mode):
                    with ExitStack() as stack:
                        child = library_inputs.open_child(folder, name, stack)
                        size += posix_directory_size(child, location / name, scope, ancestors, cancelled)
                elif stat.S_ISREG(info.st_mode):
                    size += info.st_size
            except InterruptedError:
                raise
            except (OSError, ValueError):
                continue
        return size
    finally:
        ancestors.remove(identity)


def posix_linked_size(folder, scope, relative, links, cancelled, location=None):
    size = 0
    if location is None:
        location = scope.joinpath(*fs.relative_parts(relative, allow_backslash=True))
    identity = tuple(fs.identity(library_inputs.directory_stat(folder)))
    for name, expected in links.items():
        if cancelled and cancelled():
            raise InterruptedError("Processing cancelled")
        try:
            parts = fs.relative_parts(name, allow_backslash=True)
            with ExitStack() as stack:
                parent = folder
                ancestors = {identity}
                for part in parts[:-1]:
                    parent = library_inputs.open_child(parent, part, stack)
                    ancestors.add(tuple(fs.identity(library_inputs.directory_stat(parent))))
                info = entry_info(parent, parts[-1])
                if info is not None and stat.S_ISLNK(info.st_mode) and signature(info) == expected:
                    size += posix_link_size(parent, location.joinpath(*parts[:-1]), parts[-1], info,
                                            scope, ancestors, cancelled)
        except InterruptedError:
            raise
        except (OSError, ValueError):
            continue
    return size


def measured_folder_size(folder, scope, entries, links, cancelled=None, *, relative=None, location=None):
    if not isinstance(folder, Path):
        return payload_size(entries) + posix_linked_size(folder, scope, relative, links, cancelled, location)
    size = payload_size(entries)
    root_identity = tuple(fs.identity(library_inputs.directory_stat(folder)))
    for name, expected in links.items():
        if cancelled and cancelled():
            raise InterruptedError("Processing cancelled")
        parts = fs.relative_parts(name)
        try:
            with ExitStack() as stack:
                parent = folder
                for item in parts[:-1]:
                    parent = library_inputs.open_child(parent, item, stack)
                info = entry_info(parent, parts[-1])
                if info is not None and signature(info) == expected:
                    size += linked_payload_size(parent / parts[-1], scope, {root_identity}, cancelled)
        except InterruptedError:
            raise
        except (OSError, ValueError):
            continue
    return size


@contextmanager
def open_queued_folder(root, parts, root_stamp=None):
    with ExitStack() as stack:
        if root_stamp is None:
            directory = stack.enter_context(library_inputs.parent_directory(root, parts))
            yield directory, root.joinpath(*parts)
        else:
            parent = stack.enter_context(library_inputs.parent_directory(root, parts[:-1]))
            path = root.joinpath(*parts)
            yield open_linked_root(parent, path, root, root_stamp, stack)


@contextmanager
def verified_queued_folder(facts):
    try:
        root, prefix = fs.source_folder_mapping(facts["root"])
    except ValueError:
        root, prefix = Path(facts["root"]), ()
        if not root.is_absolute():
            raise ValueError("Folder source is not mapped") from None
    relative = fs.relative_parts(facts["relative"], allow_backslash=os.name != "nt")
    root_stamp = facts.get("folder_root_link")
    scope = root if os.name == "nt" and not root_stamp else root.joinpath(*prefix)
    parts = relative if root_stamp else (*prefix, *relative)
    opened_root = scope if root_stamp else root
    with open_queued_folder(opened_root, parts, root_stamp) as (folder, location):
        identity = [int(field) for field in facts["signature"].split(":", 2)[:2]]
        if fs.identity(library_inputs.directory_stat(folder)) != identity:
            raise ValueError("Folder source identity changed")
        yield folder, location, scope


def live_folder_size(facts, cancelled=None):
    if not facts or "folder_size" not in facts:
        return None
    try:
        with verified_queued_folder(facts) as (folder, location, scope):
            if facts.get("folder_root_link"):
                links = {}
                entries, _ = inventory_and_size(folder, links=links)
            else:
                entries, links = facts["entries"], facts["folder_links"]
            return measured_folder_size(folder, scope, entries, links, cancelled, location=location)
    except InterruptedError:
        raise
    except (OSError, ValueError):
        return None


def removal_entries(members):
    return {name + "/" if member_directory(info) else name: info[1]
            for name, info in members.items()}


def removal_members(directory):
    members = {}
    _collect(directory, (), {}, (library_inputs.directory_stat(directory).st_dev, members))
    return members


def removal_inventory(directory):
    return removal_entries(removal_members(directory))


def fingerprint(entries):
    return hashlib.sha256(json.dumps(entries,sort_keys=True,separators=(",",":")).encode()).hexdigest()


def write_snapshot(fd, entries, output):
    with zipfile.ZipFile(output,"w",zipfile.ZIP_STORED) as archive:
        write_snapshot_members(fd, entries, archive)


def write_snapshot_members(fd, entries, archive, *, prefix=""):
    for member, stamp in entries.items():
        if member.endswith("/"):
            archive.mkdir(prefix + member)
            continue
        parts = PurePosixPath(member).parts
        with ExitStack() as stack:
            parent = fd
            for name in parts[:-1]:
                parent = library_inputs.open_child(parent, name, stack)
            reader = stack.enter_context(library_inputs.open_file(parent,parts[-1],stamp))
            with archive.open(prefix + member,"w",force_zip64=True) as entry:
                shutil.copyfileobj(reader,entry)
            if signature(os.fstat(reader.fileno())) != stamp:
                raise ValueError("Folder member changed while queueing")
    if entries != inventory(fd):
        raise ValueError("Folder contents changed while queueing")


def _matches_member(info, expected):
    if not expected or info is None or info.st_mode != expected[0]:
        return False
    stamp, links = expected[1:3]
    if len(expected) > 3 and removal_member(info)[3:] != expected[3:]:
        return False
    if physical_directory(info):
        return fs.identity(info) == [int(part) for part in stamp.split(":", 2)[:2]]
    if signature(info) == stamp:
        return True
    # Unlinking one name of a hard link updates the ctime on the remaining names.
    return 0 < info.st_nlink < links and entry_fingerprint(info, stable=True) == stamp.rsplit(":", 1)[0]


def sync_directory(folder):
    if not isinstance(folder, Path):
        os.fsync(folder)


def maybe_unlink(parent, name):
    if isinstance(parent, Path):
        from windows_files import extended_path

        Path(extended_path(library_inputs.child_path(parent, name))).unlink(missing_ok=True)
    elif posix_entry_info(parent, name) is not None:
        os.unlink(name, dir_fd=parent)


def record_removal(held, record):
    if not isinstance(held, Path):
        save_record(held, record, stem="folder")
        return
    from windows_files import extended_path, replace_receipt

    maybe_unlink(held, "folder.pending")
    pending = held / "folder.pending"
    with open(extended_path(pending), "x", encoding="ascii") as writer:
        json.dump(record, writer)
        writer.flush()
        os.fsync(writer.fileno())
    replace_receipt(pending, held / "folder.json")


@contextmanager
def cleanup_holding(parent, name):
    if not isinstance(parent, Path):
        with locked_directory(parent, name) as held:
            yield held
        return
    from windows_files import extended_path, mark_for_removal, mutable_directory

    held = library_inputs.child_path(parent, name)
    deadline = time.monotonic() + 10
    with ExitStack() as lock:
        while True:
            try:
                Path(extended_path(held)).mkdir(exist_ok=True)
                handle = lock.enter_context(mutable_directory(held))
                break
            except OSError as error:
                if (not isinstance(error, FileNotFoundError) and getattr(error, "winerror", None) != 32
                        or time.monotonic() >= deadline):
                    raise
                time.sleep(.05)
        try:
            yield held
        finally:
            try:
                mark_for_removal(handle)
            except OSError as error:
                if getattr(error, "winerror", None) != 145:  # A recovery record or source remains.
                    raise


def windows_mutate_entry(parent, name, expected, destination=None, *, exact=False):
    from windows_files import mark_for_removal, mutable_directory, remove_open_file, rename_handle, rename_open_file

    def verify(info):
        if not (_matches_member(info, expected) and (not exact or signature(info) == expected[1])):
            raise ValueError("Source folder entry changed during cleanup")

    if len(expected) > 3 or stat.S_ISLNK(expected[0]):
        from windows_files import DELETE_ACCESS, FILE_READ_ATTRIBUTES, FILE_SHARE_READ, OPEN_EXISTING, close_handle, open_handle

        current = entry_info(parent, name)
        verify(current)
        handle = open_handle(library_inputs.child_path(parent, name), DELETE_ACCESS | FILE_READ_ATTRIBUTES,
                             OPEN_EXISTING, directory=bool(current.st_file_attributes & stat.FILE_ATTRIBUTE_DIRECTORY),
                             share=FILE_SHARE_READ, reparse_tag=current.st_reparse_tag)
        try:
            verify(entry_info(parent, name))
            if destination is None:
                mark_for_removal(handle)
            else:
                rename_handle(handle, destination)
        finally:
            close_handle(handle)
    elif stat.S_ISDIR(expected[0]):
        path = library_inputs.child_path(parent, name)
        with mutable_directory(path) as handle:
            verify(library_inputs.directory_stat(path))
            if destination is None:
                mark_for_removal(handle)
            else:
                rename_handle(handle, destination)
    else:
        with library_inputs.open_file(parent, name, delete=True) as reader:
            verify(os.fstat(reader.fileno()))
            if destination is None:
                remove_open_file(reader.fileno())
            else:
                rename_open_file(reader.fileno(), destination)


def _walk_removal(fd, prefix, members, *, remove, preserve=()):
    for name in sorted(library_inputs.list_directory(fd)):
        path = (*prefix, name)
        expected = members.get("/".join(path))
        info = entry_info(fd, name)
        if not _matches_member(info, expected):
            raise ValueError("Source folder contains a new or changed entry during deletion")
        if physical_directory(info):
            with ExitStack() as stack:
                child = library_inputs.open_child(fd, name, stack)
                if not _matches_member(library_inputs.directory_stat(child), expected):
                    raise ValueError("Source folder directory changed during deletion")
                _walk_removal(child, path, members, remove=remove, preserve=preserve)
            if remove and "/".join(path) not in preserve:
                if isinstance(fd, Path):
                    windows_mutate_entry(fd, name, expected)
                else:
                    if not _matches_member(entry_info(fd, name), expected):
                        raise ValueError("Source folder directory changed during deletion")
                    os.rmdir(name, dir_fd=fd)
        elif remove:
            if isinstance(fd, Path):
                windows_mutate_entry(fd, name, expected)
            else:
                os.unlink(name, dir_fd=fd)
    if remove:
        sync_directory(fd)


def _read_removal(held, source):
    try:
        with library_inputs.open_file(held, "folder.json") as reader:
            record = json.load(reader)
    except FileNotFoundError:
        return None
    if (not isinstance(record, dict) or record.get("source") != source
            or type(record.get("mode")) is not int or not isinstance(record.get("members"), dict)):
        raise ValueError("Invalid source folder deletion record")
    return record


def prune_tickets(record):
    roots = ((name, expected) for name, expected in sorted(record["members"].items()) if "/" not in name)
    for index, (name, expected) in enumerate(roots):
        yield name, f"sidecar-{index}", expected


def checked_prune_ticket(held, ticket, expected):
    info = entry_info(held, ticket)
    if info is None:
        return None
    if (info.st_mode != expected[0] or (len(expected) > 3 and removal_member(info)[3:] != expected[3:])
            or (not physical_directory(info)
            and entry_fingerprint(info, stable=True) != expected[1].rsplit(":", 1)[0])
            or (physical_directory(info) and not _matches_member(info, expected))):
        raise ValueError("Held entry changed during source folder cleanup")
    return info


def walk_prune_ticket(held, ticket, filename, expected, record, *, remove):
    with ExitStack() as stack:
        directory = library_inputs.open_child(held, ticket, stack)
        if not _matches_member(library_inputs.directory_stat(directory), expected):
            raise ValueError("Held source directory changed during cleanup")
        _walk_removal(directory, (filename,), record["members"], remove=remove)


def settle_prune(held, record, finish, completed):
    restored = record.get("rollback", False)
    if not restored and not staged_prune_directories_match(held, record):
        raise ValueError("A staged directory changed before its contents could be removed")
    for filename, ticket, expected in prune_tickets(record):
        info = checked_prune_ticket(held, ticket, expected)
        if info is not None:
            if restored:
                raise ValueError("Source folder rollback still contains retained entries")
            directory = physical_directory(info)
            if directory:
                walk_prune_ticket(held, ticket, filename, expected, record, remove=False)
                walk_prune_ticket(held, ticket, filename, expected, record, remove=True)
                if not isinstance(held, Path):
                    os.rmdir(ticket, dir_fd=held)
            if isinstance(held, Path):
                # A staged file can have a new ctime after its rename.
                windows_mutate_entry(held, ticket, removal_member(info))
            elif not directory:
                os.unlink(ticket, dir_fd=held)
    sync_directory(held)
    if finish and not completed:
        finish(not restored)
    maybe_unlink(held, "folder.json")
    sync_directory(held)


def restore_prune(parent, held, folder, record, restore_folder):
    if not record.get("rollback"):
        record["rollback"] = True
        record_removal(held, record)
    for filename, ticket, expected in prune_tickets(record):
        if (info := checked_prune_ticket(held, ticket, expected)) is not None:
            if isinstance(held, Path):
                windows_mutate_entry(held, ticket, removal_member(info),
                                     library_inputs.child_path(folder, filename))
            else:
                fs.rename_exclusive(held, ticket, folder, filename)
    sync_directory(folder)
    restore_folder()
    sync_directory(parent)
    sync_directory(held)


def stage_prune_member(folder, held, filename, ticket, expected):
    if checked_prune_ticket(held, ticket, expected) is not None:
        if entry_info(folder, filename) is not None:
            raise ValueError("A replacement occupies a staged source path")
        return
    if isinstance(folder, Path):
        windows_mutate_entry(folder, filename, expected, library_inputs.child_path(held, ticket), exact=True)
    elif stat.S_ISREG(expected[0]):
        with checked_file(folder, filename, expected[1]):
            os.rename(filename, ticket, src_dir_fd=folder, dst_dir_fd=held)
    else:
        info = entry_info(folder, filename)
        if info is None or signature(info) != expected[1]:
            raise ValueError("Source folder member changed before cleanup")
        os.rename(filename, ticket, src_dir_fd=folder, dst_dir_fd=held)
    if checked_prune_ticket(held, ticket, expected) is None:
        raise ValueError("A staged source entry is missing")


def staged_prune_directories_match(held, record):
    for filename, ticket, expected in prune_tickets(record):
        if member_directory(expected) and checked_prune_ticket(held, ticket, expected) is not None:
            try:
                walk_prune_ticket(held, ticket, filename, expected, record, remove=False)
            except ValueError:
                return False
    return True


def retire_prune_members(parent, held, folder, record, remove_folder, restore_folder):
    if record.get("rollback"):
        restore_prune(parent, held, folder, record, restore_folder)
        return
    try:
        for filename, ticket, expected in prune_tickets(record):
            stage_prune_member(folder, held, filename, ticket, expected)
        if staged_prune_directories_match(held, record):
            sync_directory(folder)
            sync_directory(held)
            remove_folder()
            return
    except (OSError, ValueError) as error:
        restore_prune(parent, held, folder, record, restore_folder)
        if not isinstance(error, OSError) or error.errno not in (errno.ENOTEMPTY, errno.EEXIST):
            raise
    else:
        restore_prune(parent, held, folder, record, restore_folder)


@contextmanager
def claimed_folder(parent, name, held):
    if isinstance(held, Path):
        from windows_files import mark_for_removal, mutable_directory, rename_handle

        folder = held / "folder"
        with mutable_directory(folder) as handle:
            yield folder, lambda: mark_for_removal(handle), lambda: rename_handle(handle, library_inputs.child_path(parent, name))
    else:
        with ExitStack() as stack:
            folder = descend(held, ("folder",), stack)[-1]
            yield folder, lambda: os.rmdir("folder", dir_fd=held), lambda: fs.rename_exclusive(held, "folder", parent, name)


def retain_junction_ancestors(held, folder, record, restore_folder):
    if not record.get("retained"):
        preserve = junction_ancestors(name for name, member in record["members"].items() if member_junction(member))
        _walk_removal(folder, (), record["members"], remove=False)
        _walk_removal(folder, (), record["members"], remove=True, preserve=preserve)
        record["retained"] = True
        record_removal(held, record)
    restore_folder()


def retire_folder(parent, name, facts, token, *, completed=False, finish=None, pruning=False, reject_replacement=False, logical=None):
    source = facts["signature"]
    holding = holding_name(token, "folder")
    with cleanup_holding(parent, holding) as held:
        record = _read_removal(held, source)
        pending = entry_info(held, "folder")
        original = entry_info(parent, name)
        if (pruning or reject_replacement) and original is not None and (pending is not None or record):
            restored = (record and (record.get("rollback") or record.get("retained")) and pending is None
                        and _matches_member(original, [record["mode"], source, original.st_nlink]))
            if not restored:
                raise ValueError("A replacement occupies the source folder path")
        if pending is None:
            if record:
                if record.get("retained"):
                    if original is None:
                        raise ValueError("The retained source directory is missing")
                    if finish and not completed:
                        finish(False, retained=True)
                    maybe_unlink(held, "folder.json")
                    return
                if pruning:
                    settle_prune(held, record, finish, completed)
                    return
                if finish and not completed:
                    sync_directory(held)
                    finish()
                maybe_unlink(held, "folder.json")
                return
            if completed:
                return
            if original is None:
                if pruning or reject_replacement:
                    raise ValueError("The prepared source folder is missing")
                if finish:
                    finish()
                return
            if not stat.S_ISDIR(original.st_mode) or signature(original) != source:
                raise ValueError("Source folder identity changed since enqueue")
            if isinstance(parent, Path):
                windows_mutate_entry(parent, name, [original.st_mode, source, original.st_nlink],
                                     held / "folder", exact=True)
            else:
                fs.rename_exclusive(parent, name, held, "folder")
            sync_directory(held)
            sync_directory(parent)
        elif completed:
            raise ValueError("A new folder occupies the completed deletion's holding area")

        try:
            with claimed_folder(parent, name, held) as (folder, remove_folder, restore_folder):
                original = library_inputs.directory_stat(folder)
                if record is None:
                    if entry_fingerprint(original, stable=True) != source.rsplit(":", 1)[0]:
                        raise ValueError("Source folder identity changed since enqueue")
                    entries, members = {}, {}
                    _collect(folder, (), entries, (original.st_dev, members))
                    if facts.get("tree"):
                        entries = removal_entries(members)
                    if (entries != facts["entries"] or signature(library_inputs.directory_stat(folder)) != signature(original)
                            or (pruning and not facts.get("tree") and members.keys() != entries.keys())):
                        raise ValueError("Source folder contents changed since enqueue")
                    record = {"source": source, "mode": original.st_mode, "members": members}
                expected_folder = [record["mode"], source, original.st_nlink]
                if not _matches_member(original, expected_folder):
                    raise ValueError("Held source folder changed during deletion")
                if facts.get("junctions"):
                    if entry_info(held, "folder.json") is None:
                        record_removal(held, record)
                    retain_junction_ancestors(held, folder, record, restore_folder)
                elif pruning:
                    if entry_info(held, "folder.json") is None:
                        record_removal(held, record)
                    retire_prune_members(parent, held, folder, record, remove_folder, restore_folder)
                else:
                    _walk_removal(folder, (), record["members"], remove=False)
                    if entry_info(held, "folder.json") is None:
                        record_removal(held, record)
                    kept = False
                    if logical is not None and recycle_bin.active():
                        if isinstance(held, Path):
                            raise ValueError("The recycle bin cannot keep whole folders on Windows")
                        try:
                            kept = recycle_bin.keep_folder(held, "folder", logical, "Deleted")
                        except (OSError, ValueError):
                            maybe_unlink(held, "folder.json")  # The folder goes back to its place.
                            raise
                    if kept:
                        sync_directory(held)
                    else:
                        _walk_removal(folder, (), record["members"], remove=True)
                    if not kept and not _matches_member(entry_info(held, "folder"), expected_folder):
                        raise ValueError("Held source folder changed during deletion")
                    if not kept:
                        remove_folder()
        except (OSError, ValueError):
            if entry_info(held, "folder.json") is None:
                try:
                    with claimed_folder(parent, name, held) as (_, _, restore_folder):
                        restore_folder()
                    sync_directory(parent)
                except OSError as error:
                    raise ValueError(f"Concurrent source changes; recover the retained folder from {holding}") from error
                maybe_unlink(held, "folder.pending")
            raise
        if record.get("retained"):
            if finish:
                finish(False, retained=True)
            maybe_unlink(held, "folder.json")
        elif pruning:
            settle_prune(held, record, finish, completed)
        else:
            sync_directory(held)
            if finish:
                finish()
            maybe_unlink(held, "folder.json")


def linked_folder_blocked(folder, location, logical, scope, patterns, top_only, ancestors):
    identity = tuple(fs.identity(library_inputs.directory_stat(folder)))
    if identity in ancestors:
        return True
    parents = ancestors | {identity}
    for name in library_inputs.list_directory(folder):
        info = entry_info(folder, name)
        if info is None:
            return True
        path = location / name
        with ExitStack() as stack:
            if physical_directory(info):
                directory = library_inputs.open_child(folder, name, stack)
            elif directory_link(info):
                try:
                    directory, path = open_linked_root(folder, path, scope, signature(info), stack)
                except FileNotFoundError:
                    return True
            else:
                if not patterns or any(pattern(str(logical / name)) for pattern in patterns):
                    return True
                continue
            if top_only or linked_folder_blocked(directory, path, logical / name, scope, patterns, False, parents):
                return True
    return False


def linked_root_blocked(facts, patterns, top_only):
    root, prefix = fs.source_folder_mapping(facts["root"])
    root = root.joinpath(*prefix)
    parts = fs.relative_parts(facts["relative"], allow_backslash=os.name != "nt")
    with open_queued_folder(root, parts, facts["folder_root_link"]) as (folder, location):
        if signature(library_inputs.directory_stat(folder)).split(":", 2)[:2] != facts["signature"].split(":", 2)[:2]:
            raise ValueError("Linked folder target changed since enqueue")
        logical = Path(facts["root"], facts["relative"])
        return linked_folder_blocked(folder, location, logical, root, patterns, top_only, set())


def remove_linked_root(facts, recovery=None):
    root, prefix = fs.source_folder_mapping(facts["root"])
    parts = (*prefix, *fs.relative_parts(facts["relative"], allow_backslash=os.name != "nt"))
    name = parts[-1]
    stamp = facts["folder_root_link"]
    with library_inputs.parent_directory(root, parts[:-1]) as parent:
        parent_identity = fs.identity(library_inputs.directory_stat(parent))
        if parent_identity != facts["folder_root_parent"]:
            raise ValueError("Linked folder parent changed since enqueue")
        effect = recovery()["effect"] if recovery else None
        current = entry_info(parent, name)
        if effect and parent_identity != effect["parent"]:
            raise ValueError("Linked folder parent changed during deletion recovery")
        if current is not None and (not directory_link(current) or signature(current) != stamp):
            raise ValueError("Linked folder was replaced after queueing")
        if recovery and effect is None and current is not None:
            effect = recovery(dict(source=facts["signature"], parent=parent_identity, destination=None,
                                   installed=None, delete=True, consumed=None, complete=False))["effect"]
        if isinstance(parent, Path):
            if current is not None:
                windows_mutate_entry(parent, name, removal_member(current), exact=True)
        else:
            token = effect["token"] if effect else fingerprint([facts["root"], facts["relative"], stamp])
            with locked_directory(parent, holding_name(token, "link")) as holding:
                staged = entry_info(holding, "claimed")
                current = entry_info(parent, name)
                if staged is not None and current is not None:
                    raise ValueError("A replacement occupies a staged linked folder path")
                if current is not None:
                    if not directory_link(current) or signature(current) != stamp:
                        raise ValueError("Linked folder was replaced after queueing")
                    os.rename(name, "claimed", src_dir_fd=parent, dst_dir_fd=holding)
                    sync_directory(parent)
                    staged = entry_info(holding, "claimed")
                if staged is not None:
                    expected = stamp.rsplit(":", 1)[0]
                    if not directory_link(staged) or entry_fingerprint(staged, stable=True) != expected:
                        fs.rename_exclusive(holding, "claimed", parent, name)
                        sync_directory(parent)
                        raise ValueError("Linked folder changed during deletion")
                    os.unlink("claimed", dir_fd=holding)
                    sync_directory(holding)
        if effect and not effect["complete"]:
            proposal = {key: value for key,value in effect.items() if key != "token"}
            proposal["complete"] = True
            recovery(proposal)


def remove_source(facts, *, recovery=None):
    if facts.get("folder_root_link"):
        return remove_linked_root(facts, recovery)
    root, parts = fs.mapping(str(Path(facts["root"], facts["relative"])))
    if not parts:
        raise ValueError("Cannot delete the root of a path mapping")
    effect = recovery()["effect"] if recovery else None
    with fs.directory_fd(root) as base, ExitStack() as stack:
        try:
            parent = descend(base, parts[:-1], stack)[-1]
        except FileNotFoundError as error:
            if effect:
                raise ValueError("Source folder parent is missing during deletion recovery") from error
            return
        parent_identity = fs.identity(os.fstat(parent))
        if recovery and effect is None:
            original = entry_info(parent, parts[-1])
            if original is None:
                return
            if not stat.S_ISDIR(original.st_mode) or signature(original) != facts["signature"]:
                raise ValueError("Source folder identity changed since enqueue")
            effect = recovery(dict(source=facts["signature"], parent=parent_identity, destination=None,
                                   installed=None, delete=True, consumed=None, complete=False))["effect"]
        if effect and parent_identity != effect["parent"]:
            raise ValueError("Source folder parent changed during deletion recovery")
        if effect:
            def finish():
                proposal = {key: value for key, value in effect.items() if key != "token"}
                proposal["complete"] = True
                recovery(proposal)
            retire_folder(parent, parts[-1], facts, effect["token"], completed=effect["complete"], finish=finish,
                          logical=Path(facts["root"], facts["relative"]))
        else:
            token = fingerprint([facts["root"], facts["relative"], facts["signature"]])
            retire_folder(parent, parts[-1], facts, token, logical=Path(facts["root"], facts["relative"]))
