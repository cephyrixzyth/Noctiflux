from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import app
import interchange
import library_refresh as refresh
import media_connections
import plugin_settings


class LibraryRefreshTests(unittest.TestCase):
    def setUp(self):
        self.asked, self.answers = [], {}
        test = self

        class Server(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                address = urlsplit(self.path)
                test.asked.append((self.command, address.path, {key: value[0] for key, value in parse_qs(address.query).items()},
                                   json.loads(body) if body else None, self.headers))
                answer = test.answers.get(address.path, 404)
                self.send_response(answer if type(answer) is int else 200)
                raw = b"OK" if type(answer) is int else json.dumps(answer).encode()
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            do_POST = do_GET

        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Server))
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.server = f"http://127.0.0.1:{server.server_port}"
        self.enterContext(patch.object(media_connections, "server_db", None))
        self.said = []

    def run_one(self, kind, path, **model):
        model = {"server_url": self.server + "/", "access_token": "key", **model}
        self.assertTrue(refresh.supports(kind, model))
        return refresh.update(kind, model, path, log=self.said.append)

    def test_readarr(self):
        self.answers = {"/api/v1/author": [{"id": 4, "path": "/books/Author"}, {"id": 5, "path": "/books/Author Two"}], "/api/v1/command": {}}
        mapping = [{"Key": "/data", "Value": "/books"}]
        self.assertEqual(self.run_one("readarr.refresh", "/data/Author/Book/1.epub", mapping=mapping), 1)
        self.assertEqual(self.asked[-1][:4], ("POST", "/api/v1/command", {}, {"name": "RefreshAuthor", "authorId": 4}))
        self.assertEqual(self.run_one("readarr.refresh", "/data/Author 3/1.epub", mapping=mapping), 2)

    def test_lidarr(self):
        self.answers = {"/api/v1/artist": [{"id": 3, "path": "/music/Art"}, {"id": 4, "path": "/music/Artist/"}], "/api/v1/command": {"id": 1}}
        mapping = [{"Key": "/data", "Value": "/music"}]
        self.assertEqual(self.run_one("lidarr.refresh", "/data/Artist/Album/1.flac", mapping=mapping), 1)
        self.assertEqual((self.asked[-1][3], self.asked[-1][4]["X-Api-Key"]), ({"name": "RefreshArtist", "artistId": 4}, "key"))
        self.assertEqual(self.run_one("lidarr.refresh", "/data/Artist 2/1.flac", mapping=mapping), 2)
        self.assertIn("No library in Lidarr", self.said[-1])

    def test_kodi(self):
        self.answers = {"/jsonrpc": {"id": 1, "result": "OK"}}
        for path, method, folder in (("/films/A/a.mkv", "VideoLibrary.Scan", "/films/A/"), ("/music/A/a.FLAC", "AudioLibrary.Scan", "/music/A/"),
                                     ("C:\\films\\a.mkv", "VideoLibrary.Scan", "C:\\films\\")):
            self.assertEqual(self.run_one("kodi.refresh", path, user="me"), 1)
            self.assertEqual((self.asked[-1][3]["method"], self.asked[-1][3]["params"]["directory"]), (method, folder))
        self.assertEqual(self.asked[-1][4]["Authorization"], "Basic bWU6a2V5")
        self.answers = {"/jsonrpc": {"error": {"message": "Method not found."}}}
        self.assertEqual(self.run_one("kodi.refresh", "/a.mkv"), 2)
        self.assertIn("Method not found.", self.said[-1])

    def test_navidrome(self):
        self.answers = {"/rest/startScan.view": {"subsonic-response": {"status": "ok"}}}
        self.assertEqual(self.run_one("navidrome.refresh", "/music/a.mp3", user="admin"), 1)
        query = self.asked[-1][2]
        self.assertEqual((query["u"], len(query["t"])), ("admin", 32))
        self.assertNotIn("key", query.values())
        self.answers = {"/rest/startScan.view": {"subsonic-response": {"status": "failed", "error": {"message": "Wrong username or password"}}}}
        self.assertEqual(self.run_one("navidrome.refresh", "/music/a.mp3", user="admin"), 2)
        self.assertIn("Wrong username or password", self.said[-1])

    def test_audiobookshelf(self):
        self.answers = {"/api/libraries": {"libraries": [{"id": "a b", "name": "Books", "folders": [{"fullPath": "/books"}]}]},
                        "/api/libraries/a%20b/scan": 200}
        self.assertEqual(self.run_one("audiobookshelf.refresh", "/books/x/1.m4b"), 1)
        self.assertEqual((self.asked[-1][0], self.asked[-1][4]["Authorization"]), ("POST", "Bearer key"))
        self.assertEqual(self.run_one("audiobookshelf.refresh", "/films/x.mkv"), 2)
        self.answers = {"/api/libraries": 401}
        self.assertEqual(self.run_one("audiobookshelf.refresh", "/books/x/1.m4b"), 2)
        self.assertIn("refused the sign-in", self.said[-1])

    def test_a_saved_account_is_used_for_its_own_server_only(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(app, "DATA", base))
        app.setup()
        with closing(app.db()) as con:
            with con:
                plugin_settings.save(con, "Navidrome", {"values": {"server_url": self.server, "user": "admin", "access_token": "pw"}})
            with con:
                media_connections.save(con, {"service": "Kodi", "server_url": self.server, "access_token": "", "user": "", "mapping": []})
            config = media_connections.for_plan(con, {"nodes": [{"native": "navidrome.refresh", "model": {}}]})
        self.assertEqual(config["Navidrome"]["user"], "admin")
        with media_connections.job_settings(config):
            self.answers = {"/rest/startScan.view": {"subsonic-response": {"status": "ok"}}}
            self.assertEqual(refresh.update("navidrome.refresh", {}, "/a.mp3"), 1)
            self.assertEqual(self.asked[-1][2]["u"], "admin")
            self.assertEqual(media_connections.user("Navidrome", {}, "http://elsewhere"), "")
            with self.assertRaisesRegex(ValueError, "needs a password"):
                refresh.update("navidrome.refresh", {"server_url": "http://elsewhere"}, "/a.mp3")

    def test_elements_are_known(self):
        for kind in refresh.TYPES:
            self.assertEqual(interchange.native_outputs(kind, {}), 2)
            self.assertIsNone(interchange.native_outputs(kind, {"other": 1}))
        self.assertFalse(refresh.supports("lidarr.refresh", {"user": "x"}))


if __name__ == "__main__":
    unittest.main()
