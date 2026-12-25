"""Stream a Draftboard multipart request into an already-open job input."""
from email.errors import HeaderParseError
from email.header import decode_header, make_header
from io import BytesIO


def filename_text(name):
    # The shipped desktop puts a MIME encoded word in the plain multipart filename field.
    if name.startswith("=?") and name.endswith("?="):
        try:
            return str(make_header(decode_header(name)))
        except (HeaderParseError, LookupError, UnicodeError):
            pass
    return name


def read(handler, output):
    from python_multipart import MultipartParser
    from python_multipart.exceptions import MultipartParseError
    from python_multipart.multipart import parse_options_header

    media, options = parse_options_header(handler.headers.get("Content-Type", ""))
    boundary = options.get(b"boundary", b"")
    length = int(handler.headers.get("Content-Length", "0"))
    if media != b"multipart/form-data" or not 0 < len(boundary) <= 200 or length <= 0:
        raise ValueError("No form provided.")
    header = bytearray()
    value = bytearray()
    disposition = b""
    filename = None
    fields = {}
    sink = None
    selected = None
    finished = False
    field_buffer = BytesIO()

    def part_begin():
        nonlocal disposition, sink, selected
        disposition = b""
        sink = None
        selected = None

    def header_field(data, start, end):
        header.extend(data[start:end])

    def header_value(data, start, end):
        value.extend(data[start:end])

    def header_end():
        nonlocal disposition
        if header.lower() == b"content-disposition":
            disposition = bytes(value)
        header.clear()
        value.clear()

    def headers_finished():
        nonlocal filename, sink, selected
        form, params = parse_options_header(disposition)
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

    def part_data(data, start, end):
        limit = 8192 if selected == b"output" else 1024 * 1024
        if sink is field_buffer and field_buffer.tell() + end - start > limit:
            raise ValueError("Multipart field is too large.")
        if sink is not None:
            sink.write(memoryview(data)[start:end])

    def part_end():
        if selected:
            fields[selected] = field_buffer.getvalue().decode("utf-8")

    def finish():
        nonlocal finished
        finished = True

    parser = MultipartParser(boundary, {
        "on_part_begin": part_begin, "on_header_field": header_field,
        "on_header_value": header_value, "on_header_end": header_end,
        "on_headers_finished": headers_finished, "on_part_data": part_data,
        "on_part_end": part_end, "on_end": finish,
    })
    try:
        while length:
            chunk = handler.rfile.read(min(length, 1024 * 1024))
            if not chunk:
                raise ValueError("Incomplete upload.")
            parser.write(chunk)
            length -= len(chunk)
        parser.finalize()
    except MultipartParseError:
        raise ValueError("Invalid multipart upload.") from None
    if not finished:
        raise ValueError("Incomplete upload.")
    if filename is None:
        raise ValueError("No file provided.")
    if not fields.get(b"formula"):
        raise ValueError("No formula provided.")
    return filename, fields[b"formula"], fields.get(b"output")
