"""Scheduled and manual snapshots of the Noctiflux server database."""

from contextlib import closing, contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import tempfile
import threading
import time
from uuid import uuid4
from zipfile import BadZipFile, ZIP_DEFLATED, ZipFile
import zlib

import backup
import credential_store
import maintenance


ID = re.compile(r"[0-9a-f]{32}\Z")
MANIFEST = "backup.json"
IMPORTED_METADATA_LIMIT = 64 * 1024
NO_STORE = {"Cache-Control": "no-store"}
COUNT_TABLES = {"files": "jobs", "flows": "flows", "libraries": "libraries"}
gate = threading.Lock()
changed = threading.Event()


class Busy(ValueError):
    pass


def setup(con):
    con.execute("""CREATE TABLE IF NOT EXISTS server_backup_settings(
        id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL, days INTEGER NOT NULL,
        keep_count INTEGER NOT NULL, last_attempt REAL, error TEXT)""")
    con.execute("INSERT OR IGNORE INTO server_backup_settings VALUES(1,0,1,10,NULL,NULL)")


def policy(con):
    enabled, days, count, attempt, error = con.execute(
        "SELECT enabled,days,keep_count,last_attempt,error FROM server_backup_settings WHERE id=1").fetchone()
    return dict(enabled=bool(enabled), frequencyDays=days, keep=count, lastAttempt=attempt, error=error)


def configure(con, obj):
    enabled, days, keep = obj.get("enabled"), obj.get("frequencyDays"), obj.get("keep")
    if type(enabled) is not bool or type(days) is not int or type(keep) is not int or not (
            1 <= days <= 3650 and 1 <= keep <= 1000):
        raise ValueError("Choose a frequency of 1–3650 days and a backup count of 1–1000")
    con.execute("""UPDATE server_backup_settings SET enabled=?,days=?,keep_count=?,error=NULL,last_attempt=NULL
                   WHERE id=1""", (enabled, days, keep))


def directory(data, *, create=False):
    path = data / "backups"
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    if path.is_symlink():
        raise ValueError("The backup folder must be a local directory")
    return path


def hold_folder(path):
    if os.name == "nt":
        from windows_files import hold_directory

        return hold_directory(path)
    return nullcontext()


@contextmanager
def open_archive(path):
    if os.name == "nt":
        from windows_files import hold_directory, open_regular

        with hold_directory(path.parent):
            fd = open_regular(path)
    else:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Invalid backup archive")
        yield source, info.st_size


def describe(source, size, key):
    with ZipFile(source) as archive:
        info = archive.getinfo(MANIFEST)
        if info.file_size > 4096:
            raise ValueError("Backup metadata is too large")
        record = json.loads(archive.read(info))
    return validate_record(record, size, key, ("Manual", "Automatic", "Upgrade"))


def validate_record(record, size, key, kinds):
    if not isinstance(record, dict) or record.get("id") != key or record.get("kind") not in kinds:
        raise ValueError("Unrecognized backup")
    created = record.get("created")
    if type(created) not in (int, float) or not 0 <= created < 253402300799:
        raise ValueError("Invalid backup date")
    version = record.get("version")
    if version is not None or record["kind"] not in ("Imported", "Upgrade"):
        maintenance.components(version)
    counts = {k: record.get("counts", {}).get(k) for k in COUNT_TABLES}
    if any(type(value) is not int or value < 0 for value in counts.values()):
        raise ValueError("Invalid backup counts")
    result = dict(id=key, kind=record["kind"], version=version, created=created, counts=counts, bytes=size)
    return result


def counts_for(con):
    return {key: con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for key, table in COUNT_TABLES.items()}


def staged_import(data, key):
    return directory(data, create=True) / (".importing-" + key)


@contextmanager
def open_saved(data, key):
    if not isinstance(key, str) or not ID.fullmatch(key):
        raise ValueError("Invalid backup")
    folder = directory(data)
    with hold_folder(folder):
        path = folder / (key + ".zip")
        if os.path.lexists(path):
            with open_archive(path) as (source, size):
                yield source, describe(source, size, key)
            return
        bundle = folder / key
        if bundle.is_symlink():
            raise ValueError("Invalid backup path")
        with open_archive(bundle / MANIFEST) as (meta, size):
            if size > IMPORTED_METADATA_LIMIT:
                raise ValueError("Backup metadata is too large")
            record = json.load(meta)
        with open_archive(bundle / "archive.zip") as (source, size):
            if record.get("bytes") != size:
                raise ValueError("The imported archive size changed")
            yield source, validate_record(record, size, key, ("Imported",))


def list_backups(data):
    records = []
    folder = directory(data)
    if not folder.exists():
        return records
    with hold_folder(folder):
        keys = {item.name.removesuffix(".zip") for item in folder.iterdir()}
    for key in keys:
        if not ID.fullmatch(key):
            continue
        try:
            with open_saved(data, key) as (_, record):
                records.append(record)
        except (OSError, ValueError, TypeError, AttributeError, BadZipFile, KeyError, RuntimeError, zlib.error):
            continue
    return sorted(records, key=lambda row: (row["created"], row["id"]), reverse=True)


def next_due(settings, records):
    if not settings["enabled"]:
        return None
    if not records:
        return 0
    recent = datetime.fromtimestamp(records[0]["created"], timezone.utc)
    midnight = recent.replace(hour=0, minute=0, second=0, microsecond=0)
    return (midnight + timedelta(days=settings["frequencyDays"])).timestamp()


def details(con, data):
    settings = policy(con)
    records = list_backups(data)
    return dict(settings=settings, backups=records, nextDue=next_due(settings, records), busy=gate.locked())


def snapshot_database(data, destination, config=None):
    if config:
        import server_database

        server_database.export(config, destination, data / credential_store.KEY_NAME)
    else:
        backup.copy_database(data / "queue.sqlite", destination)


def snapshot_archive(data, kind, now, *, config=None, previous=None):
    folder = directory(data, create=True)
    key = uuid4().hex
    destination = folder / (key + ".zip")
    with hold_folder(folder), tempfile.TemporaryDirectory(prefix=".building-", dir=folder) as staging:
        stage = Path(staging)
        snapshot = stage / "queue.sqlite"
        output = stage / "backup.zip"
        snapshot_database(data, snapshot, config)
        with closing(sqlite3.connect(snapshot.resolve().as_uri()+"?mode=ro", uri=True)) as con, ZipFile(output, "w", ZIP_DEFLATED) as archive:
            version = previous if kind == "Upgrade" else maintenance.VERSION
            record = dict(id=key, kind=kind, created=now, version=version, counts=counts_for(con))
            archive.writestr(MANIFEST, json.dumps(record))
            archive.write(snapshot, "queue.sqlite")
            key_file = credential_store.key_path(snapshot)
            if key_file.is_file():
                archive.write(key_file, credential_store.KEY_NAME)
        output.chmod(0o600)
        with output.open("rb") as completed:
            os.fsync(completed.fileno())
        os.link(output, destination)
        from server_restore import sync_directory

        sync_directory(folder)
    with open_saved(data, key) as (_, saved):
        return saved


def remove(data, record):
    folder = directory(data)
    key = record["id"]
    with hold_folder(folder):
        if record["kind"] == "Imported":
            bundle = folder / key
            with hold_folder(bundle):
                (bundle / "archive.zip").unlink()
                (bundle / MANIFEST).unlink()
            bundle.rmdir()
        else:
            (folder / (key + ".zip")).unlink()


def prune(data, records, count):
    for record in records[count:]:
        remove(data, record)


def run(con, data, *, manual=False, now=None):
    if not gate.acquire(blocking=False):
        if manual:
            raise Busy("A server backup is already running")
        return None
    try:
        if maintenance.draining.is_set():
            if manual:
                raise Busy("The server is preparing to restart")
            return None
        now = time.time() if now is None else now
        settings = policy(con)
        if not manual and not settings["enabled"]:
            return None
        records = list_backups(data)
        due = next_due(settings, records)
        if not manual and due > now:
            prune(data, records, settings["keep"])
            return None
        if not manual and settings["error"] and now - (settings["lastAttempt"] or 0) < 60:
            return None
        try:
            record = snapshot_archive(data, "Manual" if manual else "Automatic", now, config=getattr(con, "config", None))
            settings = policy(con)
            if settings["enabled"]:
                prune(data, list_backups(data), settings["keep"])
        except (OSError, sqlite3.Error, ValueError, BadZipFile) as error:
            logging.getLogger(__name__).warning("Backup failed: %s", error)
            with con:
                con.execute("UPDATE server_backup_settings SET last_attempt=?,error=? WHERE id=1",
                            (now, "Could not write or retain a server backup"))
            raise ValueError("Could not write or retain a server backup") from None
        with con:
            con.execute("UPDATE server_backup_settings SET last_attempt=?,error=NULL WHERE id=1", (now,))
        return record
    finally:
        gate.release()


def erase(data, key):
    if not isinstance(key, str) or not ID.fullmatch(key):
        raise ValueError("Invalid backup")
    with gate:
        try:
            with open_saved(data, key) as (_, record):
                pass
            remove(data, record)
        except (OSError, ValueError, TypeError, AttributeError, BadZipFile, KeyError, RuntimeError, zlib.error):
            raise ValueError("Backup unavailable") from None


def download(handler, data, key):
    if not ID.fullmatch(key):
        return handler.send_error(404)
    sent = False
    try:
        with open_saved(data, key) as (source, record):
            source.seek(0)
            sent = True
            handler.send_response(200)
            handler.send_header("Content-Type", "application/zip")
            handler.send_header("Content-Length", str(record["bytes"]))
            handler.send_header("Cache-Control", "no-store")
            handler.send_header("Content-Disposition", f'attachment; filename="noctiflux-backup-{key}.zip"')
            handler.end_headers()
            shutil.copyfileobj(source, handler.wfile)
    except (OSError, ValueError, TypeError, AttributeError, BadZipFile, KeyError, RuntimeError, zlib.error):
        if not sent:
            return handler.send_error(404)


def start(database, data):
    import backup_copies

    def work():
        while True:
            changed.clear()
            try:
                with closing(database()) as con:
                    if run(con, data):
                        backup_copies.changed.set()
            except (OSError, sqlite3.Error, ValueError) as error:
                logging.getLogger(__name__).warning("Scheduled backup could not finish: %s", error)
            changed.wait(30)

    threading.Thread(target=work, name="server-backups", daemon=True).start()
