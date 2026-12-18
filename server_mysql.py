"""Copy Hellfiles server databases through a MySQL-family staging area."""

from contextlib import closing, contextmanager
import hashlib
import json
import re
from uuid import uuid4

import credential_store
from forge_db import mysql_parameters
import server_database as transfer

FAILURE_SCRATCH_INDEX = "INDEX `failure_scratch_cleanup` (`scratch_owned`, `status`(64), `id`)"


TYPE_MAP = {"INTEGER": "BIGINT", "REAL": "DOUBLE", "TEXT": "LONGTEXT", "BLOB": "LONGBLOB"}
PENDING = "_hf_pending_transfer"
JOURNAL_PREFIX = "Hellfiles staged transfer "


def identifier(value):
    return "`" + transfer.identifier(value)[1:-1] + "`"


def projection(names):
    return ", ".join(map(identifier, names))


@contextmanager
def connection(config, *, read_only):
    db = connect(config, transfer.CONNECTION_SETTING)
    import pymysql
    try:
        with closing(db):
            with db.cursor() as cursor:
                if read_only:
                    lock, _ = database_layout(cursor)
                    cursor.execute("SELECT GET_LOCK(%s,10)", (lock,))
                    if cursor.fetchone()[0] != 1:
                        raise ValueError("Could not acquire the Hellfiles database transfer lock")
                    cursor.execute("SELECT VERSION()")
                    if "MariaDB" not in cursor.fetchone()[0]:
                        cursor.execute("SET SESSION information_schema_stats_expiry=0")
                    cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                    cursor.execute("START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY")
                else:
                    cursor.execute("""SET SESSION sql_mode=CONCAT_WS(',',
                        NULLIF(@@SESSION.sql_mode,''),'NO_AUTO_VALUE_ON_ZERO','STRICT_TRANS_TABLES')""")
            yield db
    except pymysql.MySQLError as error:
        code = error.args[0] if error.args and type(error.args[0]) is int else "connection error"
        raise ValueError(f"MySQL-family server transfer failed ({code})") from None


def connect(config, setting, **kwargs):
    try:
        import pymysql
    except ImportError:
        raise ValueError("Install requirements-forge-mysql.txt for MySQL or MariaDB support") from None
    options = mysql_parameters(config, setting=setting)
    try:
        return pymysql.connect(**options, charset="utf8mb4", binary_prefix=True, **kwargs)
    except pymysql.MySQLError as error:
        raise ValueError(f"Could not open MySQL or MariaDB ({error.args[0]})") from None


def database_layout(cursor, *, runtime=False):
    cursor.execute("SELECT VERSION(), DATABASE(), @@lower_case_table_names")
    version, schema, fold = cursor.fetchone()
    maria = "MariaDB" in version
    minimum = (10, 6, 1) if maria else (8, 0, 23 if runtime else 17)
    release = re.match(r"(\d+)\.(\d+)\.(\d+)", version)
    if release is None or tuple(map(int, release.groups())) < minimum:
        mysql_version = "8.0.23" if runtime else "8.0.17"
        raise ValueError(f"Use MySQL {mysql_version} or MariaDB 10.6.1 or later")
    identity = schema.casefold() if fold else schema
    lock = "hf-server:" + hashlib.sha256(identity.encode()).hexdigest()[:48]
    return lock, "utf8mb4_nopad_bin" if maria else "utf8mb4_0900_bin"


def column_ddl(table, column, rowid, primary, singleton):
    _, name, declared, required, default, _, _ = column
    kind = declared.upper()
    storage = TYPE_MAP.get(kind)
    if storage is None:
        raise ValueError(f"Unsupported SQLite column type for {name}")
    if name == "expires" and table in transfer.FRACTIONAL_EXPIRY:
        storage = "DOUBLE"
    quoted = identifier(name)
    if name == rowid:
        if name in singleton:
            return f"{quoted} {storage} NOT NULL DEFAULT 1"
        return f"{quoted} {storage} NOT NULL AUTO_INCREMENT"
    result = f"{quoted} {storage}"
    if required or name in primary:
        result += " NOT NULL"
    if default is not None and default.upper() != "NULL":
        if default.upper() == "CURRENT_TIMESTAMP" and kind == "TEXT":
            result += " DEFAULT (DATE_FORMAT(UTC_TIMESTAMP(), '%Y-%m-%d %H:%i:%s'))"
        elif not transfer.DEFAULT.fullmatch(default):
            raise ValueError(f"Unsupported SQLite default for {name}")
        elif default.startswith("'"):
            value = default[1:-1].replace("''", "'").encode().hex()
            result += f" DEFAULT (_utf8mb4 X'{value}')"
        else:
            result += f" DEFAULT {default}"
    return result


def fold_ascii(term):
    for upper, lower in zip(transfer.ASCII_UPPER, transfer.ASCII_LOWER):
        term = f"REPLACE({term},'{upper}','{lower}')"
    return term


def index_ddl(source, table, definition, *, invisible=False):
    columns, _, indexes, rowid, names = definition
    kinds = {column[1]: column[2].upper() for column in columns}
    generated = []
    keys = []
    hashed = {}
    for _, name, unique, origin, partial in indexes:
        indexed = [row for row in source.execute(f"PRAGMA index_xinfo({transfer.identifier(name)})") if row[5]]
        if any(row[1] < 0 or row[4] not in ("BINARY", "NOCASE") for row in indexed):
            raise ValueError(f"Unsupported SQLite index {name}")
        if origin == "pk" and [row[2] for row in indexed] == [rowid]:
            continue
        predicate = None
        if partial:
            clause, = source.execute("SELECT sql FROM sqlite_schema WHERE name=?", (name,)).fetchone()
            predicate = transfer.INDEX_PREDICATES.get(name)
            if not predicate or not clause.endswith(" WHERE " + predicate):
                raise ValueError(f"Unsupported partial SQLite index {name}")
            if not unique:
                if name == "failure_scratch_cleanup" and table == "failure_runs":
                    keys.append(FAILURE_SCRATCH_INDEX)
                else:
                    keys.append(f"INDEX {identifier(name)} (`status`(64), {identifier(rowid)})")
                continue
        terms = []
        for _, _, column, desc, collation, _ in indexed:
            term = identifier(column)
            storage = kinds[column]
            if (storage in ("TEXT", "BLOB") and unique) or predicate:
                signature = column, collation, predicate
                if signature not in hashed:
                    extra = f"_hf_key_{len(hashed)}"
                    if extra.casefold() in {existing.casefold() for existing in names}:
                        raise ValueError(f"Reserved index column in {table}: {extra}")
                    expr = fold_ascii(term) if collation == "NOCASE" else term
                    dtype = TYPE_MAP[storage]
                    if storage in ("TEXT", "BLOB"):
                        expr, dtype = f"UNHEX(SHA2({expr},256))", "BINARY(32)"
                    if predicate:
                        expr = f"CASE WHEN {predicate} THEN {expr} END"
                    hashed[signature] = identifier(extra)
                    visibility = " INVISIBLE" if invisible else ""
                    generated.append(f"{identifier(extra)} {dtype} GENERATED ALWAYS AS ({expr}) VIRTUAL{visibility}")
                term = hashed[signature]
            elif storage in ("TEXT", "BLOB"):
                term += "(128)"
            terms.append(term + (" DESC" if desc else ""))
        name = f"hf_{name.removeprefix('sqlite_autoindex_')}" if origin != "c" else name
        keys.append(f"{'UNIQUE ' if unique else ''}INDEX {identifier(name)} ({', '.join(terms)})")
    return generated + keys


def table_ddl(source, table, ddl, definition, *, invisible=False):
    columns, primary, _, rowid, names = definition
    checks = transfer.SINGLETON.findall(ddl)
    if len(checks) != len(re.findall(r"\bCHECK\s*\(", ddl, re.IGNORECASE)):
        raise ValueError(f"Unsupported SQLite check constraint in {table}")
    declared = [column_ddl(table, row, rowid, primary, checks) for row in columns]
    if len(names) > len(columns):
        visibility = " INVISIBLE" if invisible else ""
        declared.append("`rowid` BIGINT NOT NULL AUTO_INCREMENT" + visibility)
    declared.append(f"PRIMARY KEY ({identifier(rowid)})")
    declared.extend(f"CHECK ({identifier(column)}=1)" for column in checks)
    declared.extend(index_ddl(source, table, definition, invisible=invisible))
    return ", ".join(declared)


def transfer_table(source, db, table, staged, ddl, seq, collation, *, invisible=False):
    definition = transfer.layout(source, table)
    _, _, _, rowid, names = definition
    structure = table_ddl(source, table, ddl, definition, invisible=invisible)
    read = transfer.read_statement(table, names, rowid)
    with db.cursor() as cursor:
        cursor.execute(f"CREATE TABLE {identifier(staged)} ({structure}) ENGINE=InnoDB "
                       f"DEFAULT CHARSET=utf8mb4 COLLATE={collation}")
        values = ", ".join(["%s"] * len(names))
        insert = f"INSERT INTO {identifier(staged)} ({projection(names)}) VALUES ({values})"
        for rows in transfer.batches(source.execute(read)):
            cursor.executemany(insert, rows)
        largest, = source.execute(f"SELECT max({transfer.identifier(rowid)}) FROM {transfer.identifier(table)}").fetchone()
        highest = max(largest or 0, seq.get(table, 0))
        if highest and rowid not in transfer.SINGLETON.findall(ddl):
            cursor.execute(f"ALTER TABLE {identifier(staged)} AUTO_INCREMENT=%s", (highest + 1,))
    with snapshot_rows(db, staged, names, rowid) as target:
        return transfer.verify_rows(source.execute(read), target, table)


@contextmanager
def snapshot_rows(db, table, names, rowid):
    from pymysql.cursors import SSCursor

    with db.cursor(SSCursor) as cursor:
        cursor.execute(f"SELECT {projection(names)} FROM {identifier(table)} ORDER BY {identifier(rowid)}")
        yield cursor


def highwater(db, table, rowid):
    with db.cursor() as cursor:
        cursor.execute("""SELECT AUTO_INCREMENT FROM information_schema.TABLES
                          WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s""", (table,))
        row = cursor.fetchone()
        return row[0] - 1 if row is not None and row[0] is not None else None


def manifest(db):
    with db.cursor() as cursor:
        cursor.execute(f"SELECT snapshot FROM {identifier(transfer.MANIFEST)} LIMIT 2")
        return transfer.parse_manifest(cursor.fetchall())


def drop_staging(cursor, names):
    tables = [name for name in names if name != PENDING]
    if tables:
        cursor.execute("DROP TABLE IF EXISTS " + projection(tables))
    if PENDING in names:
        cursor.execute("DROP TABLE IF EXISTS " + identifier(PENDING))


def recover_staging(cursor):
    cursor.execute("""SELECT TABLE_NAME,TABLE_COMMENT FROM information_schema.TABLES
                      WHERE TABLE_SCHEMA=DATABASE()""")
    entries = dict(cursor.fetchall())
    if not entries:
        return
    marker = entries.get(PENDING, "")
    prefix = marker.removeprefix(JOURNAL_PREFIX)
    if (not marker.startswith(JOURNAL_PREFIX) or not re.fullmatch(r"_hf_[0-9a-f]{32}", prefix)
            or any(name != PENDING and not re.fullmatch(prefix + r"_[0-9]+", name) for name in entries)):
        raise ValueError("Choose an empty MySQL or MariaDB database for the Hellfiles transfer")
    drop_staging(cursor, entries)


def restore(config, path, *, seed_owner=None):
    from report_transfer_order import prepare as prepare_report_order

    with transfer.sqlite_snapshot(path) as (source, entries), connection(config, read_only=False) as db, db.cursor() as cursor:
        credential_store.validate(source)
        lock, collation = database_layout(cursor)
        cursor.execute("SELECT GET_LOCK(%s,0)", (lock,))
        if cursor.fetchone()[0] != 1:
            raise ValueError("Another server database transfer is running")
        recover_staging(cursor)
        entries = prepare_report_order(source, entries, "mysql")
        return publish(source, entries, db, cursor, collation, seed_owner=seed_owner)


def publish(source, entries, db, cursor, collation, *, seed_owner=None):
    staged = {}
    counts = {}
    prefix = "_hf_" + uuid4().hex
    sequences = dict(transfer.sqlite_sequence(source))
    try:
        header = identifier(PENDING)
        cursor.execute(f"CREATE TABLE {header} (snapshot LONGTEXT NOT NULL) "
                       "ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT=%s", (JOURNAL_PREFIX + prefix,))
        staged[transfer.MANIFEST] = PENDING
        manifest = transfer.snapshot_manifest(source, entries, sequences)
        if seed_owner is not None:
            manifest["switch_seed"] = seed_owner
        cursor.execute(f"INSERT INTO {header} (snapshot) VALUES (%s)", (json.dumps(manifest),))
        for kind, table, _, ddl in entries:
            if kind == "table":
                staged[table] = f"{prefix}_{len(staged)}"
                counts[table] = transfer_table(source, db, table, staged[table], ddl, sequences, collation)
        renames = ", ".join(f"{identifier(temp)} TO {identifier(target)}" for target, temp in staged.items())
        cursor.execute(f"RENAME TABLE {renames}")
    except BaseException:
        db.rollback()
        drop_staging(cursor, staged.values())
        raise
    return counts
