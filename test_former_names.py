"""An installation of Noctiflux 1.0 keeps its records and settings under the current feature names."""
from contextlib import closing
from email.message import Message
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

import former_names

ROOT = Path(__file__).resolve().parent


def setup(data):
    subprocess.run([sys.executable, "-c", "import app; app.setup()"], cwd=ROOT, check=True, timeout=60,
                   env={**os.environ, "NOCTIFLUX_DATA": str(data)}, capture_output=True)


def schema(path):
    with closing(sqlite3.connect(path)) as con:
        return {(kind, name, table) for kind, name, table in con.execute(
            "SELECT type,name,tbl_name FROM sqlite_schema WHERE name NOT GLOB 'sqlite_*'")}


def restore_former_schema(con):
    """Turn a current database into the one 1.0 left behind."""
    statements = con.execute("SELECT name,sql FROM sqlite_schema WHERE type IN ('trigger','index')").fetchall()
    known = {**former_names.SERVER_TRIGGERS, **former_names.SERVER_INDEXES}
    renamed = {**known, **former_names.SERVER_TABLES}
    recreate = []
    for old, new in known.items():
        ddl = dict(statements)[new]
        con.execute(f"DROP {'INDEX' if 'INDEX' in ddl.split()[:2] else 'TRIGGER'} {new}")
        for former, current in renamed.items():
            ddl = ddl.replace(current, former)
        recreate.append(ddl)
    for old, new in former_names.SERVER_TABLES.items():
        con.execute(f"ALTER TABLE {new} RENAME TO {old}")
    for ddl in recreate:
        con.execute(ddl)


class FormerNamesTests(unittest.TestCase):
    def test_a_server_database_keeps_its_records(self):
        with TemporaryDirectory() as folder:
            data = Path(folder)
            setup(data)
            path = data / "queue.sqlite"
            expected = schema(path)
            steps = json.dumps({"formulaDocument": {"Name": "Flux Video", "FluxUpload": True}, "steps": []})
            with closing(sqlite3.connect(path)) as con, con:
                restore_former_schema(con)
                con.execute("INSERT INTO jobs VALUES('a','clip.mkv','Flux Video',?,'Queued','','')", (steps,))
                con.execute("INSERT INTO flux_jobs(job,client,upload,media) VALUES('a','desk','u','Video')")
                con.execute("CREATE TABLE signed_search_cache_changes(seq INTEGER PRIMARY KEY,job,added)")
                con.execute("""CREATE TRIGGER search_cache_add_job AFTER INSERT ON jobs
                               BEGIN INSERT INTO signed_search_cache_changes(job,added) VALUES(NEW.id,1); END""")
                con.execute("CREATE TABLE drop_status_events(rowid INTEGER PRIMARY KEY AUTOINCREMENT,job,status)")
                con.execute("""CREATE TRIGGER drop_status_changed AFTER UPDATE OF status ON jobs
                               BEGIN INSERT INTO drop_status_events(job,status) VALUES(NEW.id,NEW.status); END""")
                con.execute("UPDATE flux_settings SET enabled=1")
                con.execute("INSERT INTO flux_connections VALUES('desk','hash','127.0.0.1',9e9)")
                con.execute("INSERT INTO flux_output_folders SELECT 'f','Movies','/srv/movies','id'")
                con.execute("INSERT INTO forge_settings VALUES(1,'https://compute.example','key')")
            setup(data)
            self.assertEqual(schema(path), expected)
            setup(data)
            with closing(sqlite3.connect(path)) as con, con:
                self.assertEqual(con.execute("SELECT enabled FROM draftboard_settings").fetchone(), (1,))
                self.assertEqual(con.execute("SELECT uid FROM draftboard_connections").fetchone(), ("desk",))
                self.assertEqual(con.execute("SELECT name FROM draftboard_output_folders").fetchone(), ("Movies",))
                self.assertEqual(con.execute("SELECT url,token FROM workshop_settings").fetchone(),
                                 ("https://compute.example", "key"))
                document = json.loads(con.execute("SELECT steps FROM jobs WHERE id='a'").fetchone()[0])["formulaDocument"]
                self.assertEqual(document, {"Name": "Flux Video", "DraftboardUpload": True})
                before = con.execute("SELECT COUNT(*) FROM draftboard_state_events").fetchone()[0]
                con.execute("UPDATE jobs SET status='Running' WHERE id='a'")
                self.assertEqual(con.execute("SELECT COUNT(*) FROM draftboard_state_events").fetchone()[0], before + 1)

    def test_a_workshop_queue_keeps_its_records(self):
        import workshop_service

        with TemporaryDirectory() as folder:
            data = Path(folder)
            with closing(sqlite3.connect(data / "forge.sqlite")) as con, con:
                workshop_service.initialize_schema(con)
                con.execute("CREATE INDEX forge_queue ON tasks(state,created)")
                con.execute("CREATE TABLE forge_console_owner(id INTEGER PRIMARY KEY, login, salt, digest)")
                con.execute("INSERT INTO forge_console_owner VALUES(1,'chris','s','d')")
                con.execute("INSERT INTO task_settings VALUES('Kept','{}')")
            store = workshop_service.Store(data, workshop_service.SlotLimit(), None)
            try:
                with closing(store.connect()) as con:
                    self.assertEqual(con.execute("SELECT login FROM workshop_console_owner").fetchone(), ("chris",))
                    self.assertEqual(con.execute("SELECT kind FROM task_settings WHERE kind='Kept'").fetchone(), ("Kept",))
                    self.assertFalse(con.execute("SELECT 1 FROM sqlite_schema WHERE name GLOB 'forge_*'").fetchone())
            finally:
                store.close()
            self.assertFalse((data / "forge.sqlite").exists())

    def test_settings_paths_and_clients_from_before_still_work(self):
        environment = {"FORGE_DB_CONNECTION": "old", "NOCTIFLUX_FORGE_TASK_DAYS": "3", "NOCTIFLUX_WORKSHOP_TASK_DAYS": "9"}
        former_names.adopt_environment(environment)
        self.assertEqual(environment["WORKSHOP_DB_CONNECTION"], "old")
        self.assertEqual(environment["NOCTIFLUX_WORKSHOP_TASK_DAYS"], "9")
        with TemporaryDirectory() as folder:
            path = Path(folder) / "workshop-argos"
            self.assertEqual(former_names.installed(path), path)
            path.with_name("forge-argos").mkdir()
            self.assertEqual(former_names.installed(path).name, "forge-argos")
            path.mkdir()
            self.assertEqual(former_names.installed(path), path)
        for old, new in (("/flux/authorize?client_id=a", "/draftboard/authorize?client_id=a"),
                         ("/api/flux", "/api/draftboard"), ("/api/flux?a=1", "/api/draftboard?a=1"),
                         ("/flux.js", "/flux.js"), ("/api/fluxes", "/api/fluxes")):
            headers = Message()
            headers["X-Flux-Video"] = "{}"
            handler = SimpleNamespace(path=old, headers=headers)
            former_names.adopt_request(handler)
            self.assertEqual((handler.path, headers["X-Draftboard-Video"]), (new, "{}"))

    def test_a_worker_on_the_former_version_gets_the_names_it_knows(self):
        def job():
            return {"workshop": {"url": "u"}, "steps": {"formulaDocument": {"DraftboardUpload": True}}}

        self.assertEqual(former_names.worker_job(job(), {"X-Forge-Settings": "1"}),
                         {"forge": {"url": "u"}, "steps": {"formulaDocument": {"FluxUpload": True}}})
        self.assertEqual(former_names.worker_job(job(), {"X-Workshop-Settings": "1"}), job())
        self.assertEqual(former_names.worker_job({**job(), "steps": ["copy"]}, {"X-Forge-Settings": "1"})["steps"], ["copy"])


if __name__ == "__main__":
    unittest.main()
