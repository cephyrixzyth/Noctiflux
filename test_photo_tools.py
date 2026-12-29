"""Photo elements with the real ExifTool, JPEG XL tools and ImageMagick."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import blueprint
import interchange
import operations
import pdf_ocr
import photo_tools as photos
import rehearsal

ALL = ("exiftool", "cjxl", "djxl", "jxlinfo", "convert")
HAS_PLACES = shutil.which("exiftool") and tuple(map(int, subprocess.run(["exiftool", "-ver"], capture_output=True, text=True).stdout.split("."))) >= (12, 78)
SECRETS = ("-GPSLatitude=52.3676", "-GPSLatitudeRef=N", "-GPSLongitude=4.9041", "-GPSLongitudeRef=E", "-Make=Canon", "-Model=Canon EOS R5",
           "-XMP:City=Amsterdam", "-IPTC:City=Amsterdam", "-XMP-iptcExt:LocationShownCity=Amsterdam", "-XMP-iptcExt:LocationCreatedCity=Amsterdam",
           "-Artist=Robin", "-XMP:Creator=Robin", "-SerialNumber=12345", "-Orientation#=6", "-DateTimeOriginal=2024:05:01 10:00:00")


@unittest.skipUnless(all(map(shutil.which, ALL)), "ExifTool, the JPEG XL tools and ImageMagick are required")
class PhotoTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.said, self.variables = [], {}

    def photo(self, name="a.jpg", *details):
        path = self.root / name
        subprocess.run(["convert", "-size", "320x200", "gradient:red-blue", path], check=True)
        if details:
            subprocess.run(["exiftool", "-q", "-m", "-overwrite_original", *details, path], check=True)
        return path

    def do(self, kind, path, **model):
        """The output, and the new file."""
        before = path.read_bytes()
        operation = photos.prepare(kind, model, path, self.variables, self.said.append)
        if isinstance(operation, int):
            return operation, None
        target = self.root / "working"
        name = operations.apply(operation, path, target, path.name)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual({entry.name for entry in self.root.iterdir()} - {"working", path.name}, set())
        result = self.root / ("new-" + name)
        target.rename(result)
        path.unlink()
        return 1, result

    def details(self, path):
        return {name.rpartition(":")[2]: value for name, value in photos.tags(path).items()}

    def pixels(self, path):
        return subprocess.run(["convert", path, "rgb:-"], check=True, capture_output=True).stdout

    def test_location_is_removed_everywhere(self):
        for suffix in ("jpg", "png", "tif", "webp", "heic"):
            with self.subTest(suffix):
                source = self.photo("a." + suffix, *SECRETS)
                pixels = self.pixels(source)
                self.assertIn("GPSLatitude", self.details(source))
                output, result = self.do(photos.REMOVE, source, remove="location")
                self.assertEqual(output, 1)
                self.assertNotIn(b"Amsterdam", result.read_bytes())
                self.assertFalse([name for name in self.details(result) if "GPSL" in name])
                self.assertEqual(self.details(result)["Artist"], "Robin")
                self.assertEqual(self.details(result)["Orientation"], 6)
                self.assertEqual(self.pixels(result), pixels)
                self.assertEqual(self.do(photos.REMOVE, result, remove="location"), (2, None))
                result.unlink()

    def test_names_and_everything(self):
        _, result = self.do(photos.REMOVE, self.photo("a.jpg", *SECRETS), remove="location_and_people")
        self.assertFalse(b"Robin" in result.read_bytes() or b"12345" in result.read_bytes())
        self.assertEqual(self.details(result)["Model"], "Canon EOS R5")
        _, result = self.do(photos.REMOVE, result, remove="everything")
        self.assertFalse(b"Canon" in result.read_bytes() or b"2024" in result.read_bytes())
        self.assertEqual(self.details(result)["Orientation"], 6)

    @unittest.skipUnless(HAS_PLACES, "ExifTool 12.78 is required")
    def test_reading_place_and_camera(self):
        self.assertEqual(self.do(photos.READ, self.photo("a.jpg", *SECRETS))[0], 1)
        self.assertEqual({name: self.variables["image." + name] for name in ("camera", "city", "country_code", "region")},
                         {"camera": "Canon EOS R5", "city": "Amsterdam", "country_code": "NL", "region": "North Holland"})
        self.assertTrue(self.variables["image.latitude"].startswith("52.36"))
        # The next photo in a loop must not keep the place of the one before.
        self.assertEqual(self.do(photos.READ, self.photo("b.jpg", "-Make=Sony", "-Model=A7"))[0], 2)
        self.assertEqual((self.variables["image.camera"], self.variables["image.city"]), ("Sony A7", ""))
        self.assertEqual(self.do(photos.READ, self.photo("c.jpg", "-GPSLatitude=-50", "-GPSLatitudeRef=S", "-GPSLongitude=-130", "-GPSLongitudeRef=W"))[0], 2)

    def test_a_jpeg_comes_back_exactly(self):
        source = self.photo("a.jpg", *SECRETS)
        raw = source.read_bytes()
        output, packed = self.do(photos.PACK, source)
        self.assertEqual((output, packed.name), (1, "new-a.jxl"))
        self.assertLess(packed.stat().st_size, len(raw))
        self.assertIn("GPSLatitude", self.details(packed))
        self.assertEqual(self.do(photos.PACK, packed), (2, None))
        _, back = self.do(photos.UNPACK, packed)
        self.assertEqual((back.name, back.read_bytes()), ("new-new-a.jpg", raw))
        self.assertEqual(self.do(photos.UNPACK, back), (2, None))

    def test_details_of_a_jpeg_xl_file_can_be_removed(self):
        _, packed = self.do(photos.PACK, self.photo("a.jpg", *SECRETS))
        output, result = self.do(photos.REMOVE, packed)
        self.assertEqual((output, [name for name in self.details(result) if "GPSL" in name]), (1, []))
        _, back = self.do(photos.UNPACK, result)
        self.assertEqual(back.suffix, ".png")

    def test_other_pictures_keep_pixels_and_details(self):
        for suffix in ("png", "tif", "webp"):
            with self.subTest(suffix):
                source = self.photo("a." + suffix, "-EXIF:Artist=Robin")
                pixels = self.pixels(source)
                _, packed = self.do(photos.PACK, source)
                self.assertEqual(self.details(packed)["Artist"], "Robin")
                _, back = self.do(photos.UNPACK, packed)
                self.assertEqual(self.pixels(back), pixels)
                back.unlink()
        _, small = self.do(photos.PACK, self.photo("a.jpg"), quality=40)
        self.assertNotIn(b"jbrd", small.read_bytes())


class ModelTests(unittest.TestCase):
    def test_every_element_works_in_a_blueprint(self):
        for kind in (*photos.TYPES, pdf_ocr.SEARCHABLE):
            document = blueprint.decode({"format": blueprint.FORMAT, "name": "x", "kind": "process", "enabled": True, "steps": [
                {"id": "in", "element": "file.input", "settings": {}, "routes": {"Done": "it"}}, {"id": "it", "element": kind, "settings": {}}]})
            self.assertIsNone(interchange.from_native(document)["steps"].get("diagnostics"), kind)

    def test_models(self):
        self.assertEqual(interchange.native_outputs(photos.REMOVE, {"remove": "everything"}), 2)
        self.assertIsNone(interchange.native_outputs(photos.REMOVE, {"remove": "x"}))
        self.assertIsNone(interchange.native_outputs(photos.PACK, {"quality": 0}))
        self.assertEqual(interchange.native_outputs(photos.READ, {}), 2)
        self.assertTrue(all(rehearsal.is_private(kind) for kind in photos.TYPES))


if __name__ == "__main__":
    unittest.main()
