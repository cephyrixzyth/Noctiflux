import os
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import app
import maintenance
import public_tasks
import server_updates
import tasks


class ReleaseDiscoveryTests(unittest.TestCase):
    def test_channel_change_selects_the_matching_feed_and_survives_setup(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            stable, latest = root / "stable.json", root / "latest.json"
            stable.write_text('{"version":"0.1.0"}')
            latest.write_text('{"version":"99.2.1"}')
            with patch.object(app, "DATA", root / "data"), patch.dict(os.environ, {
                "NOCTIFLUX_RELEASE_MANIFEST_STABLE": str(stable),
                "NOCTIFLUX_RELEASE_MANIFEST_LATEST": str(latest),
            }), patch.object(maintenance, "DEFAULT_CHANNEL", "stable"):
                app.setup()
                with closing(app.db()) as con:
                    status = maintenance.details(con)
                    self.assertEqual(status["serverUpdates"]["channel"], "stable")
                    self.assertFalse(status["updateAvailable"])
                    with con:
                        maintenance.set_channel(con, "latest")
                app.setup()
                with closing(app.db()) as con:
                    status = maintenance.details(con)
                    self.assertEqual(status["serverUpdates"]["channel"], "latest")
                    self.assertEqual(status["latestVersion"], "99.2.1.0")
                    with self.assertRaises(ValueError):
                        server_updates.request_install(con, "stable")
                    with self.assertRaises(ValueError):
                        maintenance.set_channel(con, "other")
                    with con:
                        maintenance.set_channel(con, "stable")
                    self.assertEqual(maintenance.details(con)["latestVersion"], "0.1.0.0")

    def test_old_channel_cannot_start_install_after_selection_changes(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(app, "DATA", Path(folder)), \
                patch.object(maintenance, "draining", threading.Event()), \
                patch.object(maintenance, "restart_ready", threading.Event()):
            app.setup()
            with closing(app.db()) as con, con:
                maintenance.set_channel(con, "latest")
            candidate = {"version": "99.2.0"}
            controller = SimpleNamespace(pending=None, phase="preparing")
            self.assertFalse(maintenance.begin_update(app.db, candidate, controller,
                permitted=lambda con: maintenance.update_channel(con) == "stable"))
            self.assertIsNone(controller.pending)
            self.assertFalse(maintenance.draining.is_set())

    def test_manifest_recovery_preserves_last_release_and_deduplicates_announcement(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            manifest = root / "release.json"
            with patch.object(app, "DATA", root / "data"), patch.dict(os.environ, {
                "NOCTIFLUX_RELEASE_MANIFEST": str(manifest),
            }), patch.object(maintenance, "announced_release", None):
                app.setup()
                with closing(app.db()) as con:
                    with con:
                        tasks.save(con, {"name": "Update notice", "enabled": True, "action": "Pause queue",
                                         "trigger": maintenance.UPDATE_TRIGGER})
                    manifest.write_text('{"version":"0.0.9"}')
                    self.assertFalse(maintenance.details(con, force=True)["updateAvailable"])
                    self.assertEqual(con.execute("SELECT COUNT(*) FROM task_runs").fetchone()[0], 0)
                    manifest.write_text('{"version":"5.10.0"}')
                    self.assertTrue(maintenance.details(con, force=True)["updateAvailable"])
                    self.assertTrue(maintenance.details(con, force=True)["updateAvailable"])
                    manifest.write_text('{"version":null}')
                    result = maintenance.details(con, force=True)
                    self.assertTrue(result["updateAvailable"])
                    self.assertEqual(result["latestVersion"], "5.10.0.0")
                    self.assertIsNotNone(result["checkError"])
                    (slot, status), = con.execute("SELECT slot,status FROM task_runs").fetchall()
                    self.assertTrue(slot.startswith(f"release:5.10.0.0:{maintenance.VERSION}:"))
                    self.assertEqual(status, "Pending")
                    manifest.write_text('{"version":"5.10.1"}')
                    self.assertIsNone(maintenance.details(con, force=True)["checkError"])
                    self.assertEqual(con.execute("SELECT COUNT(*) FROM task_runs").fetchone()[0], 2)
                    manifest.write_text('{"version":"5.10.0"}')
                    self.assertTrue(maintenance.details(con, force=True)["updateAvailable"])
                    self.assertEqual(con.execute("SELECT COUNT(*) FROM task_runs").fetchone()[0], 3)

    def test_pending_offer_is_revalidated_and_announced_once_after_restart(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(maintenance, "announced_release", None):
            root = Path(folder)
            manifest = root / "release.json"
            source = str(manifest)
            valid = '{"version":"99.2.1"}'
            manifest.write_text(valid)
            with patch.object(app, "DATA", root / "data"):
                app.setup()
                with closing(app.db()) as con:
                    with con:
                        tasks.save(con, {"name": "Pending offer", "enabled": True, "action": "Pause queue",
                                         "trigger": maintenance.UPDATE_TRIGGER})
                    self.assertIsNone(maintenance.observe(con, source=source)[2])
                    with patch.object(maintenance, "announced_release", None):
                        manifest.write_text('{"version":null}')
                        self.assertIsNotNone(maintenance.observe(con, source=source)[2])
                        self.assertEqual(con.execute("SELECT COUNT(*) FROM task_runs").fetchone()[0], 1)
                        manifest.write_text(valid)
                        self.assertIsNone(maintenance.observe(con, source=source, force=True)[2])
                        self.assertIsNone(maintenance.observe(con, source=source, force=True)[2])
                    self.assertEqual(con.execute("SELECT COUNT(DISTINCT slot) FROM task_runs").fetchone()[0], 2)

    def test_update_trigger_uses_reference_type_and_queues_once_per_release(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(app, "DATA", Path(folder)), \
                patch.object(maintenance, "draining", threading.Event()), \
                patch.object(maintenance, "restart_ready", threading.Event()), \
                patch.object(maintenance, "update_slot", None):
            app.setup()
            with closing(app.db()) as con:
                builtin = next(uid for uid, action in tasks.BUILTIN_SCRIPTS.items() if action == "Resume queue")
                task = public_tasks.save(con, {"name": "During update", "enabled": True, "type": 101, "script": builtin})
                self.assertEqual(task["type"], 101)
                update_available = public_tasks.save(con, {"name": "Update notice", "type": 6, "script": builtin})
                self.assertEqual(update_available["type"], 100)
                candidate = {"version": "0.9.5"}
                controller = SimpleNamespace(pending=None, phase="preparing")
                self.assertTrue(maintenance.begin_update(app.db, candidate, controller))
                self.assertFalse(maintenance.begin_update(app.db, candidate, controller))
                self.assertEqual((controller.pending, controller.phase), (candidate, "draining"))
                self.assertTrue(maintenance.restart_ready.is_set())
                maintenance.draining.clear()
                self.assertTrue(maintenance.begin_update(app.db, candidate, controller))
                self.assertTrue(tasks.tick(con, data=app.DATA))
                self.assertEqual(con.execute("SELECT cause,slot,status FROM task_runs").fetchall(),
                                 [("Server updating", "release:0.9.5", "Complete")])
