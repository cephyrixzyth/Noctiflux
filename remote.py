"""Token-authenticated processing nodes. Transport over localhost or an SSH tunnel."""
import elements
import argparse
import contextlib
import hashlib
import hmac
import json
import logging
import os
from queue import SimpleQueue
import re
import secrets
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote, unquote

import media_connections
import plugin_settings
import public_statistics
import native_email
import file_properties
import audio_source
import job_events
import job_retries
import drop_retention
import failure_flows
import source_recovery
import native_javascript
import native_shell
import task_scripts
import runner
import draftboard_extras
import queue_controls
from graph import (ExplicitFlowFailure, FolderLibraryOutputFailure, MissingGotoTarget, NativeFlowFailure,
                   ScriptFlowFailure, ShellOutputFailure, valid_reported_working_file)
import reprocess
import repository
import audit_log
import service_logs
import reporting
import libraries
import library_output
import agents
import agent_preflight
import agent_resources
from agent_workflow_services import insert_script_notification, script_cache
import agent_workspace
from datetime import datetime
import native_files
import recycle_bin
import rehearsal

import docker_mods
import draftboard
import draftboard_output
import job_lifecycle
import workshop_settings
import former_names
import maintenance
import worker_updates

TTL = 120
RUNNER_CONTEXT_HEADER = "X-Flow-Runner-Context"
RUNNER_CONTEXT_LIMIT = 49152
REQUIRE_MANUAL_SOURCE = "X-Require-Manual-Source"
MISSING_MANUAL_SOURCE = "X-Missing-Manual-Source"
VERIFIED_MANUAL_SOURCE = "X-Verified-Manual-Source"
READ_MANUAL_SOURCE_LOCALLY = "X-Read-Manual-Source-Locally"
MANUAL_ORIGINAL_BYTES = "X-Manual-Original-Bytes"
DEFERRED_LIBRARY_SOURCE = "X-Noctiflux-Deferred-Library-Source"
POLLING_LOG_RELAY = "X-Polling-Log-Relay"
POLLING_LOG_EVENTS = "X-Polling-Log-Events"
POLLING_LOG_OUTCOME = "X-Polling-Log-Outcome"
POLLING_LOG_JOB = "X-Polling-Log-Job"


def setup(con, *, reset_leases=True):
    con.executescript("""
        CREATE TABLE IF NOT EXISTS nodes(name TEXT PRIMARY KEY, seen REAL);
        CREATE TABLE IF NOT EXISTS leases(job TEXT PRIMARY KEY, token TEXT UNIQUE, expires REAL, node TEXT);
        CREATE TABLE IF NOT EXISTS agent_lease_files(token TEXT PRIMARY KEY, settings TEXT NOT NULL);
        CREATE TRIGGER IF NOT EXISTS agent_lease_files_delete AFTER DELETE ON leases BEGIN
            DELETE FROM agent_lease_files WHERE token=OLD.token;
        END;
    """)
    if reset_leases:
        con.execute("DELETE FROM leases")
    agents.setup(con)
    job_lifecycle.setup_draftboard_receipts(con)
    public_statistics.setup_storage_sync(con)


def runner_context_headers(context):
    if context:
        encoded = quote(json.dumps(context, ensure_ascii=False, separators=(",", ":")))
        if len(encoded) <= RUNNER_CONTEXT_LIMIT:
            return {RUNNER_CONTEXT_HEADER: encoded}
        if "PathMappings" in context:
            return runner_context_headers({key:value for key,value in context.items() if key != "PathMappings"})
    return {}


def worker_log(handler):
    length = int(handler.headers.get("Content-Length", "0"))
    if not 0 < length <= 45_000_000:
        handler.send_error(413)
        return None
    payload = json.loads(handler.rfile.read(length))
    if not isinstance(payload, dict) or not all(isinstance(payload.get(k), str) for k in ("part", "message")):
        handler.send_error(400)
        return None
    return payload


def polling_log_executor(lease):
    return "native:" + hashlib.sha256(lease.encode("ascii")).hexdigest()


def polling_step_log(output, duration):
    seconds, nanos = divmod(duration, 1_000_000_000)
    completed_output = "none" if output is None else str(output)
    return f"Step duration: {seconds}.{nanos // 100:07d} seconds\nStep output: {completed_output}"


def polling_outcome_logs(route, measurements):
    elapsed, initial_bytes, output_bytes = measurements
    seconds, nanos = divmod(elapsed, 1_000_000_000)
    messages = ["Workflow runner stopped", f"Runner elapsed: {seconds}.{nanos // 100:07d} seconds"]
    if initial_bytes is not None:
        messages.append(f"Runner input: {initial_bytes} bytes")
    if output_bytes is not None:
        messages.append(f"Runner output: {output_bytes} bytes")
    messages.append({"result": "Runner status: output ready for transfer",
                     "no-output": "Runner status: completed without transferable output",
                     "fail": "Runner status: failed"}[route])
    return messages


def read_polling_outcome(header, route):
    if len(header) > 80:
        raise ValueError("Invalid Polling outcome")
    values = json.loads(header)
    if (not isinstance(values, list) or len(values) != 3 or values[0] is None
            or any(value is not None and (type(value) is not int or not 0 <= value < 2**63) for value in values)
            or (route == "result") != (values[-1] is not None)):
        raise ValueError("Invalid Polling outcome")
    return polling_outcome_logs(route, values)


def relay_polling_log(handler, con):
    key = handler.headers.get(POLLING_LOG_JOB, "")
    lease = handler.headers.get("X-Lease", "")
    if not re.fullmatch(r"[A-Fa-f0-9-]{32,36}", key) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", lease):
        return handler.send_error(400)
    payload = worker_log(handler)
    if payload is None:
        return
    # Read the lease under the same write lock used by the terminal log transaction.
    con.execute("BEGIN IMMEDIATE")
    active = con.execute("SELECT 1 FROM leases WHERE job=? AND token=? AND expires>?",
                         (key, lease, time.time())).fetchone()
    # Running attempts keep their canonical events through the control requests.
    recorded = active is not None or job_events.append_polling_tail(
        con, key, polling_log_executor(lease), f"{payload['message']} [{payload['part']}]", False,
        require_canonical=payload.get("outcome") is True,
    )
    con.commit()
    if not recorded:
        return handler.send_error(409)
    return handler.reply(True)


def handle_script_abort(handler, con, lease, abort):
    path = handler.path
    if path == "/node/script-retired":
        if handler.headers.get("Content-Length", "0") != "0":
            return handler.send_error(400)
        if reporting.retire_script_abort(lease):
            return handler.reply({"retired": True})
        return handler.send_error(409)
    if abort.awaiting_status:
        return handler.send_error(409)
    if path == "/node/log":
        payload = worker_log(handler)
        if payload is None:
            return
        if payload["part"] != abort.part:
            return handler.send_error(409)
    elif path in ("/node/javascript", "/node/script-aborted"):
        length = int(handler.headers.get("Content-Length", "0"))
        if not 0 < length <= 8192:
            return handler.send_error(400)
        payload = json.loads(handler.rfile.read(length))
        if not isinstance(payload, dict):
            return handler.send_error(400)
        if path == "/node/javascript" and (payload.get("active") is not False or payload.get("part") != abort.part):
            return handler.send_error(409)
        if path == "/node/script-aborted":
            exit_code = payload.get("exitCode")
            if set(payload) != {"exitCode"} or (exit_code is not None and
                    (type(exit_code) is not int or not 0 <= exit_code < 2**32)):
                return handler.send_error(400)
    elif path != "/node/beat":
        return handler.send_error(409)

    con.execute("BEGIN IMMEDIATE")
    if reporting.script_abort(lease) != abort or not con.execute(
            "SELECT 1 FROM jobs WHERE id=? AND status='Stopping'", (abort.job,)).fetchone():
        con.rollback()
        return handler.send_error(409)
    if path == "/node/log":
        job_events.append(con, abort.job, f"{payload['message']} [{abort.part}]", "runner")
    elif path == "/node/script-aborted":
        reason = (queue_controls.CANCELLATION_REASON if exit_code is None else
                  f"Unexpected exit code: {exit_code}")
        con.execute("UPDATE jobs SET status='Cancelled',stage=? WHERE id=?", (reason, abort.job))
        con.execute("INSERT INTO events(job,message) VALUES(?,?)", (abort.job, reason))
    con.commit()
    if path == "/node/script-aborted":
        await_status = handler.headers.get("X-Script-Status-Update") == "1"
        reporting.finish_script_abort(lease, await_status=await_status)
        return handler.reply({"aborting": True, "awaitingStatus": await_status})
    return handler.reply({"aborting": True})


def tag_worker_source(handler, con, data, key, lease, request):
    part, value = request.get("name"), request.get("value")
    if (not isinstance(part, str) or not isinstance(value, list) or len(value) != 2
            or type(value[0]) is not int or not isinstance(value[1], str) or not audio_source.DIGEST.fullmatch(value[1])):
        return handler.send_error(400, "Invalid watched audio source request")
    if not reporting.active_visit(key, lease, part, value[0]):
        return handler.send_error(409, "The worker audio step is no longer active")
    with contextlib.ExitStack() as documents:
        try:
            stamp = audio_source.edit(con, data, key, part, worker_digest=value[1])
            snapshot = documents.enter_context(audio_source.tagged_snapshot(con, data, key)) if stamp else None
        except (OSError, ValueError) as error:
            con.rollback()
            return handler.send_error(400, str(error))
        con.commit()
        if snapshot is None:
            headers = {audio_source.STAMP_HEADER: stamp} if stamp else {}
            return handler.reply(b"", kind="application/octet-stream", headers=headers)
        reader, _, size, digest = snapshot
        handler.send_response(200)
        handler.send_header(audio_source.STAMP_HEADER, stamp)
        handler.send_header(audio_source.HASH_HEADER, digest)
        handler.send_header("Content-Type", "application/octet-stream")
        handler.send_header("Content-Length", str(size))
        handler.send_header("Cache-Control", "no-store")
        handler.end_headers()
        shutil.copyfileobj(reader, handler.wfile)


def receive_tagged_source(request, lease, working, part, visit):
    with working.open("rb") as source:
        original = hashlib.file_digest(source, "sha256").hexdigest()
    payload = json.dumps(dict(action=audio_source.ACTION, name=part, value=[visit, original])).encode()
    with request("property", payload, timeout=600, **lease) as response:
        stamp = response.headers.get(audio_source.STAMP_HEADER)
        digest = response.headers.get(audio_source.HASH_HEADER)
        if stamp and not source_recovery.valid_stamp(stamp):
            raise ValueError("Invalid watched audio source signature")
        if digest:
            size = response.headers.get("Content-Length", "")
            if (not stamp or not audio_source.DIGEST.fullmatch(digest)
                    or not size.isascii() or not size.isdecimal() or len(size) > 19 or not 0 < int(size) < 2**63):
                raise ValueError("Invalid prepared audio source metadata")
            with tempfile.TemporaryDirectory(prefix="audio-source-", dir=working.parent) as temporary:
                staged = Path(temporary) / "input"
                with staged.open("xb") as output:
                    shutil.copyfileobj(response, output)
                with staged.open("rb") as input_file:
                    if staged.stat().st_size != int(size) or hashlib.file_digest(input_file, "sha256").hexdigest() != digest:
                        raise ValueError("Incomplete or changed prepared audio source")
                shutil.copymode(working, staged)
                os.replace(staged, working)
        return stamp


def failed_flac_sample_format(con, job, part):
    from native_convert import AUDIO_FLAC

    failed = con.execute("""SELECT e.node_name,j.steps FROM node_results e JOIN jobs j ON j.id=e.job
        JOIN report_jobs r ON r.job=e.job AND r.attempt=e.attempt
        WHERE e.job=? AND e.part=? AND e.node_uid=? AND e.output=-1
        ORDER BY e.rowid DESC LIMIT 1""", (job, part, AUDIO_FLAC)).fetchone()
    if failed:
        name, steps = failed
        if any(node.get("id") == part and node.get("native") == AUDIO_FLAC
               and node.get("model", {}).get("bit_depth") == "s24" and node.get("error") is None
               for node in audio_source.nodes(json.loads(steps))):
            return name or AUDIO_FLAC
    return None


def handle(handler, con, data, claim_query):
    token = os.environ.get("NOCTIFLUX_NODE_TOKEN", "")
    if not token or not hmac.compare_digest(handler.headers.get("Authorization", ""), "Bearer " + token):
        return handler.send_error(403)
    if handler.path == "/node/log-relay":
        return relay_polling_log(handler, con)
    if handler.path in (worker_updates.MANIFEST_ROUTE, worker_updates.ARCHIVE_ROUTE):
        return worker_updates.serve(handler, con)
    if handler.path == "/node/docker-mods":
        return handler.reply(docker_mods.manifest(con))
    if handler.path == "/node/resources":
        node = unquote(handler.headers.get("X-Node", ""))
        uid = handler.headers.get("X-Agent-Uid", "")
        length = int(handler.headers.get("Content-Length", "0"))
        if not 0 < length <= 4096:
            return handler.send_error(400)
        values = agent_resources.normalize(json.loads(handler.rfile.read(length)))
        if values is None:
            return handler.send_error(400)
        row = con.execute("""SELECT 1 FROM nodes WHERE name=? AND uid=?
                           AND NOT EXISTS (SELECT 1 FROM retired_agents WHERE uid=nodes.uid)""", (node, uid)).fetchone()
        if row is None:
            return handler.send_error(404)
        if agent_resources.enabled(con):
            agent_resources.record(data, uid, values)
        return handler.reply(True)
    if handler.path in ("/node/preflight-cache", "/node/preflight-notification"):
        node = unquote(handler.headers.get("X-Node", ""))
        receipt = handler.headers.get("X-Preflight-Token", "")
        length = int(handler.headers.get("Content-Length", "0"))
        is_notification = handler.path == "/node/preflight-notification"
        limit = 64 * 1024 if is_notification else 4 * 1024 * 1024
        if not re.fullmatch(r"[\w .-]{1,80}", node) or not re.fullmatch(r"[\w-]{43}", receipt) or not 0 < length <= limit:
            detail = "Invalid pre-execution notification request" if is_notification else "Invalid pre-execution cache request"
            return handler.send_error(400, detail)
        message = json.loads(handler.rfile.read(length))
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("SELECT uid FROM nodes WHERE name=? AND uid NOT IN (SELECT uid FROM retired_agents)",
                          (node,)).fetchone()
        languages = (0,4) if is_notification else (0,)
        if not row or not agent_preflight.script_reservation(con, row[0], node, agents.profile(con, row[0]),
                                                            receipt, languages=languages):
            con.commit()
            return handler.send_error(409, "The pre-execution script reservation is no longer active")
        result = insert_script_notification(con,message) if is_notification else script_cache(message)
        con.commit()
        return handler.reply(result)
    if handler.path == "/node/claim":
        node = unquote(handler.headers.get("X-Node", ""))
        if not re.fullmatch(r"[\w .-]{1,80}", node):
            return handler.send_error(400)
        receipt = handler.headers.get("X-Preflight-Token")
        supports_preflight = handler.headers.get("X-Agent-Preflight")=="1"
        verdict = None
        if receipt:
            length=int(handler.headers.get("Content-Length","0"))
            if not supports_preflight or not re.fullmatch(r"[\w-]{43}",receipt) or not 0<length<=32768:
                return handler.send_error(400,"Invalid pre-execution receipt")
            verdict=json.loads(handler.rfile.read(length))
            if (not isinstance(verdict,dict) or type(verdict.get("approved")) is not bool or
                    not isinstance(verdict.get("detail"),str) or len(verdict["detail"])>4000):
                return handler.send_error(400,"Invalid pre-execution receipt")
        try:
            metadata = {"preflight": supports_preflight,
                        "workspace":handler.headers.get("X-Agent-Workspace")=="1",
                        "nativeChecks": handler.headers.get("X-Agent-Native-Checks")=="1",
                        agent_preflight.SYSTEM_MODULE_CAPABILITY:
                            handler.headers.get(agent_preflight.SYSTEM_MODULE_HEADER) == "1",
                        native_shell.CAPABILITY: handler.headers.get(native_shell.HEADER) == "1",
                        native_shell.SAVED_CAPABILITY: handler.headers.get(native_shell.SAVED_HEADER) == "1",
                        native_javascript.PARAMETER_CAPABILITY: handler.headers.get(native_javascript.PARAMETER_HEADER) == "1",
                        native_javascript.SCOPE_CAPABILITY: handler.headers.get(native_javascript.SCOPE_HEADER) == "1",
                        native_javascript.DYNAMIC_CAPABILITY: handler.headers.get(native_javascript.DYNAMIC_HEADER) == "1",
                        native_javascript.IMPORT_CAPABILITY: handler.headers.get(native_javascript.IMPORT_HEADER) == "1"}
            if version := handler.headers.get("X-Noctiflux-Version"):
                maintenance.components(version)
                metadata["version"] = version
            for wire, field, allowed in (("X-Agent-OS","operatingSystem",range(6)),
                                          ("X-Agent-Arch","architecture",range(5)),
                                          ("X-Agent-Runners","capacity",range(1,101)),
                                          ("X-Agent-Offset","offset",range(-1439,1440))):
                if value := handler.headers.get(wire):
                    code = int(value)
                    if code not in allowed:
                        raise ValueError("Invalid agent metadata")
                    metadata[field]=code
            con.execute("BEGIN IMMEDIATE")
            first = con.execute("SELECT 1 FROM nodes WHERE name=?",(node,)).fetchone() is None
            agent = agents.observe(con,node,handler.headers.get("X-Agent-Uid"),metadata,time.time())
        except ValueError as error:
            con.rollback()
            return handler.send_error(400,str(error))
        if agent is None:
            con.commit()
            return handler.reply(None)
        if first:
            audit_log.agent_registered(con,agent,handler.client_address[0])
            service_logs.external(node, "Processing node registered")
        reap(con)
        only = agent_preflight.finish(con,agent,node,agents.profile(con,agent),receipt,verdict) if receipt else None
        if receipt and only is None:
            con.commit()
            return handler.reply(None)
        now = time.time()
        source_effects = handler.headers.get(source_recovery.HEADER) == "1"
        folder_effects = source_effects and handler.headers.get(source_recovery.FOLDER_HEADER) == "1"

        prune_effects = source_effects and handler.headers.get(source_recovery.PRUNE_HEADER) == "1"

        tree_effects = prune_effects and handler.headers.get(source_recovery.TREE_HEADER) == "1"
        conditional_tree_effects = tree_effects and handler.headers.get(source_recovery.CONDITIONAL_TREE_HEADER) == "1"
        legacy_windows = (metadata.get("operatingSystem") == agents.OS_VALUES["Windows"]
                          and handler.headers.get("X-Native-Windows-Source-Folders") != "1")
        windows_source_links = handler.headers.get("X-Native-Windows-Source-Links") == "1"
        folder_metrics = handler.headers.get("X-Linked-Folder-Metrics") == "1"
        linked_inputs = handler.headers.get("X-Linked-Folder-Inputs") == "1"
        deferred_sources = handler.headers.get(DEFERRED_LIBRARY_SOURCE) == "1"

        recycles = handler.headers.get(recycle_bin.HEADER) == "1"
        rehearses = handler.headers.get(rehearsal.HEADER) == "1"

        def compatible(candidate):
            if not recycles and recycle_bin.used_by(con, candidate.job):
                return False
            if not rehearses and rehearsal.mode(con, candidate.job):
                return False
            if (not deferred_sources and candidate.source_times
                    and json.loads(candidate.source_times).get("access_deferred") is True
                    and not (data / candidate.job / "input").is_file()
                    and libraries.deferred_original_size(con, candidate.job) is not None):
                return False
            if not (conditional_tree_effects and windows_source_links and folder_metrics and linked_inputs) and candidate.provenance:
                source = json.loads(candidate.provenance)
                if ((not conditional_tree_effects and source.get("conditional_prune"))
                        or (not windows_source_links and source.get("windows_source_links"))
                        or (not folder_metrics and "folder_size" in source)
                        or (not linked_inputs and source.get("folder_root_link"))):
                    return False
            if legacy_windows or not tree_effects:
                plan = json.loads(candidate.steps)
                if ((legacy_windows and native_files.source_folder_models(plan))
                        or (not tree_effects and native_files.source_folder_tree_models(plan))):
                    return False
            if not prune_effects and source_recovery.has_prune_checkpoint(data, candidate.job):
                return False
            if folder_effects or not source_recovery.has_checkpoint(data, candidate.job):
                return True
            return source_effects and (libraries.job_provenance(con, candidate.job) or {}).get("input_type") != "folder"

        row, config = agents.claim(con,claim_query,data,agent,-1,now,only=only,candidate_filter=compatible)
        if not row:
            con.commit()
            return handler.reply(None)
        key, name, steps = row
        if not only and (check := agent_preflight.prepare(con,key,agent,node,config,now)):
            con.commit()
            return handler.reply({"preflight": check})
        if failure_flows.start_assignment(con,data,key,name,steps,agent,node,"Claimed by " + node):
            con.commit()
            return handler.reply(None)
        lease = secrets.token_urlsafe(32)
        con.execute("INSERT INTO leases VALUES(?,?,?,?)", (key,lease,time.time()+TTL,node))
        file_settings = agent_workspace.file_settings(config)
        agent_mappings = agents.path_overrides(config)
        mapped_script_selection = metadata.get("operatingSystem") == agents.OS_VALUES["Windows"] and bool(agent_mappings)
        lease_settings = dict(file_settings)
        if mapped_script_selection:
            lease_settings["windowsPathMappings"] = agent_mappings
        if lease_settings:
            con.execute("INSERT INTO agent_lease_files VALUES(?,?)",(lease,json.dumps(lease_settings)))
        con.execute("UPDATE jobs SET status='Running',stage=? WHERE id=?", (node,key))
        con.execute("INSERT INTO events(job,message) VALUES(?,?)", (key,"Claimed by " + node))
        resources = repository.resource_payload(con) if handler.headers.get("X-Job-Resources") == "1" else []
        workshop_config = workshop_settings.connection(con) if "1" in (
            handler.headers.get("X-Workshop-Settings"), handler.headers.get("X-Forge-Settings")) else None
        con.commit()
        plan = json.loads(steps)
        configs = media_connections.for_plan(con, plan) if handler.headers.get("X-Media-Connections") == "1" else {}
        integrations = plugin_settings.for_plan(con, plan) if handler.headers.get("X-Plugin-Settings") == "1" else {}
        drop_context=libraries.drop_run_context(con,key,data)
        drop_upload=drop_retention.owned_upload(con,data,key) if drop_context else None
        context = agents.workflow_context(config,agent,libraries.workflow_library_context(con,key,name))
        context[file_properties.WORKFLOW_METADATA_CONTEXT] = True
        context["agentAddress"] = config.get("address") or node
        context[source_recovery.CONTEXT] = source_effects
        context[source_recovery.REPLACEMENT_CONTEXT] = handler.headers.get(source_recovery.REPLACEMENT_HEADER) == "1"
        context[source_recovery.RECHECK_CONTEXT] = (
            bool(context.get("library.path")) and handler.headers.get(source_recovery.RECHECK_HEADER) == "1"
        )
        context[source_recovery.FOLDER_CONTEXT] = folder_effects
        context[source_recovery.PRUNE_CONTEXT] = prune_effects
        context[source_recovery.TREE_CONTEXT] = tree_effects
        provenance = libraries.job_provenance(con, key)
        watched_audio = bool(handler.headers.get(audio_source.CAPABILITY) == "1"
                             and audio_source.enabled(plan, provenance) and not rehearsal.mode(con, key)
                             and audio_source.current_watched_generation(con, key))
        context[source_recovery.FOLDER_PENDING] = (
            (provenance or {}).get("input_type") == "folder" and source_recovery.has_checkpoint(data, key)
        )
        output_context = libraries.queued_output_options(con, key) if provenance else {}
        if output_context:
            context.update(output_context)
        terminal_output = bool(output_context) and not (isinstance(plan, dict) and plan.get("formulaDocument"))
        manual_source = verified_regular_source(provenance) and libraries.manual_file_source(con, key)
        inline_output = terminal_output and bool(library_output.remote_output_options(con, data, key))
        snapshot = data / key / "input"
        source_times = libraries.source_times(con, key, snapshot, recover_mode=True)
        if deferred_sources and not snapshot.is_file():
            size = libraries.deferred_original_size(con, key)
            if size is not None:
                source_times = {**source_times, "access_deferred_size": size}
        polling_log = {}
        if handler.headers.get(POLLING_LOG_RELAY) == "1":
            polling_log["polling_log_job"] = key
            if handler.headers.get(POLLING_LOG_EVENTS) == "1":
                polling_log["polling_log_events"] = True
                if handler.headers.get(POLLING_LOG_OUTCOME) == "1":
                    polling_log["polling_log_outcome"] = True
        return handler.reply(former_names.worker_job(dict(library_context=context, terminal_library_output=terminal_output,
                                  watched_audio_source=watched_audio,
                                  mapped_script_selection=mapped_script_selection,
                                  mapped_script_rename=mapped_script_selection,
                                  inline_library_output=inline_output,
                                  drop_source=str(drop_upload.path) if drop_upload else None,
                                  manual_source=manual_source,
                                  temp_path=config.get("tempPath"),file_settings=file_settings,
                                  workflow_statistics=True,failure_scratch=True,failure_scratch_cwd=True,
                                  script_abort_receipts=True,
                                  agent_name=config.get("name") or node,resources=resources,agent_mappings=agent_mappings,script_mappings=agents.script_path_overrides(config),drop_context=drop_context,drop_output=drop_context.get("fdOutput"),node_results=True,stage_json=True,node_progress=True,iterator_progress=True,node_step_info=True,media_connections=configs,plugin_settings=integrations,workshop=workshop_config,server_mail=True,lease=lease,name=name,library_uid=libraries.job_library_uid(con,key),provenance=provenance,source_times=source_times,source_relative=libraries.original_relative(con,key),source_name=libraries.original_name(con,key,name),steps=plan, **polling_log), handler.headers))
    lease = handler.headers.get("X-Lease", "")
    row = con.execute("SELECT job,node FROM leases WHERE token=? AND expires>?", (lease,time.time())).fetchone()
    if not row:
        if abort := reporting.script_abort(lease):
            return handle_script_abort(handler, con, lease, abort)
        return handler.send_error(409)
    key,node = row
    folder = data / key
    if handler.path == "/node/javascript":
        length = int(handler.headers.get("Content-Length", "0"))
        if not 0 < length <= 8192:
            return handler.send_error(400)
        payload = json.loads(handler.rfile.read(length))
        if (not isinstance(payload, dict) or not isinstance(payload.get("part"), str)
                or type(payload.get("active")) is not bool):
            return handler.send_error(400)
        con.execute("BEGIN IMMEDIATE")
        if not con.execute("SELECT 1 FROM leases WHERE job=? AND token=? AND expires>?",
                           (key,lease,time.time())).fetchone():
            con.rollback()
            if abort := reporting.script_abort(lease):
                if not payload["active"] and payload["part"] == abort.part:
                    return handler.reply({"aborting": True})
            return handler.send_error(409)
        if not reporting.mark_remote_function(key, lease, payload["part"], payload["active"]):
            con.rollback()
            return handler.send_error(409)
        con.commit()
        return handler.reply({"aborting": False})
    if handler.path == "/node/library-output":
        return publish_library_output(handler, con, data, key, folder, lease)
    if handler.path == "/node/reprocess":
        minutes, target = reprocess.settings({"hold_minutes": int(handler.headers.get("X-Hold", "0")),
                                             "worker": {"id": handler.headers.get("X-Target")}})
        con.execute("BEGIN IMMEDIATE")
        if not minutes and not target:
            ready = con.execute("SELECT 1 FROM replacement_rechecks WHERE job=?", (key,)).fetchone()
            if not ready:
                return handler.send_error(400)
            if queue_controls.stopped(con, key):
                return handler.send_error(409)
        if not con.execute("DELETE FROM leases WHERE job=? AND token=? AND expires>?", (key,lease,time.time())).rowcount:
            return handler.send_error(409)
        reporting.clear_step(key,lease)
        reprocess.schedule(con,key,reprocess.Request(minutes,target))
        con.commit()
        return handler.reply(True)
    if handler.path == "/node/input":
        if draftboard.input_unavailable(con, key) or not libraries.ensure_input(con, data, key):
            return handler.send_error(404, draftboard.MISSING_SOURCE)
        with contextlib.ExitStack() as stack:
            requires_original = handler.headers.get(REQUIRE_MANUAL_SOURCE) == "1"
            local_requested = handler.headers.get(READ_MANUAL_SOURCE_LOCALLY) == "1"
            manual = verified_manual_source(con, key) if requires_original or local_requested else None
            if manual and requires_original:
                opened = native_files.open_original_stream(stack, manual, use_mapping=False)
                if opened is None:
                    return handler.reply(None, code=404, headers={MISSING_MANUAL_SOURCE: "1"})
                if local_requested:
                    return handler.reply(b"", kind="application/octet-stream", headers={READ_MANUAL_SOURCE_LOCALLY: "1"})
                current = changed_original_snapshot(stack, opened[2], manual)
            elif manual and local_requested:
                return handler.reply(b"", kind="application/octet-stream", headers={READ_MANUAL_SOURCE_LOCALLY: "1"})
            else:
                current = (changed_shell_input(con, key, stack)
                           if handler.headers.get("X-Shell-Current-Input") == "1" else None)
            try:
                f = current if current is not None else stack.enter_context((folder / "input").open("rb"))
            except FileNotFoundError:
                if draftboard.storage_expired(con, key):
                    return handler.send_error(404, draftboard.MISSING_SOURCE)
                raise
            handler.send_response(200)
            handler.send_header("Content-Length", str(os.fstat(f.fileno()).st_size))
            if manual:
                handler.send_header(VERIFIED_MANUAL_SOURCE, "1")
            handler.end_headers()
            shutil.copyfileobj(f, handler.wfile)
        return
    if handler.path == "/node/mail":
        length=int(handler.headers.get("Content-Length","0"))
        if not 0 < length <= 4*1024*1024:
            return handler.send_error(413)
        message=json.loads(handler.rfile.read(length))
        if not isinstance(message,dict) or not all(isinstance(message.get(k),str) for k in ("subject","body")):
            return handler.send_error(400)
        row=con.execute("""SELECT j.steps FROM jobs j JOIN leases l ON l.job=j.id
                           WHERE l.token=? AND l.expires>? AND j.status='Running'""",(lease,time.time())).fetchone()
        if not row:
            return handler.send_error(409)
        plan=json.loads(row[0])
        definitions=plan["definitions"].values() if isinstance(plan,dict) and "definitions" in plan else (plan,)
        recipients=message.get("recipients")
        if not recipients or not any(node.get("native")==native_email.KIND and node["model"].get("recipients")==recipients
                                     for definition in definitions if isinstance(definition,dict)
                                     for node in definition.get("nodes",[])):
            return handler.send_error(403)
        return handler.reply(native_email.send(recipients,message["subject"],message["body"]))
    if handler.path == "/node/property":
        length=int(handler.headers.get("Content-Length","0"))
        if not 0 < length <= 4*1024*1024:
            return handler.send_error(413)
        obj=json.loads(handler.rfile.read(length))
        if not isinstance(obj,dict):
            return handler.send_error(400)
        con.execute("BEGIN IMMEDIATE")
        if not con.execute("SELECT 1 FROM leases WHERE job=? AND token=? AND expires>?",(key,lease,time.time())).fetchone():
            return handler.send_error(409)
        action = obj.get("action")
        if action == audio_source.ACTION:
            return tag_worker_source(handler, con, data, key, lease, obj)
        if action in (file_properties.MAPPED_SCRIPT_SELECTION, file_properties.MAPPED_SCRIPT_RENAME):
            result = remember_mapped_script_selection(con, key, lease, obj)
        elif action == "filedrop-move-original":
            upload = drop_retention.owned_upload(con,data,key)
            if not upload or queue_controls.stopped(con,key):
                return handler.send_error(409)
            upload.consume_staged_move(obj.get("value"))
            result = True
        else:
            result=file_properties.access(con,key,action,obj.get("name"),obj.get("value"),data=data)
        con.commit()
        return handler.reply(result)
    if handler.path == "/node/execution":
        length = int(handler.headers.get("Content-Length", "0"))
        if not 0 < length <= 65536:
            return handler.send_error(413)
        result = json.loads(handler.rfile.read(length))
        if not isinstance(result,dict) or not isinstance(result.get("part"),str):
            return handler.send_error(400)
        for field in ("output","depth","duration"):
            value = result.get(field)
            if field == "output" and value is None:
                continue
            if type(value) is not int or not -(2**63) <= value < 2**63 or field == "duration" and value < 0:
                return handler.send_error(400)
        con.execute("BEGIN IMMEDIATE")
        if not con.execute("SELECT 1 FROM leases WHERE job=? AND token=? AND expires>?",(key,lease,time.time())).fetchone():
            return handler.send_error(409)
        if any(result.get(field) is not None and not isinstance(result[field],str) for field in ("uid","name")):
            return handler.send_error(400)
        reporting.record_result(con,key,result["part"],result.get("output"),result["depth"],result["duration"],
                                result.get("uid"),result.get("name"))
        if handler.headers.get(POLLING_LOG_EVENTS) == "1" and handler.headers.get(POLLING_LOG_JOB) == key:
            message = polling_step_log(result.get("output"), result["duration"])
            job_events.append(con, key, f"{message} [{result['part']}]", "runner")
        con.commit()
        return handler.reply(True)
    if handler.path == "/node/log":
        payload = worker_log(handler)
        if payload is None:
            return
        con.execute("BEGIN IMMEDIATE")
        if not con.execute("SELECT 1 FROM leases WHERE job=? AND token=? AND expires>?",(key,lease,time.time())).fetchone():
            return handler.send_error(409)
        job_events.append(con, key, f"{payload['message']} [{payload['part']}]", "runner")
        con.commit()
        return handler.reply(True)
    if handler.path == "/node/stage":
        stage=unquote(handler.headers.get("X-Stage",""))[:256]
        part=unquote(handler.headers.get("X-Part",""))[:128]
        active=True
        part_number = total_parts = None
        if handler.headers.get("Content-Type")=="application/json":
            length=int(handler.headers.get("Content-Length","0"))
            if not 0 < length <= 4*1024*1024:
                return handler.send_error(413)
            visit=json.loads(handler.rfile.read(length))
            if not isinstance(visit,dict) or not all(isinstance(visit.get(k),str) for k in ("part","label")):
                return handler.send_error(400)
            part,stage=visit["part"],visit["label"]
            active=visit.get("active",True)
            if type(active) is not bool:
                return handler.send_error(400)
            part_number, total_parts = visit.get("partNumber"), visit.get("totalParts")
            if part_number is not None or total_parts is not None:
                if (type(part_number) is not int or type(total_parts) is not int
                        or not 1 <= part_number < 2**31 or not 1 <= total_parts < 2**31):
                    return handler.send_error(400)
        con.execute("BEGIN IMMEDIATE")
        if not con.execute("SELECT 1 FROM leases WHERE job=? AND token=? AND expires>?",(key,lease,time.time())).fetchone():
            return handler.send_error(409)
        if handler.headers.get("X-Element-Visit")=="1":
            reporting.record_element(con,key,stage,part)
        con.execute("INSERT INTO events(job,message,source) VALUES(?,?,'runner')",(key,f"{stage} [{part}]"))
        if active:
            con.execute("UPDATE jobs SET stage=? WHERE id=?",(stage,key))
            reporting.begin_step(key,lease,part,stage,total_parts=total_parts,part_number=part_number)
        con.commit()
        return handler.reply(True)
    if handler.path in ("/node/progress", "/node/step-info"):
        length=int(handler.headers.get("Content-Length","0"))
        limit = 4096 if handler.path == "/node/progress" else 4*1024*1024
        if not 0 < length <= limit:
            return handler.send_error(413)
        update=json.loads(handler.rfile.read(length))
        if not isinstance(update,dict) or not isinstance(update.get("part"),str):
            return handler.send_error(400)
        if handler.path == "/node/progress":
            if not reporting.valid_step_percent(update.get("percent")):
                return handler.send_error(400)
            reporting.update_step(key,lease,update["part"],update["percent"])
        else:
            name, value = update.get("name"), update.get("value")
            steps, expiry = update.get("steps", 1), update.get("expiry")
            if not isinstance(name,str) or type(steps) is not int or not -(2**31) <= steps < 2**31:
                return handler.send_error(400)
            if expiry is not None and (type(expiry) not in (int,float) or not -1e12 <= expiry <= 1e12):
                return handler.send_error(400)
            try:
                json.dumps(value, allow_nan=False)
            except (ValueError, RecursionError):
                return handler.send_error(400)
            reporting.update_step_info(key,lease,update["part"],name,value,steps,expiry)
        return handler.reply(True)
    if handler.path == "/node/beat":
        con.execute("UPDATE leases SET expires=? WHERE token=?", (time.time()+TTL,lease))
        con.execute("UPDATE nodes SET seen=? WHERE name=?", (time.time(),node))
        con.commit()
        return handler.reply(True)
    if handler.path not in ("/node/result", "/node/no-output", "/node/fail"):
        return handler.send_error(404)
    outcome_log = []
    if (handler.headers.get(POLLING_LOG_EVENTS) == "1" and handler.headers.get(POLLING_LOG_JOB) == key
            and (outcome_wire := handler.headers.get(POLLING_LOG_OUTCOME)) is not None):
        try:
            outcome_log = read_polling_outcome(outcome_wire, handler.path.rsplit("/", 1)[-1])
        except (ValueError, RecursionError):
            return handler.send_error(400)
    missing_source = draftboard.source_consumed(con, key)
    if missing_source and handler.path != "/node/fail":
        return handler.send_error(409, draftboard.MISSING_SOURCE)
    temp = None
    no_output = handler.path == "/node/no-output"
    missing_result = None
    missing_manual_result = None
    optimization = None
    folder_output_bytes = None
    working_output_bytes = None
    shell_edited_size = None
    shell_original_size = None
    tagged_source_size = None
    shell_scratch = None
    manual_scratch = False
    current_original_size = None
    failed_folder = None
    cleanup_failure_size = None
    publishing = contextlib.ExitStack()
    settings = con.execute("SELECT settings FROM agent_lease_files WHERE token=?",(lease,)).fetchone()
    lease_settings = json.loads(settings[0]) if settings else {}
    warnings = []
    moved_scratch = None
    draftboard_published = False
    publishing.enter_context(agent_workspace.using(lease_settings,warnings.append))
    try:
        scratch = None
        context = None
        encoded = handler.headers.get(RUNNER_CONTEXT_HEADER, "")
        if encoded and len(encoded) <= RUNNER_CONTEXT_LIMIT:
            try:
                context = native_javascript.read_runner_context(json.loads(unquote(encoded)))
            except (ValueError, RecursionError):
                pass
        if handler.path == "/node/fail" and context:
            try:
                archive = None
                if handler.headers.get("X-Flow-Runner-Scratch") == "1":
                    count = handler.headers.get("Content-Length", "")
                    if not count.isascii() or not count.isdecimal() or len(count) > 19:
                        raise ValueError("Invalid runner scratch transfer length")
                    remaining = int(count)
                    archive = publishing.enter_context(tempfile.TemporaryFile())
                    while remaining:
                        chunk = handler.rfile.read(min(remaining, 1024*1024))
                        if not chunk:
                            raise ValueError("Incomplete runner scratch transfer")
                        archive.write(chunk)
                        remaining -= len(chunk)
                scratch = agent_workspace.stage_script_scratch(publishing, folder, archive)
            except (OSError, ValueError) as error:
                warnings.append(f"Could not prepare runner scratch: {error}")
        definition = None
        if (current_size := handler.headers.get(MANUAL_ORIGINAL_BYTES)) is not None:
            if not verified_manual_source(con, key):
                raise ValueError("Unexpected manual original size")
            current_original_size = shell_size_field(current_size)
        if handler.path == "/node/result":
            row = con.execute("SELECT steps FROM jobs WHERE id=?",(key,)).fetchone()
            if not row:
                return handler.send_error(409)
            definition = json.loads(row[0])
            name = Path(unquote(handler.headers["X-Filename"])).name
            remaining = int(handler.headers["Content-Length"])
            if (linked_size := handler.headers.get("X-Linked-Folder-Output-Bytes")) is not None:
                if (not linked_size.isascii() or not linked_size.isdecimal() or len(linked_size) > 19
                        or not 0 <= int(linked_size) < 2**63):
                    raise ValueError("Invalid linked folder output size")
                folder_output_bytes = int(linked_size)
            if (working_size := handler.headers.get("X-Working-Output-Bytes")) is not None:
                if (not working_size.isascii() or not working_size.isdecimal() or len(working_size) > 19
                        or not 0 <= int(working_size) < 2**63 or remaining > 1):
                    raise ValueError("Invalid reported working file size")
                working_output_bytes = int(working_size)
            shell_sizes = (handler.headers.get("X-Shell-Edited-Output-Bytes"),
                           handler.headers.get("X-Shell-Original-Bytes"))
            if any(value is not None for value in shell_sizes):
                if not native_shell.has_posix_command(definition):
                    raise ValueError("Invalid Shell working file size")
                shell_edited_size, shell_original_size = (None if value is None else shell_size_field(value)
                                                           for value in shell_sizes)
            if (logical := handler.headers.get("X-Logical-Working-File")) is not None:
                path, length = logical_working_receipt(logical)
                expected_size = remaining if shell_edited_size is None else shell_edited_size
                shell_result = any(native_shell.command_nodes(definition))
                manual_scratch = not shell_result and bool(verified_manual_source(con, key))
                if ((not shell_result and not manual_scratch) or handler.headers.get("X-Published-Working-File")
                        or native_files.reported_file_path(path).name != name or length != expected_size):
                    raise ValueError("Invalid worker scratch result")
                shell_scratch = path, length
            optimization=json.loads(handler.headers.get("X-Optimization","null"))
            if optimization is not None:
                required = {"encoder", "width", "height", "evaluations", "vmaf", "quality"}
                optional = {"elapsed_seconds", "estimated_size_percent", "forced"}
                if not isinstance(optimization, dict) or not required <= optimization.keys() <= required | optional:
                    raise ValueError("Invalid optimization measurement")
            visited = handler.headers.get("X-Library-Output","0")
            if visited not in ("0","1"):
                raise ValueError("Invalid library-output status")
            if not name or remaining < 0:
                raise ValueError("Invalid result")
            destination = folder
            if draftboard.upload_plan(definition):
                destination = Path(publishing.enter_context(tempfile.TemporaryDirectory(dir=data, prefix=".draftboard-result-")))
            with tempfile.NamedTemporaryFile(dir=destination,delete=False) as f:
                temp = Path(f.name)
                while remaining:
                    chunk = handler.rfile.read(min(remaining,1024*1024))
                    if not chunk:
                        raise ValueError("Incomplete result")
                    f.write(chunk)
                    remaining -= len(chunk)
            status, stage = "Complete", ""
        elif no_output:
            if handler.headers.get("Transfer-Encoding") or handler.headers.get("Content-Length") != "0":
                return handler.send_error(400, "A completion without output has an empty request body")
            part = handler.headers.get("X-Restored-Original-Part")
            size = handler.headers.get("X-Restored-Original-Last-Size")
            if part is None and size is None:
                part = handler.headers.get("X-Restored-Comic-Part")
                size = handler.headers.get("X-Restored-Comic-Last-Size")
            if size is not None and (not part or not size.isascii() or not size.isdecimal() or len(size) > 19):
                raise ValueError("Invalid last working-file size")
            if part:
                from library_output import restored_original_report

                missing_result = restored_original_report(con, data, key, part, None if size is None else int(size))
            if (logical := handler.headers.get("X-Logical-Working-File")) is not None:
                if part:
                    raise ValueError("Invalid logical working file result")
                missing_result = logical_working_receipt(logical)
            if (original := handler.headers.get("X-Shell-Original-Bytes")) is not None:
                plan = con.execute("SELECT steps FROM jobs WHERE id=?", (key,)).fetchone()
                if not (missing_result and plan and native_shell.has_posix_command(json.loads(plan[0]))):
                    raise ValueError("Invalid Shell original file size")
                shell_original_size = shell_size_field(original)
            name, status, stage = "", "Complete", runner.NO_OUTPUT_STAGE
        else:
            name, status = "", "Failed"
            stage = draftboard.MISSING_SOURCE if missing_source else unquote(handler.headers.get("X-Error", "Processing failed"))[:1200]
            if not missing_source and handler.headers.get(MISSING_MANUAL_SOURCE) == "1" and verified_manual_source(con, key):
                source = libraries.original_name(con, key, "")
                warnings.append(f"Warning: Library file does not exist. Not running on server: {source}")
                missing_manual_result = (source, 0)
                stage = ""
        processed = status, stage
        measured=reporting.measure_media(folder/"input",temp)
        publication = None
        thumbnails = None
        terminal = None
        if temp and not draftboard.storage_expired(con, key):
            try:
                relative = unquote(handler.headers.get("X-Formula-Folder",""))
                if relative and not (isinstance(definition,dict) and definition.get("formulaDocument")):
                    raise ValueError("Unexpected formula output folder")
                header = handler.headers.get("X-Terminal-Library-Output")
                if header is not None:
                    if visited != "1" or relative or handler.headers.get("X-Published-Working-File"):
                        raise ValueError("Conflicting terminal Library Output result")
                    terminal = library_output.read_terminal_handoff(unquote(header), definition)
                thumbnails = draftboard_extras.prepare(publishing, temp, name, definition, measured,
                                                lambda: queue_controls.stopped(con,key), warnings)
                publication = draftboard_output.prepare(publishing,con,key,definition,temp,name)
            except (OSError,ValueError) as error:
                status,stage = "Failed",str(error)
        # Copy to the library before taking the write lock; under the lock the copy is only published.
        staged_delivery = bool(
            status == "Complete" and temp and terminal is None and not draftboard.storage_expired(con, key)
            and runner.should_deliver(definition, visited == "1") and not rehearsal.waits(con, key)
            and not (draftboard_extras.requested(definition) and queue_controls.stopped(con, key))
            and libraries.prestage_delivery(con, key, folder / "output", name, relative, source=temp))
        staged_as = (name, relative) if staged_delivery else None
        con.execute("BEGIN IMMEDIATE")
        if not con.execute("DELETE FROM leases WHERE token=? AND expires>?", (lease,time.time())).rowcount:
            con.rollback()
            if staged_as:
                libraries.discard_prestaged_delivery(con, key, folder / "output", *staged_as)
            return handler.send_error(409)
        expired = draftboard.storage_expired(con, key)
        if expired:
            status, stage = processed
            if stage == f"HTTP Error 404: {draftboard.MISSING_SOURCE}":
                stage = draftboard.MISSING_SOURCE
        elif temp and draftboard_extras.requested(definition) and queue_controls.stopped(con,key):
            name, status, stage = "", "Cancelled", ""
        elif temp:
            temp.replace(folder / "output")
        elif no_output:
            (folder / "output").unlink(missing_ok=True)
        if status == "Complete" and temp and not expired:
            try:
                tagged_original_size = None
                selected_tagged_source = handler.headers.get(audio_source.RESULT_HEADER) == "1"
                if selected_tagged_source or terminal is not None and terminal["original"]:
                    tagged_original_size = audio_source.verified_result(con, data, key, folder / "output")
                if selected_tagged_source:
                    if tagged_original_size is None or terminal is not None and not terminal["original"]:
                        raise ValueError("The tagged audio result differs from the prepared source")
                if terminal is not None and not libraries.has_delivery_checkpoint(con, folder, key):
                    try:
                        name, delivery = library_output.publish_terminal_handoff(
                            con, key, folder / "output", name, terminal, tagged_original=tagged_original_size is not None)
                    except library_output.LibraryCleanupFailure:
                        raise
                    except (OSError, ValueError):
                        failed_folder = (terminal["original"], unquote(handler.headers.get("X-Folder-Selected-Path", "")))
                        raise
                else:
                    delivery = None
                    delivers = runner.should_deliver(definition,visited=="1")
                    if waiting := rehearsal.hold(con, key, folder / "output", name, relative, deliver=delivers):
                        stage = waiting
                    elif delivers:
                        delivery = libraries.deliver(
                            con,key,folder / "output",name,relative,
                            on_publish=draftboard_extras.for_library(thumbnails, warnings))
                if delivery:
                    con.execute("INSERT INTO events(job,message) VALUES(?,?)",(key,delivery))
                if publication:
                    con.execute("INSERT INTO events(job,message) VALUES(?,?)",(key,publication.commit(con,key)))
                    name = publication.filename
                draftboard_extras.commit(thumbnails, folder / "output", publication, warnings)
                if not delivery and not publication:
                    published_path = unquote(handler.headers.get("X-Published-Working-File", ""))
                    if tagged_original_size is not None:
                        facts = libraries.job_provenance(con, key)
                        original = library_output.verified_retained_original(facts, folder / "output")
                        if original and published_path in ("", str(original)):
                            published_path = str(original)
                            tagged_source_size = tagged_original_size
                    libraries.report_published_output(con, key, published_path, name, manual_selection=True,
                                                      published_snapshot=folder / "output",
                                                      reported_path=unquote(handler.headers.get("X-Reported-Working-File", "")))
                    if shell_scratch:
                        missing_result = shell_scratch
                draftboard_published = draftboard.mark_result(con, key, definition, folder, name, "" if publication else relative)
            except (OSError,ValueError) as exc:
                status,stage = "Failed",str(exc)
                if isinstance(exc, library_output.LibraryCleanupFailure):
                    cleanup_failure_size = exc.final_size
        if (status == "Failed" and not expired and not queue_controls.stopped(con, key)
                and (again := job_retries.postpone(con, key, stage))):
            name, status, stage = "", "Queued", again
        explicit_failure = None
        denied_copy = None
        command_failure = None
        failure_receipt = None
        flac_format_failure = None
        saved_script_failure = handler.headers.get("X-Saved-Script-Failure") == "1"
        if status == "Failed" and handler.path == "/node/fail" and handler.headers.get("X-Native-Failure") in ("0","1"):
            if wire := handler.headers.get("X-Fail-Flow"):
                try:
                    part, reason, selected, final_size = json.loads(unquote(wire))
                except (ValueError, TypeError):
                    pass
                else:
                    if isinstance(part, str) and isinstance(reason, str):
                        failure_receipt = part, reason, selected, final_size
                        if not reason and stage == "Flow failed" and not saved_script_failure:
                            flac_format_failure = failed_flac_sample_format(con, key, part)
                        if reason == stage and not saved_script_failure:
                            command_failure = reporting.failed_command_output(con, key, part, reason)
                            if not command_failure:
                                denied_copy = deferred_copy_failure(con, key, folder, failure_receipt)
            if command_failure and (size := handler.headers.get("X-Shell-Original-Bytes")) is not None:
                shell_original_size = shell_size_field(size)
            explicit_failure = command_failure or denied_copy or flac_format_failure or reporting.failed_native_element(
                con, key, stage, saved_script=saved_script_failure)
            if not explicit_failure and (part := unquote(handler.headers.get("X-Missing-Goto-Part", ""))[:128]):
                from agent_flow_plans import missing_goto_parts
                from interchange import MISSING_GOTO_REASON

                queued, = con.execute("SELECT steps FROM jobs WHERE id=?", (key,)).fetchone()
                if stage == MISSING_GOTO_REASON and (node := missing_goto_parts(json.loads(queued)).get(part.casefold())):
                    explicit_failure = node.get("Name") or node.get("label") or elements.short("flow.goto")
            if explicit_failure:
                con.execute("UPDATE jobs SET stage=? WHERE id=?", (explicit_failure,key))
        con.execute("UPDATE jobs SET result=?,status=?,stage=? WHERE id=?", (name,status,stage,key))
        if status == "Failed" and context:
            moved_scratch = failure_flows.bind_script_context(con, key, context, staged=scratch)
        reporting.clear_step(key,lease)
        for message in warnings:
            job_events.append(con, key, message, "runner")
        if status == processed[0] == "Failed":
            draftboard.record_runner_failure(con, key, processed[1])
        con.execute("INSERT INTO events(job,message) VALUES(?,?)", (key,stage or status))
        if status=="Complete" and optimization:
            con.execute("UPDATE report_jobs SET optimization=? WHERE job=?",(json.dumps(optimization),key))
        reporting.record_sizes(con,key,folder,measured,folder_output_bytes=folder_output_bytes,
                               working_output_bytes=working_output_bytes,
                               shell_edited_size=shell_edited_size, shell_original_size=shell_original_size,
                               current_original_size=current_original_size, tagged_source_size=tagged_source_size)
        if status == "Complete":
            public_statistics.request_storage_sync(con)
        if status == "Failed":
            if handler.path == "/node/fail" and (wire := handler.headers.get("X-Failed-Folder-Output")):
                try:
                    part, original, selected = json.loads(unquote(wire))
                except (ValueError, TypeError):
                    pass
                else:
                    if (isinstance(part, str) and type(original) is bool
                            and con.execute("""SELECT 1 FROM node_results
                                WHERE job=? AND part=? AND output=-1 AND node_uid=?
                                  AND attempt=(SELECT attempt FROM report_jobs WHERE job=?)""",
                                            (key,part,"library.deliver",key)).fetchone()):
                        failed_folder = (original, selected)
            if cleanup_failure_size is not None:
                reporting.record_folder_failure(con, key, cleanup_failure_size, stage)
            elif failed_folder is not None:
                library_output.failed_folder_working(con,key,folder,*failed_folder,stage=stage)
        fail_flow = None
        if command_failure:
            _, reason, selected, final_size = failure_receipt
            failure_flows.record_command_output_failure(con, key, reason, selected, final_size)
        elif denied_copy:
            _, reason, selected, final_size = failure_receipt
            fail_flow = reason, selected, final_size, False
        elif explicit_failure and failure_receipt:
            from graph import MissingChecksumInput
            from interchange import CHECKSUMS, FAIL
            from native_files import MISSING_DESTINATION_REASONS
            from native_media import REPORTED_FAILURE_NODES

            part, reason, selected, final_size = failure_receipt
            if saved_script_failure:
                if reason == stage and reporting.failed_native_element(
                        con, key, stage, saved_script=True, script_part=part):
                    fail_flow = reason, selected, final_size, False
            else:
                failed = con.execute("""SELECT node_uid FROM node_results
                    WHERE job=? AND part=? AND output=-1
                      AND attempt=(SELECT attempt FROM report_jobs WHERE job=?)
                    ORDER BY rowid DESC LIMIT 1""", (key, part, key)).fetchone()
                if failed:
                    kind, = failed
                    missing_working = (kind in CHECKSUMS and type(final_size) is int and final_size == 0
                                       and isinstance(selected, str)
                                       and reason == MissingChecksumInput.message(selected)[:1200])
                    reported_kind = (kind in REPORTED_FAILURE_NODES
                                     or flac_format_failure
                                     or missing_working
                                     or reporting.failed_working_file_selection(kind, reason)
                                     or MISSING_DESTINATION_REASONS.get(kind) == reason)
                    if kind == FAIL or reported_kind and stage == (reason or "Flow failed"):
                        if flac_format_failure:
                            queued_snapshot = folder / "input"
                            if (handler.headers.get("X-Native-Failure") == "1"
                                    and audio_source.current_watched_generation(con, key)
                                    and queued_snapshot.is_file()):
                                final_size = queued_snapshot.stat().st_size
                        fail_flow = reason, selected, final_size, missing_working
        if fail_flow is not None:
            reason, selected, final_size, missing_working = fail_flow
            failure_flows.record_explicit_failure(con,key,reason,
                retained=handler.headers.get("X-Native-Failure") == "1",path=selected,size=final_size,
                missing_working=missing_working)
            if drop_retention.owned_upload(con, data, key):
                drop_retention.retain_failed_publication(con, data, key, selected)
        elif explicit_failure and not command_failure and handler.headers.get("X-Native-Failure") == "1":
            failure_flows.record_retained_source(con,key)
        reporting.record_missing_result(con, key, missing_manual_result or missing_result,
                                        recover_selection=missing_manual_result is None and not manual_scratch,
                                        confirmed_selection=no_output and status == "Complete"
                                        and completed_mapped_script_selection(con, key, missing_result, lease_settings))
        if handler.headers.get(POLLING_LOG_JOB) == key:
            for message in outcome_log:
                job_events.append(con, key, message + " [Runner]", "runner")
            job_events.retain_native_polling_completion(con, key, polling_log_executor(lease))
        clean_audio = audio_source.finished(con, data, key)
        con.commit()
        if staged_as and status != "Complete":
            libraries.discard_prestaged_delivery(con, key, folder / "output", *staged_as)
        if clean_audio:
            audio_source.clear(data, key)
        moved_scratch = None
        if draftboard_published:
            draftboard.reap_sources(con, data, key)
        if expired:
            draftboard.reap_expired(con, data, key)
        return handler.reply(True)
    finally:
        if moved_scratch is not None:
            shutil.rmtree(moved_scratch, ignore_errors=True)
        publishing.close()
        if temp:
            temp.unlink(missing_ok=True)


def publish_library_output(handler, con, data, key, folder, lease):
    if handler.headers.get("Transfer-Encoding"):
        return handler.send_error(400, "Library Output requires a content length")
    length = handler.headers.get("Content-Length", "")
    name = unquote(handler.headers.get("X-Filename", ""))
    if (not length.isascii() or not length.isdecimal() or len(length) > 19
            or not native_files.leaf(name) or len(name) > 255):
        return handler.send_error(400, "Invalid Library Output file")
    row = con.execute("SELECT steps FROM jobs WHERE id=? AND status='Running'", (key,)).fetchone()
    if not row or not library_output.remote_output_options(con, data, key):
        return handler.send_error(403, "Library Output is outside the allowed File Server paths")
    try:
        visit = library_output.read_output_handoff(
            unquote(handler.headers.get("X-Library-Output", "")), json.loads(row[0]), terminal=False)
    except ValueError as error:
        return handler.send_error(400, str(error))
    with tempfile.TemporaryDirectory(dir=folder, prefix=".library-output-upload-") as temporary:
        staged = Path(temporary) / "output"
        digest = hashlib.sha256()
        remaining = int(length)
        with staged.open("xb") as output:
            while remaining:
                chunk = handler.rfile.read(min(remaining, 1024 * 1024))
                if not chunk:
                    return handler.send_error(400, "Incomplete Library Output file")
                output.write(chunk)
                digest.update(chunk)
                remaining -= len(chunk)
        with con:
            con.execute("BEGIN IMMEDIATE")
            active = con.execute("""SELECT 1 FROM leases l JOIN jobs j ON j.id=l.job
                                    WHERE l.job=? AND l.token=? AND l.expires>? AND j.status='Running'""",
                                 (key, lease, time.time())).fetchone()
            if (not active or queue_controls.stopped(con, key)
                    or not reporting.active_visit(key, lease, visit["part"], visit["visit"])):
                return handler.send_error(409, "The Library Output attempt is no longer active")
            scope = library_output.remote_output_options(con, data, key)
            if not scope:
                return handler.send_error(403, "Library Output is outside the allowed File Server paths")
            file_settings = con.execute("SELECT settings FROM agent_lease_files WHERE token=?", (lease,)).fetchone()
            try:
                with agent_workspace.using(json.loads(file_settings[0]) if file_settings else {}, lambda _: None):
                    result = library_output.publish_remote_visit(
                        con, key, folder, staged, name, digest.hexdigest(), visit, *scope)
            except library_output.LibraryCleanupFailure as error:
                result = {"error":error.reported_reason}
            except (OSError, ValueError) as error:
                result = {"error":str(error)}
    return handler.reply(result)


def reap(con):
    queue_controls.expire_script_aborts(con)
    now = time.time()
    expired = "expires<=?"
    for job,token in con.execute(f"SELECT job,token FROM leases WHERE {expired}", (now,)).fetchall():
        removed = con.execute(f"DELETE FROM leases WHERE job=? AND token=? AND {expired}", (job,token,now))
        if removed.rowcount:
            reporting.clear_step(job,token)
            con.execute("""UPDATE jobs SET status='Queued',stage='' WHERE id=?
                AND NOT EXISTS (SELECT 1 FROM leases WHERE job=?)""", (job,job))
    con.execute("DELETE FROM agent_preflight WHERE expires<=?",(now,))


def needs_remote_input(source):
    path = native_files.mapped_source_path(source)
    return not (path.is_absolute() and path.exists())


def verified_regular_source(facts):
    return bool(facts and facts.get("signature") and facts.get("directories") and facts.get("input_type") != "folder")


def verified_manual_source(con, key):
    facts = libraries.job_provenance(con, key)
    if verified_regular_source(facts) and libraries.manual_file_source(con, key):
        return facts
    return None


def requires_manual_source_check(job, name):
    if not verified_regular_source(job.get("provenance")):
        return False
    path = Path(job.get("source_name") or name)
    try:
        return not path.is_absolute() or not path.is_file()
    except OSError:
        return True


def deferred_copy_failure(con, job, folder, receipt):
    part, reason, path, size = receipt
    if (not isinstance(path, str) or not path or type(size) is not int or not 0 <= size < 2**63
            or reason != native_files.UnreadableCopySource.message(path)[:1200] or (folder / "input").is_file()):
        return None
    node = con.execute("""SELECT n.node_name FROM node_results n
        JOIN report_jobs r ON r.job=n.job AND r.attempt=n.attempt
        JOIN job_sources s ON s.job=n.job JOIN library_queue q ON q.job_id=n.job
        WHERE n.job=? AND n.part=? AND n.output=-1 AND n.node_uid=?
          AND s.path=? AND s.relative<>'' AND json_extract(s.source_times,'$.access_deferred')=1
          AND r.input_bytes=? ORDER BY n.rowid DESC LIMIT 1""", (job, part, native_files.COPY, path, size)).fetchone()
    if node:
        return node[0] or elements.short("file.copy")


def remember_mapped_script_selection(con, job, lease, report):
    from agent_flow_plans import queued_native_documents
    from interchange import PATTERN_REPLACE

    rename = report.get("action") == file_properties.MAPPED_SCRIPT_RENAME
    part, visit, paths = (report.get(key) for key in ("name", "visit", "value"))
    if (not isinstance(part, str) or type(visit) is not int
            or not isinstance(paths, list) or len(paths) != (3 if rename else 2)
            or not all(isinstance(path, str) and 0 < len(path) <= 4096 for path in paths)
            or not reporting.active_visit(job, lease, part, visit)):
        return False
    row = con.execute("SELECT settings FROM agent_lease_files WHERE token=?", (lease,)).fetchone()
    settings = json.loads(row[0]) if row else {}
    rules = settings.get("windowsPathMappings")
    logical, physical = paths[:2]
    if not rules or native_files.windows_mapped_server_path(physical, rules=rules) != logical:
        return False
    if rename and (paths[2] == logical or not completed_mapped_script_selection(con, job, (paths[2],), settings)):
        return False
    plan, = con.execute("SELECT steps FROM jobs WHERE id=?", (job,)).fetchone()
    plan = json.loads(plan)
    for document in queued_native_documents(plan):
        for node in document.get("steps", ()):
            if node.get("id") != part:
                continue
            kind = node.get("element")
            if rename:
                if kind != PATTERN_REPLACE:
                    return False
            else:
                script = native_javascript.saved_document(kind, plan.get("scriptBundle"))
                model = node.get("settings") or {}
                if not (kind == native_javascript.INLINE and native_javascript.inline_node({"native": kind, "model": model})
                        or script and script.get("language", 0) == 0):
                    return False
            settings["scriptSelection"] = {"part": part, "path": logical, "rename": rename}
            con.execute("UPDATE agent_lease_files SET settings=? WHERE token=?", (json.dumps(settings), lease))
            return True
    return False


def completed_mapped_script_selection(con, job, result, settings):
    selection = settings.get("scriptSelection")
    if not result or not selection or result[0] != selection["path"]:
        return False
    rows = reporting.node_results(con, job)
    executed = next((row["output"] for row in reversed(rows) if row["step"] == selection["part"]), None)
    return type(executed) is int and (executed == 1 if selection.get("rename") else executed >= 0)


def logical_working_receipt(wire):
    record = json.loads(unquote(wire))
    if not isinstance(record, list) or len(record) != 2:
        raise ValueError("Invalid logical working file result")
    path, length = record
    if not valid_reported_working_file(path) or type(length) is not int or not 0 <= length < 2**63:
        raise ValueError("Invalid logical working file result")
    return path, length


def shell_size_field(value):
    if not value.isascii() or not value.isdecimal() or len(value) > 19 or not 0 <= int(value) < 2**63:
        raise ValueError("Invalid Shell working file size")
    return int(value)


def changed_shell_input(con, key, stack):
    """Snapshot a current regular source for a Shell worker that must transfer it."""
    import library_inputs

    plan = con.execute("SELECT steps FROM jobs WHERE id=?", (key,)).fetchone()
    if not plan or not native_shell.has_posix_command(json.loads(plan[0])):
        return None
    facts = libraries.job_provenance(con, key)
    if not facts or not facts.get("signature") or facts.get("input_type") == "folder":
        return None
    try:
        root = Path(facts["root"])
        parts = native_files.relative_parts(facts["relative"])
        identities = facts.get("directories") or ()
        if (not root.is_absolute() or len(identities) != len(parts)
                or str(root.joinpath(*parts)) != libraries.original_name(con, key, "")):
            return None
        base = stack.enter_context(library_inputs.parent_directory(root))
        parent = native_files.verified_source_directories(base, parts[:-1], identities, stack)[-1]
        source = stack.enter_context(library_inputs.open_file(parent, parts[-1]))
        return changed_original_snapshot(stack, source, facts)
    except (OSError, ValueError):
        return None


def changed_original_snapshot(stack, reader, facts):
    initial = os.fstat(reader.fileno())
    if native_files.signature(initial) == facts["signature"]:
        return None
    snapshot = stack.enter_context(tempfile.TemporaryFile())
    native_files.copy_original_snapshot(reader, snapshot, initial)
    snapshot.seek(0)
    return snapshot


def stage_worker_input(request, job, workspace, lease):
    name = job["name"]
    src = workspace / "input"
    source_times = job.get("source_times")
    if source_times and "access_deferred_size" in source_times:
        size = source_times["access_deferred_size"]
        if type(size) is not int or not 0 <= size < 2**63:
            raise ValueError("Invalid deferred library source size")
        return None, None, source_times
    original_size = None
    downloaded_input = None
    headers = {}
    shell = native_shell.has_posix_command(job["steps"]) and not job.get("drop_context")
    if shell:
        headers["X-Shell-Current-Input"] = "1"
    if requires_manual_source_check(job, name):
        headers[REQUIRE_MANUAL_SOURCE] = "1"
    with contextlib.ExitStack() as staging:
        local = (native_files.open_original_stream(staging, job["provenance"])
                 if job.get("manual_source") and not shell else None)
        if local:
            headers[READ_MANUAL_SOURCE_LOCALLY] = "1"
        response = staging.enter_context(request("input", **lease, **headers))
        if local and response.headers.get(READ_MANUAL_SOURCE_LOCALLY) == "1":
            reader = local[2]
            info = os.fstat(reader.fileno())
            with src.open("xb") as destination:
                native_files.copy_original_snapshot(reader, destination, info)
            original_size = info.st_size
            source_times = native_files.original_snapshot_times(reader, info)
        else:
            if (not shell and response.headers.get(VERIFIED_MANUAL_SOURCE) == "1"
                    and native_files.leaf(name)):
                downloads = workspace / "download"
                downloads.mkdir()
                downloaded_input = src = downloads / name
            with src.open("xb") as destination:
                shutil.copyfileobj(response, destination)
    if job.get("drop_output") and source_times:
        native_files.set_filedrop_dates(src, source_times)
    return downloaded_input, original_size, source_times


def monitors_lease_during_processing(steps):
    if not isinstance(steps, dict):
        return False
    from native_builder import OPTIMIZED, OPTIMIZED_MANUAL
    plans = steps["definitions"].values() if "definitions" in steps else (steps,)
    return bool(native_shell.required_capabilities(steps)) or any(
               node.get("native") in (OPTIMIZED, OPTIMIZED_MANUAL) or node.get("native") in native_shell.SCRIPT_TYPES
               for plan in plans if isinstance(plan, dict) for node in plan.get("nodes", ()))


class PollingLogRelay:
    """Deliver the Polling view on its own stream while the runner log stays durable."""

    def __init__(self, request, scope):
        self.request = request
        self.scope = scope
        self.messages = SimpleQueue()
        self.finished = threading.Event()
        self.thread = threading.Thread(target=self.deliver, name="polling-log-relay", daemon=True)
        self.thread.start()

    def send(self, payload):
        if not self.finished.is_set():
            self.messages.put(payload)

    def event(self, part, message, *, outcome=False):
        payload = {"part": part, "message": message}
        if outcome:
            payload["outcome"] = True
        self.send(json.dumps(payload, ensure_ascii=False).encode())

    def deliver(self):
        try:
            while (payload := self.messages.get()) is not None:
                with self.request("log-relay", payload, timeout=3, **self.scope):
                    pass
        except urllib.error.HTTPError as response:
            response.close()
        except OSError:
            pass
        finally:
            self.finished.set()

    def close(self):
        self.messages.put(None)
        self.thread.join()


def work(server, node, token, once, shutdown=None, capacity=None):
    def request(path, payload=b"", *, timeout=60, **headers):
        req = urllib.request.Request(server.rstrip("/")+"/node/"+path, data=payload,
            headers={"Authorization":"Bearer "+token,"X-Node":quote(node),**headers}, method="POST")
        return urllib.request.urlopen(req, timeout=timeout)
    def load_mods():
        with request("docker-mods") as response:
            return json.load(response)

    def retire_script(lease):
        try:
            with request("script-retired", timeout=5, **lease):
                pass
        except urllib.error.HTTPError as response:
            response.close()
        except OSError:
            pass

    shutdown = shutdown or threading.Event()
    polling_started = time.monotonic()
    host = agents.host_information()
    claim_headers = {"X-Media-Connections":"1", "X-Plugin-Settings":"1", "X-Job-Resources":"1", "X-Workshop-Settings":"1", "X-Agent-Uid":agents.agent_uid(node,os.environ.get("NOCTIFLUX_AGENT_UID")),
                     "X-Noctiflux-Version":maintenance.VERSION,
                     "X-Agent-OS":str(host["operatingSystem"]),"X-Agent-Arch":str(host["architecture"]),
                     "X-Agent-Preflight":"1","X-Agent-Native-Checks":"1","X-Agent-Workspace":"1",
                     source_recovery.HEADER:"1",source_recovery.REPLACEMENT_HEADER:"1",
                     source_recovery.RECHECK_HEADER:"1",
                     source_recovery.FOLDER_HEADER:"1",source_recovery.PRUNE_HEADER:"1",source_recovery.TREE_HEADER:"1",source_recovery.CONDITIONAL_TREE_HEADER:"1",
                     native_shell.HEADER:"1",native_shell.SAVED_HEADER:"1",
                     native_javascript.PARAMETER_HEADER:"1",native_javascript.SCOPE_HEADER:"1",
                     native_javascript.IMPORT_HEADER:"1",native_javascript.DYNAMIC_HEADER:"1",
                     agent_preflight.SYSTEM_MODULE_HEADER:"1", DEFERRED_LIBRARY_SOURCE:"1"}
    if capacity:
        claim_headers["X-Agent-Runners"] = str(capacity)
    claim_headers["X-Linked-Folder-Metrics"] = "1"
    claim_headers["X-Linked-Folder-Inputs"] = "1"
    claim_headers[recycle_bin.HEADER] = "1"
    claim_headers[rehearsal.HEADER] = "1"
    claim_headers[audio_source.CAPABILITY] = "1"
    if os.name == "nt":
        claim_headers["X-Native-Windows-Source-Folders"] = "1"
        claim_headers["X-Native-Windows-Source-Links"] = "1"
    claim_headers.update({POLLING_LOG_RELAY: "1", POLLING_LOG_EVENTS: "1", POLLING_LOG_OUTCOME: "1"})
    while not shutdown.is_set():
        offset = datetime.now().astimezone().utcoffset()
        if offset is not None:
            claim_headers["X-Agent-Offset"] = str(int(offset.total_seconds()) // 60)
        try:
            with request("claim", **claim_headers) as response:
                job = json.load(response)
            if job and (check := job.get("preflight")):
                def preflight_cache(message):
                    body = json.dumps(message).encode()
                    with request("preflight-cache", body, timeout=5, **{"X-Preflight-Token": check["token"]}) as response:
                        return json.load(response)

                def preflight_notification(message):
                    body = json.dumps(message, ensure_ascii=False).encode()
                    with request("preflight-notification", body, timeout=5,
                                 **{"X-Preflight-Token":check["token"]}) as response:
                        return json.load(response)

                verdict = agent_preflight.evaluate(check, cache_access=preflight_cache,
                    notification_access=preflight_notification if check.get("notificationAccess") else None)
                with request("claim",json.dumps(verdict,ensure_ascii=False).encode(),**claim_headers,**{"X-Preflight-Token":check["token"]}) as response:
                    job = json.load(response)
        except (OSError, urllib.error.URLError) as exc:
            if once or isinstance(exc, urllib.error.HTTPError) and exc.code < 500:
                raise
            shutdown.wait(3)
            continue
        if job:
            lease = {"X-Lease":job["lease"]}
            log_relay = None
            relay_step_logs = False
            if relay_job := job.get("polling_log_job"):
                lease[POLLING_LOG_JOB] = relay_job
                log_relay = PollingLogRelay(request, dict(lease))
                relay_step_logs = job.get("polling_log_events") is True
                if relay_step_logs:
                    lease[POLLING_LOG_EVENTS] = "1"
            run_started = time.monotonic_ns()
            runner_input_bytes = None
            outcome_progress_sent = False

            def report_terminal(route, payload=b"", *, headers, timeout=60, output_bytes=None):
                nonlocal outcome_progress_sent
                terminal_message = None
                if log_relay is not None and job.get("polling_log_outcome") is True:
                    measurements = [time.monotonic_ns() - run_started, runner_input_bytes, output_bytes]
                    *progress, terminal_message = polling_outcome_logs(route, measurements)
                    if not outcome_progress_sent:
                        for message in progress:
                            log_relay.event("Runner", message, outcome=True)
                        outcome_progress_sent = True
                    headers = {**headers, POLLING_LOG_OUTCOME: json.dumps(measurements, separators=(",", ":"))}
                with request(route, payload, timeout=timeout, **lease, **headers):
                    pass
                if terminal_message is not None:
                    # Relay the terminal status when the server accepts the reported outcome.
                    log_relay.event("Runner", terminal_message, outcome=True)

            stop = threading.Event()
            script_active = threading.Event()
            script_aborting = threading.Event()
            heartbeat_wake = threading.Event()
            monitored = monitors_lease_during_processing(job["steps"])
            beat_interval = 2 if monitored else 20
            script_interval = task_scripts.FLOW_ABORT_POLL_INTERVAL

            def accept_script_abort():
                script_aborting.set()
                stop.set()

            def heartbeat():
                renew_before = time.monotonic() + TTL
                while not stop.is_set():
                    interval = beat_interval
                    if script_active.is_set():
                        interval = script_interval
                        # The status clock belongs to the worker, not the current script.
                        interval -= (time.monotonic() - polling_started) % interval
                    interrupted = heartbeat_wake.wait(interval)
                    heartbeat_wake.clear()
                    if stop.is_set():
                        return
                    if interrupted:
                        continue
                    since = time.monotonic()
                    watching = monitored or script_active.is_set()
                    if watching and since >= renew_before:
                        stop.set()
                        return
                    try:
                        with request("beat", timeout=5 if watching else 60, **lease) as response:
                            result = json.load(response) if job.get("script_abort_receipts") else None
                            if isinstance(result, dict) and result.get("aborting") is True:
                                accept_script_abort()
                                return
                            renew_before = since + TTL
                    except urllib.error.HTTPError as error:
                        if error.code == 409 or watching and error.code in (401, 403):
                            error.close()
                            stop.set()
                            return
                        error.close()
                    except OSError:
                        # One missed beat must not end renewal: the lease would lapse under a running job.
                        pass
            beat = threading.Thread(target=heartbeat,daemon=True)
            beat.start()
            script_context = {}
            script_archive = None
            scratch_issue = None
            current_original_size = None

            def capture_scratch(path, cwd):
                nonlocal script_archive, scratch_issue
                try:
                    script_archive = agent_workspace.snapshot_script_scratch(path, cwd if job.get("failure_scratch_cwd") else None)
                except (OSError, ValueError) as error:
                    scratch_issue = f"Could not preserve runner scratch: {error}"

            try:
                docker_mods.reconcile(load_mods)
                with (agent_workspace.temporary(job.get("temp_path")) as temporary,
                      native_files.agent_mappings(job.get("agent_mappings"), script=job.get("script_mappings"))):
                    workspace = Path(temporary).resolve(strict=True)
                    name = job["name"]
                    downloaded_input, current_original_size, source_times = stage_worker_input(request, job, workspace, lease)
                    if job.get("polling_log_outcome") is True:
                        runner_input_bytes = (source_times or {}).get("access_deferred_size")
                        if runner_input_bytes is None:
                            runner_input_bytes = (downloaded_input or workspace / "input").stat().st_size
                    size_header = {} if current_original_size is None else {MANUAL_ORIGINAL_BYTES: str(current_original_size)}
                    total_parts = runner.declared_parts(job["steps"])
                    part_number = 0
                    current_part = None
                    def trace(part,label,*,active=True):
                        nonlocal part_number, current_part
                        if active:
                            current_part = str(part)
                        part_number += 1
                        if job.get("stage_json"):
                            stage = {"part":part,"label":label,"active":active}
                            if active and total_parts:
                                stage.update(partNumber=part_number,totalParts=total_parts)
                            payload=json.dumps(stage,ensure_ascii=False).encode()
                            headers={"Content-Type":"application/json"}
                        else:
                            payload=b""
                            headers={"X-Part":quote(part),"X-Stage":quote(label)}
                        with request("stage",payload,**lease,**headers,**{"X-Element-Visit":"1"}):
                            pass
                        if relay_step_logs:
                            log_relay.event(part, label)

                    @contextlib.contextmanager
                    def script_function():
                        part = current_part
                        with request("javascript", json.dumps(dict(part=part,active=True)).encode(), **lease):
                            pass
                        script_active.set()
                        heartbeat_wake.set()
                        try:
                            yield
                        finally:
                            try:
                                with request("javascript", json.dumps(dict(part=part,active=False)).encode(), **lease) as response:
                                    if json.load(response).get("aborting") is True:
                                        accept_script_abort()
                            except urllib.error.HTTPError as error:
                                error.close()
                                if error.code != 409:
                                    raise
                                stop.set()
                            finally:
                                script_active.clear()

                    def iterator_visit(part,label):
                        trace(part,label,active=False)
                    def node_result(part,output,depth,duration,uid,name):
                        body=json.dumps(dict(part=str(part),output=output,depth=depth,duration=duration,uid=uid,name=name)).encode()
                        with request("execution",body,**lease):
                            pass
                        if relay_step_logs:
                            log_relay.event(str(part), polling_step_log(output, duration))
                    progress_retry = 0
                    def send_step_update(path, update):
                        nonlocal progress_retry
                        if stop.is_set() or time.monotonic() < progress_retry:
                            return
                        body=json.dumps(update,ensure_ascii=False).encode()
                        try:
                            with request(path,body,timeout=2,**lease):
                                pass
                        except urllib.error.HTTPError as error:
                            if error.code == 409:
                                stop.set()
                            error.close()
                            progress_retry = time.monotonic() + 2
                        except OSError:
                            progress_retry = time.monotonic() + 2
                    def step_progress(part, percent):
                        send_step_update("progress", dict(part=part,percent=percent))
                    def step_info(part,name,value,steps=1,expiry=None):
                        send_step_update("step-info", dict(part=part,name=name,value=value,steps=steps,expiry=expiry))
                    def log_message(part,message):
                        if stop.is_set() and not script_aborting.is_set():
                            return
                        body=json.dumps(dict(part=part,message=message),ensure_ascii=False).encode()
                        try:
                            with request("log",body,**lease):
                                pass
                            if log_relay is not None:
                                log_relay.send(body)
                        except urllib.error.HTTPError as error:
                            if error.code != 409:
                                raise
                            error.close()
                            stop.set()
                    def property_access(action,name,value):
                        if action in public_statistics.RECORD_ACTIONS and not job.get("workflow_statistics"):
                            return None
                        payload = dict(action=action, name=name, value=value)
                        if action == file_properties.MAPPED_SCRIPT_SELECTION:
                            if not job.get("mapped_script_selection"):
                                return None
                            payload["visit"] = part_number
                        elif action == file_properties.MAPPED_SCRIPT_RENAME:
                            if not job.get("mapped_script_rename"):
                                return None
                            payload["visit"] = part_number
                        body=json.dumps(payload).encode()
                        timeout = {"script-cache": 5, file_properties.COMIC_INFO_SOURCE: 300}.get(action, 60)
                        with request("property",body,timeout=timeout,**lease) as response:
                            return json.load(response)
                    def mail_relay(recipients,subject,body):
                        payload=json.dumps(dict(recipients=recipients,subject=subject,body=body)).encode()
                        with request("mail",payload,**lease) as response:
                            return json.load(response)
                    def inline_library_output(working, filename, part, original, rename, previous):
                        visit = dict(part=part, original=original, rename=rename, visit=part_number, previous=previous)
                        with working.open("rb") as source:
                            headers = {"Content-Length":str(os.fstat(source.fileno()).st_size),
                                       "X-Filename":quote(filename), "X-Library-Output":quote(json.dumps(visit))}
                            with request("library-output", source, timeout=600, **lease, **headers) as response:
                                result = json.load(response)
                        if "error" in result:
                            raise ValueError(result["error"])
                        return part_number, result
                    drop_upload = None
                    if job.get("drop_source") and job.get("drop_output"):
                        drop_upload = drop_retention.RemoteUpload(job["drop_source"], job["drop_output"],
                            lambda name: property_access("filedrop-move-original", "", name))
                    library_context = dict(job.get("library_context") or {})
                    library_context[native_files.PATTERN_ALIAS_RECOVERY] = agent_workspace.pattern_recovery_root
                    if job.get("watched_audio_source"):
                        tagged = []

                        def tag_source(part):
                            if not tagged:
                                working = downloaded_input or workspace / "input"
                                tagged.append(receive_tagged_source(request, lease, working, part, part_number))
                            return tagged[0]

                        library_context[audio_source.CONTEXT] = tag_source
                    with (media_connections.job_settings(job.get("media_connections", {})),
                          plugin_settings.using(job.get("plugin_settings", {})),
                          agent_workspace.using(job.get("file_settings"),lambda msg: log_message('Output',msg)),
                          workshop_settings.using(job.get("workshop"),name,job.get("agent_name") or node,stop.is_set),
                          task_scripts.remote_file_workflow(
                              script_function if job.get("script_abort_receipts") else None,
                              lambda: stop.is_set() and not script_aborting.is_set())):
                        outcome=runner.run_with_outcome(job["steps"],name,workspace,job.get("source_name",name),trace,job.get("provenance"),property_access,transferred_input=True,remote_input=needs_remote_input(job.get("source_name") or name),library_context=library_context,drop_context=job.get("drop_context"),drop_output=job.get("drop_output"),mail_relay=mail_relay if job.get("server_mail") else None,source_times=source_times,source_relative=job.get("source_relative"),agent_name=job.get("agent_name") or node,library_uid=job.get("library_uid"),cancelled=stop.is_set,on_log=log_message,on_result=node_result if job.get("node_results") else None,on_progress=step_progress if job.get("node_progress") else None,on_iterator_visit=iterator_visit if job.get("iterator_progress") else None,on_step_info=step_info if job.get("node_step_info") else None,resources=job.get("resources"),terminal_handoff=job.get("terminal_library_output",False),script_context=script_context,
                                                       on_failed_scratch=capture_scratch if job.get("failure_scratch") else None,
                                                       drop_upload=drop_upload, downloaded_input=downloaded_input,
                                                       inline_library_output=inline_library_output if job.get("inline_library_output") else None,
                                                       temporary_workspace=downloaded_input is not None and runner.explicit_output(job["steps"]))
                    name=outcome.name
                    if outcome.has_output:
                        src=workspace/"output"
                        headers = {"Content-Length":str(src.stat().st_size),"X-Filename":quote(name),
                                   "X-Formula-Folder":quote(outcome.formula_folder),
                                   "X-Library-Output":"1" if outcome.library_output else "0",
                                   "X-Optimization":json.dumps(outcome.optimization),
                                   **runner_context_headers(script_context), **size_header}
                        if job.get("watched_audio_source") and outcome.tagged_source_size is not None:
                            headers[audio_source.RESULT_HEADER] = "1"
                        if outcome.terminal_output is not None:
                            headers["X-Terminal-Library-Output"] = quote(json.dumps(outcome.terminal_output))
                            if outcome.published_path:
                                headers["X-Folder-Selected-Path"] = quote(outcome.published_path)
                        if outcome.published_path and outcome.terminal_output is None:
                            headers["X-Published-Working-File"] = quote(outcome.published_path)
                            if outcome.reported_published_path:
                                headers["X-Reported-Working-File"] = quote(outcome.reported_published_path)
                        if outcome.folder_output_bytes is not None:
                            headers["X-Linked-Folder-Output-Bytes"] = str(outcome.folder_output_bytes)
                        if outcome.reported_working_size is not None:
                            headers["X-Working-Output-Bytes"] = str(outcome.reported_working_size)
                        if outcome.shell_edited_size is not None:
                            headers["X-Shell-Edited-Output-Bytes"] = str(outcome.shell_edited_size)
                        if outcome.shell_original_size is not None:
                            headers["X-Shell-Original-Bytes"] = str(outcome.shell_original_size)
                        if outcome.logical_result is not None:
                            headers["X-Logical-Working-File"] = quote(json.dumps(outcome.logical_result))
                        timeout = 600 if draftboard_extras.requested(job["steps"]) else 60
                        with src.open("rb") as f:
                            report_terminal("result", f, headers=headers, timeout=timeout,
                                            output_bytes=os.fstat(f.fileno()).st_size)
                    else:
                        headers = {**runner_context_headers(script_context), **size_header}
                        if outcome.shell_original_size is not None:
                            headers["X-Shell-Original-Bytes"] = str(outcome.shell_original_size)
                        if outcome.missing_original:
                            part, size = outcome.missing_original
                            headers.update({"X-Restored-Original-Part": part, "X-Restored-Original-Last-Size": str(size)})
                        if outcome.logical_result:
                            headers["X-Logical-Working-File"] = quote(json.dumps(outcome.logical_result))
                        report_terminal("no-output", headers=headers)
            except reprocess.Request as pending:
                try:
                    with request("reprocess", **lease, **{"X-Hold": str(pending.minutes), "X-Target": pending.target or ""}):
                        pass
                except urllib.error.HTTPError as response:
                    if response.code != 409:
                        raise
            except Exception as exc:
                try:
                    if script_aborting.is_set():
                        code = exc.exit_code if isinstance(exc, task_scripts.FlowScriptKilled) else None
                        headers = {"X-Script-Status-Update": "1"}
                        with request("script-aborted", json.dumps({"exitCode":code}).encode(),
                                     **lease, **headers) as response:
                            await_status = json.load(response).get("awaitingStatus") is True
                        if await_status:
                            # Report the runner's removal on the next Polling status update.
                            status_update = threading.Timer(task_scripts.FLOW_ABORT_POLL_INTERVAL,
                                                            retire_script, args=(lease,))
                            status_update.daemon = True
                            status_update.start()
                            if once:
                                status_update.join()
                        if once:
                            return
                        continue
                    if (isinstance(exc, urllib.error.HTTPError) and exc.code == 404
                            and exc.headers.get(MISSING_MANUAL_SOURCE) == "1"):
                        exc.close()
                        headers = {MISSING_MANUAL_SOURCE: "1"}
                    elif isinstance(exc, NativeFlowFailure):
                        headers = {"X-Error":quote(str(exc)[:1200]),
                                   "X-Native-Failure":"1" if exc.retained_input else "0"}
                        if isinstance(exc, ScriptFlowFailure):
                            headers["X-Saved-Script-Failure"] = "1"
                            headers["X-Error"] = quote(exc.reported_reason[:1200])
                        elif isinstance(exc, MissingGotoTarget):
                            headers["X-Missing-Goto-Part"] = quote(exc.part)
                        elif isinstance(exc, ShellOutputFailure) and exc.original_size is not None:
                            headers["X-Shell-Original-Bytes"] = str(exc.original_size)
                        if (isinstance(exc, ExplicitFlowFailure)
                                or isinstance(exc, ScriptFlowFailure)
                                and (exc.selected or exc.retained_input and exc.final_size is not None)):
                            headers["X-Fail-Flow"] = quote(json.dumps((exc.part,exc.reported_reason[:1200],
                                                                     exc.selected,exc.final_size)))
                    else:
                        headers = {"X-Error":quote(str(exc)[:1000])}
                        if isinstance(exc, FolderLibraryOutputFailure):
                            headers["X-Failed-Folder-Output"] = quote(json.dumps((exc.part,exc.original,exc.selected)))
                    if scratch_issue:
                        log_message("Scratch", scratch_issue)
                    if current_original_size is not None:
                        headers[MANUAL_ORIGINAL_BYTES] = str(current_original_size)
                    headers.update(runner_context_headers(script_context))
                    payload = b""
                    if script_archive is not None and RUNNER_CONTEXT_HEADER in headers:
                        script_archive.seek(0, os.SEEK_END)
                        headers["Content-Length"] = str(script_archive.tell())
                        headers["X-Flow-Runner-Scratch"] = "1"
                        script_archive.seek(0)
                        payload = script_archive
                    report_terminal("fail", payload, headers=headers)
                except urllib.error.HTTPError as response:
                    if response.code != 409 and (once or response.code < 500):
                        raise
                except OSError as unreachable:
                    # The server reclaims the job when its lease lapses. The agent keeps running.
                    if once:
                        raise
                    logging.getLogger("agent").warning("Could not report the outcome of %s: %s", job.get("name"), unreachable)
            finally:
                if script_archive is not None:
                    script_archive.close()
                stop.set()
                heartbeat_wake.set()
                beat.join()
                if log_relay is not None:
                    log_relay.close()
        if once:
            return
        if not job:
            shutdown.wait(3)


def send_resources(server, name, token, stop):
    from resource_sampler import Sampler

    sampler = Sampler(tempfile.gettempdir())
    origin = server.rstrip("/") + "/node/resources"
    headers = {"Authorization": "Bearer " + token, "X-Node": quote(name),
               "X-Agent-Uid": agents.agent_uid(name, os.environ.get("NOCTIFLUX_AGENT_UID")),
               "Content-Type": "application/json"}
    while not stop.wait(agent_resources.INTERVAL):
        if reading := agent_resources.normalize(sampler.sample()):
            try:
                request = urllib.request.Request(origin, json.dumps(reading).encode(), headers, method="POST")
                with urllib.request.urlopen(request, timeout=3):
                    pass
            except urllib.error.HTTPError as error:
                error.close()
            except OSError:
                pass


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--version", action="version", version=f"Noctiflux worker {maintenance.VERSION}")
    parser.add_argument("--server",default="http://127.0.0.1:8787")
    parser.add_argument("--name",required=True)
    parser.add_argument("--once",action="store_true")
    parser.add_argument("--runners", type=int, default=1, metavar="1-100")
    parser.add_argument("--update-directory", type=Path, default=os.environ.get("NOCTIFLUX_WORKER_UPDATE_DIR"),
                        help="Private directory for managed worker releases")
    parser.add_argument("--update-key", type=Path, default=os.environ.get("NOCTIFLUX_WORKER_UPDATE_KEY"),
                        help="Trusted Ed25519 public key in PEM format")
    args = parser.parse_args()
    if not 1 <= args.runners <= 100:
        parser.error("--runners must be between 1 and 100")
    from concurrent.futures import ThreadPoolExecutor, as_completed
    token = os.environ["NOCTIFLUX_NODE_TOKEN"]
    stopping = threading.Event()
    updater = None
    if args.update_directory or args.update_key:
        if not args.update_directory or not args.update_key:
            parser.error("Specify both the update directory and the trusted public key")
        try:
            identity = agents.agent_uid(args.name, os.environ.get("NOCTIFLUX_AGENT_UID"))
            updater = worker_updates.Updater(args.server, identity, token, args.update_directory, args.update_key)
        except (ImportError, OSError, ValueError) as error:
            parser.error(str(error))
        if selected := updater.selected():
            os.execv(sys.executable, [sys.executable, str(selected), *sys.argv[1:]])
        if not args.once:
            threading.Thread(target=updater.monitor, args=(stopping,), name="worker-release-check", daemon=True).start()
    if not args.once:
        threading.Thread(target=send_resources, args=(args.server, args.name, token, stopping),
                         name="worker-resource-samples", daemon=True).start()
    with ThreadPoolExecutor(max_workers=args.runners) as pool:
        jobs = [pool.submit(work,args.server,args.name,token,args.once,stopping,
                            args.runners) for _ in range(args.runners)]
        try:
            for job in as_completed(jobs):
                job.result()
        finally:
            stopping.set()
    if updater and updater.pending:
        entry = updater.activate()
        os.execv(sys.executable, [sys.executable, str(entry), *sys.argv[1:]])
