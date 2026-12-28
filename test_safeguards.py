"""Who may use the Safeguards page, and how older external databases get its tables."""
from contextlib import closing
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import app
import library_health
import processing_guards
import rehearsal
import safeguards
import server_database


class SafeguardTests(unittest.TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "data"
        self.enterContext(patch.object(app, "DATA", self.data))
        app.setup()
        self.db = self.enterContext(closing(app.db()))

    def test_a_new_server_has_every_part_turned_off(self):
        state = safeguards.details(self.db, self.data)
        self.assertEqual(state["guards"]["settings"], processing_guards.DEFAULTS)
        self.assertEqual(state["health"]["settings"], library_health.DEFAULTS)
        self.assertEqual((state["bin"]["items"], state["waiting"], state["trials"]), ([], [], []))
        self.assertEqual(safeguards.notices(self.db), {"waiting": 0, "damaged": 0, "holds": []})

    def test_changes_are_in_the_audit_log(self):
        safeguards.act(self.db, self.data, {"action": "guards", "space": True, "minimumGb": 20}, ("Ann", "admin"), "::1")
        self.assertEqual(processing_guards.settings(self.db)["minimumGb"], 20)
        self.assertIn("Pause rules", json.dumps([tuple(map(str, row)) for row in self.db.execute("SELECT * FROM audit_events")]))
        for body in ({"action": "other"}, {"action": "approve", "id": "x"}, {"action": "approve", "id": 4},
                     {"action": "remove-trial"}, {"action": "trial", "path": "relative", "flow": 1},
                     {"action": "guards", "minimumGb": True}, {"action": "health", "mode": "deep"}):
            with self.subTest(body), self.assertRaises(ValueError):
                safeguards.act(self.db, self.data, body, ("Ann", "admin"), "::1")

    def test_an_older_external_database_gets_the_tables(self):
        added = [name for module in (processing_guards, library_health, rehearsal) for name, _ in module.STORAGE_SCHEMAS]
        with self.db as con:
            for trigger in rehearsal.TASK_TRIGGERS:
                con.execute(f"DROP TRIGGER {trigger}")
            for table in added:
                con.execute(f"DROP TABLE {table}")
            manifest = {"schema": [list(row) for row in con.execute(
                "SELECT type,name,tbl_name,sql FROM sqlite_schema WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%'")]}
            con.execute(f"CREATE TABLE {server_database.MANIFEST}(snapshot TEXT NOT NULL)")
            con.execute(f"INSERT INTO {server_database.MANIFEST} VALUES(?)", (json.dumps(manifest),))
            created = []

            def create(_, table, schema, definition):
                created.append(table)
                con.execute(schema)

            self.assertTrue(server_database.migrate_runtime_storage(
                con, manifest, create, drop_default_index=lambda: None))
            self.assertEqual(created, added)
            self.assertIn("skip_trial_tasks", [name for kind, name, *_ in manifest["schema"] if kind == "trigger"])


if __name__ == "__main__":
    unittest.main()
