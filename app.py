import base64
import blueprint_api
import formula_catalog
import server_formulas
import flow_lifecycle
import flow_packages
import flow_defaults
import draftboard
import draftboard_output
import draftboard_extras
import former_names
import workshop_settings
import compute
import credential_store
import maintenance
import worker_updates
import server_updates
import json
import os
import shutil
import sys
import sqlite3
import threading
import time
import uuid
from contextlib import closing
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

import file_properties
import audio_source
import source_recovery
import job_events
import job_records
import job_lifecycle
import native_job_logs
import graph
import runner
import libraries
import library_setup
import dashboard
import library_media
import library_lifecycle
import remote
import agents
import agent_preflight
import agent_resources
import agent_flow_plans
import agent_workspace
import file_server_settings
import public_agents
import native_files
import reporting
import public_statistics
import report_schedules
import backup
import backup_copies
import server_backups
import job_retries
import library_order
import recycle_bin
import rehearsal
import processing_guards
import library_health
import safeguards
import storage
import feeds
import torrents
import duplicates
import monitoring
import server_database
import server_database_switch
import server_restore
import server_upgrade_backup
import auth
import console_permissions
import console_preferences
import desk_claim
import desk_gate
import desk_tls
import desk_visits
import passkeys
import two_step
import walkthrough
import local_accounts
import forms_recovery
import forms_security
import native_email
import audit_log
import plugins
import plugin_settings
import media_connections
import media_requests
import notification_delivery
import oidc_login
import drop
import drop_retention
import drop_accounts
import tasks
import task_scripts
import script_documents
import public_api
import public_files
import sqlite_journal
import public_tasks
import docker_mods
import docker_mod_api
import logging
import service_logs
import public_workflows
import queue_controls
import event_hooks
import failure_flows
import watched
import disc_drives
import explore
import player
import mcp_server
import settings_file
import installed_app
import shared_collections
import shared_links
import languages
import directory_sign_in
import webhooks
import access_rules
import repository
import interchange
from contextlib import ExitStack
from operations import OPS

ROOT = Path(__file__).resolve().parent
FONTS = frozenset(path.name for path in (ROOT / "fonts").glob("*.woff2"))
DATA = Path(os.environ.get("NOCTIFLUX_DATA", ROOT / "data"))
PORT = int(os.environ.get("PORT", 8787))
wake = threading.Event()
external_db = None


def configured_agent_origin(value):
    if not value:
        return None
    try:
        url = urlsplit(value)
        port = url.port
    except ValueError as error:
        raise ValueError("NOCTIFLUX_AGENT_ORIGIN must be an HTTP or HTTPS origin") from error
    if (url.scheme not in ("http", "https") or not url.hostname or url.username is not None
            or url.path not in ("", "/") or "?" in value or "#" in value or port == 0
            or any(ord(char) < 33 or ord(char) > 126 for char in value)):
        raise ValueError("NOCTIFLUX_AGENT_ORIGIN must be an HTTP or HTTPS origin")
    return f"{url.scheme}://{url.netloc.lower()}"


AGENT_ORIGIN = configured_agent_origin(os.environ.get("NOCTIFLUX_AGENT_ORIGIN"))


def db():
    if external_db is not None:
        return external_db()
    return sqlite_db()


def sqlite_db(*, check_same_thread=True):
    con = sqlite3.connect(DATA / "queue.sqlite", timeout=10, check_same_thread=check_same_thread)
    libraries.register(con)
    return con


def setup():
    DATA.mkdir(parents=True, exist_ok=True)
    library_media.clear_admission_cache()
    with closing(db()) as con, con:
        con.executescript("""
            CREATE TABLE IF NOT EXISTS flows(id INTEGER PRIMARY KEY, name TEXT, steps TEXT);
            CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, name TEXT, flow TEXT,
                steps TEXT, status TEXT, stage TEXT, result TEXT);
        """)
        con.execute("BEGIN IMMEDIATE")
        former_names.rename_server_records(con)
        job_events.setup(con)
        con.commit()
        flow_lifecycle.setup(con)
        formula_catalog.setup(con)
        native_email.setup(con,db)
        service_logs.setup(con)
        media_connections.setup(con,db)
        remote.setup(con, reset_leases=False)
        file_properties.setup(con)
        libraries.setup(con)
        con.executescript("""
            CREATE TABLE IF NOT EXISTS settings(id INTEGER PRIMARY KEY, paused INTEGER DEFAULT 0, runners INTEGER DEFAULT 1);
            INSERT OR IGNORE INTO settings(id) VALUES(1);
            CREATE TABLE IF NOT EXISTS revisions(flow INTEGER, revision INTEGER, name TEXT, steps TEXT, PRIMARY KEY(flow,revision));
        """)
        repository.setup(con)
        webhooks.setup(con)
        access_rules.setup(con)
        failure_flows.setup(con)
        queue_controls.setup(con)
        job_lifecycle.setup(con)
        draftboard.setup(con)
        maintenance.setup(con)
        worker_updates.setup(con)
        server_updates.setup(con)
        server_backups.setup(con)
        processing_guards.setup(con)
        library_health.setup(con)
        storage.setup(con)
        feeds.setup(con)
        torrents.setup(con)
        event_hooks.setup(con)
        duplicates.setup(con)
        watched.setup(con)
        settings_file.setup(con)
        shared_links.setup(con)
        shared_collections.setup(con)
        explore.setup(con)
        disc_drives.setup(con)
        monitoring.setup(con)
        job_retries.setup(con)
        backup_copies.setup(con)
        server_upgrade_backup.setup(con)
        workshop_settings.setup(con)
        public_api.setup(con)
        docker_mods.setup(con)
        tasks.setup(con, failure_handlers=True)
        rehearsal.setup_tasks(con)
        drop.setup(con)
        auth.setup(con)
        audit_log.setup(con)
        job_lifecycle.setup_manual_upload_names(con)
        audit_log.observe_plugins(con,plugins.CATALOG)
        reporting.setup(con, DATA)
        draftboard.backfill_storage(con)
        public_statistics.setup(con)
        report_schedules.setup(con)
        flow_lifecycle.backfill_creation_order(con)
        interchange.refresh_saved_flows(con)
        if not con.execute("""SELECT id FROM flows UNION ALL SELECT id FROM deleted_flows
                           UNION ALL SELECT flow FROM flow_type_links LIMIT 1""").fetchone():
            for name, op in [("Archive a file", OPS[1]), ("Fingerprint a file", OPS[2])]:
                flow_lifecycle.create(con,name,json.dumps([op]))
        plugin_settings.setup(con)
        file_server_settings.setup(con)
        service_logs.setup(con)
        agent_resources.setup(con)
        failure_flows.upgrade_saved_plans(con)
        finished_audio = audio_source.recover(con, DATA)
        con.execute("DELETE FROM leases")
        con.execute("""UPDATE jobs SET status='Queued', stage='' WHERE status='Running'
                       AND NOT EXISTS (SELECT 1 FROM leases WHERE job=jobs.id)
                       AND NOT EXISTS (SELECT 1 FROM assigned_failure_runs WHERE job=jobs.id)""")
        libraries.rebuild_compact_savings(con, clear_request=True)
    for key in finished_audio:
        audio_source.clear(DATA, key)
    with closing(db()) as con:
        public_api.watched_transport_probe(con, reset=True)
        credential_store.migrate(con)
        job_lifecycle.reap(con, DATA)


def current_mods():
    with closing(db()) as con:
        return docker_mods.manifest(con)


mod_changes = threading.Event()


def sync_startup_mods():
    if docker_mods.available():
        mod_changes.set()


def apply_startup_mods():
    try:
        with closing(db()) as con:
            enabled = docker_mods.on_server(con)
        if enabled:
            docker_mods.reconcile(current_mods, log=logging.getLogger("docker_mods").warning)
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
        logging.getLogger("docker_mods").error("%s", error)


def watch_mods():
    while True:
        mod_changes.wait()
        mod_changes.clear()
        apply_startup_mods()


def event(con, key, message, *, source="server"):
    job_events.append(con, key, message, source)


import reprocess

CLAIM = f"""SELECT j.id,j.name,j.steps,l.options AS library_options,l.id AS library_id,q.library_uid,h.target,
    r.input_bytes,r.input_media,src.path,src.relative,n.name AS display_name,
    src.source_times,
    COALESCE(c.forced,0) AS forced,COALESCE(c.queue_order,0) AS queue_rank,
    COALESCE(c.priority,0)+COALESCE(l.library_priority,0) AS queue_priority,j.rowid AS queue_age,
    p.facts, c.renamed_reprocess_attempt=r.attempt AS recheck_library_source,
    q.library_id IS NOT NULL AND r.attempt=0 AS first_library_attempt,
    COALESCE(c.priority,0) + CASE WHEN json_extract(l.options,'$.native_dates') IS NULL
        OR json_extract(l.options,'$.{libraries.DISPATCH_POLICY_FIELD}')='{libraries.DISPATCH_POLICY_EPOCH}'
        OR watcher.library_id IS NOT NULL THEN COALESCE(l.library_priority,0) ELSE 0 END AS dispatch_priority,
    watcher.library_id IS NOT NULL AS watcher_policy_active,r.discovered_media
    FROM jobs j CROSS JOIN settings s
    CROSS JOIN (SELECT CAST(? AS INTEGER) AS slot, CAST(? AS DOUBLE PRECISION) AS claim_time,
                       CAST(? AS TEXT) AS owner) AS claimant
    LEFT JOIN library_queue q ON q.job_id=j.id LEFT JOIN libraries l ON l.id=q.library_id
    LEFT JOIN dispatch_watcher_libraries watcher ON watcher.library_id=l.id AND watcher.library_uid=q.library_uid
        AND {libraries.WATCHER_SNAPSHOT_ACTIVE}
    LEFT JOIN job_controls c ON c.job=j.id
    LEFT JOIN reprocess_queue h ON h.job=j.id LEFT JOIN report_jobs r ON r.job=j.id
    LEFT JOIN job_sources src ON src.job=j.id LEFT JOIN file_display_names n ON n.job=j.id
    LEFT JOIN job_provenance p ON p.job=j.id
    WHERE j.status='Queued' AND s.paused=0 AND s.runners>claimant.slot
    AND (s.paused_until IS NULL OR s.paused_until<=claimant.claim_time)
    AND (h.ready IS NULL OR h.ready<=claimant.claim_time)
    AND (h.target IS NULL OR h.target=claimant.owner)
    AND c.status_override IS NULL
    AND (COALESCE(c.forced,0)=1 OR l.id IS NULL OR l.enabled<>0)
    AND NOT {processing_guards.HELD}
    AND (COALESCE(c.forced,0)=1 OR NOT {library_order.WAITS})
    ORDER BY queue_rank,dispatch_priority DESC,queue_age"""


runner_condition = threading.Condition()
runner_count = 0
runner_threads = []


def local_temporary_folder():
    with closing(db()) as con:
        return agents.profile(con, agents.local_uid()).get("tempPath")


def refresh_runners():
    global runner_count
    with runner_condition, closing(db()) as con:
        runner_count = con.execute("SELECT runners FROM settings").fetchone()[0]
        while len(runner_threads) < runner_count:
            worker = threading.Thread(target=keep_processing, args=(len(runner_threads),), daemon=True)
            worker.start()
            runner_threads.append(worker)
        runner_condition.notify_all()


running_jobs = {}


def process(slot):
    with ExitStack() as runs:
        process_jobs(slot, runs)


def keep_processing(slot):
    # A runner that stops for good leaves its slot idle until the server restarts.
    while True:
        try:
            process(slot)
        except Exception as error:
            logging.getLogger("server").exception("Local runner %s stopped unexpectedly", slot + 1)
            release_abandoned_job(slot, error)
            time.sleep(5)


def release_abandoned_job(slot, error):
    key = running_jobs.pop(slot, None)
    if key is None:
        return
    # Without a database the job would stay "Running" until a restart, and this slot could not work anyway.
    while not record_abandoned_job(slot, key, error):
        time.sleep(5)


def record_abandoned_job(slot, key, error):
    try:
        with closing(db()) as con, con:
            con.execute("BEGIN IMMEDIATE")
            reason = f"The runner stopped unexpectedly: {error}"[:1000]
            running = con.execute("SELECT 1 FROM jobs WHERE id=? AND status='Running'", (key,)).fetchone()
            if running:
                again = job_retries.postpone(con, key, reason)
                status, reason = ("Queued", again) if again else ("Failed", reason)
                con.execute("UPDATE jobs SET status=?,stage=? WHERE id=?", (status, reason, key))
                event(con, key, reason)
            elif con.execute("UPDATE jobs SET status='Cancelled',stage='' WHERE id=? AND status='Stopping'",
                             (key,)).rowcount:
                event(con, key, "Cancelled")
    except sqlite3.Error as failure:
        logging.getLogger("server").warning("Could not release the job of local runner %s yet: %s", slot + 1, failure)
        return False
    except Exception:
        logging.getLogger("server").exception("Could not release the job of local runner %s", slot + 1)
    return True


def finish_manual_run(data, job, attempt):
    reporting.finish_manual_run(data, job, attempt)
    with closing(db()) as con:
        job_lifecycle.reap(con, data, job=job)


def process_jobs(slot, runs):
    while True:
        runs.close()
        running_jobs.pop(slot, None)
        with runner_condition:
            runner_condition.wait_for(lambda: slot < runner_count)
        wake.clear()
        check = verdict = None
        assigned = False
        uid = agents.local_uid()
        while True:
            with closing(db()) as con, con:
                con.execute("BEGIN IMMEDIATE")
                remote.reap(con)
                only = None
                if check:
                    only = agent_preflight.finish(con,uid,"",agents.profile(con,uid),check["token"],verdict)
                    if only is None:
                        job = None
                        break
                try:
                    workflow_globals = public_api.unique_global_variables(con)
                except public_api.DuplicateGlobalVariable:
                    job = None
                    break
                now = time.time()
                job, config = agents.claim(con,CLAIM,DATA,uid,slot,now,local=True,only=only)
                if not job:
                    break
                if not only:
                    check = agent_preflight.prepare(con,job[0],uid,"",config,now)
                if only or not check:
                    assigned = failure_flows.start_assignment(con,DATA,*job,uid,"Local",
                                                              f"Started on local runner {slot + 1}")
                    if assigned:
                        break
                    library_context = agents.workflow_context(
                        config, uid, libraries.workflow_library_context(con, job[0], job[1],
                                                                        global_variables=workflow_globals))
                    library_uid=libraries.job_library_uid(con,job[0])
                    facts=libraries.job_provenance(con,job[0])
                    drop_context=libraries.drop_run_context(con,job[0],DATA)
                    drop_upload=drop_retention.owned_upload(con,DATA,job[0]) if drop_context else None
                    manual_source = drop_upload is None and libraries.manual_file_source(con, job[0])
                    queued_input=DATA/job[0]/"input" if drop_context.get("FileDropUserOutputDir") else None
                    source_times=libraries.source_times(con,job[0],queued_input,recover_mode=True)
                    source_relative=libraries.original_relative(con,job[0])
                    source_name=libraries.original_name(con,job[0],job[1])
                    resources=repository.resource_payload(con)
                    workshop_connection=workshop_settings.connection(con)
                    attempt = object()
                    con.execute("UPDATE jobs SET status='Running' WHERE id=?", (job[0],))
                    if library_uid == libraries.MANUAL_LIBRARY_UID:
                        started, epoch, has_source = con.execute("""SELECT started,unixepoch(started),
                            EXISTS(SELECT 1 FROM job_sources WHERE job=p.job) FROM report_jobs p WHERE p.job=?""",
                            (job[0],)).fetchone()
                        data = DATA.resolve()
                        relative = "" if has_source else source_relative if source_relative is not None else job[1]
                        reporting.begin_manual_run(data, job[0], attempt, source_name, relative,
                                                   started, epoch if epoch is not None else int(now))
                        runs.callback(finish_manual_run, data, job[0], attempt)
                    event(con, job[0], f"Started on local runner {slot + 1}")
                    break
            def notify(payload):
                from agent_workflow_services import insert_script_notification

                with closing(db()) as con, con:
                    con.execute("BEGIN IMMEDIATE")
                    if not agent_preflight.script_reservation(con,uid,"",agents.profile(con,uid),check["token"],
                                                               languages=(0,4)):
                        raise ValueError("The pre-execution script reservation is no longer active")
                    insert_script_notification(con,payload)

            verdict = agent_preflight.evaluate(check, notification_access=notify)
        if assigned:
            continue
        if not job:
            wake.wait(3)
            continue
        key, name, steps = job
        running_jobs[slot] = key
        folder = DATA / key
        total_parts, part_number = None, 0

        def retired(con):
            return library_uid == libraries.MANUAL_LIBRARY_UID and job_lifecycle.retired(con, key)

        def trace(part,label,*,active=True,signed_title=None):
            nonlocal part_number
            with closing(db()) as con, con:
                con.execute("BEGIN IMMEDIATE")
                if queue_controls.stopped(con,key):
                    raise InterruptedError("Processing canceled")
                if not retired(con):
                    reporting.record_element(con,key,label,part)
                    event(con,key,f"{label} [{part}]",source="runner")
                    if active:
                        con.execute("UPDATE jobs SET stage=? WHERE id=?", (label,key))
                part_number += 1
                if active:
                    reporting.begin_step(key,attempt,part,label,total_parts=total_parts,part_number=part_number,
                                         signed_title=signed_title)
        def step_progress(part,percent):
            reporting.update_step(key,attempt,part,percent)
        def step_info(part,name,value,steps=1,expiry=None):
            reporting.update_step_info(key,attempt,part,name,value,steps,expiry)
        def node_result(part,output,depth,duration,uid,name):
            with closing(db()) as con, con:
                if library_uid == libraries.MANUAL_LIBRARY_UID:
                    con.execute("BEGIN IMMEDIATE")
                if not retired(con):
                    reporting.record_result(con,key,part,output,depth,duration,uid,name)
        def log_message(part,message):
            with closing(db()) as con, con:
                if library_uid == libraries.MANUAL_LIBRARY_UID:
                    con.execute("BEGIN IMMEDIATE")
                if not retired(con):
                    event(con,key,f"{message} [{part}]",source="runner")
        def cancelled():
            with closing(db()) as con:
                return queue_controls.stopped(con,key)
        def property_access(action,name,value):
            with closing(db()) as con, con:
                file_scoped = action not in ("notify", "script-cache", file_properties.SCRIPT_LIBRARIES, *public_statistics.RECORD_ACTIONS)
                if ((library_uid == libraries.MANUAL_LIBRARY_UID and file_scoped) or
                        action in public_statistics.RECORD_ACTIONS or action in file_properties.TAG_NAME_ACTIONS
                        or action in file_properties.TAG_IDENTIFIER_ACTIONS or action in ("append-tags", "replace-tags", file_properties.COMIC_INFO_SOURCE,
                                      file_properties.NATIVE_SOURCE_EFFECT, file_properties.NATIVE_REPLACEMENT_ROLLBACK,
                                      file_properties.NATIVE_REPLACEMENT_RECHECK)):
                    con.execute("BEGIN IMMEDIATE")
                if file_scoped and retired(con):
                    return {} if action == "list-properties" else None
                return file_properties.access(con,key,action,name,value,data=DATA)
        native_failure = None
        folder_failure = None
        forced_script_exit = ""
        missing_manual_source = None
        unreadable_original_size = None
        current_original_size = None
        current_input_media = None
        checked_audio = False
        tagged_source = None
        script_context = {}
        script_archive = None

        def capture_scratch(path, cwd):
            nonlocal script_archive
            try:
                script_archive = agent_workspace.snapshot_script_scratch(path, cwd)
            except (OSError, ValueError) as error:
                log_message("Scratch", f"Could not preserve runner scratch: {error}")

        try:
            docker_mods.reconcile(current_mods, lambda msg: log_message('Docker Mods', msg))
            definition = json.loads(steps)
            total_parts = runner.declared_parts(definition)
            with closing(db()) as connection:
                if draftboard.input_unavailable(connection, key) or not libraries.ensure_input(connection, DATA, key):
                    raise FileNotFoundError(draftboard.MISSING_SOURCE)
                manual_workspace = manual_source and runner.explicit_output(definition)
                watched_source = libraries.watched_file_source(connection, key)
                audio_workspace = (watched_source and audio_source.enabled(definition, facts)
                                   and audio_source.current_watched_generation(connection, key)
                                   and not rehearsal.mode(connection, key))
                if watched_source and not (folder / "input").is_file():
                    unreadable_original_size = libraries.deferred_original_size(connection, key)
                    if unreadable_original_size is not None:
                        source_times = {**source_times, "access_deferred_size": unreadable_original_size}
                        current_original_size = unreadable_original_size
                track_temporary_selection = manual_workspace or watched_source
                integrations = plugin_settings.for_plan(connection, definition)
                library_context["agentAddress"] = agents.LOCAL_ADDRESS
                if facts and facts.get("input_type") == "folder":
                    library_context.update(libraries.queued_output_options(connection, key))
                if libraries.has_delivery_checkpoint(connection, folder, key):
                    library_context[graph.DEFERRED_LIBRARY_OUTPUT] = True
                elif os.name == "posix" and facts and not (isinstance(definition, dict) and definition.get("formulaDocument")):
                    library_context.update(libraries.queued_output_options(connection, key))
                    library_context[graph.LOCAL_LIBRARY_OUTPUT] = True
                library_context[file_properties.WORKFLOW_METADATA_CONTEXT] = True
                library_context[source_recovery.CONTEXT] = True
                library_context[source_recovery.REPLACEMENT_CONTEXT] = True
                library_context[source_recovery.RECHECK_CONTEXT] = bool(library_context.get("library.path"))
                library_context[source_recovery.FOLDER_CONTEXT] = True
                library_context[source_recovery.PRUNE_CONTEXT] = True
                library_context[source_recovery.TREE_CONTEXT] = True
                library_context[source_recovery.FOLDER_PENDING] = (
                    (facts or {}).get("input_type") == "folder" and source_recovery.has_checkpoint(DATA, key)
                )
            with (plugin_settings.using(integrations),
                  ExitStack() as work,
                  agent_workspace.using(agent_workspace.file_settings(config),lambda msg: log_message('Output',msg)),
                  workshop_settings.using(workshop_connection, name, config.get("name"), cancelled)):
                workspace = folder
                path_overrides = agents.path_overrides(config)
                script_overrides = agents.script_path_overrides(config)
                work.enter_context(native_files.agent_mappings(path_overrides, script=script_overrides))
                source_check = work.enter_context(ExitStack())
                replacement = None
                if manual_source and remote.verified_regular_source(facts):
                    opened = native_files.open_original_stream(source_check, facts)
                    if opened is None:
                        log_message("Input", f"Warning: Library file does not exist: {source_name}")
                        missing_manual_source = (source_name, 0)
                        raise FileNotFoundError()
                    reader = opened[2]
                    info = os.fstat(reader.fileno())
                    if native_files.signature(info) != facts["signature"]:
                        replacement = reader, info
                draftboard_upload = draftboard.upload_plan(definition)
                path = config.get("tempPath")
                if path or draftboard_upload or manual_workspace or replacement or audio_workspace:
                    parent = path or (folder if manual_workspace else None)
                    workspace = Path(work.enter_context(agent_workspace.temporary(parent)))
                    try:
                        if replacement:
                            reader, info = replacement
                            with (workspace / "input").open("xb") as destination:
                                native_files.copy_original_snapshot(reader, destination, info)
                            source_times = native_files.original_snapshot_times(reader, info)
                            current_original_size = info.st_size
                            current_input_media = reporting.measure_media(workspace / "input")["input"]
                        elif unreadable_original_size is None:
                            shutil.copy2(folder/"input",workspace/"input")
                    except FileNotFoundError:
                        if draftboard_upload:
                            raise FileNotFoundError(draftboard.MISSING_SOURCE) from None
                        raise
                    if source_times and drop_context.get("FileDropUserOutputDir"):
                        native_files.set_filedrop_dates(workspace/"input",source_times,
                                                       lambda msg: log_message("Input",msg))
                source_check.close()
                if audio_workspace:
                    def tag_watched_source(part):
                        nonlocal checked_audio, tagged_source

                        if not checked_audio:
                            with closing(db()) as con, con:
                                con.execute("BEGIN IMMEDIATE")
                                tagged_source = audio_source.edit(con, DATA, key, part, workspace / "input")
                            checked_audio = True
                        return tagged_source

                    library_context[audio_source.CONTEXT] = tag_watched_source
                if manual_workspace:
                    path_overrides = {**path_overrides, str(workspace): str(workspace)}
                    work.enter_context(native_files.agent_mappings(path_overrides, script=script_overrides))
                library_context[native_files.PATTERN_ALIAS_RECOVERY] = DATA
                outcome = runner.run_with_outcome(definition,name,workspace,source_name,trace,facts,property_access,agent_name=config.get("name") or agents.LOCAL_NAME,library_context=library_context,drop_context=drop_context,drop_root=DATA,source_times=source_times,source_relative=source_relative,library_uid=library_uid,cancelled=cancelled,on_log=log_message,on_result=node_result,on_progress=step_progress,on_iterator_visit=lambda part,label:trace(part,label,active=False),on_step_info=step_info,resources=resources,script_context=script_context,on_failed_scratch=capture_scratch,drop_upload=drop_upload,
                                                  temporary_workspace=track_temporary_selection, report_native_title=True)
                if workspace != folder and outcome.has_output:
                    if draftboard_upload:
                        with closing(db()) as con, con:
                            con.execute("BEGIN IMMEDIATE")
                            if not draftboard.storage_expired(con, key):
                                agent_workspace.promote(workspace/"output",folder/"output")
                    else:
                        agent_workspace.promote(workspace/"output",folder/"output")
            name = outcome.name if outcome.has_output else ""
            status, stage = "Complete", "" if outcome.has_output else runner.NO_OUTPUT_STAGE
        except reprocess.Request as request:
            with closing(db()) as con, con:
                con.execute("BEGIN IMMEDIATE")
                if queue_controls.stopped(con,key):
                    con.execute("UPDATE jobs SET status='Cancelled',stage='' WHERE id=?", (key,))
                elif not retired(con):
                    reprocess.schedule(con,key,request)
                reporting.clear_step(key,attempt)
            wake.set()
            continue
        except graph.NativeFlowFailure as exc:
            native_failure = exc
            status = "Failed"
            stage = exc.reported_reason if isinstance(exc, graph.ScriptFlowFailure) else str(exc)
        except graph.FolderLibraryOutputFailure as exc:
            folder_failure = exc
            status, stage = "Failed", str(exc)
        except task_scripts.FlowScriptKilled as exc:
            forced_script_exit = str(exc)
            status, stage = "Failed", forced_script_exit
        except Exception as exc:
            status, stage = "Failed",str(exc)
        processed = status, stage
        has_output = status == "Complete" and outcome.has_output
        measured=reporting.measure_media(folder/"input",folder/"output" if has_output else None,
                                        input_metadata=current_input_media)
        draftboard_published = False
        with (ExitStack() as publishing, closing(db()) as con,
              failure_flows.script_scratch_transaction() as moved_scratch, con):
            warnings = []
            scratch = None
            if script_archive is not None:
                publishing.enter_context(script_archive)
            if script_context and status == "Failed":
                try:
                    scratch = agent_workspace.stage_script_scratch(publishing, folder, script_archive)
                except (OSError, ValueError) as error:
                    warnings.append(f"Could not prepare runner scratch: {error}")
            missing_result = None
            publishing.enter_context(agent_workspace.using(agent_workspace.file_settings(config),warnings.append))
            publication = None
            thumbnails = None
            if has_output and not queue_controls.stopped(con,key) and not draftboard.storage_expired(con, key):
                try:
                    if draftboard_extras.requested(definition):
                        trace("thumbnails", "Creating thumbnails")
                        thumbnails = draftboard_extras.prepare(
                            publishing, folder / "output", name, definition, measured, cancelled, warnings,
                            lambda percent, label: step_progress("thumbnails", percent))
                    publication = draftboard_output.prepare(publishing,con,key,definition,folder / "output",name)
                except (OSError,ValueError) as error:
                    status,stage = "Failed",str(error)
            staged_delivery = (has_output and status == "Complete" and not queue_controls.stopped(con,key)
                               and runner.should_deliver(definition,outcome.library_output)
                               and not rehearsal.waits(con,key)
                               and libraries.prestage_delivery(con,key,folder / "output",name,outcome.formula_folder))
            con.execute("BEGIN IMMEDIATE")
            if retired(con):
                if staged_delivery:
                    libraries.discard_prestaged_delivery(con,key,folder / "output",name,outcome.formula_folder)
                continue
            expired = draftboard.storage_expired(con, key)
            if queue_controls.stopped(con,key):
                status, stage = "Cancelled", forced_script_exit
            elif expired:
                status, stage = processed
            elif status == "Complete":
                try:
                    if has_output:
                        delivery = None
                        delivers = runner.should_deliver(definition,outcome.library_output)
                        if waiting := rehearsal.hold(con,key,folder / "output",name,outcome.formula_folder,
                                                     deliver=delivers):
                            stage = waiting
                        elif delivers:
                            delivery = libraries.deliver(
                                con,key,folder / "output",name,outcome.formula_folder,
                                on_publish=draftboard_extras.for_library(thumbnails, warnings))
                            if delivery:
                                event(con,key,delivery)
                        if publication:
                            event(con,key,publication.commit(con,key))
                            name = publication.filename
                        draftboard_extras.commit(thumbnails, folder / "output", publication, warnings)
                        if not delivery and not publication:
                            selected = outcome.published_path
                            live_facts = None
                            if watched_source and selected and selected != source_name:
                                live_facts = libraries.capture_integrated_output(
                                    con, key, selected, folder / "output", path_overrides)
                            libraries.report_published_output(con, key, outcome.published_path, name,
                                                              local_result=folder / "output", manual_selection=True,
                                                              live_facts=live_facts,
                                                              reported_path=outcome.reported_published_path)
                            missing_result = outcome.logical_result
                        draftboard_published = draftboard.mark_result(con, key, definition, folder, name,
                                                          "" if publication else outcome.formula_folder)
                    else:
                        (folder / "output").unlink(missing_ok=True)
                        missing_result = outcome.logical_result
                        if outcome.missing_original:
                            from library_output import restored_original_report

                            missing_result = restored_original_report(con, DATA, key, *outcome.missing_original)
                except (OSError,ValueError) as exc:
                    status,stage="Failed",str(exc)
            if status == "Failed" and not expired and (again := job_retries.postpone(con, key, stage)):
                status, stage, name = "Queued", again, ""
            if status == "Failed" and native_failure:
                con.execute("UPDATE jobs SET stage=? WHERE id=?", (native_failure.element,key))
            con.execute("UPDATE jobs SET status=?, stage=?, result=? WHERE id=?", (status, stage, name, key))
            if status == "Failed":
                adopted = failure_flows.bind_script_context(con, key, script_context, staged=scratch)
                if adopted is not None:
                    moved_scratch.append(adopted)
            reporting.clear_step(key,attempt)
            for message in warnings:
                event(con,key,message,source="runner")
            if status == processed[0] == "Failed":
                draftboard.record_runner_failure(con, key, processed[1])
            event(con, key, stage or status)
            if status=="Complete" and outcome.optimization:
                con.execute("UPDATE report_jobs SET optimization=? WHERE job=?",(json.dumps(outcome.optimization),key))
            shell_input_bytes = outcome.shell_original_size if status == "Complete" else None
            if isinstance(native_failure, graph.ShellOutputFailure):
                shell_input_bytes = native_failure.original_size
            reporting.record_sizes(con,key,folder,measured,
                                   folder_output_bytes=outcome.folder_output_bytes if has_output else None,
                                   working_output_bytes=outcome.reported_working_size if has_output else None,
                                   shell_edited_size=outcome.shell_edited_size if has_output else None,
                                   shell_original_size=shell_input_bytes, current_original_size=current_original_size,
                                   tagged_source_size=outcome.tagged_source_size if has_output else None)
            if status == "Complete":
                public_statistics.request_storage_sync(con)
            if status == "Failed" and isinstance(native_failure, graph.ShellOutputFailure):
                failure_flows.record_command_output_failure(con, key, native_failure.reported_reason,
                                                             native_failure.selected, native_failure.final_size)
            elif status == "Failed" and isinstance(native_failure, (graph.ExplicitFlowFailure, graph.ScriptFlowFailure)):
                failure_flows.record_explicit_failure(con,key,native_failure.reported_reason,
                    retained=native_failure.retained_input,path=native_failure.selected,size=native_failure.final_size,
                    missing_working=isinstance(native_failure, graph.MissingChecksumInput))
                if isinstance(native_failure, graph.ExplicitFlowFailure) and native_failure.published_output:
                    libraries.record_cleanup_failure_publication(con, key, *native_failure.published_output)
                if drop_upload:
                    drop_retention.retain_failed_publication(con, DATA, key, native_failure.selected)
            elif status == "Failed" and native_failure and native_failure.retained_input:
                failure_flows.record_retained_source(con,key)
            if status == "Failed" and folder_failure:
                from library_output import failed_folder_working

                failed_folder_working(con,key,folder,folder_failure.original,folder_failure.selected,stage=stage)
            reporting.record_missing_result(con,key,missing_result)
            if missing_manual_source is not None:
                reporting.record_missing_result(con, key, missing_manual_source, recover_selection=False)
            rehearsal.changed.set()
            clean_audio = tagged_source is not None and audio_source.finished(con, DATA, key)
            unpublished_delivery = staged_delivery and status != "Complete"
        if unpublished_delivery:
            with closing(db()) as con:
                libraries.discard_prestaged_delivery(con,key,folder / "output",outcome.name,outcome.formula_folder)
        if clean_audio:
            audio_source.clear(DATA, key)
        if status == "Failed":
            failure_flows.handlers_ready.set()
        if draftboard_published:
            with closing(db()) as con:
                draftboard.reap_sources(con, DATA, key)
        if expired:
            with closing(db()) as con:
                draftboard.reap_expired(con, DATA, key)


def manual_file_flow(steps):
    if isinstance(steps, dict) and "definitions" in steps:
        steps = steps["definitions"][steps["root"]]
    document = agent_flow_plans.native_document(steps)
    return document is None or (document.get("kind") == "process" and document.get("enabled") is not False)


class Handler(BaseHTTPRequestHandler):
    filedrop_server = None
    # A connection that stays silent must not hold a thread for ever.
    timeout = 120

    def parse_request(self):
        self.public_api_response = False
        self.protocol_version = BaseHTTPRequestHandler.protocol_version
        self.page_policy = self.desk_origin = None
        self.answer_code = 0
        if not super().parse_request():
            return False
        former_names.adopt_request(self)
        desk_gate.identify(self)
        return True

    def send_response(self, code, message=None):
        self.answer_code = int(code)
        self.header_names = set()
        super().send_response(code, message)

    def send_header(self, keyword, value):
        if self.answer_code:
            self.header_names.add(keyword.lower())
        super().send_header(keyword, value)

    def end_headers(self):
        if cookie := getattr(self, "refreshed_session_cookie", None):
            self.send_header("Set-Cookie", cookie)
            self.refreshed_session_cookie = None
        # Interim answers such as 100 and 101 carry no page to protect.
        if self.answer_code >= 200:
            for name, value in desk_gate.protections(self, self.page_policy).items():
                if name.lower() not in self.header_names:
                    self.send_header(name, value)
        self.answer_code = 0
        super().end_headers()

    def reply(self, data, kind="application/json", code=200, etag=None, headers=None):
        body = data if isinstance(data, bytes) else json.dumps(data).encode()
        if self.public_api_response and kind == "application/json":
            kind = "application/json; charset=utf-8" if body else None
        if kind is not None and kind.startswith("text/html"):
            body = self.in_server_language(body)
            self.page_policy = desk_gate.page_policy(body, self.path)
        self.send_response(code)
        if etag is not None:
            self.send_header("ETag", f'"{etag}"')
        if kind is not None:
            self.send_header("Content-Type", kind)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        if self.command != "HEAD":
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def in_server_language(self, body):
        try:
            with closing(db()) as con:
                return languages.page(body, languages.server(con), DATA)
        except (sqlite3.Error, ValueError):
            # A page in English is better than none, for example while the database is being switched.
            return body

    def allowed(self):
        host = self.headers.get("Host", "")
        with closing(db()) as con:
            agent_request = self.path.startswith("/node/")
            caller, direct = self.client_address[0], True
            if getattr(self, "relayed", False) and not desk_gate.at_the_machine(self):
                # A proxy on this machine that is not a listed relay: judge the visitor it names.
                named = desk_gate.plain_address((self.headers.get("X-Forwarded-For") or "").rpartition(",")[2])
                wire = desk_gate.plain_address(self.client_address[0])
                if wire is not None and wire.is_loopback:
                    caller, direct = str(named or wire), False
            if not access_rules.permits(con,"agent" if agent_request else "console",caller,direct=direct):
                return False
        origin = self.headers.get("Origin")
        self.desk_origin = desk_gate.origin_used(self, PORT)
        if self.desk_origin is not None:
            return origin is None or origin == self.desk_origin
        return (agent_request and AGENT_ORIGIN is not None
                and host.lower() == AGENT_ORIGIN.partition("://")[2]
                and (origin is None or origin == AGENT_ORIGIN))

    def log_request(self, code="-", size="-"):
        # Credentials can appear in OIDC callbacks and webhook URLs.
        path=self.path.partition("?")[0]
        if path.startswith(forms_recovery.LINK):
            path = forms_recovery.LINK + "[redacted]"
        path = shared_links.redacted(path)
        self.log_message("%s %s %s %s",self.command,path,code,size)
        if service_logs.enabled("logEveryRequest"):
            logging.getLogger("http").log(logging.WARNING if str(code).startswith(("4", "5")) else logging.INFO,
                                          "%s %s %s", self.command, path[:512], code)

    def do_PUT(self):
        if not self.allowed():
            return self.send_error(403)
        if webhooks.handles(self.path):
            return webhooks.handle(self,db,workflow_variables=public_api.workflow_variables,data=DATA,wake=wake)
        if self.path.startswith("/api/"):
            with closing(db()) as con:
                return public_api.serve(self,con,data=DATA,wake=wake,refresh_runners=refresh_runners,
                                        sync_mods=sync_startup_mods,db=db)
        return self.send_error(404)

    def blueprint_write(self):
        with closing(db()) as con:
            with con:
                if not auth.authorize(self, con, write=True):
                    return
            self.audit_actor = self.actor
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 <= length <= blueprint_api.LIMIT:
                return self.send_error(413)
            path = self.path.partition("?")[0]
            return blueprint_api.serve(self, con, path.removeprefix("/blueprints").lstrip("/"), self.rfile.read(length))

    def do_DELETE(self):
        if self.path == "/blueprints" or self.path.startswith("/blueprints/"):
            if not self.allowed():
                return self.send_error(403)
            return self.blueprint_write()
        if self.path.startswith("/draftboard/"):
            if not self.allowed():
                return self.send_error(403)
            with closing(db()) as con:
                return draftboard.serve(self,con,db,DATA,wake)
        return self.do_PUT()

    def do_HEAD(self):
        if webhooks.handles(self.path):
            return self.unmapped_webhook_method()
        if not self.path.startswith("/api/"):
            return self.send_error(501, "Unsupported method ('HEAD')")
        if not self.allowed():
            return self.send_error(403)
        with closing(db()) as con:
            return public_api.serve(self, con, data=DATA)

    def unmapped_webhook_method(self):
        if not self.allowed():
            return self.send_error(403)
        return self.reply(b"", kind=None, code=404)

    def do_OPTIONS(self):
        if webhooks.handles(self.path):
            return self.unmapped_webhook_method()
        return self.send_error(501, f"Unsupported method ({self.command!r})")

    do_PATCH = do_OPTIONS

    def do_GET(self):
        path = self.path.partition("?")[0]
        if not self.allowed():
            return self.send_error(403)
        if webhooks.handles(self.path):
            return webhooks.handle(self,db,workflow_variables=public_api.workflow_variables,data=DATA,wake=wake)
        if path == "/workshop-events":
            with closing(db()) as con:
                if not auth.authorize(self,con):
                    return
                if self.actor[1] != "admin":
                    return self.send_error(403)
                config = workshop_settings.resolved(con)
            console = parse_qs(urlsplit(self.path).query).get("format") == ["console"]
            return compute.stream_events(self, config, console=console)
        if path == "/player" or path.startswith("/player/"):
            return player.serve(self, db, DATA)
        with closing(db()) as con:
            if path == forms_recovery.FORM:
                return forms_recovery.request_page(self, con)
            if path.startswith(forms_recovery.LINK):
                return forms_recovery.redeem(self, con, path.removeprefix(forms_recovery.LINK))
            if self.path.startswith("/draftboard/"):
                return draftboard.serve(self,con,db,DATA,wake)
            if oidc_login.handles(self.path):
                def observe_oidc_sign_in(name, role):
                    audit_log.observed(con,"Authentication",name,"Signed in (OIDC)","OpenID Connect",
                                       name,role,self.client_address[0])
                return oidc_login.handle(self,con,observe=observe_oidc_sign_in)
            reports = {"/api/reports/elements": reporting.element_counts,
                       "/api/reports/detected-file-types": reporting.detected_file_types}
            if path in reports:
                if not auth.authorize(self,con):
                    return
                query=parse_qs(self.path.partition("?")[2])
                try:
                    since=int(query.get("since",["0"])[0])
                    until=int(query.get("until",[str(2**63-1)])[0])
                    if not -2**63<=since<until<2**63:
                        raise ValueError
                except ValueError:
                    return self.send_error(400,"Invalid execution period" if path.endswith("/elements") else "Invalid report period")
                return self.reply(reports[path](con,since,until))
            if self.path == "/api/reports/export":
                if not auth.authorize(self,con):
                    return
                return self.reply(reporting.export(con))
            if self.path == mcp_server.PATH:
                return mcp_server.serve(self, con, data=DATA, wake=wake, db=db)
            if self.path.startswith("/api/"):
                return public_api.serve(self,con,data=DATA,wake=wake,refresh_runners=refresh_runners,sync_mods=sync_startup_mods)
            if path == "/login/passkey":
                try:
                    return self.reply(passkeys.request(con, desk_gate.base_url(self)), headers={"Cache-Control": "no-store"})
                except ValueError as error:
                    return self.reply({"error": str(error)}, code=409, headers={"Cache-Control": "no-store"})
            if path == monitoring.PATH:
                return monitoring.serve(self, con, DATA)
            if shared_links.handles(path):
                return shared_links.serve(self, con, DATA)
            if path in installed_app.FILES:
                return installed_app.serve(self, path)
            if not auth.authorize(self,con):
                return
            if path == "/manual-job-sources":
                if self.actor[1] == "viewer":
                    return self.send_error(403)
                query = parse_qs(self.path.partition("?")[2])
                try:
                    result = job_lifecycle.manual_sources(DATA, query.get("path", [""])[0],
                                                          show_hidden=query.get("hidden") == ["1"])
                except (OSError, ValueError, RuntimeError) as error:
                    return self.reply({"error": str(error)}, code=400)
                return self.reply(result, headers={"Cache-Control": "no-store"})
            if path == "/library-setup":
                if self.actor[1] == "viewer":
                    return self.send_error(403)
                wanted = parse_qs(self.path.partition("?")[2]).get("path", [""])[0]
                try:
                    result = (library_setup.folder(DATA, wanted) if wanted else
                              {"goals": library_setup.goals(), "places": library_setup.places(DATA)})
                except (OSError, ValueError, RuntimeError) as error:
                    message = "Noctiflux may not open this folder." if isinstance(error, PermissionError) else (
                        "This folder does not exist." if isinstance(error, FileNotFoundError) else str(error))
                    return self.reply({"error": message}, code=400)
                return self.reply(result, headers={"Cache-Control": "no-store"})
            if path == "/report-preview":
                query = parse_qs(self.path.partition("?")[2], keep_blank_values=True)
                model = {key: query[key][-1] for key in ("report","direction","period","sinceLocal","untilLocal")
                         if key in query}
                model["filters"] = {field: query[field] for field in ("agents","libraries","flows","tags","resolutions","breakdown") if field in query}
                file_links = [] if console_permissions.allows(self.actor[1], "Files", legacy=True) else None
                try:
                    model.update({key:int(query[key][-1]) for key in ("since","until","sinceMs","untilMs") if key in query})
                    _, body, charts, table = report_schedules.on_demand(con,model,file_links=file_links)
                except ValueError as error:
                    return self.send_error(400,str(error))
                if model.get("report") == "codecs":
                    charts = [chart for chart in charts if chart.plot is None or len(chart.plot["tiles"]) > 1]
                return self.reply({"body":body,"empty":body==report_schedules.NO_MATCHING_DATA,"table":table,
                    "fileLinks":file_links or [],"charts":
                    [{"label": chart.label, "data": base64.b64encode(chart.png).decode("ascii"),
                      **({"plot": chart.plot} if chart.plot else {})} for chart in charts]})
            if path == "/report-schedule-options":
                if not console_permissions.allows(self.actor[1],"Reports",legacy=True):
                    return self.send_error(403)
                return self.reply(report_schedules.filter_options(con))
            if path.startswith("/tasks/history/"):
                if not console_permissions.allows(self.actor[1], "Tasks", legacy=True):
                    return self.send_error(403)
                identifier = path.removeprefix("/tasks/history/")
                if len(identifier) > 19 or not identifier.isascii() or not identifier.isdecimal():
                    return self.send_error(404)
                key = int(identifier)
                if not 0 < key < 2**63:
                    return self.send_error(404)
                if not (task := con.execute("SELECT name FROM system_tasks WHERE id=?", (key,)).fetchone()):
                    return self.send_error(404)
                _, entries = public_tasks.history(con, key,
                    include_script_logs=console_permissions.allows(self.actor[1], "Scripts"))
                entries.sort(key=lambda entry: entry.get("runAt") or "", reverse=True)
                return self.reply({"name": task[0], "runs": entries}, headers={"Cache-Control": "no-store"})
            if path == "/server-logs" or path.startswith("/server-logs/"):
                if not console_permissions.allows(self.actor[1], "Log"):
                    return self.send_error(403)
                return self.service_log_response(path)
            if self.path == "/logging-settings":
                if self.actor[1] != "admin":
                    return self.send_error(403)
                return self.reply(service_logs.settings(con), headers={"Cache-Control": "no-store"})
            if self.path == "/agent-settings":
                if not console_permissions.allows(self.actor[1], "Agents"):
                    return self.send_error(403)
                return self.reply(public_agents.list_agents(con),headers={"Cache-Control":"no-store"})
            if path == "/agent-resources":
                if not console_permissions.allows(self.actor[1], "Agents"):
                    return self.send_error(403)
                enabled = agent_resources.enabled(con)
                workers = public_agents.list_agents(con)
                samples = agent_resources.snapshot(DATA, (worker["uid"] for worker in workers)) if enabled else {}
                fields = ("uid", "name", "status", "flowRunners")
                return self.reply({"enabled": enabled, "window": agent_resources.WINDOW_SECONDS, "now": time.time(),
                                   "agents": [{**{key: worker[key] for key in fields},
                                               "samples": samples.get(worker["uid"], [])} for worker in workers]},
                                  headers={"Cache-Control": "no-store"})
            if path in ("/blueprints/editor", "/blueprints/editor.js", "/blueprints/fields.js"):
                page = path.endswith("r")
                name = "blueprints.html" if page else "blueprint_fields.js" if "fields" in path else "blueprints.js"
                return self.reply((ROOT / name).read_bytes(),
                                  "text/html; charset=utf-8" if page else "text/javascript",
                                  headers={"Cache-Control": "no-store"})
            if path == "/blueprints" or path.startswith("/blueprints/"):
                self.audit_actor = self.actor
                return blueprint_api.serve(self, con, path.removeprefix("/blueprints").lstrip("/"), None)
            if self.path.startswith("/system-scripts/"):
                if not console_permissions.allows(self.actor[1], "Scripts"):
                    return self.send_error(403)
                key = self.path.removeprefix("/system-scripts/").partition(".")[0]
                item = task_scripts.get(con,key)
                if item is None:
                    return self.send_error(404)
                name = quote(script_documents.download_name(item),safe="")
                return self.reply(script_documents.export(item).encode(),kind="application/octet-stream",
                                  headers={"Content-Disposition":"attachment; filename*=UTF-8''"+name})
            if self.path == "/media-connections":
                if self.actor[1]!="admin": return self.send_error(403)
                configs = {}
                for service in media_connections.SERVICES:
                    config = media_connections.settings(service, con)
                    config["has_token"] = bool(config.pop("access_token"))
                    configs[service] = config
                return self.reply(configs)
            if path.startswith("/workshop-upload/"):
                if self.actor[1] != "admin":
                    return self.send_error(403)
                try:
                    return compute.stream_upload(self, workshop_settings.resolved(con), path.removeprefix("/workshop-upload/"))
                except ValueError as error:
                    return self.send_error(400, str(error))
                except OSError:
                    self.close_connection = True
                    return
            if self.path == "/workshop-settings":
                if self.actor[1] != "admin":
                    return self.send_error(403)
                return self.reply(workshop_settings.view(con),headers={"Cache-Control":"no-store"})
            if self.path == "/file-server-settings":
                if self.actor[1] != "admin":
                    return self.send_error(403)
                return self.reply(file_server_settings.view(con, DATA), headers={"Cache-Control":"no-store"})
            if self.path == "/server-database-settings":
                if self.actor[1] != "admin":
                    return self.send_error(403)
                return self.reply(server_database_switch.status(DATA, os.environ.get(server_database.SERVER_CONNECTION)),
                                  headers={"Cache-Control": "no-store"})
            if self.path == "/system-maintenance":
                if self.actor[1] != "admin":
                    return self.send_error(403)
                return self.reply(maintenance.details(con), headers={"Cache-Control": "no-store"})
            if self.path == "/backups" or self.path.startswith("/backup-download/"):
                if self.actor[1] != "admin":
                    return self.send_error(403)
                if self.path == "/backups":
                    try:
                        state = self.backup_details(con)
                    except (ValueError, OSError, sqlite3.Error):
                        return self.reply({"error": "Could not list server backups"}, code=500)
                    return self.reply(state, headers=server_backups.NO_STORE)
                return server_backups.download(self, DATA, self.path.removeprefix("/backup-download/"))
            if self.path == "/safeguards":
                if self.actor[1] != "admin":
                    return self.send_error(403)
                return self.reply(safeguards.details(con, DATA), headers=server_backups.NO_STORE)
            if self.path == "/storage":
                if self.actor[1] != "admin":
                    return self.send_error(403)
                return self.reply(storage.details(con), headers=server_backups.NO_STORE)
            if self.path == "/feeds":
                if self.actor[1] != "admin":
                    return self.send_error(403)
                return self.reply(feeds.details(con), headers=server_backups.NO_STORE)
            if self.path == "/requests":
                return self.reply(media_requests.details(con, self.actor), headers=server_backups.NO_STORE)
            if self.path.startswith("/request-picture/"):
                found = media_requests.picture(self.path.removeprefix("/request-picture/"))
                return self.reply(found[0], found[1], headers={"Cache-Control": "private, max-age=604800"}) if found else self.send_error(404)
            if self.path == "/torrents" or self.path.startswith("/torrents/"):
                if self.actor[1] != "admin":
                    return self.send_error(403)
                key = self.path.removeprefix("/torrents").strip("/")
                if key and not key.isdecimal():
                    return self.send_error(404)
                return self.reply(torrents.engine.look(int(key)) if key else torrents.details(con), headers=server_backups.NO_STORE)
            if self.path == "/monitoring":
                if self.actor[1] != "admin":
                    return self.send_error(403)
                return self.reply(monitoring.details(con), headers=server_backups.NO_STORE)
            if self.path == "/duplicates":
                if self.actor[1] != "admin":
                    return self.send_error(403)
                return self.reply(duplicates.details(con), headers=server_backups.NO_STORE)
            if self.path == "/discs":
                if self.actor[1] != "admin":
                    return self.send_error(403)
                return self.reply(disc_drives.details(con), headers=server_backups.NO_STORE)
            if self.path == "/watched":
                if self.actor[1] != "admin":
                    return self.send_error(403)
                return self.reply(watched.details(con), headers=server_backups.NO_STORE)
            if path == "/languages" or path.startswith("/languages/"):
                code = path.removeprefix("/languages").strip("/")
                answer = languages.read(DATA, code)
                if not code:
                    answer = {"languages": answer, "server": languages.server(con), "admin": self.actor[1] == "admin"}
                return self.reply(answer, headers={"Cache-Control": "no-cache"}) if answer is not None else self.send_error(404)
            if self.path == "/shared-collections":
                if self.actor[1] != "admin":
                    return self.send_error(403)
                return self.reply(shared_collections.details(con), headers=server_backups.NO_STORE)
            if self.path == "/shared-links":
                if self.actor[1] != "admin":
                    return self.send_error(403)
                return self.reply(shared_links.details(con), headers=server_backups.NO_STORE)
            if path == "/explore" or path.startswith("/explore/"):
                if self.actor[1] != "admin":
                    return self.send_error(403)
                if path == "/explore":
                    return self.reply(explore.details(con, DATA), headers=server_backups.NO_STORE)
                if path == "/explore/playlist":
                    try:
                        text = explore.playlist(con, DATA, json.loads(parse_qs(urlsplit(self.path).query).get("search", ["{}"])[0]))
                    except ValueError as error:
                        return self.reply({"error": str(error)}, code=400)
                    return self.reply(text.encode(), "audio/x-mpegurl; charset=utf-8", headers={**server_backups.NO_STORE, "Content-Disposition": 'attachment; filename="playlist.m3u8"'})
                kind, _, number = path.removeprefix("/explore/").partition("/")
                number = int(number) if kind in ("picture", "face") and number.isascii() and number.isdigit() and len(number) < 16 else None
                raw = None if number is None else explore.face(DATA, number) if kind == "face" else explore.picture(con, DATA, number)
                return self.reply(raw, "image/jpeg", headers={"Cache-Control": "private, max-age=3600"}) if raw else self.send_error(404)
            if self.path.startswith("/rehearsal/"):
                if self.actor[1] != "admin":
                    return self.send_error(403)
                return safeguards.send_file(self, con, DATA)
            if self.path == "/draftboard-settings":
                if self.actor[1] != "admin":
                    return self.send_error(403)
                return self.reply(draftboard.admin_settings(con),headers=draftboard.NO_STORE)
            if self.path == "/docker-mods" or self.path.startswith("/docker-mod-export/"):
                if not console_permissions.allows(self.actor[1], "DockerMods"):
                    return self.send_error(403)
                if self.path == "/docker-mods":
                    return self.reply(dict(mods=docker_mods.list_mods(con), onServer=docker_mods.on_server(con),
                                           container=docker_mods.available()))
                key = self.path.removeprefix("/docker-mod-export/")
                doc = docker_mods.get(con, key)
                return docker_mod_api.download(self, doc) if doc else self.send_error(404)
            if self.path == "/api-settings":
                if self.actor[1]!="admin": return self.send_error(403)
                return self.reply(public_api.admin_settings(con))
            if self.path == "/fenrus-settings":
                if self.actor[1] != "admin":
                    return self.send_error(403)
                return self.reply(webhooks.fenrus_settings(con), headers={"Cache-Control": "no-store"})
            if self.path == "/smtp-settings":
                if self.actor[1]!="admin": return self.send_error(403)
                values=native_email.settings(con)
                values["has_password"]=bool(values.pop("PASSWORD"))
                return self.reply(values)
            if self.path == "/access-rules":
                if self.actor[1]!="admin": return self.send_error(403)
                return self.reply(access_rules.snapshot(con))
            if path == "/my-devices":
                return self.reply(desk_visits.listing(con, self.actor[0], getattr(self, "desk_session", None), time.time()),
                                  headers={"Cache-Control": "no-store"})
            if path == "/two-step":
                if not getattr(self, "forms_session", None):
                    return self.send_error(403)
                return self.reply(two_step.state(con, self.actor[0]), headers={"Cache-Control": "no-store"})
            if path == "/walkthrough":
                return self.reply(walkthrough.state(con, *self.actor[:2]), headers={"Cache-Control": "no-store"})
            if path == "/console-preferences":
                return self.reply(console_preferences.state(con, self.actor[0]), headers={"Cache-Control": "no-store"})
            if self.path == "/sign-in-settings":
                if self.actor[1]!="admin": return self.send_error(403)
                return self.reply(forms_security.settings(con), headers={"Cache-Control":"no-store"})
            if self.path in ("/settings-file", "/settings-file/export"):
                if self.actor[1] != "admin":
                    return self.send_error(403)
                if self.path == "/settings-file":
                    return self.reply(settings_file.details(con), headers={"Cache-Control":"no-store"})
                return self.reply(settings_file.export(con, db, DATA).encode(), "application/yaml", headers={"Cache-Control":"no-store", "Content-Disposition":'attachment; filename="noctiflux.yaml"'})
            if self.path == "/command-line":
                return self.reply((ROOT / "noctiflux_cli.py").read_bytes(), "text/x-python; charset=utf-8", headers={"Content-Disposition":'attachment; filename="noctiflux_cli.py"'})
            if self.path == "/directory-settings":
                if self.actor[1] != "admin":
                    return self.send_error(403)
                return self.reply(directory_sign_in.details(con), headers={"Cache-Control":"no-store"})
            if self.path == "/oidc-settings":
                if self.actor[1] != "admin":
                    return self.send_error(403)
                return self.reply(oidc_login.admin_settings(con), headers={"Cache-Control":"no-store"})
            if self.path == "/local-accounts":
                if self.actor[1] != "admin":
                    return self.send_error(403)
                return self.reply(local_accounts.editor(con), headers={"Cache-Control":"no-store"})
            if self.path in ("/console-catalog/variable", "/console-catalog/tag"):
                if not console_permissions.allows(self.actor[1], "Variables" if self.path.endswith("variable") else "Tags"):
                    return self.send_error(403)
                return self.reply(public_api.objects(con, self.path.rsplit("/", 1)[1]),
                                  headers={"Cache-Control":"no-store"})
            if self.path == "/console-plugins":
                if not console_permissions.allows(self.actor[1], "Plugins"):
                    return self.send_error(403)
                return self.reply(dict(operations=list(plugins.CATALOG), packages=plugin_settings.catalog()), headers={"Cache-Control": "no-store"})
            if self.path.startswith("/console-plugin-settings/"):
                if not console_permissions.allows(self.actor[1], "Plugins"):
                    return self.send_error(403)
                filename = unquote(self.path.removeprefix("/console-plugin-settings/"))
                try:
                    return self.reply(plugin_settings.editor(con, filename), headers={"Cache-Control": "no-store"})
                except ValueError as error:
                    return self.reply({"error": str(error)}, code=404)
            if self.path == "/console-revision-flows":
                if not console_permissions.allows(self.actor[1], "Revisions"):
                    return self.send_error(403)
                return self.reply([dict(id=key, name=name) for key, name in
                                   con.execute("SELECT id,name FROM flows ORDER BY name,id")])
            if self.path == "/oidc-identity":
                if not self.oidc_identity:
                    return self.send_error(404)
                return self.reply(self.oidc_identity, headers={"Cache-Control":"no-store"})
            if self.path == "/recovery-emails":
                if self.actor[1]!="admin": return self.send_error(403)
                return self.reply(forms_recovery.addresses(con), headers={"Cache-Control":"no-store"})
            if self.path == "/webhooks":
                if not console_permissions.allows(self.actor[1], "Webhooks"): return self.send_error(403)
                return self.reply(webhooks.snapshot(con,include_admin=True))
            if self.path.startswith("/repository-file/"):
                return repository.download(self, con, self.actor[1])
            if self.path.startswith("/formula-export/"):
                row=con.execute("SELECT document FROM formulas WHERE uid=?",(self.path.split("/")[-1],)).fetchone()
                if not row: return self.send_error(404)
                return self.reply(json.loads(row[0]))
            if self.path.startswith("/failure-revisions/"):
                if not console_permissions.allows(self.actor[1], "Revisions"): return self.send_error(403)
                con.execute("BEGIN")
                try:
                    documents,_,stamp=failure_flows.native.revision_catalog(con,self.path.split("/")[-1])
                except ValueError as exc:
                    return self.reply({"error":str(exc)},code=404)
                return self.reply(documents,etag=stamp)
            if self.path.startswith("/failure-graph/"):
                if not console_permissions.allows(self.actor[1], "Flows"):
                    return self.send_error(403)
                try:
                    graph_state = failure_flows.editor_state(con,int(self.path.split("/")[-1]))
                except ValueError as exc:
                    return self.reply({"error":str(exc)},code=404)
                return self.reply(graph_state,headers={"Cache-Control":"no-store"})
            if self.path.startswith("/failure-export/"):
                if not console_permissions.allows(self.actor[1], "Flows"): return self.send_error(403)
                try:
                    if self.path.endswith("/file"):
                        handler_doc = failure_flows.native.export_handler(con,self.path.split("/")[-2])
                        return self.reply(json.loads(flow_packages.portable({"kind": "failure", **handler_doc}, {})))
                    return self.reply(failure_flows.native.export_handler(con,self.path.split("/")[-1]))
                except ValueError as exc:
                    return self.reply({"error":str(exc)},code=400)
            if self.path.startswith("/definition-export/"):
                row=con.execute("SELECT name,steps FROM flows WHERE id=?",(self.path.split("/")[-1],)).fetchone()
                if not row:
                    return self.send_error(404)
                try:
                    return self.reply(json.loads(flow_packages.portable(
                        {"kind": "process", **interchange.to_native(row[0],json.loads(row[1]))}, {})))
                except ValueError as exc:
                    return self.reply({"error":str(exc)},code=400)
            if self.path == "/audit" or self.path.startswith("/audit/"):
                return audit_log.handle(self,con)
            if self.path == "/":
                return self.reply((ROOT / "index.html").read_bytes(), "text/html; charset=utf-8")
            if self.path in ("/theme.css", "/console.css", "/panels.css"):
                return self.reply((ROOT / self.path[1:]).read_bytes(), "text/css; charset=utf-8")
            if self.path.startswith("/fonts/") and self.path.removeprefix("/fonts/") in FONTS:
                return self.reply((ROOT / self.path[1:]).read_bytes(), "font/woff2", headers={"Cache-Control": "private, max-age=604800"})
            if self.path == "/player_vendor/hls.min.js":
                return self.reply((ROOT / self.path[1:]).read_bytes(), "text/javascript", headers={"Cache-Control": "private, max-age=86400"})
            if self.path in ("/shell.js", "/panels.js", "/look.js", "/dashboard.js", "/library_setup.js", "/language.js"):
                return self.reply((ROOT / self.path[1:]).read_bytes(), "text/javascript")
            if self.path in ("/graph.js", "/audit.js", "/libraries.js", "/desk.js", "/formula_editor.js", "/reporting.js", "/drop.js","/tasks.js","/interchange.js","/repository.js","/drop_forms.js","/failure_flows.js","/webhooks.js","/safeguards.js","/storage.js","/feeds.js","/torrents.js","/requests.js","/duplicates.js","/watched.js","/explore.js","/player.js","/discs.js","/monitoring.js","/docker_mods.js","/draftboard.js","/maintenance.js","/workshop.js","/agent_resources.js","/walkthrough.js", "/sign_in.js"):
                return self.reply((ROOT / self.path[1:]).read_bytes(), "text/javascript")
            if path.startswith("/events/"):
                key = unquote(path.removeprefix("/events/"))
                if "?" in self.path:
                    args = parse_qs(self.path.partition("?")[2], keep_blank_values=True)
                    source = args.get("source", ["runner"])[-1]
                    if source not in ("runner", "server"):
                        return self.reply({"error": "Unknown log source"}, code=400)
                    try:
                        after = public_files.number(args.get("after", ["0"])[-1], "log checkpoint",
                                                    maximum=2**53 - 1)
                    except ValueError as error:
                        return self.reply({"error": str(error)}, code=400)
                    result = job_events.page(con, key, source, after)
                    if result is None:
                        return self.reply({"error": "File not found"}, code=404)
                    if not after:
                        saved = native_job_logs.text(con, key, source)
                        if saved is not None:
                            result.update(archive=saved, events=[], more=False)
                    return self.reply(result, headers={"Cache-Control": "no-store"})
                if libraries.is_replaced(con, key):
                    return self.send_error(404)
                rows = con.execute("SELECT stamp,message,message_bytes FROM events WHERE job=? AND source!=? ORDER BY rowid",
                                   (key, job_events.POLLING_TAIL))
                return self.reply([[stamp, job_events.log_message(text, exact)] for stamp, text, exact in rows])
            if path.startswith("/job-log/"):
                kind, _, key = path.removeprefix("/job-log/").partition("/")
                key = unquote(key)
                if kind in ("runner","server") and not libraries.is_replaced(con, key):
                    download = self.path.partition("?")[2] == "download=1"
                    if download and con.execute("SELECT 1 FROM jobs WHERE id=?", (key,)).fetchone():
                        entry = public_files.log_text(con, key, kind, 0)
                        return self.reply(entry.encode(),kind="text/plain; charset=utf-8",
                                          headers={"Content-Disposition": f'attachment; filename="{kind}.log"',
                                                   "Cache-Control": "no-store"})
                    entry = native_job_logs.text(con,key,kind) if not download else None
                    if entry is not None:
                        return self.reply(entry.encode("utf-8"),kind="text/plain; charset=utf-8")
                return self.send_error(404)
            if self.path.startswith("/revisions/"):
                rows = con.execute("SELECT revision,name,steps FROM revisions WHERE flow=? ORDER BY revision DESC", (self.path[11:],))
                return self.reply([dict(revision=r[0],name=r[1],steps=json.loads(r[2])) for r in rows])
            if path == "/api":
                role = self.actor[1]
                permissions = console_permissions.areas(role)
                def visible(area):
                    return permissions is None or area in permissions
                def manages(area):
                    return console_permissions.allows(role, area)

                params = {key: values[-1] for key, values in
                          parse_qs(self.path.partition("?")[2], keep_blank_values=True).items()}
                queue_view = None
                if params.get("queue") == "1" and (visible("Files") or visible("Log")):
                    try:
                        queue_view = public_files.console_queue(con, DATA, params, can_filter=visible("Files"))
                    except (ValueError, OverflowError) as error:
                        return self.reply({"error": str(error)}, code=400)
                con.row_factory = sqlite3.Row
                flows = [dict(r) for r in con.execute("SELECT f.*, (SELECT count(*) FROM revisions r WHERE r.flow=f.id) AS version FROM flows f ORDER BY f.id")]
                for flow in flows:
                    flow["steps"] = json.loads(flow["steps"])
                in_use=flow_lifecycle.used_ids(con,flows)
                for flow in flows:
                    document = agent_flow_plans.native_document(flow["steps"])
                    if (agent_flow_plans.possible(document) and not graph.is_native_draft(flow["steps"])
                            and agent_flow_plans.references(document)):
                        try:
                            graph.snapshot(con, flow["id"], allow_disabled=True)
                        except ValueError as error:
                            flow["compatibilityError"] = str(error)
                for flow in flows:
                    flow["in_use"]=flow["id"] in in_use
                overview = None
                if params.get("dashboard") == "1":
                    overview = dashboard.snapshot(con, DATA, time.time(), files=visible("Files") or visible("Log"),
                                                  libraries=visible("Libraries"), reports=visible("Reports"),
                                                  agents=visible("Agents"), server=self.actor[1] == "admin")
                    con.row_factory = sqlite3.Row
                # The console asks for the rows of its current queue view; without that, every job is sent.
                in_view, wanted = "", ()
                if params.get("jobs") == "view":
                    wanted = tuple(row["id"] for row in queue_view["rows"]) if queue_view else ()
                    if overview:
                        wanted = tuple(dict.fromkeys((*wanted, *dashboard.job_ids(overview))))
                    if len(wanted) > 10000:  # Databases cap the parameters of one statement.
                        wanted = ()
                    else:
                        in_view = f"AND j.id IN ({','.join('?' * len(wanted)) or 'NULL'})"
                jobs = [dict(row) for row in con.execute(f"""
                    SELECT j.id,j.name,j.flow,j.status,j.stage,
                        COALESCE(c.forced,0) AS forced, COALESCE(c.queue_order,0) AS queue_order,
                        COALESCE(c.priority,0)+COALESCE(l.library_priority,0) AS queue_priority,
                        (SELECT name FROM file_display_names WHERE job=j.id) AS display_name,
                        CASE WHEN j.status='Queued' THEN
                            (SELECT ready FROM reprocess_queue WHERE job=j.id AND ready>?) END AS hold_until,
                        EXISTS(SELECT 1 FROM file_thumbnails WHERE job=j.id) AS thumbnail,
                        (EXISTS(SELECT 1 FROM manual_upload_names WHERE job=j.id) OR
                         EXISTS(SELECT 1 FROM job_sources s LEFT JOIN job_provenance p ON p.job=s.job
                            WHERE s.job=j.id AND COALESCE(json_extract(p.facts,'$.input_type'),'file')<>'folder'
                              AND (json_extract(p.facts,'$.signature') IS NOT NULL OR
                                   EXISTS(SELECT 1 FROM library_files lf
                                          WHERE lf.job_id=j.id AND lf.signature IS NOT NULL)))) AS can_delete_file,
                        EXISTS(SELECT 1 FROM native_job_logs log WHERE log.job=j.id AND log.kind='server') AS has_server_log,
                        j.status='Complete' AND EXISTS(
                            SELECT 1 FROM report_jobs WHERE job=j.id AND output_bytes IS NOT NULL) AS has_output
                    FROM jobs j
                    LEFT JOIN job_controls c ON c.job=j.id
                    LEFT JOIN library_queue q ON q.job_id=j.id
                    LEFT JOIN libraries l ON l.id=q.library_id
                    WHERE NOT EXISTS(SELECT 1 FROM replaced_library_jobs replaced WHERE replaced.job=j.id)
                    {in_view} ORDER BY j.rowid DESC
                """, (time.time(), *wanted))]
                for job in jobs:
                    if job["status"] == "Running":
                        percent, info, overall = reporting.step_details(job["id"], job["status"], job["stage"])
                        job["step_percent"] = percent
                        if visible("Files") and info:
                            job["step_info"] = info
                        if overall is not None:
                            job["overall_percent"] = overall
                queue_flows = None
                if permissions is not None and (visible("Files") or visible("Libraries")) and not visible("Flows"):
                    queue_flows = [dict(id=flow["id"], name=flow["name"],
                        fileDrop=isinstance(flow["steps"],dict) and flow["steps"].get("blueprint",{}).get("kind") == "drop",
                        manual=manual_file_flow(flow["steps"]),
                        url=bool(
                        isinstance(flow["steps"], dict) and any(part.get("element") == "web.input_url"
                            for part in (flow["steps"].get("blueprint") or {}).get("steps", []))))
                        for flow in flows if not flow.get("compatibilityError")
                        and not graph.is_native_draft(flow["steps"])]
                library_formulas = [dict(uid=f["uid"], name=f["name"], serverReady=f["serverReady"])
                                    for f in formula_catalog.snapshot(con)] if visible("Libraries") and not visible("Flows") else None
                task_libraries = [dict(id=key, name=name, library_uid=uid) for key,name,uid in
                                  con.execute("SELECT id,name,json_extract(options,'$.library_uid') FROM libraries ORDER BY name")] if (
                                      visible("Tasks") and not visible("Libraries")) else None
                task_scripts_choices = [dict(uid=s["uid"], name=s["name"], type=s["type"])
                                        for s in task_scripts.scripts(con, 1)] if (
                                            permissions is not None and visible("Tasks") and not manages("Scripts")) else None
                if permissions is not None and not visible("Files"):
                    jobs = [dict(job, thumbnail=False, has_output=False, can_delete_file=False)
                            for job in jobs] if visible("Log") else []
                failure_documents = flow_packages.failure_catalog(con) if visible("Flows") or visible("Libraries") else {}
                library_failure_flows = []
                if visible("Libraries") and failure_documents:
                    linked = dict(con.execute("SELECT uid, flow FROM flow_type_links"))
                    library_failure_flows = [dict(id=linked.get(doc["id"], "failure:"+doc["id"]), name=doc["name"])
                                             for doc in failure_documents.values()]
                return self.reply(dict(
                    user=self.actor[0], role=role if permissions is None else "custom", permissions=permissions,
                    localAccount=bool(getattr(self, "forms_session", None)), oidcAccount=bool(self.oidc_identity),
                    secured=oidc_login.enabled(con) or bool(con.execute("SELECT 1 FROM users LIMIT 1").fetchone()),
                    player=player.visible(con, self.actor), ops=OPS if visible("Flows") else [], flows=flows if visible("Flows") else [], queueFlows=queue_flows,
                    manualAgents=public_agents.queue_targets(con) if visible("Files") and role != "viewer" else [],
                    queueView=queue_view, dashboard=overview,
                    failureTargets=[dict(uid=doc["id"], name=doc["name"])
                                    for doc in failure_documents.values()] if visible("Flows") else [],
                    libraryFailureFlows=library_failure_flows,
                    libraryFormulas=library_formulas, taskLibraries=task_libraries, taskScriptChoices=task_scripts_choices,
                    taskAddressChoices=event_hooks.names(con) if visible("Tasks") else [],
                    eventAddresses=event_hooks.snapshot(con) if manages("Webhooks") else None,
                    formulas=formula_catalog.snapshot(con) if visible("Flows") else [],
                    deletedFlows=flow_lifecycle.deleted(con) if role != "viewer" and visible("Flows") else [],
                    jobs=jobs, libraries=libraries.snapshot(con) if visible("Libraries") else [],
                    draftboardOutputFolders=draftboard_output.folders(con) if permissions is None and role != "viewer" and draftboard.enabled(con) else [],
                    webhooks=webhooks.snapshot(con, include_admin=manages("Webhooks")) if visible("Webhooks") else None,
                    failures=failure_flows.snapshot(con, include_admin=manages("Flows"), documents=failure_documents)
                             if visible("Flows") else None,
                    repository=[item for item in repository.snapshot(con) if visible(
                        "Resources" if item["kind"] == "resource" else "Flows")],
                    tasks=tasks.snapshot(con, include_script_logs=manages("Scripts")) if visible("Tasks")
                        else dict(definitions=[], runs=[], triggers=[], actions=[]),
                    taskScripts=task_scripts.scripts(con) if manages("Scripts") else [],
                    drop=drop.admin_snapshot(con, role=="admin", self.filedrop_server) if permissions is None else None,
                    # The whole history is large: sent only when the Reports page asks for it.
                    reports=(reporting.snapshot(con) if visible("Reports") else []) if params.get("reports") == "1" else None,
                    watchedStorage=public_statistics.storage(con) if visible("Reports") else [],
                    reportSchedules=report_schedules.snapshot(con) if manages("Reports") else [],
                    nodes=[dict(r) for r in con.execute("SELECT name,seen,uid FROM nodes ORDER BY name")]
                        if visible("Agents") or visible("Reports") else [],
                    settings=dict(con.execute("""SELECT CASE WHEN paused<>0 OR COALESCE(paused_until>?,false)
                                THEN 1 ELSE 0 END AS paused, runners,scan_when_paused AS "scanWhenPaused"
                                FROM settings""", (time.time(),)).fetchone())))
            if self.path.startswith("/thumbnail/"):
                key = self.path.removeprefix("/thumbnail/")
                if libraries.is_replaced(con, key):
                    return self.send_error(404)
                row = con.execute("SELECT image FROM file_thumbnails WHERE job=?", (key,)).fetchone()
                if not row:
                    return self.send_error(404)
                self.send_response(200)
                self.send_header("Content-Type", "image/webp")
                self.send_header("Content-Length", str(len(row[0])))
                self.end_headers()
                self.wfile.write(row[0])
                return
            if self.path.startswith("/job-status/"):
                details = job_records.details(con, DATA, self.path.removeprefix("/job-status/"))
                return self.reply(details) if details else self.send_error(404)
            if path.startswith(("/output-extras/", "/output-extra/")):
                key = path.rsplit("/", 1)[-1]
                if libraries.is_replaced(con, key):
                    return self.send_error(404)
                if not con.execute("SELECT 1 FROM jobs WHERE id=? AND status='Complete'", (key,)).fetchone():
                    return self.send_error(404)
                query = self.path.partition("?")[2] if path.startswith("/output-extra/") else None
                return draftboard_extras.respond(self, DATA / key, query)
            if self.path.startswith("/output/"):
                key = self.path[8:]
                if libraries.is_replaced(con, key):
                    return self.send_error(404)
                row = con.execute("SELECT result FROM jobs WHERE id=? AND status='Complete'", (key,)).fetchone()
                if row and (DATA / key / "output").is_file():
                    with (DATA / key / "output").open("rb") as f:
                        try:
                            self.send_response(200)
                            self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(row[0], safe=""))
                            self.send_header("Content-Type", "application/octet-stream")
                            self.end_headers()
                            shutil.copyfileobj(f, self.wfile)
                        except (BrokenPipeError, ConnectionResetError):
                            return
                    return
                if row and row[0] and libraries.manual_file_source(con, key):
                    public_files.prepare_queries(con, DATA)
                    record = public_files.file_row(con, key)
                    if record and record["reported_missing_path"]:
                        return public_files.download(self, con, record, DATA, False)
        self.send_error(404)

    def service_log_response(self, path):
        store = service_logs.for_data(DATA)
        headers = {"Cache-Control": "no-store"}
        if path == "/server-logs":
            return self.reply(store.catalog(), headers=headers)
        key, separator, suffix = path.removeprefix("/server-logs/").partition("/")
        try:
            if not separator:
                query = parse_qs(self.path.partition("?")[2], max_num_fields=8)
                return self.reply(store.search(key, query), headers=headers)
            if suffix == "download":
                with store.entries(key) as (rows, _):
                    text = "".join(service_logs.formatted(row) + "\n" for row in rows)
                headers["Content-Disposition"] = f'attachment; filename="{Path(key).with_suffix(".log").name}"'
                return self.reply(text.encode(), "text/plain; charset=utf-8", headers=headers)
        except ValueError:
            return self.send_error(400, "Invalid log filter")
        except OSError:
            return self.send_error(404)
        return self.send_error(404)

    def record_manual_job(self, con, key, action):
        public_files.log_action(con, self.client_address[0], key, action,
                                actor=self.actor[0], actor_type="user")

    def upload(self, *, manual=False):
        import dvd_nfo

        length = int(self.headers["Content-Length"])
        name = Path(unquote(self.headers["X-Filename"])).name
        if length < 0 or not name or any(ord(c) < 32 for c in name):
            raise ValueError("Invalid upload")
        if manual:
            name = job_lifecycle.manual_upload_name(name)
        with closing(db()) as con, con:
            formula = self.headers.get("X-Formula")
            audio_disc = self.headers.get("X-Draftboard-Audio")
            video = self.headers.get("X-Draftboard-Video")
            target = self.headers.get("X-Draftboard-Output")
            nfo_size = self.headers.get("X-Draftboard-Nfo-Length")
            inline = audio_disc is not None or video is not None
            if manual and (inline or formula is not None or target is not None or not self.headers.get("X-Flow")):
                raise ValueError("Select a saved blueprint")
            if (audio_disc is not None and video is not None) or (
                    inline and (formula is not None or self.headers.get("X-Flow") is not None)):
                raise ValueError("Choose one processing mode.")
            if target is not None and not (formula or inline):
                raise ValueError("Choose a server formula for server-side delivery.")
            document = None
            variables = None
            manual_agent = public_files.manual_target(con, self.headers.get("X-Manual-Agent")) if manual else None
            if manual and (variable_size := self.headers.get("X-Flow-Variables-Length")) is not None:
                if not variable_size.isascii() or not variable_size.isdecimal() or len(variable_size) > 8:
                    raise ValueError("Invalid custom variables length")
                size = int(variable_size)
                if not 0 < size <= min(length, 45_000_000):
                    raise ValueError("Invalid custom variables length")
                encoded = self.rfile.read(size)
                if len(encoded) != size:
                    raise ValueError("Incomplete custom variables")
                variables = job_lifecycle.encode_variables(job_lifecycle.console_variables(json.loads(encoded)))
                length -= size
            if nfo_size is not None:
                if video is None or target is None or not nfo_size.isascii() or not nfo_size.isdecimal() or len(nfo_size) > 7:
                    raise ValueError("A DVD NFO requires a video and its server output folder.")
                size = int(nfo_size)
                if not 0 < size <= dvd_nfo.MAX_DOCUMENT_BYTES or size >= length:
                    raise ValueError("Invalid DVD NFO length.")
                document = self.rfile.read(size)
                if len(document) != size:
                    raise ValueError("Incomplete DVD NFO.")
                dvd_nfo.validate_document(document)
                length -= size
            if audio_disc is not None:
                flow = server_formulas.draftboard_snapshot("Audio",unquote(audio_disc,errors="strict"),disc_audio=True)
            elif video is not None:
                flow = server_formulas.draftboard_snapshot("Video",unquote(video,errors="strict"))
            elif formula:
                flow = server_formulas.snapshot(con,formula)
            else:
                flow = graph.snapshot(con, int(self.headers.get("X-Flow","0")))
            if not flow:
                raise ValueError("Unknown blueprint")
            if manual and not manual_file_flow(json.loads(flow[1])):
                raise ValueError("Select an enabled blueprint")
            key = uuid.uuid4().hex
            folder = DATA / key
            folder.mkdir()
            try:
                if document is not None:
                    (folder / dvd_nfo.JOB_FILENAME).write_bytes(document)
                with (folder / "input").open("wb") as output:
                    while length:
                        chunk = self.rfile.read(min(length, 1024 * 1024))
                        if not chunk:
                            raise ValueError("Incomplete upload")
                        output.write(chunk)
                        length -= len(chunk)
                selection = None
                if target is not None:
                    con.execute("BEGIN IMMEDIATE")
                    if not draftboard.enabled(con):
                        raise ValueError("Draftboard is disabled.")
                    selection = draftboard_output.choose(con,unquote(target))
                    flow = (flow[0],draftboard_output.planned(flow[1], dvd_nfo=document is not None))
                if manual:
                    con.execute("BEGIN IMMEDIATE")
                    if manual_agent:
                        agents.require_registered(con, manual_agent)
                    name = job_lifecycle.reserve_manual_upload_name(con, key, folder, name)
                con.execute("INSERT INTO jobs VALUES(?,?,?,?,?,?,?)", (key,name,*flow,"Queued","",""))
                if variables is not None:
                    con.execute("INSERT INTO job_run_variables VALUES(?,?)", (key, variables))
                if selection:
                    draftboard_output.assign(con,key,selection)
                if manual:
                    job_lifecycle.assign_manual_agent(con, key, manual_agent)
                    self.record_manual_job(con, key, "manually-add")
                else:
                    con.execute('INSERT INTO audit("user",action) VALUES(?,?)',(self.actor[0],"/upload"))
                con.commit()
            except Exception:
                shutil.rmtree(folder)
                raise
        wake.set()
        self.reply({"id": key}, code=201)

    def backup_details(self, con):
        return {**server_backups.details(con, DATA), "copies": backup_copies.details(con), "restore": server_restore.state(DATA)}

    def restore_backup(self, **archive):
        with closing(db()) as con:
            try:
                result = server_restore.stage(con, DATA, self.actor, self.client_address[0], **archive)
            except server_backups.Busy as error:
                return self.reply({"error": str(error)}, code=409)
        try:
            return self.reply(result, code=202, headers=server_backups.NO_STORE)
        finally:
            maintenance.restart_ready.set()

    def do_POST(self):
        if not self.allowed():
            return self.send_error(403)
        try:
            if webhooks.handles(self.path):
                return webhooks.handle(self,db,workflow_variables=public_api.workflow_variables,data=DATA,wake=wake)
            if self.path.startswith("/draftboard/"):
                with closing(db()) as con:
                    return draftboard.serve(self,con,db,DATA,wake)
            if (self.path.startswith("/api/drop-users/") and self.headers.get("Authorization") is not None
                    and not any(header in self.headers for header in ("X-Signature", "X-Timestamp", "X-Nonce"))):
                with closing(db()) as con, con:
                    return drop_accounts.token_api(self,con)
            if shared_links.handles(self.path):
                with closing(db()) as con:
                    return shared_links.serve(self, con, DATA)
            if self.path == mcp_server.PATH:
                with closing(db()) as con:
                    return mcp_server.serve(self, con, data=DATA, wake=wake, db=db)
            if self.path.startswith("/api/"):
                with closing(db()) as con:
                    return public_api.serve(self,con,data=DATA,wake=wake,refresh_runners=refresh_runners,
                                            sync_mods=sync_startup_mods,db=db)
            if self.path.startswith("/node/"):
                with closing(db()) as con, con:
                    return remote.handle(self, con, DATA, CLAIM)
            if self.path == "/blueprints" or self.path.startswith("/blueprints/"):
                return self.blueprint_write()
            with closing(db()) as con, con:
                if self.path == forms_recovery.RESET:
                    return forms_recovery.receive_request(self, con)
                if self.path == desk_claim.PATH:
                    return desk_claim.redeem(self, con)
                if self.path == "/login":
                    return auth.login_with_audit(self,con)
                if self.path == "/logout":
                    return auth.logout(self,con)
                if not auth.authorize(self, con, write=self.path != "/definition-export/selection"):
                    return
            if (self.path in ("/upload", "/manual-job-upload")
                    and self.headers.get("Content-Type") == "application/octet-stream"):
                return self.upload(manual=self.path == "/manual-job-upload")
            if self.path == "/backups/import":
                if self.headers.get("Content-Type") not in ("application/zip", "application/octet-stream"):
                    return self.send_error(415)
                self.connection.settimeout(60)
                provided = self.headers.get("X-Noctiflux-Restore")
                options = json.loads(unquote(provided, errors="strict")) if provided is not None else None
                return self.restore_backup(stream=self.rfile, size=int(self.headers.get("Content-Length", "0")),
                                           options=options)
            if self.path == "/workshop-upload":
                if self.actor[1]!="admin":
                    return self.send_error(403)
                if self.headers.get("Content-Type")!="application/octet-stream":
                    return self.send_error(415)
                with closing(db()) as con:
                    config = workshop_settings.resolved(con)
                size = int(self.headers.get("Content-Length","0"))
                name = unquote(self.headers.get("X-Filename",""))
                return self.reply(compute.upload_manual(config,self.rfile,size,name,self.actor[0]),code=201)
            if self.headers.get("Content-Type") != "application/json":
                return self.send_error(415)
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 45_000_000:
                return self.send_error(413)
            obj = json.loads(self.rfile.read(length))
            if not isinstance(obj,dict):
                raise ValueError("Expected a JSON object")
            if self.path == "/definition-export/selection":
                with closing(db()) as con, con:
                    con.execute("BEGIN")
                    return flow_packages.export_selection(self, con, obj.get("ids"))
            if self.path == "/manual-jobs":
                flow_id = obj.get("flow")
                if type(flow_id) is not int:
                    raise ValueError("Select a saved blueprint")
                try:
                    with closing(db()) as con:
                        plan = graph.snapshot(con, flow_id)
                        if not plan or not manual_file_flow(json.loads(plan[1])):
                            raise ValueError("Select an enabled blueprint")
                        inputs = job_lifecycle.console_variables(obj.get("variables"))
                        target = public_files.manual_target(con, obj.get("agent"))
                        count = job_lifecycle.add_manual(con, DATA, obj.get("files"), plan, target,
                                                         inputs, self.record_manual_job)
                except OSError as error:
                    return self.reply({"error": str(error)}, code=400)
                wake.set()
                return self.reply({"count": count}, code=201)
            if self.path == "/job-action" and obj.get("action") in ("mark-processed", "move-to-top", "toggle-force"):
                action = obj["action"]
                keys = public_files.identifiers(obj)
                if not keys:
                    raise ValueError("Select at least one file")
                ip = self.client_address[0]
                actor = {"actor": self.actor[0], "actor_type": "user"}
                with closing(db()) as con:
                    if action == "mark-processed":
                        public_files.set_status(con, ip, keys, 1, stage="Marked as processed", **actor)
                    else:
                        public_files.perform_action(con, ip, action, obj, **actor)
                wake.set()
                return self.reply({"ok": True})
            if self.path == "/job-action" and obj.get("action") in ("remove-records", "delete-files"):
                keys = public_files.identifiers(obj)
                if not keys:
                    raise ValueError("Select at least one file")
                disk = obj["action"] == "delete-files"
                def record(connection, key):
                    public_files.log_action(connection, self.client_address[0], key, "delete-files" if disk else "delete",
                                            event=False, actor=self.actor[0], actor_type="user")
                with closing(db()) as con:
                    issue = job_lifecycle.delete(con, DATA, keys, disk, record)
                wake.set()
                return self.reply({"error": issue} if issue else {"ok": True}, code=409 if issue else 200)
            if self.path.startswith("/console-plugin-settings/"):
                if not console_permissions.allows(self.actor[1], "Plugins"):
                    return self.send_error(403)
                filename = unquote(self.path.removeprefix("/console-plugin-settings/"))
                with closing(db()) as con, con:
                    con.execute("BEGIN IMMEDIATE")
                    name = plugin_settings.save(con, filename, obj)
                    audit_log.observed(con, "Plugin", audit_log.named_key(filename.casefold()),
                                       "Settings saved", name, *self.actor, self.client_address[0])
                if obj.get("test") is True:
                    return self.reply({"saved": True, "test": notification_delivery.trial(db, name)}, headers={"Cache-Control": "no-store"})
                return self.reply({"saved": True}, headers={"Cache-Control": "no-store"})
            if self.path == "/logging-settings":
                if self.actor[1] != "admin":
                    return self.send_error(403)
                with closing(db()) as con, con:
                    obj = service_logs.save(con, obj)
                    audit_log.observed(con, "System", "logging-settings", "Saved", "Logging configuration",
                                       *self.actor, self.client_address[0])
                if service_logs.active is not None:
                    service_logs.active.configure(obj)
                job_events.retention_changed.set()
                return self.reply(obj, headers={"Cache-Control": "no-store"})
            if self.path in ("/console-catalog/variable", "/console-catalog/tag"):
                if not console_permissions.allows(self.actor[1], "Variables" if self.path.endswith("variable") else "Tags"):
                    return self.send_error(403)
                kind = self.path.rsplit("/", 1)[1]
                try:
                    with closing(db()) as con, con:
                        con.execute("BEGIN IMMEDIATE")
                        if obj.get("action") == "delete":
                            public_api.delete_objects(con, kind, [obj.get("uid")])
                            action = "Removed"
                        else:
                            obj = public_api.save_object(con, kind, obj)
                            action = "Saved"
                        audit_log.observed(con, kind.title(), obj["uid"], action, kind.title(),
                                           *self.actor, self.client_address[0])
                except (public_api.ObjectNameInUse, sqlite3.IntegrityError):
                    return self.reply({"error": "That name is already in use"}, code=409)
                return self.reply({"ok": True}, headers={"Cache-Control":"no-store"})
            custom_role = console_permissions.mask(self.actor[1]) is not None
            if custom_role and self.path == "/repository":
                area = "Resources" if obj.get("action") == "publish" and obj.get("kind") == "resource" else "Flows"
                if not console_permissions.allows(self.actor[1], area):
                    return self.send_error(403)
            if custom_role and self.path == "/settings":
                if set(obj) != {"paused"} or type(obj["paused"]) is not bool:
                    return self.send_error(403)
                with closing(db()) as con, con:
                    queue_controls.set_paused(con, obj["paused"])
                    audit_log.observed(con, "System", "processing-pause", "Updated", "Processing paused",
                                       *self.actor, self.client_address[0])
                wake.set()
                return self.reply({"ok": True})
            if self.path == "/two-step":
                if not getattr(self, "forms_session", None):
                    return self.send_error(403)
                with closing(db()) as con, con:
                    con.execute("BEGIN IMMEDIATE")
                    answer = two_step.act(con, self, obj, lambda password: auth.confirm_password(
                        con, self.actor[0], self.forms_session, password))
                return self.reply(answer, headers={"Cache-Control": "no-store"})
            if self.path == "/local-accounts":
                if self.actor[1] != "admin":
                    return self.send_error(403)
                with closing(db()) as con, con:
                    con.execute("BEGIN IMMEDIATE")
                    if not auth.authorize(self, con, write=True):
                        return
                    if self.actor[1] != "admin":
                        return self.send_error(403)
                    result = local_accounts.mutate(con, obj, self.actor, self.client_address[0])
                    result["signInRequired"] = auth.principal(con, self) is None
                    if not result["signInRequired"]:
                        result["accounts"] = local_accounts.list_accounts(con)
                return self.reply(result, headers={"Cache-Control":"no-store"})
            if self.path == "/settings-file":
                if self.actor[1] != "admin":
                    return self.send_error(403)
                if settings_file.location() is None:
                    raise ValueError("Set NOCTIFLUX_SETTINGS_FILE to the path of the file first")
                done = settings_file.apply(db, DATA, wake)
                with closing(db()) as con, con:
                    audit_log.observed(con, "System", "settings-file", "Saved", "Settings file", *self.actor, self.client_address[0])
                    return self.reply({**settings_file.details(con), "done": len(done)}, headers={"Cache-Control":"no-store"})
            if self.path == "/directory-settings":
                if self.actor[1] != "admin":
                    return self.send_error(403)
                with closing(db()) as con:
                    answer = directory_sign_in.save(con, obj)
                    if not obj.get("only_try"):
                        with con:
                            audit_log.observed(con, "Authentication", "directory-settings", "Saved", "LDAP directory", *self.actor, self.client_address[0])
                    return self.reply({**directory_sign_in.details(con), **answer}, headers={"Cache-Control":"no-store"})
            if self.path == "/oidc-settings":
                if self.actor[1] != "admin":
                    return self.send_error(403)
                with closing(db()) as con, con:
                    if oidc_login.save_settings(con, obj):
                        audit_log.observed(con, "Authentication", "oidc-settings", "Saved", "OpenID Connect",
                                           *self.actor, self.client_address[0])
                    settings = oidc_login.admin_settings(con)
                return self.reply(settings, headers={"Cache-Control":"no-store"})
            if self.path == "/file-server-settings":
                if self.actor[1] != "admin":
                    return self.send_error(403)
                with closing(db()) as con:
                    updated = file_server_settings.save(con, DATA, obj, self.actor, self.client_address[0])
                wake.set()
                return self.reply(updated)
            if self.path == "/backups":
                if self.actor[1] != "admin":
                    return self.send_error(403)
                action = obj.get("action")
                if action == "restore":
                    return self.restore_backup(key=obj.get("id"), options=obj.get("options"))
                with closing(db()) as con:
                    if action == "settings":
                        copies = backup_copies.prepare(con, obj["copyFolder"], DATA) if "copyFolder" in obj else None
                        with con:
                            server_backups.configure(con, obj)
                            if "copyFolder" in obj:
                                backup_copies.save(con, copies)
                            audit_log.observed(con, "System", "backup-policy", "Saved", "Backup policy",
                                               *self.actor, self.client_address[0])
                        server_backups.changed.set()
                        backup_copies.changed.set()
                    elif action == "create":
                        try:
                            record = server_backups.run(con, DATA, manual=True)
                        except server_backups.Busy as error:
                            return self.reply({"error": str(error)}, code=409)
                        with con:
                            audit_log.observed(con, "System", record["id"], "Created", "Server backup",
                                               *self.actor, self.client_address[0])
                        backup_copies.changed.set()
                    elif action == "delete":
                        server_backups.erase(DATA, obj.get("id"))
                        with con:
                            audit_log.observed(con, "System", obj["id"], "Deleted", "Server backup",
                                               *self.actor, self.client_address[0])
                    else:
                        raise ValueError("Unknown backup action")
                    return self.reply(self.backup_details(con), headers=server_backups.NO_STORE)
            if self.path == "/storage":
                if self.actor[1] != "admin":
                    return self.send_error(403)
                with closing(db()) as con:
                    storage.act(con, DATA, obj, self.actor, self.client_address[0])
                    return self.reply(storage.details(con), headers=server_backups.NO_STORE)
            if self.path == "/feeds":
                if self.actor[1] != "admin":
                    return self.send_error(403)
                with closing(db()) as con:
                    feeds.act(con, DATA, obj, self.actor, self.client_address[0])
                    return self.reply(feeds.details(con), headers=server_backups.NO_STORE)
            if self.path == "/requests":
                with closing(db()) as con:
                    try:
                        answer = media_requests.act(con, DATA, obj, self.actor, self.client_address[0])
                    except PermissionError:
                        return self.send_error(403)
                    return self.reply(answer["answer"] if "answer" in answer else {**media_requests.details(con, self.actor), **answer},
                                      headers=server_backups.NO_STORE)
            if self.path == "/torrents":
                if self.actor[1] != "admin":
                    return self.send_error(403)
                with closing(db()) as con:
                    torrents.act(con, DATA, obj, self.actor, self.client_address[0])
                    return self.reply(torrents.details(con), headers=server_backups.NO_STORE)
            if self.path == "/monitoring":
                if self.actor[1] != "admin":
                    return self.send_error(403)
                with closing(db()) as con:
                    answer = monitoring.act(con, obj, self.actor, self.client_address[0])
                    return self.reply({**monitoring.details(con), **answer}, headers=server_backups.NO_STORE)
            if self.path == "/duplicates":
                if self.actor[1] != "admin":
                    return self.send_error(403)
                with closing(db()) as con:
                    answer = duplicates.act(con, db, obj, self.actor, self.client_address[0])
                    return self.reply({**duplicates.details(con), **answer}, headers=server_backups.NO_STORE)
            if self.path == "/discs":
                if self.actor[1] != "admin":
                    return self.send_error(403)
                with closing(db()) as con:
                    disc_drives.act(con, db, DATA, obj, self.actor, self.client_address[0])
                    return self.reply(disc_drives.details(con), headers=server_backups.NO_STORE)
            if self.path == "/watched":
                if self.actor[1] != "admin":
                    return self.send_error(403)
                with closing(db()) as con:
                    answer = watched.act(con, db, obj, self.actor, self.client_address[0])
                    return self.reply({**watched.details(con), **answer}, headers=server_backups.NO_STORE)
            if self.path == "/shared-collections":
                if self.actor[1] != "admin":
                    return self.send_error(403)
                with closing(db()) as con:
                    return self.reply(shared_collections.act(con, obj, self.actor, self.client_address[0]), headers=server_backups.NO_STORE)
            if self.path == "/shared-links":
                if self.actor[1] != "admin":
                    return self.send_error(403)
                with closing(db()) as con:
                    return self.reply(shared_links.act(con, obj, self.actor, self.client_address[0]), headers=server_backups.NO_STORE)
            if self.path == "/player":
                with closing(db()) as con:
                    try:
                        return self.reply(player.act(con, DATA, obj, self.actor, self.client_address[0]), headers=server_backups.NO_STORE)
                    except PermissionError:
                        return self.send_error(403)
            if self.path == "/explore":
                if self.actor[1] != "admin":
                    return self.send_error(403)
                with closing(db()) as con:
                    return self.reply(explore.act(con, DATA, wake, obj, self.actor, self.client_address[0]), headers=server_backups.NO_STORE)
            if self.path == "/safeguards":
                if self.actor[1] != "admin":
                    return self.send_error(403)
                with closing(db()) as con:
                    try:
                        answer = safeguards.act(con, DATA, obj, self.actor, self.client_address[0])
                    except OSError as error:
                        return self.reply({"error": f"The files could not be changed: {error}"}, code=409)
                    wake.set()
                    return self.reply({**safeguards.details(con, DATA), **answer}, headers=server_backups.NO_STORE)
            if self.path == "/agent-settings":
                if not console_permissions.allows(self.actor[1], "Agents"):
                    return self.send_error(403)
                with closing(db()) as con,con:
                    con.execute("BEGIN IMMEDIATE")
                    item = public_agents.save_profile(con,{k.casefold():v for k,v in obj.items()},
                                                      actor=self.actor,ip=self.client_address[0])
                if item["uid"]==agents.local_uid():
                    refresh_runners()
                wake.set()
                return self.reply(item)
            if self.path == "/agent-resources":
                if not console_permissions.allows(self.actor[1], "Agents"):
                    return self.send_error(403)
                enabled = obj.get("enabled")
                with closing(db()) as con, con:
                    con.execute("BEGIN IMMEDIATE")
                    changed = enabled != agent_resources.enabled(con)
                    agent_resources.save(con, enabled)
                if changed:
                    agent_resources.clear(DATA)
                    wake.set()
                return self.reply({"enabled": enabled}, headers={"Cache-Control": "no-store"})
            if self.path == "/system-scripts":
                if not console_permissions.allows(self.actor[1], "Scripts"):
                    return self.send_error(403)
                with closing(db()) as con:
                    if obj.get("action")=="import":
                        model = script_documents.imported(obj.get("filename"),obj.get("code"),
                                                          script_documents.script_type(obj.get("type",0)))
                        return self.reply(task_scripts.save(con,model,actor=self.actor,
                                                            address=self.client_address[0],unique=True,
                                                            audit_parameters={"route":self.path,"operation":"import"}),code=201)
                    if obj.get("remove") is True:
                        task_scripts.delete(con,[str(uuid.UUID(str(obj.get("uid"))))],
                                            self.actor,self.client_address[0],
                                            audit_parameters={"route":self.path,"operation":"delete"})
                        return self.reply({})
                    return self.reply(task_scripts.save(con,obj,actor=self.actor,
                                                        address=self.client_address[0],
                                                        audit_parameters={"route":self.path,"operation":"save"}),code=201)
            if self.path == "/workshop-settings":
                action = obj.get("action")
                with closing(db()) as con:
                    if not (action or obj.get("test") or obj.get("tasks") or obj.get("cancel")):
                        return self.reply(workshop_settings.save(con,obj,self.actor,self.client_address[0]))
                    config = workshop_settings.resolved(con)
                if action == "settings":
                    return self.reply(compute.task_settings(config),headers={"Cache-Control":"no-store"})
                if action == "save-task-settings":
                    return self.reply(compute.task_settings(config,{"kind":obj.get("kind"),"values":obj.get("values")}))
                if action == "queue-view":
                    return self.reply(compute.queue_view(config,obj),headers={"Cache-Control":"no-store"})
                if action == "dashboard":
                    return self.reply(compute.dashboard(config,obj),headers={"Cache-Control":"no-store"})
                if action == "service-options":
                    return self.reply(compute.service_options(config),headers={"Cache-Control":"no-store"})
                if action == "save-service-options":
                    values = obj.get("values")
                    if not isinstance(values,dict):
                        raise ValueError("Expected Workshop service settings")
                    return self.reply(compute.service_options(config,values),headers={"Cache-Control":"no-store"})
                if action == "upload-storage":
                    return self.reply(compute.upload_storage(config,cursor=obj.get("cursor")),
                                      headers={"Cache-Control":"no-store"})
                if action == "save-upload-storage":
                    return self.reply(compute.upload_storage(config,{"maxUploadStorageGb":obj.get("maxUploadStorageGb")}),
                                      headers={"Cache-Control":"no-store"})
                if action == "delete-upload":
                    if not isinstance(obj.get("id"),str):
                        raise ValueError("Choose a Workshop upload")
                    return self.reply(compute.delete_uploads(config,obj["id"]))
                if action == "delete-all-uploads":
                    return self.reply(compute.delete_uploads(config))
                if action == "preview-translation":
                    return self.reply(compute.translation_preview(config,obj.get("values")),headers={"Cache-Control":"no-store"})
                if action == "providers":
                    return self.reply(compute.providers(config),headers={"Cache-Control":"no-store"})
                if action == "save-provider":
                    return self.reply(compute.providers(config,obj.get("provider")),headers={"Cache-Control":"no-store"})
                if action == "models":
                    return self.reply(compute.speech_models(config),headers={"Cache-Control":"no-store"})
                if action in ("install-model","cancel-model"):
                    change = {"action":"install" if action=="install-model" else "cancel","model":obj.get("model")}
                    return self.reply(compute.speech_models(config,change),headers={"Cache-Control":"no-store"})
                if action == "submit":
                    return self.reply(compute.submit_manual(config,obj.get("kind"),obj.get("inputs"),
                                                            obj.get("name"),self.actor[0]),code=201)
                if action == "task-log":
                    return self.reply(compute.task_log(config,obj.get("id")),headers={"Cache-Control":"no-store"})
                if action == "task-details":
                    return self.reply(compute.task_details(config,obj.get("id")),headers={"Cache-Control":"no-store"})
                if action in ("result","subtitle"):
                    result = compute.task_result(config,obj.get("id"),self.actor[0])
                    if action == "result":
                        return self.reply(result,headers={"Cache-Control":"no-store"})
                    content, name = compute.subtitle_download(result,obj.get("track",0))
                    return self.reply(content,kind="application/octet-stream",headers={
                        "Cache-Control":"no-store","Content-Disposition":f'attachment; filename="{name}"'})
                if obj.get("test") is True:
                    return self.reply(compute.health(config))
                if obj.get("tasks") is True:
                    return self.reply(compute.recent(config),headers={"Cache-Control":"no-store"})
                if isinstance(obj.get("cancel"),str):
                    return self.reply(compute.cancel(config,obj["cancel"]))
                raise ValueError("Unknown Workshop action")
            if self.path == "/server-database-settings":
                if self.actor[1] != "admin":
                    return self.send_error(403)
                if obj.get("action") == "test":
                    return self.reply(server_database.test_panel_connection(obj), headers={"Cache-Control": "no-store"})
                if obj.get("action") == "upgrade-backup":
                    environment = os.environ.get(server_database.SERVER_CONNECTION)
                    if server_database_switch.status(DATA, environment)["provider"] == "sqlite":
                        raise ValueError("The SQLite database is always backed up before a schema upgrade")
                    try:
                        server_database_switch.backup_preference(DATA, obj.get("skipBackupOnUpgrade"))
                    except server_backups.Busy as exc:
                        return self.reply({"error": str(exc)}, code=409, headers={"Cache-Control": "no-store"})
                    return self.reply(server_database_switch.status(DATA, environment), headers={"Cache-Control": "no-store"})
                if obj.get("action") == "switch":
                    with closing(db()) as con:
                        try:
                            result = server_database_switch.stage(con, DATA, obj, self.actor, self.client_address[0],
                                                                  environment=os.environ.get(server_database.SERVER_CONNECTION))
                        except server_backups.Busy as exc:
                            return self.reply({"error": str(exc)}, code=409, headers={"Cache-Control": "no-store"})
                        except (OSError, sqlite3.Error):
                            return self.reply({"error": "Could not save the database selection"}, code=500,
                                              headers={"Cache-Control": "no-store"})
                    try:
                        return self.reply(result, code=202, headers={"Cache-Control": "no-store"})
                    finally:
                        maintenance.restart_ready.set()
                raise ValueError("Unknown database settings action.")
            if self.path == "/system-maintenance":
                if self.actor[1] != "admin":
                    return self.send_error(403)
                with closing(db()) as con:
                    if obj.get("action") == "check":
                        return self.reply(maintenance.details(con, force=True), headers={"Cache-Control": "no-store"})
                    if obj.get("action") == "restart":
                        return maintenance.request_restart(self,con,self.actor)
                    if obj.get("action") == "install":
                        server_updates.request_install(con, obj.get("channel"))
                        return self.reply({}, code=202)
                    if obj.get("action") == "update-channel":
                        with maintenance.restart_lock:
                            if maintenance.draining.is_set():
                                return self.reply({"error": "The server is already waiting to restart"}, code=409)
                            with con:
                                con.execute("BEGIN IMMEDIATE")
                                maintenance.set_channel(con, obj.get("channel"))
                                audit_log.observed(con, "System", "update-channel", "Saved", "Server update channel",
                                                   *self.actor, self.client_address[0])
                        server_updates.policy_changed()
                        return self.reply(maintenance.details(con), headers={"Cache-Control": "no-store"})
                    if obj.get("action") == "server-updates":
                        with maintenance.restart_lock, con:
                            con.execute("BEGIN IMMEDIATE")
                            server_updates.configure(con, obj.get("enabled"))
                            audit_log.observed(con, "System", "server-updates", "Saved", "Server update policy",
                                               *self.actor, self.client_address[0])
                        server_updates.policy_changed()
                        return self.reply(server_updates.status(con), headers={"Cache-Control": "no-store"})
                    if obj.get("action") == "worker-updates":
                        with con:
                            worker_updates.configure(con, obj.get("enabled"))
                            audit_log.observed(con, "System", "worker-updates", "Saved", "Worker update policy",
                                               *self.actor, self.client_address[0])
                        return self.reply(worker_updates.status(con), headers={"Cache-Control": "no-store"})
                    raise ValueError("Unknown maintenance action")
            if self.path == "/report-mail":
                addresses = report_schedules.recipient_addresses({"recipient":obj.get("email")})
                with closing(db()) as con:
                    subject, body, charts, table = report_schedules.on_demand(con,obj)
                if body == report_schedules.NO_MATCHING_DATA:
                    return self.reply({"sent":False,"message":body})
                if native_email.send(addresses,subject,body,charts=charts,table=table,
                                     report_title=report_schedules.report_title(obj["report"])) != 1:
                    raise ValueError("Report email delivery failed")
                return self.reply({"sent":True})
            if self.path == "/draftboard-settings":
                with closing(db()) as con:
                    return self.reply(draftboard.configure(con,obj,self.actor,self.client_address[0],data=DATA))
            if self.path == "/docker-mods":
                actor, ip = self.actor, self.client_address[0]
                action = obj.get("action")
                result = {}
                with closing(db()) as con:
                    if action == "settings":
                        docker_mods.configure(con, obj.get("enabled"), actor, ip)
                    elif action == "save":
                        result = docker_mods.save(con, obj, actor, ip)
                    elif action == "import":
                        model = docker_mods.import_script(obj.get("filename"), obj.get("code"))
                        result = docker_mods.save(con, model, actor, ip)
                    elif action == "delete":
                        docker_mods.delete(con, docker_mod_api.uids(obj), actor, ip)
                    elif action == "move":
                        up = obj.get("up")
                        if type(up) is not bool:
                            raise ValueError("Choose a move direction")
                        docker_mods.move(con, docker_mod_api.uids(obj), up, actor, ip)
                    else:
                        raise ValueError("Unknown Docker Mod action")
                sync_startup_mods()
                return self.reply(result)
            if self.path == "/tasks" and obj.get("run") is True:
                key = obj.get("id")
                if type(key) is not int:
                    raise ValueError("Select a task")
                with closing(db()) as con:
                    outcome = tasks.run_now(con,key,data=DATA,db=db,
                        include_script_logs=console_permissions.allows(self.actor[1], "Scripts"))
                wake.set()
                return self.reply(outcome)
            if self.path == "/api-settings":
                if self.actor[1]!="admin": return self.send_error(403)
                with closing(db()) as con:
                    operation = "rotate" if obj.get("rotate") is True else "save"
                    audit_log.watch(con,self.path,self.actor,self.client_address[0],operation)
                    if obj == {"assistants": True}:
                        with con:
                            audit_log.observed(con, "System", "api-settings", "Viewed", "Tokens for AI assistants", *self.actor, self.client_address[0])
                        return self.reply({"assistants": mcp_server.tokens(con)}, headers={"Cache-Control": "no-store"})
                    result=public_api.configure(con,obj)
                return self.reply(result)
            if self.path == "/fenrus-settings":
                if self.actor[1] != "admin":
                    return self.send_error(403)
                with closing(db()) as con, con:
                    con.execute("BEGIN IMMEDIATE")
                    show = len(obj) == 1 and obj.get("showToken") is True
                    result = webhooks.fenrus_settings(con, show_token=True) if show else webhooks.configure_fenrus(con, obj)
                    audit_log.observed(con, "System", "fenrus-settings", "Viewed" if show else "Saved", "Fenrus dashboard",
                                       *self.actor, self.client_address[0])
                return self.reply(result, headers={"Cache-Control": "no-store"})
            if self.path == "/libraries" and obj.get("action") == "new-folder":
                created = library_setup.new_folder(DATA, obj.get("parent"), obj.get("name"))
                with closing(db()) as con, con:
                    audit_log.observed(con, "Library folder", created, "Created", "Library setup",
                                       *self.actor, self.client_address[0])
                return self.reply({"path": created}, code=201)
            queue_rescan = self.path == "/queue-rescan"
            if queue_rescan or self.path == "/libraries" and obj.get("action") in (
                    "duplicate", "migrate", "reset", "delete", "rescan-enabled"):
                if queue_rescan and obj:
                    raise ValueError("Queue rescan scans all enabled libraries")
                action = "rescan-enabled" if queue_rescan else obj["action"]
                with closing(db()) as con:
                    scans = None
                    with con:
                        audit_log.watch(con, "/libraries", self.actor, self.client_address[0],
                                        "rescan" if queue_rescan else action)
                        con.execute("BEGIN IMMEDIATE")
                        paused = queue_rescan and libraries.scanning_paused(con)
                        items = libraries.snapshot(con)
                        if action == "rescan-enabled":
                            scans = {item["library_uid"] for item in items if item["enabled"] and not paused}
                        else:
                            item = next((item for item in items if item["library_uid"] == obj.get("uid")), None)
                            if item is None:
                                raise ValueError("Library not found")
                            if action == "duplicate":
                                library_lifecycle.duplicate(con, items, item, obj.get("name"), obj.get("path"))
                            elif action == "migrate":
                                update = obj.get("updateOutputPath", False)
                                if type(update) is not bool:
                                    raise ValueError("Choose whether to update output paths")
                                library_lifecycle.migrate(con, DATA, item, obj.get("path"), update)
                            else:
                                def log(c, key):
                                    audit_log.observed(c, "Library file", key, "Removed", "Record",
                                                       actor=self.actor[0], role=self.actor[1], ip=self.client_address[0])
                                library_lifecycle.reset(con, [item], log, delete=action=="delete")
                                if action == "reset":
                                    scans = {item["library_uid"]}
                    library_lifecycle.finish(con, DATA, wake, action, scans, db=db)
                if queue_rescan:
                    return self.reply({"requested": len(scans), "paused": paused})
                return self.reply({"ok":True})
            if self.path == "/flows" and obj.get("action") == "restore-defaults":
                replace = obj.get("replaceExisting", False)
                if type(replace) is not bool:
                    raise ValueError("Choose whether to replace existing defaults")
                with closing(db()) as con, con:
                    audit_log.watch(con, self.path, self.actor, self.client_address[0], "restore")
                    con.execute("BEGIN IMMEDIATE")
                    changed = flow_defaults.restore(con, replace)
                return self.reply({"restored":changed})
            if self.path == "/flows" and obj.get("action") == "flow-state":
                enabled = obj.get("enabled")
                if type(enabled) is not bool:
                    raise ValueError("Choose the FileDrop state")
                with closing(db()) as con, con:
                    audit_log.watch(con, self.path, self.actor, self.client_address[0], "save")
                    con.execute("BEGIN IMMEDIATE")
                    key, previous = public_workflows.find_flow(public_workflows.flow_catalog(con),obj.get("uid"))
                    if previous["kind"] == "drop" and self.actor[1] != "admin":
                        return self.send_error(403)
                    if previous["read_only"]:
                        raise ValueError("Blueprint is read-only")
                    public_workflows.write_flow(con,key,{**previous,"enabled":enabled},previous,bump_revision=True)
                return self.reply({"enabled":enabled})
            if self.path == "/flows" and obj.get("action") == "definition-import":
                import blueprint
                document = blueprint.decode(obj.get("document"))
                if "enabled" not in obj["document"]:
                    document["enabled"] = True
                route = "/failures" if document.get("kind") == "failure" else "/flows"
                with closing(db()) as con, con:
                    audit_log.watch(con, route, self.actor, self.client_address[0], "import")
                    con.execute("BEGIN IMMEDIATE")
                    imported = flow_packages.import_flow(con, document)
                return self.reply(imported, code=201)
            if self.path == "/flows" and obj.get("action") == "restore-type":
                if self.actor[1] != "admin":
                    return self.send_error(403)
                with closing(db()) as con, con:
                    audit_log.watch(con, "/failures", self.actor, self.client_address[0], "restore")
                    con.execute("BEGIN IMMEDIATE")
                    public_workflows.restore_failure_revision(con, obj.get("id"), obj.get("version"), obj.get("revision"))
                return self.reply({"ok":True})
            if self.path == "/flows" and obj.get("action") in ("delete","recover","duplicate"):
                with closing(db()) as con, con:
                    audit_log.watch(con,self.path,self.actor,self.client_address[0],obj["action"])
                    if type(obj.get("id")) is not int:
                        raise ValueError("Choose an existing blueprint.")
                    result={"ok":True}
                    if obj["action"]=="duplicate":
                        as_drop = obj.get("asFileDropFlow", False)
                        if type(as_drop) is not bool:
                            raise ValueError("Choose whether to duplicate as FileDrop")
                        if self.actor[1] == "admin":
                            result["id"] = public_workflows.duplicate_flow(con, obj["id"], as_drop=as_drop)
                        elif as_drop:
                            return self.send_error(403)
                        else:
                            result["id"] = flow_lifecycle.duplicate(con, obj["id"])
                    elif obj["action"]=="delete":
                        flow_lifecycle.remove(con,obj["id"],obj.get("version"))
                    else:
                        flow_lifecycle.recover(con,obj["id"])
                wake.set()
                return self.reply(result)
            if self.path == "/flows":
                if "steps" in obj and "name" not in obj:
                    document = interchange.normalize_part_names(obj, authored=True)
                    obj=interchange.from_native(interchange.clear_part_editor_fields(document))
                elif "blueprint" in obj:
                    fields={k:obj[k] for k in ("id","version") if k in obj}
                    document = interchange.normalize_part_names(obj["blueprint"], authored=True)
                    obj={**interchange.from_native(interchange.clear_part_editor_fields(document)), **fields}
            if self.path == "/drop-settings" and obj.get("action") == "general" and self.filedrop_server:
                with closing(db()) as con:
                    audit_log.watch(con,self.path,self.actor,self.client_address[0],"general")
                    self.filedrop_server.configure(con,obj)
                return self.reply({"ok": True}, code=201)
            name = obj["name"].strip() if self.path in ("/flows", "/jobs") else "action"
            if not name or len(name) > 200 or any(ord(c) < 32 for c in name):
                raise ValueError("Use a name between 1 and 200 printable characters")
            operation = obj.get("action")
            if self.path == "/tasks":
                operation = "delete" if obj.get("remove") is True else "save"
                if "toggleEnabled" in obj and obj.get("remove") is not True:
                    operation = "enable" if obj["toggleEnabled"] is True else "disable"
            with closing(db()) as con, con:
                audit_log.watch(con,self.path,self.actor,self.client_address[0],operation)
                if self.path == "/flows":
                    steps = obj["steps"]
                    graph.validate(steps, OPS)
                    encoded = json.dumps(steps)
                    if "id" in obj:
                        flow_lifecycle.update(con, obj["id"], name, encoded, obj.get("version"))
                    else:
                        saved = flow_lifecycle.create(con,name,encoded)
                    key=obj["id"] if "id" in obj else saved
                    if not graph.is_native_draft(steps):
                        graph.snapshot(con,key,allow_disabled=True)
                    elif "id" in obj:
                        con.execute("DELETE FROM drop_flows WHERE flow=?",(key,))
                elif self.path == "/webhooks":
                    if obj.get("action") in ("repository", "preview-webhook", "share-webhook", "import-webhook"):
                        result = repository.webhook_action(con, obj)
                    elif str(obj.get("action")).endswith("-address"):
                        result = event_hooks.configure(con, obj)
                    else:
                        result = webhooks.save(con, obj)
                    con.commit()
                    return self.reply(result,code=201)
                elif self.path == "/formulas":
                    result=formula_catalog.mutate(con,obj)
                    con.execute('INSERT INTO audit("user",action) VALUES(?,?)',(self.actor[0],"/formulas"))
                    con.commit()
                    return self.reply(result)
                elif self.path == "/failures":
                    result=failure_flows.configure(con,obj)
                    if obj.get("action")=="import":
                        if result=="local edits; default update deferred":
                            return self.reply({"error":"This handler has local edits. The imported update was deferred."},code=409)
                        con.commit()
                        return self.reply({"result":result})
                elif self.path == "/repository":
                    repository.save(con, obj, role=self.actor[1])
                elif self.path == "/tasks":
                    con.execute("BEGIN IMMEDIATE")
                    tasks.save(con,obj)
                elif self.path == "/drop-settings":
                    drop.publish(con,obj)
                elif self.path == "/libraries":
                    if (goal := obj.pop("goal", None)) is not None:
                        obj["flow"] = library_setup.blueprint(con, goal)
                    libraries.create(con, obj)
                elif self.path == "/access-rules":
                    access_rules.save(con,obj)
                elif self.path == "/sign-in-settings":
                    forms_security.configure(con,obj)
                    audit_log.observed(con, "System", "forms-sign-in", "Saved", "Sign-in settings",
                                       *self.actor, self.client_address[0])
                elif self.path == "/recovery-emails":
                    name = obj.get("name")
                    auth.set_recovery_address(con, name, obj.get("email"))
                    audit_log.observed(con, "Authentication", name, "Recovery address updated", "Recovery email",
                                       *self.actor, self.client_address[0])
                elif self.path == "/change-password":
                    session = getattr(self, "forms_session", None)
                    if not session:
                        return self.send_error(403)
                    auth.change_password(con, self.actor[0], session, obj)
                    audit_log.observed(con, "Authentication", self.actor[0], "Password changed", "Forms sign-in",
                                       *self.actor, self.client_address[0])
                elif self.path == "/my-devices":
                    con.execute("BEGIN IMMEDIATE")
                    ended = desk_visits.end(con, self.actor[0], getattr(self, "desk_session", None), obj.get("end"),
                                            time.time())
                    if ended:
                        audit_log.observed(con, "Authentication", self.actor[0], "Devices signed out", str(ended),
                                           *self.actor, self.client_address[0])
                elif self.path == "/walkthrough":
                    walkthrough.mark(con, *self.actor[:2], obj.get("seen"))
                elif self.path == "/console-preferences":
                    console_preferences.save(con, self.actor[0], obj.get("part"), obj.get("value"))
                elif self.path == "/languages":
                    if self.actor[1] != "admin":
                        return self.send_error(403)
                    languages.choose(con, DATA, obj.get("server"))
                    audit_log.observed(con, "Settings", "server-language", "Updated", "Language of the server", *self.actor, self.client_address[0])
                elif self.path == "/report-schedules":
                    report_schedules.configure(con,obj)
                elif self.path == "/media-connections":
                    media_connections.save(con,obj)
                elif self.path == "/smtp-settings":
                    if obj.get("action")=="test":
                        config=native_email.form_settings(con,obj)
                        result=native_email.send_configured(config,[config["FROM"]],"Noctiflux Test Email",
                                                           "This is a test email from Noctiflux to verify your SMTP settings.")
                        if result!=1:
                            raise ValueError("Test email delivery failed")
                        con.execute("INSERT INTO audit_events(actor,actor_type,ip,action,kind) VALUES(?,?,?,?,?)",
                                    (*self.actor[:2], self.client_address[0], "Test email sent", "Email settings"))
                    else:
                        native_email.save_settings(con,obj)
                elif self.path == "/settings":
                    if type(obj["runners"]) is not int or not 0 <= obj["runners"] <= 100:
                        raise ValueError("Choose 0 to 100 runners")
                    if any(type(obj[field]) is not bool for field in ("paused", "scanWhenPaused") if field in obj):
                        raise ValueError("Choose an enabled or disabled pause option")
                    if "paused" in obj:
                        queue_controls.set_paused(con, obj["paused"])
                    con.execute("UPDATE settings SET runners=?,scan_when_paused=COALESCE(?,scan_when_paused) WHERE id=1",
                                (obj["runners"], obj.get("scanWhenPaused")))
                elif self.path == "/job-action":
                    action = obj["action"]
                    con.execute("BEGIN IMMEDIATE")
                    if libraries.is_replaced(con, obj["id"]):
                        raise ValueError("Unknown job")
                    queue_controls.apply(con,obj["id"],action,obj.get("priority"))
                    if action == "retry":
                        libraries.reset_delivery(con,obj["id"])
                    event(con, obj["id"], action)
                    if service_logs.enabled("logQueueMessages"):
                        logging.getLogger("queue").info("File %s: %s", obj["id"], action)
                elif self.path == "/jobs":
                    flow = graph.snapshot(con, int(obj["flow"]))
                    if not flow:
                        raise ValueError("Select a saved blueprint")
                    raw = base64.b64decode(obj["file"], validate=True)
                    if len(raw) > 32 * 1024**2:
                        raise ValueError("File exceeds 32 MiB")
                    key = uuid.uuid4().hex
                    folder = DATA / key
                    folder.mkdir()
                    (folder / "input").write_bytes(raw)
                    con.execute("INSERT INTO jobs VALUES(?,?,?,?,?,?,?)", (key, Path(name).name, *flow, "Queued", "", ""))
                else:
                    return self.send_error(404)
                if self.path not in audit_log.ROUTES or self.path=="/repository":
                    con.execute('INSERT INTO audit("user",action) VALUES(?,?)',(self.actor[0],self.path))
            if self.path == "/settings":
                refresh_runners()
            wake.set()
            self.reply({"ok": True}, code=201)
        except (failure_flows.native.RevisionConflict, flow_lifecycle.Conflict, formula_catalog.Conflict, job_lifecycle.Busy) as exc:
            self.reply({"error":str(exc)},code=409)
        except repository.ScopeDenied as exc:
            self.reply({"error": str(exc)}, code=403)
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            self.reply({"error": str(exc)}, code=400)
        except ConnectionError:
            raise
        except (sqlite3.Error, OSError) as exc:
            logging.getLogger("server").exception("Could not complete %s", self.path)
            locked = isinstance(exc, sqlite3.OperationalError) and "locked" in str(exc)
            self.reply({"error": "The database is busy. Try again." if locked
                        else "The server could not complete the request. See the server log."},
                       code=503 if locked else 500)


def watch_leases():
    # A worker that vanished holds its job until its lease is cleared, also when no runner is asking for work.
    while True:
        time.sleep(15)
        try:
            with closing(db()) as con:
                if not con.execute("SELECT 1 FROM leases WHERE expires<=? LIMIT 1", (time.time(),)).fetchone():
                    continue
                with con:
                    con.execute("BEGIN IMMEDIATE")
                    remote.reap(con)
            wake.set()
        except Exception:
            logging.getLogger("server").exception("Could not release expired leases")


if __name__ == "__main__" and "--copy-db" in sys.argv[1:]:
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--copy-db", action="store_true")
    parser.add_argument("--src", type=Path, required=True)
    parser.add_argument("--dest", type=Path, required=True)
    args = parser.parse_args()
    try:
        backup.copy_database(args.src, args.dest)
    except (OSError, sqlite3.Error, ValueError) as error:
        parser.exit(1, f"{error}\n")
    sys.exit(0)


if __name__ == "__main__":
    server = desk_tls.DeskServer((os.environ.get("NOCTIFLUX_LISTEN", "127.0.0.1"), PORT), Handler)
    DATA.mkdir(exist_ok=True, parents=True)
    if desk_tls.wanted():
        server.identity = desk_tls.Identity(DATA)
    guard = ExitStack()
    guard.enter_context(backup.exclusive(DATA))
    configured, pending_switch = server_database_switch.initial(DATA, os.environ.get(server_database.SERVER_CONNECTION))
    if not configured:
        server_updates.startup(db, DATA)

    def open_runtime(settings, *, seed=None):
        global external_db
        external_db = None
        with ExitStack() as resources:
            reserved_filedrop = None

            def reserve_filedrop(port):
                nonlocal reserved_filedrop
                reserved_filedrop = resources.enter_context(drop.bind_listener(port, desk_port=server.server_port))

            if settings:
                external_db = server_database.open_server(settings, DATA, resources,
                                                          reserve_filedrop=reserve_filedrop, seed=seed, upgrade_backup=True)
                with closing(db()) as connection, connection:
                    connection.execute("BEGIN IMMEDIATE")
                    auth.initial_account(connection)
                native_email.server_db = db
                media_connections.server_db = db
            else:
                server_upgrade_backup.before_sqlite(DATA, startup_copy=pending_switch is None)
                server_restore.initialize(DATA, setup, reserve_filedrop=reserve_filedrop)
                resources.enter_context(sqlite_journal.keep_open(DATA / "queue.sqlite"))
            portal = drop.start(db, DATA, wake, reserved=reserved_filedrop)
            try:
                if seed is not None:
                    seed.activate(db)
                with closing(db()) as connection, connection:
                    connection.execute("BEGIN IMMEDIATE")
                    if settings:
                        audit_log.observe_plugins(connection, plugins.CATALOG)
                    queue_controls.clear_cached_edits(connection)
                    webhooks.reset_call_window(connection)
                    libraries.rebuild_compact_savings(connection, clear_request=True)
                    public_statistics.sync_storage(connection, time.time())
                    server_upgrade_backup.current(connection)
            except BaseException:
                portal.shutdown()
                portal.server_close()
                raise
            guard.enter_context(resources.pop_all())
            return portal

    if pending_switch:
        try:
            portal = server_database_switch.attempt(DATA, pending_switch, configured, open_runtime)
        except Exception as error:
            import traceback

            trace = traceback.extract_tb(error.__traceback__)[-1]
            code = getattr(error, "sqlite_errorcode", None)
            if code is None and error.args and type(error.args[0]) is int:
                code = error.args[0]
            logging.getLogger("server").warning("Database switch failed (%s, code %s, %s:%s). Restoring the prior provider.",
                                                type(error).__name__, code, Path(trace.filename).name, trace.lineno)
            failure_message = str(error) if isinstance(error, server_database.DatabaseUnavailable) else None
            server_database_switch.complete(DATA, pending_switch, False, failure_code=code,
                                            failure_message=failure_message)
            portal = open_runtime(configured)
        else:
            server_database_switch.complete(DATA, pending_switch, True)
    else:
        try:
            portal = open_runtime(configured)
        except (OSError, ValueError, sqlite3.Error) as error:
            server.server_close()
            guard.close()
            sys.exit(str(error))
    if configured:
        server_updates.startup(db, DATA)
    with closing(db()) as con:
        service_logs.start(DATA, service_logs.settings(con))
        if not (address := desk_gate.plain_address(server.server_address[0])) or not address.is_loopback:
            desk_claim.announce(con)
    logging.getLogger("server").info("Noctiflux listening on port %s", PORT)
    if docker_mods.available():
        apply_startup_mods()
        threading.Thread(target=watch_mods, name="docker-mods", daemon=True).start()
    Handler.filedrop_server = portal
    server_updates.confirm_start(Path(__file__).resolve())
    settings_file.start(db, DATA, wake)
    draftboard.start(db, DATA)
    tasks.start(db,wake,data=DATA)
    failure_flows.start(db, DATA)
    reporting.start_backfill(db,DATA)
    agents.start_media_probe(db,DATA,wake)
    report_schedules.start(db)
    server_backups.start(db, DATA)
    backup_copies.start(db, DATA)
    recycle_bin.start(db)
    processing_guards.start(db, DATA, wake, temporary=local_temporary_folder)
    library_health.start(db)
    rehearsal.start(db, DATA, wake)
    storage.start(db)
    feeds.start(db)
    media_requests.start(db)
    torrents.start(db, DATA)
    event_hooks.start(db)
    watched.start(db)
    explore.start(db, DATA)
    player.start(db, DATA)
    disc_drives.start(db)
    directory_sign_in.start(db)
    monitoring.start(db, DATA, wake.set)
    job_events.start_retention(db)
    public_statistics.start_storage_sync(db)
    detail_names = libraries.DetailNames() if external_db is not None else None
    Handler.library_detail_names = detail_names
    libraries.start(db, DATA, wake, detail_names=detail_names)
    refresh_runners()
    threading.Thread(target=watch_leases, name="lease-watch", daemon=True).start()
    maintenance.start(db,server,remote.reap,wake)
    server_updates.start_monitor()
    resource_stop = threading.Event()
    sampler = threading.Thread(target=agent_resources.local_samples, args=(db, DATA, agents.local_uid(), resource_stop),
                               name="local-resource-samples", daemon=True)
    sampler.start()
    try:
        server.serve_forever()
    finally:
        resource_stop.set()
        sampler.join(timeout=4)
        torrents.stop()
        server.server_close()
        portal.shutdown()
        portal.server_close()
        guard.close()
    if maintenance.restart_ready.is_set():
        server_updates.restart()
        os.execv(sys.executable, [sys.executable, *sys.orig_argv[1:]])
