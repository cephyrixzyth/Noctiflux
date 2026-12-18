"""Signed HTTP endpoints and administrative API configuration."""
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import time
import uuid
from contextlib import nullcontext
from datetime import datetime, timezone
from threading import Lock
from urllib.parse import unquote

import reporting


FIELDS = {"variable": ("value",), "tag": ("description", "icon")}
OBJECTS_SCHEMA = """CREATE TABLE public_objects(
    kind TEXT NOT NULL, uid TEXT NOT NULL, name_key TEXT NOT NULL, document TEXT NOT NULL,
    PRIMARY KEY(kind,uid))"""
OBJECT_NAME_INDEX = "public_object_names"
OBJECT_NAME_SCHEMA = f"CREATE INDEX {OBJECT_NAME_INDEX} ON public_objects(kind,name_key)"
CLOCK_SKEW = 300
MAX_BODY = 1024 * 1024
_transport_probe = None
_transport_probe_lock = Lock()


def setup(con):
    already_open = con.in_transaction
    con.execute("CREATE TABLE IF NOT EXISTS public_nonces(nonce TEXT PRIMARY KEY, expires INTEGER NOT NULL)")
    con.execute("CREATE INDEX IF NOT EXISTS public_nonce_expiry ON public_nonces(expires)")
    con.execute("""CREATE TABLE IF NOT EXISTS public_workflow_namespace(
        id INTEGER PRIMARY KEY CHECK(id=1), uid TEXT NOT NULL)""")
    con.execute("INSERT OR IGNORE INTO public_workflow_namespace VALUES(1,?)", (str(uuid.uuid4()),))
    con.execute("""CREATE TABLE IF NOT EXISTS public_api_settings(
        id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL, token TEXT NOT NULL)""")
    if not already_open:
        con.commit()


def setup_objects(con):
    with nullcontext() if con.in_transaction else con:
        if not con.in_transaction:
            con.execute("BEGIN IMMEDIATE")
        con.execute(OBJECTS_SCHEMA.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))
        legacy = con.execute("""SELECT name FROM pragma_index_list('public_objects') WHERE origin='u'""").fetchall()
        if any([column for column, in con.execute("SELECT name FROM pragma_index_info(?) ORDER BY seqno", (index,))]
               == ["kind", "name_key"] for index, in legacy):
            # Keep rowids so a previously saved object remains first by name.
            extra = [ddl for ddl, in con.execute("""SELECT sql FROM sqlite_schema
                WHERE tbl_name='public_objects' AND type IN ('index','trigger') AND sql IS NOT NULL ORDER BY rowid""")]
            con.execute(OBJECTS_SCHEMA.replace("public_objects", "public_objects_upgrade", 1))
            con.execute("""INSERT INTO public_objects_upgrade(rowid,kind,uid,name_key,document)
                SELECT rowid,kind,uid,name_key,document FROM public_objects""")
            con.execute("DROP TABLE public_objects")
            con.execute("ALTER TABLE public_objects_upgrade RENAME TO public_objects")
            for ddl in extra:
                con.execute(ddl)
        con.execute(OBJECT_NAME_SCHEMA.replace("CREATE INDEX ", "CREATE INDEX IF NOT EXISTS ", 1))


def workflow_variables(con):
    chosen = {}
    for name, document in con.execute("""SELECT name_key,document FROM public_objects
             WHERE kind='variable' ORDER BY name_key,rowid"""):
        if name not in chosen:
            chosen[name] = json.loads(document)
    return {item["name"]: item["value"] for item in chosen.values()}


def watched_transport_probe(con, *, reset=False):
    """Read the named FFprobe tool and retain the process setting after removal."""
    global _transport_probe
    with _transport_probe_lock:
        rows = con.execute("""SELECT document FROM public_objects
            WHERE kind='variable' AND name_key='ffprobe' ORDER BY rowid""")
        for document, in rows:
            item = json.loads(document)
            if item["name"].lower() == "ffprobe":
                value = item["value"]
                _transport_probe = value if isinstance(value, str) and value.strip() else None
                break
        else:
            if reset:
                _transport_probe = None
        return _transport_probe


class DuplicateGlobalVariable(ValueError):
    def __init__(self, name):
        super().__init__(f"An item with the same key has already been added. Key: {name}")


def unique_global_variables(con):
    """Build the case-sensitive dictionary used by script tasks and agents."""
    variables = {}
    for record in objects(con, "variable"):
        name = record["name"]
        if name in variables:
            raise DuplicateGlobalVariable(name)
        variables[name] = record["value"]
    return variables


def configuration(con):
    row = con.execute("SELECT enabled,token FROM public_api_settings WHERE id=1").fetchone()
    if row:
        return bool(row[0]), row[1], False
    token = os.environ.get("HELLFILES_API_TOKEN", "")
    return bool(token), token, True


def admin_settings(con):
    enabled, token, environment = configuration(con)
    return {"enabled": enabled, "hasToken": bool(token), "environment": environment}


def configure(con, data):
    with con:
        con.execute("BEGIN IMMEDIATE")
        if data.get("reset") is True:
            con.execute("DELETE FROM public_api_settings WHERE id=1")
            return admin_settings(con)
        enabled, token, _ = configuration(con)
        next_enabled = data.get("enabled", enabled)
        next_token = data.get("token", "")
        rotate = data.get("rotate", False)
        if type(next_enabled) is not bool or type(rotate) is not bool:
            raise ValueError("Choose whether to enable the API and rotate its token")
        if not isinstance(next_token, str) or len(next_token) > 512 or any(ord(c) < 33 or ord(c) > 126 for c in next_token):
            raise ValueError("Enter a token of up to 512 printable ASCII characters without spaces")
        generated = rotate or (next_enabled and not (next_token or token))
        token = secrets.token_hex(32) if generated else next_token or token
        con.execute("""INSERT INTO public_api_settings VALUES(1,?,?)
            ON CONFLICT(id) DO UPDATE SET enabled=excluded.enabled,token=excluded.token""", (next_enabled, token))
        result = admin_settings(con)
        if generated:
            result["token"] = token
        return result


def status(con, data=None):
    from agents import integrated_overview_order, local_uid, overview_registry_order
    from failure_flows import ACTIVE_DEFAULT_HANDLER, published_step_name
    from public_files import MANUAL_PATH_SOURCE, signed_status_counts

    now = time.time()
    integrated = local_uid()
    with nullcontext() if con.in_transaction else con:
        if not con.in_transaction:
            con.execute("BEGIN")
        counts = signed_status_counts(con)
        queued = next((row["Count"] for row in counts if row["Status"] == 0), 0)
        processed = next((row["Count"] for row in counts if row["Status"] == 1), 0)
        running = con.execute(f"""
            SELECT COALESCE(s.path,j.name),
                   CASE WHEN {MANUAL_PATH_SOURCE} THEN '' ELSE COALESCE(s.relative,d.relative,j.name) END,
                   COALESCE(r.name,'Manually Added'),
                   CASE WHEN j.status='Failed' THEN
                        ({ACTIVE_DEFAULT_HANDLER} ORDER BY pending.id DESC LIMIT 1)
                        ELSE COALESCE(NULLIF(j.stage,''),'Startup') END,
                   COALESCE(?-unixepoch(p.started),0), j.id, j.status,
                   COALESCE(worker.uid,assignment.agent,?),p.started
            FROM jobs j
            LEFT JOIN job_sources s ON s.job=j.id
            LEFT JOIN library_queue q ON q.job_id=j.id
            LEFT JOIN report_library r ON r.job=j.id
            LEFT JOIN drop_submissions d ON d.job=j.id
            LEFT JOIN report_jobs p ON p.job=j.id
            LEFT JOIN leases current_lease ON current_lease.job=j.id
            LEFT JOIN nodes worker ON worker.name=current_lease.node
            LEFT JOIN assigned_failure_runs assignment ON assignment.job=j.id
            WHERE j.status='Running' OR (j.status='Failed' AND EXISTS ({ACTIVE_DEFAULT_HANDLER}))
            ORDER BY p.started,j.id
        """, (int(now), integrated)).fetchall()
        registered = {uid for uid, in con.execute("""
            SELECT uid FROM nodes WHERE uid NOT IN (SELECT uid FROM retired_agents)
        """)} if data is not None else set()
        if data is not None:
            retired = con.execute("SELECT job FROM retired_job_snapshots").fetchall()
            retained = reporting.manual_runs(data.resolve(), retired)
            for job, (name, relative, started, epoch, step) in retained.items():
                running.append((name, relative, "Manually Added", step, int(now) - epoch,
                                job, "Running", integrated, started))
            if retained:
                running.sort(key=lambda row: (str(row[8] or ""), row[5]))
    original = {}
    grouped = {agent: [] for agent in (integrated, *original)}
    native = {}
    for row in running:
        native.setdefault(row[7], {})[row[5]] = row
    for agent, entries in native.items():
        ordered = integrated_overview_order(entries) if agent == integrated else entries
        for uid in ordered:
            name, relative, library, step, _, job, state, _, _ = entries[uid]
            title, percent, _, _ = reporting.step_snapshot(job, state, step)
            grouped.setdefault(agent, []).append(dict(
                name=name, relativePath=relative, library=library,
                step=title or published_step_name(step), stepPercent=percent))
    for agent, entries in original.items():
        grouped[agent].extend(row for _, row in entries)
    files = [row for agent in overview_registry_order(grouped) for row in grouped[agent]]
    elapsed = max((max(int(row[4]), 0) for row in running), default=0)
    for entries in original.values():
        for started, _ in entries:
            if started is not None:
                elapsed = max(elapsed, int(now - started))
    hours, remainder = divmod(elapsed % 86400, 3600)
    minutes, seconds = divmod(remainder, 60)
    duration = (f"{hours}:{minutes:02}:{seconds:02}" if hours else f"{minutes}:{seconds:02}") if files else ""
    return dict(queue=queued, processing=len(files), processed=processed,
                time=duration, processingFiles=files)


def objects(con, kind):
    rows = con.execute("SELECT document FROM public_objects WHERE kind=? ORDER BY name_key,rowid", (kind,))
    return [json.loads(row[0]) for row in rows]


def object_uid(value):
    if not isinstance(value, str):
        raise ValueError("Expected a GUID")
    return uuid.UUID(value)


class ObjectNameInUse(ValueError):
    pass


def save_object(con, kind, fields, *, imported_dates=None):
    name = fields.get("name")
    if not isinstance(name, str) or not name.strip() or any(ord(c) < 32 for c in name):
        raise ValueError("Enter a name")
    uid = object_uid(fields["uid"]) if "uid" in fields else uuid.UUID(int=0)
    uid = str(uid if uid.int else uuid.uuid4())
    name_key = name.casefold()
    values = {field: fields.get(field) for field in FIELDS[kind]}
    if any(value is not None and not isinstance(value, str) for value in values.values()):
        raise ValueError("Object fields must be strings")
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    with nullcontext() if con.in_transaction else con:
        if not con.in_transaction:
            con.execute("BEGIN IMMEDIATE")
        named = con.execute("""SELECT uid FROM public_objects WHERE kind=? AND name_key=?
            ORDER BY rowid LIMIT 1""", (kind, name_key)).fetchone()
        if named is not None and named[0] != uid:
            raise ObjectNameInUse("An object already uses this name")
        row = con.execute("SELECT document FROM public_objects WHERE kind=? AND uid=?", (kind, uid)).fetchone()
        previous = json.loads(row[0]) if row else None
        if (kind == "variable" and previous and previous["name"].lower() == "ffprobe"
                and name.lower() != "ffprobe"):
            watched_transport_probe(con)
        created = previous["dateCreated"] if previous else now
        item = dict(values, uid=uid, name=name, dateCreated=created, dateModified=now)
        if imported_dates is not None:
            item.update(imported_dates)
        con.execute("""INSERT INTO public_objects(kind,uid,name_key,document) VALUES(?,?,?,?)
            ON CONFLICT(kind,uid) DO UPDATE SET name_key=excluded.name_key,document=excluded.document""",
                    (kind, uid, name_key, json.dumps(item)))
    return item


COLLECTIONS = {"variables": "variable", "tags": "tag"}


def published(kind, item):
    """A saved variable or tag as the signed API shows it."""
    return {"id": item["uid"], "name": item["name"], **{field: item.get(field) for field in FIELDS[kind]},
            "created": item["dateCreated"], "modified": item["dateModified"]}


def collection_routes():
    routes = []
    for name in COLLECTIONS:
        path = f"/api/{name}"
        routes.extend([f"GET {path}", f"GET {path}/{{id}}", f"GET {path}/by-name/{{name}}", f"POST {path}",
                       f"PUT {path}/{{id}}", f"DELETE {path}/{{id}}", f"POST {path}/delete"])
    return routes


def _stored(con, kind, identifier):
    row = con.execute("SELECT document FROM public_objects WHERE kind=? AND uid=?",
                      (kind, str(object_uid(identifier)))).fetchone()
    return json.loads(row[0]) if row else None


def serve_collection(handler, con, kind, suffix, body):
    """Signed routes for saved variables and tags: list, read, create, change and delete."""
    method = handler.command
    missing = lambda: handler.reply({"error": f"No {kind} has this id"}, code=404)
    if method == "GET":
        if not suffix:
            return handler.reply([published(kind, item) for item in objects(con, kind)])
        if suffix.startswith("by-name/"):
            name = suffix.removeprefix("by-name/")
            rows = con.execute("""SELECT document FROM public_objects WHERE kind=? AND name_key=?
                ORDER BY rowid""", (kind, name.casefold()))
            item = next((item for item in (json.loads(document) for document, in rows) if item["name"] == name), None)
            return handler.reply(published(kind, item)) if item else handler.reply(
                {"error": f"No {kind} has this name"}, code=404)
        item = _stored(con, kind, suffix)
        return handler.reply(published(kind, item)) if item else missing()
    if method == "DELETE" and suffix:
        if _stored(con, kind, suffix) is None:
            return missing()
        delete_objects(con, kind, [suffix])
        return handler.reply(b"", code=204)
    fields = json.loads(body) if body else {}
    if not isinstance(fields, dict):
        raise ValueError("Expected a JSON object")
    if method == "POST" and suffix == "delete":
        if set(fields) != {"ids"}:
            raise ValueError("Send the ids to delete")
        delete_objects(con, kind, fields["ids"])
        return handler.reply(b"", code=204)
    creating = method == "POST" and not suffix
    if not creating and not (method == "PUT" and suffix and "/" not in suffix):
        return handler.reply({"error": "Unknown endpoint"}, code=404)
    if set(fields) - {"name", *FIELDS[kind]}:
        raise ValueError("Unknown field: " + ", ".join(sorted(set(fields) - {"name", *FIELDS[kind]})))
    if not creating:
        previous = _stored(con, kind, suffix)
        if previous is None:
            return missing()
        fields = {**{key: previous.get(key) for key in ("name", *FIELDS[kind])}, **fields, "uid": previous["uid"]}
    try:
        item = save_object(con, kind, fields)
    except ObjectNameInUse:
        return handler.reply({"error": f"Another {kind} already uses this name"}, code=409)
    return handler.reply(published(kind, item), code=201 if creating else 200)


def delete_objects(con, kind, uids):
    if not isinstance(uids, list):
        raise ValueError("Expected a list of UIDs")
    keys = [str(object_uid(uid)) for uid in uids]
    with nullcontext() if con.in_transaction else con:
        if kind == "variable" and keys:
            if not con.in_transaction:
                con.execute("BEGIN IMMEDIATE")
            watched_transport_probe(con)
        con.executemany("DELETE FROM public_objects WHERE kind=? AND uid=?", ((kind, uid) for uid in keys))
        if kind == "tag":
            from file_properties import delete_catalog_tags

            delete_catalog_tags(con,keys)


HELP_SCRIPT = r'''
const field = id => document.getElementById(id)
const encoder = new TextEncoder()
const hex = bytes => Array.from(new Uint8Array(bytes), byte => byte.toString(16).padStart(2, '0')).join('')
field('request').onsubmit = async event => {
    event.preventDefault()
    const output = field('response')
    output.textContent = 'Sending request…'
    try {
        const target = new URL(field('path').value, location.href)
        if (target.origin !== location.origin || !target.pathname.startsWith('/api/')) {
            throw Error('Enter a path under /api/ on this server.')
        }
        const method = field('method').value
        const body = field('body').value
        if (body) {
            if (method === 'GET') throw Error('Clear the JSON body for GET requests.')
            JSON.parse(body)
        }
        const timestamp = String(Math.floor(Date.now() / 1000))
        const nonce = crypto.randomUUID().replaceAll('-', '')
        const hash = body ? hex(await crypto.subtle.digest('SHA-256', encoder.encode(body))) : ''
        const key = await crypto.subtle.importKey('raw', encoder.encode(field('token').value),
                                                 {name:'HMAC', hash:'SHA-256'}, false, ['sign'])
        const message = [method, decodeURIComponent(target.pathname), timestamp, nonce, hash].join(':')
        const signature = hex(await crypto.subtle.sign('HMAC', key, encoder.encode(message)))
        const headers = {'X-Timestamp':timestamp, 'X-Nonce':nonce, 'X-Signature':signature,
                         'Accept':'application/json'}
        if (body) headers['Content-Type'] = 'application/json'
        const response = await fetch(target, {method, headers, body:body || undefined, redirect:'error'})
        const text = await response.text()
        output.textContent = response.status + (text ? '\n' + text : '')
    } catch (error) {
        output.textContent = error.message
    }
}
'''


def help_page(handler):
    from file_api import ROUTES as FILE_ROUTES
    from worker_api import ROUTES as AGENT_ROUTES
    from resource_api import ROUTES as RESOURCE_ROUTES
    from task_api import ROUTES as TASK_ROUTES
    from script_api import ROUTES as SCRIPT_ROUTES
    from public_statistics import ROUTES as STATISTIC_ROUTES
    from public_metadata import ROUTES as METADATA_ROUTES
    from public_drop_users import ROUTES as DROP_USER_ROUTES
    from public_system import ROUTES as SYSTEM_ROUTES
    from public_docker_mods import ROUTES as DOCKER_MOD_ROUTES
    from public_workflows import BLUEPRINT_ROUTES
    from library_api import ROUTES as LIBRARY_ROUTES
    endpoints = ["GET /api/status", "GET /api/status/update-available", "GET /api/flux", *BLUEPRINT_ROUTES, *LIBRARY_ROUTES, *FILE_ROUTES, *AGENT_ROUTES, *RESOURCE_ROUTES, *TASK_ROUTES, *SCRIPT_ROUTES, *STATISTIC_ROUTES, *METADATA_ROUTES, *DROP_USER_ROUTES, *SYSTEM_ROUTES, *DOCKER_MOD_ROUTES]
    endpoints.extend(collection_routes())
    if "application/json" in handler.headers.get("Accept", ""):
        return handler.reply({"endpoints": endpoints, "authentication": "HMAC-SHA256"})
    rows = "".join(f"<li><code>{endpoint}</code></li>" for endpoint in endpoints)
    return handler.reply(f"""<!doctype html><html lang="en"><meta charset="utf-8">
<title>Hellfiles API</title><style>
body{{font:1rem system-ui;max-width:52rem;margin:3rem auto;padding:0 1rem;color:#172036}}
code{{overflow-wrap:anywhere}}li{{padding:.25rem}}
</style><main><h1>Hellfiles API</h1>
<p>Send a Unix timestamp in seconds in <code>X-Timestamp</code>, a unique nonce in <code>X-Nonce</code>
and the lowercase hexadecimal signature in <code>X-Signature</code>.</p>
<p>Sign <code>METHOD:PATH:TIMESTAMP:NONCE:BODY_HASH</code> with HMAC-SHA256 and your API token.
Use the request path without its query string and the lowercase SHA-256 hash of the body.
Leave the body hash empty for requests with no body.</p>
<ul>{rows}</ul><p>Variables take <code>name</code> and <code>value</code>; tags take <code>name</code>,
<code>description</code> and <code>icon</code>. POST to the collection to create one, PUT to its id to change it,
DELETE its id to remove it, or POST <code>{{"ids": [...]}}</code> to <code>/delete</code> to remove several.</p>
<form id="request">
<h2>Send a request</h2>
<p><label>API token <input id="token" type="password" autocomplete="off" required></label></p>
<p><label>Method <select id="method"><option>GET</option><option>POST</option><option>PUT</option><option>DELETE</option></select></label>
<label>Path <input id="path" type="text" value="/api/status" size="34" required></label></p>
<p><label>JSON body <textarea id="body" rows="4" cols="42"></textarea></label></p>
<button type="submit">Send request</button></form><pre id="response" aria-live="polite"></pre></main>
<script type="module">{HELP_SCRIPT}</script></html>""".encode(),
                         kind="text/html; charset=utf-8")


def unauthorized(handler, reason):
    return handler.reply(("Unauthorized: " + reason).encode(), kind="text/plain", code=401)


def serve(handler, con, *, data=None, wake=None, refresh_runners=None, sync_mods=None, db=None):
    handler.public_api_response = True
    enabled, token, _ = configuration(con)
    if not enabled:
        return handler.reply({"error": "API disabled"}, code=404)
    path = unquote(handler.path.split("?", 1)[0])
    if path == "/api/help":
        if handler.command == "GET":
            return help_page(handler)
        if handler.command == "HEAD":
            return handler.reply(b"", kind=None, code=404)
    stamp = handler.headers.get("X-Timestamp", "")
    nonce = handler.headers.get("X-Nonce", "")
    sig = handler.headers.get("X-Signature", "")
    if not (stamp and nonce and sig):
        return unauthorized(handler, "The request is not signed")
    try:
        digits = stamp.strip().lstrip("+-")
        if not (digits.isascii() and digits.isdecimal()):
            raise ValueError
        timestamp = int(stamp)
        if not -(2**63) <= timestamp < 2**63:
            raise ValueError
    except ValueError:
        return unauthorized(handler, "Invalid timestamp")
    now = int(time.time())
    if abs(now - timestamp) > CLOCK_SKEW:
        return unauthorized(handler, "The request timestamp is too old, or the clocks are out of sync")
    if len(nonce) > 128:
        return unauthorized(handler, "Invalid nonce")
    try:
        length = int(handler.headers.get("Content-Length", "0"))
    except ValueError:
        return handler.reply({"error": "Invalid Content-Length"}, code=400)
    max_body = MAX_BODY
    if (handler.command == "POST" and path == "/api/resources") or (
            handler.command == "PUT" and path.startswith("/api/resources/")):
        from resource_api import MAX_BODY as RESOURCE_BODY_LIMIT
        max_body = RESOURCE_BODY_LIMIT
    if not 0 <= length <= max_body:
        return handler.reply({"error": "Request too large"}, code=413)
    body = handler.rfile.read(length)
    if len(body) != length:
        return handler.reply({"error": "Incomplete body"}, code=400)
    hashed = hashlib.sha256(body).hexdigest() if body else ""
    signed = ":".join([handler.command, path, stamp, nonce, hashed]).encode()
    expected = hmac.new(token.encode(), signed, hashlib.sha256).hexdigest()
    if not sig.isascii() or not hmac.compare_digest(expected, sig.lower()):
        return unauthorized(handler, "Invalid signature")
    try:
        with con:
            con.execute("BEGIN IMMEDIATE")
            current_enabled, current_token, _ = configuration(con)
            if current_enabled and token == current_token:
                con.execute("DELETE FROM public_nonces WHERE expires<?", (now,))
                con.execute("INSERT INTO public_nonces VALUES(?,?)", (nonce, timestamp + CLOCK_SKEW))
    except sqlite3.IntegrityError:
        return unauthorized(handler, "The nonce has already been used")
    if not current_enabled or token != current_token:
        return handler.reply({"error": "API settings changed"}, code=401)
    if handler.command == "HEAD":
        return handler.reply(b"", kind=None, code=404)
    if handler.command == "GET" and path == "/api/status":
        return handler.reply(status(con, data))
    if handler.command == "GET" and path == "/api/status/update-available":
        from maintenance import details
        return handler.reply({"UpdateAvailable": details(con)["updateAvailable"]})
    if handler.command == "GET" and path == "/api/flux":
        import flux
        return handler.reply(flux.settings(con),headers=flux.NO_STORE)
    kind, _, suffix = path.removeprefix("/api/").partition("/")
    if kind == "file-drop" and (suffix == "user" or suffix.startswith("user/")):
        import public_drop_users
        return public_drop_users.serve(handler, con, suffix[4:].lstrip("/"), body)
    if kind == "system":
        import public_system
        return public_system.serve(handler, con, suffix, wake)
    if kind == "statistics":
        import public_statistics
        return public_statistics.serve(handler,con,suffix)
    if kind == "meta-info":
        import public_metadata
        return public_metadata.serve(handler,con,suffix)
    if kind == "tasks":
        import task_api
        return task_api.serve(handler, con, suffix, body, data=data, wake=wake, db=db)
    if kind == "scripts":
        import script_api
        return script_api.serve(handler, con, suffix, body)
    if kind == "resources":
        import resource_api
        return resource_api.serve(handler, con, suffix, body)
    if kind == "dockermod":
        import public_docker_mods
        return public_docker_mods.serve(handler, con, suffix, body, sync_mods or (lambda: None))
    if kind == "workers":
        import worker_api
        return worker_api.serve(handler, con, suffix, body, wake=wake, refresh_runners=refresh_runners)
    if kind == "blueprints":
        import blueprint_api
        return blueprint_api.serve(handler, con, suffix, body)
    if kind == "files":
        import file_api
        return file_api.serve(handler, con, data, wake, suffix, body)
    if kind == "libraries":
        import library_api
        return library_api.serve(handler, con, suffix, body, data=data, wake=wake, db=db)
    if kind in COLLECTIONS:
        try:
            return serve_collection(handler, con, COLLECTIONS[kind], suffix, body)
        except ValueError as error:
            return handler.reply({"error": str(error)}, code=400)
    return handler.reply({"error": "Unknown endpoint"}, code=404)
