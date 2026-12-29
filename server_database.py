"""Transfer the Noctiflux server database between SQLite and database servers."""

import argparse
from contextlib import ExitStack, closing, contextmanager, nullcontext, suppress
from functools import lru_cache
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import threading
from uuid import uuid4

import backup
import credential_store
import former_names
from failure_flows import SCRATCH_CLEANUP_PREDICATE
from workshop_db import connection_fields, postgres_parameters
import server_database_audit
import server_database_triggers

LOG = logging.getLogger(__name__)
CONNECTION_SETTING = "NOCTIFLUX_SERVER_DATABASE_TRANSFER"
SERVER_CONNECTION = "NOCTIFLUX_SERVER_DATABASE"
PANEL_PORTS = {"postgres": 5432}
MANIFEST = "noctiflux_sqlite_manifest"
IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z_0-9]*\Z")
TYPE_MAP = {"INTEGER": "bigint", "REAL": "double precision", "TEXT": 'text COLLATE "C"', "BLOB": "bytea"}
FRACTIONAL_EXPIRY = {"sessions", "oidc_sessions", "drop_sessions", "drop_resets", "drop_registrations"}
DEFAULT = re.compile(r"NULL|-?\d+(?:\.\d+)?|'(?:[^']|'')*'\Z", re.IGNORECASE)
SINGLETON = re.compile(r"\bCHECK\s*\(\s*([a-z_][a-z_0-9]*)\s*=\s*1\s*\)", re.IGNORECASE)
INDEX_PREDICATES = {
    "default_failure": "is_default=1",
    "pending_task_runs": "status='Pending'",
    "failure_scratch_cleanup": SCRATCH_CLEANUP_PREDICATE,
}
ASCII_UPPER = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
ASCII_LOWER = ASCII_UPPER.lower()
WRITE_LOCK = "SELECT pg_advisory_xact_lock(hashtext(current_database()), hashtext(current_schema()))"
OWNER_KEY = "hashtext(current_database() || ' noctiflux server'),hashtext(current_schema())"
OWNER_CHECK_SECONDS = 15
OWNER_LOCK = f"SELECT pg_try_advisory_lock({OWNER_KEY})"
BINDINGS = re.compile(r"""'(?:[^']|'')*'|"(?:[^"]|"")*"|--[^\n]*|/\*.*?\*/|\?\d*""", re.DOTALL)
USER_COLUMN = re.compile(r"""'(?:[^']|'')*'|"(?:[^"]|"")*"|\b(user)\b""", re.IGNORECASE)
JSON_MEMBER = re.compile(r"\bjson_extract\(([\w.]+),\s*'\$\.([\w.]+)'\)", re.IGNORECASE)
TEXT_CLOCK = "strftime('%Y-%m-%d %H:%M:%f','now')"
BOOLEAN_MEMBERS = {"blueprint.enabled", "ImportedSuccess"}
INTEGER_MEMBERS = {"type"}


def json_member(match):
    column, path = match.groups()
    node = f"({column}::json #> '{{{path.replace('.', ',')}}}')"
    leaf = f"({node} #>> '{{}}')"
    if path in BOOLEAN_MEMBERS:
        return f"(CASE {leaf} WHEN 'true' THEN 1 WHEN 'false' THEN 0 ELSE {leaf}::bigint END)"
    if path in INTEGER_MEMBERS:
        return f"({leaf}::bigint)"
    return leaf


class DatabaseUnavailable(ValueError):
    """A chosen database cannot be used. The message is safe to show to the administrator."""


@lru_cache(maxsize=512)
def runtime_statement(statement):
    statement = JSON_MEMBER.sub(json_member, statement)
    statement = statement.replace("(julianday('now') - 2440587.5) * 86400.0",
                                  "EXTRACT(EPOCH FROM clock_timestamp())")
    statement = re.sub(r"\bunixepoch\(([\w.]+)\)",
                       r"(FLOOR(extract(epoch FROM (\1::timestamp AT TIME ZONE 'UTC')))::bigint)",
                       statement, flags=re.I)
    statement = re.sub(r"\bIS\s+\?", "IS NOT DISTINCT FROM ?", statement, flags=re.I)
    statement = re.sub(r"\bIS\s+NOT\s+\?", "IS DISTINCT FROM ?", statement, flags=re.I)
    statement = re.sub(r"\b([\w.]+) COLLATE NOCASE\s*=\s*\?", r'lower(\1 COLLATE "C")=lower(? COLLATE "C")',
                       statement, flags=re.I)
    statement = re.sub(r"\b([\w.]+)\s*=\s*\? COLLATE NOCASE\b", r'lower(\1 COLLATE "C")=lower(? COLLATE "C")',
                       statement, flags=re.I)
    statement = re.sub(r"\b([\w.]+) COLLATE NOCASE\b", r'lower(\1 COLLATE "C")', statement, flags=re.I)
    statement = statement.replace(TEXT_CLOCK, server_database_triggers.UTC_TEXT_MILLISECONDS)
    # SQLite's own text form. PostgreSQL would store its timestamp type with microseconds and an offset.
    statement = re.sub(r"\bCURRENT_TIMESTAMP\b", server_database_triggers.UTC_TEXT, statement, flags=re.I)
    # A bare "user" is PostgreSQL's name for the connected role, not the column.
    statement = USER_COLUMN.sub(lambda match: '"user"' if match[1] else match[0], statement)
    if re.match(r"\s*INSERT OR IGNORE\b", statement, flags=re.I):
        statement = re.sub(r"\bINSERT OR IGNORE\b", "INSERT", statement, count=1, flags=re.I)
        statement = statement.rstrip().removesuffix(";") + " ON CONFLICT DO NOTHING"
    return statement


class NamedRow(tuple):
    def __new__(cls, names, values):
        row = super().__new__(cls, values)
        row.names = names
        return row

    def keys(self):
        return self.names

    def __getitem__(self, index):
        return super().__getitem__(self.names.index(index) if isinstance(index, str) else index)


def named_rows(cursor):
    columns = tuple(column.name for column in cursor.description or ())
    return lambda values: NamedRow(columns, values)


@lru_cache(maxsize=256)
def postgres_bindings(statement):
    def placeholder(match):
        token = match[0]
        if token == "?":
            return "%s"
        if token.startswith("?"):
            raise ValueError("Use unnumbered parameters in shared server queries")
        return token

    return BINDINGS.sub(placeholder, statement.replace("%", "%%"))


# Connection, resource, lock and shutdown failures pass once the server is back or the other writer is done.
TRANSIENT_STATES = ("08", "40", "53", "55", "57")


@contextmanager
def sqlite_errors():
    """Raise PostgreSQL failures as the sqlite3 errors that the shared server code handles."""
    from psycopg import Error, IntegrityError

    try:
        yield
    except IntegrityError as error:
        raise sqlite3.IntegrityError("PostgreSQL constraint rejected the change") from error
    except Error as error:
        state = error.sqlstate
        failure = sqlite3.OperationalError(f"PostgreSQL could not run the statement ({state or 'connection error'})")
        transient = state is None or state.startswith(TRANSIENT_STATES)
        failure.sqlite_errorcode = sqlite3.SQLITE_BUSY if transient else sqlite3.SQLITE_ERROR
        raise failure from error


class PostgresConnection:
    """Execute shared server statements and serialize writes per schema."""

    def __init__(self, connection, *, data=None, config=None):
        self.connection = connection
        self.data = data
        self.config = config
        self.writing = False

    def errors(self):
        # The transfer commands work on raw connections and report PostgreSQL errors themselves.
        return nullcontext() if self.data is None else sqlite_errors()

    @property
    def row_factory(self):
        return sqlite3.Row if self.connection.row_factory is named_rows else None

    @row_factory.setter
    def row_factory(self, factory):
        from psycopg.rows import tuple_row
        self.connection.row_factory = named_rows if factory is sqlite3.Row else tuple_row

    def execute(self, statement, parameters=None):
        if statement.strip().upper() == "BEGIN IMMEDIATE":
            if self.connection.autocommit:
                raise ValueError("A PostgreSQL write lock requires an open transaction")
            self.writing = True
            with self.errors():
                return self.connection.execute(WRITE_LOCK)
        if self.data is not None:
            statement = runtime_statement(statement)
            keyword = statement.split(maxsplit=1)[0].upper() if statement.strip() else ""
            if keyword in {"INSERT", "UPDATE", "DELETE", "BEGIN", "SAVEPOINT"}:
                self.writing = True
            if parameters:
                parameters = tuple(int(value) if type(value) is bool else value for value in parameters)
        if parameters:
            statement = postgres_bindings(statement)
        with self.errors():
            return self.connection.execute(statement, parameters or None)

    @contextmanager
    def stream(self, statement, parameters):
        with self.errors(), self.connection.cursor(name="noctiflux_file_query") as cursor:
            cursor.execute(postgres_bindings(runtime_statement(statement)), parameters)
            yield cursor

    def executemany(self, statement, parameters):
        statement = runtime_statement(statement) if self.data is not None else statement
        self.writing = True
        with self.errors(), self.connection.cursor() as cursor:
            cursor.executemany(postgres_bindings(statement), parameters)
            return cursor

    def set_audit_context(self, context):
        with self.errors():
            self.connection.execute("SELECT set_config('noctiflux.audit_context',%s,true)", (json.dumps(context),))

    @property
    def in_transaction(self):
        return self.writing

    def commit(self):
        with self.errors():
            self.connection.commit()
        self.writing = False

    def rollback(self):
        self.writing = False
        with self.errors():
            self.connection.rollback()

    def __enter__(self):
        return self

    def __exit__(self, error_type, error, traceback):
        if error_type is None:
            self.commit()
        else:
            # A lost connection has nothing to roll back, and its error must not hide the first one.
            with suppress(sqlite3.Error):
                self.rollback()

    def close(self):
        self.connection.close()


def identifier(value):
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value) or len(value) > 63:
        raise ValueError("Unsupported database identifier")
    return '"' + value + '"'


def projection(columns):
    return ", ".join(map(identifier, columns))


def connect_postgres(config, setting):
    dsn, options = postgres_parameters(config, setting=setting)
    try:
        import psycopg
    except ImportError:
        raise ValueError("Install requirements-workshop-postgres.txt and libpq for PostgreSQL support") from None
    try:
        return psycopg.connect(dsn, **options)
    except psycopg.Error as error:
        raise DatabaseUnavailable(f"Could not open PostgreSQL ({error.sqlstate or 'connection error'})") from None


def panel_form(document):
    provider = document.get("provider")
    if provider != "postgres":
        raise ValueError("Choose PostgreSQL to test the connection.")
    host, user, password, name = (document.get(field, "") for field in ("host", "user", "password", "name"))
    if any(not isinstance(value, str) or len(value) > limit or "\x00" in value
           for value, limit in ((host, 255), (user, 128), (password, 4096), (name, 128))):
        raise ValueError("Enter valid database connection settings.")
    host, user, name = host.strip(), user.strip(), name.strip()
    if not host or not user or any(char.isspace() for char in host):
        raise ValueError("Enter the database host and user.")
    port = document.get("port")
    if port in ("", None):
        port = PANEL_PORTS[provider]
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("Enter a database port from 1 to 65535.")
    return {"provider": provider, "host": host, "port": port, "user": user, "password": password,
            "name": name or "Noctiflux"}


def test_panel_connection(document):
    form = panel_form(document)
    options = dict(host=form["host"], port=form["port"], user=form["user"], password=form["password"],
                   connect_timeout=5)
    try:
        import psycopg
    except ImportError:
        raise ValueError("Install the PostgreSQL server driver to test this connection.") from None
    def connect():
        # A switch creates a missing database, so a login that reaches the server is enough here.
        try:
            return psycopg.connect(**options, dbname=form["name"])
        except psycopg.OperationalError as error:
            if "does not exist" not in str(error):
                raise
            return psycopg.connect(**options, dbname="postgres")

    try:
        with closing(connect()) as db, db.cursor() as cursor:
            cursor.execute("SELECT 1")
            ok = cursor.fetchone() == (1,)
    except (psycopg.Error, OSError) as error:
        message = str(error.args[1] if len(error.args) > 1 and isinstance(error.args[0], int) else error)
        if form["password"]:
            message = message.replace(form["password"], "[password]")
        return {"ok": False, "message": message[:800]}
    return {"ok": ok, "message": "Successfully connected to database" if ok else "Database connection test failed."}


def panel_status(config):
    provider = "postgres" if config else "sqlite"
    return {"provider": provider}


@contextmanager
def postgres(config, *, read_only):
    if not config:
        raise ValueError(f"Set {CONNECTION_SETTING} to a PostgreSQL connection string")
    db = connect_postgres(config, CONNECTION_SETTING)
    import psycopg

    try:
        with db:
            if read_only:
                db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            yield db
    except psycopg.Error as error:
        raise ValueError(f"PostgreSQL database transfer failed ({error.sqlstate or 'connection error'})") from None


RUNTIME_METADATA = """CREATE OR REPLACE VIEW sqlite_master AS
    SELECT CASE c.relkind WHEN 'i' THEN 'index' WHEN 'v' THEN 'view' ELSE 'table' END AS type,
           c.relname::text AS name, c.relname::text AS tbl_name, NULL::text AS sql
    FROM pg_catalog.pg_class c
    JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
    WHERE n.nspname=current_schema() AND c.relkind IN ('r','i','v','p')"""


class SchemaOwner:
    """Hold the lock that keeps a second server out of this schema, also after PostgreSQL restarts."""

    def __init__(self, config, connection):
        self.config = config
        self.connection = connection
        self.closing = threading.Event()

    def check(self):
        """Return whether the lock is held, after an attempt to take it again when its connection was lost."""
        import psycopg

        if self.connection is not None:
            try:
                self.connection.execute("SELECT 1")
                self.connection.commit()
                return True
            except psycopg.Error:
                self.connection.close()
                self.connection = None
        try:
            connection = connect_postgres(self.config, SERVER_CONNECTION)
        except DatabaseUnavailable:
            return False
        try:
            held = connection.execute(OWNER_LOCK).fetchone()[0]
            connection.commit()
        except psycopg.Error:
            held = False
        if not held:
            connection.close()
            return False
        self.connection = connection
        return True

    def watch(self):
        held = True
        while not self.closing.wait(OWNER_CHECK_SECONDS):
            before, held = held, self.check()
            if before and not held:
                LOG.error("This server lost its lock on the PostgreSQL schema. Another server could start using it.")
            elif held and not before:
                LOG.warning("This server holds its lock on the PostgreSQL schema again.")

    def start(self):
        self.watcher = threading.Thread(target=self.watch, name="postgres-owner", daemon=True)
        self.watcher.start()

    def close(self):
        import psycopg

        self.closing.set()
        self.watcher.join()
        if self.connection is not None:
            with suppress(psycopg.Error):
                self.connection.execute(f"SELECT pg_advisory_unlock({OWNER_KEY})")
            self.connection.close()


def open_server(config, data, guard, *, reserve_filedrop=None, seed=None, upgrade_backup=False):
    reject_mysql(config, setting=SERVER_CONNECTION)
    import server_restore

    opening = guard.enter_context(ExitStack())
    owner = opening.enter_context(closing(connect_postgres(config, SERVER_CONNECTION)))

    if not owner.execute("SELECT current_schema()").fetchone()[0]:
        raise ValueError("Choose an existing PostgreSQL schema")
    if not owner.execute(OWNER_LOCK).fetchone()[0]:
        raise DatabaseUnavailable("Another Noctiflux server already owns this PostgreSQL schema")
    owner.commit()
    import psycopg

    def connect():
        dsn, options = postgres_parameters(config, setting=SERVER_CONNECTION)
        with sqlite_errors():
            return PostgresConnection(psycopg.connect(dsn, **options), data=data, config=config)

    staging_exists = owner.execute("""SELECT 1 FROM pg_catalog.pg_class c
        JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname=current_schema() AND c.relname=%s AND c.relkind='r'""", (MANIFEST,)).fetchone() is not None
    if staging_exists:
        manifest = read_manifest(owner)
        if incomplete_seed(manifest, seed):
            owner.execute("DROP VIEW IF EXISTS sqlite_master")
            owner.execute(f"DROP TABLE IF EXISTS {projection(transfer_tables(manifest))}")
            staging_exists = False
        elif seed is not None and manifest.get("switch") != seed.request["id"]:
            # Opening it would silently replace the current records with whatever this database last held.
            raise DatabaseUnavailable("This PostgreSQL database already holds Noctiflux records. Choose an empty database.")
        elif upgrade_backup:
            import server_upgrade_backup

            with owner.cursor() as cursor:
                server_upgrade_backup.before_external(data, config, manifest, cursor)
    owner.commit()
    if not staging_exists:
        if (server_restore.directory(data) / "pending.json").exists():
            raise ValueError("A staged restore requires its original PostgreSQL database")
        if seed is not None:
            prepare(config, seed.snapshot(), seed_owner=seed.owner)
        else:
            if (data / "queue.sqlite").exists():
                raise ValueError("Transfer the existing SQLite server database before starting PostgreSQL")
            with server_database_triggers.bundled_database(initial_account=True) as template:
                prepare(config, template)
    def setup():
        with closing(connect()) as con, con:
            con.execute("BEGIN IMMEDIATE")
            initialize_runtime(con, data)

    server_restore.initialize(data, setup, database=connect, reserve_filedrop=reserve_filedrop)
    opening.pop_all()
    holder = SchemaOwner(config, owner)
    holder.start()
    guard.callback(holder.close)
    return connect


def migrate_update_channel(con, manifest, create):
    import maintenance

    table = maintenance.CHANNEL_TABLE
    if any(kind == "table" and name == table for kind, name, _, _ in manifest["schema"]):
        return
    create(maintenance.CHANNEL_CREATE)
    maintenance.seed_channel(con)
    manifest["schema"].append(["table", table, table, maintenance.CHANNEL_SCHEMA])
    con.execute(f"UPDATE {identifier(MANIFEST)} SET snapshot=?", (json.dumps(manifest),))


def migrate_runtime_storage(con, manifest, create, *, drop_default_index):
    import backup_copies
    import console_preferences
    import duplicates
    import feeds
    import media_requests
    import torrents
    import library_health
    import monitoring
    import processing_guards
    import job_retries
    import event_hooks
    import watched
    import explore
    import player
    import disc_drives
    import directory_sign_in
    import settings_file
    import shared_collections
    import shared_links
    import library_order
    import rehearsal
    import server_upgrade_backup
    import storage as remote_storage
    import two_step
    from drop_credits import GUARD_SCHEMA, GUARD_TABLE, REFUND_SCHEMA, REFUND_TRIGGER
    from drop_retention import PREVIOUS_OUTPUTS_SCHEMA, PREVIOUS_OUTPUTS_TABLE, PREVIOUS_OUTPUT_TRIGGERS
    from drop_sso import STORAGE_SCHEMAS as DROP_SSO_SCHEMAS
    from failure_flows import (ASSIGNMENTS_SCHEMA, ASSIGNMENTS_TABLE, DEFAULT_TRIGGER, DISPATCH_GUARD_TABLE,
                               DISPATCH_GUARD_SCHEMA, RETIRED_SCRATCH_SCHEMA, RETIRED_SCRATCH_TABLE,
                               RETIRED_SCRATCH_TRIGGER)
    from file_properties import TAG_ORDER_CLEANUP, TAG_ORDER_SCHEMA, TAG_ORDER_TABLE
    from tasks import FAILURE_TASK_TRIGGERS, TASK_JOB_CHANGE_NAME, TASK_JOB_CHANGE
    from webhooks import FENRUS_SCHEMA, FENRUS_TABLE
    from flow_lifecycle import (CREATION_ORDER_SCHEMA, CREATION_ORDER_TABLE, CREATION_ORDER_TRIGGERS,
                                TYPE_LINKS_SCHEMA, TYPE_LINKS_TABLE, backfill_creation_order)
    from native_job_logs import RUNNER_BOUNDARY_SCHEMA, RUNNER_BOUNDARY_TABLE, RUNNER_BOUNDARY_TRIGGERS
    from libraries import (LIVE_OUTPUT_SCHEMA, LIVE_OUTPUT_TABLE, LIVE_OUTPUT_TRIGGERS, REPLACED_JOBS_CLEANUP,
                           REPLACED_JOBS_SCHEMA, REPLACED_JOBS_TABLE, backfill_replaced_jobs)
    from reporting import (FOLDER_FAILURE_REASON_SCHEMA, FOLDER_FAILURE_REASON_TABLE, FOLDER_FAILURE_REASON_TRIGGERS,
                           FOLDER_ORIGINAL_SIZE_SCHEMA, FOLDER_ORIGINAL_SIZE_TABLE, FOLDER_ORIGINAL_SIZE_TRIGGERS,
                           backfill_folder_original_sizes, backfill_file_detection_times,
                           FILE_DETECTION_SCHEMA, FILE_DETECTION_TABLE, FILE_DETECTION_TRIGGERS,
                           JOB_CLOCK_TRIGGERS, legacy_job_clock_trigger,
                           PREVIOUS_JOB_TIMES_SCHEMA, PREVIOUS_JOB_TIMES_TABLE, PREVIOUS_JOB_TIMES_TRIGGERS,
                           MISSING_OUTPUT_SCHEMA, MISSING_OUTPUT_TABLE, MISSING_OUTPUT_TRIGGERS)
    from queue_controls import (REPROCESS_ATTEMPTS_SCHEMA, REPROCESS_ATTEMPTS_TABLE,
                                REPROCESS_ATTEMPTS_TRIGGERS, STATUS_EDIT_TRIGGERS)
    import draftboard
    from job_lifecycle import (DRAFTBOARD_RECEIPT_SCHEMAS, MANUAL_UPLOAD_NAMES_TABLE, MANUAL_UPLOAD_NAMES_SCHEMA,
                               backfill_manual_upload_names)

    entries = manifest["schema"]
    existing = {name for kind, name, _, _ in entries if kind == "table"}
    storage = (*DRAFTBOARD_RECEIPT_SCHEMAS, *draftboard.STORAGE_SCHEMAS,
               (MISSING_OUTPUT_TABLE, MISSING_OUTPUT_SCHEMA),
               (LIVE_OUTPUT_TABLE, LIVE_OUTPUT_SCHEMA),
               (FOLDER_FAILURE_REASON_TABLE, FOLDER_FAILURE_REASON_SCHEMA),
               (FOLDER_ORIGINAL_SIZE_TABLE, FOLDER_ORIGINAL_SIZE_SCHEMA),
               (FILE_DETECTION_TABLE, FILE_DETECTION_SCHEMA),
               (PREVIOUS_JOB_TIMES_TABLE, PREVIOUS_JOB_TIMES_SCHEMA),
               *DROP_SSO_SCHEMAS, (GUARD_TABLE, GUARD_SCHEMA),
               (PREVIOUS_OUTPUTS_TABLE, PREVIOUS_OUTPUTS_SCHEMA),
               (TYPE_LINKS_TABLE, TYPE_LINKS_SCHEMA), (CREATION_ORDER_TABLE, CREATION_ORDER_SCHEMA),
               (ASSIGNMENTS_TABLE, ASSIGNMENTS_SCHEMA), (DISPATCH_GUARD_TABLE, DISPATCH_GUARD_SCHEMA),
               (RETIRED_SCRATCH_TABLE, RETIRED_SCRATCH_SCHEMA),
               (REPLACED_JOBS_TABLE, REPLACED_JOBS_SCHEMA),
               (REPROCESS_ATTEMPTS_TABLE, REPROCESS_ATTEMPTS_SCHEMA), (TAG_ORDER_TABLE, TAG_ORDER_SCHEMA),
               (MANUAL_UPLOAD_NAMES_TABLE, MANUAL_UPLOAD_NAMES_SCHEMA),
               (RUNNER_BOUNDARY_TABLE, RUNNER_BOUNDARY_SCHEMA),
               (FENRUS_TABLE, FENRUS_SCHEMA),
               (console_preferences.TABLE, console_preferences.SCHEMA),
               (backup_copies.TABLE, backup_copies.SCHEMA),
               *processing_guards.STORAGE_SCHEMAS, *library_health.STORAGE_SCHEMAS, *rehearsal.STORAGE_SCHEMAS, *job_retries.STORAGE_SCHEMAS, *library_order.STORAGE_SCHEMAS, *event_hooks.STORAGE_SCHEMAS, *watched.STORAGE_SCHEMAS, *explore.STORAGE_SCHEMAS, *player.STORAGE_SCHEMAS, *disc_drives.STORAGE_SCHEMAS, *directory_sign_in.STORAGE_SCHEMAS, *settings_file.STORAGE_SCHEMAS, *shared_links.STORAGE_SCHEMAS, *shared_collections.STORAGE_SCHEMAS,
               *remote_storage.STORAGE_SCHEMAS, *feeds.STORAGE_SCHEMAS, *torrents.STORAGE_SCHEMAS, *media_requests.STORAGE_SCHEMAS, *duplicates.STORAGE_SCHEMAS, *monitoring.STORAGE_SCHEMAS, *two_step.STORAGE_SCHEMAS,
               (server_upgrade_backup.TABLE, server_upgrade_backup.SCHEMA))
    missing = [(table, schema) for table, schema in storage if table not in existing]
    triggers = {name for kind, name, _, _ in entries if kind == "trigger"}
    new_triggers = [["trigger", name, "jobs", ddl]
                    for name, ddl in (MISSING_OUTPUT_TRIGGERS | LIVE_OUTPUT_TRIGGERS | FOLDER_FAILURE_REASON_TRIGGERS |
                                      FOLDER_ORIGINAL_SIZE_TRIGGERS | FILE_DETECTION_TRIGGERS |
                                      PREVIOUS_JOB_TIMES_TRIGGERS | RUNNER_BOUNDARY_TRIGGERS).items()
                    if name not in triggers and name not in JOB_CLOCK_TRIGGERS]
    clock_changed = False
    for name, ddl in JOB_CLOCK_TRIGGERS.items():
        canonical = ["trigger", name, "jobs", ddl]
        index = next((i for i, entry in enumerate(entries) if entry[:3] == canonical[:3]), None)
        if index is None:
            new_triggers.append(canonical)
        elif legacy_job_clock_trigger(name, entries[index][3]):
            entries[index] = canonical
            clock_changed = True
    new_triggers.extend(["trigger", name, table, ddl] for name, (table, ddl) in
                        (PREVIOUS_OUTPUT_TRIGGERS | draftboard.WIRE_TRIGGERS | rehearsal.TASK_TRIGGERS | job_retries.TRIGGERS).items()
                        if name not in triggers)
    new_triggers.extend(["trigger", name, table, ddl]
                        for name, (table, ddl) in CREATION_ORDER_TRIGGERS.items() if name not in triggers)
    if "retain_retired_failure_scratch" not in triggers:
        new_triggers.append(["trigger", "retain_retired_failure_scratch", "failure_runs", RETIRED_SCRATCH_TRIGGER])
    reprocess_triggers_changed = False
    for name, (table, ddl) in (REPROCESS_ATTEMPTS_TRIGGERS | STATUS_EDIT_TRIGGERS).items():
        canonical = ["trigger", name, table, ddl]
        index = next((i for i, entry in enumerate(entries) if entry[:3] == canonical[:3]), None)
        if index is None:
            new_triggers.append(canonical)
        elif entries[index] != canonical:
            entries[index] = canonical
            reprocess_triggers_changed = True
    if "remove_file_tag_order" not in triggers:
        new_triggers.append(["trigger", "remove_file_tag_order", "jobs", TAG_ORDER_CLEANUP])
    if "remove_replaced_library_job" not in triggers:
        new_triggers.append(["trigger", "remove_replaced_library_job", "jobs", REPLACED_JOBS_CLEANUP])
    if missing:
        with closing(sqlite3.connect(":memory:")) as template:
            for table, schema in missing:
                template.execute(schema)
                if table == draftboard.WIRE_EVENTS_TABLE:
                    template.execute(draftboard.WIRE_INDEX)
                create(template, table, schema, layout(template, table))
                entries.append(["table", table, table, schema])
                if table == draftboard.WIRE_EVENTS_TABLE:
                    entries.append(["index", draftboard.WIRE_INDEX_NAME, table, draftboard.WIRE_INDEX])
    refund = ["trigger", REFUND_TRIGGER, "jobs", REFUND_SCHEMA]
    refund_index = next((index for index, (kind, name, _, _) in enumerate(entries)
                         if kind == "trigger" and name == REFUND_TRIGGER), None)
    refund_changed = refund_index is None or entries[refund_index] != refund
    if refund_index is None:
        entries.insert(0, refund)
    elif refund_changed:
        entries[refund_index] = refund
    default_index = next((entry for entry in entries if entry[:3] == ["index","default_failure","failure_flows"]), None)
    if default_index is not None:
        drop_default_index()
        entries.remove(default_index)
    job_triggers_changed = False
    terminal_triggers = {
        "on_job_failure": ("jobs", DEFAULT_TRIGGER),
        TASK_JOB_CHANGE_NAME: ("jobs", TASK_JOB_CHANGE),
        **FAILURE_TASK_TRIGGERS,
    }
    for name, (table, definition) in terminal_triggers.items():
        expected = ["trigger", name, table, definition]
        index = next((index for index, entry in enumerate(entries) if entry[:3] == expected[:3]), None)
        if index is None:
            new_triggers.append(expected)
        elif entries[index] != expected:
            entries[index] = expected
            job_triggers_changed = True
    if (CREATION_ORDER_TABLE, CREATION_ORDER_SCHEMA) in missing:
        backfill_creation_order(con)
    if (REPLACED_JOBS_TABLE, REPLACED_JOBS_SCHEMA) in missing:
        backfill_replaced_jobs(con)
    if (FOLDER_ORIGINAL_SIZE_TABLE, FOLDER_ORIGINAL_SIZE_SCHEMA) in missing:
        backfill_folder_original_sizes(con)
    if (FILE_DETECTION_TABLE, FILE_DETECTION_SCHEMA) in missing:
        backfill_file_detection_times(con)
    if any(table == draftboard.CLIENT_STORAGE_TABLE for table, _ in missing):
        draftboard.backfill_storage(con)
    if (MANUAL_UPLOAD_NAMES_TABLE, MANUAL_UPLOAD_NAMES_SCHEMA) in missing:
        backfill_manual_upload_names(con)
    if missing or new_triggers or reprocess_triggers_changed or clock_changed or refund_changed or default_index or job_triggers_changed:
        entries.extend(new_triggers)
        con.execute(f"UPDATE {identifier(MANIFEST)} SET snapshot=?", (json.dumps(manifest),))
    return bool(new_triggers or reprocess_triggers_changed or clock_changed or refund_changed or job_triggers_changed)


def migrate_workflow_reprocess_targets(con, manifest, columns, add):
    from queue_controls import (REPROCESS_ATTEMPTS_SCHEMA, REPROCESS_ATTEMPTS_TABLE,
                                REPROCESS_TARGET_COLUMN, backfill_workflow_reprocess_targets)

    entries = manifest["schema"]
    index, entry = next((i, entry) for i,entry in enumerate(entries)
                        if entry[:3] == ["table", REPROCESS_ATTEMPTS_TABLE, REPROCESS_ATTEMPTS_TABLE])
    if "targeted" not in columns:
        add(REPROCESS_TARGET_COLUMN)
    elif entry[3] == REPROCESS_ATTEMPTS_SCHEMA:
        return
    if "targeted" not in entry[3]:
        backfill_workflow_reprocess_targets(con)
    entries[index] = [*entry[:3], REPROCESS_ATTEMPTS_SCHEMA]
    con.execute(f"UPDATE {identifier(MANIFEST)} SET snapshot=?", (json.dumps(manifest),))


def migrate_job_controls(con, manifest, columns, add):
    from queue_controls import JOB_CONTROL_COLUMNS, backfill_processing_order, backfill_signed_workflow_metadata

    entries = manifest["schema"]
    index, entry = next((index, entry) for index, entry in enumerate(entries)
                        if entry[:3] == ["table", "job_controls", "job_controls"])
    with closing(sqlite3.connect(":memory:")) as template:
        template.execute(entry[3])
        for definition in JOB_CONTROL_COLUMNS:
            name = definition.split()[0]
            if name not in columns:
                add(definition)
            if name not in entry[3]:
                template.execute(f"ALTER TABLE job_controls ADD COLUMN {definition}")
        schema, = template.execute("SELECT sql FROM sqlite_schema WHERE name='job_controls'").fetchone()
    backfill_processing_order(con)
    if "signed_workflow_metadata" not in entry[3] or "signed_workflow_metadata" not in columns:
        backfill_signed_workflow_metadata(con)
    if schema != entry[3]:
        entries[index] = [*entry[:3], schema]
        con.execute(f"UPDATE {identifier(MANIFEST)} SET snapshot=?", (json.dumps(manifest),))


def migrate_event_messages(con, manifest, columns, add):
    from job_events import MESSAGE_BYTES_COLUMN

    entries = manifest["schema"]
    index = next(i for i, entry in enumerate(entries) if entry[:3] == ["table", "events", "events"])
    entry = entries[index]
    if "message_bytes" not in columns:
        add()
    if "message_bytes" not in entry[3]:
        with closing(sqlite3.connect(":memory:")) as template:
            template.execute(entry[3])
            template.execute(f"ALTER TABLE events ADD COLUMN {MESSAGE_BYTES_COLUMN}")
            schema, = template.execute("SELECT sql FROM sqlite_schema WHERE name='events'").fetchone()
        entries[index] = [*entry[:3], schema]
        con.execute(f"UPDATE {identifier(MANIFEST)} SET snapshot=?", (json.dumps(manifest),))


def migrate_failure_runs(con, manifest, columns, add_column, add_index):
    from failure_flows import RUN_COLUMNS, SCRATCH_CLEANUP_INDEX, TERMINAL_TASK_INDEX

    entries = manifest["schema"]
    index = next(i for i, entry in enumerate(entries) if entry[:3] == ["table", "failure_runs", "failure_runs"])
    entry = entries[index]
    indexes = [["index", name, "failure_runs", statement] for name, statement in (
        ("failure_scratch_cleanup", SCRATCH_CLEANUP_INDEX), ("failure_task_ownership", TERMINAL_TASK_INDEX))]
    with closing(sqlite3.connect(":memory:")) as template:
        template.execute(entry[3])
        previous = {row[1] for row in template.execute("PRAGMA table_info(failure_runs)")}
        for definition in RUN_COLUMNS:
            if definition.split()[0] not in previous:
                template.execute(f"ALTER TABLE failure_runs ADD COLUMN {definition}")
        runtime_names = {definition.split()[0] for definition in RUN_COLUMNS}
        for column in template.execute("PRAGMA table_xinfo(failure_runs)"):
            if column[1] in runtime_names and column[1] not in columns:
                add_column(column)
        schema, = template.execute("SELECT sql FROM sqlite_schema WHERE name='failure_runs'").fetchone()
    for _, name, _, statement in indexes:
        add_index(name, statement)
    missing = [index for index in indexes if index not in entries]
    if schema != entry[3] or missing:
        entries[index] = [*entry[:3], schema]
        entries.extend(missing)
        con.execute(f"UPDATE {identifier(MANIFEST)} SET snapshot=?", (json.dumps(manifest),))


def migrate_failure_entry_step(con, manifest, columns, add_column):
    from failure_flows import ENTRY_STEP_COLUMN

    entries = manifest["schema"]
    index = next(i for i, item in enumerate(entries) if item[:3] == ["table", "failure_flows", "failure_flows"])
    entry = entries[index]
    with closing(sqlite3.connect(":memory:")) as template:
        template.execute(entry[3])
        previous = {row[1] for row in template.execute("PRAGMA table_info(failure_flows)")}
        if "entry_step" not in previous:
            template.execute(f"ALTER TABLE failure_flows ADD COLUMN {ENTRY_STEP_COLUMN}")
        if "entry_step" not in columns:
            column = next(row for row in template.execute("PRAGMA table_xinfo(failure_flows)") if row[1] == "entry_step")
            add_column(column)
        schema, = template.execute("SELECT sql FROM sqlite_schema WHERE name='failure_flows'").fetchone()
    if schema != entry[3]:
        entries[index] = [*entry[:3], schema]
        con.execute(f"UPDATE {identifier(MANIFEST)} SET snapshot=?", (json.dumps(manifest),))


def migrate_report_controls(con, manifest, columns, add_column):
    from report_schedules import CONTROL_COLUMNS

    entries = manifest["schema"]
    index = next(i for i, entry in enumerate(entries) if entry[:3] == ["table", "report_schedules", "report_schedules"])
    entry = entries[index]
    with closing(sqlite3.connect(":memory:")) as template:
        template.execute(entry[3])
        known_columns = {row[1] for row in template.execute("PRAGMA table_info(report_schedules)")}
        for name, definition in CONTROL_COLUMNS.items():
            if name not in known_columns:
                template.execute(f"ALTER TABLE report_schedules ADD COLUMN {name} {definition}")
        for column in template.execute("PRAGMA table_xinfo(report_schedules)"):
            if column[1] in CONTROL_COLUMNS and column[1] not in columns:
                add_column(column)
        schema, = template.execute("SELECT sql FROM sqlite_schema WHERE name='report_schedules'").fetchone()
    if schema != entry[3]:
        entries[index] = [*entry[:3], schema]
        con.execute(f"UPDATE {identifier(MANIFEST)} SET snapshot=?", (json.dumps(manifest),))


def migrate_discovered_media(con, manifest, physical_columns, add_column):
    """Keep the catalog and portable backup definitions in sync."""
    entries = manifest["schema"]
    changed = False
    for table, name, kind in (("report_jobs", "discovered_media", "TEXT"),):
        index = next(i for i, entry in enumerate(entries) if entry[:3] == ["table", table, table])
        entry = entries[index]
        with closing(sqlite3.connect(":memory:")) as template:
            template.execute(entry[3])
            known = {row[1] for row in template.execute(f"PRAGMA table_info({table})")}
            if name not in known:
                template.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
                definition, = template.execute("SELECT sql FROM sqlite_schema WHERE name=?", (table,)).fetchone()
                entries[index] = [*entry[:3], definition]
                changed = True
            if (table, name) not in physical_columns:
                column = next(row for row in template.execute(f"PRAGMA table_xinfo({table})") if row[1] == name)
                add_column(table, column)
    if changed:
        con.execute(f"UPDATE {identifier(MANIFEST)} SET snapshot=?", (json.dumps(manifest),))


def migrate_public_object_names(con, manifest, replace_index):
    from public_api import OBJECTS_SCHEMA, OBJECT_NAME_INDEX, OBJECT_NAME_SCHEMA

    entries = manifest["schema"]
    for index, (kind, name, table, _) in enumerate(entries):
        if kind == "table" and name == "public_objects":
            if any(item[:2] == ["index", OBJECT_NAME_INDEX] for item in entries):
                return
            replace_index()
            entries[index] = ["table", name, table, OBJECTS_SCHEMA]
            entries.append(["index", OBJECT_NAME_INDEX, table, OBJECT_NAME_SCHEMA])
            con.execute(f"UPDATE {identifier(MANIFEST)} SET snapshot=?", (json.dumps(manifest),))
            return


def initialize_runtime(con, data, *, install_triggers=True):
    from psycopg import sql
    from failure_flows import upgrade_saved_plans
    from draftboard import WIRE_EVENTS_TABLE, WIRE_TRIGGERS

    def create_storage(template, table, ddl, definition):
        create_table(con.connection, table, ddl, definition)
        if table == WIRE_EVENTS_TABLE:
            create_indexes(template, con.connection, table, definition[2])

    manifest = read_manifest(con.connection)
    names_changed = former_names.rename_server_manifest(con, manifest, WIRE_TRIGGERS)
    if former_names.retire_server_records(con, manifest) or names_changed:
        con.execute(f"UPDATE {identifier(MANIFEST)} SET snapshot=?", (json.dumps(manifest),))
    def replace_public_name_index():
        from public_api import OBJECT_NAME_SCHEMA

        con.execute("DROP INDEX IF EXISTS hf_public_objects_2")
        con.execute(OBJECT_NAME_SCHEMA.replace("CREATE INDEX ", "CREATE INDEX IF NOT EXISTS ", 1))
    migrate_public_object_names(con, manifest, replace_public_name_index)
    migrate_update_channel(con, manifest, con.execute)
    portal_columns = {row[0] for row in con.execute("""SELECT column_name FROM information_schema.columns
        WHERE table_schema=current_schema() AND table_name='drop_policy'""")}
    install_portal_trigger = migrate_drop_portal(
        con,manifest,portal_columns,
        lambda column, definition: con.execute(
            f"ALTER TABLE drop_policy ADD COLUMN {column[1]} {definition}"))
    install_storage_triggers = migrate_runtime_storage(
        con, manifest, create_storage,
        drop_default_index=lambda: con.execute("DROP INDEX IF EXISTS default_failure"))
    install_report_clock_trigger = ensure_report_transfer_clock(con.connection, manifest["schema"])
    if install_report_clock_trigger:
        con.execute(f"UPDATE {identifier(MANIFEST)} SET snapshot=?", (json.dumps(manifest),))
    reprocess_columns = {row[0] for row in con.execute("""SELECT column_name FROM information_schema.columns
        WHERE table_schema=current_schema() AND table_name='workflow_reprocess_attempts'""")}
    migrate_workflow_reprocess_targets(con, manifest, reprocess_columns,
        lambda definition: con.execute(f"ALTER TABLE workflow_reprocess_attempts ADD COLUMN {definition}"))
    control_columns = {row[0] for row in con.execute("""SELECT column_name FROM information_schema.columns
        WHERE table_schema=current_schema() AND table_name='job_controls'""")}
    migrate_job_controls(con, manifest, control_columns,
        lambda definition: con.execute(f"ALTER TABLE job_controls ADD COLUMN {definition}"))
    event_columns = {row[0] for row in con.execute("""SELECT column_name FROM information_schema.columns
        WHERE table_schema=current_schema() AND table_name='events'""")}
    migrate_event_messages(con, manifest, event_columns,
        lambda: con.execute("ALTER TABLE events ADD COLUMN message_bytes bytea"))
    failure_run_columns = {row[0] for row in con.execute("""SELECT column_name FROM information_schema.columns
        WHERE table_schema=current_schema() AND table_name='failure_runs'""")}
    migrate_failure_runs(con, manifest, failure_run_columns,
        lambda column: con.execute(f"ALTER TABLE failure_runs ADD COLUMN {pg_column('failure_runs', column, None, ())}"),
        lambda _, statement: con.execute(statement.replace("CREATE INDEX ", "CREATE INDEX IF NOT EXISTS ", 1)))
    failure_columns = {row[0] for row in con.execute("""SELECT column_name FROM information_schema.columns
        WHERE table_schema=current_schema() AND table_name='failure_flows'""")}
    migrate_failure_entry_step(con, manifest, failure_columns,
        lambda column: con.execute(f"ALTER TABLE failure_flows ADD COLUMN {pg_column('failure_flows', column, None, ())}"))
    report_columns = {row[0] for row in con.execute("""SELECT column_name FROM information_schema.columns
        WHERE table_schema=current_schema() AND table_name='report_schedules'""")}
    migrate_report_controls(con, manifest, report_columns,
        lambda column: con.execute(f"ALTER TABLE report_schedules ADD COLUMN {pg_column('report_schedules', column, None, ())}"))
    allocation_columns = set(con.execute("""SELECT table_name,column_name FROM information_schema.columns
        WHERE table_schema=current_schema() AND table_name IN ('report_jobs')""").fetchall())
    migrate_discovered_media(con, manifest, allocation_columns,
        lambda table, column: con.execute(f"ALTER TABLE {identifier(table)} ADD COLUMN {pg_column(table, column, None, ())}"))
    if not manifest.get("database_id"):
        manifest["database_id"] = uuid4().hex
        con.execute(f"UPDATE {identifier(MANIFEST)} SET snapshot=?", (json.dumps(manifest),))
    if install_triggers or names_changed or install_storage_triggers or install_portal_trigger or install_report_clock_trigger:
        server_database_triggers.install(con.connection, manifest["schema"])
    server_database_audit.install(con.connection)
    con.execute(RUNTIME_METADATA)
    columns = con.execute("""SELECT table_name FROM information_schema.columns
        WHERE table_schema=current_schema() AND column_name='expires' AND data_type='bigint'""").fetchall()
    for table, in columns:
        if table in FRACTIONAL_EXPIRY:
            con.connection.execute(sql.SQL("ALTER TABLE {} ALTER COLUMN expires TYPE double precision")
                                   .format(sql.Identifier(table)))
    credential_store.validate(con)
    upgrade_saved_plans(con)
    con.execute("DELETE FROM leases")
    con.execute("""UPDATE jobs SET status='Queued',stage='' WHERE status='Running'
                  AND NOT EXISTS (SELECT 1 FROM leases WHERE job=jobs.id)
                  AND NOT EXISTS (SELECT 1 FROM assigned_failure_runs WHERE job=jobs.id)""")


def migrate_drop_portal(con, manifest, physical_columns, add):
    from console_sessions import retirement_schema
    from drop_accounts import PORTAL_POLICY_COLUMNS

    entries = manifest["schema"]
    index, entry = next((index, entry) for index, entry in enumerate(entries)
                        if entry[0] == "table" and entry[1] == "drop_policy")
    trigger = "retire_drop_sessions_lifetime"
    needs_trigger = not any(kind == "trigger" and name == trigger for kind, name, _, _ in entries)
    with closing(sqlite3.connect(":memory:")) as template:
        template.execute(entry[3])
        old = {row[1] for row in template.execute("PRAGMA table_info(drop_policy)")}
        for name, definition in PORTAL_POLICY_COLUMNS.items():
            if name not in old:
                template.execute(f"ALTER TABLE drop_policy ADD COLUMN {name} {definition}")
        for column in template.execute("PRAGMA table_xinfo(drop_policy)"):
            name = column[1]
            if name in PORTAL_POLICY_COLUMNS and name not in physical_columns:
                add(column, PORTAL_POLICY_COLUMNS[name])
        schema, = template.execute("SELECT sql FROM sqlite_schema WHERE name='drop_policy'").fetchone()
    if schema != entry[3] or needs_trigger:
        entries[index] = ["table", "drop_policy", "drop_policy", schema]
        if needs_trigger:
            # PostgreSQL names existing triggers by reverse manifest order.
            entries.insert(0, ["trigger", trigger, "drop_sessions", retirement_schema("drop_sessions")])
        con.execute(f"UPDATE {identifier(MANIFEST)} SET snapshot=?", (json.dumps(manifest),))
    return needs_trigger


def inventory(source):
    entries = list(source.execute("""SELECT type,name,tbl_name,sql FROM sqlite_schema
        WHERE sql IS NOT NULL AND name NOT GLOB 'sqlite_*' ORDER BY rowid"""))
    entries = [row for row in entries if row[1] not in former_names.RETIRED]
    tables = {name for kind, name, _, _ in entries if kind == "table"}
    if not {"flows", "jobs", "settings"} <= tables or MANIFEST in tables:
        raise ValueError("Choose a Noctiflux server SQLite database")
    if any(kind not in ("table", "index", "trigger") for kind, _, _, _ in entries):
        raise ValueError("Unsupported objects in the Noctiflux SQLite schema")
    return entries


def layout(source, table):
    name = identifier(table)
    columns = list(source.execute(f"PRAGMA table_xinfo({name})"))
    if any(row[6] for row in columns) or source.execute(f"PRAGMA foreign_key_list({name})").fetchone():
        raise ValueError(f"Unsupported generated columns or foreign keys in {table}")
    indexes = list(source.execute(f"PRAGMA index_list({name})"))
    pk = [row[1] for row in sorted(columns, key=lambda row: row[5]) if row[5]]
    # Integer primary keys without a separate index alias the SQLite rowid.
    alias = (pk[0] if len(pk) == 1 and not any(row[3] == "pk" for row in indexes)
             and any(row[1] == pk[0] and row[2].upper() == "INTEGER" for row in columns) else None)
    names = [row[1] for row in columns]
    if not alias and any(column.casefold() in ("rowid", "_rowid_", "oid") for column in names):
        raise ValueError(f"Unsupported SQLite row identity for {table}")
    return columns, pk, indexes, alias or "rowid", names if alias else names + ["rowid"]


def pg_column(table, column, alias, primary):
    _, name, kind, required, default, _, _ = column
    quoted = identifier(name)
    if kind.upper() not in TYPE_MAP:
        raise ValueError(f"Unsupported SQLite column type for {name}")
    storage = "double precision" if name == "expires" and table in FRACTIONAL_EXPIRY else TYPE_MAP[kind.upper()]
    result = f"{quoted} {storage}"
    if name == alias:
        return result + " GENERATED BY DEFAULT AS IDENTITY"
    if required or name in primary:
        result += " NOT NULL"
    if default is not None:
        if default.upper() == "CURRENT_TIMESTAMP" and kind.upper() == "TEXT":
            result += f" DEFAULT {server_database_triggers.UTC_TEXT}"
        elif DEFAULT.fullmatch(default):
            result += f" DEFAULT {default}"
        else:
            raise ValueError(f"Unsupported SQLite default for {name}")
    return result


def create_table(dest, table, ddl, definition):
    columns, primary, _, rowid, names = definition
    table_name = identifier(table)
    declared = [pg_column(table, row, rowid, primary) for row in columns]
    if len(names) > len(columns):
        declared.append('"rowid" bigint GENERATED BY DEFAULT AS IDENTITY UNIQUE')
    if primary:
        declared.append(f"PRIMARY KEY ({projection(primary)})")
    checks = SINGLETON.findall(ddl)
    if len(checks) != len(re.findall(r"\bCHECK\s*\(", ddl, re.IGNORECASE)):
        raise ValueError(f"Unsupported SQLite check constraint in {table}")
    declared.extend(f"CHECK ({identifier(column)}=1)" for column in checks)
    dest.execute(f"CREATE TABLE {table_name} (" + ", ".join(declared) + ")")


def create_indexes(source, dest, table, indexes):
    quoted_table = identifier(table)
    for _, name, unique, origin, partial in indexes:
        columns = [row for row in source.execute(f"PRAGMA index_xinfo({identifier(name)})") if row[5]]
        if any(row[1] < 0 or row[4] not in ("BINARY", "NOCASE") for row in columns):
            raise ValueError(f"Unsupported SQLite index {name}")
        if origin == "pk" and all(row[4] == "BINARY" for row in columns):
            continue
        # SQLite folds ASCII in NOCASE indexes and leaves other codepoints intact.
        terms = []
        for _, _, column, desc, collation, _ in columns:
            term = identifier(column)
            if collation == "NOCASE":
                term = f"translate({term}, '{ASCII_UPPER}', '{ASCII_LOWER}')"
            terms.append(term + (" DESC" if desc else ""))
        if origin == "c":
            target_name = identifier(name)
        else:
            target_name = identifier(f"hf_{name.removeprefix('sqlite_autoindex_')}")
        predicate = ""
        if partial:
            entry = source.execute("SELECT sql FROM sqlite_schema WHERE name=?", (name,)).fetchone()[0]
            expected = INDEX_PREDICATES.get(name)
            if not expected or not entry.endswith(" WHERE " + expected):
                raise ValueError(f"Unsupported partial SQLite index {name}")
            predicate = " WHERE " + expected
        kind = "UNIQUE INDEX" if unique else "INDEX"
        dest.execute(f"CREATE {kind} {target_name} ON {quoted_table} (" + ", ".join(terms) + ")" + predicate)


def read_statement(table, names, rowid):
    return f"SELECT {projection(names)} FROM {identifier(table)} ORDER BY {identifier(rowid)}"


def batches(cursor):
    while rows := cursor.fetchmany(128):
        yield rows


def verify_rows(left, right, table):
    count = 0
    for source_rows in batches(left):
        if list(source_rows) != list(right.fetchmany(len(source_rows))):
            raise ValueError(f"Database copy verification failed for {table}")
        count += len(source_rows)
    if right.fetchone() is not None:
        raise ValueError(f"Database copy verification failed for {table}")
    return count


def sqlite_sequence(db):
    if db.execute("SELECT 1 FROM sqlite_schema WHERE name='sqlite_sequence'").fetchone():
        return list(db.execute("SELECT name,seq FROM sqlite_sequence ORDER BY name"))
    return []


def snapshot_manifest(source, entries, sequences):
    return {"version": 1, "schema": entries, "sequence": list(sequences.items()), "database_id": uuid4().hex,
            "user_version": source.execute("PRAGMA user_version").fetchone()[0],
            "application_id": source.execute("PRAGMA application_id").fetchone()[0]}


def ensure_report_transfer_clock(dest, entries):
    from reporting import (POSTGRES_TRANSFER_CLOCK_DELETE, POSTGRES_TRANSFER_CLOCK_SCHEMA,
                           POSTGRES_TRANSFER_CLOCK_TABLE, POSTGRES_TRANSFER_CLOCK_TRIGGER)

    tables = {name for kind, name, _, _ in entries if kind == "table"}
    if "report_jobs" not in tables:
        return False
    changed = False
    if POSTGRES_TRANSFER_CLOCK_TABLE not in tables:
        with closing(sqlite3.connect(":memory:")) as template:
            template.execute(POSTGRES_TRANSFER_CLOCK_SCHEMA)
            create_table(dest, POSTGRES_TRANSFER_CLOCK_TABLE, POSTGRES_TRANSFER_CLOCK_SCHEMA,
                         layout(template, POSTGRES_TRANSFER_CLOCK_TABLE))
        entries.append(["table", POSTGRES_TRANSFER_CLOCK_TABLE, POSTGRES_TRANSFER_CLOCK_TABLE,
                        POSTGRES_TRANSFER_CLOCK_SCHEMA])
        changed = True
    if not any(kind == "trigger" and name == POSTGRES_TRANSFER_CLOCK_DELETE for kind, name, _, _ in entries):
        entries.append(["trigger", POSTGRES_TRANSFER_CLOCK_DELETE, "jobs", POSTGRES_TRANSFER_CLOCK_TRIGGER])
        changed = True
    return changed


def record_report_transfer_clock(source, dest, entries):
    from reporting import FILE_DETECTION_TABLE, POSTGRES_TRANSFER_CLOCK_TABLE

    tables = {name for kind, name, _, _ in entries if kind == "table"}
    if "report_jobs" not in tables:
        return
    report_columns = {column[1] for column in source.execute("PRAGMA table_info(report_jobs)")}
    attempt = "r.attempt" if "attempt" in report_columns else "0"
    detected = "d.detected" if FILE_DETECTION_TABLE in tables else "r.queued"
    join = "LEFT JOIN report_file_detection d ON d.job=r.job" if FILE_DETECTION_TABLE in tables else ""
    dest.execute(f"DELETE FROM {POSTGRES_TRANSFER_CLOCK_TABLE}")
    # Record the source values alongside the verified copy. The report can
    # use the migrated precision while an export still returns the raw data.
    dest.execute(f"""WITH transferred AS (
        SELECT r.job, {attempt} AS attempt,
            CASE WHEN length(r.queued)>23 THEN r.queued END AS queued,
            CASE WHEN length(r.finished)>23 THEN r.finished END AS finished,
            CASE WHEN length({detected})>23 THEN {detected} END AS detected
        FROM report_jobs r {join}
    ) INSERT INTO {POSTGRES_TRANSFER_CLOCK_TABLE}(job,attempt,queued,finished,detected)
        SELECT job,attempt,queued,finished,detected FROM transferred
        WHERE queued IS NOT NULL OR finished IS NOT NULL OR detected IS NOT NULL""")


def write_postgres(source, dest, entries, *, restore=None, seed_owner=None):
    transaction = PostgresConnection(dest)
    transaction.execute("BEGIN IMMEDIATE")
    if restore is not None:
        prior = read_manifest(dest)
        if prior.get("database_id") != restore["database_id"]:
            raise ValueError("The staged restore belongs to another PostgreSQL database")
        tables = [name for kind, name, _, _ in prior["schema"] if kind == "table"]
        dest.execute(f"DROP TABLE {projection([*tables, MANIFEST])}")
    elif dest.execute("""SELECT 1 FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
                      WHERE n.nspname=current_schema() LIMIT 1""").fetchone():
        raise DatabaseUnavailable("Choose an empty PostgreSQL schema for the Noctiflux database")
    sequences = dict(sqlite_sequence(source))
    counts = {}
    for kind, table, _, ddl in entries:
        if kind != "table":
            continue
        definition = layout(source, table)
        _, _, indexes, rowid, names = definition
        create_table(dest, table, ddl, definition)
        read = read_statement(table, names, rowid)
        with dest.cursor() as cursor, cursor.copy(
                f"COPY {identifier(table)} ({projection(names)}) FROM STDIN") as transfer:
            for row in source.execute(read):
                transfer.write_row(row)
        with dest.cursor(name="hf_verify_rows") as verify:
            verify.execute(read)
            counts[table] = verify_rows(source.execute(read), verify, table)
        create_indexes(source, dest, table, indexes)
        sequence = max(source.execute(f"SELECT max({identifier(rowid)}) FROM {identifier(table)}").fetchone()[0] or 0,
                       sequences.get(table, 0))
        if sequence > 0:
            transaction.execute("SELECT setval(pg_get_serial_sequence(?, ?), ?, true)",
                                (identifier(table), rowid, sequence))
    ensure_report_transfer_clock(dest, entries)
    if restore is None:
        record_report_transfer_clock(source, dest, entries)
    dest.execute(f"CREATE TABLE {identifier(MANIFEST)} (snapshot text NOT NULL)")
    manifest = snapshot_manifest(source, entries, sequences)
    if seed_owner is not None:
        manifest["switch_seed"] = seed_owner
    if restore is not None:
        manifest.update(restore)
    dest.execute(f"INSERT INTO {identifier(MANIFEST)} VALUES (%s)", (json.dumps(manifest),))
    server_database_triggers.install(dest, entries)
    return counts


@contextmanager
def sqlite_snapshot(path):
    path = path.expanduser().resolve()
    if not path.is_file():
        raise ValueError("Choose an existing Noctiflux server SQLite database")
    uri = path.as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=10)) as source:
        source.execute("BEGIN")
        backup.verify_database(source)
        yield source, inventory(source)


def prepare(config, path, *, seed_owner=None):
    reject_mysql(config)
    with sqlite_snapshot(path) as (source, entries):
        credential_store.validate(source)
        with postgres(config, read_only=False) as dest:
            return write_postgres(source, dest, entries, seed_owner=seed_owner)


def incomplete_seed(manifest, seed):
    owner = manifest.get("switch_seed")
    if owner is None:
        return False
    if seed is None or seed.owner != owner:
        raise ValueError("The database contains an unfinished switch from another startup")
    return True


def transfer_tables(manifest):
    return [name for kind, name, _, _ in manifest["schema"] if kind == "table"] + [MANIFEST]


def install_restore(con, candidate, document):
    if con.execute("SHOW synchronous_commit").fetchone()[0] == "off":
        con.execute("SET LOCAL synchronous_commit=on")
    with sqlite_snapshot(candidate / "queue.sqlite") as (source, entries):
        write_postgres(source, con.connection, entries,
                       restore={"database_id": document["database"], "restore_id": document["id"]})
    initialize_runtime(con, con.data, install_triggers=False)


def read_manifest(source):
    return parse_manifest(source.execute(f"SELECT snapshot FROM {identifier(MANIFEST)} LIMIT 2").fetchall())


def parse_manifest(rows):
    if len(rows) != 1:
        raise ValueError("Expected one Noctiflux database transfer manifest")
    manifest = json.loads(rows[0][0])
    if (not isinstance(manifest, dict) or manifest.get("version") != 1
            or not isinstance(manifest.get("schema"), list) or not isinstance(manifest.get("sequence"), list)):
        raise ValueError("Unsupported Noctiflux database transfer format")
    return manifest


def enable_triggers(config):
    with postgres(config, read_only=False) as target:
        PostgresConnection(target).execute("BEGIN IMMEDIATE")
        entries = read_manifest(target)["schema"]
        return server_database_triggers.install(target, entries)


@contextmanager
def postgres_snapshot_rows(source, table, names, rowid):
    with source.cursor(name="hf_snapshot_rows") as cursor:
        cursor.execute(read_statement(table, names, rowid))
        yield cursor


def postgres_highwater(source, table, rowid):
    value, = source.execute("SELECT pg_sequence_last_value(pg_get_serial_sequence(%s,%s)::regclass)",
                            (identifier(table), rowid)).fetchone()
    return value


def restore_sqlite(source, dest, manifest, *, rows=postgres_snapshot_rows, highwater=postgres_highwater):
    entries = manifest["schema"]
    # Install the triggers after copying all rows so migration has no workflow side effects.
    for kind, name, _, ddl in entries:
        identifier(name)
        if kind not in ("table", "index", "trigger") or not re.match(
                rf"\ACREATE\s+(?:UNIQUE\s+)?{kind}\s+", ddl, re.IGNORECASE):
            raise ValueError("Invalid Noctiflux schema in the PostgreSQL snapshot")
        if kind == "table":
            dest.execute(ddl)
    tables = inventory(dest)
    counts = {}
    sequences = dict(manifest["sequence"])
    for _, table, _, ddl in tables:
        _, _, _, rowid, names = layout(dest, table)
        read = read_statement(table, names, rowid)
        placeholders = ", ".join("?" for _ in names)
        with rows(source, table, names, rowid) as cursor:
            for batch in batches(cursor):
                dest.executemany(f"INSERT INTO {identifier(table)} ({projection(names)}) VALUES ({placeholders})", batch)
        with rows(source, table, names, rowid) as verify:
            counts[table] = verify_rows(dest.execute(read), verify, table)
        if re.search(r"\bAUTOINCREMENT\b", ddl, re.IGNORECASE):
            allocated = highwater(source, table, rowid)
            if allocated is not None:
                sequences[table] = max(allocated, sequences.get(table, 0))
    if dest.execute("SELECT 1 FROM sqlite_schema WHERE name='sqlite_sequence'").fetchone():
        dest.execute("DELETE FROM sqlite_sequence")
        dest.executemany("INSERT INTO sqlite_sequence(name,seq) VALUES (?,?)", sorted(sequences.items()))
    for setting in ("user_version", "application_id"):
        value = manifest.get(setting)
        if type(value) is not int or not -(2**31) <= value < 2**31:
            raise ValueError("Invalid SQLite database header value")
        dest.execute(f"PRAGMA {setting}={value}")
    for kind, _, _, ddl in entries:
        if kind != "table":
            dest.execute(ddl)
    return counts


def reject_mysql(config, *, setting=CONNECTION_SETTING):
    """MySQL and MariaDB were supported once; say so plainly instead of failing in the PostgreSQL driver."""
    prefix = config.casefold()
    if prefix.startswith(("postgres://", "postgresql://")):
        return
    if (prefix.startswith(("mysql://", "mariadb://"))
            or connection_fields(config, setting=setting).get("provider", "").casefold() in ("mysql", "mariadb")):
        raise DatabaseUnavailable("MySQL and MariaDB are no longer supported. Use SQLite or PostgreSQL.")


def copy_to_sqlite(config, dest):
    reject_mysql(config)
    with postgres(config, read_only=True) as source:
        return restore_sqlite(source, dest, read_manifest(source))


def export(config, path, key_file=None):
    sidecar = credential_store.key_path(path.expanduser().absolute())
    published = False
    try:
        with backup.staged_database(path) as dest:
            dest.execute("PRAGMA trusted_schema=OFF")
            dest.execute("BEGIN")
            counts = copy_to_sqlite(config, dest)
            if credential_store.requires_key(dest):
                if key_file is None:
                    raise ValueError("Supply the source SQLite credential key with --key-file")
                key = credential_store.read_key(key_file)
                credential_store.validate(dest, key=key)
                credential_store.publish_key(sidecar, key)
                published = True
        return counts
    except BaseException:
        if published:
            sidecar.unlink(missing_ok=True)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    command = parser.add_mutually_exclusive_group(required=True)
    command.add_argument("--restore", type=Path, metavar="SQLITE", help="copy SQLite into an empty server database")
    command.add_argument("--backup", type=Path, metavar="SQLITE", help="export the server copy to a new SQLite file")
    command.add_argument("--install-triggers", action="store_true",
                         help="update the durable triggers on an existing PostgreSQL copy")
    parser.add_argument("--key-file", type=Path, help="original SQLite credential key for --backup")
    args = parser.parse_args()
    if args.key_file and not args.backup:
        parser.error("--key-file is only used with --backup")
    connection = os.environ.get(CONNECTION_SETTING, "")
    try:
        if args.install_triggers:
            reject_mysql(connection)
            print(f"Installed {enable_triggers(connection)} PostgreSQL triggers from the bundled schema")
            return
        counts = prepare(connection, args.restore) if args.restore else export(connection, args.backup, args.key_file)
    except (OSError, sqlite3.Error, ValueError) as error:
        parser.exit(1, f"{error}\n")
    print(f"Verified {sum(counts.values())} rows in {len(counts)} tables")


if __name__ == "__main__":
    main()
