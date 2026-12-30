"""Stream a Draftboard multipart request into an already-open job input."""
from email.errors import HeaderParseError
from email.header import decode_header, make_header
from io import BytesIO

import form_data


def filename_text(name):
    # The shipped desktop puts a MIME encoded word in the plain multipart filename field.
    if name.startswith("=?") and name.endswith("?="):
        try:
            return str(make_header(decode_header(name)))
        except (HeaderParseError, LookupError, UnicodeError):
            pass
    return name


def read(handler, output):
    media, options = form_data.options(handler.headers.get("Content-Type", ""))
    boundary = options.get(b"boundary", b"")
    length = int(handler.headers.get("Content-Length", "0"))
    if media != b"multipart/form-data" or not 0 < len(boundary) <= 200 or length <= 0:
        raise ValueError("No form provided.")
    filename = None
    fields = {}
    sink = None
    selected = None
    field_buffer = BytesIO()

    def part_begin(headers):
        nonlocal filename, sink, selected
        sink = selected = None
        form, params = form_data.options(dict(headers).get(b"content-disposition", b""))
        if form != b"form-data":
            return
        field = params.get(b"name", b"").lower()
        if b"filename" in params and field != b"thumbnail" and filename is None:
            name = filename_text(params[b"filename"].decode("utf-8", "replace"))
            filename = name.replace(chr(92), "/").rsplit("/", 1)[-1]
            if not filename or filename in (".", "..") or len(filename) > 255 or any(ord(c) < 32 for c in filename):
                raise ValueError("Invalid input name.")
            sink = output
        elif b"filename" not in params and field in (b"formula", b"output") and field not in fields:
            field_buffer.seek(0)
            field_buffer.truncate()
            selected = field
            sink = field_buffer

    def part_data(data):
        limit = 8192 if selected == b"output" else 1024 * 1024
        if sink is field_buffer and field_buffer.tell() + len(data) > limit:
            raise ValueError("Multipart field is too large.")
        if sink is not None:
            sink.write(data)

    def part_end():
        if selected:
            fields[selected] = field_buffer.getvalue().decode("utf-8")

    reader = form_data.Reader(boundary, part_begin, part_data, part_end)
    try:
        while length:
            chunk = handler.rfile.read(min(length, 1024 * 1024))
            if not chunk:
                raise ValueError("Incomplete upload.")
            reader.feed(chunk)
            length -= len(chunk)
    except form_data.FormError:
        raise ValueError("Invalid multipart upload.") from None
    if not reader.finished:
        raise ValueError("Incomplete upload.")
    if filename is None:
        raise ValueError("No file provided.")
    if not fields.get(b"formula"):
        raise ValueError("No formula provided.")
    return filename, fields[b"formula"], fields.get(b"output")
