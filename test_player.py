from contextlib import closing
import http.client
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import patch
from urllib.parse import quote

import app
import auth
import libraries
import player
import processing_guards
import streams
import test_subtitle_ops

ANN = "Ann", "admin"
EVERYTHING = "mp4,mkv,webm,h264,hevc,aac,mp3,flac,stream-h264,stream-hevc"


def ffmpeg(*arguments):
    subprocess.run([shutil.which("ffmpeg"), "-v", "error", "-y", *map(str, arguments)], check=True)


def ffprobe(path, *arguments):
    return subprocess.run([shutil.which("ffprobe"), "-v", "error", *arguments, str(path)], check=True, capture_output=True, text=True).stdout


def film(path, seconds=30, *, sound="ac3", picture=("-c:v", "libx264", "-preset", "ultrafast", "-g", "48"), more=(), size="320x180"):
    path.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg("-f", "lavfi", "-i", f"testsrc2=s={size}:r=24:d={seconds}", "-f", "lavfi", "-i", f"sine=440:d={seconds}", *more, "-map", "0", "-map", "1", *(("-map", "2") if more else ()), "-pix_fmt", "yuv420p", *picture, "-c:a", sound, path)


class NameTests(unittest.TestCase):
    def test_what_names_say(self):
        for relative, wanted in {
            "The Matrix (1999)/The.Matrix.1999.1080p.BluRay.x264-GRP.mkv": ("film", "The Matrix", 1999),
            "Heat (1995)/movie.mkv": ("film", "Heat", 1995),
            "Blade.Runner.2049.2017.2160p.mkv": ("film", "Blade Runner 2049", 2017),
            "holiday at the lake.mp4": ("video", "holiday at the lake", None),
        }.items():
            found = player.guess(relative)
            self.assertEqual((found["section"], found["title"], found["year"]), wanted, relative)
        for relative, wanted in {
            "Dark (2017)/Season 1/Dark - S01E02 - Lies.mkv": ("Dark", 2017, 1, 2, "Lies"),
            "Downloads/The.Office.US.S03E04.720p.WEB.mkv": ("The Office US", None, 3, 4, "Episode 4"),
            "Doctor Who/Staffel 2/2x05 - Rise.avi": ("Doctor Who", None, 2, 5, "Rise"),
        }.items():
            found = player.guess(relative)
            self.assertEqual((found["series"], found["year"], found["season"], found["episode"], found["title"]), wanted, relative)

    def test_extras_are_left_out(self):
        self.assertTrue(player.is_extra("Heat (1995)/Heat-trailer.mkv"))
        self.assertTrue(player.is_extra("Heat (1995)/Featurettes/On set.mkv"))
        self.assertFalse(player.is_extra("Trailer Park Boys/Season 1/S01E01.mkv"))

    def test_what_a_browser_gets(self):
        video = {"index": 0, "codec": "h264", "width": 1920, "height": 1080, "deep": False, "plain": True, "turned": False, "interlaced": False, "hdr": None}
        sounds = [{"index": 1, "codec": "aac", "channels": 2, "default": True}, {"index": 2, "codec": "ac3", "channels": 6, "default": False}]
        facts = {"video": video, "sounds": sounds, "form": "mov,mp4,m4a", "bits": 6_000_000}
        can = frozenset(EVERYTHING.split(","))
        way = lambda facts=facts, **more: player.decide(facts, "a.mp4", can=can, **more)["way"]
        self.assertEqual(way(), "direct")
        self.assertEqual(way(sound=2), "copy")
        self.assertEqual(way(way="copy"), "copy")
        self.assertEqual(way(quality="720"), "convert")
        self.assertEqual(way(quality="1080"), "direct")
        self.assertEqual(way(burn=4), "convert")
        self.assertEqual(way({**facts, "video": {**video, "codec": "mpeg2video"}}), "convert")
        self.assertEqual(way({**facts, "video": {**video, "deep": True}}), "convert")
        self.assertEqual(way({**facts, "video": {**video, "codec": "hevc", "deep": True}}), "convert")
        self.assertEqual(player.decide(facts, "a.mp4", can=frozenset())["way"], "convert")


class StreamTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(streams, "_folder", self.base / "streams"))
        self.addCleanup(streams.stop_all)

    def test_key_frames_of_both_wrappings(self):
        film(self.base / "a.mkv", 40, picture=("-c:v", "libx264", "-preset", "ultrafast", "-g", "57", "-bf", "2"))
        ffmpeg("-i", self.base / "a.mkv", "-c", "copy", self.base / "a.mp4")
        for name in ("a.mkv", "a.mp4"):
            path = self.base / name
            start = float(ffprobe(path, "-show_entries", "format=start_time", "-of", "csv=p=0"))
            wanted = [float(line.split(",")[0]) - start for line in ffprobe(path, "-select_streams", "v", "-skip_frame", "nokey", "-show_entries", "frame=pts_time", "-of", "csv=p=0").split()]
            found = streams.key_frames(path, start)
            self.assertEqual(len(found), len(wanted), name)
            for one, other in zip(found, wanted):
                self.assertAlmostEqual(one, other, delta=.02)

    def test_damaged_files_have_no_key_frames(self):
        film(self.base / "a.mkv", 10)
        raw = (self.base / "a.mkv").read_bytes()
        for number, broken in enumerate((b"", raw[:4], raw[:200], raw[:len(raw) // 2], b"\x1a\x45\xdf\xa3" + b"\xff" * 400, b"\0\0\0\1ftyp" + b"\0" * 50, raw[:4] + bytes(range(256)) * 9)):
            path = self.base / f"{number}.bin"
            path.write_bytes(broken)
            self.assertEqual(streams.key_frames(path), [], number)

    def test_cuts(self):
        self.assertEqual(streams.cuts(20), [0, 6, 12, 18])
        self.assertEqual(streams.cuts(19), [0, 6, 12])
        self.assertEqual(streams.cuts(1), [0])
        self.assertEqual(streams.cuts(30, [0, 4, 8, 12, 16, 20, 24, 28]), [0, 8, 16, 24])
        self.assertIsNone(streams.cuts(60, [0, 5, 50]))
        self.assertIsNone(streams.cuts(60, []))
        self.assertIn("#EXTINF:14.000000,\n1.ts", streams.listing([0, 6], 20))

    def plan(self, path, copy, **more):
        facts = player.probe(path)
        return {"path": path, "points": streams.cuts(facts["seconds"], streams.key_frames(path, facts["start"]) if copy else None), "seconds": facts["seconds"], "video": facts["video"], "copy": copy,
                "quality": "0", "sound": facts["sounds"][0], "copy_sound": False, "burn": None, **more}

    def spans(self, raw):
        path = self.base / "piece.ts"
        path.write_bytes(raw)
        result = {}
        for packet in json.loads(ffprobe(path, "-show_packets", "-of", "json"))["packets"]:
            low, high = result.get(packet["codec_type"], (10 ** 9, 0))
            result[packet["codec_type"]] = min(low, float(packet["pts_time"])), max(high, float(packet["pts_time"]))
        return result

    def test_pieces_fit_together_wherever_they_begin(self):
        path = self.base / "a.mkv"
        film(path, 60, picture=("-c:v", "libx264", "-preset", "ultrafast", "-g", "57", "-bf", "2"))
        for copy in (True, False):
            plan = self.plan(path, copy)
            for number in (0, 1, 5, 2):
                raw = streams.piece("v", f"copy {copy}", number, lambda: plan)
                spans, begin = self.spans(raw), plan["points"][number] + streams.SHIFT
                end = [*plan["points"], plan["seconds"]][number + 1] + streams.SHIFT
                self.assertAlmostEqual(spans["video"][0], begin, delta=.1)
                self.assertAlmostEqual(spans["video"][1], end, delta=.15)
                self.assertAlmostEqual(spans["audio"][0], begin, delta=.2)
            self.assertIsNone(streams.piece("v", f"copy {copy}", len(plan["points"]), lambda: plan))

    def test_waits_when_far_ahead_and_goes_on(self):
        path = self.base / "a.mkv"
        film(path, 120)
        with patch.multiple(streams, AHEAD=18, RESUME=10, BEHIND=12):
            plan = self.plan(path, False)
            with patch.object(streams, "command", lambda *arguments, real=streams.command: [*real(*arguments)[:1], "-readrate", "40", *real(*arguments)[1:]]):
                streams.piece("v", "x", 0, lambda: plan)
                stream = streams._streams["v"]
                for _ in range(100):
                    stream.tidy()
                    if stream.paused:
                        break
                    time.sleep(.02)
                self.assertTrue(stream.paused)
                self.assertLess(stream.made(), 19)
                for number in range(1, 20):
                    self.assertTrue(streams.piece("v", "x", number, lambda: plan))
                    stream.tidy()
                self.assertFalse((stream.folder / "3.ts").exists())
                self.assertTrue(streams.piece("v", "x", 3, lambda: plan))
        with patch.object(streams, "IDLE", -1):
            streams.look_after()
        self.assertEqual((streams._streams, list((self.base / "streams").iterdir())), ({}, []))

    def test_only_so_many_conversions(self):
        path = self.base / "a.mkv"
        film(path, 30)
        convert, copy = self.plan(path, False), self.plan(path, True)
        streams.piece("one", "x", 0, lambda: convert, most=1)
        with self.assertRaises(streams.Busy):
            streams.piece("two", "x", 0, lambda: convert, most=1)
        self.assertTrue(streams.piece("two", "y", 0, lambda: copy, most=1))
        self.assertTrue(streams.piece("one", "z", 1, lambda: convert, most=1))
        self.assertEqual(len(list((self.base / "streams").iterdir())), 2)

    def test_the_processor_helps_out(self):
        path = self.base / "a.mkv"
        film(path, 14)
        with self.assertLogs("streams", "WARNING"):
            raw = streams.piece("v", "x", 1, lambda: self.plan(path, False), hardware="vaapi")
        self.assertAlmostEqual(self.spans(raw)["video"][0], 7, delta=.1)
        self.assertTrue(streams.problem())

    def test_a_file_that_cannot_be_read(self):
        path = self.base / "a.mkv"
        film(path, 14)
        plan = self.plan(path, False)
        path.write_bytes(b"nothing")
        with self.assertRaises(RuntimeError):
            streams.piece("v", "x", 0, lambda: plan)

    def test_hdr_interlaced_and_burned_words(self):
        path = self.base / "hdr.mkv"
        film(path, 8, picture=("-c:v", "libx264", "-preset", "ultrafast", "-color_primaries", "bt2020", "-color_trc", "smpte2084", "-colorspace", "bt2020nc"))
        self.assertEqual(player.probe(path)["video"]["hdr"], "smpte2084")
        plan = self.plan(path, False, quality="360")
        plan["video"]["interlaced"] = True
        (self.base / "a.ts").write_bytes(streams.piece("v", "hdr", 0, lambda: plan))
        self.assertIn("bt709", ffprobe(self.base / "a.ts", "-show_entries", "stream=color_transfer", "-of", "csv=p=0"))
        # Subtitles that are pictures: white letters between seconds 1 and 3 of a black film.
        words = test_subtitle_ops.fixture(self.base)[1]
        path = self.base / "words.mkv"
        ffmpeg("-f", "lavfi", "-i", "color=black:s=640x360:r=24:d=8", "-f", "lavfi", "-i", "sine=d=8", "-itsoffset", "1", "-i", words, "-map", "0", "-map", "1", "-map", "2", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-c:s", "copy", path)
        self.assertEqual([round(float(at)) for at in ffprobe(path, "-select_streams", "s", "-show_entries", "packet=pts_time", "-of", "csv=p=0").split()], [1, 3])
        (self.base / "b.ts").write_bytes(streams.piece("v", "words", 0, lambda: self.plan(path, False, burn=2)))
        shown = subprocess.run(["ffmpeg", "-v", "error", "-i", self.base / "b.ts", "-map", "0:v", "-vf", "signalstats,metadata=print:key=lavfi.signalstats.YMAX:file=-", "-f", "null", "-"], check=True, capture_output=True, text=True).stdout
        bright = [float(line.rpartition("=")[2]) > 150 for line in shown.splitlines() if "YMAX" in line]
        self.assertEqual([bright[int(second * 24)] for second in (.5, 2, 4)], [False, True, False])


class PlayerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = Path(cls.enterClassContext(tempfile.TemporaryDirectory())).resolve()
        cls.films, cls.music = cls.base / "Films", cls.base / "Music"
        words = cls.base / "words.srt"
        words.write_text("1\n00:00:01,000 --> 00:00:03,000\nInside\n")
        film(cls.films / "Heat (1995)" / "Heat.mkv", 30, more=("-i", words))
        (cls.films / "Heat (1995)" / "Heat.de.srt").write_bytes("1\n00:00:02,000 --> 00:00:04,000\nSchöne Grüße\n".encode("cp1252"))
        (cls.films / "Heat (1995)" / "Heat.nfo").write_text("<movie><title>Heat</title><year>1995</year><plot>A thief.</plot><genre>Crime</genre><genre>Drama</genre></movie>")
        ffmpeg("-f", "lavfi", "-i", "color=red:s=400x600", "-frames:v", "1", cls.films / "Heat (1995)" / "poster.jpg")
        film(cls.films / "Plain (2001).mp4", 20, sound="aac")
        for number in (1, 2, 3):
            film(cls.films / "Dark (2017)" / "Season 1" / f"Dark - S01E0{number} - Part {number}.mkv", 10)
        film(cls.films / "Dark (2017)" / "Dark-trailer.mkv", 5)
        (cls.films / "broken.mkv").write_bytes(b"no film")
        cls.music.mkdir()
        for number, artist in ((1, "Ann"), (2, "Ann feat. Bob")):
            (cls.music / "Songs").mkdir(exist_ok=True)
            ffmpeg("-f", "lavfi", "-i", "sine=d=9", "-metadata", f"artist={artist}", "-metadata", "album_artist=Ann", "-metadata", "album=Songs", "-metadata", f"track={number}/2", "-metadata", f"title=Song {number}", cls.music / "Songs" / f"0{number}.flac")

    def setUp(self):
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(app, "DATA", self.data))
        app.setup()
        self.enterContext(patch.object(streams, "_folder", self.data / "player-streams"))
        self.enterContext(patch.dict(streams._viewers, clear=True))
        self.addCleanup(streams.stop_all)
        self.db = self.enterContext(closing(app.db()))
        self.ids = []
        for root in (self.films, self.music):
            with self.db:
                libraries.create(self.db, {"name": root.name, "path": str(root), "flow": self.db.execute("SELECT id FROM flows").fetchone()[0], "enabled": False})
            self.ids.append(self.db.execute("SELECT id FROM libraries WHERE name=?", (root.name,)).fetchone()[0])
        self.configure({self.ids[0]: "everyone", self.ids[1]: ["Bob"]})
        player.scan(app.db, self.data)

    def configure(self, chosen, **more):
        player.act(self.db, self.data, {"action": "configure", "libraries": {str(id_): who for id_, who in chosen.items()}, "hardware": "none", "conversions": 2, **more}, ANN, "::1")

    def shelf(self, actor=ANN):
        return self.enterContext(closing(player.Shelf(self.db, self.data, actor)))

    def titles(self, section, actor=ANN, **query):
        return [item["title"] for item in player.listing(self.shelf(actor), {"section": [section], **{name: [value] for name, value in query.items()}})["items"]]

    def id(self, title):
        with closing(player.catalog(self.data)) as con:
            return con.execute("SELECT id FROM files WHERE title=?", (title,)).fetchone()[0]

    def test_what_is_there(self):
        self.assertEqual(self.titles("films"), ["Heat", "Plain"])
        self.assertEqual(self.titles("films", search="hea"), ["Heat"])
        self.assertEqual(self.titles("films", genre="drama"), ["Heat"])
        self.assertEqual(self.titles("series"), ["Dark"])
        self.assertEqual(self.titles("albums"), ["Songs"])
        self.assertEqual(self.titles("albums", search="ann song"), ["Songs"])
        self.assertEqual(self.titles("artists"), ["Ann"])
        self.assertEqual(self.titles("tracks", search="song 2"), ["Song 2"])
        start = player.home(self.shelf())
        self.assertEqual(start["counts"], {"film": 2, "episode": 1, "track": 1})
        self.assertEqual(start["admin"]["accounts"], ["Bob"])
        details = player.details(self.shelf(), "film", self.id("Heat"))
        self.assertEqual((details["plot"], details["year"], details["genre"], details["words"]), ("A thief.", 1995, "Crime, Drama", ["Subtitles", "German"]))
        series = player.details(self.shelf(), "series", start["series"][0]["id"])
        self.assertEqual([(episode["title"], episode["episode"]) for episode in series["episodes"]], [("Part 1", 1), ("Part 2", 2), ("Part 3", 3)])
        album = player.details(self.shelf(), "album", start["albums"][0]["id"])
        self.assertEqual([(track["track"], track["title"]) for track in album["tracks"]], [(1, "Song 1"), (2, "Song 2")])
        self.assertEqual(len(player.details(self.shelf(), "artist", start["albums"][0]["id"])["albums"]), 1)

    def test_a_second_round_reads_only_what_changed(self):
        with patch.object(player, "probe", side_effect=AssertionError):
            player.scan(app.db, self.data)
        self.assertEqual(self.titles("films"), ["Heat", "Plain"])
        self.configure({self.ids[1]: "everyone"})
        player.scan(app.db, self.data)
        self.assertEqual(self.titles("films"), [])

    def test_find_title(self):
        find = lambda *values, **more: player.find_title(self.db, self.data, *values, **more)
        self.assertEqual(find("heat", 1995), f"#player/film/{self.id('Heat')}")
        self.assertIsNone(find("Heat", 1986))
        self.assertRegex(find("DARK", 2017, "series"), r"#player/series/\d+")
        self.assertIsNone(find("Heat", 1995, actor=("Cat", "viewer")) if self.configure({self.ids[0]: "admins"}) is None else None)

    def test_who_may_play(self):
        self.assertEqual(self.titles("films", ("Cat", "viewer")), ["Heat", "Plain"])
        self.assertEqual(self.titles("albums", ("Cat", "viewer")), [])
        self.assertEqual(self.titles("albums", ("Bob", "custom:0")), ["Songs"])
        self.assertIsNone(player.details(self.shelf(("Cat", "viewer")), "album", self.id("Song 1")))
        self.assertNotIn("admin", player.home(self.shelf(("Cat", "viewer"))))
        for action in ("look", "configure"):
            with self.assertRaises(PermissionError):
                player.act(self.db, self.data, {"action": action}, ("Cat", "operator"), "::1")
        self.configure({self.ids[0]: "admins"})
        self.assertFalse(player.visible(self.db, ("Bob", "viewer")))
        self.assertTrue(player.visible(self.db, ANN))
        for wrong in ({"libraries": {"1": 5}}, {"libraries": []}, {"hardware": "magic"}, {"conversions": -1}, {"conversions": True}):
            with self.assertRaises(ValueError):
                player.act(self.db, self.data, {"action": "configure", "libraries": {}, "hardware": "none", "conversions": 1, **wrong}, ANN, "::1")

    def test_accounts_that_go_or_change_their_name(self):
        bob = "Bob", "viewer"
        with self.db:
            player.rename(self.db, "Bob", "Rob")
        self.assertEqual((self.titles("albums", bob), self.titles("albums", ("Rob", "viewer"))), ([], ["Songs"]))
        with self.db:
            player.forget(self.db, "Rob")
        self.assertEqual(self.titles("albums", ("Rob", "viewer")), [])

    def place(self, title, position, actor=ANN, **more):
        return player.act(self.db, self.data, {"action": "place", "id": self.id(title), "position": position, **more}, actor, "::1")

    def test_going_on(self):
        going = lambda actor=ANN: [(card["title"], card["position"]) for card in player.home(self.shelf(actor))["going"]]
        self.place("Heat", 12)
        self.assertEqual((going(), going(("Bob", "viewer"))), ([("Heat", 12)], []))
        self.assertEqual(self.place("Part 1", 9.8), {"seen": True})
        self.assertEqual(going(), [("Part 2", 0), ("Heat", 12)])
        self.place("Plain", .5)
        self.place("Song 1", 5)
        self.assertEqual(len(going()), 2)
        series = player.details(self.shelf(), "series", self.id("Part 3"))
        self.assertEqual(series["next"], self.id("Part 2"))
        player.act(self.db, self.data, {"action": "seen", "ids": [self.id("Part 2"), self.id("Part 3"), self.id("Heat")], "seen": True}, ANN, "::1")
        self.assertEqual(going(), [])
        player.act(self.db, self.data, {"action": "seen", "ids": [self.id("Heat")], "seen": False}, ANN, "::1")
        self.assertFalse(player.details(self.shelf(), "film", self.id("Heat"))["seen"])

    def test_processing_waits_for_viewers(self):
        self.place("Heat", 12, viewer="abcdefgh1")
        self.assertEqual(streams.playing(), 1)
        self.assertIn("Player page", processing_guards.watching([], []))
        self.place("Heat", 13, viewer="abcdefgh1", paused=True)
        self.assertEqual(streams.playing(), 0)
        with self.db:
            processing_guards.configure(self.db, {"watching": True})
        self.place("Heat", 14, viewer="abcdefgh1")
        processing_guards.check(app.db, self.data)
        self.assertEqual([hold["kind"] for hold in processing_guards.holds(self.db)], ["watching"])

    # Over the network

    def ask(self, path, actor=None, method="GET", body=None, **headers):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=60)
        with closing(connection):
            if actor:
                headers["Cookie"] = "hf_session=" + actor
            headers["Host"] = f"127.0.0.1:{app.PORT}"
            if body is not None:
                headers["Content-Type"], body = "application/json", json.dumps(body)
            connection.request(method, path, body, headers)
            answer = connection.getresponse()
            return answer.status, answer.read(), answer.headers

    def serve(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        self.addCleanup(self.server.server_close)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        self.enterContext(patch.object(app.Handler, "log_message", lambda *arguments: None))
        with self.db:
            for name, role in (("Ann", "admin"), ("Bob", "viewer"), ("Cat", "custom:0")):
                auth.account(self.db, name, "a long password", role)
        cookies = []
        for name in ("Ann", "Bob", "Cat"):
            connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=60)
            with closing(connection):
                connection.request("POST", "/login", f"user={name}&password=a+long+password", {"Content-Type": "application/x-www-form-urlencoded", "Host": f"127.0.0.1:{app.PORT}"})
                answer = connection.getresponse()
                answer.read()
                cookies.append(re.search("hf_session=([^;]+)", answer.headers["Set-Cookie"])[1])
        return cookies

    def test_over_the_network(self):
        ann, bob, cat = self.serve()
        self.assertEqual(self.ask("/player")[0], 401)
        self.assertEqual(self.ask(f"/player/file/{self.id('Heat')}")[0], 401)
        for cookie in (ann, bob, cat):
            self.assertEqual(self.ask("/player", cookie)[0], 200)
        song = self.id("Song 1")
        self.assertEqual([self.ask(f"/player/file/{song}", cookie)[0] for cookie in (ann, bob, cat)], [200, 200, 404])
        status, raw, headers = self.ask(f"/player/file/{self.id('Plain')}", cat, Range="bytes=4-7")
        self.assertEqual((status, raw, headers["Content-Type"]), (206, b"ftyp", "video/mp4"))
        self.assertEqual(self.ask("/player", bob, "POST", {"action": "look"})[0], 403)
        self.assertEqual(self.ask("/player", bob, "POST", {"action": "place", "id": self.id("Heat"), "position": 9})[0], 200)
        self.assertEqual(json.loads(self.ask("/player", bob)[1])["going"][0]["title"], "Heat")
        # A picture beside the film, one out of the film, and none.
        self.assertEqual(self.ask(f"/player/art/film/{self.id('Heat')}", cat)[1][:2], b"\xff\xd8")
        self.assertEqual(self.ask(f"/player/art/film/{self.id('Plain')}", cat)[1][:2], b"\xff\xd8")
        self.assertEqual(self.ask(f"/player/art/album/{song}", ann)[0], 404)

        heat = self.id("Heat")
        ask = lambda more="", cookie=cat, id_=heat: json.loads(self.ask(f"/player/play/{id_}?viewer=abcdefgh12&can={quote(EVERYTHING)}{more}", cookie)[1])
        plan = ask()
        self.assertEqual((plan["way"], [words["label"] for words in plan["words"]]), ("copy", ["Subtitles", "German"]))
        self.assertIn("Inside", self.ask(plan["words"][0]["address"], cat)[1].decode())
        self.assertIn("Schöne Grüße", self.ask(plan["words"][1]["address"], cat)[1].decode())
        status, raw, headers = self.ask(plan["address"], cat)
        self.assertEqual((status, headers["Content-Type"]), (200, "application/vnd.apple.mpegurl"))
        pieces = [line for line in raw.decode().splitlines() if line.endswith(".ts")]
        folder = plan["address"].rpartition("/")[0]
        for piece in (pieces[0], pieces[-1]):
            status, raw, headers = self.ask(f"{folder}/{piece}", cat)
            self.assertEqual((status, headers["Content-Type"], raw[:1]), (200, "video/mp2t", b"G"))
        self.assertEqual(self.ask(f"{folder}/99.ts", cat)[0], 404)
        self.assertEqual(ask("&quality=360")["way"], "copy")  # It is smaller than that already.
        self.assertEqual(ask("&way=convert")["way"], "convert")
        self.assertEqual(ask(id_=self.id("Plain"))["way"], "direct")
        self.assertEqual(ask(id_=self.id("Part 2"))["next"]["title"], "Part 3")
        # What is taken back stops at once.
        self.configure({self.ids[0]: "admins"})
        self.assertEqual(self.ask(f"{folder}/{pieces[0]}", cat)[0], 404)
        self.assertEqual(self.ask(f"{folder}/{pieces[0]}", ann)[0], 200)
        self.assertEqual(self.ask("/player", cat, "POST", {"action": "stop", "viewer": "abcdefgh12"})[0], 200)
        for path in ("/player/stream/x/1/copy-0-1-x/0.ts", "/player/stream/abcdefgh12/1/other/0.ts", "/player/words/1/e999.vtt", "/player/film/x", "/player/no", "/player/art/film/99999", "/player/play/9999"):
            self.assertEqual(self.ask(path, ann)[0], 404, path)
        self.assertEqual(self.ask("/player/list?section=no", ann)[0], 409)


if __name__ == "__main__":
    unittest.main()
