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
        self.assertEqual(names, sorted(names))
        self.assertIn("Nextcloud", names)
        editor = plugin_settings.editor(self.con, "gotify")
        self.assertEqual(editor["package"], "Gotify")
        self.assertEqual([field["name"] for field in editor["fields"]], ["ServerUrl", "AccessToken"])
        with self.assertRaisesRegex(ValueError, "unavailable"):
            plugin_settings.editor(self.con, "Unknown")

    def test_shared_media_values_and_typed_mappings(self):
        model = {"ServerUrl": "https://radarr.example.test", "ApiKey": "fixture-key",
                 "Mapping": [{"Key":"/temp", "Value":"Z:\\in"}, {"Key":"/archive", "Value":None}]}
        with self.con:
            plugin_settings.save(self.con, "Radarr", {"values":model})
        self.assertEqual(media_connections.settings("Radarr", self.con),
                         {**{key:value for key,value in model.items() if key!="ApiKey"},
                          "AccessToken":"fixture-key"})
        editor = plugin_settings.editor(self.con, "Radarr")
        self.assertEqual(editor["stored"], ["ApiKey"])
        self.assertEqual(editor["values"]["ServerUrl"], model["ServerUrl"])
        with self.assertRaisesRegex(ValueError, "unique"), self.con:
            plugin_settings.save(self.con, "Radarr", {"values":{"Mapping": model["Mapping"]*2}})
        with self.con:
            plugin_settings.save(self.con, "Radarr", {"reset": True})
        self.assertEqual(plugin_settings.editor(self.con, "Radarr")["stored"], [])

    def test_required_fields_and_saved_secrets(self):
        with self.assertRaisesRegex(ValueError, "Enter AccessToken"), self.con:
            plugin_settings.save(self.con, "Gotify", {"values": {"ServerUrl": "https://push.example.test"}})
        with self.con:
            plugin_settings.save(self.con, "Gotify", {"values": {"ServerUrl": "https://push.example.test",
                                                                 "AccessToken": "fixture-token"}})
        self.assertEqual(plugin_settings.values(self.con, "Gotify")["AccessToken"], "fixture-token")
        self.assertNotIn("AccessToken", plugin_settings.editor(self.con, "Gotify")["values"])


if __name__ == "__main__":
    unittest.main()
