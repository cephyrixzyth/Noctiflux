"""HTTPS on the desk's own port, without a reverse proxy.

Set NOCTIFLUX_DESK_TLS=on. A certificate saved as certificates/desk.pfx in the data
folder is used when present. Otherwise the desk makes its own for the hosts named in
NOCTIFLUX_DESK_ORIGINS and replaces it before it expires.
"""
import os
import socket
import ssl
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from ipaddress import ip_address
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

import desk_gate
import drop_tls

SUPPLIED = Path("certificates/desk.pfx")
MADE = Path("certificates/desk-made.pfx")
LIFE = timedelta(days=397)
RENEW_WITHIN = timedelta(days=30)
RECHECK = 3600


def wanted():
    value = os.environ.get("NOCTIFLUX_DESK_TLS", "").strip().lower()
    if value not in ("", "off", "on"):
        raise ValueError('NOCTIFLUX_DESK_TLS is either "on" or "off"')
    return value == "on"


def hosts():
    names = {"localhost", "127.0.0.1", "::1", socket.gethostname().lower()}
    names.update(urlsplit(origin).hostname for origin in desk_gate.ORIGINS.values())
    return sorted(name for name in names if name)


def make(names, now=None):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.serialization import pkcs12

    now = now or datetime.now(timezone.utc).replace(microsecond=0)
    entries = []
    for name in names:
        try:
            entries.append(x509.IPAddress(ip_address(name)))
        except ValueError:
            entries.append(x509.DNSName(name))
    private = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "Noctiflux desk")])
    certificate = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject)
                   .public_key(private.public_key()).serial_number(x509.random_serial_number())
                   .not_valid_before(now - timedelta(hours=1)).not_valid_after(now + LIFE)
                   .add_extension(x509.SubjectAlternativeName(entries), critical=False)
                   .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
                   .add_extension(x509.ExtendedKeyUsage([x509.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
                   .sign(private, hashes.SHA256()))
    return pkcs12.serialize_key_and_certificates(None, private, certificate, None, serialization.NoEncryption())


def usable(contents, names):
    from cryptography import x509
    from cryptography.hazmat.primitives.serialization import pkcs12

    try:
        _, certificate, _ = pkcs12.load_key_and_certificates(contents, None)
        covered = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        covered = {str(entry.value) for entry in covered}
    except (ValueError, AttributeError, x509.ExtensionNotFound):
        return False
    return (set(names) <= covered
            and certificate.not_valid_after_utc - datetime.now(timezone.utc) > RENEW_WITHIN)


def replace(path, contents):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, prefix=".desk-", delete=False) as staged:
        staged.write(contents)
    try:
        os.replace(staged.name, path)
    except OSError:
        Path(staged.name).unlink(missing_ok=True)
        raise


class Identity:
    """The certificate in use. Replaced files and renewals apply without a restart."""

    def __init__(self, data):
        self.data = Path(data)
        self.lock = threading.Lock()
        self.contents = self.loaded = None
        self.checked = 0
        self.context()

    def current(self):
        try:
            return self.data / SUPPLIED, (self.data / SUPPLIED).read_bytes()
        except FileNotFoundError:
            pass
        path, names = self.data / MADE, hosts()
        try:
            contents = path.read_bytes()
        except FileNotFoundError:
            contents = b""
        if not usable(contents, names):
            contents = make(names)
            replace(path, contents)
        return path, contents

    def context(self):
        with self.lock:
            if self.loaded is not None and time.monotonic() - self.checked < RECHECK:
                return self.loaded
            try:
                path, contents = self.current()
                if contents != self.contents:
                    self.loaded, self.contents = drop_tls.server_context(contents, path, "desk"), contents
            except ImportError:
                raise ValueError("Desk HTTPS requires cryptography from requirements-oidc.txt") from None
            except (OSError, ValueError):
                # A half-copied replacement must not take a working desk down.
                if self.loaded is None:
                    raise
            self.checked = time.monotonic()
            return self.loaded


class DeskServer(ThreadingHTTPServer):
    identity = None

    def process_request_thread(self, request, address):
        if self.identity:
            try:
                request.settimeout(10)
                if request.recv(1, socket.MSG_PEEK) not in (b"\x16", b""):
                    request.sendall(b"HTTP/1.1 400 Bad Request\r\nContent-Type: text/plain\r\nConnection: close\r\n\r\n"
                                    b"This desk uses HTTPS. Open it with https:// instead.\n")
                    return self.shutdown_request(request)
                request = self.identity.context().wrap_socket(request, server_side=True)
                request.settimeout(None)
            except (OSError, ValueError):
                return self.shutdown_request(request)
        super().process_request_thread(request, address)
