#!/usr/bin/env python3
"""Control a Noctiflux server from a terminal or a script, through its signed API.

It needs Python 3.9 or newer and nothing else. Turn on the API in Settings, then run: noctiflux_cli.py setup
"""
import argparse
import getpass
import hashlib
import hmac
import json
import os
from pathlib import Path
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
import uuid

STATES = ("queued", "processing", "done", "failed", "on_hold", "disabled", "out_of_schedule")


class Problem(Exception):
    pass


class Still(HTTPRedirectHandler):
    """A signed request is never sent on to another address."""

    def redirect_request(self, *_):
        return None


def settings_path():
    base = os.environ.get("APPDATA") if os.name == "nt" else os.environ.get("XDG_CONFIG_HOME")
    return Path(base or Path.home() / ".config") / "noctiflux" / "command-line.json"


def settings():
    saved = {}
    try:
        saved = json.loads(settings_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    address, token = os.environ.get("NOCTIFLUX_URL") or saved.get("address"), os.environ.get("NOCTIFLUX_API_TOKEN") or saved.get("token")
    if not address or not token:
        raise Problem("Run the setup command first, or set NOCTIFLUX_URL and NOCTIFLUX_API_TOKEN.")
    return address.rstrip("/"), token


def request(method, path, body=None, *, account=None):
    address, token = account or settings()
    raw = json.dumps(body).encode() if body is not None else b""
    stamp, nonce, plain = str(int(time.time())), uuid.uuid4().hex, path.partition("?")[0]
    signed = ":".join([method, plain, stamp, nonce, hashlib.sha256(raw).hexdigest() if raw else ""])
    headers = {"X-Timestamp": stamp, "X-Nonce": nonce, "X-Signature": hmac.new(token.encode(), signed.encode(), hashlib.sha256).hexdigest(), "Content-Type": "application/json"}
    try:
        with build_opener(Still).open(Request(address + quote(path, safe="/?&=%+-._~"), raw or None, headers, method=method), timeout=120) as answer:
            text, kind = answer.read().decode("utf-8", "replace"), answer.headers.get("Content-Type", "")
    except HTTPError as error:
        text = error.read().decode("utf-8", "replace")
        try:
            text = json.loads(text)["error"]
        except (ValueError, KeyError, TypeError):
            pass
        raise Problem(f"{text.strip() or 'The server refused'} ({error.code})") from None
    except (URLError, OSError) as error:
        raise Problem(f"The server cannot be reached: {getattr(error, 'reason', error)}") from None
    return json.loads(text) if text and "json" in kind else text


def one(path, wanted, what):
    rows = request("GET", path)
    found = [row for row in rows if row["id"] == wanted] or [row for row in rows if row["name"].casefold() == wanted.casefold()]
    if len(found) != 1:
        raise Problem(f"There is no {what} named {wanted}." if not found else f"More than one {what} is named {wanted}. Use its id.")
    return found[0]["id"]


def size(value):
    value = float(value or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1000 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1000


def plain(value):
    """File names can hold control characters, which a terminal would obey."""
    return "".join(char if char.isprintable() else "?" for char in str(value))


def table(rows):
    rows = [[plain(cell) for cell in row] for row in rows]
    widths = [max(len(row[column]) for row in rows) for column in range(len(rows[0]))] if rows else []
    for row in rows:
        print("  ".join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip())


def setup(options):
    address = (options.address or input("Address of the server, such as http://nas:8787: ")).strip().rstrip("/")
    parts = urlsplit(address)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise Problem("Enter an address that starts with http:// or https://")
    token = getpass.getpass("API token: ").strip() if sys.stdin.isatty() else sys.stdin.readline().strip()
    request("GET", "/api/files/counts", account=(address, token))
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fresh = path.with_name(path.name + ".new")
    fresh.unlink(missing_ok=True)
    with os.fdopen(os.open(fresh, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as file:
        json.dump({"address": address, "token": token}, file)
    os.replace(fresh, path)
    print(f"Connected. Saved in {path}")


def status(options):
    counts, pause = request("GET", "/api/files/counts"), request("GET", "/api/system/pause")
    if options.json:
        return {"files": counts, "pause": pause}
    table([[name.replace("_", " "), count] for name, count in counts.items() if count] or [["No files yet"]])
    if pause["paused"]:
        print("Processing is paused" + (f" until {pause['until']}" if pause["until"] else ""))


def files(options):
    query = {key: value for key, value in (("status", options.status), ("search", options.search), ("limit", options.limit)) if value}
    found = request("GET", "/api/files?" + urlencode(query))
    if options.json:
        return found
    table([[row["id"], row["status"], size(row.get("original_bytes")), row["name"]] for row in found["files"]])
    if found["total"] > len(found["files"]):
        print(f"{len(found['files'])} of {found['total']} files. Use --limit for more.")


def search(options):
    found = request("POST", "/api/explore", {"text": " ".join(options.words)})
    if options.json:
        return found
    table([[row["libraryName"], size(row["bytes"]), row["path"]] for row in found["files"]])
    print(f"{found['count']} files")


def add(options):
    paths = [path if "://" in path or options.as_is else os.path.abspath(path) for path in options.paths]
    request("POST", "/api/files", {"paths": paths, "blueprint": one("/api/blueprints", options.blueprint, "blueprint")})
    print(f"{len(paths)} queued")


def names(options):
    found = request("GET", "/api/" + options.command)
    if options.json:
        return found
    table([[row["id"], "on" if row.get("enabled") else "off", row["name"], row.get("path") or row.get("kind") or ""] for row in found])


def scan(options):
    request("POST", "/api/libraries/rescan", {"ids": [one("/api/libraries", name, "library") for name in options.libraries]} if options.libraries else None)
    print("Looking for new files")


def on_files(options):
    action = {"retry": "reprocess"}.get(options.command, options.command)
    request("POST", "/api/files/" + action, {"ids": options.ids})
    print("Done")


def log(options):
    print("".join(char if char.isprintable() or char in "\n\t" else "?" for char in str(request("GET", f"/api/files/{options.id}/log"))))


def pause(options):
    request("POST", "/api/system/pause", {"minutes": options.minutes} if options.minutes else {})
    print("Paused")


def resume(options):
    request("POST", "/api/system/resume")
    print("Processing continues")


def wait(options):
    """Until these files are finished. The exit code is 1 when one of them failed."""
    end = time.monotonic() + options.timeout * 60 if options.timeout else None
    while True:
        rows = request("POST", "/api/files/lookup", {"ids": options.ids})
        if len(rows) < len(set(options.ids)):
            raise Problem("One of these files is not known.")
        open_ = [row for row in rows if row["status"] not in ("done", "failed")]
        if not open_:
            table([[row["id"], row["status"]] for row in rows])
            return 1 if any(row["status"] == "failed" for row in rows) else 0
        if end and time.monotonic() > end:
            raise Problem(f"{len(open_)} files are not finished yet.")
        time.sleep(3)


def api(options):
    answer = request(options.method.upper(), options.path if options.path.startswith("/api/") else "/api/" + options.path.lstrip("/"), json.loads(options.body) if options.body else None)
    print(json.dumps(answer, indent=2, ensure_ascii=False) if not isinstance(answer, str) else answer)


def arguments():
    parser = argparse.ArgumentParser(description=__doc__.partition("\n")[0], epilog="Every command that shows a list takes --json for scripts.")
    commands = parser.add_subparsers(dest="command", required=True, metavar="command")

    def command(name, what, run, listing=False):
        entry = commands.add_parser(name, help=what, description=what)
        entry.set_defaults(run=run, json=False)
        if listing:
            entry.add_argument("--json", action="store_true", help="print JSON")
        return entry

    command("setup", "Save the address and the API token of a server", setup).add_argument("address", nargs="?")
    command("status", "What is waiting, running and finished", status, True)
    entry = command("files", "The files of the queue, with their ids", files, True)
    entry.add_argument("--status", choices=STATES)
    entry.add_argument("--search", help="part of the path")
    entry.add_argument("--limit", type=int, default=50)
    command("search", "Search the libraries on the Explore page", search, True).add_argument("words", nargs="*")
    entry = command("add", "Queue files for a blueprint", add)
    entry.add_argument("paths", nargs="+", help="paths as the server sees them")
    entry.add_argument("--blueprint", "-b", required=True, help="name or id")
    entry.add_argument("--as-is", action="store_true", help="do not turn the paths into full paths of this computer")
    command("blueprints", "The blueprints", names, True)
    command("libraries", "The libraries", names, True)
    command("scan", "Look for new files now", scan).add_argument("libraries", nargs="*", help="names; all when left out")
    for name, what in (("retry", "Process files again"), ("cancel", "Stop files or take them out of the queue"), ("prioritize", "Move files to the front")):
        command(name, what, on_files).add_argument("ids", nargs="+")
    command("log", "The processing log of a file", log).add_argument("id")
    entry = command("wait", "Wait until files are finished; the exit code is 1 when one failed", wait)
    entry.add_argument("ids", nargs="+")
    entry.add_argument("--timeout", type=float, help="minutes")
    command("pause", "Start no more files", pause).add_argument("minutes", type=int, nargs="?")
    command("resume", "End a pause", resume)
    entry = command("api", "Send any request to the signed API", api)
    entry.add_argument("method")
    entry.add_argument("path")
    entry.add_argument("body", nargs="?", help="JSON")
    return parser


def main(given=None):
    options = arguments().parse_args(given)
    try:
        answer = options.run(options)
    except (Problem, ValueError) as error:
        print(error, file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    if isinstance(answer, int):
        return answer
    if answer is not None:
        print(json.dumps(answer, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
