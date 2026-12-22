import os
import shutil
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase, skipUnless
from unittest.mock import patch

import native_nextcloud
import graph
import interchange
import native_javascript
import runner


class NextcloudTests(TestCase):
    def test_nested_upload_preserves_body(self):
        observed = []
        class Handler(BaseHTTPRequestHandler):
            def respond(self, status):
                data = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                observed.append((self.command, self.path, self.headers["Authorization"], data))
                self.send_response(status)
                self.end_headers()

            def do_MKCOL(self):
                self.respond(405 if len(observed) == 0 else 201)

            def do_PUT(self):
                self.respond(201)

            def log_message(self, *args):
                pass

        with HTTPServer(("127.0.0.1", 0), Handler) as server, TemporaryDirectory() as directory:
            thread = Thread(target=server.serve_forever)
            thread.start()
            try:
                source = Path(directory).resolve() / "input"
                data = bytes(range(256)) * 512
                source.write_bytes(data)
                config = {"NOCTIFLUX_NEXTCLOUD_URL": f"http://127.0.0.1:{server.server_port}/nc",
                          "NOCTIFLUX_NEXTCLOUD_USERNAME": "u", "NOCTIFLUX_NEXTCLOUD_PASSWORD": "p"}
                with patch.dict(os.environ, config):
                    self.assertEqual(native_nextcloud.upload({"destination_path": "/a/{folder}/clip.mkv"},
                                                           source, {"folder":"two words"}), 1)
            finally:
                server.shutdown()
                thread.join()
        self.assertEqual([r[0] for r in observed], ["MKCOL", "MKCOL", "PUT"])
        self.assertEqual(observed[-1], ("PUT", "/nc/remote.php/dav/files/u/a/two%20words/clip.mkv",
                                       "Basic dTpw", data))

    def test_classic_upload_behavior_skips_empty_files_and_streams_rejected_chunks(self):
        observed = []
        class Handler(BaseHTTPRequestHandler):
            def do_MKCOL(self):
                observed.append((self.command, self.path, b""))
                self.send_response(405)
                self.end_headers()

            def do_PUT(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                observed.append((self.command, self.path, body))
                self.send_response(500 if len(body) == 5 else 204)
                self.end_headers()

            def log_message(self, *args):
                pass

        model = {"destination_path": "folder/a%20b#ignored.txt", native_nextcloud.COMPATIBILITY: True}
        self.assertEqual(interchange.native_outputs(native_nextcloud.UPLOAD, model), 1)
        with TemporaryDirectory() as directory, HTTPServer(("127.0.0.1", 0), Handler) as server:
            source = Path(directory).resolve() / "input"
            thread = Thread(target=server.serve_forever)
            thread.start()
            try:
                config = {"NOCTIFLUX_NEXTCLOUD_URL": f"http://127.0.0.1:{server.server_port}",
                          "NOCTIFLUX_NEXTCLOUD_USERNAME": "u", "NOCTIFLUX_NEXTCLOUD_PASSWORD": "p"}
                with patch.dict(os.environ, config), patch.object(native_nextcloud, "UPLOAD_CHUNK_SIZE", 5):
                    source.touch()
                    self.assertEqual(native_nextcloud.upload_resource(model, source, {}), "nc:folder/a%20b#ignored.txt")
                    self.assertEqual(observed, [])
                    source.write_bytes(b"firsttail")
                    self.assertEqual(native_nextcloud.upload(model, source, {}), 1)
            finally:
                server.shutdown()
                thread.join()
        parent = "/remote.php/dav/files/u/folder"
        self.assertEqual(observed, [("MKCOL", parent, b""),
                                    ("PUT", parent + "/a%20b", b"first"),
                                    ("PUT", parent + "/a%20b", b"tail")])

    def test_classic_redirects_replay_each_chunk_without_basic_auth(self):
        from contextlib import ExitStack, closing
        from http.client import HTTPConnection

        observed = []
        class Storage(BaseHTTPRequestHandler):
            def respond(self):
                data = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                observed.append(("redirect", self.command, self.path, self.headers.get("Authorization"), data))
                self.send_response(201)
                self.end_headers()

            do_GET = do_PUT = respond

            def log_message(self, *args):
                pass

        class Source(BaseHTTPRequestHandler):
            def do_PUT(self):
                data = self.rfile.read(int(self.headers["Content-Length"]))
                observed.append(("origin", self.command, self.path, self.headers["Authorization"], data))
                self.send_response(303 if data == b"first" else 307)
                self.send_header("Location", f"http://127.0.0.1:{storage.server_port}/redirected")
                self.end_headers()

            def log_message(self, *args):
                pass

        with ExitStack() as scope:
            directory = Path(scope.enter_context(TemporaryDirectory())).resolve()
            origin = scope.enter_context(HTTPServer(("127.0.0.1", 0), Source))
            storage = scope.enter_context(HTTPServer(("127.0.0.1", 0), Storage))
            for server in (storage, origin):
                thread = Thread(target=server.serve_forever)
                thread.start()
                scope.callback(thread.join)
                scope.callback(server.shutdown)
            source = directory / "input"
            source.write_bytes(b"firsttail")
            url = f"http://127.0.0.1:{origin.server_port}"
            config = {"NOCTIFLUX_NEXTCLOUD_URL": url,
                      "NOCTIFLUX_NEXTCLOUD_USERNAME": "u", "NOCTIFLUX_NEXTCLOUD_PASSWORD": "p"}
            with patch.dict(os.environ, config), patch.object(native_nextcloud, "UPLOAD_CHUNK_SIZE", 5):
                with self.assertRaisesRegex(ValueError, "upload returned HTTP 307"):
                    native_nextcloud.upload({"destination_path": "file"}, source, {})
                self.assertEqual(len(observed), 1)
                observed.clear()
                model = {"destination_path": "file", native_nextcloud.COMPATIBILITY: True}
                self.assertEqual(native_nextcloud.upload(model, source, {}), 1)
                self.assertEqual(observed, [
                    ("origin", "PUT", "/remote.php/dav/files/u/file", "Basic dTpw", b"first"),
                    ("redirect", "GET", "/redirected", None, b""),
                    ("origin", "PUT", "/remote.php/dav/files/u/file", "Basic dTpw", b"tail"),
                    ("redirect", "PUT", "/redirected", None, b"tail"),
                ])
                observed.clear()
                # Feed a cleartext redirect to the policy as if the origin used TLS.
                with closing(HTTPConnection("127.0.0.1", origin.server_port)) as conn:
                    with source.open("rb") as upload:
                        status = native_nextcloud._dav_request(
                            conn, f"https://127.0.0.1:{origin.server_port}", "PUT", "/file",
                            {"Authorization": "Basic dTpw"}, legacy=True, reader=upload, length=9)
                self.assertEqual(status, 307)
                self.assertEqual(observed, [("origin", "PUT", "/file", "Basic dTpw", b"firsttail")])

    def test_standard_upload_fails_when_webdav_reply_is_incomplete(self):
        from http.client import IncompleteRead

        class Handler(BaseHTTPRequestHandler):
            def do_PUT(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(201)
                self.send_header("Content-Length", "8")
                self.end_headers()
                self.wfile.write(b"A")

            def log_message(self, *args):
                pass

        with TemporaryDirectory() as directory, HTTPServer(("127.0.0.1", 0), Handler) as server:
            source = Path(directory).resolve() / "input"
            source.write_bytes(b"file")
            thread = Thread(target=server.serve_forever)
            thread.start()
            try:
                config = {"NOCTIFLUX_NEXTCLOUD_URL": f"http://127.0.0.1:{server.server_port}",
                          "NOCTIFLUX_NEXTCLOUD_USERNAME": "u", "NOCTIFLUX_NEXTCLOUD_PASSWORD": "p"}
                with patch.dict(os.environ, config), self.assertRaises(IncompleteRead):
                    native_nextcloud.upload({"destination_path": "file"}, source, {})
            finally:
                server.shutdown()
                thread.join()

    def test_classic_transport_failure_retries_folder_and_inspects_upload_reply(self):
        observed = []
        class Handler(BaseHTTPRequestHandler):
            def do_MKCOL(self):
                observed.append((self.command, b""))
                self.close_connection = True

            def do_PUT(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                observed.append((self.command, body))
                self.send_response(201)
                self.send_header("Content-Length", "8")
                self.end_headers()
                self.wfile.write(b"A")

            def log_message(self, *args):
                pass

        with TemporaryDirectory() as directory, HTTPServer(("127.0.0.1", 0), Handler) as server:
            source = Path(directory).resolve() / "input"
            source.write_bytes(b"body")
            thread = Thread(target=server.serve_forever)
            thread.start()
            try:
                config = {"NOCTIFLUX_NEXTCLOUD_URL": f"http://127.0.0.1:{server.server_port}",
                          "NOCTIFLUX_NEXTCLOUD_USERNAME": "u", "NOCTIFLUX_NEXTCLOUD_PASSWORD": "p"}
                logs = []
                model = {"destination_path": "folder/file", native_nextcloud.COMPATIBILITY: True}
                with patch.dict(os.environ, config):
                    self.assertEqual(native_nextcloud.upload_resource(model, source, {}, logs.append), "nc:folder/file")
            finally:
                server.shutdown()
                thread.join()
        self.assertEqual(observed, [("MKCOL", b"")] * 4 + [("PUT", b"body")])
        self.assertEqual(len(logs), 3)
        self.assertTrue(logs[0].startswith("Error: Error creating folder: "))
        self.assertTrue(logs[1].startswith("Error: Error uploading file: "))
        self.assertEqual(logs[2], "Info: File successfully uploaded")

    @skipUnless(shutil.which("node"), "Requires the bundled QuickJS host")
    def test_imported_upload_selects_a_logical_reference_and_completes_without_local_output(self):
        payload = b"original input payload"
        trace = []
        called = []
        statuses = {"MKCOL": 409, "PUT": 202}

        class Handler(BaseHTTPRequestHandler):
            def respond(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                called.append((self.command, self.path, body))
                self.send_response(statuses[self.command])
                self.end_headers()

            do_MKCOL = do_PUT = respond

            def log_message(self, *args):
                pass

        def part(uid, kind, model, link=None):
            _, inputs, outputs, type_, _ = interchange.TYPES[kind]
            if outputs is None:
                outputs = model["outputs"]
            return dict(id=uid, element=kind, type=type_, inputs=inputs, outputs=outputs, settings=model,
                        links=[dict(input=1, output=1, target=link)] if link else [])

        script = '''if(job.working_file !== "nc:Archive/remote.txt" ||
                       job.working_file_name !== "remote.txt" || job.working_file_size !== 0 ||
                       vars.get('file.name') !== "local.txt" || vars.get('file.size') !== 22)
                           return job.fail("Wrong virtual file metadata");
                     return 1;'''
        doc = dict(name="Virtual Nextcloud output", kind="process", steps=[
            part("input", interchange.INPUT, {}, "upload"),
            part("upload", native_nextcloud.UPLOAD, {"destination_path": "/Archive/remote.txt", "set_working_file": True}, "script"),
            part("script", native_javascript.INLINE, {"code":script,"outputs":1}, "complete"),
            part("complete", interchange.COMPLETE, {}),
        ])
        steps = interchange.from_native(doc)["steps"]
        self.assertFalse(graph.is_native_draft(steps), steps)
        with HTTPServer(("127.0.0.1", 0), Handler) as server, TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "input").write_bytes(payload)
            thread = Thread(target=server.serve_forever)
            thread.start()
            try:
                values = {"NOCTIFLUX_NEXTCLOUD_URL": f"http://127.0.0.1:{server.server_port}/nc",
                          "NOCTIFLUX_NEXTCLOUD_USERNAME": "fixture", "NOCTIFLUX_NEXTCLOUD_PASSWORD": "test"}
                with patch.dict(os.environ, values):
                    outcome = runner.run_with_outcome(steps,"local.txt",root,"local.txt",lambda *line: trace.append(line))
                    self.assertFalse(outcome.has_output)
                    self.assertFalse((root/"output").exists())
                    self.assertEqual((root/"input").read_bytes(), payload)
                    statuses["PUT"] = 500
                    failed = root / "failure"
                    failed.mkdir()
                    (failed/"input").write_bytes(payload)
                    with self.assertRaisesRegex(ValueError, "upload returned HTTP 500"):
                        runner.run_with_outcome(steps,"local.txt",failed,"local.txt",lambda *_: None)
                    self.assertFalse((failed/"output").exists())
            finally:
                server.shutdown()
                thread.join()
        path = "/nc/remote.php/dav/files/fixture/Archive"
        self.assertEqual(called, [("MKCOL",path,b""),("PUT",path+"/remote.txt",payload)]*2)
        self.assertIn(("upload","Info: Setting working file to: nc:Archive/remote.txt"), trace)

    @skipUnless(shutil.which("node"), "Requires the bundled QuickJS host")
    def test_basic_virtual_reference_retires_the_temporary_file_and_allows_original_restore(self):
        payload = b"original input"
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "input").write_bytes(payload)
            steps = {"start":"gzip","nodes":[
                {"id":"gzip","op":"Gzip compress","next":"set"},
                {"id":"set","native":interchange.SET_WORKING_FILE,
                 "model":{"file":"nc:{file.name}","dont_delete_previous":True},"ports":{"1":"script"}},
                {"id":"script","native":native_javascript.INLINE,"ports":{"1":"restore"},
                 "model":{"outputs":1,"code":'''if(job.working_file !== "nc:local.txt.gz" ||
                                                   vars.get('file.name') !== "local.txt.gz")
                                                       return job.fail("Wrong virtual path");
                                                 return 1;'''}},
                {"id":"restore","native":graph.ORIGINAL_FILE,"model":{},"ports":{"1":"verify"}},
                {"id":"verify","native":native_javascript.INLINE,"ports":{"1":None},
                 "model":{"outputs":1,"code":'''if(job.working_file.startsWith("nc:") ||
                                                   job.working_file_size !== 14 || vars.get('file.name') !== "local.txt")
                                                       return job.fail("Original working file was not restored");
                                                 return 0;'''}},
            ]}
            graph.validate(steps,["Gzip compress"])
            outcome=runner.run_with_outcome(steps,"local.txt",root,"local.txt",lambda *_: None)
            self.assertTrue(outcome.has_output)
            self.assertEqual((root/"output").read_bytes(),payload)
            self.assertFalse((root/"step-0").exists())
