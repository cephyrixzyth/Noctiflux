from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import threading
import unittest
from urllib.parse import parse_qs, urlsplit

import download_programs as downloads
import interchange
import plugin_settings


class DownloadProgramTests(unittest.TestCase):
    """The answers follow qBittorrent 4.6 and 5 and SABnzbd 4.2, which were also tried for real."""

    def setUp(self):
        self.asked, self.old = [], False
        self.torrents = [dict(content_path="/data/films/One", hash="a1", name="One", progress=1, state="uploading"),
                         dict(content_path="/data/films/Two.mkv", hash="b2", name="Two", progress=.5, state="downloading"),
                         dict(content_path="/data/films/Three.mkv", hash="c3", name="Three", progress=1, state="stoppedUP")]
        self.slots = [dict(nzo_id=f"n{number}", name=f"Album {number}", status="Completed" if number else "Extracting", storage=f"/data/music/{number}") for number in range(700)]
        case = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
                address = urlsplit(self.path)
                values = {name: value[0] for name, value in parse_qs(body, keep_blank_values=True).items()}
                case.asked.append((address.path, values))
                code, answer, cookie = 200, b"", None
                if address.path.endswith("/login"):
                    good = values == {"username": "me", "password": "word"}
                    answer, cookie = (b"Ok.", "SID=abc; HttpOnly; path=/") if good else (b"Fails.", None)
                elif address.path == "/api":
                    if values.get("apikey") != "key":
                        answer = b'{"status": false, "error": "API Key Incorrect"}'
                    elif "name" in values:
                        answer = b'{"status": true}'
                    else:
                        start = int(values["start"])
                        answer = json.dumps({"history": {"noofslots": len(case.slots), "slots": case.slots[start:start + int(values["limit"])]}}).encode()
                elif self.headers.get("Cookie") != "SID=abc":
                    code = 403
                elif address.path.endswith("/info"):
                    answer = json.dumps(case.torrents).encode()
                elif address.path.endswith("/stop") and case.old:
                    code = 404
                elif address.path.endswith("/createCategory"):
                    code = 409
                self.send_response(code)
                if cookie:
                    self.send_header("Set-Cookie", cookie)
                self.end_headers()
                self.wfile.write(answer)

            do_POST = do_GET

            def log_message(self, *_):
                pass
        server = self.enterContext(HTTPServer(("127.0.0.1", 0), Handler))
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        address, mapping = f"http://127.0.0.1:{server.server_port}/", [{"Key": "/media", "Value": "/data"}]
        self.settings = {"qbittorrent": {"server_url": address, "user": "me", "access_token": "word", "mapping": mapping},
                         "sabnzbd": {"server_url": address, "api_key": "key", "mapping": mapping}}

    def run_one(self, kind, path, **model):
        self.assertIsNotNone(interchange.native_outputs(kind, model))
        with plugin_settings.using(self.settings):
            return downloads.run(kind, model, path)

    def test_check_tells_finished_from_shared_and_busy(self):
        for path, shared, port in (("One/film.mkv", False, 1), ("One/film.mkv", True, 2), ("Two.mkv", False, 2), ("Three.mkv", True, 1), ("One more.mkv", False, 3)):
            with self.subTest(path=path, shared=shared):
                self.assertEqual(self.run_one(downloads.CHECK, "/media/films/" + path, shared=shared), port)

    def test_finishing_keeps_the_files(self):
        self.assertEqual(self.run_one(downloads.FINISH, "/media/films/One/film.mkv"), 1)
        self.assertEqual(self.asked[-1], ("/api/v2/torrents/delete", {"hashes": "a1", "deleteFiles": "false"}))
        self.assertEqual(self.run_one(downloads.FINISH, "/media/films/other.mkv"), 2)
        self.assertEqual(self.run_one(downloads.FINISH, "/media/films/Three.mkv", action="category", category=" done "), 1)
        self.assertEqual(self.asked[-1], ("/api/v2/torrents/setCategory", {"hashes": "c3", "category": "done"}))
        for self.old, route in ((False, "stop"), (True, "pause")):
            self.run_one(downloads.FINISH, "/media/films/One/film.mkv", action="stop")
            self.assertEqual(self.asked[-1], (f"/api/v2/torrents/{route}", {"hashes": "a1"}))

    def test_sabnzbd_looks_through_the_whole_history(self):
        self.assertEqual(self.run_one(downloads.CHECK, "/media/music/650/1.flac", program="SABnzbd"), 1)
        self.assertEqual(self.run_one(downloads.CHECK, "/media/music/0/1.flac", program="SABnzbd"), 2)
        self.assertEqual(self.run_one(downloads.FINISH, "/media/music/650/1.flac", program="SABnzbd"), 1)
        self.assertEqual({name: self.asked[-1][1][name] for name in ("name", "value", "del_files")}, {"name": "delete", "value": "n650", "del_files": "0"})
        with self.assertRaisesRegex(ValueError, "nothing to stop"):
            self.run_one(downloads.FINISH, "/media/music/650/1.flac", program="SABnzbd", action="stop")

    def test_problems_stop_the_job_instead_of_looking_like_an_answer(self):
        self.settings["qbittorrent"]["access_token"] = self.settings["sabnzbd"]["api_key"] = "wrong"
        for program, message in (("qBittorrent", "refused the sign-in"), ("SABnzbd", "API Key Incorrect")):
            with self.subTest(program), self.assertRaisesRegex(ValueError, message):
                self.run_one(downloads.CHECK, "/media/films/One/film.mkv", program=program)
        self.settings["qbittorrent"]["server_url"] = "http://127.0.0.1:1"
        with self.assertRaisesRegex(ValueError, "did not answer"):
            self.run_one(downloads.CHECK, "/x")
        self.settings.clear()
        with self.assertRaisesRegex(ValueError, "under Integrations"):
            self.run_one(downloads.CHECK, "/x")

    def test_blueprints_get_the_settings_of_the_program_they_use(self):
        self.assertEqual(downloads.provider({"native": downloads.CHECK, "model": {"program": "SABnzbd"}}), "SABnzbd")
        self.assertEqual(downloads.provider({"native": downloads.FINISH, "model": {}}), "qBittorrent")
        self.assertIsNone(downloads.provider({"native": "file.copy"}))
        self.assertIsNone(interchange.native_outputs(downloads.FINISH, {"action": "category", "category": " "}))
        self.assertIsNone(interchange.native_outputs(downloads.FINISH, {"action": "erase"}))


if __name__ == "__main__":
    unittest.main()
