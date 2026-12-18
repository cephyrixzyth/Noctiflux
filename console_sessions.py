"""Shared lifetime and renewal for browser sessions."""

import hashlib
import hmac
import secrets
from typing import NamedTuple

import forms_security


class Session(NamedTuple):
    key: str
    token: str
    seconds: int | None
    deadline: int | None


def setup(con):
    con.execute("""CREATE TABLE IF NOT EXISTS console_session_lifetimes(
        session TEXT PRIMARY KEY, seconds INTEGER NOT NULL)""")
    con.execute("""CREATE TABLE IF NOT EXISTS console_session_signing(
        id INTEGER PRIMARY KEY CHECK(id=1), secret BLOB NOT NULL)""")
    con.execute("INSERT OR IGNORE INTO console_session_signing VALUES(1,?)", (secrets.token_bytes(32),))


def retirement_schema(table):
    return f"""CREATE TRIGGER retire_{table}_lifetime AFTER DELETE ON {table}
                 BEGIN DELETE FROM console_session_lifetimes WHERE session=OLD.id; END"""


def retire_with(con, table):
    con.execute(retirement_schema(table).replace("CREATE TRIGGER ", "CREATE TRIGGER IF NOT EXISTS ", 1))


def fingerprint(token):
    return hashlib.sha256(token.encode()).hexdigest()


def signature(con, payload):
    secret, = con.execute("SELECT secret FROM console_session_signing WHERE id=1").fetchone()
    return hmac.digest(secret, payload.encode(), "sha256").hex()


def issue(con, token, now, *, seconds=None):
    key = fingerprint(token)
    if seconds is None:
        seconds = forms_security.settings(con)["tokenExpiryMinutes"] * 60
    con.execute("INSERT INTO console_session_lifetimes VALUES(?,?)", (key, seconds))
    return Session(key, token, seconds, int(now * 1000) + seconds * 1000)


def signed_value(con, session):
    payload = f"{session.token}.{session.deadline}"
    return f"{payload}.{signature(con, payload)}"


def cookie(con, session, *, secure=False, same_site="Strict", name="hf_session", persistent=True):
    age = f"; Max-Age={session.seconds}" if persistent else ""
    return (f"{name}={signed_value(con, session)}; Path=/{age}; HttpOnly; SameSite={same_site}"
            + ("; Secure" if secure else ""))


def parse(con, value, *, now=None):
    token, separator, claims = value.partition(".")
    if not token:
        return None
    key = fingerprint(token)
    row = con.execute("SELECT seconds FROM console_session_lifetimes WHERE session=?", (key,)).fetchone()
    if row is None:
        return Session(key, token, None, None) if not separator else None
    deadline, separator, supplied = claims.partition(".")
    if not separator or not deadline.isascii() or not deadline.isdecimal() or len(deadline) > 16:
        return None
    stamp = int(deadline)
    if now is not None and stamp <= now * 1000:
        return None
    expected = signature(con, f"{token}.{deadline}")
    if not hmac.compare_digest(expected.encode(), supplied.encode()):
        return None
    return Session(key, token, row[0], stamp)


def renew(con, handler, table, session, now, *, secure=False, same_site="Strict",
          name="hf_session", persistent=True):
    if session.deadline is None or session.deadline - now * 1000 >= session.seconds * 500:
        return
    next_session = session._replace(deadline=int(now * 1000) + session.seconds * 1000)
    # A stale cookie retains its own signed deadline. Renewals only extend the
    # server-side bound for the shared session identifier.
    commit = not con.in_transaction
    expiry = next_session.deadline / 1000
    result = con.execute(f"UPDATE {table} SET expires=CASE WHEN expires>? THEN expires ELSE ? END WHERE id=? AND expires>?",
                         (expiry, expiry, session.key, now))
    if commit:
        con.commit()
    if result.rowcount:
        handler.refreshed_session_cookie = cookie(con, next_session, secure=secure, same_site=same_site,
                                                   name=name, persistent=persistent)
        return next_session
