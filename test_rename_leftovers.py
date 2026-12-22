import json
import unittest
from pathlib import Path

import elements
import flow_defaults
import interchange
import native_convert


class RenameLeftoverTests(unittest.TestCase):
    def test_every_starter_compiles(self):
        for document in flow_defaults.definitions():
            with self.subTest(name=document["name"]):
                compiled = interchange.from_native(document)["steps"]
                self.assertFalse(compiled.get("nativeDraft"), compiled.get("diagnostics"))

    def test_tag_normalizer_options_match_the_tags_it_reads(self):
        fields = elements.table()[native_convert.TAG_NORMALIZER]["settings"]
        options = next(field for field in fields if field["name"] == "tags_to_keep")["options"]
        self.assertEqual({option["value"] for option in options}, set(native_convert.KEEP_TAGS))
        self.assertEqual(set(native_convert.KEEP_TAGS), {key.lower() for key in native_convert.KEEP_TAGS})

    def test_console_reads_no_removed_maintenance_fields(self):
        script = (Path(__file__).parent / "maintenance.js").read_text(encoding="utf-8")
        self.assertNotIn("originalAgent", script)


if __name__ == "__main__":
    unittest.main()
