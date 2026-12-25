"""Install PostgreSQL counterparts for the bundled server's durable triggers."""

from contextlib import closing, contextmanager
from functools import lru_cache
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory


UTC_TEXT = "to_char(statement_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD HH24:MI:SS')"
UTC_TEXT_MILLISECONDS = "to_char(statement_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD HH24:MI:SS.MS')"
UTC_MILLISECONDS = "CAST(FLOOR(extract(epoch FROM statement_timestamp()) * 1000) AS BIGINT)"
RANDOM_ID = "replace(gen_random_uuid()::text,'-','')"
TRIGGER = re.compile(
    r"CREATE TRIGGER (?P<name>\w+)\s+AFTER\s+(?P<event>INSERT|DELETE|UPDATE(?: OF [\w, ]+?)?)"
    r"\s+ON\s+(?P<table>\w+)\s+(?:WHEN (?P<condition>.*?)\s+)?BEGIN\s+(?P<body>.+;)\s*END",
    re.DOTALL,
)


@contextmanager
def bundled_database(*, initial_account=False):
    root = Path(__file__).resolve().parent
    with TemporaryDirectory(prefix="noctiflux-schema-") as data:
        env = {**os.environ, "NOCTIFLUX_DATA": data}
        env.pop("NOCTIFLUX_AGENT_PLUGIN_DIR", None)
        env.pop("NOCTIFLUX_SERVER_DATABASE", None)
        if not initial_account:
            env.pop("NOCTIFLUX_ADMIN_PASSWORD", None)
            env.pop("NOCTIFLUX_ADMIN_USER", None)
        try:
            subprocess.run([sys.executable, "-c", "import app; app.setup()"],
                           cwd=root, env=env, capture_output=True, timeout=60, check=True)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
            raise ValueError("Could not initialize the bundled Noctiflux database schema") from error
        yield Path(data) / "queue.sqlite"


@lru_cache(maxsize=1)
def bundled_triggers():
    """Read definitions from a fresh database initialized by local Noctiflux code."""
    with bundled_database() as path, closing(sqlite3.connect(path)) as source:
        return {(name, table): ddl for name, table, ddl in source.execute(
            "SELECT name,tbl_name,sql FROM sqlite_schema WHERE type='trigger'")}


def lookup(entries):
    from reporting import JOB_CLOCK_SQL, RETAIN_JOB_TIMES, legacy_job_clock_trigger

    triggers = [(name, table, ddl) for kind, name, table, ddl in entries if kind == "trigger"]
    if not triggers:
        return
    trusted = bundled_triggers()
    regular = triggers
    for order, (name, table, ddl) in enumerate(reversed(regular)):
        canonical = trusted.get((name, table))
        if canonical == ddl:
            yield order, name, canonical
        elif canonical is not None and legacy_job_clock_trigger(name, ddl):
            yield order, name, canonical.replace(RETAIN_JOB_TIMES, "").replace(JOB_CLOCK_SQL, "CURRENT_TIMESTAMP")


def compile_trigger(ddl):
    match = TRIGGER.fullmatch(ddl.strip())
    if not match:
        raise ValueError("Unsupported bundled trigger definition")
    _, event, table, condition, body = match.groups()
    condition = re.sub(r"(OLD\.\w+) IS NOT (NEW\.\w+)", r"\1 IS DISTINCT FROM \2", condition or "")
    if "json_extract(" in condition:
        from server_database import runtime_statement

        condition = runtime_statement(condition)
    from reporting import JOB_CLOCK_SQL

    body = body.replace(JOB_CLOCK_SQL, "to_char(statement_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD HH24:MI:SS.US')")
    body = body.replace("CURRENT_TIMESTAMP", UTC_TEXT)
    body = body.replace("(julianday('now') - 2440587.5) * 86400.0", "EXTRACT(EPOCH FROM clock_timestamp())")
    body = body.replace("MAX(revision+1,CAST((julianday('now') - 2440587.5) * 86400000 AS INTEGER))",
                        f"GREATEST(revision+1,{UTC_MILLISECONDS})")
    body = body.replace("lower(hex(randomblob(16)))", RANDOM_ID)
    body = body.replace("NEW.user", 'NEW."user"').replace("NEW.action LIKE", "NEW.action ILIKE")
    body = body.replace("SELECT user FROM drop_owners", 'SELECT "user" FROM drop_owners')
    body = body.replace("json_extract(l.options,'$.library_uid')", "(l.options::json ->> 'library_uid')")
    if body.startswith("INSERT INTO task_runs"):
        body = body.replace("ORDER BY id;", "ORDER BY system_tasks.id;")
    if body.startswith("INSERT OR IGNORE INTO report_library "):
        body = body.replace("INSERT OR IGNORE", "INSERT", 1).removesuffix(";") + " ON CONFLICT DO NOTHING;"
    if body.startswith("INSERT OR IGNORE INTO retired_failure_scratch "):
        from server_database import runtime_statement

        runner = runtime_statement("json_extract(OLD.runner_context,'$.RunnerUid')")
        condition += f" AND OLD.job IS NOT NULL AND {runner} IS NOT NULL"
        body = runtime_statement(body) + ";"
    if body.startswith("INSERT OR REPLACE INTO failure_export_ids "):
        body = (body.replace("INSERT OR REPLACE", "INSERT", 1).removesuffix(";")
                + " ON CONFLICT(handler) DO UPDATE SET uid=excluded.uid;")
    if condition:
        body = f"IF {condition} THEN\n{body}\nEND IF;"
    return event, table, "BEGIN\n" + body + "\nRETURN NULL;\nEND;"


def install(connection, entries):
    from psycopg import sql

    schema, = connection.execute("SELECT current_schema()").fetchone()
    planned = [(order, name, *compile_trigger(ddl)) for order, name, ddl in lookup(entries)]
    expected = {(table, name[:55]): f"hf_{order:04d}_{name}"[:63]
                for order, name, _, table, _ in planned}
    existing = connection.execute("""
        SELECT c.relname,t.tgname FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid
        JOIN pg_namespace n ON n.oid=c.relnamespace JOIN pg_proc p ON p.oid=t.tgfoid
        WHERE n.nspname=current_schema() AND p.pronamespace=n.oid
          AND p.proname=t.tgname AND t.tgname ~ '^hf_[0-9]{4}_' AND NOT t.tgisinternal
    """).fetchall()
    for table, key in existing:
        replacement = expected.get((table, key[8:]))
        if replacement and replacement != key:
            connection.execute(sql.SQL("DROP TRIGGER {} ON {}")
                               .format(sql.Identifier(key), sql.Identifier(schema, table)))
    installed = 0
    for order, name, event, table, body in planned:
        # PostgreSQL runs same-event triggers in name order. SQLite runs
        # these persistent triggers in reverse creation order.
        key = f"hf_{order:04d}_{name}"
        trigger = sql.Identifier(key)
        function = sql.Identifier(schema, key)
        target = sql.Identifier(schema, table)
        connection.execute(sql.SQL("""
            CREATE OR REPLACE FUNCTION {}() RETURNS trigger LANGUAGE plpgsql
            SET search_path TO pg_catalog, {} AS {}
        """).format(function, sql.Identifier(schema), sql.Literal(body)))
        connection.execute(sql.SQL("DROP TRIGGER IF EXISTS {} ON {}").format(trigger, target))
        connection.execute(sql.SQL("CREATE TRIGGER {} AFTER {} ON {} FOR EACH ROW EXECUTE FUNCTION {}()")
                           .format(trigger, sql.SQL(event), target, function))
        installed += 1
    return installed
