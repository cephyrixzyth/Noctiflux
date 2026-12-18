import os
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import audit_log
import docker_mods


class DockerModsTests(unittest.TestCase):
    def setUp(self):
        self.con = sqlite3.connect(":memory:")
        self.addCleanup(self.con.close)
        self.con.execute("CREATE TABLE audit(user TEXT, action TEXT, stamp TEXT)")
        audit_log.setup(self.con)
        docker_mods.setup(self.con)
        self.con.commit()
        self.actor = ("test", "admin")
        self.ip = "127.0.0.1"

    def save(self, **fields):
        return docker_mods.save(self.con, fields, self.actor, self.ip)

    def test_group_move_and_script_round_trip(self):
        _, b, c, _ = [self.save(name=name, code="#!/bin/bash\r\ntrue\r\n")
                      for name in ("A", "B", "C", "D")]
        selected = [b["uid"], c["uid"]]
        docker_mods.move(self.con, selected, True, self.actor, self.ip)
        self.assertEqual([m["name"] for m in docker_mods.list_mods(self.con)], ["B", "C", "A", "D"])
        docker_mods.move(self.con, selected, True, self.actor, self.ip)
        self.assertEqual([m["name"] for m in docker_mods.list_mods(self.con)], ["B", "C", "A", "D"])
        docker_mods.move(self.con, selected, False, self.actor, self.ip)
        self.assertEqual([m["name"] for m in docker_mods.list_mods(self.con)], ["A", "B", "C", "D"])
        docker_mods.move(self.con, selected[::-1], True, self.actor, self.ip)
        self.assertEqual([m["name"] for m in docker_mods.list_mods(self.con)], ["B", "A", "C", "D"])
        docker_mods.move(self.con, [b["uid"]], False, self.actor, self.ip)
        b = self.save(uid=b["uid"], name="Mód: B", description="First line\nSecond line", enabled=True)
        self.assertEqual(b["order"], 2)
        self.assertEqual(docker_mods.manifest(self.con)[0]["uid"], b["uid"])
        imported = docker_mods.import_script("mod.sh", docker_mods.export(b))
        self.assertEqual(imported["name"], b["name"])
        self.assertEqual(imported["description"], b["description"])
        self.assertEqual(imported["code"] + "\n", b["code"])
        self.assertFalse(imported["enabled"])

    def test_retry_and_concurrent_reconcile_only_apply_remaining_changes(self):
        first = self.save(name="first", code='printf "%s\\n" "first:${1:-install}" >> "$TRACE"', enabled=True)
        second = self.save(name="second", code='[ -e "$TRACE.ready" ] || exit 23\nprintf "%s\\n" "second:${1:-install}" >> "$TRACE"', enabled=True)
        mods = docker_mods.manifest(self.con)
        with tempfile.TemporaryDirectory() as folder:
            trace = Path(folder) / "trace"
            with patch.dict(os.environ, {"TRACE":str(trace), "DOTNET_RUNNING_IN_CONTAINER":"true",
                                         "HELLFILES_MOD_STATE":str(Path(folder) / "state")}):
                with self.assertRaisesRegex(RuntimeError, "second exited with status 23"):
                    docker_mods.reconcile(lambda: mods)
                self.assertEqual(trace.read_text().splitlines(), ["first:install"])
                trace.with_suffix(".ready").touch()
                with ThreadPoolExecutor(2) as pool:
                    attempts = [pool.submit(docker_mods.reconcile, lambda: mods) for i in range(2)]
                    for attempt in attempts:
                        attempt.result()
                self.assertEqual(trace.read_text().splitlines(), ["first:install", "second:install"])
                docker_mods.set_state(self.con, first["uid"], False, self.actor, self.ip)
                docker_mods.delete(self.con, {second["uid"]}, self.actor, self.ip)
                docker_mods.reconcile(lambda: docker_mods.manifest(self.con))
                self.assertEqual(trace.read_text().splitlines(),
                                 ["first:install", "second:install", "second:--uninstall", "first:--uninstall"])
