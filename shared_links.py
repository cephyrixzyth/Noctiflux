"""Shared links: the pictures, films and other files of a search on the Explore page, for people without an account.

A link shows what its search finds at the moment. It can have a password and a last day. Without the originals,
visitors only get reduced copies of pictures, which carry no place or camera details.
"""
from contextlib import closing
import hashlib
import hmac
from html import escape
import json
import os
from pathlib import Path
import re
import secrets
import threading
import time
from urllib.parse import parse_qs, quote

import audit_log
import auth
import desk_gate
import explore
import forms_security
import page_style

STORAGE_SCHEMAS = (("shared_links", "CREATE TABLE IF NOT EXISTS shared_links(token TEXT PRIMARY KEY, document TEXT NOT NULL, created REAL NOT NULL)"),)
PREFIX = "/shared/"
PER_PAGE = 60
UNLOCKED = 12 * 3600
LARGE = 1920
# What a browser may show by itself. Everything else is only offered as a download.
SHOWN = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".gif": "image/gif", ".webp": "image/webp", ".avif": "image/avif", ".mp4": "video/mp4", ".m4v": "video/mp4",
         ".webm": "video/webm", ".mkv": "video/x-matroska", ".mov": "video/quicktime", ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".m4b": "audio/mp4", ".flac": "audio/flac",
         ".ogg": "audio/ogg", ".opus": "audio/ogg", ".oga": "audio/ogg", ".aac": "audio/aac", ".ogv": "video/ogg", ".wav": "audio/wav", ".pdf": "application/pdf"}
PLAIN = {"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow"}
_large = threading.BoundedSemaphore(2)
STYLE = page_style.ROLES + """
*{box-sizing:border-box}body{margin:0;padding:24px clamp(12px,4vw,48px);background:var(--bg);color:var(--text);font:15px/1.5 var(--sans)}
h1{margin:0 0 4px;font-size:26px;line-height:1.2;overflow-wrap:anywhere}p{margin:0 0 20px;color:var(--muted)}a{color:var(--link)}:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,210px),1fr));gap:14px;padding:0;margin:0;list-style:none}
.grid a{display:block;height:100%;border:1px solid var(--line);border-radius:10px;overflow:hidden;background:var(--panel);color:var(--text);text-decoration:none}
.grid img{display:block;width:100%;aspect-ratio:4/3;object-fit:contain;background:#0008}.grid span{display:block;padding:10px 12px;overflow-wrap:anywhere}.grid small{display:block;color:var(--muted)}
nav{display:flex;flex-wrap:wrap;gap:10px 20px;margin:20px 0}.big{display:block;max-width:100%;max-height:78vh;margin:0 auto;border-radius:8px}audio.big{width:min(100%,640px)}"""


def setup(con):
    for _, schema in STORAGE_SCHEMAS:
        con.execute(schema)


def open_link(con, token):
    row = con.execute("SELECT document FROM shared_links WHERE token=?", (token,)).fetchone()
    if row is None:
        return None
    link = json.loads(row[0])
    return None if link["ends"] and link["ends"] < time.time() else link


# For the administrator

def details(con):
    rows = con.execute("SELECT token,document,created FROM shared_links ORDER BY created DESC").fetchall()
    result = []
    for token, document, created in rows:
        link = json.loads(document)
        result.append({"token": token, "path": PREFIX + token, "created": created, "password": bool(link["password"]), **{key: link[key] for key in ("name", "ends", "originals", "search")}})
    return {"links": result}


def act(con, obj, actor, ip):
    action = obj.get("action")
    if action == "remove":
        with con:
            row = con.execute("SELECT document FROM shared_links WHERE token=?", (str(obj.get("token")),)).fetchone()
            if row:
                con.execute("DELETE FROM shared_links WHERE token=?", (obj["token"],))
                audit_log.observed(con, "System", "shared-links", "Removed", json.loads(row[0])["name"], *actor, ip)
        return details(con)
    if action != "create":
        raise ValueError("Unknown action")
    name, password, days, originals = obj.get("name"), obj.get("password", ""), obj.get("days"), obj.get("originals", False)
    if not isinstance(name, str) or not 0 < len(name.strip()) <= 120 or not name.isprintable():
        raise ValueError("Enter a name for the link")
    if not isinstance(password, str) or len(password) > 200 or 0 < len(password) < 6:
        raise ValueError("Use a password of at least 6 characters, or none")
    if days is not None and (type(days) is not int or not 1 <= days <= 3650) or type(originals) is not bool:
        raise ValueError("Choose for how many days the link works")
    search = explore.read_search(obj.get("search"), dict(con.execute("SELECT id,name FROM libraries").fetchall()))
    wanted = obj["search"].get("libraries", [])
    if len(search["libraries"]) != len(set(wanted)):
        raise ValueError("This library is gone")
    salt, digest = auth.new_password(password) if password else (b"", b"")
    link = {"name": name.strip(), "search": search, "originals": originals, "ends": time.time() + days * 86400 if days else None,
            "password": [salt.hex(), digest.hex()] if password else None, "key": secrets.token_hex(32)}
    token = secrets.token_urlsafe(24)
    with con:
        con.execute("INSERT INTO shared_links VALUES(?,?,?)", (token, json.dumps(link), time.time()))
        audit_log.observed(con, "System", "shared-links", "Added", link["name"], *actor, ip)
    return {**details(con), "path": PREFIX + token}


# For visitors

def handles(path):
    return path.startswith(PREFIX)


def redacted(path):
    return PREFIX + "[redacted]" + "".join(path.removeprefix(PREFIX).partition("/")[1:]) if handles(path) else path


def _seal(link, until):
    return hmac.new(bytes.fromhex(link["key"]), str(until).encode(), hashlib.sha256).hexdigest()


def _unlocked(handler, link):
    if not link["password"]:
        return True
    for part in handler.headers.get("Cookie", "").split(";"):
        name, _, value = part.strip().partition("=")
        until, _, seal = value.partition(".")
        if name == "noctiflux_shared" and until.isascii() and until.isdigit() and len(until) < 12 and int(until) > time.time() and seal.isascii() and hmac.compare_digest(seal, _seal(link, until)):
            return True
    return False


def _page(handler, title, body, code=200, headers=None):
    text = f"""<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{escape(title)}</title><style>{STYLE}</style>{body}</html>"""
    return handler.reply(text.encode(), "text/html; charset=utf-8", code=code, headers={**PLAIN, **(headers or {})})


def _ask(handler, token, notice="", code=200, headers=None):
    alert = f'<p role="alert">{escape(notice)}</p>' if notice else ""
    page = page_style.card("Shared files", f"""{alert}<form method="post" action="{PREFIX}{token}"><label>Password
<input name="password" type="password" required autofocus maxlength="200" autocomplete="off"></label><button>Open</button></form>""")
    return handler.reply(page.encode(), "text/html; charset=utf-8", code=code, headers={**PLAIN, **(headers or {})})


def _size(value):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1000 or unit == "TB":
            return f"{value:.0f} {unit}" if unit in ("B", "KB") else f"{value:.1f} {unit}"
        value /= 1000


def _found(con, data, link, *, id_=None, offset=0, limit=PER_PAGE):
    """(count, files) of the search, or only the one file when the search still finds it."""
    names = dict(con.execute("SELECT id,name FROM libraries").fetchall())
    # A library that was removed since must not turn into "all libraries".
    if link["search"]["libraries"] and not set(link["search"]["libraries"]) <= set(names):
        return 0, []
    test, values = explore.where(link["search"], time.time())
    if not link["originals"]:
        test += " AND f.kind='image'"
    order = explore.ORDERS[link["search"]["order"]]
    with closing(explore.ready(explore.index(data))) as found:
        if id_ is not None:
            row = found.execute(f"SELECT {explore.COLUMNS} FROM files f WHERE {test} AND f.id=:wanted", {**values, "wanted": id_}).fetchone()
            return None, [explore.shown(row, names)] if row else []
        count = found.execute(f"SELECT COUNT(*) FROM files f WHERE {test}", values).fetchone()[0]
        return count, [explore.shown(row, names) for row in found.execute(f"SELECT {explore.COLUMNS} FROM files f WHERE {test} ORDER BY {order},f.id LIMIT {int(limit)} OFFSET {int(offset)}", values)]


def _path(con, file):
    root = Path(con.execute("SELECT path FROM libraries WHERE id=?", (file["library"],)).fetchone()[0]).resolve(strict=True)
    path = Path(root, *file["path"].split("/")).resolve(strict=True)
    if not path.is_relative_to(root) or not path.is_file():
        raise OSError("outside of the library")
    return path


def _list(handler, con, data, link, base, page):
    count, files = _found(con, data, link, offset=(page - 1) * PER_PAGE)
    items = []
    for file in files:
        name = file["path"].rpartition("/")[2]
        look = f'<img src="{base}/small/{file["id"]}" alt="" loading="lazy">' if file["kind"] in ("image", "video") else ""
        items.append(f'<li><a href="{base}/view/{file["id"]}">{look}<span>{escape(name)}<small>{_size(file["bytes"])}</small></span></a></li>')
    pages = -(-count // PER_PAGE)
    steps = "".join(f'<a href="{base}?page={number}" rel="{rel}">{text}</a>' for number, rel, text in ((page - 1, "prev", "Earlier files"), (page + 1, "next", "More files")) if 0 < number <= pages and number != page)
    title = escape(link["name"])
    return _page(handler, link["name"], f'<h1>{title}</h1><p>{count:,} file{"" if count == 1 else "s"}{f", page {page} of {pages}" if pages > 1 else ""}</p><ul class="grid">{"".join(items)}</ul><nav aria-label="Pages">{steps}</nav>')


def _view(handler, link, base, file):
    id_, name = file["id"], file["path"].rpartition("/")[2]
    source, suffix = f"{base}/file/{id_}", "." + name.rpartition(".")[2].lower()
    if file["kind"] == "image":
        body = f'<img class="big" src="{base}/large/{id_}" alt="{escape(name)}">'
    elif file["kind"] == "video" and suffix in SHOWN:
        body = f'<video class="big" controls preload="metadata" poster="{base}/small/{id_}" src="{source}"></video>'
    elif file["kind"] == "audio" and suffix in SHOWN:
        body = f'<audio class="big" controls preload="metadata" src="{source}"></audio>'
    else:
        body = "<p>There is no preview of this file.</p>"
    download = f'<a href="{source}?download=1">Download the original ({_size(file["bytes"])})</a>' if link["originals"] else ""
    return _page(handler, name, f'<nav><a href="{base}">All files</a>{download}</nav><h1>{escape(name)}</h1>{body}')


def send_file(handler, path, download):
    name, kind = path.name, SHOWN.get(path.suffix.lower())
    with path.open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        start, end = 0, size - 1
        selected = re.fullmatch(r"bytes=(\d{0,18})-(\d{0,18})", handler.headers.get("Range", ""))
        if selected and selected[0] != "bytes=-" and size:
            left, right = selected.groups()
            start = int(left) if left else max(0, size - int(right))
            end = min(end, int(right)) if left and right else end
            if start > end:
                return handler.reply(b"", kind=None, code=416, headers={"Content-Range": f"bytes */{size}"})
        else:
            selected = None
        handler.send_response(206 if selected else 200)
        inline = kind and not download
        handler.send_header("Content-Type", kind if inline else "application/octet-stream")
        handler.send_header("Content-Disposition", ("inline" if inline else "attachment") + "; filename*=UTF-8''" + quote(name, safe=""))
        handler.send_header("Accept-Ranges", "bytes")
        for header, value in {**PLAIN, "Cache-Control": "private, no-cache"}.items():
            handler.send_header(header, value)
        if selected:
            handler.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        length = end - start + 1
        handler.send_header("Content-Length", str(length))
        handler.end_headers()
        stream.seek(start)
        try:
            while length > 0 and (block := stream.read(min(length, 1024 * 1024))):
                handler.wfile.write(block)
                length -= len(block)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            handler.close_connection = True


def serve(handler, con, data):
    path, _, query = handler.path.partition("?")
    token, _, rest = path.removeprefix(PREFIX).partition("/")
    link = open_link(con, token) if re.fullmatch(r"[A-Za-z0-9_-]{32}", token) else None
    if link is None:
        return _page(handler, "Shared files", "<h1>This link does not work</h1><p>It has ended or was removed. Ask for a new one.</p>", code=404)
    base = PREFIX + token
    if handler.command == "POST":
        return _open(handler, con, link, token)
    if not _unlocked(handler, link):
        return _ask(handler, token) if not rest else handler.send_error(403)
    query = parse_qs(query, max_num_fields=4)
    if not rest:
        page = query.get("page", ["1"])[0]
        return _list(handler, con, data, link, base, int(page) if page.isascii() and page.isdigit() and 0 < len(page) < 7 and int(page) else 1)
    action, _, number = rest.partition("/")
    file = (_found(con, data, link, id_=int(number))[1] or [None])[0] if number.isascii() and number.isdigit() and len(number) < 16 else None
    if file is None or action not in ("view", "small", "large", "file") or action == "file" and not link["originals"]:
        return handler.send_error(404)
    if action == "view":
        return _view(handler, link, base, file)
    try:
        source = _path(con, file)
        con.rollback()
        if action == "file":
            return send_file(handler, source, "download" in query)
        if action == "small":
            raw = explore.picture(con, data, file["id"])
        else:
            with _large:
                raw = explore.small_picture(source, file["kind"], file["facts"], LARGE)
    except (OSError, ValueError):
        return handler.send_error(404)
    return handler.reply(raw, "image/jpeg", headers={**PLAIN, "Cache-Control": "private, max-age=3600"}) if raw else handler.send_error(404)


def _open(handler, con, link, token):
    """Check the password of a link. Wrong ones count like those of the sign-in."""
    if not link["password"]:
        return handler.reply(b"", kind=None, code=303, headers={**PLAIN, "Location": PREFIX + token})
    try:
        size = int(handler.headers.get("Content-Length", ""))
    except ValueError:
        size = 0
    if not 0 < size <= 4096:
        return handler.send_error(400)
    password = parse_qs(handler.rfile.read(size).decode("utf-8", "replace"), keep_blank_values=True, max_num_fields=4).get("password", [""])[0]
    options = forms_security.settings(con)
    con.rollback()
    keys = ((forms_security.scope(con, ("shared", token, handler.client_address[0])), options), (forms_security.address_scope(con, handler.client_address[0]), forms_security.address_limits(options)))
    wait = max(forms_security.retry_after(key) for key, _ in keys)
    if not wait:
        salt, digest = (bytes.fromhex(value) for value in link["password"])
        right = len(password) <= 200 and hmac.compare_digest(auth.hash_password(password, salt), digest)
        # A right password of a link must not clear what the address did at the sign-in.
        wait = max(forms_security.finish(key, right, limits) for key, limits in (keys[:1] if right else keys))
        if right and not wait:
            until = int(time.time()) + UNLOCKED
            secure = "; Secure" if desk_gate.secure(handler) else ""
            return handler.reply(b"", kind=None, code=303, headers={**PLAIN, "Location": PREFIX + token,
                                 "Set-Cookie": f"noctiflux_shared={until}.{_seal(link, until)}; Path={PREFIX}{token}; HttpOnly; SameSite=Lax; Max-Age={UNLOCKED}{secure}"})
    if wait:
        return _ask(handler, token, f"Too many attempts. Try again in {forms_security.spoken(wait)}.", code=429, headers={"Retry-After": str(wait)})
    return _ask(handler, token, "This password is not right.", code=401)
