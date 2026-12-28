"""Persist server-side submissions and retire library jobs."""
import json
import logging
import os
import re
import shutil
import stat
import struct
import uuid
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

import agents
import folder_input
import draftboard_output
import libraries
import library_inputs
import native_files
import recycle_bin


MANUAL_UPLOAD_NAMES_TABLE = "manual_upload_names"
MANUAL_UPLOAD_NAMES_SCHEMA = """CREATE TABLE manual_upload_names(
    job TEXT PRIMARY KEY, exact_key TEXT NOT NULL, folded_key TEXT NOT NULL)"""
DRAFTBOARD_RECEIPT_SCHEMAS = (
    ("draftboard_publications", """CREATE TABLE draftboard_publications(
        job TEXT PRIMARY KEY, name TEXT NOT NULL, bytes INTEGER NOT NULL, pending_input TEXT)"""),
    ("draftboard_expired_storage", """CREATE TABLE draftboard_expired_storage(
        job TEXT PRIMARY KEY, pending INTEGER NOT NULL)"""),
)


JOB_ASSOCIATIONS = (
    (MANUAL_UPLOAD_NAMES_TABLE, "job"), ("events", "job"), ("job_sources", "job"), ("job_provenance", "job"),
    ("library_files", "job_id"), ("library_queue", "job_id"),
    ("library_delivery", "job_id"), ("library_output_policy", "job"),
    ("job_controls", "job"), ("reprocess_queue", "job"), ("leases", "job"),
    ("drop_owners", "job"), ("draftboard_jobs", "job"), ("draftboard_delivery", "job"), ("replacement_rechecks", "job"),
    ("draftboard_publications", "job"), ("draftboard_expired_storage", "job"), ("report_elements", "job"), ("report_backfill", "job"),
)


class Busy(ValueError):
    pass


def setup(con):
    con.execute("CREATE TABLE IF NOT EXISTS retired_job_snapshots(job TEXT PRIMARY KEY)")
    con.execute("""CREATE TABLE IF NOT EXISTS replacement_rechecks(
        job TEXT PRIMARY KEY, part TEXT NOT NULL, signature TEXT NOT NULL)""")
    draftboard_output.setup(con)
    con.execute("""CREATE TABLE IF NOT EXISTS draftboard_jobs(
        job TEXT PRIMARY KEY, client TEXT NOT NULL, upload TEXT NOT NULL, media TEXT NOT NULL, folder TEXT NOT NULL DEFAULT '',
        UNIQUE(client,upload))""")
    setup_draftboard_receipts(con)


def setup_draftboard_receipts(con):
    for _, schema in DRAFTBOARD_RECEIPT_SCHEMAS:
        con.execute(schema.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))


def retired(con, key):
    return con.execute("SELECT 1 FROM retired_job_snapshots WHERE job=?", (key,)).fetchone() is not None


def reap(con, data, *, job=None):
    """Remove staged bytes only after retirement commits. Keep failed removals for retry."""
    from drop_retention import OwnedUpload
    from reporting import manual_runs

    query = "SELECT job FROM retired_job_snapshots"
    keys = (con.execute(query).fetchall() if job is None else
            con.execute(query + " WHERE job=?", (job,)).fetchall())
    pending = set(manual_runs(data.resolve(), keys))
    for (key,) in keys:
        if key in pending:
            continue
        try:
            folder = data / uuid.UUID(key).hex
            if folder.is_symlink():
                folder.unlink()
            else:
                if upload := OwnedUpload.load(data, folder.name):
                    upload.remove_source()
                shutil.rmtree(folder)
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as exc:
            logging.warning("Could not remove snapshot for retired job %s: %s", key, exc)
            pending.add(key)
            continue
        with con:
            con.execute("DELETE FROM retired_job_snapshots WHERE job=?", (key,))
    return pending


def validate_path(path, data):
    if not isinstance(path, str) or "\x00" in path:
        raise ValueError("Expected an absolute file path")
    supplied = Path(path)
    if not supplied.is_absolute() or not supplied.name or ".." in supplied.parts:
        raise ValueError("Expected an absolute file path")
    # Canonicalize platform aliases such as /var, then anchor the actual open.
    if os.name == "nt":
        from windows_files import canonical_path

        parent = Path(canonical_path(supplied.parent))
    else:
        parent = supplied.parent.resolve(strict=True)
    path = parent / supplied.name
    if path.is_relative_to(data) or data.is_relative_to(path):
        raise ValueError("Choose a source outside the Noctiflux data directory")
    return path


def manual_source(item, data):
    if isinstance(item, str) and item.lower().startswith(("http://", "https://")):
        from native_url import MAX_INPUT_BYTES

        if (len(item.encode("utf-8")) > MAX_INPUT_BYTES or any(ord(char) <= 32 for char in item)
                or not urlsplit(item).hostname):
            raise ValueError("Expected a valid HTTP or HTTPS URL")
        return item
    return validate_path(item, data)


def manual_sources(data, requested, *, show_hidden=False):
    directory = Path(requested) if requested else Path.home()
    if not directory.is_absolute() or ".." in directory.parts:
        raise ValueError("Enter an absolute server directory")
    directory = directory.resolve(strict=True)
    private = data.resolve()
    if directory.is_relative_to(private):
        raise ValueError("Choose a directory outside Noctiflux data")
    entries = []
    with os.scandir(directory) as listing:
        for entry in listing:
            if entry.name.startswith(".") and not show_hidden:
                continue
            path = Path(entry.path)
            try:
                target = path.resolve(strict=True) if entry.is_symlink() else path
                if target.is_relative_to(private):
                    continue
                folder = entry.is_dir()
                if folder or entry.is_file():
                    entries.append({"name": entry.name, "path": str(path), "directory": folder})
            except (OSError, RuntimeError):
                continue
    entries.sort(key=lambda entry: (not entry["directory"], entry["name"].casefold(), entry["name"]))
    return {"path": str(directory), "parent": str(directory.parent) if directory.parent != directory else None,
            "selectable": not private.is_relative_to(directory), "entries": entries}


def manual_upload_name(name):
    safe = re.sub(r"[^a-zA-Z0-9._]+", "", name).lstrip(".")
    if not safe or len(safe) > 255:
        raise ValueError("Choose a file with a valid filename")
    return safe


def upload_filename_keys(name):
    # Hex keys keep filename comparison independent of the database collation.
    return name.encode("utf-8").hex(), name.casefold().encode("utf-8").hex()


def backfill_manual_upload_names(con):
    existing = con.execute("""SELECT DISTINCT j.id, j.name
        FROM audit_events a JOIN jobs j ON j.id=a.object_key
        WHERE a.kind='Library file' AND a.action='manually-add' AND a.actor_type='user'
        AND j.name IS NOT NULL
        AND NOT EXISTS(SELECT 1 FROM job_sources s WHERE s.job=j.id)""").fetchall()
    con.executemany("INSERT OR IGNORE INTO manual_upload_names VALUES(?,?,?)",
                    [(job, *upload_filename_keys(name)) for job, name in existing])


def setup_manual_upload_names(con):
    if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                       (MANUAL_UPLOAD_NAMES_TABLE,)).fetchone():
        con.execute(MANUAL_UPLOAD_NAMES_SCHEMA)
        backfill_manual_upload_names(con)


def reserve_manual_upload_name(con, job, folder, name):
    # The uploaded bytes already exist, so their name can probe the volume's case behavior.
    try:
        case_insensitive = (folder / "INPUT").samefile(folder / "input")
    except FileNotFoundError:
        case_insensitive = False
    column = "folded_key" if case_insensitive else "exact_key"
    while True:
        exact_key, folded_key = upload_filename_keys(name)
        filename_key = folded_key if case_insensitive else exact_key
        collision = con.execute(f"SELECT 1 FROM manual_upload_names WHERE {column}=? LIMIT 1",
                                (filename_key,)).fetchone()
        if not collision:
            con.execute("INSERT INTO manual_upload_names VALUES(?,?,?)", (job, exact_key, folded_key))
            return name
        stem, separator, extension = name.rpartition(".")
        extension = separator + extension if extension else ""
        name = (stem if separator else name) + datetime.now().strftime("_%I%M%S") + extension
        if len(name) > 255:
            raise ValueError("Choose a shorter filename to resolve the upload collision")


def manual_variable_value(text):
    if not isinstance(text, str):
        raise ValueError("Custom variables entered in the console must be text")
    boolean = text.lower()
    if boolean in ("true", "false"):
        return boolean == "true"
    if re.fullmatch(r"[0-9]+", text):
        digits = text.lstrip("0") or "0"
        number = int(digits) if len(digits) <= 10 else 2**31
        if number > 2**31 - 1:
            raise ValueError("A custom variable exceeds the supported integer range")
        return number
    if re.fullmatch(r"[0-9]+\.[0-9]+", text):
        return manual_decimal(text)
    return text


def manual_decimal(text):
    try:
        packed = struct.pack("!f", float(text))
    except OverflowError as error:
        raise ValueError("A custom variable exceeds the supported decimal range") from error
    number = struct.unpack("!f", packed)[0]
    if number == float("inf"):
        raise ValueError("A custom variable exceeds the supported decimal range")
    # Keep the shortest decimal that round-trips through the reference's single.
    for precision in range(1, 9):
        candidate = float(format(number, f".{precision}g"))
        try:
            if struct.pack("!f", candidate) == packed:
                return candidate
        except OverflowError:
            continue
    return float(format(number, ".9g"))

def console_variables(value):
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("Expected custom variables to be an object")
    return {key: manual_variable_value(text) for key, text in value.items()}


def encode_variables(value):
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("Expected custom variables to be an object")
    return json.dumps(value, allow_nan=False)


def new_manual_file(data, path, staged, directory, include_neighbors):
    metadata = folder_input.folder_candidate(directory, path.name)
    is_folder = metadata is not None
    if metadata is None:
        metadata = library_inputs.stat_child(directory, path.name)
    if not is_folder and not stat.S_ISREG(metadata.st_mode):
        raise ValueError("Choose a regular file or directory")
    if isinstance(directory, Path) and not is_folder:
        current = library_inputs.current_file_stat(directory, path.name)
        if native_files.identity(current) != native_files.identity(metadata):
            raise ValueError("Source changed while queueing the file")
        metadata = current
    key = uuid.uuid4().hex
    folder = data / key
    folder.mkdir()
    staged.append(folder)
    with ExitStack() as scope:
        parent = library_inputs.directory_stat(directory)
        facts = {
            "root": str(path.parent), "relative": path.name,
            "signature": native_files.signature(metadata),
            "directories": [native_files.identity(parent)], "siblings": {},
        }
        if include_neighbors and not is_folder:
            facts = native_files.provenance(path.parent,path.name,metadata)
        if is_folder:
            root_stamp = native_files.signature(metadata) if folder_input.directory_link(metadata) else None
            location = None
            if root_stamp is None:
                handle = library_inputs.open_child(directory, path.name, scope)
            else:
                handle, location = folder_input.open_linked_root(directory, path, path.parent, root_stamp, scope,
                                                                 excluded=data.resolve())
                metadata = library_inputs.directory_stat(handle)
                facts["signature"] = native_files.signature(metadata)
                facts["folder_root_link"] = root_stamp
                facts["folder_root_parent"] = native_files.identity(parent)
            links = {}
            entries, _ = folder_input.inventory_and_size(handle, links=links)
            with (folder / "input").open("xb") as target:
                folder_input.write_snapshot(handle, entries, target)
            facts.update(input_type="folder", entries=entries)
            if links or root_stamp is not None:
                facts.update(folder_links=links, folder_size=folder_input.measured_folder_size(
                    handle, path.parent, entries, links, relative=path.name, location=location))
            after_copy = library_inputs.directory_stat(handle)
            if root_stamp is None:
                current = library_inputs.stat_child(directory, path.name)
            elif folder_input.checked_root(directory, path, path.parent, root_stamp, handle, excluded=data.resolve()):
                current = after_copy
            else:
                raise ValueError("Linked folder changed while queueing the file")
        else:
            source = scope.enter_context(library_inputs.open_file(directory, path.name, facts["signature"]))
            handle = source.fileno()
            with (folder / "input").open("xb") as target:
                shutil.copyfileobj(source, target, length=1024 * 1024)
            after_copy = os.fstat(handle)
            current = library_inputs.current_file_stat(directory, path.name)
        if (native_files.signature(current) != facts["signature"] or
                native_files.signature(after_copy) != facts["signature"]):
            raise ValueError("Source changed while queueing the file")
        times = {
            "created_ns": native_files.creation_ns(metadata, handle), "modified_ns": metadata.st_mtime_ns,
            "folder_created_ns": native_files.creation_ns(parent, directory), "folder_modified_ns": parent.st_mtime_ns,
            "link_count": metadata.st_nlink,
        }
        facts.update(times)
    return key, path, facts, times


def assign_manual_agent(con, job, target):
    if target:
        con.execute("INSERT INTO reprocess_queue VALUES(?,0,?)", (job, target))


def add_manual(con, data, raw_paths, plan, target, variables, log):
    if not isinstance(raw_paths, list) or not raw_paths:
        raise ValueError("No items")
    variables = encode_variables(variables)
    paths = list(dict.fromkeys(manual_source(path, data.resolve()) for path in raw_paths))
    staged, resources = [], []
    definition = json.loads(plan[1])
    include_neighbors = native_files.needs_provenance(definition, include_optional=True)
    folder_cleanup = native_files.source_folder_models(definition)
    try:
        for path in paths:
            if isinstance(path, str):
                key = uuid.uuid4().hex
                folder = data / key
                folder.mkdir()
                staged.append(folder)
                (folder / "input").write_bytes(path.encode("utf-8"))
                resources.append((key, path, None, None))
                continue
            if not path.exists():
                raise ValueError(f"File not found: {path}")
            with library_inputs.parent_directory(path.parent) as directory:
                queued = new_manual_file(data, path, staged, directory, include_neighbors)
                native_files.capture_source_folder_trees(queued[2], folder_cleanup)
                resources.append(queued)
        with con:
            con.execute("BEGIN IMMEDIATE")
            if target:
                agents.require_registered(con, target)
            for key, path, facts, times in resources:
                is_url = facts is None
                name, relative = (path, "") if is_url else (path.name, path.name)
                con.execute("INSERT INTO jobs VALUES(?,?,?,?,'Queued','','')", (key, name, *plan))
                con.execute("INSERT INTO job_sources(job,path,relative,source_times) VALUES(?,?,?,?)",
                            (key, str(path), relative, json.dumps(times) if times is not None else None))
                if is_url:
                    con.execute("INSERT INTO original_size_overrides VALUES(?,0)", (key,))
                else:
                    con.execute("INSERT INTO job_provenance(job,facts) VALUES(?,?)", (key, json.dumps(facts)))
                    if "folder_size" in facts:
                        con.execute("UPDATE report_jobs SET input_bytes=? WHERE job=?", (facts["folder_size"], key))
                assign_manual_agent(con, key, target)
                if variables is not None:
                    con.execute("INSERT INTO job_run_variables VALUES(?,?)", (key, variables))
                log(con, key, "manually-add")
    except BaseException:
        for folder in staged:
            shutil.rmtree(folder, ignore_errors=True)
        raise
    return len(resources)


def enqueue_library_file(con, data, wake, filename, library_uid, log):
    """Find a watched source and enqueue it using the normal library snapshot and delivery rules."""
    if not isinstance(filename,str) or not filename.strip() or "\x00" in filename:
        raise ValueError("Filename not set")
    requested = Path(filename)
    if ".." in requested.parts:
        raise ValueError("Invalid source path")
    data = data.resolve()
    alias = requested.parent.resolve() / requested.name if requested.is_absolute() else None
    rows = con.execute("SELECT id,path,options,revision FROM libraries WHERE enabled=1 ORDER BY id").fetchall()
    for library, location, raw, revision in rows:
        options = json.loads(raw)
        if library_uid and options.get("library_uid") != library_uid:
            continue
        root = Path(location)
        if alias:
            if not alias.is_relative_to(root) or alias == root:
                continue
            relative = alias.relative_to(root)
        else:
            relative = requested
        if relative.anchor or relative == Path("."):
            continue
        name = relative.as_posix()
        parts = native_files.relative_parts(name)
        path = root.joinpath(*parts)
        if path.is_relative_to(data) or data.is_relative_to(path):
            continue
        with ExitStack() as scope:
            try:
                parent = scope.enter_context(library_inputs.parent_directory(root, parts[:-1]))
                if options.get("input_type") == "folder":
                    metadata = folder_input.folder_candidate(parent, parts[-1])
                    if metadata is None:
                        continue
                else:
                    metadata = library_inputs.stat_child(parent, parts[-1])
                    if not stat.S_ISREG(metadata.st_mode):
                        continue
                key = libraries.enqueue(con, data, wake, library, revision, name, parent,
                                        parts[-1], metadata, expected_uid=options.get("library_uid"),
                                        on_added=log)
            except (FileNotFoundError, NotADirectoryError):
                continue
            if key:
                return key
            # A periodic scan may have inserted the same source while this request staged data.
            with con:
                con.execute("BEGIN IMMEDIATE")
                row = con.execute("""SELECT l.job_id FROM library_files l JOIN jobs j ON j.id=l.job_id
                                     JOIN library_queue q ON q.job_id=j.id
                                     WHERE l.library_id=? AND l.relative_path=? AND q.library_uid=?""",
                                  (library,name,options.get("library_uid"))).fetchone()
                if row:
                    log(con,row[0])
                    return row[0]
    raise ValueError(f"No library found for file: {filename}")


def refresh_input_snapshot(folder, stamp, fingerprint, write_snapshot, *, expected_size=None):
    template = folder / "input"
    receipt = folder / "reprocess-input.json"
    try:
        current = template.stat(follow_symlinks=False)
        if not stat.S_ISREG(current.st_mode):
            raise ValueError("Expected a regular library snapshot")
    except FileNotFoundError:
        current = None
    try:
        saved = json.loads(receipt.read_text(encoding="utf-8"))
    except FileNotFoundError:
        saved = None
    except (UnicodeError, json.JSONDecodeError):
        saved = {}
    if current is not None and (expected_size is None or current.st_size == expected_size):
        if saved is None and stamp == fingerprint:
            return False
        if (isinstance(saved, dict) and saved.get("source") == stamp
                and saved.get("snapshot") == native_files.signature(current).rsplit(":",1)[0]):
            return False

    with NamedTemporaryFile(prefix=".reprocess-input-", dir=folder, delete=False) as writer:
        staged = Path(writer.name)
        try:
            write_snapshot(writer)
            writer.flush()
            os.fsync(writer.fileno())
            copied = os.fstat(writer.fileno())
            writer.close()
            # The receipt also covers a crash after replacement and before the queue transaction commits.
            libraries.save_receipt(receipt, dict(source=stamp, snapshot=native_files.signature(copied).rsplit(":",1)[0]))
            if os.name == "nt":
                from windows_files import replace_receipt

                replace_receipt(staged, template)
            else:
                staged.replace(template)
                with native_files.directory_fd(folder) as parent:
                    os.fsync(parent)
        finally:
            writer.close()
            staged.unlink(missing_ok=True)
    return True


def folder_reprocess_input(data, candidate, parent, source_root, path, metadata, stack, fingerprint, *, expected=None):
    link = native_files.signature(metadata) if folder_input.directory_link(metadata) else None
    location = None
    if link:
        directory, location = folder_input.open_linked_root(parent, path, source_root, link, stack, excluded=data)
    elif folder_input.physical_directory(metadata):
        directory = library_inputs.open_child(parent, path.name, stack)
        if native_files.identity(library_inputs.directory_stat(directory)) != native_files.identity(metadata):
            raise ValueError("Source folder changed during Reprocess")
    else:
        raise ValueError("Expected a watched folder")

    observed = library_inputs.directory_stat(directory)
    stamp = native_files.signature(observed)
    if expected is not None:
        if bool(link) != bool(expected.get("folder_root_link")):
            raise ValueError("Source folder entry type changed since discovery")
        if link and native_files.identity(library_inputs.directory_stat(parent)) != expected.get("folder_root_parent"):
            raise ValueError("Source folder link parent changed since discovery")
    links = {}
    entries, size = folder_input.inventory_and_size(directory, links=links)
    signature = stamp + ":" + folder_input.fingerprint(entries)
    if link:
        signature += ":" + link

    def snapshot(output):
        folder_input.write_snapshot(directory, entries, output)
        if link:
            matches = folder_input.checked_root(parent, path, source_root, link, directory, excluded=data)
        else:
            current = folder_input.entry_info(parent, path.name)
            matches = current is not None and native_files.signature(current) == stamp
        if not matches:
            raise ValueError("Source folder changed while refreshing the library snapshot")

    refreshed = dict(root=str(source_root), relative=candidate.relative, input_type="folder",
                     entries=entries, signature=stamp)
    if links or link:
        size = folder_input.measured_folder_size(directory, source_root, entries, links,
                                                 relative=candidate.relative, location=location)
        refreshed.update(folder_links=links, folder_size=size)
    if link:
        refreshed.update(folder_root_link=link, folder_root_parent=native_files.identity(library_inputs.directory_stat(parent)))
    plan = json.loads(candidate.steps)
    native_files.capture_source_folder_trees(refreshed, native_files.source_folder_models(plan))
    folder = data / uuid.UUID(candidate.job).hex
    changed = refresh_input_snapshot(folder, signature, fingerprint, snapshot)
    return signature, observed, directory, size, json.dumps(refreshed), changed


def prepare_library_reprocess(con, data, candidate, *, first_attempt=False, cleaned_replacement=None):
    key = candidate.job
    tracked = libraries.tracked_source(con, key)
    if tracked is None:
        return None
    root, fingerprint = str(tracked.root), tracked.signature
    facts = json.loads(candidate.provenance) if candidate.provenance else None
    if facts and (facts["root"], facts["relative"]) != (root, candidate.relative):
        return None
    try:
        parts = native_files.relative_parts(candidate.relative)
        if str(Path(root).joinpath(*parts)) != candidate.source_path:
            return None
        with ExitStack() as stack:
            try:
                base = stack.enter_context(library_inputs.parent_directory(root))
                if facts and "directories" in facts:
                    parent = native_files.verified_source_directories(base, parts[:-1], facts["directories"], stack)[-1]
                else:
                    parent = base
                    for component in parts[:-1]:
                        parent = library_inputs.open_child(parent, component, stack)
                if cleaned_replacement:
                    from native_move import forget_cleaned_replacement

                    part, signature = cleaned_replacement
                    if not facts or signature != facts["signature"] or isinstance(parent, Path):
                        return None
                    forget_cleaned_replacement(parent, parts[-1], str(uuid.UUID(key)), part, signature)
                if isinstance(parent, Path):
                    from windows_files import extended_path

                    found = os.lstat(extended_path(library_inputs.child_path(parent, parts[-1])))
                else:
                    found = library_inputs.stat_child(parent, parts[-1])
            except FileNotFoundError:
                from native_job_logs import keep_retired_logs
                from public_files import missing_retry_logs

                logs = missing_retry_logs(con, key)
                retire(con, key, lambda *_: None)
                if logs:
                    keep_retired_logs(con, key, logs)
                return None
            if facts and facts.get("input_type") == "folder":
                stamp, observed, handle, size, provenance, changed = folder_reprocess_input(
                    data, candidate, parent, Path(root), Path(candidate.source_path), found, stack, fingerprint,
                    expected=facts if first_attempt else None)
            else:
                if not stat.S_ISREG(found.st_mode):
                    return None
                source = stack.enter_context(library_inputs.open_file(parent, parts[-1]))
                handle = source.fileno()
                observed = os.fstat(handle)
                if native_files.identity(found) != native_files.identity(observed):
                    return None
                stamp = native_files.signature(observed)
                size = observed.st_size

                def snapshot(output):
                    shutil.copyfileobj(source, output, 1024 * 1024)
                    if (output.tell() != size or native_files.signature(os.fstat(handle)) != stamp
                            or native_files.identity(library_inputs.stat_child(parent, parts[-1])) != native_files.identity(observed)):
                        raise ValueError("Source changed while refreshing the library snapshot")

                # A scanned file that has no working copy yet gets one after the claim, outside this transaction.
                copy_pending = (libraries.copy_pending(candidate.source_times)
                                and not (data / uuid.UUID(key).hex / "input").exists())
                changed = False if copy_pending else refresh_input_snapshot(
                    data / uuid.UUID(key).hex, stamp, fingerprint, snapshot, expected_size=size)
                provenance = candidate.provenance
                plan = json.loads(candidate.steps)
                backfill_source = facts is None and native_files.needs_script_source(plan)
                refresh_facts = (stamp != fingerprint and facts or
                                 (stamp != fingerprint or candidate.updated_flow is not None)
                                 and native_files.needs_provenance(plan, include_optional=True))
                if backfill_source or refresh_facts:
                    options = json.loads(candidate.library_options or "{}")
                    refreshed = native_files.provenance(root, candidate.relative, observed,
                        with_siblings=True,
                        with_ancestors=options.get("completion")=="delete_folder"
                                       or native_files.needs_source_folder_ancestors(plan))
                    native_files.capture_source_folder_trees(refreshed, native_files.source_folder_models(plan))
                    provenance = json.dumps(refreshed)
            current_folder = facts and facts.get("input_type") == "folder"
            if stamp == fingerprint and (not current_folder or json.loads(provenance) == facts):
                if provenance is not None and provenance != candidate.provenance:
                    con.execute("""INSERT INTO job_provenance(job,facts) VALUES(?,?)
                                ON CONFLICT(job) DO UPDATE SET facts=excluded.facts""", (key, provenance))
                if changed:
                    con.execute("UPDATE report_jobs SET input_media=NULL WHERE job=?", (key,))
                return candidate._replace(input_bytes=size, provenance=provenance,
                                          input_media=None if changed else candidate.input_media)
            parent_stat = library_inputs.directory_stat(parent)
            times = json.dumps(dict(created_ns=native_files.creation_ns(observed,handle),
                modified_ns=observed.st_mtime_ns, link_count=observed.st_nlink, mode=observed.st_mode,
                folder_created_ns=native_files.creation_ns(parent_stat,parent),
                folder_modified_ns=parent_stat.st_mtime_ns,
                **({libraries.COPY_PENDING: stamp} if libraries.copy_pending(candidate.source_times) else {})))
    except (OSError, ValueError):
        return None
    con.execute("UPDATE library_files SET signature=? WHERE job_id=? AND library_id=? AND relative_path=?",
                (stamp, key, candidate.library_id, tracked.index_path))
    con.execute("UPDATE job_sources SET source_times=? WHERE job=?", (times,key))
    if provenance is not None:
        con.execute("""INSERT INTO job_provenance(job,facts) VALUES(?,?)
                    ON CONFLICT(job) DO UPDATE SET facts=excluded.facts""", (key,provenance))
    con.execute("UPDATE report_jobs SET input_media=NULL WHERE job=?", (key,))
    return candidate._replace(input_bytes=size, input_media=None, source_times=times, provenance=provenance)


def remove_source(con, key, data):
    row = con.execute("SELECT path FROM job_sources WHERE job=?", (key,)).fetchone()
    if not row:
        # Browser uploads own a private snapshot, which retirement reaps after commit.
        return con.execute("SELECT 1 FROM manual_upload_names WHERE job=?", (key,)).fetchone() is not None
    raw = Path(row[0])
    if not raw.is_absolute() or ".." in raw.parts or raw.is_relative_to(data.resolve()):
        raise ValueError("Invalid recorded source")
    facts = libraries.job_provenance(con, key) or {}
    if facts.get("input_type") == "folder":
        raise ValueError("Source is a directory")
    expected = facts.get("signature")
    if not expected:
        row = con.execute("SELECT signature FROM library_files WHERE job_id=?", (key,)).fetchone()
        expected = row[0] if row else None
    if not expected:
        raise ValueError("No saved source identity")
    if ":" not in expected:
        raise ValueError("Invalid saved source identity")
    try:
        with recycle_bin.for_job(con, key), library_inputs.parent_directory(raw.parent) as parent:
            if isinstance(parent, Path):
                with library_inputs.open_file(parent, raw.name, expected, delete=True) as source:
                    recycle_bin.discard_open(source, raw, "Deleted from the file list")
            else:
                native_files.remove_verified(parent, raw.name, expected, logical=raw, reason="Deleted from the file list")
    except FileNotFoundError:
        # With its folder still there, the file is already gone. A missing folder may be an unmounted disk.
        if not raw.parent.is_dir():
            raise
    return True


def retire(con, key, log):
    from failure_flows import discard_assignment

    discard_assignment(con,key)
    con.execute("INSERT OR IGNORE INTO retired_job_snapshots VALUES(?)", (key,))
    con.execute("DELETE FROM task_runs WHERE job=? AND status='Pending'",(key,))
    con.execute("DELETE FROM failure_runs WHERE job=? AND status='Pending'",(key,))
    for table, column in JOB_ASSOCIATIONS:
        con.execute(f"DELETE FROM {table} WHERE {column}=?", (key,))
    con.execute("DELETE FROM jobs WHERE id=?", (key,))
    log(con, key)


def delete(con, data, keys, disk, log):
    failed = False
    if not disk:
        with con:
            con.execute("BEGIN IMMEDIATE")
            selected = [(key,con.execute("SELECT status FROM jobs WHERE id=?", (key,)).fetchone())
                        for key in keys if not libraries.is_replaced(con, key)]
            if any(row and row[0] in ("Running","Stopping") for _,row in selected):
                raise Busy("Stop running jobs before deleting their records")
            for key, row in selected:
                if row:
                    retire(con, key, log)
    else:
        # Each source removal is independent. Preserve the job and retained bytes if its source cannot be removed.
        for key in keys:
            with con:
                con.execute("BEGIN IMMEDIATE")
                if libraries.is_replaced(con, key):
                    continue
                row = con.execute("SELECT status FROM jobs WHERE id=?", (key,)).fetchone()
                if not row:
                    continue
                if row[0] in ("Running","Stopping"):
                    failed = True
                    continue
                try:
                    removed = remove_source(con, key, data)
                except (OSError, ValueError) as error:
                    logging.warning("Could not delete source of job %s: %s", key, error)
                    failed = True
                    continue
                if removed:
                    retire(con, key, log)
                else:
                    failed = True
    pending = reap(con, data)
    if disk and pending.intersection(keys):
        failed = True
    return "Not all the files could be deleted.\nSee the log for more information." if failed else None
