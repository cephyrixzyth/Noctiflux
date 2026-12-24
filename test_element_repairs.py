import json
import os
from contextlib import contextmanager
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest
from http.client import BadStatusLine, InvalidURL
from types import SimpleNamespace
from unittest.mock import patch
import zipfile

import child_process
import native_book
import native_shell


class Workspace(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()


@unittest.skipUnless(os.name == "posix", "uses a POSIX shell")
class ShellPlaceholderTests(Workspace):
    def run_script(self, code):
        source = self.root / "input"
        source.write_text("x")
        lines = []
        with patch.object(native_shell, "approved", return_value=True):
            native_shell.execute(1, {"code": code, "outputs": 1}, source, source,
                                 {"title": "it's $HOME \"here\""}, log=lines.append)
        return [line.removeprefix("Info: ") for line in lines]

    def test_a_variable_inside_a_longer_quoted_text_is_filled_in(self):
        value = "it's $HOME \"here\""
        for code in ("echo 'Now {title} done'", "echo \"Now {title} done\"",
                     "# don't trip on this\necho 'Now {title} done'",
                     "cat <<END\nNow {title} done\nEND",
                     "cat <<END >/dev/null\ndon't\nEND\necho 'Now {title} done'"):
            with self.subTest(code=code):
                self.assertIn(f"Now {value} done", self.run_script(code))
        self.assertIn(value, self.run_script("echo '{title}'"))

    def test_text_after_a_heredoc_with_an_apostrophe(self):
        self.assertIn("don't it's $HOME \"here\"", self.run_script("cat <<-'A' <<B\nx\n\tA\ndon't {title}\nB"))


class RequestTests(Workspace):
    def test_form_fields_are_sent_url_encoded(self):
        import native_web_request

        self.assertEqual(native_web_request.form_content("user=bob&token=abc==&note=a%20b c&flag&pct=5%"),
                         b"user=bob&token=abc%3D%3D&note=a%20b+c&flag&pct=5%25")

    def test_a_variable_stays_inside_its_form_field(self):
        from native_web_request import expanded_form

        values = {"title": "Tom & Jerry = C++ 100%20", "rest": "a=1&b=two words", "empty": ""}
        self.assertEqual(expanded_form("name={title}&x=a%20b+c&{empty}", values),
                         b"name=Tom+%26+Jerry+%3D+C%2B%2B+100%2520&x=a%20b+c")
        self.assertEqual(expanded_form("{rest}&k-{title}=1=2", values),
                         b"a=1&b=two+words&k-Tom+%26+Jerry+%3D+C%2B%2B+100%2520=1%3D2")
        self.assertEqual(expanded_form("x={missing}", values), b"x=%7Bmissing%7D")

    def test_a_reply_is_read_up_to_a_limit(self):
        import io
        import native_web_request

        class Reply(io.BytesIO):
            status = 200
            headers = SimpleNamespace(get_content_charset=lambda: None)

        with patch.object(native_web_request, "urlopen", return_value=Reply(b"x" * 11)), \
                patch.object(native_web_request, "MAX_REPLY", 10):
            with self.assertRaisesRegex(ValueError, "larger than"):
                native_web_request.execute({"url": "http://example.test/", "method": "GET"}, {}, lambda message: None)

    def test_a_download_stops_with_the_job(self):
        import io
        import outbound_guard

        with child_process.watching(lambda: True), self.assertRaises(InterruptedError):
            outbound_guard.save(io.BytesIO(b"data"), io.BytesIO())
        with self.assertRaisesRegex(ValueError, "larger than"):
            outbound_guard.save(io.BytesIO(b"data"), io.BytesIO(), limit=3)

    def test_media_servers_say_why_a_request_failed(self):
        import native_arr
        import native_jellyfin
        import native_plex

        connection = ("http://server", "SECRET", [])
        for error in (OSError("refused"), BadStatusLine("junk"), InvalidURL("/x?X-Plex-Token=SECRET")):
            for module, call in (
                    (native_arr, lambda log: native_arr.execute(native_arr.RADARR, {}, {}, "/m/a.mkv", log=log)),
                    (native_plex, lambda log: native_plex.execute(native_plex.UPDATER, {}, "/m/a.mkv", False, log=log)),
                    (native_jellyfin, lambda log: native_jellyfin.update({}, "/m/a.mkv", log=log)),
                    (native_jellyfin, lambda log: native_jellyfin.update({}, "/m/a.mkv", kind=native_jellyfin.EMBY, log=log))):
                with self.subTest(module=module.__name__, error=type(error).__name__):
                    lines = []
                    with patch.object(module.media_connections, "resolve", return_value=connection), \
                            patch.object(module, "urlopen", side_effect=error):
                        self.assertEqual(call(lines.append), 2)
                    self.assertTrue(lines)
                    self.assertNotIn("SECRET", " ".join(lines))

    def test_a_show_lookup_error_takes_the_not_found_output(self):
        import native_tmdb

        lines = []
        with patch.object(native_tmdb, "fetch", side_effect=native_tmdb.TMDBRequestError("TMDB returned HTTP 429")):
            for kind, name in ((native_tmdb.TV, "Some Show - S01E02.mkv"), (native_tmdb.SHOW, "Some Show (2010).mkv")):
                self.assertEqual(native_tmdb.lookup(kind, {}, "/tv/Some Show/" + name, {}, log=lines.append), 2)
        self.assertEqual(sum("429" in line for line in lines), 2)


class DockerTests(Workspace):
    @unittest.skipUnless(os.name == "posix", "uses a shell script")
    def test_cancelling_stops_the_container(self):
        import native_docker

        cli = self.root / "docker"
        cli.write_text(f"#!/bin/sh\necho \"$@\" >> {self.root}/calls\n[ \"$1\" = run ] && sleep 30\nexit 0\n")
        cli.chmod(0o700)
        stop = threading.Event()
        threading.Timer(0.5, stop.set).start()
        with patch.dict(os.environ, NOCTIFLUX_DOCKER_CLI=str(cli)), self.assertRaises(InterruptedError):
            native_docker.execute({"image": "example", "command": "x"}, {}, self.root, lambda message: None,
                                  cancelled=stop.is_set)
        started, killed = (self.root / "calls").read_text().splitlines()
        self.assertEqual(killed, "kill " + started.split("--name ")[1].split()[0])


class ComicTests(Workspace):
    def test_legacy_member_names_are_readable(self):
        self.assertEqual(native_book.member_name("ページ.jpg".encode()), "ページ.jpg")
        name = native_book.member_name("表紙.jpg".encode("shift-jis"))
        name.encode("utf-8")
        self.assertTrue(name.endswith(".jpg"))
        with self.assertRaises(ValueError):
            native_book.member_name(None)

    def test_a_page_below_the_limit_keeps_its_size(self):
        self.assertEqual(native_book.comic_dimensions(800, 1200, 1600, 0), (800, 1200))
        self.assertEqual(native_book.comic_dimensions(3200, 2400, 1600, 0), (1600, 1200))

    def test_publisher_comes_from_the_folder_above_the_series(self):
        for path in ("/comics/Marvel/X-Men/X-Men #1.cbz", "/comics/Marvel/X-Men/Annuals/X-Men #1.cbz"):
            xml, _ = native_book.comic_metadata(path, publisher=True)
            self.assertIn(b"<Publisher>Marvel</Publisher>", xml)
        self.assertNotIn(b"Publisher", native_book.comic_metadata(path)[0])

    def test_archives_are_unpacked_beside_the_working_file(self):
        archive = self.root / "job" / "input"
        archive.parent.mkdir()
        with zipfile.ZipFile(archive, "w") as target:
            target.writestr("a.txt", "a")
        (self.root / "out").mkdir()
        seen = []
        original = native_book.unpack_comic
        def spy(source, staging, **options):
            seen.append(Path(staging).parent)
            return original(source, staging, **options)
        with patch.dict(os.environ, NOCTIFLUX_NATIVE_PATH_MAP=json.dumps({"/out": str(self.root / "out")})), \
                patch.object(native_book, "unpack_comic", spy):
            native_book.extract_comic(archive, "x.zip", "/out", archive_files=True)
        self.assertEqual(seen, [archive.parent])
        self.assertEqual(os.listdir(archive.parent), ["input"])
        self.assertEqual((self.root / "out" / "a.txt").read_text(), "a")


@unittest.skipUnless(os.name == "posix", "uses POSIX directory handles")
class MappedFolderTests(Workspace):
    def test_a_mapped_folder_may_be_a_link_but_links_below_it_are_refused(self):
        import native_files

        (self.root / "disk" / "movies").mkdir(parents=True)
        (self.root / "secret").mkdir()
        (self.root / "media").symlink_to(self.root / "disk")
        (self.root / "disk" / "escape").symlink_to(self.root / "secret")
        with patch.dict(os.environ, NOCTIFLUX_NATIVE_PATH_MAP=json.dumps({"/media": str(self.root / "media")})):
            native_files.write_text({"file": "/media/movies/log.txt", "text": "hi"}, {}, "w")
            with self.assertRaises(OSError):
                native_files.write_text({"file": "/media/escape/log.txt", "text": "hi"}, {}, "w")
        self.assertIn("hi", (self.root / "disk" / "movies" / "log.txt").read_text())
        self.assertEqual(os.listdir(self.root / "secret"), [])

    def test_a_move_that_cannot_finish_returns_the_source(self):
        import native_files
        import native_move

        source, target = self.root / "from", self.root / "to"
        source.mkdir()
        target.mkdir()
        (source / "film.mkv").write_bytes(b"A" * 1000)
        original = native_files.staged_copy

        @contextmanager
        def interrupted(*args, **options):
            with original(*args, **options) as result:
                (target / "film.mkv").write_text("someone else")
                yield result

        with native_files.directory_fd(source) as parent, native_files.directory_fd(target) as destination:
            expected = native_files.signature(os.stat("film.mkv", dir_fd=parent))
            real = os.replace
            def other_disk(old, new, **options):
                if old == "claimed":
                    raise OSError(18, "Invalid cross-device link")
                return real(old, new, **options)
            with patch.object(native_files, "staged_copy", interrupted), \
                    patch.object(native_move.os, "replace", other_disk), \
                    self.assertRaisesRegex(ValueError, "Destination changed"):
                native_move.move(parent, "film.mkv", expected, destination, "film.mkv", None, None)
        self.assertEqual(os.listdir(source), ["film.mkv"])
        self.assertEqual((source / "film.mkv").read_bytes(), b"A" * 1000)
        self.assertEqual(os.listdir(target), ["film.mkv"])
        self.assertEqual((target / "film.mkv").read_text(), "someone else")


@unittest.skipUnless(shutil.which("ffmpeg"), "needs FFmpeg")
class VideoTests(Workspace):
    def film(self, path):
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=s=64x64:d=1", "-c:v", "mpeg4",
                        "-f", "matroska", str(path)], check=True)

    def test_a_burned_subtitle_path_may_hold_special_characters(self):
        from media_ops import burn_subtitle_filter

        folder = self.root / "a:b, [c] it's;d"
        folder.mkdir()
        subtitle = folder / "text.srt"
        subtitle.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello\n")
        self.film(self.root / "film")
        filters = subprocess.run(["ffmpeg", "-v", "error", "-filters"], capture_output=True, text=True).stdout
        if " subtitles " not in filters:
            self.skipTest("this FFmpeg cannot burn subtitles")
        for start in (0, 1):
            subprocess.run(["ffmpeg", "-v", "error", "-i", str(self.root / "film"), "-vf",
                            burn_subtitle_filter(subtitle, start), "-f", "null", "-"], check=True, capture_output=True)

    def test_a_second_builder_run_continues_from_the_first_result(self):
        import native_builder as builder
        import native_media

        source, first, second = (self.root / name for name in ("one.mkv", "two.mp4", "three.mkv"))
        self.film(source)
        settings = {"hardware_decoding": "auto", "strictness": "experimental", "refresh_metadata": False}
        variables = {}
        native_media.store_video_info(variables, native_media.media_info(source, variables=variables))
        builder.prepare(builder.START, {}, str(source), source.name, variables, require_video_info=True)
        builder.prepare("build.remux_to_mp4", {}, str(source), source.name, variables)
        port, operation = builder.prepare(builder.EXECUTOR, settings, str(source), source.name, variables)
        self.assertEqual(port, 1)
        operation.run(str(source), str(first), source.name)
        source.unlink()
        builder.prepare("build.remux_to_mkv", {}, str(first), first.name, variables)
        port, operation = builder.prepare(builder.EXECUTOR, settings, str(first), first.name, variables)
        self.assertEqual(port, 1)
        operation.run(str(first), str(second), first.name)
        self.assertGreater(second.stat().st_size, 0)


if __name__ == "__main__":
    unittest.main()
