"""Two-step sign-in, recovery codes and passkeys, against a running desk."""
import base64
from contextlib import closing
import hashlib
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from threading import Thread
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

import app
import auth
import forms_security
import passkeys
import two_step

PASSWORD = "local fixture password"
FORM = {"Content-Type": "application/x-www-form-urlencoded"}


class Device:
    """An authenticator with one passkey."""

    def __init__(self, origin, host="localhost"):
        self.key, self.id, self.origin, self.host, self.uses = ec.generate_private_key(ec.SECP256R1()), b"i" * 20, origin, host, 0

    def client(self, kind, challenge):
        return json.dumps({"type": kind, "challenge": challenge, "origin": self.origin, "crossOrigin": False}).encode()

    def data(self, flags):
        self.uses += 1
        return hashlib.sha256(self.host.encode()).digest() + bytes([flags]) + self.uses.to_bytes(4, "big")

    def create(self, offer, flags=0x45):
        public = self.key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        raw = self.data(flags) + bytes(16) + len(self.id).to_bytes(2, "big") + self.id
        return {"action": "add-passkey", "id": passkeys.pack(self.id), "client": passkeys.pack(self.client("webauthn.create", offer["challenge"])),
                "device": passkeys.pack(raw), "key": passkeys.pack(public), "handle": offer["handle"], "label": "Test key"}

    def sign(self, challenge, flags=5):
        client, raw = self.client("webauthn.get", challenge), self.data(flags)
        signature = self.key.sign(raw + hashlib.sha256(client).digest(), ec.ECDSA(hashes.SHA256()))
        return {"passkey": passkeys.pack(self.id), "passkey_client": passkeys.pack(client),
                "passkey_device": passkeys.pack(raw), "passkey_signature": passkeys.pack(signature)}


class TwoStep(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        for change in (patch.object(app, "DATA", Path(directory.name)),
                       patch.dict(auth.os.environ, {"NOCTIFLUX_ADMIN_PASSWORD": "", "OidcAuthority": ""})):
            change.start()
            self.addCleanup(change.stop)
        if app.external_db is None:
            app.setup()
        forms_security.attempts.clear()
        with closing(app.db()) as con, con:
            auth.account(con, "owner", PASSWORD, "admin")
            auth.account(con, "Ann", PASSWORD, "viewer")
            # A PostgreSQL database outlives one test.
            for table, _ in two_step.STORAGE_SCHEMAS:
                con.execute(f"DELETE FROM {table}")
        server = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        self.port = server.server_port
        ports = patch.object(app, "PORT", self.port)
        ports.start()
        self.addCleanup(ports.stop)
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.origin = f"http://localhost:{self.port}"

    def ask(self, method, path, body=None, cookie=None):
        connection = HTTPConnection("127.0.0.1", self.port, timeout=20)
        headers = {"Host": f"localhost:{self.port}", "Origin": self.origin, **({"Cookie": cookie} if cookie else {})}
        if isinstance(body, dict):
            body, headers = json.dumps(body), {**headers, "Content-Type": "application/json"}
        elif body:
            headers.update(FORM)
        connection.request(method, path, body, headers)
        response = connection.getresponse()
        text = response.read().decode()
        connection.close()
        return response.status, response.headers, text

    def sign_in(self, **fields):
        status, headers, text = self.ask("POST", "/login", urlencode(fields))
        cookie = headers.get("Set-Cookie", "").partition(";")[0]
        note = re.search(r'name="second_step" value="([^"]+)"', text)
        return status, cookie, note and note[1], text

    def act(self, cookie, **body):
        status, _, text = self.ask("POST", "/two-step", body, cookie)
        return status, json.loads(text) if text.startswith("{") else text

    def turn_on(self, name="Ann"):
        _, cookie, _, _ = self.sign_in(user=name, password=PASSWORD)
        status, started = self.act(cookie, action="begin", password=PASSWORD)
        self.assertEqual(status, 200, started)
        secret = started["key"].replace(" ", "")
        step = int(time.time() // 30)
        status, done = self.act(cookie, action="confirm", code=two_step.code_at(secret, step - 1))
        self.assertEqual((status, done["on"], len(done["codes"])), (200, True, 10), done)
        return cookie, secret, done["codes"]

    def test_codes_match_the_published_examples(self):
        secret = base64.b32encode(b"12345678901234567890").decode()
        for moment, code in ((59, "287082"), (1111111109, "081804"), (20000000000, "353130")):
            self.assertEqual(two_step.code_at(secret, moment // 30), code)

    def test_password_alone_is_not_enough_and_a_code_works_once(self):
        cookie, secret, codes = self.turn_on()
        with closing(app.db()) as con:
            self.assertNotIn(secret, str(con.execute("SELECT config FROM sign_in_codes").fetchall()))
        status, signed, note, text = self.sign_in(user="Ann", password=PASSWORD)
        self.assertEqual((status, signed, bool(note)), (200, "", True))
        self.assertIn("form-action 'self'", self.ask("POST", "/login", urlencode(dict(user="Ann", password=PASSWORD)))[1]["Content-Security-Policy"])
        code = two_step.code_at(secret, int(time.time() // 30))
        self.assertEqual(self.sign_in(second_step=note + "0", code=code)[0], 401)
        self.assertEqual(self.sign_in(second_step=note, code="000000x")[0], 401)
        status, signed, _, _ = self.sign_in(second_step=note, code=code[:3] + " " + code[3:])
        self.assertEqual(status, 303)
        self.assertEqual(self.ask("GET", "/two-step", cookie=signed)[0], 200)
        self.assertEqual(self.sign_in(second_step=note, code=code)[0], 401)
        self.assertEqual(self.sign_in(second_step=note, code=codes[0].lower())[0], 303)
        self.assertEqual(self.sign_in(second_step=note, code=codes[0])[0], 401)
        self.assertEqual(json.loads(self.ask("GET", "/two-step", cookie=cookie)[2])["recovery"], 9)
        # Somebody else's account is not affected.
        self.assertEqual(self.sign_in(user="owner", password=PASSWORD)[0], 303)
        with closing(app.db()) as con:
            history = str(con.execute("SELECT * FROM audit_events").fetchall())
        self.assertIn("Signed in with a recovery code", history)
        self.assertIn("Sign-in code failed", history)

    def test_guessing_is_paused_and_does_not_reset_with_the_password(self):
        _, secret, codes = self.turn_on()
        for turn in range(5):
            _, _, note, _ = self.sign_in(user="Ann", password=PASSWORD)
            status, _, _, text = self.sign_in(second_step=note, code="12345z")
            self.assertEqual(status, 401)
        self.assertIn("paused", text)
        _, _, note, _ = self.sign_in(user="Ann", password=PASSWORD)
        self.assertEqual(self.sign_in(second_step=note, code=codes[0])[0], 429)

    def test_a_new_password_or_time_ends_the_second_step(self):
        _, secret, codes = self.turn_on()
        _, _, note, _ = self.sign_in(user="Ann", password=PASSWORD)
        with closing(app.db()) as con, con:
            self.assertEqual(two_step.read_note(con, note, auth.credentials, time.time()), "Ann")
            self.assertIsNone(two_step.read_note(con, note, auth.credentials, time.time() + 301))
            auth.replace_password(con, "Ann", auth.new_password("another fixture password"))
        self.assertEqual(self.sign_in(second_step=note, code=codes[0])[0], 401)
        self.assertTrue(self.sign_in(user="Ann", password="another fixture password")[2])

    def test_changes_ask_for_the_password_and_a_new_phone_replaces_the_old_after_confirming(self):
        cookie, secret, codes = self.turn_on()
        for action in ("begin", "codes", "off", "passkey"):
            self.assertEqual(self.act(cookie, action=action, password="wrong password here")[0], 400)
        status, started = self.act(cookie, action="begin", password=PASSWORD)
        self.assertIn("otpauth://totp/", started["link"])
        self.assertTrue(started["picture"].startswith("data:image/svg+xml"))
        _, _, note, _ = self.sign_in(user="Ann", password=PASSWORD)
        self.assertEqual(self.sign_in(second_step=note, code=two_step.code_at(secret, int(time.time() // 30)))[0], 303)
        self.assertEqual(self.act(cookie, action="off", password=PASSWORD)[1]["on"], False)
        self.assertEqual(self.sign_in(user="Ann", password=PASSWORD)[0], 303)

    def test_renaming_resetting_and_deleting_an_account(self):
        _, secret, codes = self.turn_on()
        _, owner, _, _ = self.sign_in(user="owner", password=PASSWORD)
        def accounts(**body):
            status, _, text = self.ask("POST", "/local-accounts", body, owner)
            self.assertEqual(status, 200, text)
            return {entry["name"]: entry for entry in json.loads(text)["accounts"]}
        self.assertTrue(accounts(action="edit", originalName="Ann", name="Bea")["Bea"]["twoStep"])
        _, _, note, _ = self.sign_in(user="Bea", password=PASSWORD)
        self.assertEqual(self.sign_in(second_step=note, code=codes[1])[0], 303)
        self.assertEqual(self.sign_in(second_step=note, code=two_step.code_at(secret, int(time.time() // 30)))[0], 303)
        self.assertNotIn("twoStep", accounts(action="reset-sign-in", originalName="Bea")["Bea"])
        status, viewer, _, _ = self.sign_in(user="Bea", password=PASSWORD)
        self.assertEqual(status, 303)
        self.assertEqual(self.ask("POST", "/local-accounts", dict(action="reset-sign-in", originalName="owner"), viewer)[0], 403)
        accounts(action="delete", originalName="Bea")
        with closing(app.db()) as con:
            for table, _ in two_step.STORAGE_SCHEMAS:
                self.assertIsNone(con.execute(f"SELECT 1 FROM {table}").fetchone())

    def test_a_passkey_signs_in_without_password_or_code(self):
        self.assertNotIn("passkey", self.ask("GET", "/")[2])
        cookie, _, _ = self.turn_on()
        status, answer = self.act(cookie, action="passkey", password=PASSWORD)
        device = Device(self.origin)
        self.assertEqual(self.act(cookie, **device.create(answer["offer"], flags=0x41))[0], 400)
        _, other, _, _ = self.sign_in(user="owner", password=PASSWORD)
        self.assertEqual(self.act(other, **device.create(answer["offer"]))[0], 400)
        status, added = self.act(cookie, **device.create(answer["offer"]))
        self.assertEqual((status, added["passkeys"][0]["label"]), (200, "Test key"), added)
        self.assertIn('id="passkey"', self.ask("GET", "/")[2])

        def challenge():
            return json.loads(self.ask("GET", "/login/passkey")[2])["challenge"]
        first = device.sign(challenge())
        status, signed, _, _ = self.sign_in(**first)
        self.assertEqual(status, 303)
        self.assertEqual(self.ask("GET", "/two-step", cookie=signed)[0], 200)
        refused = {"replayed": first, "not verified": device.sign(challenge(), flags=1), "own challenge": device.sign(passkeys.pack(b"x.9999999999.y")),
                   "registration challenge": device.sign(answer["offer"]["challenge"])}
        changed = device.sign(challenge())
        refused["changed"] = {**changed, "passkey_signature": device.sign(challenge())["passkey_signature"]}
        refused["elsewhere"] = (thief := Device("http://localhost.example", "localhost.example")).sign(challenge())
        thief.key, stranger = device.key, Device(self.origin)
        stranger.uses = 50
        refused["other key"] = stranger.sign(challenge())
        for reason, fields in refused.items():
            status, got, _, _ = self.sign_in(**fields)
            self.assertEqual((status, got), (401, ""), reason)
        device.uses = 0
        status, _, _, text = self.sign_in(**device.sign(challenge()))
        self.assertIn("copied", text)
        device.uses = 60
        self.assertEqual(self.act(cookie, action="remove-passkey", id=added["passkeys"][0]["id"])[1]["passkeys"], [])
        self.assertEqual(self.sign_in(**device.sign(challenge()))[0], 401)

    def test_addresses_that_cannot_hold_passkeys(self):
        self.assertEqual(passkeys.host_of("https://desk.example:8443"), "desk.example")
        for origin in ("http://desk.example", "http://192.168.1.5:8787", "https://192.168.1.5", "https://[::1]:1"):
            with self.assertRaises(ValueError):
                passkeys.host_of(origin)

    def test_the_command_on_the_server_lets_someone_back_in(self):
        self.turn_on()
        with patch("sys.argv", ["two_step.py", "off", "Ann"]), patch("builtins.print"):
            two_step.main()
        self.assertEqual(self.sign_in(user="Ann", password=PASSWORD)[0], 303)


if __name__ == "__main__":
    unittest.main()
