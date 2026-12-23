"""FileDrop submission portal on an origin separate from the operator desk."""
import native_email
import hmac
import hashlib
import html
import re
import json
import mimetypes
import math
import logging
import os
from queue import SimpleQueue
import secrets
import shutil
import sqlite3
import threading
import time
import uuid
from contextlib import closing
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, quote, unquote

import graph
import agent_flow_plans
import queue_controls
import drop_accounts as accounts
import drop_credits
import drop_events
import drop_multipart
import drop_sso
import drop_fields
import drop_retention
import drop_tls
import desk_gate
import forms_recovery
import forms_security
import native_media
import native_files

ROOT = Path(__file__).resolve().parent


def port():
    return int(os.environ.get("NOCTIFLUX_DROP_PORT", int(os.environ.get("PORT", 8787)) + 1))


def public_origin():
    value = os.environ.get("NOCTIFLUX_DROP_PUBLIC_ORIGIN", "")
    if not value:
        return ""
    match = re.fullmatch(r"https://([a-zA-Z0-9.-]{1,253})(?::([0-9]{1,5}))?/?", value)
    if not match:
        raise ValueError("Set NOCTIFLUX_DROP_PUBLIC_ORIGIN to the portal's HTTPS origin")
    hostname, public_port = match.groups()
    if any(not re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", label)
           for label in hostname.split(".")) or (public_port and not 1 <= int(public_port) <= 65535):
        raise ValueError("Invalid NOCTIFLUX_DROP_PUBLIC_ORIGIN hostname or port")
    suffix = f":{int(public_port)}" if public_port and int(public_port) != 443 else ""
    return f"https://{hostname.lower()}{suffix}"


def setup(con):
    accounts.setup(con)
    con.executescript("""
        CREATE TABLE IF NOT EXISTS portal_content(id INTEGER PRIMARY KEY CHECK(id=1),css TEXT,home TEXT);
        CREATE TABLE IF NOT EXISTS portal_brand(id INTEGER PRIMARY KEY CHECK(id=1),name TEXT,heading TEXT,accent TEXT);
        CREATE TABLE IF NOT EXISTS drop_flows(flow INTEGER PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS drop_submissions(digest TEXT PRIMARY KEY, job TEXT UNIQUE NOT NULL);
        CREATE TABLE IF NOT EXISTS drop_refunds(job TEXT PRIMARY KEY);
        CREATE TRIGGER IF NOT EXISTS drop_remove_refund AFTER DELETE ON jobs BEGIN
          DELETE FROM drop_refunds WHERE job=OLD.id;
        END;
        CREATE TRIGGER IF NOT EXISTS drop_remove_flow AFTER DELETE ON flows BEGIN
          DELETE FROM drop_flows WHERE flow=OLD.id;
        END;
        CREATE TRIGGER IF NOT EXISTS drop_remove_job AFTER DELETE ON jobs BEGIN
          DELETE FROM drop_submissions WHERE job=OLD.id;
        END;
    """)
    drop_credits.setup(con)

    if "uid" not in {row[1] for row in con.execute("PRAGMA table_info(drop_flows)")}:
        con.execute("ALTER TABLE drop_flows ADD COLUMN uid TEXT")
    columns = {row[1] for row in con.execute("PRAGMA table_info(drop_flows)")}
    for name,kind in (("extensions","TEXT"),("max_bytes","INTEGER"),("preview_mode","INTEGER NOT NULL DEFAULT 0")):
        if name not in columns:
            con.execute(f"ALTER TABLE drop_flows ADD COLUMN {name} {kind}")
    for (flow,) in con.execute("SELECT flow FROM drop_flows WHERE uid IS NULL").fetchall():
        con.execute("UPDATE drop_flows SET uid=? WHERE flow=?", (str(uuid.uuid4()),flow))
    if "mime_type" not in {row[1] for row in con.execute("PRAGMA table_info(drop_submissions)")} :
        con.execute("ALTER TABLE drop_submissions ADD COLUMN mime_type TEXT")
    con.execute("""CREATE TRIGGER IF NOT EXISTS drop_reset_mime AFTER UPDATE OF status ON jobs
                WHEN NEW.status='Queued' AND OLD.status!=NEW.status BEGIN
                UPDATE drop_submissions SET mime_type=NULL WHERE job=NEW.id; END""")
    if "flow_uid" not in {row[1] for row in con.execute("PRAGMA table_info(drop_submissions)")}:
        con.execute("ALTER TABLE drop_submissions ADD COLUMN flow_uid TEXT")
    if "relative" not in {row[1] for row in con.execute("PRAGMA table_info(drop_submissions)")}:
        con.execute("ALTER TABLE drop_submissions ADD COLUMN relative TEXT")
    drop_retention.setup(con)
    drop_events.setup(con)


def submission_details(con, job):
    row = con.execute("""SELECT o.user,s.flow_uid,j.name,COALESCE(o.cost,0),s.mime_type
                         FROM drop_submissions s JOIN jobs j ON j.id=s.job
                         LEFT JOIN drop_owners o ON o.job=s.job WHERE s.job=?""",(job,)).fetchone()
    if row:
        owner, flow, name, cost, mime = row
        return dict(drop_user_id=str(uuid.UUID(owner)) if owner else None,
                    drop_blueprint_id=flow, short_name=name, token_cost=cost, mime_type=mime)


def published(con, *, with_uid=False):
    result = []
    for key,name,uid,extensions,limit,mode,steps,cost in con.execute("""SELECT f.id,f.name,p.uid,p.extensions,p.max_bytes,
            p.preview_mode,f.steps,COALESCE(c.cost,0) FROM flows f JOIN drop_flows p ON f.id=p.flow
            LEFT JOIN drop_prices c ON c.flow=f.id
            WHERE COALESCE(json_extract(f.steps,'$.blueprint.enabled'),1)<>0
            ORDER BY f.name,f.id"""):
        item = dict(id=key,name=name)
        if with_uid:
            item["uid"] = uid
        parsed = json.loads(steps)
        fields = drop_fields.schema(parsed.get("blueprint")) if isinstance(parsed, dict) else []
        if fields:
            item["fields"] = fields
        if fields or (with_uid and cost):
            item["base_tokens"] = cost
        if mode:
            item["preview_mode"] = mode
        if extensions is not None:
            item["extensions"] = json.loads(extensions)
        if limit is not None:
            item["max_bytes"] = limit
        result.append(item)
    return result


def validate_filename(name):
    if (not name or name in (".", "..") or any(c in name for c in "/\\")
            or len(name) > 200 or any(ord(c) < 32 for c in name)):
        raise ValueError("Invalid filename")


def validate_upload(publication,name,length):
    _, extensions, limit = publication
    if limit is not None and length > limit:
        raise drop_multipart.size_error(limit)
    if extensions is not None:
        allowed = json.loads(extensions)
        if Path(name).suffix.lower() not in [ext if ext.startswith(".") else "."+ext for ext in allowed]:
            raise drop_multipart.Rejected("Invalid file type. Allowed extensions are: "+", ".join(allowed)+".",
                                              severity="warning")


def declared_fields(con, flow):
    encoded = con.execute("SELECT steps FROM flows WHERE id=?", (flow,)).fetchone()[0]
    parsed = json.loads(encoded)
    return drop_fields.schema(parsed.get("blueprint")) if isinstance(parsed, dict) else []


def field_options(con, flow, values):
    return drop_fields.validate(declared_fields(con, flow), values)


def file_drop_histories(con, owner, data, flow=None):
    histories, _, _ = file_drop_state(con, owner, data, flow)
    return {key: history_payload(history) for key, history in histories.items()}


def history_payload(history):
    return [{key: value for key, value in row.items() if key != "job_order"} for row in history]


FILE_DROP_HISTORY_LIMIT = 10


def describe_history_record(con, data, record):
    result = record.pop("result")
    archived = record.pop("digest").startswith(drop_credits.ARCHIVED_RECEIPT_PREFIX)
    completed = record["status"] == "Complete"
    if archived and completed:
        result = drop_retention.archive_output_name(data, record["id"])
    available = completed and bool(result) and (archived or drop_retention.output_available(data, record["id"]))
    if not archived:
        if completed and result and not available:
            return False
        if record["status"] == "Failed" and not drop_retention.input_available(data, record["id"]):
            return False
    record["output_available"] = available
    if completed:
        record["mime_type"] = result_mime_type(result, record["mime_type"])
    record["image_available"] = available and bool(
        drop_fields.IMAGE_MIME.fullmatch(record["mime_type"] or ""))
    if archived or record["preview_mode"] == 2:
        record["thumbnail_available"] = completed and con.execute(
            "SELECT 1 FROM file_thumbnails WHERE job=?", (record["id"],)).fetchone() is not None
    return True


def file_drop_state(con, owner, data, flow=None, *, journal=False, since=None):
    where = "o.user=?" if flow is None else "o.user=? AND p.flow=?"
    history_params = (owner,) if flow is None else (owner, flow)
    params = history_params
    ranked = f"""WITH items AS (
                SELECT j.id,j.name,j.flow,j.status,o.cost,p.preview_mode,s.mime_type,r.input_bytes,r.output_bytes,
                       j.result,s.digest,p.flow AS publication,p.uid AS publication_uid,j.rowid AS job_order,r.finished,
                       CASE WHEN j.status IN ('Queued','Running','Stopping') THEN 0 ELSE 1 END AS terminal
                FROM jobs j
                JOIN drop_owners o ON o.job=j.id JOIN drop_submissions s ON s.job=j.id
                JOIN drop_flows p ON p.uid=s.flow_uid LEFT JOIN report_jobs r ON r.job=j.id
                WHERE {where} AND s.digest NOT LIKE '{drop_credits.WAITING_SOURCE_PREFIX}%'
              ), ranked AS (
                SELECT items.*, ROW_NUMBER() OVER (PARTITION BY publication,terminal ORDER BY
                    CASE WHEN terminal=0 THEN job_order END,
                    CASE WHEN terminal=1 AND finished IS NULL THEN 1 ELSE 0 END,
                    CASE WHEN terminal=1 THEN finished END DESC,job_order DESC) AS position
                FROM items
              )"""
    fields = """id,name,flow,status,cost,preview_mode,mime_type,input_bytes,output_bytes,
                result,digest,job_order"""
    sql = ranked + f"""SELECT {fields},publication,publication_uid,0 AS kind,terminal,position AS serial
                       FROM ranked WHERE terminal=0 OR position<={FILE_DROP_HISTORY_LIMIT}"""
    if journal:
        if since is not None:
            sql += f""" UNION ALL
                SELECT e.job,e.job_name,e.flow,e.status,e.cost,p.preview_mode,e.mime_type,r.input_bytes,
                       CASE WHEN j.status=e.status THEN r.output_bytes ELSE NULL END,e.result,s.digest,
                       e.job_order,p.flow,p.uid,1,0,e.rowid
                FROM drop_status_events e JOIN drop_flows p ON p.uid=e.publication_uid
                JOIN drop_owners o ON o.job=e.job AND o."user"=e.owner
                JOIN drop_submissions s ON s.job=e.job AND s.flow_uid=e.publication_uid
                JOIN jobs j ON j.id=e.job LEFT JOIN report_jobs r ON r.job=e.job
                WHERE e.rowid>? AND e.owner=? AND s.digest NOT LIKE '{drop_credits.WAITING_SOURCE_PREFIX}%'"""
            params += (since, owner)
        sql += """ UNION ALL
            SELECT NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,2,0,COALESCE(MAX(rowid),0)
            FROM drop_status_events"""
    sql += " ORDER BY kind,terminal,serial"
    histories, changes = {}, []
    hidden = {}
    cursor = since
    for record in accounts.records(con.execute(sql, params)):
        kind = record.pop("kind")
        serial = record.pop("serial")
        record.pop("terminal")
        if kind == 2:
            cursor = max(since or 0, serial)
            continue
        key = (record.pop("publication"), event_uid(record.pop("publication_uid")))
        if not describe_history_record(con, data, record):
            if kind == 0:
                hidden[key] = hidden.get(key, 0) + 1
            continue
        if kind == 0:
            histories.setdefault(key, []).append(record)
        elif key[1]:
            changes.append((key, record))
    # Missing outputs do not use up slots in the visible history.
    older_sql = ranked + f"""SELECT {fields} FROM ranked
        WHERE terminal=1 AND publication=? AND position>? ORDER BY position"""
    for key, missing in hidden.items():
        with closing(con.execute(older_sql, (*history_params, key[0], FILE_DROP_HISTORY_LIMIT))) as rows:
            columns = [field[0] for field in rows.description]
            for row in rows:
                record = dict(zip(columns, row))
                if describe_history_record(con, data, record):
                    histories.setdefault(key, []).append(record)
                    missing -= 1
                    if not missing:
                        break
    return histories, changes, cursor


def flow_history(con, owner, flow, data):
    return next(iter(file_drop_histories(con, owner, data, flow).values()), [])


def branding(con):
    row=con.execute("SELECT name,heading,accent FROM portal_brand WHERE id=1").fetchone()
    css,home=con.execute("SELECT css,home FROM portal_content WHERE id=1").fetchone() or ("","")
    return dict(zip(("name","heading","accent"),row or ("Noctiflux","FileDrop","#ffad95")),css=css,home=home)


LOGIN_ERRORS = {
    "registration-not-allowed": "User registrations are not allowed.",
    "user-disabled": "User is disabled.",
    "user-already-exists": "Email addressed registered to another login or provider.",
    "cannot-create-more-users": "Cannot create any more users.",
    "invalid-identity-provider": "Could not sign in with your identity provider.",
}


def portal_page(con, login_error=""):
    brand=branding(con)
    return re.sub(r"{{(NAME|HEADING|ACCENT)}}",lambda m: html.escape(brand[m[1].lower()]),(ROOT/"drop.html").read_text()).replace("{{LOGIN_ERROR}}",html.escape(login_error)).encode()


def login_message(con,message):
    brand=branding(con)
    name=html.escape(brand["name"])
    heading=html.escape(brand["heading"])
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{name} · {heading}</title><style>
body{{font:1rem system-ui;background:#171715;color:#f5f1e9;margin:0}}
main{{max-width:32rem;margin:12vh auto;padding:1.5rem}}
header{{color:{html.escape(brand["accent"])};font-size:1.5rem}}
form{{padding:1.5rem;background:#232320;margin-top:1rem;text-align:center}}
p{{white-space:pre-wrap}}button{{font:inherit;padding:.6rem 1.4rem}}
</style><link rel="stylesheet" href="/portal.css"></head>
<body class="login-page"><main><header>{name}</header><form id="form-login-form" action="/login" method="get">
<p>{html.escape(message)}</p><button type="submit">Login</button></form></main></body></html>""".encode()


def admin_snapshot(con, is_admin=True, portal=None):
    listener = portal.listener if portal else None
    listener_port = listener.server_port if listener else port()
    origin = public_origin()
    if not origin and listener and listener.scheme == "https":
        suffix = f":{listener_port}" if listener_port != 443 else ""
        origin = f"https://127.0.0.1{suffix}"
    return dict(port=listener_port, origin=origin, brand=branding(con), flows=published(con),
                portLocked=portal.port_locked if portal else native_media.in_docker(),
                accounts=accounts.admin(con) if is_admin else None,
                signInProviders=drop_sso.admin(con) if is_admin else None)


def publish(con, obj):
    if obj.get("action")=="sign-in-provider":
        if not con.in_transaction:
            con.execute("BEGIN IMMEDIATE")
        return drop_sso.configure(con,obj)
    if obj.get("action")=="branding":
        name,heading,accent=(obj.get(k) for k in ("name","heading","accent"))
        if not all(isinstance(x,str) and 0<len(x.strip())<=100 for x in (name,heading)) or not isinstance(accent,str) or not re.fullmatch(r"#[0-9a-fA-F]{6}",accent):
            raise ValueError("Enter a portal name, heading and six-digit color")
        if "css" in obj or "home" in obj:
            css,home=obj.get("css",""),obj.get("home","")
            if not all(isinstance(v,str) and len(v.encode())<=65536 for v in (css,home)):
                raise ValueError("Limit CSS and home page HTML to 64 KiB each")
            con.execute("""INSERT INTO portal_content VALUES(1,?,?)
                ON CONFLICT(id) DO UPDATE SET css=excluded.css,home=excluded.home""",(css,home))
        con.execute("""INSERT INTO portal_brand VALUES(1,?,?,?)
            ON CONFLICT(id) DO UPDATE SET name=excluded.name,heading=excluded.heading,accent=excluded.accent""",
            (name.strip(),heading.strip(),accent))
        return
    if obj.get("action") == "preview-mode":
        mode=obj.get("mode")
        if type(mode) is not int or mode not in (0,1,2):
            raise ValueError("Choose List, Images or Thumbnails")
        if not con.execute("UPDATE drop_flows SET preview_mode=? WHERE flow=?", (mode,obj["flow"])).rowcount:
            raise ValueError("Flow is no longer published")
        return
    if obj.get("action") == "upload-limits":
        extensions, limit = obj.get("extensions"), obj.get("max_bytes")
        if extensions is not None and (not isinstance(extensions,list) or
                any(not isinstance(ext,str) or not re.fullmatch(r"\.?[\w+-]+",ext) for ext in extensions)):
            raise ValueError("Enter file extensions separated by commas")
        if limit is not None and (type(limit) is not int or not 0 <= limit <= drop_multipart.MAX_LENGTH):
            raise ValueError("Enter a nonnegative byte limit within the signed 64-bit range")
        if not con.execute("UPDATE drop_flows SET extensions=?,max_bytes=? WHERE flow=?",
                           (json.dumps(extensions) if extensions is not None else None,limit,obj["flow"])).rowcount:
            raise ValueError("Flow is no longer published")
        return
    if "action" in obj:
        return accounts.configure(con,obj)
    key = obj["flow"]
    if type(key) != int or type(obj["published"]) != bool:
        raise ValueError("Choose a flow and publication state")
    if not con.execute("SELECT 1 FROM flows WHERE id=?", (key,)).fetchone():
        raise ValueError("Unknown flow")
    if obj["published"]:
        graph.snapshot(con,key)
        encoded = con.execute("SELECT steps FROM flows WHERE id=?", (key,)).fetchone()[0]
        parsed = json.loads(encoded)
        doc = parsed.get("blueprint") if isinstance(parsed,dict) else None
        if doc and doc.get("kind") == "drop":
            publish_native(con,key,doc["id"],doc.get("drop_options"))
        else:
            con.execute("INSERT OR IGNORE INTO drop_flows(flow,uid) VALUES(?,?)", (key,str(uuid.uuid4())))
    else:
        con.execute("DELETE FROM drop_flows WHERE flow=?", (key,))


def publish_native(con, key, uid, options):
    if options is not None and not isinstance(options, dict):
        raise ValueError("Expected FileDrop options")
    fields = {label.casefold(): value for label, value in (options or {}).items()}
    amount = accounts.number(fields.get("tokens", 0), (1 << 31) - 1)
    size = accounts.number(fields.get("max_file_size", 0), drop_multipart.MAX_LENGTH)
    preview = fields.get("preview_mode", 0)
    if isinstance(preview, str):
        preview = {"list":0, "images":1, "thumbnails":2}.get(preview.casefold(), -1)
    if type(preview) is not int or preview not in (0, 1, 2):
        raise ValueError("Choose List, Images or Thumbnails")
    ext = fields.get("extensions")
    if ext is not None and (not isinstance(ext, list) or any(
            not isinstance(item, str) or not re.fullmatch(r"\.?[\w+-]+",item) for item in ext)):
        raise ValueError("Enter valid FileDrop extensions")
    extensions = json.dumps([item.lower() for item in ext]) if ext else None
    con.execute("""INSERT INTO drop_flows(flow,uid,extensions,max_bytes,preview_mode) VALUES(?,?,?,?,?)
        ON CONFLICT(flow) DO UPDATE SET extensions=excluded.extensions,max_bytes=excluded.max_bytes,
        preview_mode=excluded.preview_mode""", (key,uid,extensions,size or None,preview))
    accounts.set_price(con, key, amount)


def result_mime_type(result, recorded):
    if recorded or not result:
        return recorded
    guessed, encoding = mimetypes.guess_type(result, strict=False)
    return {"gzip":"application/gzip", "bzip2":"application/x-bzip2", "xz":"application/x-xz"}.get(encoding, guessed)


def storage_relative(relative, owner, job):
    if not isinstance(relative, str) or not owner:
        return None
    parts = relative.replace(chr(92), "/").split("/")
    try:
        prefix = ["file-drop-users", str(uuid.UUID(owner)), "unprocessed", str(uuid.UUID(job))]
        stem = Path(parts[-1]).stem
        identifier = str(uuid.UUID(stem))
    except (AttributeError, TypeError, ValueError):
        return None
    if parts[:-1] == prefix and stem == identifier and native_files.leaf(parts[-1]):
        return Path(*parts)
    return None


def receipt_name(stored, original, storage):
    if stored and storage and Path(stored).stem == storage.stem:
        return download_name(stored, original)
    return stored


def download_name(output, original):
    final = re.split(r"[/\\]", output)[-1]
    if not original or not original.strip():
        return final
    original_base = re.split(r"[/\\]", original)[-1].rsplit(".", 1)[0]
    _, dot, extension = final.rpartition(".")
    return original_base + (dot + extension if dot and extension else "")


def event_uid(value):
    try:
        return str(uuid.UUID((value or "").strip()))
    except ValueError:
        return None


def handler(db, data, wake):
    external = public_origin()
    pages = drop_events.Pages()

    class Portal(BaseHTTPRequestHandler):
        def parse_request(self):
            if not super().parse_request():
                return False
            desk_gate.identify(self)
            return True

        def sign_in(self, con, email, password):
            options = forms_security.settings(con)
            person = forms_security.scope(con, ("portal", email.strip().casefold()))
            place = forms_security.address_scope(con, self.client_address[0])
            if wait := max(map(forms_security.retry_after, (person, place))):
                raise ValueError(f"Too many failed tries. Try again in {forms_security.spoken(wait)}.")
            try:
                token = accounts.login(con, email, password)
            except ValueError:
                forms_security.finish(person, False, options)
                forms_security.finish(place, False, forms_security.address_limits(options))
                raise
            forms_security.clear(person)
            return token

        def portal_enabled(self):
            with closing(db()) as con:
                return accounts.portal_enabled(con)

        def listener_retired(self):
            retired = getattr(self.server, "retired", None)
            return retired is not None and retired.is_set()

        def user(self, con, token=None):
            if token is None:
                token = getattr(self, "refreshed_drop_token", None) or accounts.cookie_token(self)
            return accounts.user(con, token, handler=self)

        def origin(self):
            host = self.headers.get("Host", "").lower()
            if external and host == external.removeprefix("https://"):
                return external
            scheme = getattr(self.server, "scheme", "http")
            listener_port = self.server.server_port
            standard = listener_port == (443 if scheme == "https" else 80)
            for address in ("127.0.0.1", "localhost"):
                if host == f"{address}:{listener_port}" or (standard and host == address):
                    suffix = f":{listener_port}" if not standard else ""
                    return f"{scheme}://{address}{suffix}"
            return ""

        def allowed(self):
            origin = self.origin()
            return bool(origin and self.headers.get("Origin", origin) == origin)

        def session_cookie(self, name, value, max_age=None):
            age = f"; Max-Age={max_age}" if max_age is not None else ""
            secure = "; Secure" if self.origin().startswith("https://") else ""
            same_site = "Lax" if name == "hf_drop" else "Strict"
            return f"{name}={value}; Path=/; HttpOnly; SameSite={same_site}{age}{secure}"

        def end_headers(self):
            if renewed := getattr(self, "refreshed_session_cookie", None):
                self.send_header("Set-Cookie", renewed)
            path=self.path.partition("?")[0].rstrip("/")
            if path in ("/login","/api/home") or path.startswith(("/login/","/auth/register/","/register/","/auth/password-reset/","/auth/reset-password/","/reset-password/")):
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
                self.send_header("Pragma", "no-cache")
                self.send_header("Expires", "0")
            else:
                self.send_header("Cache-Control", "no-cache" if path == "/sse" else "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            if path in ("/account/picture", "/image"):
                self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            if path == "/image":
                policy = ("sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:; "
                          "font-src data:; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
            else:
                styles = "style-src 'self' 'unsafe-inline'"
                captcha = ""
                if getattr(self, "registration_captcha", False):
                    hosts = "https://hcaptcha.com https://*.hcaptcha.com"
                    styles += " " + hosts
                    captcha = f"; script-src 'self' {hosts}; frame-src 'self' {hosts}; connect-src 'self' {hosts}"
                policy = (f"default-src 'self'; img-src 'self' blob:; {styles}; object-src 'none'; "
                          f"frame-ancestors 'none'; base-uri 'none'{captcha}")
            self.send_header("Content-Security-Policy", policy)
            super().end_headers()

        def reply(self, value, status=200, content_type="application/json", cookie=None, *, filename=None):
            raw = value if isinstance(value, bytes) else json.dumps(value).encode()
            self.send_response(status)
            if cookie:
                self.send_header("Set-Cookie", cookie)
            self.send_header("Content-Type", content_type)
            if filename is not None:
                self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(filename, safe=""))
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def stream_flow(self,flow):
            token=accounts.cookie_token(self)
            with closing(db()) as con:
                who=self.user(con,token)
                if not who:
                    return self.send_error(401)
                token = getattr(self, "refreshed_drop_token", token)
                owner=who["id"]
                self.send_response(200)
                self.send_header("Content-Type","text/event-stream")
                self.end_headers()
                previous=None
                heartbeat=0
                try:
                    while not self.listener_retired():
                        with con:
                            who=accounts.user(con,token)
                            if not accounts.portal_enabled(con) or not who or who["id"]!=owner:
                                self.wfile.write(b"event: signout\ndata: {}\n\n")
                                self.wfile.flush()
                                return
                            charge=con.execute("SELECT cost FROM drop_prices WHERE flow=?",(flow,)).fetchone()
                            snapshot=json.dumps(dict(tokens=who["tokens"],price=charge[0] if charge else 0,
                                                     history=flow_history(con,owner,flow,data)),separators=(",",":"))
                        if previous!=snapshot:
                            self.wfile.write(b"data: "+snapshot.encode()+b"\n\n")
                            previous=snapshot
                        elif time.monotonic()<heartbeat:
                            time.sleep(1)
                            continue
                        else:
                            self.wfile.write(b": heartbeat\n\n")
                        self.wfile.flush()
                        heartbeat=time.monotonic()+10
                        time.sleep(1)
                except (BrokenPipeError,ConnectionResetError):
                    return

        def events(self, page, portal):
            with closing(db()) as con, con:
                owner = self.user(con)
            if not owner:
                return self.reply(b"Unauthorized", 401, "text/plain")
            token = getattr(self, "refreshed_drop_token", None) or accounts.cookie_token(self)
            with pages.connect(page, owner["id"]) as client:
                if client is None:
                    return self.reply(b"Unauthorized", 401, "text/plain")
                with closing(db()) as con, con:
                    pages.refresh(client, lambda since: file_drop_state(
                        con, owner["id"], data, journal=True, since=since))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "keep-alive")
                self.send_header("X-Accel-Buffering", "no")
                self.close_connection = True
                self.end_headers()
                previous_tokens = owner["tokens"]
                previous_selection = snapshot = None
                heartbeat = 0
                try:
                    while not self.listener_retired() and pages.connected(page, client):
                        with closing(db()) as con, con:
                            user = accounts.user(con, token)
                            if not user or not accounts.portal_enabled(con):
                                self.wfile.write(drop_events.frame("signout", "{}"))
                                self.wfile.flush()
                                return
                            histories = pages.refresh(client, lambda since: file_drop_state(
                                con, user["id"], data, journal=True, since=since))
                            pending = pages.drain(page, client)
                            if pending is None:
                                return
                            selection, frames, changes = pending
                            charge = (con.execute("SELECT cost FROM drop_prices WHERE flow=?", (selection[0],)).fetchone()
                                      if portal and selection else None)
                        if time.monotonic() >= heartbeat:
                            frames.append(b": keep-alive\n\n")
                            heartbeat = time.monotonic() + 10
                        if user["tokens"] != previous_tokens:
                            frames.append(drop_events.frame("token-count", user["tokens"]))
                            previous_tokens = user["tokens"]
                        frames.extend(changes)
                        if selection is not previous_selection:
                            previous_selection, snapshot = selection, None
                        if portal and selection:
                            state = dict(flow=selection[0], history=history_payload(histories.get(selection, [])),
                                         price=charge[0] if charge else 0)
                            if state != snapshot:
                                frames.append(drop_events.frame("flow-state", json.dumps(state, separators=(",",":"))))
                                snapshot = state
                        if frames:
                            self.wfile.write(b"".join(frames))
                            self.wfile.flush()
                        time.sleep(1)
                except (BrokenPipeError, ConnectionResetError):
                    return

        def flow_fragment(self, name, target, portal):
            with closing(db()) as con, con:
                owner = self.user(con)
                if not owner:
                    return self.reply(b"Unauthorized", 401, "text/plain")
                by_uid = target == "files" or portal
                if by_uid:
                    uid = event_uid(name)
                    match = next((flow for flow in published(con, with_uid=True)
                                  if event_uid(flow["uid"]) == uid), None) if uid else None
                else:
                    name = drop_events.normalize(name)
                    match = next((flow for flow in published(con, with_uid=True)
                                  if drop_events.normalize(flow["name"]) == name), None)
                if not match:
                    if portal:
                        return self.reply(b"", 404, "text/plain")
                    return self.reply(b"<h2>Flow Not Found</h2><p>The flow you requested could not be found.</p>",
                                      content_type="text/html; charset=utf-8")
                history = flow_history(con, owner["id"], match["id"], data)
                uid = event_uid(match["uid"])
                form = ""
                if target != "files" and not portal and uid and drop_multipart.AVAILABLE:
                    session = getattr(self, "refreshed_drop_token", None) or accounts.cookie_token(self)
                    form = drop_multipart.upload_form(uid, accounts.form_token(session), declared_fields(con, match["id"]))
            if target != "files":
                page = event_uid(target)
                if not page:
                    return self.reply(b"Missing UID", 400, "text/plain")
                selected = pages.select(page, owner["id"], (match["id"], uid))
                if portal:
                    return self.reply(b"", 204 if selected else 404, "text/plain")
            fragment = drop_events.files(uid, *drop_events.split(history))
            if target != "files":
                name = html.escape(match["name"].removeprefix("FileDrop: "))
                tokens = match.get("base_tokens", 0)
                price = f'<p class="filedrop-flow-price">{tokens} tokens</p>' if tokens else ""
                fragment = (f'<article id="content" data-page-type="flow" data-uid="{uid}">'
                            f'<h2>{name}</h2>{price}{form}{fragment}</article>')
            return self.reply(fragment.encode(), content_type="text/html; charset=utf-8")

        def logout(self, destination):
            with closing(db()) as con, con:
                accounts.forget(con, accounts.cookie_token(self))
            self.send_response(302)
            self.send_header("Location", destination)
            self.send_header("Set-Cookie", self.session_cookie("hf_drop", "", 0))
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self):
            path=self.path.partition("?")[0]
            provider=path.removeprefix("/signin-") if path.startswith("/signin-") else None
            if provider in drop_sso.LABELS:
                self.requestline="GET "+path+" "+self.request_version
                # Provider redirects are authorized by the configured Host and one-use state.
                if not self.origin():
                    return self.send_error(403)
                if not self.portal_enabled():
                    return self.send_error(404)
                with closing(db()) as con:
                    return drop_sso.callback(self,con,provider)
            if not self.allowed():
                return self.send_error(403)
            if not self.portal_enabled():
                return self.send_error(404)
            if path.startswith("/resource/"):
                return self.send_error(403)
            browser_route = (path in ("/", "/api/home", "/api/files", "/register", "/sse")
                             or path.startswith(("/api/rflow/", "/download/", "/thumbnail/")))
            if browser_route:
                with closing(db()) as con, con:
                    required, = con.execute("SELECT required FROM drop_policy WHERE id=1").fetchone()
                    if required and not self.user(con):
                        self.send_response(302)
                        self.send_header("Location", "/login")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
            if self.path == "/auth/logout":
                return self.logout("/login")
            registration=re.fullmatch(r"/(?:auth/)?register/([a-zA-Z0-9-]+)",path)
            if registration:
                with closing(db()) as con, con:
                    message=accounts.confirm_registration(con,registration[1])
                    page=login_message(con,message)
                return self.reply(page,content_type="text/html; charset=utf-8")
            reset_route=re.fullmatch(r"/(?:auth/password-reset|auth/reset-password|reset-password)/([a-zA-Z0-9-]+)",path)
            if reset_route:
                with closing(db()) as con, con:
                    if not accounts.policy(con)["required"]:
                        return self.send_error(404)
                    message=accounts.complete_reset(con,reset_route[1],native_email.send,self.origin())
                    page=login_message(con,message)
                return self.reply(page,content_type="text/html; charset=utf-8")
            login_route=re.fullmatch(r"/login(?:/([^/]+))?/?",path)
            if path == "/" or login_route:
                with closing(db()) as con:
                    policy = accounts.policy(con)
                    self.registration_captcha = bool(policy["required"] and policy["allow_registrations"] and policy["captcha_site"])
                    message=LOGIN_ERRORS.get(login_route.group(1),"") if login_route else ""
                    return self.reply(portal_page(con,message), content_type="text/html; charset=utf-8")
            if path == "/api/home":
                with closing(db()) as con:
                    home = branding(con)["home"] or "<span>No home page!</span>"
                article = f'<article class="content" id="content" data-page-type="home">\n{home}\n</article>'
                return self.reply(article.encode(), content_type="text/html")
            if self.path=="/portal.css":
                with closing(db()) as con:
                    return self.reply(branding(con)["css"].encode(),content_type="text/css; charset=utf-8")
            if self.path in ("/drop.js","/drop_forms.js"):
                return self.reply((ROOT / self.path[1:]).read_bytes(), content_type="text/javascript")
            if path=="/account/picture":
                with closing(db()) as con:
                    who=self.user(con)
                    if not who:
                        return self.send_error(401)
                    row=con.execute("SELECT mime,data FROM drop_sso_pictures WHERE user_id=?",(who["id"],)).fetchone()
                    if not row:
                        return self.send_error(404)
                    return self.reply(bytes(row[1]),content_type=row[0])
            if self.path in ("/account","/account?view=login"):
                with closing(db()) as con, con:
                    info=accounts.policy(con)
                    token=accounts.cookie_token(self)
                    who=None if self.path.endswith("?view=login") else self.user(con,token)
                    cookie=None
                    if who:
                        picture=con.execute("SELECT 1 FROM drop_sso_pictures WHERE user_id=?",(who["id"],)).fetchone()
                        who["picture"]="/account/picture" if picture else None
                    if not who and info["required"]:
                        token=accounts.cookie_token(self,"hf_login") or secrets.token_urlsafe(32)
                        cookie=self.session_cookie("hf_login",token)
                    return self.reply(dict(home=branding(con)["home"] if who else "",required=bool(info["required"]), minLength=info["minlength"],allowRegistrations=bool(info["allow_registrations"]),
                        digit=bool(info["digit"]),mixed=bool(info["mixed"]),special=bool(info["special"]),
                        hCaptchaSiteId=info["captcha_site"] if info["required"] and info["allow_registrations"] and not who else "",
                        signInProviders=drop_sso.choices(con) if info["required"] and not who else [],
                        formToken=accounts.form_token(token) if token else "",
                        user=who,multipartUpload=bool(who and drop_multipart.AVAILABLE),
                        purchaseUrl=info["purchase_url"] if who else "",purchaseInPopup=bool(info["purchase_popup"]),
                        prices=dict(con.execute("SELECT flow,cost FROM drop_prices"))),cookie=cookie)
            if path == "/sse":
                query = parse_qs(self.path.partition("?")[2])
                page = event_uid(query.get("uid", [""])[0])
                if not page:
                    return self.reply(b"Missing UID", 400, "text/plain")
                return self.events(page, query.get("view") == ["portal"])
            if match := re.fullmatch(r"/api/rflow/([^/]+)/([^/]+)", path):
                portal = parse_qs(self.path.partition("?")[2]).get("view") == ["portal"]
                return self.flow_fragment(unquote(match[1]), match[2], portal)
            if self.path.startswith("/flow-events?"):
                flow=parse_qs(self.path.partition("?")[2]).get("flow",[""])[0]
                if not flow.isascii() or not flow.isdigit() or len(flow)>18:
                    return self.send_error(400)
                return self.stream_flow(int(flow))
            if self.path=="/my-jobs" or self.path.startswith("/my-jobs?"):
                with closing(db()) as con:
                    who=self.user(con)
                    if not who: return self.send_error(401)
                    if "?" in self.path:
                        query=parse_qs(self.path.partition("?")[2])
                        selected=query.get("flow",[""])[0]
                        if not selected.isascii() or not selected.isdigit() or len(selected)>18:
                            return self.send_error(400)
                        return self.reply(flow_history(con,who["id"],int(selected),data))
                    return self.reply(accounts.records(con.execute(f"""SELECT j.id,j.name,j.flow,j.status,o.cost FROM jobs j
                        JOIN drop_owners o ON o.job=j.id JOIN drop_submissions s ON s.job=j.id
                        WHERE o.user=? AND s.digest NOT LIKE '{drop_credits.WAITING_SOURCE_PREFIX}%'
                        ORDER BY j.rowid DESC""",(who["id"],))))
            if self.path in ("/flows", "/flows?view=portal"):
                with closing(db()) as con:
                    return self.reply(published(con, with_uid=self.path.endswith("?view=portal")))
            if file_route := re.fullmatch(r"/(download|thumbnail)/([^/]+)", path):
                uid = event_uid(file_route[2])
                if not uid:
                    return self.send_error(400)
                return self.reference_file(uid.replace("-", ""), file_route[1])
            if self.path.startswith("/my-thumbnail/"):
                with closing(db()) as con:
                    who=self.user(con)
                    if not who:
                        return self.send_error(404)
                    key=self.path.rsplit("/",1)[-1]
                    row = con.execute("""SELECT t.image,j.result,s.digest FROM file_thumbnails t
                        JOIN drop_owners o ON o.job=t.job JOIN jobs j ON j.id=t.job
                        LEFT JOIN drop_submissions s ON s.job=t.job
                        WHERE t.job=? AND o.user=? AND j.status='Complete'""", (key,who["id"])).fetchone()
                    if not row:
                        return self.send_error(404)
                    archived = (row[2] or "").startswith(drop_credits.ARCHIVED_RECEIPT_PREFIX)
                    if not archived and (not row[1] or not drop_retention.output_available(data,key)):
                        return self.send_error(404)
                    return self.reply(row[0],content_type="image/webp")
            if self.path.startswith(("/my-output/","/my-image/")):
                with closing(db()) as con:
                    who=self.user(con)
                    key=self.path.rsplit("/",1)[-1]
                    if not who or not con.execute('SELECT 1 FROM drop_owners WHERE "user"=? AND job=?',(who["id"],key)).fetchone():
                        return self.send_error(404)
                self.path="/image" if self.path.startswith("/my-image/") else "/download"
                return self.private_result(None, key)
            bearer = self.headers.get("Authorization", "").split()
            if len(bearer) != 2 or bearer[0] != "Bearer":
                return self.send_error(404)
            return self.private_result(bearer[1])

        def reference_file(self, job, action):
            with closing(db()) as con, con:
                who = self.user(con)
                if not who:
                    return self.send_error(401)
                found = con.execute("""SELECT o.user,j.name FROM drop_submissions s JOIN jobs j ON j.id=s.job
                                       LEFT JOIN drop_owners o ON o.job=j.id WHERE j.id=?""", (job,)).fetchone()
                if not found:
                    return self.send_error(404)
                if found[0] != who["id"]:
                    return self.send_error(401)
                if action == "thumbnail":
                    thumb = con.execute("SELECT image FROM file_thumbnails WHERE job=?", (job,)).fetchone()
                    if not thumb:
                        return self.send_error(404)
                    return self.reply(thumb[0], content_type="application/octet-stream",
                                      filename=download_name(job + ".webp", found[1]))
            self.path = "/download"
            return self.private_result(None, job, reference_name=True)

        def private_result(self, token, owned_key=None, *, reference_name=False):
            if self.path == "/image" and not owned_key:
                return self.send_error(404)
            if self.path not in ("/status", "/download", "/image") or (not owned_key and len(token) != 43):
                return self.send_error(404)
            with closing(db()) as con:
                digest = hashlib.sha256((token or "").encode()).hexdigest()
                row = con.execute("""SELECT j.id,j.name,j.flow,j.status,j.result,d.mime_type,d.digest,d.relative,o.user,p.name
                    FROM drop_submissions d JOIN jobs j ON j.id=d.job
                    LEFT JOIN drop_owners o ON o.job=j.id
                    LEFT JOIN drop_previous_outputs p ON p.job=j.id
                    WHERE d.digest=? OR d.job=?""", (digest,owned_key)).fetchone()
                if not row:
                    return self.send_error(404)
                key, name, flow, status, result, recorded_mime, digest, relative, owner, previous = row
                if owner:
                    who=self.user(con)
                    if not who or who["id"]!=owner:return self.send_error(404)
                storage = storage_relative(relative, owner, key)
                archived = digest.startswith(drop_credits.ARCHIVED_RECEIPT_PREFIX)
                if archived:
                    result = drop_retention.archive_output_name(data, key)
                if self.path == "/status":
                    output = result if status == "Complete" and result and (
                        archived or drop_retention.output_available(data, key)) else None
                    mime = result_mime_type(output, recorded_mime) or ""
                    return self.reply(dict(name=name, flow=flow, status=status, result=receipt_name(output, name, storage),
                                           MimeType=mime, IsImage=mime.startswith("image/"),
                                           IsVideo=mime.startswith("video/"), IsAudio=mime.startswith("audio/"),
                                           IsPdf=mime.startswith("application/pdf"), IsZip=mime.startswith("application/zip")))
                source = None
                if reference_name and storage and not archived and status != "Complete" and previous is not None:
                    try:
                        source, result = drop_retention.open_retained_output(con, data, owner, key, previous)
                    except (OSError, ValueError):
                        pass
                if (source is None and reference_name and storage and not archived
                        and status in ("Complete", "Failed")):
                    try:
                        upload = drop_retention.owned_upload(con, data, key)
                        if upload and (selection := con.execute(
                            "SELECT path FROM library_output_paths WHERE job=?", (key,)
                        ).fetchone()):
                            if selection[0] == str(upload.path):
                                source = upload.open_source()
                                result = upload.storage.name
                            elif status == "Failed":
                                return self.send_error(404)
                    except (OSError, ValueError):
                        return self.send_error(404)
                if source is None:
                    failed_download = reference_name and status == "Failed"
                    if status != "Complete" and not failed_download:
                        if reference_name:
                            return self.send_error(404)
                        return self.reply(dict(error="Output is unavailable"), 409)
                    if failed_download and not archived:
                        result = name
                    if not result:
                        return self.send_error(404)
                    try:
                        source = drop_retention.open_output(data, key, archived_name=result if archived else None,
                                                            failed_input=failed_download and not archived)
                    except (OSError, ValueError):
                        return self.send_error(404)
                with source:
                    inline = self.path == "/image"
                    mime = result_mime_type(result, recorded_mime) if inline else None
                    if inline and not (mime and drop_fields.IMAGE_MIME.fullmatch(mime)):
                        return self.send_error(415)
                    self.send_response(200)
                    self.send_header("Content-Type", mime if inline else "application/octet-stream")
                    if not inline:
                        filename = download_name(result, name) if reference_name else receipt_name(result, name, storage)
                        self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(filename, safe=""))
                    self.send_header("Content-Length", str(os.fstat(source.fileno()).st_size))
                    self.end_headers()
                    shutil.copyfileobj(source, self.wfile)

        def queue_submission(self, flow_id, name, size, values, source, session, *, publication_uid=None):
            key = uuid.uuid4().hex
            folder = data / key
            placed = False
            committed = False
            upload = None
            try:
                with closing(db()) as con, con:
                    con.execute("BEGIN IMMEDIATE")
                    if not accounts.portal_enabled(con):
                        raise drop_multipart.Rejected("FileDrop is unavailable.", 404)
                    publication = con.execute("SELECT uid,extensions,max_bytes FROM drop_flows WHERE flow=?", (flow_id,)).fetchone()
                    if not publication or (publication_uid and publication[0] != publication_uid):
                        raise ValueError("Flow is no longer published")
                    validate_upload(publication, name, size)
                    flow = graph.snapshot(con, flow_id)
                    fields = declared_fields(con, flow_id)
                    if publication_uid:
                        if not accounts.user(con, session):
                            raise drop_multipart.Rejected("Unauthorized", 401)
                        if set(values) - {field["variable"] for field in fields}:
                            raise drop_multipart.Rejected("Unknown FileDrop field.", 401)
                        # Native forms omit unchecked checkboxes and send "on" for checked boxes.
                        for field in fields:
                            if field["type"] == "flag":
                                variable = field["variable"]
                                if values.setdefault(variable, False) == "on":
                                    values[variable] = True
                    selected, extra = drop_fields.validate(fields, values)
                    plan, variables, overrides = drop_fields.bind(flow[1], selected)
                    variables.update(overrides)
                    accounts.charge(con, session, flow_id, key, surcharge=extra, require_account=bool(publication_uid))
                    token = secrets.token_urlsafe(32)
                    digest = hashlib.sha256(token.encode()).hexdigest()
                    folder.mkdir()
                    placed = True
                    source.rename(folder / "input")
                    con.execute("INSERT INTO jobs(id,name,flow,steps,status,stage,result) VALUES(?,?,?,?,?,?,?)",
                                (key, name, flow[0], plan, "Queued", "", ""))
                    if variables:
                        con.execute("INSERT INTO job_run_variables VALUES(?,?)",(key,json.dumps(variables)))
                    owner = con.execute('SELECT "user" FROM drop_owners WHERE job=?', (key,)).fetchone()
                    relative = None
                    if owner:
                        relative = str(Path("file-drop-users") / str(uuid.UUID(owner[0])) / "unprocessed" /
                                       str(uuid.UUID(key)) / (str(uuid.uuid4()) + Path(name).suffix))
                        native = agent_flow_plans.native_document(json.loads(plan))
                        if native and native.get("kind") == "drop":
                            upload = drop_retention.OwnedUpload.create(data, key, owner[0], relative)
                    con.execute("INSERT INTO drop_submissions(digest,job,relative,flow_uid) VALUES(?,?,?,?)",
                                (digest, key, relative, publication[0]))
                    con.commit()
                    committed = True
            finally:
                if placed and not committed:
                    try:
                        if upload:
                            upload.remove_source()
                    finally:
                        shutil.rmtree(folder, ignore_errors=True)
            wake.set()
            return token

        def upload_form(self, flow_uid):
            if not drop_multipart.AVAILABLE:
                return self.send_error(503)
            uid = event_uid(flow_uid)
            session = accounts.cookie_token(self)
            owner = None
            try:
                with closing(db()) as con, con:
                    owner = self.user(con, session)
                    if not owner:
                        raise drop_multipart.Rejected("Unauthorized", 401)
                    row = con.execute("""SELECT p.flow,p.uid,p.extensions,p.max_bytes FROM drop_flows p
                                      JOIN flows f ON f.id=p.flow
                                      WHERE lower(replace(p.uid,'-',''))=?
                                      AND COALESCE(json_extract(f.steps,'$.blueprint.enabled'),1)<>0""",
                                      (uid.replace("-", "") if uid else "",)).fetchone()
                if not row:
                    raise drop_multipart.Rejected("Invalid flow.")
                flow_id, publication_uid, extensions, limit = row
                session = getattr(self, "refreshed_drop_token", session)
                length = int(self.headers.get("Content-Length", "0"))
                with TemporaryDirectory(prefix=".filedrop-", dir=data) as temporary:
                    source = Path(temporary) / "input"
                    with source.open("wb") as target:
                        name, size, proof, values = drop_multipart.read_form(
                            self.rfile, length, self.headers.get("Content-Type", ""), target, limit)
                    if not hmac.compare_digest(proof.encode(), accounts.form_token(session).encode()):
                        raise drop_multipart.Rejected("Invalid form token.")
                    validate_filename(name)
                    validate_upload((publication_uid, extensions, limit), name, size)
                    receipt = self.queue_submission(flow_id, name, size, values, source, session,
                                                    publication_uid=publication_uid)
            except drop_fields.FieldValidationError as error:
                return self.reply(error.upload_message, 400)
            except (ValueError, TypeError) as error:
                severity = getattr(error, "severity", None)
                if owner and severity:
                    pages.notify(owner["id"], severity, str(error))
                status = getattr(error, "status", 400)
                body = b"" if status == 401 else str(error).encode()
                return self.reply(body, status, "text/plain; charset=utf-8")
            except (sqlite3.Error, OSError):
                if owner:
                    pages.notify(owner["id"], "error", "Error uploading file.")
                return self.reply(b"Could not store the submission", 500, "text/plain; charset=utf-8")
            pages.notify(owner["id"], "success", "File uploaded for processing.")
            self.send_response(200)
            self.send_header("X-Noctiflux-Receipt", receipt)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def upload_raw(self):
            if self.headers.get("Content-Type") != "application/octet-stream":
                return self.send_error(415)
            try:
                length = int(self.headers.get("Content-Length", "-1"))
                if not 0 <= length <= drop_multipart.RAW_FILE_LIMIT:
                    return self.send_error(413)
                name = unquote(self.headers.get("X-Filename", ""))
                validate_filename(name)
                flow_id = int(self.headers.get("X-Flow", ""))
                raw_fields = self.headers.get("X-Fields", "")
                if len(raw_fields) > drop_fields.MAX_HEADER:
                    raise ValueError("FileDrop fields are too large")
                values = json.loads(unquote(raw_fields)) if raw_fields else {}
                with closing(db()) as con, con:
                    publication = con.execute("SELECT uid,extensions,max_bytes FROM drop_flows WHERE flow=?", (flow_id,)).fetchone()
                    if not publication:
                        return self.send_error(404)
                    if accounts.policy(con)["required"] and not self.user(con):
                        return self.send_error(401)
                    validate_upload(publication, name, length)
                    field_options(con, flow_id, values)
                with TemporaryDirectory(prefix=".filedrop-", dir=data) as temporary:
                    source = Path(temporary) / "input"
                    remaining = length
                    with source.open("wb") as target:
                        while remaining:
                            part = self.rfile.read(min(1024*1024, remaining))
                            if not part:
                                raise ValueError("Incomplete file")
                            target.write(part)
                            remaining -= len(part)
                    receipt = self.queue_submission(flow_id, name, length, values, source, accounts.cookie_token(self))
            except (ValueError, TypeError) as error:
                return self.reply(dict(error=str(error)), getattr(error, "status", 400))
            except (sqlite3.Error, OSError):
                return self.reply(dict(error="Could not store the submission"),503)
            return self.reply(dict(token=receipt), 201)

        def do_POST(self):
            local_sso_form = (self.path=="/auth/external" and self.origin()
                              and self.headers.get("Origin")=="null"
                              and self.headers.get("Sec-Fetch-Site")=="same-origin")
            if not self.allowed() and not local_sso_form:
                return self.send_error(403)
            if not self.portal_enabled():
                return self.send_error(404)
            if self.path=="/auth/external":
                with closing(db()) as con:
                    return drop_sso.start(self,con)
            if self.path == "/auth/logout":
                return self.logout("/auth/logout")
            if self.path.startswith("/cancel/"):
                key=self.path.rsplit("/",1)[-1]
                with closing(db()) as con, con:
                    con.execute("BEGIN IMMEDIATE")
                    who=self.user(con)
                    if not who or not con.execute('SELECT 1 FROM drop_owners WHERE job=? AND "user"=?',(key,who["id"])).fetchone():
                        return self.send_error(404)
                    if not con.execute("SELECT 1 FROM drop_submissions WHERE job=?", (key,)).fetchone():
                        return self.reply(dict(ok=True))
                    try:
                        queue_controls.apply(con,key,"cancel")
                    except ValueError as exc:
                        return self.reply(dict(error=str(exc)),409)
                    con.execute("DELETE FROM drop_submissions WHERE job=?",(key,))
                    con.commit()
                wake.set()
                return self.reply(dict(ok=True))
            if self.path in ("/auth/forms","/auth/forgot-password","/auth/register"):
                try:
                    length=int(self.headers.get("Content-Length","0"))
                    if self.headers.get_content_type()!="application/x-www-form-urlencoded" or not 0<length<=8192:
                        return self.send_error(400)
                    fields=parse_qs(self.rfile.read(length).decode(),keep_blank_values=True,max_num_fields=8)
                    nonce=accounts.cookie_token(self,"hf_login")
                    proof=fields.get("__RequestVerificationToken",[""])[0]
                    if not nonce or not hmac.compare_digest(proof.encode(),accounts.form_token(nonce).encode()):
                        return self.send_error(400)
                    email=fields.get("email",[""])[0].strip()
                    password=fields.get("password",[""])[0].strip()
                    with closing(db()) as con, con:
                        if not accounts.policy(con)["required"]:
                            return self.send_error(404)
                        if self.path == "/auth/forgot-password":
                            if forms_recovery.may_request(con,email,self.client_address[0]):
                                accounts.request_reset(con,email,self.origin(),native_email.send)
                            return self.reply(b"")
                        if not email or not password:
                            raise ValueError("Email or password is empty.")
                        if self.path == "/auth/register":
                            active=accounts.register(con,email,"",password,base_url=self.origin(),
                                                     send=native_email.send,captcha=fields.get("h-captcha-response",[""])[0],
                                                     address=self.client_address[0])
                            con.commit()
                            message = (b"Registration successful!\n\nYou can now log in using your account credentials."
                                       if active else b"")
                            return self.reply(message,content_type="text/plain")
                        token=self.sign_in(con,email,password)
                    return self.reply(b"",cookie=self.session_cookie("hf_drop",token))
                except ValueError as exc:
                    return self.reply(str(exc).encode(),400,"text/plain; charset=utf-8")
            if self.path == "/api/change-password":
                token = accounts.cookie_token(self)
                try:
                    with closing(db()) as con, con:
                        if not accounts.user(con, token):
                            return self.send_error(401)
                        length = int(self.headers.get("Content-Length", "0"))
                        if self.headers.get_content_type() != "application/x-www-form-urlencoded" or not 0 < length <= 8192:
                            return self.send_error(400)
                        fields = parse_qs(self.rfile.read(length).decode(), keep_blank_values=True, max_num_fields=8)
                        proof = fields.get("__RequestVerificationToken", [""])[0]
                        if not hmac.compare_digest(proof.encode(), accounts.form_token(token).encode()):
                            return self.send_error(400)
                        password = fields.get("newPassword", [""])[0]
                        accounts.change_password(con, token, fields.get("currentPassword", [""])[0], password, password)
                    return self.reply(b"", 200)
                except ValueError as exc:
                    message = str(exc)
                    return self.reply(message + "." if message == "Current password is incorrect" else message, 400)
            if self.path in ("/account/login","/account/register","/account/logout","/account/change-password"):
                try:
                    length=int(self.headers.get("Content-Length","0"))
                    if self.headers.get("Content-Type")!="application/json" or not 0<length<=8192:
                        return self.send_error(400)
                    obj=json.loads(self.rfile.read(length))
                    with closing(db()) as con, con:
                        if self.path.endswith("/change-password"):
                            token=accounts.change_password(con,accounts.cookie_token(self),obj["currentPassword"],
                                                           obj["newPassword"],obj["confirmPassword"])
                        elif self.path.endswith("/logout"):
                            accounts.forget(con, accounts.cookie_token(self))
                            token=""
                        else:
                            if not accounts.policy(con)["required"]:return self.send_error(404)
                            if self.path.endswith("/register"):
                                active=accounts.register(con,obj["email"],obj.get("name",""),obj["password"],
                                                         base_url=self.origin(),send=native_email.send,
                                                         captcha=obj.get("h-captcha-response"),address=self.client_address[0])
                                if not active:
                                    con.commit()
                                    return self.reply({"confirmationRequired":True},202)
                            token=self.sign_in(con,obj["email"],obj["password"])
                        con.commit()
                    self.send_response(204)
                    self.send_header("Set-Cookie",self.session_cookie("hf_drop",token,None if token else 0))
                    self.end_headers()
                    return
                except (ValueError,KeyError,TypeError,AttributeError) as exc:
                    return self.reply({"error":str(exc)},400)
            if self.path == "/download":
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 < length <= 128 or self.headers.get("Content-Type") != "application/x-www-form-urlencoded":
                        return self.send_error(400)
                    fields = parse_qs(self.rfile.read(length).decode("ascii"), max_num_fields=1)
                    return self.private_result(fields["token"][0])
                except (ValueError, KeyError, UnicodeError):
                    return self.send_error(400)
            if self.path == "/submit":
                return self.upload_raw()
            if match := re.fullmatch(r"/service/upload/([^/?]+)", self.path):
                return self.upload_form(match[1])
            return self.send_error(404)
    return Portal


def next_grant_delay(now=None):
    # The reference timer subtracts local DateTime ticks, including on clock-change days.
    now = (now or datetime.now()).replace(tzinfo=None)
    target = now.replace(minute=0,second=0,microsecond=0) + timedelta(hours=1)
    if target < now + timedelta(minutes=3):
        target += timedelta(hours=1)
    return math.ceil((target-now).total_seconds())


class PortalServer(ThreadingHTTPServer):
    allow_reuse_port = False

    def __init__(self, address):
        self.retired = threading.Event()
        super().__init__(address, None)

    def process_request_thread(self, request, address):
        if self.tls:
            try:
                request.settimeout(10)
                request = self.tls.wrap_socket(request, server_side=True)
                request.settimeout(None)
            except OSError:
                self.shutdown_request(request)
                return
        super().process_request_thread(request, address)


def bind_listener(number, *, desk_port=None):
    if number == desk_port:
        raise ValueError("The processing desk is already using this port")
    return PortalServer((os.environ.get("NOCTIFLUX_LISTEN", "127.0.0.1"), number))


class PortalService:
    def __init__(self, db, data, wake, *, reserved=None):
        self.db, self.data, self.wake = db, data, wake
        self.default_port = port()
        self.port_locked = native_media.in_docker()
        self.tls = drop_tls.context(data, generate=self.port_locked and not public_origin())
        self.stopped = threading.Event()
        self.lock = threading.Lock()
        with closing(db()) as con:
            number = self.selected_port(con)
        if reserved is not None and reserved.server_port != number:
            reserved.server_close()
            reserved = None
        self.listener = self.open_listener(number, reserved=reserved)
        threading.Thread(target=self.run_hourly_maintenance, name="filedrop-maintenance", daemon=True).start()

    @property
    def server_port(self):
        return self.listener.server_port

    @property
    def scheme(self):
        return self.listener.scheme

    def selected_port(self, con):
        if self.port_locked:
            return self.default_port
        custom, = con.execute("SELECT custom_port FROM drop_policy WHERE id=1").fetchone()
        return custom or self.default_port

    def open_listener(self, number, activate=None, *, reserved=None):
        server = reserved if reserved is not None else bind_listener(number)
        server.RequestHandlerClass = handler(self.db, self.data, self.wake)
        server.tls = self.tls
        server.scheme = "https" if self.tls else "http"
        def serve():
            if activate is None or activate.get():
                server.serve_forever()
        try:
            threading.Thread(target=serve, daemon=True).start()
        except BaseException:
            server.server_close()
            raise
        return server

    def configure(self, con, obj):
        if self.port_locked and "custom_port" in obj:
            raise ValueError("Set NOCTIFLUX_DROP_PORT to change the port in a container")
        with self.lock:
            if self.stopped.is_set():
                raise ValueError("FileDrop is shutting down")
            replacement = None
            activate = SimpleQueue()
            try:
                with con:
                    previous_port = self.selected_port(con)
                    accounts.configure(con, obj)
                    next_port = self.selected_port(con)
                    if next_port != previous_port and next_port != self.server_port:
                        try:
                            replacement = self.open_listener(next_port, activate)
                        except OSError as error:
                            raise ValueError(f"Could not listen on FileDrop port {next_port}: {error.strerror}") from error
            except BaseException:
                if replacement:
                    activate.put(False)
                    replacement.server_close()
                raise
            if replacement:
                previous = self.listener
                self.listener = replacement
                activate.put(True)
                self.retire(previous)

    @staticmethod
    def retire(listener):
        listener.retired.set()
        listener.shutdown()
        listener.server_close()

    def shutdown(self):
        with self.lock:
            self.stopped.set()
            self.listener.retired.set()
            self.listener.shutdown()

    def server_close(self):
        self.listener.server_close()

    def run_hourly_maintenance(self):
        while not self.stopped.wait(next_grant_delay()):
            try:
                drop_retention.sweep(self.db,self.data,now=time.time())
            except Exception:
                logging.getLogger(__name__).exception("Could not expire FileDrop files")
            try:
                with closing(self.db()) as con, con:
                    accounts.grant(con)
                    drop_events.expire(con, time.time())
            except Exception as exc:
                # A busy database is retried at the next pass. Anything else is reported, and the pass still returns.
                if (getattr(exc,"sqlite_errorcode",None) or 0) & 0xFF not in (sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED):
                    logging.getLogger(__name__).exception("Could not grant FileDrop tokens")


def start(db, data, wake, *, reserved=None):
    return PortalService(db, data, wake, reserved=reserved)
