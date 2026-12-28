"""Recoverable moves of files published by workflow nodes."""
import errno
import hashlib
import json
import os
import re
import stat
import uuid
from contextlib import ExitStack, contextmanager
from pathlib import Path

import native_files as fs
import recycle_bin
from path_filters import MOVE_RECORD_PREFIX, MOVE_STAGE_PREFIX


def entry_info(parent, name):
    try:
        return os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return None


def fingerprint(info, *, stable=False):
    if info is None:
        return None
    signature = fs.signature(info)
    return signature.rsplit(":", 1)[0] if stable else signature


def private_directory(parent, name):
    fd = os.open(name, fs.DIRECTORY, dir_fd=parent)
    info = os.fstat(fd)
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
        os.close(fd)
        raise ValueError("Invalid move staging directory")
    return fd


@contextmanager
def locked_directory(parent, directory):
    import fcntl

    while True:
        try:
            os.mkdir(directory, 0o700, dir_fd=parent)
        except FileExistsError:
            pass
        try:
            fd = private_directory(parent, directory)
        except FileNotFoundError:
            continue
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            current = entry_info(parent, directory)
            if current is None or not os.path.samestat(current, os.fstat(fd)):
                continue
            try:
                yield fd
            finally:
                try:
                    os.rmdir(directory, dir_fd=parent)
                except OSError as error:
                    if error.errno != errno.ENOTEMPTY:
                        raise
                else:
                    os.fsync(parent)
            return
        finally:
            os.close(fd)


def read_record(holding):
    try:
        with fs.checked_file(holding, "move.json") as reader:
            record = json.loads(reader.read(2049))
    except FileNotFoundError:
        return None
    if (not isinstance(record, dict) or not isinstance(record.get("stage"), str)
            or not re.fullmatch(re.escape(MOVE_STAGE_PREFIX) + r"[a-f0-9]{32}", record["stage"])
            or type(record.get("cross")) is not bool):
        raise ValueError("Invalid published move record")
    for field, length in (("source", 5), ("before", 5), ("candidate", 4)):
        value = record.get(field)
        if field != "source" and value is None:
            continue
        if not isinstance(value, str) or not re.fullmatch(r"-?\d+(?::-?\d+){" + str(length-1) + "}", value):
            raise ValueError("Invalid published move fingerprint")
    return record


def save_record(holding, record, *, stem="move"):
    pending = stem + ".pending"
    try:
        os.unlink(pending, dir_fd=holding)
    except FileNotFoundError:
        pass
    fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=holding)
    with os.fdopen(fd, "w", encoding="ascii") as writer:
        json.dump(record, writer)
        writer.flush()
        os.fsync(writer.fileno())
    os.replace(pending, stem + ".json", src_dir_fd=holding, dst_dir_fd=holding)
    os.fsync(holding)


def clear_stage(destination, name):
    try:
        stage = private_directory(destination, name)
    except FileNotFoundError:
        return
    try:
        if entry_info(stage, "payload") is not None:
            with fs.checked_file(stage, "payload"):
                os.unlink("payload", dir_fd=stage)
            os.fsync(stage)
    finally:
        os.close(stage)
    os.rmdir(name, dir_fd=destination)
    os.fsync(destination)


def clear_record(holding, destination, record):
    clear_stage(destination, record["stage"])
    os.unlink("move.json", dir_fd=holding)
    os.fsync(holding)


def claim(parent, name, holding, expected):
    with fs.checked_file(parent, name, expected) as pinned:
        before = os.fstat(pinned.fileno())
        os.rename(name, "claimed", src_dir_fd=parent, dst_dir_fd=holding)
        claimed = entry_info(holding, "claimed")
        if fingerprint(claimed, stable=True) != fingerprint(before, stable=True):
            # Preserve an entry substituted between validation and the rename.
            if fs.link_exclusive(holding, "claimed", parent, name):
                os.unlink("claimed", dir_fd=holding)
            raise ValueError("Source changed during published move")
        os.fsync(holding)
        os.fsync(parent)


def target_unchanged(destination, new_name, record):
    current = fingerprint(entry_info(destination, new_name))
    if current == record["before"]:
        return True
    before = record["before"]
    # A case-only rename can make the alias disappear when we claim the entry.
    return current is None and before is not None and before.rsplit(":", 1)[0] == record["source"].rsplit(":", 1)[0]


def install_copy(holding, source, destination, new_name, record, dates, on_warning):
    try:
        os.mkdir(record["stage"], 0o700, dir_fd=destination)
    except FileExistsError:
        pass
    stage = private_directory(destination, record["stage"])
    try:
        payload = entry_info(stage, "payload")
        if payload is not None and record["candidate"] and fingerprint(payload, stable=True) == record["candidate"]:
            if not target_unchanged(destination, new_name, record):
                raise ValueError("Destination changed during published move")
            os.replace("payload", new_name, src_dir_fd=stage, dst_dir_fd=destination)
        else:
            if payload is not None:
                if record["candidate"]:
                    raise ValueError("Staged destination changed during published move")
                with fs.checked_file(stage, "payload"):
                    os.unlink("payload", dir_fd=stage)
            with fs.staged_copy(source, stage, dates, on_warning, keep_descriptor=True, staging_name="payload") as (_, write):
                record["candidate"] = fingerprint(os.fstat(write.fileno()), stable=True)
                os.fsync(stage)
                os.fsync(destination)
                save_record(holding, record)
                if not target_unchanged(destination, new_name, record):
                    raise ValueError("Destination changed during published move")
                os.replace("payload", new_name, src_dir_fd=stage, dst_dir_fd=destination)
        os.fsync(stage)
    finally:
        os.close(stage)


def complete(parent, name, holding, destination, new_name, record, dates, on_warning):
    original = record["source"].rsplit(":", 1)[0]
    held = entry_info(holding, "claimed")
    if held is not None and fingerprint(held, stable=True) != original:
        raise ValueError("Held source changed during published move")

    target = entry_info(destination, new_name)
    candidate = record["candidate"]
    installed = bool(target and stat.S_ISREG(target.st_mode) and candidate
                     and fingerprint(target, stable=True) == candidate)
    # Reapplying a requested timestamp can have occurred just before an interruption.
    if (not installed and not record["cross"] and target and dates and dates.get("modified_ns") == target.st_mtime_ns
            and fingerprint(target, stable=True).rsplit(":",1)[0] == original.rsplit(":",1)[0]):
        installed = True
    current = entry_info(parent, name)
    if held is None and (fingerprint(current, stable=True) == original or not installed):
        if not target_unchanged(destination, new_name, record):
            raise ValueError("Destination changed during published move")
        claim(parent, name, holding, record["source"])
        held = entry_info(holding, "claimed")
        # Claiming a case-insensitive alias can also remove the target name.
        installed = fingerprint(entry_info(destination, new_name), stable=True) == candidate and candidate is not None

    if not installed:
        if not target_unchanged(destination, new_name, record):
            raise ValueError("Destination changed during published move")
        with fs.checked_file(holding, "claimed", fingerprint(held)) as source:
            if not record["cross"]:
                try:
                    os.replace("claimed", new_name, src_dir_fd=holding, dst_dir_fd=destination)
                except OSError as error:
                    if error.errno != errno.EXDEV:
                        raise
                    record.update(cross=True, candidate=None)
                    save_record(holding, record)
            if record["cross"]:
                install_copy(holding, source, destination, new_name, record, dates, on_warning)
    with fs.checked_file(destination, new_name) as result:
        info = os.fstat(result.fileno())
        if record["cross"]:
            if fingerprint(info, stable=True) != record["candidate"]:
                raise ValueError("Destination changed during published move")
        else:
            if fingerprint(info, stable=True).rsplit(":", 1)[0] != original.rsplit(":", 1)[0]:
                raise ValueError("Destination changed during published move")
            if dates:
                fs.preserve_dates(result.fileno(), dates, on_warning)
                os.fsync(result.fileno())
        os.fsync(destination)
        if entry_info(holding, "claimed") is not None:
            os.unlink("claimed", dir_fd=holding)
        os.fsync(holding)
        installed_signature = fs.signature(os.fstat(result.fileno()))
    clear_record(holding, destination, record)
    return installed_signature


def give_back(parent, name, holding, destination, new_name, record):
    """After a move that did not publish anything, put the source back under its own name."""
    original = record["source"].rsplit(":", 1)[0]
    published = record["candidate"] or original
    target = entry_info(destination, new_name)
    if target is not None and fingerprint(target) != record["before"] and fingerprint(target, stable=True) == published:
        return
    held = entry_info(holding, "claimed")
    if held is None:
        if fingerprint(entry_info(parent, name)) == record["source"]:
            clear_record(holding, destination, record)
        return
    if fingerprint(held, stable=True) != original or entry_info(parent, name) is not None:
        return
    kept = fs.link_exclusive(holding, "claimed", parent, name)
    os.fsync(parent)
    if kept:
        os.unlink("claimed", dir_fd=holding)
    clear_record(holding, destination, record)


def move(parent, name, expected, destination, new_name, dates, on_warning):
    key = json.dumps((name, fs.identity(os.fstat(destination)), new_name), ensure_ascii=True)
    directory = MOVE_RECORD_PREFIX + hashlib.sha256(key.encode()).hexdigest()
    with locked_directory(parent, directory) as holding:
        previous = read_record(holding)
        if previous:
            current = entry_info(parent, name)
            if (current is None and expected != previous["source"]
                    or current is not None and fingerprint(current) != expected):
                raise ValueError("Source identity changed since enqueue")
            # A restarted flow can regenerate its working file before reaching this move.
            # If the old attempt never claimed the source, it has no side effects to finish.
            if (current is not None and expected != previous["source"]
                    and entry_info(holding, "claimed") is None
                    and target_unchanged(destination, new_name, previous)):
                clear_record(holding, destination, previous)
            else:
                try:
                    installed = complete(parent, name, holding, destination, new_name, previous, dates, on_warning)
                except (OSError, ValueError):
                    give_back(parent, name, holding, destination, new_name, previous)
                    raise
                current = entry_info(parent, name)
                if current is None or fingerprint(current) == installed:
                    return installed

        with fs.checked_file(parent, name, expected):
            before = fingerprint(entry_info(destination, new_name))
            cross = os.fstat(parent).st_dev != os.fstat(destination).st_dev
            record = dict(source=expected, before=before, stage=MOVE_STAGE_PREFIX + uuid.uuid4().hex, cross=cross,
                          candidate=None if cross else expected.rsplit(":", 1)[0])
            save_record(holding, record)
            os.fsync(parent)
        try:
            return complete(parent, name, holding, destination, new_name, record, dates, on_warning)
        except (OSError, ValueError):
            give_back(parent, name, holding, destination, new_name, record)
            raise


def replacement_directory(filename):
    return MOVE_RECORD_PREFIX + hashlib.sha256(("replace:" + filename).encode()).hexdigest()


def read_replacement(journal, filename, job):
    try:
        with fs.checked_file(journal, "replacement.json") as reader:
            record = json.loads(reader.read(65537))
    except FileNotFoundError:
        return None
    fields = {"job", "part", "original", "target", "candidate", "entries", "restoring", "committed"}
    if (not isinstance(record, dict) or set(record) != fields or record["job"] != job
            or record["original"] != filename or not fs.leaf(record["target"])
            or Path(record["target"]).stem != Path(filename).stem
            or not isinstance(record["part"], str) or len(record["part"]) > 160
            or not isinstance(record["candidate"], str)
            or not re.fullmatch(r"-?\d+(?::-?\d+){3}", record["candidate"])
            or type(record["committed"]) is not bool or not isinstance(record["entries"], list)
            or not 1 <= len(record["entries"]) <= 3 or not isinstance(record["restoring"], list)
            or any(type(i) is not int or not 0 <= i < len(record["entries"]) for i in record["restoring"])):
        raise ValueError("Invalid replacement journal or another job owns it")
    local = set()
    external = False
    for entry in record["entries"]:
        if (not isinstance(entry, dict) or set(entry) != {"name", "signature", "selected"}
                or not fs.leaf(entry["name"]) or not isinstance(entry["signature"], str)
                or not re.fullmatch(r"-?\d+(?::-?\d+){4}", entry["signature"])):
            raise ValueError("Invalid replacement journal entry")
        selected = entry["selected"]
        if selected is None:
            if entry["name"] in local or entry["name"] not in (filename, record["target"]):
                raise ValueError("Invalid local replacement journal entry")
            local.add(entry["name"])
        else:
            if (external or not isinstance(selected, dict) or set(selected) != {"root", "relative", "directories"}
                    or fs.relative_parts(selected["relative"])[-1] != entry["name"]):
                raise ValueError("Invalid selected replacement journal entry")
            external = True
    if filename not in local:
        raise ValueError("Replacement journal has no original entry")
    return record


def replacement_holders(parent, journal, directory, record, stack):
    result = []
    for index, entry in enumerate(record["entries"]):
        selected = entry["selected"]
        if selected is None:
            folder, container, component = parent, journal, f"entry-{index}"
        else:
            root = fs.absolute(selected["root"])
            if not any(root.is_relative_to(mapped) for mapped in fs.mappings().values()):
                raise ValueError("Replacement recovery requires its original selected-file mapping")
            base = stack.enter_context(fs.directory_fd(root))
            parts = fs.relative_parts(selected["relative"])
            folder = fs.verified_source_directories(base, parts[:-1], selected["directories"], stack)[-1]
            if (entry["name"] in (record["original"], record["target"])
                    and os.path.samestat(os.fstat(folder), os.fstat(parent))):
                raise ValueError("Selected replacement aliases another journal entry")
            container = folder
            owner = (*fs.identity(os.fstat(parent)), directory, index)
            component = MOVE_RECORD_PREFIX + hashlib.sha256(json.dumps(owner).encode()).hexdigest()
        holding = stack.enter_context(locked_directory(container, component))
        result.append((folder, holding, entry["name"], entry["signature"]))
    return result


def verify_replacement_state(parent, journal, record, holders):
    target = entry_info(parent, record["target"])
    installed = fingerprint(target, stable=True) == record["candidate"]
    staged = entry_info(journal, "candidate")
    if staged is not None and (installed or fingerprint(staged, stable=True) != record["candidate"]):
        raise ValueError("Staged replacement changed before recovery")
    if record["committed"] and not installed:
        raise ValueError("Installed replacement changed before cleanup")
    moved = set()
    states = []
    for index, (folder, holding, name, expected) in enumerate(holders):
        stable = expected.rsplit(":", 1)[0]
        saved = entry_info(holding, "claimed")
        current = entry_info(folder, name)
        if folder == parent and name == record["target"] and installed:
            current = None
        if saved is not None:
            if not stat.S_ISREG(saved.st_mode) or fingerprint(saved, stable=True) != stable:
                raise ValueError("Held replacement entry changed before recovery")
            moved.add(stable)
        elif index in record["restoring"]:
            moved.add(stable)
        states.append((current, saved, expected, stable))
    if not record["committed"]:
        for current, saved, expected, stable in states:
            if current is None:
                if saved is None:
                    raise ValueError("A replacement entry is missing from both paths")
            elif (not stat.S_ISREG(current.st_mode) or fingerprint(current, stable=True) != stable
                  or (stable not in moved and fingerprint(current) != expected)):
                raise ValueError("An unrelated file occupies a replacement recovery path")
        if target is not None and not installed and not any(
                folder == parent and name == record["target"] for folder, _, name, _ in holders):
            raise ValueError("An unrelated file occupies the replacement destination")
    return installed, states


def clear_replacement(journal):
    for name in ("candidate", "replacement.pending", "replacement.json"):
        try:
            with fs.checked_file(journal, name):
                os.unlink(name, dir_fd=journal)
        except FileNotFoundError:
            pass
    os.fsync(journal)


def unpublish_replacement(parent, journal, record):
    target = record["target"]
    with fs.checked_file(parent, target) as pinned:
        if fingerprint(os.fstat(pinned.fileno()), stable=True) != record["candidate"]:
            raise ValueError("Installed replacement changed before restoration")
        fs.rename_exclusive(parent, target, journal, "candidate")
        observed = entry_info(journal, "candidate")
        if not stat.S_ISREG(observed.st_mode) or fingerprint(observed, stable=True) != record["candidate"]:
            if fs.link_exclusive(journal, "candidate", parent, target):
                os.unlink("candidate", dir_fd=journal)
            raise ValueError("Restored an unrelated file that occupied the replacement destination")
    os.fsync(parent)
    os.fsync(journal)


def recover_replacement_files(parent, journal, directory, record, on_rollback, on_committed=None, *, logical=None):
    with ExitStack() as stack:
        holders = replacement_holders(parent, journal, directory, record, stack)
        installed, states = verify_replacement_state(parent, journal, record, holders)
        if record["committed"]:
            for (_, holding, name, _), entry in zip(holders, record["entries"], strict=True):
                if entry_info(holding, "claimed") is not None:
                    if logical is None or entry["selected"] is not None:
                        os.unlink("claimed", dir_fd=holding)
                    else:
                        recycle_bin.discard(holding, "claimed", logical / name, "Replaced")
                    os.fsync(holding)
        else:
            if installed:
                unpublish_replacement(parent, journal, record)
            for index, ((folder, holding, name, _), state) in enumerate(zip(holders, states, strict=True)):
                current, saved, _, stable = state
                if saved is None:
                    continue
                if index not in record["restoring"]:
                    record["restoring"].append(index)
                    save_record(journal, record, stem="replacement")
                kept = current is not None or fs.link_exclusive(holding, "claimed", folder, name)
                if fingerprint(entry_info(folder, name), stable=True) != stable:
                    raise ValueError("Restored replacement entry changed")
                os.fsync(folder)
                if kept:
                    os.unlink("claimed", dir_fd=holding)
                os.fsync(holding)
            changes = []
            for folder, _, name, expected in holders:
                observed = fingerprint(entry_info(folder, name))
                if observed is None or observed.rsplit(":", 1)[0] != expected.rsplit(":", 1)[0]:
                    raise ValueError("A restored replacement entry changed")
                if observed != expected:
                    changes.append((folder == parent, name, expected, observed))
            if changes:
                on_rollback(record["part"], changes)
    if record["committed"] and on_committed:
        on_committed(record["part"])
    clear_replacement(journal)
    return record["committed"]


def resume_replacement(parent, filename, expected, job, on_rollback, on_committed=None, *, logical=None):
    directory = replacement_directory(filename)
    if entry_info(parent, directory) is None:
        return False
    with locked_directory(parent, directory) as journal:
        record = read_replacement(journal, filename, job)
        if record is None:
            clear_replacement(journal)
            return False
        original, = (entry for entry in record["entries"] if entry["name"] == filename and entry["selected"] is None)
        if original["signature"].rsplit(":", 1)[0] != expected.rsplit(":", 1)[0]:
            raise ValueError("Replacement journal belongs to an earlier source identity")
        return recover_replacement_files(parent, journal, directory, record, on_rollback, on_committed,
                                         logical=logical)


def forget_cleaned_replacement(parent, filename, job, part, signature):
    """Remove leftover metadata after the worker acknowledged that its holdings are clean."""
    directory = replacement_directory(filename)
    if entry_info(parent, directory) is None:
        return
    with locked_directory(parent, directory) as journal:
        record = read_replacement(journal, filename, job)
        if record is None:
            return
        original, = (entry for entry in record["entries"] if entry["name"] == filename and entry["selected"] is None)
        stable = original["signature"].rsplit(":", 1)[0]
        if (not record["committed"] or record["part"] != part or stable != signature.rsplit(":", 1)[0]
                or set(os.listdir(journal)) - {"replacement.json", "replacement.pending"}):
            raise ValueError("Replacement cleanup differs from the acknowledged commit")
        clear_replacement(journal)


def journaled_replace(parent, filename, target, reader, entries, dates, on_warning, job, part, on_rollback, *, before_commit=None,
                      logical=None):
    directory = replacement_directory(filename)
    with locked_directory(parent, directory) as journal:
        if read_replacement(journal, filename, job) is not None:
            raise ValueError("A replacement is already awaiting recovery")
        clear_replacement(journal)
        try:
            with fs.staged_copy(reader, journal, dates, on_warning, keep_descriptor=True,
                                staging_name="candidate") as (_, output):
                record = {"job": job, "part": part, "original": filename, "target": target,
                          "candidate": fingerprint(os.fstat(output.fileno()), stable=True),
                          "entries": entries, "restoring": [], "committed": False}
                with ExitStack() as stack:
                    holders = replacement_holders(parent, journal, directory, record, stack)
                    verify_replacement_state(parent, journal, record, holders)
                    save_record(journal, record, stem="replacement")
                    os.fsync(parent)
                    claimed = set()
                    for folder, holding, name, expected in holders:
                        current = fingerprint(entry_info(folder, name))
                        stable = expected.rsplit(":", 1)[0]
                        if current != expected and (stable not in claimed or current is None
                                                    or current.rsplit(":", 1)[0] != stable):
                            raise ValueError("Source identity changed since enqueue")
                        claim(folder, name, holding, current)
                        claimed.add(stable)
                    fs.rename_exclusive(journal, "candidate", parent, target)
                    os.fsync(parent)
                    installed = fingerprint(os.fstat(output.fileno()))
                    if before_commit:
                        before_commit()
                    record["committed"] = True
                    save_record(journal, record, stem="replacement")
        except (OSError, ValueError):
            current = read_replacement(journal, filename, job)
            if current is not None:
                recover_replacement_files(parent, journal, directory, current, on_rollback)
            raise
        recover_replacement_files(parent, journal, directory, record, on_rollback, logical=logical)
        return installed
