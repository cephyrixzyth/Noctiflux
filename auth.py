"""Optional local accounts.

Set NOCTIFLUX_ADMIN_PASSWORD on the first secured launch, and NOCTIFLUX_ADMIN_USER
to sign in with a name other than "admin".
"""
import argparse
import audit_log
import console_sessions
import console_permissions
import desk_claim
import desk_gate
import desk_visits
import walkthrough
import forms_security
import oidc_login
import getpass
import hashlib
import hmac
import os
import secrets
import sqlite3
import time
from email.errors import HeaderParseError
from email.headerregistry import Address
from html import escape
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import parse_qs

LOGIN = b"""<!doctype html><html lang="en"><meta charset="utf-8"><title>Noctiflux sign in</title>
<style>body{background:#171715;color:white;font:18px system-ui;max-width:24em;margin:10vh auto}label,input{display:block;margin:12px 0}input,button{padding:10px}</style>
<h1>Noctiflux</h1><form method="post" action="/login"><label>Username<input name="user" required autocomplete="username"></label>
<label>Password<input name="password" type="password" required autocomplete="current-password"></label><button>Sign in</button></form>
<p><a href="/forgot-password">Forgot password?</a></p></html>"""
LOCAL_ROLES = ("viewer", "operator", "admin")
MIN_ACCOUNT_PASSWORD = 12
LOGIN_FORM_LIMIT = 4096


def hash_password(password, salt):
    return hashlib.scrypt(password.encode(), salt=salt,n=2**14,r=8,p=1)


def new_password(password):
    salt = secrets.token_bytes(16)
    return salt, hash_password(password, salt)


def recovery_address(value):
    if not isinstance(value, str) or len(value) > 254 or any(ord(c) < 32 for c in value):
        raise ValueError("Enter a valid recovery email address")
    value = value.strip()
    if not value:
        return ""
    try:
        address = Address(addr_spec=value)
    except (HeaderParseError, ValueError):
        raise ValueError("Enter a valid recovery email address") from None
    if not address.username or not address.domain:
        raise ValueError("Enter a valid recovery email address")
    return address.addr_spec


def set_recovery_address(con, name, email):
    address = recovery_address(email)
    if not con.execute("SELECT 1 FROM users WHERE name=?", (name,)).fetchone():
        raise ValueError("Local account does not exist")
    prior = con.execute('SELECT email FROM forms_recovery_emails WHERE "user"=?', (name,)).fetchone()
    if address == (prior[0] if prior else ""):
        return
    try:
        if address:
            con.execute("""INSERT INTO forms_recovery_emails VALUES(?,?)
                ON CONFLICT("user") DO UPDATE SET email=excluded.email""", (name, address))
        else:
            con.execute('DELETE FROM forms_recovery_emails WHERE "user"=?', (name,))
    except sqlite3.IntegrityError:
        raise ValueError("That recovery address belongs to another account") from None
    con.execute('DELETE FROM forms_password_resets WHERE "user"=?', (name,))


def revoke_account_sessions(con, name, *, keep_session=None):
    con.execute('DELETE FROM sessions WHERE "user"=? AND id IS NOT ?', (name, keep_session))
    con.execute("DELETE FROM oidc_sessions WHERE account=?", (name,))
    con.execute('DELETE FROM forms_password_resets WHERE "user"=?', (name,))
    forms_security.clear(forms_security.scope(con, name))


def revoke_password_access(con, name, *, keep_session=None):
    revoke_account_sessions(con, name, keep_session=keep_session)


def replace_password(con, name, credentials, *, keep_session=None):
    con.execute("UPDATE users SET salt=?,digest=? WHERE name=?", (*credentials, name))
    revoke_password_access(con, name, keep_session=keep_session)


def account(con, name, password, role, *, email=None):
    if (not name.strip() or len(password) < MIN_ACCOUNT_PASSWORD
            or role not in LOCAL_ROLES and console_permissions.mask(role) is None):
        raise ValueError("Use a username and a password of at least twelve characters")
    salt, digest = new_password(password)
    con.execute("""INSERT INTO users(name,salt,digest,role) VALUES(?,?,?,?) ON CONFLICT(name) DO UPDATE
                  SET salt=excluded.salt,digest=excluded.digest,role=excluded.role""", (name,salt,digest,role))
    revoke_password_access(con, name)
    if email is not None:
        set_recovery_address(con, name, email)


def setup(con):
    con.executescript("""
        CREATE TABLE IF NOT EXISTS users(name TEXT PRIMARY KEY,salt BLOB,digest BLOB,role TEXT);
        CREATE TABLE IF NOT EXISTS sessions(id TEXT PRIMARY KEY,user TEXT,expires INTEGER);
        CREATE TABLE IF NOT EXISTS forms_recovery_emails(user TEXT PRIMARY KEY,email TEXT NOT NULL COLLATE NOCASE UNIQUE);
        CREATE TABLE IF NOT EXISTS forms_password_resets(
            digest TEXT PRIMARY KEY,user TEXT NOT NULL,email TEXT NOT NULL,expires REAL NOT NULL);
        CREATE INDEX IF NOT EXISTS forms_password_resets_user ON forms_password_resets(user);
        CREATE TABLE IF NOT EXISTS audit(stamp TEXT DEFAULT CURRENT_TIMESTAMP,user TEXT,action TEXT);
    """)
    oidc_login.setup(con)
    console_sessions.retire_with(con, "sessions")
    desk_visits.setup(con)
    walkthrough.setup(con)
    initial_account(con)


def initial_account(con):
    password = os.environ.get("NOCTIFLUX_ADMIN_PASSWORD")
    if password and not con.execute("SELECT 1 FROM users LIMIT 1").fetchone():
        import local_accounts

        chosen = os.environ.get("NOCTIFLUX_ADMIN_USER", "").strip() or "admin"
        try:
            name = local_accounts.account_name(chosen)
        except ValueError as error:
            raise ValueError(f"NOCTIFLUX_ADMIN_USER: {error}") from None
        account(con, name, password, "admin")


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def principal(con, handler):
    external=oidc_login.principal(con,handler)
    if external:
        return external
    if desk_claim.unclaimed(con):
        return ("local","admin") if desk_claim.admits(handler) else None
    cookies = SimpleCookie()
    cookies.load(handler.headers.get("Cookie",""))
    token = cookies.get("hf_session")
    if token:
        now = time.time()
        session = console_sessions.parse(con, token.value, now=now)
        if session is None:
            return None
        row = con.execute("""SELECT name,role FROM sessions JOIN users ON sessions.user=users.name
                             WHERE id=? AND expires>?""", (session.key, now)).fetchone()
        if row and desk_visits.still_valid(con, session.key, now, handler):
            console_sessions.renew(con, handler, "sessions", session, now, secure=desk_gate.secure(handler))
            handler.forms_session = handler.desk_session = session.key
            return row


def authorize(handler, con, write=False):
    actor = principal(con,handler)
    if not actor:
        if not write and handler.path=="/" and desk_claim.unclaimed(con):
            desk_claim.page(handler)
        elif not write and handler.path=="/":
            handler.reply(oidc_login.login_page(con, LOGIN),"text/html; charset=utf-8")
        else:
            handler.send_error(401)
        return False
    if not console_permissions.route_allowed(actor[1], handler.path, write):
        handler.send_error(403)
        return False
    if console_permissions.mask(actor[1]) is None and write and handler.path not in console_permissions.OWN_ACCOUNT and (actor[1]=="viewer" or actor[1]!="admin" and handler.path in ("/report-schedules","/smtp-settings","/api-settings","/docker-mods","/draftboard-settings","/system-maintenance","/backups","/backups/import","/workshop-settings","/media-connections","/settings","/libraries","/drop-settings","/tasks","/repository","/failures","/webhooks","/access-rules","/sign-in-settings","/recovery-emails","/oidc-settings")):
        handler.send_error(403)
        return False
    handler.actor = actor
    return True


def credentials(con, name):
    return con.execute("SELECT salt,digest FROM users WHERE name=?", (name,)).fetchone()


def password_matches(password, row):
    salt, expected = row or (bytes(16), bytes(64))
    verified = hmac.compare_digest(hash_password(password, salt), expected)
    return row is not None and verified


def change_password(con, name, session, data):
    current, password, confirm = (data.get(key) for key in ("current", "password", "confirmation"))
    if not all(isinstance(value, str) and len(value) <= 4096 for value in (current, password, confirm)):
        raise ValueError("Enter the current and new passwords")
    password, confirm = password.strip(), confirm.strip()
    if len(password) < MIN_ACCOUNT_PASSWORD or password != confirm:
        raise ValueError("Enter matching new passwords with at least twelve characters")
    con.execute("BEGIN IMMEDIATE")
    if not con.execute('SELECT 1 FROM sessions WHERE id=? AND "user"=? AND expires>?',
                       (session, name, time.time())).fetchone():
        raise ValueError("Sign in with a local account to change your password")
    if not password_matches(current, credentials(con, name)):
        raise ValueError("Current password is incorrect")
    replace_password(con, name, new_password(password), keep_session=session)


def log_sign_in(con, name, action, observe):
    if observe is None:
        con.execute('INSERT INTO audit("user",action) VALUES(?,?)', (name, action))
    else:
        observe(name, action)


def login_page(con, notice, location):
    page = oidc_login.login_page(con, LOGIN)
    page = page.replace(b"<form ", f'<p role="alert">{escape(notice)}</p><form '.encode(), 1)
    return page.replace(b'action="/login"', f'action="{escape(location if location != "/" else "/login")}"'.encode(), 1)


def reject_login(handler, con, name, wait, observe, *, known, left=None, minutes=0, location="/"):
    if known:
        with con:
            log_sign_in(con, name, "Sign-in blocked by lockout" if wait else "Sign-in failed", observe)
    headers = {"Cache-Control": "no-store"}
    if wait:
        headers["Retry-After"] = str(wait)
        notice = f"Too many failed tries. Try again in {forms_security.spoken(wait)}."
    elif left == 0:
        notice = f"That sign-in did not work. Sign-in is now paused for {forms_security.spoken(minutes * 60)}."
    else:
        notice = "That sign-in did not work."
        if left <= 3:
            notice += (f" {left} more failed {'try' if left == 1 else 'tries'} will pause sign-in"
                       f" for {forms_security.spoken(minutes * 60)}.")
    return handler.reply(login_page(con, notice, location), "text/html; charset=utf-8",
                         code=429 if wait else 401, headers=headers)


def login(handler, con, *, location="/", observe=None):
    size = int(handler.headers.get("Content-Length","0"))
    if not 0 < size <= LOGIN_FORM_LIMIT:
        return handler.send_error(400)
    form = parse_qs(handler.rfile.read(size).decode())
    name = form.get("user",[""])[0]
    password = form.get("password",[""])[0]
    row = credentials(con, name)
    options = forms_security.settings(con)
    # Unknown names are counted like real ones, so a pause does not reveal which accounts exist.
    key = forms_security.scope(con, name)
    origin = forms_security.address_scope(con, getattr(handler, "client_address", ("",))[0])

    def reject(wait=0):
        return reject_login(handler, con, name, wait, observe, known=row is not None, location=location,
                            left=forms_security.tries_left(key, options), minutes=options["lockoutMinutes"])

    if wait := max(forms_security.retry_after(key), forms_security.retry_after(origin)):
        return reject(wait)
    verified = password_matches(password, row)
    if row is not None:
        if not con.in_transaction:
            con.execute("BEGIN IMMEDIATE")
        current = credentials(con, name)
        if current != row:
            row = current
            verified = password_matches(password, current)
            if current is None:
                con.rollback()
    wait = forms_security.finish(key, verified, options)
    if not verified and not wait:
        forms_security.finish(origin, False, forms_security.address_limits(options))
    if wait or not verified:
        return reject(wait)
    open_session(handler, con, name, time.time(), location=location, observe=observe)


def open_session(handler, con, name, now, *, location="/", observe=None):
    token = secrets.token_urlsafe(32)
    session = console_sessions.issue(con, token, now)
    con.execute("DELETE FROM sessions WHERE expires<=?", (now,))
    con.execute("INSERT INTO sessions VALUES(?,?,?)", (session.key, name, session.deadline / 1000))
    desk_visits.opened(con, session.key, now, handler)
    log_sign_in(con, name, "sign in", observe)
    con.commit()
    redirect(handler,console_sessions.cookie(con, session, secure=desk_gate.secure(handler)),location=location)


def sign_in_observer(handler, con):
    def observe(name, action):
        role, = con.execute("SELECT role FROM users WHERE name=?", (name,)).fetchone()
        action = "Signed in" if action=="sign in" else action
        audit_log.observed(con,"Authentication",name,action,"Forms sign-in",name,role,handler.client_address[0])
    return observe


def login_with_audit(handler, con, *, location="/"):
    return login(handler,con,location=location,observe=sign_in_observer(handler,con))


def redirect(handler,cookie,*,location="/"):
    handler.send_response(303)
    handler.send_header("Set-Cookie",cookie)
    handler.send_header("Location",location)
    handler.end_headers()


def logout(handler,con):
    cookies = SimpleCookie()
    cookies.load(handler.headers.get("Cookie",""))
    if "hf_session" in cookies:
        session = console_sessions.parse(con, cookies["hf_session"].value)
        if session:
            con.execute("DELETE FROM oidc_sessions WHERE id=?", (session.key,))
            con.execute("DELETE FROM sessions WHERE id=?", (session.key,))
    con.commit()
    redirect(handler,"hf_session=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0")


if __name__ == "__main__":
    p=argparse.ArgumentParser()
    p.add_argument("name");p.add_argument("role",choices=LOCAL_ROLES)
    p.add_argument("--email",help="Recovery email address")
    a=p.parse_args()
    data=Path(os.environ.get("NOCTIFLUX_DATA",Path(__file__).resolve().parent/"data"))
    with sqlite3.connect(data/"queue.sqlite") as con:
        setup(con)
        account(con,a.name,getpass.getpass(),a.role,email=a.email)
