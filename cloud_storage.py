"""Dropbox, Google Drive and the attachments in a mailbox, as storage like the others. See storage_clients."""
from base64 import b64decode, b64encode
from binascii import Error as DecodeError
from contextlib import closing, contextmanager, suppress
from email.header import decode_header, make_header
from email.parser import BytesHeaderParser
from email.utils import parseaddr
from http.client import HTTPConnection, HTTPSConnection
import imaplib
import json
import quopri
import re
import ssl
import threading
import time
from urllib.parse import parse_qs, urlencode, urlsplit

import child_process
import outbound_guard
from storage_clients import MOST_FILES, TIMEOUT, Remote, StorageError, blocks, copy, join, parts

LARGEST_REPLY = 64 * 1024 * 1024


class Account:
    """What Dropbox and Google Drive share: signing in with a token that was given once in the browser."""

    TOKENS = ""
    REDIRECT = None

    def __init__(self, config):
        self.config, self.access, self.until = config, None, 0
        self.base = parts(config.get("folder", ""))

    def close(self):
        pass

    @contextmanager
    def request(self, method, address, headers=None, body=None, length=None):
        url = urlsplit(address)
        kind = HTTPSConnection if url.scheme == "https" else HTTPConnection
        headers = dict(headers or {})
        if length is not None:
            headers["Content-Length"] = str(length)
        with closing(outbound_guard.guard(kind(url.hostname, url.port, timeout=TIMEOUT))) as connection:
            connection.request(method, url.path + ("?" + url.query if url.query else ""), body=body, headers=headers)
            with connection.getresponse() as response:
                yield response

    @staticmethod
    def read(response):
        raw = response.read(LARGEST_REPLY + 1)
        try:
            answer = json.loads(raw) if raw and len(raw) <= LARGEST_REPLY else {}
        except ValueError:
            answer = {}
        return answer if isinstance(answer, dict) else {}

    def tokens(self, **values):
        raw = urlencode({"client_id": self.config["user"], "client_secret": self.config["secret"], **values}).encode()
        with self.request("POST", self.TOKENS, {"Content-Type": "application/x-www-form-urlencoded"}, raw, len(raw)) as response:
            answer = self.read(response)
            if response.status != 200 or not answer.get("access_token"):
                raise StorageError("The permission is no longer valid. Edit the connection and allow access again." if "refresh_token" in values
                                   else "The code was refused: " + str(answer.get("error_description") or answer.get("error") or f"HTTP {response.status}")[:200])
            return answer

    def allow(self, code):
        """Turn the code from the browser into a token that lasts. The whole address of the page works too."""
        if "code=" in code:
            code = (parse_qs(urlsplit(code).query or code).get("code") or [""])[0]
        answer = self.tokens(grant_type="authorization_code", code=code.strip(), **({"redirect_uri": self.REDIRECT} if self.REDIRECT else {}))
        if not answer.get("refresh_token"):
            raise StorageError("The code gives no lasting permission. Open the link again and allow access once more.")
        return answer["refresh_token"]

    def authorized(self, headers=None):
        if time.monotonic() > self.until:
            answer = self.tokens(grant_type="refresh_token", refresh_token=self.config["token"])
            self.access = answer["access_token"]
            self.until = time.monotonic() + max(60, int(answer.get("expires_in") or 3600) - 300)
        return {"Authorization": "Bearer " + self.access, **(headers or {})}


class Dropbox(Account):
    TOKENS = "https://api.dropboxapi.com/oauth2/token"
    API, CONTENT = "https://api.dropboxapi.com/2/files/", "https://content.dropboxapi.com/2/files/"
    # One request carries at most 150 MB, and the parts of a session are multiples of 4 MB.
    PART = 96 * 1024 * 1024

    def full(self, path):
        whole = "/".join((*self.base, *parts(path)))
        return "/" + whole if whole else ""

    def refusal(self, response):
        answer = self.read(response)
        text = str(answer.get("error_summary") or "")
        if response.status == 429:
            return "Dropbox asks to wait, because there were too many requests"
        if "insufficient_space" in text:
            return "The Dropbox is full"
        if "missing_scope" in text:
            return "The Dropbox app may not do this. Allow it to read and write files under Permissions, then allow access again."
        return "Dropbox answered: " + (text.rstrip("./ ")[:200] or f"HTTP {response.status}")

    def call(self, name, values, missing=False):
        raw = json.dumps(values).encode()
        with self.request("POST", self.API + name, self.authorized({"Content-Type": "application/json"}), raw, len(raw)) as response:
            if response.status == 200:
                return self.read(response)
            text = self.refusal(response)
        if "not_found" in text:
            if missing:
                return None
            raise StorageError("The folder was not found in the Dropbox" if name.startswith("list_folder") else text)
        raise StorageError(text)

    def files(self, folder=""):
        found, count = self.call("list_folder", {"path": self.full(folder), "recursive": True, "limit": 2000}), 0
        while True:
            for item in found.get("entries") or []:
                if item.get(".tag") != "file" or not item.get("is_downloadable", True):
                    continue
                count += 1
                if count > MOST_FILES:
                    raise StorageError(f"The folder holds more than {MOST_FILES:,} files")
                # Dropbox does not promise the spelling of the folders above, so the asked one is used.
                names = item["path_display"].split("/")[1 + len(self.base) + len(parts(folder)):]
                yield Remote("/".join((*parts(folder), *names)), item["size"], item.get("content_hash") or item["rev"])
            if not found.get("has_more"):
                return
            child_process.check_cancelled()
            found = self.call("list_folder/continue", {"cursor": found["cursor"]})

    def size(self, path):
        found = self.call("get_metadata", {"path": self.full(path)}, missing=True)
        return found["size"] if found and found.get(".tag") == "file" else None

    def content(self, name, values, body=None, length=None):
        headers = {"Dropbox-API-Arg": json.dumps(values)}
        if body is not None:
            headers["Content-Type"] = "application/octet-stream"
        return self.request("POST", self.CONTENT + name, self.authorized(headers), body, length)

    def fetch(self, path, size, writer):
        with self.content("download", {"path": self.full(path)}, length=0) as response:
            if response.status != 200:
                raise StorageError(self.refusal(response))
            copy(response, writer, size)

    def put(self, name, values, reader, length):
        with self.content(name, values, blocks(reader, length), length) as response:
            if response.status != 200:
                raise StorageError(self.refusal(response))
            return self.read(response)

    def send(self, path, reader, size):
        commit = {"path": self.full(path), "mode": "overwrite", "mute": True}
        if size <= self.PART:
            self.put("upload", commit, reader, size)
            return
        session, sent = self.put("upload_session/start", {"close": False}, reader, self.PART)["session_id"], self.PART
        while size - sent > self.PART:
            self.put("upload_session/append_v2", {"cursor": {"session_id": session, "offset": sent}, "close": False}, reader, self.PART)
            sent += self.PART
        self.put("upload_session/finish", {"cursor": {"session_id": session, "offset": sent}, "commit": commit}, reader, size - sent)

    def remove(self, path):
        self.call("delete_v2", {"path": self.full(path)}, missing=True)

    def check(self):
        self.call("list_folder", {"path": self.full(""), "limit": 1})


class GoogleDrive(Account):
    TOKENS = "https://oauth2.googleapis.com/token"
    API, UPLOAD = "https://www.googleapis.com/drive/v3/files", "https://www.googleapis.com/upload/drive/v3/files"
    REDIRECT = "http://127.0.0.1"
    FOLDER = "application/vnd.google-apps.folder"
    SHARED = {"supportsAllDrives": "true"}

    def __init__(self, config):
        super().__init__(config)
        self.known = {}  # What the places are called inside Drive, which goes by numbers and not by paths.

    def refusal(self, response):
        error = self.read(response).get("error")
        error = error if isinstance(error, dict) else {}
        reasons = {item.get("reason") for item in error.get("errors") or [] if isinstance(item, dict)}
        if "storageQuotaExceeded" in reasons:
            return "The Google Drive is full"
        if reasons & {"accessNotConfigured", "SERVICE_DISABLED"}:
            return "Turn on the Google Drive API for the project of this client"
        return "Google Drive answered: " + str(error.get("message") or f"HTTP {response.status}")[:200]

    def call(self, method, address, query=None, body=None):
        raw = None if body is None else json.dumps(body).encode()
        headers = self.authorized({"Content-Type": "application/json; charset=UTF-8"} if raw else {})
        with self.request(method, address + "?" + urlencode({**self.SHARED, **(query or {})}), headers, raw, None if raw is None else len(raw)) as response:
            if response.status >= 300:
                raise StorageError(self.refusal(response))
            return self.read(response)

    def inside(self, parent, name=None):
        """What is directly in a folder. Of several entries with one name, the one changed last counts."""
        search = f"'{parent}' in parents and trashed = false"
        if name is not None:
            search += " and name = '" + name.replace("\\", "\\\\").replace("'", "\\'") + "'"
        query = {"q": search, "pageSize": 1000, "orderBy": "modifiedTime desc", "includeItemsFromAllDrives": "true",
                 "fields": "nextPageToken,files(id,name,mimeType,size,md5Checksum,modifiedTime)"}
        seen = set()
        while True:
            child_process.check_cancelled()
            found = self.call("GET", self.API, query)
            for item in found.get("files") or []:
                if item["name"] not in seen and (name is None or item["name"] == name):
                    seen.add(item["name"])
                    yield item
            if not found.get("nextPageToken"):
                return
            query["pageToken"] = found["nextPageToken"]

    def find(self, names, make=False):
        """The entry at a path, or None."""
        entry, path = {"id": "root", "mimeType": self.FOLDER}, ()
        for name in names:
            path += (name,)
            following = self.known.get(path)
            if following is None:
                if entry["mimeType"] != self.FOLDER:
                    return None
                following = next(self.inside(entry["id"], name), None)
                if following is None:
                    if not make:
                        return None
                    following = self.call("POST", self.API, {"fields": "id,mimeType"}, {"name": name, "mimeType": self.FOLDER, "parents": [entry["id"]]})
                self.known[path] = following
            entry = following
        return entry

    def files(self, folder=""):
        start = (*self.base, *parts(folder))
        entry = self.find(start)
        if entry is None or entry["mimeType"] != self.FOLDER:
            raise StorageError("The folder was not found on the Google Drive")
        waiting, count = [(start, entry["id"])], 0
        while waiting:
            path, parent = waiting.pop()
            for item in self.inside(parent):
                count += 1
                if count > MOST_FILES:
                    raise StorageError(f"The folder holds more than {MOST_FILES:,} files")
                if "/" in item["name"] or item["name"] in (".", ".."):
                    continue
                place = (*path, item["name"])
                self.known[place] = item
                if item["mimeType"] == self.FOLDER:
                    waiting.append((place, item["id"]))
                elif "size" in item:  # Google's own documents have none and cannot be downloaded as they are.
                    yield Remote("/".join(place[len(self.base):]), int(item["size"]), item.get("md5Checksum") or item["modifiedTime"])

    def size(self, path):
        place = (*self.base, *parts(path))
        self.known.pop(place, None)  # It may have been replaced.
        entry = self.find(place)
        return int(entry["size"]) if entry and "size" in entry else None

    def fetch(self, path, size, writer):
        entry = self.find((*self.base, *parts(path)))
        if entry is None:
            raise StorageError(f"{path} was not found on the Google Drive")
        with self.request("GET", f"{self.API}/{entry['id']}?" + urlencode({**self.SHARED, "alt": "media"}), self.authorized()) as response:
            if response.status != 200:
                raise StorageError(self.refusal(response))
            copy(response, writer, size)

    def send(self, path, reader, size):
        place = (*self.base, *parts(path))
        self.known.pop(place, None)
        entry = self.find(place)
        parent = None if entry else self.find(place[:-1], make=True)["id"]
        raw = json.dumps({} if entry else {"name": place[-1], "parents": [parent]}).encode()
        address = self.UPLOAD + ("/" + entry["id"] if entry else "") + "?" + urlencode({**self.SHARED, "uploadType": "resumable"})
        with self.request("PATCH" if entry else "POST", address, self.authorized({"Content-Type": "application/json; charset=UTF-8", "X-Upload-Content-Length": str(size)}), raw, len(raw)) as response:
            if response.status != 200 or not response.headers.get("Location"):
                raise StorageError(self.refusal(response))
            session = response.headers["Location"]
        if urlsplit(session)[:2] != urlsplit(self.UPLOAD)[:2]:
            raise StorageError("Google Drive sent an unexpected reply")
        with self.request("PUT", session, {"Content-Type": "application/octet-stream"}, blocks(reader, size), size) as response:
            if response.status not in (200, 201):
                raise StorageError(self.refusal(response))
        self.known.pop(place, None)

    def remove(self, path):
        entry = self.find((*self.base, *parts(path)))
        if entry:
            self.call("PATCH", f"{self.API}/{entry['id']}", body={"trashed": True})
            self.known.pop((*self.base, *parts(path)), None)

    def check(self):
        entry = self.find(self.base)
        if entry is None or entry["mimeType"] != self.FOLDER:
            raise StorageError("The folder was not found on the Google Drive")
        next(self.inside(entry["id"]), None)


# A mailbox

_messages = {}
_remembering = threading.Lock()
TOKEN = re.compile(rb'\s*(?:(\()|(\))|"((?:[^"\\]|\\.)*)"|([^\s()"]+))')


def mailbox_name(text):
    """A folder name the way IMAP writes it: everything outside ASCII as UTF-7 between & and -."""
    name = re.sub(r"[^\x20-\x7e]+|&", lambda found: "&-" if found[0] == "&" else "&" + b64encode(found[0].encode("utf-16-be")).decode().rstrip("=").replace("/", ",") + "-", text)
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def tree(chunks):
    """An IMAP answer as nested lists. A long text comes from imaplib as a pair of the line and the text."""
    levels = [[]]
    for chunk in chunks:
        raw, literal = chunk if isinstance(chunk, tuple) else (chunk, None)
        if literal is not None:
            raw = raw[:raw.rindex(b"{")]
        for opened, closed, quoted, plain in TOKEN.findall(raw):
            if opened:
                levels.append([])
            elif closed:
                if len(levels) > 1:
                    done = levels.pop()
                    levels[-1].append(done)
            else:
                levels[-1].append(re.sub(rb"\\(.)", rb"\1", quoted) if not plain else None if plain.upper() == b"NIL" else plain)
        if literal is not None:
            levels[-1].append(literal)
    return levels[0]


def readable(raw):
    """A name or subject as people read it."""
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw or "")
    with suppress(LookupError, ValueError):
        text = str(make_header(decode_header(text)))
    return text


def safe(text, length):
    return re.sub(r'[\x00-\x1f\x7f/\\<>:"|?*\s]+', " ", text).strip(" .")[:length].strip(" .")


def pairs(values):
    return {values[index].decode("ascii", "replace").lower(): values[index + 1] for index in range(0, len(values) - 1, 2)
            if isinstance(values[index], bytes)} if isinstance(values, list) else {}


def attachments(structure, section=""):
    """The parts of a message that are files: (section, name, encoding, bytes on the way)."""
    if not structure:
        return
    if isinstance(structure[0], list):
        for number, inner in enumerate(structure, 1):
            if not isinstance(inner, list):
                break
            yield from attachments(inner, f"{section}.{number}" if section else str(number))
        return
    if len(structure) < 7 or not isinstance(structure[0], bytes):
        return
    named = pairs(structure[2])
    for extra in structure[7:]:
        # The place of a file: ("attachment" ("filename" "x.pdf")), further back for texts and messages.
        if isinstance(extra, list) and len(extra) == 2 and isinstance(extra[0], bytes) and extra[0].lower() in (b"attachment", b"inline"):
            if extra[0].lower() == b"inline" and structure[0].lower() == b"image" and structure[3]:
                return  # A picture inside the text, such as the logo of a signature.
            named.update({key: value for key, value in pairs(extra[1]).items() if key.startswith("filename")})
    raw = named.get("filename") or named.get("name")
    if not raw and (coded := named.get("filename*") or named.get("name*")):
        from urllib.parse import unquote_to_bytes

        charset, _, rest = coded.partition(b"'")
        try:
            raw = unquote_to_bytes(rest.rpartition(b"'")[2]).decode(charset.decode("ascii") or "utf-8", "replace")
        except (LookupError, UnicodeDecodeError):
            raw = None
    name = safe(readable(raw), 1000) if raw else ""
    stem, dot, end = name.rpartition(".")
    name = safe(stem, 120) + dot + end if dot and stem and len(end) <= 10 else name[:120]
    if name and isinstance(structure[6], bytes) and structure[6].isdigit():
        yield section or "1", name, (structure[5] or b"").decode("ascii", "replace").lower(), int(structure[6])


class Connection(imaplib.IMAP4):
    """imaplib through the address checks, always encrypted."""

    def __init__(self, host, port, starttls):
        self._starttls_first = starttls
        self._context = ssl.create_default_context()
        super().__init__(host, port, TIMEOUT)
        if starttls:
            self.starttls(self._context)

    def _create_socket(self, timeout):
        plain = outbound_guard.dial((self.host, self.port), timeout)
        if self._starttls_first:
            return plain
        try:
            return self._context.wrap_socket(plain, server_hostname=self.host)
        except BaseException:
            plain.close()
            raise


class Mailbox:
    def __init__(self, config):
        self.config, self.taken = config, {}
        url = urlsplit("imap://" + config["address"].partition("://")[2] if "://" in config["address"] else "imap://" + config["address"])
        if not url.hostname or url.path.strip("/") or url.username:
            raise ValueError("Enter the server as name or name:port")
        port = url.port or 993
        self.server = None
        with self.explained():
            try:
                self.server = Connection(url.hostname, port, port == 143)
                self.server.login(config["user"], config["secret"])
                self.server._get_capabilities()  # Many servers tell all they can do only now.
            except imaplib.IMAP4.error as error:
                self.close()
                raise StorageError("The mail server refused the user name or password: " + str(error).strip("b'\"")[:150]) from None
            except BaseException:
                self.close()
                raise

    @staticmethod
    @contextmanager
    def explained():
        try:
            yield
        except StorageError:
            raise
        except ssl.SSLCertVerificationError:
            raise StorageError("The certificate of the mail server is not trusted") from None
        except imaplib.IMAP4.error as error:
            raise StorageError("The mail server answered: " + str(error)[:200]) from None

    def close(self):
        if self.server is not None:
            with suppress(Exception):
                self.server.logout()

    def ask(self, command, *arguments):
        with self.explained():
            status, data = self.server.uid(command, *arguments)
            if status != "OK":
                raise StorageError("The mail server refused: " + b" ".join(part for part in data if isinstance(part, bytes)).decode("utf-8", "replace")[:200])
            return data

    def open(self, readonly=True):
        folder = self.config.get("folder") or "INBOX"
        with self.explained():
            status, _ = self.server.select(mailbox_name(folder), readonly=readonly)
            if status != "OK":
                raise StorageError(f"The mailbox has no folder '{folder}'")
            return (self.server.response("UIDVALIDITY")[1] or [b""])[0]

    def welcome(self, sender):
        """Whether files from this sender are wanted: all, one address, or everybody at a domain."""
        wanted = [entry.strip().casefold() for entry in (self.config.get("sender") or "").split(",") if entry.strip()]
        sender = sender.casefold()
        return not wanted or any(sender == entry or sender.endswith("@" + entry.lstrip("@")) and "@" not in entry.lstrip("@") for entry in wanted)

    def read(self, uids):
        """What the messages hold: {number: (sender, folder name, attachments)}."""
        data, chunks, result = self.ask("FETCH", b",".join(uids).decode(), "(UID INTERNALDATE BODYSTRUCTURE BODY.PEEK[HEADER.FIELDS (FROM SUBJECT)])"), [], {}
        for chunk in data:
            chunks.append(chunk)
            if isinstance(chunk, tuple) or not isinstance(chunk, bytes):
                continue
            # A message is complete once its brackets are.
            entries = tree(chunks)
            if not (len(entries) >= 2 and isinstance(entries[-1], list)):
                continue
            chunks, values = [], entries[-1]
            if b"UID" not in values or b"BODYSTRUCTURE" not in values:
                continue
            following = lambda name: values[values.index(name) + 1] if name in values else None
            head = BytesHeaderParser().parsebytes(next((value for value in reversed(values) if isinstance(value, bytes) and b":" in value and b"\n" in value), b""))
            moment = imaplib.Internaldate2tuple(b'INTERNALDATE "' + (following(b"INTERNALDATE") or b"") + b'"')
            uid = following(b"UID")
            title = safe(readable(head.get("Subject")), 80) or "No subject"
            result[uid] = (parseaddr(readable(head.get("From")))[1], f"{time.strftime('%Y-%m-%d', moment) if moment else 'Undated'} {title} ({uid.decode()})",
                           list(attachments(following(b"BODYSTRUCTURE"))))
        return result

    def messages(self):
        key = self.config["address"], self.config["user"], self.config.get("folder"), self.open()
        uids = (self.ask("SEARCH", None, "ALL")[0] or b"").split()
        with _remembering:
            known = _messages.setdefault(key, {})
        for uid in known.keys() - set(uids):
            known.pop(uid, None)
        new = [uid for uid in uids if uid not in known]
        for start in range(0, len(new), 200):
            child_process.check_cancelled()
            found = self.read(new[start:start + 200])
            # A message without files is remembered as well, so that it is read only once.
            known.update({uid: found.get(uid, ("", "", [])) for uid in new[start:start + 200]})
        return {uid: known[uid] for uid in uids}

    def files(self, folder=""):
        count = 0
        for uid, (sender, title, found) in self.messages().items():
            if not found or not self.welcome(sender):
                continue
            used = set()
            for section, name, encoding, size in found:
                stem, dot, end = name.rpartition(".")
                number, chosen = 1, name
                while chosen.casefold() in used:  # Two files of one message can have the same name.
                    number += 1
                    chosen = f"{stem} {number}.{end}" if dot else f"{name} {number}"
                used.add(chosen.casefold())
                path = join(title, chosen)
                self.taken[path] = uid, section, encoding, size
                count += 1
                if count > MOST_FILES:
                    raise StorageError(f"The mailbox holds more than {MOST_FILES:,} files")
                if not folder or path.startswith(join(folder) + "/"):
                    yield Remote(path, size, uid.decode())

    def place(self, path):
        if path not in self.taken:
            for _ in self.files():
                pass
        return self.taken.get(path)

    def size(self, path):
        found = self.place(path)
        return found[3] if found else None

    def fetch(self, path, size, writer):
        found = self.place(path)
        if not found:
            raise StorageError("The message is no longer in the mailbox")
        uid, section, encoding, _ = found
        raw = next((chunk[1] for chunk in self.ask("FETCH", uid.decode(), f"(BODY.PEEK[{section}])") if isinstance(chunk, tuple)), None)
        if raw is None or len(raw) != size:
            raise StorageError("The mail server did not send the whole file")
        try:
            writer.write(b64decode(raw) if encoding == "base64" else quopri.decodestring(raw) if encoding == "quoted-printable" else raw)
        except DecodeError:
            raise StorageError("The attachment is damaged") from None

    def send(self, path, reader, size):
        raise StorageError("Files can only be fetched from a mailbox, not sent to it")

    def remove(self, path):
        """Delete the message once the last of its files is no longer needed."""
        found = self.taken.pop(path, None)
        if not found or any(other[0] == found[0] for other in self.taken.values()):
            return
        self.open(readonly=False)
        self.ask("STORE", found[0].decode(), "+FLAGS.SILENT", r"(\Deleted)")
        if "UIDPLUS" in self.server.capabilities:  # Otherwise it stays marked, because EXPUNGE alone takes all marked messages.
            self.ask("EXPUNGE", found[0].decode())

    def check(self):
        self.open()


KINDS = {"dropbox": Dropbox, "gdrive": GoogleDrive, "mail": Mailbox}
