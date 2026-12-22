"""File systems without hard links or flagged renames (network shares, some container mounts)."""
import errno
import os
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import libraries
import native_files as fs
from test_delivery_staging import DeliveryStagingTests


def no_links(*args, **kwargs):
    raise OSError(errno.EPERM, "Operation not permitted")


class FakeLibc:
    @staticmethod
    def renameat2(*args):
        return -1


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux directory descriptors")
class FallbackTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.fd = os.open(self.root, os.O_RDONLY)
        self.addCleanup(os.close, self.fd)

    def flags_rejected(self):
        return (patch.object(fs.ctypes, "CDLL", return_value=FakeLibc()),
                patch.object(fs.ctypes, "get_errno", return_value=errno.EINVAL))

    def test_exclusive_rename_without_flags(self):
        (self.root / "a").write_text("a")
        (self.root / "b").write_text("b")
        for links in (False, True):
            with self.subTest(links=links):
                first, second = self.flags_rejected()
                with first, second, patch.object(fs.os, "link", os.link if links else no_links):
                    with self.assertRaises(FileExistsError):
                        fs.rename_exclusive(self.fd, "a", self.fd, "b")
                    self.assertEqual((self.root / "a").read_text(), "a")
                    fs.rename_exclusive(self.fd, "a", self.fd, "c")
                self.assertFalse((self.root / "a").exists())
                self.assertEqual((self.root / "c").read_text(), "a")
                (self.root / "c").rename(self.root / "a")

    def test_swap_without_flags(self):
        for links in (False, True):
            with self.subTest(links=links):
                (self.root / "a").write_text("a")
                (self.root / "b").write_text("b")
                first, second = self.flags_rejected()
                with first, second, patch.object(fs.os, "link", os.link if links else no_links):
                    fs.rename_with_flags(self.fd, "a", self.fd, "b", darwin_flags=2, linux_flags=2)
                self.assertEqual(((self.root / "a").read_text(), (self.root / "b").read_text()), ("b", "a"))
                self.assertEqual(sorted(os.listdir(self.root)), ["a", "b"])

    def test_publish_without_hard_links(self):
        (self.root / "source").write_text("data")
        first, second = self.flags_rejected()
        with first, second, patch.object(fs.os, "link", no_links):
            with (self.root / "source").open("rb") as source:
                fs.publish(source, self.fd, "published")
                with self.assertRaises(FileExistsError):
                    fs.publish(source, self.fd, "published")
        self.assertEqual((self.root / "published").read_text(), "data")
        self.assertEqual(sorted(os.listdir(self.root)), ["published", "source"])

    def test_folder_move_to_another_file_system(self):
        source, target = self.root / "in" / "album", self.root / "out" / "album"
        (source / "disc").mkdir(parents=True)
        (source / "disc" / "track").write_text("x")
        target.parent.mkdir()

        def other_device(*args, **kwargs):
            raise OSError(errno.EXDEV, "Invalid cross-device link")

        logs = []
        import json
        paths = patch.dict(os.environ, {"NOCTIFLUX_NATIVE_PATH_MAP": json.dumps({str(self.root): str(self.root)})})
        with paths, patch.object(fs, "rename_exclusive", other_device):
            fs.move_folder({"source_path": str(source), "destination_path": str(target)}, {}, str(source), logs.append)
        self.assertFalse(source.exists())
        self.assertEqual((target / "disc" / "track").read_text(), "x")


class DeliveryWithoutLinks(DeliveryStagingTests):
    def test_copy_runs_before_the_write_lock_and_is_not_repeated(self):
        first = patch.object(fs.ctypes, "CDLL", return_value=FakeLibc())
        second = patch.object(fs.ctypes, "get_errno", return_value=errno.EINVAL)
        with first, second, patch.object(libraries.os, "link", no_links):
            super().test_copy_runs_before_the_write_lock_and_is_not_repeated()

    def test_unpublished_copy_is_removed(self):
        self.skipTest("covered by the parent class")


if __name__ == "__main__":
    unittest.main()
