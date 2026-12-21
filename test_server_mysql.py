import gzip
import io
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from contextlib import ExitStack, closing, contextmanager
from unittest.mock import patch
from urllib.parse import urlsplit, urlunsplit
from urllib.request import Request, urlopen
from uuid import uuid4
from zipfile import ZipFile

import app
import credential_store
from forge_db import mysql_parameters
import plugin_settings
import server_database
import server_mysql


MYSQL = os.environ.get("NOCTIFLUX_TEST_SERVER_MYSQL", "")


@contextmanager
def disposable_database():
    import pymysql

    options = mysql_parameters(MYSQL)
    name = "hf_transfer_" + uuid4().hex
    with closing(pymysql.connect(**options, autocommit=True)) as owner, owner.cursor() as cursor:
        cursor.execute(f"CREATE DATABASE {server_mysql.identifier(name)} DEFAULT CHARACTER SET ascii")
        try:
            if MYSQL.lower().startswith(("mysql://", "mariadb://")):
                yield urlunsplit(urlsplit(MYSQL)._replace(path="/" + name))
            else:
                yield MYSQL.rstrip("; \t\n") + ";Database=" + name
        finally:
            cursor.execute(f"DROP DATABASE {server_mysql.identifier(name)}")


@unittest.skipUnless(MYSQL, "Requires a disposable MySQL-family server")
class ServerMySQLTests(unittest.TestCase):
    def test_failure_scratch_transfers_and_recovers_on_mysql_family(self):
        from test_server_database import exercise_failure_scratch_transfer

        for source_state in ("current", "legacy", "empty"):
            with self.subTest(source=source_state), disposable_database() as config:
                exercise_failure_scratch_transfer(self, config, source_state)

    def test_signed_failure_duplication_uses_mysql(self):
        import test_server_database

        with disposable_database() as config:
            test_server_database.ServerDatabaseTests.exercise_signed_failure_case(
                self, config, "test_signed_duplicate_keeps_a_failure_workflow_and_rebinds_its_parts")

    def test_signed_failure_editing_uses_mysql(self):
        import test_server_database

        with disposable_database() as config:
            test_server_database.ServerDatabaseTests.exercise_signed_failure_case(
                self, config, "test_signed_failure_save_rename_delete_and_desk_recovery")

    def test_signed_type_changes_use_mysql(self):
        import test_server_database

        with disposable_database() as config:
            test_server_database.ServerDatabaseTests.exercise_signed_failure_case(
                self, config, "test_signed_workflow_type_changes_preserve_identity_and_revisions",
                upgrade_type_schema=True)

    def test_signed_default_flags_use_mysql(self):
        import test_server_database

        with disposable_database() as config:
            test_server_database.ServerDatabaseTests.exercise_signed_failure_case(
                self, config, "test_signed_save_keeps_default_flags_and_dispatches_one_handler_in_creation_order",
                upgrade_default_schema=True)

    def test_watched_failure_runs_use_mysql(self):
        import test_server_database

        with disposable_database() as config:
            test_server_database.ServerDatabaseTests.exercise_signed_failure_case(
                self,config,"test_watched_failure_runs_saved_assignment_before_default",
                upgrade_assignment_schema=True)

    def test_terminal_failure_tasks_use_mysql_family(self):
        from test_server_database import ServerDatabaseTests

        with disposable_database() as config:
            ServerDatabaseTests.exercise_signed_failure_case(self, config, "test_signed_failure_dispatch_uses_settled_status")

    def transfer(self, config, *arguments):
        return subprocess.check_output([sys.executable, server_database.__file__, *map(str, arguments)],
                                       env={**os.environ, server_database.CONNECTION_SETTING: config},
                                       text=True, timeout=60)

    @contextmanager
    def transferred_server(self, data):
        with disposable_database() as config:
            server_database.prepare(config, data / "queue.sqlite")

            @contextmanager
            def server():
                with ExitStack() as guard:
                    yield server_database.open_server(config, data, guard)

            yield server

    @contextmanager
    def attached_server(self, data):
        with self.transferred_server(data) as server, server() as connect:
            yield connect

    def test_runtime_lifecycle_triggers(self):
        import audit_log
        import test_server_database

        with tempfile.TemporaryDirectory() as folder, disposable_database() as config, ExitStack() as guard:
            data = Path(folder)
            connect = server_database.open_server(config, data, guard)
            with ExitStack() as duplicate:
                with self.assertRaisesRegex(ValueError, "already owns"):
                    server_database.open_server(config, data / "second", duplicate)
            with closing(connect()) as con, con:
                test_server_database.ServerDatabaseTests.exercise_job_triggers(self, con)
            with closing(connect()) as con:
                before, = con.execute("SELECT count(*) FROM audit_events").fetchone()
                with self.assertRaisesRegex(ValueError, "Rollback fixture"):
                    with con:
                        audit_log.watch(con, "/settings", ("rollback fixture", "admin"), "127.0.0.1")
                        con.execute("UPDATE settings SET paused=1")
                        self.assertEqual(con.execute("SELECT count(*) FROM audit_events").fetchone(), (before + 1,))
                        raise ValueError("Rollback fixture")
                with con:
                    self.assertEqual(con.execute("SELECT paused FROM settings").fetchone(), (0,))
                    con.execute("UPDATE settings SET scan_when_paused=1")
                    self.assertEqual(con.execute("SELECT count(*) FROM audit_events").fetchone(), (before,))
            self.assertFalse((data / "queue.sqlite").exists())

    def test_signed_file_queries_use_provider_projections(self):
        import test_server_database

        @contextmanager
        def database(data):
            with self.attached_server(data) as connect:
                with closing(connect()) as con:
                    yield con

        test_server_database.ServerDatabaseTests.exercise_signed_file_queries(self, database)

    def test_parallel_claims_use_the_same_policy(self):
        import test_server_database

        test_server_database.ServerDatabaseTests.exercise_parallel_claims(self, self.attached_server)

    def test_restore_recovers_on_both_sides_of_commit(self):
        import test_server_database

        with disposable_database() as config:
            test_server_database.ServerDatabaseTests.exercise_restore_recovery(self, config)

    def test_restart_recovers_interrupted_shadow_tables(self):
        import maintenance
        import server_backups
        import server_restore

        self.enterContext(patch.object(maintenance, "restart_supported", True))
        self.addCleanup(maintenance.draining.clear)
        with tempfile.TemporaryDirectory() as folder, disposable_database() as config:
            data = Path(folder)
            with ExitStack() as guard:
                connect = server_database.open_server(config, data, guard)
                with closing(connect()) as con:
                    record = server_backups.run(con, data, manual=True)
                    with con:
                        con.execute("UPDATE flows SET name='Before the interrupted restore' WHERE id=1")
                    ticket = server_restore.stage(con, data, ("admin", "admin"), "127.0.0.1", key=record["id"])
            with ExitStack() as guard, patch.object(server_restore, "publish_import", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    server_database.open_server(config, data, guard)
            self.assertTrue(server_restore.state(data)["pending"])
            with server_mysql.connection(config, read_only=True) as raw, raw.cursor() as cursor:
                cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")
                self.assertTrue(any(name.startswith("_hf_new_" + ticket["id"]) for name, in cursor))
                cursor.execute("SELECT name FROM flows WHERE id=1")
                self.assertEqual(cursor.fetchone(), ("Before the interrupted restore",))
            with ExitStack() as guard:
                connect = server_database.open_server(config, data, guard)
                with closing(connect()) as con:
                    self.assertEqual(con.execute("SELECT name FROM flows WHERE id=1").fetchone(),
                                     ("Before the interrupted restore",))
                    self.assertFalse(any(ticket["id"] in name for name, in con.execute("SELECT name FROM sqlite_master")))
            state = server_restore.state(data)
            self.assertFalse(state["pending"])
            self.assertEqual((state["last"]["id"], state["last"]["outcome"]), (ticket["id"], "Rolled back"))

    def test_oidc_consumes_callback_state_once(self):
        import oidc_login

        with tempfile.TemporaryDirectory() as folder, disposable_database() as config, ExitStack() as guard:
            connect = server_database.open_server(config, Path(folder), guard)
            settings = {"issuer": "https://fixture.example/", "client": "fixture",
                        "callback": "http://127.0.0.1/oidc/callback"}
            handler = SimpleNamespace(path="/oidc/callback?state=fixture-state&code=fixture-code",
                                      headers={"Cookie": "hf_oidc=fixture-browser"})
            with closing(connect()) as con, con:
                con.execute("""INSERT INTO oidc_transactions(state,browser,nonce,verifier,issuer,client,callback,expires)
                    VALUES(?,?,'nonce','verifier',?,?,?,?)""",
                            (oidc_login.digest("fixture-state"), oidc_login.digest("fixture-browser"), *settings.values(),
                             int(time.time()) + 30))
            with patch.object(oidc_login, "metadata", side_effect=oidc_login.SignInError("Offline fixture")):
                with closing(connect()) as con:
                    with self.assertRaisesRegex(oidc_login.SignInError, "Offline fixture"):
                        oidc_login.callback(handler, con, settings)
                with closing(connect()) as con:
                    with self.assertRaisesRegex(oidc_login.SignInError, "Invalid or expired login state"):
                        oidc_login.callback(handler, con, settings)

    def test_http_runtime_local_workflow_and_restart(self):
        node_token = "disposable-mysql-family-fixture-node"

        def port():
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                return str(listener.getsockname()[1])

        def call(endpoint, route, body=None, headers=None):
            with urlopen(Request(endpoint + route, data=body, headers=headers or {}), timeout=3) as response:
                return response.read()

        def post(endpoint, route, value):
            return json.loads(call(endpoint, route, json.dumps(value).encode(), {"Content-Type": "application/json"}))

        def wait_for_restore(endpoint, ticket):
            for _ in range(140):
                try:
                    maintenance = json.loads(call(endpoint, "/system-maintenance"))
                    if maintenance["bootId"] != ticket["bootId"]:
                        state = json.loads(call(endpoint, "/backups"))["restore"]
                        if state["last"] and state["last"]["id"] == ticket["id"]:
                            self.assertEqual(state["last"]["outcome"], "Restored", state)
                            return state["last"]
                except OSError:
                    pass
                time.sleep(.1)
            self.fail("Noctiflux did not restart and report the restore receipt")

        @contextmanager
        def server(data, config):
            assigned, drop = port(), port()
            while drop == assigned:
                drop = port()
            env = {**os.environ, "NOCTIFLUX_DATA": str(data), "NOCTIFLUX_SERVER_DATABASE": config,
                   "PORT": assigned, "NOCTIFLUX_DROP_PORT": drop, "NOCTIFLUX_LISTEN": "127.0.0.1",
                   "NOCTIFLUX_NODE_TOKEN": node_token}
            env.pop("NOCTIFLUX_ADMIN_PASSWORD", None)
            endpoint = "http://127.0.0.1:" + assigned
            with tempfile.TemporaryFile(mode="w+") as logs:
                process = subprocess.Popen([sys.executable, "app.py"], cwd=app.ROOT, env=env, stdout=logs, stderr=logs)
                try:
                    for _ in range(120):
                        try:
                            json.loads(call(endpoint, "/api"))
                            break
                        except OSError:
                            if process.poll() is not None:
                                raise RuntimeError("Noctiflux exited during MySQL-family startup")
                            time.sleep(.1)
                    else:
                        raise TimeoutError("Noctiflux did not serve the MySQL-family console")
                    yield endpoint
                except Exception:
                    logs.seek(0)
                    print(logs.read()[-8000:], file=sys.stderr)
                    raise
                finally:
                    if process.poll() is None:
                        process.terminate()
                        try:
                            process.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait(timeout=5)

        with tempfile.TemporaryDirectory() as folder, disposable_database() as config:
            data = Path(folder)
            sample = b"Noctiflux MySQL-family HTTP workflow"

            def archive(endpoint, content, *, poll=False):
                key = json.loads(call(endpoint, "/upload", content, {
                    "Content-Type": "application/octet-stream", "X-Filename": "queue.txt", "X-Flow": "1",
                }))["id"]
                if poll:
                    subprocess.run([sys.executable, "remote.py", "--server", endpoint, "--name", "External runner", "--once"],
                                   check=True, cwd=app.ROOT, timeout=12,
                                   env={**os.environ, "NOCTIFLUX_NODE_TOKEN": node_token})
                for _ in range(80):
                    status = json.loads(call(endpoint, "/job-status/" + key))
                    if status["status"] in ("Complete", "Failed"):
                        break
                    time.sleep(.1)
                self.assertEqual(status["status"], "Complete", status)
                self.assertEqual(gzip.decompress(call(endpoint, "/output/" + key)), content)
                return key

            with server(data, config) as endpoint:
                key = archive(endpoint, sample)
                self.assertEqual(json.loads(call(endpoint, "/api/reports/elements")),
                                 [{"element": "Gzip compress", "count": 1}])
                post(endpoint, "/flows", {"name": "Private flow 🧪", "steps": ["Copy file"]})
                flows = json.loads(call(endpoint, "/api"))["flows"]
                flow = next(item for item in flows if item["name"] == "Private flow 🧪")["id"]
                post(endpoint, "/flows", {"id": flow, "version": 0, "name": "Revised flow", "steps": ["Copy file"]})
                self.assertEqual(json.loads(call(endpoint, f"/revisions/{flow}"))[0]["name"], "Private flow 🧪")
                record = post(endpoint, "/backups", {"action": "create"})["backups"][0]
                archive_bytes = call(endpoint, "/backup-download/" + record["id"])
                with ZipFile(io.BytesIO(archive_bytes)) as snapshot:
                    copy = data / "backup-test.sqlite"
                    copy.write_bytes(snapshot.read("queue.sqlite"))
                with closing(sqlite3.connect(copy)) as con:
                    self.assertEqual(con.execute("SELECT status FROM jobs WHERE id=?", (key,)).fetchone(), ("Complete",))
                    audit = con.execute("SELECT action,revision,changes FROM audit_events WHERE kind='Flow' ORDER BY id").fetchall()
                    self.assertEqual([(action, revision) for action, revision, _ in audit], [("Created", 0), ("Updated", 1)])
                    self.assertTrue(all("Private flow" not in changes and "Revised flow" not in changes
                                        and "[redacted]" in changes for _, _, changes in audit))
                post(endpoint, "/flows", {"id": flow, "version": 1, "name": "After backup", "steps": ["Copy file"]})
                ticket = post(endpoint, "/backups", {"action": "restore", "id": record["id"]})
                wait_for_restore(endpoint, ticket)
                self.assertEqual(next(item["name"] for item in json.loads(call(endpoint, "/api"))["flows"]
                                      if item["id"] == flow), "Revised flow")
                self.assertEqual(gzip.decompress(call(endpoint, "/output/" + key)), sample)
                upload = json.loads(call(endpoint, "/backups/import", archive_bytes, {"Content-Type": "application/zip"}))
                receipt = wait_for_restore(endpoint, upload)
                self.assertEqual(receipt["backupId"], upload["id"])
                self.assertEqual(call(endpoint, "/backup-download/" + receipt["backupId"]), archive_bytes)
            self.assertFalse((data / "queue.sqlite").exists())
            with server(data, config) as endpoint:
                self.assertEqual(json.loads(call(endpoint, "/job-status/" + key))["status"], "Complete")
                self.assertEqual(gzip.decompress(call(endpoint, "/output/" + key)), sample)
                post(endpoint, "/settings", {"runners": 0})
                archive(endpoint, b"Gzip after restart on an external runner", poll=True)

    def test_main_database_round_trip(self):
        import pymysql

        # Use a separate catalog and let the transfer use the supplied connection settings.
        with tempfile.TemporaryDirectory() as folder, disposable_database() as config:
            original = Path(folder) / "source"
            job = uuid4().hex
            sample = b"Queued before the MySQL-family database transfer"
            with patch.object(app, "DATA", original):
                app.setup()
                with closing(app.db()) as con, con:
                    flow, steps = con.execute("SELECT name,steps FROM flows WHERE id=1").fetchone()
                    con.execute("INSERT INTO jobs VALUES(?,'sample.txt',?,?,'Queued','','')", (job, flow, steps))
                    plugin_settings.store(con, "Archive Fixture", {"access_token": "fixture ♥"})
                    con.execute("CREATE TABLE copy_probe(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT COLLATE NOCASE UNIQUE, item BLOB)")
                    con.execute("INSERT INTO copy_probe VALUES(0,?,?)", ("Straße 🧪 " + "x" * 4200, bytes(range(256)) * 500))
                    con.execute("INSERT INTO copy_probe VALUES(9,'Ä',X'00')")
                    con.execute("INSERT INTO copy_probe VALUES(10,'ä',X'01')")
                    con.execute("INSERT INTO copy_probe VALUES(3000000000,'temporary',NULL)")
                    con.execute("DELETE FROM copy_probe WHERE id=3000000000")
                    con.execute("PRAGMA user_version=42")
            source = original / "queue.sqlite"
            with closing(sqlite3.connect(source)) as sqlite:
                counts = {name: sqlite.execute(f"SELECT COUNT(*) FROM {server_database.identifier(name)}").fetchone()[0]
                          for kind, name, _, _ in server_database.inventory(sqlite) if kind == "table"}
            self.assertGreaterEqual(len(counts), 126)
            self.assertEqual(counts["copy_probe"], 3)
            message = self.transfer(config, "--restore", source)
            self.assertIn(f"Verified {sum(counts.values())} rows in {len(counts)} tables", message)
            with server_mysql.connection(config, read_only=False) as con, con.cursor() as cursor:
                with self.assertRaises(pymysql.IntegrityError):
                    cursor.execute("INSERT INTO copy_probe(name) VALUES(%s)", ("sTRAßE 🧪 " + "x" * 4200,))
                cursor.execute("INSERT INTO copy_probe(name,item) VALUES('after migration',_binary X'00FF')")
                self.assertGreater(cursor.lastrowid, 3000000000)
                new_id = cursor.lastrowid
                cursor.execute("INSERT INTO copy_probe(name) VALUES('deleted server row')")
                last_id = cursor.lastrowid
                cursor.execute("DELETE FROM copy_probe WHERE id=%s", (last_id,))
                con.commit()
            with ExitStack() as guard:
                connect = server_database.open_server(config, original, guard)
                with closing(connect()) as con:
                    self.assertEqual(con.execute("SELECT * FROM copy_probe WHERE id=?", (new_id,)).fetchone(),
                                     (new_id, "after migration", b"\x00\xff"))
                    self.assertEqual(plugin_settings.values(con, "Archive Fixture"), {"access_token": "fixture ♥"})
                    self.assertEqual(con.execute("SELECT status FROM jobs WHERE id=?", (job,)).fetchone(), ("Queued",))
            output = Path(folder) / "restored" / "queue.sqlite"
            output.parent.mkdir()
            with self.assertRaisesRegex(ValueError, "credential key"):
                server_database.export(config, output)
            self.assertFalse(output.exists())
            message = self.transfer(config, "--backup", output, "--key-file", credential_store.key_path(source))
            self.assertIn(f"Verified {sum(counts.values()) + 1} rows in {len(counts)} tables", message)
            self.assertEqual(credential_store.key_path(output).read_bytes(), credential_store.key_path(source).read_bytes())
            with closing(sqlite3.connect(output)) as con, closing(sqlite3.connect(source)) as before:
                self.assertEqual(con.execute("PRAGMA user_version").fetchone(), (42,))
                self.assertEqual(plugin_settings.values(con, "Archive Fixture"), {"access_token": "fixture ♥"})
                self.assertEqual(con.execute("SELECT * FROM copy_probe ORDER BY id").fetchall(),
                                 before.execute("SELECT * FROM copy_probe ORDER BY id").fetchall()
                                 + [(new_id, "after migration", b"\x00\xff")])
                self.assertEqual(con.execute("SELECT seq FROM sqlite_sequence WHERE name='copy_probe'").fetchone(), (last_id,))
            work = output.parent / job
            work.mkdir()
            (work / "input").write_bytes(sample)
            with patch.object(app, "DATA", output.parent):
                app.setup()
                with patch.object(app, "runner_count", 1), patch.object(app.wake, "wait", side_effect=StopIteration):
                    with self.assertRaises(StopIteration):
                        app.process(0)
            self.assertEqual(gzip.decompress((work / "output").read_bytes()), sample)

    def test_failed_transfer_leaves_the_catalog_reusable(self):
        with tempfile.TemporaryDirectory() as folder, disposable_database() as config:
            with patch.object(app, "DATA", Path(folder)):
                app.setup()
                with closing(app.db()) as source, source:
                    source.execute("CREATE TABLE copy_unhandled(value INTEGER CHECK(value>=0))")
                path = Path(folder) / "queue.sqlite"
                with self.assertRaisesRegex(ValueError, "Unsupported SQLite check"):
                    server_database.prepare(config, path)
                with server_mysql.connection(config, read_only=True) as con, con.cursor() as cursor:
                    cursor.execute("SELECT 1 FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE()")
                    self.assertIsNone(cursor.fetchone())
                with closing(app.db()) as source, source:
                    source.execute("DROP TABLE copy_unhandled")
                with server_mysql.connection(config, read_only=False) as con, con.cursor() as cursor:
                    prefix = "_hf_" + uuid4().hex
                    cursor.execute(f"CREATE TABLE {server_mysql.identifier(server_mysql.PENDING)} (snapshot LONGTEXT) "
                                   "ENGINE=InnoDB COMMENT=%s", (server_mysql.JOURNAL_PREFIX + prefix,))
                    cursor.execute(f"CREATE TABLE {server_mysql.identifier(prefix + '_1')} (id INTEGER) ENGINE=InnoDB")
                    cursor.execute("CREATE TABLE unrelated (id INTEGER) ENGINE=InnoDB")
                    with self.assertRaisesRegex(ValueError, "empty MySQL or MariaDB database"):
                        server_database.prepare(config, path)
                    cursor.execute(f"SELECT COUNT(*) FROM {server_mysql.identifier(prefix + '_1')}")
                    self.assertEqual(cursor.fetchone(), (0,))
                    cursor.execute("DROP TABLE unrelated")
                server_database.prepare(config, path)
                with self.assertRaisesRegex(ValueError, "empty MySQL or MariaDB database"):
                    server_database.prepare(config, path)
