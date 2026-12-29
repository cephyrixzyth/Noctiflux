from contextlib import closing
import json
from pathlib import Path
import re
import socket
import struct
import tempfile
from threading import Event, Thread
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import app
import credential_store
import libraries
import monitoring
import mqtt_client

ADMIN = ("Ann", "admin"), "::1"


class Broker:
    """The other side of an MQTT connection: remembers what is published and passes on what a test sends."""

    def __init__(self, test, code=0):
        self.code, self.published, self.names, self.wills, self.open, self.topics = code, [], [], [], None, []
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        test.addCleanup(self.listener.close)
        Thread(target=self.listen, daemon=True).start()

    def listen(self):
        while True:
            try:
                link, _ = self.listener.accept()
            except OSError:
                return
            Thread(target=self.serve, args=(link,), daemon=True).start()

    def serve(self, link):
        reader = link.makefile("rb")
        with link:
            while head := reader.read(1):
                length = shift = 0
                while True:
                    digit = reader.read(1)[0]
                    length |= (digit & 127) << shift
                    shift += 7
                    if digit < 128:
                        break
                body = reader.read(length)
                kind = head[0] >> 4
                if kind == 1:
                    parts, at = [], 10
                    while at < len(body):
                        size = struct.unpack("!H", body[at:at + 2])[0]
                        parts.append(body[at + 2:at + 2 + size].decode())
                        at += 2 + size
                    self.names.append(parts)
                    link.sendall(bytes([0x20, 2, 0, self.code]))
                elif kind == 3:
                    size = struct.unpack("!H", body[:2])[0]
                    self.published.append((body[2:2 + size].decode(), body[2 + size:].decode(), head[0] & 1))
                elif kind == 8:
                    self.open = link
                    self.topics.append(body)
                    link.sendall(bytes([0x90, 3, 0, 1, 0]))
                elif kind == 14:
                    return

    def say(self, topic, message):
        self.open.sendall(mqtt_client.packet(0x30, mqtt_client.text(topic) + message.encode()))

    def last(self, ending):
        return next((message for topic, message, _ in reversed(self.published) if topic.endswith(ending)), None)


def until(check):
    for _ in range(100):
        if check():
            return True
        time.sleep(.05)
    return False


class MonitoringTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(app, "DATA", self.base / "data"))
        app.setup()
        self.db = self.enterContext(closing(app.db()))
        monitoring._figures.clear()
        monitoring._state.clear()

    def scrape(self, authorization=None):
        answers = []
        handler = SimpleNamespace(headers={"Authorization": authorization} if authorization else {},
                                  send_error=lambda code: answers.append((code, "")),
                                  reply=lambda body, kind, code=200, headers=None: answers.append((code, body.decode())))
        monitoring.serve(handler, self.db, app.DATA)
        return answers[0]

    def settings(self, port, **values):
        return {"action": "mqtt", "enabled": True, "host": "127.0.0.1", "port": port, "tls": False, "user": "nocti", "password": "secret",
                "prefix": "homeassistant", "name": "Server", "control": True, **values}

    def test_prometheus_needs_the_token(self):
        self.assertEqual(self.scrape("Bearer x")[0], 404)
        with self.db:
            for name in ('Fi"lms', "Shows"):
                (self.base / name[-3:]).mkdir()
                libraries.create(self.db, {"name": name, "path": str(self.base / name[-3:]), "flow": self.db.execute("SELECT id FROM flows").fetchone()[0]})
        token = monitoring.act(self.db, {"action": "token"}, *ADMIN)["token"]
        self.assertNotIn(token, json.dumps(monitoring.details(self.db)))
        for wrong in (None, "Bearer", "Bearer x", "Basic " + token):
            self.assertEqual(self.scrape(wrong)[0], 401)
        code, text = self.scrape("Bearer " + token)
        self.assertEqual(code, 200)
        self.assertIn('noctiflux_files{state="waiting"} 0\n', text)
        self.assertRegex(text, r'noctiflux_library_free_bytes\{library="Fi\\"lms"\} \d+\n')
        for line in text.splitlines():
            self.assertRegex(line, r'^(# (HELP|TYPE) noctiflux_\w+ .+|noctiflux_\w+(\{\w+="([^"\\]|\\.)*"\})? -?\d+)$')
        monitoring.act(self.db, {"action": "token"}, *ADMIN)
        self.assertEqual(self.scrape("Bearer " + token)[0], 401)
        monitoring.act(self.db, {"action": "no-token"}, *ADMIN)
        self.assertEqual(self.scrape("Bearer " + token)[0], 404)

    def test_home_assistant_shows_and_controls_the_server(self):
        broker, stop, awake = Broker(self), Event(), Event()
        monitoring.act(self.db, self.settings(broker.port), *ADMIN)
        config = credential_store.load(self.db, monitoring.TABLE, "mqtt")
        raw = self.db.execute("SELECT document FROM monitoring_settings").fetchone()[0]
        self.assertNotIn('"secret"', raw)
        thread = Thread(target=monitoring.session, args=(app.db, app.DATA, config, awake.set, stop))
        thread.start()
        try:
            self.assertTrue(until(lambda: broker.last("/state")))
            described = json.loads(broker.last("/config"))
            self.assertEqual(broker.names[-1], [config["device"], config["base"] + "/status", "offline", "nocti", "secret"])
            self.assertEqual(described["components"]["processing"]["command_topic"], config["base"] + "/processing/set")
            self.assertEqual(broker.last("/status"), "online")
            state = json.loads(broker.last("/state"))
            for values in described["components"].values():
                if "value_template" in values:
                    self.assertIn(re.search(r"value_json\.(\w+)", values["value_template"])[1], state)
            self.assertEqual(state["processing"], "ON")
            broker.say(config["base"] + "/processing/set", "OFF")
            self.assertTrue(until(lambda: json.loads(broker.last("/state"))["processing"] == "OFF"))
            self.assertTrue(awake.is_set() and monitoring.is_paused(self.db))
            count = len(broker.published)
            broker.say("homeassistant/status", "online")
            self.assertTrue(until(lambda: len(broker.published) >= count + 3))
        finally:
            stop.set()
            thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertTrue(until(lambda: broker.last("/status") == "offline"))
        monitoring.act(self.db, self.settings(broker.port, enabled=False, password=""), *ADMIN)
        self.assertTrue(until(lambda: broker.last("/config") == ""))
        self.assertTrue(monitoring.details(self.db)["mqtt"]["has_password"])

    def test_the_switch_is_only_there_when_allowed(self):
        _, config = monitoring.read_mqtt(self.db, self.settings(1, control=False))
        parts = monitoring.discovery(config)["components"]
        self.assertEqual((parts["processing"], parts["active"]["name"]), ({"platform": "switch"}, "Processing"))

    def test_problems_are_explained(self):
        with self.assertRaisesRegex(ValueError, "user name or password is wrong"):
            monitoring.act(self.db, self.settings(Broker(self, code=4).port), *ADMIN)
        with socket.create_server(("127.0.0.1", 0)) as listener:
            port = listener.getsockname()[1]
        with self.assertRaisesRegex(ValueError, "Could not connect"):
            monitoring.act(self.db, self.settings(port), *ADMIN)
        for values in ({"host": ""}, {"host": "mqtt://x"}, {"port": 0}, {"prefix": "a/#"}, {"tls": 1}, {"name": " "}):
            with self.subTest(values), self.assertRaises(ValueError):
                monitoring.act(self.db, {**self.settings(1), **values}, *ADMIN)
        self.assertFalse(monitoring.details(self.db)["mqtt"]["enabled"])

    def test_a_password_stays_with_its_broker(self):
        monitoring.act(self.db, self.settings(1, enabled=False), *ADMIN)
        self.assertEqual(monitoring.read_mqtt(self.db, self.settings(1, password=""))[1]["password"], "secret")
        self.assertEqual(monitoring.read_mqtt(self.db, self.settings(1, password="", host="other"))[1]["password"], "")

    def test_long_messages(self):
        for length in (0, 127, 128, 20000):
            self.assertEqual(len(mqtt_client.packet(0x30, b"x" * length)), length + 1 + (1 if length < 128 else 2 if length < 16384 else 3))


if __name__ == "__main__":
    unittest.main()
