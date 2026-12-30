"""The QR code, the page reader, the language model, the loudness and the PDF text, which used to come from outside programs."""
import hashlib
import math
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import language_model
import loudness
import native_pdf
import page_links
import qr_code
import subtitle_language
import workshop_language


class QrTests(unittest.TestCase):
    def test_known_code(self):
        # Compared with segno 1.6.6, and read back with OpenCV, when this was written.
        rows = qr_code.matrix("otpauth://totp/Noctiflux:ann?secret=ABCDEFGHIJKLMNOPQRSTUVWXYZ234567&issuer=Noctiflux")
        self.assertEqual(hashlib.sha256(repr(rows).encode()).hexdigest(), "6142c10b25f9140b2649859e9990df6aee2475e0092ca1be1b1935db57cc6f5f")

    def test_sizes(self):
        for length, side in ((14, 21), (15, 25), (213, 57), (2331, 177)):
            version, stream = qr_code.codewords(b"x" * length)
            self.assertEqual((version * 4 + 17, len(stream)), (side, qr_code.capacity(version)))
        with self.assertRaisesRegex(ValueError, "too long"):
            qr_code.codewords(b"x" * 2332)

    def test_picture(self):
        picture = qr_code.svg("hello")
        self.assertIn('viewBox="0 0 27 27"', picture)
        self.assertIn("M3 3h1v1h-1z", picture)


class PageTests(unittest.TestCase):
    PAGE = """<!doctype html><A HREF="https://a.test/x?b=1&amp;c=2">x<a href='../up.html'><a href=//cdn.test/z><a href="mailto:a@b.test"><a href="javascript:run()"><a>
        <a href=""><!-- <a href="https://hidden.test/"> --><script>"<a href='https://script.test/'>"</script>
        <img src="p.png" content="https://a.test/large.PNG"><img src='data:image/png;base64,AA'><img src=https://b.test/q.jpg /><img src="http://[broken">"""

    def test_links_and_pictures(self):
        self.assertEqual(page_links.addresses(self.PAGE), ["https://a.test/x?b=1&c=2"])
        self.assertEqual(page_links.addresses(self.PAGE, base="https://h.test/d/e/"), ["https://a.test/x?b=1&c=2", "https://h.test/d/up.html", "https://cdn.test/z"])
        pictures = ["https://h.test/d/p.png", "https://a.test/large.PNG", "https://b.test/q.jpg", "http://[broken"]
        self.assertEqual(page_links.addresses(self.PAGE, images=True, base="https://h.test/d/"), pictures)
        self.assertEqual(page_links.addresses(self.PAGE, images=True, base="https://h.test/d/", pattern=r"\.(?<kind>png)$"), pictures[:2])
        self.assertEqual(page_links.addresses(self.PAGE, images=True, pattern="see HTTPS://B.TEST/q.jpg (["), ["https://b.test/q.jpg"])
        with self.assertRaisesRegex(ValueError, "not complete"):
            page_links.addresses(self.PAGE, base="h.test")


class LanguageTests(unittest.TestCase):
    def test_likelihoods_equal_those_of_fasttext(self):
        for text, language, likelihood in (("Hello, how are you doing today?", "en", .960731), ("Où est la bibliothèque ?", "fr", .943776), ("Kde je nádraží?", "cs", .907741),
                                           ("정말 고마워요", "ko", .999942), ("شكرا جزيلا لك", "ar", .987305), ("ok", "en", .762390)):
            found = language_model.likelihoods(text)
            self.assertEqual(max(found, key=found.get), language)
            self.assertAlmostEqual(found[language], likelihood, 3)
        self.assertEqual((language_model.likelihoods("12345 !!"), language_model.likelihoods("")), ({}, {}))

    def test_subtitles_are_read_to_the_end(self):
        clock = "{0}\n00:00:0{0},000 --> 00:00:0{0},900\n"
        text = clock.format(1) + "Subtitles by Someone\n\n" + "".join(clock.format(at) + "Je suis très heureux de vous voir dans cette ville.\n\n" for at in range(2, 9))
        self.assertEqual(subtitle_language.identify(text)["language"], "fr")

    def test_transcripts(self):
        self.assertEqual(workshop_language.text_languages(["Nobody knows where they went.", "Niemand weiß, wohin sie gegangen sind.", "Никто не знает, куда они ушли.", "没有人知道他们去了哪里。",
                                                            "Wat doe je hier?", "Vad gör du här?", "Ah!", "123"]), ["eng", "deu", "rus", "zho", None, None, None, None])


@unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg is required")
class LoudnessTests(unittest.TestCase):
    def hear(self, *source, rate=44100):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "a.flac"
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", *source, "-ar", str(rate), "-ac", "2", path], check=True)
            result = subprocess.run(loudness.command("ffmpeg", str(path)), capture_output=True, check=True)
        return loudness.read(result.stdout, result.stderr)

    def test_values_equal_those_of_rsgain(self):
        songs = [self.hear("sine=440:d=20,volume=0.3"), self.hear("anoisesrc=d=25:c=pink:a=0.6:seed=3"), self.hear("sine=200:d=15,volume=0.05,tremolo=2:0.9")]
        for song, level, peak in zip(songs, (-32.21, -19.21, -52.00), (-31.53, -8.99, -47.08)):
            self.assertAlmostEqual(loudness.loudness(song), level, delta=.011)
            self.assertAlmostEqual(song.peak, peak, delta=.02)
        self.assertAlmostEqual(loudness.loudness(*songs), -21.59, delta=.011)
        self.assertAlmostEqual(loudness.gain(-18, songs[1]), 1.21, delta=.011)
        self.assertAlmostEqual(loudness.gain(-5, songs[1]), 8.99, delta=.011)  # Stops at the highest sample.
        self.assertAlmostEqual(loudness.gain(-30, songs[1]), -10.79, delta=.011)

    def test_silence(self):
        silent = self.hear("anullsrc=d=3")
        self.assertEqual((loudness.loudness(silent), loudness.gain(-18, silent)), (None, None))
        self.assertTrue(math.isinf(silent.peak))


class PdfTextTests(unittest.TestCase):
    def test_conditions(self):
        text = "Invoice No. 42\nTotal amount\ndue: 10 €\n"
        for wanted, found in (("invoice no", True), ("amount due", True), ("missing", False)):
            self.assertEqual(native_pdf.contains_text(text, wanted), found)
        for pattern, found in (("amount due", True), ("!amount due", False), ("!missing", True), ("Invoice*", True), ("*10 €", True), ("*total*", True), ("total*", False),
                               ("/no\\. \\d+/", True), ("/amount due/", True), ("/([/", False), ("=" + text, True), ("=Invoice", False)):
            self.assertEqual(native_pdf.matches_text(text, pattern), found, pattern)

    @unittest.skipUnless(shutil.which("pdftotext") and shutil.which("ffmpeg"), "Poppler is required")
    def test_reading(self):
        try:
            import pikepdf
        except ImportError:
            self.skipTest("pikepdf is required")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "a.pdf"
            with pikepdf.new() as document:
                for words in ("First page", "", "Third page"):
                    document.add_blank_page()
                    page = document.pages[-1]
                    page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F=pikepdf.Dictionary(Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1, BaseFont=pikepdf.Name.Helvetica)))
                    page.Contents = pikepdf.Stream(document, f"BT /F 12 Tf 72 700 Td ({words}) Tj ET".encode())
                document.save(path)
            self.assertEqual(re.sub(r"\s+", " ", native_pdf.read(path)).strip(), "First page Third page")
            path.write_bytes(b"not a pdf")
            with self.assertRaises(ValueError):
                native_pdf.read(path)


if __name__ == "__main__":
    unittest.main()
