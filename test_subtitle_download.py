"""Subtitles from OpenSubtitles.com, against a small copy of its API."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch
from urllib.parse import parse_qsl, urlsplit

import interchange
import native_files
import outbound_guard
import plugin_settings
import subtitle_download as subtitles

LINES = b"1\n00:00:01,000 --> 00:00:02,000\nHello\n"


def row(number, language, *, exact=False, downloads=1, files=1, **about):
    return {"attributes": {"language": language, "moviehash_match": exact, "download_count": downloads, "release": f"R{number}",
                           "files": [{"file_id": number + part} for part in range(files)], **about}}


class Service(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def answer(self, status, value):
        body = value if isinstance(value, bytes) else json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        if status == 429:
            self.send_header("Retry-After", "0")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        server, url = self.server, urlsplit(self.path)
        if not url.query.endswith("&moved"):
            server.seen.append((url.path, dict(parse_qsl(url.query)), dict(self.headers)))
        elif self.headers.get("Api-Key") != "K":
            return self.answer(403, {})
        if server.busy:
            server.busy -= 1
            return self.answer(429, {})
        if url.path == "/subtitles" and not url.query.endswith("&moved"):
            self.send_response(301)  # The real service does this for searches it would write differently.
            self.send_header("Location", self.path + "&moved")
            self.send_header("Content-Length", "0")
            return self.end_headers()
        if url.path == "/subtitles":
            return self.answer(200, {"data": server.exact if "moviehash" in url.query else server.titled})
        self.answer(200, LINES)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.seen.append((self.path, body, dict(self.headers)))
        if self.path == "/login":
            return self.answer(200, {"token": "T", "base_url": "evil.example", "user": {}})
        if self.server.used_up:
            return self.answer(406, {"message": "Quota", "reset_time": "3 hours"})
        self.answer(200, {"link": f"https://files.example/{body['file_id']}"})


class SubtitleTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Service))
        self.server.seen, self.server.exact, self.server.titled, self.server.busy, self.server.used_up = [], [], [], 0, False
        Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        address = f"http://127.0.0.1:{self.server.server_port}"
        self.enterContext(patch.object(subtitles, "API", address))
        self.enterContext(patch.dict(os.environ, {"NOCTIFLUX_NATIVE_PATH_MAP": json.dumps({str(self.root): str(self.root)})}))
        self.enterContext(patch.dict(subtitles._sessions, clear=True))
        real = outbound_guard.urlopen

        def files(request, **options):  # The addresses of the files are HTTPS elsewhere.
            self.assertNotIn("Api-key", request.headers)
            request.full_url = request.full_url.replace("https://files.example", address)
            return real(request, **options)
        self.enterContext(patch.object(outbound_guard, "urlopen", files))
        self.config = {"api_key": "K"}
        self.log = []

    def run_on(self, relative, size=200_000, **model):
        source = self.root / relative
        source.parent.mkdir(parents=True, exist_ok=True)
        if not source.exists():
            source.write_bytes(bytes(size))
        provenance = {"root": str(self.root), "relative": relative, "signature": native_files.signature(source.stat()),
                      "directories": [native_files.identity(folder.stat()) for folder in
                                      reversed([parent for parent in source.parents if parent.is_relative_to(self.root)])]}
        with plugin_settings.using({"opensubtitles": self.config}):
            return subtitles.run({"languages": ["en", "NL"], **model}, source, source.name, {}, str(source), provenance, self.log.append)

    def saved(self):
        return sorted(str(path.relative_to(self.root)) for path in self.root.rglob("*.srt"))

    def test_the_hash(self):
        # The documented sum: the size, plus every 8 bytes of the first and the last 64 KB, little-endian.
        source = self.root / "x"
        source.write_bytes((1).to_bytes(8, "little") * 8192 + bytes(1000) + b"\xff" * 65536)
        self.assertEqual(subtitles.movie_hash(source), f"{source.stat().st_size + 8192 - 8192:016x}")
        source.write_bytes(b"short")
        self.assertIsNone(subtitles.movie_hash(source))

    def test_what_is_made_for_the_file_comes_first(self):
        self.server.exact = [row(1, "en", exact=True), row(2, "en", exact=True, downloads=9), row(3, "nl", downloads=99),
                             row(4, "en", exact=True, downloads=500, files=2),
                             row(6, "en", exact=True, downloads=600, machine_translated=True)]
        self.server.titled = [row(5, "nl", downloads=2), row(7, "nl", from_trusted=True)]
        self.server.busy = 1
        self.assertEqual(self.run_on("Night Ferry (2004)/Night.Ferry.2004.1080p.mkv"), 1)
        self.assertEqual(self.saved(), ["Night Ferry (2004)/Night.Ferry.2004.1080p.en.srt", "Night Ferry (2004)/Night.Ferry.2004.1080p.nl.srt"])
        self.assertEqual([body["file_id"] for path, body, _ in self.server.seen if path == "/download"], [2, 7])
        searched = [query for path, query, _ in self.server.seen if path == "/subtitles"]
        self.assertEqual((searched[-1]["query"], searched[-1]["year"], searched[-1]["languages"]), ("night ferry", "2004", "nl"))
        # Nothing is asked again for what is there.
        self.server.seen.clear()
        self.assertEqual(self.run_on("Night Ferry (2004)/Night.Ferry.2004.1080p.mkv"), 2)
        self.assertEqual(self.server.seen, [])

    def test_title_matches_can_be_turned_off(self):
        self.server.titled = [row(5, "en")]
        self.assertEqual(self.run_on("Film.2004.mkv", match_title=False), 2)
        self.assertEqual((self.saved(), len(self.server.seen)), ([], 1))

    def test_what_is_searched(self):
        for source, expected in {
            "/tv/The Lake/Season 2/The.Lake.S02E05.720p.mkv": {"query": "the lake", "season_number": 2, "episode_number": 5},
            "/tv/The Lake/Season 2/s02e05.mkv": {"query": "the lake", "season_number": 2, "episode_number": 5},
            "/tv/Lake 3x11.avi": {"query": "lake", "season_number": 3, "episode_number": 11},
            "/films/Night Ferry.mkv": {"query": "night ferry", "type": "movie"},
        }.items():
            with self.subTest(source):
                self.assertEqual(subtitles.describe(source), expected)

    def test_sound_descriptions(self):
        rows = [row(1, "en", hearing_impaired=True, downloads=9), row(2, "en", downloads=3)]
        self.assertEqual([subtitles.choose(rows, "en", wish, False)[1] for wish in ("any", "avoid", "prefer")], [1, 2, 1])

    def test_an_account_signs_in_once_and_its_token_stays_with_the_service(self):
        self.config = {"api_key": "K", "username": "me", "password": "pw"}
        self.server.titled = [row(5, "en")]
        self.run_on("One.2004.mkv")
        self.run_on("Two.2004.mkv")
        self.assertEqual([path for path, _, _ in self.server.seen].count("/login"), 1)
        tokens = {path: headers.get("Authorization") for path, _, headers in self.server.seen}
        self.assertEqual((tokens["/subtitles"], tokens["/download"], tokens["/5"]), ("Bearer T", "Bearer T", None))

    def test_problems_are_named(self):
        self.server.titled, self.server.used_up = [row(5, "en")], True
        with self.assertRaisesRegex(ValueError, "used up. More in 3 hours"):
            self.run_on("Film.2004.mkv")
        with self.assertRaisesRegex(ValueError, "two-letter"):
            self.run_on("Film.2004.mkv", languages=["eng"])
        self.config = {}
        with self.assertRaisesRegex(ValueError, "API key"):
            self.run_on("Film.2004.mkv")
        self.assertEqual(self.saved(), [])

    def test_the_element_is_known(self):
        self.assertIn(subtitles.DOWNLOAD, interchange.NATIVE_TYPES)
        self.assertTrue(native_files.needs_provenance({"nodes": [{"native": subtitles.DOWNLOAD, "model": {}}]}))
        self.assertFalse(subtitles.supports(subtitles.DOWNLOAD, {"languages": "en"}))


if __name__ == "__main__":
    unittest.main()
