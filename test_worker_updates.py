import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile, ZipInfo

import maintenance
import worker_updates


class WorkerUpdateTests(unittest.TestCase):
    def setUp(self):
        try:
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
            from cryptography.hazmat.primitives import serialization
        except ImportError:
            self.skipTest("Worker update signing dependency is not installed")
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        key = Ed25519PrivateKey.generate()
        self.secret = self.root / "release.pem"
        self.secret.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                  serialization.NoEncryption()))
        self.public = self.root / "release.pub"
        self.public.write_bytes(key.public_key().public_bytes(serialization.Encoding.PEM,
                                                               serialization.PublicFormat.SubjectPublicKeyInfo))
        # The release of the fixture is always newer than the version of this tree.
        major, minor, patched = map(int, maintenance.VERSION.split("."))
        self.newer, self.newest = f"{major}.{minor + 1}.{patched}", f"{major}.{minor + 1}.{patched + 1}"
        self.archive = self.root / "Noctiflux.zip"
        with ZipFile(self.archive, "w") as package:
            package.writestr("noctiflux/release.json", json.dumps({"version": self.newer}))
            package.writestr("noctiflux/remote.py", f'print("Noctiflux worker {self.newer}")\n')
        self.manifest = worker_updates.sign(self.archive, self.secret)
        self.updater = worker_updates.Updater("http://localhost:8787", "worker", "fixture", self.root / "managed", self.public)

    def test_signature_and_digest_are_checked_before_activation(self):
        changed = {**self.manifest, "version": self.newest}
        with patch.object(self.updater, "request", return_value=io.BytesIO(json.dumps(changed).encode())) as sent:
            with self.assertRaisesRegex(ValueError, "signature"):
                self.updater.check()
            self.assertEqual(sent.call_count, 1)

        content = self.archive.read_bytes()
        altered = bytes([content[0] ^ 1]) + content[1:]
        with patch.object(self.updater, "request", side_effect=[io.BytesIO(json.dumps(self.manifest).encode()), io.BytesIO(altered)]):
            with self.assertRaisesRegex(ValueError, "digest"):
                self.updater.check()
        self.assertIsNone(self.updater.selected())

        with patch.object(self.updater, "request", side_effect=[io.BytesIO(json.dumps(self.manifest).encode()), io.BytesIO(content)]):
            self.updater.pending = self.updater.check()
        self.assertFalse(self.updater.active.exists())
        entry = self.updater.activate()
        self.assertEqual(entry, self.updater.selected())
        with patch.object(maintenance, "VERSION", self.newest):
            self.assertIsNone(self.updater.selected())
        self.assertEqual(entry.read_text(), f'print("Noctiflux worker {self.newer}")\n')

    def test_a_release_that_does_not_start_is_not_fetched_again_at_once(self):
        replies = [io.BytesIO(json.dumps(self.manifest).encode()), io.BytesIO(self.archive.read_bytes()),
                   io.BytesIO(json.dumps(self.manifest).encode())]
        with (patch.object(self.updater, "request", side_effect=replies) as sent,
              patch.object(self.updater, "check_entry", side_effect=ValueError("could not start"))):
            with self.assertRaisesRegex(ValueError, "could not start"):
                self.updater.check()
            self.assertIsNone(self.updater.check())
        self.assertEqual(sent.call_count, 3)

    def test_release_publication_matches_the_running_server_version(self):
        (self.root / "worker-release.json").write_text(json.dumps(self.manifest))
        with patch.dict("os.environ", NOCTIFLUX_WORKER_RELEASE_DIR=str(self.root)):
            self.assertIsNone(worker_updates.published())
            with patch.object(maintenance, "VERSION", self.newer):
                with sqlite3.connect(":memory:") as con:
                    worker_updates.setup(con)
                    self.assertEqual(worker_updates.status(con), {"enabled": False, "version": self.newer})
                    worker_updates.configure(con, True)
                    self.assertTrue(worker_updates.enabled(con))
                self.assertEqual(worker_updates.published(), (self.manifest, self.archive))
                self.archive.write_bytes(b"changed package")
                self.assertIsNone(worker_updates.published())

    def test_archive_rejects_path_escapes_symlinks_and_case_collisions(self):
        symlink = ZipInfo("noctiflux/symlink")
        symlink.create_system = 3
        symlink.external_attr = 0o120777 << 16
        for members in (("noctiflux/../escape",), (symlink,), ("noctiflux/File", "noctiflux/file")):
            with self.subTest(members=members):
                bad = self.root / "unsafe.zip"
                with ZipFile(bad, "w") as package:
                    for member in members:
                        package.writestr(member, b"fixture")
                with tempfile.TemporaryDirectory(dir=self.root) as destination:
                    with self.assertRaisesRegex(ValueError, "Unsafe path|Duplicate path"):
                        worker_updates.unpack(bad, Path(destination), self.newer)
        self.assertFalse((self.root / "escape").exists())
