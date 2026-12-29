"""Encryption, repair data, the virus scan and copies that share their data."""
import io
import os
from pathlib import Path
import re
import shutil
import socket
import struct
import subprocess
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch

import age_format
import blueprint
import file_clone
import file_protection as protection
import interchange
import native_files
import operations
import plugin_settings

try:
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305  # noqa: F401
except ImportError:
    ChaCha20Poly1305 = None
AGE = shutil.which("age")
PRIVATE = "AGE-SECRET-KEY-1GFPYYSJZGFPYYSJZGFPYYSJZGFPYYSJZGFPYYSJZGFPYYSJZGFPQ4EGAEX"
PUBLIC = "age1zvkyg2lqzraa2lnjvqej32nkuu0ues2s82hzrye869xeexvn73equnujwj"


@unittest.skipUnless(ChaCha20Poly1305, "The package cryptography is required")
class AgeTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(age_format, "WORK", 10))

    def lock(self, content, **options):
        result = io.BytesIO()
        age_format.encrypt(io.BytesIO(content), result, **options)
        return result.getvalue()

    def unlock(self, content, **options):
        result = io.BytesIO()
        age_format.decrypt(io.BytesIO(content), result, **options)
        return result.getvalue()

    def test_every_length_comes_back(self):
        private, public = age_format.new_pair()
        _, other = age_format.new_pair()
        for length in (0, 1, 65535, 65536, 65537, 131072, 200000):
            content = os.urandom(length)
            with self.subTest(length):
                self.assertEqual(self.unlock(self.lock(content, passphrase="wörd"), passphrase="wörd"), content)
                self.assertEqual(self.unlock(self.lock(content, recipients=[other, public]), identities=[private]), content)

    def test_known_keys(self):
        self.assertEqual(age_format.key(PRIVATE, "age-secret-key-"), b"\x42" * 32)
        self.assertEqual(age_format.write_key(b"\x42" * 32, "age-secret-key-").upper(), PRIVATE)
        self.assertEqual(age_format.write_key(age_format.key(PUBLIC, "age"), "age"), PUBLIC)
        locked = self.lock(b"text", recipients=[PUBLIC])
        self.assertEqual(self.unlock(locked, identities=[PRIVATE]), b"text")
        for wrong in ("", "age1", PUBLIC[:-1] + "q", PUBLIC.replace("z", "Z", 1), PRIVATE, "ssh-ed25519 AAAA"):
            with self.subTest(wrong), self.assertRaises(ValueError):
                age_format.key(wrong, "age")
        with self.assertRaises(ValueError) as caught:
            age_format.key(PRIVATE[:-1] + "Q", "age-secret-key-")
        self.assertNotIn(PRIVATE[20:40], str(caught.exception))

    def test_changes_and_wrong_keys_are_noticed(self):
        content = os.urandom(150000)
        locked = self.lock(content, passphrase="right")
        with self.assertRaises(age_format.WrongKey):
            self.unlock(locked, passphrase="wrong")
        with self.assertRaises(age_format.WrongKey):
            self.unlock(locked, identities=[PRIVATE])
        start = locked.index(b"--- ")
        whole = 65552
        body = locked.index(b"\n", start) + 17
        for name, broken in {
            "header": locked[:start + 6] + (b"A" if locked[start + 6:start + 7] != b"A" else b"B") + locked[start + 7:],
            "body": locked[:-5] + bytes([locked[-5] ^ 1]) + locked[-4:],
            "cut": locked[:-1],
            "cut between parts": locked[:body + whole],
            "nothing left": locked[:body],
            "swapped": locked[:body] + locked[body + whole:body + 2 * whole] + locked[body:body + whole] + locked[body + 2 * whole:],
            "longer": locked + b"x",
        }.items():
            with self.subTest(name), self.assertRaises(ValueError):
                self.unlock(broken, passphrase="right")
        with self.assertRaisesRegex(ValueError, "more work"):
            self.unlock(re.sub(rb"(-> scrypt \S+) 10", rb"\1 40", locked), passphrase="right")

    @unittest.skipUnless(AGE, "The program age is required")
    def test_the_age_program_agrees(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (folder / "key").write_text(PRIVATE + "\n")
        for length in (0, 65536, 70000):
            content = os.urandom(length)
            ours = self.lock(content, recipients=[PUBLIC])
            self.assertEqual(subprocess.run([AGE, "-d", "-i", str(folder / "key")], input=ours, capture_output=True, check=True).stdout, content)
            theirs = subprocess.run([AGE, "-r", PUBLIC], input=content, capture_output=True, check=True).stdout
            self.assertEqual(self.unlock(theirs, identities=[PRIVATE]), content)


class ElementTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.work = self.root / "work"
        self.work.mkdir()
        self.enterContext(patch.object(native_files, "mapping", side_effect=lambda path: (self.root, native_files.relative_parts(str(Path(path).relative_to(self.root)) if Path(path) != self.root else ""))))
        self.variables, self.log = {}, []

    def file(self, name="Film.mkv", content=None):
        path = self.root / name
        path.write_bytes(os.urandom(300000) if content is None else content)
        return path

    def do(self, kind, source, settings=None, **model):
        """The number of the output, or the name and contents of the changed file."""
        provenance = native_files.provenance(str(self.root), source.name, source.stat(), with_siblings=True)
        working = self.work / "current"
        shutil.copyfile(source, working)
        with plugin_settings.using(settings or {}):
            result = protection.evaluate(kind, model, working, source.name, self.variables, str(source), provenance, self.log.append)
            if isinstance(result, int):
                return result
            name = operations.apply(result, working, self.work / "result", source.name)
        self.assertEqual([entry.name for entry in self.work.iterdir() if entry.name.startswith(".repair")], [])
        return name, (self.work / "result").read_bytes()

    def test_the_elements_are_understood(self):
        for kind in protection.TYPES:
            with self.subTest(kind):
                document = blueprint.decode({"format": blueprint.FORMAT, "name": "x", "kind": "process", "enabled": True, "steps": [
                    {"id": "in", "element": "file.input", "settings": {}, "routes": {"Done": "it"}}, {"id": "it", "element": kind, "settings": {}}]})
                self.assertIsNone(interchange.from_native(document)["steps"].get("diagnostics"))
        self.assertFalse(protection.supports(protection.PROTECT, {"percent": 0.5}))
        self.assertFalse(protection.supports(protection.PROTECT, {"percent": 101}))
        self.assertFalse(protection.supports(protection.ENCRYPT, {"use": "nothing"}))

    @unittest.skipUnless(ChaCha20Poly1305, "The package cryptography is required")
    def test_encrypt_and_decrypt(self):
        self.enterContext(patch.object(age_format, "WORK", 10))
        source = self.file()
        settings = {"encryption": {"passphrase": "word", "public_keys": PUBLIC + "\n", "private_key": PRIVATE}}
        for use in ("passphrase", "public_keys"):
            name, locked = self.do(protection.ENCRYPT, source, settings, use=use)
            self.assertEqual(name, "Film.mkv.age")
            self.assertNotIn(source.read_bytes()[:64], locked)
            self.assertEqual(self.do(protection.DECRYPT, self.file(name, locked), settings), ("Film.mkv", source.read_bytes()))
        self.assertEqual(self.do(protection.DECRYPT, source, settings), 2)
        for kind, target in ((protection.ENCRYPT, source), (protection.DECRYPT, self.root / name)):
            with self.assertRaisesRegex(ValueError, "Integrations"):
                self.do(kind, target)

    @unittest.skipUnless(shutil.which("par2"), "par2 is required")
    def test_a_damaged_file_is_repaired(self):
        source = self.file("Film [1080p] & more.mkv")
        good = source.read_bytes()
        with self.assertRaisesRegex(ValueError, "no repair data"):
            self.do(protection.REPAIR, source)
        self.assertEqual(self.do(protection.PROTECT, source, percent=20), 1)
        made = {path.name for path in self.root.iterdir() if path.suffix == ".par2"}
        self.assertEqual(len(made), 2)
        self.assertEqual(self.do(protection.PROTECT, source), 2)
        self.assertEqual(self.do(protection.REPAIR, source), 1)
        source.write_bytes(good[:1000] + bytes(20000) + good[21000:])
        self.assertEqual(self.do(protection.REPAIR, source), (source.name, good))
        source.write_bytes(good[:-9000])
        self.assertEqual(self.do(protection.REPAIR, source), (source.name, good))
        source.write_bytes(bytes(len(good)))
        self.assertEqual(self.do(protection.REPAIR, source), 3)
        self.assertEqual(list(self.work.glob(".repair*")), [])
        source.write_bytes(good + b"new")
        self.assertEqual(self.do(protection.PROTECT, source, percent=50, replace_existing=True), 1)
        self.assertEqual(len(list(self.root.glob("*.par2"))), 2)
        self.assertEqual(self.do(protection.REPAIR, source), 1)

    @unittest.skipUnless(shutil.which("par2"), "par2 is required")
    def test_repair_data_in_another_folder(self):
        source = self.file()
        self.assertEqual(self.do(protection.PROTECT, source, destination_path="repair"), 1)
        self.assertTrue((self.root / "repair" / "Film.mkv.par2").is_file())
        source.write_bytes(source.read_bytes()[:-1] + b"?")
        self.assertIsInstance(self.do(protection.REPAIR, source, repair_folder="repair"), tuple)
        self.assertEqual(self.do(protection.PROTECT, self.file("empty", b"")), 2)

    def clamd(self, answer, read_all=True):
        """What clamd says on its socket. It keeps what it was sent in ``self.received``."""
        server = self.enterContext(socket.create_server(("127.0.0.1", 0)))
        self.received = b""

        def serve():
            connection, _ = server.accept()
            with connection, connection.makefile("rb") as reader:
                self.command = reader.read(10)
                while read_all and (size := struct.unpack(">I", reader.read(4))[0]):
                    self.received += reader.read(size)
                connection.sendall(answer)
        Thread(target=serve, daemon=True).start()
        return {"clamav": {"address": f"127.0.0.1:{server.getsockname()[1]}"}}

    def test_virus_scan(self):
        source = self.file()
        self.assertEqual(self.do(protection.SCAN, source, self.clamd(b"stream: OK\0")), 1)
        self.assertEqual((self.command, self.received), (b"zINSTREAM\0", source.read_bytes()))
        self.assertEqual(self.do(protection.SCAN, source, self.clamd(b"stream: Win.Test.EICAR_HDB-1 FOUND\0")), 2)
        self.assertEqual(self.variables["virus.name"], "Win.Test.EICAR_HDB-1")
        self.assertEqual(self.do(protection.SCAN, source, self.clamd(b"stream: OK\0")), 1)
        self.assertNotIn("virus.name", self.variables)
        for answer, message in ((b"INSTREAM size limit exceeded. ERROR\0", "too large"), (b"stream: Broken ERROR\0", "Broken"), (b"", "too large")):
            with self.subTest(answer), self.assertRaisesRegex(ValueError, message):
                self.do(protection.SCAN, source, self.clamd(answer))
        with socket.create_server(("127.0.0.1", 0)) as closed:
            port = closed.getsockname()[1]
        with self.assertRaisesRegex(ValueError, "could not be reached"):
            self.do(protection.SCAN, source, {"clamav": {"address": f"127.0.0.1:{port}"}})
        with patch.object(shutil, "which", return_value=None), self.assertRaisesRegex(ValueError, "Integrations"):
            self.do(protection.SCAN, source)


class CloneTests(unittest.TestCase):
    def test_a_copy_is_the_same_with_and_without_sharing(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory(dir=os.environ.get("NOCTIFLUX_TEST_REFLINK"))))
        content = os.urandom(3_000_000)
        (folder / "one").write_bytes(content)
        for skip in (0, 5):
            with (folder / "one").open("rb") as reader, (folder / "two").open("wb") as writer:
                reader.seek(skip)
                file_clone.copy(reader, writer)
                self.assertEqual(writer.tell(), len(content) - skip)
                writer.write(b"more")
            self.assertEqual((folder / "two").read_bytes(), content[skip:] + b"more")
            self.assertEqual((folder / "one").read_bytes(), content)
        result = io.BytesIO()
        with (folder / "one").open("rb") as reader:
            file_clone.copy(reader, result)
        self.assertEqual(result.getvalue(), content)


if __name__ == "__main__":
    unittest.main()
