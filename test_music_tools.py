"""Music elements with the real FFmpeg, against small copies of AcoustID and LRCLIB."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import blueprint
import interchange
import music_tools as music
import native_convert
import native_files
import operations
import plugin_settings
import rehearsal

FFMPEG = shutil.which("ffmpeg") and shutil.which("ffprobe")
FINGERPRINTS = FFMPEG and b"chromaprint" in subprocess.run(["ffmpeg", "-hide_banner", "-muxers"], capture_output=True).stdout
CUE = """REM GENRE "Folk"
REM DATE 1999
PERFORMER "The Band"
TITLE "Two: Sides"
FILE "{name}" WAVE
  TRACK 01 AUDIO
    TITLE "Öne/A"
    INDEX 01 00:00:00
  TRACK 02 AUDIO
    TITLE "Two"
    PERFORMER "Guest"
    INDEX 00 00:03:70
    INDEX 01 00:04:01
  TRACK 03 AUDIO
    INDEX 01 00:09:37
"""


def recording(title, artist, *albums, number="r"):
    return {"id": number, "title": title, "artists": [{"name": artist, "id": "a"}], "releasegroups": [
        {"id": "g" + name, "title": name, "type": kind} for name, kind in albums]}


class Service(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def answer(self, status, body):
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Retry-After", "0")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        body = {name: value[0] for name, value in parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode()).items()}
        self.server.seen.append(body)
        if body["client"] != "K":
            return self.answer(400, {"status": "error", "error": {"code": 4, "message": "invalid API key"}})
        self.answer(200, {"status": "ok", "results": self.server.songs})

    def do_GET(self):
        query = {name: value[0] for name, value in parse_qs(urlsplit(self.path).query).items()}
        self.server.seen.append(query)
        if self.server.busy:
            self.server.busy -= 1
            return self.answer(429, {"message": "slow down"})
        found = self.server.lyrics.get(query.get("album_name"))
        self.answer(200, found) if found else self.answer(404, {"message": "Failed to find specified track"})


@unittest.skipUnless(FFMPEG, "FFmpeg is required")
class MusicTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root, self.work = self.base / "library", self.base / "work"
        self.root.mkdir()
        self.work.mkdir()
        self.server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Service))
        self.server.seen, self.server.songs, self.server.lyrics, self.server.busy = [], [], {}, 0
        Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        address = f"http://127.0.0.1:{self.server.server_port}/"
        self.enterContext(patch.multiple(music, ACOUSTID=address, LRCLIB=address))
        self.enterContext(patch.dict(os.environ, {"NOCTIFLUX_NATIVE_PATH_MAP": json.dumps({str(self.root): str(self.root)})}))
        self.log, self.variables, self.key = [], {}, "K"

    def song(self, name="a.flac", seconds=20, volume=.3, *options, **tags):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"anoisesrc=d={seconds}:a={volume}:r=44100:seed=5", *options, "-ac", "2",
                        *(part for tag, value in tags.items() for part in ("-metadata", f"{tag}={value}")), path], check=True)
        return path

    def do(self, kind, source, uploaded=False, **model):
        folder = source.parent
        provenance = None if uploaded else {
            "root": str(self.root), "relative": source.relative_to(self.root).as_posix(), "signature": native_files.signature(source.stat()),
            "siblings": {entry.name: native_files.signature(entry.stat()) for entry in folder.iterdir() if entry.is_file() and entry != source},
            "directories": [native_files.identity(entry.stat()) for entry in reversed([entry for entry in source.parents if entry.is_relative_to(self.root)])]}
        raw = {entry: entry.read_bytes() for entry in folder.iterdir() if entry.is_file()}
        working = self.work / "input"
        shutil.copyfile(source, working)
        with plugin_settings.using({"acoustid": {"api_key": self.key}}):
            result = music.evaluate(kind, model, working, source.name, self.variables, str(source), provenance, self.log.append)
        if not isinstance(result, int):
            operations.apply(result, working, self.work / "result", source.name)
            result = self.work / "result"
        self.assertEqual({entry: entry.read_bytes() for entry in raw}, raw)
        self.assertLessEqual({entry.name for entry in self.work.iterdir()}, {"input", "result"})
        return result

    def pcm(self, *paths):
        return b"".join(subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-map", "0:a:0", "-f", "s16le", "-"], check=True, capture_output=True).stdout for path in paths)

    # Splitting

    def test_an_album_is_cut_without_losing_a_sample(self):
        source = self.song("album/x.flac", 12, replaygain_track_gain="-1 dB")
        (self.root / "album/x.cue").write_bytes(CUE.format(name="other name.wav").encode("cp1252"))
        self.assertEqual(self.do(music.SPLIT, source), 1)
        tracks = [self.root / "album" / name for name in ("01 - Öne_A.flac", "02 - Two.flac", "03.flac")]
        self.assertEqual(sorted((self.root / "album").glob("0*")), tracks)
        self.assertEqual(self.pcm(*tracks), self.pcm(source))
        self.assertEqual(len(self.pcm(tracks[0])), (4 * 75 + 1) * 588 * 4)
        first, second = (music.examine(track).tags for track in tracks[:2])
        self.assertEqual({name: first.get(name) for name in ("title", "artist", "album", "album_artist", "date", "genre", "track", "replaygain_track_gain")},
                         {"title": "Öne/A", "artist": "The Band", "album": "Two: Sides", "album_artist": "The Band", "date": "1999", "genre": "Folk",
                          "track": "1/3", "replaygain_track_gain": None})
        self.assertEqual(second["artist"], "Guest")
        self.assertEqual(self.do(music.SPLIT, source), 2)
        self.assertEqual(self.do(music.SPLIT, source, replace_existing=True, destination_path=str(self.root / "out")), 1)
        self.assertEqual(len(list((self.root / "out").iterdir())), 3)

    def test_lossy_files_and_other_sources(self):
        for suffix in ("mp3", "m4a", "ogg", "opus"):
            with self.subTest(suffix):
                source = self.song(f"{suffix}/x.{suffix}", 12)
                (source.parent / "some.cue").write_text(CUE.format(name="x." + suffix), "utf-8")
                self.assertEqual(self.do(music.SPLIT, source), 1)
                made = sorted(source.parent.glob("0*"))
                self.assertEqual([entry.suffix for entry in made], ["." + suffix] * 3)
                lengths = [music.examine(entry) for entry in made]
                for sound, wanted in zip(lengths, (4.013, 5.48, 2.507)):
                    self.assertAlmostEqual(sound.seconds, wanted, delta=.12)
                self.assertEqual((lengths[1].tags["title"], lengths[1].tags["artist"], lengths[1].codec), ("Two", "Guest", music.examine(source).codec))

    def test_chapters_and_a_sheet_inside_the_file(self):
        about = self.work / "about"
        about.write_text(";FFMETADATA1\n" + "".join(f"[CHAPTER]\nTIMEBASE=1/1000\nSTART={start}\nEND={end}\ntitle={title}\n" for start, end, title in
                                                    ((0, 4000, "A"), (4000, 9000, "B"))))
        source = self.song("book/x.m4a", 9, .3, "-i", about, "-map_metadata", "1", title="Book")
        about.unlink()
        self.assertEqual(self.do(music.SPLIT, source), 1)
        self.assertEqual([entry.name for entry in sorted(source.parent.glob("0*"))], ["01 - A.m4a", "02 - B.m4a"])
        self.assertEqual(self.do(music.SPLIT, self.song("in/x.flac", 12, cuesheet=CUE.format(name="x.flac"))), 1)
        self.assertEqual(self.do(music.SPLIT, self.song("none/x.flac")), 2)
        with self.assertRaisesRegex(ValueError, "longer file"):
            self.do(music.SPLIT, self.song("short/x.flac", 5, cuesheet=CUE.format(name="x.flac")))

    def test_a_cover_stays(self):
        for suffix in ("flac", "mp3", "m4a"):
            source = self.song(f"{suffix}/x.{suffix}", 12, .3, "-f", "lavfi", "-i", "color=red:s=64x64:d=0.04:r=25", "-map", "0", "-map", "1", "-c:v", "png",
                               "-disposition:v", "attached_pic")
            (source.parent / "x.cue").write_text(CUE.format(name="x"), "utf-8")
            self.assertEqual(self.do(music.SPLIT, source), 1)
            streams = native_convert.probe(source.parent / f"02 - Two.{suffix}")["streams"]
            self.assertEqual([stream["codec_type"] for stream in streams], ["audio", "video"], suffix)

    # ReplayGain

    @unittest.skipUnless(os.environ.get("NOCTIFLUX_AUDIO_TAGGER"), "The audio tagger is required")
    def test_replay_gain_of_a_song_and_an_album(self):
        quiet, loud = self.song("al/1.flac", 20, .05), self.song("al/2.flac", 20, .5)
        (self.root / "al/broken.txt").write_text("x")
        gains = []
        for source in (quiet, loud):
            result = self.do(music.GAIN, source, album=True)
            tags = music.examine(result).tags
            gains.append((float(tags["replaygain_track_gain"].split()[0]), tags["replaygain_album_gain"]))
            self.assertEqual(self.pcm(result), self.pcm(source))
        self.assertGreater(gains[0][0], gains[1][0] + 15)
        self.assertEqual(gains[0][1], gains[1][1])
        for suffix in ("mp3", "m4a", "ogg", "opus", "wav"):
            result = self.do(music.GAIN, self.song("b." + suffix), uploaded=True)
            result.replace(self.root / ("c." + suffix))
            if suffix != "wav":
                self.assertEqual(self.do(music.GAIN, self.root / ("c." + suffix)), 2)
        with self.assertRaisesRegex(ValueError, "from a library"):
            self.do(music.GAIN, quiet, uploaded=True, album=True)

    # Lyrics

    def test_lyrics(self):
        source = self.song(title="Song & Dance", artist="Me", album="First")
        self.server.lyrics = {None: {"syncedLyrics": "[00:01.00] la", "plainLyrics": "la", "duration": 20}}
        self.server.busy = 1
        self.assertEqual(self.do(music.LYRICS, source), 1)
        self.assertEqual((self.root / "a.lrc").read_text(), "[00:01.00] la\n")
        self.assertEqual(self.server.seen[-2:], [{"track_name": "Song & Dance", "artist_name": "Me", "duration": "20", "album_name": "First"},
                                                 {"track_name": "Song & Dance", "artist_name": "Me", "duration": "20"}])
        self.server.seen.clear()
        self.assertEqual((self.do(music.LYRICS, source), self.server.seen), (2, []))
        self.server.lyrics = {"First": {"syncedLyrics": None, "plainLyrics": "la"}}
        self.assertEqual(self.do(music.LYRICS, source, replace_existing=True, timed_only=True), 2)
        self.assertEqual(self.do(music.LYRICS, source, destination_path=str(self.root / "words")), 1)
        self.assertTrue((self.root / "words/a.txt").is_file())
        self.assertEqual(self.do(music.LYRICS, self.song("unnamed.flac")), 2)

    # Recognizing

    def test_the_choice_between_recordings(self):
        sound = music.Sound("flac", 44100, 200, {"album": "best of"}, [])
        songs = [{"score": .97, "recordings": [recording("Song", "Me", ("Best Of", "Album"), number="1"), recording("Song", "Me", ("Single", "Single"), ("LP", "Album"), number="2")]},
                 {"score": .5, "recordings": [recording("Other", "You", number="3")]}]
        self.assertEqual(music.choose(songs, 80, sound)[1]["music_brainz_track_id"], "1")
        self.assertEqual(music.choose(songs, 80, sound._replace(tags={}))[1]["album"], "LP")
        self.assertIsNone(music.choose(songs, 99, sound))
        self.assertIsNone(music.choose([{"score": 1}], 80, sound))

    @unittest.skipUnless(FINGERPRINTS, "FFmpeg with Chromaprint is required")
    def test_recognizing(self):
        source = self.song()
        self.assertEqual(self.do(music.RECOGNIZE, source), 2)
        self.assertEqual(self.server.seen[0]["duration"], "20")
        self.assertRegex(self.server.seen[0]["fingerprint"], r"^AQAA[\w-]+$")
        self.server.songs = [{"score": .97, "recordings": [recording("Song", "Me", ("LP", "Album"))]}]
        self.assertEqual(self.do(music.RECOGNIZE, source, write_tags=False), 1)
        self.assertEqual((self.variables["audio.title"], self.variables["audio.album"]), ("Song", "LP"))
        self.key = "wrong"
        with self.assertRaisesRegex(ValueError, "invalid API key"):
            self.do(music.RECOGNIZE, source)
        self.key = ""
        with self.assertRaisesRegex(ValueError, "Enter an API key"):
            self.do(music.RECOGNIZE, source)

    @unittest.skipUnless(FINGERPRINTS and os.environ.get("NOCTIFLUX_AUDIO_TAGGER"), "The audio tagger is required")
    def test_recognizing_writes_tags(self):
        self.server.songs = [{"score": .97, "recordings": [recording("Song", "Me", ("LP", "Album"))]}]
        tags = music.examine(self.do(music.RECOGNIZE, self.song())).tags
        self.assertEqual((tags["title"], tags["artist"], tags["album"]), ("Song", "Me", "LP"))
        self.assertIn("r", tags.values())


class ModelTests(unittest.TestCase):
    def test_every_element_works_in_a_blueprint(self):
        for kind in music.TYPES:
            document = blueprint.decode({"format": blueprint.FORMAT, "name": "x", "kind": "process", "enabled": True, "steps": [
                {"id": "in", "element": "file.input", "settings": {}, "routes": {"Done": "it"}}, {"id": "it", "element": kind, "settings": {}}]})
            self.assertIsNone(interchange.from_native(document)["steps"].get("diagnostics"), kind)
        self.assertIsNone(interchange.native_outputs(music.GAIN, {"loudness": -3}))
        self.assertEqual([rehearsal.is_private(kind) for kind in music.TYPES], [True, True, False, False])

    def test_names_of_tracks(self):
        self.assertEqual(music.file_name(music.Track(3, 'a/b: "{c}"?', "", 0, None), 120, ".flac"), "003 - a_b_ _c_.flac")
        self.assertIsNone(music.read_cue(CUE.format(name="a") + CUE.format(name="b"), "c"))


if __name__ == "__main__":
    unittest.main()
