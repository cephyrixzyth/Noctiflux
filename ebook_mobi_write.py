"""Write MOBI books of the kind that every Kindle reads (KF7).

Such a book is one long page of simple HTML. Styles become the few tags that it knows, and links become places in the text.
"""
import io
import posixpath
import re
import struct
import time
import zlib

import ebook_markup as markup
from ebook_epub import join
from ebook_mobi import LANGUAGES, NONE, picture_type

RECORD = 4096
SKIPPED = frozenset("head script style title meta link audio video object iframe math template".split())
HEADINGS = frozenset(("h1", "h2", "h3", "h4", "h5", "h6"))
CONTAINERS = markup.BLOCKS | {"body", "html", "", "caption"}
TAGS = {"b": ("bold", True), "strong": ("bold", True), "th": ("bold", True), "dt": ("bold", True), "i": ("italic", True), "em": ("italic", True), "cite": ("italic", True), "var": ("italic", True), "dfn": ("italic", True),
        "address": ("italic", True), "u": ("line", "u"), "ins": ("line", "u"), "s": ("line", "s"), "strike": ("line", "s"), "del": ("line", "s"), "sup": ("rise", "sup"), "sub": ("rise", "sub"),
        "code": ("fixed", True), "tt": ("fixed", True), "kbd": ("fixed", True), "samp": ("fixed", True), "pre": ("fixed", True)}
SCALES = {"small": .8, "big": 1.2, "smaller": .8, "larger": 1.2, "xx-small": .6, "x-small": .7, "medium": 1, "large": 1.2, "x-large": 1.5, "xx-large": 2}
# How large a font has to be for each of the seven sizes.
STEPS = ((2.3, 7), (1.75, 6), (1.35, 5), (1.12, 4), (.9, 3), (.7, 2), (0, 1))


def pack_palm(data):
    """Pack one text record: repeated pieces become a distance and a length."""
    out, seen, place, end = bytearray(), {}, 0, len(data)
    while place < end:
        if place + 3 <= end:
            key = data[place:place + 3]
            best = longest = 0
            for start in reversed(seen.get(key, ())):
                if place - start > 2047:
                    break
                size = 3
                while size < 10 and place + size < end and data[start + size] == data[place + size]:
                    size += 1
                if size > longest:
                    best, longest = start, size
                    if size == 10:
                        break
            seen.setdefault(key, []).append(place)
            if longest:
                out += struct.pack(">H", 0x8000 | place - best << 3 | longest - 3)
                for step in range(place + 1, min(place + longest, end - 2)):
                    seen.setdefault(data[step:step + 3], []).append(step)
                place += longest
                continue
        byte = data[place]
        if byte == 0x20 and place + 1 < end and 0x40 <= data[place + 1] < 0x80:
            out.append(data[place + 1] ^ 0x80)
            place += 2
        elif byte == 0 or 9 <= byte < 0x80:
            out.append(byte)
            place += 1
        else:
            size = 1
            while size < 8 and place + size < end and (data[place + size] >= 0x80 or 1 <= data[place + size] <= 8):
                size += 1
            out.append(size)
            out += data[place:place + size]
            place += size
    return bytes(out)


class Writer:
    def __init__(self, book, log=None):
        self.book, self.log = book, log or (lambda message: None)
        self.out, self.links, self.targets = bytearray(), [], {}
        self.pictures, self.numbers = [], {}
        self.want = {"bold": False, "italic": False, "line": "", "rise": "", "size": 1.0, "fixed": False}
        self.formats, self.space, self.sheets = [], True, {}

    # Text

    def put(self, text):
        self.out += text.encode("utf-8", "replace")

    def end_formats(self):
        while self.formats:
            self.put(f"</{self.formats.pop()[1:].split()[0].rstrip('>')}>")

    def write_text(self, text, state):
        if state["preserve"]:
            text = text.replace("\t", "    ").replace("\r\n", "\n")
        else:
            text = re.sub(r"[ \t\r\n\f]+", " ", text)
            if self.space:
                text = text.lstrip(" ")
        if not text:
            return
        size = next(number for least, number in STEPS if state["size"] >= least)
        wanted = [tag for tag, on in (("<b>", state["bold"] and not state["heading"]), ("<i>", state["italic"]), (f"<{state['line']}>", state["line"]), (f"<{state['rise']}>", state["rise"]),
                                      (f'<font size="{size}">', size != 3 and not state["heading"] and not state["rise"]), ("<tt>", state["fixed"] and not state["preserve"])) if on]
        if wanted != self.formats and (text.strip() or "\xa0" in text):
            self.end_formats()
            for tag in wanted:
                self.put(tag)
            self.formats = wanted
        self.space = text.endswith((" ", "\n"))
        self.put(markup.escape(markup.NOT_IN_XML.sub("", text)))

    # Elements

    def styles(self, name, tree):
        """The style rules that apply to a page."""
        texts = []

        def load(base):
            def inner(address):
                place = join(base, address)
                return markup.decode(self.book.files[place[0]]) if place and place[0] in self.book.files else None
            return inner

        for node in tree.walk():
            if node.tag == "link" and "stylesheet" in node.attrs.get("rel", "").lower() and "alternate" not in node.attrs.get("rel", "").lower():
                place = join(name, node.attrs.get("href", ""))
                if place and place[0] in self.book.files:
                    texts.append((place[0], markup.decode(self.book.files[place[0]])))
            elif node.tag == "style":
                texts.append((name, node.text()))
        key = tuple(texts)
        if key not in self.sheets:
            styles = markup.Styles()
            for base, text in texts:
                styles.add(text, load(base))
            self.sheets[key] = styles
        return self.sheets[key]

    def state_of(self, node, rules, above):
        state = dict(above)
        state["heading"] = above["heading"] or node.tag in HEADINGS
        if node.tag in TAGS:
            key, value = TAGS[node.tag]
            state[key] = value
        if node.tag == "pre":
            state["preserve"] = True
        if node.tag == "center":
            state["align"] = "center"
        if node.tag in ("small", "big"):
            state["size"] *= SCALES[node.tag]
        weight, slant, line, rise = (rules.get(name) for name in ("font-weight", "font-style", "text-decoration", "vertical-align"))
        if weight:
            state["bold"] = weight in ("bold", "bolder") or weight.isdigit() and int(weight) >= 600 if weight != "inherit" else state["bold"]
        if slant and slant != "inherit":
            state["italic"] = slant in ("italic", "oblique")
        if line and line != "inherit":
            state["line"] = "u" if "underline" in line else "s" if "line-through" in line else ""
        if rise in ("super", "sub"):
            state["rise"] = "sup" if rise == "super" else "sub"
        elif rise in ("baseline", "top", "middle"):
            state["rise"] = ""
        if "monospace" in rules.get("font-family", "") and node.tag not in CONTAINERS:
            state["fixed"] = True
        if (space := rules.get("white-space")) and space != "inherit":
            state["preserve"] = space.startswith("pre") and space != "pre-line"
        size = rules.get("font-size")
        if size:
            scale = SCALES.get(size)
            if scale and size not in ("smaller", "larger"):
                state["size"] = scale
            elif (scale := scale or markup.ems(size, above["size"], 1)) is not None and scale > 0:
                state["size"] = min(max(above["size"] * scale, .3), 5)
        if (align := rules.get("text-align")) in ("left", "right", "center", "justify", "start", "end"):
            state["align"] = {"start": "left", "end": "right"}.get(align, align)
        elif node.attrs.get("align", "").lower() in ("left", "right", "center", "justify") and node.tag != "img":
            state["align"] = node.attrs["align"].lower()
        if (indent := markup.ems(rules.get("text-indent"), state["size"])) is not None:
            state["indent"] = indent
        return state

    def target(self, name, node):
        for key in ("id", "name") if node.tag == "a" else ("id",):
            if node.attrs.get(key):
                self.targets.setdefault((name, node.attrs[key]), len(self.out))

    def add_page(self, name, tree):
        body = tree.find("body") or tree
        styles = self.styles(name, tree)
        html = tree.find("html")
        state = {"bold": False, "italic": False, "line": "", "rise": "", "size": 1.0, "fixed": False, "preserve": False, "heading": False, "align": "", "indent": 0.0}
        above = []
        if html is not None:
            state = self.state_of(html, styles.of(html, []), state)
            above.append(html)
        self.targets[name, ""] = len(self.out)
        self.visit(body, name, styles, above, state, None)
        self.end_formats()

    def visit(self, node, name, styles, above, state, parent):
        if node.tag in SKIPPED:
            if node.tag in ("audio", "video", "math"):
                self.log(f"MOBI cannot hold {node.tag}, so it was left out")
            return
        rules = styles.of(node, above)
        self.target(name, node)
        if rules.get("display") == "none" or node.attrs.get("hidden"):
            for inner in node.walk():
                self.target(name, inner)
            return
        state = self.state_of(node, rules, state)
        if rules.get("page-break-before") in ("always", "left", "right", "page") and node.tag in CONTAINERS and parent is not None and not self.fresh():
            self.end_formats()
            self.put("<mbp:pagebreak/>")
            self.target(name, node)
        if node.tag in ("img", "image", "svg"):
            self.picture(node, name, rules)
        elif node.tag == "br":
            self.end_formats()
            self.put("<br/>")
            self.space = True
        elif node.tag == "hr":
            self.end_formats()
            self.put("<hr/>")
            self.space = True
        elif node.tag == "a" and node.attrs.get("href"):
            self.link(node, name, styles, above, state)
        elif node.tag in CONTAINERS or rules.get("display") in ("block", "list-item"):
            self.block(node, name, styles, above, state, rules, parent)
        else:
            self.inner(node, name, styles, above, state)
        if rules.get("page-break-after") in ("always", "left", "right", "page") and node.tag in CONTAINERS and parent is not None:
            self.end_formats()
            self.put("<mbp:pagebreak/>")

    def fresh(self):
        """Whether a new page has just begun."""
        return bool(re.search(rb"<mbp:pagebreak/>(?:<(?:div|p)[^>]*>)*$", self.out[-400:]))

    def inner(self, node, name, styles, above, state):
        above = [*above, node]
        for child in node.children:
            if isinstance(child, str):
                self.write_text(child, state)
            else:
                self.visit(child, name, styles, above, state, node)

    def link(self, node, name, styles, above, state):
        place = join(name, node.attrs["href"])
        self.end_formats()
        if place:
            self.put("<a filepos=")
            self.links.append((len(self.out), place))
            self.put("0000000000>")
        elif re.match(r"(?:https?|mailto):", node.attrs["href"], re.I):
            self.put(f"<a href={markup.quoteattr(markup.NOT_IN_XML.sub('', node.attrs['href']))}>")
        else:
            return self.inner(node, name, styles, above, state)
        self.inner(node, name, styles, above, state)
        self.end_formats()
        self.put("</a>")

    def block(self, node, name, styles, above, state, rules, parent):
        tag = node.tag
        holds_blocks = any(isinstance(child, markup.Node) and (child.tag in markup.BLOCKS or styles.of(child, [*above, node]).get("display") in ("block", "list-item")) for child in node.children)
        if tag in ("ul", "ol", "li", "table", "tr", "td", "th", "blockquote", "pre", *HEADINGS):
            made = tag
        elif tag in ("tbody", "thead", "tfoot", "body", "html", "", "dl"):
            made = ""
        elif tag == "dd":
            made = "blockquote"
        else:
            made = "div" if holds_blocks else "p"
        if made == "p" and parent is not None and parent.tag == "li" and next((child for child in parent.children if not isinstance(child, str) or child.strip()), None) is node:
            made = ""  # The first paragraph stands beside the bullet.
        attrs = []
        if made in ("p", "div", *HEADINGS, "blockquote", "td", "th"):
            if state["align"]:
                attrs.append(f' align="{state["align"]}"')
        if made in ("p", *HEADINGS):
            before = markup.ems(rules.get("margin-top"), state["size"])
            if before is None and made == "p" and tag == "p":
                before = 1.0
            if before is not None or made == "p":
                attrs.append(f' height="{min(max(before or 0, 0), 10):.3g}em"')
            attrs.append(f' width="{min(max(state["indent"], -5), 5):.3g}em"' if made == "p" else "")
        if made in ("td", "th"):
            attrs += [f' {key}="{node.attrs[key]}"' for key in ("colspan", "rowspan") if node.attrs.get(key, "").isdigit()]
        if made == "ol" and node.attrs.get("start", "").isdigit():
            attrs.append(f' start="{node.attrs["start"]}"')
        if made == "table" and (node.attrs.get("border") not in (None, "0") or "solid" in rules.get("border", "")):
            attrs.append(' border="1"')
        left = markup.ems(rules.get("margin-left"), state["size"]) or 0
        set_in = tag in ("p", "div", "section", "aside", "figure") and left >= 1 and made
        self.end_formats()
        if set_in:
            self.put("<blockquote>")
        if made:
            self.put(f"<{made}{''.join(attrs)}>")
        self.space = True
        self.inner(node, name, styles, above, state)
        self.end_formats()
        if made:
            self.put(f"</{made}>")
        if set_in:
            self.put("</blockquote>")
        self.space = True

    # Pictures

    def picture(self, node, name, rules):
        if node.tag == "svg":
            inner = [child for child in node.walk() if child.tag == "image"]
            if not inner:
                self.log("A drawing was left out, because MOBI cannot hold it")
            for child in inner:
                self.picture(child, name, rules)
            return
        address = node.attrs.get("src") or node.attrs.get("xlink:href") or node.attrs.get("href") or ""
        place = join(name, address)
        number = self.number(place[0]) if place else None
        self.end_formats()
        if number:
            sizes = "".join(f' {key}="{node.attrs[key]}"' for key in ("width", "height") if node.tag == "img" and node.attrs.get(key, "").isdigit())
            alt = f" alt={markup.quoteattr(markup.NOT_IN_XML.sub('', node.attrs['alt']))}" if node.attrs.get("alt") else ""
            self.put(f'<img recindex="{number:05}"{sizes}{alt}/>')
            self.space = False
        elif node.attrs.get("alt"):
            self.put(markup.escape(markup.NOT_IN_XML.sub("", node.attrs["alt"])))

    def number(self, name):
        """The number of a picture in the book, counted from one."""
        if name not in self.numbers:
            data = self.book.files.get(name)
            ready = data and old_picture(data)
            if data and not ready:
                self.log(f"The picture {posixpath.basename(name)} was left out, because MOBI cannot hold its format")
            if ready:
                self.pictures.append(ready)
            self.numbers[name] = len(self.pictures) if ready else None
        return self.numbers[name]

    # The whole book

    def html(self):
        cover = self.number(self.book.cover) if self.book.cover else None
        self.put("<html><head><guide>")
        entries = [(depth, title, join("", address)) for depth, title, address in self.book.contents]
        if entries:
            self.put('<reference type="toc" title="Contents" filepos=')
            self.links.append((len(self.out), ("", "contents")))
            self.put("0000000000/>")
        self.put("</guide></head><body>")
        for number, (name, tree) in enumerate(self.book.pages):
            if number:
                self.put("<mbp:pagebreak/>")
            self.add_page(name, tree)
        if entries:
            self.put("<mbp:pagebreak/>")
            self.targets["", "contents"] = len(self.out)
            self.put("<h2>Contents</h2>")
            for depth, title, place in entries:
                self.put(f'<p height="0.3em" width="{min(depth, 5) * 1.5:.3g}em"><a filepos=')
                self.links.append((len(self.out), place))
                self.put(f"0000000000>{markup.escape(markup.NOT_IN_XML.sub('', title))}</a></p>")
        self.put("</body></html>")
        lost = 0
        for spot, place in self.links:
            goal = self.targets.get(place, self.targets.get((place[0], "")))
            lost += goal is None
            self.out[spot:spot + 10] = b"%010d" % (goal or 0)
        if lost:
            self.log(f"{lost} links lead to nothing in the book")
        return bytes(self.out), cover


def old_picture(data):
    """The picture in a format that every Kindle shows, or None."""
    kind = picture_type(data)
    if kind in ("jpg", "gif", "bmp"):
        return data
    try:
        from PIL import Image, ImageOps

        with Image.open(io.BytesIO(data)) as picture:
            picture = ImageOps.exif_transpose(picture).convert("RGBA")
            page = Image.new("RGB", picture.size, "white")
            page.paste(picture, mask=picture.getchannel("A"))
            out = io.BytesIO()
            if page.getcolors(256):
                page.quantize(256).save(out, "GIF")
            else:
                page.save(out, "JPEG", quality=90)
            return out.getvalue()
    except ImportError:
        return data if kind == "png" else None
    except Exception:
        return None


def text_records(text):
    records = []
    for start in range(0, len(text), RECORD):
        # A letter that is cut in two is repeated in full, followed by how many bytes that took.
        end = extra = min(start + RECORD, len(text))
        while extra < len(text) and text[extra] & 0xC0 == 0x80:
            extra += 1
        records.append(pack_palm(text[start:end]) + text[end:extra] + bytes((extra - end,)))
    return records


def write(book, path, log=None):
    """Write a Book whose pages are trees."""
    writer = Writer(book, log)
    text, cover = writer.html()
    texts = text_records(text)
    if len(texts) > 65000 or len(texts) + len(writer.pictures) > 65000:
        raise ValueError("The book is too long for MOBI")
    title = (markup.NOT_IN_XML.sub("", book.title) or "Untitled").encode()
    own = zlib.crc32(title + text[:RECORD])
    records = [b"", *texts]
    first_other = len(records)
    if len(records) % 4:
        records.append(bytes(4 - sum(map(len, texts)) % 4))
        first_other = len(records)
    first_picture = len(records) if writer.pictures else NONE
    records += writer.pictures
    last = len(records) - 1
    flis, fcis = len(records), len(records) + 1
    records.append(b"FLIS" + struct.pack(">LHHLLHHLLL", 8, 65, 0, 0, NONE, 1, 3, 3, 1, NONE))
    records.append(b"FCIS" + struct.pack(">LLLLLLLLHHL", 20, 16, 1, 0, len(text), 0, 32, 8, 1, 1, 0))
    records.append(b"\xe9\x8e\r\n")

    details = []

    def add(kind, value):
        value = struct.pack(">L", value) if isinstance(value, int) else markup.NOT_IN_XML.sub("", value).encode()
        details.append(struct.pack(">LL", kind, len(value) + 8) + value)

    for name in book.authors:
        add(100, name)
    for kind, name in ((101, "publisher"), (103, "description"), (105, "subject"), (106, "date"), (108, "contributor"), (109, "rights"), (112, "source")):
        for value in book.details.get(name, ()):
            if name == "date" and value.startswith("0"):
                continue  # Some programs write the year 101 for an unknown one.
            add(kind, re.sub(r"<[^>]+>", "", value))
    for value in book.details.get("identifier", ()):
        if re.fullmatch(r"(?:97[89])?\d{9}[\dX]", bare := re.sub(r"(?i)^(?:urn:)?isbn:|[- ]", "", value)):
            add(104, bare)
    add(501, "EBOK")
    add(503, title.decode())
    if book.language:
        add(524, book.language)
    if cover:
        add(201, cover - 1)
        add(202, cover - 1)
        add(203, 0)
    body = b"".join(details)
    padding = -len(body) % 4
    extra = b"EXTH" + struct.pack(">LL", 12 + len(body), len(details)) + body + bytes(padding)
    language = next((number for number, code in LANGUAGES.items() if code == book.language.lower()[:2]), 0)
    head = struct.pack(">HHLHHHH", 2, 0, len(text), len(texts), RECORD, 0, 0)
    head += b"MOBI" + struct.pack(">LLLLL", 232, 2, 65001, own, 6) + struct.pack(">L", NONE) * 10
    head += struct.pack(">LLLLLLL", first_other, 16 + 232 + len(extra), len(title), language, 0, 0, 6) + struct.pack(">L", first_picture)
    head += bytes(16) + struct.pack(">L", 0x50) + bytes(32) + struct.pack(">LLLLL", NONE, NONE, NONE, 0, 0) + bytes(8)
    head += struct.pack(">HHLLLLL", 1, last, 1, fcis, 1, flis, 1) + bytes(8) + struct.pack(">LLLLLL", NONE, 0, NONE, NONE, 1, NONE)
    if len(head) != 248:
        raise AssertionError(len(head))
    records[0] = head + extra + title + bytes(2 + -(len(title) + 2) % 4)

    name = re.sub(rb"[^A-Za-z0-9]+", b"_", title.decode().encode("ascii", "ignore")).strip(b"_")[:31] or b"book"
    now, count = int(time.time()) + 2082844800 & NONE, len(records)
    place = 78 + 8 * count + 2
    with open(path, "wb") as file:
        file.write(name.ljust(32, b"\0") + struct.pack(">HHLLLLLL", 0, 0, now, now, 0, 0, 0, 0) + b"BOOKMOBI" + struct.pack(">LLH", 2 * count - 1, 0, count))
        for number, record in enumerate(records):
            file.write(struct.pack(">LL", place, 2 * number))
            place += len(record)
        file.write(b"\0\0")
        for record in records:
            file.write(record)
