from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
import xml.etree.ElementTree as ET

import interchange
import movie_extras as extras
import native_files
import native_tmdb as tmdb
import plugin_settings

EPISODE = {"id": 901, "name": "Pilote", "overview": "French text", "aired": "2019-03-02", "number": 2, "seasonNumber": 1, "nameTranslations": ["fra", "eng"], "overviewTranslations": ["eng"]}
SERIES = {"id": 77, "name": "Les Phares", "overview": "Texte", "year": "2019", "firstAired": "2019-03-01", "originalLanguage": "fra", "originalCountry": "fra", "genres": [{"id": 1, "name": "Drama"}],
          "remoteIds": [{"id": "tt555", "sourceName": "IMDB"}], "nameTranslations": ["fra", "eng"], "overviewTranslations": ["eng"], "image": "https://art.example/poster.jpg"}


class ExtrasTests(unittest.TestCase):
    """The answers follow TheTVDB's published description of its interface."""

    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.asked, self.logins, self.valid, self.videos, self.picture = [], [], {"good"}, [], b""
        case = self

        class Server(BaseHTTPRequestHandler):
            def answer(self, data, status=200):
                self.send_response(status)
                self.end_headers()
                self.wfile.write(data if isinstance(data, bytes) else json.dumps(data).encode())

            def do_POST(self):
                case.logins.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.answer({"data": {"token": "good"}} if case.logins[-1]["apikey"] == "key" else {}, 200 if case.logins[-1]["apikey"] == "key" else 401)

            def do_GET(self):
                address = urlsplit(self.path)
                values = {name: value[0] for name, value in parse_qs(address.query).items()}
                case.asked.append((address.path, values))
                if address.path.endswith("/videos"):
                    return self.answer({"results": [row for row in case.videos if row["iso_639_1"] == values["language"]]})
                if address.path.startswith("/w780"):
                    return self.answer(case.picture, 200 if case.picture else 404)
                if self.headers["Authorization"] != "Bearer good" or "good" not in case.valid:
                    case.valid.add("good")
                    return self.answer({}, 401)
                answers = {"/search": [{"tvdb_id": "77", "name": "Les Phares", "translations": {"eng": "The Lighthouses (2019)"}, "first_air_time": "2019-03-01"}] if "ighthouses" in values.get("query", "") else [],
                           "/series/77/extended": SERIES, "/series/77/translations/eng": {"name": "The Lighthouses", "overview": "Text"},
                           "/series/77/episodes/default": {"episodes": [EPISODE] if values.get("episodeNumber") == "2" else []}, "/series/77/episodes/dvd": {"episodes": []},
                           "/episodes/901/translations/eng": {"name": "Pilot", "overview": "First night"}}
                self.answer({"data": answers[address.path]} if address.path in answers else {}, 200 if address.path in answers else 404)

            def log_message(self, *_):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Server)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        address = f"http://127.0.0.1:{server.server_port}"
        self.enterContext(patch.object(extras.TVDBSource, "BASE", address))
        self.enterContext(patch.object(tmdb, "BASE", address))
        self.enterContext(patch.object(tmdb, "POSTER_BASE", address + "/w500"))
        self.enterContext(patch.dict(os.environ, {"NOCTIFLUX_TMDB_TOKEN": "fixture"}))
        self.addCleanup(extras._tokens.clear)
        self.settings = {"TheTVDB": {"api_key": "key"}}
        self.enterContext(patch.object(plugin_settings, "current", lambda name: self.settings.get(name, {})))

    def look(self, name, **model):
        variables, said = {}, []
        port = extras.run(extras.TVDB, model, None, name, variables, name, log=said.append)
        return port, variables, said

    def test_an_episode_is_found_with_its_translation(self):
        port, found, said = self.look("The Lighthouses - S01E02.mkv")
        self.assertEqual(port, 1, said)
        self.assertEqual((found["episode.title"], found["episode.subtitle"]), ("The Lighthouses", "Pilot"))
        details = found[tmdb.LOOKUP_DETAILS]["tv"]
        self.assertEqual((details["name"], details["external_ids"]["imdb_id"], details["service"]), ("The Lighthouses", "tt555", "tvdb"))
        self.assertEqual(self.logins, [{"apikey": "key"}])
        self.look("The Lighthouses - S01E02.mkv")
        self.assertEqual(len(self.logins), 1)

    def test_an_expired_token_is_renewed(self):
        self.look("The Lighthouses - S01E02.mkv")
        self.valid.clear()
        self.assertEqual(self.look("The Lighthouses - S01E02.mkv")[0], 1)
        self.assertEqual(len(self.logins), 2)

    def test_series_number_in_the_name_and_series_without_episode(self):
        self.assertEqual(self.look("Something [tvdb-77].mkv")[1][tmdb.LOOKUP_DETAILS]["tv"]["name"], "The Lighthouses")
        self.assertNotIn("/search", [path for path, _ in self.asked])
        self.assertEqual(self.look("Unknown Thing.mkv")[0], 2)

    def test_order_wrong_key_and_missing_key(self):
        self.look("The Lighthouses - S01E02.mkv", order="dvd")
        self.assertIn("/series/77/episodes/dvd", [path for path, _ in self.asked])
        self.settings["TheTVDB"] = {"api_key": "other", "pin": "12"}
        port, _, said = self.look("The Lighthouses - S01E02.mkv")
        self.assertEqual(port, 2)
        self.assertIn("refused the API key", said[-1])
        self.assertEqual(self.logins[-1], {"apikey": "other", "pin": "12"})
        self.settings.clear()
        with self.assertRaisesRegex(ValueError, "under Integrations"):
            self.look("The Lighthouses - S01E02.mkv")
        with self.assertRaisesRegex(ValueError, "three letters"):
            self.look("The Lighthouses - S01E02.mkv", language="en")

    def film(self):
        root = self.folder / "films"
        root.mkdir(exist_ok=True)
        source = root / "Paper Mountains.mkv"
        source.write_bytes(b"film")
        provenance = {"root": str(root), "relative": source.name, "signature": native_files.signature(source.stat()), "directories": [native_files.identity(root.stat())]}
        return root, source, provenance, {tmdb.LOOKUP_DETAILS: {"movie": {"id": 603, "title": "Paper Mountains", "poster_path": "/p.jpg"}}}

    def save(self, kind, model, media=None, working=None):
        root, source, provenance, variables = self.film()
        if media:
            variables = {tmdb.LOOKUP_DETAILS: media}
        said = []
        self.assertTrue(extras.supports(kind, model))
        return extras.run(kind, model, str(working or source), source.name, variables, source.name, provenance, said.append), root, said

    def fake_downloader(self, body):
        tool = self.folder / "yt-dlp"
        tool.write_text("#!/bin/sh\necho \"$@\" > " + str(self.folder / "arguments") + "\n" + body)
        tool.chmod(0o755)
        self.enterContext(patch.dict(os.environ, {"NOCTIFLUX_YTDLP": str(tool)}))

    def test_the_official_trailer_is_saved_once(self):
        row = {"site": "YouTube", "iso_639_1": "en"}
        self.videos = [{**row, "key": "teaser_0001", "type": "Teaser", "official": True, "size": 2160}, {**row, "key": "-fan_made01", "type": "Trailer", "official": False, "size": 2160},
                       {**row, "key": "-official01", "type": "Trailer", "official": True, "size": 1080}, {**row, "site": "Vimeo", "key": "12345678", "type": "Trailer", "official": True, "size": 2160}]
        self.fake_downloader("echo trailer > trailer.mp4")
        port, root, said = self.save(extras.TRAILER, {"language": "de", "height": 720})
        self.assertEqual(port, 1, said)
        self.assertEqual((root / "Paper Mountains-trailer.mp4").read_text(), "trailer\n")
        arguments = (self.folder / "arguments").read_text()
        self.assertIn("watch?v=-official01", arguments)
        self.assertIn("height<=720", arguments)
        self.assertEqual(self.save(extras.TRAILER, {})[0], 2)
        self.assertEqual({path.name for path in root.iterdir()}, {"Paper Mountains.mkv", "Paper Mountains-trailer.mp4"})

    def test_a_failed_or_missing_trailer_does_not_stop_the_job(self):
        self.fake_downloader("echo 'ERROR: Video unavailable' >&2; exit 1")
        self.assertEqual(self.save(extras.TRAILER, {})[0], 2)
        self.videos = [{"site": "YouTube", "iso_639_1": "en", "key": "official0001", "type": "Trailer"}]
        port, root, said = self.save(extras.TRAILER, {})
        self.assertEqual(port, 2)
        self.assertIn("Video unavailable", said[-1])
        self.assertEqual(len(list(root.iterdir())), 1)

    def test_poster_with_badges(self):
        from PIL import Image

        made = io.BytesIO()
        Image.new("RGB", (780, 1170), "#884422").save(made, "JPEG")
        self.picture = made.getvalue()
        port, root, _ = self.save(extras.POSTER, {})
        self.assertEqual(port, 1)
        plain = Image.open(root / "Paper Mountains-poster.jpg").convert("RGB")
        self.assertEqual(self.save(extras.POSTER, {})[0], 2)
        video = self.folder / "working.mkv"
        subprocess.run([shutil.which("ffmpeg"), "-v", "error", "-f", "lavfi", "-i", "color=s=3840x1600:d=0.1:r=10", "-f", "lavfi", "-i", "anullsrc=channel_layout=5.1", "-t", "0.1",
                        "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "ac3", str(video)], check=True)
        self.assertEqual({name: extras.picture_facts(video)[name] for name in extras.BADGES}, {"resolution": "4K", "hdr": None, "sound": "5.1"})
        port, root, _ = self.save(extras.POSTER, {"resolution": True, "hdr": True, "sound": True, "replace_existing": True, "name": "folder"}, working=video)
        badged = Image.open(root / "poster.jpg").convert("RGB")
        self.assertEqual(badged.size, plain.size)
        self.assertGreater(plain.getpixel((60, 40))[0] - badged.getpixel((60, 40))[0], 40)
        self.assertLess(abs(plain.getpixel((600, 900))[0] - badged.getpixel((600, 900))[0]), 6)

    def test_an_episode_needs_a_folder(self):
        self.picture = b"poster"
        media = {"tv": {"id": 5, "poster_path": "/show.jpg"}}
        self.assertEqual(self.save(extras.POSTER, {}, media)[0], 2)

    def test_the_details_name_their_service(self):
        details = self.look("The Lighthouses - S01E02.mkv")[1][tmdb.LOOKUP_DETAILS]["tv"]
        root = ET.fromstring(tmdb.nfo(("tv", details, [EPISODE])))
        self.assertIn(("tvdb", "901"), [(row.get("type"), row.text) for row in root.iter("uniqueid")])

    def test_blueprints_know_the_elements(self):
        for kind in extras.TYPES:
            with self.subTest(kind=kind):
                self.assertIn(kind, interchange.NATIVE_TYPES)
        self.assertFalse(extras.supports(extras.TRAILER, {"height": 5}))
        self.assertFalse(extras.supports(extras.TVDB, {"order": "random"}))


if __name__ == "__main__":
    unittest.main()
