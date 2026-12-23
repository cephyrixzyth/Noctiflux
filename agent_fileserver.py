"""Transport for files belonging to a live original-agent attempt."""

import re
import struct
import sys
from datetime import datetime, timezone
from urllib.parse import quote

CHUNK = 1024 * 1024
# Socket polling timeouts are limited to a signed millisecond count.
# Whitespace recognized by .NET string.Trim().
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
WIRE_DATE = re.compile(r"\d{4}-\d\d-\d\d[Tt]\d\d:\d\d:\d\d(?:\.(\d{1,16}))?(?:[Zz]|[+-]\d\d:\d\d)?")
HTTP_TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
FILENAME_ATTR_CHARS = "!#$&+-.^_`|~"


def file_chunks(content, size, *, chunk_size=CHUNK):
    while size:
        chunk = content.read(min(chunk_size, size))
        if not chunk:
            raise OSError("File changed during transfer")
        yield chunk
        size -= len(chunk)


def attachment_disposition(name):
    # ASP.NET substitutes an underscore for each non-ASCII UTF-16 code unit.
    fallback = "".join(char if " " <= char <= "~" else "_" * (2 if ord(char) > 0xFFFF else 1)
                       for char in name)
    if not HTTP_TOKEN.fullmatch(fallback):
        if len(fallback) >= 2 and fallback[0] == fallback[-1] == '"':
            fallback = fallback[1:-1]
        fallback = '"' + fallback.replace("\\", "\\\\").replace('"', '\\"') + '"'
    unicode_name = name.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
    encoded = quote(unicode_name, safe=FILENAME_ATTR_CHARS)
    return f"attachment; filename={fallback}; filename*=UTF-8''{encoded}"


def parse_timestamp(value):
    match = WIRE_DATE.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise ValueError("Expected a Noctiflux timestamp")
    instant = datetime.fromisoformat(value[:19] + value[match.end(1) if match[1] else 19:].upper())
    if match[1]:
        # DateTime carries seven fractional digits. The extra digits are truncated.
        fraction = int(match[1][:7].ljust(7, "0")) * 100
    else:
        fraction = 0
    try:
        delta = instant.astimezone(timezone.utc) - EPOCH
    except OverflowError:
        raise ValueError("Expected a Noctiflux timestamp") from None
    return (delta.days * 86400 + delta.seconds) * 1_000_000_000 + fraction
