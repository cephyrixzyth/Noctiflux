"""Finalization of explicitly configured Library Output policies."""
import hashlib
import json
import logging
import os
import shutil
import stat
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path, PureWindowsPath

import agent_workspace
import library_inputs
import native_files as fs
import path_filters
import recycle_bin
from ordinal_case import ORDINAL_CASE


def settings(obj,stored,destination):
    mode=obj.get("output_mode",stored.get("output_mode","existing"))
    cleanup=obj.get("completion",stored.get("completion","keep"))
    unprocessed=obj.get("unprocessed",stored.get("unprocessed","leave"))
    if mode not in ("existing","replace","new_location") or cleanup not in ("keep","delete_file","delete_folder") or unprocessed not in ("leave","move"):
        raise ValueError("Invalid library output policy")
    if mode=="new_location" and not destination:
        raise ValueError("New location requires a destination folder")
    return dict(output_mode=mode,completion=cleanup,unprocessed=unprocessed)


def same_bytes(left,right):
    if os.fstat(left.fileno()).st_size!=os.fstat(right.fileno()).st_size:
        return False
    while chunk:=left.read(1024*1024):
        if chunk!=right.read(len(chunk)):
            return False
    return not right.read(1)


def signature_matches_renamed(st,expected):
    return fs.signature(st).split(":")[:4]==expected.split(":")[:4]


def exchange(fd, first, second):
    fs.rename_with_flags(fd, first, fd, second, darwin_flags=2, linux_flags=2)


def matches_identity(fd,name,ident):
    try:
        found=os.stat(name,dir_fd=fd,follow_symlinks=False)
    except FileNotFoundError:
        return False
    return stat.S_ISREG(found.st_mode) and fs.identity(found)==ident


def linked_replacement_entry(parent, name, expected, *, relocated=False):
    from folder_input import directory_link, entry_info

    observed = entry_info(parent, name)
    if observed is None:
        raise FileNotFoundError(name)
    if (not directory_link(observed) or not (
            signature_matches_renamed(observed, expected) if relocated else fs.signature(observed) == expected)):
        raise ValueError("Linked folder changed during replacement")
    return observed


def replace_same_name(fd,filename,output,expected,record,persist,*,logical,linked=False):
    staged=record.get("stage")
    if staged is None:
        if linked:
            linked_replacement_entry(fd,filename,expected)
            permissions=0o640
        else:
            with fs.checked_file(fd,filename,expected) as source:
                permissions=stat.S_IMODE(os.fstat(source.fileno()).st_mode) & 0o777
        staged=fs.fresh()
        flags=os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW
        with os.fdopen(os.open(staged,flags,0o600,dir_fd=fd),"wb") as writer, output.open("rb") as reader:
            try:
                shutil.copyfileobj(reader,writer,1024*1024)
                writer.flush()
                os.fchmod(writer.fileno(),permissions)
                agent_workspace.apply(writer.fileno())
                os.fsync(writer.fileno())
                record.update(stage=staged, replacement=fs.identity(os.fstat(writer.fileno())))
                persist()
            except BaseException:
                os.unlink(staged,dir_fd=fd)
                raise
    if matches_identity(fd,staged,record["replacement"]):
        if linked:
            linked_replacement_entry(fd,filename,expected)
            exchange(fd,staged,filename)
        else:
            with fs.checked_file(fd,filename,expected):
                exchange(fd,staged,filename)
    if not matches_identity(fd,filename,record["replacement"]):
        raise ValueError("Source changed during replacement; the original was retained")
    try:
        captured=os.stat(staged,dir_fd=fd,follow_symlinks=False)
    except FileNotFoundError:
        # A crash after removing the old inode is harmless if the resulting
        # replacement inode and its content still match the frozen job.
        captured=None
    if captured is not None:
        valid_type = stat.S_ISLNK(captured.st_mode) if linked else stat.S_ISREG(captured.st_mode)
        if not valid_type or not signature_matches_renamed(captured,expected):
            exchange(fd,staged,filename)
            raise ValueError("Source changed during replacement; restored the captured entry")
    with fs.checked_file(fd,filename) as current, output.open("rb") as reader:
        if not same_bytes(current,reader):
            raise ValueError("Replacement changed before completion")
    if captured is not None:
        recycle_bin.discard(fd,staged,logical,"Replaced")
    os.fsync(fd)


def marker(con, key, rel, st, *, source_root):
    from libraries import tracking_path

    # Otherwise the next scan would enqueue the output of this job again.
    row = con.execute("""SELECT l.id,l.path FROM libraries l
        JOIN library_queue q ON q.library_id=l.id WHERE q.job_id=?""", (key,)).fetchone()
    if row:
        library, configured_root = row
        index_path = tracking_path(configured_root, Path(source_root) / rel)
        con.execute("""INSERT INTO library_files(library_id,relative_path,signature,job_id)
            VALUES(?,?,?,?) ON CONFLICT(library_id,relative_path) DO UPDATE SET
                signature=excluded.signature,job_id=excluded.job_id""", (library, index_path, fs.signature(st), key))


def mark_local_replacement(con, key, target, result):
    from libraries import job_provenance

    row = con.execute("SELECT policy FROM library_output_policy WHERE job=?", (key,)).fetchone()
    if not row or json.loads(row[0]).get("output_mode") != "replace":
        return
    facts = job_provenance(con, key)
    if not facts or not target.is_relative_to(facts["root"]):
        return
    relative = target.relative_to(facts["root"])
    try:
        with library_inputs.parent_directory(facts["root"], relative.parts[:-1]) as parent:
            if facts.get("input_type") == "folder" and not stat.S_ISREG(
                    library_inputs.stat_child(parent, target.name).st_mode):
                return
            with library_inputs.open_file(parent, target.name, exclusive_writer=True) as published, result.open("rb") as snapshot:
                if same_bytes(published, snapshot):
                    marker(con, key, relative, os.fstat(published.fileno()), source_root=facts["root"])
    except OSError:
        pass  # The scanner can rediscover a file changed or removed after publication.


def replace_windows_original(folder, filename, output, signature, record, persist, *, logical):
    from libraries import matches_stage, publish_delivery_stage, stage_delivery
    from windows_files import rename_open_file

    original_path = library_inputs.child_path(folder, filename)
    if "stage" not in record:
        with library_inputs.open_file(folder, filename, signature):
            pass

        def checkpoint(stage):
            record.update(stage, holding=fs.fresh() + ".fftemp")
            persist()

        stage_delivery(folder, output, filename, checkpoint)
    holding = record["holding"]
    holding_path = library_inputs.child_path(folder, holding)

    def check_original(original):
        if not signature_matches_renamed(os.fstat(original.fileno()), signature):
            raise ValueError(f"Original changed during replacement at {holding_path}")

    if not matches_stage(folder, filename, record):
        if not matches_stage(folder, record["stage"], record):
            raise ValueError("Replacement stage is missing or has changed")
        if not os.path.lexists(holding_path):
            expected = None if record.get("restoring") else signature
            with library_inputs.open_file(folder, filename, expected, delete=True) as original:
                if expected is None:
                    # Moving the original back can change its NTFS change time.
                    check_original(original)
                    with (output.parent / "input").open("rb") as initial:
                        if not same_bytes(original, initial):
                            raise ValueError("Original changed after restoring it")
                rename_open_file(original.fileno(), holding_path)
        with library_inputs.open_file(folder, holding, delete=True) as original:
            check_original(original)
            try:
                publish_delivery_stage(folder, record)
            except OSError:
                record["restoring"] = True
                persist()
                try:
                    rename_open_file(original.fileno(), original_path)
                except OSError as restore_error:
                    raise ValueError(f"Original preserved at {holding_path}") from restore_error
                raise
    with library_inputs.open_file(folder, filename, exclusive_writer=True) as current, output.open("rb") as result:
        if fs.identity(os.fstat(current.fileno())) != [record["device"], record["inode"]] or not same_bytes(current, result):
            raise ValueError(f"Replacement changed before completion. Original may be at {holding_path}")
        try:
            with library_inputs.open_file(folder, holding, delete=True) as original:
                check_original(original)
                recycle_bin.discard_open(original, logical, "Replaced")
        except FileNotFoundError:
            pass  # Retry after removing the verified original.


def publication_matches(path, signature, working):
    with library_inputs.parent_directory(path.parent) as parent:
        with library_inputs.open_file(parent, path.name, signature, exclusive_writer=True) as output, working.open("rb") as snapshot:
            if not same_bytes(output, snapshot):
                raise ValueError("Working file differs from its published output")


def follow_publication(receipt, record, working):
    """Verify the last surviving file in a receipt chain."""
    visited = set()
    while True:
        if receipt in visited:
            raise ValueError("Invalid library output receipt chain")
        visited.add(receipt)
        path = Path(record["path"])
        try:
            publication_matches(path, record["published"], working)
            return
        except FileNotFoundError:
            successor = record.get("successor")
            if not successor:
                raise
        if not fs.leaf(successor) or not successor.startswith(".inline-library-output-"):
            raise ValueError("Invalid library output receipt link")
        next_receipt = receipt.with_name(successor)
        next_record = json.loads(next_receipt.read_bytes())
        if next_record.get("previous") != [str(path), record["published"], receipt.name]:
            raise ValueError("Library output receipts describe different files")
        receipt, record = next_receipt, next_record


def source_parent_for_output(root, parts, expected, stack, *, removed):
    parent = stack.enter_context(library_inputs.parent_directory(root))
    identities = [fs.identity(library_inputs.directory_stat(parent))]
    for component in parts:
        try:
            parent = library_inputs.open_child(parent, component, stack)
        except FileNotFoundError:
            if removed and identities == expected[:len(identities)]:
                return None
            raise
        identities.append(fs.identity(library_inputs.directory_stat(parent)))
    if identities != expected:
        raise ValueError("Library directory changed since enqueue")
    return parent


def verify_linked_original(facts, *, inventory=False):
    import folder_input

    root = Path(facts["root"])
    parts = fs.relative_parts(facts["relative"], allow_backslash=os.name != "nt")
    source = root.joinpath(*parts)
    with ExitStack() as stack:
        parent = stack.enter_context(library_inputs.parent_directory(root, parts[:-1]))
        if fs.identity(library_inputs.directory_stat(parent)) != facts["folder_root_parent"]:
            raise ValueError("Linked folder parent changed since enqueue")
        folder, _ = folder_input.open_linked_root(parent, source, root, facts["folder_root_link"], stack)
        identity = fs.signature(library_inputs.directory_stat(folder)).split(":", 2)[:2]
        if identity != facts["signature"].split(":", 2)[:2]:
            raise ValueError("Linked folder target changed since enqueue")
        if inventory and folder_input.inventory(folder) != facts["entries"]:
            raise ValueError("Linked folder contents changed since enqueue")
    return source


def verify_folder_original(facts, *, inventory=False):
    if facts.get("folder_root_link"):
        return verify_linked_original(facts, inventory=inventory)
    import folder_input

    root = Path(facts["root"])
    parts = fs.relative_parts(facts["relative"])
    with folder_input.open_queued_folder(root, parts) as (directory, path):
        signature = fs.signature(library_inputs.directory_stat(directory))
        if signature.split(":", 2)[:2] != facts["signature"].split(":", 2)[:2]:
            raise ValueError("Source folder changed since enqueue")
        if inventory and folder_input.inventory(directory) != facts["entries"]:
            raise ValueError("Source folder contents changed since enqueue")
        return path


def verified_retained_original(facts, working):
    if facts and facts.get("input_type") == "folder":
        try:
            return verify_folder_original(facts, inventory=True)
        except (OSError, ValueError):
            return None
    if not facts or not all(key in facts for key in ("root", "relative", "signature", "directories")):
        return None
    root = Path(facts["root"])
    parts = fs.relative_parts(facts["relative"])
    try:
        with ExitStack() as stack:
            parent = source_parent_for_output(root, parts[:-1], facts["directories"], stack, removed=False)
            with library_inputs.open_file(parent, parts[-1], facts["signature"]) as original, working.open("rb") as result:
                if same_bytes(original, result):
                    return root.joinpath(*parts)
    except (OSError, ValueError):
        return None
    return None


def folder_failure_reason(stage):
    for message, reason in (
            ("Cannot move directories", "Cannot move directories"),
            ("Failed to move file: File does not exist", "Failed to move file: File does not exist"),
            ("Cannot replace a folder with a regular file at the same path", ""),
            ("Cannot replace a linked folder at the same path on Windows", "")):
        if stage == message or stage.endswith(": " + message):
            return reason
    return None


def failed_folder_working(con, key, job_folder, original, selected, *, stage):
    from folder_input import live_folder_size, payload_size
    from libraries import job_provenance, remember_output_path
    from reporting import record_folder_failure

    facts = job_provenance(con, key)
    if not facts or facts.get("input_type") != "folder":
        return
    try:
        if original:
            path = verify_folder_original(facts, inventory=True)
            size = live_folder_size(facts)
            if size is None:
                size = facts.get("folder_size", payload_size(facts["entries"]))
        elif isinstance(selected, str) and 0 < len(selected) <= 4096 and all(ord(char) >= 32 for char in selected):
            path = Path(selected)
            if not path.is_absolute():
                return
            root, parts = fs.sidecar_destination(job_folder, selected)
            with library_inputs.parent_directory(root, parts[:-1]) as parent:
                with library_inputs.open_file(parent, parts[-1]):
                    pass
            size = 0
        else:
            return
    except (OSError, ValueError):
        return
    remember_output_path(con, key, str(path))
    record_folder_failure(con,key,size,folder_failure_reason(stage))


def retire_published_file(parent, path, handle, signature, *, logical=None):
    if isinstance(parent, Path):
        from windows_files import remove_open_file

        if logical is None:
            remove_open_file(handle.fileno())
        else:
            recycle_bin.discard_open(handle, logical, "Removed after its output was saved")
    else:
        fs.remove_verified(parent, path.name, signature, logical=logical, reason="Removed after its output was saved")
        os.fsync(parent)


class OutputExists(ValueError):
    """Another file already has the output's name and the library is set to skip delivery then."""

    def __init__(self, path):
        super().__init__(f"Skipped existing output {path}")


def run_local_node(working, original, name, variables, facts, *, options, renamed, fallback,
                     original_working, part):
    from libraries import (delivery_lock, destination_dir, matches_stage, publish_delivery_stage, remove_delivery_stage,
                           save_receipt, stage_delivery)

    linked_folder = bool(facts and facts.get("folder_root_link"))
    folder_source = bool(facts and facts.get("input_type") == "folder")
    if not facts or (not folder_source and not all(key in facts for key in ("root", "relative", "signature", "directories"))):
        raise ValueError("Verified library enqueue provenance is required for native file operations")

    working, original = Path(working), Path(original)
    root = Path(facts["root"])
    source_parts = fs.relative_parts(facts["relative"], allow_backslash=linked_folder and os.name != "nt")
    source = root.joinpath(*source_parts)
    replacing = bool(options.get("ReplaceOriginal"))
    rename_path = Path(renamed) if renamed.strip() else None
    if rename_path and (rename_path.anchor or ".." in rename_path.parts or not rename_path.name):
        raise ValueError("Rename pattern must be relative to the library output destination")

    filename = source.name
    if rename_path:
        filename = rename_path.name
    if folder_source:
        if not replacing:
            raise ValueError("Cannot move directories")
        if original_working:
            if rename_path:
                raise ValueError("Failed to move file: File does not exist")
            return verify_folder_original(facts, inventory=True), facts["signature"], False, None
        if not rename_path or Path(filename).suffix:
            filename = str(Path(filename).with_suffix(Path(name).suffix))
    elif Path(filename).suffix:
        filename = str(Path(filename).with_suffix(Path(name).suffix))
    if not fs.leaf(filename):
        raise ValueError("Invalid library output filename")

    if replacing:
        base = root
        folders = rename_path.parent.parts if rename_path else tuple(source_parts[:-1])
    else:
        from native_variables import expand

        destination = expand(options["OutputDestination"], variables)
        if os.name == "nt":
            if not fallback and isinstance(fs.agent_mapping_path(destination), PureWindowsPath):
                base, folders = Path(destination), ()
            else:
                base, folders = fs.windows_output_mapping(destination)
        elif fallback:
            base, folders = fs.mapping(destination)
        else:
            base, folders = fs.absolute(destination), ()
        if rename_path:
            folders = (*folders, *rename_path.parent.parts)
        elif options.get("KeepFolders"):
            folders = (*folders, *source_parts[:-1])
    target = base.joinpath(*folders, filename)
    job = Path(original).parent
    publication = variables.get(fs.PUBLISHED_WORKING)
    if publication and publication[0] == working:
        previous = publication[1]
        previous_signature = publication[2]
        previous_receipt = publication[3] if len(publication) > 3 else None
    else:
        previous, previous_signature, previous_receipt = None, None, None
    same_name = target == source
    if same_name and folder_source and not linked_folder:
        raise ValueError("Cannot replace a folder with a regular file at the same path")
    if linked_folder and target.is_relative_to(source):
        if not same_name:
            raise ValueError("Output is inside the linked folder")
        if os.name == "nt":
            raise ValueError("Cannot replace a linked folder at the same path on Windows")
    if target.is_relative_to(job) or same_name and not replacing:
        if same_name and original_working:
            return source, facts["signature"], False, None
        raise ValueError("Destination overlaps this job's source or working directory")
    if previous == target:
        if previous_receipt:
            follow_publication(previous_receipt, json.loads(previous_receipt.read_bytes()), working)
        else:
            publication_matches(previous, previous_signature, working)
        return target, previous_signature, False, previous_receipt
    if same_name and original_working and working == original:
        return source, facts["signature"], False, None

    already_removed = variables.get(fs.REMOVED, False)
    remove_source = (not folder_source and not same_name and not already_removed and previous != source
                     and (replacing or original_working or options.get("OnCompletion") in (1, 2)))
    remove_previous = previous is not None
    removed = remove_source or previous == source or (linked_folder and same_name)
    identity = json.dumps([part, str(target), str(source), facts["signature"], working.name])
    receipt = job / (".inline-library-output-" + hashlib.sha256(identity.encode()).hexdigest() + ".json")
    with delivery_lock(receipt.with_suffix(".lock")), ExitStack() as stack:
        record = json.loads(receipt.read_bytes()) if receipt.exists() else {}
        if record.get("candidate"):
            filename = record["candidate"]
            target = target.with_name(filename)

        def persist():
            save_receipt(receipt, record)

        if record.get("successor") and not os.path.lexists(target):
            follow_publication(receipt, record, working)
            return target, record["published"], removed, receipt

        previous_key = [str(previous), previous_signature, previous_receipt.name if previous_receipt else None]
        previous_handle = None
        if remove_previous:
            try:
                older_parent = stack.enter_context(library_inputs.parent_directory(previous.parent))
                previous_handle = stack.enter_context(library_inputs.open_file(
                    older_parent, previous.name, previous_signature, delete=True))
            except FileNotFoundError:
                if not record.get("published") or record.get("previous") != previous_key or not record.get("retiring"):
                    raise
            else:
                with working.open("rb") as snapshot:
                    if not same_bytes(previous_handle, snapshot):
                        raise ValueError("Working file differs from the previous published output")

        source_handle = None
        if (folder_source and not record.get("published") and not (already_removed and previous)
                and (not same_name or "stage" not in record)):
            verify_folder_original(facts)
        if not folder_source and (not record.get("published") or remove_source):
            source_parent = source_parent_for_output(root, source_parts[:-1], facts["directories"], stack,
                                                  removed=already_removed or record.get("cleaning"))
            if source_parent is not None and not same_name and previous != source and not already_removed:
                try:
                    source_handle = stack.enter_context(library_inputs.open_file(
                        source_parent, source.name, facts["signature"], delete=remove_source,
                        exclusive_writer=True))
                except FileNotFoundError:
                    if not record.get("cleaning"):
                        raise

        def checkpoint(stage):
            record.update(stage)
            persist()

        if same_name and not already_removed:
            if not record.get("published"):
                if linked_folder:
                    source_parent = stack.enter_context(library_inputs.parent_directory(root, source_parts[:-1]))
                    if fs.identity(library_inputs.directory_stat(source_parent)) != facts["folder_root_parent"]:
                        raise ValueError("Linked folder parent changed since enqueue")
                    replace_same_name(source_parent, source.name, working, facts["folder_root_link"], record, persist, linked=True,
                                      logical=recycle_bin.original_path(facts))
                    record["device"], record["inode"] = record["replacement"]
                elif isinstance(source_parent, Path):
                    replace_windows_original(source_parent, source.name, working, facts["signature"], record, persist,
                                             logical=recycle_bin.original_path(facts))
                else:
                    replace_same_name(source_parent, source.name, working, facts["signature"], record, persist,
                                      logical=recycle_bin.original_path(facts))
                    record["device"], record["inode"] = record["replacement"]
                dest_parent = source_parent
            else:
                dest_parent = stack.enter_context(library_inputs.parent_directory(target.parent))
        else:
            dest_parent = stack.enter_context(destination_dir(base, str(Path(*folders))))
            # An output of this same source may be replaced. Any other file with that name is not ours to overwrite.
            collision = None if replacing else options.get("Collision")
            own = options.get("OwnOutputs", ())
            if not record:
                if collision == "skip" and str(target) not in own and os.path.lexists(target):
                    raise OutputExists(target)
                stage_delivery(dest_parent, working, filename, checkpoint)
            while not matches_stage(dest_parent, filename, record):
                if record.get("published"):
                    raise ValueError("Published output changed since its checkpoint")
                if folder_source and not (already_removed and previous):
                    verify_folder_original(facts)
                try:
                    publish_delivery_stage(dest_parent, record, replace=collision is None or str(target) in own)
                except FileExistsError:
                    if collision != "unique":
                        remove_delivery_stage(dest_parent, record)
                        receipt.unlink()
                        raise OutputExists(target) from None
                    record["index"] += 1
                    wanted = rename_path.name if rename_path else source.name
                    stem = Path(wanted).with_suffix(Path(name).suffix) if Path(wanted).suffix else Path(wanted)
                    filename = record["candidate"] = f"{stem.stem} ({record['index']}){stem.suffix}"
                    target = target.with_name(filename)
                    persist()
            if collision is not None:
                remove_delivery_stage(dest_parent, record)

        with library_inputs.open_file(dest_parent, filename, record.get("published"),
                                      exclusive_writer=True) as result, working.open("rb") as snapshot:
            current = os.fstat(result.fileno())
            if fs.identity(current) != [record["device"], record["inode"]] or not same_bytes(result, snapshot):
                raise ValueError("Delivered file changed; source retained")
            record.update(path=str(target), published=fs.signature(current))
            if remove_source:
                record["cleaning"] = True
            if remove_previous:
                if record.get("retiring") and record.get("previous") != previous_key:
                    raise ValueError("Previous output differs from its checkpoint")
                record["previous"] = previous_key
                record["retiring"] = True
            persist()

            # Keep the successor durable before retiring either verified source entry.
            if previous_receipt and previous_handle is not None:
                older = json.loads(previous_receipt.read_bytes())
                if older.get("published") != previous_signature or older.get("path") != str(previous):
                    raise ValueError("Previous library output differs from its receipt")
                if older.get("successor", receipt.name) != receipt.name:
                    raise ValueError("Previous library output was already moved to another destination")
                older["successor"] = receipt.name
                save_receipt(previous_receipt, older)
            if previous_handle is not None:
                retire_published_file(older_parent, previous, previous_handle, previous_signature)
            if remove_source and source_handle is not None:
                retire_published_file(source_parent, source, source_handle, facts["signature"],
                                      logical=recycle_bin.original_path(facts))
        return target, record["published"], removed, receipt


def rename_comic_source(folder, source, destination, record, persist):
    move = record.get("move")
    if move is None:
        try:
            target = os.stat(destination, dir_fd=folder, follow_symlinks=False)
        except FileNotFoundError:
            target = None
        expected_target = record["destination_before"]
        if target is not None and (not stat.S_ISREG(target.st_mode) or fs.signature(target) != expected_target):
            raise ValueError("Comic rename destination changed since enqueue")
        move = record["move"] = {"source": record["written"], "destination": expected_target if target else None}
        persist()

    exchanged = False
    try:
        target = os.stat(destination, dir_fd=folder, follow_symlinks=False)
    except FileNotFoundError:
        target = None
    if target is None or not signature_matches_renamed(target, move["source"]):
        with fs.checked_file(folder, source, move["source"]):
            if move["destination"] is None:
                fs.rename_exclusive(folder, source, folder, destination)
            else:
                with fs.checked_file(folder, destination, move["destination"]):
                    exchange(folder, source, destination)
                    exchanged = True
        target = os.stat(destination, dir_fd=folder, follow_symlinks=False)
        if not stat.S_ISREG(target.st_mode) or not signature_matches_renamed(target, move["source"]):
            raise ValueError("Comic changed during rename")

    if move["destination"] is not None:
        try:
            displaced = os.stat(source, dir_fd=folder, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISREG(displaced.st_mode) or not signature_matches_renamed(displaced, move["destination"]):
                if (exchanged and matches_identity(folder, destination, fs.identity(target))
                        and matches_identity(folder, source, fs.identity(displaced))):
                    exchange(folder, source, destination)
                raise ValueError("Comic rename destination changed during replacement")
            fs.remove_verified(folder, source, fs.signature(displaced))
    os.fsync(folder)


def comic_info_receipt(data, key, part):
    if not isinstance(part, str) or not 0 < len(part) <= 128:
        raise ValueError("Invalid ComicInfo source step")
    return data / key / (".comic-info-" + hashlib.sha256(part.encode()).hexdigest() + ".json")


def restored_original_report(con, data, key, part, last_size=None):
    from graph import ORIGINAL_FILE
    from libraries import job_provenance
    from native_book import COMIC_INFO, LEGACY_COMIC_TYPES
    from reporting import node_results

    if not isinstance(part, str) or not 0 < len(part) <= 128:
        raise ValueError("Invalid original-file removal step")
    if last_size is not None and (type(last_size) is not int or not 0 <= last_size < 2**63):
        raise ValueError("Invalid last working-file size")
    removal = None
    restored = False
    removes_source = (COMIC_INFO, fs.MOVE, fs.DELETE_PATH, fs.DELETE_ORIGINAL, fs.DELETE)
    for node in node_results(con, key):
        kind = LEGACY_COMIC_TYPES.get(node["element"], node["element"])
        if node["output"] != 1 and not (kind == fs.DELETE and node["output"] == 2):
            continue
        if node["step"] == part and kind in removes_source:
            removal = kind
        elif removal and kind == ORIGINAL_FILE:
            restored = True
            break
    facts = job_provenance(con, key)
    root_link_removed = (facts and facts.get("folder_root_link")
                         and removal in (fs.DELETE_PATH, fs.DELETE_ORIGINAL, fs.DELETE))
    direct_file_removal = (not restored and last_size == 0 and removal in (fs.DELETE_PATH, fs.DELETE_ORIGINAL)
                           and facts and facts.get("input_type") != "folder")
    if not restored and removal not in (fs.DELETE_PATH, fs.DELETE) and not (root_link_removed or direct_file_removal):
        raise ValueError("The original file path was not restored after removal")
    row = con.execute("SELECT path,relative FROM job_sources WHERE job=?", (key,)).fetchone()
    if not row:
        raise ValueError("No watched-library original was recorded")
    path, relative = row
    if removal == COMIC_INFO:
        try:
            record = json.loads(comic_info_receipt(data, key, part).read_bytes())
        except FileNotFoundError:
            record = {}
        if not record.get("move") or not record.get("final") or record["name"] == Path(path).name:
            raise ValueError("The original comic rename was not recorded")
        if last_size is None:
            last_size = int(record["final"].split(":")[2])
    else:
        parts = fs.relative_parts(relative, allow_backslash=bool(root_link_removed) and os.name != "nt")
        if (last_size is None or not facts or relative != facts["relative"]
                or Path(facts["root"], *parts) != Path(path)):
            raise ValueError("The original file removal requires a verified library source")
        if root_link_removed:
            from folder_input import entry_info

            with library_inputs.parent_directory(facts["root"], parts[:-1]) as parent:
                if (last_size != 0 or fs.identity(library_inputs.directory_stat(parent)) != facts["folder_root_parent"]
                        or entry_info(parent, parts[-1]) is not None):
                    raise ValueError("Linked folder removal could not be verified")
            return path, 0
        checked_library = False
        directory_source = removal == fs.DELETE and facts.get("input_type") == "folder"
        retained_cleanup = False
        if removal == fs.DELETE and not directory_source and facts.get("windows_source_links"):
            from source_recovery import RECEIPT, read_checkpoints

            records = read_checkpoints(data / key / RECEIPT)
            retained_cleanup = any(step.startswith(part + ":") and record["source"] == facts["signature"]
                                   and record.get("prune", {}).get("retained") is True
                                   for step, record in records.items())
            if retained_cleanup:
                size = (data / key / "input").stat().st_size
                if last_size != (size if size > 1 else 0):
                    raise ValueError("Reported size differs from the removed original's snapshot")
        components = parts if directory_source else parts[:-1]
        try:
            with ExitStack() as stack:
                root = stack.enter_context(library_inputs.parent_directory(Path(facts["root"])))
                folders = [root]
                if removal == fs.DELETE:
                    directory_ids = facts["directories"]
                    if not components or len(directory_ids) != len(components) + 1:
                        raise ValueError("The original file is outside a deletable source folder")
                    if fs.identity(library_inputs.directory_stat(root)) != directory_ids[0]:
                        raise ValueError("Library directory changed since enqueue")
                    checked_library = True
                for index, component in enumerate(components, 1):
                    folders.append(library_inputs.open_child(folders[-1], component, stack))
                    if removal == fs.DELETE and fs.identity(library_inputs.directory_stat(folders[-1])) != directory_ids[index]:
                        raise ValueError("Library directory changed since enqueue")
                if (not restored or removal == fs.DELETE) and not (retained_cleanup or direct_file_removal):
                    raise ValueError("The original file's containing directory still exists")
                if [fs.identity(library_inputs.directory_stat(folder)) for folder in folders] != facts["directories"]:
                    raise ValueError("Library directory changed since enqueue")
                try:
                    if isinstance(folders[-1], Path):
                        from windows_files import extended_path

                        os.lstat(extended_path(library_inputs.child_path(folders[-1], parts[-1])))
                    else:
                        library_inputs.stat_child(folders[-1], parts[-1])
                except FileNotFoundError:
                    pass
                else:
                    raise ValueError("Original library path still exists")
        except FileNotFoundError:
            if direct_file_removal:
                raise
            if removal != fs.DELETE_PATH and not checked_library:
                raise
            if removal != fs.DELETE or not restored:
                size = 0 if directory_source else (data / key / "input").stat().st_size
                if last_size != (size if size > 1 else 0):
                    raise ValueError("Reported size differs from the removed original's snapshot")
    return path, last_size


@recycle_bin.for_library(2)
def apply_comic_info(con, data, key, part, archived_at):
    from libraries import job_provenance, save_receipt
    from native_book import COMIC_INFO, LEGACY_COMIC_TYPES, comic_info_plan, write_comic_info
    from queue_controls import stopped

    receipt = comic_info_receipt(data, key, part)
    if (not isinstance(archived_at, list) or len(archived_at) != 6
            or any(type(item) is not int for item in archived_at)):
        raise ValueError("Invalid ComicInfo source update")
    date = datetime(*archived_at)
    if not 1980 <= date.year <= 2107:
        raise ValueError("Invalid ComicInfo archive timestamp")
    row = con.execute("""SELECT j.steps,s.path,s.relative FROM jobs j JOIN job_sources s ON s.job=j.id
                         WHERE j.id=? AND j.status='Running'""", (key,)).fetchone()
    facts = job_provenance(con, key)
    if not row or not facts or facts.get("input_type") == "folder" or stopped(con, key):
        raise ValueError("ComicInfo source update requires a verified running file job")
    raw, path, relative = row
    plan = json.loads(raw)
    if not isinstance(plan, dict):
        raise ValueError("ComicInfo source update is outside the queued flow")
    definitions = plan["definitions"].values() if "definitions" in plan else (plan,)
    models = [node["model"] for definition in definitions for node in definition.get("nodes", [])
              if node.get("id") == part and LEGACY_COMIC_TYPES.get(node.get("native"), node.get("native")) == COMIC_INFO]
    parts = fs.relative_parts(relative)
    if len(models) != 1 or relative != facts["relative"] or str(Path(facts["root"], *parts)) != path:
        raise ValueError("ComicInfo source update is outside the queued flow")
    filename = parts[-1]
    archive = receipt.with_suffix(".zip")
    record = json.loads(receipt.read_bytes()) if receipt.exists() else {}

    def persist():
        save_receipt(receipt, record)

    with fs.directory_fd(facts["root"]) as lib, ExitStack() as stack:
        folders = fs.descend(lib, parts[:-1], stack)
        if [fs.identity(os.fstat(fd)) for fd in folders] != facts["directories"]:
            raise ValueError("Comic library directory changed since enqueue")
        folder = folders[-1]
        if not record:
            with fs.checked_file(folder, filename, facts["signature"]) as original:
                _, xml, target = comic_info_plan(original, path, filename, models[0])
                if not fs.leaf(target):
                    raise ValueError("Invalid ComicInfo archive filename")
                if xml is not None:
                    write_comic_info(original, archive, xml, tuple(archived_at))
                    with archive.open("rb") as staged:
                        os.fsync(staged.fileno())
                if fs.signature(os.fstat(original.fileno())) != facts["signature"]:
                    raise ValueError("Comic source changed while creating metadata")
            record.update(name=target, source_before=facts["signature"], writes_xml=xml is not None,
                          destination_before=facts["siblings"].get(target), archived_at=archived_at)
            persist()
        target = record["name"]
        if "final" not in record:
            if "written" not in record:
                if record["writes_xml"]:
                    replace_same_name(folder, filename, archive, record["source_before"], record, persist,
                                      logical=recycle_bin.original_path(facts))
                expected = None if record["writes_xml"] else record["source_before"]
                with fs.checked_file(folder, filename, expected) as original:
                    current = os.fstat(original.fileno())
                    if record["writes_xml"] and fs.identity(current) != record["replacement"]:
                        raise ValueError("Comic source changed after replacement")
                    record["written"] = fs.signature(current)
                persist()
            archive.unlink(missing_ok=True)
            if target != filename:
                rename_comic_source(folder, filename, target, record, persist)
            record["final"] = fs.signature(os.stat(target, dir_fd=folder, follow_symlinks=False))
            persist()
        with fs.checked_file(folder, target, record["final"]) as result:
            marker(con, key, Path(*parts[:-1], target), os.fstat(result.fileno()), source_root=facts["root"])
        if target == filename:
            facts["signature"] = record["final"]
            con.execute("UPDATE job_provenance SET facts=? WHERE job=?", (json.dumps(facts), key))
        return {"path": str(Path(facts["root"], *parts[:-1], target)), "signature": record["final"],
                "archived_at": record["archived_at"]}


class LibraryCleanupFailure(ValueError):
    """The output was published before its configured source cleanup failed."""

    def __init__(self):
        self.reported_reason = "Object reference not set to an instance of an object."
        self.final_size = None
        super().__init__(self.reported_reason)


def wanted_output_extension(name, extensions):
    if not extensions:
        return True
    dot = name.rfind(".")
    actual = name[dot:].translate(ORDINAL_CASE) if 0 <= dot < len(name) - 1 else ""
    for extension in extensions:
        if extension is None:
            raise LibraryCleanupFailure()
        expected = extension if extension.startswith(".") else "." + extension
        if actual == expected.translate(ORDINAL_CASE):
            return True
    return False


def may_prune(fd, root, parts, observed, policy):
    simple_extensions = policy.get("filter_syntax", {}).get("extensions") == "simple"
    for name in os.listdir(fd):
        relative = Path(*parts[:-1], name)
        try:
            entry=library_inputs.stat_child(fd,name)
            if isinstance(fd,Path) and stat.S_ISREG(entry.st_mode):
                entry=library_inputs.current_file_stat(fd,name)
        except FileNotFoundError:
            if isinstance(fd,Path):
                return False
            raise
        if not stat.S_ISREG(entry.st_mode) or observed.get(name)!=fs.signature(entry):
            return False
        if path_filters.control_file(name):
            return False
        if policy.get("exclude_hidden") and name.startswith("."):
            continue
        extensions = policy["extensions"]
        if not simple_extensions and not path_filters.extension_allows(name, extensions):
            continue
        if not path_filters.rules_allow(root, relative, policy, invalid=True):
            continue
        if not simple_extensions or wanted_output_extension(name, extensions):
            return False
    return True


def prune_after_move(facts, extension_options, *, local=False):
    from libraries import FILE_TYPE_IDS, effective_extensions
    settings = extension_options or {}
    mode = next((name for name, value in FILE_TYPE_IDS.items() if value == settings.get("FileTypes")), "custom")
    policy = {"extensions":effective_extensions({"file_type":mode, "extensions":settings.get("Extensions") or []}),
              "include":settings.get("Filters") or [], "exclude":settings.get("ExclusionFilters") or [],
              "filter_syntax":settings.get("FilterSyntax") or {},
              "exclude_hidden":settings.get("ExcludeHidden", False)}
    parts = fs.relative_parts(facts["relative"])
    if os.name == "nt":
        prune_windows_observed_folders(parts, facts, policy)
        return
    root, prefix = (Path(facts["root"]), ()) if local else fs.mapping(facts["root"])
    with fs.directory_fd(root) as base, ExitStack() as stack:
        library = fs.descend(base, prefix, stack)[-1]
        try:
            folders = fs.descend(library, parts[:-1], stack)
        except FileNotFoundError:
            return  # A replay can find folders already cleaned by the original run.
        if [fs.identity(os.fstat(fd)) for fd in folders] != facts["directories"]:
            return
        prune_observed_folders(folders, parts, facts, policy)


def prune_observed_folders(folders, parts, facts, policy):
    root = Path(facts["root"])
    for index in range(len(folders)-1, 0, -1):
        folder = folders[index]
        observed = (facts["siblings"] if index == len(parts)-1 else
                    facts.get("ancestor_files", {}).get("/".join(parts[:index]), {}))
        if not may_prune(folder, root, parts[:index+1], observed, policy):
            break
        names = os.listdir(folder)
        if any(name not in observed for name in names):
            break
        expected = {name:observed[name] for name in names}
        if not fs.remove_directory(folders[index-1], parts[index-1], folder, expected):
            break


def prune_windows_observed_folders(parts, facts, policy):
    from windows_files import mark_for_removal, mutable_directory, remove_open_file

    root = Path(facts["root"])
    for index in range(len(parts)-1, 0, -1):
        with library_inputs.parent_directory(root) as parent, ExitStack() as ancestors:
            folders = [parent]
            try:
                for name in parts[:index-1]:
                    folders.append(library_inputs.open_child(folders[-1], name, ancestors))
            except OSError:
                continue  # Retry can enter here after removing child folders.
            if [fs.identity(folder.stat()) for folder in folders] != facts["directories"][:index]:
                return
            folder = library_inputs.child_path(folders[-1], parts[index-1])
            observed = (facts["siblings"] if index == len(parts)-1
                        else facts["ancestor_files"].get("/".join(parts[:index]), {}))
            try:
                with mutable_directory(folder) as handle:
                    if fs.identity(folder.stat()) != facts["directories"][index]:
                        return
                    names = set(os.listdir(folder))
                    if not may_prune(folder, root, parts[:index+1], observed, policy):
                        return
                    with ExitStack() as pinned:
                        children = [pinned.enter_context(library_inputs.open_file(folder, name, observed[name], delete=True))
                                    for name in names]
                        if names != set(os.listdir(folder)):
                            return
                        for child in children:
                            remove_open_file(child.fileno())
                    mark_for_removal(handle)
            except FileNotFoundError:
                if os.path.lexists(folder):
                    return
            except LibraryCleanupFailure:
                raise
            except (OSError, ValueError, KeyError):
                return  # A new entry, link, changed file or open handle preserves the directory.


def read_output_handoff(value, definition, *, terminal):
    label = "Terminal Library Output" if terminal else "Library Output"
    if len(value) > 6144:
        raise ValueError(f"Invalid {label} result")
    try:
        item = json.loads(value)
    except (ValueError, RecursionError) as error:
        raise ValueError(f"Invalid {label} result") from error
    keys = {"part", "original", "rename"}
    if not terminal:
        keys.update(("visit", "previous"))
    if (not isinstance(item, dict) or set(item) != keys
            or not isinstance(item["part"], str) or not 0 < len(item["part"]) <= 128
            or type(item["original"]) is not bool or not isinstance(item["rename"], str)
            or len(item["rename"]) > 1024):
        raise ValueError(f"Invalid {label} result")
    if not terminal:
        visit, previous = item["visit"], item["previous"]
        if (type(visit) is not int or not 0 < visit < 2**31
                or previous is not None and (type(previous) is not int or not 0 < previous < visit)):
            raise ValueError("Invalid Library Output visit")
    rename = item["rename"]
    if rename and (Path(rename).anchor or not all(fs.leaf(part) and ":" not in part for part in fs.relative_parts(rename))):
        raise ValueError(f"Invalid {label} rename")
    plans = definition.get("definitions", {}).values() if isinstance(definition, dict) and "definitions" in definition else (definition,)
    if not any(isinstance(plan, dict) and not plan.get("formulaDocument") and any(
            node.get("id") == item["part"] and node.get("native") == "library.deliver"
            and (not terminal or node.get("ports", {}).get("1") is None)
            for node in plan.get("nodes", [])) for plan in plans):
        raise ValueError(f"{label} is outside the queued flow")
    return item


def read_terminal_handoff(value, definition):
    return read_output_handoff(value, definition, terminal=True)


def remote_output_options(con, data, key):
    from file_server_settings import allowed_roots, settings
    from libraries import job_provenance, queued_output_options

    config = settings(con)
    if not config["enabled"]:
        return None
    facts = job_provenance(con, key)
    context = queued_output_options(con, key) if facts else None
    if not context or facts.get("input_type") == "folder":
        return None
    options = context["LibraryOutput"]
    destination = facts["root"] if options["ReplaceOriginal"] else options["OutputDestination"]
    if not destination:
        return None
    roots = allowed_roots(con, data.resolve(), config)
    if not all(any(path.is_relative_to(root) for root in roots)
               for path in (Path(facts["root"]), Path(destination))):
        return None
    return facts, context


@recycle_bin.for_library(1)
def publish_remote_visit(con, key, folder, snapshot, name, digest, request, facts, context):
    from libraries import report_published_output, save_receipt

    generation, = con.execute("SELECT generation FROM library_delivery WHERE job_id=?", (key,)).fetchone()
    visit = request["visit"]
    prefix = f".remote-library-output-{generation}-"
    receipt = folder / f"{prefix}{visit}.json"
    identity = {"request":request, "name":name, "sha256":digest}
    record = json.loads(receipt.read_bytes()) if receipt.exists() else {}
    if record and record["identity"] != identity:
        raise ValueError("The Library Output request changed after publication started")
    if result := record.get("result"):
        publication_matches(Path(result["path"]), result["signature"], snapshot)
    else:
        options = context["LibraryOutput"]
        initial = folder / "input"
        original = request["original"]
        if original:
            from audio_source import verified_result as tagged_result

            with initial.open("rb") as original_file, snapshot.open("rb") as staged:
                matches_input = same_bytes(original_file, staged)
            if (name != Path(facts["relative"]).name
                    or not matches_input and tagged_result(con, folder.parent, key, snapshot) is None):
                raise ValueError("Library Output differs from the queued original")
        previous = request["previous"]
        variables = {}
        if previous is not None:
            prior_path = folder / f"{prefix}{previous}.json"
            if not prior_path.is_file():
                raise ValueError("The preceding Library Output visit is unavailable")
            prior = json.loads(prior_path.read_bytes()).get("result")
            if prior is None:
                raise ValueError("The preceding Library Output visit is incomplete")
            prior_receipt = prior["checkpoint"]
            variables[fs.PUBLISHED_WORKING] = (snapshot, Path(prior["path"]), prior["signature"],
                                               folder / prior_receipt if prior_receipt else None)
            variables[fs.REMOVED] = prior["removed"]
        if not record:
            record["identity"] = identity
            save_receipt(receipt, record)
        path, signature, removed, checkpoint = run_local_node(
            snapshot, initial, name, variables, facts, options=options, renamed=request["rename"],
            fallback=False, original_working=original, part=f"remote:{generation}:{visit}:{request['part']}")
        result = {"path":str(path), "signature":signature, "removed":bool(removed or variables.get(fs.REMOVED)),
                  "checkpoint":checkpoint.name if checkpoint else None}
        record["result"] = result
        save_receipt(receipt, record)
    report_published_output(con, key, result["path"], Path(result["path"]).name, local_result=snapshot)
    if result["removed"] and not context["LibraryOutput"]["ReplaceOriginal"] and context["LibraryOutput"]["OnCompletion"] == 2:
        try:
            prune_after_move(facts, context["LibraryExtensions"], local=True)
        except LibraryCleanupFailure as error:
            from libraries import record_cleanup_failure_publication

            record_cleanup_failure_publication(con, key, result["path"], result["signature"])
            error.final_size = snapshot.stat().st_size
            raise
    return result


@recycle_bin.for_library(1)
def publish_terminal_handoff(con, key, output, name, handoff, *, tagged_original=False):
    from libraries import job_provenance, queued_output_options, record_cleanup_failure_publication, report_published_output

    context = queued_output_options(con, key)
    facts = job_provenance(con, key)
    if not context or not facts:
        raise ValueError("Terminal Library Output requires a verified queued input and output policy")
    options = context["LibraryOutput"]
    initial = output.parent / "input"
    if handoff["original"]:
        with initial.open("rb") as snapshot, output.open("rb") as result:
            if name != Path(facts["relative"]).name or not (tagged_original or same_bytes(snapshot, result)):
                raise ValueError("Terminal Library Output result differs from the queued original")
        if (options["ReplaceOriginal"] and not handoff["rename"]
                or not options["ReplaceOriginal"] and not options["AlwaysMove"]):
            if source := verified_retained_original(facts, output):
                report_published_output(con, key, str(source), name)
            return name, None
    generation, = con.execute("SELECT generation FROM library_delivery WHERE job_id=?", (key,)).fetchone()
    try:
        path, signature, removed, _ = run_local_node(
            output, initial, name, {}, facts, options=options, renamed=handoff["rename"],
            fallback=False, original_working=handoff["original"], part=f"terminal:{generation}:{handoff['part']}")
    except OutputExists as skipped:
        return name, str(skipped)
    report_published_output(con, key, str(path), path.name, local_result=output)
    if removed and not options["ReplaceOriginal"] and options["OnCompletion"] == 2:
        try:
            prune_after_move(facts, context["LibraryExtensions"], local=True)
        except LibraryCleanupFailure as failure:
            record_cleanup_failure_publication(con, key, str(path), signature)
            failure.final_size = output.stat().st_size
            raise
    return path.name, f"Saved output to {path}"


@recycle_bin.for_library(1)
def finish(con,key,output,name,policy,facts,copy,save,formula_folder="",*,on_publish=None):
    from libraries import delivery_lock

    if not facts or not fs.leaf(name):
        raise ValueError("Library Output requires a verified filename and source provenance")
    delivery=con.execute("SELECT destination,subfolder,generation FROM library_delivery WHERE job_id=?",(key,)).fetchone()
    if not delivery:
        raise ValueError("Missing queued library output settings")
    dest,sub,generation=delivery
    sub=str(Path(sub,formula_folder))
    parts=fs.relative_parts(facts["relative"])
    filename=parts[-1]
    replace=policy["output_mode"]=="replace"
    receipt=output.parent/f".output-policy-{generation}.json"
    with delivery_lock(output.parent/".output-policy.lock"), ExitStack() as stack:
        record=json.loads(receipt.read_bytes()) if receipt.exists() else {}
        def persist():
            save(receipt,record)
        def complete(message):
            record["message"]=message
            persist()
            return message

        def publish_kept_original():
            if on_publish is None:
                return
            try:
                ancestry = facts.get("directories")
                if not ancestry:
                    raise ValueError("The original thumbnail folder could not be verified")
                with library_inputs.parent_directory(facts["root"],parts[:-1]) as parent:
                    if fs.identity(library_inputs.directory_stat(parent)) != ancestry[-1]:
                        raise ValueError("The original thumbnail folder changed")
                    with library_inputs.open_file(parent,filename,facts["signature"],exclusive_writer=True):
                        on_publish(parent,filename)
            except (OSError,ValueError) as error:
                logging.getLogger(__name__).warning("Could not verify original thumbnail destination: %s",error)

        if "message" in record:
            if record.get("kept_original"):
                publish_kept_original()
            if replace and record.get("marked"):
                # DB commit may have been interrupted after writing the receipt.
                folder=stack.enter_context(library_inputs.parent_directory(
                    facts["root"],(*parts[:-1],*Path(formula_folder).parts)))
                try:
                    current=library_inputs.stat_child(folder,record["marked"])
                except FileNotFoundError:
                    pass
                else:
                    if fs.identity(current)==record["output_id"] and fs.signature(current)==record["final_signature"]:
                        marker(con,key,Path(*parts[:-1],formula_folder,record["marked"]),current, source_root=facts["root"])
                        if on_publish and not formula_folder and record["marked"] == filename:
                            on_publish(folder,filename)
            return record["message"]
        with (output.parent/"input").open("rb") as initial, output.open("rb") as result:
            unchanged=not formula_folder and name==filename and same_bytes(initial,result)
        if unchanged and (replace or policy["unprocessed"]=="leave"):
            publish_kept_original()
            if on_publish:
                record["kept_original"]=True
            return complete("Left unprocessed original in place")
        same_name=replace and not formula_folder and name==filename
        source_stack=stack.enter_context(ExitStack())
        lib=source_stack.enter_context(library_inputs.parent_directory(facts["root"]))
        folders=[lib]
        for i,part in enumerate(parts[:-1],1):
            try:
                folders.append(library_inputs.open_child(folders[-1],part,source_stack))
            except FileNotFoundError:
                if os.name=="nt" and record.get("cleaning") and policy["completion"]=="delete_folder":
                    break
                if os.name=="posix" and record.get("cleaning") and policy["completion"]=="delete_folder":
                    if [fs.identity(os.fstat(fd)) for fd in folders] == facts["directories"][:len(folders)]:
                        prune_observed_folders(folders, parts, facts, policy)
                    return complete("Published output and removed source folder")
                raise
        if [fs.identity(library_inputs.directory_stat(fd)) for fd in folders]!=facts["directories"][:len(folders)]:
            raise ValueError("Library directory changed since enqueue")
        folder=folders[-1]
        if same_name and isinstance(folder,Path):
            replace_windows_original(folder,filename,output,facts["signature"],record,persist,
                                     logical=recycle_bin.original_path(facts))
        elif same_name:
            replace_same_name(folder,filename,output,facts["signature"],record,persist,
                              logical=recycle_bin.original_path(facts))
        else:
            if not record.get("cleaning"):
                with library_inputs.open_file(folder,filename,facts["signature"]):
                    pass
            message=copy(con,key,output,name)
            details=json.loads((output.parent/f".delivery-{generation}.json").read_bytes())
            if not message or not message.startswith("Saved output to "):
                if replace:
                    raise ValueError("Replacement filename already exists; original kept")
                return complete(message or "Output was not delivered; original kept")
            dest_fd=stack.enter_context(library_inputs.parent_directory(Path(dest,sub)))
            with output.open("rb") as result:
                published=stack.enter_context(library_inputs.open_file(dest_fd,details["candidate"],exclusive_writer=True))
                if fs.identity(os.fstat(published.fileno()))!=[details["device"],details["inode"]] or not same_bytes(published,result):
                    raise ValueError("Delivered file changed; source retained")
            delete=replace or unchanged or policy["completion"] in ("delete_file","delete_folder")
            if not delete:
                return complete(message)
            if not record.get("cleaning"):
                record["cleaning"]=True
                persist()
            try:
                if isinstance(folder,Path) and len(folders)==len(parts):
                    with library_inputs.open_file(folder,filename,facts["signature"],delete=True) as source:
                        recycle_bin.discard_open(source,recycle_bin.original_path(facts),"Removed after its output was saved")
                elif not isinstance(folder,Path):
                    fs.remove_verified(folder,filename,facts["signature"],logical=recycle_bin.original_path(facts),
                                       reason="Removed after its output was saved")
            except FileNotFoundError:
                pass  # Resume after a successful removal with persisted intent.
            if not isinstance(folder,Path):
                os.fsync(folder)
            if not replace:
                if policy["completion"]=="delete_folder":
                    if os.name=="nt":
                        source_stack.close()
                        prune_windows_observed_folders(parts, facts, policy)
                    else:
                        prune_observed_folders(folders, parts, facts, policy)
                return complete(message+"; original removed")
        if formula_folder:
            for part in Path(formula_folder).parts:
                folder=library_inputs.open_child(folder,part,stack)
        st=library_inputs.stat_child(folder,name)
        marker(con,key,Path(*parts[:-1],formula_folder,name),st, source_root=facts["root"])
        if same_name and on_publish:
            on_publish(folder,name)
        record.update(marked=name,output_id=fs.identity(st),final_signature=fs.signature(st))
        return complete("Replaced original with "+str(Path(facts["root"],*parts[:-1],name)))
