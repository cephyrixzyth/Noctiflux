"""Merging, splitting and compressing PDF files, and office files to PDF."""
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
import os
from pathlib import Path
import shutil
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import blueprint
import interchange
import native_files
import operations
import pdf_tools as tools
import plugin_settings

try:
    import pikepdf
    from PIL import Image, ImageDraw, ImageFilter
except ImportError:
    pikepdf = None


def pages(*texts, bookmarks=()):
    """A PDF file with one line of text on each page. An empty text makes an empty page."""
    with pikepdf.new() as document:
        font = document.make_indirect(pikepdf.Dictionary(Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1, BaseFont=pikepdf.Name.Helvetica))
        for text in texts:
            document.add_blank_page(page_size=(300, 400))
            page = document.pages[-1]
            page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))
            page.Contents = pikepdf.Stream(document, f"BT /F1 24 Tf 40 300 Td ({text}) Tj ET".encode() if text else b"")
        if bookmarks:
            tools.add_bookmarks(document, bookmarks)
        result = BytesIO()
        document.save(result)
    return result.getvalue()


def photo(width=1600, height=1200, form="JPEG", **options):
    """Something with soft edges and noise, as from a camera."""
    image = Image.effect_noise((width, height), 60).convert("RGB")
    ImageDraw.Draw(image).ellipse((width // 4, height // 4, width // 2, height // 2), fill="red")
    result = BytesIO()
    image.filter(ImageFilter.GaussianBlur(2)).save(result, form, **options)
    return result.getvalue()


@unittest.skipUnless(pikepdf, "pikepdf is required")
class PdfToolTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.media, self.work = self.root / "media", self.root / "work"
        self.media.mkdir()
        self.work.mkdir()
        self.enterContext(patch.dict(os.environ, {"NOCTIFLUX_NATIVE_PATH_MAP": json.dumps({str(self.media): str(self.media)})}))
        self.log = []

    def file(self, name, content):
        path = self.media / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(content)
        return path

    def do(self, kind, source, settings=None, provenance=None, name=None, **model):
        """The number of the output, or the name of the changed file, which is self.result then."""
        name = name or source.name
        provenance = provenance or native_files.provenance(str(self.media), source.relative_to(self.media).as_posix(), source.stat(), with_siblings=True)
        working = self.work / "current"
        shutil.copyfile(source, working)
        self.assertTrue(tools.supports(kind, model))
        with plugin_settings.using(settings or {}):
            result = tools.evaluate(kind, model, working, name, {}, str(source), provenance, self.log.append)
            if not isinstance(result, int):
                result = operations.apply(result, working, self.work / "result", name)
        self.assertEqual({entry.name for entry in self.work.iterdir()} - {"current", "result"}, set())
        return result

    def texts(self, path=None):
        found = tools.pdf_ocr.run([tools.pdf_ocr.tool("pdftotext"), path or self.work / "result", "-"]).decode()
        return [page.strip() for page in found.split("\f")[:-1]]

    def outline(self, path=None):
        with pikepdf.open(path or self.work / "result") as document:
            return tools.bookmarks(document)

    def test_the_elements_are_understood(self):
        for kind in tools.TYPES:
            with self.subTest(kind):
                document = blueprint.decode({"format": blueprint.FORMAT, "name": "x", "kind": "process", "enabled": True, "steps": [
                    {"id": "in", "element": "file.input", "settings": {}, "routes": {"Done": "it"}}, {"id": "it", "element": kind, "settings": {}}]})
                self.assertIsNone(interchange.from_native(document)["steps"].get("diagnostics"))
        for kind, model in ((tools.SPLIT, {"by": "colour"}), (tools.SPLIT, {"pages": 0}), (tools.COMPRESS, {"dpi": 5}), (tools.MERGE, {"other": 1})):
            self.assertFalse(tools.supports(kind, model), model)

    def test_merge_an_archive_in_the_order_people_expect(self):
        path = self.media / "Invoices.zip"
        with ZipFile(path, "w") as archive:
            archive.writestr("10.pdf", pages("ten"))
            archive.writestr("2.pdf", pages("two", "three", bookmarks=[("Chapter", 1, [("Part", 1, [])])]))
            archive.writestr("notes.txt", "no")
            archive.writestr("__MACOSX/2.pdf", "no")
            archive.writestr("11.jpg", photo(600, 300, dpi=(150, 150)))
        cover = self.file("cover.pdf", pages("cover"))
        self.assertEqual(self.do(tools.MERGE, path, first=str(cover)), "Invoices.pdf")
        self.assertEqual(self.texts(), ["cover", "two", "three", "ten", ""])
        self.assertEqual(self.outline(), [("cover", 0, []), ("2", 1, [("Chapter", 2, [("Part", 2, [])])]), ("10", 3, []), ("11", 4, [])])
        with pikepdf.open(self.work / "result") as document:
            self.assertEqual([float(value) for value in document.pages[4].mediabox], [0, 0, 288, 144])
        self.assertEqual(self.do(tools.MERGE, path, bookmarks=False), "Invoices.pdf")
        self.assertEqual(self.outline(), [("Chapter", 1, [("Part", 1, [])])])

    def test_merge_a_folder(self):
        path = self.media / "snapshot.zip"
        with ZipFile(path, "w") as archive:
            archive.writestr("a.pdf", pages("a"))
            archive.writestr("b.pdf", pages("b"))
        self.assertEqual(self.do(tools.MERGE, path, provenance={"input_type": "folder", "root": str(self.media), "relative": "in/My scans"}, name="My scans"), "My scans.pdf")
        self.assertEqual(self.texts(), ["a", "b"])

    def test_merge_one_file(self):
        path = self.file("letter.pdf", pages("letter"))
        self.assertEqual(self.do(tools.MERGE, path), 2)
        self.file("terms.pdf", pages("terms"))
        self.assertEqual(self.do(tools.MERGE, path, last=str(self.media / "terms.pdf")), "letter.pdf")
        self.assertEqual(self.texts(), ["letter", "terms"])
        for first, message in ((str(self.media / "x.docx"), "neither"), ("/etc/other.pdf", "mapping")):
            with self.assertRaisesRegex(ValueError, message):
                self.do(tools.MERGE, path, first=first)
        with self.assertRaisesRegex(ValueError, "readable PDF"):
            self.do(tools.MERGE, self.file("bad.pdf", b"nothing"), last=str(path))

    def test_pictures_become_pages(self):
        for form, mode in (("PNG", "RGBA"), ("PNG", "P"), ("PNG", "1"), ("PNG", "I;16"), ("JPEG", "CMYK"), ("GIF", "L"), ("TIFF", "LA")):
            with self.subTest(form=form, mode=mode):
                image = Image.new("RGB", (200, 100), "white")
                ImageDraw.Draw(image).rectangle((0, 0, 99, 99), fill="black")
                image = image.convert("L").point(lambda value: value * 257, "I").convert("I;16") if mode == "I;16" else image.convert(mode)
                data = BytesIO()
                image.save(data, form)
                self.assertEqual(self.do(tools.MERGE, self.file(f"p.{form.lower()}", data.getvalue())), "p.pdf")
                target = self.work / "seen"
                tools.pdf_ocr.run([tools.pdf_ocr.tool("pdftoppm"), "-singlefile", "-gray", self.work / "result", target])
                with Image.open(self.work / "seen.pgm") as page:
                    left, right = page.getpixel((page.width // 4, page.height // 2)), page.getpixel((page.width * 3 // 4, page.height // 2))
                (self.work / "seen.pgm").unlink()
                self.assertLess(left, 40)
                self.assertGreater(right, 215)
        turned = Image.new("RGB", (200, 100), "white")
        exif = turned.getexif()
        exif[274] = 6
        data = BytesIO()
        turned.save(data, "JPEG", exif=exif)
        self.do(tools.MERGE, self.file("turned.jpg", data.getvalue()))
        with pikepdf.open(self.work / "result") as document:
            _, _, width, height = map(float, document.pages[0].mediabox)
        self.assertGreater(height, width)
        frames = BytesIO()
        turned.save(frames, "TIFF", save_all=True, append_images=[turned, turned])
        self.do(tools.MERGE, self.file("three.tif", frames.getvalue()))
        self.assertEqual(len(self.texts()), 3)

    def parts(self, path):
        return {entry.name: self.texts(entry) for entry in sorted(path.parent.iterdir()) if entry != path}

    def test_split(self):
        cases = {
            "pages": (dict(by="pages", pages=2), {"x 01.pdf": ["one", "two"], "x 02.pdf": ["", "four"], "x 03.pdf": ["five"]}),
            "ranges": (dict(by="ranges", ranges="2, 4-, -1, 9"), {"x 01.pdf": ["two"], "x 02.pdf": ["four", "five"], "x 03.pdf": ["one"]}),
            "blank": (dict(by="blank"), {"x 01.pdf": ["one", "two"], "x 02.pdf": ["four", "five"]}),
            "bookmarks": (dict(by="bookmarks"), {"x 01.pdf": ["one"], "x 02 A B.pdf": ["two", ""], "x 03 End.pdf": ["four", "five"]}),
        }
        for number, (name, (model, expected)) in enumerate(cases.items()):
            with self.subTest(name):
                path = self.file(f"{number}/x.pdf", pages("one", "two", "", "four", "five", bookmarks=[("A/B", 1, [("Deep", 2, [])]), ("End", 3, [])]))
                self.assertEqual(self.do(tools.SPLIT, path, **model), 1)
                self.assertEqual(self.parts(path), expected)
                self.assertEqual(self.do(tools.SPLIT, path, **model), 2)
                self.assertEqual(self.do(tools.SPLIT, path, **model, replace_existing=True), 1)
                self.assertEqual(self.parts(path), expected)
        self.assertEqual(self.outline(self.media / "3" / "x 02 A B.pdf"), [("A/B", 0, [("Deep", 1, [])])])
        single = self.file("one/x.pdf", pages("one"))
        for by in ("pages", "blank", "bookmarks"):
            self.assertEqual(self.do(tools.SPLIT, single, by=by), 2)
        for wrong in ("a", "3-2", "0"):
            with self.assertRaises(ValueError):
                self.do(tools.SPLIT, single, by="ranges", ranges=wrong)

    def test_compress(self):
        archive = self.media / "in.zip"
        with ZipFile(archive, "w") as writer:
            writer.writestr("1.jpg", photo(quality=95))
            writer.writestr("2.png", photo(800, 600, "PNG"))
            writer.writestr("3.pdf", pages("words stay"))
        self.do(tools.MERGE, archive)
        source = self.file("big.pdf", (self.work / "result").read_bytes())
        self.assertEqual(self.do(tools.COMPRESS, source, dpi=100), "big.pdf")
        self.assertLess((self.work / "result").stat().st_size, source.stat().st_size / 4)
        self.assertEqual(self.texts()[2], "words stay")
        with pikepdf.open(self.work / "result") as document:
            image = document.pages[0].Resources.XObject.Im0
            self.assertLess(image.Width, 1200)
            self.assertEqual(image.Filter, "/DCTDecode")
        for path, name in ((source, "before"), (self.work / "result", "after")):
            tools.pdf_ocr.run([tools.pdf_ocr.tool("pdftoppm"), "-singlefile", "-r", 40, path, self.root / name])
        with Image.open(self.root / "before.ppm") as before, Image.open(self.root / "after.ppm") as after:
            self.assertEqual(before.size, after.size)
            from PIL import ImageChops, ImageStat
            self.assertLess(max(ImageStat.Stat(ImageChops.difference(before, after)).mean), 6)
        self.assertEqual(self.do(tools.COMPRESS, self.file("small.pdf", (self.work / "result").read_bytes()), dpi=100), 2)
        self.assertEqual(self.do(tools.COMPRESS, self.file("signed.pdf", source.read_bytes() + b"\n% /ByteRange [0 1 2 3]")), 2)

    def test_a_locked_file_says_so(self):
        with pikepdf.open(BytesIO(pages("secret"))) as document:
            document.save(self.media / "locked.pdf", encryption=pikepdf.Encryption(user="a", owner="b"))
        for kind in (tools.COMPRESS, tools.SPLIT):
            with self.assertRaisesRegex(ValueError, "password"):
                self.do(kind, self.media / "locked.pdf")

    def test_office_files_go_to_the_service(self):
        seen, answer = {}, [200, b"%PDF-1.7 x"]

        class Service(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                message = BytesParser().parsebytes(b"Content-Type: " + self.headers["Content-Type"].encode() + b"\r\n\r\n" + body)
                seen.update({"route": self.path}, **{part.get_param("name", header="content-disposition"): (part.get_filename(), part.get_payload(decode=True)) for part in message.get_payload()})
                self.send_response(answer[0])
                self.end_headers()
                self.wfile.write(answer[1])

            def log_message(self, *_):
                pass
        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Service))
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        settings = {"gotenberg": {"server_url": f"http://127.0.0.1:{server.server_port}/"}}
        source = self.file("Übersicht 2026.docx", b"PK office")
        self.assertEqual(self.do(tools.CONVERT, source, settings, archive=True), "Übersicht 2026.pdf")
        self.assertEqual(seen, {"route": "/forms/libreoffice/convert", "files": ("file.docx", b"PK office"), "pdfa": (None, b"PDF/A-2b")})
        self.assertEqual(self.do(tools.CONVERT, self.file("a.mkv", b"x"), settings), 2)
        answer[:] = 200, b"<html>"
        with self.assertRaisesRegex(ValueError, "did not produce"):
            self.do(tools.CONVERT, source, settings)
        answer[:] = 400, b"no such\nformat"
        with self.assertRaisesRegex(ValueError, "no such format"):
            self.do(tools.CONVERT, source, settings)
        with patch.object(shutil, "which", return_value=None), self.assertRaisesRegex(ValueError, "Integrations"):
            self.do(tools.CONVERT, source)

    @unittest.skipUnless(shutil.which("soffice"), "LibreOffice is required")
    def test_office_files_with_libreoffice(self):
        source = self.file("Notes.rtf", rb"{\rtf1 Hello from an office file}")
        self.assertEqual(self.do(tools.CONVERT, source, archive=True), "Notes.pdf")
        self.assertEqual(self.texts(), ["Hello from an office file"])
        self.assertIn(b"pdfaid", (self.work / "result").read_bytes())


if __name__ == "__main__":
    unittest.main()
