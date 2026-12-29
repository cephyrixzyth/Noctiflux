"""Read MOBI books: the older kind (KF7), the newer kind (KF8) and files that hold both.

The layout is described at https://wiki.mobileread.com/wiki/MOBI. A MOBI is a list of numbered records. The first says how
the others are used, then come the text in compressed pieces, indexes, and pictures and fonts.
"""
import bisect
import re
import struct
import zlib

import ebook_markup as markup
from ebook_epub import Book, page

NONE = 0xFFFFFFFF
LARGEST = 512 * 1024**2
BASE32 = "0123456789ABCDEFGHIJKLMNOPQRSTUV"
LANGUAGES = {1: "ar", 2: "bg", 3: "ca", 4: "zh", 5: "cs", 6: "da", 7: "de", 8: "el", 9: "en", 10: "es", 11: "fi", 12: "fr", 13: "he", 14: "hu", 15: "is", 16: "it", 17: "ja", 18: "ko", 19: "nl", 20: "no",
             21: "pl", 22: "pt", 24: "ro", 25: "ru", 26: "hr", 27: "sk", 28: "sq", 29: "sv", 30: "th", 31: "tr", 32: "ur", 33: "id", 34: "uk", 35: "be", 36: "sl", 37: "et", 38: "lv", 39: "lt", 41: "fa",
             42: "vi", 43: "hy", 44: "az", 45: "eu", 47: "mk", 54: "af", 55: "ka", 56: "fo", 57: "hi", 62: "ms", 63: "kk", 65: "sw", 67: "uz", 68: "tt", 69: "bn", 70: "pa", 71: "gu", 73: "ta", 74: "te",
             75: "kn", 76: "ml", 78: "mr", 97: "ne"}
DETAILS = {101: "publisher", 103: "description", 104: "identifier", 105: "subject", 106: "date", 108: "contributor", 109: "rights", 112: "source"}
SIZES = {"1": ".6em", "2": ".8em", "3": "1em", "4": "1.2em", "5": "1.5em", "6": "2em", "7": "2.6em"}
KEPT = frozenset("id href src alt title colspan rowspan style class lang dir start type value xml:lang".split())


def damaged(what):
    return ValueError(f"This MOBI is damaged: {what}")


def picture_type(data):
    for start, name in ((b"\xff\xd8\xff", "jpg"), (b"\x89PNG", "png"), (b"GIF8", "gif"), (b"BM", "bmp"), (b"RIFF", "webp")):
        if data.startswith(start) and (name != "webp" or data[8:12] == b"WEBP"):
            return name
    return "svg" if b"<svg" in data[:500] else None


# Compression

def unpack_palm(data):
    out = bytearray()
    place, end = 0, len(data)
    while place < end:
        code = data[place]
        place += 1
        if 1 <= code <= 8:
            out += data[place:place + code]
            place += code
        elif code < 0x80:
            out.append(code)
        elif code >= 0xC0:
            out += bytes((0x20, code ^ 0x80))
        else:
            if place >= end:
                break
            pair = code << 8 | data[place]
            place += 1
            back, count = pair >> 3 & 0x7FF, (pair & 7) + 3
            if not 0 < back <= len(out):
                raise damaged("its text cannot be unpacked")
            if back >= count:
                out += out[-back:len(out) - back + count]
            else:
                for _ in range(count):
                    out.append(out[-back])
    return bytes(out)


class Huffman:
    """Text packed with a dictionary of phrases (HUFF and CDIC records)."""

    def __init__(self, records):
        first = records[0]
        if first[:4] != b"HUFF" or len(records) < 2:
            raise damaged("its dictionary is missing")
        quick, slow = struct.unpack_from(">LL", first, 8)
        self.quick = []
        for value in struct.unpack_from(">256L", first, quick):
            length = value & 31
            if not length:
                raise damaged("its dictionary cannot be read")
            self.quick.append((length, value & 0x80, ((value >> 8) + 1 << 32 - length) - 1))
        limits = struct.unpack_from(">64L", first, slow)
        self.least = [0] + [limits[2 * index] << 31 - index for index in range(32)]
        self.most = [0] + [(limits[2 * index + 1] + 1 << 31 - index) - 1 for index in range(32)]
        self.phrases = []
        for record in records[1:]:
            if record[:4] != b"CDIC":
                raise damaged("its dictionary cannot be read")
            total, bits = struct.unpack_from(">LL", record, 8)
            for start in struct.unpack_from(f">{min(1 << bits, total - len(self.phrases))}H", record, 16):
                length, = struct.unpack_from(">H", record, 16 + start)
                self.phrases.append((record[18 + start:18 + start + (length & 0x7FFF)], bool(length & 0x8000)))

    def unpack(self, data, depth=0):
        if depth > 32:
            raise damaged("its dictionary runs in circles")
        out, left, place = bytearray(), len(data) * 8, 0
        data += bytes(5)
        while left > 0:
            code = int.from_bytes(data[place >> 3:(place >> 3) + 5], "big") >> 8 - (place & 7) & NONE
            length, final, most = self.quick[code >> 24]
            if not final:
                while length < 32 and code < self.least[length]:
                    length += 1
                most = self.most[length]
            place += length
            left -= length
            if left < 0:
                break
            index = most - code >> 32 - length
            if not 0 <= index < len(self.phrases):
                raise damaged("its text cannot be unpacked")
            phrase, plain = self.phrases[index]
            if not plain:
                phrase = self.unpack(phrase, depth + 1)
                self.phrases[index] = phrase, True
            out += phrase
        return bytes(out)


# Indexes

def forward(data, place):
    """A number whose last byte has the high bit set, and the place after it."""
    value = 0
    for count in range(4):
        if place + count >= len(data):
            break
        value = value << 7 | data[place + count] & 127
        if data[place + count] & 128:
            return value, place + count + 1
    return value, min(place + 4, len(data))


def read_index(records, number):
    """The entries of an index as (name, {tag: [numbers]}), and a function that gives its texts."""
    if number == NONE or number >= len(records) or records[number][:4] != b"INDX":
        return [], lambda place: b""
    head = records[number]
    start, count = struct.unpack_from(">L", head, 4)[0], struct.unpack_from(">L", head, 24)[0]
    texts = struct.unpack_from(">L", head, 52)[0]
    if head[start:start + 4] != b"TAGX":
        raise damaged("an index has no key")
    end, control = struct.unpack_from(">LL", head, start + 4)
    table = [tuple(head[place:place + 4]) for place in range(start + 12, start + end, 4)]
    entries = []
    for record in records[number + 1:number + 1 + count]:
        if record[:4] != b"INDX":
            raise damaged("an index is incomplete")
        places, amount = struct.unpack_from(">LL", record, 20)
        starts = [*struct.unpack_from(f">{amount}H", record, places + 4), places]
        for begin, stop in zip(starts, starts[1:]):
            length = record[begin]
            entries.append((record[begin + 1:begin + 1 + length], read_tags(table, control, record[begin + 1 + length:stop])))
    held = records[number + 1 + count:number + 1 + count + texts]

    def text(place):
        if place >> 16 >= len(held):
            return b""
        size, start = forward(held[place >> 16], place & 0xFFFF)
        return held[place >> 16][start:start + size]

    return entries, text


def read_tags(table, control, data):
    found, byte, place = [], 0, control
    for tag, width, mask, end in table:
        if end:
            byte += 1
            continue
        value = (data[byte] if byte < len(data) else 0) & mask
        if not value:
            continue
        if value == mask and mask.bit_count() > 1:
            size, place = forward(data, place)
            found.append((tag, None, size, width))
        else:
            found.append((tag, value >> (mask & -mask).bit_length() - 1, None, width))
    tags = {}
    for tag, count, size, width in found:
        values = tags.setdefault(tag, [])
        if count is None:
            stop = min(place + size, len(data))
            while place < stop:
                value, place = forward(data, place)
                values.append(value)
        else:
            for _ in range(count * width):
                value, place = forward(data, place)
                values.append(value)
    return tags


class Part:
    """One of the books in a file, with its records numbered from its own first one."""

    def __init__(self, records):
        self.records, head = records, records[0]
        if len(head) < 16:
            raise damaged("its start is too short")
        self.packing, _, self.length, self.count, _, lock = struct.unpack_from(">HHLHHH", head)
        if lock:
            raise ValueError("This book is protected against copying and cannot be converted")
        self.mobi = head[16:20] == b"MOBI"
        size = self.number(20) if self.mobi else 0
        self.size = size
        self.encoding = "utf-8" if self.mobi and self.number(28) == 65001 else "cp1252"
        self.version = self.number(36) if self.mobi else 1
        self.pictures = self.number(108) if self.mobi and size >= 96 else NONE
        self.flags = self.number(240) & 0xFFFF if size >= 228 and self.version >= 5 else 0
        self.details = {}
        if self.mobi and size >= 116 and self.number(128) & 0x40:
            self.read_details(16 + size)
        title = b""
        if self.mobi and size >= 76:
            start, length = struct.unpack_from(">LL", head, 84)
            title = head[start:start + length]
        self.title = next(iter(self.texts(503)), "") or title.decode(self.encoding, "replace").strip("\0 ")

    def number(self, place):
        return struct.unpack_from(">L", self.records[0], place)[0] if place + 4 <= len(self.records[0]) else NONE

    def place(self, offset):
        """A record number from the first record, if that is long enough to hold it."""
        return self.number(offset) if self.size + 16 >= offset + 4 else NONE

    def read_details(self, place):
        head = self.records[0]
        if head[place:place + 4] != b"EXTH":
            return
        count, place = struct.unpack_from(">L", head, place + 8)[0], place + 12
        for _ in range(count):
            if place + 8 > len(head):
                break
            kind, size = struct.unpack_from(">LL", head, place)
            if size < 8:
                break
            self.details.setdefault(kind, []).append(head[place + 8:place + size])
            place += size

    def texts(self, kind):
        return [value.decode(self.encoding, "replace").strip("\0 ") for value in self.details.get(kind, ())]

    def detail(self, kind):
        value = next(iter(self.details.get(kind, ())), b"")
        return int.from_bytes(value, "big") if 0 < len(value) <= 4 else NONE

    def without_extras(self, data):
        """A text record without the bytes that some readers use for page turns."""
        flags = self.flags >> 1
        while flags:
            if flags & 1:
                size = 0
                for byte in data[-4:]:
                    size = byte & 127 if byte & 128 else size << 7 | byte & 127
                data = data[:len(data) - size]
            flags >>= 1
        if self.flags & 1 and data:
            data = data[:len(data) - (data[-1] & 3) - 1]
        return data

    def text(self):
        if self.packing == 17480:
            start, count = self.number(112), self.number(116)
            unpack = Huffman(self.records[start:start + count]).unpack if start < len(self.records) else None
        else:
            unpack = {1: bytes, 2: unpack_palm}.get(self.packing)
        if unpack is None:
            raise damaged("its text is packed in an unknown way")
        out = bytearray()
        for record in self.records[1:self.count + 1]:
            out += unpack(self.without_extras(record))
            if len(out) > LARGEST:
                raise ValueError("The text of this MOBI is too large")
        return bytes(out[:self.length]) if self.version < 8 else bytes(out)


def read(path):
    """A Book whose pages are finished XHTML."""
    with open(path, "rb") as file:
        data = file.read()
    try:
        return convert(data)
    except (struct.error, IndexError, zlib.error) as error:
        raise damaged("a part of it is missing") from error


def convert(data):
    if data[60:68] not in (b"BOOKMOBI", b"TEXtREAd") or len(data) < 80:
        raise ValueError("This is not a MOBI book")
    count, = struct.unpack_from(">H", data, 76)
    starts = [struct.unpack_from(">L", data, 78 + 8 * index)[0] for index in range(count)] + [len(data)]
    if any(end < start for start, end in zip(starts, starts[1:])):
        raise damaged("its end is missing")
    records = [data[start:end] for start, end in zip(starts, starts[1:])]
    if not records:
        raise damaged("it is empty")
    part, border = Part(records), len(records)
    held = part.pictures
    if part.version < 8 and (second := part.detail(121)) != NONE and 0 < second < len(records) and records[second][16:20] == b"MOBI":
        border = second - 1 if records[second - 1][:8] == b"BOUNDARY" else second
        newer = Part(records[second:])
        if newer.version == 8:
            newer.title = newer.title or part.title
            stored = records[held:border] if held < border else []
            if newer.pictures < len(newer.records):
                stored += newer.records[newer.pictures:]
            part = newer
        else:
            stored = records[held:border] if held < border else []
    else:
        stored = records[held:] if held < len(records) else []
    book = Book(part.title or data[:32].split(b"\0")[0].decode("cp1252", "replace").replace("_", " "), "", [name for value in part.texts(100) for name in value.split(" & ")])
    region = part.number(92) if part.mobi else 0
    book.language = next(iter(part.texts(524)), "") or LANGUAGES.get(region & 0x3FF if region != NONE else 0, "")
    for kind, name in DETAILS.items():
        if values := part.texts(kind):
            book.details.setdefault(name, []).extend(values)
    files = Files(book, stored)
    cover = files.name(part.detail(201)) if part.detail(201) != NONE else None
    book.cover = cover or ""
    (Newer if part.version == 8 else Older)(part, book, files).build()
    if book.cover and not any(f'"{book.cover}"' in text for _, text in book.pages[:3]):
        book.pages.insert(0, ("cover.xhtml", page(book.title, f'<body><div style="text-align:center"><img src="{book.cover}" alt="" style="max-width:100%"/></div></body>', language=book.language)))
    used = "".join(text for _, text in book.pages) + "".join(data.decode("utf-8", "replace") for name, data in book.files.items() if name.endswith(".css"))
    book.files = {name: data for name, data in book.files.items() if name in used or name == book.cover}
    return book


class Files:
    """The pictures and fonts of a MOBI, which it numbers from zero."""

    def __init__(self, book, records):
        self.book, self.records, self.names = book, records, {}

    def name(self, number):
        if number not in self.names:
            self.names[number] = None
            data = self.records[number] if 0 <= number < len(self.records) else b""
            if data[:4] == b"FONT":
                data, kind = font(data)
            else:
                kind = picture_type(data)
            if kind:
                self.names[number] = f"file{number + 1:05}.{kind}"
                self.book.files[self.names[number]] = data
        return self.names[number]


def font(data):
    _, flags, start, key_size, key_start = struct.unpack_from(">LLLLL", data, 4)
    body, key = bytearray(data[start:]), data[key_start:key_start + key_size]
    if flags & 2 and key:
        for place in range(min(1040, len(body))):
            body[place] ^= key[place % len(key)]
    try:
        body = zlib.decompress(body) if flags & 1 else bytes(body)
    except zlib.error:
        return b"", None
    kind = "otf" if body[:4] == b"OTTO" else "ttf" if body[:4] in (b"\0\1\0\0", b"true", b"ttcf") else "woff" if body[:4] == b"wOFF" else None
    return body, kind


def mark(data, places):
    """Give the elements at these places names. Answers the text and the name for each place."""
    names, changes = {}, []
    for place in sorted(set(places)):
        if place >= len(data):
            continue
        start = data.rfind(b"<", 0, place + 1)
        if start < 0 or data.find(b">", start) < place:  # Not inside a tag.
            start = place
            while start < len(data) and data[start:start + 1].isspace():
                start += 1
            if data[start:start + 1] != b"<":
                names[place] = f"place{place}"
                changes.append((place, place, b'<a id="place%d"></a>' % place))
                continue
        found = re.compile(rb"<([A-Za-z][A-Za-z0-9]*)((?:\s[^<>]*)?)>").search(data, start)
        while found and found[1].lower() in (b"mbp", b"br", b"html", b"head", b"guide", b"reference"):
            found = re.compile(rb"<([A-Za-z][A-Za-z0-9]*)((?:\s[^<>]*)?)>").search(data, found.end())
        if not found:
            continue
        own = re.search(rb"\sid\s*=\s*[\"']?([^\"'\s>]+)", found[2])
        if own:
            names[place] = own[1].decode("utf-8", "replace")
            continue
        spot = found.end(1)
        same = next((change for change in changes if change[0] == spot), None)
        if same:
            names[place] = same[2].decode().split('"')[1]
        else:
            names[place] = f"place{place}"
            changes.append((spot, spot, b' id="place%d"' % place))
    parts, last = [], 0
    for start, end, new in sorted(changes):
        parts += (data[last:start], new)
        last = end
    return b"".join((*parts, data[last:])), names


def contents(part):
    """The table of contents as (depth, title, {tag: numbers})."""
    entries, text = read_index(part.records, part.place(244))
    return [(min((tags.get(4) or [0])[0], 5), " ".join(text(tags[3][0]).decode(part.encoding, "replace").split()), tags) for _, tags in entries if tags.get(3)]


class Older:
    """KF7: one long page of old HTML, where links are places in the text."""

    def __init__(self, part, book, files):
        self.part, self.book, self.files = part, book, files

    def build(self):
        data = self.part.text()
        if self.part.records[0][16:20] != b"MOBI" and b"<" not in data[:2000]:
            data = b"".join(b"<p>%s</p>" % line.replace(b"&", b"&amp;").replace(b"<", b"&lt;") for line in data.split(b"\n"))
        links = [int(number) for number in re.findall(rb"\sfilepos\s*=\s*[\"']?(\d+)", data)]
        entries = [(depth, title, tags[1][0]) for depth, title, tags in contents(self.part) if tags.get(1)]
        data, names = mark(data, [*links, *(place for *_, place in entries)])
        tree = markup.parse(data.decode(self.part.encoding, "replace"))
        body = tree.find("body") or tree
        pieces = [piece for piece in divide(self.clean(body, names)) if piece.text().strip() or any(node.tag in ("img", "hr", "table") for node in piece.walk())] or [markup.Node("body")]
        homes = {}
        for number, piece in enumerate(pieces):
            for node in piece.walk():
                if node.attrs.get("id"):
                    homes.setdefault(node.attrs["id"], f"part{number + 1:04}.xhtml")
        for number, piece in enumerate(pieces):
            for node in piece.walk():
                if (address := node.attrs.get("href", "")).startswith("#"):
                    if address[1:] in homes:
                        node.attrs["href"] = homes[address[1:]] + address
                    else:
                        del node.attrs["href"]
            self.book.pages.append((f"part{number + 1:04}.xhtml", page(self.book.title, markup.write(piece), language=self.book.language)))
        self.book.contents = [(depth, title, f"{homes[names[place]]}#{names[place]}") for depth, title, place in entries if title and names.get(place) in homes] or self.headings(pieces, homes)

    def headings(self, pieces, homes):
        """Without a table of contents, the headings stand in for one."""
        found = []
        for number, piece in enumerate(pieces):
            for node in piece.walk():
                if node.tag in ("h1", "h2", "h3") and (title := " ".join(node.text().split())):
                    node.attrs.setdefault("id", f"heading{number}-{len(found)}")
                    found.append((int(node.tag[1]) - 1, title[:200], f"part{number + 1:04}.xhtml#{node.attrs['id']}"))
        # The pages were written before the new names were given.
        self.book.pages = [(name, page(self.book.title, markup.write(piece), language=self.book.language)) for (name, _), piece in zip(self.book.pages, pieces)]
        least = min((depth for depth, *_ in found), default=0)
        return [(depth - least, title, address) for depth, title, address in found]

    def clean(self, node, names):
        """The same tree in tags and styles that books use today."""
        styles, attrs, tag = [], dict(node.attrs), node.tag
        if tag == "img":
            number = next((attrs[key] for key in ("recindex", "hirecindex", "lowrecindex") if attrs.get(key, "").isdigit()), None)
            name = self.files.name(int(number) - 1) if number else None
            if not name:
                return markup.Node("span")
            attrs["src"] = name
            attrs.setdefault("alt", "")
        if tag == "a" and attrs.get("filepos", "").isdigit():
            attrs["href"] = "#" + names.get(int(attrs["filepos"]), "")
        if tag == "a" and "name" in attrs:
            attrs.setdefault("id", attrs["name"])
        if tag in ("p", "div", "blockquote", "h1", "h2", "h3", "h4", "h5", "h6", "td", "th", "tr", "table"):
            if attrs.get("align", "").lower() in ("left", "right", "center", "justify"):
                styles.append("text-align:" + attrs["align"].lower())
            if tag not in ("td", "th", "tr", "table"):
                if (space := length(attrs.get("height"))) is not None:
                    styles.append("margin-top:" + space)
                    if tag == "p":
                        styles.append("margin-bottom:0")
                if (space := length(attrs.get("width"))) is not None:
                    styles.append("text-indent:" + space)
        if tag == "img":
            for key in ("width", "height"):
                if attrs.get(key, "").isdigit():
                    styles.append(f"{key}:{attrs[key]}px")
        if tag == "font":
            tag = "span"
            size = attrs.get("size", "")
            size = str(min(7, max(1, 3 + int(size)))) if re.fullmatch(r"[+-]\d", size) else size
            if size in SIZES:
                styles.append("font-size:" + SIZES[size])
            if re.fullmatch(r"#?\w+", attrs.get("color", "")):
                styles.append("color:" + attrs["color"])
        elif tag == "center":
            tag = "div"
            styles.append("text-align:center")
        elif tag in ("big", "strike", "tt", "u"):
            styles.append({"big": "font-size:1.2em", "strike": "text-decoration:line-through", "tt": "font-family:monospace", "u": "text-decoration:underline"}[tag])
            tag = "span"
        if styles:
            attrs["style"] = ";".join([*styles, *filter(None, [attrs.get("style")])])
        kept = {key: value for key, value in attrs.items() if key in KEPT}
        children = []
        for child in node.children:
            if isinstance(child, str):
                children.append(child)
            elif child.tag not in ("guide", "reference", "head", "script", "style", "title", "meta", "link"):
                child = self.clean(child, names)
                # Elements of dictionaries and other special ones only hold others.
                children.extend(child.children if ":" in child.tag and child.tag != "mbp:pagebreak" else [child])
        return markup.Node(tag, kept, children)


def length(value):
    match = re.fullmatch(r"\s*(-?\d*\.?\d+)\s*(em|pt|px|%)?\s*", value or "")
    return match and match[1] + (match[2] or "px")


def divide(node):
    """Split a tree at its page breaks. The elements around a break continue after it."""
    parts = [markup.Node(node.tag, dict(node.attrs))]
    for child in node.children:
        if isinstance(child, markup.Node) and child.tag == "mbp:pagebreak":
            parts.append(markup.Node(node.tag, {key: value for key, value in node.attrs.items() if key != "id"}))
            continue
        pieces = divide(child) if isinstance(child, markup.Node) else [child]
        parts[-1].children.append(pieces[0])
        for piece in pieces[1:]:
            parts.append(markup.Node(node.tag, {key: value for key, value in node.attrs.items() if key != "id"}, [piece]))
    return parts


class Newer:
    """KF8: the pages of an EPUB, taken apart into skeletons and fragments."""

    def __init__(self, part, book, files):
        self.part, self.book, self.files = part, book, files

    def build(self):
        records, text = self.part.records, self.part.text()
        table = self.part.place(192)
        flows = [text]
        if table < len(records) and records[table][:4] == b"FDST":
            start, count = struct.unpack_from(">LL", records[table], 4)
            spans = [struct.unpack_from(">LL", records[table], start + 8 * index) for index in range(count)]
            flows = [text[begin:end] for begin, end in spans] or flows
        body = flows[0]
        fragments = [(int(name), tags) for name, tags in read_index(records, self.part.place(248))[0]]
        skeletons = [(tags[1][0], tags[6][0], tags[6][1]) for _, tags in read_index(records, self.part.place(252))[0]]
        # Put each page together, and remember where its fragments begin.
        pages, begins, starts, index = [], [], [], 0
        for count, start, size in skeletons or [(0, 0, len(body))]:
            made, place = body[start:start + size], start + size
            for insert, tags in fragments[index:index + count]:
                piece = body[place:place + tags[6][1]]
                made = made[:insert - start] + piece + made[insert - start:]
                place += tags[6][1]
                begins.append(insert)
            index += count
            pages.append(made)
            starts.append(start)
        self.kinds = {}
        for match in re.finditer(rb"kindle:flow:([0-9A-V]{4})\?mime=([a-z]+/[a-z+.-]+)", text):
            self.kinds.setdefault(int(match[1], 32), match[2].decode())

        def home(fragment, offset):
            if fragment >= len(begins):
                return None
            place = begins[fragment] + offset
            number = max(bisect.bisect_right(starts, place) - 1, 0)
            return number, place - starts[number]

        links = {(int(own, 32), int(offset, 32)) for own, offset in re.findall(rb"kindle:pos:fid:([0-9A-V]{4}):off:([0-9A-V]{10})", body)}
        entries = [(depth, title, tuple(tags[6][:2])) for depth, title, tags in contents(self.part) if title and len(tags.get(6, ())) >= 2]
        wanted = {}
        for link in [*links, *(place for *_, place in entries)]:
            if spot := home(*link):
                wanted.setdefault(spot[0], {})[link] = spot[1]
        addresses = {}
        for number, places in wanted.items():
            pages[number], names = mark(pages[number], places.values())
            for link, place in places.items():
                addresses[link] = f"part{number + 1:04}.xhtml" + (f"#{names[place]}" if names.get(place) else "")
        self.addresses, self.flows = addresses, flows
        for number in range(1, len(flows)):
            self.flow(number)
        for number, data in enumerate(pages):
            tree = markup.parse(data.decode(self.part.encoding, "replace"))
            for node in tree.walk():
                node.attrs = {key: self.address(value) if "kindle:" in value else value for key, value in node.attrs.items() if key not in ("aid", "data-AmznRemoved", "data-AmznRemoved-M8", "data-amznremoved", "data-amznremoved-m8")}
                if node.tag == "style":
                    node.children = [self.address(node.text())]
                node.children = [child for child in node.children if isinstance(child, str) or child.tag != "script" and (child.tag != "link" or child.attrs.get("href"))]
            head, body_node = tree.find("head"), tree.find("body") or tree
            html = tree.find("html")
            lang = html.attrs.get("xml:lang") or html.attrs.get("lang") if html else ""
            inner = "".join(markup.write(child) for child in head.children if isinstance(child, markup.Node) and child.tag in ("link", "style")) if head else ""
            text = page(self.book.title, markup.write(body_node) if body_node.tag == "body" else f"<body>{markup.write(body_node)}</body>", language=lang or self.book.language)
            self.book.pages.append((f"part{number + 1:04}.xhtml", text.replace("</head>", inner + "</head>", 1)))
        self.book.contents = [(depth, title, addresses[place]) for depth, title, place in entries if place in addresses]

    def flow(self, number):
        """The name of a style sheet or drawing."""
        if not 0 < number < len(self.flows):
            return ""
        kind = {"text/css": "css", "image/svg+xml": "svg"}.get(self.kinds.get(number)) or ("svg" if b"<svg" in self.flows[number][:1000] else "css")
        name = f"flow{number:04}.{kind}"
        if name not in self.book.files:
            self.book.files[name] = b""  # Two that name each other end here.
            text = self.address(self.flows[number].decode(self.part.encoding, "replace"))
            self.book.files[name] = text.encode()
        return name

    def address(self, text):
        text = re.sub(r"kindle:pos:fid:([0-9A-V]{4}):off:([0-9A-V]{10})", lambda match: self.addresses.get((int(match[1], 32), int(match[2], 32)), ""), text)
        text = re.sub(r"kindle:flow:([0-9A-V]{4})(?:\?mime=[\w/+.-]+)?", lambda match: self.flow(int(match[1], 32)), text)
        return re.sub(r"kindle:embed:([0-9A-V]{4})(?:\?mime=[\w/+.-]+)?", lambda match: self.files.name(int(match[1], 32) - 1) or "", text)
