from dataclasses import replace
from io import BytesIO
import struct
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import disc_dvd
import dvd_export
from dvd_volume import ImageFile
from local_formulas import ConversionCancelled


class DvdNavigationTests(unittest.TestCase):
    def test_image_file_reads_only_the_requested_bytes_across_disjoint_extents(self):
        image = BytesIO(b"ABCDskipEFGH")
        member = ImageFile(8, ((0, 4), (8, 4)))
        self.assertEqual(member.read(image, 2, 4), b"CDEF")
        self.assertEqual(member.read(image, 8, 0), b"")
        with self.assertRaisesRegex(ValueError, "recorded size"):
            member.read(image, 7, 2)
        with self.assertRaisesRegex(ValueError, "ended unexpectedly"):
            member.read(BytesIO(b"ABCD"), 2, 4)

    def test_disc_skips_a_missing_title_set_and_keeps_other_title_numbers(self):
        with TemporaryDirectory() as path:
            disc = Path(path) / "video_ts"
            disc.mkdir()
            manager = bytearray(4096)
            manager[:12] = b"DVDVIDEO-VMG"
            struct.pack_into(">I", manager, 196, 1)
            struct.pack_into(">HHI", manager, 2048, 2, 0, 31)
            manager[2057] = manager[2069] = 1
            manager[2062:2064] = bytes((3, 1))
            manager[2074:2076] = bytes((2, 1))
            (disc / "video_ts.ifo").write_bytes(manager)

            title_set = bytearray(6144)
            title_set[:12] = b"DVDVIDEO-VTS"
            struct.pack_into(">II", title_set, 200, 1, 2)
            struct.pack_into(">HHIIHH", title_set, 2048, 1, 0, 15, 12, 1, 1)
            struct.pack_into(">HHIII", title_set, 4096, 1, 0, 276, 0, 16)
            chain = 4096 + 16
            title_set[chain + 2:chain + 4] = bytes((1, 1))
            struct.pack_into(">HH", title_set, chain + 230, 236, 237)
            title_set[chain + 236] = 1
            title_set[chain + 241:chain + 245] = bytes((0, 0, 8, 0xC0))
            struct.pack_into(">IIII", title_set, chain + 245, 100, 100, 112, 112)
            source = disc / "vts_02_0.ifo"
            source.write_bytes(title_set)

            library = disc_dvd.open_folder(source)
            self.assertEqual(disc_dvd.open_folder(disc.parent), library)
            self.assertEqual(len(library.titles), 1)
            self.assertEqual(library.main.number, 2)
            self.assertEqual(library.main.duration, 8)
            self.assertEqual(library.main.chapters, (0,))
            self.assertEqual(library.main.cells, (disc_dvd.Cell(100, 112, 8),))
            self.assertEqual(library.visible_titles(), library.titles)
            (disc / "VTS_02_1.VOB").write_bytes(bytes(106 * disc_dvd.SECTOR_BYTES))
            (disc / "VTS_02_2.VOB").write_bytes(bytes([7]) * (7 * disc_dvd.SECTOR_BYTES))
            output = BytesIO()
            dvd_export.copy_title(library, library.main, output)
            self.assertEqual(output.getvalue(), bytes(6 * disc_dvd.SECTOR_BYTES)
                             + bytes([7]) * (7 * disc_dvd.SECTOR_BYTES))
            with self.assertRaises(ConversionCancelled):
                dvd_export.copy_title(library, library.main, BytesIO(), cancelled=lambda: True)
            with self.assertRaisesRegex(ValueError, "from the open DVD"):
                dvd_export.copy_title(library, replace(library.main, number=1), BytesIO())
            source.unlink()
            with self.assertRaisesRegex(ValueError, "VTS_03_0.IFO is missing"):
                disc_dvd.open_folder(disc)
