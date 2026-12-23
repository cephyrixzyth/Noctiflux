"""Signed Noctiflux worker releases and managed installation."""

import argparse
import base64
import hashlib
import hmac
import http.client
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zipfile import BadZipFile, ZipFile

import maintenance


MANIFEST_LIMIT = 16_384
ARCHIVE_LIMIT = 512 * 1024 * 1024
EXTRACT_LIMIT = 2 * ARCHIVE_LIMIT
CHUNK = 1024 * 1024
CHECK_INTERVAL = 15
RETRY_REJECTED = 60 * 60
PREFIX = b"Noctiflux worker release v1\n"
MANIFEST_ROUTE = "/node/worker-update"
ARCHIVE_ROUTE = MANIFEST_ROUTE + "/archive"
DEVICE_NAMES = {"CON", "PRN", "AUX", "NUL", *(f"{prefix}{n}" for prefix in ("COM", "LPT") for n in range(1, 10))}


def setup(con):
    con.execute("""CREATE TABLE IF NOT EXISTS worker_update_policy(
                   id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL)""")
    con.execute("INSERT OR IGNORE INTO worker_update_policy VALUES(1,0)")


def enabled(con):
    return bool(con.execute("SELECT enabled FROM worker_update_policy WHERE id=1").fetchone()[0])


def configure(con, value):
    if type(value) is not bool:
        raise ValueError("Choose whether to enable automatic worker updates")
    con.execute("UPDATE worker_update_policy SET enabled=? WHERE id=1", (value,))


def validated(document):
    if not isinstance(document, dict) or set(document) != {"version", "size", "sha256", "signature"}:
        raise ValueError("Invalid worker release manifest")
    maintenance.components(document["version"])
    if not isinstance(document["sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", document["sha256"]):
        raise ValueError("Invalid worker release digest")
    if type(document["size"]) is not int or not 0 < document["size"] <= ARCHIVE_LIMIT:
        raise ValueError("Invalid worker release size")
    if not isinstance(document["signature"], str) or len(base64.b64decode(document["signature"], validate=True)) != 64:
        raise ValueError("Invalid worker release signature")
    return document


def signed_bytes(document):
    fields = {name: document[name] for name in ("version", "size", "sha256")}
    return PREFIX + json.dumps(fields, sort_keys=True, separators=(",", ":")).encode("ascii")


def read_document(path):
    with path.open("rb") as content:
        data = content.read(MANIFEST_LIMIT + 1)
    if len(data) > MANIFEST_LIMIT:
        raise ValueError("Worker release manifest is too large")
    return validated(json.loads(data))


def published():
    raw = os.environ.get("NOCTIFLUX_WORKER_RELEASE_DIR", "").strip()
    directory = Path(raw).expanduser() if raw else maintenance.VERSION_FILE.parent / ".release-publication"
    archive = directory / "Noctiflux.zip"
    try:
        document = read_document(directory / "worker-release.json")
        info = archive.stat()
        if (maintenance.components(document["version"]) == maintenance.components(maintenance.VERSION)
                and stat.S_ISREG(info.st_mode) and info.st_size == document["size"]):
            return document, archive
    except (OSError, ValueError, RecursionError):
        pass
    return None


def status(con):
    release = published()
    return {"enabled": enabled(con), "version": release[0]["version"] if release else None}


def serve(handler, con):
    release = published() if enabled(con) else None
    headers = {"Cache-Control": "no-store"}
    if handler.path == MANIFEST_ROUTE:
        return handler.reply(release[0] if release else None, headers=headers)
    if not release:
        return handler.send_error(404)
    document, archive = release
    if handler.headers.get("X-Worker-Release") != document["sha256"]:
        return handler.send_error(409, "The published worker release changed")
    try:
        source = archive.open("rb")
    except OSError:
        return handler.send_error(404)
    with source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size != document["size"]:
            return handler.send_error(409, "The published worker archive changed")
        handler.send_response(200)
        handler.send_header("Content-Type", "application/zip")
        handler.send_header("Content-Length", str(info.st_size))
        handler.send_header("Cache-Control", "no-store")
        handler.end_headers()
        remaining = info.st_size
        while remaining:
            chunk = source.read(min(CHUNK, remaining))
            if not chunk:
                handler.close_connection = True
                break
            handler.wfile.write(chunk)
            remaining -= len(chunk)


def sign(archive, private_key):
    from cryptography.hazmat.primitives.serialization import load_pem_private_key
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = load_pem_private_key(private_key.read_bytes(), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError("Use an Ed25519 private signing key")
    with archive.open("rb") as raw:
        size = os.fstat(raw.fileno()).st_size
        if not 0 < size <= ARCHIVE_LIMIT:
            raise ValueError("Worker archive exceeds the supported size")
        with ZipFile(raw) as package:
            release = package.getinfo("noctiflux/release.json")
            if release.file_size > MANIFEST_LIMIT:
                raise ValueError("Worker package version declaration is too large")
            declaration = json.loads(package.read(release))
        version = declaration.get("version") if isinstance(declaration, dict) else None
        maintenance.components(version)
        raw.seek(0)
        digest = hashlib.file_digest(raw, "sha256").hexdigest()
    document = {"version": version, "size": size, "sha256": digest}
    return {**document, "signature": base64.b64encode(key.sign(signed_bytes(document))).decode("ascii")}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_arguments, **_options):
        return None


def unpack(source, destination, version):
    seen = set()
    total = 0
    with ZipFile(source) as archive:
        for info in archive.infolist():
            filename = info.filename.removesuffix("/") if info.is_dir() else info.filename
            parts = filename.split("/")
            kind = stat.S_IFMT(info.external_attr >> 16)
            if (parts[0] != "noctiflux" or any(not part or part.endswith((".", " ")) for part in parts)
                    or any(part.split(".", 1)[0].upper() in DEVICE_NAMES for part in parts)
                    or any(ord(char) < 32 or char in ':\\<>"|?*' for char in filename)
                    or info.orig_filename != info.filename
                    or kind not in (0, stat.S_IFREG, stat.S_IFDIR)):
                raise ValueError("Unsafe path in worker archive")
            key = filename.casefold()
            if key in seen:
                raise ValueError("Duplicate path in worker archive")
            seen.add(key)
            target = destination.joinpath(*parts[1:])
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            total += info.file_size
            if total > EXTRACT_LIMIT:
                raise ValueError("Expanded worker archive exceeds the supported size")
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as item, target.open("xb") as output:
                shutil.copyfileobj(item, output, CHUNK)
    release = destination / "release.json"
    if not (destination / "remote.py").is_file() or not release.is_file() or release.stat().st_size > MANIFEST_LIMIT:
        raise ValueError("Worker archive is missing its entry point or version")
    declaration = json.loads(release.read_bytes())
    if not isinstance(declaration, dict) or declaration.get("version") != version:
        raise ValueError("Worker package version differs from its signed manifest")


def load_key(public_key):
    from cryptography.hazmat.primitives.serialization import load_pem_public_key
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    key = load_pem_public_key(public_key.read_bytes())
    if not isinstance(key, Ed25519PublicKey):
        raise ValueError("Use an Ed25519 public key for automatic updates")
    return key


def verify_document(key, document):
    from cryptography.exceptions import InvalidSignature

    validated(document)
    try:
        key.verify(base64.b64decode(document["signature"], validate=True), signed_bytes(document))
    except InvalidSignature as error:
        raise ValueError("Release signature did not match the configured key") from error


def location(directory, document):
    return directory / (document["version"] + "-" + document["sha256"])


def write_selection(path, document):
    staging = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
            staging = Path(output.name)
            output.write(json.dumps(document).encode("utf-8"))
            output.flush()
            os.fsync(output.fileno())
        if os.name == "nt":
            from windows_files import replace_receipt

            replace_receipt(staging, path)
        else:
            staging.replace(path)
    finally:
        if staging is not None:
            staging.unlink(missing_ok=True)


def stage_release(target, document, source, check_entry, *, publish=False):
    with tempfile.TemporaryDirectory(prefix="download-", dir=target.parent) as temporary:
        staging = Path(temporary)
        candidate = staging / "release"
        candidate.mkdir()
        archive = staging / "release.zip"
        digest = hashlib.sha256()
        remaining = document["size"]
        with archive.open("xb") as output:
            while remaining:
                chunk = source.read(min(CHUNK, remaining))
                if not chunk:
                    raise OSError("Release download was incomplete")
                output.write(chunk)
                digest.update(chunk)
                remaining -= len(chunk)
            if source.read(1):
                raise ValueError("Release exceeded its signed size")
        if not hmac.compare_digest(digest.hexdigest(), document["sha256"]):
            raise ValueError("Release download did not match its signed digest")
        unpack(archive, candidate, document["version"])
        check_entry(candidate, document["version"])
        if publish:
            publication = candidate / ".release-publication"
            publication.mkdir()
            archive.replace(publication / "Noctiflux.zip")
            (publication / "worker-release.json").write_text(json.dumps(document), encoding="utf-8")
        try:
            candidate.rename(target)
        except OSError:
            if not target.is_dir():
                raise
            check_entry(target, document["version"])


class Updater:
    def __init__(self, server, identity, token, directory, public_key):
        origin = urlsplit(server)
        if (origin.scheme not in ("http", "https") or not origin.hostname or origin.username is not None
                or origin.password is not None or origin.query or origin.fragment):
            raise ValueError("Use the HTTP or HTTPS address of the Noctiflux server for worker updates")
        self.key = load_key(public_key)
        self.server = server.rstrip("/")
        self.token = token
        self.opener = build_opener(NoRedirect())
        identifier = hashlib.sha256(f"{self.server}\0{identity}".encode()).hexdigest()[:24]
        self.directory = directory.expanduser().resolve() / identifier
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.active = self.directory / "active.json"
        self.pending = None
        self.rejected = {}

    def verify(self, document):
        verify_document(self.key, document)

    def installation(self, document):
        return location(self.directory, document)

    def selected(self):
        try:
            document = read_document(self.active)
            self.verify(document)
            entry = self.installation(document) / "remote.py"
            if maintenance.components(document["version"]) > maintenance.components(maintenance.VERSION) and entry.is_file():
                return entry
        except FileNotFoundError:
            pass
        except (OSError, ValueError, RecursionError) as error:
            logging.warning("Ignoring the installed worker selection: %s", error)
        return None

    def request(self, path, **headers):
        request = Request(self.server + path, data=b"", method="POST",
                          headers={"Authorization": "Bearer " + self.token, **headers})
        return self.opener.open(request, timeout=20)

    def check(self):
        with self.request(MANIFEST_ROUTE) as response:
            data = response.read(MANIFEST_LIMIT + 1)
        if len(data) > MANIFEST_LIMIT:
            raise ValueError("Worker release manifest is too large")
        document = json.loads(data)
        if document is None:
            return None
        self.verify(document)
        if maintenance.components(document["version"]) <= maintenance.components(maintenance.VERSION):
            return None
        if time.monotonic() < self.rejected.get(document["sha256"], 0):
            return None

        def starts(directory, version):
            try:
                self.check_entry(directory, version)
            except (ValueError, OSError, subprocess.SubprocessError):
                # The same archive would fail again. Wait before fetching it once more.
                self.rejected = {document["sha256"]: time.monotonic() + RETRY_REJECTED}
                raise

        target = self.installation(document)
        with self.request(ARCHIVE_ROUTE, **{"X-Worker-Release": document["sha256"]}) as response:
            stage_release(target, document, response, starts)
        return document

    @staticmethod
    def check_entry(directory, version):
        result = subprocess.run([sys.executable, str(directory / "remote.py"), "--version"],
                                cwd=directory, capture_output=True, timeout=30, check=False)
        if result.returncode or result.stdout.strip() != ("Noctiflux worker " + version).encode():
            raise ValueError("The installed worker could not start with the signed version")

    def monitor(self, stopping):
        while not stopping.is_set():
            try:
                release = self.check()
                if release and not stopping.is_set():
                    logging.warning("Worker update %s is ready. Finishing active jobs.", release["version"])
                    self.pending = release
                    stopping.set()
                    return
            except (OSError, ValueError, BadZipFile, RecursionError, http.client.HTTPException, subprocess.SubprocessError) as error:
                logging.warning("Worker update check failed: %s", error)
            stopping.wait(CHECK_INTERVAL)

    def activate(self):
        write_selection(self.active, self.pending)
        return self.installation(self.pending) / "remote.py"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Sign a Noctiflux archive for automatic worker updates")
    parser.add_argument("archive", type=Path)
    parser.add_argument("--key", required=True, type=Path, help="Ed25519 private key in PEM format")
    arguments = parser.parse_args()
    print(json.dumps(sign(arguments.archive, arguments.key), indent=2))
