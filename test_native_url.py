from contextlib import closing
import base64
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from file_properties import ACCESS
import native_url as url


class UrlTests(unittest.TestCase):
    def test_urls(self):
        expected = "https://www.youtube.com/watch?v=abcdefghijk"
        self.assertEqual(url.canonical("https://youtu.be/abcdefghijk?t=2"),expected)
        for invalid in ["http://youtube.com/watch?v=abcdefghijk", "https://youtube.com@localhost/x",
                        "https://youtube.com:8443/watch?v=abcdefghijk",expected+"&v=abcdefghijk"]:
            with self.assertRaises(ValueError):
                url.canonical(invalid)
        self.assertFalse(url.supports(url.FUNCTION, {"outputs":1,"code":"return 1"}))

    def test_script_download_never_publishes_an_incomplete_payload(self):
        from email.message import Message
        from io import BytesIO
        from time import monotonic
        from uuid import UUID

        with tempfile.TemporaryDirectory() as tmp, patch.object(url,"SCRIPT_DOWNLOAD_LIMIT",6):
            directory = Path(tmp)
            for data, length, expected_warning in (
                (b"short", "6", "ended prematurely"),
                (b"too long", "8", "maximum allowed size"),
                (b"too long", None, "exceeded limit"),
            ):
                with self.subTest(length=length):
                    stream = BytesIO(data)
                    stream.headers = Message()
                    if length is not None:
                        stream.headers["Content-Length"] = length
                    with patch.object(url,"build_opener") as opener:
                        opener.return_value.open.return_value = stream
                        messages = []
                        self.assertEqual(url.download_script_file("http://127.0.0.1/input.BIN",directory,
                                                                  monotonic()+2,messages.append),"")
                        self.assertIn(expected_warning,messages[-1])
                    self.assertEqual(list(directory.iterdir()), [])
            stream = BytesIO(b"result")
            stream.headers = Message()
            stream.headers["Content-Length"] = "6"
            with patch.object(url,"build_opener") as opener:
                opener.return_value.open.return_value = stream
                name = url.download_script_file("http://127.0.0.1/input.BIN",directory,monotonic()+2,lambda _:None)
            self.assertEqual(Path(name).suffix,".bin")
            self.assertEqual(str(UUID(Path(name).stem)),Path(name).stem)
            self.assertEqual((directory/name).read_bytes(),b"result")

    def test_generic_input_preserves_url(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "input"
            original = "https://example.org/page?a=1&b=2#part"
            source.write_text(original)
            variables = {}
            self.assertEqual(url.prepare(url.INPUT, {"download": False}, source, "page.url", variables), (1, None))
            self.assertEqual(variables["Url"], original)
            with self.assertRaises(ValueError):
                url.Download(variables).run(source, source, "page.url")

    def test_downloader_and_publication(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            job = root/"job"
            out = root/"out"
            job.mkdir()
            out.mkdir()
            fake = root/"yt-dlp"
            fake.write_text("""#!/usr/bin/env python3
import json,sys
from pathlib import Path
args=sys.argv[1:]
assert '--ignore-config' in args and args[-2:] == ['--','https://www.youtube.com/watch?v=abcdefghijk']
if '--dump-json' in args: print(json.dumps({'title':'Fixture  Title: /News \"Cut\"?','thumbnail':'present'}))
elif '--skip-download' in args:
    assert '--convert-thumbnails' not in args
    Path('poster.jpg').write_bytes(b'poster')
else: Path('media.mkv').write_bytes(b'test video bytes')
""")
            fake.chmod(0o700)
            env = {"HELLFILES_YTDLP":str(fake),"HELLFILES_FFMPEG":str(fake),
                   "HELLFILES_NATIVE_PATH_MAP":json.dumps({"/media/music-videos":str(out)})}
            with patch.dict(os.environ,env):
                source = job/"input"
                source.write_text("https://youtu.be/abcdefghijk&fixture=1")
                effects = []
                vars = {ACCESS: lambda *args: effects.append(args)}
                url.prepare(url.INPUT,{"download":False},source,"source.url",vars)
                working = job/"step"
                op = url.Download(vars)
                stem = "Fixture Title - News Cut" + ("" if os.name == "nt" else "?")
                preview = b"fixture preview"
                with patch("graph.thumbnail_image", return_value=preview):
                    self.assertEqual(op.run(source, working, "source.url"), stem + ".mkv")
                self.assertTrue(op.thumbnail_set)
                self.assertEqual(effects, [("set-thumbnail", None, base64.b64encode(preview).decode("ascii")),
                                           ("set-display-name", None, 'Fixture  Title: /News "Cut"?'),
                                           ("set-original-size", None, len(b"test video bytes"))])
                model = {"destination_path":"/media/music-videos","destination_file":"{OutputName}"}
                url.publish(model,working,source,vars,None)
                publication = vars[url.files.PUBLISHED_WORKING]
                self.assertEqual(publication[:2], (working, Path("/media/music-videos") / (stem + ".mkv")))
                with self.assertRaises(FileExistsError):
                    url.publish(model,working,source,vars,None)
                model.update(input_file="{ThumbOutput}",destination_file="{ThumbFile}")
                vars["ThumbOutput"] = str(fake)
                url.publish(model,working,source,vars,None)
                self.assertEqual(vars[url.files.PUBLISHED_WORKING], publication)
                self.assertEqual((out/(stem + "-poster.webp")).read_bytes(), b"poster")
                self.assertEqual((out/(stem + ".mkv")).read_bytes(), b"test video bytes")

    def test_metadata_recovery_and_download_failures(self):
        from subprocess import CompletedProcess

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, working = root / "source.url", root / "working"
            for mode, error in (("probe failure", "Failed getting video information JSON"),
                                ("missing title", "Failed to get video title from yt-dlp output"),
                                ("missing video", "Output file does not exist"),
                                ("short video", "Output file has no data"),
                                ("recover", None)):
                with self.subTest(mode=mode):
                    effects = []
                    variables = {url.URL: "https://youtu.be/abcdefghijk", ACCESS: lambda *args: effects.append(args)}

                    def downloader(args, *, cwd, **options):
                        if "--dump-json" in args:
                            stdout = (b'wrapper: {"title": "A/clip..."}' if mode != "missing title"
                                      else b'wrapper: {"description": "only"}')
                            return CompletedProcess(args, int(mode == "probe failure"), stdout)
                        if mode in ("short video", "recover"):
                            (Path(cwd) / "media.mkv").write_bytes(b"tiny" if mode == "short video" else b"recoverable")
                        return CompletedProcess(args, 1)

                    with patch.object(url, "tool", return_value="/fixture"), patch.object(url.subprocess, "run", downloader):
                        if error:
                            with self.assertRaisesRegex(ValueError, error):
                                url.Download(variables).run(source, working, "source.url")
                            expected = [] if mode in ("probe failure", "missing title") else [("set-display-name", None, "A/clip...")]
                            self.assertEqual(effects, expected)
                            self.assertFalse(working.exists())
                        else:
                            self.assertEqual(url.Download(variables).run(source, working, "source.url"), "Aclip....mkv")
                            self.assertEqual(working.read_bytes(), b"recoverable")
                            self.assertEqual(effects, [("set-display-name", None, "A/clip..."),
                                                       ("set-original-size", None, len(b"recoverable"))])

    @unittest.skipUnless(os.environ.get("HELLFILES_REFERENCE_DB"),"Requires installed Hellfiles seed")
    def test_seed(self):
        from interchange import from_native
        from native_files import needs_provenance
        with closing(sqlite3.connect(Path(os.environ["HELLFILES_REFERENCE_DB"]).as_uri()+"?mode=ro",uri=True)) as db:
            uid,name,data = db.execute("select Uid,Name,Data from DbObject where Name='YouTube Download'").fetchone()
        doc = json.loads(data)
        doc.update(Uid=uid,Name=name)
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ,{"HELLFILES_NATIVE_PATH_MAP":json.dumps({"/media/music-videos":tmp})}):
            steps = from_native(doc)["steps"]
            self.assertFalse(steps.get("nativeDraft"),steps.get("diagnostics"))
            self.assertEqual(len(steps["nodes"]),13)
            self.assertFalse(needs_provenance(steps))
