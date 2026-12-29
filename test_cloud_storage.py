"""Dropbox, Google Drive and mailboxes. The mail answers were recorded from Dovecot 2.3; the other two follow the published descriptions."""
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import re
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import app
import cloud_storage as cloud
import storage
import storage_clients

USER = ("Ann", "admin")
FOLDER = cloud.GoogleDrive.FOLDER


class Remote(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def answer(self, status, body=b"", **headers):
        body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        for name, value in {**headers, "Content-Length": len(body)}.items():
            self.send_header(name, str(value))
        self.end_headers()
        self.wfile.write(body)

    def handle_any(self):
        url, server = urlsplit(self.path), self.server
        query = {name: values[0] for name, values in parse_qs(url.query).items()}
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        server.seen.append((self.command, url.path))
        if url.path == "/token":
            form = {name: values[0] for name, values in parse_qs(body.decode()).items()}
            server.forms.append(form)
            if form.get("code", "good") != "good" or form.get("refresh_token", "lasting") != "lasting":
                return self.answer(400, {"error": "invalid_grant"})
            return self.answer(200, {"access_token": "short", "expires_in": 3600, **({"refresh_token": "lasting"} if "code" in form else {})})
        if self.headers.get("Authorization") != "Bearer short" and not url.path.startswith("/session"):
            return self.answer(401, {"error_summary": "expired_access_token/."})
        if url.path.startswith("/box/"):
            return self.dropbox(url.path[5:], body)
        return self.drive(url.path, query, body)

    def dropbox(self, name, body):
        store, server = self.server.files, self.server
        values = json.loads(self.headers.get("Dropbox-API-Arg") or body)
        path = values.get("path", "").casefold()
        entry = lambda key: {".tag": "file", "path_display": key, "size": len(store[key]), "content_hash": str(hash(store[key]))}
        found = next((key for key in store if key.casefold() == path), None)
        if name.startswith("list_folder"):
            start = int(values.get("cursor", "0/").partition("/")[0])
            path = values.get("cursor", "/" + path).partition("/")[2]
            keys = sorted(key for key in store if key.casefold().startswith(path + "/"))
            if path and not keys:
                return self.answer(409, {"error_summary": "path/not_found/.."})
            return self.answer(200, {"entries": [{".tag": "folder", "path_display": "/x"}, *map(entry, keys[start:start + 1])], "has_more": start + 1 < len(keys), "cursor": f"{start + 1}/{path}"})
        if name == "upload":
            store[values["path"]] = body
        elif name == "upload_session/start":
            server.session = body
            return self.answer(200, {"session_id": "s"})
        elif name.startswith("upload_session/"):
            if values["cursor"] != {"session_id": "s", "offset": len(server.session)}:
                return self.answer(409, {"error_summary": "incorrect_offset/."})
            server.session += body
            if name.endswith("finish"):
                store[values["commit"]["path"]] = server.session
        elif found is None:
            return self.answer(409, {"error_summary": ("path_lookup" if name == "delete_v2" else "path") + "/not_found/."})
        elif name == "get_metadata":
            return self.answer(200, entry(found))
        elif name == "download":
            return self.answer(200, store[found])
        elif name == "delete_v2":
            del store[found]
        self.answer(200, {})

    def drive(self, path, query, body):
        entries, server = self.server.entries, self.server
        show = lambda entry: {name: value for name, value in entry.items() if name not in ("data", "parent")} | ({"size": str(len(entry["data"]))} if "data" in entry else {})
        if path == "/session":
            entry = entries[query["id"]]
            entry["data"] = body
            return self.answer(200, show(entry))
        if path.startswith("/upload") or self.command == "POST":
            values, key = json.loads(body), path.removeprefix("/upload/files").strip("/") if self.command == "PATCH" else str(len(entries) + 100)
            if self.command == "POST":
                entries[key] = {"id": key, "name": values["name"], "mimeType": values.get("mimeType", "x/y"), "parent": values["parents"][0], "modifiedTime": key}
            return self.answer(200, show(entries[key]), Location=f"{server.address}/session?id={key}")
        if self.command == "PATCH":
            del entries[path.rpartition("/")[2]]
            return self.answer(200, {})
        if path == "/files":
            parent, name = re.fullmatch(r"'(.+?)' in parents and trashed = false(?: and name = '(.*)')?", query["q"]).groups()
            name = name and re.sub(r"\\(.)", r"\1", name)
            keys = [entry for entry in entries.values() if entry["parent"] == parent and name in (None, entry["name"])]
            keys.sort(key=lambda entry: entry["modifiedTime"], reverse=True)
            start = int(query.get("pageToken", 0))
            return self.answer(200, {"files": [show(entry) for entry in keys[start:start + 2]], **({"nextPageToken": str(start + 2)} if start + 2 < len(keys) else {})})
        self.answer(200, entries[path.rpartition("/")[2]]["data"])

    do_GET = do_POST = do_PATCH = do_PUT = handle_any


HEAD = b" BODY[HEADER.FIELDS (FROM SUBJECT)] {97}"
MESSAGES = [
    (b'1 (UID 2 INTERNALDATE "29-Dec-2026 06:14:34 +0000" BODYSTRUCTURE ("text" "plain" ("charset" "utf-8") NIL NIL "7bit" 13 2 NIL NIL NIL NIL)' + HEAD, b"Subject: No files\r\nFrom: b@other.org\r\n\r\n"), b")",
    (b'2 (UID 4 INTERNALDATE "29-Dec-2026 06:14:41 +0000" BODYSTRUCTURE ((("text" "plain" ("charset" "utf-8") NIL NIL "7bit" 13 2 NIL NIL NIL NIL)(("text" "html" ("charset" "utf-8") NIL NIL "7bit" 13 1 NIL NIL NIL NIL)'
     b'("image" "png" NIL "<a>" NIL "base64" 6 NIL ("inline" ("filename" "logo.png")) NIL NIL) "related" ("boundary" "=1==") NIL NIL NIL) "alternative" ("boundary" "=2==") NIL NIL NIL)'
     b'("application" "pdf" NIL NIL NIL "base64" 10 NIL ("attachment" ("filename*" "utf-8\'\'Pr%C3%BCfung.pdf")) NIL NIL)("application" "pdf" NIL NIL NIL "base64" 6 NIL ("attachment" ("filename*" "utf-8\'\'pr%C3%BCfung.pdf")) NIL NIL)'
     b' "mixed" ("boundary" "=3==") NIL NIL NIL)' + HEAD, b"Subject: Rechnung =?utf-8?q?M=C3=A4rz?= 1/2\r\nFrom: Anna =?utf-8?q?=C3=84rger?= <anna@example.com>\r\n\r\n"), b")",
    # A name that the server sends as a long text of its own.
    (b'3 (UID 9 INTERNALDATE " 2-Jan-2026 06:14:41 +0000" BODYSTRUCTURE ("text" "plain" ("charset" "utf-8" "name" {9}', b"../no.txt"),
    (b') NIL NIL "quoted-printable" 7 1 NIL NIL NIL NIL)' + HEAD, b"From: bob@sub.example.org\r\n\r\n"), b")",
]
PARTS = {("4", "2"): b"JVBERg==\r\n", ("4", "3"): b"dHdv\r\n", ("9", "1"): b"n=C3=B6!"[:7]}


class Mail:
    """Stands in for the connection to the mail server."""

    capabilities = ("IMAP4REV1", "UIDPLUS")

    def __init__(self, *address):
        self.asked, self.address = [], address
        Mail.last = self

    def login(self, user, password):
        if password != "pw":
            raise cloud.imaplib.IMAP4.error(b"[AUTHENTICATIONFAILED] No")

    def _get_capabilities(self):
        pass

    def logout(self):
        pass

    def select(self, folder, readonly):
        self.asked.append(("SELECT", folder, readonly))
        return ("OK" if folder in ('"INBOX"', '"B&APw-ro"') else "NO"), [b""]

    def response(self, name):
        return name, [b"7"]

    def uid(self, command, *values):
        self.asked.append((command, *values))
        if command == "SEARCH":
            return "OK", [b"2 4 9"]
        if command == "FETCH" and "BODYSTRUCTURE" in values[1]:
            return "OK", MESSAGES
        if command == "FETCH":
            return "OK", [(b"2 (UID", PARTS[values[0], values[1][11:-2]]), b")"]
        return "OK", [None]


class CloudTests(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.data, self.inbox = base / "data", base / "inbox"
        self.inbox.mkdir()
        self.enterContext(patch.object(app, "DATA", self.data))
        app.setup()
        self.db = self.enterContext(closing(app.db()))
        self.server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Remote))
        address = self.server.address = f"http://127.0.0.1:{self.server.server_port}"
        self.server.files, self.server.entries, self.server.seen, self.server.forms = {}, {}, [], []
        Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        self.enterContext(patch.multiple(cloud.Dropbox, TOKENS=address + "/token", API=address + "/box/", CONTENT=address + "/box/"))
        self.enterContext(patch.multiple(cloud.GoogleDrive, TOKENS=address + "/token", API=address + "/files", UPLOAD=address + "/upload/files"))
        self.enterContext(patch.object(cloud, "Connection", Mail))
        self.addCleanup(cloud._messages.clear)

    def act(self, action, **values):
        storage.act(self.db, self.data, {"action": action, **values}, USER, "::1")

    def save(self, kind, **values):
        self.act("save-connection", **{"name": "Cloud", "kind": kind, "user": "me", "secret": "pw", **values})

    def client(self):
        return storage_clients.connect(storage.connection(self.db, "Cloud"))

    def fetch(self, **values):
        self.act("save-pull", **{"connection": "Cloud", "remote": "", "folder": str(self.inbox), "minutes": 5, "remove": False, "enabled": True, **values})
        state = storage.attempt(self.db, storage.pulls(self.db)[-1], now=1000)
        self.assertNotIn("error", state)
        return state, {path.relative_to(self.inbox).as_posix(): path.read_bytes() for path in self.inbox.rglob("*") if path.is_file()}

    def test_access_is_allowed_once_and_kept(self):
        with self.assertRaisesRegex(ValueError, "enter the code"):
            self.save("dropbox")
        with self.assertRaisesRegex(ValueError, "invalid_grant"):
            self.save("dropbox", code="wrong")
        self.save("dropbox", code=" good ")
        self.assertNotIn("redirect_uri", self.server.forms[-2])
        shown = storage.connections(self.db)[0]
        self.assertEqual(shown["stored"], ["secret", "token"])
        self.assertNotIn("lasting", json.dumps(shown) + self.db.execute("SELECT document FROM storage_connections").fetchone()[0])
        self.save("dropbox", secret="", existing=True)
        self.assertEqual(storage.connection(self.db, "Cloud")["token"], "lasting")
        with self.assertRaisesRegex(ValueError, "enter the code"):
            self.save("dropbox", user="other", existing=True)

    def test_dropbox(self):
        self.save("dropbox", code="good", folder="")
        self.server.files.update({"/Base/In/a ü.pdf": b"one", "/base/in/Deep/b.pdf": b"two", "/other.pdf": b"x"})
        self.save("dropbox", existing=True, folder="base")
        self.assertEqual(self.fetch(remote="in", remove=True), ({"fetched": 2, "waiting": 0, "skipped": 0, "example": None, "next": 1300, "checked": 1000}, {"a ü.pdf": b"one", "Deep/b.pdf": b"two"}))
        self.assertEqual(self.server.files, {"/other.pdf": b"x"})
        with self.client() as client, patch.object(cloud.Dropbox, "PART", 4):
            for size in (3, 4, 5, 8, 13):
                client.send(f"new/ü {size}", io.BytesIO(b"0123456789abc"[:size]), size)
                self.assertEqual(self.server.files[f"/base/new/ü {size}"], b"0123456789abc"[:size])
            self.assertEqual((client.size("new/ü 5"), client.size("none")), (5, None))
            client.remove("none")
            with self.assertRaisesRegex(ValueError, "not found"):
                list(client.files("none"))

    def entry(self, key, name, parent, data=None, kind=None, changed="1"):
        self.server.entries[key] = {"id": key, "name": name, "parent": parent, "mimeType": kind or (FOLDER if data is None else "x/y"), "modifiedTime": changed,
                                    **({} if data is None else {"data": data, "md5Checksum": str(hash(data))})}

    def test_google_drive(self):
        self.entry("1", "Bob's", "root")
        self.entry("2", "in", "1")
        for number in range(3):
            self.entry(f"f{number}", f"{number}.pdf", "2", b"%d" % number)
        self.entry("old", "0.pdf", "2", b"older", changed="0")
        self.entry("doc", "Text", "2", kind="application/vnd.google-apps.document")
        self.entry("odd", "a/b.pdf", "2", b"odd")
        self.save("gdrive", code="http://127.0.0.1/?iss=x&code=good&scope=y", folder="Bob's")
        self.assertEqual(next(form for form in self.server.forms if "code" in form)["redirect_uri"], "http://127.0.0.1")
        self.assertEqual(self.fetch(remote="in", remove=True)[1], {f"{number}.pdf": b"%d" % number for number in range(3)})
        self.assertEqual(set(self.server.entries), {"1", "2", "old", "doc", "odd"})
        with self.client() as client:
            for data in (b"first", b"second!"):
                client.send("out/deep/x.pdf", io.BytesIO(data), len(data))
                self.assertEqual(client.size("out/deep/x.pdf"), len(data))
            self.assertEqual([item.path for item in client.files("out")], ["out/deep/x.pdf"])
            self.assertIsNone(client.size("out/none"))
        with self.assertRaisesRegex(ValueError, "not found"):
            self.save("gdrive", existing=True, folder="missing")

    def test_a_withdrawn_permission_is_explained(self):
        self.save("dropbox", code="good")
        config = {**storage.connection(self.db, "Cloud"), "token": "gone"}
        with self.assertRaisesRegex(ValueError, "allow access again"), storage_clients.connect(config) as client:
            client.check()

    def test_mail_attachments_become_files(self):
        self.save("mail", address="mail.example.com")
        self.assertEqual(Mail.last.address, ("mail.example.com", 993, False))
        found = self.fetch(remove=True)[1]
        self.assertEqual(found, {"2026-12-29 Rechnung März 1 2 (4)/Prüfung.pdf": b"%PDF", "2026-12-29 Rechnung März 1 2 (4)/prüfung 2.pdf": b"two", "2026-01-02 No subject (9)/no.txt": PARTS["9", "1"].replace(b"=C3=B6", "ö".encode())})
        gone = [values[1] for values in Mail.last.asked if values[0] == "EXPUNGE"]
        self.assertEqual(sorted(gone), ["4", "9"])
        with self.client() as client:
            self.assertEqual(len(list(client.files())), 3)
            self.assertFalse([values for values in Mail.last.asked if "BODYSTRUCTURE" in str(values)], "read again")
            with self.assertRaisesRegex(ValueError, "only be fetched"):
                client.send("a", io.BytesIO(b""), 0)

    def test_only_mail_from_trusted_senders(self):
        for sender, numbers in (("anna@example.com", {"4", "4"}), ("example.org", set()), ("@sub.example.org, x@y.z", {"9"}), ("nna@example.com", set())):
            self.save("mail", address="mail.example.com:143", sender=sender, existing=bool(storage.connections(self.db)))
            with self.client() as client:
                self.assertEqual({item.stamp for item in client.files()}, numbers, sender)
        self.assertTrue(Mail.last.address[2])

    def test_mail_folders_and_refusals(self):
        self.save("mail", address="mail.example.com", folder="Büro")
        self.assertEqual(cloud.mailbox_name('A & "B" 台北'), '"A &- \\"B\\" &U,BTFw-"')
        with self.assertRaisesRegex(ValueError, "no folder 'Missing'"):
            self.save("mail", address="mail.example.com", folder="Missing", existing=True)
        with self.assertRaisesRegex(ValueError, "user name or password"):
            self.save("mail", address="mail.example.com", secret="no", existing=True)


if __name__ == "__main__":
    unittest.main()
