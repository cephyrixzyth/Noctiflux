"""Fetch and serve a FileDrop identity provider's profile picture."""

from base64 import b64encode
from contextlib import closing
from http.client import HTTPConnection, HTTPSConnection, HTTPException
from ipaddress import ip_address, ip_network
import socket
import time
from urllib.parse import urljoin, urlsplit


TABLE = "drop_sso_pictures"
SCHEMA = """CREATE TABLE IF NOT EXISTS drop_sso_pictures(
    user_id TEXT PRIMARY KEY, mime TEXT NOT NULL, data BLOB NOT NULL)"""
MAX_BYTES = 512 * 1024
MAX_REDIRECTS = 2
PUBLIC_IPV6 = ip_network("2000::/3")


def origin(parts):
    port = parts.port
    if port == 0:
        raise ValueError("Invalid picture port")
    return parts.scheme, parts.hostname, port if port is not None else (443 if parts.scheme == "https" else 80)


def public_address(address):
    address = ip_address(address)
    address = getattr(address, "ipv4_mapped", None) or address
    if not address.is_global or address.is_multicast or address.is_reserved:
        return False
    if address.version == 6:
        return address in PUBLIC_IPV6 and address.sixtofour is None and address.teredo is None
    return True


def destination(url, issuer):
    if (not isinstance(url, str) or not 0 < len(url) <= 2048 or "\\" in url
            or any(ord(char) < 33 or ord(char) > 126 for char in url)):
        raise ValueError("Invalid picture URL")
    parts = urlsplit(url)
    scheme, host, port = origin(parts)
    if not host or parts.username is not None or parts.password is not None or parts.fragment:
        raise ValueError("Invalid picture URL")
    trusted = issuer is not None and origin(urlsplit(issuer)) == (scheme, host, port)
    if scheme != "https" and not (trusted and scheme == "http"):
        raise ValueError("Picture URL requires HTTPS or the configured issuer")
    if not trusted and port != 443:
        raise ValueError("Public picture URLs require HTTPS on port 443")
    addresses = []
    for _, _, _, _, address in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
        ip = address[0]
        if ip not in addresses and (trusted or public_address(ip)):
            addresses.append(ip)
    if not addresses:
        raise ValueError("Picture URL resolves to a restricted address")
    return parts, host, port, addresses


def connect(addresses, port, deadline):
    def dial(_host, _timeout, source_address):
        for address in addresses:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                # Use the vetted address for the socket and keep the original host for TLS.
                return socket.create_connection((address, port), min(remaining, 2), source_address)
            except OSError:
                continue
        raise TimeoutError("Could not reach the picture host")
    return dial


def media_type(data):
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"BM"):
        return "image/bmp"
    if data.startswith(b"\x00\x00\x01\x00"):
        return "image/x-icon"
    if data[4:8] == b"ftyp" and data[8:12] in (b"avif", b"avis"):
        return "image/avif"
    return None


def read_picture(response, deadline):
    header = response.getheader("Content-Length")
    length = int(header) if header is not None else None
    if length is not None and not 0 < length <= MAX_BYTES:
        return None
    data = bytearray()
    while len(data) <= MAX_BYTES and time.monotonic() < deadline:
        chunk = response.read1(min(64 * 1024, MAX_BYTES + 1 - len(data)))
        if not chunk:
            if length is not None and len(data) != length:
                return None
            mime = media_type(data)
            declared = response.getheader("Content-Type", "").partition(";")[0].strip().lower()
            if mime and (not declared or declared == mime or
                         (mime == "image/x-icon" and declared == "image/vnd.microsoft.icon")):
                return declared or "image/jpeg", bytes(data)
            return None
        data.extend(chunk)
    return None


def download(url, issuer=None):
    deadline = time.monotonic() + 4
    try:
        for _ in range(MAX_REDIRECTS + 1):
            parts, host, port, addresses = destination(url, issuer)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            connection_type = HTTPSConnection if parts.scheme == "https" else HTTPConnection
            with closing(connection_type(host, port, timeout=min(2, remaining))) as connection:
                connection._create_connection = connect(addresses, port, deadline)
                path = parts.path or "/"
                if parts.query:
                    path += "?" + parts.query
                connection.request("GET", path, headers={"Accept": "image/*"})
                with closing(connection.getresponse()) as response:
                    if 200 <= response.status < 300:
                        return read_picture(response, deadline)
                    target = response.getheader("Location")
                    if response.status not in (301, 302, 303, 307, 308) or not target:
                        break
                    url = urljoin(url, target)
    except (OSError, ValueError, HTTPException):
        pass
    return None


def data_uri(mime, data):
    return f"data:{mime};base64,{b64encode(data).decode('ascii')}" if data else None
