"""Following feeds, channels and playlists."""
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch

import app
import arrivals
import feeds

RSS = """<?xml version="1.0"?><rss version="2.0"><channel><title>The Show</title>{}<item><title>Only text</title></item></channel></rss>"""
ITEM = """<item><title>{0}</title><guid>{1}</guid><pubDate>{2:02} Dec 2026 10:00:00 GMT</pubDate>
<enclosure url="{3}/{1}.mp3?x=1" type="audio/mpeg" length="1"/></item>"""
# Stands in for yt-dlp: lists what list.json holds and "downloads" by writing the address.
FAKE = """#!{0}
import json, pathlib, sys
args, here = sys.argv[1:], pathlib.Path({1!r})
assert args[-2] == "--" and "default,-generic" in args
if "--dump-single-json" in args:
    print((here / "list.json").read_text())
elif args[-1].endswith("bad"):
    sys.exit("ERROR: [site] bad: Video unavailable")
else:
    pathlib.Path("file.mkv" if "--extract-audio" not in args else "file.opus").write_text(args[-1])
    print(json.dumps({{"title": "Title: " + args[-1][-2:], "upload_date": "20261224"}}))
"""


class FeedTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.folder = self.root / "inbox"
        self.folder.mkdir()
        self.enterContext(patch.object(app, "DATA", self.root / "data"))
        self.enterContext(patch.object(arrivals, "SPARE_BYTES", 0))
        app.setup()
        self.db = self.enterContext(closing(app.db()))
        self.body, self.broken, test = "", set(), self

        class Site(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                name = self.path.strip("/").partition(".")[0]
                raw = test.body.encode() if self.path == "/feed" else name.encode() * 10
                self.send_response(404 if name in test.broken else 200)
                self.send_header("Content-Length", str(len(raw) + (name == "short")))
                self.end_headers()
                self.wfile.write(raw)

        self.server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Site))
        Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        self.address = f"http://127.0.0.1:{self.server.server_port}"

    def offer(self, *items):
        self.body = RSS.format("".join(ITEM.format(title, key, day, self.address) for title, key, day in items))

    def follow(self, **values):
        settings = {"kind": "feed", "url": self.address + "/feed", "folder": str(self.folder), "words": "", "minutes": 60, "first": 1,
                    "height": 0, "audio": False, "enabled": True}
        feeds.act(self.db, self.root / "data", {"action": "save", "id": None, **settings, **values}, ("Ann", "admin"), "::1")

    def check(self, now=1000):
        return feeds.attempt(self.db, feeds.feeds(self.db)[-1], now=now)

    def here(self):
        return sorted(path.name for path in self.folder.iterdir())

    def test_only_new_episodes_come_after_the_start(self):
        self.offer(("One", "a", 1), ("Three", "c", 3), ("Two", "b", 2))
        self.follow()
        state = self.check()
        self.assertEqual((state["name"], state["fetched"], state["next"], self.here()), ("The Show", 1, 4600, ["2026-12-03 Three.mp3"]))
        self.assertEqual((self.folder / "2026-12-03 Three.mp3").read_bytes(), b"c" * 10)
        (self.folder / "2026-12-03 Three.mp3").unlink()
        self.offer(("One", "a", 1), ("Three", "c", 3), ("Two", "b", 2), ("Four / 4: x", "d", 4), ("Four / 4: x", "e", 4))
        self.assertEqual(self.check()["fetched"], 3)
        self.assertEqual(self.here(), ["2026-12-04 Four 4 - x (2).mp3", "2026-12-04 Four 4 - x.mp3"])

    def test_words_choose_and_a_round_has_an_end(self):
        self.offer(*((f"News {day}", f"n{day}", day) for day in range(1, 8)), ("Talk", "t", 9))
        self.follow(words="news, extra", first=5)
        with patch.object(feeds, "A_ROUND", 2):
            state = self.check()
            self.assertEqual((state["next"], self.here()), (1000, ["2026-12-03 News 3.mp3", "2026-12-04 News 4.mp3"]))
            self.check()
            self.assertEqual(self.check()["fetched"], 5)
        self.assertNotIn("2026-12-09 Talk.mp3", self.here())

    def test_a_failed_episode_is_tried_again_and_then_given_up(self):
        self.offer(("Short", "short", 1), ("Good", "good", 2), ("Gone", "gone", 3))
        self.broken.add("gone")
        self.follow(first=9)
        for attempt in range(feeds.TRIES):
            state = self.check()
            self.assertIn("Gone: HTTP Error 404", state["failure"])
            self.assertEqual("Given up" in state["failure"], attempt == feeds.TRIES - 1)
        state = self.check()
        self.assertEqual((state["failure"], self.here()), (None, ["2026-12-02 Good.mp3"]))

    def test_an_unreadable_feed_is_reported(self):
        self.offer(("One", "a", 1))
        self.follow()
        self.body = "<html><body>Moved</body></html>"
        self.assertIn("not an RSS", self.check()["error"])
        self.assertEqual(feeds.problems(self.db)[0]["reason"], feeds.feeds(self.db)[0]["state"]["error"])
        self.offer(("One", "a", 1))
        self.assertNotIn("error", self.check())
        self.assertEqual(self.here(), ["2026-12-01 One.mp3"])

    def test_atom_and_what_is_refused(self):
        name, items = feeds.read_feed(b"""<feed xmlns="http://www.w3.org/2005/Atom"><title>A</title><entry><id>1</id><title>T</title>
            <updated>2026-12-05T10:00:00Z</updated><link href="https://x.example/p"/><link rel="enclosure" href="https://x.example/f.m4a"/></entry></feed>""")
        self.assertEqual((name, items[0]["url"], feeds.file_name("T", items[0]["date"], ".m4a")), ("A", "https://x.example/f.m4a", "2026-12-05 T.m4a"))
        with self.assertRaises(ValueError):
            feeds.read_feed(b'<!DOCTYPE rss [<!ENTITY a "b">]><rss><channel/></rss>')
        self.offer()
        with self.assertRaisesRegex(ValueError, "nothing to download"):
            self.follow()
        self.offer(("One", "a", 1))
        for values in ({"url": "file:///etc/passwd"}, {"minutes": 5}, {"first": -1}, {"height": 7}, {"folder": str(self.root / "data")},
                       {"kind": "x"}, {"audio": 1}, {"id": 12}):
            with self.subTest(values), self.assertRaises(ValueError):
                self.follow(**values)
        self.assertEqual(feeds.file_name("ä" * 200, 0, ".mp3"), "ä" * 90 + ".mp3")

    def test_a_channel(self):
        fake = self.root / "yt-dlp"
        fake.write_text(FAKE.format(sys.executable, str(self.root)))
        fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
        self.enterContext(patch.dict(os.environ, {"NOCTIFLUX_YTDLP": str(fake), "NOCTIFLUX_FFMPEG": str(fake)}))

        def video(name, **values):
            return {"id": name, "ie_key": "Site", "url": "https://127.0.0.1/" + name, "title": name, **values}

        def offer(*videos):
            (self.root / "list.json").write_text(json.dumps({"title": "Channel", "entries": [{"id": "tab", "entries": list(videos)}, None]}))

        offer(video("v1"), video("v0"))
        self.follow(kind="video", url="https://127.0.0.1/@channel", height=720)
        self.assertEqual((self.check()["name"], self.here()), ("Channel", ["2026-12-24 Title - v1.mkv"]))
        offer(video("live", live_status="is_live"), video("v2"), video("bad"), video("v1"), video("v0"))
        self.assertEqual(self.check()["failure"], "bad: [site] bad: Video unavailable")
        self.assertEqual(self.here(), ["2026-12-24 Title - v1.mkv", "2026-12-24 Title - v2.mkv"])
        self.assertFalse(list(self.folder.glob(".noctiflux*")))

    def test_removing_forgets_everything(self):
        self.offer(("One", "a", 1))
        self.follow()
        self.check()
        feeds.act(self.db, self.root / "data", {"action": "remove", "id": 1}, ("Ann", "admin"), "::1")
        self.assertEqual((feeds.details(self.db)["feeds"], self.db.execute("SELECT COUNT(*) FROM feed_items").fetchone()[0]), ([], 0))
        self.assertEqual(self.here(), ["2026-12-01 One.mp3"])


if __name__ == "__main__":
    unittest.main()
