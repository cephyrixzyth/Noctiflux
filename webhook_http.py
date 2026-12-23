"""Bounded outbound HTTP requests for administrator-configured webhooks."""

import base64
from contextlib import closing
import http.client
import ipaddress
import re
import time
from urllib.parse import quote, urljoin, urlsplit

import outbound_guard


LIMIT = 1024 * 1024
METHODS = {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}
TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
BLOCKED = {"connection", "content-length", "expect", "host", "keep-alive", "proxy-authorization",
           "proxy-connection", "te", "trailer", "transfer-encoding", "upgrade"}


def address(value):
    if (not isinstance(value, str) or not 1 <= len(value) <= 8192
            or any(char.isspace() or ord(char) < 32 or ord(char) == 127 or char == "\\" for char in value)):
        raise ValueError("Expected an HTTP or HTTPS URL")
    parts = urlsplit(value)
    if (parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None
            or "%" in parts.hostname or parts.netloc.endswith(":")):
        raise ValueError("Expected an HTTP or HTTPS URL without credentials")
    default = 443 if parts.scheme == "https" else 80
    port = parts.port if parts.port is not None else default
    if not port:
        raise ValueError("Expected a valid HTTP port")
    host = parts.hostname
    try:
        ip = ipaddress.ip_address(host)
        host = "[%s]" % ip if ip.version == 6 else str(ip)
    except ValueError:
        host = host.encode("idna").decode("ascii")
        if not re.fullmatch(r"[A-Za-z0-9._-]+", host):
            raise ValueError("Expected a valid HTTP host")
    origin = f"{parts.scheme}://{host}" + (f":{port}" if port != default else "")
    return origin, host.strip("[]"), port, parts


def origins(values):
    if not isinstance(values, list) or len(values) > 32:
        raise ValueError("Enter up to 32 outbound HTTP origins")
    normalized = []
    for value in values:
        origin, _, _, parts = address(value)
        if parts.path not in ("", "/") or "?" in value or "#" in value:
            raise ValueError("Enter outbound origins with only a scheme, host, and optional port")
        if origin not in normalized:
            normalized.append(origin)
    return normalized


def headers(values):
    if not isinstance(values, dict) or len(values) > 64:
        raise ValueError("Too many outbound HTTP headers")
    result = {}
    for name, value in values.items():
        if not TOKEN.fullmatch(name) or name.lower() in BLOCKED or len(name) > 80:
            raise ValueError("Unsupported outbound HTTP header")
        if (not isinstance(value, str) or len(value) > 4096
                or any((ord(char) < 32 and char != "\t") or ord(char) == 127 or ord(char) > 255 for char in value)):
            raise ValueError("Invalid outbound HTTP header value")
        result[name.lower()] = value
    return result


def request(allowed, deadline, payload):
    method, url = payload.get("method"), payload.get("url")
    if not isinstance(method, str) or method not in METHODS:
        raise ValueError("Unsupported outbound HTTP method")
    outbound = headers(payload.get("headers", {}))
    content = payload.get("body")
    if content is not None:
        if not isinstance(content, str):
            raise ValueError("Expected outbound HTTP text content")
        content = content.encode()
        if len(content) > LIMIT:
            raise ValueError("Outbound HTTP request exceeds 1 MiB")

    def remaining():
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise ValueError("Outbound HTTP request timed out")
        return min(100, seconds)

    for _ in range(11):
        origin, host, port, parts = address(url)
        if allowed is not None and origin not in allowed:
            raise ValueError("Outbound HTTP origin is not allowed for this webhook")
        uri = quote(parts.path or "/", safe="/:!$&'()*+,;=@%[]-._~")
        if parts.query:
            uri += "?" + quote(parts.query, safe="/?:!$&'()*+,;=@%[]-._~")
        connect = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
        try:
            with closing(outbound_guard.guard(connect(host, port, timeout=remaining()))) as conn:
                conn.connect()
                socket = conn.sock
                socket.settimeout(remaining())
                conn.request(method, uri, body=content, headers=outbound)
                socket.settimeout(remaining())
                with conn.getresponse() as response:
                    status, reason = response.status, response.reason
                    location = response.getheader("Location")
                    if status in (301, 302, 303, 307, 308) and location:
                        next_url = urljoin(url, location)
                        next_origin, _, _, target = address(next_url)
                        if not (parts.scheme == "https" and target.scheme == "http"):
                            url = next_url
                            outbound.pop("authorization", None)
                            if next_origin != origin:
                                outbound.pop("cookie", None)
                            if (method == "POST" and status in (301, 302)) or (status == 303 and method != "HEAD"):
                                method, content = "GET", None
                                outbound.pop("content-type", None)
                            continue
                    if response.length is not None and response.length > LIMIT and method != "HEAD":
                        raise ValueError("Outbound HTTP response exceeds 1 MiB")
                    reply_headers = response.getheaders()
                    if sum(len(name) + len(value) for name, value in reply_headers) > 65536:
                        raise ValueError("Outbound HTTP response headers exceed 64 KiB")
                    chunks = bytearray()
                    while not response.isclosed():
                        socket.settimeout(remaining())
                        chunk = response.read1(min(65536, LIMIT + 1 - len(chunks)))
                        if not chunk:
                            break
                        chunks.extend(chunk)
                        if len(chunks) > LIMIT:
                            raise ValueError("Outbound HTTP response exceeds 1 MiB")
                    if response.length:
                        raise ValueError("Outbound HTTP response ended early")
                    charset = response.headers.get_content_charset() or "utf-8-sig"
                    try:
                        text = chunks.decode(charset, errors="replace")
                    except LookupError:
                        text = chunks.decode("utf-8-sig", errors="replace")
                    result = dict(status=status, reason=reason, headers=reply_headers, text=text)
                    if payload.get("binary"):
                        result["bytes"] = base64.b64encode(chunks).decode("ascii")
                    return result
        except TimeoutError as error:
            raise ValueError("Outbound HTTP request timed out") from error
        except (OSError, http.client.HTTPException) as error:
            raise ValueError("Outbound HTTP request failed") from error
    raise ValueError("Too many outbound HTTP redirects")
