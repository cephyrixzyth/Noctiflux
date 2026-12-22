"""Merge two Noctiflux catalogs before publishing a managed database switch."""

from collections import defaultdict
from contextlib import closing
from itertools import chain
import json
import sqlite3
from uuid import UUID, uuid5

from server_database import identifier, projection


# Server-wide choices and credentials stay with the selected catalog.
# Outstanding login challenges and leases cannot be transferred.
TARGET_ONLY = frozenset("""
    access_rules desk_visits agent_hub_nonces agent_lease_files
    agent_preflight api_storage_savings api_storage_sync audit_plugins
    compact_library_savings console_session_lifetimes console_session_signing docker_mod_settings
    drop_policy drop_registrations drop_resets drop_sessions drop_sso_settings
    drop_sso_transactions fenrus_settings file_server_settings flux_connections
    flux_settings forge_settings forms_password_resets forms_security leases
    media_connections nodes oidc_sessions oidc_settings oidc_transactions
    
    
    
    
    plugin_credential_cleanup
    portal_brand portal_content public_api_settings public_nonces public_workflow_namespace
    retired_agents server_backup_settings server_release server_schema_version signed_search_cache_changes
    server_update_channel server_update_policy service_log_settings sessions settings
    smtp_config webhook_bans webhook_failures worker_update_policy
""".split())


# These rows describe a job. A job already owned by the target retains its
# entire target snapshot, including a deletion tombstone if one exists.
JOB_ROWS = frozenset("""
    assigned_failure_runs drop_manual_failures drop_owners drop_previous_outputs
    drop_refunds drop_status_events drop_submissions events failure_dispatch_guard
    failure_runs file_display_names file_flow_used file_media_metadata file_output_mime
    file_properties file_tag_orders file_tags file_thumbnails file_traits
    file_workflow_metadata flux_delivery flux_expired_storage flux_jobs flux_publications
    flux_state_events job_controls job_provenance job_run_variables job_sources jobs
    library_delivery library_files library_live_outputs library_output_paths
    library_output_policy library_queue manual_upload_names native_job_history
    native_job_logs node_results notifications 
    original_size_overrides replaced_library_jobs report_backfill
    report_elements report_file_detection report_jobs report_library report_previous_job_times
    reported_folder_failure_reasons reported_folder_original_sizes reported_missing_outputs
    reprocess_queue retired_failure_scratch retired_job_snapshots runner_log_boundaries workflow_reprocess_attempts
""".split())

# FileDrop ownership and its physical paths follow the account UUID.
# An email conflict between independent accounts cannot transfer ownership.
KEYED_ROWS = frozenset("""
    agent_profiles api_hidden_storage
    api_media_info api_statistic_values docker_mods drop_flows drop_prices
    drop_sso_links drop_sso_pictures drop_users failure_export_ids
    failure_images failure_sleeps failure_working_documents flux_client_storage
    flux_output_folders forms_recovery_emails formulas native_failure_imports
    native_notification_payloads oidc_links outgoing_notifications
    plugin_settings public_objects task_scripts users
""".split())

GROUPS = {
    "flows": ("flows", "deleted_flows", "flow_type_links"),
    "failure_flows": ("failure_flows", "deleted_failure_flows"),
    "libraries": ("libraries",),
    "system_tasks": ("system_tasks",),
    "repository_items": ("repository_items",),
    "webhooks": ("webhooks",),
    "report_schedules": ("report_schedules",),
}
AUDITED = {
    "Flow": "flows", "Failure flow": "failure_flows", "Library": "libraries",
    "Task": "system_tasks", "Webhook": "webhooks", "Scheduled report": "report_schedules",
}
REFERENCES = {
    "libraries": {"flow_id": "flows"},
    "drop_status_events": {"job_order": "jobs"},
    "repository_versions": {"item": "repository_items"},
    "system_tasks": {"library": "libraries"},
    "task_runs": {"task": "system_tasks", "library": "libraries"},
    "webhook_calls": {"hook": "webhooks"},
    "webhook_runs": {"hook": "webhooks"},
    "audit_events": {"legacy": "audit"},
    "assigned_failure_runs": {"run": "failure_runs"},
    "failure_images": {"run": "failure_runs"},
    "failure_sleeps": {"run": "failure_runs"},
    "native_notification_payloads": {"run": "failure_runs"},
    "outgoing_notifications": {"run": "failure_runs"},
}
for _table in ("drop_flows", "drop_prices", "revisions"):
    REFERENCES[_table] = {"flow": "flows"}
for _table in ("failure_export_ids", "failure_local_revisions", "failure_working_documents",
               "native_failure_imports"):
    REFERENCES[_table] = {"handler": "failure_flows"}
for _table in ("library_files", "library_queue"):
    REFERENCES[_table] = {"library_id": "libraries"}

APPEND_ROWS = {
    "audit": "rowid", "audit_events": "id", "events": "rowid",
    "failure_runs": "id", "drop_status_events": "rowid", "flux_state_events": "seq",
    "flow_creation_order": "id", "node_results": "rowid", "notifications": "id",
    "failure_local_revisions": "id", "outgoing_notifications": "id",
    "task_runs": "id", "webhook_calls": "rowid", "webhook_runs": "id",
}
VERSION_ROWS = {
    "revisions": ("flow", "revision"), "repository_versions": ("item", "version"),
}
PROCESSING_HEAD = {"drop_flows", "drop_prices"}
FAILURE_HEAD = {"failure_export_ids", "failure_working_documents", "native_failure_imports", "failure_local_revisions"}


class Conflict(ValueError):
    """A merge rejected before either catalog was modified."""


def guid(value):
    try:
        return UUID(str(value)).hex
    except ValueError:
        return None


def json_object(value):
    loaded = json.loads(value) if value else {}
    return loaded if isinstance(loaded, dict) else {}


def layout(db, table):
    return db.execute(f"PRAGMA table_info({identifier(table)})").fetchall()


def rows(db, table, rowid=False):
    columns = "rowid,*" if rowid else "*"
    return db.execute(f"SELECT {columns} FROM {identifier(table)} ORDER BY rowid")


def insert(db, table, values, key=()):
    names = projection(values)
    parameters = ",".join("?" for _ in values)
    conflict = f" ON CONFLICT ({projection(key)}) DO NOTHING" if key else ""
    try:
        db.execute(f"INSERT INTO {identifier(table)} ({names}) VALUES ({parameters}){conflict}", tuple(values.values()))
    except sqlite3.IntegrityError:
        raise Conflict(f"Conflicting records in {table} prevent merging these databases.") from None


def flow_steps(raw, mapping):
    if not mapping or not raw:
        return raw
    document = json.loads(raw)
    if not isinstance(document, dict):
        return raw

    changed = False

    def remap(value):
        nonlocal changed
        if isinstance(value, str) and value.isdecimal():
            result = str(mapping.get(int(value), int(value)))
        else:
            result = mapping.get(value, value) if type(value) is int else value
        changed |= result != value
        return result

    if "definitions" in document:
        document["root"] = remap(document["root"])
        for column in ("definitions", "flowNames"):
            if column in document:
                document[column] = {remap(key): record for key, record in document[column].items()}
        plans = document["definitions"].values()
    else:
        plans = (document,)
    for plan in plans:
        if isinstance(plan, dict):
            for node in plan.get("nodes", ()):
                if "subflow" in node:
                    node["subflow"] = remap(node["subflow"])
    return json.dumps(document) if changed else raw


def identities(db, group, tables):
    """Exported keys take precedence over local row numbers."""
    results = defaultdict(set)
    if group in ("flows", "failure_flows"):
        links = ("flow_type_links",) if group == "flows" else (
            "native_failure_imports", "failure_export_ids")
        key = "flow" if group == "flows" else "handler"
        for table in links:
            if table in tables:
                for row in rows(db, table):
                    if known := guid(row["uid"]):
                        results[row[key]].add(("native", known))
    audit_kind = next((kind for kind, table in AUDITED.items() if table == group), None)
    if audit_kind and "audit_objects" in tables:
        for key, uid in db.execute("SELECT object_key,uid FROM audit_objects WHERE kind=?", (audit_kind,)):
            if key.isdecimal() and (known := guid(uid)):
                results[int(key)].add(("audit", known))
    for table in GROUPS[group]:
        if table not in tables:
            continue
        for row in rows(db, table):
            key = row["flow"] if table == "flow_type_links" else row["id"]
            result = results[key]
            if table in ("flows", "deleted_flows"):
                native = json_object(row["steps"]).get("blueprint") or {}
                if valid := guid(native.get("id")):
                    result.add(("native", valid))
                if table == "deleted_flows" and (valid := guid(row["audit_uid"])):
                    result.add(("audit", valid))
            elif table == "deleted_failure_flows":
                saved = json_object(row["snapshot"])
                imported = saved.get("imported")
                for uid in (saved.get("export_uid"), imported[0] if imported else None):
                    if valid := guid(uid):
                        result.add(("native", valid))
            elif table == "libraries":
                if valid := guid(json_object(row["options"]).get("library_uid")):
                    result.add(("native", valid))
            elif table in ("repository_items", "webhooks", "system_tasks"):
                column = {"repository_items": "resource_uid", "webhooks": "source_uid", "system_tasks": "uid"}[table]
                if valid := guid(row[column]):
                    result.add(("native", valid))
                elif table == "repository_items":
                    result.add(("name", row["kind"], row["name"].casefold()))
                elif table == "webhooks":
                    result.add(("route", row["route"].casefold()))
    return results


def flow_history(db, tables):
    history = defaultdict(set)
    for table, key in (("flows", "id"), ("deleted_flows", "id"), ("revisions", "flow")):
        if table in tables:
            for row in rows(db, table):
                history[row[key]].add((row["name"], row["steps"]))
    return history


def flow_identifiers(db, tables):
    from public_workflows import flow_namespace

    if "public_workflow_namespace" not in tables:
        return {}
    namespace = flow_namespace(db)
    links = {row["flow"]: row["uid"] for row in rows(db, "flow_type_links")} if "flow_type_links" in tables else {}
    identifiers = {}
    for table in ("flows", "deleted_flows"):
        if table not in tables:
            continue
        for row in rows(db, table):
            key = row["id"]
            native = json_object(row["steps"]).get("blueprint") or {}
            stored = guid(native.get("id")) or guid(links.get(key))
            identifiers[key] = (stored or uuid5(namespace, f"flow:{key}").hex, bool(stored))
    return identifiers


class Merge:
    def __init__(self, source, target):
        self.source, self.target = source, target
        self.source.row_factory = self.target.row_factory = sqlite3.Row
        self.source_tables = self.tables(source)
        self.target_tables = self.tables(target)
        self.tables_to_copy = self.source_tables - TARGET_ONLY
        self.ids = {}
        self.version_ids = {}
        self.shared = defaultdict(set)
        self.processing_to_failure = {}
        self.failure_to_processing = {}
        self.foreign_type_processing_ids = set()
        self.target_jobs = set()
        self.source_workflow_uids = flow_identifiers(source, self.source_tables)
        self.target_workflow_uids = flow_identifiers(target, self.target_tables)
        for table, key in (("jobs", "id"), ("retired_job_snapshots", "job")):
            if table in self.target_tables:
                self.target_jobs.update(row[0] for row in target.execute(f"SELECT {key} FROM {table}"))

    @staticmethod
    def tables(db):
        return {name for name, in db.execute("SELECT name FROM sqlite_schema WHERE type='table'") if not name.startswith("sqlite_")}

    def plan_group(self, group):
        incoming = identities(self.source, group, self.source_tables)
        existing = identities(self.target, group, self.target_tables)
        matched = defaultdict(set)
        for key, identity in existing.items():
            for value in identity:
                matched[value].add(key)
        allocate = max([0, *(key for key in set(existing) | set(incoming) if isinstance(key, int))])
        source_history = flow_history(self.source, self.source_tables) if group == "flows" else {}
        target_history = flow_history(self.target, self.target_tables) if group == "flows" else {}
        assigned = {}
        for key, identity in incoming.items():
            candidates = set().union(*(matched[item] for item in identity if item[0] == "native"))
            if not candidates:
                candidates = set().union(*(matched[item] for item in identity if item[0] != "native"))
            # Workflows saved before the audit log can have no stored UID.
            # An exact shared revision at the same local key identifies a fork.
            has_source_uid = any(kind == "native" for kind, *_ in identity)
            target_identity = existing.get(key, set())
            has_target_uid = any(kind == "native" for kind, *_ in target_identity)
            if (not candidates and key in existing and not (has_source_uid and has_target_uid)
                    and source_history.get(key, set()) & target_history.get(key, set())):
                candidates = {key}
            if not candidates and group == "flows" and key in self.source_workflow_uids:
                source_uid = self.source_workflow_uids[key][0]
                candidates = {match for match, (value, stored) in self.target_workflow_uids.items()
                              if stored and value == source_uid and source_history.get(key, set())
                              & target_history.get(match, set())}
            if len(candidates) > 1:
                raise Conflict(f"Multiple target identities match a record in {group}.")
            if candidates:
                assigned[key] = candidates.pop()
                self.shared[group].add(key)
            elif key not in existing:
                assigned[key] = key
            elif type(key) is int:
                allocate += 1
                assigned[key] = allocate
            else:
                raise Conflict(f"Different identities use the same key in {group}.")
        self.ids[group] = assigned

    def preserve_workflow_uids(self):
        from public_workflows import flow_namespace

        if not self.source_workflow_uids:
            return
        target_namespace = flow_namespace(self.target)
        taken = {value for value, _ in self.target_workflow_uids.values()}
        for group in ("flows", "failure_flows"):
            for key, identity in identities(self.target, group, self.target_tables).items():
                taken.update(value for kind, value in identity if kind == "native")
        for old, (value, already_stored) in self.source_workflow_uids.items():
            if already_stored or old in self.shared["flows"]:
                continue
            key = self.ids["flows"][old]
            default = uuid5(target_namespace, f"flow:{key}").hex
            if value in taken:
                value = default
            if value in taken:
                raise Conflict("Two workflows would use the same Noctiflux identifier.")
            taken.add(value)
            if value != default:
                insert(self.target, "flow_type_links", {"flow": key, "uid": str(UUID(value))})

    @staticmethod
    def active_workflows(db, processing_uids):
        processing = defaultdict(list)
        failures = defaultdict(list)
        kinds = {}
        for key, steps in db.execute("SELECT id,steps FROM flows"):
            if key in processing_uids:
                processing[processing_uids[key][0]].append(key)
                native = json_object(steps).get("blueprint") or {}
                kinds[key] = native.get("kind", "process")
        for key, uid in db.execute("""SELECT f.id,COALESCE(i.uid,e.uid) FROM failure_flows f
                JOIN failure_export_ids e ON e.handler=f.id
                LEFT JOIN native_failure_imports i ON i.handler=f.id"""):
            if public_uid := guid(uid):
                failures[public_uid].append(key)
        return processing, failures, kinds

    def plan_workflow_types(self):
        from flow_lifecycle import NEXT_ID, reserve_type_change

        source_processing, source_failures, source_kinds = self.active_workflows(self.source, self.source_workflow_uids)
        target_processing, target_failures, target_kinds = self.active_workflows(self.target, self.target_workflow_uids)
        processing_conflicts = source_processing.keys() & target_failures.keys()
        failure_conflicts = source_failures.keys() & target_processing.keys()
        for uid in processing_conflicts | failure_conflicts:
            source = source_processing.get(uid, []) + source_failures.get(uid, [])
            target = target_processing.get(uid, []) + target_failures.get(uid, [])
            if len(source) != 1 or len(target) != 1:
                raise Conflict("Multiple workflows use the same Noctiflux identifier.")
        source_links = {guid(uid): key for key, uid in self.source.execute("SELECT flow,uid FROM flow_type_links")}
        target_links = {guid(uid): key for key, uid in self.target.execute("SELECT flow,uid FROM flow_type_links")}
        next_key = max(self.target.execute(NEXT_ID).fetchone()[0],
                       max(self.ids["flows"].values(), default=0) + 1)

        for original in self.shared["flows"]:
            target = self.ids["flows"][original]
            if original in source_kinds and target in target_kinds and source_kinds[original] != target_kinds[target]:
                self.foreign_type_processing_ids.add(original)

        for uid in sorted(processing_conflicts):
            original, = source_processing[uid]
            reserved = target_links.get(uid)
            if reserved is None:
                reserved = reserve_type_change(self.target, str(UUID(uid)), flow=next_key)
                next_key += 1
            self.processing_to_failure[original] = reserved
            self.ids["flows"][original] = reserved
            self.shared["flows"].add(original)
            self.foreign_type_processing_ids.add(original)

        for uid in sorted(failure_conflicts):
            original, = source_failures[uid]
            target, = target_processing[uid]
            self.failure_to_processing[original] = target
            self.shared["failure_flows"].add(original)
            if (link := source_links.get(uid)) is not None:
                self.ids["flows"][link] = target
                self.shared["flows"].add(link)
                self.foreign_type_processing_ids.add(link)

    def superseded_workflow_state(self, table, row):
        if table in PROCESSING_HEAD:
            return row["flow"] in self.foreign_type_processing_ids
        if table in FAILURE_HEAD:
            return row["handler"] in self.failure_to_processing
        if table == "flow_creation_order":
            matched = self.failure_to_processing if row["kind"] == 1 else self.processing_to_failure
            return row["flow"] in matched
        if table == "audit_objects":
            matched = {"Failure flow": self.failure_to_processing, "Flow": self.processing_to_failure}
            key = row["object_key"]
            return bool(key) and key.isdecimal() and int(key) in matched.get(row["kind"], {})
        return False

    def copy_failure_history_to_processing(self):
        from native_notifications import imported_revisions, local_revisions, transferred_revision

        for handler, processing in self.failure_to_processing.items():
            stored = ((document["name"], None, json.dumps(document))
                        for document in imported_revisions(self.source, handler))
            local = local_revisions(self.source, handler)
            for name, steps, document in chain(stored, local):
                encoded = transferred_revision(name, steps, document)
                self.copy_version("revisions", {"flow": processing, "revision": 1, "name": name, "steps": encoded})

    def remap(self, group, key):
        return self.ids.get(group, {}).get(key, key)

    def transform(self, table, row):
        if table in ("flows", "deleted_flows", "revisions", "jobs"):
            row["steps"] = flow_steps(row["steps"], self.changed_workflows)
        for column, group in REFERENCES.get(table, {}).items():
            if column in row:
                row[column] = self.remap(group, row[column])
        if table == "runner_log_boundaries" and row["after_event"]:
            previous, = self.source.execute(
                "SELECT MAX(rowid) FROM events WHERE job=? AND rowid<=?",
                (row["job"], row["after_event"])).fetchone()
            row["after_event"] = self.ids["events"].get(previous, 0)
        if table == "flow_creation_order":
            group = "failure_flows" if row["kind"] == 1 else "flows"
            row["flow"] = self.remap(group, row["flow"])
        elif table in ("audit_objects", "audit_events") and (group := AUDITED.get(row["kind"])):
            key = row["object_key"]
            if key and key.isdecimal() and not (group == "failure_flows" and int(key) in self.failure_to_processing):
                row["object_key"] = str(self.remap(group, int(key)))
                if table == "audit_events" and group == "flows":
                    row["revision"] = self.version_ids.get((int(key), row["revision"]), row["revision"])
        return row

    def copy(self, table, *, identity_group=None):
        if table not in self.tables_to_copy:
            return
        self.tables_to_copy.remove(table)
        target_info = layout(self.target, table)
        source_columns = {item[1] for item in layout(self.source, table)}
        if source_columns - {item[1] for item in target_info}:
            raise Conflict(f"The target catalog cannot store all columns in {table}.")
        primary = tuple(item[1] for item in sorted(target_info, key=lambda item: item[5]) if item[5])
        autonumber = APPEND_ROWS.get(table)
        mapped = {}
        for source_row in rows(self.source, table, rowid=autonumber == "rowid" or table == "jobs"):
            row = dict(source_row)
            if self.superseded_workflow_state(table, row):
                continue
            job = row.get("id" if table == "jobs" else "job_id" if table.startswith("library_") else "job")
            if table in JOB_ROWS and job in self.target_jobs:
                continue
            if REFERENCES.get(table, {}).get("run") == "failure_runs" and row["run"] not in self.ids["failure_runs"]:
                continue
            if identity_group:
                local_key = "flow" if table == "flow_type_links" else "id"
                source_key = row[local_key]
                if source_key in self.shared[identity_group]:
                    continue
                row[local_key] = self.remap(identity_group, source_key)
            values = self.transform(table, row)
            if autonumber:
                key = values.pop(autonumber)
                target = None
                if table not in JOB_ROWS:
                    fields = ("task", "slot") if table == "task_runs" and values["slot"] is not None else values
                    columns = " AND ".join(f"{identifier(name)} IS ?" for name in fields)
                    target = self.target.execute(f"SELECT {identifier(autonumber)} FROM {identifier(table)}"
                                                 f" WHERE {columns} LIMIT 1",
                                                 tuple(values[name] for name in fields)).fetchone()
                if target is None:
                    insert(self.target, table, values)
                    target = self.target.execute("SELECT last_insert_rowid()").fetchone()
                mapped[key] = target[0]
            elif table in VERSION_ROWS:
                self.copy_version(table, values, source_row)
            elif table == "jobs":
                old_rowid = values.pop("rowid")
                insert(self.target, table, values)
                mapped[old_rowid] = self.target.execute("SELECT last_insert_rowid()").fetchone()[0]
            else:
                insert(self.target, table, values, primary)
        if autonumber or table == "jobs":
            self.ids[table] = mapped

    def copy_version(self, table, row, source_row=None):
        owner, ordinal = VERSION_ROWS[table]
        fields = [name for name in row if name != ordinal]
        conditions = " AND ".join(f"{identifier(name)} IS ?" for name in fields)
        existing = self.target.execute(f"SELECT {ordinal} FROM {table} WHERE {conditions} LIMIT 1",
                                       tuple(row[name] for name in fields)).fetchone()
        if existing is None:
            highest, = self.target.execute(f"SELECT max({ordinal}) FROM {table} WHERE {owner}=?", (row[owner],)).fetchone()
            if highest is not None:
                row[ordinal] = max(row[ordinal], highest + 1)
            insert(self.target, table, row)
        else:
            row[ordinal] = existing[0]
        if table == "revisions" and source_row is not None:
            self.version_ids[source_row[owner], source_row[ordinal]] = row[ordinal]

    def run(self):
        for group in GROUPS:
            self.plan_group(group)
        self.plan_workflow_types()
        self.changed_workflows = {key: new for key, new in self.ids["flows"].items() if key != new}
        for group, members in GROUPS.items():
            for table in members:
                self.copy(table, identity_group=group)
        self.preserve_workflow_uids()
        ordered = ("audit", "jobs", "events", "failure_runs", "revisions", "repository_versions")
        for table in ordered:
            self.copy(table)
        self.copy_failure_history_to_processing()
        classified = JOB_ROWS | KEYED_ROWS | APPEND_ROWS.keys() | {"audit_objects"}
        unknown = self.tables_to_copy - classified
        if unknown:
            raise Conflict("Unclassified catalog data: " + ", ".join(sorted(unknown)))
        for table in sorted(self.tables_to_copy):
            self.copy(table)


def apply(source_path, target_path):
    with (closing(sqlite3.connect(source_path.resolve().as_uri() + "?mode=ro", uri=True)) as source,
          closing(sqlite3.connect(target_path)) as target, target):
        target.execute("BEGIN IMMEDIATE")
        triggers = target.execute("SELECT name,sql FROM sqlite_schema WHERE type='trigger' ORDER BY rowid").fetchall()
        for name, _ in triggers:
            target.execute(f"DROP TRIGGER {identifier(name)}")
        Merge(source, target).run()
        for _, statement in triggers:
            target.execute(statement)
        if tuple(target.execute("PRAGMA integrity_check").fetchone()) != ("ok",):
            raise ValueError("The merged catalog failed its integrity check")
