"""Copies of the server backups in a second folder, so that one lost disk does not take them all."""

from contextlib import closing, suppress
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import threading
import time
from zipfile import BadZipFile, ZipFile
import zlib

import file_server_settings
import maintenance
import server_backups


LOG = logging.getLogger(__name__)
TABLE = "server_backup_copies"
SCHEMA = f"""CREATE TABLE {TABLE}(id INTEGER PRIMARY KEY CHECK(id=1), folder TEXT NOT NULL, same_disk INTEGER NOT NULL,
        copies TEXT NOT NULL, copied REAL, attempted REAL, error TEXT)"""
# Made when the setting is saved and never again: when it is missing, the disk or share is not connected,
# and writing there would only fill the empty mount point.
FOLDER = "noctiflux-backups"
RETRY_SECONDS = 600
UNREADABLE = (ValueError, TypeError, AttributeError, KeyError, RuntimeError, BadZipFile, zlib.error)
changed = threading.Event()


def setup(con):
    con.execute(SCHEMA.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))


def policy(con):
    row = con.execute(f"SELECT folder,same_disk,copies,copied,attempted,error FROM {TABLE} WHERE id=1").fetchone()
    if row is None:
        return dict(folder="", sameDisk=False, copies={}, copied=None, attempted=None, error=None)
    folder, same_disk, copies, copied, attempted, error = row
    return dict(folder=folder, sameDisk=bool(same_disk), copies=json.loads(copies), copied=copied,
                attempted=attempted, error=error)


def details(con):
    current = policy(con)
    return dict(folder=current["folder"], subfolder=FOLDER, sameDisk=current["sameDisk"], count=len(current["copies"]),
                copied=current["copied"], checking=bool(current["folder"]) and current["attempted"] is None,
                error=current["error"])


def in_container():
    return os.environ.get("DOTNET_RUNNING_IN_CONTAINER", "").lower() in ("true", "1") or Path("/.dockerenv").is_file()


def check(root):
    """Refuse a folder whose disk is not there."""
    if not root.is_dir():
        raise ValueError("The second folder is not available. Check that its disk or share is connected.")
    if in_container() and root.stat().st_dev == Path("/").stat().st_dev:
        raise ValueError("The second folder is inside the container and would be lost with it. "
                         "Map a folder of the host to this path first.")


def prepare(con, raw, data):
    """Check and create the chosen folder. Answer what to store."""
    if not isinstance(raw, str) or len(raw) > 4096 or any(ord(character) < 32 for character in raw):
        raise ValueError("Enter the second folder using its absolute path")
    raw = raw.strip()
    if not raw:
        return None
    current = policy(con)
    try:
        if not Path(raw).is_absolute():
            raise ValueError("Enter the second folder using its absolute path")
        root = Path(raw).resolve()
        target = root / FOLDER
        data = data.resolve()
        if not file_server_settings.permitted_root(target, data):
            raise ValueError("Choose a second folder outside Noctiflux's own folders")
        check(root)
        target.mkdir(mode=0o700, exist_ok=True)
        if target.is_symlink():
            raise ValueError(f"{FOLDER} in the second folder must not be a link")
        with tempfile.TemporaryFile(dir=target) as probe:
            probe.write(b"noctiflux")
        return dict(folder=str(root), same_disk=target.stat().st_dev == data.stat().st_dev)
    except (OSError, RuntimeError, ValueError) as error:
        if raw == current["folder"]:
            # A disconnected disk must not block the other settings; the next copy reports it.
            return dict(folder=raw, same_disk=current["sameDisk"])
        if isinstance(error, OSError):
            raise ValueError(f"Noctiflux cannot write to the second folder ({error.strerror or 'unknown error'})") from None
        raise


def save(con, chosen):
    if chosen is None:
        con.execute(f"DELETE FROM {TABLE}")
        return
    current = policy(con)
    copies = current["copies"] if current["folder"] == chosen["folder"] else {}
    con.execute(f"""INSERT INTO {TABLE}(id,folder,same_disk,copies) VALUES(1,?,?,?) ON CONFLICT(id) DO UPDATE SET
        folder=excluded.folder,same_disk=excluded.same_disk,copies=excluded.copies,attempted=NULL,error=NULL""",
                (chosen["folder"], int(chosen["same_disk"]), json.dumps(copies)))


def file_name(key, created):
    return f"noctiflux-{datetime.fromtimestamp(created, timezone.utc):%Y-%m-%d-%H%M%S}-{key}.zip"


def copy(data, key, target):
    with server_backups.open_saved(data, key) as (source, record):
        if target.is_file() and not target.is_symlink() and target.stat().st_size == record["bytes"]:
            return
        partial = target.with_name(".copying-" + key)
        partial.unlink(missing_ok=True)
        try:
            # The archive holds the credential key, so nobody else may read it.
            fd = os.open(partial, os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
            with os.fdopen(fd, "w+b") as output:
                source.seek(0)
                shutil.copyfileobj(source, output, 1024 * 1024)
                output.flush()
                os.fsync(output.fileno())
                with ZipFile(output) as archive:
                    if archive.testzip() is not None:
                        raise BadZipFile("The copy is damaged")
            os.replace(partial, target)
        except BaseException:
            with suppress(OSError):
                partial.unlink(missing_ok=True)
            raise
    # Network shares often refuse to flush a folder.
    with suppress(OSError):
        from server_restore import sync_directory

        sync_directory(target.parent)


def sync(con, data, *, now=None):
    """Copy what the second folder lacks, then remove this server's oldest copies beyond the keep count."""
    now = time.time() if now is None else now
    # Leave no transaction open while a slow disk is written.
    with con:
        current, schedule = policy(con), server_backups.policy(con)
    if not current["folder"]:
        return
    recheck = current["attempted"] is None
    if current["error"] and not recheck and 0 <= now - current["attempted"] < RETRY_SECONDS:
        return
    copies = current["copies"]
    local = {row["id"]: row["created"] for row in server_backups.list_backups(data) if row["kind"] != "Imported"}
    known = sorted(({**copies, **local}).items(), key=lambda entry: (entry[1], entry[0]), reverse=True)
    kept = known[:schedule["keep"]] if schedule["enabled"] else known
    pending = [(key, created) for key, created in kept if key in local and (recheck or key not in copies)]
    stale = copies.keys() - dict(kept).keys()
    if not (pending or stale or recheck or current["error"]):
        return
    error, copied = None, current["copied"]
    try:
        root = Path(current["folder"])
        check(root)
        folder = root / FOLDER
        if folder.is_symlink() or not folder.is_dir():
            raise ValueError(f"The second folder no longer holds {FOLDER}. Check that its disk or share is connected. "
                             "If you replaced the disk, save these settings again.")
        for key, created in pending:
            try:
                copy(data, key, folder / file_name(key, created))
            except FileNotFoundError:
                if key in {row["id"] for row in server_backups.list_backups(data)}:
                    raise
                continue  # Deleted meanwhile.
            except UNREADABLE as failure:
                LOG.warning("Could not copy backup %s: %s", key, failure)
                error = "A backup could not be read back after copying. See the server log."
                continue
            copies[key], copied = created, now
        if error is None:
            for key in stale:
                (folder / file_name(key, copies[key])).unlink(missing_ok=True)
                del copies[key]
    except OSError as failure:
        error = f"Could not write to the second folder ({failure.strerror or 'unknown error'})"
    except ValueError as failure:
        error = str(failure)
    if error:
        LOG.warning("Backups were not copied: %s", error)
    with con:
        con.execute(f"UPDATE {TABLE} SET copies=?,copied=?,attempted=?,error=? WHERE id=1 AND folder=?",
                    (json.dumps(copies), copied, now, error, current["folder"]))


def start(database, data):
    # A thread of its own: a share that stops answering must not hold up the backups themselves.
    def work():
        while True:
            changed.clear()
            try:
                if not maintenance.draining.is_set():
                    with closing(database()) as con:
                        sync(con, data)
            except (OSError, sqlite3.Error, ValueError) as error:
                LOG.warning("Backup copies could not finish: %s", error)
            changed.wait(30)

    threading.Thread(target=work, name="server-backup-copies", daemon=True).start()
