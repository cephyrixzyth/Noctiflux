import http.client
import importlib.util
import json
import os
from pathlib import Path
import socket
import ssl
import tempfile
import threading
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import app
import backup
import drop
import drop_tls


@unittest.skipUnless(importlib.util.find_spec("cryptography"), "Requires FileDrop TLS support")
class FileDropTLSTests(unittest.TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(app, "DATA", self.data))
        self.enterContext(patch.dict(os.environ, HELLFILES_DROP_PORT="0", HELLFILES_LISTEN="127.0.0.1",
                                     HELLFILES_DROP_PUBLIC_ORIGIN=""))
        self.docker = self.enterContext(patch("drop.native_media.in_docker", return_value=False))
        self.enterContext(patch("drop_accounts.urlopen", side_effect=OSError))
        app.setup()
        with closing(app.db()) as con, con:
            con.execute("UPDATE drop_policy SET required=1,initial_tokens=2")

    def listener(self):
        portal = drop.start(app.db, self.data, threading.Event())
        self.addCleanup(portal.server_close)
        self.addCleanup(portal.shutdown)
        return portal

    def request(self, portal, path, *, context=None, payload=None, headers=None):
        with closing(http.client.HTTPSConnection("127.0.0.1", portal.server_port, context=context, timeout=3)
                     if context else http.client.HTTPConnection("127.0.0.1", portal.server_port, timeout=3)) as client:
            body = json.dumps(payload) if payload else None
            client.request("POST" if payload else "GET", path, body, headers or {})
            response = client.getresponse()
            return response.status, dict(response.getheaders()), response.read()

    def test_supplied_identity_enables_https_and_secure_account_cookies(self):
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.hazmat.primitives.serialization import pkcs12
        from ipaddress import ip_address

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "Installed FileDrop identity")])
        now = datetime.now(timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).serial_number(17)
                .public_key(key.public_key()).not_valid_before(now-timedelta(days=1))
                .not_valid_after(now+timedelta(days=1)).add_extension(
                    x509.SubjectAlternativeName([x509.IPAddress(ip_address("127.0.0.1"))]), critical=False)
                .sign(key, hashes.SHA256()))
        contents = pkcs12.serialize_key_and_certificates(b"fixture", key, cert, None, serialization.NoEncryption())
        pfx = self.data / drop_tls.CERTIFICATE
        pfx.parent.mkdir()
        pfx.write_bytes(contents)
        trust = ssl.create_default_context(cadata=cert.public_bytes(serialization.Encoding.PEM).decode())
        portal = self.listener()
        origin = f"https://127.0.0.1:{portal.server_port}"
        with closing(socket.create_connection(("127.0.0.1", portal.server_port), timeout=3)):
            status, _, _ = self.request(portal, "/login", context=trust)
            self.assertEqual(status, 200)
        credentials = {"name": "Fixture", "email": "tls-fixture@invalid.test", "password": "TestPassword1"}
        headers = {"Content-Type": "application/json", "Origin": origin}
        status, reply, _ = self.request(portal, "/account/register", context=trust, payload=credentials, headers=headers)
        self.assertEqual(status, 204)
        self.assertIn("; Secure", reply["Set-Cookie"])
        wrong = dict(headers, Origin=origin.replace("https", "http"))
        status, _, _ = self.request(portal, "/account/login", context=trust, payload=credentials, headers=wrong)
        self.assertEqual(status, 403)
        with closing(app.db()) as con:
            self.assertEqual(drop.admin_snapshot(con, portal=portal)["origin"], origin)
            with socket.socket() as spare:
                spare.bind(("127.0.0.1", 0))
                next_port = spare.getsockname()[1]
            portal.configure(con, {"action": "general", "enabled": True, "session_minutes": 30,
                                   "custom_port": next_port})
            self.assertEqual(drop.admin_snapshot(con, portal=portal)["origin"], f"https://127.0.0.1:{next_port}")
        self.assertEqual(self.request(portal, "/login", context=trust)[0], 200)
        self.assertEqual(pfx.read_bytes(), contents)

    def test_container_identity_is_created_once_and_reused(self):
        from cryptography import x509
        from cryptography.hazmat.primitives.serialization import pkcs12

        self.docker.return_value = True
        pfx = self.data / drop_tls.CERTIFICATE
        first = self.listener()
        self.assertEqual(first.scheme, "https")
        saved = pfx.read_bytes()
        key, certificate, _ = pkcs12.load_key_and_certificates(saved, None)
        self.assertEqual(certificate.subject.rfc4514_string(), "CN=Hellfiles")
        self.assertEqual(key.key_size, 2048)
        self.assertEqual(certificate.signature_hash_algorithm.name, "sha256")
        self.assertFalse(certificate.extensions.get_extension_for_class(x509.BasicConstraints).value.ca)
        self.assertEqual(list(pfx.parent.iterdir()), [pfx])
        second = self.listener()
        self.assertEqual(second.scheme, "https")
        self.assertEqual(pfx.read_bytes(), saved)

    def test_full_restore_keeps_the_certificate_private_and_rejects_broken_identities(self):
        destination = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        pfx = self.data / drop_tls.CERTIFICATE
        pfx.parent.mkdir()
        pfx.write_bytes(drop_tls.self_signed())
        archive = destination / "backup.zip"
        backup.backup(self.data, archive)
        restored = destination / "restored"
        backup.restore(archive, restored)
        restored_pfx = restored / drop_tls.CERTIFICATE
        self.assertEqual(restored_pfx.read_bytes(), pfx.read_bytes())
        self.assertEqual(restored_pfx.stat().st_mode & 0o777, 0o600)
        self.assertIsNotNone(drop_tls.context(restored))

        pfx.write_bytes(b"damaged identity")
        damaged = destination / "damaged.zip"
        backup.backup(self.data, damaged)
        rejected = destination / "rejected"
        with self.assertRaisesRegex(ValueError, "Could not load FileDrop TLS identity"):
            backup.restore(damaged, rejected)
        self.assertFalse(rejected.exists())

    def test_http_without_a_certificate_preserves_native_and_proxy_origins(self):
        portal = self.listener()
        self.assertEqual(portal.scheme, "http")
        self.assertEqual(self.request(portal, "/login")[0], 200)
        self.assertFalse((self.data / drop_tls.CERTIFICATE).exists())
        self.docker.return_value = True
        with patch.dict(os.environ, HELLFILES_DROP_PUBLIC_ORIGIN="https://portal.invalid"):
            proxied = self.listener()
            self.assertEqual(proxied.scheme, "http")
            self.assertEqual(self.request(proxied, "/login", headers={"Host": "portal.invalid"})[0], 200)
        self.assertFalse((self.data / drop_tls.CERTIFICATE).exists())

    def test_bad_identity_fails_without_overwriting_it(self):
        pfx = self.data / drop_tls.CERTIFICATE
        pfx.parent.mkdir()
        pfx.write_bytes(b"invalid fixture identity")
        self.docker.return_value = True
        with self.assertRaisesRegex(ValueError, "Could not load FileDrop TLS identity"):
            drop.start(app.db, self.data, threading.Event())
        self.assertEqual(pfx.read_bytes(), b"invalid fixture identity")
