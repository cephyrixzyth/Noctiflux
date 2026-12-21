"""Upload a workflow file using the Nextcloud WebDAV interface."""
import base64
import os
import re
from contextlib import ExitStack, closing
from http.client import HTTPConnection, HTTPException, HTTPSConnection, RemoteDisconnected
from pathlib import Path
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

import native_files
import outbound_guard
import plugin_settings
from native_variables import expand

UPLOAD = "nextcloud.upload"
COMPATIBILITY = "NoctifluxUploadCompatibility"
UPLOAD_CHUNK_SIZE = 80_000_000
REDIRECT_LIMIT = {300, 301, 302, 303, 307, 308}
MAX_REDIRECTS = 50
CONNECTION_RETRIES = 3
TYPES = {UPLOAD: ("Upload to Nextcloud", 1, 1, 2, "svg:nextcloud")}


def supports(kind, model):
    return (kind == UPLOAD and set(model) <= {"destination_path", "file", "set_working_file", COMPATIBILITY}
            and all(model.get(k) is None or isinstance(model[k], str) for k in ("destination_path", "file"))
            and all(type(model.get(field, False)) is bool for field in ("set_working_file", COMPATIBILITY)))


def _file_blocks(reader, length):
    while length:
        try:
            block = reader.read(min(length, 128 * 1024))
        except OSError as error:
            raise ValueError(f"Could not read Nextcloud upload source: {error}") from error
        if not block:
            raise ValueError("Nextcloud upload source ended before its recorded length")
        length -= len(block)
        yield block


def _legacy_request_target(target):
    uri = urlsplit(re.sub(r"%(?![0-9a-fA-F]{2})", "%25", target))
    safe = "/!$&'()*+,-.:;=@[]_%~"
    return urlunsplit(("", "", quote(uri.path, safe=safe), quote(uri.query, safe=safe + "?"), ""))



def _connect(server):
    connection_type = HTTPSConnection if server.scheme == "https" else HTTPConnection
    return outbound_guard.guard(connection_type(server.hostname, server.port, timeout=60))


def _dav_request(connection, origin, method, target, headers, *, legacy, reader=None, offset=0, length=None,
                 log=None):
    operation = "creating folder" if method == "MKCOL" else "uploading file"

    def send(conn, path, outbound):
        for attempt in range(1 + CONNECTION_RETRIES):
            if length is not None:
                # Each upload or replay uses exactly its original file region.
                reader.seek(offset)
            try:
                if length is None:
                    conn.request(method, path, headers=outbound)
                else:
                    conn.request(method, path, body=_file_blocks(reader, length),
                                 headers={**outbound, "Content-Length": str(length)})
                with conn.getresponse() as response:
                    response.read()
                    return response.status, response.getheader("Location")
            except (OSError, HTTPException) as error:
                if not legacy:
                    raise
                conn.close()
                if isinstance(error, RemoteDisconnected) and length is None and attempt < CONNECTION_RETRIES:
                    continue
                if log:
                    log(f"Error: Error {operation}: {error}")
                return None, None

    status, location = send(connection, target, headers)
    if not legacy:
        return status
    url = origin + target
    scheme = urlsplit(origin).scheme
    for _ in range(MAX_REDIRECTS):
        if status not in REDIRECT_LIMIT or not location:
            break
        try:
            redirected_url = urljoin(url, location)
            server = urlsplit(redirected_url)
            if (server.scheme not in ("http", "https") or not server.hostname or server.username is not None
                    or (scheme == "https" and server.scheme == "http")):
                break
            redirected = _connect(server)
        except ValueError:
            break
        if status == 303:
            method, length = "GET", None
        path = urlunsplit(("", "", server.path or "/", server.query, ""))
        with closing(redirected):
            status, location = send(redirected, _legacy_request_target(path), {})
        url, scheme = redirected_url, server.scheme
    return status


def upload(model, working, variables):
    upload_resource(model, working, variables)
    return 1


def upload_resource(model, working, variables, log=None):
    settings = []
    config = plugin_settings.current("Nextcloud")
    for field, label in (("url", "URL"), ("username", "User"), ("password", "Password")):
        value = config.get(field) if config else os.environ.get("NOCTIFLUX_NEXTCLOUD_" + field.upper())
        if not value or not value.strip():
            raise ValueError("No Nextcloud " + label + " set")
        settings.append(value)
    url, username, password = settings
    server = urlsplit(url)
    if server.scheme not in ("http", "https") or not server.hostname:
        raise ValueError("Invalid Nextcloud URL")
    destination = expand(model.get("destination_path") or "", variables).replace("\\", "/").lstrip("/")
    if not destination.strip():
        raise ValueError("No Destination set")
    parts = native_files.relative_parts(destination)
    selected = expand(model.get("file") or "", variables)
    path = Path(working)
    if not selected or selected == str(path):
        root, local = path.parent, [path.name]
    else:
        root, local = native_files.mapping(selected) if Path(selected).is_absolute() else (path.parent, native_files.relative_parts(selected))
    legacy = model.get(COMPATIBILITY, False)
    base = server.path.rstrip("/") + "/remote.php/dav/files/" + quote(username, safe="")
    auth = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
    headers = {"Authorization": "Basic " + auth}
    origin = urlunsplit((server.scheme, server.netloc.rsplit("@", 1)[-1], "", "", ""))
    connection = _connect(server)
    with ExitStack() as stack:
        stack.callback(connection.close)
        fd = stack.enter_context(native_files.directory_fd(root))
        parent = native_files.descend(fd, local[:-1], stack)[-1]
        reader = stack.enter_context(native_files.checked_file(parent, local[-1]))
        size = os.fstat(reader.fileno()).st_size
        if not legacy or size:
            segments = parts if legacy else [quote(part, safe="") for part in parts]
            target = base + "/" + "/".join(segments)
            if legacy:
                target = _legacy_request_target(target)
            for folder in segments[:-1]:
                base += "/" + folder
                directory = _legacy_request_target(base) if legacy else base
                status = _dav_request(connection, origin, "MKCOL", directory, headers, legacy=legacy, log=log)
                if status not in (201, 405):
                    if log and status is not None:
                        log(f"Warning: Nextcloud folder creation returned HTTP {status}. Trying the upload.")
                    break
            chunk_size = UPLOAD_CHUNK_SIZE if legacy else max(1, size)
            for offset in range(0, max(1, size), chunk_size):
                status = _dav_request(connection, origin, "PUT", target, headers, legacy=legacy, reader=reader,
                                      offset=offset, length=min(chunk_size, size - offset), log=log)
                if not legacy and not 200 <= status < 300:
                    raise ValueError(f"Nextcloud upload returned HTTP {status}")
    if log:
        log("Info: File successfully uploaded")
    return "nc:" + destination
