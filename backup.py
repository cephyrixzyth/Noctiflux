"""Back up the SQLite database or the complete Noctiflux data directory."""
import argparse
import contextlib
import errno
import os
import shutil
import sqlite3
import stat
import tempfile
import zipfile
from pathlib import Path

import credential_store
import drop_tls

SERVER_SELECTION_DIRECTORY = ".database-provider"

@contextlib.contextmanager
def exclusive(data, *, operation="taking a cold backup"):
    # Hold the same advisory lock in the server and the offline backup command.
    with (data / ".server.lock").open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt

                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if not isinstance(exc, BlockingIOError) and not (os.name == "nt" and exc.errno == errno.EACCES):
                raise
            raise ValueError(f"Stop the Noctiflux server before {operation}") from exc
        yield


def backup(data, output):
    data, output = data.resolve(), output.resolve()
    if data in output.parents or not data.is_dir():
        raise ValueError("Choose an existing data directory and an archive outside it")
    import server_backups
    import server_database
    import server_database_switch

    with exclusive(data), tempfile.TemporaryDirectory(dir=output.parent) as temp:
        staged = Path(temp) / "backup.zip"
        configured, _ = server_database_switch.initial(data, os.environ.get(server_database.SERVER_CONNECTION))
        snapshot = None
        if configured:
            snapshot = Path(temp) / "queue.sqlite"
            server_backups.snapshot_database(data, snapshot, configured)
        else:
            with contextlib.closing(sqlite3.connect((data / "queue.sqlite").as_uri()+"?mode=ro", uri=True)) as con:
                credential_store.validate(con)
        with zipfile.ZipFile(staged, "x", zipfile.ZIP_DEFLATED) as z:
            if snapshot:
                z.write(snapshot, snapshot.name)
                key = credential_store.key_path(snapshot)
                if key.is_file():
                    z.write(key, key.name)
            for folder, directories, files in os.walk(data):
                if Path(folder) == data:
                    directories[:] = [name for name in directories
                                      if name not in (".restore", SERVER_SELECTION_DIRECTORY, "service-logs")]
                    if snapshot:
                        files = [name for name in files if name not in (
                            "queue.sqlite", "queue.sqlite-wal", "queue.sqlite-shm", "queue.sqlite-journal",
                            credential_store.KEY_NAME)]
                for name in files:
                    path = Path(folder) / name
                    if name != ".server.lock" and path.is_file() and not path.is_symlink():
                        z.write(path, path.relative_to(data))
        staged.chmod(0o600)
        os.link(staged, output)


def verify_database(db):
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise ValueError("Database verification failed")


@contextlib.contextmanager
def staged_database(output):
    """Publish a private, verified SQLite database after its writer succeeds."""
    output = output.expanduser().absolute()
    if output.exists() or output.is_symlink():
        raise ValueError("Choose a new path for the database copy")
    with tempfile.TemporaryDirectory(prefix=".noctiflux-db-copy-", dir=output.parent) as folder:
        staged = Path(folder) / "snapshot.sqlite"
        with contextlib.closing(sqlite3.connect(staged)) as dst:
            yield dst
            dst.commit()
            # The published snapshot is a single file even if the source uses WAL.
            dst.execute("PRAGMA journal_mode=DELETE")
            verify_database(dst)
        staged.chmod(0o600)
        os.link(staged, output)


def copy_database(source, output):
    """Publish a verified SQLite snapshot at a new path."""
    source = source.expanduser().resolve()
    if not source.is_file():
        raise ValueError("Choose an existing SQLite database to copy")
    with contextlib.closing(sqlite3.connect(source.as_uri()+"?mode=ro", uri=True, timeout=10)) as src:
        copy_connection(src, output)


def copy_connection(source, output):
    if not source.execute("SELECT 1 FROM sqlite_master WHERE type='table' LIMIT 1").fetchone():
        raise ValueError("The source database has no tables")
    sidecar = credential_store.key_path(output.expanduser().absolute())
    published = False
    try:
        with staged_database(output) as dst:
            source.backup(dst)
            if credential_store.requires_key(dst):
                key = credential_store.key_for(source)
                credential_store.validate(dst, key=key)
                credential_store.publish_key(sidecar, key)
                published = True
    except BaseException:
        if published:
            sidecar.unlink(missing_ok=True)
        raise


def reserved_windows_name(name):
    if hasattr(os.path, "isreserved"):
        return os.path.isreserved(name)
    return (Path(name).is_reserved() or name.endswith((".", " "))
            or any(ord(char) < 32 or char in ':*?"<>|' for char in name))


def restore(archive, target, *, exclude=()):
    exclude = frozenset(exclude) | {SERVER_SELECTION_DIRECTORY}
    if target.exists() or target.is_symlink():
        raise ValueError("Choose a new restore directory")
    with tempfile.TemporaryDirectory(dir=target.parent) as temp:
        dest = Path(temp)/"restore"
        dest.mkdir()
        with zipfile.ZipFile(archive) as z:
            if "queue.sqlite" not in z.namelist():
                raise ValueError("The backup is missing queue.sqlite")
            files = []
            for member in z.infolist():
                parts = member.filename.removesuffix("/").split("/")
                mode = stat.S_IFMT(member.external_attr >> 16)
                if (any(part in ("", ".", "..") for part in parts)
                        or "\\" in member.filename or ":" in parts[0]
                        or (os.name == "nt" and any(reserved_windows_name(part) for part in parts))
                        or mode not in (0, stat.S_IFREG, stat.S_IFDIR)):
                    raise ValueError("Invalid backup archive entry")
                if parts[0].casefold() not in exclude and not member.is_dir():
                    files.append((member, dest.joinpath(*parts)))
            if sum(member.file_size for member, _ in files) > shutil.disk_usage(dest).free:
                raise ValueError("Insufficient free space to extract the backup")
            for member, path in files:
                is_key = path == dest / credential_store.KEY_NAME
                if is_key and member.file_size != 32:
                    raise ValueError("Invalid plugin credential key in the backup")
                path.parent.mkdir(parents=True,exist_ok=True)
                if is_key:
                    with z.open(member) as source:
                        credential_store.publish_key(path, source.read())
                    continue
                with z.open(member) as src, path.open("xb") as out:
                    shutil.copyfileobj(src,out)
                if member.filename.casefold() == drop_tls.CERTIFICATE.as_posix():
                    path.chmod(0o600)
        drop_tls.context(dest)
        with contextlib.closing(sqlite3.connect((dest/"queue.sqlite").resolve().as_uri()+"?mode=ro",uri=True)) as db:
            verify_database(db)
            db.execute("SELECT id FROM flows LIMIT 1")
            db.execute("SELECT id FROM jobs LIMIT 1")
            credential_store.validate(db)
            from drop_retention import rebind_restored_uploads

            rebind_restored_uploads(db, dest)
        dest.rename(target)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    actions = {"backup": backup, "restore": restore, "copy-db": copy_database}
    p.add_argument("action", choices=actions)
    p.add_argument("source",type=Path)
    p.add_argument("target",type=Path)
    a = p.parse_args()
    try:
        actions[a.action](a.source,a.target)
    except (OSError, sqlite3.Error, ValueError, zipfile.BadZipFile) as error:
        p.exit(1, f"{error}\n")
