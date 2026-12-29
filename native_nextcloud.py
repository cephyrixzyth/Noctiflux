"""Upload a workflow file using the Nextcloud WebDAV interface."""
import base64
import os
from contextlib import ExitStack
from http.client import HTTPConnection, HTTPSConnection
from pathlib import Path
from urllib.parse import quote, urlsplit

import native_files
import outbound_guard
import transfer_limits
import plugin_settings
from native_variables import expand

UPLOAD = "nextcloud.upload"
TYPES = {UPLOAD: ("Upload to Nextcloud", 1, 1, 2, "svg:nextcloud")}


def supports(kind, model):
    return (kind == UPLOAD and set(model) <= {"destination_path", "file", "set_working_file"}
            and all(model.get(k) is None or isinstance(model[k], str) for k in ("destination_path", "file"))
            and type(model.get("set_working_file", False)) is bool)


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
        transfer_limits.passed(transfer_limits.UP, len(block))


def _connect(server):
    connection_type = HTTPSConnection if server.scheme == "https" else HTTPConnection
    return outbound_guard.guard(connection_type(server.hostname, server.port, timeout=60))


def _dav_request(connection, method, target, headers, *, reader=None, length=None):
    if length is None:
        connection.request(method, target, headers=headers)
    else:
        reader.seek(0)
        connection.request(method, target, body=_file_blocks(reader, length),
                           headers={**headers, "Content-Length": str(length)})
    with connection.getresponse() as response:
        response.read()
        return response.status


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
    base = server.path.rstrip("/") + "/remote.php/dav/files/" + quote(username, safe="")
    auth = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
    headers = {"Authorization": "Basic " + auth}
    connection = _connect(server)
    with ExitStack() as stack:
        stack.callback(connection.close)
        fd = stack.enter_context(native_files.directory_fd(root))
        parent = native_files.descend(fd, local[:-1], stack)[-1]
        reader = stack.enter_context(native_files.checked_file(parent, local[-1]))
        size = os.fstat(reader.fileno()).st_size
        segments = [quote(part, safe="") for part in parts]
        target = base + "/" + "/".join(segments)
        for folder in segments[:-1]:
            base += "/" + folder
            status = _dav_request(connection, "MKCOL", base, headers)
            if status not in (201, 405):
                if log:
                    log(f"Warning: Nextcloud folder creation returned HTTP {status}. Trying the upload.")
                break
        status = _dav_request(connection, "PUT", target, headers, reader=reader, length=size)
        if not 200 <= status < 300:
            raise ValueError(f"Nextcloud upload returned HTTP {status}")
    if log:
        log("Info: File successfully uploaded")
    return "nc:" + destination
