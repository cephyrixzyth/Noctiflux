"""Copy stopped Hellfiles Forge database records between supported engines."""

import argparse
from contextlib import ExitStack, closing
import os
from pathlib import Path
import sqlite3
import stat
from tempfile import TemporaryDirectory
from uuid import UUID

from backup import exclusive
import forge_console
import forge_console_oidc
import forge_db
from forge_service import initialize_schema


AUTH_COLUMNS = {
    "forge_console_owner": ("id", "login", "salt", "digest"),
    "forge_console_sessions": ("session_id", "expires", "policy"),
    "forge_oidc_transactions": ("state", "browser", "nonce", "verifier", "callback", "policy", "expires"),
}
COLUMNS = {
    "uploads": ("id","name","created","expires","agent","wire_session"),
    "tasks": ("id","kind","parameters","label","agent","created","state","result","error","occupying","progress","started","completed","original_name","cancel_requested","wire_mode"),
    "task_settings": ("kind","options"),
    "llm_providers": ("id","name","url","model","token","kind"),
    **AUTH_COLUMNS,
}
OLD_COLUMN_DEFAULTS = {"uploads":{"expires":"NULL","agent":"''","wire_session":"''"},
                       "tasks":{"occupying":"0", "progress":"NULL", "started":"NULL", "completed":"NULL",
                                "original_name":"NULL", "cancel_requested":"0", "wire_mode":"0"},
                       "llm_providers":{"kind":"'compatible'"},
                       "forge_console_sessions": {"policy": "''"}}
PAGE = 16


def server_connection(stack, settings):
    settings = settings.strip()
    if not settings:
        raise ValueError("Set the Forge migration connection in the service environment")
    database = forge_db.Database(None,settings)
    database.acquire()
    stack.callback(database.close)
    return stack.enter_context(closing(database.connect()))


def read_snapshot(source):
    if forge_db.mysql_connection(source):
        source.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        source.execute("START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY")
    elif isinstance(source,forge_db.Connection):
        source.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
    else:
        source.execute("BEGIN")


def schema(connection, *, source):
    tables = {}
    for table,columns in COLUMNS.items():
        actual = forge_db.table_columns(connection,table)
        if not actual:
            if source and table in ("uploads","tasks"):
                raise ValueError("Source database is missing the Forge queue schema")
            continue
        expected = set(columns)
        missing = expected - actual
        if actual - expected or missing - OLD_COLUMN_DEFAULTS.get(table,{}).keys():
            raise ValueError(f"Unsupported Forge schema for {table}")
        if forge_db.mysql_connection(connection):
            engine = connection.execute("""SELECT ENGINE FROM information_schema.tables
                WHERE table_schema=DATABASE() AND table_name=?""",(table,)).fetchone()
            if not engine or engine[0]!="InnoDB":
                raise ValueError(f"Forge requires a transactional InnoDB table for {table}")
        tables[table] = actual
    return tables


def ensure_empty(destination, tables):
    for table in tables:
        if destination.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
            raise ValueError(f"Target contains Forge records in {table}. Choose an empty destination.")


def upload_exists(uploads, identifier):
    if str(UUID(identifier))!=identifier:
        raise ValueError("Source contains an invalid Forge upload ID")
    try:
        return stat.S_ISREG((uploads/identifier).lstat().st_mode)
    except FileNotFoundError:
        return False


def copy_table(source, destination, table, columns, uploads):
    fields = COLUMNS[table]
    key = fields[0]
    selection = ",".join(field if field in columns else OLD_COLUMN_DEFAULTS[table][field] for field in fields)
    names = ",".join(fields)
    placeholders = ",".join("?" for _ in fields)
    insert = f"INSERT INTO {table}({names}) VALUES({placeholders})"
    total, missing, after = 0, 0, None
    while True:
        boundary, params = ("",()) if after is None else (f"WHERE {key}>?",(after,))
        rows = source.execute(f"SELECT {selection} FROM {table} {boundary} ORDER BY {key} LIMIT ?",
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
    if any(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]!=total
           for connection in (source,destination)):
        raise ValueError(f"Row count verification failed for {table}")
    return total,missing


def migrate(data, *, from_sqlite=None, from_connection="", to_sqlite=None, to_connection=""):
    data = data.expanduser().resolve()
    if not data.is_dir():
        raise ValueError("Choose the Forge data directory used by the source service")
    with ExitStack() as stack:
        try:
            stack.enter_context(exclusive(data))
        except ValueError:
            raise ValueError("Stop Forge before migrating its database") from None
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
            staged = stage/"forge.sqlite"
            staged.touch(mode=0o600)
            destination = stack.enter_context(closing(sqlite3.connect(staged,timeout=10)))

        counts = dict.fromkeys((table for table in COLUMNS if table not in AUTH_COLUMNS or table in tables), 0)
        missing = 0
        with destination:
            if staged is None:
                forge_db.write_lock(destination)
                ensure_empty(destination,schema(destination,source=False))
            initialize_schema(destination)
            if tables.keys() & {"forge_console_owner", "forge_console_sessions"}:
                forge_console.initialize_schema(destination)
            if "forge_oidc_transactions" in tables:
                forge_console_oidc.initialize_schema(destination)
            if staged is not None:
                forge_db.write_lock(destination)
            for table,columns in tables.items():
                counts[table], unavailable = copy_table(source,destination,table,columns,data/"uploads")
                missing += unavailable
        if staged is not None:
            destination.close()
            os.link(staged,to_sqlite)
    return {"records":counts,"unavailable_uploads":missing}


def main():
    import json

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data",type=Path,required=True,help="Existing Forge data directory")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--from-sqlite",type=Path,metavar="FILE")
    source.add_argument("--from-server",action="store_true",help="Use FORGE_MIGRATION_SOURCE_CONNECTION")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--to-sqlite",type=Path,metavar="NEW_FILE")
    target.add_argument("--to-server",action="store_true",help="Use FORGE_MIGRATION_TARGET_CONNECTION")
    options = parser.parse_args()
    try:
        result = migrate(options.data,from_sqlite=options.from_sqlite,to_sqlite=options.to_sqlite,
                         from_connection=os.getenv("FORGE_MIGRATION_SOURCE_CONNECTION",""),
                         to_connection=os.getenv("FORGE_MIGRATION_TARGET_CONNECTION",""))
    except (sqlite3.Error,forge_db.DatabaseError,OSError,ValueError) as error:
        parser.error(str(error))
    print(json.dumps(result,sort_keys=True))


if __name__ == "__main__":
    main()
