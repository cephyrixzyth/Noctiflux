"""Films from DVD and Blu-ray images, and the Discs page."""
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import app
import blueprint
import disc_drives
import disc_films
import disc_image
import interchange
import native_files
import operations
import rehearsal

FFMPEG = shutil.which("ffmpeg")
DVD_TOOLS = FFMPEG and shutil.which("dvdauthor") and shutil.which("genisoimage") and shutil.which("spumux")
SHELL = os.name == "posix"


def ffmpeg(*arguments):
    subprocess.run([FFMPEG, "-v", "error", "-y", *map(str, arguments)], check=True)


def about(path):
    return json.loads(subprocess.run([shutil.which("ffprobe"), "-v", "error", "-show_streams", "-show_chapters", "-show_format", "-of", "json", path], capture_output=True, check=True).stdout)


def playlist(items, marks):
    """The file that puts a Blu-ray title together."""
    def stream(number, code, details):
        return struct.pack(">BBH6x", 9, 1, number) + bytes((1 + len(details), code)) + details

    rows = b""
    for name, seconds in items:
        table = bytes((1, 2, 0, 0, 0, 0, 0)) + bytes(5) + stream(0x1011, 0x1B, b"\x51") + stream(0x1100, 0x81, b"\x31eng") + stream(0x1101, 0x81, b"\x31fra")
        body = name.encode() + b"M2TS" + struct.pack(">HBII12xHH", 1, 0, 63000, 63000 + seconds * 45000, len(table) + 2, 0) + table
        rows += struct.pack(">H", len(body)) + body
    lists = struct.pack(">HHH", 0, len(items), 0) + rows
    lists = struct.pack(">I", len(lists)) + lists
    starts = struct.pack(">H", len(marks)) + b"".join(struct.pack(">BBHIHI", 0, 1, item, 63000 + second * 45000, 0xFFFF, 0) for item, second in marks)
    return b"MPLS0200" + struct.pack(">III20x", 40, 40 + len(lists), 0) + lists + struct.pack(">I", len(starts)) + starts


@unittest.skipUnless(FFMPEG, "FFmpeg is required")
class BlurayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = cls.enterClassContext(tempfile.TemporaryDirectory())
        cls.disc = Path(folder) / "MY_FILM"
        for name in ("PLAYLIST", "STREAM"):
            (cls.disc / "BDMV" / name).mkdir(parents=True)
        for name, seconds in (("00001", 4), ("00002", 3)):
            ffmpeg("-f", "lavfi", "-i", f"testsrc2=s=320x240:r=24:d={seconds}", "-f", "lavfi", "-i", f"sine=d={seconds}", "-map", "0", "-map", "1", "-map", "1", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "ac3",
                   "-streamid", "0:4113", "-streamid", "1:4352", "-streamid", "2:4353", "-mpegts_m2ts_mode", "1", "-f", "mpegts", cls.disc / f"BDMV/STREAM/{name}.m2ts")
        for number, items in enumerate(([("00001", 4), ("00002", 3)], [("00002", 3)], [("00001", 4), ("00002", 3)], [("00002", 3)] * 5)):
            (cls.disc / f"BDMV/PLAYLIST/{number:05}.mpls").write_bytes(playlist(items, [(0, 0), (0, 2), (1, 0)] if number == 0 else [(0, 0)]))

    def test_titles(self):
        disc = disc_image.opened(self.disc)
        form, found = disc_image.titles(disc)
        self.assertEqual((form, [(title.key, title.seconds, title.chapters) for title in found]), ("bluray", [(0, 7.0, (0.0, 2.0, 4.0)), (1, 3.0, (0.0,))]))
        self.assertEqual([(track.number, track.language) for track in found[0].tracks], [(4352, "eng"), (4353, "fra")])
        self.assertEqual([title.key for title in disc_image.wanted(found, "longest", 0)], [0])

    def test_a_film_of_two_clips(self):
        disc = disc_image.opened(self.disc)
        with tempfile.TemporaryDirectory() as work:
            target = Path(work) / "film"
            disc_films.save(disc, "bluray", disc_image.titles(disc)[1][0], target, work, "My; film", self.fail)
            found = about(target)
        self.assertAlmostEqual(float(found["format"]["duration"]), 7, delta=.2)
        self.assertEqual([(stream["codec_name"], stream.get("tags", {}).get("language")) for stream in found["streams"]], [("h264", None), ("ac3", "eng"), ("ac3", "fre")])
        self.assertEqual([float(chapter["start_time"]) for chapter in found["chapters"]], [0, 2, 4])
        self.assertEqual(found["format"]["tags"]["title"], "My; film")

    def test_a_protected_disc_is_left_alone(self):
        copy = Path(self.enterContext(tempfile.TemporaryDirectory())) / "disc"
        shutil.copytree(self.disc, copy)
        path = copy / "BDMV/STREAM/00001.m2ts"
        raw = bytearray(path.read_bytes())
        for start in range(0, len(raw), 6144):
            raw[start + 16:start + 6144] = os.urandom(len(raw[start + 16:start + 6144]))
        path.write_bytes(raw)
        disc = disc_image.opened(copy)
        with self.assertRaisesRegex(ValueError, "copy-protected"):
            disc_image.BlurayCopy(disc, disc_image.titles(disc)[1][0])


@unittest.skipUnless(DVD_TOOLS, "dvdauthor and genisoimage are required")
class DvdTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PIL import Image

        work = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        for name, seconds in (("a", 10), ("b", 6)):
            ffmpeg("-f", "lavfi", "-i", f"testsrc=s=720x576:r=25:d={seconds}", "-f", "lavfi", "-i", f"sine=d={seconds}", "-map", "0", "-map", "1", "-map", "1", "-target", "pal-dvd", "-b:v", "1000k", "-ar", "48000", work / f"{name}.mpg")
        picture = Image.new("RGBA", (720, 576))
        picture.paste((255, 220, 0, 255), (200, 480, 520, 540))
        picture.save(work / "s.png")
        (work / "s.xml").write_text(f'<subpictures format="PAL"><stream><spu start="00:00:02.00" end="00:00:04.00" image="{work}/s.png"/><spu start="00:00:07.00" end="00:00:08.00" image="{work}/s.png"/></stream></subpictures>')
        with (work / "a.mpg").open("rb") as source, (work / "a2.mpg").open("wb") as target:
            subprocess.run(["spumux", "-s0", work / "s.xml"], stdin=source, stdout=target, stderr=subprocess.DEVNULL, check=True)
        (work / "d.xml").write_text(f"""<dvdauthor dest="{work}/D"><vmgm/><titleset><titles><video format="pal" aspect="4:3"/><audio lang="en"/><audio lang="de"/><subpicture lang="en"/>
            <pgc><vob file="{work}/a2.mpg" chapters="0,5"/><vob file="{work}/b.mpg" chapters="0"/></pgc><pgc><vob file="{work}/b.mpg" chapters="0"/></pgc></titles></titleset></dvdauthor>""")
        subprocess.run(["dvdauthor", "-x", work / "d.xml"], env={**os.environ, "VIDEO_FORMAT": "PAL"}, capture_output=True, check=True)
        subprocess.run(["genisoimage", "-quiet", "-dvd-video", "-udf", "-V", "THE_TEST_FILM", "-o", work / "film.iso", work / "D"], capture_output=True, check=True)
        cls.image = work / "film.iso"

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.media, self.work = self.root / "media", self.root / "work"
        self.media.mkdir()
        self.work.mkdir()
        self.enterContext(patch.dict(os.environ, {"NOCTIFLUX_NATIVE_PATH_MAP": json.dumps({str(self.media): str(self.media)})}))
        self.log = []

    def check(self, path, seconds=16, chapters=3, subtitles=(2, 7)):
        found = about(path)
        self.assertAlmostEqual(float(found["format"]["duration"]), seconds, delta=.3)
        self.assertEqual(len(found["chapters"]), chapters)
        self.assertEqual([(stream["codec_name"], stream.get("tags", {}).get("language")) for stream in found["streams"]],
                         [("mpeg2video", None), ("ac3", "eng"), ("ac3", "ger"), *([("dvd_subtitle", "eng")] if subtitles else [])])
        times = subprocess.run([shutil.which("ffprobe"), "-v", "error", "-select_streams", "s", "-show_entries", "packet=pts_time", "-of", "csv=p=0", path], capture_output=True, check=True).stdout.split()
        self.assertEqual([round(float(time.strip(b","))) for time in times], list(subtitles))

    def element(self, **model):
        source = self.media / "Film.iso"
        shutil.copyfile(self.image, source)
        provenance = native_files.provenance(str(self.media), "Film.iso", source.stat())
        variables = {}
        result = disc_films.evaluate(disc_films.EXTRACT, model, source, "Film.iso", variables, str(source), provenance, self.log.append)
        self.assertEqual(variables["disc.name"], "The Test Film")
        return result

    def test_the_longest_title_takes_the_place_of_the_image(self):
        operation = self.element()
        self.assertEqual(operations.apply(operation, self.media / "Film.iso", self.work / "result", "Film.iso"), "Film.mkv")
        self.check(self.work / "result")

    def test_all_titles(self):
        self.assertEqual(self.element(titles="all", minutes=0), 1)
        self.assertEqual({entry.name for entry in self.media.iterdir()}, {"Film.iso", "Film - 01.mkv", "Film - 02.mkv"})
        self.check(self.media / "Film - 01.mkv")
        self.check(self.media / "Film - 02.mkv", 6, 1, ())
        self.assertEqual(self.element(titles="all", minutes=0), 2)
        self.assertEqual(self.element(titles="all"), 2)

    def test_a_protected_disc_is_left_alone(self):
        raw = bytearray(self.image.read_bytes())
        for start in range(0, len(raw), 2048):
            if raw[start:start + 4] == b"\0\0\1\xba" and raw[start + 17] == 0xE0:
                raw[start + 20] |= 0x30
        path = self.media / "Locked.iso"
        path.write_bytes(raw)
        operation = disc_films.evaluate(disc_films.EXTRACT, {}, path, path.name, {}, str(path), None, self.log.append)
        with self.assertRaisesRegex(ValueError, "copy-protected"):
            operations.apply(operation, path, self.work / "result", path.name)

    def test_the_element_is_understood(self):
        document = blueprint.decode({"format": blueprint.FORMAT, "name": "x", "kind": "process", "enabled": True, "steps": [
            {"id": "in", "element": "file.input", "settings": {}, "routes": {"Done": "it"}}, {"id": "it", "element": disc_films.EXTRACT, "settings": {}}]})
        self.assertIsNone(interchange.from_native(document)["steps"].get("diagnostics"))
        self.assertEqual([rehearsal.is_private(disc_films.EXTRACT, model) for model in ({}, {"titles": "all"})], [True, False])

    def test_a_disc_in_the_drive(self):
        test = DriveTests("test_nothing_happens_while_it_is_off")
        test.setUp()
        self.addCleanup(test.doCleanups)
        test.sound = False
        test.put_in(self.image)
        test.save()
        test.look()
        self.assertEqual(sorted(str(path.relative_to(test.films)) for path in test.films.rglob("*")), ["The Test Film", "The Test Film/The Test Film.mkv"])
        self.check(test.films / "The Test Film/The Test Film.mkv")
        self.assertEqual(test.opened, 1)


@unittest.skipUnless(SHELL and FFMPEG, "POSIX and FFmpeg are required")
class DriveTests(unittest.TestCase):
    """The drive is a file here, and cd-paranoia a small script."""
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.films, self.music, self.drive = base / "films", base / "music", base / "drive"
        self.films.mkdir()
        self.music.mkdir()
        self.enterContext(patch.object(app, "DATA", base / "data"))
        app.setup()
        self.db = self.enterContext(closing(app.db()))
        tool = base / "bin/cd-paranoia"
        tool.parent.mkdir()
        tool.write_text(f"""#!/bin/sh
if [ "$3" = -Q ]; then printf '  1.      150 [00:02.00]        0 [00:00.00]    no   no  2\\n  2.      225 [00:03.00]      150 [00:02.00]    no   no  2\\n' >&2; exit; fi
exec {FFMPEG} -v error -f lavfi -i sine=r=44100:d=$(($4 + 1)) -ac 2 "$5"
""")
        tool.chmod(0o755)
        self.enterContext(patch.dict(os.environ, {"NOCTIFLUX_DISC_DRIVES": str(self.drive), "PATH": f"{tool.parent}:{os.environ['PATH']}"}))
        self.enterContext(patch.dict(disc_drives._seen, clear=True))
        self.state, self.sound, self.opened, self.answer = disc_drives.EMPTY, True, 0, None
        self.enterContext(patch.object(disc_drives, "control", self.control))
        self.enterContext(patch.object(disc_drives.music_tools, "ask", lambda service, request: self.ask(request)))
        self.enterContext(patch.object(disc_drives, "cover", return_value=False))

    def control(self, drive, request, value=0):
        if request == disc_drives.EJECT:
            self.opened += 1
        return self.state if request == disc_drives.DRIVE_STATUS else disc_drives.AUDIO if self.sound else 101

    def ask(self, request):
        self.asked = request.full_url
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    def put_in(self, source=None):
        self.drive.unlink(missing_ok=True)
        self.drive.symlink_to(source or "/dev/null")
        self.state = disc_drives.LOADED

    def save(self, **values):
        obj = {**disc_drives.DEFAULTS, "action": "save", "on": True, "films": str(self.films), "music": str(self.music), **values}
        disc_drives.act(self.db, app.db, app.DATA, obj, ("Ann", "admin"), "::1")

    def look(self):
        before = set(disc_drives.threading.enumerate())
        disc_drives.look(app.db)
        for thread in set(disc_drives.threading.enumerate()) - before:
            thread.join(60)
        return disc_drives.details(self.db)["history"]

    def test_nothing_happens_while_it_is_off(self):
        self.put_in()
        self.assertEqual(self.look(), [])
        with self.assertRaisesRegex(ValueError, "Choose a folder"):
            self.save(films="", music="")

    def test_a_music_cd(self):
        tracks = [(1, 0, 150), (2, 150, 225)]
        key = disc_drives.disc_id(tracks)
        self.answer = {"releases": [{"title": "Sea/Side", "date": "1999-05-01", "id": "x", "artist-credit": [{"name": "Ann", "joinphrase": " & "}, {"name": "Bob"}], "media": [
            {"position": 1, "discs": [{"id": key}], "tracks": [{"position": 1, "title": "One"}, {"position": 2, "title": "Two", "artist-credit": [{"name": "Cleo"}]}]}]}]}
        self.save()
        self.put_in()
        entry, = self.look()
        self.assertNotIn("problem", entry)
        self.assertIn(f"/discid/{key}?", self.asked)
        files = sorted(path for path in self.music.rglob("*") if path.is_file())
        self.assertEqual([path.name for path in files], ["01 One.flac", "02 Two.flac"])
        self.assertEqual(files[0].parent.parent, self.music / "Ann & Bob")
        tags = {name.lower(): value for name, value in about(files[1])["format"]["tags"].items()}
        self.assertEqual((tags["artist"], tags["album_artist"], tags["album"], tags["track"], tags["date"]), ("Cleo", "Ann & Bob", "Sea/Side", "2/2", "1999"))
        self.assertEqual(self.opened, 1)
        # The same disc again: nothing is read twice unless somebody asks for it.
        self.state = disc_drives.EMPTY
        self.look()
        self.state = disc_drives.LOADED
        self.assertEqual(len(self.look()), 1)
        disc_drives.begin(app.db, str(self.drive), again=True).join(60)
        self.assertEqual(len(disc_drives.details(self.db)["history"]), 2)
        self.assertEqual(len(list(self.music.rglob("*.flac"))), 4)

    def test_an_unknown_cd_gets_numbers(self):
        self.answer = ValueError("MusicBrainz could not be reached: no network")
        self.save(format="mp3", eject=False)
        self.put_in()
        entry, = self.look()
        self.assertIn("only numbers", entry["notes"][0])
        self.assertEqual(sorted(path.name for path in self.music.rglob("*.mp3")), ["01 Track 01.mp3", "02 Track 02.mp3"])
        self.assertEqual(self.opened, 0)

    def test_a_disc_that_is_no_film(self):
        self.sound = False
        self.save()
        self.put_in()
        entry, = self.look()
        self.assertIn("no DVD or Blu-ray", entry["problem"])
        self.assertEqual((self.opened, list(self.films.iterdir())), (0, []))

    def test_the_name_of_a_cd_on_musicbrainz(self):
        starts = [150, 15363, 32314, 46592, 63414, 80489, 95462]
        self.assertEqual(disc_drives.disc_id([(number + 1, start - 150, starts[number + 1] - start) for number, start in enumerate(starts[:-1])]), "49HHV7Eb8UKF3aQiNmu1GR8vKTY-")

    def test_names_of_discs(self):
        for label, name in (("THE_FILM_D1", "The Film D1"), ("DVD_VIDEO", ""), ("My Trip 2020", "My Trip 2020"), ("", "")):
            self.assertEqual(disc_image.tidy_label(label), name)


if __name__ == "__main__":
    unittest.main()
