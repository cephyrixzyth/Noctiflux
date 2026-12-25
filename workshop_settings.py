"""Server-wide compute connection settings and per-job snapshots."""
from contextlib import contextmanager
from contextvars import ContextVar
import os
from urllib.parse import urlsplit

import audit_log

active_settings = ContextVar("workshop_connection", default=None)
active_job = ContextVar("workshop_job", default=None)


def setup(con):
    con.execute("""CREATE TABLE IF NOT EXISTS workshop_settings(
        id INTEGER PRIMARY KEY CHECK(id=1), url TEXT NOT NULL, token TEXT NOT NULL)""")


def environment():
    return {"url": os.getenv("NOCTIFLUX_COMPUTE_URL",""), "token": os.getenv("NOCTIFLUX_COMPUTE_TOKEN","")}


def connection(con):
    stored = con.execute("SELECT url,token FROM workshop_settings WHERE id=1").fetchone()
    return dict(zip(("url","token"),stored)) if stored else None


def resolved(con):
    return connection(con) or environment()


def current():
    value = active_settings.get()
    return environment() if value is None else value


@contextmanager
def using(value, name=None, agent=None, cancelled=None):
    marker = active_settings.set(value)
    job = active_job.set((name,agent,cancelled) if value is not None else None)
    try:
        yield
    finally:
        active_job.reset(job)
        active_settings.reset(marker)


def validate(url):
    if not isinstance(url,str) or len(url)>2000 or any(ord(c)<33 for c in url):
        raise ValueError("Enter a valid Workshop URL")
    parts = urlsplit(url)
    if not parts.hostname or parts.username is not None or parts.password is not None or parts.query or parts.fragment:
        raise ValueError("Enter a Workshop URL without credentials, query parameters or fragments")
    if parts.scheme != "https" and not (parts.scheme == "http" and parts.hostname in ("127.0.0.1","localhost","::1")):
        raise ValueError("Use an HTTPS Workshop URL or a loopback HTTP tunnel")
    if parts.port == 0:
        raise ValueError("Enter a valid Workshop port")
    return parts


def origin(url):
    if not url:
        return None
    parts = validate(url)
    return parts.scheme,parts.hostname,parts.port or (443 if parts.scheme=="https" else 80)


def view(con):
    saved = connection(con)
    values = saved if saved is not None else environment()
    return {"url":values["url"],"hasKey":bool(values["token"]),"environment":saved is None}


def save(con, body, actor, ip):
    with con:
        con.execute("BEGIN IMMEDIATE")
        existing = connection(con)
        if body.get("reset") is True:
            if existing is None:
                return view(con)
            con.execute("DELETE FROM workshop_settings WHERE id=1")
        else:
            raw = body.get("url")
            if not isinstance(raw,str):
                raise ValueError("Enter a Workshop URL or leave it empty to disconnect")
            url = raw.strip()
            previous = existing if existing is not None else environment()
            key = body.get("key","")
            if not isinstance(key,str) or len(key)>512 or any(ord(c)<33 or ord(c)>126 for c in key):
                raise ValueError("Enter a Workshop key without spaces")
            if url:
                target = origin(url)
                try:
                    same_origin = target == origin(previous["url"])
                except ValueError:
                    same_origin = False
                key = key or (previous["token"] if same_origin else "")
                if not key:
                    raise ValueError("Enter a key for this Workshop server")
            else:
                key = ""
            if existing == {"url":url,"token":key}:
                return view(con)
            con.execute("""INSERT INTO workshop_settings VALUES(1,?,?) ON CONFLICT(id)
                DO UPDATE SET url=excluded.url,token=excluded.token""", (url,key))
        audit_log.observed(con,"Workshop","connection","Updated","Connection",*actor,ip)
    return view(con)
