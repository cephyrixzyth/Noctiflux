"""Storage for job logs and original-agent log checkpoints."""

from contextlib import closing
from datetime import datetime, timedelta
from hashlib import sha256
import json
import logging
import re
import sqlite3
import threading
import time
import zlib

import native_job_logs
import service_logs


retention_changed = threading.Event()
RETENTION_HOUR = 5
ORPHAN_GRACE = 3600
DAY_SECONDS = 86_400
PAGE_SIZE = 250
MESSAGE_BYTES_COLUMN = "message_bytes BLOB"
POLLING_COMPLETION = "polling-runner-completion"
NATIVE_POLLING_COMPLETION = "native-polling-runner-completion"
POLLING_TAIL = "polling-runner-tail"
POLLING_LOG_PROJECTION = "polling-runner-projection"
RECOVERED_RUNNER_COMPLETION = "recovered-runner-completion"
SUBFLOW_EXECUTOR = "flow.execute"
RUNNER_TIMESTAMP = r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3} "
RUNNER_INFO = rf"{RUNNER_TIMESTAMP}\[INFO\] -> "
RUNNER_LOG_PREFIX = rf"{RUNNER_TIMESTAMP}\[(?:INFO|DBUG|WARN|EROR)\] -> "
NODE_EXECUTION_LOG = re.compile(
    rf"{RUNNER_INFO}(?:Executing Flow Element ([0-9]{{1,5}}): ([^\r\n]+) \[([^\[\]\r\n]+)\]"
    r"|Flow Element execution time: ([0-9:.]+)|Flow Element output: (-?[0-9]{1,5}))\r?$",
    re.MULTILINE,
)
# The packed worker log can put a size update and the next runner line together.
AGENT_SIZE_LINE = r"In Agent Final Size: %s \([^\r\n)]{0,80}\)"
AGENT_SIZE_PREFIX = "(?:" + AGENT_SIZE_LINE % r"[0-9]{1,19}" + ")*"
PACKED_SIZE_PREFIX = re.compile(rf"^{AGENT_SIZE_PREFIX}(?={RUNNER_LOG_PREFIX})")
SPLIT_AGENT_SIZE_PREFIX = re.compile(
    rf"^(?P<head>In Agent Final Size: [0-9., (KMGTEPiB]{{0,42}}){RUNNER_INFO}[^\r\n]*\r?\n"
    rf"(?P<tail>[0-9., (KMGTEPiB]{{1,42}}\))(?={RUNNER_INFO})", re.MULTILINE,
)
AGENT_DISPLAY_SIZE = re.compile(r"In Agent Final Size: [0-9]{1,19} \([0-9.,]+ (?:[KMGTEP]i?)?B\)")
WORKER_COMPLETION_LINE = re.compile(
    rf"(?P<stamp>{RUNNER_TIMESTAMP})\[(?:INFO|ERRR)\] -> "
    r"(?P<message>flowExecutor result: -9999|Original Size: \d+ \([^\r\n]*\)"
    r"|Final Size: \d+ \([^\r\n]*\)|Output Path: [^\r\n]+|Final Failure Reason: [^\r\n]+"
    r"|Run status: ProcessingFailed|Exceeded maximum number of flow elements to process"
    r"|Too many flow elements in flow, processing aborted\.)\r?$"
)
WORKER_SUCCESS_RESULT = re.compile(rf"{RUNNER_INFO}flowExecutor result: 0\r?$")
WORKER_SUCCESS_STATUS = re.compile(rf"{RUNNER_INFO}Run status: Processed\r?$")
WORKER_FAILURE_FINISH = re.compile(rf"{RUNNER_INFO}(?P<message>Finishing file: ProcessingFailed)\r?$")
EVENT_LOG_STAMP = r"\[[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}\] "
EVENT_LOG_PREFIX = re.compile(rf"^{EVENT_LOG_STAMP}", re.MULTILINE)
WORKER_SUMMARY = re.compile(r"\s*- (.+) \[([0-9:.]+)\] \[Output (-?[0-9]+)\]\s*")

SCHEMA = f"""
    CREATE TABLE events(
        rowid INTEGER PRIMARY KEY AUTOINCREMENT,
        job TEXT,
        stamp TEXT DEFAULT CURRENT_TIMESTAMP,
        message TEXT,
        source TEXT NOT NULL DEFAULT 'server',
        {MESSAGE_BYTES_COLUMN}
    )
"""


def setup(con):
    """Create or upgrade the event log inside the caller's write transaction."""
    columns = {row[1] for row in con.execute("PRAGMA table_info(events)")}
    if not columns:
        con.execute(SCHEMA)
    elif "rowid" not in columns:
        # Preserve the numeric checkpoints used by in-flight agent attempts.
        trigger = native_job_logs.RUNNER_BOUNDARY_START
        had_runner_boundary = con.execute("SELECT 1 FROM sqlite_schema WHERE type='trigger' AND name=?",
                                          (trigger,)).fetchone()
        if had_runner_boundary:
            con.execute(f"DROP TRIGGER {trigger}")
        con.execute("ALTER TABLE events RENAME TO events_before_ids")
        con.execute(SCHEMA)
        source = "source" if "source" in columns else "'legacy'"
        stamp = "stamp" if "stamp" in columns else "CURRENT_TIMESTAMP"
        con.execute(f"""INSERT INTO events(rowid,job,stamp,message,source)
                       SELECT rowid,job,{stamp},message,{source} FROM events_before_ids""")
        con.execute("DROP TABLE events_before_ids")
        floor = 0
        if had_runner_boundary:
            cutoff, = con.execute("SELECT COALESCE(MAX(after_event),0) FROM runner_log_boundaries").fetchone()
            floor = max(floor, cutoff)
            native_job_logs.install_runner_boundary_start(con)
        if floor > 0:
            # The legacy table may already have lost its highest numbered rows.
            con.execute("""INSERT INTO sqlite_sequence(name,seq)
                           SELECT 'events',0 WHERE NOT EXISTS
                           (SELECT 1 FROM sqlite_sequence WHERE name='events')""")
            con.execute("UPDATE sqlite_sequence SET seq=max(seq,?) WHERE name='events'", (floor,))
    elif "message_bytes" not in columns:
        con.execute(f"ALTER TABLE events ADD COLUMN {MESSAGE_BYTES_COLUMN}")
    con.execute("CREATE INDEX IF NOT EXISTS event_job ON events(job)")


def message_fields(message):
    if isinstance(message, str) and "\0" in message:
        # Keep a searchable projection for SQL and the exact UTF-8 for log delivery.
        return message.replace("\0", "\ufffd"), message.encode("utf-8")
    return message, None


def log_message(message, exact):
    return message if exact is None else bytes(exact).decode("utf-8")


def append(con, job, message, source="server", *, checkpoint=False):
    text, exact = message_fields(message)
    insert = "INSERT INTO events(job,message,source,message_bytes) VALUES(?,?,?,?)"
    if checkpoint:
        return con.execute(insert + " RETURNING rowid", (job, text, source, exact)).fetchone()[0]
    con.execute(insert, (job, text, source, exact))


def retain_polling_completion(con, job, executor, event, *, use_runner_events=False):
    """A full Polling log supersedes the plain fragments from that run."""
    con.execute("DELETE FROM events WHERE job=? AND source=?", (job, POLLING_TAIL))
    con.execute("DELETE FROM native_job_logs WHERE job=? AND kind IN (?,?,?)",
                (job, POLLING_COMPLETION, NATIVE_POLLING_COMPLETION, POLLING_LOG_PROJECTION))
    kind = NATIVE_POLLING_COMPLETION if use_runner_events else POLLING_COMPLETION
    payload = json.dumps([executor, event]).encode("utf-8")
    con.execute("INSERT INTO native_job_logs(job,kind,content,written_at) VALUES(?,?,?,?)",
                (job, kind, zlib.compress(payload), time.time()))


def logged_terminal_visits(lines, first, visits, stop):
    records = [(index, node) for index, line in enumerate(lines[:stop])
               if (node := NODE_EXECUTION_LOG.search(line.rstrip("\n")))]
    count = len(visits) * 3
    terminal = records[-count:] if count else []
    if len(terminal) != count:
        return None, records
    for position, (name, kind, port, duration) in enumerate(visits):
        (_, heading), (_, elapsed), (_, branch) = terminal[position * 3:position * 3 + 3]
        if (heading.group(1, 2, 3) != (str(first + position), name, kind)
                or elapsed[4] != duration or branch[5] != port):
            return None, records
    return terminal, records


def collection_summary_rows(lines, start, visits):
    if not visits:
        return ()
    summary = [(index, match.groups()) for index in range(start, len(lines))
               if (match := WORKER_SUMMARY.fullmatch(EVENT_LOG_PREFIX.sub("", lines[index])))]
    terminal = summary[-len(visits):]
    expected = [(name, duration, port) for name, _, port, duration in visits]
    return tuple(index for index, _ in terminal) if [fields for _, fields in terminal] == expected else ()


def project_collection_tail(tail, lines, omitted):
    if not omitted:
        return tail

    def normalized(line):
        line = EVENT_LOG_PREFIX.sub("", line).strip()
        return PACKED_SIZE_PREFIX.sub("", line, count=1)

    # A late append can include an authored line with the same display text.
    # Omit only exact rows unique to the attested private portion.
    private = {normalized(lines[index]) for index in omitted}
    private.difference_update(normalized(line) for index, line in enumerate(lines) if index not in omitted)
    return "".join(line for line in tail.splitlines(keepends=True)
                   if normalized(line) not in private)


def project_completed_collection(content, first, visits, *, tail=None):
    unprojected = content if tail is None else tail
    lines = content.splitlines(keepends=True)
    status = next((index for index in range(len(lines) - 1, -1, -1)
                   if WORKER_SUCCESS_STATUS.search(lines[index].rstrip("\n"))), None)
    if status is None or not visits:
        return unprojected
    result = next((index for index in range(status - 1, -1, -1)
                   if WORKER_SUCCESS_RESULT.search(lines[index].rstrip("\n"))), None)
    if result is None:
        return unprojected
    terminal, _ = logged_terminal_visits(lines, first, visits, result)
    if terminal is None:
        return unprojected
    omitted = set(range(terminal[0][0], terminal[-1][0] + 1))
    omitted.update(collection_summary_rows(lines, status + 1, visits))
    if tail is not None:
        return project_collection_tail(tail, lines, omitted)
    return "".join(line for index, line in enumerate(lines) if index not in omitted)


def project_recovered_completion(content, first, reason, visits, *, tail=None, flow_name=None, reported_success=False):
    """Render the verified authored exit using the worker's normal completion footer."""
    # Read the terminal region while preserving the original event and line delimiters.
    end_window = len(content) - 65536
    offset = content.find("\n", end_window) + 1 if end_window > 0 else 0
    lines = content[offset:].splitlines(keepends=True)
    footer = [(index, match) for index, line in enumerate(lines)
              if (match := WORKER_COMPLETION_LINE.search(line.rstrip("\n")))]
    unprojected = content if tail is None else tail
    if len(footer) < 7:
        return unprojected
    (error, diagnostic), (result, executor), _, _, _, (failure, reason_line), (status, run) = footer[-7:]
    messages = [match["message"] for _, match in footer[-7:]]
    if (messages[:2] != [reason, "flowExecutor result: -9999"]
            or not all(message.startswith(prefix) for message, prefix in
                       zip(messages[2:5], ("Original Size: ", "Final Size: ", "Output Path: ")))
            or messages[5:] != ["Final Failure Reason: " + reason, "Run status: ProcessingFailed"]):
        return unprojected

    subflow = visits[0][1] == "FlowEnd"
    observed_visits = visits[1:] if subflow else visits
    terminal, records = logged_terminal_visits(lines, first + int(subflow), observed_visits, error)
    if terminal is None:
        return unprojected
    stamp = diagnostic["stamp"] + "[INFO] -> "
    completed = stamp + "Flow completed"
    if subflow:
        if not isinstance(flow_name, str) or not flow_name or any(char in flow_name for char in "\r\n"):
            return unprojected
        # The original worker records FlowEnd in execution history, but
        # emits no duration or output row for the authored subflow call.
        authored_end = terminal[0][0] if terminal else error
        if not any(index < authored_end and node.group(2, 3) == (visits[0][0], SUBFLOW_EXECUTOR)
                   and int(node[1]) < first for index, node in records):
            return unprojected
        completed = stamp + f"Flow '{flow_name}' completed\n" + completed
    else:
        authored_end = terminal[2][0] + 1
    summary = collection_summary_rows(lines, status + 1, visits[1:])
    finishing = next(((index, match) for index in range(status + 1, len(lines))
                      if (match := WORKER_FAILURE_FINISH.search(lines[index].rstrip("\n")))), None)
    if tail is not None:
        # Polling can serve a later chunk without the rest of its completed trace.
        # Bind the replacements to the original worker timestamps and payloads.
        replacements = [
            (diagnostic, completed),
            (executor, executor[0].rstrip("\r").removesuffix("-9999") + "0"),
            (reason_line, ""),
            (run, run[0].rstrip("\r").removesuffix("ProcessingFailed") + "Processed"),
        ]
        if finishing:
            match = finishing[1]
            replacements.append((match, match[0].rstrip("\r").removesuffix("ProcessingFailed") + "Processed"))
        tail = project_collection_tail(tail, lines, set(range(authored_end, error)) | set(summary))
        for match, replacement in replacements:
            tail = tail.replace(match[0].rstrip("\r"), replacement)
        return tail
    marker = lines[error][:diagnostic.start()] + completed + "\n"
    lines[result] = lines[result][:executor.start("message")] + "flowExecutor result: 0" + lines[result][executor.end("message"):]
    if reported_success:
        lines[result] += executor["stamp"] + "[INFO] -> flowExecutor result was completed\n"
    lines[status] = lines[status][:run.start("message")] + "Run status: Processed" + lines[status][run.end("message"):]
    if finishing:
        index, match = finishing
        lines[index] = lines[index][:match.start("message")] + "Finishing file: Processed" + lines[index][match.end("message"):]
    for index in summary:
        lines[index] = ""
    # Preserve a packed agent-size update even if it precedes the private failure message.
    packed = AGENT_DISPLAY_SIZE.findall(lines[failure][:reason_line.start()])
    lines[failure] = "".join(packed) + "\n" if packed else ""
    return content[:offset] + "".join((*lines[:authored_end], marker, *lines[error + 1:]))


def project_recovered_runner_log(con, job, content, *, polling=False):
    row = con.execute("""SELECT logs.content,report.attempt,json_extract(jobs.steps,'$.blueprint.name')
        FROM native_job_logs logs
        JOIN report_jobs report ON report.job=logs.job JOIN jobs ON jobs.id=logs.job
        WHERE logs.job=? AND logs.kind=? AND jobs.status='Complete'""",
                      (job, RECOVERED_RUNNER_COMPLETION)).fetchone()
    if row:
        attempt, index, reason, visits = json.loads(zlib.decompress(row[0]))
        if row[1] == attempt:
            project = project_completed_collection if reason is None else project_recovered_completion
            proof = (index, visits) if reason is None else (index, reason, visits)
            options = {} if reason is None else {"flow_name": row[2]}
            projected = project(content, *proof, **options)
            if projected != content or not polling:
                return projected
            boundary = native_job_logs.runner_boundary(con, job)
            canonical = polling_completion(con, job, boundary)
            if canonical and canonical[2] and canonical[2] != content:
                return project(canonical[2], *proof, tail=content, **options)
    return content


def polling_log_projection_span(con, job, checkpoint, full):
    if full is None or (saved := native_job_logs.text(con, job, POLLING_LOG_PROJECTION)) is None:
        return None
    event, digest, start, end = json.loads(saved)
    if event != checkpoint or not 0 <= start < end <= len(full) or sha256(full.encode()).hexdigest() != digest:
        return None
    return start, end


def project_polling_completion(con, job, checkpoint, full):
    if (span := polling_log_projection_span(con, job, checkpoint, full)) is None:
        return full
    start, end = span
    return full[:start] + full[end:]


def polling_runner_lines(text):
    return [PACKED_SIZE_PREFIX.sub("", line.strip(), count=1) for line in text.splitlines()]


def polling_log_for_matching(full):
    pieces = []
    cursor = 0
    # Keep the original offsets so the published span still binds to the raw log.
    for pair in SPLIT_AGENT_SIZE_PREFIX.finditer(full):
        if not AGENT_DISPLAY_SIZE.fullmatch(pair["head"] + pair["tail"]):
            continue
        for part in ("head", "tail"):
            start, end = pair.span(part)
            pieces.extend((full[cursor:start], " " * (end - start)))
            cursor = end
    return "".join((*pieces, full[cursor:])) if pieces else full


def partial_collection_prefix_length(full, start, end, tail):
    # A fragment can start inside a step when the completion takes over the
    # log during that step. Bind the suffix to the next two actual log rows.
    following = polling_runner_lines(full[end:])[:2]
    if len(following) != 2 or not all(following):
        return 0
    collection = polling_runner_lines(full[start:end])
    for index in range(1, len(collection) - 1):
        size = len(collection) - index
        if tail[0] != collection[index] or tail[size:size + 2] != following:
            continue
        suffix = collection[index:]
        if tail[:size] != suffix:
            continue
        authored = polling_runner_lines(full[:start])
        if any(authored[offset:offset + size] == suffix for offset, line in enumerate(authored) if line == suffix[0]):
            return 0
        return size
    return 0


def collection_step_prefix_length(tail, position, step, authored, postamble):
    matched = 0
    for expected in step:
        if position + matched == len(tail) or tail[position + matched] != expected:
            break
        matched += 1
    if matched == len(step):
        return matched
    # The reader may see only the beginning of a generated step. A known
    # terminal row can also arrive before the rest of the step's fragments.
    stop = position + matched
    if step[0] in authored:
        return 0
    if matched >= 2 and (stop == len(tail) or tail[stop] in postamble):
        return matched

    # A later append can carry the measured timing while intervening rows
    # were retired. Require every surviving row and the terminal context.
    remaining = iter(step[1:])
    elapsed = False
    for stop in range(position + 1, len(tail)):
        line = tail[stop]
        if line in postamble:
            return stop - position if elapsed else 0
        if not line or line in authored or not any(expected == line for expected in remaining):
            return 0
        if timing := NODE_EXECUTION_LOG.fullmatch(line):
            elapsed |= bool(timing[4])
    return 0


def project_polling_tail(fragments, full, start, end):
    full = polling_log_for_matching(full)
    collection = full[start:end]
    records = iter(NODE_EXECUTION_LOG.finditer(collection))
    steps = {}
    for heading, elapsed, output in zip(records, records, records):
        if not (heading[1] and elapsed[4] and output[5]):
            return fragments
        lines = polling_runner_lines(collection[heading.start():output.end()])
        steps[lines[0]] = lines
    stripped = [fragment.strip() for fragment in fragments]
    authored = set(polling_runner_lines(full[:start]))
    postamble = set(polling_runner_lines(full[end:])) - authored - set(polling_runner_lines(collection))
    postamble.discard("")
    retained = []
    position = 0
    if steps and len(stripped) >= 4 and stripped[0] not in steps:
        position = partial_collection_prefix_length(full, start, end, stripped)
    while position < len(fragments):
        step = steps.get(stripped[position])
        if step is not None and (matched := collection_step_prefix_length(stripped, position, step, authored, postamble)):
            position += matched
        else:
            fragment = fragments[position]
            # The first Polling append has no storage-added newline.
            retained.append(fragment.removesuffix("\n") if position and not retained else fragment)
            position += 1
    return retained


def project_signed_runner_log(con, job, boundary, content):
    projected = project_recovered_runner_log(con, job, content)
    if projected != content:
        return projected
    completion = polling_completion(con, job, boundary)
    if completion is None or completion[2] is None:
        return content
    _, checkpoint, full = completion
    visible = project_polling_completion(con, job, checkpoint, full)
    return content.replace(full, visible, 1) if visible != full else content


def polling_completion(con, job, boundary):
    saved = native_job_logs.text(con, job, POLLING_COMPLETION)
    use_runner_events = saved is None
    if use_runner_events:
        saved = native_job_logs.text(con, job, NATIVE_POLLING_COMPLETION)
        if saved is None:
            return None
    executor, checkpoint = json.loads(saved)
    if boundary is not None and checkpoint <= boundary:
        return None
    row = con.execute("SELECT message,message_bytes FROM events WHERE job=? AND rowid=? AND source='runner'",
                      (job, checkpoint)).fetchone()
    if row is None:
        return None
    # Native jobs keep their individually addressable runner events as the full log.
    return executor, checkpoint, None if use_runner_events else log_message(*row)


def retain_native_polling_completion(con, job, executor):
    boundary = native_job_logs.runner_boundary(con, job) or 0
    row = con.execute("SELECT MAX(rowid) FROM events WHERE job=? AND source='runner' AND rowid>?",
                      (job, boundary)).fetchone()
    if row[0] is not None:
        retain_polling_completion(con, job, executor, row[0], use_runner_events=True)


def current_polling_completion(con, job, executor):
    # A receipt from an earlier attempt may still be retried after the job was run again.
    finished = con.execute("""SELECT 1 FROM jobs WHERE id=? AND status IN ('Complete','Failed','Cancelled')
                             AND NOT EXISTS (SELECT 1 FROM leases WHERE job=?)""", (job, job)).fetchone()
    if not finished:
        return None
    boundary = native_job_logs.runner_boundary(con, job)
    completion = polling_completion(con, job, boundary)
    return completion if completion is not None and completion[0] == executor else None


def append_polling_tail(con, job, executor, text, overwrite, *, require_canonical=False):
    completion = current_polling_completion(con, job, executor)
    if completion is None:
        return False
    checkpoint = completion[1]
    if require_canonical:
        retained = con.execute("""SELECT 1 FROM events WHERE job=? AND source='runner'
                                  AND rowid>? AND rowid<=? AND message=? LIMIT 1""",
                               (job, native_job_logs.runner_boundary(con, job) or 0, checkpoint, text)).fetchone()
        if not retained:
            return False
    text = text.strip()
    if overwrite:
        con.execute("DELETE FROM events WHERE job=? AND source=? AND rowid>?", (job, POLLING_TAIL, checkpoint))
    elif con.execute("SELECT 1 FROM events WHERE job=? AND source=? AND rowid>? LIMIT 1",
                     (job, POLLING_TAIL, checkpoint)).fetchone():
        text += "\n"
    append(con, job, text, POLLING_TAIL)
    return True


def signed_polling_log(con, job, boundary):
    completion = polling_completion(con, job, boundary)
    if completion is None:
        return None
    _, checkpoint, full = completion
    rows = con.execute("SELECT message,message_bytes FROM events WHERE job=? AND source=? AND rowid>? ORDER BY rowid",
                       (job, POLLING_TAIL, checkpoint))
    tail = [log_message(*row) for row in rows]
    if not tail:
        return project_polling_completion(con, job, checkpoint, full)
    if (span := polling_log_projection_span(con, job, checkpoint, full)) is not None:
        start, end = span
        tail = project_polling_tail(tail, full, start, end)
        if not tail:
            return full[:start] + full[end:]
    return native_job_logs.plain_log("".join(tail).encode("utf-8")).decode("utf-8")


def page(con, job, source, after):
    rows = con.execute("""
        WITH log_state AS (
            SELECT j.id, j.status, CASE WHEN ? > 0 AND NOT EXISTS (
                SELECT 1 FROM events previous
                WHERE previous.rowid = ? AND previous.job = j.id
                    AND previous.source IN (?, 'legacy')
            ) THEN 1 ELSE 0 END AS reset
            FROM jobs j WHERE j.id = ? AND NOT EXISTS (
                SELECT 1 FROM replaced_library_jobs replaced WHERE replaced.job = j.id
            )
        )
        SELECT log_state.status, log_state.reset, e.rowid, e.stamp, e.message, e.message_bytes
        FROM log_state LEFT JOIN events e ON e.job = log_state.id
            AND e.source IN (?, 'legacy')
            AND (e.rowid > ? OR log_state.reset = 1)
        ORDER BY e.rowid LIMIT ?
    """, (after, after, source, job, source, after, PAGE_SIZE + 1)).fetchall()
    if not rows:
        return None
    status, reset = rows[0][:2]
    events = [[row[2], row[3], log_message(row[4], row[5])] for row in rows[:PAGE_SIZE] if row[2] is not None]
    return {"status": status, "reset": bool(reset), "events": events,
            "after": events[-1][0] if events else 0 if reset else after,
            "more": len(rows) > PAGE_SIZE}


def legacy_local_completion(con, job, attempt):
    """Identify a legacy server-run completion from its retained dispatch history."""
    report = con.execute("""SELECT 1 FROM report_jobs WHERE job=? AND attempt=? AND agent='Local'""", (job, attempt)).fetchone()
    if not report:
        return False
    messages = [message for message, in con.execute("""SELECT message FROM events WHERE job=? AND source='server'
        AND (message LIKE 'Started on local runner %' OR message LIKE 'Claimed by %'
          OR message LIKE 'Dispatched to %' OR message LIKE 'Awaiting pre-execution check on %'
          OR message LIKE 'Awaiting workspace check on %')""", (job,))]
    return bool(messages and all(re.fullmatch(r"Started on local runner [1-9][0-9]*", message)
                                 for message in messages))


def prune(con, days, *, now):
    cutoff = now - days * DAY_SECONDS if days else None
    # Each server and runner log ages as a unit. A recent entry keeps its earlier context.
    con.execute("""DELETE FROM events WHERE (job,source) IN (
        SELECT logs.job,logs.source
        FROM (SELECT job,source,MAX(stamp) AS written FROM events GROUP BY job,source) logs
        LEFT JOIN jobs j ON j.id=logs.job
        WHERE ((j.id IS NULL AND unixepoch(logs.written)<=?)
               OR (j.status NOT IN ('Queued','Running','Stopping') AND unixepoch(logs.written)<?))
          AND logs.job NOT IN (SELECT job FROM failure_runs WHERE job IS NOT NULL
                                AND status NOT IN ('Failed','Complete'))
    )""", (now - ORPHAN_GRACE, cutoff))
    if cutoff is not None:
        con.execute("DELETE FROM native_job_logs WHERE written_at<?", (cutoff,))


def delay_until_daily_cleanup(now):
    local_time = datetime.fromtimestamp(now)
    next_run = local_time.replace(hour=RETENTION_HOUR, minute=0, second=0, microsecond=0)
    if next_run <= local_time:
        next_run += timedelta(days=1)
    return next_run.timestamp() - now


def start_retention(database):
    def run():
        while True:
            retention_changed.clear()
            try:
                with closing(database()) as con, con:
                    con.execute("BEGIN IMMEDIATE")
                    prune(con, service_logs.settings(con)["jobRetentionDays"], now=time.time())
            except sqlite3.Error:
                logging.getLogger(__name__).exception("Could not expire library file logs")
                retention_changed.wait(60)
            else:
                retention_changed.wait(delay_until_daily_cleanup(time.time()))

    threading.Thread(target=run, name="library-file-log-retention", daemon=True).start()
