"""Storage connections: the three protocols, fetching folders and the upload element."""
from contextlib import closing
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlsplit
from xml.sax.saxutils import escape

import app
import arrivals
import duplicates
import feeds
import torrents
import monitoring
import native_storage
import plugin_settings
import rehearsal
import server_database
import storage
import storage_clients

USER = ("Ann", "admin")


class Remote(BaseHTTPRequestHandler):
    """A small WebDAV server (/dav) and S3 service (/bucket) over the same kind of dictionary."""

    def log_message(self, *args):
        pass

    def answer(self, status, body=b"", **headers):
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def handle_any(self):
        url, store = urlsplit(self.path), self.server.files
        path, query = unquote(url.path), parse_qs(url.query, keep_blank_values=True)
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.server.seen.append((self.command, self.path))
        if path.startswith("/dav"):
            if self.headers.get("Authorization") != "Basic bWU6cHc=":
                return self.answer(401)
            if self.command == "PROPFIND":
                return self.propfind(path.rstrip("/") + "/")
            if self.command == "MKCOL":
                return self.answer(201)
        elif "AWS4-HMAC-SHA256 Credential=me/" not in self.headers.get("Authorization", ""):
            return self.answer(403, b"<Error><Code>AccessDenied</Code><Message>No entry</Message></Error>")
        elif self.command == "GET" and "list-type" in query:
            return self.objects(query)
        elif "uploads" in query:
            return self.answer(200, b"<R><UploadId>u1</UploadId></R>")
        elif "uploadId" in query:
            if self.command == "PUT":
                if self.server.fail_part == int(query["partNumber"][0]):
                    return self.answer(500)
                self.server.parts[int(query["partNumber"][0])] = body
                return self.answer(200, ETag=f'"{query["partNumber"][0]}"')
            if self.command == "POST":
                store[path] = (b"".join(data for _, data in sorted(self.server.parts.items())), 1)
                return self.answer(200, b"<CompleteMultipartUploadResult/>")
            self.server.parts.clear()
            return self.answer(204)
        if self.command == "PUT":
            store[path] = (body, store.get(path, (b"", 0))[1] + 1)
            return self.answer(201)
        if path not in store:
            return self.answer(404)
        if self.command == "DELETE":
            del store[path]
            return self.answer(204)
        return self.answer(200, store[path][0])

    do_GET = do_PUT = do_HEAD = do_DELETE = do_POST = do_PROPFIND = do_MKCOL = handle_any

    def propfind(self, folder):
        rows, folders = [f"<D:response><D:href>{escape(folder)}</D:href></D:response>"], set()
        for path, (data, version) in self.server.files.items():
            if not path.startswith(folder):
                continue
            name, _, deeper = path.removeprefix(folder).partition("/")
            if deeper:
                folders.add(name)
                continue
            rows.append(f"<D:response><D:href>{escape(path)}</D:href><D:propstat><D:prop><D:resourcetype/><D:getcontentlength>"
                        f"{len(data)}</D:getcontentlength><D:getetag>{version}</D:getetag></D:prop></D:propstat></D:response>")
        rows += [f"<D:response><D:href>{escape(folder + name)}/</D:href><D:propstat><D:prop><D:resourcetype><D:collection/>"
                 "</D:resourcetype></D:prop></D:propstat></D:response>" for name in folders]
        self.answer(207, f'<D:multistatus xmlns:D="DAV:">{"".join(rows)}</D:multistatus>'.encode())

    def objects(self, query):
        prefix, start = query["prefix"][0] if "prefix" in query else "", int(query.get("continuation-token", ["0"])[0])
        names = sorted(path.removeprefix("/bucket/") for path in self.server.files if path.startswith("/bucket/" + prefix))
        page = names[start:start + 2]
        rows = "".join(f"<Contents><Key>{escape(name)}</Key><Size>{len(self.server.files['/bucket/' + name][0])}</Size>"
                       f"<ETag>{self.server.files['/bucket/' + name][1]}</ETag></Contents>" for name in page)
        more = f"<IsTruncated>true</IsTruncated><NextContinuationToken>{start + 2}</NextContinuationToken>" if start + 2 < len(names) else ""
        self.answer(200, f'<L xmlns="http://s3.amazonaws.com/doc/2006-03-01/">{rows}{more}</L>'.encode())


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.data, self.inbox = self.root / "data", self.root / "inbox"
        self.inbox.mkdir()
        self.enterContext(patch.object(app, "DATA", self.data))
        self.enterContext(patch.object(arrivals, "SPARE_BYTES", 0))
        app.setup()
        self.db = self.enterContext(closing(app.db()))
        self.server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Remote))
        self.server.files, self.server.parts, self.server.seen, self.server.fail_part = {}, {}, [], None
        Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        self.address = f"http://127.0.0.1:{self.server.server_port}"

    def act(self, action, **values):
        storage.act(self.db, self.data, {"action": action, **values}, USER, "::1")

    def connect(self, kind="webdav", name="Box", **values):
        base = {"webdav": {"address": self.address + "/dav", "user": "me", "secret": "pw"},
                "s3": {"address": self.address, "bucket": "bucket", "user": "me", "secret": "pw"}}[kind]
        self.act("save-connection", name=name, kind=kind, **{**base, **values})

    def pull(self, **values):
        self.act("save-pull", **{"connection": "Box", "remote": "in", "folder": str(self.inbox), "minutes": 5,
                                 "remove": False, "enabled": True, **values})
        return storage.pulls(self.db)[-1]["id"]

    def fetch(self, now):
        return storage.attempt(self.db, storage.pulls(self.db)[-1], now=now)

    def here(self):
        return {str(path.relative_to(self.inbox)): path.read_bytes() for path in self.inbox.rglob("*") if path.is_file()}

    def test_signature(self):
        # Made with botocore for the same request.
        client = storage_clients.S3({"address": "https://s3.example.com:9000", "bucket": "b", "user": "AK", "secret": "sec/ret",
                                     "region": "eu-west-1"})
        target, headers = client.signed("PUT", client.root + "/A%20b/%C3%BC%27%281%29%26~.txt", {"partNumber": 1, "uploadId": "a+/="},
                                        {}, "UNSIGNED-PAYLOAD", datetime(2026, 12, 28, 20, tzinfo=timezone.utc))
        self.assertTrue(target.endswith("?partNumber=1&uploadId=a%2B%2F%3D"))
        self.assertEqual(headers["Authorization"].rpartition("=")[2], "0c9adf2d3a4ee979d62f995bfcdf3ae2261a77b0afc9d766b50c5f2a313650bd")

    def test_s3_lists_pages_and_uploads_large_files_in_parts(self):
        self.connect("s3", folder="base")
        with (storage_clients.connect(storage.connection(self.db, "Box")) as client,
              patch.object(storage_clients.S3, "PART", 4)):
            for name in ("a", "x/b", "x/c é", "x/y/d"):
                client.send(name, io.BytesIO(b"0123456789"), 10)
            self.assertEqual([(item.path, item.size) for item in client.files()], [(name, 10) for name in ("a", "x/b", "x/c é", "x/y/d")])
            self.assertEqual([item.path for item in client.files("x/y")], ["x/y/d"])
            self.assertEqual(self.server.files["/bucket/base/a"][0], b"0123456789")
            self.server.fail_part = 2
            with self.assertRaisesRegex(ValueError, "HTTP 500"):
                client.send("z", io.BytesIO(b"0123456789"), 10)
            self.assertEqual(self.server.seen[-1][0], "DELETE")
            self.assertIsNone(client.size("z"))

    def test_a_folder_is_fetched_once_it_is_complete(self):
        self.server.files.update({"/dav/in/a.txt": (b"one", 1), "/dav/in/deep/b &.txt": (b"two", 1), "/dav/in/c.part": (b"x", 1),
                                  "/dav/in/.hidden": (b"x", 1), "/dav/other": (b"x", 1)})
        self.connect()
        self.pull()
        self.assertEqual((self.fetch(1000)["waiting"], self.here()), (2, {}))
        self.server.files["/dav/in/a.txt"] = (b"longer", 2)
        self.assertEqual((self.fetch(1061)["waiting"], self.here()), (1, {"deep/b &.txt": b"two"}))
        state = self.fetch(1122)
        self.assertEqual((state["fetched"], self.here()), (2, {"a.txt": b"longer", "deep/b &.txt": b"two"}))
        # What a library took away does not come back, and a new version never replaces a file.
        (self.inbox / "deep/b &.txt").unlink()
        self.server.files["/dav/in/a.txt"] = (b"newer", 3)
        self.fetch(2000)
        state = self.fetch(2100)
        self.assertEqual((state["skipped"], state["example"], self.here()), (1, "a.txt", {"a.txt": b"longer"}))
        (self.inbox / "a.txt").unlink()
        self.fetch(2200)
        self.assertEqual(self.here(), {"a.txt": b"newer"})
        self.assertFalse(list(self.inbox.glob(".noctiflux*")))

    def test_only_complete_downloads_are_deleted_on_the_storage(self):
        self.connect("s3")
        self.server.files.update({"/bucket/in/a": (b"one", 1), "/bucket/in/b": (b"two", 1), "/bucket/in/../../evil": (b"x", 1)})
        (self.inbox / "b").write_bytes(b"own")
        self.pull(remove=True)
        with patch.object(storage_clients.S3, "fetch", side_effect=storage_clients.StorageError("broke off")):
            self.assertEqual(self.fetch(1000)["error"], "broke off")
        self.assertEqual((len(self.server.files), self.here()), (3, {"b": b"own"}))
        self.assertEqual(storage.problems(self.db)[0]["reason"], "broke off")
        self.fetch(1000)
        self.assertEqual(sorted(self.server.files), ["/bucket/in/../../evil", "/bucket/in/b"])
        self.assertEqual(self.here(), {"a": b"one", "b": b"own"})

    def test_a_missing_folder_is_reported_and_not_made(self):
        self.connect()
        self.pull()
        self.inbox.rmdir()
        self.assertIn("not available", self.fetch(1000)["error"])
        self.assertFalse(self.inbox.exists())

    def test_credentials_are_sealed_and_stay_with_their_server(self):
        self.connect()
        raw = self.db.execute("SELECT document FROM storage_connections").fetchone()[0]
        self.assertNotIn('"pw"', raw)
        self.assertNotIn("pw", json.dumps(storage.details(self.db)))
        self.connect(existing=True, secret="", folder="in")
        self.assertEqual(storage.connection(self.db, "Box")["secret"], "pw")
        self.server.seen.clear()
        with self.assertRaisesRegex(ValueError, "refused"):
            self.connect(existing=True, secret="", address=self.address + "/dav/elsewhere")
        self.assertEqual(storage.connection(self.db, "Box")["address"], self.address + "/dav")
        self.pull()
        with self.assertRaisesRegex(ValueError, "Remove the folders"):
            self.act("remove-connection", name="Box")
        self.act("remove-pull", id=storage.pulls(self.db)[0]["id"])
        self.act("remove-connection", name="Box")
        self.assertEqual(storage.details(self.db), {"connections": [], "pulls": []})

    def test_settings_are_checked(self):
        self.connect()
        for values in ({"folder": "relative"}, {"folder": str(self.data)}, {"minutes": 0}, {"minutes": True}, {"remote": "../x"},
                       {"connection": "None"}, {"remove": "yes"}, {"id": 99}):
            with self.subTest(values), self.assertRaises(ValueError):
                self.pull(**values)
        for values in ({"name": "box"}, {"name": ""}, {"kind": "ftp"}, {"address": "file:///etc"}, {"address": ""}, {"folder": "../.."}):
            with self.subTest(values), self.assertRaises(ValueError):
                self.act("save-connection", **{"name": "New", "kind": "webdav", "address": self.address + "/dav", "user": "me",
                                               "secret": "pw", **values})

    def test_the_upload_element(self):
        self.connect()
        working = self.root / "clip.mkv"
        working.write_bytes(b"movie")
        model = {"connection": "Box", "destination_path": "out/{year}/"}
        plan = {"nodes": [{"native": native_storage.UPLOAD, "model": model}]}
        self.assertTrue(native_storage.supports(native_storage.UPLOAD, model))
        self.assertFalse(rehearsal.is_private(native_storage.UPLOAD, model, {}))
        with plugin_settings.using(plugin_settings.for_plan(self.db, plan)):
            def upload(**changes):
                return native_storage.upload({**model, **changes}, working, "Film.mkv", {"year": "2026"})

            self.assertEqual(upload(), 1)
            self.assertEqual(self.server.files["/dav/out/2026/Film.mkv"][0], b"movie")
            working.write_bytes(b"better")
            self.assertEqual(upload(), 2)
            self.assertEqual(self.server.files["/dav/out/2026/Film.mkv"][0], b"movie")
            self.assertEqual(upload(replace_existing=True), 1)
            self.assertEqual(upload(destination_path="other.mkv"), 1)
            self.assertEqual({path: data for path, (data, _) in self.server.files.items()},
                             {"/dav/out/2026/Film.mkv": b"better", "/dav/other.mkv": b"better"})
            with self.assertRaisesRegex(ValueError, "no storage connection"):
                upload(connection="Gone")

    def test_an_older_external_database_gets_the_tables(self):
        with self.db as con:
            for table, _ in storage.STORAGE_SCHEMAS + feeds.STORAGE_SCHEMAS + torrents.STORAGE_SCHEMAS + duplicates.STORAGE_SCHEMAS + monitoring.STORAGE_SCHEMAS:
                con.execute(f"DROP TABLE {table}")
            manifest = {"schema": [list(row) for row in con.execute(
                "SELECT type,name,tbl_name,sql FROM sqlite_schema WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%'")]}
            con.execute(f"CREATE TABLE {server_database.MANIFEST}(snapshot TEXT NOT NULL)")
            con.execute(f"INSERT INTO {server_database.MANIFEST} VALUES(?)", (json.dumps(manifest),))
            created = []
            server_database.migrate_runtime_storage(con, manifest, lambda _, table, schema, definition: (
                created.append(table), con.execute(schema)), drop_default_index=lambda: None)
            self.assertEqual(created, [table for table, _ in storage.STORAGE_SCHEMAS + feeds.STORAGE_SCHEMAS + torrents.STORAGE_SCHEMAS + duplicates.STORAGE_SCHEMAS + monitoring.STORAGE_SCHEMAS])


if __name__ == "__main__":
    unittest.main()
