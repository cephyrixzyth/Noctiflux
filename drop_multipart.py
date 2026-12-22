"""Streaming parser for FileDrop's signed-in upload form."""
import base64
import re

import drop_fields

try:
    from python_multipart import MultipartParser
    from python_multipart.exceptions import MultipartParseError
    from python_multipart.multipart import parse_options_header
except ImportError:
    MultipartParser = None

AVAILABLE = MultipartParser is not None
MAX_LENGTH = (1 << 63) - 1
RAW_FILE_LIMIT = 2**31
MAX_METADATA = 8 * 1024 * 1024
PROOF_FIELD = "__RequestVerificationToken"
BOUNDARY = re.compile(rb"[0-9A-Za-z'()+_,./:=? -]{1,70}\Z")


class Rejected(ValueError):
    def __init__(self, message, status=400, severity=None):
        super().__init__(message)
        self.status = status
        self.severity = severity


def size_error(limit):
    return Rejected(f"File size exceeds the maximum allowed size of {limit // 1000000} MB.",
                    severity="warning")


def form_value(value):
    prefix, sep, content = value.partition(":")
    if sep and prefix == "int":
        return drop_fields.integer(content.strip())
    if sep and prefix == "bool":
        return drop_fields.flag(content.strip())
    return value


def read_form(source, length, content_type, target, file_limit):
    kind, options = parse_options_header(content_type)
    boundary = options.get(b"boundary", b"")
    if kind.lower() != b"multipart/form-data" or not BOUNDARY.fullmatch(boundary) or boundary.endswith(b" "):
        raise Rejected("Invalid multipart upload.")
    if file_limit is None:
        # A form without its own limit still gets the ceiling of the plain upload route.
        file_limit = RAW_FILE_LIMIT
    body_limit = min(MAX_LENGTH, file_limit + MAX_METADATA)
    if not 0 < length <= body_limit:
        if file_limit is not None and length > body_limit:
            raise size_error(file_limit)
        raise Rejected("Invalid multipart upload length.")

    filename, size, parts, metadata, ended = None, 0, 0, 0, False
    fields = {}
    values = {}
    header_name, header_value, content = bytearray(), bytearray(), bytearray()
    headers = {}
    mode, key = "", ""
    mime = ""

    def part_begin():
        nonlocal parts
        parts += 1
        if parts > 256:
            raise Rejected("Too many FileDrop form fields.")
        headers.clear()
        content.clear()

    def field(data, start, end):
        header_name.extend(data[start:end])

    def value(data, start, end):
        header_value.extend(data[start:end])

    def header_end():
        name = bytes(header_name).lower()
        if name in headers:
            raise Rejected("Duplicate multipart header.")
        headers[name] = bytes(header_value)
        header_name.clear()
        header_value.clear()

    def headers_finished():
        nonlocal mode, key, mime, filename
        disposition, attrs = parse_options_header(headers.get(b"content-disposition", b""))
        name = attrs.get(b"name")
        if disposition.lower() != b"form-data" or not name or len(name) > 512:
            raise Rejected("Invalid multipart field.")
        key = name.decode("utf-8")
        mode = ""
        file_name = attrs.get(b"filename")
        if key.startswith("image:field_") and file_name:
            key = key.removeprefix("image:field_")
            mime = headers.get(b"content-type", b"").decode("ascii").strip()
            if not drop_fields.IMAGE_MIME.fullmatch(mime):
                raise Rejected("Choose an image file.")
            mode = "image"
        elif file_name and filename is None:
            filename = file_name.decode("utf-8")
            mode = "file"
        elif file_name is None and key.startswith("field_"):
            key = key.removeprefix("field_")
            mode = "value"
        elif file_name is None and key == PROOF_FIELD:
            mode = "proof"

    def part_data(data, start, end):
        nonlocal size, metadata
        if mode == "file":
            size += end - start
            if file_limit is not None and size > file_limit:
                raise size_error(file_limit)
            target.write(memoryview(data)[start:end])
        elif mode:
            metadata += end - start
            if metadata > MAX_METADATA:
                raise Rejected("FileDrop form fields are too large.")
            if mode == "image" and len(content) + end - start > drop_fields.MAX_IMAGE:
                raise Rejected(key + " is too large.")
            if mode == "proof" and len(content) + end - start > 256:
                raise Rejected("Invalid form token.")
            content.extend(data[start:end])

    def part_end():
        if mode in {"value", "image"}:
            if key in values:
                raise Rejected("Duplicate FileDrop field.")
            if mode == "image":
                values[key] = ("data:" + mime + ";base64,"
                               + base64.b64encode(content).decode("ascii"))
            else:
                values[key] = form_value(content.decode("utf-8"))
        elif mode == "proof":
            if key in fields:
                raise Rejected("Duplicate form token.")
            fields[key] = content.decode("utf-8")

    def finish():
        nonlocal ended
        ended = True

    parser = MultipartParser(boundary, {
        "on_part_begin": part_begin, "on_header_field": field, "on_header_value": value,
        "on_header_end": header_end, "on_headers_finished": headers_finished,
        "on_part_data": part_data, "on_part_end": part_end, "on_end": finish,
    }, max_size=length)
    try:
        while length:
            chunk = source.read(min(length, 1024 * 1024))
            if not chunk:
                raise Rejected("Incomplete multipart upload.")
            parser.write(chunk)
            length -= len(chunk)
        parser.finalize()
    except MultipartParseError as error:
        raise Rejected("Invalid multipart upload.") from error
    if not ended:
        raise Rejected("Incomplete multipart upload.")
    if filename is None:
        raise Rejected("No file uploaded.")
    return filename, size, fields.get(PROOF_FIELD, ""), values


def upload_form(uid, proof, declarations):
    from html import escape

    def input_field(field):
        name = escape("field_" + field["variable"])
        label = escape(field["name"])
        kind = field["type"]
        condition = ""
        if field["conditionField"]:
            key = escape(field["conditionField"])
            value = escape(field["conditionValue"])
            condition = f' data-condition="{key}" data-condition-value="{value}"'
        description = f'<small>{escape(field["description"])}</small>' if field["description"] else ""

        def option_label(option):
            title = escape(option["name"])
            price = option["tokens"]
            return f"{title} (+{price} tokens)" if price else title

        if kind == "radio":
            options = "".join(
                f'<label><input type="radio" name="{name}" value="{escape(option["value"])}"'
                f'{(" checked" if index == 0 else "")}>{option_label(option)}</label>'
                for index, option in enumerate(field["options"]))
            return f'<fieldset class="field"{condition}><legend>{label}</legend>{options}{description}</fieldset>'
        if kind == "choice":
            options = "".join(
                f'<option value="{escape(option["value"])}">{option_label(option)}</option>'
                for option in field["options"])
            control = f'<select name="{name}">{options}</select>'
        elif kind == "flag":
            control = f'<input type="checkbox" name="{name}">'
        elif kind == "long_text":
            control = f'<textarea name="{name}" autocomplete="off" required></textarea>'
        elif kind == "image":
            control = f'<input type="file" name="image:{name}" accept="image/*" required>'
        elif kind in ("number", "slider"):
            input_type = "number" if kind == "number" else "range"
            bounds = "".join(f' {attr}="{field[key]}"' for attr,key in (("min","minimum"),("max","maximum"))
                             if field.get(key) is not None)
            default = field["default"]
            current = f' value="{escape(str(default))}"' if default is not None else ""
            required = " required" if kind == "number" else ""
            control = f'<input type="{input_type}" name="{name}"{current}{bounds}{required}>'
        else:
            control = f'<input type="text" name="{name}" autocomplete="off" required>'
        return f'<label class="field"{condition}>{label}{control}{description}</label>'

    path = "/service/upload/" + uid
    fields = "".join(map(input_field, declarations))
    encoding = "multipart/form-data"
    return (f'<form action="{path}" method="post" enctype="{encoding}"'
            f' hx-post="{path}" hx-encoding="{encoding}" hx-swap="none">'
            f'<input type="hidden" name="{PROOF_FIELD}" value="{escape(proof)}">'
            f'<label>File<input type="file" name="File" required></label>{fields}'
            '<button type="submit">Submit file</button></form>')
