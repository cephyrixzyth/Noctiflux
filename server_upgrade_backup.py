"""Save the current database before installing a newer server schema."""

from contextlib import closing
import logging
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import time
from zipfile import ZipFile

import credential_store
import maintenance
import server_backups
import server_database_switch
import server_restore


TABLE = "server_schema_version"
GENERATION = 2
STARTUP_COPY = "sqlite-startup.zip"
SCHEMA = (f"CREATE TABLE {TABLE}(id INTEGER PRIMARY KEY CHECK(id=1), version TEXT NOT NULL, "
          "generation INTEGER NOT NULL)")


def setup(con):
    con.execute(SCHEMA.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))
    con.execute(f"INSERT OR IGNORE INTO {TABLE}(id,version,generation) VALUES(1,?,?)",
                (maintenance.VERSION, GENERATION))


def current(con):
    row = con.execute(f"SELECT version,generation FROM {TABLE} WHERE id=1").fetchone()
    newest = maintenance.VERSION if not row or maintenance.components(row[0]) < maintenance.components(
        maintenance.VERSION) else row[0]
    generation = max(row[1], GENERATION) if row else GENERATION
    if row == (newest, generation):
        return
    con.execute(f"""INSERT INTO {TABLE}(id,version,generation) VALUES(1,?,?)
        ON CONFLICT(id) DO UPDATE SET version=excluded.version,generation=excluded.generation""",
               (newest, generation))


def snapshot(data, config, previous):
    if config and server_database_switch.skip_upgrade_backup(data):
        return
    server_backups.snapshot_archive(data, "Upgrade", time.time(), config=config, previous=previous)


def rolling_sqlite(data):
    folder = server_database_switch.state_folder(data, create=True)
    with TemporaryDirectory(prefix="startup-", dir=folder) as scratch:
        path = Path(scratch)
        database, archive = path / "queue.sqlite", path / STARTUP_COPY
        server_backups.snapshot_database(data, database)
        with ZipFile(archive, "x") as package:
            package.write(database, database.name)
            key = credential_store.key_path(database)
            if key.is_file():
                package.write(key, key.name)
        archive.chmod(0o600)
        with archive.open("rb") as copied:
            os.fsync(copied.fileno())
        target = folder / STARTUP_COPY
        if os.name == "nt":
            from windows_files import replace_receipt

            replace_receipt(archive, target)
        else:
            archive.replace(target)
        server_restore.sync_directory(folder)


def before_sqlite(data, *, startup_copy):
    path = data / "queue.sqlite"
    if not path.is_file():
        return
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as con:
        tables = {name for name, in con.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        if "flows" not in tables or "jobs" not in tables:
            return
        found = con.execute(f"SELECT version FROM {TABLE} WHERE id=1").fetchone() if TABLE in tables else None
        previous = found[0] if found else None
    if previous is None or maintenance.components(previous) < maintenance.components(maintenance.VERSION):
        snapshot(data, None, previous)
    if startup_copy:
        try:
            rolling_sqlite(data)
        except (OSError, sqlite3.Error, ValueError) as error:
            logging.getLogger(__name__).warning("Could not refresh the SQLite startup backup (%s)",
                                                type(error).__name__)


def before_external(data, config, manifest, cursor):
    tables = {name for kind, name, _, _ in manifest["schema"] if kind == "table"}
    row = None
    if TABLE in tables:
        cursor.execute(f"SELECT version,generation FROM {TABLE} WHERE id=1")
        row = cursor.fetchone()
    if row and row[1] >= GENERATION:
        return
    previous = row[0] if row else None
    snapshot(data, config, previous)
