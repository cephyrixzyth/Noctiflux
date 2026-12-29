"""Work out who is calling the desk, which address they used, and what its pages may load.

NOCTIFLUX_DESK_ORIGINS  extra addresses the desk answers on, such as https://desk.example
NOCTIFLUX_RELAYS        reverse proxies whose forwarding headers are believed, as addresses or CIDRs
NOCTIFLUX_HSTS_DAYS     days browsers should insist on HTTPS, for a certificate they already trust
"""
import base64
import hashlib
import ipaddress
import os
import re
from urllib.parse import urlsplit

FORWARDING = ("X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "X-Real-IP", "Forwarded")
STANDARD_PORT = {"http": ":80", "https": ":443"}
INLINE_SCRIPT = re.compile(rb"<script(?![^>]*\ssrc=)[^>]*>(.*?)</script>", re.DOTALL)
PASSIVE = "default-src 'none'; style-src 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'"
FEATURES = "camera=(), microphone=(), geolocation=(), payment=(), usb=(), serial=(), bluetooth=()"
# Webhook scripts choose their own headers, and workers are not browsers.
UNTOUCHED = ("/webhook/", "/node/")


def words(text):
    return [part for part in re.split(r"[\s,;]+", text or "") if part]


def read_origins(text):
    found = {}
    for value in words(text):
        try:
            url = urlsplit(value)
            url.port
        except ValueError:
            url = None
        if (url is None or url.scheme not in STANDARD_PORT or not url.hostname or url.username is not None
                or url.path not in ("", "/") or url.query or url.fragment or not value.isascii()):
            raise ValueError(f"NOCTIFLUX_DESK_ORIGINS needs addresses such as https://desk.example, not {value!r}")
        host = url.netloc.lower().removesuffix(STANDARD_PORT[url.scheme])
        found[host] = f"{url.scheme}://{host}"
    return found


def read_relays(text):
    try:
        return tuple(ipaddress.ip_network(value, strict=False) for value in words(text))
    except ValueError as error:
        raise ValueError(f"NOCTIFLUX_RELAYS needs addresses or CIDRs: {error}") from None


def read_hsts(text):
    if not text:
        return 0
    if not text.isascii() or not text.isdecimal() or int(text) > 730:
        raise ValueError("NOCTIFLUX_HSTS_DAYS needs a whole number of days up to 730")
    return int(text)


ORIGINS = read_origins(os.environ.get("NOCTIFLUX_DESK_ORIGINS"))
RELAYS = read_relays(os.environ.get("NOCTIFLUX_RELAYS"))
HSTS_DAYS = read_hsts(os.environ.get("NOCTIFLUX_HSTS_DAYS"))


def plain_address(value):
    """Parse an address, unwrapping IPv4 carried in IPv6. None when it is not one."""
    text = value.strip()
    if text.startswith("["):
        text = text[1:].partition("]")[0]
    elif text.count(":") == 1:
        text = text.partition(":")[0]
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return None
    return getattr(address, "ipv4_mapped", None) or address


def is_relay(address):
    return address is not None and any(address.version == net.version and address in net for net in RELAYS)


def identify(handler):
    """Replace a trusted proxy's address with the visitor it reports.

    The chain is read from the nearest hop outwards and stops at the first
    address that is not a relay, so a visitor cannot prepend a false one.
    """
    if not hasattr(handler, "wire_address"):
        handler.wire_address = handler.client_address
    handler.client_address = handler.wire_address
    peer = plain_address(handler.wire_address[0])
    handler.relayed = any(name in handler.headers for name in FORWARDING)
    handler.relay_scheme = ""
    if not is_relay(peer):
        return
    handler.relayed = True
    visitor = None
    for hop in reversed(",".join(handler.headers.get_all("X-Forwarded-For") or []).split(",")):
        address = plain_address(hop)
        if address is None:
            break
        visitor = address
        if not is_relay(address):
            break
    if visitor is not None:
        handler.client_address = (str(visitor), handler.wire_address[1])
    handler.relay_scheme = (handler.headers.get("X-Forwarded-Proto") or "").rpartition(",")[2].strip().lower()


def at_the_machine(handler):
    """True for a direct loopback connection, with no proxy in between."""
    address = getattr(handler, "client_address", None)
    if address is None:
        return True
    if getattr(handler, "relayed", False):
        return False
    parsed = plain_address(address[0])
    return parsed is not None and parsed.is_loopback


def host_names():
    """The host names in NOCTIFLUX_DESK_ORIGINS, without their ports."""
    return {host if host.endswith("]") else re.sub(r":[0-9]+$", "", host) for host in ORIGINS}


def origin_used(handler, port):
    """The desk origin matching this request's Host header, or None."""
    host = (handler.headers.get("Host") or "").lower()
    if host in ORIGINS:
        return ORIGINS[host]
    if host in (f"localhost:{port}", f"127.0.0.1:{port}"):
        encrypted = getattr(handler.server, "identity", None) or getattr(handler, "relay_scheme", "") == "https"
        return f"{'https' if encrypted else 'http'}://{host}"
    return None


def base_url(handler):
    return getattr(handler, "desk_origin", None) or "http://" + handler.headers["Host"]


def secure(handler):
    return (getattr(handler, "desk_origin", None) or "").startswith("https://")


def page_policy(body, path):
    """Allow the desk's own files plus exactly the inline scripts present in this page."""
    allowed = ["'self'"]
    for script in INLINE_SCRIPT.findall(body):
        digest = hashlib.sha256(script.replace(b"\r\n", b"\n")).digest()
        allowed.append(f"'sha256-{base64.b64encode(digest).decode()}'")
    rules = ["default-src 'self'", "script-src " + " ".join(allowed), "style-src 'self' 'unsafe-inline'",
             "img-src 'self' data: blob:", "media-src 'self' blob:", "object-src 'none'", "base-uri 'none'", "frame-ancestors 'none'"]
    if not path.startswith("/draftboard/"):
        # Draftboard sign-in finishes on a listener owned by the desktop app.
        rules.append("form-action 'self'")
    return "; ".join(rules)


def protections(handler, policy):
    """Headers for this response. Anything the route already sent wins."""
    if handler.path.lower().startswith(UNTOUCHED):
        return {}
    headers = {
        "Content-Security-Policy": policy or PASSIVE,
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "same-origin",
        "Cross-Origin-Resource-Policy": "same-origin",
        "Permissions-Policy": FEATURES,
    }
    if HSTS_DAYS and secure(handler):
        headers["Strict-Transport-Security"] = f"max-age={HSTS_DAYS * 86400}"
    return headers
