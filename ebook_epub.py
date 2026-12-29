"""Read and write EPUB books."""
from dataclasses import dataclass, field
import datetime
import posixpath
import re
import uuid
import zipfile
import xml.etree.ElementTree as ET
from urllib.parse import unquote, urlsplit
from xml.sax.saxutils import escape, quoteattr

import ebook_markup as markup

LARGEST = 2 * 1024**3
DC = "{http://purl.org/dc/elements/1.1/}"
FONT_LOCKS = ("http://www.idpf.org/2008/embedding", "http://ns.adobe.com/pdf/enc#RC")
TYPES = {"jpg": "image/jpeg", "png": "image/png", "gif": "image/gif", "bmp": "image/bmp", "svg": "image/svg+xml", "webp": "image/webp", "css": "text/css", "ttf": "font/ttf", "otf": "font/otf",
         "woff": "font/woff", "woff2": "font/woff2", "xhtml": "application/xhtml+xml", "mp3": "audio/mpeg", "mp4": "video/mp4"}


@dataclass
class Book:
    title: str = ""
    language: str = ""
    authors: list = field(default_factory=list)
    details: dict = field(default_factory=dict)  # publisher, description, date, rights, source, identifier, subject: lists of texts
    cover: str = ""  # The name of the picture in `files`.
    files: dict = field(default_factory=dict)  # Pictures, fonts and style sheets by name.
    pages: list = field(default_factory=list)  # Name and tree, or name and XHTML, in reading order.
    contents: list = field(default_factory=list)  # Depth, title and address.


DETAILS = ("publisher", "description", "date", "rights", "source", "identifier", "subject", "contributor")


def local(tag):
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


class Source:
    """The files of an EPUB."""

    def __init__(self, path):
        try:
            self.zip = zipfile.ZipFile(path)
        except (zipfile.BadZipFile, OSError) as error:
            raise ValueError("This is not a readable EPUB") from error
        if sum(item.file_size for item in self.zip.infolist()) > LARGEST:
            raise ValueError("The EPUB unpacks to more than 2 GiB")
        self.names = {name: name for name in self.zip.namelist()}
        self.lower = {name.lower(): name for name in self.names}

    def read(self, name):
        real = self.names.get(name) or self.lower.get(name.lower())
        if real is None:
            return None
        try:
            return self.zip.read(real)
        except (zipfile.BadZipFile, RuntimeError, NotImplementedError, OSError, EOFError) as error:
            raise ValueError(f"The EPUB is damaged: {name}") from error

    def xml(self, name):
        data = self.read(name)
        if data is None:
            return None
        try:
            return ET.fromstring(data)
        except ET.ParseError:
            try:
                # Names such as &nbsp; are not known in plain XML.
                text = re.sub(r"&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9A-Fa-f]+);)", "&amp;", markup.decode(data))
                return ET.fromstring(re.sub(r"^\s*<\?xml[^>]*\?>", "", text).strip())
            except ET.ParseError as error:
                raise ValueError(f"The EPUB is damaged: {name}") from error


def join(base, address):
    """The name inside the EPUB and the place in it that an address leads to, or None for one outside."""
    parts = urlsplit(address.strip())
    if parts.scheme or parts.netloc:
        return None
    name = posixpath.normpath(posixpath.join(posixpath.dirname(base), unquote(parts.path))) if parts.path else base
    return name.lstrip("/"), unquote(parts.fragment)


def read(path):
    """A Book whose pages are trees, with the names as in the EPUB."""
    source = Source(path)
    with source.zip:
        locks = source.xml("META-INF/encryption.xml")
        if locks is not None and any(node.get("Algorithm") not in FONT_LOCKS for item in locks if local(item.tag) == "EncryptedData" for node in item if local(node.tag) == "EncryptionMethod"):
            raise ValueError("This book is protected against copying and cannot be converted")
        container = source.xml("META-INF/container.xml")
        root = next((node.get("full-path") for node in container.iter() if local(node.tag) == "rootfile"), None) if container is not None else None
        root = root or next((name for name in source.names if name.lower().endswith(".opf")), None)
        package = source.xml(root) if root else None
        if package is None:
            raise ValueError("The EPUB has no list of its pages")
        book, items, meta = Book(), {}, {}
        for node in package.iter():
            name, text = local(node.tag), (node.text or "").strip()
            if node.tag == DC + name and text:
                if name == "title":
                    book.title = book.title or text
                elif name == "language":
                    book.language = book.language or text
                elif name == "creator":
                    book.authors.append(text)
                elif name in DETAILS:
                    book.details.setdefault(name, []).append(text)
            elif name == "meta" and node.get("name"):
                meta[node.get("name").lower()] = node.get("content") or ""
            elif name == "item" and node.get("href") and (place := join(root, node.get("href"))):
                items[node.get("id")] = place[0], (node.get("media-type") or "").lower(), (node.get("properties") or "").split()
        spine = next((node for node in package if local(node.tag) == "spine"), None)
        order = [items[node.get("idref")] for node in (spine if spine is not None else ()) if node.get("idref") in items]
        for name, kind, _ in dict.fromkeys((name, kind, "") for name, kind, _ in order):
            data = source.read(name)
            if data is not None:
                if kind == "image/svg+xml" or "html" in kind or name.lower().endswith((".html", ".htm", ".xhtml", ".xml")):
                    book.pages.append((name, markup.parse(markup.decode(data))))
                elif kind.startswith("image/"):
                    book.pages.append((name, markup.Node("", children=[markup.Node("img", {"src": posixpath.basename(name)})])))
        if not book.pages:
            raise ValueError("The EPUB has no pages")
        for name, kind, _ in items.values():
            if kind.startswith(("image/", "font/", "application/font", "application/x-font", "application/vnd.ms-opentype")) or kind == "text/css":
                if (data := source.read(name)) is not None:
                    book.files[name] = data
        cover = next((name for name, kind, properties in items.values() if "cover-image" in properties), None)
        cover = cover or (items.get(meta.get("cover")) or [None])[0] or next((name for key, (name, kind, _) in items.items() if kind.startswith("image/") and "cover" in (key or "").lower()), None)
        book.cover = cover if cover in book.files else ""
        navigation = next((name for name, _, properties in items.values() if "nav" in properties), None)
        if navigation and (data := source.read(navigation)):
            book.contents = from_navigation(markup.parse(markup.decode(data)), navigation)
        if not book.contents:
            ncx = items.get(spine.get("toc") if spine is not None else None) or next((item for item in items.values() if item[1] == "application/x-dtbncx+xml"), None)
            if ncx and (tree := source.xml(ncx[0])) is not None:
                book.contents = from_ncx(tree, ncx[0])
        return book


def from_navigation(tree, base):
    navs = [node for node in tree.walk() if node.tag == "nav"]
    nav = next((node for node in navs if "toc" in node.attrs.get("epub:type", "").split()), navs[0] if navs else None)
    found = []

    def visit(node, depth):
        for child in node.children:
            if isinstance(child, markup.Node):
                if child.tag == "a" and child.attrs.get("href") and (place := join(base, child.attrs["href"])):
                    found.append((max(depth - 1, 0), " ".join(child.text().split()), "#".join(filter(None, place))))
                else:
                    visit(child, depth + (child.tag in ("ol", "ul")))

    if nav:
        visit(nav, 0)
    return [entry for entry in found if entry[1]]


def from_ncx(tree, base):
    found = []

    def visit(node, depth):
        for child in node:
            if local(child.tag) == "navPoint":
                title = next((" ".join("".join(part.itertext()).split()) for part in child if local(part.tag) == "navLabel"), "")
                address = next((part.get("src") for part in child if local(part.tag) == "content"), None)
                if title and address and (place := join(base, address)):
                    found.append((depth, title, "#".join(filter(None, place))))
                visit(child, depth + 1)

    for node in tree.iter():
        if local(node.tag) == "navMap":
            visit(node, 0)
    return found


def nested(contents):
    """Depth, title and address as (title, address, inner ones)."""
    root = []
    levels = [root]
    for depth, title, address in contents:
        del levels[depth + 1:]
        entry = title, address, []
        levels[-1].append(entry)
        levels.append(entry[2])
    return root


def page(title, body, styles=(), language=""):
    links = "".join(f'<link rel="stylesheet" type="text/css" href={quoteattr(name)}/>' for name in styles)
    lang = f" xml:lang={quoteattr(language)} lang={quoteattr(language)}" if language else ""
    return f'<?xml version="1.0" encoding="utf-8"?>\n<!DOCTYPE html>\n<html xmlns="{markup.XHTML}"{lang}><head><title>{escape(title or "-")}</title>{links}</head>{body}</html>'


def write(book, path):
    """Write a Book whose pages are finished XHTML. All files stand in one folder."""
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    title, language = markup.NOT_IN_XML.sub("", book.title) or "Untitled", book.language or "und"
    own = next(iter(book.details.get("identifier", ())), "") or f"urn:uuid:{uuid.uuid4()}"
    contents = nested(book.contents or [(0, title, book.pages[0][0])])

    def text(value):
        return escape(markup.NOT_IN_XML.sub("", value))

    def entries(level):
        return "<ol>" + "".join(f"<li><a href={quoteattr(address)}>{text(name)}</a>{entries(inner) if inner else ''}</li>" for name, address, inner in level) + "</ol>"

    count = 0

    def points(level):
        nonlocal count
        made = []
        for name, address, inner in level:
            count += 1
            made.append(f'<navPoint id="n{count}" playOrder="{count}"><navLabel><text>{text(name)}</text></navLabel><content src={quoteattr(address)}/>{points(inner)}</navPoint>')
        return "".join(made)

    meta = [f'<dc:identifier id="book">{text(own)}</dc:identifier>', f"<dc:title>{text(title)}</dc:title>", f"<dc:language>{text(language)}</dc:language>", f'<meta property="dcterms:modified">{now}</meta>']
    meta += [f"<dc:creator>{text(name)}</dc:creator>" for name in book.authors]
    meta += [f"<dc:{name}>{text(value)}</dc:{name}>" for name in DETAILS if name != "identifier" for value in book.details.get(name, ())]
    items = ['<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>', '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>']
    for number, name in enumerate(book.files):
        kind = TYPES.get(name.rsplit(".", 1)[-1], "application/octet-stream")
        items.append(f'<item id="f{number}" href={quoteattr(name)} media-type="{kind}"{" properties=" + chr(34) + "cover-image" + chr(34) if name == book.cover else ""}/>')
    if book.cover:
        number = list(book.files).index(book.cover)
        meta.append(f'<meta name="cover" content="f{number}"/>')
    for number, (name, content) in enumerate(book.pages):
        items.append(f'<item id="p{number}" href={quoteattr(name)} media-type="application/xhtml+xml"{" properties=" + chr(34) + "svg" + chr(34) if "<svg" in content else ""}/>')
    spine = "".join(f'<itemref idref="p{number}"/>' for number in range(len(book.pages)))
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as target:
        target.writestr("mimetype", "application/epub+zip", zipfile.ZIP_STORED)
        target.writestr("META-INF/container.xml", '<?xml version="1.0"?>\n<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
                        '<rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
        target.writestr("OEBPS/content.opf", '<?xml version="1.0" encoding="utf-8"?>\n<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="book">'
                        f'<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">{"".join(meta)}</metadata><manifest>{"".join(items)}</manifest><spine toc="ncx">{spine}</spine></package>')
        target.writestr("OEBPS/nav.xhtml", page(title, f'<body><nav xmlns:epub="{markup.PREFIXES["epub"]}" epub:type="toc">{entries(contents)}</nav></body>', language=language))
        target.writestr("OEBPS/toc.ncx", '<?xml version="1.0" encoding="utf-8"?>\n<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">'
                        f'<head><meta name="dtb:uid" content={quoteattr(own)}/></head><docTitle><text>{text(title)}</text></docTitle><navMap>{points(contents)}</navMap></ncx>')
        for name, content in book.pages:
            target.writestr("OEBPS/" + name, content)
        for name, data in book.files.items():
            target.writestr("OEBPS/" + name, data)
