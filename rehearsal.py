"""Run a blueprint without letting it touch anything outside its own working folder.

Two features share this. A *trial run* works on a private copy, often a short sample, and skips every element
that would change, send or start something elsewhere. *Ask first* is a library setting: the blueprint runs
normally, but replacing or removing the original waits until an admin has compared the result.
"""
from contextlib import closing
from datetime import datetime
from fractions import Fraction
import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
import uuid

import child_process


CONTEXT = "Rehearsal"
HEADER = "X-Rehearsal"  # A worker without it would run a trial for real.
TRIAL, ASK = "trial", "ask"
OPTION = "ask_first"
NOTE = "rehearsal-note"
FOLDER = "rehearsals"  # In the data folder: the files of finished trials.
TRIAL_DAYS = 7
LOG_LINES = 400
SAMPLES = (60, 300, 0)

# Elements that only read, decide, or work on this job's private copy. Everything else is skipped in a trial,
# so an element that is added later is skipped until somebody has looked at what it does.
PRIVATE = re.compile(r"""
    (?:logic|loop|checksum|system|property|log|audio|image|book|comic|pdf|build|legacy)\..+
  | video\.(?!thumbnail$|extract_audio$).+
  | variable\.(?:set|exists|matches)
  | ai\.(?:add_chapters|suggest_name|decide|enlarge)
  | subtitle\.(?:clean|combine_languages|label_speakers)
  | text\.(?:pattern_match|matches|contains)
  | file\.(?:input|select|source|exists|date_check|extension_is|name_matches|size_check|size_changed|size_within
            |has_hard_links|set_thumbnail|tag|encrypt|decrypt|repair|virus_scan)
  | folder\.(?:input|exists|date_check)
  | flow\.(?:failure_input|complete|fail|fail_reason_matches|goto)
  | library\.is_source | worker\.is | path\.template
  | archive\.(?:zip|seven_zip)
  | meta\.(?!write_nfo$).+
  | (?:radarr|sonarr)\.(?:lookup|original_language)
  | web\.(?:input_url|links|image_links|download)
""", re.VERBOSE)
OUTSIDE = frozenset(("audio.make_audiobook", "build.pre_execute", "comic.extract", "legacy.comic_extract"))

# With "ask first", these change the original in ways that cannot be put off until the answer.
CANNOT_WAIT = frozenset(("file.rename", "folder.delete_source", "folder.move", "text.replace_pattern"))

changed = threading.Event()
log = logging.getLogger(__name__)


STORAGE_SCHEMAS = (
    ("rehearsals", """CREATE TABLE rehearsals(
        job TEXT PRIMARY KEY, kind TEXT NOT NULL, state TEXT NOT NULL, created REAL NOT NULL,
        details TEXT NOT NULL)"""),
    ("rehearsal_notes", """CREATE TABLE rehearsal_notes(
        id INTEGER PRIMARY KEY, job TEXT NOT NULL, attempt INTEGER NOT NULL, part TEXT NOT NULL,
        element TEXT NOT NULL)"""),
)
# A trial is nothing that the tasks for new and finished files should react to.
TASK_TRIGGERS = {"skip_trial_tasks": ("task_runs", """CREATE TRIGGER skip_trial_tasks AFTER INSERT ON task_runs
    WHEN EXISTS(SELECT 1 FROM rehearsals WHERE job=NEW.job AND kind='trial') BEGIN
        DELETE FROM task_runs WHERE id=NEW.id;
    END""")}


def setup(con):
    for _, schema in STORAGE_SCHEMAS:
        con.execute(schema.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))


def setup_tasks(con):
    for _, schema in TASK_TRIGGERS.values():
        con.execute(schema.replace("CREATE TRIGGER ", "CREATE TRIGGER IF NOT EXISTS ", 1))


# While a blueprint runs, on the server or on a worker

def is_private(kind, model=None, variables=None):
    """Whether an element stays within this job. One that saves a file does so only in the temporary folder."""
    from native_variables import expand

    model, variables = model or {}, variables or {}
    if kind in OUTSIDE or not PRIVATE.fullmatch(kind) or kind == "audio.embed_album_art" and model.get("save_mode") \
            or kind == "video.find_intro" and model.get("save_as") in ("edl", "both") \
            or kind.startswith("subtitle.") and model.get("save_as") == "file":
        return False
    destination = expand(model.get("destination_path") or "", variables)
    if kind == "video.extract_disc" and model.get("titles") != "all":
        return True
    if not destination:
        return not kind.startswith(("archive.", "audio.split_", "video.save_", "video.extract_disc"))  # Without a folder these are saved next to the original.
    temporary = variables.get("temp")
    return bool(temporary) and Path(os.path.normpath(destination)).is_relative_to(temporary)


def intercept(mode, node, variables, *, was_original, target, in_loop, record, say):
    """Handle an element that must not run now. Returns the output to follow, or None to run it.

    ``target`` is where a path setting of the element leads and whether that is the original.
    """
    import elements

    kind = node["native"]
    model = node.get("model") or {}
    if mode == TRIAL:
        if is_private(kind, model, variables):
            return None
        say(f"Info: Trial run: skipped '{elements.short(kind)}', which works outside this trial. "
            "Continuing with output 1")
        if record:
            record(NOTE, node["id"], kind)
        return 1
    if in_loop and kind in ("library.deliver", "file.replace_source", "file.delete_source", "file.move"):
        raise ValueError(f"'{elements.short(kind)}' inside a loop cannot wait for approval. "
                         "Turn off 'Ask before changing originals' for this library")
    if kind in ("file.replace_source", "file.delete_source"):
        say("Info: This waits until somebody has approved the result")
        record(NOTE, node["id"], kind)
        return 1
    if kind == "library.deliver":
        redirected = {name.casefold() for name in variables if isinstance(name, str)} & {
            "renamepattern", "libraryoutputpath", "draftboardfile"}
        if redirected:
            raise ValueError("A blueprint that sets its own output folder or name with variables cannot wait for "
                             "approval. Turn off 'Ask before changing originals' for this library")
        return 1  # The server delivers the result, now or after the approval.
    if (kind in CANNOT_WAIT or kind == "file.move" and (was_original or model.get("delete_original"))
            or kind == "file.delete" and target(model.get("file_name"))):
        raise ValueError(f"'{elements.short(kind)}' changes the original right away, so it cannot wait for approval. "
                         "Remove it from the blueprint or turn off 'Ask before changing originals' for this library")
    return None


def note(con, job, part, kind):
    """Remember what an element would have done. Called for the job itself, so a worker can report it too."""
    if not isinstance(part, str) or len(part) > 200 or not isinstance(kind, str) or len(kind) > 200:
        raise ValueError("Invalid trial record")
    con.execute("INSERT INTO rehearsal_notes(job,attempt,part,element) VALUES(?,?,?,?)",
                (job, attempt(con, job), part, kind))


def attempt(con, job):
    row = con.execute("SELECT attempt FROM report_jobs WHERE job=?", (job,)).fetchone()
    return row[0] or 0 if row else 0


def notes(con, job):
    return [row[0] for row in con.execute(
        "SELECT element FROM rehearsal_notes WHERE job=? AND attempt=? ORDER BY id", (job, attempt(con, job))).fetchall()]


def mode(con, job):
    """How a job has to run: as a trial, asking first, or normally."""
    row = con.execute("SELECT kind FROM rehearsals WHERE job=? AND kind=?", (job, TRIAL)).fetchone()
    if row:
        return TRIAL
    options = library_options(con, job)
    return ASK if options and options.get(OPTION) else None


def library_options(con, job):
    row = con.execute("""SELECT l.options FROM library_queue q JOIN libraries l ON l.id=q.library_id
                         WHERE q.job_id=?""", (job,)).fetchone()
    return json.loads(row[0]) if row else None


# Ask first

def check_option(obj, stored, options):
    value = obj.get(OPTION, stored.get(OPTION, False))
    if type(value) is not bool:
        raise ValueError("Choose whether to ask before changing originals")
    if value and options.get("input_type") == "folder":
        raise ValueError("Asking before changing originals works for libraries of files, not of folders")
    return value


def waits(con, job):
    """Whether delivering this result would replace or remove an original that somebody has to approve."""
    if mode(con, job) != ASK:
        return False
    if notes(con, job):
        return True
    row = con.execute("SELECT policy FROM library_output_policy WHERE job=?", (job,)).fetchone()
    policy = json.loads(row[0]) if row else {}
    return policy.get("output_mode") == "replace" or policy.get("completion", "keep") != "keep"


def hold(con, job, output, name, formula_folder, *, deliver):
    """Keep a finished result until it is approved. Returns the message for the job, or None to go ahead."""
    from library_output import same_bytes

    # The answer to an earlier run says nothing about this one.
    con.execute("DELETE FROM rehearsals WHERE job=? AND kind=?", (job, ASK))
    held = notes(con, job)
    if not waits(con, job) or not deliver and not held:
        return None
    if "file.delete_source" not in held:
        with (output.parent / "input").open("rb") as before, output.open("rb") as after:
            source = con.execute("SELECT relative FROM job_sources WHERE job=?", (job,)).fetchone()
            if source and Path(source[0]).name == name and same_bytes(before, after):
                return None  # Nothing would change.
    details = dict(name=name, folder=formula_folder, deliver=deliver, held=held)
    con.execute("INSERT INTO rehearsals(job,kind,state,created,details) VALUES(?,?,'waiting',?,?)",
                (job, ASK, time.time(), json.dumps(details)))
    return "Waiting for approval. The original has not been changed"


def decide(con, data, job, approved):
    if not isinstance(job, str):
        raise ValueError("Choose a result")
    with con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("SELECT state,details FROM rehearsals WHERE job=? AND kind=?", (job, ASK)).fetchone()
        status = con.execute("SELECT status FROM jobs WHERE id=?", (job,)).fetchone()
        if not row or not status or status[0] != "Complete" or row[0] != "waiting":
            raise ValueError("This result is no longer waiting for approval")
        details = json.loads(row[1])
        details.pop("error", None)
        con.execute("UPDATE rehearsals SET state=?,details=? WHERE job=?",
                    ("approved" if approved else "rejected", json.dumps(details), job))
        if not approved:
            report(con, job, "Rejected. The original was kept")
            con.execute("UPDATE jobs SET result='' WHERE id=?", (job,))
            con.execute("UPDATE report_jobs SET output_bytes=input_bytes WHERE job=?", (job,))
    if approved:
        changed.set()
    else:
        (data / uuid.UUID(job).hex / "output").unlink(missing_ok=True)
    return details["name"]


def report(con, job, message):
    import job_events

    con.execute("UPDATE jobs SET stage='' WHERE id=?", (job,))
    job_events.append(con, job, message, "server")


def apply(con, data, job, details):
    """Do to the original what the blueprint and its library asked for."""
    import libraries
    import native_files
    import recycle_bin

    facts = libraries.job_provenance(con, job)
    output = data / uuid.UUID(job).hex / "output"
    if not facts or not output.is_file():
        raise ValueError("The result or the record of its original is gone")
    held = details["held"]
    message = ""
    if "file.replace_source" in held:
        policy = con.execute("SELECT policy FROM library_output_policy WHERE job=?", (job,)).fetchone()
        options = library_options(con, job) or {}
        policy = json.loads(policy[0]) if policy else {
            "unprocessed": "leave", "extensions": libraries.effective_extensions(options),
            "include": options.get("include", []), "exclude": options.get("exclude", [])}
        policy.update(output_mode="replace", completion="keep")
        con.execute("""INSERT INTO library_output_policy VALUES(?,?)
            ON CONFLICT(job) DO UPDATE SET policy=excluded.policy""", (job, json.dumps(policy)))
        con.execute("""INSERT INTO library_delivery(job_id,destination,subfolder,collision) VALUES(?,?,?,'skip')
            ON CONFLICT(job_id) DO UPDATE SET destination=excluded.destination,subfolder=excluded.subfolder,
                collision=excluded.collision""",
                    (job, facts["root"], str(Path(facts["relative"]).parent)))
    if details["deliver"] or "file.replace_source" in held:
        message = libraries.deliver(con, job, output, details["name"], details["folder"]) or ""
        if "original kept" in message:
            raise ValueError(message)
    if "file.delete_source" in held and "file.replace_source" not in held:
        import library_inputs

        parts = native_files.relative_parts(facts["relative"])
        with recycle_bin.for_job(con, job), library_inputs.parent_directory(facts["root"], parts[:-1]) as parent:
            try:
                native_files.remove_verified(parent, parts[-1], facts["signature"],
                                             logical=recycle_bin.original_path(facts))
            except FileNotFoundError:
                pass  # The library's own cleanup has removed it already.
        message = (message + "; " if message else "") + "original removed"
    return message


def apply_approved(database, data, settings=lambda con: {}):
    """Carry out the approvals one by one. A failed one goes back to the list with its reason."""
    import agent_workspace
    import libraries

    with closing(database()) as con:
        for job, raw in con.execute(
                "SELECT job,details FROM rehearsals WHERE kind=? AND state='approved' ORDER BY created", (ASK,)).fetchall():
            details = json.loads(raw)
            try:
                if details["deliver"] and "file.replace_source" not in details["held"]:
                    # Copied before the database is locked, as for any other result.
                    libraries.prestage_delivery(con, job, data / job / "output", details["name"], details["folder"])
                with agent_workspace.using(settings(con), log.warning), con:
                    con.execute("BEGIN IMMEDIATE")
                    if con.execute("SELECT status FROM jobs WHERE id=?", (job,)).fetchone() != ("Complete",):
                        continue  # It runs again, and asks again.
                    message = apply(con, data, job, details)
                    con.execute("UPDATE rehearsals SET state='done' WHERE job=?", (job,))
                    report(con, job, "Approved. " + message)
            except (OSError, ValueError) as error:
                with con:
                    con.execute("UPDATE rehearsals SET state='waiting',details=? WHERE job=?",
                                (json.dumps({**details, "error": str(error)}), job))


# Trial runs

def probe_length(path):
    from library_health import duration

    return duration(path)


def sample(source, target, seconds):
    """Copy part of a video or sound file without converting it. Returns the share of the file it covers."""
    ffmpeg = os.environ.get("NOCTIFLUX_CONVERT_FFMPEG") or shutil.which("ffmpeg")
    length = probe_length(source) if ffmpeg else None
    if not length or length <= seconds * 1.5:
        return None
    # From the middle: the first minutes are often black or credits, which would make every result look good.
    start = max(0, length / 2 - seconds / 2)
    result = child_process.run(
        [ffmpeg, "-nostdin", "-v", "error", "-ss", f"{start:.3f}", "-i", "file:" + str(source), "-t", str(seconds),
         "-map", "0", "-map", "-0:d?", "-c", "copy", "-copy_unknown", "-avoid_negative_ts", "make_zero",
         "-f", sample_format(source), "file:" + str(target)],
        stdin=subprocess.DEVNULL, capture_output=True, timeout=1800)
    if result.returncode or not target.exists() or not target.stat().st_size:
        target.unlink(missing_ok=True)
        return None
    taken = probe_length(target) or seconds
    return float(min(Fraction(1), Fraction(taken) / Fraction(length)))


def sample_format(path):
    return {"mkv": "matroska", "mk3d": "matroska", "webm": "webm", "mp4": "mp4", "m4v": "mp4", "mov": "mov",
            "avi": "avi", "ts": "mpegts", "m2ts": "mpegts", "mts": "mpegts", "mpg": "mpeg", "mpeg": "mpeg",
            "mp3": "mp3", "flac": "flac", "ogg": "ogg", "opus": "ogg", "wav": "wav", "m4a": "ipod",
            "m4b": "ipod", "aac": "adts", "wmv": "asf", "wma": "asf", "flv": "flv", "3gp": "3gp",
            "ogv": "ogg"}.get(path.suffix.lower().lstrip("."), "matroska")


def request_trial(con, data, obj, estimate=None):
    import failure_flows
    import graph
    import job_lifecycle

    path = job_lifecycle.validate_path(obj.get("path"), data.resolve())
    if not path.is_file():
        raise ValueError("Choose a file on the server")
    seconds = obj.get("seconds", SAMPLES[0])
    if type(seconds) is not int or seconds not in SAMPLES:
        raise ValueError("Choose a sample length")
    flow = obj.get("flow")
    plan = graph.snapshot(con, flow) if type(flow) is int else None
    if not plan:
        raise ValueError("Choose a blueprint")
    if failure_flows.assignment(json.loads(plan[1])) is not None:
        raise ValueError("A failure blueprint cannot be tried on a file")
    job = uuid.uuid4().hex
    details = dict(name=path.name, path=str(path), bytes=path.stat().st_size, seconds=seconds, flow=flow,
                   flowName=plan[0], **({"estimate": estimate} if estimate else {}))
    with con:
        con.execute("INSERT INTO rehearsals VALUES(?,?,'preparing',?,?)", (job, TRIAL, time.time(), json.dumps(details)))
    changed.set()
    return job


def prepare_trials(database, data, wake):
    import graph
    import job_lifecycle

    with closing(database()) as con:
        waiting = con.execute("SELECT job,details FROM rehearsals WHERE kind=? AND state='preparing' ORDER BY created",
                              (TRIAL,)).fetchall()
    for job, raw in waiting:
        details = json.loads(raw)
        folder, source = data / job, Path(details["path"])
        try:
            folder.mkdir(exist_ok=True)
            target = folder / "input"
            target.unlink(missing_ok=True)
            share = sample(source, target, details["seconds"]) if details["seconds"] else None
            if share is None:
                shutil.copyfile(source, target)
            details.update(share=share or 1, sampled=share is not None)
            with closing(database()) as con, con:
                con.execute("BEGIN IMMEDIATE")
                plan = graph.snapshot(con, details["flow"])
                if not plan:
                    raise ValueError("The blueprint was deleted")
                if not con.execute("UPDATE rehearsals SET state='queued',details=? WHERE job=? AND state='preparing'",
                                   (json.dumps(details), job)).rowcount:
                    raise ValueError("The trial was removed")
                # Failure blueprints send messages and run commands, so they stay out of it as well.
                con.execute("INSERT OR IGNORE INTO failure_dispatch_guard(job) VALUES(?)", (job,))
                con.execute("INSERT INTO jobs(id,name,flow,steps,status,stage,result) VALUES(?,?,?,?,'Queued','','')",
                            (job, source.name, *plan))
                # Hidden from the queue, the dashboard and the counts: nothing was really processed.
                con.execute("INSERT OR IGNORE INTO replaced_library_jobs(job) VALUES(?)", (job,))
                job_lifecycle.reserve_manual_upload_name(con, job, folder, source.name)
            wake.set()
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            shutil.rmtree(folder, ignore_errors=True)
            with closing(database()) as con, con:
                con.execute("UPDATE rehearsals SET state='failed',details=? WHERE job=?",
                            (json.dumps({**details, "error": str(error)}), job))


def settle_trials(database, data):
    """Turn finished trials into plain records, so that no statistic or list of processed files counts them."""
    with closing(database()) as con:
        ended = con.execute("""SELECT h.job,h.details,j.status,j.stage,j.result FROM rehearsals h JOIN jobs j ON j.id=h.job
            WHERE h.kind=? AND h.state IN ('queued','removed') AND j.status IN ('Complete','Failed','Cancelled')
              AND NOT EXISTS(SELECT 1 FROM leases l WHERE l.job=h.job)""", (TRIAL,)).fetchall()
        for job, raw, status, stage, result in ended:
            settle(con, data, job, json.loads(raw), status, stage, result)
        for job, in con.execute("SELECT job FROM rehearsals WHERE state='removed' AND job NOT IN (SELECT id FROM jobs)"
                                ).fetchall():
            forget(con, data, job)


def settle(con, data, job, details, status, stage, result):
    import job_events
    import job_lifecycle

    sizes = con.execute("""SELECT input_bytes,output_bytes,input_media,output_media FROM report_jobs
                           WHERE job=?""", (job,)).fetchone() or (None,) * 4
    lines = con.execute("SELECT stamp,message,message_bytes FROM events WHERE job=? ORDER BY rowid DESC LIMIT ?",
                        (job, LOG_LINES)).fetchall()
    clock = con.execute("SELECT started,finished FROM report_jobs WHERE job=?", (job,)).fetchone()
    try:
        took = (datetime.fromisoformat(clock[1]) - datetime.fromisoformat(clock[0])).total_seconds()
    except (TypeError, ValueError):
        took = None
    details.update(took=took, before=sizes[0], after=sizes[1] if status == "Complete" else None,
                   original=summary(sizes[2] and json.loads(sizes[2])),
                   result=summary(sizes[3] and json.loads(sizes[3])), output=result,
                   skipped=list(dict.fromkeys(notes(con, job))),
                   log=[[stamp, job_events.log_message(text, raw)] for stamp, text, raw in reversed(lines)])
    if status == "Failed":
        details["error"] = f"{stage}: {reason}" if (reason := failure(con, job, stage)) else stage or "The trial failed"
    folder, kept = data / job, data / FOLDER / job
    kept.mkdir(parents=True, exist_ok=True)
    for name in ("input", "output"):
        if (folder / name).is_file():
            (folder / name).replace(kept / name)
    with con:
        con.execute("BEGIN IMMEDIATE")
        con.execute("UPDATE rehearsals SET state=CASE WHEN state='removed' THEN state ELSE ? END,details=? WHERE job=?",
                    ("done" if status == "Complete" else "failed", json.dumps(details), job))
        con.execute("DELETE FROM rehearsal_notes WHERE job=?", (job,))
        con.execute("DELETE FROM failure_dispatch_guard WHERE job=?", (job,))
        job_lifecycle.retire(con, job, lambda *_: None)
    job_lifecycle.reap(con, data, job=job)


def failure(con, job, stage):
    """A failed job names its element as the stage. Its reason is in the last line of the log."""
    row = con.execute("SELECT message FROM events WHERE job=? ORDER BY rowid DESC LIMIT 1", (job,)).fetchone()
    return row[0] if row and row[0] not in (stage, "Failed") else ""


def remove_trial(con, data, job):
    import queue_controls

    with con:
        con.execute("BEGIN IMMEDIATE")
        if not isinstance(job, str) or not con.execute(
                "UPDATE rehearsals SET state='removed' WHERE job=? AND kind=?", (job, TRIAL)).rowcount:
            raise ValueError("That trial run is gone")
        if con.execute("SELECT 1 FROM jobs WHERE id=? AND status IN ('Queued','Running')", (job,)).fetchone():
            queue_controls.apply(con, job, "cancel")
    changed.set()


def forget(con, data, job):
    shutil.rmtree(data / FOLDER / job, ignore_errors=True)
    with con:
        con.execute("DELETE FROM rehearsals WHERE job=?", (job,))


def sweep(con, data, now=None):
    now = time.time() if now is None else now
    with con:
        con.execute("UPDATE rehearsals SET state='removed' WHERE kind=? AND state IN ('done','failed') AND created<?",
                    (TRIAL, now - TRIAL_DAYS * 86400))
        con.execute("DELETE FROM rehearsals WHERE kind='estimate' AND created<?", (now - TRIAL_DAYS * 86400,))
        con.execute("DELETE FROM rehearsals WHERE kind=? AND job NOT IN (SELECT id FROM jobs)", (ASK,))
        con.execute("DELETE FROM rehearsal_notes WHERE job NOT IN (SELECT id FROM jobs)")


# What the console shows

def summary(media):
    """The few facts about a file that somebody compares, from what was measured."""
    if not isinstance(media, dict):
        return {}
    streams = media.get("streams") or []
    video = next((stream for stream in streams if stream.get("kind") == "video"
                  and not stream.get("attached_picture")), {})
    known = dict(video=video.get("codec"), width=video.get("width"), height=video.get("height"),
                 audio=[stream.get("codec") for stream in streams if stream.get("kind") == "audio"],
                 subtitles=sum(stream.get("kind") == "subtitle" for stream in streams),
                 seconds=media.get("duration_seconds"))
    return {key: value for key, value in known.items() if value not in (None, [], 0)}


def waiting(con, data):
    result = []
    for job, state, created, raw, before, after, media, new_media, library, path in con.execute("""
            SELECT h.job,h.state,h.created,h.details,r.input_bytes,r.output_bytes,r.input_media,r.output_media,
                   l.name,s.path FROM rehearsals h
            JOIN jobs j ON j.id=h.job LEFT JOIN report_jobs r ON r.job=h.job
            LEFT JOIN library_queue q ON q.job_id=h.job LEFT JOIN libraries l ON l.id=q.library_id
            LEFT JOIN job_sources s ON s.job=h.job
            WHERE h.kind=? AND h.state IN ('waiting','approved') AND j.status='Complete'
            ORDER BY h.created DESC,h.job LIMIT 200""", (ASK,)).fetchall():
        details = json.loads(raw)
        result.append(dict(
            id=job, state=state, created=created, name=Path(path).name if path else details["name"],
            newName=details["name"], library=library, path=path, before=before, after=after,
            original=summary(media and json.loads(media)), result=summary(new_media and json.loads(new_media)),
            error=details.get("error", ""), replaces="file.delete_source" not in details["held"],
            output=(data / job / "output").is_file()))
    return result


def trials(con):
    import elements

    result = []
    for job, state, created, raw, status, stage in con.execute("""
            SELECT h.job,h.state,h.created,h.details,j.status,j.stage FROM rehearsals h LEFT JOIN jobs j ON j.id=h.job
            WHERE h.kind=? AND h.state<>'removed' ORDER BY h.created DESC,h.job LIMIT 100""", (TRIAL,)).fetchall():
        details = json.loads(raw)
        if state == "queued" and status != "Queued":
            state = "running"
        result.append(dict(
            id=job, state=state, stage=stage or "", created=created, expires=created + TRIAL_DAYS * 86400,
            **{key: details.get(key) for key in ("name", "path", "bytes", "flowName", "sampled", "share", "before",
                                                 "after", "original", "result", "output", "error", "log", "estimate")},
            skipped=[elements.short(kind) for kind in details.get("skipped", ())]))
    return result


def details(con, data):
    return dict(waiting=waiting(con, data), trials=trials(con), samples=SAMPLES)


def waiting_count(con):
    return con.execute("""SELECT COUNT(*) FROM rehearsals h JOIN jobs j ON j.id=h.job
        WHERE h.kind=? AND h.state='waiting' AND j.status='Complete'""", (ASK,)).fetchone()[0]


def file(con, data, job, side):
    """Where the original or the result of a trial or a waiting job is kept, and its name."""
    row = con.execute("SELECT kind,details FROM rehearsals WHERE job=?", (job,)).fetchone()
    if not row or side not in ("input", "output"):
        raise ValueError("The file is gone")
    details = json.loads(row[1])
    path = data / FOLDER / job / side if row[0] == TRIAL else data / job / side
    if not path.is_file():
        raise ValueError("The file is gone")
    return path, details["name"] if side == "input" or row[0] == ASK else details.get("output") or details["name"]


def frame(path, position):
    """One picture of a video or image, at a share of its length."""
    if not 0 <= position <= 1:
        raise ValueError("Unknown picture")
    ffmpeg = os.environ.get("NOCTIFLUX_CONVERT_FFMPEG") or shutil.which("ffmpeg")
    length = probe_length(path) or 0
    # The last frame can lie well before the end of the sound.
    at = min(length * position, max(0, length - 1))
    result = child_process.run([ffmpeg, "-nostdin", "-v", "error", "-ss", f"{at:.3f}", "-i", "file:" + str(path),
                                "-map", "0:v:0", "-frames:v", "1", "-vf", "scale='min(1600,iw)':-2", "-q:v", "3",
                                "-f", "mjpeg", "-"], stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
    if result.returncode or not result.stdout:
        raise ValueError("This file has no picture to compare")
    return result.stdout


def start(database, data, wake, settings=lambda con: {}):
    def work():
        swept = 0
        while True:
            changed.clear()
            try:
                apply_approved(database, data, settings)
                import savings

                savings.prepare(database, data)
                prepare_trials(database, data, wake)
                settle_trials(database, data)
                if time.monotonic() - swept > 3600 or not swept:
                    with closing(database()) as con:
                        sweep(con, data)
                    swept = time.monotonic()
            except Exception:  # One bad record must not stop all later approvals.
                log.exception("Approvals and trial runs could not be handled")
            changed.wait(15)

    threading.Thread(target=work, name="rehearsals", daemon=True).start()
