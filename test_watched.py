from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlsplit

import app
import interchange
import libraries
import media_connections
import plugin_settings
import recycle_bin
import watched

DAY = 86400


class WatchedTests(unittest.TestCase):
    """The answers follow Plex, Emby and Trakt as documented. Jellyfin 12.4 was tried for real."""

    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.media = base / "media"
        self.media.mkdir()
        self.enterContext(patch.object(app, "DATA", base / "data"))
        app.setup()
        self.db = self.enterContext(closing(app.db()))
        self.enterContext(patch.object(media_connections, "server_db", None))
        self.enterContext(patch.object(watched, "PAGE", 2))
        self.addCleanup(watched._recent.clear)
        self.plex, self.users, self.asked = [], {}, []
        case = self

        class Server(BaseHTTPRequestHandler):
            def do_GET(self):
                address = urlsplit(self.path)
                values = {name: value[0] for name, value in parse_qs(address.query).items()}
                case.asked.append((address.path, values, self.headers))
                parts = unquote(address.path).split("/")
                if address.path == "/library/sections":
                    raw = '<MediaContainer><Directory key="1" type="movie"/><Directory key="2" type="show"/><Directory key="3" type="artist"/></MediaContainer>'
                elif parts[1] == "library":
                    start = int(values["X-Plex-Container-Start"])
                    raw = "<MediaContainer>" + "".join(case.plex[start:start + 2] if values["type"] == "1" else []) + "</MediaContainer>"
                elif address.path == "/Users":
                    raw = json.dumps([{"Id": name, "Name": name} for name in case.users])
                else:
                    start = int(values["StartIndex"])
                    raw = json.dumps({"Items": [item for item in case.users[parts[2]] if item["UserData"]["Played" if values["Filters"] == "IsPlayed" else "IsFavorite"]][start:start + 2]})
                self.send_response(200)
                self.end_headers()
                self.wfile.write(raw.encode())

            def log_message(self, *_):
                pass
        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Server))
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.server = f"http://127.0.0.1:{server.server_port}"
        for service in watched.SERVERS:
            with self.db:
                media_connections.save(self.db, {"service": service, "server_url": self.server, "access_token": "key", "mapping": [{"Key": str(self.media), "Value": "/films"}]})
        self.flow = self.db.execute("SELECT id FROM flows").fetchone()[0]
        self.library()

    def library(self, **options):
        found = self.db.execute("SELECT id FROM libraries").fetchone()
        with self.db:
            libraries.create(self.db, {**({"id": found[0]} if found else {}), "name": "Films", "path": str(self.media), "flow": self.flow, **options})

    def film(self, name):
        path = self.media / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(name.encode() * 500)

    def video(self, name, days=None):
        seen = "" if days is None else f'viewCount="2" lastViewedAt="{int(time.time() - days * DAY)}"'
        self.plex.append(f'<Video {seen}><Media><Part file="/films/{name}"/></Media></Video>')

    def item(self, user, name, days=None, favorite=False, dated=True):
        data = {"Played": days is not None, "IsFavorite": favorite}
        if days is not None and dated:
            data["LastPlayedDate"] = time.strftime("%Y-%m-%dT%H:%M:%S.1234567Z", time.gmtime(time.time() - days * DAY))
        self.users.setdefault(user, []).append({"Path": "/films/" + name, "UserData": data})

    def rule(self, **values):
        with self.db:
            watched.configure(self.db, {"library": 1, "service": "Plex", "people": "", "days": 30, "favorites": True, "automatic": False, **values})
        watched.look_at_all(app.db)
        entry, = watched.details(self.db)["libraries"]
        self.assertIsNone(entry["state"]["problem"])
        return entry

    def act(self, action, *paths):
        return watched.act(self.db, app.db, {"action": action, "files": [{"library": 1, "path": path} for path in paths]}, ("owner", "admin"), "")

    def test_plex_and_what_the_administrator_decides(self):
        for name, days in (("Old.mkv", 40), ("New.mkv", 3), ("Never.mkv", None), ("Older.mkv", 50), ("Gone.mkv", 90)):
            self.video(name, days)
            if name != "Gone.mkv":
                self.film(name)
        entry = self.rule()
        self.assertEqual([file["path"] for file in entry["files"]], ["Older.mkv", "Old.mkv"])
        self.assertEqual((entry["count"], entry["later"]), (2, 1))
        self.act("keep", "Older.mkv")
        with self.assertRaises(ValueError):
            watched.remove(self.db, 1, "Older.mkv")
        self.film("Old.mkv")
        (self.media / "Old.mkv").write_bytes(b"another film with this name" * 50)
        answer = self.act("remove", "Old.mkv", "Never.mkv")
        self.assertEqual((answer["removed"], len(answer["problems"])), (0, 2))
        entry = self.rule()
        self.assertEqual([(file["path"], file["kept"]) for file in entry["files"]], [("Old.mkv", False), ("Older.mkv", True)])
        self.assertEqual(self.act("remove", "Old.mkv")["removed"], 1)
        self.assertEqual(sorted(path.name for path in self.media.iterdir()), ["Never.mkv", "New.mkv", "Older.mkv"])

    def test_people_and_favorites_count_for_emby(self):
        self.item("Anna", "Both.mkv", 60), self.item("Ben", "Both.mkv", 40)
        self.item("Anna", "One.mkv", 60), self.item("Ben", "Loved.mkv", 60), self.item("Anna", "Loved.mkv", favorite=True)
        self.item("Ben", "Recent.mkv", 60), self.item("Anna", "Recent.mkv", 1), self.item("Anna", "Undated.mkv", 1, dated=False)
        for name in ("Both", "One", "Loved", "Recent", "Undated"):
            self.film(name + ".mkv")
        for people, favorites, expected in (("", True, ["Both.mkv", "One.mkv"]), ("", False, ["Both.mkv", "Loved.mkv", "One.mkv"]), ("anna, Ben", True, ["Both.mkv"])):
            with self.subTest(people=people, favorites=favorites):
                self.assertEqual(sorted(file["path"] for file in self.rule(service="Emby", people=people, favorites=favorites)["files"]), expected)
        with self.assertRaises(AssertionError):
            self.rule(service="Emby", people="Carl")
        self.assertIn("Nobody is called Carl", watched.details(self.db)["libraries"][0]["state"]["problem"])

    def test_nothing_goes_by_itself_without_a_recycle_bin(self):
        self.video("Old.mkv", 40)
        self.film("Old.mkv")
        with self.assertRaisesRegex(ValueError, "recycle bin"):
            self.rule(automatic=True)
        self.library(**{recycle_bin.OPTION: 7})
        self.assertEqual(self.rule(automatic=True)["count"], 0)
        self.assertFalse((self.media / "Old.mkv").exists())
        self.assertEqual([item["path"] for library in recycle_bin.libraries_with_bins(self.db) for item in recycle_bin.items(library)], [str(self.media / "Old.mkv")])
        self.film("Old.mkv")
        self.library(**{recycle_bin.OPTION: 0})
        watched.look_at_all(app.db)
        self.assertTrue((self.media / "Old.mkv").exists())

    def test_trakt_goes_by_the_names(self):
        stamp = "2026-01-02T03:04:05.000Z"
        pages = {"movies": [[{"last_watched_at": stamp, "movie": {"title": "Léon: The Film", "year": 1994}}], [{"last_watched_at": stamp, "movie": {"title": "Other", "year": 2001}}]],
                 "shows": [[{"show": {"title": "The Office (US)", "year": 2005}, "seasons": [{"number": 1, "episodes": [{"number": 1, "last_watched_at": stamp}, {"number": 2, "last_watched_at": stamp}]}]}]]}
        asked = []

        def ask(address, headers):
            parts = urlsplit(address)
            kind, values = parts.path.rsplit("/", 1)[1], parse_qs(parts.query)
            asked.append((parts.netloc, parts.path, headers["trakt-api-key"]))
            return json.dumps(pages[kind][int(values["page"][0]) - 1]).encode(), {"X-Pagination-Page-Count": str(len(pages[kind]))}
        with self.db:
            plugin_settings.save(self.db, "Trakt", {"values": {"client_id": "id", "user": "me/you"}})
        for name in ("Leon The Film (1994)/Leon The Film (1994) 1080p.mkv", "Leon (1994).mkv", "The Office US S01E01-E02.mkv", "The Office US S01E02-E03.mkv", "The Office US - 1x02.mkv"):
            self.film(name)
        with patch.object(watched, "ask", ask):
            entry = self.rule(service="Trakt")
        self.assertEqual(sorted(file["path"] for file in entry["files"]), ["Leon The Film (1994)/Leon The Film (1994) 1080p.mkv", "The Office US - 1x02.mkv", "The Office US S01E01-E02.mkv"])
        self.assertEqual(set(asked), {("api.trakt.tv", "/users/me%2Fyou/watched/movies", "id"), ("api.trakt.tv", "/users/me%2Fyou/watched/shows", "id")})

    def test_a_server_that_fails_leaves_the_list_alone(self):
        self.video("Old.mkv", 40)
        self.film("Old.mkv")
        self.rule()
        with patch.object(watched, "ask", side_effect=ValueError("The server answered with 500")):
            watched.look_at_all(app.db)
        entry, = watched.details(self.db)["libraries"]
        self.assertEqual((entry["count"], entry["state"]["problem"]), (1, "Plex: The server answered with 500"))

    def test_a_missing_path_mapping_is_explained(self):
        self.film("Old.mkv")
        self.plex.append('<Video viewCount="1" lastViewedAt="5"><Media><Part file="/elsewhere/Old.mkv"/></Media></Video>')
        with self.assertRaises(AssertionError):
            self.rule()
        self.assertIn("path mapping", watched.details(self.db)["libraries"][0]["state"]["problem"])

    def test_the_blueprint_step_asks_once_for_many_files(self):
        self.video("Old.mkv", 40)
        model = {"service": "Plex", "people": None, "days": 30}
        self.assertEqual(interchange.native_outputs(watched.CHECK, model), 2)
        with media_connections.job_settings({"Plex": media_connections.settings("Plex", self.db)}):
            self.assertEqual(watched.run(model, str(self.media / "Old.mkv")), 1)
            count = len(self.asked)
            self.assertEqual(watched.run({**model, "days": 50}, str(self.media / "Old.mkv")), 2)
            self.assertEqual(watched.run(model, str(self.media / "Other.mkv")), 2)
        self.assertEqual(len(self.asked), count)
        needed = media_connections.for_plan(self.db, {"nodes": [{"native": watched.CHECK, "model": model}]})
        self.assertEqual(list(needed), ["Plex"])


if __name__ == "__main__":
    unittest.main()
