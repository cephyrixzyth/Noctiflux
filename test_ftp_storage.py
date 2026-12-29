"""FTP storage against a small server that knows only what old servers know."""
import io
from pathlib import Path
import posixpath
import socketserver
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch

import storage_clients


class Server(socketserver.StreamRequestHandler):
    def say(self, text):
        self.wfile.write((text + "\r\n").encode())

    def place(self, path):
        return self.server.root / posixpath.normpath(posixpath.join("/", self.folder, path)).lstrip("/")

    def handle(self):
        self.folder, waiting, renamed = "/home", None, None
        self.say("220 ready")
        while line := self.rfile.readline().decode().rstrip("\r\n"):
            command, _, value = line.partition(" ")
            path = self.place(value)
            if command == "USER":
                self.say("331 password")
            elif command == "PASS":
                self.say("230 in" if value == "pw" else "530 no")
            elif command == "PWD":
                self.say(f'257 "{self.folder}"')
            elif command == "TYPE":
                self.say("200 ok")
            elif command == "CWD" and path.is_dir():
                self.folder = "/" + str(path.relative_to(self.server.root))
                self.say("250 ok")
            elif command == "MKD" and not path.exists():
                path.mkdir()
                self.say(f'257 "{value}"')
            elif command == "SIZE" and path.is_file():
                self.say(f"213 {path.stat().st_size}")
            elif command == "MDTM" and path.is_file():
                self.say("213 20260102030405")
            elif command == "DELE" and path.is_file():
                path.unlink()
                self.say("250 ok")
            elif command == "RNFR":
                renamed = path
                self.say("350 go on")
            elif command == "RNTO" and not path.exists():
                renamed.rename(path)
                self.say("250 ok")
            elif command == "EPSV" or command == "PASV":
                waiting = socketserver.TCPServer(("127.0.0.1", 0), None)
                port = waiting.server_address[1]
                # The address in the answer is wrong on purpose, as it often is behind a router.
                self.say(f"227 ok (10,9,8,7,{port // 256},{port % 256})")
            elif command in ("LIST", "RETR", "STOR") and (command != "RETR" or path.is_file()):
                self.say("150 here it comes")
                with waiting, waiting.get_request()[0] as data, data.makefile("rwb") as stream:
                    if command == "LIST":
                        for item in self.place(".").iterdir():
                            mark = "l" if item.is_symlink() else "d" if item.is_dir() else "-"
                            stream.write(f"{mark}rwxr-xr-x    1 me  users  {item.lstat().st_size:>8} Jan 02 03:04 {item.name}\r\n".encode())
                    elif command == "RETR":
                        stream.write(path.read_bytes()[:self.server.most])
                    else:
                        path.write_bytes(stream.read())
                self.say("226 done")
            else:
                self.say("550 no")


class FtpTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / "home/box").mkdir(parents=True)
        self.enterContext(patch.multiple(socketserver.ThreadingTCPServer, daemon_threads=True, block_on_close=False))
        server = self.enterContext(socketserver.ThreadingTCPServer(("127.0.0.1", 0), Server))
        server.root, server.most, self.server = self.root, None, server
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.config = {"kind": "ftp", "address": f"ftp://127.0.0.1:{server.server_address[1]}", "user": "me", "secret": "pw", "folder": "box"}

    def test_files_go_there_and_back(self):
        with storage_clients.connect(self.config) as client:
            client.check()
            for contents in (b"first", b"second time"):
                client.send("new folder/é b.txt", io.BytesIO(contents), len(contents))
            (self.root / "home/box/link").symlink_to("new folder")
            self.assertEqual([tuple(item) for item in client.files()], [("new folder/é b.txt", 11, "20260102030405")])
            self.assertEqual((client.size("new folder/é b.txt"), client.size("none")), (11, None))
            output = io.BytesIO()
            client.fetch("new folder/é b.txt", 11, output)
            self.assertEqual(output.getvalue(), b"second time")
            self.server.most = 4
            with self.assertRaisesRegex(ValueError, "4 of 11"):
                client.fetch("new folder/é b.txt", 11, io.BytesIO())

    def test_a_broken_upload_leaves_nothing(self):
        with storage_clients.connect(self.config) as client:
            with self.assertRaises(ValueError):
                client.send("a.txt", io.BytesIO(b"12"), 5)
            client.remove("a.txt")
            self.assertEqual(list((self.root / "home/box").iterdir()), [])
            with self.assertRaises(FileNotFoundError):
                client.fetch("a.txt", 1, io.BytesIO())

    def test_refusals_are_explained(self):
        for change, words in (({"secret": "x"}, "user name or password"), ({"address": self.config["address"][6:]}, "cannot encrypt")):
            with self.subTest(words), self.assertRaisesRegex(ValueError, words), storage_clients.connect({**self.config, **change}):
                pass
        with self.assertRaises(FileNotFoundError), storage_clients.connect({**self.config, "folder": "/none"}) as client:
            client.check()


if __name__ == "__main__":
    unittest.main()
