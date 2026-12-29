"""Reads multipart/form-data as it arrives, without keeping whole files in memory."""
import re
from urllib.parse import unquote_to_bytes

HEADERS_LIMIT = 16 * 1024
PARAMETER = re.compile(rb""";\s*([^\s=;"]+)\s*=\s*(?:"((?:\\["\\]|[^"])*)"|([^;"]*))\s*(?=;|$)""")


class FormError(ValueError):
    pass


def options(header):
    """The first word of a header and the named values after it, all as bytes. Names are in lower case."""
    if isinstance(header, str):
        header = header.encode("latin-1", "replace")
    word, _, rest = header.partition(b";")
    found, rest = {}, b";" + rest if rest.strip() else b""
    while rest.strip():
        match = PARAMETER.match(rest.lstrip())
        if match is None:
            break
        name, quoted, plain = match.groups()
        found[name.lower()] = re.sub(rb'\\(["\\])', rb"\1", quoted) if quoted is not None else plain.strip()
        rest = rest.lstrip()[match.end():]
    for name in [name for name in found if name.endswith(b"*")]:  # filename*=UTF-8''...
        charset, _, value = found.pop(name).partition(b"'")
        if charset.lower() in (b"utf-8", b"us-ascii") and b"'" in value:
            found[name[:-1]] = unquote_to_bytes(value.partition(b"'")[2])
    name = found.get(b"filename", b"")
    if name[1:3] == b":\\" or name[:2] == b"\\\\":  # Some programs send the whole path on their Windows computer.
        found[b"filename"] = name.rpartition(b"\\")[2]
    return word.strip().lower(), found


class Reader:
    """Calls ``part`` with the headers of each part as (name, value) pairs, ``data`` with pieces of its content, and ``end`` after it.

    ``finished`` is true once the closing boundary has arrived.
    """

    def __init__(self, boundary, part, data, end):
        self.line, self.part, self.data, self.end = b"\r\n--" + boundary, part, data, end
        # As if a line had ended just before the first boundary, which starts the form.
        self.waiting, self.step, self.finished = bytearray(b"\r\n"), self.opening, False

    def feed(self, raw):
        if self.finished:
            return  # What follows the closing boundary means nothing.
        self.waiting += raw
        while not self.finished and self.step():
            pass

    def after(self, at):
        """What follows a boundary that ends at a place: another part, the end, content that only looks like one, or None for not known yet."""
        if self.waiting[at:at + 2] == b"--":
            self.finished = True
            return self.finished
        rest = self.waiting[at:at + 1024]
        padding = len(rest) - len(rest.lstrip(b" \t"))
        if rest[padding:padding + 2] == b"\r\n":
            del self.waiting[:at + padding]  # The end of the line stays, so that a part without headers is found too.
            self.step = self.headers
            return True
        return None if len(rest) < 1024 and rest[padding:] in (b"", b"\r") or rest == b"-" else False

    def opening(self):
        while self.waiting.startswith(b"\r\n\r\n"):
            del self.waiting[:2]
        if not (self.waiting.startswith(self.line) or self.line.startswith(self.waiting) or self.waiting == b"\r\n\r"):
            raise FormError("The form does not start with its boundary")
        if len(self.waiting) < len(self.line):
            return False
        if (found := self.after(len(self.line))) is False:
            raise FormError("The form does not start with its boundary")
        return found

    def headers(self):
        stop = self.waiting.find(b"\r\n\r\n")
        if stop > HEADERS_LIMIT or stop < 0 and len(self.waiting) > HEADERS_LIMIT:
            raise FormError("The headers of a form field are too long")
        if stop < 0:
            return False
        found = []
        for line in bytes(self.waiting[2:stop]).split(b"\r\n") if stop else ():
            name, colon, value = line.partition(b":")
            if not colon or not re.fullmatch(rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name):
                raise FormError("A form field has an invalid header")
            found.append((name.lower(), value.strip()))
        del self.waiting[:stop + 4]
        self.part(found)
        self.step = self.content
        return True

    def content(self):
        ready = self.waiting.find(self.line)
        while ready >= 0 and (found := self.look(ready)) is False:
            ready = self.waiting.find(self.line, ready + 1)
        if ready >= 0 and found:
            return True
        if ready < 0:  # The end can hold the start of a boundary.
            ready = self.waiting.find(b"\r", max(0, len(self.waiting) - len(self.line) + 1))
            ready = len(self.waiting) if ready < 0 else ready
        if ready:
            self.data(bytes(self.waiting[:ready]))
            del self.waiting[:ready]
        return False

    def look(self, at):
        content = bytes(self.waiting[:at])
        found = self.after(at + len(self.line))
        if found:
            if content:
                self.data(content)
            self.end()
        return found
