import http.client
import os
import socket
import threading
import unittest
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch
from urllib.error import URLError
from urllib.request import Request

import outbound_guard


def answers(*addresses, port=80):
    return [(socket.AF_INET6 if ":" in item else socket.AF_INET, socket.SOCK_STREAM, 6, "", (item, port))
            for item in addresses]


class Echo(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.seen.append((self.path, dict(self.headers)))
        target = self.server.redirects.get(self.path)
        self.send_response(302 if target else 200)
        if target:
            self.send_header("Location", target)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


class OutboundGuardTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"NOCTIFLUX_OUTBOUND": "", "NOCTIFLUX_OUTBOUND_ALLOW": "",
                                                  "http_proxy": "", "HTTP_PROXY": "", "no_proxy": "*"}))

    def server(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Echo)
        server.seen, server.redirects = [], {}
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server, f"http://127.0.0.1:{server.server_port}"

    def test_credential_services_are_refused_in_every_spelling(self):
        for address in ("169.254.169.254", "fe80::1", "fe80::1%eth0", "::ffff:169.254.169.254", "64:ff9b::a9fe:a9fe",
                        "64:ff9b:1::a9fe:a9fe", "2002:a9fe:a9fe::1", "::a9fe:a9fe", "::ffff:0:a9fe:a9fe",
                        "100.100.100.200", "168.63.129.16", "192.0.0.192", "fd00:ec2::254", "0.0.0.0", "::", "224.0.0.1"):
            with self.subTest(address=address):
                self.assertFalse(outbound_guard.permitted(address, public=False, exempt=()))

    def test_local_networks_stay_reachable_unless_public_only_is_chosen(self):
        for address in ("127.0.0.1", "::1", "192.168.1.20", "10.0.0.5", "100.64.0.9", "fd12::4"):
            with self.subTest(address=address):
                self.assertTrue(outbound_guard.permitted(address, public=False, exempt=()))
                self.assertFalse(outbound_guard.permitted(address, public=True, exempt=()))
        for address in ("1.1.1.1", "2606:4700:4700::1111", "::ffff:1.1.1.1"):
            self.assertTrue(outbound_guard.permitted(address, public=True, exempt=()))

    def test_exemptions_and_invalid_settings(self):
        with patch("socket.getaddrinfo", return_value=answers("169.254.10.4")):
            with self.assertRaises(outbound_guard.Refused):
                outbound_guard.checked_addresses("camera.example", 80)
            with patch.dict(os.environ, {"NOCTIFLUX_OUTBOUND_ALLOW": "169.254.10.0/24"}):
                self.assertEqual(outbound_guard.checked_addresses("camera.example", 80), ["169.254.10.4"])
            with patch.dict(os.environ, {"NOCTIFLUX_OUTBOUND": "publc"}), self.assertRaises(outbound_guard.Refused):
                outbound_guard.checked_addresses("camera.example", 80)

    def test_connection_uses_the_checked_answer(self):
        server, _ = self.server()
        # The second lookup would point at a metadata service.
        with patch("socket.getaddrinfo", side_effect=[answers("169.254.169.254", "127.0.0.1"),
                                                       answers("127.0.0.1", port=server.server_port)]) as lookup:
            connection = outbound_guard.guard(http.client.HTTPConnection("rebind.example", server.server_port, timeout=5))
            with closing(connection):
                connection.request("GET", "/pinned")
                self.assertEqual(connection.getresponse().status, 200)
        self.assertEqual(lookup.call_args_list[1].args[0], "127.0.0.1")
        self.assertEqual(server.seen[0][1]["Host"], f"rebind.example:{server.server_port}")

    def test_redirects_are_checked_and_drop_credentials_for_other_origins(self):
        first, base = self.server()
        second, other = self.server()
        first.redirects.update({"/away": other + "/landed", "/same": base + "/landed",
                                "/metadata": "http://169.254.169.254/latest", "/file": "file:///etc/hostname"})
        headers = {"Authorization": "Bearer fixture", "X-Api-Key": "fixture", "X-Trace": "kept"}
        for path in ("/away", "/same"):
            outbound_guard.urlopen(Request(base + path, headers=headers), timeout=5).close()
        landed = second.seen[0][1]
        self.assertNotIn("Authorization", landed)
        self.assertNotIn("X-Api-Key", {name.title() for name in landed})
        self.assertEqual(landed["X-Trace"], "kept")
        self.assertEqual(first.seen[-1][1]["Authorization"], "Bearer fixture")
        for path in ("/metadata", "/file"):
            with self.subTest(path=path), self.assertRaises(OSError):
                outbound_guard.urlopen(base + path, timeout=5)

    def test_only_web_addresses_open(self):
        for url in ("file:///etc/hostname", "ftp://127.0.0.1/x", "data:text/plain,x"):
            with self.subTest(url=url), self.assertRaises(URLError):
                outbound_guard.urlopen(url, timeout=5)

    def test_proxied_requests_check_the_target(self):
        server, base = self.server()
        with patch.dict(os.environ, {"http_proxy": base, "no_proxy": ""}):
            outbound_guard.urlopen("http://192.168.7.7/through", timeout=5).close()
            self.assertEqual(server.seen[0][0], "http://192.168.7.7/through")
            with self.assertRaises(OSError):
                outbound_guard.urlopen("http://169.254.169.254/latest", timeout=5)
        self.assertEqual(len(server.seen), 1)


if __name__ == "__main__":
    unittest.main()
