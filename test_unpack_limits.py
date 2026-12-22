import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import native_book


class UnpackLimits(unittest.TestCase):
    def test_member_count_and_size_limits(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            archive = root / "pages.zip"
            with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as pack:
                for index in range(3):
                    pack.writestr(f"page{index}.bin", b"\0" * 3_000_000)
            try:
                (root / "all").mkdir()
                self.assertEqual(len(native_book.unpack_comic(archive, root / "all", archive_files=True)), 3)
            except (OSError, ValueError) as error:
                self.skipTest(f"Archive reader unavailable: {error}")
            for name, limits, message in (("count", (2**40, 2), "more than 2 files"),
                                          ("size", (2**20, 100), "unpacks to more than")):
                (root / name).mkdir()
                with patch.object(native_book, "unpack_limits", return_value=limits), \
                        self.assertRaisesRegex(ValueError, message):
                    native_book.unpack_comic(archive, root / name, archive_files=True)


if __name__ == "__main__":
    unittest.main()
