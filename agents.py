"""Processing-agent profiles and eligibility for local and polling runners."""
import json
import logging
import os
import platform
import sqlite3
import stat
import threading
import time
import uuid
from collections import Counter, OrderedDict
from contextlib import closing
from functools import cache
from itertools import chain, groupby, zip_longest
from pathlib import Path
from random import randrange
from struct import unpack
from typing import NamedTuple

import libraries
from native_files import is_mapping_path
import reprocess
import agent_preflight


LOCAL_NAME = "Internal Processing Node"
LOCAL_ADDRESS = "NoctifluxServer"
ALL_HOURS = "1" * 672
POLL_FRESH_SECONDS = 12
AGENT_SEEN_SECONDS = 120
MB = 1_000_000
VIDEO_EXTENSIONS = {".mp4",".avi",".mov",".mkv",".mpeg",".mpg",".mpv",".m2ts",".ts",".wmv",
                    ".webm",".flv",".m4v",".3gp",".ogv"}
STILL_FORMATS = {"image2","image2pipe","gif","apng","ico","jpeg_pipe","png_pipe","webp_pipe",
                 "bmp_pipe","tiff_pipe","gif_pipe","ppm_pipe","pgm_pipe"}
RESOLUTION_COSTS = ("costUndetermined","costSD","cost720p","cost1080p","cost1080p","cost4k")
EDITABLE_COSTS = tuple(dict.fromkeys(RESOLUTION_COSTS)) + ("costAudio",)

OS_VALUES = {"Windows": 1, "Linux": 2, "Darwin": 3, "FreeBSD": 5}
ARCH_VALUES = {"i386": 1, "i686": 1, "x86": 1, "x86_64": 2, "amd64": 2,
               "armv7l": 3, "arm64": 4, "aarch64": 4}


DISPATCH_SORT_DELAY = 1.0
dispatch_snapshots = OrderedDict()
dispatch_snapshot_lock = threading.Lock()


class ClaimCandidate(NamedTuple):
    job: str
    name: str
    steps: str
    library_options: str | None
    library_id: int | None
    library_uid: str | None
    target: str | None
    input_bytes: int | None
    input_media: str | None
    source_path: str | None
    relative: str | None
    display_name: str | None
    source_times: str | None
    forced: int
    queue_rank: int
    queue_priority: int
    queue_age: int
    provenance: str | None
    recheck_library_source: bool | None
    first_library_attempt: bool | None
    dispatch_priority: int | None = None
    watcher_policy_active: bool = False
    discovered_media: str | None = None
    updated_flow: str | None = None


class DispatchSnapshot(NamedTuple):
    members: dict
    order: tuple
    refresh_at: float | None = None


def setup(con):
    con.execute("CREATE TABLE IF NOT EXISTS agent_profiles(uid TEXT PRIMARY KEY,document TEXT NOT NULL)")
    con.execute("CREATE TABLE IF NOT EXISTS retired_agents(uid TEXT PRIMARY KEY)")
    columns = {row[1] for row in con.execute("PRAGMA table_info(nodes)")}
    if "uid" not in columns:
        con.execute("ALTER TABLE nodes ADD COLUMN uid TEXT")
    if "info" not in columns:
        con.execute("ALTER TABLE nodes ADD COLUMN info TEXT")
    for name, in con.execute("SELECT name FROM nodes WHERE uid IS NULL").fetchall():
        con.execute("UPDATE nodes SET uid=? WHERE name=?", (agent_uid(name),name))
    con.execute("CREATE INDEX IF NOT EXISTS nodes_agent_uid ON nodes(uid)")
    agent_preflight.setup(con)


def local_uid():
    return agent_uid(LOCAL_NAME, os.environ.get("NOCTIFLUX_AGENT_UID"))


def agent_uid(name, configured=None):
    return str(reprocess.agent_uid(name, configured))


RUNNER_BUCKET_CAPACITIES = (
    37, 47, 59, 71, 89, 107, 131, 163, 197, 239, 293, 353, 431, 521, 631, 761, 919,
    1103, 1327, 1597, 1931, 2333, 2801, 3371, 4049, 4861, 5839, 7013, 8419, 10103, 12143,
    14591, 17519, 21023, 25229, 30293, 36353, 43627, 52361, 62851, 75431, 90523, 108631,
    130363, 156437, 187751, 225307, 270371, 324449, 389357, 467237, 560689, 672827, 807403,
    968897, 1162687, 1395263, 1674319, 2009191, 2411033, 2893249, 3471899, 4166287,
    4999559, 5999471, 7199369,
)


def runner_guid_hash(uid):
    a, b, c, d = unpack("<4I", uuid.UUID(uid).bytes_le)
    return a ^ b ^ c ^ d


def runner_bucket_scan(entries, requested, locks, *, grow_locks):
    """Rebuild the order of one GUID-keyed runner dictionary."""
    capacity = next(size for size in RUNNER_BUCKET_CAPACITIES if size >= max(requested, locks))
    buckets = {}
    counts = Counter()
    budget = max(1, capacity // locks)

    def scan():
        return [entry for index in sorted(buckets) for entry in reversed(buckets[index])]

    def insert(entry):
        index = entry[0] % capacity
        buckets.setdefault(index, []).append(entry)
        index %= locks
        counts[index] += 1
        return counts[index]

    for count, entry in enumerate(entries, 1):
        if insert(entry) <= budget:
            continue
        if count < capacity // 4:
            budget *= 2
            continue
        previous = scan()
        capacity = next(size for size in RUNNER_BUCKET_CAPACITIES if size >= capacity * 2)
        if grow_locks and locks < 1024:
            locks *= 2
        buckets.clear()
        counts.clear()
        for prior in previous:
            insert(prior)
        budget = max(1, capacity // locks)
    return scan()


def overview_registry_order(keys, *, snapshot=False):
    """Order a live GUID registry or a snapshot rebuilt from supplied keys."""
    entries, legacy = [], []
    for key in keys:
        try:
            entries.append((runner_guid_hash(key), key))
        except (AttributeError, TypeError, ValueError):
            legacy.append(key)
    locks = getattr(os, "process_cpu_count", os.cpu_count)() or 1
    minimum = max(31, len(entries)) if snapshot else 31
    ordered = runner_bucket_scan(entries, minimum, locks, grow_locks=not snapshot)
    return [key for _, key in ordered] + legacy


def integrated_overview_order(jobs):
    """Project the integrated runner manager and the agent's rebuilt snapshot."""
    return overview_registry_order(overview_registry_order(jobs), snapshot=True)


def host_information():
    return {"operatingSystem":OS_VALUES.get(platform.system(),0),
            "architecture":ARCH_VALUES.get(platform.machine().lower(),0)}


def profiles(con):
    return {uid:json.loads(document) for uid,document in con.execute("SELECT uid,document FROM agent_profiles")}


def profile(con, uid):
    row = con.execute("SELECT document FROM agent_profiles WHERE uid=?", (uid,)).fetchone()
    return json.loads(row[0]) if row else {}


def observed(con):
    result = {}
    for name, seen, uid, info in con.execute("SELECT name,seen,uid,info FROM nodes ORDER BY seen,name"):
        uid = uid or agent_uid(name)
        result[uid] = {"name":name, "seen":seen, **(json.loads(info) if info else {})}
    return result


def roster(con):
    configured, connected = profiles(con), observed(con)
    retired = {uid for uid, in con.execute("SELECT uid FROM retired_agents")}
    for uid in (set(configured) | set(connected) | {local_uid()}) - retired:
        yield uid, configured.get(uid, {}), connected.get(uid, {})


def registered_ids(con):
    return {uid for uid, _, _ in roster(con)}


def require_registered(con, uid):
    if uid not in registered_ids(con):
        raise ValueError("Agent not found")


def active_at(config, now, offset=None):
    schedule = config.get("schedule")
    if config.get("disableSchedule") or not schedule:
        return True
    current = time.localtime(now) if offset is None else time.gmtime(now + 60*offset)
    day = (current.tm_wday + 1) % 7
    index = day * 96 + current.tm_hour * 4 + current.tm_min // 15
    return schedule[index] == "1"


def observe(con, name, requested, metadata, now):
    """Bind claims from the same transport name to their existing identity."""
    row = con.execute("SELECT uid,info FROM nodes WHERE name=?", (name,)).fetchone()
    explicit = str(uuid.UUID(requested)) if requested else None
    canonical = explicit or (row[0] if row else None) or agent_uid(name)
    if canonical == local_uid():
        raise ValueError("The internal agent is unavailable to polling workers")
    if row and row[0] and explicit and row[0] != explicit:
        raise ValueError("This worker name belongs to a different agent")
    if con.execute("SELECT 1 FROM retired_agents WHERE uid=?", (canonical,)).fetchone():
        return None
    info = json.loads(row[1]) if row and row[1] else {}
    info.update(metadata)
    con.execute("""INSERT INTO nodes(name,seen,uid,info) VALUES(?,?,?,?)
        ON CONFLICT(name) DO UPDATE SET seen=excluded.seen,uid=excluded.uid,info=excluded.info""",
        (name,now,canonical,json.dumps(info)))
    return canonical


LOCAL_RUNNING = """FROM jobs j LEFT JOIN assigned_failure_runs a ON a.job=j.id
    LEFT JOIN report_jobs r ON r.job=j.id
    WHERE j.status IN ('Running','Stopping') AND (a.agent IS NULL OR a.agent=?)
    AND NOT EXISTS(SELECT 1 FROM leases l WHERE l.job=j.id)"""
REMOTE_RUNNING = """WHERE EXISTS(SELECT 1 FROM leases l JOIN nodes n ON n.name=l.node
                 WHERE l.job=j.id AND n.uid=? AND l.expires>?)
       OR (j.status IN ('Running','Stopping') AND EXISTS(
           SELECT 1 FROM assigned_failure_runs a WHERE a.job=j.id AND a.agent=?))"""


def active_jobs(con, fields, uid, now, local):
    if local:
        return con.execute("SELECT "+fields+" "+LOCAL_RUNNING,(uid,))
    source = "FROM jobs j LEFT JOIN report_jobs r ON r.job=j.id"
    keys = (uid, now, uid)
    return con.execute(f"SELECT {fields} {source} {REMOTE_RUNNING}", keys)


def active_count(con, uid, now, local):
    return active_jobs(con,"COUNT(*)",uid,now,local).fetchone()[0]


def active_weight(con, uid, now, local, config):
    media = "input_media"
    pending = con.execute(f"""SELECT j.name,r.{media},NULL FROM agent_preflight p JOIN jobs j ON j.id=p.job
                              JOIN report_jobs r ON r.job=j.id AND r.attempt=p.attempt
                              WHERE p.agent=? AND p.token IS NOT NULL AND p.expires>? AND j.status='Queued'
                              AND NOT EXISTS(SELECT 1 FROM leases l WHERE l.token=p.token)""",
                          (uid,now)) if agent_preflight.check_key(config) is not None else ()
    weighted = any(config.get(field,0)>1 for field in RESOLUTION_COSTS)
    if not weighted:
        return active_count(con,uid,now,local) + sum(1 for _ in pending)
    rows = active_jobs(con, f"j.name,r.{media},NULL", uid, now, local)
    return sum(weight if weight is not None else file_runner_weight(config, name, raw)
               for name, raw, weight in chain(rows, pending))


def media_policy(config):
    return bool(config.get("videoCodecs") or config.get("videoResolutions") or
                any(config.get(field,0)>1 for field in RESOLUTION_COSTS))


def video_resolution(width, height):
    long,short = max(width,height),min(width,height)
    for low,high,category in ((1860,1980,3),(2500,2620,4),(3780,3900,5),(1220,1340,2)):
        if low<=long<=high:
            return category
    return 1 if long<1000 and short<700 else 0


def video_type(raw):
    info = json.loads(raw) if raw else {}
    video = None if info.get("format") in STILL_FORMATS else next(
        (item for item in info.get("streams",()) if item.get("kind")=="video" and not item.get("attached_picture")),None)
    if video is None:
        return None,None
    width,height = video.get("width"),video.get("height")
    resolution = video_resolution(width,height) if all(type(n) is int and n>0 for n in (width,height)) else None
    return video,resolution


def runner_weight(config, extension, resolution):
    if resolution is None:
        return max(1,config.get("costUndetermined",0)) if (extension or "").lower() in VIDEO_EXTENSIONS else 1
    return max(1,config.get(RESOLUTION_COSTS[resolution],0)) if 0<=resolution<len(RESOLUTION_COSTS) else 1


def file_runner_weight(config, name, media):
    return runner_weight(config, Path(name).suffix, video_type(media)[1])


def media_matches(config, video, resolution):
    return video is None or (
        (not config.get("videoCodecs") or (video.get("codec") or "") in config["videoCodecs"]) and
        (not config.get("videoResolutions") or (resolution or 0) in config["videoResolutions"]))


def runner_limit(config, recent, *, local, local_limit):
    if local:
        return local_limit
    if "flowRunners" in config:
        return config["flowRunners"]
    return (recent or {}).get("capacity")


def live_capacity(config, recent, *, local, local_limit):
    limit = runner_limit(config,recent,local=local,local_limit=local_limit)
    advertised = (recent or {}).get("capacity")
    return min(limit,advertised) if not local and limit is not None and advertised is not None else limit


def can_accept(config, now, capacity, running, offset):
    return (config.get("enabled",True) and active_at(config,now,offset) and
            (capacity is None or running < capacity))


def snapshot_size(data, candidate):
    if candidate.input_bytes is not None:
        folder_startup_size = (candidate.input_bytes == 0 and candidate.provenance
                               and json.loads(candidate.provenance).get("input_type") == "folder")
        if not folder_startup_size:
            return max(0, candidate.input_bytes)
    try:
        file = data / uuid.UUID(candidate.job).hex / "input"
        observed = file.stat(follow_symlinks=False)
        return observed.st_size if stat.S_ISREG(observed.st_mode) else 0
    except (ValueError, OSError):
        return 0


def library_filter(config, uid):
    mode = config.get("allLibraries",0)
    if not mode:
        return True
    selected = {item["uid"] for item in (config.get("libraries") or [])}
    return uid in selected if mode == 1 else uid not in selected


def match(config, library, size):
    return (library_filter(config, library) and
            (not config.get("maxFileSizeMb") or size() <= config["maxFileSizeMb"] * MB))


def available_peers(con, profile_map, recent, owner, config, now, local_limit):

    priority = config.get("priority",0)
    internal = local_uid()
    retired = {uid for uid, in con.execute("SELECT uid FROM retired_agents")}
    for uid in (set(profile_map) | set(recent) | {internal}) - retired:
        candidate = profile_map.get(uid,{})
        if uid == owner or candidate.get("priority",0) <= priority:
            continue
        local = uid == internal
        heartbeat = recent.get(uid)
        if not local and (not heartbeat or heartbeat["seen"] < now-POLL_FRESH_SECONDS):
            continue
        if not local and not agent_preflight.worker_compatible(con, candidate, heartbeat):
            continue
        capacity = live_capacity(candidate, heartbeat, local=local, local_limit=local_limit)
        if capacity is None:
            capacity = 1
        running = active_weight(con,uid,now,local,candidate)
        if can_accept(candidate,now,capacity,running,(heartbeat or {}).get("offset")):
            yield uid,candidate,capacity-running


def eligibility(config, peers, held, uid, own_check, running, capacity):
    own_media = media_policy(config)

    def eligible(candidate, size):
        key = candidate.job
        library = candidate.library_uid or libraries.MANUAL_LIBRARY_UID
        if (key, uid, own_check) in held or not match(config, library, size):
            return False
        competing = [] if candidate.target else [(other, free) for agent, other, free in peers
            if (key, agent, agent_preflight.check_key(other)) not in held and match(other, library, size)]
        if not (own_media or any(media_policy(other) for other, _ in competing)):
            return not competing
        media = candidate.input_media
        if media is None:
            return False
        video, resolution = video_type(media)
        extension = Path(candidate.name).suffix
        if not media_matches(config, video, resolution):
            return False
        if capacity is not None and running + runner_weight(config, extension, resolution) > capacity:
            return False
        return not any(media_matches(other, video, resolution) and runner_weight(other, extension, resolution) <= free
                       for other, free in competing)

    return eligible


def candidate_rank(candidate, size, agent_order, library_order):
    if agent_order == 6:
        from native_collation import invariant_sort_key

        return (0, invariant_sort_key(candidate.source_path or candidate.name), candidate.queue_age)
    if not agent_order and library_order == 6:
        relative = candidate.relative if candidate.relative is not None else candidate.name
        return (1, relative, candidate.queue_age)
    order = agent_order or library_order
    if order == 1:
        value = randrange(-(2**63) + 1, 2**63)
    elif order in (2, 3):
        value = size() * (1 if order == 2 else -1)
    else:
        times = json.loads(candidate.source_times) if candidate.source_times else {}
        stamp = times.get("created_ns") or 0
        seconds = stamp // 1_000_000_000 if stamp >= 0 else -(-stamp // 1_000_000_000)
        value = -seconds if order == 4 else seconds
    # Oldest source creation sorted with SQL text values. In a mixed group
    # those values follow the numeric modes.
    bucket = 3 if not agent_order and order == 5 else 2
    if agent_order in (2, 3):
        return (bucket, value, -candidate.queue_priority, candidate.queue_age)
    return (bucket, value, candidate.queue_age)


def round_robin_libraries(data, candidates, policies):
    from report_transfer_order import cache_order, processor_count

    guids, other = [], []
    for candidate in candidates.values():
        try:
            guids.append((candidate.job, uuid.UUID(candidate.job)))
        except ValueError:
            other.append(candidate.job)
    by_library = {}
    for job in chain(cache_order(guids, processor_count()), other):
        candidate = candidates[job]
        library = candidate.library_uid or candidate.library_id
        by_library.setdefault(library, []).append(candidate)
    for queue in by_library.values():
        order = policies[queue[0].job]
        if order in range(1, 7):
            queue.sort(key=lambda file: candidate_rank(file, lambda: snapshot_size(data, file), 0, order))
        else:
            queue.sort(key=lambda file: file.queue_age)
    return tuple(file.job for wave in zip_longest(*by_library.values()) for file in wave if file is not None)


def dispatch_group(data, scope, group, policy):
    candidates = {file.job: file for file in group}
    policies = {job: policy(file) for job, file in candidates.items()}
    members = {job: (file.library_uid, file.library_id, policies[job], file.name, file.relative,
                     file.input_bytes, file.source_times, file.queue_age)
               for job, file in candidates.items()}
    key = (data, scope)
    clock = time.monotonic()
    with dispatch_snapshot_lock:
        snapshot = dispatch_snapshots.get(key)
        exhausted = snapshot is not None and members.keys().isdisjoint(snapshot.members)
        changed = snapshot and any(snapshot.members.get(job, description) != description
                                   for job, description in members.items())
        admitted = snapshot is not None and not members.keys() <= snapshot.members.keys()
        refresh_due = admitted and snapshot.refresh_at is not None and clock >= snapshot.refresh_at
        if snapshot is None or exhausted or changed or refresh_due:
            snapshot = DispatchSnapshot(members, round_robin_libraries(data, candidates, policies))
        elif admitted and snapshot.refresh_at is None:
            snapshot = snapshot._replace(refresh_at=clock + DISPATCH_SORT_DELAY)
        elif not admitted and snapshot.refresh_at is not None:
            snapshot = snapshot._replace(refresh_at=None)
        dispatch_snapshots[key] = snapshot
        dispatch_snapshots.move_to_end(key)
        if len(dispatch_snapshots) > 64:
            dispatch_snapshots.popitem(last=False)
    # A claim removes that file from the current round. Keep the order of
    # the remaining files even when a worker asks for its next file later.
    # The live query supplies membership and eligibility for each claim.
    return (candidates[key] for key in snapshot.order if key in candidates)


def claim(con, sql, data, uid, slot, now, *, local=False, only=None, candidate_filter=None,
          dispatch_pass=None, preview=False, excluded_jobs=()):
    """Apply queue policy inside the caller's claim transaction."""
    from drop_retention import check_queued_upload
    from job_lifecycle import prepare_library_reprocess
    from maintenance import draining
    from native_shell import SAVED_SCRIPT_TYPES, required_capabilities
    if draining.is_set():
        return None, {}
    profile_map = profiles(con)
    config = profile_map.get(uid,{})
    recent = observed(con)
    local_limit = con.execute("SELECT runners FROM settings").fetchone()[0]
    heartbeat = recent.get(uid,{})
    if not local and not agent_preflight.worker_compatible(con,config,heartbeat):
        return None,config
    capacity = live_capacity(config, heartbeat, local=local, local_limit=local_limit)
    running = active_weight(con,uid,now,local,config)
    if not can_accept(config,now,capacity,running,heartbeat.get("offset")):
        return None, config
    peers = list(available_peers(con, profile_map, recent, uid, config, now, local_limit))
    agent_order = config.get("processingOrder")
    if agent_order not in range(1, 7):
        agent_order = 0
    own_check = agent_preflight.check_key(config)
    needs_match = bool(peers or config.get("allLibraries") or config.get("maxFileSizeMb")
                       or media_policy(config) or own_check is not None)
    eligible = None
    internal = local_uid()
    def script_compatible(owner, capabilities):
        record = recent.get(owner, {})
        return owner == internal or all(record.get(capability) is True for capability in capabilities)
    if needs_match:
        held = {(job,agent,script) for job,agent,script in con.execute(
            """SELECT p.job,p.agent,p.script FROM agent_preflight p JOIN report_jobs r ON r.job=p.job AND r.attempt=p.attempt
               WHERE p.token IS NULL AND p.expires>?""",(now,))}
        eligible = eligibility(config, peers, held, uid, own_check, running, capacity)

    body, separator, sorting = sql.rpartition("ORDER BY ")
    if dispatch_pass is not None and not dispatch_pass.watcher_policy_ready:
        body = body.replace(libraries.WATCHER_SNAPSHOT_ACTIVE, "0=1")
    body += """ AND NOT EXISTS(SELECT 1 FROM leases l WHERE l.job=j.id)
                AND NOT EXISTS(SELECT 1 FROM agent_preflight p JOIN report_jobs r ON r.job=p.job AND r.attempt=p.attempt
                               WHERE p.job=j.id AND p.token IS NOT NULL AND p.expires>claimant.claim_time)
                AND (CAST(? AS TEXT) IS NULL OR j.id=?) """
    if agent_order:
        sorting = "queue_rank,queue_age"
        if agent_order == 4:
            sorting += " DESC"

    schedule_time = time.time()
    manual_library = libraries.manual_library_settings(con) or {}

    @cache
    def library_options(raw, watcher_policy_active):
        options = json.loads(raw) if raw else {}
        active_policy = watcher_policy_active or libraries.dispatch_policy_active(options)
        order = options.get("processing_order", 0) if active_policy else 0
        return (libraries.active(options.get("schedule"), schedule_time), order,
                options.get("max_runners") or 0)

    def library_policy(candidate):
        active, order, limit = library_options(candidate.library_options, candidate.watcher_policy_active)
        if candidate.library_id is None:
            return active, manual_library.get("processingOrder", 0), manual_library.get("maxRunners", 0)
        return active, order, limit

    def queue_group(candidate):
        return (None, candidate.queue_rank,
                0 if agent_order else candidate.dispatch_priority)

    def default_candidates(rows):
        dispatch = dispatch_group if dispatch_pass is None else dispatch_pass.candidates
        for group, pending in groupby(rows, key=queue_group):
            if group[1] != 0:
                yield from pending
            else:
                yield from dispatch(data, group, pending, lambda item: library_policy(item)[1])

    @cache
    def running_in_library(library_id):
        membership = "q.library_id=?" if library_id is not None else "q.job_id IS NULL"
        params = (library_id,) if library_id is not None else ()
        return con.execute(f"""SELECT COUNT(*) FROM jobs j LEFT JOIN library_queue q ON q.job_id=j.id
            WHERE {membership} AND (j.status IN ('Running','Stopping') OR
                  (j.status='Queued' AND EXISTS(SELECT 1 FROM leases l WHERE l.job=j.id)))""",
            params).fetchone()[0]

    @cache
    def library_document(library_id):
        return con.execute("""SELECT f.id,f.steps FROM libraries l JOIN flows f ON f.id=l.flow_id
                              WHERE l.id=?""", (library_id,)).fetchone()

    @cache
    def explicit_document(flow_uid):
        return con.execute("""SELECT id,steps FROM flows
                             WHERE lower(json_extract(steps,'$.blueprint.Uid'))=lower(?)
                             ORDER BY id LIMIT 1""", (flow_uid,)).fetchone()

    @cache
    def current_file_plan(flow_id, encoded, explicit):
        try:
            name, steps = libraries.library_graph_snapshot(con, flow_id, encoded)
        except ValueError:
            return None
        plan = json.loads(steps)
        plan["libraryFlowExplicit"] = explicit
        return name, json.dumps(plan), plan

    def select_library_plan(candidate):
        from agent_flow_plans import native_document
        from interchange import subflow_reference

        stored = json.loads(candidate.steps)
        doc = native_document(stored)
        if doc is None and isinstance(stored, dict) and "definitions" in stored:
            doc = native_document(stored["definitions"][stored["root"]])
        if not doc or doc.get("Type") != 0:
            return candidate, stored
        assigned = library_document(candidate.library_id)
        explicit = stored.get("libraryFlowExplicit")
        if explicit is None and assigned:
            library_flow = libraries.native_file_flow(assigned[1])
            explicit = bool(library_flow and doc.get("Uid") != library_flow.get("Uid") and con.execute(
                """SELECT 1 FROM audit_events WHERE kind='Library file' AND object_key=?
                   AND action='set-process-options' LIMIT 1""", (candidate.job,)
            ).fetchone())
        selected = explicit_document(doc.get("Uid")) if explicit else assigned
        if selected is None:
            return candidate, stored
        flow_id, encoded = selected
        current = libraries.native_file_flow(encoded)
        if not current:
            return candidate, stored
        if current == doc and not any(subflow_reference(part.get("element")) for part in current["steps"]):
            return candidate, stored
        replacement = current_file_plan(flow_id, encoded, bool(explicit))
        if replacement is None:
            return None, None
        name, steps, plan = replacement
        if plan == stored:
            return candidate, stored
        return candidate._replace(steps=steps, updated_flow=name), plan

    def cleaned_replacement(job):
        return con.execute("SELECT part,signature FROM replacement_rechecks WHERE job=?", (job,)).fetchone()

    deferred = set(excluded_jobs)
    def find_candidate():
        best = best_rank = best_group = None
        cursor = con.execute(body + separator + sorting, (slot, now, uid, only, only))
        try:
            candidates = (ClaimCandidate(*row) for row in cursor)
            if not agent_order and only is None:
                candidates = default_candidates(candidates)
            for candidate in candidates:
                if candidate.job in deferred:
                    continue
                group = queue_group(candidate)
                if best is not None and group != best_group:
                    break
                active, library_order, limit = library_policy(candidate)
                if not active and candidate.forced != 1:
                    continue
                if limit > 0 and running_in_library(candidate.library_id) >= limit:
                    continue
                definition = None
                if candidate.first_library_attempt or candidate.recheck_library_source:
                    candidate, definition = select_library_plan(candidate)
                    if candidate is None:
                        continue
                if not preview and candidate.recheck_library_source and not cleaned_replacement(candidate.job):
                    candidate = prepare_library_reprocess(con, data, candidate)
                    if candidate is None:
                        continue
                if candidate_filter and not candidate_filter(candidate):
                    continue

                @cache
                def size():
                    return snapshot_size(data, candidate)

                policy = eligible
                if definition is None and ('"scriptBundle"' in candidate.steps or any(
                    kind in candidate.steps for kind in SAVED_SCRIPT_TYPES.values()
                )):
                    definition = json.loads(candidate.steps)
                capabilities = required_capabilities(definition)
                if not script_compatible(uid, capabilities):
                    continue
                if eligible and capabilities:
                    compatible_peers = [peer for peer in peers if script_compatible(peer[0], capabilities)]
                    policy = eligibility(config, compatible_peers, held, uid, own_check, running, capacity)
                if policy and not policy(candidate, size):
                    continue
                if not agent_order or agent_order in (4, 5):
                    return candidate
                rank = candidate_rank(candidate, size, agent_order, library_order)
                if best is None or rank < best_rank:
                    best, best_rank, best_group = candidate, rank, group
        finally:
            cursor.close()
        return best

    if preview:
        candidate = find_candidate()
        return (candidate[:3] if candidate else None), config
    agent_name = "Local" if local else config.get("name") or heartbeat.get("name") or uid
    while candidate := find_candidate():
        if not check_queued_upload(con, data, candidate.job, candidate.steps, agent_name):
            continue
        if pending := cleaned_replacement(candidate.job):
            refreshed = prepare_library_reprocess(con, data, candidate, cleaned_replacement=pending)
            if refreshed is None:
                deferred.add(candidate.job)
                continue
            con.execute("DELETE FROM replacement_rechecks WHERE job=?", (candidate.job,))
            candidate = refreshed
        elif candidate.first_library_attempt and not candidate.recheck_library_source:
            # Rank by the discovered input. Refresh only the selected source at dispatch.
            refreshed = prepare_library_reprocess(con, data, candidate, first_attempt=True)
            if refreshed is None and not con.execute("SELECT 1 FROM jobs WHERE id=?", (candidate.job,)).fetchone():
                continue
        if candidate.updated_flow is not None:
            con.execute("UPDATE jobs SET flow=?,steps=? WHERE id=?", (candidate.updated_flow, candidate.steps, candidate.job))
        return candidate[:3], config
    return None, config


def probe_pending_media(db, data):
    from reporting import measure_media
    from runner import input_stamp
    with closing(db()) as con:
        if not any(config.get("enabled",True) and media_policy(config) for config in profiles(con).values()):
            return False
        queued = con.execute("""SELECT j.id,r.attempt FROM jobs j JOIN report_jobs r ON r.job=j.id
            LEFT JOIN job_controls c ON c.job=j.id
            WHERE j.status IN ('Queued','Running','Stopping') AND r.input_media IS NULL
            ORDER BY CASE WHEN j.status='Queued' THEN 1 ELSE 0 END,
                     COALESCE(c.forced,0) DESC,COALESCE(c.priority,0) DESC,j.rowid LIMIT 1""").fetchone()
    if not queued:
        return False
    key,attempt = queued
    valid_id = len(key)==32 and all(c in "0123456789abcdef" for c in key)
    path = data/key/"input"
    stamp = input_stamp(path) if valid_id else None
    measured = measure_media(path)["input"] if valid_id else {"status":"missing"}
    with closing(db()) as con,con:
        con.execute("BEGIN IMMEDIATE")
        if valid_id and input_stamp(path) != stamp:
            return False
        result = con.execute("""UPDATE report_jobs SET input_media=? WHERE job=? AND attempt=? AND input_media IS NULL
            AND EXISTS(SELECT 1 FROM jobs WHERE id=? AND status IN ('Queued','Running','Stopping'))""",
            (json.dumps(measured),key,attempt,key))
        return bool(result.rowcount)


def start_media_probe(db, data, wake):
    def run():
        while True:
            try:
                if probe_pending_media(db,data):
                    wake.set()
                    continue
            except sqlite3.Error:
                logging.exception("Could not record queued file media for agent scheduling")
            time.sleep(.4)
    threading.Thread(target=run,name="agent-media-probe",daemon=True).start()


def workflow_context(config, uid, context):
    variables = {item["key"]:item["value"] for item in (config.get("mappings") or [])
                 if not is_mapping_path(item["key"])}
    variables.update({item["key"]:item["value"] for item in (config.get("variables") or [])})
    if variables:
        context["agentVariables"] = variables
    context["agentUid"] = uid
    return context


def path_overrides(config):
    return {pair["key"]:pair["value"] for pair in (config.get("mappings") or []) if is_mapping_path(pair["key"])}


def script_path_overrides(config):
    return {pair["key"]: pair["value"] for pair in (config.get("mappings") or [])}
