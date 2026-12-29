"""Books keep their text, links, pictures and details when they are converted between EPUB and MOBI."""
import binascii
from pathlib import Path
import random
import struct
import tempfile
import unittest
import zipfile
import zlib

import ebook_epub
import ebook_markup as markup
import ebook_mobi as mobi
import ebook_mobi_write as writer
import native_book

GIF = binascii.unhexlify("47494638396101000100800000ff0000ffffff2c00000000010001000002024401003b")
STYLE = "p { margin-top: 0 } p + p { text-indent: 1.5em } .strong { font-weight: bold } div.right > p { text-align: right } .gone { display: none } h1 { page-break-before: always }"


def epub(path, pages, contents="", extra=""):
    with zipfile.ZipFile(path, "w") as target:
        target.writestr("mimetype", "application/epub+zip")
        target.writestr("META-INF/container.xml", '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="in/book.opf"/></rootfiles></container>')
        items = "".join(f'<item id="p{number}" href="text/{number}.xhtml" media-type="application/xhtml+xml"/>' for number in range(len(pages)))
        target.writestr("in/book.opf", f"""<package xmlns="http://www.idpf.org/2007/opf" version="2.0"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Größe &amp; Co</dc:title>
<dc:creator>Zoë</dc:creator><dc:creator>Ben</dc:creator><dc:language>de</dc:language><dc:publisher>House</dc:publisher><dc:identifier>urn:isbn:9783161484100</dc:identifier><meta name="cover" content="pic"/></metadata>
<manifest>{items}<item id="pic" href="art/a%20b.gif" media-type="image/gif"/><item id="css" href="s.css" media-type="text/css"/><item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/></manifest>
<spine toc="ncx">{"".join(f'<itemref idref="p{number}"/>' for number in range(len(pages)))}</spine></package>""")
        target.writestr("in/toc.ncx", f'<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/"><navMap>{contents}</navMap></ncx>')
        target.writestr("in/art/a b.gif", GIF)
        target.writestr("in/s.css", STYLE)
        for number, body in enumerate(pages):
            target.writestr(f"in/text/{number}.xhtml", f'<?xml version="1.0"?><html xmlns="{markup.XHTML}"><head><title>x</title><link rel="stylesheet" href="../s.css"/></head><body>{body}</body></html>')
        if extra:
            target.writestr("META-INF/encryption.xml", extra)
    return path


def point(title, address, inner=""):
    return f'<navPoint><navLabel><text>{title}</text></navLabel><content src="{address}"/>{inner}</navPoint>'


class Case(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def convert(self, source, target):
        out = self.root / f"{source.stem}.{target}"
        native_book.ebook(source, out, source.name, target)
        return out


class RoundTripTests(Case):
    def test_there_and_back(self):
        words = random.Random(3)
        long = " ".join(words.choice(("Straße", "naïve", "語彙", "word", "and", "🙂")) for _ in range(6000))
        source = epub(self.root / "book.epub", [
            '<h1 id="one">One</h1><p>A <span class="strong">bold</span> &amp; <i>slanted</i> start.</p><p>Next, see <a href="1.xhtml#goal">there</a> and <a href="https://example.org/?a=1&amp;b=2">out</a>.</p>'
            '<p class="gone">hidden</p><img src="../art/a%20b.gif" alt="dot"/>',
            f'<h1>Two</h1><p>{long}</p><div class="right"><p>Right</p></div><ul><li><p>Item</p></li></ul><p>Before <em id="goal">the goal</em>.</p><p><a href="0.xhtml">back</a></p>'],
            point("First", "text/0.xhtml", point("Inner", "text/1.xhtml#goal")) + point("Second", "text/1.xhtml"))
        made = self.convert(source, "mobi")
        self.assertEqual(made.read_bytes()[60:68], b"BOOKMOBI")
        raw = mobi.Part([made.read_bytes()[start:end] for start, end in self.records(made)]).text().decode()
        self.assertIn('A <b>bold</b> &amp; <i>slanted</i> start.', raw)
        self.assertIn('width="1.5em">Next', raw)
        self.assertIn('align="right"', raw)
        self.assertNotIn("hidden", raw)
        back = ebook_epub.read(self.convert(made, "epub"))
        self.assertEqual((back.title, back.authors, back.language, back.details["publisher"], back.details["identifier"]), ("Größe & Co", ["Zoë", "Ben"], "de", ["House"], ["9783161484100"]))
        self.assertEqual(back.files[back.cover], GIF)
        text = " ".join(" ".join(tree.find("body").text().split()) for _, tree in back.pages)
        self.assertIn(long, text)
        pages = dict(back.pages)

        def reached(words):
            for name, tree in back.pages:
                for node in tree.walk():
                    if node.tag == "a" and node.text() == words:
                        page, place = ebook_epub.join(name, node.attrs["href"])
                        goal = next(item for item in pages[page].walk() if item.attrs.get("id") == place)
                        parent = next((item for item in pages[page].walk() if goal in item.children), goal)
                        return (goal.text() + "".join(child if isinstance(child, str) else child.text() for child in parent.children[parent.children.index(goal) + 1:] if goal is not parent)).strip()
        self.assertTrue(reached("there").startswith("the goal"))
        self.assertTrue(reached("back").startswith("One"))
        self.assertTrue(reached("Second").startswith("Two"))
        self.assertTrue(reached("Inner").startswith("the goal"))
        self.assertIn("https://example.org/?a=1&b=2", [node.attrs.get("href") for _, tree in back.pages for node in tree.walk()])
        with zipfile.ZipFile(self.root / "book.epub") as target:
            self.assertEqual(target.infolist()[0].filename, "mimetype")

    @staticmethod
    def records(path):
        data = path.read_bytes()
        count, = struct.unpack_from(">H", data, 76)
        starts = [struct.unpack_from(">L", data, 78 + 8 * number)[0] for number in range(count)] + [len(data)]
        return list(zip(starts, starts[1:]))

    def test_same_format_and_pdf(self):
        source = epub(self.root / "book.epub", ["<p>x</p>"])
        native_book.ebook(source, self.root / "same", "book.EPUB", "epub")
        self.assertEqual((self.root / "same").read_bytes(), source.read_bytes())

    def test_what_is_refused(self):
        lock = '<encryption><EncryptedData xmlns="http://www.w3.org/2001/04/xmlenc#"><EncryptionMethod Algorithm="http://www.w3.org/2001/04/xmlenc#aes256-cbc"/></EncryptedData></encryption>'
        with self.assertRaisesRegex(ValueError, "protected"):
            self.convert(epub(self.root / "locked.epub", ["<p>x</p>"], extra=lock), "mobi")
        made = self.convert(epub(self.root / "book.epub", ["<p>" + "word " * 5000 + "</p>"]), "mobi")
        data = made.read_bytes()
        first = struct.unpack_from(">L", data, 78)[0]
        for name, wrong, message in (("drm", data[:first + 12] + b"\0\2" + data[first + 14:], "protected"), ("short", data[:len(data) // 3], "damaged"), ("other", b"x" * 500, "not a MOBI"), ("empty", b"", "not a MOBI")):
            with self.subTest(name), self.assertRaisesRegex(ValueError, message):
                (self.root / f"{name}.mobi").write_bytes(wrong)
                self.convert(self.root / f"{name}.mobi", "epub")
        (self.root / "text.epub").write_text("no")
        with self.assertRaisesRegex(ValueError, "EPUB"):
            self.convert(self.root / "text.epub", "mobi")


class PartTests(unittest.TestCase):
    def test_packing(self):
        chance = random.Random(8)
        for data in (b"", b"a", b"a" * 4096, bytes(range(256)) * 16, b" the quick brown fox " * 100, bytes(chance.randrange(256) for _ in range(4096)), "Zoë 語 ".encode() * 200):
            packed = writer.pack_palm(data)
            self.assertEqual(mobi.unpack_palm(packed), data)
        self.assertLess(len(writer.pack_palm(b"the same words again " * 190)), 1000)

    def test_letters_cut_by_a_record(self):
        text = ("x" + "語" * 3000).encode()
        records = writer.text_records(text)
        part = mobi.Part.__new__(mobi.Part)
        part.flags = 1
        self.assertEqual(b"".join(mobi.unpack_palm(part.without_extras(record)) for record in records), text)
        self.assertEqual(records[0][-1], -(4096 - 1) % 3)

    def test_dictionary_packing(self):
        """Phrases with codes of 8 bits, of which one is itself packed."""
        phrases = [(b"Hello", True), (b", ", True), (b"world", True), (bytes((255, 254, 253)), False)]
        quick = b"".join(struct.pack(">L", 255 << 8 | 0x80 | 8) for _ in range(256))
        first = b"HUFF" + struct.pack(">LLL", 24, 24, 24 + 1024) + bytes(8) + quick + struct.pack(">64L", *([0] * 64))
        body, starts = b"", []
        for phrase, plain in phrases:
            starts.append(8 + len(body))
            body += struct.pack(">H", len(phrase) | (0x8000 if plain else 0)) + phrase
        words = b"CDIC" + struct.pack(">LLL", 16, 4, 2) + struct.pack(">4H", *starts) + body
        self.assertEqual(mobi.Huffman([first, words]).unpack(bytes((252, 254, 252))), b"Hello, world, Hello, world")

    def test_fonts(self):
        font = b"OTTO" + bytes(range(256)) * 8
        key = b"\x11\x22\x33"
        body = bytearray(zlib.compress(font))
        for place in range(min(1040, len(body))):
            body[place] ^= key[place % 3]
        self.assertEqual(mobi.font(b"FONT" + struct.pack(">LLLLL", len(font), 3, 27, 3, 24) + key + body), (font, "otf"))

    def test_untidy_pages(self):
        for text, clean in (("<p>a<p>b<br>c", "<p>a</p><p>b<br/>c</p>"), ("<b><i>x</b>y</i>", "<b><i>x</i></b><i>y</i>"), ("<ul><li>a<li>b</ul>", "<ul><li>a</li><li>b</li></ul>"),
                            ("<p><i>a<p>b</i>", "<p><i>a</i></p><i><p>b</p></i>"), ('<a id="x"/>t', '<a id="x"></a>t'), ("&nbsp;&lt;\x01", "\xa0&lt;"),
                            ("<table><tr><td>a<td><table><tr><td>b</table></table>", "<table><tr><td>a</td><td><table><tr><td>b</td></tr></table></td></tr></table>"), ("<o:p x:y='1' 1='2'>a</o:p>", "a")):
            with self.subTest(text):
                self.assertEqual(markup.write(markup.parse(text)), clean)

    def test_styles(self):
        styles = markup.Styles()
        styles.add("/* x */ p, .a.b { margin: 1px 2em; color: red !important } @media amzn-kf8 { p { color: blue } } div p + p { color: green } #i { color: black } a:hover { color: white } @font-face { src: x }")
        tree = markup.parse('<div><p>1</p><p>2</p><p id="i" style="color: PINK">3</p></div>')
        div = tree.children[0]
        found = [styles.of(node, [div]).get("color") for node in div.children]
        self.assertEqual(found, ["red", "green", "pink"])
        self.assertEqual(styles.of(div.children[0], [])["margin-left"], "2em")
        self.assertEqual([markup.ems(value) for value in ("2em", "16px", "12pt", "0", "x", "5", None)], [2, 1, 1, 0, None, None, None])


class NewerTests(Case):
    def test_pages_from_pieces(self):
        """A small KF8 book: one page made of a skeleton and a piece, with a style sheet, a link and a picture."""
        skeleton = b'<html><head><link rel="stylesheet" href="kindle:flow:0001?mime=text/css"/></head><body><div></div></body></html>'
        piece = b'<p aid="0">Start <a href="kindle:pos:fid:0000:off:000000005C">down</a></p><h2 aid="1">Goal</h2><img src="kindle:embed:0001?mime=image/gif"/>'
        piece = piece.replace(b"000000005C", b"00000000" + b"%s" % self.base32(piece.index(b"<h2")))
        sheet = b"p { color: red }"
        text = skeleton + piece + sheet
        insert = skeleton.index(b"</div>")

        def index(entries, table):
            data, starts = b"", []
            for name, control, numbers in entries:
                starts.append(56 + len(data))
                data += bytes((len(name),)) + name + bytes((control,)) + b"".join(self.varint(number) for number in numbers)
            key = b"".join(bytes(row) for row in table)
            head = b"INDX" + struct.pack(">LLLLLLLLLLLLL", 56, 0, 0, 0, 0, 1, 65001, 0, len(entries), 0, 0, 0, 0)
            body = b"INDX" + struct.pack(">LLLLLL", 56, 0, 0, 0, 56 + len(data), len(entries)) + bytes(28) + data + b"IDXT" + b"".join(struct.pack(">H", start) for start in starts)
            return head.ljust(56, b"\0") + b"TAGX" + struct.pack(">LL", 12 + len(key), 1) + key, body

        end = (0, 0, 0, 1)
        skeletons = index([(b"SKEL0", 3, [1, 0, len(skeleton)])], [(1, 1, 1, 0), (6, 2, 2, 0), end])
        pieces = index([(b"%010d" % insert, 1, [0, len(piece)])], [(6, 2, 1, 0), end])
        table = b"FDST" + struct.pack(">LLLLLL", 12, 2, 0, len(text) - len(sheet), len(text) - len(sheet), len(text))
        head = bytearray(16 + 264)
        struct.pack_into(">HHLHHHH", head, 0, 1, 0, len(text), 1, 4096, 0, 0)
        head[16:20] = b"MOBI"
        for place, number in ((20, 264), (28, 65001), (36, 8), (84, len(head)), (88, 3), (92, 9), (108, 7), (192, 6), (240, 0), (244, mobi.NONE), (248, 4), (252, 2)):
            struct.pack_into(">L", head, place, number)
        records = [bytes(head) + b"New", text, *skeletons, *pieces, table, GIF]
        place = 78 + 8 * len(records)
        data = b"New".ljust(60, b"\0") + b"BOOKMOBI" + bytes(8) + struct.pack(">H", len(records))
        for record in records:
            data += struct.pack(">LL", place, 0)
            place += len(record)
        source = self.root / "new.mobi"
        source.write_bytes(data + b"".join(records))
        with zipfile.ZipFile(self.convert(source, "epub")) as made:
            page = made.read("OEBPS/part0001.xhtml").decode()
            self.assertEqual(made.read("OEBPS/flow0001.css"), sheet)
            self.assertEqual(made.read("OEBPS/file00001.gif"), GIF)
        self.assertIn('href="flow0001.css"', page)
        self.assertRegex(page, r'<div><p>Start <a href="part0001\.xhtml#(place\d+)">down</a></p><h2 id="\1">Goal</h2><img src="file00001\.gif"/></div>')

    @staticmethod
    def base32(number):
        return (mobi.BASE32[number >> 5] + mobi.BASE32[number & 31]).encode()

    @staticmethod
    def varint(number):
        out = [number & 127 | 128]
        while number := number >> 7:
            out.append(number & 127)
        return bytes(reversed(out))


if __name__ == "__main__":
    unittest.main()
