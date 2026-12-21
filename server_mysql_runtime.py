"""MySQL and MariaDB connections for the Noctiflux main server."""

from contextlib import closing, contextmanager
from functools import lru_cache
import json
import re
import sqlite3
from threading import Lock

import credential_store
import server_database as shared
import server_database_triggers
import server_mysql
import server_mysql_audit


UTC_TEXT = "DATE_FORMAT(UTC_TIMESTAMP(),'%Y-%m-%d %H:%i:%s')"
UTC_MILLISECONDS = "CAST(FLOOR(UNIX_TIMESTAMP(UTC_TIMESTAMP(3))*1000) AS SIGNED)"
ASCII_FOLD = re.compile(r"([\w.]+) COLLATE NOCASE\b", re.I)
CONFLICT = re.compile(r"\s+ON CONFLICT(?:\s*\([^)]*\))?\s+DO\s+(NOTHING\b|UPDATE\s+SET\s+)", re.I)
RETURN_ID = re.compile(r"^(\s*INSERT\s+INTO\s+"
                       r"(?:events|flows|failure_flows|failure_runs|system_tasks|task_runs|webhooks|webhook_runs|repository_items)\b.+)"
                       r"\s+RETURNING\s+(?:rowid|id)\s*$", re.I | re.S)
CREATE_IF_EXISTS = re.compile(r"^\s*CREATE TABLE IF NOT EXISTS\s+(\w+)\s*\(", re.I)
STATUS_WRITE = re.compile(r"^\s*UPDATE\s+jobs\s+SET\b(?:(?!\bWHERE\b).)*?\bstatus\s*=", re.I | re.S)
MODIFIES = re.compile(r"\s*(INSERT|REPLACE|UPDATE|DELETE)\b", re.I)


def json_value(node, collation, path=None):
    value = f"(CASE CAST(JSON_TYPE({node}) AS BINARY) WHEN _binary'NULL' THEN NULL ELSE JSON_UNQUOTE({node}) END)"
    if path in shared.BOOLEAN_MEMBERS:
        return (f"(CASE CAST({value} AS BINARY) WHEN _binary'true' THEN 1 "
                f"WHEN _binary'false' THEN 0 ELSE CAST({value} AS SIGNED) END)")
    if path in shared.INTEGER_MEMBERS:
        return f"CAST({value} AS SIGNED)"
    return f"(CONVERT({value} USING utf8mb4) COLLATE {collation})"


def json_member(match, collation):
    column, path = match.groups()
    return json_value(f"JSON_EXTRACT({column},'$.{path}')", collation, path)


@lru_cache(maxsize=512)
def statement(sql, collation):
    sql = shared.JSON_MEMBER.sub(lambda match: json_member(match, collation), sql)
    sql = re.sub(r"\bunixepoch\(([\w.]+)\)", r"FLOOR(UNIX_TIMESTAMP(\1))", sql, flags=re.I)
    sql = re.sub(r"\bAS (?:BIGINT|INTEGER)\s*\)", "AS SIGNED)", sql, flags=re.I)
    sql = re.sub(r"\bAS DOUBLE PRECISION\s*\)", "AS DOUBLE)", sql, flags=re.I)
    sql = re.sub(r"\bAS TEXT\s*\)", "AS CHAR)", sql, flags=re.I)
    sql = re.sub(r"\b([\w.]+) IS NOT \?", r"NOT (\1 <=> ?)", sql, flags=re.I)
    sql = re.sub(r"\b([\w.]+) IS \?", r"(\1 <=> ?)", sql, flags=re.I)
    sql = ASCII_FOLD.sub(lambda match: server_mysql.fold_ascii(match[1]), sql)
    if "COLLATE NOCASE" in sql.upper():
        raise ValueError("Unsupported case-insensitive MySQL query")
    sql = sql.replace("strftime('%Y-%m-%d %H:%M:%f','now')",
                      "LEFT(DATE_FORMAT(UTC_TIMESTAMP(3),'%Y-%m-%d %H:%i:%s.%f'),23)")
    sql = re.sub(r"strftime\('%s','now'\)", "FLOOR(UNIX_TIMESTAMP())", sql, flags=re.I)
    sql = re.sub(r"strftime\('%s',([\w.]+)\)", r"FLOOR(UNIX_TIMESTAMP(\1))", sql, flags=re.I)
    sql = sql.replace("(julianday('now') - 2440587.5) * 86400.0", "UNIX_TIMESTAMP(UTC_TIMESTAMP(6))")
    sql = re.sub(r"\bCURRENT_TIMESTAMP\b", UTC_TEXT, sql, flags=re.I)
    sql = re.sub(r"\btrigger\b(?=(?:\s*,|\s*=|\s+IN\s*\())", "`trigger`", sql, flags=re.I)
    sql = re.sub(r"\bINSERT OR IGNORE\b", "INSERT IGNORE", sql, flags=re.I)
    sql = re.sub(r"\bINSERT OR REPLACE INTO\b", "REPLACE INTO", sql, flags=re.I)
    conflict = CONFLICT.search(sql)
    if conflict and conflict[1].upper() == "NOTHING":
        return re.sub(r"\bINSERT INTO\b", "INSERT IGNORE INTO", sql[:conflict.start()], count=1, flags=re.I)
    if conflict:
        updates = re.sub(r"\bexcluded\.(\w+)", r"VALUES(\1)", sql[conflict.end():], flags=re.I)
        sql = sql[:conflict.start()] + " ON DUPLICATE KEY UPDATE " + updates
    return sql


def connect(config, collation=None):
    raw = server_mysql.connect(config, shared.SERVER_CONNECTION, collation=collation)
    try:
        with raw.cursor() as cursor:
            cursor.execute("SET SESSION sql_mode='ANSI_QUOTES,NO_BACKSLASH_ESCAPES,PIPES_AS_CONCAT,"
                           "NO_AUTO_VALUE_ON_ZERO,STRICT_TRANS_TABLES,ERROR_FOR_DIVISION_BY_ZERO'")
            cursor.execute("SET time_zone='+00:00'")
            cursor.execute("SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED")
            cursor.execute("SET SESSION innodb_lock_wait_timeout=10")
    except BaseException:
        raw.close()
        raise
    return raw


class Result:
    def __init__(self, cursor, *, named=False, identity=None):
        self.description = cursor.description
        self.lastrowid = cursor.lastrowid
        self.rowcount = cursor.rowcount
        if identity:
            records = [(cursor.lastrowid,)]
        else:
            records = cursor.fetchall() if cursor.description else ()
        if named and cursor.description:
            names = tuple(column[0] for column in cursor.description)
            records = (shared.NamedRow(names, values) for values in records)
        self.rows = iter(records)

    def fetchone(self):
        return next(self.rows, None)

    def fetchall(self):
        return list(self.rows)

    def __iter__(self):
        return self.rows

    def close(self):
        self.rows = iter(())


class Connection:
    native_dml_returning = False

    def __init__(self, raw, data, config, lock, collation):
        self.connection = raw
        self.data = data
        self.config = config
        self.write_lock = lock + ":write"
        self.collation = collation
        self.in_transaction = False
        self.row_factory = None
        self.audit_context = None

    def begin(self):
        if not self.in_transaction:
            with self.connection.cursor() as cursor:
                cursor.execute("SELECT GET_LOCK(%s,10)", (self.write_lock,))
                if cursor.fetchone()[0] != 1:
                    raise sqlite3.OperationalError("Timed out waiting to write to the Noctiflux database")
                cursor.execute("START TRANSACTION")
            self.in_transaction = True

    def set_audit_context(self, context):
        with self.connection.cursor() as cursor:
            cursor.execute("SET @hf_audit_tables=%s", (json.dumps(context["tables"]),))
        self.audit_context = context

    def execute(self, sql, parameters=None):
        from pymysql import IntegrityError, MySQLError

        if sql.strip().upper() == "BEGIN IMMEDIATE":
            self.begin()
            return None
        if match := CREATE_IF_EXISTS.match(sql):
            if not self.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (match[1],)).fetchone():
                raise ValueError(f"Transfer a current Noctiflux schema containing {match[1]}")
            return None
        identity = RETURN_ID.fullmatch(sql)
        if identity:
            sql = identity[1]
        job_status = STATUS_WRITE.match(sql) is not None
        translated = statement(sql, self.collation)
        writes = MODIFIES.match(translated) is not None
        if writes or translated.lstrip().upper().startswith("SAVEPOINT "):
            self.begin()
        observe = writes and self.audit_context is not None
        try:
            with self.connection.cursor() as cursor:
                if job_status:
                    cursor.execute("SET @hf_job_status_write=1")
                if observe:
                    cursor.execute("SAVEPOINT hf_audit_statement")
                    cursor.execute("SET @hf_audit_changes='[]'")
                try:
                    cursor.execute(shared.postgres_bindings(translated) if parameters else translated, parameters or None)
                    result = Result(cursor, named=self.row_factory is sqlite3.Row, identity=identity)
                    if observe:
                        server_mysql_audit.record(cursor, self.audit_context)
                    return result
                except BaseException:
                    if observe:
                        try:
                            cursor.execute("ROLLBACK TO SAVEPOINT hf_audit_statement")
                            cursor.execute("SET @hf_audit_changes=NULL")
                        except MySQLError:
                            self.rollback()
                            observe = False
                    raise
                finally:
                    if observe:
                        cursor.execute("RELEASE SAVEPOINT hf_audit_statement")
                    if job_status:
                        cursor.execute("SET @hf_job_status_write=NULL")
        except IntegrityError:
            raise sqlite3.IntegrityError("MySQL or MariaDB constraint rejected the change") from None
        except MySQLError as error:
            raise sqlite3.OperationalError(f"MySQL or MariaDB statement failed ({error.args[0]})") from None

    def executemany(self, sql, parameters):
        for values in parameters:
            self.execute(sql, values)

    @contextmanager
    def stream(self, sql, parameters):
        from pymysql.cursors import SSCursor

        with self.connection.cursor(SSCursor) as cursor:
            translated = statement(sql, self.collation)
            cursor.execute(shared.postgres_bindings(translated) if parameters else translated, parameters or None)
            if self.row_factory is sqlite3.Row:
                names = tuple(column[0] for column in cursor.description)
                yield (shared.NamedRow(names, row) for row in cursor)
            else:
                yield cursor

    def finish(self, action):
        action()
        if self.in_transaction or self.audit_context is not None:
            with self.connection.cursor() as cursor:
                if self.in_transaction:
                    cursor.execute("DO RELEASE_LOCK(%s)", (self.write_lock,))
                if self.audit_context is not None:
                    cursor.execute("SET @hf_audit_tables=NULL,@hf_audit_changes=NULL")
            self.in_transaction = False
            self.audit_context = None

    def commit(self):
        self.finish(self.connection.commit)

    def rollback(self):
        self.finish(self.connection.rollback)

    def __enter__(self):
        return self

    def __exit__(self, error_type, error, traceback):
        if error_type is None:
            self.commit()
        else:
            self.rollback()

    def close(self):
        self.connection.close()


def replace_public_name_index(cursor):
    from public_api import OBJECT_NAME_INDEX

    cursor.execute("""SELECT INDEX_NAME,COLUMN_NAME FROM information_schema.STATISTICS
        WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='public_objects'
        AND (INDEX_NAME=%s OR (INDEX_NAME='hf_public_objects_2' AND SEQ_IN_INDEX=2))""",
                   (OBJECT_NAME_INDEX,))
    indexes = dict(cursor.fetchall())
    changes = []
    if legacy := indexes.get("hf_public_objects_2"):
        cursor.execute("""SELECT GENERATION_EXPRESSION FROM information_schema.COLUMNS
            WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='public_objects' AND COLUMN_NAME=%s""", (legacy,))
        expression, = cursor.fetchone()
        if not re.fullmatch(r"_hf_key_[0-9]+", legacy) or not re.search(r"\bname_key\b", expression, re.I):
            raise ValueError("Unexpected public object name index")
        changes.extend(("DROP INDEX `hf_public_objects_2`", "DROP COLUMN " + server_mysql.identifier(legacy)))
    if OBJECT_NAME_INDEX not in indexes:
        changes.append(f"ADD INDEX {server_mysql.identifier(OBJECT_NAME_INDEX)} (`kind`(128), `name_key`(128))")
    if changes:
        cursor.execute("ALTER TABLE `public_objects` " + ", ".join(changes))


def initialize_schema(raw, manifest, collation):
    with raw.cursor() as cursor:
        cursor.execute("""SELECT TABLE_NAME,COLUMN_NAME FROM information_schema.COLUMNS
            WHERE TABLE_SCHEMA=DATABASE() AND EXTRA NOT LIKE '%INVISIBLE%'
            AND ((COLUMN_NAME='rowid' AND EXTRA LIKE '%auto_increment%')
            OR (COLUMN_NAME REGEXP '^_hf_key_[0-9]+$' AND GENERATION_EXPRESSION IS NOT NULL))""")
        # A declared SQLite rowid (such as events.rowid) remains visible.
        declared_rowids = {name for kind, name, _, ddl in manifest["schema"]
                           if kind == "table" and re.search(r"\browid\s+INTEGER\b", ddl, re.I)}
        owned_tables = {name for kind, name, _, _ in manifest["schema"] if kind == "table"}
        tables = {}
        for table, column in cursor.fetchall():
            if table in owned_tables and (column != "rowid" or table not in declared_rowids):
                tables.setdefault(table, []).append(column)
        for table, columns in tables.items():
            target = server_mysql.identifier(table)
            if collation == "utf8mb4_nopad_bin":
                cursor.execute(f"SHOW CREATE TABLE {target}")
                definitions = cursor.fetchone()[1].splitlines()
                clauses = []
                for column in columns:
                    prefixes = tuple(quote(column) + " " for quote in (server_mysql.identifier, shared.identifier))
                    definition = next(line.strip().removesuffix(",") for line in definitions
                                      if line.strip().startswith(prefixes))
                    clauses.append("MODIFY COLUMN " + definition + " INVISIBLE")
            else:
                clauses = [f"ALTER COLUMN {server_mysql.identifier(column)} SET INVISIBLE" for column in columns]
            cursor.execute(f"ALTER TABLE {target} " + ", ".join(clauses))
        cursor.execute("""CREATE OR REPLACE SQL SECURITY INVOKER VIEW sqlite_master AS
            SELECT CASE TABLE_TYPE WHEN 'BASE TABLE' THEN 'table' ELSE 'view' END AS type,
            TABLE_NAME AS name, TABLE_NAME AS tbl_name, NULL AS "sql"
            FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE()""")
    from server_mysql_triggers import install

    restore_id = manifest.get("restore_id")
    if restore_id is not None and not re.fullmatch(r"[0-9a-f]{32}", restore_id):
        raise ValueError("Invalid MySQL or MariaDB restore identity")
    install(raw, manifest["schema"], collation, restore_id=restore_id)


def open_server(config, data, guard, *, reserve_filedrop=None, seed=None, upgrade_backup=False):
    import server_restore
    from failure_flows import upgrade_saved_plans

    owner = guard.enter_context(closing(connect(config)))
    owner_access = Lock()
    with owner.cursor() as cursor:
        lock, collation = server_mysql.database_layout(cursor, runtime=True)
        cursor.execute("SELECT GET_LOCK(%s,0), CONNECTION_ID()", (lock + ":owner",))
        owned, owner_id = cursor.fetchone()
        if owned != 1:
            raise ValueError("Another Noctiflux server already owns this MySQL or MariaDB database")
        cursor.execute("""SELECT 1 FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE()
            AND TABLE_NAME=%s AND TABLE_TYPE='BASE TABLE'""", (shared.MANIFEST,))
        exists = cursor.fetchone()
    if exists:
        manifest = server_mysql.manifest(owner)
        if shared.incomplete_seed(manifest, seed):
            with owner.cursor() as cursor:
                cursor.execute("DROP VIEW IF EXISTS sqlite_master")
                tables = server_mysql.projection(shared.transfer_tables(manifest))
                cursor.execute(f"DROP TABLE IF EXISTS {tables}")
            exists = False
        elif upgrade_backup:
            import server_upgrade_backup

            with owner.cursor() as cursor:
                server_upgrade_backup.before_external(data, config, manifest, cursor)
    owner.commit()
    if not exists:
        if (server_restore.directory(data) / "pending.json").exists():
            raise ValueError("A staged restore requires its original MySQL or MariaDB database")
        if seed is not None:
            server_mysql.restore(config, seed.snapshot(), seed_owner=seed.owner)
        else:
            if (data / "queue.sqlite").exists():
                raise ValueError("Transfer the existing SQLite server database before starting MySQL or MariaDB")
            with server_database_triggers.bundled_database(initial_account=True) as template:
                server_mysql.restore(config, template)

    def open_connection():
        from pymysql import MySQLError

        try:
            with owner_access:
                owner.ping(reconnect=False)
        except MySQLError:
            raise ValueError("Noctiflux lost its MySQL or MariaDB database session") from None
        raw = connect(config, collation)
        try:
            with raw.cursor() as cursor:
                cursor.execute("SELECT IS_USED_LOCK(%s)", (lock + ":owner",))
                if cursor.fetchone()[0] != owner_id:
                    raise ValueError("Noctiflux no longer owns this database")
        except BaseException:
            raw.close()
            raise
        return Connection(raw, data, config, lock, collation)

    def setup():
        with closing(open_connection()) as con, con:
            manifest = server_mysql.manifest(con.connection)
            with con.connection.cursor() as cursor:
                def create_storage(template, table, ddl, definition):
                    name = server_mysql.identifier(table)
                    structure = server_mysql.table_ddl(template, table, ddl, definition, invisible=True)
                    cursor.execute(f"CREATE TABLE IF NOT EXISTS {name} ({structure}) ENGINE=InnoDB "
                                   f"DEFAULT CHARSET=utf8mb4 COLLATE={collation}")
                def drop_default_index():
                    cursor.execute("SHOW INDEX FROM failure_flows WHERE Key_name='default_failure'")
                    if cursor.fetchone():
                        cursor.execute("ALTER TABLE failure_flows DROP INDEX default_failure")
                shared.migrate_runtime_storage(con, manifest, create_storage, drop_default_index=drop_default_index)
                shared.migrate_update_channel(con, manifest, lambda ddl: cursor.execute(ddl + " ENGINE=InnoDB"))
                cursor.execute("""SELECT COLUMN_NAME FROM information_schema.COLUMNS
                    WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='drop_policy'""")
                portal_columns = {row[0] for row in cursor.fetchall()}
                def add_portal_column(column, _definition):
                    ddl = server_mysql.column_ddl("drop_policy", column, None, (), ())
                    cursor.execute(f"ALTER TABLE drop_policy ADD COLUMN {ddl}")
                shared.migrate_drop_portal(con, manifest, portal_columns, add_portal_column)
                cursor.execute("""SELECT COLUMN_NAME FROM information_schema.COLUMNS
                    WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='workflow_reprocess_attempts'""")
                reprocess_columns = {row[0] for row in cursor.fetchall()}
                shared.migrate_workflow_reprocess_targets(con, manifest, reprocess_columns,
                    lambda definition: cursor.execute(f"ALTER TABLE workflow_reprocess_attempts ADD COLUMN {definition}"))
                cursor.execute("""SELECT COLUMN_NAME FROM information_schema.COLUMNS
                    WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='job_controls'""")
                control_columns = {row[0] for row in cursor.fetchall()}
                shared.migrate_job_controls(con, manifest, control_columns,
                    lambda definition: cursor.execute(f"ALTER TABLE job_controls ADD COLUMN {definition}"))
                cursor.execute("""SELECT COLUMN_NAME FROM information_schema.COLUMNS
                    WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='events'""")
                event_columns = {row[0] for row in cursor.fetchall()}
                shared.migrate_event_messages(con, manifest, event_columns,
                    lambda: cursor.execute("ALTER TABLE events ADD COLUMN message_bytes LONGBLOB"))
                cursor.execute("""SELECT COLUMN_NAME FROM information_schema.COLUMNS
                    WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='failure_runs'""")
                failure_run_columns = {row[0] for row in cursor.fetchall()}
                def add_failure_run_column(column):
                    ddl = server_mysql.column_ddl("failure_runs", column, None, (), ())
                    cursor.execute(f"ALTER TABLE failure_runs ADD COLUMN {ddl}")
                def add_failure_run_index(name, _definition):
                    cursor.execute("SHOW INDEX FROM failure_runs WHERE Key_name=%s", (name,))
                    if not cursor.fetchone():
                        index = (server_mysql.FAILURE_SCRATCH_INDEX if name == "failure_scratch_cleanup" else
                                 "INDEX `failure_task_ownership` (`job`(128), `owns_terminal_tasks`)")
                        cursor.execute(f"ALTER TABLE failure_runs ADD {index}")
                shared.migrate_failure_runs(con, manifest, failure_run_columns, add_failure_run_column,
                                            add_failure_run_index)
                cursor.execute("""SELECT COLUMN_NAME FROM information_schema.COLUMNS
                    WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='failure_flows'""")
                failure_columns = {row[0] for row in cursor.fetchall()}
                def add_failure_entry_step(column):
                    ddl = server_mysql.column_ddl("failure_flows", column, None, (), ())
                    cursor.execute(f"ALTER TABLE failure_flows ADD COLUMN {ddl}")
                shared.migrate_failure_entry_step(con, manifest, failure_columns, add_failure_entry_step)
                cursor.execute("""SELECT COLUMN_NAME FROM information_schema.COLUMNS
                    WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='report_schedules'""")
                report_columns = {row[0] for row in cursor.fetchall()}
                def add_report_column(column):
                    ddl = server_mysql.column_ddl("report_schedules", column, None, (), ())
                    cursor.execute(f"ALTER TABLE report_schedules ADD COLUMN {ddl}")
                shared.migrate_report_controls(con, manifest, report_columns, add_report_column)
                cursor.execute("""SELECT TABLE_NAME,COLUMN_NAME FROM information_schema.COLUMNS
                    WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME IN ('report_jobs')""")
                def add_allocation_column(table, column):
                    definition = server_mysql.column_ddl(table, column, None, (), ())
                    cursor.execute(f"ALTER TABLE {server_mysql.identifier(table)} ADD COLUMN {definition}")
                shared.migrate_discovered_media(con, manifest, set(cursor.fetchall()), add_allocation_column)
                shared.migrate_public_object_names(con, manifest, lambda: replace_public_name_index(cursor))
            initialize_schema(con.connection, manifest, collation)
            con.execute("BEGIN IMMEDIATE")
            credential_store.validate(con)
            upgrade_saved_plans(con)
            con.execute("DELETE FROM leases")
            con.execute("""UPDATE jobs SET status='Queued',stage='' WHERE status='Running'
                AND NOT EXISTS (SELECT 1 FROM leases WHERE job=jobs.id)
                AND NOT EXISTS (SELECT 1 FROM assigned_failure_runs WHERE job=jobs.id)""")

    server_restore.initialize(data, setup, database=open_connection, reserve_filedrop=reserve_filedrop)
    return open_connection
