"""Keep requests made for blueprints and integrations away from places they should never reach.

Each connection resolves its host once, checks the answers, and dials a checked
address, so a name cannot change its answer in between. Redirects open new
connections and pass through the same check.

Addresses that hand out cloud credentials are always refused. Local networks stay
reachable, because media servers live there.

NOCTIFLUX_OUTBOUND        set to "public" to refuse private networks as well
NOCTIFLUX_OUTBOUND_ALLOW  addresses or CIDRs exempt from both rules
"""
import functools
import http.client
import ipaddress
import os
import re
import shutil
import socket
import time
from urllib.parse import urlsplit
from urllib.request import (HTTPDefaultErrorHandler, HTTPErrorProcessor, HTTPHandler, HTTPRedirectHandler,
                            HTTPSHandler, OpenerDirector, ProxyHandler, Request, UnknownHandler)

import child_process
import transfer_limits

NEVER = tuple(map(ipaddress.ip_network, (
    "169.254.0.0/16", "fe80::/10",                  # link-local, including most metadata services
    "100.100.100.200/32", "168.63.129.16/32", "192.0.0.192/32", "fd00:ec2::/32", "fd20:ce::254/128",
    "0.0.0.0/8", "::/128", "224.0.0.0/4", "ff00::/8", "255.255.255.255/32")))
# IPv6 ranges that carry an IPv4 address in their last 32 bits.
CARRIERS = tuple(map(ipaddress.ip_network, ("::/96", "::ffff:0:0/96", "::ffff:0:0:0/96", "64:ff9b::/96")))
LOCAL_NAT64 = ipaddress.ip_network("64:ff9b:1::/48")
PRIVATE_WORDS = re.compile(r"auth|cookie|token|secret|password|api[-_]?key", re.IGNORECASE)


class Refused(OSError):
    pass


def settings():
    mode = os.environ.get("NOCTIFLUX_OUTBOUND", "").strip().lower()
    if mode not in ("", "local", "public"):
        raise Refused('NOCTIFLUX_OUTBOUND is either "local" or "public"')
    try:
        exempt = tuple(ipaddress.ip_network(value, strict=False)
                       for value in re.split(r"[\s,;]+", os.environ.get("NOCTIFLUX_OUTBOUND_ALLOW", "")) if value)
    except ValueError as error:
        raise Refused(f"NOCTIFLUX_OUTBOUND_ALLOW: {error}") from None
    return mode == "public", exempt


def readings(address):
    """The address itself plus any IPv4 address wrapped inside it."""
    found = [address]
    if address.version == 6:
        if any(address in net for net in CARRIERS) and int(address) > 1:
            found.append(ipaddress.IPv4Address(int(address) & 0xFFFFFFFF))
        if address in LOCAL_NAT64:
            found.append(ipaddress.IPv4Address(int(address) & 0xFFFFFFFF))
        if address.sixtofour:
            found.append(address.sixtofour)
        if address.teredo:
            found.extend(address.teredo)
    return found


def within(address, networks):
    return any(address.version == net.version and address in net for net in networks)


def permitted(text, *, public, exempt):
    address = ipaddress.ip_address(text.partition("%")[0])
    seen = readings(address)
    if any(within(item, exempt) for item in seen):
        return True
    if any(within(item, NEVER) for item in seen):
        return False
    return not public or all(item.is_global for item in seen[1:] or seen)


def checked_addresses(host, port):
    public, exempt = settings()
    answers = []
    for *_, address in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
        if address[0] not in answers:
            answers.append(address[0])
    kept = [item for item in answers if permitted(item, public=public, exempt=exempt)]
    if not kept:
        raise Refused(f"Requests to {host} are not allowed from this server")
    return kept


def dial(target, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None):
    """Stand-in for socket.create_connection."""
    host, port = target
    limited = isinstance(timeout, (int, float))
    deadline = time.monotonic() + timeout if limited else None
    failure = None
    for address in checked_addresses(host, port):
        left = max(0.001, deadline - time.monotonic()) if limited else timeout
        try:
            sock = socket.create_connection((address, port), left, source_address)
        except OSError as error:
            failure = error
            continue
        if limited:
            sock.settimeout(timeout)
        return sock
    raise failure


def guard(connection):
    """Make an http.client connection dial through the checks."""
    connection._create_connection = dial
    return connection


def connect(kind, request, *args, **options):
    connection = kind(*args, **options)
    if not request.has_proxy() and not getattr(request, "_tunnel_host", None):
        return guard(connection)
    # A proxy looks the name up itself, so only what is known here can be checked.
    host = urlsplit(request.full_url).hostname
    try:
        checked_addresses(host, None)
    except socket.gaierror:
        pass
    return connection


class GuardedHTTP(HTTPHandler):
    def http_open(self, req):
        return self.do_open(functools.partial(connect, http.client.HTTPConnection, req), req)


class GuardedHTTPS(HTTPSHandler):
    def https_open(self, req):
        return self.do_open(functools.partial(connect, http.client.HTTPSConnection, req), req, context=self._context)


class CarefulRedirect(HTTPRedirectHandler):
    """Leave credentials behind when a redirect leads to another origin."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        following = super().redirect_request(req, fp, code, msg, headers, newurl)
        if following is not None and place(req.full_url) != place(newurl):
            for name in [name for name in following.headers if PRIVATE_WORDS.search(name)]:
                del following.headers[name]
        return following


def place(url):
    parts = urlsplit(url)
    return parts.scheme, parts.hostname, parts.port or {"http": 80, "https": 443}.get(parts.scheme)


def build_opener(redirects=CarefulRedirect, *, context=None):
    """An opener for HTTP and HTTPS only: no file, FTP or data URLs."""
    opener = OpenerDirector()
    for handler in (ProxyHandler(), UnknownHandler(), GuardedHTTP(), GuardedHTTPS(context=context),
                    HTTPDefaultErrorHandler(), redirects(), HTTPErrorProcessor()):
        opener.add_handler(handler)
    return opener


def reason(error):
    """Describe a failed request without the address, which can carry a token."""
    if isinstance(error, http.client.HTTPException):
        return "the address or the reply is not valid HTTP"
    return str(error) or type(error).__name__


def save(response, writer, *, limit=None, folder=None):
    """Copy a reply to a file. Stops with the job, past ``limit`` bytes, or when ``folder`` runs out of space."""
    total = 0
    while chunk := response.read(256 * 1024):
        child_process.check_cancelled()
        total += len(chunk)
        if limit is not None and total > limit:
            raise ValueError(f"The download is larger than {limit // 2**20} MB")
        if folder is not None and shutil.disk_usage(folder).free < 2**30:
            raise ValueError("Not enough free space for the download")
        writer.write(chunk)
        transfer_limits.passed(transfer_limits.DOWN, len(chunk))
    return total


def urlopen(url, data=None, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, *, context=None):
    request = url if isinstance(url, Request) else Request(url)
    return build_opener(context=context).open(request, data, timeout)
