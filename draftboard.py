"""Authorization and remote formula jobs for the Draftboard desktop protocol."""
import html
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import threading
import time
import uuid
from contextlib import ExitStack, closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, parse_qsl, quote, urlencode, urlsplit, urlunsplit

import auth
import console_permissions
import audit_log
import draftboard_upload
import draftboard_output
import draftboard_extras
import job_lifecycle
import library_inputs
import native_files
import oidc_login
import public_files
import queue_controls
import server_formulas

MEDIA = {"1": "Video", "2": "Audio", "3": "Image", "video": "Video", "audio": "Audio", "image": "Image"}
STATE = {"Queued": 0, "Complete": 1, "Running": 2, "Stopping": 2, "Failed": 4, "Cancelled": 4}
GROUPS = {"queue": 0, "completed": 1, "processing": 2, "failed": 4}
NO_STORE = {"Cache-Control": "no-store"}
MISSING_SOURCE = "Library file does not exist"

WIRE_EVENTS_TABLE = "draftboard_state_events"
CLIENT_STORAGE_TABLE = "draftboard_client_storage"
STORAGE_SCHEMAS = (
    (CLIENT_STORAGE_TABLE, """CREATE TABLE draftboard_client_storage(client TEXT PRIMARY KEY, created REAL NOT NULL)"""),
    (WIRE_EVENTS_TABLE, """CREATE TABLE draftboard_state_events(
        seq INTEGER PRIMARY KEY AUTOINCREMENT, client TEXT NOT NULL, job TEXT NOT NULL,
        upload TEXT, name TEXT, status TEXT NOT NULL, published TEXT, result TEXT, original_bytes INTEGER,
        output_bytes INTEGER, published_bytes INTEGER, started_with_input INTEGER,
        stamp TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"""),
)
WIRE_INDEX_NAME = "draftboard_state_client_seq"
WIRE_INDEX = "CREATE INDEX draftboard_state_client_seq ON draftboard_state_events(client,seq)"
WIRE_COLUMNS = """f.upload,{job}.name,{job}.status,p.name,{job}.result,r.input_bytes,r.output_bytes,p.bytes,
                  CASE WHEN r.started IS NOT NULL AND e.job IS NULL THEN 1 ELSE 0 END"""
WIRE_JOINS = """LEFT JOIN draftboard_publications p ON p.job=f.job
    LEFT JOIN report_jobs r ON r.job=f.job
    LEFT JOIN draftboard_expired_storage e ON e.job=f.job"""
WIRE_TRIGGERS = {
    "draftboard_job_changed": ("jobs", f"""CREATE TRIGGER draftboard_job_changed AFTER UPDATE OF status ON jobs
    WHEN NEW.status!=OLD.status AND NEW.status IN ('Running','Complete','Failed','Cancelled')
    BEGIN
        INSERT INTO draftboard_state_events(client,job,upload,name,status,published,result,original_bytes,output_bytes,
                                      published_bytes,started_with_input)
        SELECT f.client,f.job,{WIRE_COLUMNS.format(job='NEW')}
        FROM draftboard_jobs f {WIRE_JOINS} WHERE f.job=NEW.id;
    END"""),
    "draftboard_job_removed": ("draftboard_jobs", """CREATE TRIGGER draftboard_job_removed AFTER DELETE ON draftboard_jobs
    BEGIN
        INSERT INTO draftboard_state_events(client,job,status) VALUES(OLD.client,OLD.job,'Removed');
    END"""),
}


def setup(con):
    con.execute("""CREATE TABLE IF NOT EXISTS draftboard_settings(
        id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL)""")
    con.execute("INSERT OR IGNORE INTO draftboard_settings VALUES(1,0)")
    con.execute("""CREATE TABLE IF NOT EXISTS draftboard_connections(
        uid TEXT PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE, address TEXT NOT NULL, expires REAL NOT NULL)""")
    for _, schema in STORAGE_SCHEMAS:
        con.execute(schema.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))
    con.execute(WIRE_INDEX.replace("CREATE INDEX ", "CREATE INDEX IF NOT EXISTS ", 1))
    for _, trigger in WIRE_TRIGGERS.values():
        con.execute(trigger.replace("CREATE TRIGGER ", "CREATE TRIGGER IF NOT EXISTS ", 1))


def backfill_storage(con):
    # The old flat layout had no client directory. Use original detection, which survives a retry.
    owners = con.execute("""SELECT f.client,MIN(d.detected) FROM draftboard_jobs f
        LEFT JOIN draftboard_client_storage c ON c.client=f.client
        LEFT JOIN draftboard_expired_storage e ON e.job=f.job
        LEFT JOIN report_file_detection d ON d.job=f.job
        WHERE c.client IS NULL AND e.job IS NULL GROUP BY f.client""").fetchall()
    for client, detected in owners:
        try:
            first = datetime.fromisoformat(detected)
        except (TypeError, ValueError):
            stamp = time.time()
        else:
            stamp = (first if first.tzinfo else first.replace(tzinfo=timezone.utc)).timestamp()
        con.execute("INSERT INTO draftboard_client_storage(client,created) VALUES(?,?)", (client, stamp))


def enabled(con):
    return bool(con.execute("SELECT enabled FROM draftboard_settings WHERE id=1").fetchone()[0])


def settings(con):
    rows = con.execute("SELECT uid,address,expires FROM draftboard_connections WHERE expires>? ORDER BY uid", (time.time(),))
    return {"enabled": enabled(con), "connections": [
        {"uid": uid, "token": "", "ipAddress": ip,
         "expiryDateUtc": datetime.fromtimestamp(expiry, timezone.utc).isoformat().replace("+00:00", "Z")}
        for uid, ip, expiry in rows]}


def configure(con, body, actor, ip, *, data):
    with con:
        con.execute("BEGIN IMMEDIATE")
        if "enabled" in body:
            value = body["enabled"]
            if type(value) is not bool:
                raise ValueError("Choose whether to enable Draftboard.")
            if value != enabled(con):
                con.execute("UPDATE draftboard_settings SET enabled=? WHERE id=1", (value,))
                if not value:
                    con.execute("DELETE FROM draftboard_connections")
                audit_log.observed(con, "Draftboard", "settings", "Updated", "Enabled", *actor, ip)
        elif "saveOutputFolder" in body:
            draftboard_output.save(con,body["saveOutputFolder"],data,actor,ip)
        elif "removeOutputFolder" in body:
            draftboard_output.remove(con,body["removeOutputFolder"],actor,ip)
        elif isinstance(uid := body.get("revoke"), str):
            if con.execute("DELETE FROM draftboard_connections WHERE uid=?", (uid.casefold(),)).rowcount:
                audit_log.observed(con, "Draftboard connection", uid, "Removed", "Authorization", *actor, ip)
        else:
            raise ValueError("Unknown Draftboard settings action.")
    return admin_settings(con)


def admin_settings(con):
    return {**settings(con), "outputFolders": draftboard_output.folders(con,admin=True)}


def redirect_target(query):
    client = query.get("client_id", [""])[0]
    callback = query.get("redirect_uri", [""])[0]
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", client):
        raise ValueError("Invalid Client ID.")
    if not callback or any(ord(char) < 32 for char in callback) or chr(92) in callback:
        raise ValueError("Invalid Redirect URI.")
    split = urlsplit(callback)
    if (split.scheme != "http" or split.hostname not in ("localhost", "127.0.0.1", "::1")
            or split.username is not None or split.password is not None or not split.port or split.fragment):
        raise ValueError("Invalid Redirect URI.")
    return client.casefold(), split


def continuation_path(query):
    redirect_target(query)
    return "/draftboard/authorize?" + urlencode({name: query[name][0] for name in ("redirect_uri", "client_id")})


def authorize(handler, con, query):
    client, callback = redirect_target(query)
    if not enabled(con):
        return handler.reply(b"Draftboard is disabled.", "text/plain; charset=utf-8", code=403, headers=NO_STORE)
    actor = auth.principal(con, handler)
    if not actor:
        path = continuation_path(query)
        target = html.escape(path, quote=True)
        page = oidc_login.login_page(con, auth.LOGIN)
        page = page.replace(b'action="/login"', f'action="{target}"'.encode(), 1)
        oidc_path = "/oidc/login?" + urlencode({"continue": path})
        page = page.replace(b'href="/oidc/login"', f'href="{oidc_path}"'.encode(), 1)
        return handler.reply(page, "text/html; charset=utf-8", headers=NO_STORE)
    if actor[1] == "viewer" or console_permissions.mask(actor[1]) is not None:
        return handler.send_error(403, "Draftboard processing requires an operator account")
    now = datetime.now(timezone.utc)
    try:
        expires = now.replace(year=now.year + 1)
    except ValueError:
        expires = now.replace(year=now.year + 1, day=28)
    token = secrets.token_urlsafe(48)
    ip = handler.client_address[0]
    with con:
        con.execute("BEGIN IMMEDIATE")
        if not enabled(con):
            return handler.send_error(403)
        con.execute("""INSERT INTO draftboard_connections VALUES(?,?,?,?)
            ON CONFLICT(uid) DO UPDATE SET token_hash=excluded.token_hash,address=excluded.address,expires=excluded.expires""",
            (client, auth.digest(token), ip, expires.timestamp()))
        audit_log.observed(con, "Draftboard connection", client, "Authorized", "Authorization", *actor, ip)
    pairs = [(key, val) for key, val in parse_qsl(callback.query, keep_blank_values=True) if key != "token"]
    location = urlunsplit(callback._replace(query=urlencode([*pairs, ("token", token)])))
    handler.send_response(302)
    handler.send_header("Location", location)
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Referrer-Policy", "no-referrer")
    handler.send_header("Content-Length", "0")
    handler.end_headers()


def principal(con, handler):
    scheme, _, token = handler.headers.get("Authorization", "").partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token or len(token) > 4096 or not enabled(con):
        return None
    digest = auth.digest(token)
    row = con.execute("SELECT uid FROM draftboard_connections WHERE token_hash=? AND address=? AND expires>?",
                      (digest, handler.client_address[0], time.time())).fetchone()
    return row[0] if row else None


def rows(con, client, mediatype=None, *, job=None):
    query = """SELECT j.id,j.name,COALESCE(p.name,CASE WHEN j.status='Complete' THEN j.result ELSE '' END),
           j.status,f.upload,f.folder,p.job IS NOT NULL
        FROM draftboard_jobs f JOIN jobs j ON j.id=f.job LEFT JOIN draftboard_publications p ON p.job=f.job
        WHERE f.client=?"""
    parameters = (client,)
    if mediatype is not None:
        query += " AND f.media=?"
        parameters += (mediatype,)
    if job is not None:
        query += " AND j.id=?"
        parameters += (job,)
    return con.execute(query + " ORDER BY j.rowid", parameters).fetchall()


def wire_model(data, client, job, upload, name, state, published, result, before, after, published_size,
               started_with_input):
    if before is None:
        try:
            before = (data / job / "input").stat().st_size
        except FileNotFoundError:
            before = 0
    output = published or (result if state == "Complete" else None)
    if published_size is not None:
        after = published_size
    elif state == "Failed" and started_with_input and not output:
        output, after = name, before
    return {"Uid": str(uuid.UUID(job)), "RemotePath": f"Draftboard/{client}/{upload}/input/{name}",
            "LocalPath": None, "OutputFileName": output or None,
            "OriginalSize": before or 0, "FinalSize": after or 0, "Status": STATE[state],
            "MediaType": None, "MimeType": None}


def wire_rows(con, data, client, media):
    query = f"""SELECT f.job,{WIRE_COLUMNS.format(job='j')} FROM draftboard_jobs f JOIN jobs j ON j.id=f.job
        {WIRE_JOINS} WHERE f.client=? AND f.media=? ORDER BY j.rowid"""
    return [wire_model(data, client, *row) for row in con.execute(query, (client, media))]


def source_consumed(con, key):
    return con.execute("SELECT 1 FROM draftboard_publications WHERE job=?", (key,)).fetchone() is not None


def storage_expired(con, key):
    return con.execute("SELECT 1 FROM draftboard_expired_storage WHERE job=?", (key,)).fetchone() is not None


def input_unavailable(con, key):
    return con.execute("""SELECT 1 FROM draftboard_publications WHERE job=?
        UNION ALL SELECT 1 FROM draftboard_expired_storage WHERE job=? LIMIT 1""", (key, key)).fetchone() is not None


def upload_plan(definition):
    formula = definition.get("formulaDocument") if isinstance(definition, dict) else None
    return isinstance(formula, dict) and bool(formula.get("DraftboardUpload"))


def mark_result(con, key, definition, workspace, name, folder):
    if not upload_plan(definition):
        return False
    if not con.execute("SELECT 1 FROM draftboard_jobs WHERE job=?", (key,)).fetchone() or input_unavailable(con, key):
        return False
    if folder and not all(native_files.leaf(part) and ":" not in part for part in native_files.relative_parts(folder)):
        raise ValueError("Invalid Draftboard output folder")
    with library_inputs.parent_directory(workspace.parent.resolve(), (key,)) as parent:
        with library_inputs.open_file(parent, "output") as output:
            size = os.fstat(output.fileno()).st_size
        try:
            with library_inputs.open_file(parent, "input") as source:
                pending = native_files.signature(os.fstat(source.fileno()))
        except FileNotFoundError:
            pending = None
    con.execute("INSERT INTO draftboard_publications(job,name,bytes,pending_input) VALUES(?,?,?,?)", (key, name, size, pending))
    con.execute("UPDATE draftboard_jobs SET folder=? WHERE job=?", (folder, key))
    return True


def reap_sources(con, data, job=None):
    if job is None:
        keys = [key for key, in con.execute("SELECT job FROM draftboard_publications WHERE pending_input IS NOT NULL")]
    else:
        keys = [job]
    for key in keys:
        try:
            with con:
                con.execute("BEGIN IMMEDIATE")
                receipt = con.execute("""SELECT p.pending_input FROM draftboard_publications p JOIN draftboard_jobs f ON f.job=p.job
                     WHERE p.job=? AND p.pending_input IS NOT NULL""", (key,)).fetchone()
                if receipt is None:
                    continue
                try:
                    with library_inputs.parent_directory(data.resolve(), (uuid.UUID(key).hex,)) as directory:
                        if isinstance(directory, Path):
                            from windows_files import remove_open_file

                            with library_inputs.open_file(directory, "input", receipt[0], delete=True) as source:
                                remove_open_file(source.fileno())
                        else:
                            native_files.remove_verified(directory, "input", receipt[0])
                except FileNotFoundError:
                    pass
                con.execute("UPDATE draftboard_publications SET pending_input=NULL WHERE job=?", (key,))
        except (OSError, ValueError, sqlite3.Error) as error:
            logging.warning("Could not remove the consumed Draftboard upload for %s: %s", key, error)


def queue(handler, con, data, client, media, upload, wake):
    with TemporaryDirectory(prefix=".draftboard-upload-", dir=data) as folder:
        staged = Path(folder)
        with (staged / "input").open("wb") as stream:
            name, formula, output = draftboard_upload.read(handler, stream)
            size = stream.tell()
        plan, steps = server_formulas.draftboard_snapshot(media, formula)
        dest = None
        try:
            with con:
                con.execute("BEGIN IMMEDIATE")
                if principal(con, handler) != client:
                    return handler.send_error(401)
                existing = con.execute("SELECT job FROM draftboard_jobs WHERE client=? AND upload=?",
                                       (client, upload)).fetchone()
                if existing:
                    key = existing[0]
                else:
                    selection = draftboard_output.choose(con,output) if output is not None else None
                    if selection:
                        steps = draftboard_output.planned(steps)
                    key = uuid.UUID(upload).hex
                    name = upload_name(name, key)
                    output_path = data / key
                    if (os.path.lexists(output_path) or
                            con.execute("SELECT 1 FROM jobs WHERE id=?", (key,)).fetchone()):
                        return handler.send_error(409, "A file with this ID is already queued.")
                    os.rename(staged, output_path)
                    dest = output_path
                    con.execute("INSERT INTO jobs VALUES(?,?,?,?,?,?,?)", (key, name, plan, steps, "Queued", "", ""))
                    con.execute("UPDATE report_jobs SET input_bytes=? WHERE job=?", (size, key))
                    if selection:
                        draftboard_output.assign(con,key,selection)
                    con.execute("INSERT INTO draftboard_jobs(job,client,upload,media) VALUES(?,?,?,?)",
                                (key, client, upload, media))
                    con.execute("INSERT OR IGNORE INTO draftboard_client_storage(client,created) VALUES(?,?)",
                                (client, time.time()))
                    audit_log.observed(con, "Draftboard job", key, "Queued", "Formula upload", client, "Draftboard",
                                       handler.client_address[0])
        except BaseException:
            if dest:
                shutil.rmtree(dest)
            raise
    wake.set()
    return handler.reply([str(uuid.UUID(key))])


def upload_name(name, key):
    name = re.sub(r"[^a-zA-Z0-9._-]", "", name).strip(".") or f"file_{key}"
    if len(name) > 200:
        stem, extension = os.path.splitext(name)
        if len(extension) < 200:
            return stem[:200 - len(extension)] + extension
        return name[:200]
    return name


def read_error(handler, code):
    if code == 401:
        return handler.reply(b"", None, code=401, headers=NO_STORE)
    return handler.reply(b"File not found.", "text/plain; charset=utf-8", code=404, headers=NO_STORE)


def unowned_job(handler, con, key):
    exists = con.execute("SELECT 1 FROM jobs WHERE id=?", (key,)).fetchone()
    return read_error(handler, 401 if exists else 404)


def record_runner_failure(con, key, message):
    if message and con.execute("SELECT 1 FROM draftboard_jobs WHERE job=?", (key,)).fetchone():
        con.execute("INSERT INTO events(job,message,source) VALUES(?,?,'runner')", (key, message))


def send_log(handler, con, client, key):
    with con:
        con.execute("BEGIN IMMEDIATE")
        if principal(con, handler) != client:
            return read_error(handler, 401)
        if not rows(con, client, job=key):
            return unowned_job(handler, con, key)
        content = public_files.log_text(con, key, "runner", 0, final_newline=True)
    return handler.reply(content.encode(), "text/plain", headers=NO_STORE)


def send_file(handler, con, data, client, key):
    with ExitStack() as files:
        # Pin the owned file before a concurrent retirement and upload can reuse its ID.
        with con:
            con.execute("BEGIN IMMEDIATE")
            if principal(con, handler) != client:
                return read_error(handler, 401)
            owned = rows(con, client, job=key)
            if not owned:
                return unowned_job(handler, con, key)
            if storage_expired(con, key):
                return read_error(handler, 404)
            _, name, output, _, _, folder, consumed = owned[0]
            try:
                parent = files.enter_context(library_inputs.parent_directory(data.resolve(), (key,)))
                stream = None
                if output:
                    try:
                        stream = files.enter_context(library_inputs.open_file(parent, "output"))
                    except (OSError, ValueError):
                        pass
                if stream is None:
                    if consumed:
                        return read_error(handler, 404)
                    stream = files.enter_context(library_inputs.open_file(parent, "input"))
                    parts = [upload_name(draftboard_upload.filename_text(name), key)]
                else:
                    parts = [*(folder.split("/") if folder else ()), output]
            except (OSError, ValueError):
                return read_error(handler, 404)
        filename = "__SEP__".join(value.replace("__SEP__", "_SEP_").replace(chr(92), "_").replace(":", "_")
                                  for value in parts)
        size = os.fstat(stream.fileno()).st_size
        start, end = 0, size - 1
        selected = re.fullmatch(r"bytes=(\d*)-(\d*)", handler.headers.get("Range", ""))
        if selected:
            left, right = selected.groups()
            if left:
                start = int(left)
                if right:
                    end = min(end, int(right))
            elif right:
                start = max(0, size - int(right))
            else:
                start = size
            if start > end:
                return handler.reply(b"", code=416, headers={"Content-Range": f"bytes */{size}"})
        handler.send_response(206 if selected else 200)
        handler.send_header("Content-Type", "application/octet-stream")
        handler.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(filename, safe=""))
        handler.send_header("Accept-Ranges", "bytes")
        handler.send_header("x-file-size", str(size))
        handler.send_header("Cache-Control", "no-store")
        if selected:
            handler.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        length = end - start + 1
        handler.send_header("Content-Length", str(length))
        handler.end_headers()
        stream.seek(start)
        while length:
            block = stream.read(min(length, 1024 * 1024))
            if not block:
                break
            handler.wfile.write(block)
            length -= len(block)


def mutate(handler, con, db_data, client, media, action, selected, wake):
    with con:
        con.execute("BEGIN IMMEDIATE")
        if principal(con, handler) != client:
            return handler.send_error(401)
        for row in rows(con, client, media):
            key, _, _, status, upload, *_ = row
            if not selected(row, key, upload):
                continue
            if action == "abort":
                if status in ("Running", "Queued"):
                    queue_controls.apply(con, key, "cancel")
            elif status not in ("Running", "Stopping"):
                job_lifecycle.retire(con, key, lambda *_: None)
    job_lifecycle.reap(con, db_data)
    wake.set()
    return handler.reply(b"")


def reap_expired(con, data, job=None):
    keys = [job] if job is not None else [key for key, in con.execute(
        "SELECT job FROM draftboard_expired_storage WHERE pending=1")]
    for key in keys:
        try:
            with con:
                con.execute("BEGIN IMMEDIATE")
                pending = con.execute("""SELECT 1 FROM draftboard_expired_storage e
                    JOIN draftboard_jobs f ON f.job=e.job WHERE e.job=? AND e.pending=1""", (key,)).fetchone()
                if pending is None:
                    continue
                native_files.delete_working_file(data.resolve() / uuid.UUID(key).hex)
                con.execute("UPDATE draftboard_expired_storage SET pending=0 WHERE job=?", (key,))
        except (OSError, ValueError, sqlite3.Error) as error:
            logging.warning("Could not remove expired Draftboard storage for %s: %s", key, error)


def prune(con, data, *, now=None):
    when = datetime.now() if now is None else now
    cutoff = (when - timedelta(days=3)).timestamp()
    with con:
        con.execute("BEGIN IMMEDIATE")
        con.execute("""INSERT OR IGNORE INTO draftboard_expired_storage(job,pending)
            SELECT f.job,1 FROM draftboard_jobs f JOIN draftboard_client_storage c ON c.client=f.client
            WHERE c.created<=? AND NOT EXISTS (SELECT 1 FROM draftboard_expired_storage e WHERE e.job=f.job)""", (cutoff,))
        con.execute("DELETE FROM draftboard_client_storage WHERE created<=?", (cutoff,))
        cutoff_events = when.astimezone(timezone.utc) - timedelta(days=1)
        con.execute("DELETE FROM draftboard_state_events WHERE stamp<?", (cutoff_events.strftime("%Y-%m-%d %H:%M:%S"),))
    reap_expired(con, data)
    reap_sources(con, data)


def next_prune(now):
    scheduled = now.replace(hour=5, minute=0, second=0, microsecond=0)
    return scheduled if scheduled > now else scheduled + timedelta(days=1)


def start(database, data):
    def work():
        while True:
            try:
                with closing(database()) as con:
                    prune(con, data)
            except Exception as error:
                logging.getLogger(__name__).warning("Could not prune Draftboard files: %s", error)
            now = datetime.now()
            time.sleep(max(0, next_prune(now).timestamp() - now.timestamp()))

    threading.Thread(target=work, name="draftboard-retention", daemon=True).start()


def events(handler, database, data, client):
    with closing(database()) as con:
        if principal(con, handler) != client:
            return handler.send_error(401)
        after, = con.execute("SELECT COALESCE(MAX(seq),0) FROM draftboard_state_events").fetchone()
    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream")
    handler.send_header("Cache-Control", "no-cache, no-store")
    handler.send_header("X-Accel-Buffering", "no")
    handler.end_headers()

    def event(name):
        handler.wfile.write(("data:" + name + "\n\n").encode())
        handler.wfile.flush()

    try:
        import maintenance

        event("version:" + maintenance.VERSION)
        event(f"time:{621355968000000000 + time.time_ns() // 100}")
        heartbeat = time.monotonic() + 15
        while True:
            with closing(database()) as con:
                if principal(con, handler) != client:
                    return
                pending = con.execute("""SELECT seq,job,upload,name,status,published,result,original_bytes,output_bytes,
                    published_bytes,started_with_input FROM draftboard_state_events WHERE client=? AND seq>?
                    ORDER BY seq LIMIT 128""", (client, after)).fetchall()
            for after, *row in pending:
                if row[3] == "Removed":
                    event("QueueRefresh")
                else:
                    item = wire_model(data, client, *row)
                    event("FileUpdated:" + json.dumps(item, separators=(",", ":")))
            if time.monotonic() >= heartbeat:
                handler.wfile.write(b": heartbeat\n\n")
                handler.wfile.flush()
                heartbeat = time.monotonic() + 15
            if len(pending) < 128:
                time.sleep(1)
    except (ConnectionError, TimeoutError):
        return


def serve(handler, con, database, data, wake):
    path, _, raw_query = handler.path.partition("?")
    route = path.removeprefix("/draftboard/").strip("/").split("/")
    method = handler.command
    query = parse_qs(raw_query)
    try:
        if route == ["authorize"]:
            redirect_target(query)
            if method == "GET":
                return authorize(handler, con, query)
            if method == "POST" and enabled(con):
                return auth.login_with_audit(handler, con, location=continuation_path(query))
        action = route[0].lower()
        owned_read = method == "GET" and action in ("download", "log") and len(route) == 2
        client = principal(con, handler)
        if not client:
            if owned_read:
                return read_error(handler, 401)
            return handler.send_error(401)
        if route == ["output-folders"] and method == "GET":
            return handler.reply(draftboard_output.folders(con),headers=NO_STORE)
        if action == "sse" and len(route) == 1 and method == "GET":
            return events(handler, database, data, client)
        if action in ("queue", "completed", "failed", "status") and len(route) in (2,3):
            media = MEDIA.get(route[1].lower())
            if not media:
                raise ValueError("Invalid media type.")
            if method == "GET" and len(route) == 2:
                result = {group: [] for group in GROUPS}
                for item in wire_rows(con, data, client, media):
                    group = next(name for name, code in GROUPS.items() if code == item["Status"])
                    result[group].append({name: value for name, value in item.items() if value is not None})
                for group in ("completed","failed","processing"):
                    result[group].reverse()
                return handler.reply(result if action == "status" else result[action], headers=NO_STORE)
            if len(route) == 3 and action == "queue":
                if method == "DELETE" and route[2].lower() == "clear":
                    status = GROUPS.get(query.get("list", [""])[0].strip().lower(), 1)
                    return mutate(handler, con, data, client, media, "clear",
                                  lambda row, *_: STATE[row[3]] == status, wake)
                upload = str(uuid.UUID(route[2]))
                if method == "POST":
                    return queue(handler, con, data, client, media, upload, wake)
                if method == "DELETE":
                    return mutate(handler, con, data, client, media, "remove",
                                  lambda row, key, id: row[3] == "Queued" and upload in (str(uuid.UUID(key)), id), wake)
        if method == "GET" and action in ("extras", "extra") and len(route) == 2:
            uid = uuid.UUID(route[1]).hex
            row = next((item for item in rows(con, client) if item[0] == uid and item[3] == "Complete"), None)
            if row is None or storage_expired(con, uid):
                return handler.send_error(404, "File not found.")
            return draftboard_extras.respond(handler, data / uid, raw_query if action == "extra" else None)
        if action in ("download","log","delete","abort") and len(route)==2:
            uid = uuid.UUID(route[1])
            if method == "POST" and action == "abort" or method == "DELETE" and action == "delete":
                return mutate(handler, con, data, client, None, action,
                              lambda row, key, upload: uid in (uuid.UUID(key), uuid.UUID(upload)), wake)
            if owned_read:
                if action == "download":
                    return send_file(handler, con, data, client, uid.hex)
                return send_log(handler, con, client, uid.hex)
    except (ValueError, TypeError, AttributeError) as error:
        return handler.reply(str(error).encode(), "text/plain; charset=utf-8", code=400, headers=NO_STORE)
    except ConnectionError:
        return
    return handler.send_error(404)
