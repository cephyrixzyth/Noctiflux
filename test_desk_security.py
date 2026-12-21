import importlib.util
import json
import os
import re
import socket
import ssl
import threading
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection, HTTPSConnection
from ipaddress import ip_network
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlencode

import app
import auth
import desk_claim
import desk_gate
import desk_tls
import desk_visits
import forms_recovery
import forms_security

PASSWORD = "desk fixture password"


class DeskCase(unittest.TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.object(app, "DATA", self.data))
        self.enterContext(patch.dict(os.environ, {"NOCTIFLUX_ADMIN_PASSWORD": "", "OidcAuthority": "",
                                                  "NOCTIFLUX_CLAIM_KEY": "", "NOCTIFLUX_UNCLAIMED": ""}))
        self.enterContext(patch.dict(forms_security.attempts, clear=True))
        app.setup()
        self.identity = None

    def serve(self):
        self.server = desk_tls.DeskServer(("127.0.0.1", 0), app.Handler)
        self.server.identity = self.identity
        self.enterContext(patch.object(app, "PORT", self.server.server_port))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def call(self, method, path, *, form=None, document=None, cookie="", tls=None, **headers):
        headers = {name.replace("_", "-"): value for name, value in headers.items()}
        body = None
        if form is not None:
            headers["Content-Type"], body = "application/x-www-form-urlencoded", urlencode(form)
        if document is not None:
            headers["Content-Type"], body = "application/json", json.dumps(document)
        if cookie:
            headers["Cookie"] = cookie
        port = self.server.server_port
        client = HTTPSConnection("127.0.0.1", port, timeout=10, context=tls) if tls else HTTPConnection("127.0.0.1", port, timeout=10)
        with closing(client):
            client.request(method, path, body, headers)
            reply = client.getresponse()
            return reply.status, reply.headers, reply.read().decode(errors="replace")

    def account(self, name="owner", role="admin", **options):
        with closing(app.db()) as con, con:
            auth.account(con, name, PASSWORD, role, **options)

    def sign_in(self, name="owner", password=PASSWORD, **headers):
        return self.call("POST", "/login", form={"user": name, "password": password}, **headers)


class ClaimTests(DeskCase):
    remote = {"X_Forwarded_For": "203.0.113.9"}

    def test_a_visitor_from_elsewhere_must_claim_an_unowned_desk(self):
        self.serve()
        self.assertEqual(self.call("GET", "/api")[0], 200)
        self.assertEqual(self.call("GET", "/api", **self.remote)[0], 401)
        status, _, body = self.call("GET", "/", **self.remote)
        self.assertEqual(status, 200)
        self.assertIn("Claim this desk", body)
        self.assertNotIn(desk_claim.key(), body)
        form = {"key": "wrong", "user": "chosen", "password": PASSWORD}
        self.assertEqual(self.call("POST", "/claim", form=form, **self.remote)[0], 401)
        form["key"] = desk_claim.key().lower().replace("-", " ")
        weak = self.call("POST", "/claim", form=form | {"password": "short"}, **self.remote)
        self.assertEqual(weak[0], 400)
        self.assertEqual(self.call("GET", "/api")[0], 200)
        status, headers, _ = self.call("POST", "/claim", form=form, **self.remote)
        self.assertEqual(status, 303)
        cookie = headers["Set-Cookie"].split(";")[0]
        self.assertEqual(json.loads(self.call("GET", "/api", cookie=cookie, **self.remote)[2])["role"], "admin")
        self.assertEqual(self.call("GET", "/api")[0], 401)
        self.assertEqual(self.call("POST", "/claim", form=form | {"user": "second"}, **self.remote)[0], 404)

    def test_wrong_keys_pause_the_caller(self):
        self.serve()
        form = {"key": "wrong", "user": "chosen", "password": PASSWORD}
        for _ in range(10):
            self.assertEqual(self.call("POST", "/claim", form=form)[0], 401)
        self.assertEqual(self.call("POST", "/claim", form=form | {"key": desk_claim.key()})[0], 429)

    def test_the_key_can_be_chosen_or_the_check_switched_off(self):
        self.serve()
        with patch.dict(os.environ, {"NOCTIFLUX_CLAIM_KEY": "abc"}), self.assertRaises(ValueError):
            desk_claim.key()
        with patch.dict(os.environ, {"NOCTIFLUX_CLAIM_KEY": "my own key 42"}):
            self.assertEqual(self.call("POST", "/claim", form={"key": "MY-OWN-KEY-42", "user": "me",
                                                               "password": PASSWORD}, **self.remote)[0], 303)
        with closing(app.db()) as con, con:
            con.execute("DELETE FROM users")
        with patch.dict(os.environ, {"NOCTIFLUX_UNCLAIMED": "open"}):
            self.assertEqual(self.call("GET", "/api", **self.remote)[0], 200)

    def test_the_key_is_announced_only_while_unowned(self):
        with closing(app.db()) as con, patch("builtins.print") as output:
            desk_claim.announce(con)
            self.assertIn(desk_claim.key(), output.call_args.args[0])
            with con:
                auth.account(con, "owner", PASSWORD, "admin")
            output.reset_mock()
            desk_claim.announce(con)
            output.assert_not_called()


class SignInTests(DeskCase):
    def test_known_and_unknown_names_answer_alike(self):
        self.account()
        self.serve()
        answers = {name: [self.sign_in(name, "wrong password") for _ in range(11)] for name in ("owner", "nobody")}
        for first, second in zip(*answers.values()):
            self.assertEqual((first[0], first[2]), (second[0], second[2]))
        owner = answers["owner"]
        self.assertNotIn("more failed", owner[5][2])
        self.assertIn("3 more failed tries will pause sign-in for 20 minutes", owner[6][2])
        self.assertIn("1 more failed try ", owner[8][2])
        self.assertIn("now paused for 20 minutes", owner[9][2])
        self.assertEqual((owner[10][0], int(owner[10][1]["Retry-After"]) > 1100), (429, True))

    def test_one_address_cannot_guess_across_many_names(self):
        self.account()
        self.serve()
        for number in range(50):
            self.assertEqual(self.sign_in(f"guess-{number}", "wrong password")[0], 401)
        self.assertEqual(self.sign_in()[0], 429)
        with patch.object(desk_gate, "RELAYS", (ip_network("127.0.0.0/8"),)):
            self.assertEqual(self.sign_in(X_Forwarded_For="198.51.100.4")[0], 303)

    def test_the_failure_table_stays_bounded(self):
        with patch.object(forms_security, "TRACKED", 50):
            options = {"maxAttempts": 1, "lockoutMinutes": 5}
            forms_security.finish("paused", False, options)
            for number in range(200):
                forms_security.finish(number, False, {"maxAttempts": 9, "lockoutMinutes": 5})
            self.assertLessEqual(len(forms_security.attempts), 50)
            self.assertTrue(forms_security.retry_after("paused"))

    def test_reset_mail_is_limited_per_recipient(self):
        with closing(app.db()) as con:
            allowed = [forms_recovery.may_request(con, "Owner@example.test", "192.0.2.1") for _ in range(4)]
            self.assertEqual(allowed, [True, True, True, False])
            self.assertFalse(forms_recovery.may_request(con, "owner@EXAMPLE.test", "192.0.2.2"))
            self.assertTrue(forms_recovery.may_request(con, "other@example.test", "192.0.2.2"))


class DeviceTests(DeskCase):
    def test_devices_are_listed_and_signed_out(self):
        self.account()
        self.account("reader", "viewer")
        self.serve()
        agents = {"laptop": "Mozilla/5.0 (Windows NT 10.0) Gecko/20100101 Firefox/140.0",
                  "phone": "Mozilla/5.0 (iPhone; CPU iPhone OS 19_0 like Mac OS X) Version/19.0 Safari/604.1", "script": "curl/8"}
        cookies = {name: self.sign_in("reader", User_Agent=agent)[1]["Set-Cookie"].split(";")[0]
                   for name, agent in agents.items()}
        owner = self.sign_in()[1]["Set-Cookie"].split(";")[0]
        listed = json.loads(self.call("GET", "/my-devices", cookie=cookies["laptop"],
                                      User_Agent=agents["laptop"])[2])
        self.assertEqual({row["device"]: row["current"] for row in listed},
                         {"Firefox on Windows": True, "Safari on iPhone": False, "Another client": False})
        phone = next(row["id"] for row in listed if "iPhone" in row["device"])
        # Another account cannot end it, even with the right id.
        self.assertEqual(self.call("POST", "/my-devices", document={"end": phone}, cookie=owner)[0], 400)
        self.assertEqual(self.call("POST", "/my-devices", document={"end": phone}, cookie=cookies["laptop"])[0], 201)
        self.assertEqual(self.call("GET", "/api", cookie=cookies["phone"])[0], 401)
        self.assertEqual(self.call("GET", "/api", cookie=cookies["script"])[0], 200)
        self.assertEqual(self.call("POST", "/my-devices", document={"end": "others"}, cookie=cookies["laptop"])[0], 201)
        self.assertEqual(self.call("GET", "/api", cookie=cookies["script"])[0], 401)
        self.assertEqual(self.call("GET", "/api", cookie=cookies["laptop"])[0], 200)
        self.assertEqual(self.call("GET", "/api", cookie=owner)[0], 200)

    def test_a_sign_in_ends_at_its_age_limit_despite_renewal(self):
        self.account()
        self.serve()
        cookie = self.sign_in()[1]["Set-Cookie"].split(";")[0]
        with closing(app.db()) as con, con:
            con.execute("UPDATE desk_visits SET opened=opened-?", (desk_visits.LONGEST - 60,))
        self.assertEqual(self.call("GET", "/api", cookie=cookie)[0], 200)
        with closing(app.db()) as con, con:
            con.execute("UPDATE desk_visits SET opened=opened-61")
        self.assertEqual(self.call("GET", "/api", cookie=cookie)[0], 401)


class GateTests(DeskCase):
    def test_forwarding_headers_count_only_from_a_relay(self):
        self.account()
        self.serve()

        def recorded(**headers):
            self.sign_in(**headers)
            with closing(app.db()) as con:
                return con.execute("SELECT ip FROM audit_events WHERE action='Signed in' ORDER BY id DESC").fetchone()[0]

        self.assertEqual(recorded(X_Forwarded_For="198.51.100.7"), "127.0.0.1")
        with patch.object(desk_gate, "RELAYS", desk_gate.read_relays("127.0.0.1, 10.0.0.0/8")):
            self.assertEqual(recorded(X_Forwarded_For="198.51.100.7"), "198.51.100.7")
            self.assertEqual(recorded(X_Forwarded_For="6.6.6.6, 198.51.100.7, 10.1.1.1"), "198.51.100.7")
            self.assertEqual(recorded(X_Forwarded_For="[2001:db8::5]:443"), "2001:db8::5")
            self.assertEqual(recorded(X_Forwarded_For="6.6.6.6, unknown"), "127.0.0.1")

    def test_configured_origins_are_accepted_with_secure_cookies(self):
        self.account()
        self.serve()
        self.assertEqual(self.call("GET", "/", Host="desk.example")[0], 403)
        with patch.object(desk_gate, "ORIGINS", desk_gate.read_origins("https://Desk.example:443/")):
            self.assertEqual(self.call("GET", "/", Host="desk.example")[0], 200)
            self.assertEqual(self.call("GET", "/", Host="desk.example", Origin="http://desk.example")[0], 403)
            status, headers, _ = self.sign_in(Host="desk.example", Origin="https://desk.example")
            self.assertEqual(status, 303)
            self.assertIn("; Secure", headers["Set-Cookie"])
        self.assertNotIn("Secure", self.sign_in()[1]["Set-Cookie"])
        for value in ("desk.example", "ftp://desk.example", "https://user@desk.example", "https://desk.example/path"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                desk_gate.read_origins(value)

    def test_every_answer_is_protected_and_pages_run_only_their_own_scripts(self):
        with closing(app.db()) as con, con:
            con.execute("INSERT INTO public_api_settings VALUES(1,1,'fixture-token-for-the-api')")
        self.serve()
        self.assertEqual(self.call("GET", "/api/help")[0], 200)
        for path in ("/", "/blueprints/editor", "/desk.js", "/api", "/missing", "/api/help"):
            with self.subTest(path=path):
                _, headers, body = self.call("GET", path)
                policy = headers["Content-Security-Policy"]
                self.assertIn("frame-ancestors 'none'", policy)
                self.assertEqual(len(headers.get_all("Content-Security-Policy")), 1)
                self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
                self.assertNotIn("'unsafe-inline'", policy.partition("script-src")[2].partition(";")[0])
                if headers["Content-Type"].startswith("text/html") and path != "/missing":
                    self.assertEqual(policy.count("'sha256-"), len(re.findall(r"<script(?: type=\"module\")?>", body)))
                    self.assertIsNone(re.search(r"<[^>]+\son[a-z]+=", body.partition("<script>")[0]))
        self.assertNotIn("Strict-Transport-Security", headers)
        self.assertEqual(self.call("GET", "/forgot-password")[1].get_all("Referrer-Policy"), ["no-referrer"])


@unittest.skipUnless(importlib.util.find_spec("cryptography"), "Requires cryptography")
class DeskTLSTests(DeskCase):
    def trusting(self):
        from cryptography.hazmat.primitives.serialization import Encoding, pkcs12

        _, certificate, _ = pkcs12.load_key_and_certificates((self.data / desk_tls.MADE).read_bytes(), None)
        return ssl.create_default_context(cadata=certificate.public_bytes(Encoding.PEM).decode())

    def test_the_desk_serves_https_with_its_own_certificate(self):
        self.account()
        with patch.object(desk_gate, "ORIGINS", desk_gate.read_origins("https://desk.example:8787")):
            self.identity = desk_tls.Identity(self.data)
            self.assertIn("desk.example", desk_tls.hosts())
        self.assertEqual((self.data / desk_tls.MADE).stat().st_mode & 0o077, 0)
        self.serve()
        trusted = self.trusting()
        status, headers, _ = self.call("POST", "/login", form={"user": "owner", "password": PASSWORD}, tls=trusted,
                                       Origin=f"https://127.0.0.1:{self.server.server_port}")
        self.assertEqual(status, 303)
        self.assertIn("; Secure", headers["Set-Cookie"])
        status, _, body = self.call("GET", "/")
        self.assertEqual(status, 400)
        self.assertIn("https://", body)

    def test_a_silent_client_does_not_block_others(self):
        self.identity = desk_tls.Identity(self.data)
        self.serve()
        with socket.create_connection(("127.0.0.1", self.server.server_port)):
            self.assertEqual(self.call("GET", "/", tls=self.trusting())[0], 200)

    def test_certificates_are_kept_renewed_and_replaced(self):
        made = self.data / desk_tls.MADE
        desk_tls.Identity(self.data)
        first = made.read_bytes()
        desk_tls.Identity(self.data)
        self.assertEqual(made.read_bytes(), first)
        old = datetime.now(timezone.utc) - desk_tls.LIFE + timedelta(days=29)
        made.write_bytes(desk_tls.make(desk_tls.hosts(), old))
        identity = desk_tls.Identity(self.data)
        self.assertTrue(desk_tls.usable(made.read_bytes(), desk_tls.hosts()))
        with patch.object(desk_gate, "ORIGINS", desk_gate.read_origins("https://added.example")):
            self.assertFalse(desk_tls.usable(made.read_bytes(), desk_tls.hosts()))
        supplied, context = self.data / desk_tls.SUPPLIED, identity.context()
        with patch.object(desk_tls, "RECHECK", 0):
            supplied.write_bytes(b"partial")
            self.assertIs(identity.context(), context)
            supplied.write_bytes(desk_tls.make(["desk.example"]))
            self.assertIsNot(identity.context(), context)
        supplied.write_bytes(b"broken")
        with self.assertRaisesRegex(ValueError, "desk TLS identity"):
            desk_tls.Identity(self.data)


if __name__ == "__main__":
    unittest.main()
