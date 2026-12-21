import http.client
import os
import socket
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import app
import drop


class FileDropPortTests(unittest.TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(app, "DATA", self.data))
        self.enterContext(patch.dict(os.environ, NOCTIFLUX_LISTEN="127.0.0.1",
                                     NOCTIFLUX_DROP_PUBLIC_ORIGIN="", NOCTIFLUX_DROP_PORT="0"))
        self.docker = self.enterContext(patch("drop.native_media.in_docker", return_value=False))
        app.setup()

    def listener(self):
        portal = drop.start(app.db, self.data, threading.Event())
        self.addCleanup(portal.server_close)
        self.addCleanup(portal.shutdown)
        return portal

    def status(self, port):
        with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=3)) as client:
            client.request("GET", "/")
            reply = client.getresponse()
            reply.read()
            return reply.status

    def test_rebind_conflict_and_restart(self):
        portal = self.listener()
        previous = portal.server_port
        settings = {"action": "general", "enabled": False, "session_minutes": 45}
        with closing(app.db()) as con, socket.socket() as occupied:
            occupied.bind(("127.0.0.1", 0))
            occupied.listen()
            target = occupied.getsockname()[1]
            with self.assertRaisesRegex(ValueError, f"Could not listen on FileDrop port {target}"):
                portal.configure(con, {**settings, "custom_port": target})
            saved = drop.admin_snapshot(con, portal=portal)
            self.assertEqual(saved["port"], previous)
            self.assertIsNone(saved["accounts"]["policy"]["custom_port"])
            self.assertEqual(saved["accounts"]["policy"]["session_minutes"], 30)
            self.assertEqual(self.status(previous), 200)

        with closing(app.db()) as con:
            portal.configure(con, {**settings, "enabled": True, "custom_port": target})
            self.assertEqual(portal.server_port, target)
            self.assertEqual(drop.admin_snapshot(con, portal=portal)["accounts"]["policy"]["custom_port"], target)
            self.assertEqual(self.status(target), 200)
            with self.assertRaises(OSError):
                self.status(previous)
            portal.shutdown()
            portal.server_close()
            restarted = self.listener()
            self.assertEqual(restarted.server_port, target)
            restarted.configure(con, {**settings, "enabled": True, "custom_port": None})
            self.assertNotEqual(restarted.server_port, target)
            self.assertEqual(self.status(restarted.server_port), 200)

    def test_container_uses_launch_port_and_exposes_read_only_setting(self):
        self.docker.return_value = True
        with patch.dict(os.environ, NOCTIFLUX_DROP_PUBLIC_ORIGIN="https://portal.invalid"), closing(app.db()) as con:
            portal = self.listener()
            saved = drop.admin_snapshot(con, portal=portal)
            self.assertTrue(saved["portLocked"])
            self.assertEqual(saved["origin"], "https://portal.invalid")
            body = {"action": "general", "enabled": True, "session_minutes": 45}
            with self.assertRaisesRegex(ValueError, "NOCTIFLUX_DROP_PORT"):
                portal.configure(con, {**body, "custom_port": 19201})
            portal.configure(con, body)
            self.assertEqual(drop.admin_snapshot(con, portal=portal)["accounts"]["policy"]["session_minutes"], 45)
