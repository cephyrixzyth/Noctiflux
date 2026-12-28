"""Carry installations of Noctiflux 1.0 over to the current feature names.

Version 1.0 called the Workshop "Forge" and the Draftboard "Flux". This module is the one place that
still knows those names. It renames saved records once and keeps accepting what an existing installation
already has: environment settings, data and tool folders, client addresses and connected 1.0 workers.
"""
from contextlib import closing
import os
import re
import sqlite3

ENVIRONMENT = (("NOCTIFLUX_FORGE_", "NOCTIFLUX_WORKSHOP_"), ("FORGE_", "WORKSHOP_"))
SERVER_TABLES = {
    "forge_settings": "workshop_settings",
    "flux_settings": "draftboard_settings",
    "flux_connections": "draftboard_connections",
    "flux_client_storage": "draftboard_client_storage",
    "flux_state_events": "draftboard_state_events",
    "flux_output_folders": "draftboard_output_folders",
    "flux_delivery": "draftboard_delivery",
    "flux_jobs": "draftboard_jobs",
    "flux_publications": "draftboard_publications",
    "flux_expired_storage": "draftboard_expired_storage",
}
SERVER_INDEXES = {"flux_state_client_seq": "draftboard_state_client_seq"}
SERVER_TRIGGERS = {"flux_job_changed": "draftboard_job_changed", "flux_job_removed": "draftboard_job_removed"}
WORKSHOP_TABLES = {
    "forge_console_owner": "workshop_console_owner",
    "forge_console_sessions": "workshop_console_sessions",
    "forge_oidc_transactions": "workshop_oidc_transactions",
}
WORKSHOP_INDEXES = ("forge_queue", "forge_occupying")
# 1.0 also recorded every change to the queue for a search order that nothing used,
# and through 1.1 the portal kept a journal of status changes for a page that no longer exists.
RETIRED = {
    **dict.fromkeys(("signed_search_cache_changes", "signed_queue_cache_ranks", "drop_status_events"), "TABLE"),
    **dict.fromkeys(("search_cache_add_job", "search_cache_remove_job", "search_cache_hide_job", "search_cache_show_job",
                     "signed_queue_rank_claim", "signed_queue_rank_remove", "signed_queue_rank_hide",
                     "signed_queue_rank_requeue", "drop_status_added", "drop_status_changed"), "TRIGGER"),
}
UPLOAD_MARK = "FluxUpload"
# Saved blueprints keep this mark inside each job's own copy of its steps.
REMARK_JOBS = f"""UPDATE jobs SET steps=replace(steps,'"{UPLOAD_MARK}"','"DraftboardUpload"')
    WHERE steps<>replace(steps,'"{UPLOAD_MARK}"','')"""


def adopt_environment(environment=os.environ):
    """Read a 1.0 setting under its current name. A setting given under the current name wins."""
    for name, value in list(environment.items()):
        for former, current in ENVIRONMENT:
            if name.startswith(former):
                environment.setdefault(current + name.removeprefix(former), value)


def installed(path):
    """Return a data or tool path, or its 1.0 counterpart when only that one exists."""
    former = path.with_name(path.name.replace("workshop", "forge").replace("Workshop", "Forge")
                            .replace("draftboard", "flux"))
    return former if not path.exists() and former.exists() else path


def adopt_request(handler):
    """Serve the addresses and headers that 1.0 clients use."""
    route, mark, query = handler.path.partition("?")
    if route.startswith("/flux/") or route == "/api/flux":
        handler.path = route.replace("flux", "draftboard", 1) + mark + query
    for name, value in list(handler.headers.items()):
        if name.lower().startswith("x-flux-"):
            current = "X-Draftboard-" + name[len("x-flux-"):]
            if current not in handler.headers:
                handler.headers[current] = value


def worker_job(job, headers):
    """Describe a claimed job to a worker that still runs 1.0."""
    if headers.get("X-Forge-Settings") != "1":
        return job
    job["forge"] = job.pop("workshop")
    document = job["steps"].get("formulaDocument") if isinstance(job["steps"], dict) else None
    if isinstance(document, dict) and "DraftboardUpload" in document:
        document[UPLOAD_MARK] = document.pop("DraftboardUpload")
    return job


def rename_server_records(con):
    """Rename the 1.0 tables of a SQLite server database. Their triggers and index are created anew by setup."""
    names = {name for name, in con.execute("SELECT name FROM sqlite_schema")}
    # Triggers first, because they write to the tables.
    for name, kind in sorted(RETIRED.items(), key=lambda item: item[1], reverse=True):
        if name in names:
            con.execute(f"DROP {kind} {name}")
    for name in SERVER_TRIGGERS.keys() & names:
        con.execute(f"DROP TRIGGER {name}")
    for name in SERVER_INDEXES.keys() & names:
        con.execute(f"DROP INDEX {name}")
    renamed = [(old, new) for old, new in SERVER_TABLES.items() if old in names and new not in names]
    for old, new in renamed:
        con.execute(f"ALTER TABLE {old} RENAME TO {new}")
    if any(old == "flux_jobs" for old, _ in renamed):
        con.execute(REMARK_JOBS)


def retire_server_records(con, manifest):
    """Remove the retired tables and triggers from PostgreSQL. Returns whether the manifest changed."""
    entries = manifest["schema"]
    kept = [entry for entry in entries if entry[1] not in RETIRED and entry[2] not in RETIRED]
    if len(kept) == len(entries):
        return False
    connection = con.connection
    for table, name in connection.execute("""SELECT c.relname,t.tgname FROM pg_trigger t
            JOIN pg_class c ON c.oid=t.tgrelid JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname=current_schema() AND NOT t.tgisinternal""").fetchall():
        if re.sub(r"^hf_\d{4}_", "", name) in RETIRED:
            connection.execute(f'DROP TRIGGER "{name}" ON "{table}"')
            connection.execute(f'DROP FUNCTION IF EXISTS "{name}"()')
    for name, kind in RETIRED.items():
        if kind == "TABLE":
            connection.execute(f"DROP TABLE IF EXISTS {name}")
    entries[:] = kept
    manifest["sequence"] = [row for row in manifest["sequence"] if row[0] not in RETIRED]
    return True


def rename_server_manifest(con, manifest, triggers):
    """Rename the same records in PostgreSQL and in the schema description kept beside them.

    Returns whether the described triggers have to be installed again.
    """
    entries = manifest["schema"]
    tables = {name for kind, name, _, _ in entries if kind == "table"}
    if not SERVER_TABLES.keys() & tables:
        return False
    connection = con.connection
    for table, name in connection.execute("""SELECT c.relname,t.tgname FROM pg_trigger t
            JOIN pg_class c ON c.oid=t.tgrelid JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname=current_schema() AND NOT t.tgisinternal""").fetchall():
        if re.sub(r"^hf_\d{4}_", "", name) in SERVER_TRIGGERS:
            connection.execute(f'DROP TRIGGER "{name}" ON "{table}"')
            connection.execute(f'DROP FUNCTION IF EXISTS "{name}"()')
    for old, new in SERVER_TABLES.items():
        if old in tables:
            connection.execute(f"ALTER TABLE {old} RENAME TO {new}")
    for old, new in SERVER_INDEXES.items():
        connection.execute(f"ALTER INDEX IF EXISTS {old} RENAME TO {new}")
    known = SERVER_TABLES | SERVER_INDEXES | SERVER_TRIGGERS
    pattern = re.compile(r"\b(" + "|".join(known) + r")\b")
    for index, (kind, name, table, ddl) in enumerate(entries):
        name, table = known.get(name, name), known.get(table, table)
        ddl = triggers[name][1] if kind == "trigger" and name in triggers else pattern.sub(
            lambda match: known[match[0]], ddl)
        entries[index] = [kind, name, table, ddl]
    manifest["sequence"] = [[known.get(name, name), value] for name, value in manifest["sequence"]]
    if "flux_jobs" in tables:
        connection.execute(REMARK_JOBS)
    return True


def rename_workshop_file(path):
    """Rename a stopped 1.0 Workshop queue file. Opening it first settles an interrupted write."""
    former = path.with_name("forge.sqlite")
    if path.exists() or not former.is_file():
        return
    with closing(sqlite3.connect(former, timeout=10)) as con:
        con.execute("BEGIN IMMEDIATE")
        con.rollback()
    former.rename(path)


def rename_workshop_records(con, columns):
    for name in WORKSHOP_INDEXES:
        con.execute(f"DROP INDEX IF EXISTS {name}")
    for old, new in WORKSHOP_TABLES.items():
        if columns(con, old) and not columns(con, new):
            con.execute(f"ALTER TABLE {old} RENAME TO {new}")
