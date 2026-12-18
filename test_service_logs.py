from contextlib import closing
from datetime import datetime, timedelta, timezone
import logging
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import service_logs


class ServiceLogTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.store = service_logs.Store(self.directory)
        self.stamp = datetime(2026, 11, 20, 12, tzinfo=timezone.utc)

    def record(self, level, text, source=None):
        record = logging.LogRecord("fixture", service_logs.LEVELS[level], __file__, 1, text, (), None)
        record.service_source = source
        with patch.object(service_logs, "now", return_value=self.stamp):
            self.store.handle(record)

    def test_capture_threshold_and_higher_severity_filter(self):
        self.record("DEBUG", "not written", "Fixture node")
        self.record("INFO", "NODE ready", "Fixture node")
        self.record("WARNING", "Node warning", "Fixture node")
        self.record("ERROR", "Node error", "Fixture node")
        self.record("INFO", "Server started")
        catalog = self.store.catalog()
        self.assertEqual({item["source"] for item in catalog}, {"Fixture node", "Server"})
        key = next(item["id"] for item in catalog if item["source"] == "Fixture node")
        result = self.store.search(key, {"q":["node"], "level":["WARNING"]})
        self.assertEqual([entry["message"] for entry in result["entries"]], ["Node warning", "Node error"])
        self.assertEqual(result["matches"], 2)
        self.assertEqual(self.store.search(key, {"level":["WARNING"],"higher":["0"]})["matches"], 1)
        self.assertEqual(self.store.search(key, {})["matches"], 3)
        logger = logging.getLogger("processing-node")
        with patch.object(logger, "log") as log:
            for tag, severity in (("DBUG", logging.DEBUG), ("ERRR", logging.ERROR)):
                message = f"2026-11-20 12:00:00 [{tag}] -> Shipped agent message"
                service_logs.external("Fixture node", message)
                log.assert_called_with(severity, "%s", message, extra={"service_source": "Fixture node"})
        with self.assertRaisesRegex(ValueError, "Invalid log filter"):
            self.store.search(key, {"level":["Unknown"]})

    def test_rotation_restart_and_retention_preserve_other_files_and_reject_links(self):
        self.store.configuration["retentionDays"] = 0
        earlier = self.stamp - timedelta(days=3)
        self.store.append(earlier, None, "INFO", "fixture", "Expired file")
        self.store.append(self.stamp, None, "INFO", "fixture", "Current file")
        with patch.object(service_logs, "MAX_BYTES", 180):
            self.record("INFO", "Separate segment " + "a" * 30)
        copy = service_logs.Store(self.directory)
        self.assertEqual(len(copy.catalog()), 3)
        note = copy.folder / "keep.txt"
        note.write_text("unmanaged")
        symlink = copy.folder / "server-2026-11-20-000999.jsonl"
        symlink.symlink_to(note)
        with self.assertRaises(OSError), copy.entries(symlink.name):
            pass
        with self.assertRaises(FileNotFoundError), copy.entries("../keep.txt"):
            pass
        with patch.object(service_logs, "now", return_value=self.stamp):
            copy.configure({**service_logs.DEFAULT, "retentionDays": 2})
        self.assertEqual(len(copy.catalog()), 2)
        self.assertTrue(note.is_file() and symlink.is_symlink())

    def test_settings_store_validates_types_and_retains_existing_values_on_failure(self):
        with closing(sqlite3.connect(":memory:")) as con:
            service_logs.setup(con)
            self.assertEqual(service_logs.settings(con), service_logs.DEFAULT)
            configured = {**service_logs.DEFAULT, "level":"WARNING", "logEveryRequest":True}
            with con:
                service_logs.save(con, configured)
            for invalid in ({"retentionDays":False},{"jobRetentionDays":-1},{"level":"warn"},{"verboseLibraries":"yes"}):
                with self.assertRaises(ValueError), con:
                    service_logs.save(con, {**configured, **invalid})
            self.assertEqual(service_logs.settings(con), configured)
            service_logs.save(con, {**configured, "jobRetentionDays": 0})
            legacy = {name: value for name, value in configured.items() if name != "jobRetentionDays"}
            self.assertEqual(service_logs.save(con, legacy)["jobRetentionDays"], 0)
