"""Streaming parser for FileDrop's signed-in upload form."""
import base64
import re

import drop_fields
import form_data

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
    kind, options = form_data.options(content_type)
    boundary = options.get(b"boundary", b"")
    if kind != b"multipart/form-data" or not BOUNDARY.fullmatch(boundary) or boundary.endswith(b" "):
        raise Rejected("Invalid multipart upload.")
    if file_limit is None:
        # A form without its own limit still gets the ceiling of the plain upload route.
        file_limit = RAW_FILE_LIMIT
    body_limit = min(MAX_LENGTH, file_limit + MAX_METADATA)
    if not 0 < length <= body_limit:
        if file_limit is not None and length > body_limit:
            raise size_error(file_limit)
        raise Rejected("Invalid multipart upload length.")

    filename, size, parts, metadata = None, 0, 0, 0
    fields = {}
    values = {}
    content = bytearray()
    mode, key = "", ""
    mime = ""

    def part_begin(pairs):
        nonlocal parts, mode, key, mime, filename
        parts += 1
        if parts > 256:
            raise Rejected("Too many FileDrop form fields.")
        content.clear()
        headers = dict(pairs)
        if len(headers) != len(pairs):
            raise Rejected("Duplicate multipart header.")
        disposition, attrs = form_data.options(headers.get(b"content-disposition", b""))
        name = attrs.get(b"name")
        if disposition != b"form-data" or not name or len(name) > 512:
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

    def part_data(data):
        nonlocal size, metadata
        if mode == "file":
            size += len(data)
            if file_limit is not None and size > file_limit:
                raise size_error(file_limit)
            target.write(data)
        elif mode:
            metadata += len(data)
            if metadata > MAX_METADATA:
                raise Rejected("FileDrop form fields are too large.")
            if mode == "image" and len(content) + len(data) > drop_fields.MAX_IMAGE:
                raise Rejected(key + " is too large.")
            if mode == "proof" and len(content) + len(data) > 256:
                raise Rejected("Invalid form token.")
            content.extend(data)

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

    reader = form_data.Reader(boundary, part_begin, part_data, part_end)
    try:
        while length:
            chunk = source.read(min(length, 1024 * 1024))
            if not chunk:
                raise Rejected("Incomplete multipart upload.")
            reader.feed(chunk)
            length -= len(chunk)
    except form_data.FormError as error:
        raise Rejected("Invalid multipart upload.") from error
    if not reader.finished:
        raise Rejected("Incomplete multipart upload.")
    if filename is None:
        raise Rejected("No file uploaded.")
    return filename, size, fields.get(PROOF_FIELD, ""), values
