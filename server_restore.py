"""Stage server restores and apply them under the exclusive data lock."""

from contextlib import closing, contextmanager
import json
import logging
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
from uuid import UUID, uuid4
from zipfile import BadZipFile, ZipFile
import zlib

import audit_log
import backup
import credential_store
import drop_credits
import library_inputs
import maintenance
import server_backups
import server_database
import server_mysql
import server_mysql_restore
from server_mysql_runtime import Connection as MySQLConnection
from worker_updates import write_selection


LOG = logging.getLogger(__name__)
PROTECTED = frozenset((".server.lock", ".restore", backup.SERVER_SELECTION_DIRECTORY,
                       "backups", "service-logs", server_backups.MANIFEST))
DATABASE = frozenset(("queue.sqlite", "queue.sqlite-wal", "queue.sqlite-shm", "queue.sqlite-journal"))
METADATA = DATABASE | {credential_store.KEY_NAME}
SESSIONS = ("sessions", "oidc_sessions", "oidc_transactions", "drop_sessions", "drop_registrations", "drop_resets", "desk_visits",
            "forms_password_resets")


def directory(data):
    folder = data / ".restore"
    try:
        info = folder.lstat()
    except FileNotFoundError:
        return folder
    if (not stat.S_ISDIR(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError("The restore folder must be a local directory")
    return folder


def read_document(path):
    try:
        if os.name == "nt":
            from windows_files import (FILE_SHARE_DELETE, FILE_SHARE_READ, GENERIC_READ,
                                       OPEN_EXISTING, descriptor, open_handle)

            with library_inputs.parent_directory(path.parent) as folder:
                target = library_inputs.child_path(folder, path.name)
                handle = open_handle(target, GENERIC_READ, OPEN_EXISTING, directory=False,
                                     share=FILE_SHARE_READ | FILE_SHARE_DELETE)
                with os.fdopen(descriptor(handle, os.O_RDONLY), "rb") as source:
                    return json.load(source)
        return json.loads(path.read_text())
    except FileNotFoundError:
        return None


def state(data):
    folder = directory(data)
    return dict(available=maintenance.restart_supported,
                pending=(folder / "pending.json").exists(), last=read_document(folder / "last.json"))


def sync_directory(path):
    if os.name == "nt":
        # Windows uses write-through renames for publication. A normal directory
        # handle cannot be flushed with the Windows file-flush API.
        with library_inputs.parent_directory(path):
            return
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_document(path, document):
    if os.name == "nt":
        with library_inputs.parent_directory(path.parent):
            write_selection(path, document)
        return
    write_selection(path, document)
    sync_directory(path.parent)


def inspect(source, key):
    with ZipFile(source) as archive:
        names = archive.namelist()
        if server_backups.MANIFEST not in names:
            if key is not None:
                raise ValueError("Backup metadata is missing")
            return "full", None
        info = archive.getinfo(server_backups.MANIFEST)
        if info.file_size > 4096:
            raise ValueError("Backup metadata is too large")
        header = json.loads(archive.read(info))
        archive_id = header.get("id")
        if not isinstance(archive_id, str) or not server_backups.ID.fullmatch(archive_id):
            raise ValueError("Invalid backup identifier")
        if len(names) != len(set(names)) or any(
            name not in {"queue.sqlite", credential_store.KEY_NAME, server_backups.MANIFEST}
            for name in names
        ):
            raise ValueError("Invalid files in the online backup")
    record = server_backups.describe(source, 0, key if key is not None else archive_id)
    if maintenance.components(record["version"]) > maintenance.components(maintenance.VERSION):
        raise ValueError("Upgrade Noctiflux before restoring this newer backup")
    return "metadata", record


def verify_snapshot(candidate, counts):
    with closing(sqlite3.connect(candidate / "queue.sqlite")) as con:
        if server_backups.counts_for(con) != counts:
            raise ValueError("The backup does not match its record counts")


@contextmanager
def source_archive(data, key, stream, size, uploaded):
    if stream is None:
        with server_backups.open_saved(data, key) as (source, record):
            yield source, record
        return
    if size < 1 or size > shutil.disk_usage(uploaded).free:
        raise ValueError("The upload is empty or exceeds the available storage")
    with (server_backups.hold_folder(uploaded.parent), server_backups.hold_folder(uploaded),
          (uploaded / "archive.zip").open("x+b") as source):
        if os.name != "nt":
            os.fchmod(source.fileno(), 0o600)
        remaining = size
        while remaining:
            content = stream.read(min(remaining, 1024 * 1024))
            if not content:
                raise ValueError("The backup upload was incomplete")
            source.write(content)
            remaining -= len(content)
        source.flush()
        os.fsync(source.fileno())
        source.seek(0)
        yield source, None


def prepare_import(folder, ident, size, original, candidate):
    if original is None:
        with closing(sqlite3.connect(candidate / "queue.sqlite")) as con:
            counts = server_backups.counts_for(con)
    else:
        counts = original["counts"]
    record = dict(id=ident, kind="Imported", created=time.time(), bytes=size,
                  version=original["version"] if original else None, counts=counts)
    write_document(folder / server_backups.MANIFEST, record)
    sync_directory(folder.parent)


def prepare(candidate):
    env = {**os.environ, "NOCTIFLUX_DATA": str(candidate)}
    env.pop(server_database.SERVER_CONNECTION, None)
    result = subprocess.run([sys.executable, "-c", "import app; app.setup()"],
                            cwd=Path(__file__).resolve().parent, env=env, capture_output=True, timeout=120)
    if result.returncode:
        LOG.warning("Restore preflight failed: %s", result.stderr.decode(errors="replace")[-2500:])
        raise ValueError("Noctiflux could not start with this backup")
    with closing(sqlite3.connect(candidate / "queue.sqlite")) as con:
        with con:
            for table in SESSIONS:
                con.execute(f"DELETE FROM {table}")
            con.execute("DELETE FROM leases")
            con.execute("UPDATE jobs SET status='Queued',stage='' WHERE status IN ('Running','Stopping')")
        con.execute("PRAGMA journal_mode=DELETE")
        backup.verify_database(con)


def require_idle(con):
    if con.execute("SELECT 1 FROM jobs WHERE status IN ('Running','Stopping') LIMIT 1").fetchone():
        raise server_backups.Busy("Wait for active files to finish before restoring a backup")


def replacement_names(data, candidate, mode, *, external=False):
    names = set(METADATA)
    if mode == "full":
        names.update(path.name for path in data.iterdir() if path.name.casefold() not in PROTECTED)
        names.update(path.name for path in candidate.iterdir())
    if external:
        names = {name for name in names if name.casefold() not in DATABASE}
    if len({name.casefold() for name in names}) != len(names):
        raise ValueError("Restore paths differ only in letter case")
    return sorted(names)


def runtime_manifest(con):
    if isinstance(con, MySQLConnection):
        return server_mysql.manifest(con.connection)
    if isinstance(con, server_database.PostgresConnection):
        return server_database.read_manifest(con.connection)
    return None


def stage(con, data, actor, ip, *, key=None, stream=None, size=0, options=None):
    if not maintenance.restart_supported:
        raise server_backups.Busy("Restore requires a restartable server")
    if not server_backups.gate.acquire(blocking=False):
        raise server_backups.Busy("A backup or restore is already running")
    try:
        if maintenance.draining.is_set():
            raise server_backups.Busy("The server is preparing to restart")
        require_idle(con)
        manifest = runtime_manifest(con)
        database_id = manifest.get("database_id") if manifest is not None else None
        if manifest is not None and not database_id:
            raise ValueError("The server database does not have a restore identity")
        folder = directory(data)
        folder.mkdir(mode=0o700, exist_ok=True)
        ident = uuid4().hex
        work = folder / ident
        with server_backups.hold_folder(folder):
            work.mkdir(mode=0o700)
        candidate = work / "candidate"
        uploaded = None
        try:
            if stream is not None:
                staging = server_backups.staged_import(data, ident)
                with server_backups.hold_folder(staging.parent):
                    staging.mkdir(mode=0o700)
                uploaded = staging
            with source_archive(data, key, stream, size, uploaded) as (source, saved):
                expected_id = key if saved and saved["kind"] != "Imported" else None
                mode, original = inspect(source, expected_id)
                if options is not None:
                    raise ValueError("Restore options are not supported")
                backup.restore(source, candidate, exclude=PROTECTED)
                if original is not None:
                    verify_snapshot(candidate, original["counts"])
                prepare(candidate)
            replacement_names(data, candidate, mode, external=manifest is not None)
            document = dict(id=ident, phase="pending", mode=mode, source="upload" if stream is not None else key)
            if database_id is not None:
                document["database"] = database_id
            if database_id is not None or os.name == "nt":
                sync_tree(candidate)
                sync_directory(work)
            if uploaded is not None:
                prepare_import(uploaded, ident, size, original, candidate)
                document["imported"] = uploaded.stat().st_ino
            with maintenance.restart_lock:
                if maintenance.draining.is_set() or (folder / "pending.json").exists():
                    raise server_backups.Busy("The server is preparing to restart")
                pending = folder / "pending.json"
                try:
                    with con:
                        con.execute("BEGIN IMMEDIATE")
                        require_idle(con)
                        audit_log.observed(con, "System", ident, "Requested", "Backup restore", *actor, ip)
                        write_document(pending, document)
                        maintenance.draining.set()
                except BaseException:
                    pending.unlink(missing_ok=True)
                    maintenance.draining.clear()
                    raise
        except BaseException:
            if not (folder / "pending.json").exists():
                shutil.rmtree(work, ignore_errors=True)
                if uploaded is not None:
                    shutil.rmtree(uploaded, ignore_errors=True)
            raise
        return dict(id=ident, restartPending=True, bootId=maintenance.BOOT_ID)
    except (OSError, TypeError, AttributeError, KeyError, BadZipFile, RuntimeError, zlib.error,
            sqlite3.Error, subprocess.TimeoutExpired) as error:
        LOG.warning("Could not stage restore: %s", error)
        raise ValueError("Could not read or validate the backup archive") from error
    finally:
        server_backups.gate.release()


def move_entry(source, target):
    if os.name == "nt":
        from windows_files import move_write_through

        with library_inputs.parent_directory(source.parent), library_inputs.parent_directory(target.parent):
            move_write_through(source, target)
    else:
        source.rename(target)


def apply_plan(data, work, names):
    for name in names:
        current = data / name
        replacement = work / "candidate" / name
        if os.path.lexists(current):
            move_entry(current, work / "previous" / name)
        if replacement.exists():
            move_entry(replacement, current)


def rollback(data, work, document):
    discarded = work / "discarded"
    discarded.mkdir(exist_ok=True)
    old = set(document["original"])
    for name in document["names"]:
        current = data / name
        previous = work / "previous" / name
        if os.path.lexists(previous) or name not in old:
            if os.path.lexists(current):
                move_entry(current, discarded / name)
            if os.path.lexists(previous):
                move_entry(previous, current)
    for path in (discarded, work / "previous", data):
        sync_directory(path)


def settle_queue(con, data):
    queued = "SELECT j.id FROM jobs j WHERE j.status='Queued'"
    if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='drop_submissions'").fetchone():
        queued += f""" AND NOT EXISTS(SELECT 1 FROM drop_submissions waiting WHERE waiting.job=j.id
                                      AND waiting.digest LIKE '{drop_credits.WAITING_SOURCE_PREFIX}%')"""
    for (key,) in con.execute(queued).fetchall():
        snapshot = data / UUID(key).hex / "input"
        if snapshot.is_symlink() or not (snapshot.is_file() or snapshot.is_dir()):
            con.execute("UPDATE jobs SET status='Cancelled',stage=? WHERE id=?",
                        ("Input snapshot missing after restore", key))


def sync_tree(root):
    if os.name == "nt":
        from windows_files import GENERIC_WRITE, OPEN_EXISTING, descriptor, open_handle

        for _, _, files, folder in library_inputs.walk(root):
            for name in files:
                path = library_inputs.child_path(folder, name)
                handle = open_handle(path, GENERIC_WRITE, OPEN_EXISTING, directory=False)
                with os.fdopen(descriptor(handle, os.O_WRONLY), "wb") as stream:
                    os.fsync(stream.fileno())
        return
    for folder, _, entries in os.walk(root, topdown=False):
        directory = Path(folder)
        for file in entries:
            with (directory / file).open("rb") as handle:
                os.fsync(handle.fileno())
        sync_directory(directory)


def publish_import(data, work, document):
    for path in (work / "candidate", work / "previous", data):
        sync_directory(path)
    if document.get("imported"):
        staging = server_backups.staged_import(data, document["id"])
        published = staging.parent / document["id"]
        if staging.stat().st_ino != document["imported"] or os.path.lexists(published):
            raise ValueError("The imported archive could not be published")
        move_entry(staging, published)
        sync_directory(staging.parent)


def install(data, work, document, setup, database, reserve_filedrop=None):
    """Return whether runtime initialization still needs to run after publication."""
    apply_plan(data, work, document["names"])
    if database is None:
        with closing(sqlite3.connect(data / "queue.sqlite")) as con, con:
            settle_queue(con, data)
        setup()
        publish_import(data, work, document)
        return
    candidate = work / "candidate"
    with closing(database()) as con:
        if isinstance(con, MySQLConnection):
            path = candidate / "queue.sqlite"
            with closing(sqlite3.connect(path)) as snapshot, snapshot:
                settle_queue(snapshot, data)
            with server_mysql_restore.replacement(con, path, document):
                # The atomic rename must always find the synchronized files and catalog.
                publish_import(data, work, document)
            return True
        with con:
            server_database.install_restore(con, candidate, document)
            settle_queue(con, data)
            # A committed database must always find the synchronized files and catalog.
            publish_import(data, work, document)


def database_committed(database, document):
    expected = document.get("database")
    if database is None:
        if expected is not None:
            raise ValueError("A staged restore requires its original server database")
        return False
    with closing(database()) as con:
        manifest = runtime_manifest(con)
    if not expected or manifest is None or expected != manifest.get("database_id"):
        raise ValueError("The staged restore belongs to another database")
    return manifest.get("restore_id") == document["id"]


def finish_install(data, work, folder, document, database, *, restored):
    if not restored:
        rollback(data, work, document)
        discard_import(data, document)
    if database is not None:
        with closing(database()) as con:
            if isinstance(con, MySQLConnection):
                server_mysql_restore.cleanup(con, document, committed=restored)
    complete(folder, document, "Restored" if restored else "Rolled back")


def complete(folder, document, outcome):
    receipt = dict(id=document["id"], outcome=outcome, source=document["source"], time=time.time())
    if document.get("imported") and outcome == "Restored":
        receipt["backupId"] = document["id"]
    write_document(folder / "last.json", receipt)
    (folder / "pending.json").unlink()
    sync_directory(folder)


def discard_import(data, document):
    if document.get("imported"):
        key = document["id"]
        staging = server_backups.staged_import(data, key)
        for path in (staging, staging.parent / key):
            if path.is_dir() and not path.is_symlink() and path.stat().st_ino == document["imported"]:
                shutil.rmtree(path)
        sync_directory(staging.parent)


def clean_abandoned_imports(data, pending_id=None):
    folder = data / "backups"
    if folder.is_symlink() or not folder.is_dir():
        return
    for path in folder.glob(".importing-*"):
        key = path.name.removeprefix(".importing-")
        if not server_backups.ID.fullmatch(key) or key == pending_id or path.is_symlink():
            continue
        try:
            shutil.rmtree(path)
        except OSError:
            LOG.exception("Could not remove an interrupted backup upload")


def initialize(data, setup, *, database=None, reserve_filedrop=None):
    """Recover an interrupted switch, or install a staged restore with the server stopped."""
    folder = directory(data)
    pending = folder / "pending.json"
    document = read_document(pending)
    if document is None:
        clean_abandoned_imports(data)
        return setup()
    ident = document["id"]
    if not server_backups.ID.fullmatch(ident):
        raise ValueError("Invalid pending restore identifier")
    committed = database_committed(database, document)
    clean_abandoned_imports(data, ident)
    work = folder / ident
    last = read_document(folder / "last.json")
    if last and last["id"] == ident:
        pending.unlink()
        sync_directory(folder)
        return setup()
    if document["phase"] == "applying":
        if any(name in ("", ".", "..") or Path(name).name != name or name.casefold() in PROTECTED
               for name in document["names"]):
            raise ValueError("Invalid pending restore file list")
        finish_install(data, work, folder, document, database, restored=committed)
        return setup()
    if document["phase"] != "pending" or document["mode"] not in ("metadata", "full"):
        raise ValueError("Invalid pending restore state")

    candidate = work / "candidate"
    try:
        names = replacement_names(data, candidate, document["mode"], external=database is not None)
    except (ValueError, OSError):
        LOG.exception("Could not prepare the backup replacement file list.")
        discard_import(data, document)
        complete(folder, document, "Rolled back")
        return setup()
    (work / "previous").mkdir(exist_ok=True)
    if database is not None:
        sync_directory(work)
    document.update(phase="applying", names=names,
                    original=[name for name in names if os.path.lexists(data / name)])
    write_document(pending, document)
    restored = True
    try:
        needs_setup = install(data, work, document, setup, database, reserve_filedrop)
    except Exception:
        restored = database is not None and database_committed(database, document)
        needs_setup = True
        if not restored:
            LOG.exception("Restored data could not be opened. Recovering the previous installation.")
    finish_install(data, work, folder, document, database, restored=restored)
    if needs_setup:
        return setup()
