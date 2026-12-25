"""Copy stopped Noctiflux Workshop database records between supported engines."""

import argparse
from contextlib import ExitStack, closing
import os
from pathlib import Path
import sqlite3
import stat
from tempfile import TemporaryDirectory
from uuid import UUID

from backup import exclusive
import former_names
import workshop_console
import workshop_console_oidc
import workshop_db
from workshop_service import initialize_schema


AUTH_COLUMNS = {
    "workshop_console_owner": ("id", "login", "salt", "digest"),
    "workshop_console_sessions": ("session_id", "expires", "policy"),
    "workshop_oidc_transactions": ("state", "browser", "nonce", "verifier", "callback", "policy", "expires"),
}
COLUMNS = {
    "uploads": ("id","name","created","expires","agent"),
    "tasks": ("id","kind","parameters","label","agent","created","state","result","error","occupying","progress","started","completed","original_name","cancel_requested"),
    "task_settings": ("kind","options"),
    "llm_providers": ("id","name","url","model","token","kind"),
    **AUTH_COLUMNS,
}
PAGE = 16


def server_connection(stack, settings):
    settings = settings.strip()
    if not settings:
        raise ValueError("Set the Workshop migration connection in the service environment")
    database = workshop_db.Database(None,settings)
    database.acquire()
    stack.callback(database.close)
    return stack.enter_context(closing(database.connect()))


def read_snapshot(source):
    if isinstance(source,workshop_db.Connection):
        source.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
    else:
        source.execute("BEGIN")


def schema(connection, *, source):
    former = {current:name for name,current in former_names.WORKSHOP_TABLES.items()}
    tables = {}
    for table,columns in COLUMNS.items():
        stored = table
        actual = workshop_db.table_columns(connection,table)
        if not actual and table in former:
            stored = former[table]
            actual = workshop_db.table_columns(connection,stored)
        if not actual:
            if source and table in ("uploads","tasks"):
                raise ValueError("Source database is missing the Workshop queue schema")
            continue
        if actual != set(columns):
            raise ValueError(f"Unsupported Workshop schema for {table}")
        tables[table] = stored
    return tables


def ensure_empty(destination, tables):
    for table,stored in tables.items():
        if destination.execute(f"SELECT 1 FROM {stored} LIMIT 1").fetchone():
            raise ValueError(f"Target contains Workshop records in {table}. Choose an empty destination.")


def upload_exists(uploads, identifier):
    if str(UUID(identifier))!=identifier:
        raise ValueError("Source contains an invalid Workshop upload ID")
    try:
        return stat.S_ISREG((uploads/identifier).lstat().st_mode)
    except FileNotFoundError:
        return False


def copy_table(source, destination, table, stored, uploads):
    fields = COLUMNS[table]
    key = fields[0]
    names = ",".join(fields)
    placeholders = ",".join("?" for _ in fields)
    insert = f"INSERT INTO {table}({names}) VALUES({placeholders})"
    total, missing, after = 0, 0, None
    while True:
        boundary, params = ("",()) if after is None else (f"WHERE {key}>?",(after,))
        rows = source.execute(f"SELECT {names} FROM {stored} {boundary} ORDER BY {key} LIMIT ?",
                              (*params,PAGE)).fetchall()
        if not rows:
            break
        if table=="uploads":
            missing += sum(not upload_exists(uploads,row[0]) for row in rows)
        destination.executemany(insert,rows)
        markers = ",".join("?" for _ in rows)
        checked = destination.execute(f"SELECT {names} FROM {table} WHERE {key} IN ({markers})",
                                      tuple(row[0] for row in rows))
        if {row[0]:row for row in checked}!={row[0]:row for row in rows}:
            raise ValueError(f"Destination row verification failed for {table}")
        total += len(rows)
        after = rows[-1][0]
    if any(connection.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0]!=total
           for connection,name in ((source,stored),(destination,table))):
        raise ValueError(f"Row count verification failed for {table}")
    return total,missing


def migrate(data, *, from_sqlite=None, from_connection="", to_sqlite=None, to_connection=""):
    data = data.expanduser().resolve()
    if not data.is_dir():
        raise ValueError("Choose the Workshop data directory used by the source service")
    with ExitStack() as stack:
        try:
            stack.enter_context(exclusive(data))
        except ValueError:
            raise ValueError("Stop the Workshop before migrating its database") from None
        if from_sqlite is None:
            source = server_connection(stack,from_connection)
        else:
            uri = from_sqlite.expanduser().resolve().as_uri()+"?mode=ro"
            source = stack.enter_context(closing(sqlite3.connect(uri,uri=True,timeout=10)))
        read_snapshot(source)
        tables = schema(source,source=True)

        staged = None
        if to_sqlite is None:
            destination = server_connection(stack,to_connection)
        else:
            to_sqlite = to_sqlite.expanduser().absolute()
            if to_sqlite.exists() or to_sqlite.is_symlink():
                raise ValueError("Choose a new destination SQLite file")
            stage = Path(stack.enter_context(TemporaryDirectory(dir=to_sqlite.parent)))
            staged = stage/"workshop.sqlite"
            staged.touch(mode=0o600)
            destination = stack.enter_context(closing(sqlite3.connect(staged,timeout=10)))

        counts = dict.fromkeys((table for table in COLUMNS if table not in AUTH_COLUMNS or table in tables), 0)
        missing = 0
        with destination:
            if staged is None:
                workshop_db.write_lock(destination)
                ensure_empty(destination,schema(destination,source=False))
            initialize_schema(destination)
            if tables.keys() & {"workshop_console_owner", "workshop_console_sessions"}:
                workshop_console.initialize_schema(destination)
            if "workshop_oidc_transactions" in tables:
                workshop_console_oidc.initialize_schema(destination)
            if staged is not None:
                workshop_db.write_lock(destination)
            for table,stored in tables.items():
                counts[table], unavailable = copy_table(source,destination,table,stored,data/"uploads")
                missing += unavailable
        if staged is not None:
            destination.close()
            os.link(staged,to_sqlite)
    return {"records":counts,"unavailable_uploads":missing}


def main():
    import json

    former_names.adopt_environment()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data",type=Path,required=True,help="Existing Workshop data directory")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--from-sqlite",type=Path,metavar="FILE")
    source.add_argument("--from-server",action="store_true",help="Use WORKSHOP_MIGRATION_SOURCE_CONNECTION")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--to-sqlite",type=Path,metavar="NEW_FILE")
    target.add_argument("--to-server",action="store_true",help="Use WORKSHOP_MIGRATION_TARGET_CONNECTION")
    options = parser.parse_args()
    try:
        result = migrate(options.data,from_sqlite=options.from_sqlite,to_sqlite=options.to_sqlite,
                         from_connection=os.getenv("WORKSHOP_MIGRATION_SOURCE_CONNECTION",""),
                         to_connection=os.getenv("WORKSHOP_MIGRATION_TARGET_CONNECTION",""))
    except (sqlite3.Error,workshop_db.DatabaseError,OSError,ValueError) as error:
        parser.error(str(error))
    print(json.dumps(result,sort_keys=True))


if __name__ == "__main__":
    main()
