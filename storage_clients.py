"""One way to list, read, write and remove files on S3, SFTP, FTP and WebDAV storage."""
import base64
from collections import namedtuple
from contextlib import closing, contextmanager, suppress
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import hashlib
import hmac
from http.client import HTTPConnection, HTTPException, HTTPSConnection
import io
import posixpath
import socket
import stat
from urllib.parse import quote, unquote, urlsplit
from uuid import uuid4
from xml.etree import ElementTree

import child_process
import transfer_limits
import outbound_guard

KINDS = {"s3": "S3", "sftp": "SFTP", "ftp": "FTP", "webdav": "WebDAV", "dropbox": "Dropbox", "gdrive": "Google Drive", "mail": "mailbox"}
# Here a file appears only once it is complete.
COMPLETE = frozenset(KINDS) - {"sftp", "ftp", "webdav"}
BLOCK = 1024 * 1024
LARGEST_REPLY = 32 * 1024 * 1024
MOST_FILES = 200_000
TIMEOUT = 60
# ``path`` is relative to the connection's base folder, ``stamp`` changes whenever the content does.
Remote = namedtuple("Remote", "path size stamp")


class StorageError(ValueError):
    pass


def parts(path):
    """The names in a relative path. Refuses whatever could lead out of its folder."""
    names = [name for name in path.split("/") if name] if isinstance(path, str) else None
    if names is None or any(name in (".", "..") or any(ord(letter) < 32 for letter in name) for name in names):
        raise ValueError("Invalid path on the storage")
    return names


def join(*paths):
    return "/".join(name for path in paths for name in parts(path))


def blocks(reader, length):
    while length:
        child_process.check_cancelled()
        block = reader.read(min(length, BLOCK))
        if not block:
            raise StorageError("The file became shorter during the upload")
        length -= len(block)
        yield block
        transfer_limits.passed(transfer_limits.UP, len(block))


def copy(source, writer, size):
    """Copy exactly ``size`` bytes. A connection that ends early must not leave a short file."""
    total = 0
    while block := source.read(BLOCK):
        child_process.check_cancelled()
        total += len(block)
        writer.write(block)
        transfer_limits.passed(transfer_limits.DOWN, len(block))
    if total != size:
        raise StorageError(f"The storage sent {total:,} of {size:,} bytes")


def xml(raw):
    if b"<!DOCTYPE" in raw[:4096].upper():
        raise StorageError("The storage sent an unexpected reply")
    try:
        return ElementTree.fromstring(raw)
    except ElementTree.ParseError:
        raise StorageError("The storage sent an unexpected reply") from None


class Http:
    """What S3 and WebDAV share."""

    def __init__(self, config):
        self.config = config
        self.url = urlsplit(config["address"])
        if self.url.scheme not in ("http", "https") or not self.url.hostname:
            raise ValueError("Enter an HTTP or HTTPS address")
        self.host = self.url.netloc.rpartition("@")[2]

    def close(self):
        pass

    @contextmanager
    def request(self, method, target, headers, body=None, length=None):
        kind = HTTPSConnection if self.url.scheme == "https" else HTTPConnection
        with closing(outbound_guard.guard(kind(self.url.hostname, self.url.port, timeout=TIMEOUT))) as connection:
            if length is not None:
                headers = {**headers, "Content-Length": str(length)}
            connection.request(method, target, body=body, headers=headers)
            with connection.getresponse() as response:
                yield response

    def small(self, response):
        raw = response.read(LARGEST_REPLY + 1)
        if len(raw) > LARGEST_REPLY:
            raise StorageError("The storage sent an unexpectedly long reply")
        return raw


class S3(Http):
    # The largest single upload is 5 GB, and one upload has at most 10,000 parts.
    PART = 64 * 1024 * 1024
    PARTS = 9_000
    EMPTY = hashlib.sha256(b"").hexdigest()

    def __init__(self, config):
        super().__init__(config)
        self.region = config.get("region") or "us-east-1"
        self.root = self.url.path.rstrip("/") + "/" + quote(config["bucket"], safe="")

    def signed(self, method, target, query, headers, payload, now=None):
        """Sign one request (AWS Signature Version 4)."""
        now = now or datetime.now(timezone.utc)
        moment = now.strftime("%Y%m%dT%H%M%SZ")
        line = "&".join(f"{quote(key, safe='-_.~')}={quote(str(value), safe='-_.~')}" for key, value in sorted(query.items()))
        headers = {**headers, "host": self.host, "x-amz-content-sha256": payload, "x-amz-date": moment}
        names = ";".join(sorted(headers))
        canonical = "\n".join((method, target, line,
                               *(f"{name}:{headers[name].strip()}" for name in sorted(headers)), "", names, payload))
        scope = f"{moment[:8]}/{self.region}/s3/aws4_request"
        text = "\n".join(("AWS4-HMAC-SHA256", moment, scope, hashlib.sha256(canonical.encode()).hexdigest()))
        key = ("AWS4" + self.config["secret"]).encode()
        for step in (*scope.split("/"), text):
            key = hmac.digest(key, step.encode(), "sha256")
        headers["Authorization"] = (f"AWS4-HMAC-SHA256 Credential={self.config['user']}/{scope}, "
                                    f"SignedHeaders={names}, Signature={key.hex()}")
        return target + ("?" + line if line else ""), headers

    @contextmanager
    def call(self, method, path="", query=None, headers=None, reader=None, length=None, allow=()):
        target = self.root + "".join("/" + quote(name, safe="-_.~") for name in (parts(path) if path else ()))
        payload, body = self.EMPTY, None
        if reader is not None:
            start = reader.tell()
            if self.url.scheme == "https":
                payload = "UNSIGNED-PAYLOAD"  # TLS already protects it on the way.
            else:
                digest = hashlib.sha256()
                for block in blocks(reader, length):
                    digest.update(block)
                payload = digest.hexdigest()
                reader.seek(start)
            body = blocks(reader, length)
        target, headers = self.signed(method, target, query or {}, headers or {}, payload)
        with self.request(method, target, headers, body, length) as response:
            if response.status >= 300 and response.status not in allow:
                raise StorageError(self.refusal(response, path))
            yield response

    def refusal(self, response, path):
        with suppress(StorageError):
            found = {tag.tag.rpartition("}")[2]: (tag.text or "").strip() for tag in xml(self.small(response))}
            if found.get("Code"):
                hint = f" (its region is {found['Region']})" if found.get("Region") else ""
                return f"The storage answered: {found.get('Message') or found['Code']}{hint}"
        return f"The storage answered with HTTP {response.status}" + (f" for {path}" if path else "")

    def files(self, folder=""):
        prefix, base = ("".join(name + "/" for name in parts(path)) for path in (self.key(folder), self.key("")))
        query, count = {"list-type": 2, "prefix": prefix}, 0
        while True:
            with self.call("GET", query=query) as response:
                tree = xml(self.small(response))
            space = tree.tag.rpartition("}")[0] + "}" if tree.tag.startswith("{") else ""
            for item in tree.iter(space + "Contents"):
                key = item.findtext(space + "Key") or ""
                if key.endswith("/") or not key.startswith(prefix):
                    continue  # A folder marker.
                count += 1
                if count > MOST_FILES:
                    raise StorageError(f"The folder holds more than {MOST_FILES:,} files")
                yield Remote(key[len(base):], int(item.findtext(space + "Size") or 0),
                             (item.findtext(space + "ETag") or "") + (item.findtext(space + "LastModified") or ""))
            following = tree.findtext(space + "NextContinuationToken")
            if tree.findtext(space + "IsTruncated") != "true" or not following:
                return
            query["continuation-token"] = following

    def key(self, path):
        return join(self.config.get("folder", ""), path)

    def size(self, path):
        with self.call("HEAD", self.key(path), allow=(404,)) as response:
            return None if response.status == 404 else int(response.headers.get("Content-Length") or 0)

    def fetch(self, path, size, writer):
        with self.call("GET", self.key(path)) as response:
            copy(response, writer, size)

    def send(self, path, reader, size):
        key = self.key(path)
        if size <= self.PART:
            with self.call("PUT", key, reader=reader, length=size) as response:
                response.read()
            return
        with self.call("POST", key, {"uploads": ""}, length=0) as response:
            tree = xml(self.small(response))
        upload = next((tag.text for tag in tree if tag.tag.endswith("UploadId")), None)
        if not upload:
            raise StorageError("The storage did not start the upload")
        try:
            length = max(self.PART, -(-size // self.PARTS))
            done = []
            for number, start in enumerate(range(0, size, length), 1):
                with self.call("PUT", key, {"partNumber": number, "uploadId": upload}, reader=reader,
                               length=min(length, size - start)) as response:
                    response.read()
                    done.append((number, response.headers.get("ETag") or ""))
            listing = ElementTree.Element("CompleteMultipartUpload")
            for number, tag in done:
                part = ElementTree.SubElement(listing, "Part")
                ElementTree.SubElement(part, "PartNumber").text = str(number)
                ElementTree.SubElement(part, "ETag").text = tag
            raw = ElementTree.tostring(listing)
            with self.call("POST", key, {"uploadId": upload}, reader=io.BytesIO(raw), length=len(raw)) as response:
                answer = xml(self.small(response))  # A failure can arrive with status 200.
            if answer.tag.endswith("Error"):
                raise StorageError("The storage could not finish the upload")
        except BaseException:
            # Parts of an unfinished upload stay on the bill until they are removed.
            with suppress(OSError, ValueError, HTTPException), self.call("DELETE", key, {"uploadId": upload}) as response:
                response.read()
            raise

    def remove(self, path):
        with self.call("DELETE", self.key(path), allow=(404,)) as response:
            response.read()

    def check(self):
        with self.call("GET", query={"list-type": 2, "max-keys": 1}) as response:
            xml(self.small(response))


class WebDav(Http):
    PROPERTIES = (b'<?xml version="1.0" encoding="utf-8"?><propfind xmlns="DAV:"><prop><resourcetype/>'
                  b"<getcontentlength/><getetag/><getlastmodified/></prop></propfind>")

    def __init__(self, config):
        super().__init__(config)
        self.root = "/" + "/".join(parts(unquote(self.url.path)))
        self.headers = {}
        if config.get("user"):
            token = base64.b64encode(f"{config['user']}:{config.get('secret', '')}".encode()).decode("ascii")
            self.headers["Authorization"] = "Basic " + token

    def target(self, path):
        return quote("/" + join(self.root, self.config.get("folder", ""), path), safe="/-_.~")

    @contextmanager
    def call(self, method, path, headers=None, allow=(), **body):
        with self.request(method, self.target(path) + ("/" if method in ("PROPFIND", "MKCOL") else ""),
                          {**self.headers, **(headers or {})}, **body) as response:
            if not 200 <= response.status < 300 and response.status not in allow:
                raise StorageError({401: "The storage refused the user name or password",
                                    403: "The storage does not allow this",
                                    404: f"{path or 'The folder'} was not found on the storage",
                                    507: "The storage is full"}.get(
                                        response.status, f"The storage answered with HTTP {response.status}"))
            yield response

    def listing(self, folder):
        """The folders and files directly inside ``folder``."""
        with self.call("PROPFIND", folder, {"Depth": "1", "Content-Type": "application/xml"},
                       body=self.PROPERTIES, length=len(self.PROPERTIES)) as response:
            if response.status != 207:
                raise StorageError("This address is not a WebDAV folder")
            tree = xml(self.small(response))
        inside = parts(join(self.root, self.config.get("folder", ""), folder))
        for item in tree.iter("{DAV:}response"):
            try:
                names = parts(unquote(urlsplit((item.findtext("{DAV:}href") or "").strip()).path))
            except ValueError:
                continue
            if len(names) != len(inside) + 1 or names[:-1] != inside:
                continue  # The folder itself, or something it should not list.
            found = {tag.tag: tag for properties in item.iter("{DAV:}prop") for tag in properties}
            kind = found.get("{DAV:}resourcetype")
            text = {name: (found["{DAV:}" + name].text or "").strip() if "{DAV:}" + name in found else ""
                    for name in ("getcontentlength", "getetag", "getlastmodified")}
            yield join(folder, names[-1]), kind is not None and kind.find("{DAV:}collection") is not None, text

    def files(self, folder=""):
        waiting, count = [join(folder)], 0
        while waiting:
            child_process.check_cancelled()
            for path, is_folder, text in self.listing(waiting.pop()):
                count += 1
                if count > MOST_FILES:
                    raise StorageError(f"The folder holds more than {MOST_FILES:,} files")
                if is_folder:
                    waiting.append(path)
                elif text["getcontentlength"].isdigit():
                    yield Remote(path, int(text["getcontentlength"]), self.stamp(text))

    @staticmethod
    def stamp(text):
        try:
            changed = str(int(parsedate_to_datetime(text["getlastmodified"]).timestamp()))
        except (TypeError, ValueError):
            changed = text["getlastmodified"]
        return changed or text["getetag"]

    def size(self, path):
        with self.call("HEAD", path, allow=(404,)) as response:
            return None if response.status == 404 else int(response.headers.get("Content-Length") or 0)

    def fetch(self, path, size, writer):
        with self.call("GET", path) as response:
            copy(response, writer, size)

    def send(self, path, reader, size):
        names = parts(path)
        for depth in range(1, len(names)):
            with self.call("MKCOL", "/".join(names[:depth]), allow=(405, 301, 409)) as response:
                response.read()
        with self.call("PUT", path, body=blocks(reader, size), length=size) as response:
            response.read()

    def remove(self, path):
        with self.call("DELETE", path, allow=(404,)) as response:
            response.read()

    def check(self):
        for _ in self.listing(""):
            break


class Sftp:
    def __init__(self, config):
        try:
            import paramiko
        except ImportError:
            raise ValueError("Install requirements-storage.txt to use SFTP") from None
        self.config, self.base = config, config.get("folder", "")
        host, port = sftp_address(config["address"])
        self.transport = self.client = None
        connection = outbound_guard.dial((host, port), TIMEOUT)
        try:
            self.transport = paramiko.Transport(connection)
            self.transport.start_client(timeout=TIMEOUT)
            key = self.transport.get_remote_server_key()
            self.host_key = f"{key.get_name()} {key.get_base64()}"
            if config.get("host_key") and config["host_key"] != self.host_key:
                raise StorageError("The server shows another identity key than when it was added. If it was "
                                   "reinstalled, save the connection again to accept the new key.")
            if config.get("private_key"):
                self.transport.auth_publickey(config["user"], self.private_key(paramiko))
            else:
                self.transport.auth_password(config["user"], config.get("secret", ""))
            self.client = self.transport.open_sftp_client()
            self.client.get_channel().settimeout(TIMEOUT)
        except paramiko.SSHException as error:
            self.close()
            refused = isinstance(error, paramiko.AuthenticationException)
            raise StorageError("The server refused the user name, password or key" if refused
                               else f"Could not connect over SFTP: {error}") from None
        except BaseException:
            self.close()
            connection.close()
            raise

    def private_key(self, paramiko):
        for kind in (paramiko.Ed25519Key, paramiko.ECDSAKey, paramiko.RSAKey):
            try:
                return kind.from_private_key(io.StringIO(self.config["private_key"]), self.config.get("passphrase") or None)
            except paramiko.PasswordRequiredException:
                raise StorageError("The private key needs its passphrase") from None
            except (paramiko.SSHException, ValueError):
                continue
        raise StorageError("The private key could not be read. Check its format and passphrase.")

    def close(self):
        if self.transport is not None:
            self.transport.close()

    def full(self, path):
        # A base folder that starts with a slash counts from the server's root, otherwise from the login folder.
        return ("/" if self.base.startswith("/") else "") + join(self.base, path) or "."

    def files(self, folder=""):
        waiting, count = [join(folder)], 0
        while waiting:
            child_process.check_cancelled()
            inside = waiting.pop()
            for item in self.client.listdir_attr(self.full(inside)):
                count += 1
                if count > MOST_FILES:
                    raise StorageError(f"The folder holds more than {MOST_FILES:,} files")
                path = posixpath.join(inside, item.filename)
                if stat.S_ISDIR(item.st_mode or 0):
                    waiting.append(path)
                elif stat.S_ISREG(item.st_mode or 0):  # Links are passed over: they can lead in circles.
                    yield Remote(path, item.st_size or 0, str(item.st_mtime))

    def size(self, path):
        try:
            return self.client.stat(self.full(path)).st_size or 0
        except FileNotFoundError:
            return None

    def fetch(self, path, size, writer):
        with self.client.open(self.full(path), "rb") as source:
            source.prefetch(size, max_concurrent_requests=64)
            copy(source, writer, size)

    def send(self, path, reader, size):
        names = parts(path)
        for depth in range(1, len(names)):
            folder = self.full("/".join(names[:depth]))
            try:
                self.client.stat(folder)
            except FileNotFoundError:
                with suppress(OSError):  # Somebody else can make it at the same time.
                    self.client.mkdir(folder)
        target = self.full(path)
        partial = posixpath.join(posixpath.dirname(target), f".{uuid4().hex}.part")
        try:
            with self.client.open(partial, "wb") as output:
                output.set_pipelined(True)
                for block in blocks(reader, size):
                    output.write(block)
            if self.client.stat(partial).st_size != size:
                raise StorageError("The server did not store the whole file")
            try:
                self.client.posix_rename(partial, target)
            except OSError:
                # Servers without that extension cannot replace a file in one step.
                with suppress(FileNotFoundError):
                    self.client.remove(target)
                self.client.rename(partial, target)
        except BaseException:
            with suppress(Exception):
                self.client.remove(partial)
            raise

    def remove(self, path):
        with suppress(FileNotFoundError):
            self.client.remove(self.full(path))

    def check(self):
        self.client.listdir_attr(self.full(""))


def sftp_address(address):
    parsed = urlsplit(address if "://" in address else "sftp://" + address)
    if parsed.scheme != "sftp" or not parsed.hostname or parsed.username or parsed.path.strip("/"):
        raise ValueError("Enter the server as name or name:port")
    return parsed.hostname, parsed.port or 22


@contextmanager
def connect(config):
    """Open a connection. Whatever goes wrong inside is reported without addresses or credentials."""
    import cloud_storage
    import ftp_storage

    kind = {"s3": S3, "sftp": Sftp, "ftp": ftp_storage.Ftp, "webdav": WebDav, **cloud_storage.KINDS}[config["kind"]]
    try:
        with closing(kind(config)) as client:
            yield client
    except InterruptedError:
        raise
    except socket.gaierror:
        raise StorageError("The storage address was not found") from None
    except (EOFError, HTTPException) as error:
        raise StorageError(f"The connection to the storage broke off ({type(error).__name__})") from None
    except ftp_storage.Error as error:
        raise StorageError(f"The FTP server refused: {error}") from None
    except Exception as error:
        if not type(error).__module__.startswith("paramiko"):
            raise
        raise StorageError(f"The SFTP connection failed: {error}") from None
