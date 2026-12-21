"""Publish a restored MySQL-family database with one atomic table rename."""

from contextlib import contextmanager
import json
import re

import credential_store
import server_database as shared
import server_mysql as mysql
import server_mysql_triggers


JOURNAL_COMMENT = "Noctiflux database restore "


def table_names(manifest):
    names = [name for kind, name, _, _ in manifest["schema"] if kind == "table"]
    names.append(shared.MANIFEST)
    if len({name.casefold() for name in names}) != len(names):
        raise ValueError("Restore table names differ only in letter case")
    for name in names:
        mysql.identifier(name)
    return names


def journal_name(ident):
    if not isinstance(ident, str) or not re.fullmatch(r"[0-9a-f]{32}", ident):
        raise ValueError("Invalid MySQL or MariaDB restore identifier")
    return "_hf_restore_" + ident


def temporary_names(ident, count, *, previous):
    kind = "old" if previous else "new"
    return [f"_hf_{kind}_{ident}_{index}" for index in range(count)]


def catalog(cursor):
    cursor.execute("""SELECT TABLE_NAME,ENGINE,TABLE_COMMENT FROM information_schema.TABLES
                       WHERE TABLE_SCHEMA=DATABASE()""")
    return {name.casefold(): (engine, comment) for name, engine, comment in cursor.fetchall()}


def acquire(cursor):
    name, _ = mysql.database_layout(cursor, runtime=True)
    cursor.execute("SELECT GET_LOCK(%s,10)", (name,))
    if cursor.fetchone()[0] != 1:
        raise ValueError("Could not acquire the Noctiflux database transfer lock")
    cursor.execute("SET SESSION lock_wait_timeout=10")


def check_foreign_keys(cursor, owned):
    cursor.execute("""SELECT TABLE_NAME, TABLE_SCHEMA=DATABASE(),
                              REFERENCED_TABLE_NAME, REFERENCED_TABLE_SCHEMA=DATABASE()
                       FROM information_schema.KEY_COLUMN_USAGE
                       WHERE REFERENCED_TABLE_NAME IS NOT NULL
                         AND (TABLE_SCHEMA=DATABASE() OR REFERENCED_TABLE_SCHEMA=DATABASE())""")
    if any((local and table.casefold() in owned) or (target_local and target.casefold() in owned)
           for table, local, target, target_local in cursor):
        raise ValueError("Managed tables with external foreign keys cannot be replaced")


@contextmanager
def replacement(con, path, document):
    """Build and verify the shadow tables before publishing the local files."""
    ident = document["id"]
    journal = journal_name(ident)
    raw = con.connection
    with shared.sqlite_snapshot(path) as (source, entries), raw.cursor() as cursor:
        key_file = con.data / credential_store.KEY_NAME
        key = credential_store.read_key(key_file) if key_file.exists() else None
        credential_store.validate(source, key=key)
        acquire(cursor)
        current = mysql.manifest(raw)
        if current.get("database_id") != document["database"]:
            raise ValueError("The staged restore belongs to another database")
        sequences = dict(shared.sqlite_sequence(source))
        incoming = shared.snapshot_manifest(source, entries, sequences)
        incoming.update(database_id=document["database"], restore_id=ident)
        old, new = table_names(current), table_names(incoming)
        previous = temporary_names(ident, len(old), previous=True)
        staged = temporary_names(ident, len(new), previous=False)
        occupied = catalog(cursor)
        if any(occupied.get(name.casefold(), (None,))[0] != "InnoDB" for name in old):
            raise ValueError("The restore requires every managed table to use InnoDB")
        owned = {name.casefold() for name in old}
        unrelated = occupied.keys() - owned
        if unrelated.intersection(name.casefold() for name in new):
            raise ValueError("The backup contains a table that conflicts with an independent database table")
        if any(name in occupied for name in (journal, *previous, *staged)):
            raise ValueError("A database restore staging name is already occupied")
        check_foreign_keys(cursor, owned)

        header = mysql.identifier(journal)
        cursor.execute(f"CREATE TABLE {header} (plan LONGTEXT NOT NULL) ENGINE=InnoDB "
                       "DEFAULT CHARSET=utf8mb4 COMMENT=%s", (JOURNAL_COMMENT + ident,))
        plan = dict(database=document["database"], previous=len(old), incoming=len(new))
        cursor.execute(f"INSERT INTO {header} (plan) VALUES (%s)", (json.dumps(plan),))
        raw.commit()

        mapping = dict(zip(new, staged, strict=True))
        for kind, table, _, ddl in entries:
            if kind == "table":
                mysql.transfer_table(source, raw, table, mapping[table], ddl, sequences, con.collation,
                                     invisible=True)
        target = mysql.identifier(mapping[shared.MANIFEST])
        cursor.execute(f"CREATE TABLE {target} (snapshot LONGTEXT NOT NULL) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")
        cursor.execute(f"INSERT INTO {target} (snapshot) VALUES (%s)", (json.dumps(incoming),))
        raw.commit()
        server_mysql_triggers.install(raw, entries, con.collation, tables=mapping, restore_id=ident)

        yield

        renames = [*zip(old, previous, strict=True), *zip(staged, new, strict=True)]
        pairs = ", ".join(f"{mysql.identifier(origin)} TO {mysql.identifier(target)}" for origin, target in renames)
        cursor.execute(f"RENAME TABLE {pairs}")


def cleanup(con, document, *, committed):
    """Remove the obsolete table set only after reading the active manifest."""
    ident = document["id"]
    journal = journal_name(ident)
    with con.connection.cursor() as cursor:
        acquire(cursor)
        occupied = catalog(cursor)
        if journal not in occupied:
            return
        if occupied[journal] != ("InnoDB", JOURNAL_COMMENT + ident):
            raise ValueError("The database restore journal has an unexpected identity")
        header = mysql.identifier(journal)
        cursor.execute(f"SELECT plan FROM {header} LIMIT 2")
        rows = cursor.fetchall()
        if len(rows) == 1:
            plan = json.loads(rows[0][0])
            if not isinstance(plan, dict) or plan.get("database") != document["database"]:
                raise ValueError("The database restore journal belongs to a different installation")
            limits = {"old": plan.get("previous"), "new": plan.get("incoming")}
            if any(type(count) is not int or count < 1 for count in limits.values()):
                raise ValueError("Invalid table counts in the database restore journal")
            obsolete = "old" if committed else "new"
            found = []
            for name in occupied:
                if match := re.fullmatch(rf"_hf_(old|new)_{ident}_(0|[1-9][0-9]*)", name):
                    kind, index = match.groups()
                    if kind != obsolete or int(index) >= limits[kind]:
                        raise ValueError("The database restore table names conflict with its commit state")
                    found.append(name)
            if found:
                cursor.execute("DROP TABLE " + mysql.projection(found))
        elif rows or any(re.fullmatch(rf"_hf_(?:old|new)_{ident}_[0-9]+", name) for name in occupied):
            raise ValueError("The database restore journal is incomplete")
        cursor.execute(f"DROP TABLE {header}")
