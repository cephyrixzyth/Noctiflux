"""Optional standalone browser console for the Workshop compute service."""

from contextlib import closing
from datetime import datetime, timezone
from email.utils import format_datetime
from html import escape
from http.cookies import CookieError, SimpleCookie
import hmac
import json
from pathlib import Path
import re
from secrets import token_urlsafe
import sqlite3
from threading import BoundedSemaphore
import time
from urllib.parse import parse_qs, unquote, urlsplit
from uuid import UUID

from auth import MIN_ACCOUNT_PASSWORD, hash_password, new_password
from console_sessions import fingerprint
import workshop_catalog
import workshop_console_oidc
import workshop_db
import workshop_service
import forms_security
import page_style
import service_logs

COOKIE = "hf_workshop_session"
SESSION_SECONDS = 24 * 60 * 60
REMEMBER_SECONDS = 30 * SESSION_SECONDS
FORM_LIMIT = 4096
SESSION_ID = re.compile(r"[A-Za-z0-9_-]{43}")
PAGES = {
    "/": "Overview", "/processing": "Processing", "/upcoming": "Upcoming", "/recent": "Recent",
    "/uploads": "Uploads", "/create-task": "Create task", "/config": "Settings",
    "/config/global": "Service settings", "/log": "Service log",
}
LOG_LEVELS = ("Error", "Warning", "Info", "Debug")
ASSETS = {name: Path(__file__).with_name(name[1:]) for name in ("/workshop.js", "/workshop_console.js")}
PAGE_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                               "base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
}
STYLE = page_style.ROLES + """
:root{background:var(--bg);color:var(--text);font:15px/1.5 var(--sans)}
*{box-sizing:border-box}body{margin:0}header,main{max-width:78rem;margin:0 auto;padding:1.2rem 1.5rem}
[hidden]{display:none!important}
header{display:flex;gap:1rem;align-items:center;justify-content:space-between;flex-wrap:wrap}
.sign-out-actions{display:flex;align-items:center;gap:1rem;flex-wrap:wrap}
nav{display:flex;gap:.45rem;flex-wrap:wrap;align-items:center}a{color:var(--link)}a[aria-current=page]{color:var(--text)}
nav a,nav button{padding:.38rem .7rem;margin:0}nav a{border-radius:7px;color:var(--muted);text-decoration:none}nav a[aria-current=page]{background:var(--chip);box-shadow:inset 0 -2px var(--accent)}h1,h2,h3{line-height:1.2;margin-top:.6em}
header>strong{display:flex;align-items:center;gap:.7rem;letter-spacing:.02em;font-size:1.16rem}main{border-top:1px solid var(--line)}
.sign-in{max-width:34rem;margin:8vh auto;padding:1.8rem;border:1px solid var(--line);border-radius:1rem;background:var(--panel)}
label{display:block;margin:.75rem 0}input,select,textarea,button{font:inherit;color:inherit}
input:not([type=checkbox]),select,textarea,button{background:var(--chip);border:1px solid var(--line2);border-radius:.4rem;padding:.45rem .65rem}
input:not([type=checkbox]),select,textarea{display:block;margin:.25rem 0;width:min(100%,32rem)}
textarea{min-height:5rem}button{margin:.3rem .4rem .3rem 0;cursor:pointer}button:disabled{opacity:.55;cursor:default}
button[type=submit]{background:var(--accent);border-color:var(--accent);color:var(--accent-ink);font-weight:650}a:focus-visible,button:focus-visible,input:focus-visible{outline:3px solid var(--accent);outline-offset:2px}
[role=status]{color:var(--good)}[role=alert]{color:var(--bad)}pre{padding:1rem;background:var(--panel);border-radius:.5rem}
li+li{margin-top:.5rem}dt{font-weight:650}dd{margin-left:0}form section{padding:.25rem 0}
"""


def shell(title, body, *, browser=False):
    scripts = '<script defer src="/workshop.js"></script><script defer src="/workshop_console.js"></script>' if browser else ""
    return (f'<!doctype html><html lang="en"><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width, initial-scale=1">'
            f'<title>{escape(title)} · Noctiflux Workshop</title><style>{STYLE}</style>{scripts}<body>{body}</body></html>').encode()


def same_origin(handler):
    if handler.headers.get("Sec-Fetch-Site", "none") not in ("same-origin", "none"):
        return False
    origin = handler.headers.get("Origin")
    if not origin:
        return True
    try:
        address = urlsplit(origin)
    except ValueError:
        return False
    scheme = "https" if handler.headers.get("X-Forwarded-Proto", "").lower() == "https" else "http"
    return (address.scheme == scheme and bool(address.netloc)
            and address.netloc.casefold() == handler.headers.get("Host", "").casefold()
            and not (address.path or address.query or address.fragment or address.username))


def cookie(handler, token="", expires=None, *, secure=None):
    value = f"{COOKIE}={token}; Path=/; HttpOnly; SameSite=Lax"
    if secure is None:
        secure = handler.headers.get("X-Forwarded-Proto", "").lower() == "https"
    if secure:
        value += "; Secure"
    if expires is not None:
        value += "; Expires=" + format_datetime(datetime.fromtimestamp(expires, timezone.utc), usegmt=True)
    if not token:
        value += "; Max-Age=0"
    return value


def session_id(handler):
    try:
        cookies = SimpleCookie(handler.headers.get("Cookie", ""))
    except CookieError:
        return ""
    token = cookies[COOKIE].value if COOKIE in cookies else ""
    return fingerprint(token) if SESSION_ID.fullmatch(token) else ""


def uuid(value):
    try:
        return str(UUID(value))
    except (ValueError, TypeError, AttributeError):
        raise ValueError("Choose a valid Workshop item") from None


def initialize_schema(con):
    con.executescript("""
        CREATE TABLE IF NOT EXISTS workshop_console_owner(
            id INTEGER PRIMARY KEY, login VARCHAR(200) NOT NULL,
            salt VARCHAR(32) NOT NULL, digest VARCHAR(128) NOT NULL);
        CREATE TABLE IF NOT EXISTS workshop_console_sessions(
            session_id VARCHAR(64) PRIMARY KEY, expires DOUBLE PRECISION NOT NULL,
            policy VARCHAR(64) NOT NULL DEFAULT '');
    """)


class WorkshopServiceLogs(service_logs.Store):
    def format(self, record):
        # The browser receives service messages. Detailed tracebacks remain
        # in the process log where third-party diagnostics already go.
        return record.getMessage()


class Console:
    def __init__(self, store, subtitle_download, port):
        self.store = store
        self.subtitle_download = subtitle_download
        self.sign_in_slots = BoundedSemaphore(2)
        self.oidc = workshop_console_oidc.Provider.configured(port)
        self.policy = self.oidc.policy if self.oidc else ""
        with closing(store.connect()) as con, con:
            initialize_schema(con)
            if self.oidc:
                workshop_console_oidc.initialize_schema(con)
            workshop_db.write_lock(con)
            con.execute("DELETE FROM workshop_console_sessions WHERE policy<>? OR expires<=?", (self.policy, time.time()))
            if self.oidc:
                con.execute("DELETE FROM workshop_oidc_transactions WHERE policy<>? OR expires<=?",
                            (self.policy, time.time()))
            elif workshop_db.table_columns(con, "workshop_oidc_transactions"):
                con.execute("DELETE FROM workshop_oidc_transactions")
        self.logs = WorkshopServiceLogs(store.data, {**service_logs.DEFAULT, "level": "DEBUG"})
        workshop_console_oidc.LOG.setLevel("DEBUG")
        workshop_console_oidc.LOG.addHandler(self.logs)
        workshop_console_oidc.LOG.info("Workshop browser console started with %s sign-in.", "OIDC" if self.oidc else "Forms")
        if self.oidc and not self.oidc.base["group"]:
            workshop_console_oidc.LOG.warning("Nobody can sign in to the Workshop console. %s", workshop_console_oidc.NO_GROUP)

    def close(self):
        workshop_console_oidc.LOG.removeHandler(self.logs)
        self.logs.close()

    def owner(self, con):
        return con.execute("SELECT login,salt,digest FROM workshop_console_owner WHERE id=1").fetchone()

    def active(self, key):
        if not key:
            return False
        try:
            with closing(self.store.connect()) as con:
                return bool(con.execute(
                    "SELECT 1 FROM workshop_console_sessions WHERE session_id=? AND expires>? AND policy=?",
                    (key, time.time(), self.policy)
                ).fetchone())
        except (sqlite3.Error, workshop_db.DatabaseError):
            return False

    def redirect(self, handler, location, *, auth_cookie=None):
        headers = {"Location": location}
        if auth_cookie:
            headers["Set-Cookie"] = auth_cookie
        return handler.data_reply(b"", None, 302, headers=headers)

    def provider_redirect(self, handler, location, *cookies):
        handler.send_response(302)
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("Referrer-Policy", "no-referrer")
        handler.send_header("Content-Length", "0")
        for value in cookies:
            handler.send_header("Set-Cookie", value)
        handler.send_header("Location", location)
        handler.end_headers()

    def oidc_page(self, handler, title, message, *, state_cookie=None):
        body = (f'<main class="sign-in"><h1>Noctiflux Workshop</h1><h2>{escape(title)}</h2>'
                f'<p>{escape(message)}</p><a href="/login">Sign in with OpenID Connect</a></main>')
        headers = {**PAGE_HEADERS, "Referrer-Policy": "no-referrer"}
        if state_cookie:
            headers["Set-Cookie"] = state_cookie
        return handler.data_reply(shell(title, body), "text/html; charset=utf-8", 200, headers=headers)

    def oidc_begin(self, handler):
        if not self.oidc.base["group"]:
            return self.oidc_page(handler, "Sign-in unavailable", workshop_console_oidc.NO_GROUP)
        try:
            location, state = self.oidc.begin(handler, self.store)
        except workshop_console_oidc.FAILURES:
            workshop_console_oidc.LOG.warning("The Workshop could not start OpenID Connect sign-in.")
            return self.oidc_page(handler, "Sign-in unavailable", "Check the Workshop identity provider settings.")
        return self.provider_redirect(handler, location, state)

    def oidc_callback(self, handler):
        state = None
        try:
            cfg = self.oidc.config(handler)
            state = self.oidc.state_cookie(cfg)
            accepted = self.oidc.authenticate(handler, cfg, self.store)
        except workshop_console_oidc.FAILURES:
            workshop_console_oidc.LOG.warning("The Workshop could not verify the OpenID Connect sign-in.")
            accepted = False
        if not accepted:
            return self.oidc_page(handler, "Sign-in unsuccessful", "Your identity provider did not grant access.",
                                  state_cookie=state)
        with closing(self.store.connect()) as con, con:
            workshop_db.write_lock(con)
            token, _ = self.issue(con)
        return self.provider_redirect(handler, "/", state,
                                      cookie(handler, token, secure=cfg["callback"].startswith("https:")))

    def issue(self, con, remembered=False):
        token = token_urlsafe(32)
        now = time.time()
        expires = now + (REMEMBER_SECONDS if remembered else SESSION_SECONDS)
        con.execute("DELETE FROM workshop_console_sessions WHERE expires<=?", (now,))
        con.execute("INSERT INTO workshop_console_sessions(session_id,expires,policy) VALUES(?,?,?)",
                    (fingerprint(token), expires, self.policy))
        return token, expires

    def sign_in_page(self, handler, *, error="", code=200):
        with closing(self.store.connect()) as con:
            setup = not self.owner(con)
        label = "Create the Workshop owner" if setup else "Sign in"
        description = (f'<p>Choose a password with at least {MIN_ACCOUNT_PASSWORD} characters.</p>'
                       if setup else "")
        remember = ('<label><input type="checkbox" name="rememberMe"> Remember this browser</label>' if not setup else "")
        bootstrap = ('<label>Workshop worker key<input name="workerKey" type="password" autocomplete="off" '
                     'maxlength="512" required></label>'
                     if setup and getattr(handler.server, "workshop_external_listener", False) else "")
        alert = f'<p role="alert">{escape(error)}</p>' if error else ""
        password_purpose = "new-password" if setup else "current-password"
        body = f"""<main class="sign-in"><h1>Noctiflux Workshop</h1><h2>{label}</h2>{description}{alert}
        <form method="post" action="/login"><label>Username
        <input name="username" autocomplete="username" maxlength="100" required></label>
        <label>Password<input name="password" type="password" autocomplete="{password_purpose}" maxlength="512"
        {'minlength="' + str(MIN_ACCOUNT_PASSWORD) + '"' if setup else ''} required></label>
        {bootstrap}{remember}<button type="submit">{label}</button></form></main>"""
        return handler.data_reply(shell(label, body), "text/html; charset=utf-8", code, headers=PAGE_HEADERS)

    def sign_in(self, handler):
        if not same_origin(handler):
            return handler.send_error(403)
        if not self.sign_in_slots.acquire(blocking=False):
            return self.sign_in_page(handler, error="Try signing in again in a moment.", code=429)
        try:
            return self.check_form(handler)
        finally:
            self.sign_in_slots.release()

    def check_form(self, handler):
        if handler.headers.get_content_type() != "application/x-www-form-urlencoded":
            return self.sign_in_page(handler, error="Send the sign-in form.", code=400)
        try:
            form = parse_qs(b"".join(workshop_service.body_chunks(handler, FORM_LIMIT)).decode(), max_num_fields=8)
            name, = form.get("username", [""])
            password, = form.get("password", [""])
            key, = form.get("workerKey", [""])
        except (UnicodeError, ValueError):
            return self.sign_in_page(handler, error="Enter a username and password.", code=400)
        name = name.strip().lower()
        if not 0 < len(name) <= 200 or not name.isprintable() or not 0 < len(password) <= 512:
            return self.sign_in_page(handler, error="Enter a valid username and password.", code=400)
        rate_key = (self.store.data, "Workshop console", handler.client_address[0])
        limits = {"maxAttempts": forms_security.DEFAULT_ATTEMPTS, "lockoutMinutes": forms_security.DEFAULT_MINUTES}
        if forms_security.retry_after(rate_key):
            return self.sign_in_page(handler, error="Too many sign-in attempts. Try again later.")
        with closing(self.store.connect()) as con:
            prior = self.owner(con)
        if not prior and getattr(handler.server, "workshop_external_listener", False):
            configured = handler.server.workshop_worker_key.value
            if not configured or not hmac.compare_digest(key.encode(), configured.encode()):
                forms_security.finish(rate_key, False, limits)
                return self.sign_in_page(handler, error="Use the configured Workshop worker key to create the owner.", code=403)
        if prior:
            account, salt, expected = prior
            correct = hmac.compare_digest(hash_password(password, bytes.fromhex(salt)).hex(), expected)
            if not correct or name != account:
                forms_security.finish(rate_key, False, limits)
                return self.sign_in_page(handler, error="That username and password could not be verified.")
        elif len(password) < MIN_ACCOUNT_PASSWORD:
            return self.sign_in_page(handler, error="Choose a longer password.", code=400)
        else:
            salt, digest = new_password(password)

        if forms_security.finish(rate_key, True, limits):
            return self.sign_in_page(handler, error="Too many sign-in attempts. Try again later.")
        remembered = bool(prior and form.get("rememberMe", [""])[0].lower() in ("on", "true", "1"))
        # Lock the read and write together so a second first-run request cannot overwrite the owner.
        with closing(self.store.connect()) as con, con:
            workshop_db.write_lock(con)
            if self.owner(con) != prior:
                return self.sign_in_page(handler, error="The Workshop owner has been configured. Sign in again.", code=409)
            if not prior:
                con.execute("INSERT INTO workshop_console_owner VALUES(1,?,?,?)", (name, salt.hex(), digest.hex()))
            token, expires = self.issue(con, remembered)
        workshop_console_oidc.LOG.info("Workshop Forms sign-in completed for %s.", name)
        return self.redirect(handler, "/", auth_cookie=cookie(handler, token, expires if remembered else None))

    def sign_out(self, handler, *, identity_provider=True):
        if not same_origin(handler):
            return handler.send_error(403)
        key = session_id(handler)
        revoked = False
        if key:
            with closing(self.store.connect()) as con, con:
                workshop_db.write_lock(con)
                revoked = bool(con.execute("DELETE FROM workshop_console_sessions WHERE session_id=? AND policy=?",
                                           (key, self.policy)).rowcount)
        if revoked:
            workshop_console_oidc.LOG.info("Workshop browser session signed out.")
        if self.oidc:
            location = "/signed-out"
            if revoked and identity_provider:
                try:
                    location = self.oidc.logout_url(handler)
                except workshop_console_oidc.FAILURES:
                    workshop_console_oidc.LOG.warning("The Workshop could not start identity provider sign-out.")
            return self.provider_redirect(handler, location, cookie(handler, expires=0))
        return self.redirect(handler, "/login", auth_cookie=cookie(handler, expires=0))

    def page(self, handler, path):
        title = PAGES[path]
        links = "".join(f'<a href="{url}"{" aria-current=page" if url == path else ""}>{text}</a>'
                        for url, text in PAGES.items() if url != "/config/global")
        if self.oidc:
            sign_out = ('<div class="sign-out-actions"><form method="post" action="/logout/local">'
                        '<button type="submit">Sign out of the Workshop</button></form>'
                        '<a href="/logout">Sign out of identity provider</a></div>')
        else:
            sign_out = '<form method="post" action="/logout"><button type="submit">Sign out</button></form>'
        menu = f'<header><strong>{page_style.MARK}Noctiflux Workshop</strong><nav aria-label="Workshop">{links}</nav>{sign_out}</header>'
        body = (self.log_page(handler) if path == "/log" else
                f'<p id="error" role="status"></p><section id="workshop-panel" aria-label="{title}"></section>')
        display = f'{menu}<main data-workshop-live="{path}"><h1>{title}</h1>{body}</main>'
        return handler.data_reply(shell(title, display, browser=True), "text/html; charset=utf-8", 200,
                                  headers=PAGE_HEADERS)

    def log_page(self, handler):
        query = parse_qs(urlsplit(handler.path).query, max_num_fields=8)
        requested = query.get("logLevel", ["Info"])[0].title()
        level = requested if requested in LOG_LEVELS else "Info"
        options = "".join(f'<option{" selected" if value == level else ""}>{value}</option>' for value in LOG_LEVELS)
        rows = []
        for file in self.logs.catalog()[:8]:
            try:
                rows.extend(self.logs.search(file["id"], {"level": [level.upper()]})["entries"])
            except FileNotFoundError:
                continue
        rows = sorted(rows, key=lambda row: row["time"], reverse=True)[:service_logs.MAX_VIEW]
        contents = "\n".join(service_logs.formatted(row) for row in rows) or "No matching service messages."
        return (f'<form method="get" action="/log" id="workshop-log-filter"><label>Severity'
                f'<select name="logLevel">{options}</select></label><button type="submit">Apply</button></form>'
                f'<pre aria-label="Service log entries">{escape(contents)}</pre>')

    def handle(self, handler):
        path, _, _ = handler.path.partition("?")
        method = handler.command
        asset = method == "GET" and path in ASSETS
        download = method == "GET" and path.startswith("/workshop-upload/")
        event = method == "GET" and path == "/workshop-events"
        action = method == "POST" and path in ("/workshop-settings", "/workshop-upload")
        page = method == "GET" and path in PAGES
        provider_route = path in (workshop_console_oidc.CALLBACK, "/signed-out")
        navigation = (method == "GET" and "text/html" in handler.headers.get("Accept", "")
                      and not path.startswith(("/remote/", "/v1/", "/api/")) and path != "/sse")
        if not (asset or download or event or action or page or navigation or provider_route
                or path in ("/login", "/setup", "/logout", "/logout/local")):
            return False
        try:
            if asset:
                handler.data_reply(ASSETS[path].read_bytes(), "text/javascript; charset=utf-8", 200,
                                   headers={"X-Content-Type-Options": "nosniff"})
            elif path == "/login" and method == "GET":
                if self.oidc:
                    self.oidc_begin(handler)
                else:
                    self.sign_in_page(handler)
            elif path in ("/login", "/setup") and method == "POST":
                if self.oidc:
                    handler.send_error(405)
                else:
                    self.sign_in(handler)
            elif provider_route and method == "GET":
                if not self.oidc:
                    handler.send_error(404)
                elif path == "/signed-out":
                    self.oidc_page(handler, "Signed out", "This Workshop browser session has ended.")
                else:
                    self.oidc_callback(handler)
            elif path == "/logout" and method in ("GET", "POST"):
                self.sign_out(handler)
            elif path == "/logout/local" and method == "POST" and self.oidc:
                self.sign_out(handler, identity_provider=False)
            elif page or event or action or download or navigation:
                key = session_id(handler)
                if not self.active(key):
                    if page or navigation and not (event or download):
                        self.redirect(handler, "/login")
                    else:
                        handler.json_reply({"error": "Sign in to the Workshop."}, code=401)
                elif action and not same_origin(handler):
                    handler.json_reply({"error": "Open Workshop from its own address."}, code=403)
                elif page:
                    self.page(handler, path)
                else:
                    handler.workshop_session = key
                    if event:
                        handler.event_reply(self.store.event_batches())
                    elif action:
                        self.action(handler, path)
                    elif download:
                        self.download(handler, path)
                    else:
                        handler.send_error(404)
            else:
                handler.send_error(405)
        except ConnectionError:
            pass
        except (ValueError, TypeError, AttributeError) as error:
            handler.json_reply({"error": str(error) if isinstance(error, ValueError) else "Invalid Workshop request."},
                               code=400)
        except (sqlite3.Error, workshop_db.DatabaseError):
            handler.json_reply({"error": "Workshop database is unavailable."}, code=503)
        return True

    def download(self, handler, path):
        key = uuid(path.removeprefix("/workshop-upload/"))
        # Reuse the normal byte selection, receipt, and range handling.
        handler.path = f"/remote/download/{key}?format=noctiflux"
        return self.store.serve(handler, handler.server.workshop_upload_limit)

    def action(self, handler, path):
        store = self.store
        try:
            if path == "/workshop-upload":
                name = unquote(handler.headers.get("X-Filename", ""))
                if not name or len(name)>255 or any(ord(char)<32 for char in name):
                    raise ValueError("Enter a valid Workshop input file")
                result = store.receive(handler, handler.server.workshop_upload_limit, file_name=name,
                                       upload_agent="Workshop console")
                return handler.json_reply(result)
            obj = json.loads(b"".join(workshop_service.body_chunks(handler, workshop_service.MAX_REQUEST)))
            if not isinstance(obj, dict):
                raise ValueError("Expected a Workshop request object")
            action = obj.get("action")
            if action in ("reveal-worker-key", "save-worker-key"):
                worker_key = handler.server.workshop_worker_key
                if action == "save-worker-key":
                    worker_key.change(obj.get("key"))
                    workshop_console_oidc.LOG.info("Workshop worker API key changed.")
                    return handler.json_reply({"saved": True})
                return handler.json_reply({"key": worker_key.value})
            if action == "preview-translation":
                return store.run_translation_test(handler, obj.get("values"))
            if action == "submit":
                kind, title, inputs = workshop_catalog.manual(obj.get("kind"), obj.get("inputs"))
                label = obj.get("name")
                if not isinstance(label, str) or not label.strip():
                    label = title
                return handler.json_reply(store.queue(kind.casefold(), inputs, label.strip(), "Workshop console", manual=True),
                                          code=201)
            if action in ("result", "subtitle"):
                state = store.status(uuid(obj.get("id")))
                result = state and state.get("result")
                if not isinstance(result, dict) or state.get("status") != 2:
                    raise ValueError("This Workshop task has no completed result")
                if action == "result":
                    return handler.json_reply(result)
                content, name = self.subtitle_download(result, obj.get("track", 0))
                return handler.data_reply(content, "application/octet-stream", 200,
                                          headers={"Content-Disposition": f'attachment; filename="{name}"'})
            if "cancel" in obj:
                key = uuid(obj["cancel"])
                if not store.cancel(key):
                    return handler.json_reply({"error": "Task unavailable."}, code=404)
                return handler.json_reply({"id": key})
            return handler.json_reply(self.settings_action(action, obj))
        except workshop_service.UploadCapacityError:
            return handler.json_reply({"error": "Workshop upload storage is full."}, code=507)
        except workshop_service.RequestSizeError as error:
            return handler.json_reply({"error": str(error)}, code=413)
        except workshop_service.TaskDisabledError as error:
            return handler.json_reply({"error": str(error)}, code=403)

    def settings_action(self, action, obj):
        store = self.store
        actions = {
            "settings": store.settings,
            "save-task-settings": lambda: store.settings({"kind": obj.get("kind"), "values": obj.get("values")}),
            "queue-view": lambda: store.queue_view(obj.get("view", ""), obj.get("status", ""), obj.get("type", ""),
                                                   cursor=obj.get("cursor")),
            "dashboard": lambda: store.dashboard(obj.get("dateRange", ""), obj.get("taskType", ""), obj.get("status", "")),
            "service-options": store.service_options,
            "save-service-options": lambda: store.service_options(obj.get("values")),
            "upload-storage": lambda: store.upload_settings(cursor=obj.get("cursor")),
            "save-upload-storage": lambda: store.upload_settings({"maxUploadStorageGb": obj.get("maxUploadStorageGb")}),
            "delete-upload": lambda: store.delete_uploads(uuid(obj.get("id"))),
            "delete-all-uploads": store.delete_uploads,
            "providers": store.providers,
            "save-provider": lambda: store.providers(obj.get("provider")),
            "models": store.models,
            "install-model": lambda: store.models({"action": "install", "model": obj.get("model")}),
            "cancel-model": lambda: store.models({"action": "cancel", "model": obj.get("model")}),
            "task-details": lambda: store.task_details(uuid(obj.get("id"))),
        }
        if not isinstance(action, str) or action not in actions:
            raise ValueError("Choose a Workshop action")
        result = actions[action]()
        if result is None:
            raise ValueError("This Workshop item is unavailable")
        if isinstance(result, dict) and result.get("protected"):
            raise ValueError("An upload is used by a queued or running Workshop task")
        return result
