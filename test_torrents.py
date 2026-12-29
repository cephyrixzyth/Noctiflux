"""Torrents, downloaded from a second client on this computer."""
import base64
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import tempfile
from threading import Thread
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import app
import arrivals
import credential_store
import feeds
import torrents

try:
    import libtorrent as lt
except ImportError:
    lt = None

QUIET = {"enable_dht": False, "enable_lsd": False, "enable_upnp": False, "enable_natpmp": False}
ADMIN = (("Ann", "admin"), "::1")


@unittest.skipIf(lt is None, "libtorrent is not installed")
class TorrentTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.folder, self.away = self.root / "inbox", self.root / "away"
        self.folder.mkdir()
        self.away.mkdir()
        self.enterContext(patch.object(app, "DATA", self.root / "data"))
        self.enterContext(patch.object(arrivals, "SPARE_BYTES", 0))
        self.enterContext(patch.object(torrents, "ROUND_SECONDS", .2))
        app.setup()
        self.db = self.enterContext(closing(app.db()))
        self.engine = self.new_engine()
        self.addCleanup(lambda: torrents.engine.close())
        self.seeder = lt.session({**QUIET, "listen_interfaces": "127.0.0.1:0", "allow_multiple_connections_per_ip": True})
        self.site()
        self.port = free_port()
        self.settings()

    def new_engine(self):
        engine = torrents.Engine()
        engine.data = self.root / "data"
        patcher = patch.object(torrents, "engine", engine)
        patcher.start()
        self.addCleanup(patcher.stop)
        return engine

    def site(self):
        """A tracker that knows one peer, and a place for torrent files."""
        self.pages, test = {}, self

        class Site(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                path = urlsplit(self.path)
                if path.path == "/go":
                    self.send_response(302)
                    self.send_header("Location", parse_qs(path.query)["to"][0])
                    self.send_header("Content-Length", "0")
                    return self.end_headers()
                if path.path == "/announce":
                    body = lt.bencode({b"interval": 5, b"min interval": 1, b"peers": b"\x7f\0\0\1" + test.seeder.listen_port().to_bytes(2)})
                else:
                    body = test.pages.get(path.path, b"nothing")
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Site))
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.address = f"http://127.0.0.1:{server.server_port}"

    def settings(self, **values):
        self.act("settings", **{**torrents.DEFAULTS, "enabled": True, "folder": str(self.folder), "port": self.port,
                                "discover": False, **values})

    def act(self, action, **values):
        torrents.act(self.db, self.root / "data", {"action": action, **values}, *ADMIN)

    def offer(self, name="Show", files=None, share=True):
        """Make a torrent and share it. Answers its content."""
        files = files or {"one.mkv": 600_000, "extra/two.txt": 40_000}
        top = self.away / name
        if isinstance(files, int):
            top.write_bytes(os.urandom(files))
        else:
            for path, size in files.items():
                (top / path).parent.mkdir(parents=True, exist_ok=True)
                (top / path).write_bytes(os.urandom(size))
        made = lt.create_torrent(lt.list_files(str(top)))
        made.add_tracker(self.address + "/announce")
        lt.set_piece_hashes(made, str(self.away))
        raw = lt.bencode(made.generate())
        if share:
            params = lt.load_torrent_buffer(raw)
            params.save_path = str(self.away)
            self.seeder.add_torrent(params)
        return raw

    def add(self, raw, **values):
        self.act("add", file=base64.b64encode(raw).decode(), choose=False, **values)
        return self.shown()[-1]["id"]

    def shown(self):
        return torrents.details(self.db)["torrents"]

    def until(self, wanted, key=1, seconds=40):
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            torrents.engine.round(self.db)
            entry = next((entry for entry in self.shown() if entry["id"] == key), None)
            if (entry and entry["status"]) == wanted:
                return entry
            time.sleep(.1)
        self.fail(f"Not {wanted}: {self.shown()}")

    def here(self):
        return sorted(str(path.relative_to(self.folder)) for path in self.folder.rglob("*")
                      if path.is_file() and ".noctiflux-fetch" not in path.parts)

    def test_download_share_and_finish(self):
        key = self.add(self.offer())
        self.assertEqual(torrents.status(self.db, key)["path"], None)
        entry = self.until("Sharing")
        self.assertEqual((entry["name"], entry["size"], self.here()), ("Show", 640_000, ["Show/extra/two.txt", "Show/one.mkv"]))
        self.assertEqual((self.folder / "Show/one.mkv").read_bytes(), (self.away / "Show/one.mkv").read_bytes())
        self.assertEqual(torrents.status(self.db, key), {"status": "complete", "name": "Show", "progress": 1, "error": None,
                                                         "path": str(self.folder / "Show")})
        # A library may take the file away while it is still being shared.
        (self.folder / "Show/one.mkv").unlink()
        torrents.engine.round(self.db)
        self.assertEqual((self.here(), self.shown()[0]["status"]), (["Show/extra/two.txt"], "Sharing"))
        self.act("stop", id=key)
        self.until("Complete")
        self.assertEqual((self.here(), [path.name for path in self.folder.iterdir()]), (["Show/extra/two.txt"], ["Show"]))
        self.assertFalse(list((self.root / "data/torrents").glob("*")))
        self.act("remove", id=key)
        torrents.engine.round(self.db)
        self.assertEqual((self.shown(), torrents.status(self.db, key), self.here()), ([], None, ["Show/extra/two.txt"]))

    def test_without_sharing_and_a_taken_name(self):
        self.settings(ratio=0)
        (self.folder / "film.mkv").write_text("mine")
        self.add(self.offer("film.mkv", 300_000))
        self.assertEqual(self.until("Complete")["target"], "film (2).mkv")
        self.assertEqual(((self.folder / "film.mkv").read_text(), self.here()), ("mine", ["film (2).mkv", "film.mkv"]))
        self.assertEqual((self.folder / "film (2).mkv").read_bytes(), (self.away / "film.mkv").read_bytes())
        self.assertFalse(list(self.folder.glob(".noctiflux*")))

    def test_a_disk_without_hard_links(self):
        with patch.object(os, "link", side_effect=PermissionError):
            self.add(self.offer())
            self.assertIn("two names", self.until("Complete")["note"])
        self.assertEqual(self.here(), ["Show/extra/two.txt", "Show/one.mkv"])

    def test_a_magnet_link_and_choosing_files(self):
        link = lt.make_magnet_uri(lt.load_torrent_buffer(self.offer()))
        self.act("add", source=self.address + "/go?" + "to=" + link.replace("&", "%26"), choose=True)
        self.until("Choose files")
        time.sleep(.5)
        self.until("Choose files")
        files = torrents.engine.look(1)["files"]
        self.assertEqual({item["name"]: item["done"] for item in files}, {"Show/one.mkv": 0, "Show/extra/two.txt": 0})
        large = next(item["index"] for item in files if item["name"].endswith("mkv"))
        with self.assertRaisesRegex(ValueError, "at least one"):
            self.act("files", id=1, skip=[item["index"] for item in files])
        self.act("files", id=1, skip=[large])
        self.until("Sharing", seconds=90)
        self.assertEqual(self.here(), ["Show/extra/two.txt"])
        with self.assertRaisesRegex(ValueError, "already here"):
            self.act("files", id=1, skip=[item["index"] for item in files if item["index"] != large])
        (self.folder / "Show/extra/two.txt").unlink()
        self.act("files", id=1, skip=[])
        self.until("Downloading")
        self.until("Sharing", seconds=90)
        self.assertEqual(self.here(), ["Show/one.mkv"])  # The other one was delivered before, and is not brought back.

    def test_choosing_keeps_the_only_peer(self):
        link = lt.make_magnet_uri(lt.load_torrent_buffer(self.offer())).split("&tr=")[0]
        self.act("add", source=f"{link}&x.pe=127.0.0.1:{self.seeder.listen_port()}", choose=True)
        self.until("Choose files")
        time.sleep(1)
        self.until("Choose files")
        self.act("files", id=1, skip=[2])
        self.until("Sharing", seconds=10)

    def test_a_restart_goes_on(self):
        self.settings(download=.2)
        raw = self.offer("big.bin", 3_000_000)
        self.add(raw)
        self.until("Downloading")
        while self.shown()[0].get("done", 0) < 500_000:
            self.until("Downloading")
            time.sleep(.1)
        torrents.engine.close()
        self.new_engine()
        before = self.shown()[0]
        self.assertEqual(before["status"], "Starting")
        self.assertGreater(self.until("Downloading").get("done"), 200_000)
        self.settings()
        self.until("Sharing")
        self.assertEqual((self.folder / "big.bin").read_bytes(), (self.away / "big.bin").read_bytes())

    def test_pause_space_and_removal(self):
        raw = self.offer("big.bin", 2_000_000)
        with patch.object(arrivals, "SPARE_BYTES", 2**60):
            key = self.add(raw)
            self.assertIn("Not enough free space", self.until("Waiting")["error"])
            self.assertEqual(torrents.problems(self.db)[0]["name"], "big.bin")
        self.act("pause", id=key)
        self.until("Paused")
        self.assertEqual(self.add(raw), key)  # The same one again.
        self.act("remove", id=key)
        until = time.monotonic() + 10
        while self.shown() or self.db.execute("SELECT COUNT(*) FROM torrents").fetchone()[0]:
            torrents.engine.round(self.db)
            time.sleep(.1)
            self.assertLess(time.monotonic(), until)
        self.assertFalse(list(self.folder.iterdir()))

    def test_the_folder_goes_away_and_comes_back(self):
        self.add(self.offer())
        self.folder.rename(self.root / "unplugged")
        self.assertIn("not available", self.until("Error")["error"])
        (self.root / "unplugged").rename(self.folder)
        self.until("Sharing")

    def test_watch_folder(self):
        watch = self.root / "watch"
        watch.mkdir()
        self.settings(watch=str(watch))
        for name, content in (("a.torrent", self.offer()), ("b.torrent", b"no"), ("c.magnet", b"http://127.0.0.1/x"), ("d.txt", b"d")):
            (watch / name).write_bytes(content)
            os.utime(watch / name, (1, 1))
        self.until("Sharing")
        self.assertEqual(sorted(os.listdir(watch)), ["a.torrent.added", "b.torrent.failed", "c.magnet.failed", "d.txt"])

    def test_a_feed_hands_its_torrents_over(self):
        self.pages["/x.torrent"] = self.offer()
        magnet = "magnet:?xt=urn:btih:" + "ab" * 20
        self.pages["/feed"] = f"""<rss><channel><title>T</title><item><title>One</title><guid>1</guid><link>{self.address}/x.torrent</link></item>
            <item><title>Two</title><guid>2</guid><link>{magnet}</link></item></channel></rss>""".encode()
        feeds.act(self.db, self.root / "data", {"action": "save", "id": None, "kind": "feed", "url": self.address + "/feed", "folder": str(self.folder),
                                                "words": "", "minutes": 60, "first": 5, "height": 0, "audio": False, "enabled": True}, *ADMIN)
        feeds.attempt(self.db, feeds.feeds(self.db)[0])
        self.assertEqual(sorted(entry["name"] for entry in self.shown()), ["Show", "Two"])
        self.settings(enabled=False)
        self.assertEqual({entry["status"] for entry in self.shown()}, {"Starting"} if torrents.config(self.db)["enabled"] else {"Off"})
        with self.assertRaisesRegex(ValueError, "Turn on torrents"):
            feeds.take(self.db, {"url": magnet, "type": "", "title": ""}, {"kind": "feed"}, self.folder)

    def test_names_that_mean_something_here(self):
        self.assertEqual([torrents.clean(name) for name in (".noctiflux-move-x", "..", "a\0b", ".ffignore", ".Noctiflux.noctiflux", "ok.mkv")],
                         ["noctiflux-move-x", "_..", "a_b", "_.ffignore", "Noctiflux.noctiflux", "ok.mkv"])

    def test_refusals(self):
        for source in ("", "ftp://x/y", "magnet:?xt=nothing", self.address + "/none", None):
            with self.subTest(source), self.assertRaises(ValueError):
                self.act("add", source=source, choose=False)
        for values in ({"port": 0}, {"ratio": -1}, {"interface": "a b"}, {"proxy_host": "x@y"}, {"folder": str(self.root / "data")},
                       {"folder": ""}, {"active": 1.5}, {"enabled": 1}):
            with self.subTest(values), self.assertRaises(ValueError):
                self.settings(**values)
        with self.assertRaisesRegex(ValueError, "no longer"):
            self.act("pause", id=9)
        self.settings(enabled=False)
        with self.assertRaisesRegex(ValueError, "turned off"):
            self.act("add", source="magnet:?xt=urn:btih:" + "ab" * 20, choose=False)

    def test_the_proxy_password_is_kept_sealed(self):
        self.settings(proxy_host="127.0.0.1", proxy_user="me", proxy_password="hush")
        self.assertNotIn("hush", self.db.execute("SELECT document FROM torrent_settings").fetchone()[0])
        self.assertNotIn("hush", json.dumps(torrents.details(self.db)))
        self.settings(proxy_host="127.0.0.1", proxy_user="me")
        self.assertEqual(torrents.config(self.db)["proxy_password"], "hush")
        self.settings(proxy_host="elsewhere", proxy_user="me")
        self.assertEqual(torrents.config(self.db)["proxy_password"], "")
        credential_store.validate(self.db)

    def test_nothing_goes_around_a_missing_proxy_or_connection(self):
        self.settings(proxy_host="127.0.0.1", proxy_port=free_port())
        self.add(self.offer())
        for _ in range(30):
            torrents.engine.round(self.db)
            time.sleep(.1)
        entry = self.shown()[0]
        self.assertEqual((entry["status"], entry["done"], entry["peers"]), ("Downloading", 0, 0))
        self.settings(interface="noct0")
        for _ in range(30):
            torrents.engine.round(self.db)
            time.sleep(.1)
        entry = self.shown()[0]
        self.assertEqual((entry["done"], entry["peers"]), (0, 0))
        self.assertIn("noct0 is missing", torrents.problems(self.db)[0]["reason"])
        self.settings()
        self.until("Sharing", seconds=90)


def free_port():
    import socket
    with closing(socket.socket()) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


if __name__ == "__main__":
    unittest.main()
