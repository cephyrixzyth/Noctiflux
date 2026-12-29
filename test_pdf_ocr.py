import importlib.util
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest
import zlib

import interchange
import operations
import pdf_ocr
import subtitle_ops

FONT = next(Path("/usr/share/fonts").rglob("LiberationSans-Regular.ttf"), None)
TOOLS = FONT and importlib.util.find_spec("pikepdf") and all(map(shutil.which, ("pdftoppm", "tesseract", "convert"))) and "eng" in subtitle_ops.installed_ocr_languages(
    "tesseract", os.environ.get("TESSDATA_PREFIX"))


def document(*pages):
    """A PDF of (picture or text, entries of the page) in which a picture fills its 400 × 600 page."""
    objects = ["<</Type/Catalog/Pages 2 0 R>>", None]
    kids = []
    for content, entries in pages:
        number = len(objects) + 1
        kids.append(f"{number} 0 R")
        if isinstance(content, str):
            stream, resources = f"BT /F 20 Tf 50 300 Td ({content}) Tj ET".encode(), "/Font<</F<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>>>"
        else:
            stream, resources = b"q 400 0 0 600 0 0 cm /I Do Q", f"/XObject<</I {number + 2} 0 R>>"
        objects.append(f"<</Type/Page/Parent 2 0 R/MediaBox[0 0 400 600]/Resources<<{resources}>>/Contents {number + 1} 0 R{entries}>>")
        objects.append((f"<</Length {len(stream)}>>", stream))
        if not isinstance(content, str):
            raw = zlib.compress(content)
            objects.append((f"<</Type/XObject/Subtype/Image/Width 1200/Height 1800/BitsPerComponent 8/ColorSpace/DeviceGray"
                            f"/Filter/FlateDecode/Length {len(raw)}>>", raw))
    objects[1] = f"<</Type/Pages/Count {len(kids)}/Kids[{' '.join(kids)}]>>"
    out, places = bytearray(b"%PDF-1.7\n"), []
    for number, value in enumerate(objects, 1):
        places.append(len(out))
        head, stream = value if isinstance(value, tuple) else (value, None)
        out += f"{number} 0 obj\n{head}\n".encode() + (b"stream\n" + stream + b"\nendstream\n" if stream is not None else b"") + b"endobj\n"
    start = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode() + b"".join(b"%010d 00000 n \n" % place for place in places)
    return bytes(out + f"trailer<</Size {len(objects) + 1}/Root 1 0 R>>\nstartxref\n{start}\n%%EOF\n".encode())


@unittest.skipUnless(TOOLS, "Tesseract, pikepdf, Poppler and ImageMagick and Liberation Sans are required")
class SearchableTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.said = []

    def scan(self, text, turn=0):
        """Gray pixels of a page with one word near its top left, seen after ``turn`` degrees."""
        shape = "1800x1200" if turn % 180 else "1200x1800"
        return subprocess.run(["convert", "-size", shape, "xc:white", "-font", FONT, "-pointsize", "110", "-fill", "black", "-annotate", "+330+520", text,
                               "-rotate", str(-turn), "-depth", "8", "gray:-"], check=True, capture_output=True).stdout

    def make(self, raw, name="scan.pdf", **model):
        source, target = self.root / name, self.root / "out"
        source.write_bytes(raw)
        operation = pdf_ocr.prepare(model, source, name, self.said.append)
        if operation is None:
            return None
        self.assertEqual(operations.apply(operation, source, target, name), Path(name).stem + ".pdf")
        self.assertEqual(source.read_bytes(), raw)
        self.assertEqual({path.name for path in self.root.iterdir()}, {name, "out"})
        with importlib.import_module("pikepdf").open(target) as result:
            self.assertEqual(result.check_pdf_syntax() if hasattr(result, "check_pdf_syntax") else result.check(), [])
        return target

    def words(self, path):
        text = subprocess.run(["pdftotext", "-cropbox", "-bbox", path, "-"], check=True, capture_output=True, text=True).stdout
        return [[(word, *map(float, numbers)) for *numbers, word in re.findall(
            r'<word xMin="([\d.-]+)" yMin="([\d.-]+)" xMax="([\d.-]+)" yMax="([\d.-]+)">(.*?)</word>', page)] for page in text.split("<page ")[1:]]

    def ink(self, path, page):
        """Where the dark part of a page is, in points."""
        raw = subprocess.run(["pdftoppm", "-cropbox", "-r", "72", "-gray", "-f", str(page), "-l", str(page), path], check=True, capture_output=True).stdout
        head = re.match(rb"P5\s+(\d+)\s+(\d+)\s+255\s", raw)
        width, pixels = int(head[1]), raw[head.end():]
        dark = [divmod(at, width) for at, value in enumerate(pixels) if value < 100]
        return min(x for _, x in dark), min(y for y, _ in dark), max(x for _, x in dark), max(y for y, _ in dark)

    def test_words_lie_on_their_picture(self):
        entries = ["", "/Rotate 90", "/Rotate 180", "/Rotate 270", "/CropBox[40 60 390 590]", "/TrimBox[50 20 380 560]",
                   "/CropBox[10 5 395 590]/TrimBox[50 20 380 560]/Rotate 90", "/CropBox[10 5 395 590]/TrimBox[30 20 340 580]/Rotate 180",
                   "/CropBox[10 5 395 590]/TrimBox[20 40 380 560]/Rotate 270"]
        turns = [int((re.search(r"Rotate (\d+)", entry) or [0, 0])[1]) for entry in entries]
        result = self.make(document(*((self.scan("Harvest", turn), entry) for turn, entry in zip(turns, entries))))
        for number, (entry, words) in enumerate(zip(entries, self.words(result)), 1):
            with self.subTest(entry):
                self.assertEqual([word[0] for word in words], ["Harvest"])
                left, top, right, bottom = self.ink(result, number)
                _, x0, y0, x1, y1 = words[0]
                self.assertLess(abs(x0 - left) + abs(x1 - right), 8)
                self.assertTrue(y0 - 5 < top and bottom < y1 + 5 and y1 - y0 < 60, (words, self.ink(result, number)))

    def test_only_pages_without_text_are_read(self):
        result = self.make(document(("Typed page", ""), (self.scan("Scanned"), ""), (self.scan(" "), "")))
        self.assertEqual([[word[0] for word in page] for page in self.words(result)], [["Typed", "page"], ["Scanned"], []])
        self.assertIn("2 of 3 pages", self.said[0])
        self.assertIsNone(self.make(document(("Typed page", ""))))

    def test_the_picture_does_not_change(self):
        raw = document((self.scan("Same"), ""))
        result = self.make(raw)
        shots = [subprocess.run(["pdftoppm", "-r", "150", path], check=True, capture_output=True).stdout for path in (self.root / "scan.pdf", result)]
        self.assertEqual(*shots)

    def test_a_signed_file_is_left_alone(self):
        self.assertIsNone(self.make(document((self.scan("Signed"), "/Annots[<</ByteRange [0 1 2 3]>>]"))))
        self.assertIn("digital signature", self.said[-1])

    def test_a_picture_becomes_a_pdf(self):
        for suffix in ("png", "jpg", "tif"):
            source = self.root / ("photo." + suffix)
            subprocess.run(["convert", "-size", "1200x600", "xc:white", "-density", "200", "-units", "PixelsPerInch", "-font", FONT, "-pointsize", "50", "-annotate", "+200+300",
                            "Receipt", "-depth", "8", source], check=True)
            raw = source.read_bytes()
            source.unlink()
            result = self.make(raw, source.name)
            self.assertEqual(self.words(result)[0][0][0], "Receipt")
            (self.root / source.name).unlink()
            result.unlink()

    def test_what_cannot_be_read_is_explained(self):
        with self.assertRaisesRegex(ValueError, "cannot read"):
            self.make(document((self.scan("x"), "")), languages=["en", "nl"])
        with self.assertRaisesRegex(ValueError, "PDF file or a picture"):
            self.make(b"x", "a.txt")
        deep = self.root / "deep.tif"
        subprocess.run(["convert", "-size", "300x100", "xc:gray", "-alpha", "set", "-depth", "16", deep], check=True)
        with self.assertRaisesRegex(ValueError, "cannot open this picture"):
            self.make(deep.read_bytes(), "deeper.tif")
        with self.assertRaisesRegex(ValueError, "pdfinfo failed"):
            self.make(b"%PDF-1.7 nothing")


class ModelTests(unittest.TestCase):
    def test_model(self):
        self.assertEqual(interchange.native_outputs(pdf_ocr.SEARCHABLE, {"languages": ["en"]}), 2)
        self.assertIsNone(interchange.native_outputs(pdf_ocr.SEARCHABLE, {"languages": "en"}))


if __name__ == "__main__":
    unittest.main()
