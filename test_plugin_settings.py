from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import app
import media_connections
import plugin_settings


class IntegrationSettingsTests(unittest.TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.object(app, "DATA", self.data))
        app.setup()
        self.con = self.enterContext(closing(app.db()))

    def test_every_integration_is_listed_with_its_fields(self):
        names = [row["name"] for row in plugin_settings.catalog()]
        self.assertEqual(names, sorted(names, key=str.casefold))
        self.assertIn("Nextcloud", names)
        editor = plugin_settings.editor(self.con, "gotify")
        self.assertEqual(editor["package"], "Gotify")
        self.assertEqual([field["name"] for field in editor["fields"]], ["server_url", "access_token"])
        with self.assertRaisesRegex(ValueError, "unavailable"):
            plugin_settings.editor(self.con, "Unknown")

    def test_shared_media_values_and_typed_mappings(self):
        model = {"server_url": "https://radarr.example.test", "api_key": "fixture-key",
                 "mapping": [{"Key":"/temp", "Value":"Z:\\in"}, {"Key":"/archive", "Value":None}]}
        with self.con:
            plugin_settings.save(self.con, "Radarr", {"values":model})
        self.assertEqual(media_connections.settings("Radarr", self.con),
                         {**{key:value for key,value in model.items() if key!="api_key"},
                          "access_token":"fixture-key"})
        editor = plugin_settings.editor(self.con, "Radarr")
        self.assertEqual(editor["stored"], ["api_key"])
        self.assertEqual(editor["values"]["server_url"], model["server_url"])
        with self.assertRaisesRegex(ValueError, "unique"), self.con:
            plugin_settings.save(self.con, "Radarr", {"values":{"mapping": model["mapping"]*2}})
        with self.con:
            plugin_settings.save(self.con, "Radarr", {"reset": True})
        self.assertEqual(plugin_settings.editor(self.con, "Radarr")["stored"], [])

    def test_required_fields_and_saved_secrets(self):
        with self.assertRaisesRegex(ValueError, "Enter access_token"), self.con:
            plugin_settings.save(self.con, "Gotify", {"values": {"server_url": "https://push.example.test"}})
        with self.con:
            plugin_settings.save(self.con, "Gotify", {"values": {"server_url": "https://push.example.test",
                                                                 "access_token": "fixture-token"}})
        self.assertEqual(plugin_settings.values(self.con, "Gotify")["access_token"], "fixture-token")
        self.assertNotIn("access_token", plugin_settings.editor(self.con, "Gotify")["values"])


if __name__ == "__main__":
    unittest.main()
