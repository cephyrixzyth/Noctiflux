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


def wildcard_tokens(pattern, *, win32=True):
    if not win32:
        return pattern
    if pattern in ("", ".", "*", "*.*"):
        return "*"
    pattern = re.sub(r'[\\<>"]', lambda char: "\\" + char[0], pattern)
    if pattern.endswith("*."):
        pattern = pattern[:-2] + "<"
    return re.sub(r"\.(?=[?*])", '"', pattern).replace("?", ">")


def ordinal_chars(value, ignore_case=None):
    # .NET matches UTF-16 code units and applies case conversion one unit at a time.
    if ignore_case is None:
        ignore_case = sys.platform in ("darwin", "win32")
    if ignore_case:
        value = "".join(upper if len(upper := char.upper()) == 1 else char for char in value)
    if not any(ord(char) > 0xFFFF for char in value):
        return value
    encoded = value.encode("utf-16-le", errors="surrogatepass")
    return "".join(chr(unit[0]) for unit in struct.iter_unpack("<H", encoded))


def wildcard_matches(tokens, name, *, ignore_case=None, win32=True):
    if not tokens or not name:
        return False
    if tokens == "*":
        return True
    name = ordinal_chars(name, ignore_case)
    operators = '*?\\<>"' if win32 else '*?\\'
    if not any(char in tokens for char in operators):
        return tokens == name
    if tokens.startswith("*") and not any(char in tokens[1:] for char in operators):
        return name.endswith(tokens[1:])
    pending = {0}
    size = len(tokens)
    final_dot = name.rfind(".")
    for index, char in enumerate((*name, None)):
        following = set()
        visited = set()
        for position in pending:
            while position < size and position not in visited:
                visited.add(position)
                token = tokens[position]
                if token == "\\":
                    position += 1
                    if position < size and char == tokens[position]:
                        following.add(position + 1)
                    break
                if token == "?":
                    if char is not None:
                        following.add(position + 1)
                    break
                if token == "*" or win32 and token == "<":
                    if char is not None:
                        following.add(position + 1)
                        if token == "*" or index != final_dot:
                            following.add(position)
                elif win32 and token == ">":
                    if char not in (".", None):
                        following.add(position + 1)
                        break
                elif win32 and token == '"' and char is None:
                    pass
                else:
                    if char == ("." if win32 and token == '"' else token):
                        following.add(position + 1)
                    break
                position += 1
                if position == size:
                    following.add(size)
        if char is None:
            return size in (pending | following)
        pending = following
        if not pending:
            return False
    return False
