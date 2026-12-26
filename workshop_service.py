"""Persistent Workshop uploads and asynchronous task execution."""
import json
import logging
import math
import os
from pathlib import Path
import re
import signal
import sqlite3
import stat
import subprocess
import sys
from contextlib import ExitStack, closing, contextmanager, suppress
from datetime import datetime, timezone
from functools import partial
from tempfile import NamedTemporaryFile, TemporaryDirectory, TemporaryFile
import threading
import time
from urllib.parse import parse_qs
from uuid import UUID, uuid4

import former_names
import workshop_catalog
import workshop_dashboard
import workshop_db
import workshop_llm
import workshop_models
import workshop_vmaf
from native_plugins import windows_host_job

LOG = logging.getLogger("noctiflux.workshop.service")

MAX_RESULT = 16 * 1024**2
MAX_REQUEST = MAX_RESULT + 65536
TASK_LOG_LIMIT = 256 * 1024
GIB = 1024**3
UPLOAD_GRACE = 3600
UPLOAD_MAINTENANCE = 900
TASK_DAYS = 30
FINISH_RETRIES = (1, 3, 10)
UPLOAD_PAGE_SIZE = 100
TASK_PAGE_SIZE = 100
RECENT_TASK_COUNT = 50
UPLOAD_SETTINGS = "upload-storage"
SERVICE_OPTIONS = "service-options"
MAX_WORKERS = 32
CLOCK_INTERVAL = 1
CANONICAL_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
STATUS = {"Queued": 0, "Running": 1, "Complete": 2, "Failed": 3, "Cancelled": 3}
STATUS_LABELS = {"Queued": "Pending", "Running": "Running", "Complete": "Completed",
                 "Failed": "Failed", "Cancelled": "Cancelled"}
CANCEL_TASK = 1
NATIVE_TOOL_TASKS = {"audionormalization", "computevmaf"}
NATIVE_CONTROL_READY = "native-tool-control-ready"
NATIVE_TOOL_PID = "native-tool-pid"
DATABASE_ERRORS = (sqlite3.Error, workshop_db.DatabaseError)


def page_boundary(cursor, error):
    if not isinstance(cursor,str) or len(cursor)>80:
        raise ValueError(error)
    stamp, _, key = cursor.partition(":")
    try:
        epoch = float(stamp)
    except ValueError:
        raise ValueError(error) from None
    if not math.isfinite(epoch) or not CANONICAL_UUID.fullmatch(key):
        raise ValueError(error)
    return epoch, key


def elapsed_text(started, completed, *, now=None):
    if started is None:
        return "-"
    end = completed if completed is not None else (time.time() if now is None else now)
    seconds = round(abs(end - started), 6)
    for unit, size in (("week",604800), ("day",86400), ("hour",3600), ("minute",60), ("second",1)):
        if seconds >= size:
            count = int(seconds // size)
            return f"{count} {unit}" + ("" if count == 1 else "s")
    milliseconds = int(seconds * 1000)
    return f"{milliseconds} millisecond" + ("" if milliseconds == 1 else "s")


def task_original_name(con, kind, body, created, *, manual=False):
    fields = {key.casefold(): value for key, value in body.items()}

    def upload_name(field):
        try:
            key = str(UUID(fields.get(field)))
        except (ValueError, TypeError, AttributeError):
            return ""
        row = con.execute("SELECT name FROM uploads WHERE id=? AND expires>?", (key, created)).fetchone()
        return row[0] if row else ""

    if kind == "computevmaf":
        source = upload_name("sourcefileguid")
        encoded = upload_name("transcodedfileguid")
        if manual:
            return "; ".join(name for name in (source,encoded) if name)
        return f"source={source}; transcoded={encoded}" if source and encoded else ""
    if kind == "subtitletranslator" and not manual:
        subtitle = fields.get("srtcontent")
        if isinstance(subtitle, str) and len(subtitle[:201].encode("utf-16-le", "surrogatepass")) > 400 and subtitle.strip():
            source, target = (
                value[:200].encode("utf-8","replace").decode("utf-8") if isinstance(value,str) else ""
                for value in (fields.get("sourcelanguagecode"),fields.get("targetlanguagecode"))
            )
            return f"subtitle_{source}_to_{target}.srt"
        return ""
    if kind in ("audionormalization","generatesubtitles","detectlanguage","subtitlesync","imagesubtitleconverter"):
        return upload_name("fileguid")
    return ""


def read_bytes(stream, size):
    while size:
        chunk = stream.read(min(size,1024*1024))
        if not chunk:
            raise ValueError("Incomplete Workshop request")
        yield chunk
        size -= len(chunk)


def body_chunks(handler, limit):
    stream = handler.rfile
    lengths = handler.headers.get_all("Content-Length",[])
    codings = handler.headers.get_all("Transfer-Encoding",[])
    if not codings and len(lengths)==1 and re.fullmatch(r"[0-9]{1,16}",lengths[0]):
        size = int(lengths[0])
        if size > limit:
            raise RequestSizeError("Workshop request is too large")
        if not size:
            raise ValueError("Invalid Workshop request size")
        yield from read_bytes(stream,size)
        return
    if lengths or [coding.lower() for coding in codings] != ["chunked"]:
        raise ValueError("Expected a length or chunked Workshop request")
    remaining = limit
    while True:
        line = stream.readline(1024)
        if not line.endswith(b"\r\n"):
            raise ValueError("Invalid Workshop chunk size")
        size_token = line[:-2].split(b";",1)[0]
        if not re.fullmatch(rb"[0-9A-Fa-f]{1,16}",size_token):
            raise ValueError("Invalid Workshop chunk size")
        size = int(size_token,16)
        if size > remaining:
            raise RequestSizeError("Workshop request is too large")
        if not size:
            if remaining == limit or stream.readline(2) != b"\r\n":
                raise ValueError("Invalid final Workshop chunk")
            return
        yield from read_bytes(stream,size)
        remaining -= size
        if stream.read(2) != b"\r\n":
            raise ValueError("Invalid Workshop chunk ending")


def initialize_schema(con):
    con.executescript("""
        CREATE TABLE IF NOT EXISTS uploads(
            id VARCHAR(64) PRIMARY KEY, name TEXT NOT NULL, created DOUBLE PRECISION NOT NULL,
            expires DOUBLE PRECISION NOT NULL, agent VARCHAR(200) NOT NULL DEFAULT '');
        CREATE TABLE IF NOT EXISTS tasks(
            id VARCHAR(64) PRIMARY KEY, kind VARCHAR(64) NOT NULL, parameters TEXT NOT NULL,
            label TEXT NOT NULL, agent TEXT NOT NULL, created DOUBLE PRECISION NOT NULL,
            state VARCHAR(16) NOT NULL, result TEXT, error TEXT,
            started DOUBLE PRECISION, completed DOUBLE PRECISION, original_name TEXT,
            cancel_requested INTEGER NOT NULL DEFAULT 0, occupying INTEGER NOT NULL DEFAULT 0,
            progress TEXT);
        CREATE TABLE IF NOT EXISTS task_settings(
            kind VARCHAR(64) PRIMARY KEY, options TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS llm_providers (
            id VARCHAR(64) PRIMARY KEY, name TEXT NOT NULL, url TEXT NOT NULL, model TEXT NOT NULL, token TEXT NOT NULL,
            kind VARCHAR(16) NOT NULL DEFAULT 'compatible');
    """)
    workshop_db.task_index(con,"workshop_queue","state,created")
    workshop_db.task_index(con,"workshop_occupying","kind"," WHERE occupying=1")


def history_days():
    try:
        return max(0, int(os.environ.get("NOCTIFLUX_WORKSHOP_TASK_DAYS", TASK_DAYS)))
    except ValueError:
        return TASK_DAYS


def retry_database(action):
    """Repeat a write that must not be lost while the database is busy or restarting."""
    for wait in FINISH_RETRIES:
        try:
            return action()
        except DATABASE_ERRORS:
            LOG.warning("The Workshop could not update a task. Trying again in %s s", wait)
            time.sleep(wait)
    return action()


class UploadCapacityError(ValueError):
    pass


class RequestSizeError(ValueError):
    pass


class TaskDisabledError(ValueError):
    pass


class SlotLimit:
    def __init__(self):
        self.condition = threading.Condition()
        self.limit = 1
        self.active = 0

    def resize(self, limit):
        with self.condition:
            self.limit = limit
            self.condition.notify_all()

    def acquire(self, blocking=True, timeout=None):
        with self.condition:
            if blocking:
                if not self.condition.wait_for(lambda: self.active < self.limit, timeout):
                    return False
            elif self.active >= self.limit:
                return False
            self.active += 1
            return True

    def available(self):
        with self.condition:
            return self.active < self.limit

    def release(self):
        with self.condition:
            self.active -= 1
            self.condition.notify()


class Store:
    def __init__(self, data, capacity, workers, connection=""):
        self.data = data.resolve()
        self.uploads = self.data / "uploads"
        self.uploads.mkdir(parents=True,exist_ok=True,mode=0o700)
        self.task_logs = self.data / "task-logs"
        self.task_logs.mkdir(parents=True,exist_ok=True,mode=0o700)
        self.task_log_guard = threading.Lock()
        self.capacity = capacity
        self.managed_workers = isinstance(capacity, SlotLimit)
        self.worker_count = workers
        self.workers = []
        self.options_guard = threading.Lock()
        self.upload_guard = threading.Lock()
        self.upload_reserved = 0
        self.upload_used = 0
        self.executing = set()
        self.event_condition = threading.Condition()
        self.event_versions = {"tasks":0,"uploads":0}
        self.vmaf_scores = workshop_vmaf.ScoreCache()
        self.changed = threading.Event()
        self.stopping = threading.Event()
        path = self.data/"workshop.sqlite"
        if not connection.strip():
            former_names.rename_workshop_file(path)
        self.database = workshop_db.Database(path, connection.strip())
        self.database.acquire()
        try:
            finished_models, self.upload_max_gib, options = self.setup()
            for staged in self.uploads.glob(".incoming-*"):
                if staged.is_file() or staged.is_symlink():
                    staged.unlink()
            self.recover_upload_removals(self.uploads.glob(".retired-*"))
            self.maintain_uploads()
        except BaseException:
            self.database.close()
            raise
        for (key,) in finished_models:
            self.clean_model_stage(key)
        self.start_workers(options["workers"] if self.managed_workers else workers)
        self.upload_maintenance = threading.Thread(target=self.clean_uploads, daemon=True, name="workshop-uploads")
        self.upload_maintenance.start()

    def start_workers(self, limit):
        self.worker_count = limit
        if self.managed_workers:
            self.capacity.resize(limit)
        for index in range(len(self.workers), limit):
            worker = threading.Thread(target=self.work,args=(index,),daemon=True,name=f"workshop-{index+1}")
            self.workers.append(worker)
            worker.start()
        self.changed.set()

    def setup(self):
        with closing(self.connect()) as con, con:
            if isinstance(con,workshop_db.Connection):
                workshop_db.write_lock(con)
            former_names.rename_workshop_records(con, workshop_db.table_columns)
            initialize_schema(con)
            con.execute("""UPDATE tasks SET state='Cancelled',result=NULL,error='Operation cancelled',
                            completed=?,cancel_requested=0 WHERE state='Running' AND cancel_requested=?""",
                        (time.time(), CANCEL_TASK))
            con.execute("UPDATE tasks SET state='Queued',progress=NULL,started=NULL WHERE state='Running'")
            con.execute("UPDATE tasks SET occupying=0 WHERE occupying=1")
            seed = [(kind,json.dumps(workshop_catalog.defaults(kind,self.data))) for kind in workshop_catalog.TASKS]
            seed.append((workshop_models.TASK,'{"concurrency":1}'))
            seed.append((UPLOAD_SETTINGS, '{"max_gib":20}'))
            seed.append((SERVICE_OPTIONS, json.dumps({"workers":self.worker_count or 2,
                                                     "vmafThreads":None})))
            con.executemany("INSERT INTO task_settings VALUES(?,?) ON CONFLICT(kind) DO NOTHING",seed)
            stored = dict(con.execute("SELECT kind,options FROM task_settings WHERE kind IN (?,?)",
                                      (UPLOAD_SETTINGS,SERVICE_OPTIONS)))
            options = json.loads(stored[SERVICE_OPTIONS])
            if self.managed_workers and self.worker_count is not None:
                options["workers"] = self.worker_count
                con.execute("UPDATE task_settings SET options=? WHERE kind=?", (json.dumps(options), SERVICE_OPTIONS))
            finished_models = con.execute("""SELECT id FROM tasks WHERE kind=? AND
                                         state IN ('Complete','Cancelled','Failed')""", (workshop_models.TASK,)).fetchall()
            return finished_models, json.loads(stored[UPLOAD_SETTINGS])["max_gib"], options

    def connect(self):
        return self.database.connect()

    def close(self):
        self.stopping.set()
        self.changed.set()
        with self.event_condition:
            self.event_condition.notify_all()
        with self.options_guard:
            workers = tuple(self.workers)
        for worker in workers:
            worker.join(3)
        self.upload_maintenance.join(3)
        self.database.close()

    def notify(self, topic):
        with self.event_condition:
            self.event_versions[topic] += 1
            self.event_condition.notify_all()

    def event_updates(self):
        previous = {}
        next_tick = None
        while True:
            with self.event_condition:
                timeout = 15 if next_tick is None else max(0, next_tick - time.monotonic())
                self.event_condition.wait_for(
                    lambda: self.stopping.is_set() or self.event_versions != previous, timeout=timeout)
                if self.stopping.is_set():
                    return
                current = self.event_versions.copy()
            changes = {topic: version for topic, version in current.items() if version != previous.get(topic)}
            previous = current
            tick = time.monotonic()
            if "tasks" in changes:
                with closing(self.connect()) as con:
                    running = con.execute("""SELECT 1 FROM tasks WHERE state='Running'
                        AND kind!=? LIMIT 1""", (workshop_models.TASK,)).fetchone()
                next_tick = (next_tick if next_tick is not None else tick + CLOCK_INTERVAL) if running else None
            clock = None
            if next_tick is not None and tick >= next_tick:
                clock = time.time()
                next_tick = tick + CLOCK_INTERVAL
            yield changes, clock

    def event_batches(self):
        for changes, clock in self.event_updates():
            frames = [workshop_dashboard.sse_message(topic, version) for topic, version in changes.items()]
            if clock is not None:
                frames.append(workshop_dashboard.sse_message("clock", clock))
            yield ("".join(frames) or ": heartbeat\n\n").encode()

    def console_event_batches(self):
        initial = True
        rows = []
        for changes, clock in self.event_updates():
            if "tasks" in changes:
                with closing(self.connect()) as con:
                    rows = con.execute("""SELECT id,kind,label,agent,original_name,created,started,completed,state
                        FROM tasks WHERE kind!=? ORDER BY created,id""",
                        (workshop_models.TASK,)).fetchall()
            frames = []
            if "tasks" in changes or clock is not None:
                now = clock if clock is not None else time.time()
                frames.extend(workshop_dashboard.console_task_events(rows, STATUS_LABELS, elapsed_text, now))
            if "uploads" in changes and not initial:
                frames.extend(workshop_dashboard.console_upload_events(self.upload_settings(complete=True), GIB))
            initial = False
            yield ("".join(frames) or ": heartbeat\n\n").encode()

    def clean_uploads(self):
        while not self.stopping.wait(UPLOAD_MAINTENANCE - (time.time() % UPLOAD_MAINTENANCE)):
            try:
                with self.upload_guard:
                    self.maintain_uploads()
                self.release_abandoned_tasks()
                self.remove_old_tasks()
            except DATABASE_ERRORS + (OSError,):
                LOG.exception("Workshop maintenance failed")

    def release_abandoned_tasks(self):
        """Fail tasks marked as running that no worker holds, and free their slots."""
        now = time.time()
        with closing(self.connect()) as con, con:
            workshop_db.write_lock(con)
            rows = con.execute("SELECT id FROM tasks WHERE (state='Running' OR occupying=1) AND started<?",
                               (now-60,)).fetchall()
            abandoned = [(key,) for key, in rows if key not in self.executing]
            con.executemany("UPDATE tasks SET occupying=0 WHERE id=?", abandoned)
            con.executemany(f"""UPDATE tasks SET state='Failed',result=NULL,cancel_requested=0,completed={now!r},
                error='The Workshop service could not record how this task ended' WHERE id=? AND state='Running'""", abandoned)
        if abandoned:
            self.changed.set()
            self.notify("tasks")

    def remove_old_tasks(self):
        """Delete finished tasks, with their results and logs, after the configured number of days."""
        days = history_days()
        if not days:
            return
        with closing(self.connect()) as con, con:
            workshop_db.write_lock(con)
            # The model list reads its download history from these rows.
            old = con.execute("""SELECT id FROM tasks WHERE state IN ('Complete','Failed','Cancelled') AND occupying=0
                AND kind<>? AND COALESCE(completed,created)<?""", (workshop_models.TASK, time.time()-days*86400)).fetchall()
            con.executemany("DELETE FROM tasks WHERE id=?", old)
        for key, in old:
            if CANONICAL_UUID.fullmatch(key):
                (self.task_logs / (key + ".log")).unlink(missing_ok=True)
        if old:
            self.notify("tasks")

    @contextmanager
    def removing_uploads(self):
        retired = []
        try:
            with closing(self.connect()) as con, con:
                workshop_db.write_lock(con)
                yield con, retired
        except BaseException:
            try:
                self.recover_upload_removals(retired)
            except DATABASE_ERRORS + (OSError,):
                LOG.exception("Could not recover pending Workshop upload removals")
            raise
        else:
            for path in retired:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    LOG.warning("Could not finalize removal of Workshop upload %s", path.name)

    def recover_upload_removals(self, retired):
        with closing(self.connect()) as con:
            for path in retired:
                key = path.name.removeprefix(".retired-")
                if not CANONICAL_UUID.fullmatch(key):
                    continue
                if con.execute("SELECT 1 FROM uploads WHERE id=?", (key,)).fetchone():
                    destination = self.uploads / key
                    if not destination.exists():
                        path.rename(destination)
                else:
                    path.unlink(missing_ok=True)

    def active_uploads(self, con):
        active = set()
        for raw, in con.execute("SELECT parameters FROM tasks WHERE state IN ('Queued','Running') OR occupying=1"):
            for field, value in json.loads(raw).items():
                if field.lower() in ("fileguid", "sourcefileguid", "transcodedfileguid") and isinstance(value, str):
                    try:
                        active.add(str(UUID(value)))
                    except ValueError:
                        continue
        return active

    def maintain_uploads(self):
        now = time.time()
        with self.removing_uploads() as (con, retired):
            uploads = []
            for key, created, expires in con.execute(
                    "SELECT id,created,expires FROM uploads ORDER BY created,id").fetchall():
                if not CANONICAL_UUID.fullmatch(key):
                    continue
                path = self.uploads / key
                try:
                    details = path.lstat()
                except FileNotFoundError:
                    continue
                if stat.S_ISREG(details.st_mode):
                    uploads.append((key, created, expires, path, details.st_size))
            used = sum(row[-1] for row in uploads)
            capacity = self.upload_max_gib * GIB
            can_expire = any(expiry <= now and created <= now-UPLOAD_GRACE
                             for _, created, expiry, _, _ in uploads)
            if not can_expire and used <= capacity:
                self.upload_used = used
                return
            protected = self.active_uploads(con)
            survivors = []
            for key, created, expires, path, size in uploads:
                if key not in protected and expires <= now and created <= now-UPLOAD_GRACE:
                    if self.remove_upload(con, retired, key, path):
                        used -= size
                        continue
                survivors.append((key, created, path, size))
            if used > capacity:
                target = capacity * 9 // 10
                for key, created, path, size in survivors:
                    if used <= target:
                        break
                    if key not in protected and created <= now-UPLOAD_GRACE and self.remove_upload(con, retired, key, path):
                        used -= size
            self.upload_used = used
        if retired:
            self.notify("uploads")

    def remove_upload(self, con, retired, key, path):
        tombstone = self.uploads / (".retired-" + path.name)
        try:
            path.rename(tombstone)
            retired.append(tombstone)
        except FileNotFoundError:
            pass
        except OSError:
            LOG.warning("Could not stage removal of Workshop upload %s", key)
            return False
        con.execute("DELETE FROM uploads WHERE id=?", (key,))
        return True

    def delete_uploads(self, key=None):
        with self.upload_guard:
            removed = protected = failed = released_bytes = 0
            with self.removing_uploads() as (con, retired):
                if key is None:
                    selected = con.execute("SELECT id FROM uploads ORDER BY created,id").fetchall()
                else:
                    selected = con.execute("SELECT id FROM uploads WHERE id=?", (key,)).fetchall()
                active = self.active_uploads(con) if selected else ()
                for identifier, in selected:
                    if not CANONICAL_UUID.fullmatch(identifier):
                        continue
                    if identifier in active:
                        protected += 1
                        continue
                    path = self.uploads / identifier
                    try:
                        details = path.lstat()
                        if not stat.S_ISREG(details.st_mode):
                            failed += 1
                            continue
                        size = details.st_size
                    except FileNotFoundError:
                        size = 0
                    if self.remove_upload(con, retired, identifier, path):
                        removed += 1
                        released_bytes += size
                    else:
                        failed += 1
            self.upload_used = max(0, self.upload_used - released_bytes)
        if removed:
            self.notify("uploads")
        return {"removed":removed,"protected":protected,"failed":failed}

    def upload_settings(self, change=None, *, cursor=None, complete=False):
        condition = ""
        args = ()
        if cursor is not None:
            created,key = page_boundary(cursor,"Invalid Workshop upload cursor")
            condition = "WHERE created<? OR (created=? AND id>?)"
            args = (created,created,key)
        with self.upload_guard:
            if change is not None:
                maximum = change.get("maxUploadStorageGb")
                if type(maximum) is not int or not 1 <= maximum <= 50:
                    raise ValueError("Upload storage must be from 1 to 50 GiB")
                with closing(self.connect()) as con, con:
                    workshop_db.write_lock(con)
                    con.execute("UPDATE task_settings SET options=? WHERE kind=?",
                                (json.dumps({"max_gib":maximum}), UPLOAD_SETTINGS))
                self.upload_max_gib = maximum
                self.maintain_uploads()
            limit = "" if complete else "LIMIT ?"
            if not complete:
                args += (UPLOAD_PAGE_SIZE + 1,)
            with closing(self.connect()) as con:
                records = con.execute(f"""SELECT id,name,agent,created,expires FROM uploads
                    {condition} ORDER BY created DESC,id {limit}""", args).fetchall()
            uploads = []
            for key, name, agent, created, expires in (records if complete else records[:UPLOAD_PAGE_SIZE]):
                if not CANONICAL_UUID.fullmatch(key):
                    continue
                try:
                    details = (self.uploads / key).lstat()
                except FileNotFoundError:
                    continue
                if stat.S_ISREG(details.st_mode):
                    uploads.append({"id":key,"name":name,"agent":agent,"bytes":details.st_size,
                                    "created":created,"expires":expires})
            result = {"maxUploadStorageGb":self.upload_max_gib,"usedUploadBytes":self.upload_used,"uploads":uploads}
            if not complete and len(records)>UPLOAD_PAGE_SIZE:
                key, _, _, created, _ = records[UPLOAD_PAGE_SIZE-1]
                result["nextCursor"] = f"{created!r}:{key}"
        if change is not None:
            self.notify("uploads")
        return result

    def reserve_upload(self, size):
        if self.upload_used + self.upload_reserved + size > self.upload_max_gib * GIB:
            raise UploadCapacityError
        self.upload_reserved += size

    def receive(self, handler, limit, *, file_name=None, upload_agent=None):
        name = handler.headers.get("x-file-name","file") if file_name is None else file_name
        name = name.replace(chr(92),"/").rsplit("/",1)[-1]
        if not name or len(name)>255 or any(ord(c)<32 for c in name):
            raise ValueError("Invalid file name")
        agent = (handler.headers.get("x-agent-name", "") if upload_agent is None else upload_agent)[:200]
        expiry = handler.headers.get("x-file-expiry", "").strip()
        delay = UPLOAD_GRACE
        if re.fullmatch(r"[+-]?[0-9]{1,10}", expiry) and -(2**31) <= int(expiry) < 2**31:
            delay = max(60, int(expiry))
        length = handler.headers.get("Content-Length", "")
        known_size = int(length) if re.fullmatch(r"[0-9]{1,16}", length) else 0
        key = str(uuid4())
        staged = None
        final = self.uploads / key
        reserved = 0
        try:
            with self.upload_guard:
                self.maintain_uploads()
                if known_size:
                    self.reserve_upload(known_size)
                    reserved = known_size
            with NamedTemporaryFile(prefix=".incoming-", dir=self.uploads, delete=False) as output:
                staged = Path(output.name)
                for block in body_chunks(handler, limit):
                    if not known_size:
                        with self.upload_guard:
                            self.reserve_upload(len(block))
                            reserved += len(block)
                    output.write(block)
                output.flush()
                os.fsync(output.fileno())
            with self.upload_guard:
                if self.upload_used + reserved > self.upload_max_gib * GIB:
                    raise UploadCapacityError
                created = time.time()
                try:
                    staged.replace(final)
                    with closing(self.connect()) as con, con:
                        con.execute("INSERT INTO uploads(id,name,created,expires,agent) VALUES(?,?,?,?,?)",
                                    (key, name, created, created+delay, agent))
                except BaseException:
                    final.unlink(missing_ok=True)
                    raise
                self.upload_used += reserved
                self.upload_reserved -= reserved
                reserved = 0
        finally:
            try:
                if staged:
                    staged.unlink(missing_ok=True)
            finally:
                with self.upload_guard:
                    self.upload_reserved -= reserved
        self.notify("uploads")
        return {"id":key}

    def queue(self, kind, body, label, agent, *, manual=False):
        if kind not in workshop_catalog.TASKS or not isinstance(body,dict):
            raise ValueError("Unknown Workshop task")
        with self.upload_guard, closing(self.connect()) as con, con:
            workshop_db.write_lock(con)
            self.require_task_enabled(con,kind)
            key = self.enqueue(con,kind,body,label,agent,manual=manual)
        self.changed.set()
        self.notify("tasks")
        return {"id":key}

    def require_task_enabled(self, con, kind):
        if kind not in workshop_catalog.TASKS:
            raise ValueError("Unknown Workshop task")
        name, _, default, _ = workshop_catalog.TASKS[kind]
        row = con.execute("SELECT options FROM task_settings WHERE kind=?", (kind,)).fetchone()
        if row and json.loads(row[0]).get("concurrency",default)==0:
            raise TaskDisabledError(f"Task type {name} is disabled on this Workshop")

    def enqueue(self, con, kind, body, label, agent, *, manual=False):
        key = str(uuid4())
        created = time.time()
        original_name = task_original_name(con,kind,body,created,manual=manual)
        con.execute("""INSERT INTO tasks(id,kind,parameters,label,agent,created,state,original_name)
                       VALUES(?,?,?,?,?,?,?,?)""",
                    (key,kind,json.dumps(body),label[:200],agent[:200],created,"Queued",original_name))
        return key

    def append_task_log(self, key, message):
        if not CANONICAL_UUID.fullmatch(key) or not message or not message.strip():
            return
        stamp = datetime.now(timezone.utc).isoformat(timespec="microseconds").removesuffix("+00:00")+"0Z"
        try:
            with self.task_log_guard:
                path = self.task_logs / (key + ".log")
                with path.open("a",encoding="utf-8",errors="replace",newline="\n") as stream:
                    stream.write(f"[{stamp}] {message}\n")
        except OSError:
            LOG.warning("Could not write the Workshop task log for %s",key)

    def task_log(self, key):
        with closing(self.connect()) as con:
            if not con.execute("SELECT 1 FROM tasks WHERE id=?", (key,)).fetchone():
                return None
        return self.read_task_log(key)

    def task_details(self, key):
        with closing(self.connect()) as con:
            row = con.execute("""SELECT kind,label,agent,original_name,started,completed,state,error,result,created,
                                        CASE WHEN kind='subtitletranslator' THEN parameters ELSE NULL END
                                 FROM tasks WHERE id=?""", (key,)).fetchone()
        if row is None:
            return None
        kind, name, agent, original, started, completed, state, error, result, created, parameters = row
        return dict(self.read_task_log(key), kind=kind, type=workshop_dashboard.TASK_DETAIL_NAMES.get(kind,kind),
                    name=name, agent=agent, originalName=original or "", created=created, started=started, completed=completed,
                    elapsed=elapsed_text(started,completed), state=state,
                    resultText=workshop_dashboard.result_text(kind,state,error,result,parameters))

    def read_task_log(self, key):
        path = self.task_logs / (key + ".log")
        with self.task_log_guard:
            try:
                with path.open("rb") as stream:
                    size = os.fstat(stream.fileno()).st_size
                    truncated = size > TASK_LOG_LIMIT
                    if truncated:
                        stream.seek(size-TASK_LOG_LIMIT)
                    data = stream.read(TASK_LOG_LIMIT)
            except FileNotFoundError:
                return {"id":key,"log":"","truncated":False}
        if truncated and b"\n" in data:
            data = data.partition(b"\n")[2]
        return {"id":key,"log":data.decode("utf-8","replace"),"truncated":truncated}

    def status(self, key):
        with closing(self.connect()) as con:
            row = con.execute("SELECT state,result,error,progress FROM tasks WHERE id=?", (key,)).fetchone()
        if row:
            state,body,error,progress = row
            result = {"id":key,"status":STATUS[state],"error":error,"result":json.loads(body) if body else None}
            if progress:
                result["progress"] = json.loads(progress)
            return result

    def recent(self):
        with closing(self.connect()) as con:
            rows = con.execute("""SELECT id,kind,label,agent,created,state,error,progress FROM tasks
                                  WHERE kind!=? ORDER BY created DESC LIMIT 100""",
                               (workshop_models.TASK,)).fetchall()
        fields = ("id","kind","name","agent","created","state","error")
        return [dict(zip(fields,row),progress=json.loads(row[-1]) if row[-1] else None) for row in rows]

    def queue_view(self, view, status="", kind="", *, cursor=None):
        args = [workshop_models.TASK]
        if view=="processing":
            order, scope, direction = "COALESCE(started,created)", "state='Running'", "ASC"
        elif view=="upcoming":
            order, scope, direction = "created", "state='Queued'", "ASC"
        elif view=="recent":
            order, scope, direction = "COALESCE(completed,created)", "state IN ('Complete','Failed')", "DESC"
        else:
            raise ValueError("Choose a Workshop task view")
        conditions = ["kind!=?",scope]
        page_size = TASK_PAGE_SIZE
        paging = True
        if view=="recent":
            status = workshop_dashboard.STATES.get(status.strip())
            kind = kind.strip().lower() if kind.strip().lower() in workshop_catalog.TASKS else None
            if status is not None:
                conditions.append("state=?")
                args.append(status)
            if kind is not None:
                conditions.append("kind=?")
                args.append(kind)
            if status is None and kind is None:
                page_size, paging = RECENT_TASK_COUNT, False
        if cursor is not None:
            if not paging:
                raise ValueError("Select a task filter to browse older finished tasks")
            epoch,key = page_boundary(cursor,"Invalid Workshop task cursor")
            bound = "<" if direction=="DESC" else ">"
            conditions.append(f"({order}{bound}? OR ({order}=? AND id>?))")
            args.extend((epoch,epoch,key))
        args.append(page_size+int(paging))
        with closing(self.connect()) as con:
            rows = con.execute(f"""SELECT id,kind,label,agent,created,started,completed,state,error,progress,
                       {order} AS sort_at FROM tasks WHERE {' AND '.join(conditions)}
                       ORDER BY sort_at {direction},id LIMIT ?""",args).fetchall()
        fields = ("id","kind","name","agent","created","started","completed","state","error")
        result = {"items":[dict(zip(fields,row[:9]),progress=json.loads(row[9]) if row[9] else None)
                           for row in rows[:page_size]]}
        if paging and len(rows)>page_size:
            boundary = rows[page_size-1]
            result["nextCursor"] = f"{boundary[-1]!r}:{boundary[0]}"
        return result

    def dashboard(self, span, kind, status, limit=12, *, now=None):
        anchor = time.time() if now is None else now
        seconds = workshop_dashboard.WINDOWS.get(span, workshop_dashboard.WINDOWS["7d"])
        labels = {key:value[0] for key,value in workshop_catalog.TASKS.items()}
        args = [workshop_models.TASK, anchor-2*seconds]
        condition = "WHERE kind!=? AND COALESCE(completed,started,created)>=?"
        if kind.strip():
            condition += " AND kind=?"
            args.append(next((key for key,label in labels.items() if label==kind), ""))
        if status.strip():
            condition += " AND state=?"
            args.append(workshop_dashboard.STATES.get(status, ""))
        with closing(self.connect()) as con:
            rows = con.execute(f"""SELECT id,kind,label,agent,created,started,completed,state,error,
                    COALESCE(completed,started,created) AS relevant FROM tasks {condition}
                    ORDER BY relevant DESC,id""",args).fetchall()
        return workshop_dashboard.aggregate(rows, anchor-seconds, limit, labels)

    def models(self, change=None):
        presets = workshop_models.presets()
        root = workshop_models.model_root(self.data)
        with closing(self.connect()) as con, con:
            if change is not None:
                workshop_db.write_lock(con)
            model_field = workshop_db.json_field(con,"parameters","model")
            rows = con.execute(f"""SELECT {model_field},id,state,error,progress FROM tasks
                               WHERE kind=? ORDER BY created,id""",(workshop_models.TASK,)).fetchall()
            history = {name:(key,state,error,progress) for name,key,state,error,progress in rows}
            if change is not None:
                name,action = change.get("model"),change.get("action")
                if not isinstance(name,str) or name not in presets:
                    raise ValueError("Choose a built-in Faster-Whisper model")
                active = history.get(name)
                if action=="install":
                    if active and active[1] in ("Queued","Running"):
                        return {"id":active[0]}
                    if (root/name).exists() or (root/name).is_symlink():
                        raise ValueError("A local model already uses this name")
                    if root.is_symlink():
                        raise ValueError("Choose a regular Faster-Whisper model directory")
                    workshop_models.assert_space(root if root.exists() else self.data,presets[name])
                    key = self.enqueue(con,workshop_models.TASK,{"model":name},f"Install {name}","Workshop")
                elif action=="cancel":
                    if not active or active[1] not in ("Queued","Running"):
                        raise ValueError("This model has no active download")
                    key = active[0]
                    con.execute("UPDATE tasks SET state='Cancelled',error=NULL,completed=? WHERE id=?",(time.time(),key))
                else:
                    raise ValueError("Unknown model download action")
            else:
                installed = set(workshop_catalog.models(self.data))
                entries = []
                for name,model in presets.items():
                    key,state,error,progress = history.get(name,(None,"Available",None,None))
                    if name in installed:
                        state = "Installed"
                    elif (root/name).exists() or (root/name).is_symlink():
                        state = "Path in use"
                    elif state=="Complete":
                        state,error,progress = "Available",None,None
                    entries.append({"model":name,"bytes":workshop_models.model_bytes(model),"state":state,
                                    "repo":model["repo"],"revision":model["revision"],"error":error,
                                    "progress":json.loads(progress) if progress else None})
                return {"models":entries}
        self.changed.set()
        return {"id":key}

    def providers(self, change=None):
        with closing(self.connect()) as con, con:
            if change is not None:
                if change.get("action") in ("models","test"):
                    return workshop_llm.configure(con,change)
                workshop_db.write_lock(con)
                workshop_llm.configure(con,change)
            return workshop_llm.public_profiles(con)

    def translation_test(self, handler):
        if handler.headers.get("Content-Length")=="0":
            return handler.json_reply({"error":"Request body is required."},code=400)
        try:
            body = json.loads(b"".join(body_chunks(handler,MAX_REQUEST)))
        except json.JSONDecodeError as error:
            return handler.json_reply({"error":f"Failed to parse request JSON: {error.msg}"},code=400)
        except ValueError as error:
            return handler.json_reply({"error":str(error)},code=400)
        return self.run_translation_test(handler, body)

    def run_translation_test(self, handler, body):
        from workshop_tasks import srt_value

        if not isinstance(body,dict):
            return handler.json_reply({"error":"Invalid request body."},code=400)
        fields = {key.casefold():value for key,value in body.items()}
        expected = ("SrtContent","SourceLanguageCode","TargetLanguageCode")
        for field in expected:
            value = fields.get(field.casefold())
            if not isinstance(value,str) or not value.strip():
                return handler.json_reply({"error":f"{field} must not be empty."},code=400)
        try:
            key = str(UUID(fields.get("llmuid")))
        except (AttributeError,TypeError,ValueError):
            return handler.json_reply({"error":"LLM not found."},code=400)
        with closing(self.connect()) as con:
            provider = workshop_llm.profile(con,key)
            row = con.execute("SELECT options FROM task_settings WHERE kind='subtitletranslator'").fetchone()
        if provider is None:
            return handler.json_reply({"error":"LLM not found."},code=400)
        settings = workshop_catalog.defaults("subtitletranslator",self.data) | json.loads(row[0])
        subtitle,source,target = (fields[field.casefold()] for field in expected)
        try:
            result = workshop_llm.translate(provider,srt_value(subtitle),source,target,
                                         settings["batch"],settings["before"],settings["after"])
        except ValueError as error:
            return handler.json_reply({"error":f"Test failed: {error}","cueCount":0,"errorCount":1},code=400)
        return handler.json_reply({key:result[key] for key in ("translatedSrt","cueCount","errorCount")})

    def service_options(self, change=None):
        with self.options_guard:
            with closing(self.connect()) as con, con:
                if change is not None:
                    workshop_db.write_lock(con)
                saved, = con.execute("SELECT options FROM task_settings WHERE kind=?", (SERVICE_OPTIONS,)).fetchone()
                options = json.loads(saved)
                if change is not None:
                    if not isinstance(change, dict) or not change.keys() <= options.keys():
                        raise ValueError("Expected Workshop service settings")
                    options.update(change)
                    workers, threads = options["workers"], options["vmafThreads"]
                    if type(workers) is not int or not 1 <= workers <= MAX_WORKERS:
                        raise ValueError("Concurrent tasks must be from 1 to 32")
                    if threads is not None and (type(threads) is not int or not 1 <= threads <= 20):
                        raise ValueError("VMAF threads must be from 1 to 20")
                    con.execute("UPDATE task_settings SET options=? WHERE kind=?", (json.dumps(options), SERVICE_OPTIONS))
            if change is not None and self.managed_workers and not self.stopping.is_set():
                self.start_workers(options["workers"])
        return {**options,"maxWorkers":MAX_WORKERS,"defaultVmafThreads":workshop_vmaf.configured_threads()}

    def settings(self, change=None):
        with closing(self.connect()) as con, con:
            if change is not None:
                kind = change.get("kind")
                workshop_db.write_lock(con)
                providers = workshop_llm.public_profiles(con)
                values = workshop_catalog.update(kind,change.get("values"),self.data,providers)
                row = con.execute("SELECT options FROM task_settings WHERE kind=?",(kind,)).fetchone()
                updated = json.loads(row[0]) | values
                if updated.get("provider") and updated.get("provider")==updated.get("fallback_provider"):
                    raise ValueError("Choose a different fallback provider")
                con.execute("UPDATE task_settings SET options=? WHERE kind=?",(json.dumps(updated),kind))
            else:
                providers = workshop_llm.public_profiles(con)
            stored = dict(con.execute("SELECT kind,options FROM task_settings"))
        if change is not None:
            self.changed.set()
        tasks = []
        for kind,(name,label,_,inputs) in workshop_catalog.TASKS.items():
            specs = workshop_catalog.setting_fields(kind,self.data,providers)
            values = workshop_catalog.defaults(kind,self.data) | json.loads(stored[kind])
            tasks.append({"id":kind,"name":name,"label":label,"inputs":inputs,"settings":specs,"values":values})
        return {"tasks":tasks,"workers":self.worker_count}

    def cancel(self, key):
        changed = False
        with closing(self.connect()) as con, con:
            workshop_db.write_lock(con)
            row = con.execute("SELECT state,kind,occupying,cancel_requested FROM tasks WHERE id=?", (key,)).fetchone()
            if row is None:
                return False
            state, kind, occupying, requested = row
            if state=="Running" and occupying and kind!=workshop_models.TASK:
                if requested != CANCEL_TASK:
                    con.execute("UPDATE tasks SET cancel_requested=? WHERE id=?",(CANCEL_TASK,key))
                    self.append_task_log(key,f"Task {key} cancellation requested")
                    changed = True
            elif state in ("Queued","Running"):
                con.execute("""UPDATE tasks SET state='Cancelled',error='Operation cancelled',completed=?,
                               cancel_requested=0 WHERE id=?""",(time.time(),key))
                self.append_task_log(key,"Task cancelled")
                changed = True
        self.changed.set()
        if changed:
            self.notify("tasks")
        return True

    def running_cancellation(self, key):
        with closing(self.connect()) as con:
            row = con.execute("SELECT cancel_requested FROM tasks WHERE id=? AND state='Running'",(key,)).fetchone()
        return row[0] if row is not None else None

    def claim(self, *, reserve=False):
        with ExitStack() as reservation:
            with closing(self.connect()) as con, con:
                workshop_db.write_lock(con)
                saved_options, = con.execute("SELECT options FROM task_settings WHERE kind=?", (SERVICE_OPTIONS,)).fetchone()
                global_options = json.loads(saved_options)
                if self.managed_workers:
                    active, = con.execute("SELECT COUNT(*) FROM tasks WHERE occupying=1").fetchone()
                    if active >= global_options["workers"]:
                        return None
                concurrency = workshop_db.json_field(con,"s.options","concurrency",integer=True)
                row = con.execute(f"""SELECT t.id,t.kind,t.parameters,s.options FROM tasks t
                                   JOIN task_settings s ON s.kind=t.kind
                                   WHERE t.state='Queued' AND
                                     (SELECT COUNT(*) FROM tasks active WHERE active.kind=t.kind
                                      AND active.occupying=1) < {concurrency}
                                   ORDER BY t.created,t.id LIMIT 1""").fetchone()
                if row:
                    if reserve:
                        if not self.capacity.acquire(blocking=False):
                            return None
                        reservation.callback(self.capacity.release)
                    key,kind,parameters,saved = row
                    con.execute("UPDATE tasks SET state='Running',occupying=1,started=?,completed=NULL WHERE id=?",
                                (time.time(),key))
                    defaults = {} if kind==workshop_models.TASK else workshop_catalog.defaults(kind,self.data)
                    options = defaults | json.loads(saved)
                    if kind == "computevmaf" and not options["threads"] and global_options["vmafThreads"] is not None:
                        options["threads"] = global_options["vmafThreads"]
                    if kind == "detectlanguage" and not options["model"]:
                        (transcription,) = con.execute(
                            "SELECT options FROM task_settings WHERE kind='generatesubtitles'"
                        ).fetchone()
                        source = workshop_catalog.defaults("generatesubtitles", self.data) | json.loads(transcription)
                        keys = ("model", "device", "compute_type", "transcription_engine", "whisper_asr_url",
                                "whisper_asr_timeout")
                        options.update({field:source[field] for field in keys})
                    if options.get("provider"):
                        options["llm"] = workshop_llm.profile(con,options["provider"])
                    if options.get("fallback_provider"):
                        options["fallback_llm"] = workshop_llm.profile(con,options["fallback_provider"])
                    row = key,kind,parameters,options
            if row and row[1]!=workshop_models.TASK:
                self.notify("tasks")
            reservation.pop_all()
            return row

    def execute_claimed(self, job):
        def release():
            with closing(self.connect()) as con, con:
                con.execute("UPDATE tasks SET occupying=0 WHERE id=?", (job[0],))

        self.executing.add(job[0])
        try:
            self.execute(*job)
        finally:
            try:
                if job[1] == workshop_models.TASK:
                    self.clean_model_stage(job[0])
                retry_database(release)
            finally:
                self.executing.discard(job[0])
                self.changed.set()

    def work(self, index):
        while not self.stopping.is_set():
            if index < self.worker_count and (not self.managed_workers or self.capacity.available()):
                try:
                    job = self.claim(reserve=True)
                    if job:
                        self.execute_reserved(job)
                        continue
                except (*DATABASE_ERRORS, OSError):
                    LOG.exception("Workshop worker failed")
                    self.stopping.wait(workshop_db.RECLAIM_SECONDS)
            self.changed.wait(.25)
            self.changed.clear()

    def execute_reserved(self, job):
        try:
            self.execute_claimed(job)
        except (*DATABASE_ERRORS, OSError):
            LOG.exception("Workshop worker failed")
        finally:
            self.capacity.release()

    def clean_model_stage(self, key):
        try:
            workshop_models.remove_staging(self.data,key)
        except (OSError,ValueError):
            LOG.exception("The Workshop could not clean up staged model files")

    def uploaded_filename(self, body):
        fields = {key.casefold(): value for key, value in body.items()}
        try:
            key = str(UUID(fields.get("fileguid")))
        except (TypeError, ValueError, AttributeError):
            return None
        with closing(self.connect()) as con:
            row = con.execute("SELECT name FROM uploads WHERE id=?", (key,)).fetchone()
        return row[0] if row else None

    def execute(self, key, kind, parameters, settings):
        result, error = None, None
        vmaf_key = None
        cached = None
        interrupted = False
        model = None
        self.append_task_log(key,"Task started")
        try:
            body = json.loads(parameters)
            model = body.get("model") if isinstance(body, dict) else None
            job = {"parameters": body, "settings": settings, "id": key}
            if kind in ("audionormalization", "imagesubtitleconverter"):
                job["upload_name"] = self.uploaded_filename(body)
            if kind == "computevmaf":
                fields = {name.casefold(): value for name, value in body.items()}
                vmaf_key = workshop_vmaf.parse(fields, self.uploads).cache_key()
                cached = self.vmaf_scores.get(vmaf_key)
            if cached is not None:
                result = cached
            else:
                state = self.run_backend(key, kind, job)
                interrupted = state is None
                if state is not None:
                    error = state.get("error")
                    if not error:
                        result = json.dumps(state["result"])
        except (OSError, ValueError, TypeError, KeyError,*DATABASE_ERRORS) as problem:
            error = str(problem)[:500] or "Workshop backend failed"
        finished = retry_database(partial(self.record_outcome, key, kind, settings, result, error, model,
                                          interrupted))
        if finished is None:
            return
        if kind!=workshop_models.TASK:
            self.notify("tasks")
        if vmaf_key is not None and cached is None and finished=="Complete":
            self.vmaf_scores.store(vmaf_key, result)

    def record_outcome(self, key, kind, settings, result, error, model, interrupted):
        """Store how a task ended and return its state, or None when it is no longer this worker's to finish."""
        with closing(self.connect()) as con, con:
            workshop_db.write_lock(con)
            row = con.execute("SELECT cancel_requested FROM tasks WHERE id=? AND state='Running'",(key,)).fetchone()
            if row is None or (interrupted and row[0] != CANCEL_TASK):
                return None
            if row[0] == CANCEL_TASK:
                result, error, outcome = None, "Operation cancelled", "Cancelled"
            else:
                outcome = "Failed" if error else "Complete"
            if kind==workshop_models.TASK and outcome=="Complete":
                try:
                    workshop_models.publish(self.data,key,model)
                except (ValueError,OSError) as problem:
                    error = str(problem)[:500] or "Could not publish the model"
                    result, outcome = None, "Failed"
            updated = con.execute("""UPDATE tasks SET state=?,result=?,error=?,completed=?,cancel_requested=0 WHERE id=?""",
                                  (outcome,result,error,time.time(),key)).rowcount
            if updated:
                message = {"Cancelled": f"Task {key} cancelled", "Complete": "Task completed"}.get(outcome)
                if message is None:
                    message = self.redact_task_log(error,settings)
                # Publish the final line before readers can observe the terminal state.
                self.append_task_log(key,message)
        return outcome if updated else None

    def redact_task_log(self, text, settings):
        secrets = [os.getenv("NOCTIFLUX_COMPUTE_TOKEN","")]
        if worker_key := getattr(self, "worker_key", None):
            secrets.append(worker_key.value)
        secrets.extend((settings.get(name) or {}).get("key","") for name in ("llm","fallback_llm"))
        for secret in sorted(filter(None,secrets),key=len,reverse=True):
            text = text.replace(secret,"[redacted]")
        return text

    def run_backend(self, key, kind, job):
        if self.running_cancellation(key) != 0 or self.stopping.is_set():
            return None
        with TemporaryDirectory() as folder, TemporaryFile() as output, TemporaryFile() as diagnostics:
            progress_path = Path(folder)/"progress.json"
            control_ready = progress_path.with_name(NATIVE_CONTROL_READY)
            verbose_logging = kind in ("subtitlesync", "generatesubtitles") and job["settings"].get("verbose")
            stderr = diagnostics if verbose_logging else subprocess.DEVNULL
            environment = dict(os.environ, TMPDIR=folder)
            command = [sys.executable, __file__, kind, str(self.uploads), str(progress_path)]
            with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=output, stderr=stderr,
                                  env=environment, start_new_session=True) as proc:
                long_task = kind in ("generatesubtitles","detectlanguage","imagesubtitleconverter","computevmaf",workshop_models.TASK)
                # A task may run for as long as it reports progress.
                patience = 3600 if long_task else 900
                if kind == "generatesubtitles" and job["settings"].get("transcription_engine") == "whisper-asr":
                    patience = max(patience, job["settings"].get("whisper_asr_timeout",60)*60 + 300)
                deadline = time.monotonic() + patience
                previous = None
                close_job = None
                try:
                    if os.name == "nt":
                        # The worker still waits for its job input, so its children inherit this ownership.
                        close_job = windows_host_job(proc.pid)
                    proc.stdin.write(json.dumps(job).encode() + b"\n")
                    proc.stdin.flush()
                    while proc.poll() is None:
                        if time.monotonic() > deadline:
                            raise ValueError("Workshop task timed out")
                        if self.running_cancellation(key) != 0 or self.stopping.is_set():
                            return None
                        current = self.record_progress(key,progress_path,previous)
                        if current != previous:
                            deadline = time.monotonic() + patience
                            previous = current
                        self.stopping.wait(.15)
                finally:
                    try:
                        if close_job is not None:
                            close_job()
                            proc.wait()
                    finally:
                        if proc.poll() is None:
                            stop_backend(proc, control_ready.is_file())
                    if proc.returncode and kind in NATIVE_TOOL_TASKS:
                        reap_native_tool(progress_path.with_name(NATIVE_TOOL_PID), proc.pid)
                    if verbose_logging:
                        size = diagnostics.seek(0, os.SEEK_END)
                        diagnostics.seek(max(0,size-TASK_LOG_LIMIT))
                        text = diagnostics.read(TASK_LOG_LIMIT).decode("utf-8","replace").rstrip()
                        text = self.redact_task_log(text,job["settings"])
                        if text:
                            self.append_task_log(key,text)
                            print(text,file=sys.stderr,flush=True)
                if proc.returncode:
                    raise ValueError("Workshop backend did not complete")
                self.record_progress(key,progress_path,previous)
            output.seek(0)
            raw = output.read(MAX_RESULT+1)
        if len(raw)>MAX_RESULT:
            raise ValueError("Workshop result exceeds 16 MiB")
        return json.loads(raw)

    def record_progress(self, key, path, previous):
        try:
            current = path.read_text()
        except (FileNotFoundError, PermissionError):
            # Windows refuses a read while the task replaces the file.
            return previous
        if current!=previous:
            with closing(self.connect()) as con, con:
                changed = con.execute("UPDATE tasks SET progress=? WHERE id=? AND state='Running'",
                                      (current,key)).rowcount
            if changed:
                self.notify("tasks")
        return current

    def serve(self, handler, limit):
        path, _, params = handler.path.partition("?")
        parts = path.removeprefix("/remote/").split("/")
        method = handler.command
        try:
            if parts == ["events"] and method == "GET":
                return handler.event_reply(self.event_batches())
            if path == "/sse" and method == "GET":
                return handler.event_reply(self.console_event_batches())
            if parts == ["upload"] and method == "POST":
                return handler.json_reply(self.receive(handler,limit))
            if method == "DELETE" and (parts == ["uploads"] or len(parts) == 2 and parts[0] == "upload"):
                if parts == ["uploads"]:
                    return handler.json_reply(self.delete_uploads())
                try:
                    key = str(UUID(parts[1]))
                except ValueError:
                    return handler.json_reply({"removed":0,"protected":0,"failed":0})
                result = self.delete_uploads(key)
                return handler.json_reply(result,code=409 if result["protected"] else 503 if result["failed"] else 200)
            if parts == ["upload-storage"] and method == "GET":
                parameters = parse_qs(params,keep_blank_values=True)
                cursors = parameters.get("cursor",[])
                if len(cursors)>1:
                    raise ValueError("Invalid Workshop upload cursor")
                return handler.json_reply(self.upload_settings(cursor=cursors[0] if cursors else None))
            if parts == ["upload-storage"] and method == "POST":
                change = json.loads(b"".join(body_chunks(handler, 4096)))
                if not isinstance(change, dict):
                    raise ValueError("Expected Workshop upload settings")
                return handler.json_reply(self.upload_settings(change))
            if parts == ["queue"] and method == "GET":
                query = parse_qs(params,keep_blank_values=True)
                cursors = query.get("cursor",[])
                if len(cursors)>1:
                    raise ValueError("Invalid Workshop task cursor")
                return handler.json_reply(self.queue_view(
                    query.get("view",["processing"])[0],query.get("status",[""])[0],
                    query.get("type",[""])[0],cursor=cursors[0] if cursors else None))
            if parts == ["dashboard"] and method == "GET":
                query = parse_qs(params)
                return handler.json_reply(self.dashboard(
                    query.get("dateRange",["7d"])[0],query.get("taskType",[""])[0],query.get("status",[""])[0]))
            if parts == ["tasks"] and method == "GET":
                return handler.json_reply(self.recent())
            if parts == ["service-options"]:
                if method == "GET":
                    return handler.json_reply(self.service_options())
                if method == "POST":
                    change = json.loads(b"".join(body_chunks(handler, 4096)))
                    if not isinstance(change, dict):
                        raise ValueError("Expected Workshop service settings")
                    return handler.json_reply(self.service_options(change))
            if parts == ["settings"]:
                if method=="GET":
                    return handler.json_reply(self.settings())
                change = json.loads(b"".join(body_chunks(handler,16*1024)))
                if not isinstance(change,dict):
                    raise ValueError("Expected Workshop settings")
                return handler.json_reply(self.settings(change))
            if parts == ["providers"]:
                if method=="GET":
                    return handler.json_reply(self.providers())
                change = json.loads(b"".join(body_chunks(handler,16*1024)))
                if not isinstance(change,dict):
                    raise ValueError("Expected Workshop provider settings")
                return handler.json_reply(self.providers(change))
            if parts == ["models"]:
                if method=="GET":
                    return handler.json_reply(self.models())
                change = json.loads(b"".join(body_chunks(handler,4096)))
                if not isinstance(change,dict):
                    raise ValueError("Expected a model download action")
                return handler.json_reply(self.models(change))
            if len(parts) >= 2 and parts[0] == "task":
                query = parse_qs(params)
                if len(parts)==2 and method=="POST":
                    kind = parts[1].casefold()
                    with closing(self.connect()) as con:
                        self.require_task_enabled(con,kind)
                    payload = json.loads(b"".join(body_chunks(handler,MAX_REQUEST)))
                    label = query.get("displayName",[""])[0]
                    agent = handler.headers.get("x-agent-name","")
                    manual = query.get("origin",[""])[0]=="manual"
                    return handler.json_reply(self.queue(kind,payload,label,agent,manual=manual))
                key = str(UUID(parts[1]))
                if len(parts)==2 and method=="GET":
                    result = self.status(key)
                    return handler.json_reply(result) if result else handler.send_error(404)
                if len(parts)==3 and parts[2]=="log" and method=="GET":
                    log = self.task_log(key)
                    return handler.json_reply(log) if log is not None else handler.send_error(404)
                if len(parts)==3 and parts[2]=="details" and method=="GET":
                    details = self.task_details(key)
                    return handler.json_reply(details) if details is not None else handler.send_error(404)
                if len(parts)==3 and parts[2]=="cancel" and method=="POST":
                    return handler.json_reply({"id":key}) if self.cancel(key) else handler.send_error(404)
            if len(parts)==2 and parts[0]=="download" and method=="GET":
                key = str(UUID(parts[1]))
                with closing(self.connect()) as con:
                    row = con.execute("SELECT name FROM uploads WHERE id=? AND expires>?",
                                      (key,time.time())).fetchone()
                if row:
                    try:
                        return handler.send_upload(self.uploads/key,row[0])
                    except FileNotFoundError:
                        pass
        except UploadCapacityError:
            return handler.send_error(507,"Workshop upload storage is full")
        except RequestSizeError as error:
            return handler.send_error(413 if parts == ["upload"] else 400, str(error))
        except TaskDisabledError as error:
            return handler.data_reply(str(error).encode(),"text/plain; charset=utf-8",403)
        except (ValueError,TypeError,AttributeError,RecursionError) as error:
            return handler.send_error(400,str(error) if isinstance(error,ValueError) and error.args else "Invalid Workshop request")
        except DATABASE_ERRORS:
            return handler.send_error(503,"Workshop database is unavailable")
        except OSError:
            return handler.send_error(400,"Could not store or retrieve Workshop media")
        return handler.send_error(404)


def kill_backend(pid):
    try:
        if os.name == "posix":
            os.killpg(pid, signal.SIGKILL)
        else:
            os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass


def stop_backend(process, native_control_ready):
    if native_control_ready:
        try:
            # The worker can close its tool group before exiting its own group.
            process.stdin.close()
            process.wait(timeout=1.5)
            return
        except (BrokenPipeError, subprocess.TimeoutExpired):
            pass
    kill_backend(process.pid)
    process.wait()


def reap_native_tool(path, owner):
    if os.name != "posix":
        return
    try:
        pid = int(path.read_text())
        if pid > 1 and os.getsid(pid) == owner and os.getpgid(pid) == pid:
            kill_backend(pid)
    except (FileNotFoundError, ProcessLookupError, ValueError):
        pass


class NativeToolProcess(subprocess.Popen):
    def __init__(self, command, **options):
        if os.name == "posix":
            options["process_group"] = 0
        super().__init__(command, **options)

    def kill(self):
        if os.name == "posix":
            kill_backend(self.pid)
        elif self.poll() is None:
            try:
                subprocess.run(["taskkill", "/pid", str(self.pid), "/t", "/f"],
                               capture_output=True, timeout=1, check=False)
            except (OSError, subprocess.TimeoutExpired):
                pass
            if self.poll() is None:
                super().kill()


class NativeToolCancellation:
    """Own the media tool group while the worker interprets its output."""

    def __init__(self, pid_path):
        self.guard = threading.Lock()
        self.requested = False
        self.process = None
        self.pid_path = pid_path

    def request(self):
        with self.guard:
            self.requested = True
            if self.process is not None:
                self.process.kill()
            kill_backend(os.getpid())

    @contextmanager
    def open(self, command, **options):
        process = None
        try:
            with self.guard:
                self.process = process = NativeToolProcess(command, **options)
                self.pid_path.write_text(str(process.pid))
                if self.requested:
                    process.kill()
            with process:
                try:
                    yield process
                except BaseException:
                    process.kill()
                    raise
        finally:
            if process is not None:
                with self.guard:
                    if process.poll() is None:
                        process.kill()
                        process.wait()
                    self.pid_path.unlink(missing_ok=True)
                    self.process = None


def watch_backend_parent(native_cancel):
    # The service keeps its end of the input pipe open while it owns the worker.
    os.read(sys.stdin.fileno(), 1)
    if native_cancel is None:
        kill_backend(os.getpid())
    else:
        native_cancel.request()


if __name__ == "__main__":
    import workshop_tasks

    progress_path = Path(sys.argv[3])

    def progress(done,total,unit="cues"):
        new_path = progress_path.with_suffix(".tmp")
        state = {"completed":done,"total":total}
        if unit!="cues":
            state["unit"] = unit
        new_path.write_text(json.dumps(state))
        with suppress(PermissionError):
            # Windows refuses to replace the file while the service reads it. The next update follows.
            new_path.replace(progress_path)

    kind, uploads = sys.argv[1], Path(sys.argv[2])
    native_cancel = None
    try:
        line = sys.stdin.buffer.readline()
        if not line.endswith(b"\n"):
            raise ValueError("Incomplete Workshop worker input")
        job = json.loads(line)
        if kind in NATIVE_TOOL_TASKS:
            native_cancel = NativeToolCancellation(progress_path.with_name(NATIVE_TOOL_PID))
            # Close the input pipe only after the buffered job read is finished.
            progress_path.with_name(NATIVE_CONTROL_READY).touch()
        threading.Thread(target=watch_backend_parent, args=(native_cancel,),
                         name="workshop-parent", daemon=True).start()
        if kind==workshop_models.TASK:
            output = workshop_models.download(uploads.parent,job["id"],job["parameters"]["model"],progress)
        else:
            output = workshop_tasks.run(kind,job["parameters"],uploads,job["settings"],progress,
                                     upload_name=job.get("upload_name"),workspace=progress_path.parent,
                                     open_native_tool=native_cancel.open if native_cancel is not None else None)
        result = {"result":output}
    except Exception as error:
        result = {"error":str(error)[:500] or "Workshop backend failed"}
    print(json.dumps(result,ensure_ascii=True))
