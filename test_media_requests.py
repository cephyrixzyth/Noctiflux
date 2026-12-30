"""Asking for films and series, answering, and handing over to Radarr and Sonarr."""
from contextlib import closing
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import shutil
import tempfile
from threading import Thread
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import app
import auth
import console_permissions
import libraries
import local_accounts
import media_connections
import media_requests as requests
import native_email
import native_tmdb
import notification_delivery
import player
import plugin_settings
import test_player
import torrents
from test_desk_security import PASSWORD, DeskCase

FILMS = {603: {"id": 603, "title": "The Matrix", "original_title": "The Matrix", "release_date": "1999-03-31", "overview": "A hacker.", "poster_path": "/matrix.jpg"},
         604: {"id": 604, "title": "Second", "original_title": "Deuxième", "release_date": "2003-05-15", "poster_path": None}}
SHOW = {"id": 1396, "name": "Some Show", "original_name": "Some Show", "first_air_date": "2008-01-20", "external_ids": {"tvdb_id": 81189},
        "seasons": [{"season_number": 0, "episode_count": 5}, {"season_number": 1, "episode_count": 2}, {"season_number": 2, "episode_count": 3}]}
ADMIN, ANNA, BEN = ("owner", "admin"), ("anna", "viewer"), ("ben", "viewer")
JPEG = b"\xff\xd8\xff" + b"0" * 50


class World:
    """Stands in for TMDB, Radarr and Sonarr."""

    def __init__(self):
        self.movies, self.series, self.queue, self.posts, self.refuse, self.old = {}, {}, [], [], None, False

    def answer(self, method, path, query, body):
        if path.startswith("/tmdb/"):
            path = path.removeprefix("/tmdb")
            if path == "/search/multi":
                return {"total_pages": 2, "results": [{**FILMS[603], "media_type": "movie"}, {**SHOW, "media_type": "tv"}, {"id": 5, "name": "A person", "media_type": "person"}]}
            if path.startswith("/movie/") and path[7:].isdigit():
                return FILMS.get(int(path[7:]))
            if path == "/tv/1396":
                return SHOW
            return {"total_pages": 1, "results": list(FILMS.values())}
        if self.refuse:
            return self.refuse
        path = path.removeprefix("/api/v3/")
        film = {"title": "The Matrix", "titleSlug": "603", "tmdbId": 603, "year": 1999, "remotePoster": "https://image.tmdb.org/t/p/original/matrix.jpg"}
        show = {"title": "Some Show", "titleSlug": "some-show", "tvdbId": 81189, "tmdbId": 1396, "year": 2008, "remotePoster": "https://artworks.thetvdb.com/banners/posters/1.jpg",
                "seasons": [{"seasonNumber": number, "monitored": True} for number in (0, 1, 2)]}
        if method in ("POST", "PUT"):
            self.posts.append((method, path, body))
        if path == "qualityprofile":
            return [{"id": 4, "name": "HD"}, {"id": 6, "name": "UHD"}]
        if path == "rootfolder":
            return [{"path": "/films", "freeSpace": 5}]
        if path == "languageprofile":
            return [{"id": 1}] if self.old else None
        if path == "movie/lookup":
            return [film]
        if path == "movie/lookup/tmdb":
            return film if query["tmdbId"] == "603" else {}
        if path == "series/lookup":
            return [show]
        if path == "queue/details":
            return self.queue
        if path == "command":
            return {"id": 1}
        kept = self.movies if path.startswith("movie") else self.series
        if method == "POST":
            kept[7] = {**body, "id": 7}
            return kept[7]
        if "/" in path:
            if method == "PUT":
                kept[int(path.split("/")[1])] = body
            return kept.get(int(path.split("/")[1]))
        return list(kept.values())


class RequestCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.media = self.root / "media"
        self.media.mkdir()
        self.enterContext(patch.object(app, "DATA", self.root / "data"))
        app.setup()
        self.db = self.enterContext(closing(app.db()))
        self.world = world = World()

        class Service(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def serve(self):
                size = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(size)) if size else None
                parts = urlsplit(self.path)
                found = world.answer(self.command, parts.path, {name: values[0] for name, values in parse_qs(parts.query).items()}, body)
                code, found = found if isinstance(found, tuple) else (404 if found is None else 200, found)
                raw = json.dumps(found).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            do_GET = do_POST = do_PUT = serve

        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Service))
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.address = f"http://127.0.0.1:{server.server_port}"
        self.enterContext(patch.object(native_tmdb, "BASE", self.address + "/tmdb"))
        self.enterContext(patch.object(requests, "_shelf", {"made": 0, "films": {}, "shows": {}}))
        self.addCleanup(requests._answers.clear)
        with self.db:
            for name, role in (ADMIN, ANNA, BEN):
                auth.account(self.db, name, PASSWORD, role, email=name + "@example.org")

    def tmdb(self):
        with self.db:
            plugin_settings.save(self.db, "TMDB", {"values": {"access_token": "token"}})

    def connect(self, *services):
        for service in services or ("Radarr", "Sonarr"):
            with self.db:
                media_connections.save(self.db, {"service": service, "server_url": self.address, "access_token": "key", "mapping": []})

    def act(self, actor, action, **values):
        found = requests.act(self.db, app.DATA, {"action": action, **values}, actor, "127.0.0.1")
        return found.get("answer", found)

    def film(self, actor=ANNA, key=603, **values):
        return self.act(actor, "ask", kind="film", source="tmdb", id=key, **values)["message"]

    def show(self, actor=ANNA, seasons=(1, 2), **values):
        return self.act(actor, "ask", kind="show", source="tmdb", id=1396, seasons=list(seasons), **values)["message"]

    def listed(self, actor=ADMIN):
        return requests.details(self.db, actor)["requests"]

    def configure(self, **values):
        self.act(ADMIN, "settings", **{**requests.DEFAULTS, **values})

    def later(self):
        """Everything is due again."""
        with self.db:
            for entry in requests.read(self.db):
                entry["next"] = 0
                requests.write(self.db, entry, entry["changed"])
        requests._shelf["made"] = 0
        requests.tick(app.db)


class Requests(RequestCase):
    def test_searching_with_tmdb(self):
        with self.assertRaisesRegex(ValueError, "not set up yet"):
            self.act(ANNA, "search", text="matrix")
        self.tmdb()
        found = self.act(ANNA, "search", text="matrix")
        self.assertEqual([(card["kind"], card["id"], card["title"], card["year"], card["poster"], card["state"]) for card in found["results"]],
                         [("film", 603, "The Matrix", 1999, "tmdb/matrix.jpg", None), ("show", 1396, "Some Show", 2008, None, None)])
        self.assertTrue(found["more"])
        self.assertEqual(len(self.act(ANNA, "browse", list="films")["results"]), 2)
        self.assertEqual(self.act(ANNA, "look", kind="show", source="tmdb", id=1396)["seasons"],
                         {"1": {"episodes": 2, "have": 0, "state": None}, "2": {"episodes": 3, "have": 0, "state": None}})
        for wrong in ({"action": "search", "text": " "}, {"action": "search", "text": "x", "kind": "person"}, {"action": "search", "text": "x", "page": 0}, {"action": "browse", "list": "/x"},
                      {"action": "look", "kind": "film", "source": "tvdb", "id": 1}, {"action": "look", "kind": "film", "source": "tmdb", "id": "603/../1"}, {"action": "nothing"}):
            with self.subTest(wrong), self.assertRaises((ValueError, PermissionError)):
                requests.act(self.db, app.DATA, wrong, ANNA, "")

    def test_searching_with_the_services(self):
        self.connect()
        found = self.act(ANNA, "search", text="matrix")["results"]
        self.assertEqual([(card["kind"], card["source"], card["id"], card["poster"]) for card in found], [("film", "tmdb", 603, "tmdb/matrix.jpg"), ("show", "tvdb", 81189, "tvdb/banners/posters/1.jpg")])
        self.act(ANNA, "ask", kind="show", source="tvdb", id=81189, seasons=[1])
        # The same series is recognized when it is found on TMDB later.
        self.tmdb()
        self.assertEqual(self.show(BEN, [1]), "You will hear about it too.")
        self.assertEqual(len(self.listed()), 1)

    def test_a_film_from_the_question_to_the_library(self):
        self.tmdb()
        self.connect()
        self.assertEqual(self.film(note="Please"), "An administrator will look at it.")
        self.assertEqual(self.film(), "You have already asked for this.")
        self.assertEqual(self.film(BEN), "You will hear about it too.")
        entry, = self.listed()
        self.assertEqual((entry["status"], [person["account"] for person in entry["people"]], entry["people"][0]["note"]), ("Waiting", ["anna", "ben"], "Please"))
        requests.tick(app.db)
        self.assertEqual(self.world.posts, [])  # Nothing happens before somebody approves it.
        self.act(ADMIN, "approve", id=entry["id"], options={"profile": 6, "folder": ""})
        requests.tick(app.db)
        method, path, body = self.world.posts[-1]
        self.assertEqual((method, path, body["tmdbId"], body["qualityProfileId"], body["rootFolderPath"], body["monitored"], body["addOptions"]),
                         ("POST", "movie", 603, 6, "/films", True, {"searchForMovie": True}))
        self.world.queue = [{"movieId": 7, "size": 100, "sizeleft": 25}]
        self.later()
        entry, = self.listed(ANNA)
        self.assertEqual((entry["status"], entry["progress"]), ("Getting", .75))
        self.world.movies[7]["hasFile"] = True
        self.later()
        entry, = self.listed(ANNA)
        self.assertEqual((entry["status"], entry["progress"]), ("Available", None))
        self.assertEqual(len(self.world.posts), 1)
        with self.assertRaisesRegex(ValueError, "already available"):
            self.film(BEN)
        self.assertEqual(self.act(BEN, "search", text="x")["results"][0]["state"], "Available")

    def test_a_film_radarr_has_already(self):
        self.tmdb()
        self.connect()
        self.world.movies[3] = {"id": 3, "tmdbId": 603, "monitored": False, "hasFile": False}
        self.assertEqual(self.film(ADMIN), "Approved. It will be fetched now.")
        requests.tick(app.db)
        self.assertEqual([entry[:2] for entry in self.world.posts], [("PUT", "movie/3"), ("POST", "command")])
        self.assertTrue(self.world.movies[3]["monitored"])
        # Removed there: it is not added again by itself.
        del self.world.movies[3]
        self.later()
        self.later()
        entry, = self.listed()
        self.assertIn("no longer lists this", entry["problem"])
        self.assertEqual(len(self.world.posts), 2)
        self.act(ADMIN, "retry", id=entry["id"])
        requests.tick(app.db)
        self.assertEqual((self.world.posts[-1][1], self.listed()[0]["problem"]), ("movie", None))

    def test_seasons(self):
        self.tmdb()
        self.connect()
        self.show(seasons=[1])
        self.assertEqual(self.show(BEN, [1, 2]), "An administrator will look at it.")
        self.assertEqual([(entry["seasons"], [person["account"] for person in entry["people"]]) for entry in self.listed()], [([2], ["ben"]), ([1], ["anna", "ben"])])
        first = self.listed()[1]["id"]
        self.world.old = True
        self.act(ADMIN, "approve", id=first, options={})
        requests.tick(app.db)
        body = self.world.posts[-1][2]
        self.assertEqual((body["tvdbId"], body["seasons"], body["languageProfileId"]), (81189, [{"seasonNumber": number, "monitored": number == 1} for number in (0, 1, 2)], 1))
        self.act(ADMIN, "approve", id=self.listed()[0]["id"], options={}, seasons=[2])
        requests.tick(app.db)
        self.assertEqual([(method, path) for method, path, _ in self.world.posts[1:]], [("PUT", "series/7"), ("POST", "command")])
        self.assertEqual(self.world.posts[-1][2], {"name": "SeasonSearch", "seriesId": 7, "seasonNumber": 2})
        self.assertEqual([season["monitored"] for season in self.world.series[7]["seasons"]], [False, True, True])
        self.world.series[7]["seasons"] = [{"seasonNumber": 1, "statistics": {"episodeFileCount": 2, "totalEpisodeCount": 2}}, {"seasonNumber": 2, "statistics": {"episodeFileCount": 1, "totalEpisodeCount": 3}}]
        self.later()
        self.assertEqual({entry["seasons"][0]: (entry["status"], entry["have"]) for entry in self.listed()}, {1: ("Available", {"1": [2, 2]}), 2: ("Getting", {"2": [1, 3]})})
        self.assertIn("nothing left", self.show(ANNA, [1]))
        for wrong in ([], [0], [9], ["1"], None):
            with self.subTest(wrong), self.assertRaisesRegex(ValueError, "Choose the seasons"):
                self.act(ANNA, "ask", kind="show", source="tmdb", id=1396, seasons=wrong)

    def test_what_a_service_complains_about(self):
        self.tmdb()
        self.connect("Radarr")
        self.film(ADMIN)
        self.world.refuse = (400, [{"errorMessage": "This path is taken"}])
        requests.tick(app.db)
        entry, = self.listed()
        self.assertEqual((entry["status"], entry["problem"]), ("Approved", "Radarr answered with 400: This path is taken"))
        self.world.refuse = (401, {})
        self.later()
        self.assertEqual(self.listed()[0]["problem"], "Radarr refused the API key")
        self.world.refuse = None
        self.later()
        self.assertEqual((self.listed()[0]["status"], self.listed()[0]["problem"]), ("Getting", None))

    def test_without_the_services_the_library_tells(self):
        self.tmdb()
        flow = self.db.execute("SELECT id FROM flows").fetchone()[0]
        with self.db:
            libraries.create(self.db, {"name": "Films", "path": str(self.media), "flow": flow})
        extra = self.root / "finished"
        (extra / "Some Show (2008)" / "Season 1").mkdir(parents=True)
        self.configure(folders=[str(extra)])
        self.film()
        self.show()
        self.film(key=604)
        (extra / "Some Show (2008)" / "Season 1" / "Some.Show.S01E01-E02.mkv").write_bytes(b"0" * 2000)
        folder = self.media / "Matrix, The"
        folder.mkdir()
        (folder / "The.Matrix.1999.1080p.mkv").write_bytes(b"0" * 2000)
        (self.media / "Second (2004)").mkdir()
        (self.media / "Second (2004)" / "trailer.mkv").write_bytes(b"0" * 2000)
        (self.media / "Second (2004)" / "poster.jpg").write_bytes(b"0" * 2000)
        self.later()
        self.assertEqual({entry["title"]: entry["status"] for entry in self.listed()}, {"The Matrix": "Available", "Some Show": "Waiting", "Second": "Waiting"})
        self.assertEqual(next(entry["have"] for entry in self.listed() if entry["kind"] == "show"), {"1": [2, 2], "2": [0, 3]})
        # The year may be off by one, the original title counts, and so does the name of the folder.
        (self.media / "Second (2004)" / "video.mkv").write_bytes(b"0" * 2000)
        self.later()
        self.assertEqual(self.listed()[-1]["status"], "Available")
        self.act(ADMIN, "remove", id=next(entry["id"] for entry in self.listed() if entry["title"] == "The Matrix"))
        with self.assertRaisesRegex(ValueError, "already in the library"):
            self.film()

    def test_limits_are_whole_numbers_on_postgresql(self):
        con = Mock()
        con.execute.return_value.fetchone.return_value = (Decimal(3),)
        self.assertIs(type(requests.used(con, "anna", "film", 7, 0)), int)

    def test_limits_and_trust(self):
        self.tmdb()
        self.configure(films=1, seasons=2, days=7, automatic=["ben"])
        self.film()
        with self.assertRaisesRegex(ValueError, "1 movies in 7 days"):
            self.film(key=604)
        self.assertEqual(requests.details(self.db, ANNA)["limits"]["film"], {"used": 1, "most": 1, "days": 7})
        self.act(ADMIN, "decline", id=self.listed()[0]["id"], reason="No")
        self.film(key=604)  # What was declined does not count.
        self.assertEqual(self.show(), "An administrator will look at it.")
        self.act(ANNA, "withdraw", id=next(entry["id"] for entry in self.listed(ANNA) if entry["kind"] == "show"))
        self.assertEqual(self.show(BEN), "Approved.")
        self.film(BEN)
        self.film(ADMIN, 604)
        with self.assertRaises(ValueError):
            self.configure(automatic=["nobody"])
        for wrong in ({"films": -1}, {"days": 0}, {"service": "Carrier pigeon"}, {"language": "../x"}, {"folders": ["relative"]}, {"folders": [str(app.DATA)]}, {"Radarr": {"profile": "1"}}):
            with self.subTest(wrong), self.assertRaises(ValueError):
                self.configure(**wrong)

    def test_answers_and_privacy(self):
        self.tmdb()
        self.film(note="secret")
        self.assertEqual(self.listed(BEN), [])
        key = self.listed()[0]["id"]
        with self.assertRaisesRegex(ValueError, "no longer in the list"):
            self.act(BEN, "withdraw", id=key)
        for action in ("approve", "decline", "done", "retry", "remove", "settings", "choices"):
            with self.subTest(action), self.assertRaises(PermissionError):
                self.act(ANNA, action, id=key)
        self.assertFalse({"settings", "accounts", "services"} & requests.details(self.db, ANNA).keys())
        self.film(BEN)
        self.assertEqual([person["account"] for person in self.listed(BEN)[0]["people"]], ["ben"])
        self.act(ADMIN, "decline", id=key, reason="Seen it")
        self.assertEqual(self.listed(ANNA)[0]["reason"], "Seen it")
        with self.assertRaisesRegex(ValueError, "answered already"):
            self.act(ANNA, "withdraw", id=key)
        self.act(ADMIN, "approve", id=key, options={})
        self.act(ADMIN, "done", id=key)
        self.assertEqual((self.listed()[0]["status"], self.listed()[0]["reason"]), ("Available", None))
        self.act(ADMIN, "remove", id=key)
        self.assertEqual(self.listed(), [])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM media_request_people").fetchone()[0], 0)

    def test_messages(self):
        self.tmdb()
        self.configure(mail=True, service="Discord")
        mails, posts = [], []
        with patch.object(native_email, "send_configured", lambda config, to, title, body: mails.append((to, title)) or 1), \
                patch.object(notification_delivery, "send", lambda provider, title, body: posts.append((provider, title)) or "Delivered"):
            self.film()
            requests.tick(app.db)
            self.assertEqual((mails, posts), ([(["owner@example.org"], "anna asks for The Matrix (1999)")], [("Discord", "anna asks for The Matrix (1999)")]))
            key = self.listed()[0]["id"]
            self.act(ADMIN, "decline", id=key, reason="No")
            self.act(ADMIN, "approve", id=key, options={})
            self.act(ADMIN, "done", id=key)
            requests.tick(app.db)
            self.assertEqual([title for _, title in mails[1:]], ["Declined: The Matrix (1999)", "Approved: The Matrix (1999)", "Now available: The Matrix (1999)"])
        with patch.object(native_email, "send_configured", lambda *args: 2), self.assertLogs("media_requests", "WARNING"):
            self.film(BEN, 604)
            for _ in range(requests.NEWS_TRIES):
                with self.db:
                    self.db.execute("UPDATE media_request_news SET due=0")
                requests.send_news(app.db)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM media_request_news").fetchone()[0], 0)

    def test_accounts_that_change(self):
        self.tmdb()
        self.configure(automatic=["ben"])
        self.film()
        self.show(BEN)
        with self.db:
            local_accounts.mutate(self.db, {"action": "edit", "originalName": "ben", "name": "benno"}, ADMIN, "")
        self.assertEqual(self.listed(("benno", "viewer"))[0]["title"], "Some Show")
        self.assertEqual(requests.settings(self.db)["automatic"], ["benno"])
        with self.db:
            for name in ("benno", "anna"):
                local_accounts.mutate(self.db, {"action": "delete", "originalName": name}, ADMIN, "")
        # What was approved goes on, what waited is gone.
        self.assertEqual([(entry["title"], entry["people"]) for entry in self.listed()], [("Some Show", [])])
        self.assertEqual(requests.settings(self.db)["automatic"], [])

    def test_pictures(self):
        class Answer:
            def __init__(self, raw):
                self.read = lambda size: raw
            __enter__ = lambda self: self
            __exit__ = lambda self, *args: None
        self.addCleanup(requests._pictures.clear)
        with patch.object(requests, "urlopen", lambda request, timeout: asked.append(request.full_url) or Answer(raw)):
            asked, raw = [], JPEG
            self.assertEqual(requests.picture("tmdb/a.jpg"), (JPEG, "image/jpeg"))
            requests.picture("tmdb/a.jpg")
            self.assertEqual(asked, ["https://image.tmdb.org/t/p/w342/a.jpg"])
            for wrong in ("tmdb/../a.jpg", "else/a.jpg", "tmdb//a.jpg", "tmdb/a.svg", "tmdb/a.jpg?x", "tmdb/a.jpg\n"):
                self.assertIsNone(requests.picture(wrong))
            raw = b"<html>"
            self.assertIsNone(requests.picture("tvdb/b/c.jpg"))
        self.assertIsNone(requests.picture_of("https://example.org/a.jpg"))

    def test_an_answer_given_meanwhile_wins(self):
        self.tmdb()
        self.connect("Radarr")
        self.film(ADMIN)
        key = self.listed()[0]["id"]

        def slow(link, chosen, entry):
            with closing(app.db()) as con:
                requests.act(con, app.DATA, {"action": "decline", "id": key}, ADMIN, "")
            return 7
        with patch.object(requests, "send_film", slow), patch.object(requests, "follow", lambda link, entry: False):
            requests.advance(app.db, key)
        self.assertEqual(self.listed()[0]["status"], "Declined")


class Torrents(RequestCase):
    """Approved requests that an administrator has fetched as torrents."""

    def setUp(self):
        super().setUp()
        self.tmdb()
        self.states, self.added = {}, []

        def add(con, data, source, folder="", *, label="", actor=("", ""), ip=""):
            self.assertFalse(con.in_transaction)
            if not source.startswith("magnet:"):
                raise ValueError("Enter a magnet link")
            self.added.append((source, label))
            key = int(source.removeprefix("magnet:"))
            self.states.setdefault(key, {"status": "downloading", "name": f"Torrent {key}", "progress": .5, "error": None, "path": None})
            return key
        self.enterContext(patch.object(torrents, "add", add))
        self.enterContext(patch.object(torrents, "status", lambda con, key: self.states.get(key)))

    def complete(self, key, *names):
        folder = self.root / "done" / f"Torrent {key}"
        folder.mkdir(parents=True)
        for name in names:
            (folder / name).write_bytes(b"0" * 2_000_000)
        self.states[key].update(status="complete", progress=1, path=str(folder))

    def test_a_film(self):
        self.connect("Radarr")
        self.film()
        key = self.listed()[0]["id"]
        with self.assertRaisesRegex(ValueError, "Approve this request first"):
            self.act(ADMIN, "torrent", id=key, torrent="magnet:1")
        with self.assertRaises(PermissionError):
            self.act(ANNA, "torrent", id=key, torrent="magnet:1")
        with self.assertRaisesRegex(ValueError, "magnet"):
            self.act(ADMIN, "approve", id=key, torrent="nonsense")
        self.assertEqual((self.listed()[0]["status"], self.added), ("Waiting", []))
        self.act(ADMIN, "approve", id=key, torrent="magnet:1")
        self.assertEqual(self.added, [("magnet:1", "The Matrix (1999)")])
        self.later()
        entry = self.listed()[0]
        self.assertEqual((entry["status"], entry["progress"], entry["torrents"]), ("Getting", .5, [{"name": "Torrent 1", "done": False}]))
        self.assertNotIn("torrents", self.listed(ANNA)[0])
        self.assertEqual(self.world.posts, [])  # Radarr is left out of it.
        self.complete(1, "anything.mkv")
        self.later()
        self.assertEqual(self.listed()[0]["status"], "Available")

    def test_a_series_in_several_torrents(self):
        self.show()
        key = self.listed()[0]["id"]
        self.act(ADMIN, "approve", id=key)
        self.act(ADMIN, "torrent", id=key, torrent="magnet:1")
        self.act(ADMIN, "torrent", id=key, torrent="magnet:1")
        self.complete(1, "Other.Name.S01E01.mkv", "Other.Name.S01E02.mkv")
        self.later()
        entry = self.listed()[0]
        self.assertEqual((entry["status"], entry["have"], len(entry["torrents"])), ("Getting", {"1": [2, 2], "2": [0, 3]}, 1))
        self.act(ADMIN, "torrent", id=key, torrent="magnet:2")
        del self.states[1]  # What is complete may leave the list.
        self.states[2].update(status="failed", error="The disk is full")
        self.later()
        self.assertEqual(self.listed()[0]["problem"], "The disk is full")
        self.complete(2, *(f"Other.Name.S02E0{number}.mkv" for number in (1, 2, 3)))
        self.later()
        entry = self.listed()[0]
        self.assertEqual((entry["status"], entry["problem"]), ("Available", None))

    def test_a_torrent_that_was_removed(self):
        self.connect("Radarr")
        self.film(ADMIN)
        key = self.listed()[0]["id"]
        self.act(ADMIN, "torrent", id=key, torrent="magnet:1")
        self.states.clear()
        self.later()
        self.later()
        self.assertIn("was removed", self.listed()[0]["problem"])
        self.assertEqual(self.world.posts, [])
        self.act(ADMIN, "retry", id=key)
        self.later()
        self.assertEqual((self.listed()[0]["status"], self.listed()[0]["torrents"], self.world.posts[0][1]), ("Getting", [], "movie"))


@unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg is not installed")
class Playing(RequestCase):
    def test_what_is_available_can_be_played(self):
        self.tmdb()
        self.film()
        key = self.listed()[0]["id"]
        test_player.film(self.media / "The Matrix (1999)" / "The.Matrix.1999.mkv", 5)
        with self.db:
            libraries.create(self.db, {"name": "Films", "path": str(self.media), "flow": self.db.execute("SELECT id FROM flows").fetchone()[0], "enabled": False})
        self.act(ADMIN, "approve", id=key)
        self.act(ADMIN, "done", id=key)
        self.assertFalse(requests.details(self.db, ADMIN)["player"])
        with self.assertRaisesRegex(ValueError, "does not have this yet"):
            self.act(ANNA, "play", id=key)
        library, = self.db.execute("SELECT id FROM libraries WHERE name='Films'").fetchone()
        player.act(self.db, app.DATA, {"action": "configure", "libraries": {str(library): ["anna"]}, "hardware": "none", "conversions": 1}, ADMIN, "")
        player.scan(app.db, app.DATA)
        self.assertTrue(requests.details(self.db, ANNA)["player"])
        self.assertRegex(self.act(ANNA, "play", id=key)["address"], r"^#player/film/\d+$")
        self.assertRegex(self.act(ANNA, "look", kind="film", source="tmdb", id=603)["play"], r"^#player/film/\d+$")
        # Ben may not play from this library, and did not ask for the film.
        self.assertFalse(requests.details(self.db, BEN)["player"])
        self.assertIsNone(self.act(BEN, "look", kind="film", source="tmdb", id=603)["play"])
        with self.assertRaisesRegex(ValueError, "no longer in the list"):
            self.act(BEN, "play", id=key)


class Doors(DeskCase):
    def test_who_may_open_the_page(self):
        self.account()
        self.account("viewer", "viewer")
        only = console_permissions.role_for_mask(console_permissions.FLAGS["Requests"])
        self.account("family", only)
        self.account("files", console_permissions.role_for_mask(console_permissions.FLAGS["Files"]))
        self.serve()
        self.assertEqual(self.call("GET", "/requests")[0], 401)
        for name, expected in (("owner", 200), ("viewer", 200), ("family", 200), ("files", 403)):
            with self.subTest(name):
                cookie = self.sign_in(name)[1]["Set-Cookie"].split(";")[0]
                self.assertEqual(self.call("GET", "/requests", cookie=cookie)[0], expected)
                self.assertEqual(self.call("POST", "/requests", document={"action": "search", "text": "x"}, cookie=cookie)[0], 400 if expected == 200 else 403)
                self.assertEqual(self.call("POST", "/requests", document={"action": "choices", "kind": "film"}, cookie=cookie)[0], 200 if name == "owner" else 403)
                self.assertEqual(self.call("GET", "/request-picture/x", cookie=cookie)[0], 404 if expected == 200 else 403)
                self.assertEqual(self.call("GET", "/", cookie=cookie)[0], 200)
        cookie = self.sign_in("family")[1]["Set-Cookie"].split(";")[0]
        self.assertEqual(json.loads(self.call("GET", "/api", cookie=cookie)[2])["permissions"], ["Requests"])
        self.assertEqual(self.call("POST", "/flows", document={}, cookie=cookie)[0], 403)


del DeskCase

if __name__ == "__main__":
    unittest.main()
