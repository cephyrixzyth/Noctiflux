from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime, timezone
import base64
import gzip
import hashlib
import hmac
from http.cookiejar import CookieJar
import io
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
from threading import Barrier
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import HTTPCookieProcessor, Request, build_opener
from uuid import UUID, uuid4
from zipfile import ZipFile

import app
import agents
import audit_log
import credential_store
import server_database
import server_database_triggers


PG = os.environ.get("NOCTIFLUX_TEST_SERVER_POSTGRES", "")


def exercise_failure_scratch_transfer(test, config, source_state):
    import failure_flows

    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        data = root / "external"
        if source_state != "empty":
            source = root / "source"
            with patch.object(app, "DATA", source):
                app.setup()
                with closing(app.db()) as con, con:
                    if source_state == "legacy":
                        for trigger in ("on_job_failure", "task_job_change", "task_failure_handler_finished",
                                        "release_deleted_job_terminal_tasks"):
                            con.execute(f"DROP TRIGGER {trigger}")
                        con.execute("DROP INDEX failure_task_ownership")
                        con.execute("ALTER TABLE failure_runs DROP COLUMN owns_terminal_tasks")
                        con.execute("ALTER TABLE failure_runs DROP COLUMN active_step")
                        con.execute("ALTER TABLE failure_flows DROP COLUMN entry_step")
                        con.execute("DROP INDEX failure_scratch_cleanup")
                        con.execute("DROP TRIGGER retain_retired_failure_scratch")
                        con.execute("DROP TABLE retired_failure_scratch")
                        con.execute("ALTER TABLE failure_runs DROP COLUMN runner_context")
                        con.execute("ALTER TABLE failure_runs DROP COLUMN scratch_owned")
                    con.execute("INSERT INTO failure_runs(id,job,status,reason) VALUES(177,'prior','Failed','fixture history')")
            counts = server_database.prepare(config, source / "queue.sqlite")
            test.assertEqual(counts["failure_runs"], 1)
        locations = {}
        for job in ("finished", "pending", "removed"):
            runner = {"RunnerUid": str(uuid4())}
            path = failure_flows.script_scratch_path(data / job, runner)
            path.mkdir(parents=True)
            (path / "fixture.txt").write_text(job)
            locations[job] = runner, path
        with ExitStack() as guard:
            connect = server_database.open_server(config, data, guard)
            with ExitStack() as contender, test.assertRaisesRegex(ValueError, "already owns"):
                server_database.open_server(config, data, contender)
            with closing(connect()) as con, con:
                prior = con.execute("""SELECT id,reason,scratch_owned,owns_terminal_tasks
                    FROM failure_runs WHERE job='prior'""").fetchall()
                test.assertEqual(prior, [] if source_state == "empty" else [(177, "fixture history", 0, 0)])
                for id_, (job, (runner, _)) in enumerate(locations.items(), start=250):
                    status = "Complete" if job == "finished" else "Pending"
                    con.execute("""INSERT INTO failure_runs(id,job,status,runner_context,scratch_owned)
                        VALUES(?,?,?,?,1)""", (id_, job, status, json.dumps(runner)))
                con.execute("DELETE FROM failure_runs WHERE job='removed'")
                test.assertEqual(con.execute("SELECT job,runner FROM retired_failure_scratch").fetchall(),
                                 [("removed", locations["removed"][0]["RunnerUid"])])
        with ExitStack() as guard:
            connect = server_database.open_server(config, data, guard)
            with closing(connect()) as con:
                failure_flows.clean_script_scratch(con, data)
                test.assertEqual(con.execute("""SELECT job,status,scratch_owned FROM failure_runs
                    WHERE id>=250 ORDER BY id""").fetchall(),
                    [("finished", "Complete", 0), ("pending", "Pending", 1)])
                test.assertEqual(con.execute("SELECT COUNT(*) FROM retired_failure_scratch").fetchone(), (0,))
        for job, (_, path) in locations.items():
            test.assertEqual(path.exists(), job == "pending")
        portable = root / "portable.sqlite"
        server_database.export(config, portable)
        with closing(sqlite3.connect(portable)) as con, con:
            test.assertEqual(con.execute("PRAGMA quick_check").fetchone(), ("ok",))
            test.assertEqual(con.execute("SELECT sql FROM sqlite_schema WHERE name='failure_scratch_cleanup'").fetchone(),
                             (failure_flows.SCRATCH_CLEANUP_INDEX,))
            test.assertEqual(con.execute("SELECT sql FROM sqlite_schema WHERE name='failure_task_ownership'").fetchone(),
                             (failure_flows.TERMINAL_TASK_INDEX,))
            con.execute("DELETE FROM failure_runs WHERE job='pending'")
            test.assertEqual(con.execute("SELECT job,runner FROM retired_failure_scratch").fetchall(),
                             [("pending", locations["pending"][0]["RunnerUid"])])


@contextmanager
def disposable_schema(config):
    from psycopg.conninfo import conninfo_to_dict

    schema = "hf_transfer_" + uuid4().hex
    name = server_database.identifier(schema)
    dsn, options = server_database.postgres_parameters(config)
    with server_database.postgres(config, read_only=False) as con:
        con.execute(f"CREATE SCHEMA {name}")
    fields = {**conninfo_to_dict(dsn), **options}
    fields["options"] = f"{fields.get('options', '')} -c search_path={schema}".strip()
    isolated = "postgresql:///?" + urlencode(fields, quote_via=quote)
    try:
        yield isolated
    finally:
        with server_database.postgres(config, read_only=False) as con:
            con.execute(f"DROP SCHEMA {name} CASCADE")


@unittest.skipUnless(PG, "Requires a disposable PostgreSQL database")
class ServerDatabaseTests(unittest.TestCase):
    def test_signed_failure_duplication_uses_postgres(self):
        with disposable_schema(PG) as config:
            self.exercise_signed_failure_case(config, "test_signed_duplicate_keeps_a_failure_workflow_and_rebinds_its_parts")

    def test_signed_failure_editing_uses_postgres(self):
        with disposable_schema(PG) as config:
            self.exercise_signed_failure_case(config, "test_signed_failure_save_rename_delete_and_desk_recovery")

    def test_signed_type_changes_use_postgres(self):
        with disposable_schema(PG) as config:
            self.exercise_signed_failure_case(config, "test_signed_workflow_type_changes_preserve_identity_and_revisions",
                                              upgrade_type_schema=True)

    def test_signed_default_flags_use_postgres(self):
        with disposable_schema(PG) as config:
            self.exercise_signed_failure_case(config, "test_signed_save_keeps_default_flags_and_dispatches_one_handler_in_creation_order",
                                              upgrade_default_schema=True)

    def test_watched_failure_runs_use_postgres(self):
        with disposable_schema(PG) as config:
            self.exercise_signed_failure_case(config,"test_watched_failure_runs_saved_assignment_before_default",
                                              upgrade_assignment_schema=True)

    def test_terminal_failure_tasks_use_postgres(self):
        with disposable_schema(PG) as config:
            self.exercise_signed_failure_case(config, "test_signed_failure_dispatch_uses_settled_status")

    def exercise_signed_failure_case(self, config, method, *, upgrade_type_schema=False, upgrade_default_schema=False,
                                     upgrade_assignment_schema=False):
        from test_public_api import PublicWorkflowTests

        fixture = PublicWorkflowTests(method)
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        if upgrade_type_schema:
            with fixture.con:
                fixture.con.execute("DROP TABLE flow_type_links")
        if upgrade_default_schema:
            from flow_lifecycle import CREATION_ORDER_TRIGGERS

            with fixture.con:
                for trigger in CREATION_ORDER_TRIGGERS:
                    fixture.con.execute(f"DROP TRIGGER {trigger}")
                fixture.con.execute("DROP TRIGGER on_job_failure")
                fixture.con.execute("DROP TABLE flow_creation_order")
                fixture.con.execute("CREATE UNIQUE INDEX default_failure ON failure_flows(is_default) WHERE is_default=1")
                fixture.con.execute("""CREATE TRIGGER on_job_failure AFTER UPDATE OF status ON jobs
                    WHEN NEW.status='Failed' AND OLD.status!='Failed' BEGIN
                    INSERT INTO failure_runs(job,handler,steps,element,flow,reason,filename)
                      SELECT NEW.id,name,steps,OLD.stage,NEW.flow,NEW.stage,NEW.name FROM failure_flows
                      WHERE is_default=1 AND enabled=1;
                    END""")
        if upgrade_assignment_schema:
            from failure_flows import DEFAULT_TRIGGER

            with fixture.con:
                fixture.con.execute("DROP TRIGGER on_job_failure")
                fixture.con.execute("DROP TABLE assigned_failure_runs")
                fixture.con.execute(DEFAULT_TRIGGER.replace(
                    "\nAND NOT EXISTS (SELECT 1 FROM assigned_failure_runs WHERE job=NEW.id)", ""))
        server_database.prepare(config, fixture.data / "queue.sqlite")
        with ExitStack() as guard:
            connect = server_database.open_server(config, fixture.data, guard)
            with closing(connect()) as con:
                fixture.con = con
                getattr(fixture, method)()
            if upgrade_type_schema:
                output = fixture.folder / "type-roundtrip.sqlite"
                with closing(sqlite3.connect(output)) as local, local:
                    server_database.copy_to_sqlite(config, local)
                    key, identifier = local.execute("SELECT flow,uid FROM flow_type_links").fetchone()
                    self.assertEqual(str(UUID(identifier)),identifier)
                    self.assertEqual(local.execute("SELECT flow_id FROM libraries").fetchone(),(key,))
                    self.assertGreater(local.execute("SELECT count(*) FROM revisions WHERE flow=?", (key,)).fetchone()[0],1)
            if upgrade_default_schema:
                from failure_flows import DEFAULT_TRIGGER

                with closing(sqlite3.connect(":memory:")) as local, local:
                    server_database.copy_to_sqlite(config, local)
                    self.assertIsNone(local.execute("SELECT 1 FROM sqlite_master WHERE name='default_failure'").fetchone())
                    self.assertEqual(local.execute("SELECT sql FROM sqlite_master WHERE name='on_job_failure'").fetchone(),
                                     (DEFAULT_TRIGGER,))
                    exported = local.execute("SELECT job, COUNT(*) FROM failure_runs GROUP BY job").fetchall()
                    attempts = [1, 2, 3, "both-disabled", 4, 5, 6, 7]
                    self.assertCountEqual(exported, [(f"default-fixture-{attempt}", 1) for attempt in attempts])

    def test_postgres_restore_recovers_on_both_sides_of_commit(self):
        with disposable_schema(PG) as config:
            self.exercise_restore_recovery(config)

    def exercise_restore_recovery(self, config):
        import maintenance
        import plugin_settings
        import server_backups
        import server_restore

        self.enterContext(patch.object(maintenance, "restart_supported", True))
        self.addCleanup(maintenance.draining.clear)
        actor = ("admin", "admin")
        archived = {"access_token": "archived fixture"}
        previous = {"access_token": "previous fixture"}
        with tempfile.TemporaryDirectory() as folder:
            data = Path(folder).resolve()
            key = data / credential_store.KEY_NAME
            retained, missing = uuid4().hex, uuid4().hex
            with ExitStack() as guard:
                database = server_database.open_server(config, data, guard)
                with closing(database()) as con, con:
                    con.execute("UPDATE flows SET name='Archived flow' WHERE id=1")
                    for job in (retained, missing):
                        con.execute("""INSERT INTO jobs SELECT ?,'input.txt',name,steps,'Queued','',''
                                       FROM flows WHERE id=1""", (job,))
                    plugin_settings.store(con, "Gotify", archived)
                    archived_key = key.read_bytes()
                with closing(database()) as con:
                    saved = server_backups.run(con, data, manual=True)
                with server_backups.open_saved(data, saved["id"]) as (archive, _):
                    archive.seek(0)
                    content = archive.read()
                full = io.BytesIO()
                with ZipFile(io.BytesIO(content)) as archive, ZipFile(full, "w") as output:
                    for name in archive.namelist():
                        if name != server_backups.MANIFEST:
                            output.writestr(name, archive.read(name))
                    output.writestr("archived-data.txt", b"file from full backup")
                    output.writestr(retained + "/input", b"archived queued input")
                content = full.getvalue()
                (data / "live-only.txt").write_bytes(b"file from prior installation")
                (data / "queue.sqlite").write_bytes(b"dormant SQLite data")
                with closing(database()) as con, con:
                    con.execute("UPDATE flows SET name='Previous flow' WHERE id=1")
                    con.execute("CREATE TABLE operator_note (message text)")
                    con.execute("INSERT INTO operator_note VALUES('independent')")
                    plugin_settings.clear(con, "Gotify")
                    key.unlink()
                    plugin_settings.store(con, "Gotify", previous)
                    previous_key = key.read_bytes()
                with closing(database()) as con:
                    failed = server_restore.stage(con, data, actor, "127.0.0.1", key=saved["id"])["id"]
            with self.assertRaisesRegex(ValueError, "requires its original server database"):
                server_restore.initialize(data, lambda: self.fail("The SQLite startup hook ran"))
            with ExitStack() as guard, self.assertLogs(server_restore.LOG, "ERROR"), patch.object(
                    server_restore, "publish_import", side_effect=OSError("Injected failure before database commit")) as interrupted:
                database = server_database.open_server(config, data, guard)
                interrupted.assert_called_once()
                with closing(database()) as con:
                    self.assertEqual(con.execute("SELECT name FROM flows WHERE id=1").fetchone(), ("Previous flow",))
                    self.assertEqual(plugin_settings.values(con, "Gotify"), previous)
                    self.assertEqual(key.read_bytes(), previous_key)
                state = server_restore.state(data)
                self.assertFalse(state["pending"])
                self.assertEqual((state["last"]["id"], state["last"]["outcome"]), (failed, "Rolled back"))
                self.assertEqual((data / "live-only.txt").read_bytes(), b"file from prior installation")
                maintenance.draining.clear()
                with closing(database()) as con:
                    recovered = server_restore.stage(con, data, actor, "127.0.0.1",
                                                     stream=io.BytesIO(content), size=len(content))["id"]
            interrupted_commit = patch.object(server_restore, "complete",
                                              side_effect=OSError("Injected interruption after commit"))
            with self.assertRaisesRegex(OSError, "interruption after commit"), ExitStack() as guard, interrupted_commit:
                server_database.open_server(config, data, guard)
            self.assertTrue(server_restore.state(data)["pending"])
            with ExitStack() as guard:
                database = server_database.open_server(config, data, guard)
                with closing(database()) as con:
                    self.assertEqual(con.execute("SELECT name FROM flows WHERE id=1").fetchone(), ("Archived flow",))
                    self.assertEqual(con.execute("SELECT message FROM operator_note").fetchone(), ("independent",))
                    self.assertEqual(plugin_settings.values(con, "Gotify"), archived)
                    self.assertEqual(key.read_bytes(), archived_key)
                    self.assertEqual(dict(con.execute("SELECT id,status FROM jobs")), {retained: "Queued", missing: "Cancelled"})
                    with con:
                        con.execute("INSERT INTO jobs(id,name,status) VALUES('after-restore','new.txt','Queued')")
                        self.assertEqual(con.execute("SELECT count(*) FROM report_jobs WHERE job='after-restore'").fetchone(), (1,))
            state = server_restore.state(data)
            self.assertFalse(state["pending"])
            self.assertEqual((state["last"]["id"], state["last"]["outcome"], state["last"]["backupId"]),
                             (recovered, "Restored", recovered))
            self.assertEqual((data / "archived-data.txt").read_bytes(), b"file from full backup")
            self.assertEqual((data / retained / "input").read_bytes(), b"archived queued input")
            self.assertFalse((data / "live-only.txt").exists())
            self.assertEqual((data / "queue.sqlite").read_bytes(), b"dormant SQLite data")
            with server_backups.open_saved(data, recovered) as (archive, record):
                self.assertEqual(record["kind"], "Imported")
                self.assertEqual(archive.read(), content)

    def test_signed_file_queries_use_provider_projections(self):
        @contextmanager
        def database(data):
            with disposable_schema(PG) as config, ExitStack() as guard:
                server_database.prepare(config, data / "queue.sqlite")
                connect = server_database.open_server(config, data, guard)
                with closing(connect()) as con:
                    yield con

        self.exercise_signed_file_queries(database)

    def exercise_signed_file_queries(self, database):
        import libraries
        import public_files
        from test_public_api import PublicWorkflowTests

        fixture = PublicWorkflowTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        flow = fixture.create_flow()
        root = fixture.folder / "watched"
        root.mkdir()
        sample = root / "Neue Straße.txt"
        sample.write_bytes(b"watched file")
        with fixture.con as con:
            flow_id, steps = con.execute("SELECT id,steps FROM flows WHERE name=?", (flow["name"],)).fetchone()
            libraries.create(con, {"name": "Closed", "path": str(root), "flow": flow_id, "schedule": [[] for _ in range(7)]})
            library_uid, = con.execute("SELECT json_extract(options,'$.library_uid') FROM libraries").fetchone()
            library_id, = con.execute("SELECT id FROM libraries").fetchone()
            tag = str(uuid4())
            created_ns = int(datetime(2025, 2, 3, 4, 2, tzinfo=timezone.utc).timestamp()) * 10**9
            for name, state, size in (("Straße.txt", "Complete", 48), ("STRASSE.txt", "Complete", 22),
                                      ("Outside schedule.txt", "Queued", 61), ("Pending.txt", "Queued", 11)):
                key = uuid4().hex
                data = fixture.data / key
                data.mkdir()
                (data / "input").write_bytes(b"x" * size)
                con.execute("INSERT INTO jobs VALUES(?,?,?,?,?,'','')", (key, name, flow["name"], steps, state))
                if state == "Complete":
                    con.execute("INSERT INTO job_provenance(job,facts) VALUES(?,?)",
                                (key, json.dumps({"created_ns": created_ns})))
                    con.execute("""UPDATE report_jobs SET agent=?,input_bytes=?,queued='2025-02-03 04:02:00',
                        started='2025-02-03 04:03:00',finished='2025-02-03 04:03:04',output_bytes=10 WHERE job=?""",
                                ("Local" if size == 48 else "Retired worker", size, key))
                if name == "Outside schedule.txt":
                    con.execute("INSERT INTO library_queue(job_id,library_id,library_uid) VALUES(?,?,?)",
                                (key, library_id, library_uid))
                if name == "Straße.txt":
                    con.execute("INSERT INTO file_tags VALUES(?,?)", (key, tag))
        route = "/api/files"
        requests = (
            ("GET", route, None),
            ("GET", route + "/counts", None),
            ("GET", route + "?status=done&search=STRASSE&sort=savings_desc", None),
            ("GET", route + "?status=done&search=strasse&offset=1", None),
            ("GET", route + "?status=done&sort=size", None),
            ("GET", route + "?limit=1&offset=1&sort=time_desc", None),
            ("GET", route + "?status=done&worker=" + public_files.agent_guid("Local"), None),
            ("GET", route + "?status=done&worker=" + public_files.agent_guid("Retired worker"), None),
            ("GET", route + "?status=out_of_schedule&library=" + library_uid, None),
            ("GET", route + "?status=done&tag=" + tag + "&blueprint=" + flow["id"], None),
            ("POST", route + "/search", {"path": ".txt", "status": "done", "from": "2025-02-03T04:01:00Z",
                                        "finished_to": "2025-02-03T04:04:00Z", "order": "savings"}),
        )
        def results():
            return [fixture.send(method, path, body) for method, path, body in requests]

        expected = results()
        self.assertTrue(all(status == 200 for status, _ in expected), expected)
        self.assertEqual({name: count for name, count in expected[1][1].items() if count},
                         {"done": 2, "out_of_schedule": 1, "queued": 1})
        self.assertEqual([item["original_bytes"] for item in expected[2][1]["files"]], [48, 22])
        self.assertEqual((expected[3][1]["total"], len(expected[3][1]["files"])), (2, 1))
        self.assertEqual([item["original_bytes"] for item in expected[4][1]["files"]], [22, 48])
        self.assertEqual([len(expected[index][1]["files"]) for index in (6, 7, 8, 9)], [1, 1, 1, 1])
        self.assertEqual([item["name"] for item in expected[-1][1]], ["Straße.txt", "STRASSE.txt"])

        with database(fixture.data) as con, patch.object(fixture, "con", con):
            observed = results()
            self.assertEqual((observed[0][0], observed[0][1]["total"]), (200, 4))
            self.assertCountEqual([row["name"] for row in observed[0][1]["files"]],
                                  ["Straße.txt", "STRASSE.txt", "Pending.txt", "Outside schedule.txt"])
            for index, (method, path, _) in enumerate(requests):
                if index:
                    with self.subTest(method=method, path=path):
                        self.assertEqual(observed[index], expected[index])
            process = {"path": sample.name, "library": library_uid}
            self.assertEqual(fixture.send("POST", route + "/scan", process), (204, b""))
            self.assertEqual(fixture.send("POST", route + "/scan", process), (204, b""))
            queued = con.execute("SELECT id FROM jobs WHERE name=?", (sample.name,)).fetchall()
            self.assertEqual(len(queued), 1)
            self.assertEqual((fixture.data / queued[0][0] / "input").read_bytes(), sample.read_bytes())

    def test_postgres_server_http_workflow_and_restart(self):
        def port():
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                return str(listener.getsockname()[1])

        cookie = CookieJar()
        client = build_opener(HTTPCookieProcessor(cookie))
        password = "disposable PostgreSQL fixture password"
        token = "disposable-postgres-fixture-node"
        api_token = "disposable-postgres-signed-api-token"

        def call(endpoint, route, data=None, headers=None):
            request = Request(endpoint + route, data=data, headers=headers or {})
            with client.open(request, timeout=3) as response:
                return response.read()

        def post(endpoint, route, value):
            return json.loads(call(endpoint, route, json.dumps(value).encode(), {"Content-Type": "application/json"}))

        def signed(endpoint, method, route, document=None):
            stamp, nonce = str(int(time.time())), uuid4().hex
            path = route.partition("?")[0]
            body = json.dumps(document).encode() if document is not None else None
            digest = hashlib.sha256(body).hexdigest() if body else ""
            message = f"{method}:{path}:{stamp}:{nonce}:{digest}".encode()
            signature = hmac.new(api_token.encode(), message, hashlib.sha256).hexdigest()
            return Request(endpoint + route, method=method, data=body, headers={
                "X-Timestamp": stamp, "X-Nonce": nonce, "X-Signature": signature, "Content-Type": "application/json"})

        @contextmanager
        def server(data, config):
            env = {**os.environ, "NOCTIFLUX_DATA": str(data), "NOCTIFLUX_SERVER_DATABASE": config,
                   "PORT": port(), "NOCTIFLUX_DROP_PORT": port(), "NOCTIFLUX_LISTEN": "127.0.0.1",
                   "NOCTIFLUX_ADMIN_PASSWORD": password, "NOCTIFLUX_NODE_TOKEN": token,
                   "NOCTIFLUX_API_TOKEN": api_token}
            endpoint = "http://127.0.0.1:" + env["PORT"]
            with tempfile.TemporaryFile(mode="w+") as logs:
                process = subprocess.Popen([sys.executable, "app.py"], cwd=app.ROOT, env=env,
                                           stdout=logs, stderr=logs)
                try:
                    for _ in range(80):
                        try:
                            call(endpoint, "/")
                            break
                        except OSError:
                            if process.poll() is not None:
                                raise RuntimeError("PostgreSQL server exited during startup")
                            time.sleep(.10)
                    else:
                        raise TimeoutError("PostgreSQL server did not start")
                    yield endpoint
                except Exception:
                    logs.seek(0)
                    print(logs.read()[-12000:], file=sys.stderr)
                    raise
                finally:
                    if process.poll() is None:
                        process.terminate()
                        try:
                            process.wait(timeout=8)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait(timeout=4)

        def archive(endpoint, sample, *, poll=False):
            response = call(endpoint, "/upload", sample, {
                "Content-Type": "application/octet-stream", "X-Filename": "queue.txt", "X-Flow": "1",
            })
            key = json.loads(response)["id"]
            if poll:
                subprocess.run([sys.executable, "remote.py", "--server", endpoint, "--name", "PostgreSQL poller", "--once"],
                               cwd=app.ROOT, env={**os.environ, "NOCTIFLUX_NODE_TOKEN": token},
                               check=True, timeout=18)
            for _ in range(75):
                status = json.loads(call(endpoint, "/job-status/" + key))
                if status["status"] in ("Complete", "Failed"):
                    break
                time.sleep(.10)
            self.assertEqual(status["status"], "Complete", status)
            output = call(endpoint, "/output/" + key)
            self.assertEqual(gzip.decompress(output), sample)
            self.assertEqual((status["original_bytes"], status["final_bytes"]), (len(sample), len(output)))
            return key

        def finish_restore(endpoint, data, requested):
            self.assertTrue(requested["restartPending"])
            receipt = data / ".restore" / "last.json"
            last = {}
            for _ in range(180):
                if receipt.is_file():
                    last = json.loads(receipt.read_bytes())
                    if last["id"] == requested["id"]:
                        break
                time.sleep(.1)
            self.assertEqual((last.get("id"), last.get("outcome")), (requested["id"], "Restored"))
            with self.assertRaises(HTTPError) as expired:
                call(endpoint, "/api")
            self.assertEqual(expired.exception.code, 401)
            call(endpoint, "/login", urlencode({"user": "admin", "password": password}).encode(),
                 {"Content-Type": "application/x-www-form-urlencoded"})
            return last

        with tempfile.TemporaryDirectory() as folder, disposable_schema(PG) as config:
            root = Path(folder).resolve()
            data = root / "data"
            watched = root / "watched"
            watched.mkdir()
            published = root / "published"
            published.mkdir()
            with server(data, config) as endpoint:
                with self.assertRaises(HTTPError) as denied:
                    call(endpoint, "/api")
                self.assertEqual(denied.exception.code, 401)
                call(endpoint, "/login", urlencode({"user": "admin", "password": password}).encode(),
                     {"Content-Type": "application/x-www-form-urlencoded"})
                desk = json.loads(call(endpoint, "/api"))
                self.assertEqual((desk["user"], len(desk["flows"])), ("admin", 2))
                series = "/api/statistics"
                for value in ("pcm", "aac", "pcm"):
                    with client.open(signed(endpoint, "POST", f"{series}/counts/Codec", {"value": value}), timeout=3) as response:
                        self.assertEqual(response.status, 204)
                with client.open(signed(endpoint, "GET", f"{series}/counts/Codec"), timeout=3) as response:
                    self.assertEqual(json.load(response), {"pcm":2, "aac":1})
                first = archive(endpoint, b"first server archive")
                self.assertEqual(json.loads(call(endpoint, "/api/reports/elements")),
                                 [{"element": "Gzip compress", "count": 1}])
                post(endpoint, "/flows", {"name": "Private flow", "steps": ["Copy file"]})
                desk = json.loads(call(endpoint, "/api"))
                editable = next(flow for flow in desk["flows"] if flow["name"] == "Private flow")
                key = editable["id"]
                post(endpoint, "/flows", {"id": key, "version": 0, "name": "Revised flow", "steps": ["Copy file"]})
                self.assertEqual(json.loads(call(endpoint, f"/revisions/{key}"))[0]["name"], "Private flow")
                duplicate = post(endpoint, "/flows", {"id": key, "action": "duplicate"})["id"]
                post(endpoint, "/flows", {"id": duplicate, "action": "delete", "version": 0})
                post(endpoint, "/flows", {"id": duplicate, "action": "recover"})
                library = {"name": "Private library", "path": str(watched), "flow": key,
                           "destination": str(published), "settle": 0, "interval": 1,
                           "enabled": False, "disable_filesystem_events": True}
                post(endpoint, "/libraries", library)
                desk = json.loads(call(endpoint, "/api"))
                saved_library = next(item for item in desk["libraries"] if item["name"] == "Private library")
                (watched / "fixture.txt").write_bytes(b"watched PostgreSQL file")
                post(endpoint, "/libraries", {**library, "id": saved_library["id"], "enabled": True})
                for _ in range(90):
                    if (published / "fixture.txt").is_file():
                        break
                    time.sleep(.1)
                self.assertEqual((published / "fixture.txt").read_bytes(), b"watched PostgreSQL file")
                events = json.loads(call(endpoint, "/audit/events"))["events"]
                event = next(item for item in events if item["kind"] == "Library" and item["action"] == "Updated")
                detail = json.loads(call(endpoint, f"/audit/events/{event['id']}"))
                self.assertEqual(detail["actor"], "admin")
                self.assertIn({"field": "enabled", "before": False, "after": True}, detail["changes"])
                flow_events = [item for item in events if item["kind"] == "Flow" and item["object_key"] == str(duplicate)]
                self.assertEqual([item["action"] for item in flow_events], ["Created", "Deleted", "Created"])
                self.assertEqual(len({item["uid"] for item in flow_events}), 1)
                edit = next(item for item in events if item["kind"] == "Flow" and item["action"] == "Updated")
                detail = json.loads(call(endpoint, f"/audit/events/{edit['id']}"))
                self.assertEqual(detail["revision"], 1)
                self.assertIn({"field": "name", "before": "[redacted]", "after": "[redacted]"}, detail["changes"])
                self.assertNotIn("Private flow", json.dumps(detail))
                with client.open(signed(endpoint, "GET", "/api/blueprints"), timeout=3) as response:
                    catalog = json.load(response)
                flow_uid = next(item["id"] for item in catalog if item["name"] == "Revised flow")
                rename = signed(endpoint, "POST", f"/api/blueprints/{flow_uid}/rename", {"name": "Signed workflow"})
                with client.open(rename, timeout=3) as response:
                    self.assertEqual(response.status, 200)
                with self.assertRaises(HTTPError) as replay:
                    client.open(rename, timeout=3)
                self.assertEqual(replay.exception.code, 401)
                events = json.loads(call(endpoint, "/audit/events?actor=Signed%20API"))["events"]
                self.assertEqual([(item["kind"], item["action"]) for item in events], [("Flow", "Updated")])
                library_uid = saved_library["library_uid"]
                files = "/api/files"
                with client.open(signed(endpoint, "GET", files + "/counts"), timeout=3) as response:
                    counts = json.load(response)
                self.assertEqual({name: count for name, count in counts.items() if count}, {"done": 2})
                search = signed(endpoint, "POST", files + "/search", {"path": "FIXTURE", "library": library_uid})
                with client.open(search, timeout=3) as response:
                    watched_file, = json.load(response)
                self.assertEqual(watched_file["name"], "fixture.txt")
                page = files + f"?status=done&library={library_uid}&search=FIXTURE&offset=1"
                with client.open(signed(endpoint, "GET", page), timeout=3) as response:
                    self.assertEqual(json.load(response), {"total": 1, "files": []})
                process = signed(endpoint, "POST", files + "/scan", {"path": "fixture.txt", "library": library_uid})
                with client.open(process, timeout=3) as response:
                    self.assertEqual(response.status, 204)
                for _ in range(90):
                    with client.open(signed(endpoint, "GET", files + "/" + watched_file["id"]), timeout=3) as response:
                        processed = json.load(response)
                    if processed["status"] == "done":
                        break
                    time.sleep(.1)
                self.assertEqual((processed["id"], processed["status"]), (watched_file["id"], "done"))
                self.assertEqual((published / "fixture.txt").read_bytes(), b"watched PostgreSQL file")
                for enabled in (False, True):
                    route = f"/api/libraries/{library_uid}/{'enable' if enabled else 'disable'}"
                    with client.open(signed(endpoint, "POST", route), timeout=3) as response:
                        self.assertEqual(json.load(response)["enabled"], enabled)
                events = json.loads(call(endpoint, "/audit/events?type=Library&actor=Signed%20API"))["events"]
                self.assertEqual([event["action"] for event in events], ["Updated", "Updated"])

                media = {"service": "Plex", "server_url": "https://private.test",
                         "access_token": "disposable-private-token", "mapping": []}
                post(endpoint, "/media-connections", media)
                post(endpoint, "/media-connections", {**media, "ignore_certificate_errors": True})
                events = json.loads(call(endpoint, "/audit/events?type=Media%20connection"))["events"]
                self.assertEqual([event["action"] for event in events], ["Updated", "Created"])
                stored = json.loads(call(endpoint, f"/audit/events/{events[0]['id']}"))
                self.assertEqual(stored["changes"],
                                 [{"field": "config.ignore_certificate_errors", "before": False, "after": True}])
                for event in events:
                    history = call(endpoint, f"/audit/events/{event['id']}")
                    self.assertNotIn(b"disposable-private-token", history)
                    self.assertNotIn(b"private.test", history)
                post(endpoint, "/settings", {"runners": 0, "paused": False})
            self.assertFalse((data / "queue.sqlite").exists())
            with server_database.postgres(config, read_only=False) as raw:
                con = server_database.PostgresConnection(raw)
                self.assertEqual(con.execute("SELECT runners FROM settings").fetchone(), (0,))
                before, = con.execute("SELECT COUNT(*) FROM audit_events").fetchone()
                with self.assertRaisesRegex(ValueError, "Rollback fixture"):
                    with con:
                        audit_log.watch(con, "/settings", ("rollback fixture", "admin"), "127.0.0.1")
                        con.execute("UPDATE settings SET paused=1")
                        self.assertEqual(con.execute("SELECT COUNT(*) FROM audit_events").fetchone(), (before + 1,))
                        raise ValueError("Rollback fixture")
                with con:
                    self.assertEqual(con.execute("SELECT paused FROM settings").fetchone(), (0,))
                    con.execute("UPDATE settings SET scan_when_paused=1")
                    self.assertEqual(con.execute("SELECT COUNT(*) FROM audit_events").fetchone(), (before,))
            with server(data, config) as endpoint:
                self.assertEqual(gzip.decompress(call(endpoint, "/output/" + first)), b"first server archive")
                self.assertEqual(json.loads(call(endpoint, f"/audit/events/{stored['id']}")), stored)
                archive(endpoint, b"archive from polling worker", poll=True)
                record = json.loads(call(endpoint, "/backups", b'{"action":"create"}',
                                         {"Content-Type": "application/json"}))["backups"][0]
                binary = call(endpoint, "/backup-download/" + record["id"])
                with ZipFile(io.BytesIO(binary)) as backup:
                    saved = root / "queue.sqlite"
                    saved.write_bytes(backup.read("queue.sqlite"))
                    key_file = credential_store.key_path(saved)
                    key_file.write_bytes(backup.read(credential_store.KEY_NAME))
                    key_file.chmod(0o600)
                with closing(sqlite3.connect(saved)) as con:
                    self.assertEqual(con.execute("SELECT COUNT(*) FROM jobs WHERE status='Complete'").fetchone(), (3,))
                    self.assertEqual(credential_store.load(con, "media_connections", "Plex")["access_token"],
                                     "disposable-private-token")
                with client.open(signed(endpoint, "POST", f"/api/blueprints/{flow_uid}/rename", {"name": "After snapshot"}), timeout=3) as response:
                    self.assertEqual(response.status, 200)
                with client.open(signed(endpoint, "GET", f"/api/blueprints/{flow_uid}"), timeout=3) as response:
                    self.assertEqual(json.load(response)["name"], "After snapshot")
                restore = post(endpoint, "/backups", {"action": "restore", "id": record["id"]})
                finish_restore(endpoint, data, restore)
                with client.open(signed(endpoint, "GET", f"/api/blueprints/{flow_uid}"), timeout=3) as response:
                    self.assertEqual(json.load(response)["name"], "Signed workflow")
                self.assertEqual(gzip.decompress(call(endpoint, "/output/" + first)), b"first server archive")
                uploaded = json.loads(call(endpoint, "/backups/import", binary, {"Content-Type": "application/zip"}))
                recovered = finish_restore(endpoint, data, uploaded)
                self.assertEqual(recovered["backupId"], uploaded["id"])
                self.assertEqual(call(endpoint, "/backup-download/" + uploaded["id"]), binary)
            with server_database.postgres(config, read_only=True) as con:
                self.assertEqual(con.execute("SELECT COUNT(*) FROM jobs WHERE status='Complete'").fetchone(), (3,))
            cookie.clear()
            with disposable_schema(PG) as migrated, server_database_triggers.bundled_database() as template:
                server_database.prepare(migrated, template)
                with server(root / "migrated", migrated) as endpoint:
                    with self.assertRaises(HTTPError) as denied:
                        call(endpoint, "/api")
                    self.assertEqual(denied.exception.code, 401)
                    call(endpoint, "/login", urlencode({"user": "admin", "password": password}).encode(),
                         {"Content-Type": "application/x-www-form-urlencoded"})
                    self.assertEqual(json.loads(call(endpoint, "/api"))["user"], "admin")

    def test_local_runner_processes_and_records_output_on_postgres(self):
        with tempfile.TemporaryDirectory() as folder, disposable_schema(PG) as pg:
            root = Path(folder).resolve()
            key = uuid4().hex
            work = root / key
            work.mkdir()
            sample = b"Noctiflux PostgreSQL local runner"
            (work / "input").write_bytes(sample)
            with patch.object(app, "DATA", root):
                app.setup()
                with closing(app.db()) as con, con:
                    flow, steps = con.execute("SELECT name,steps FROM flows WHERE id=1").fetchone()
                    con.execute("""INSERT INTO jobs(id,name,flow,steps,status)
                                VALUES(?,'sample.txt',?,?,'Queued')""", (key, flow, steps))
                server_database.prepare(pg, root / "queue.sqlite")
                with ExitStack() as guard:
                    connect = server_database.open_server(pg, root, guard)
                    with (patch.object(app, "db", connect), patch.object(app, "runner_count", 1),
                          patch.object(app.wake, "wait", side_effect=StopIteration)):
                        with self.assertRaises(StopIteration):
                            app.process(0)
            self.assertEqual(gzip.decompress((work / "output").read_bytes()), sample)
            with server_database.postgres(pg, read_only=True) as con:
                self.assertEqual(con.execute("SELECT status,result FROM jobs").fetchone(),
                                 ("Complete", "sample.txt.gz"))
                self.assertEqual(con.execute("SELECT agent,input_bytes,output_bytes FROM report_jobs").fetchone(),
                                 ("Local", len(sample), (work / "output").stat().st_size))
                self.assertEqual(con.execute("SELECT element,visits FROM report_elements").fetchall(),
                                 [("Gzip compress", 1)])
                self.assertEqual(con.execute("SELECT message FROM events ORDER BY rowid").fetchall(),
                                 [("Started on local runner 1",), ("Gzip compress [1]",), ("Complete",)])

    def exercise_job_triggers(self, con):
        import public_api

        def query(statement):
            return con.execute(statement).fetchall()

        for name in ("File added", "File processing", "File process failure", "File process success"):
            con.execute("""INSERT INTO system_tasks(name,enabled,trigger,action,schedule)
                        VALUES(?,1,?,'Pause queue','[]')""", (name, name))
        con.execute("UPDATE flows SET name='Changed flow' WHERE id=1")
        con.execute("INSERT INTO failure_flows(name,steps,is_default) VALUES('Failure handler','[]',1)")
        export_id, = con.execute("SELECT uid FROM failure_export_ids").fetchone()
        self.assertEqual(UUID(export_id).hex, export_id)
        con.execute("INSERT INTO drop_users(id,tokens) VALUES('owner',2)")
        con.execute("""INSERT INTO libraries(id,name,path,flow_id,options,enabled)
                    VALUES(1,'Watched','/media',1,?,1)""", (json.dumps({"library_uid": "watched"}),))
        con.execute("INSERT INTO jobs(id,name,flow,status,stage) VALUES('job','file.txt','Changed flow','Queued','')")
        con.execute("INSERT INTO library_queue(job_id,library_id,library_uid) VALUES('job',1,'watched')")
        self.assertEqual(query("SELECT job,uid,name FROM report_library"), [("job", "watched", "Watched")])
        self.assertEqual(query("SELECT CASE WHEN queued IS NULL THEN 0 ELSE 1 END,attempt FROM report_jobs"),
                         [(1, 0)])
        con.execute("INSERT INTO drop_submissions(digest,job,mime_type) VALUES('digest','job','text/plain')")
        con.execute("""INSERT INTO drop_owners(job,"user",cost) VALUES('job','owner',3)""")
        con.execute("INSERT INTO file_output_mime(job,mime) VALUES('job','text/plain')")
        con.execute("INSERT INTO file_flow_used(job,uid,original_flow) VALUES('job','flow','Original flow')")
        con.execute("INSERT INTO file_thumbnails(job,image) VALUES('job',?)", (b"data",))
        from file_properties import EMPTY_TAG, replace_job_tags, tag_list

        first_tag, second_tag = str(uuid4()), str(uuid4())
        ordered = [first_tag, EMPTY_TAG, second_tag, first_tag]
        replace_job_tags(con, "job", ordered)
        self.assertEqual(tag_list(con, "job"), ordered)
        con.execute("INSERT INTO native_job_history(job,document) VALUES('job','{}')")
        con.execute("INSERT INTO leases(job,token,node) VALUES('job','lease','Poller')")
        con.execute("INSERT INTO agent_lease_files(token,settings) VALUES('lease','{}')")
        con.execute("UPDATE jobs SET status='Running',stage='Encode' WHERE id='job'")
        self.assertEqual(query("SELECT agent,CASE WHEN started IS NULL THEN 0 ELSE 1 END FROM report_jobs"),
                         [("Poller", 1)])
        live = public_api.status(con)
        self.assertEqual(live["processing"], 1)
        file, = live["files"]
        self.assertEqual((file["library"], file["step"]), ("Watched", "Encode"))
        self.assertGreaterEqual(live["elapsed_seconds"], 0)
        con.execute("SAVEPOINT fail_attempt")
        con.execute("UPDATE jobs SET status='Failed',stage='Failed attempt' WHERE id='job'")
        self.assertEqual(query("SELECT tokens FROM drop_users"), [(5,)])
        con.execute("ROLLBACK TO SAVEPOINT fail_attempt")
        con.execute("RELEASE SAVEPOINT fail_attempt")
        self.assertEqual(query("SELECT tokens FROM drop_users"), [(2,)])
        self.assertEqual(query("SELECT job FROM failure_runs"), [])

        con.execute("INSERT INTO api_hidden_storage(name) VALUES('STORAGE_SAVED')")
        con.execute("UPDATE jobs SET status='Failed',stage='Requested error' WHERE id='job'")
        con.execute("UPDATE jobs SET status='Failed' WHERE id='job'")
        self.assertEqual(query("SELECT name FROM api_hidden_storage"), [])
        self.assertEqual(query("SELECT handler,element,reason FROM failure_runs"),
                         [("Failure handler", "Encode", "Requested error")])
        self.assertEqual(query("SELECT tokens FROM drop_users"), [(5,)])
        self.assertEqual(query("SELECT cause FROM task_runs WHERE cause='File process failure'"), [])
        con.execute("UPDATE failure_runs SET status='Complete' WHERE job='job'")
        con.execute("UPDATE failure_runs SET status='Complete' WHERE job='job'")
        self.assertEqual(query("SELECT cause FROM task_runs WHERE cause='File process failure'"),
                         [("File process failure",)])

        con.execute("DELETE FROM leases WHERE job='job'")
        self.assertEqual(query("SELECT token FROM agent_lease_files"), [])
        con.execute("UPDATE jobs SET status='Queued' WHERE id='job'")
        self.assertEqual(query("SELECT started,finished,agent,attempt FROM report_jobs"), [(None, None, None, 1)])
        self.assertEqual(query("SELECT flow FROM jobs"), [("Original flow",)])
        self.assertEqual(query("SELECT mime_type FROM drop_submissions"), [(None,)])
        self.assertEqual(query("SELECT mime FROM file_output_mime"), [])
        con.execute("UPDATE jobs SET status='Complete' WHERE id='job'")
        self.assertEqual(query("SELECT cause,job_status FROM task_runs ORDER BY id"),
                         [("File added", "Queued"), ("File processing", "Running"),
                          ("File process failure", "Failed"), ("File process success", "Complete")])
        con.execute("""INSERT INTO audit("user",action) VALUES('operator','UPLOAD a private filename')""")
        self.assertEqual(query("SELECT action FROM audit_events WHERE actor='operator'"), [("Uploaded file",)])
        con.execute("DELETE FROM jobs WHERE id='job'")
        self.assertEqual(query("SELECT job FROM report_jobs"), [])
        self.assertEqual(query("SELECT job FROM report_library"), [])
        self.assertEqual(query("SELECT job FROM file_thumbnails"), [])
        self.assertEqual(query("SELECT job FROM file_tag_orders"), [])
        self.assertEqual(query("SELECT job FROM file_tags"), [])
        self.assertEqual(query("SELECT job FROM drop_refunds"), [])
        self.assertEqual(query("SELECT document FROM native_job_history"), [(None,)])

    def test_lifecycle_triggers_on_both_engines(self):
        with tempfile.TemporaryDirectory() as folder, disposable_schema(PG) as pg:
            root = Path(folder).resolve()
            with patch.object(app, "DATA", root):
                app.setup()
                server_database.prepare(pg, root / "queue.sqlite")
                with closing(app.db()) as source, source:
                    self.exercise_job_triggers(source)
            expected = len(server_database_triggers.bundled_triggers())
            with server_database.postgres(pg, read_only=False) as raw:
                installed, = raw.execute("""SELECT COUNT(*) FROM information_schema.triggers
                    WHERE trigger_schema=current_schema()""").fetchone()
                self.assertEqual(installed, expected)
                connection = server_database.PostgresConnection(raw, data=root, config=pg)
                self.exercise_job_triggers(connection)
                # Keep the AUTOINCREMENT floor even when the last row has been deleted.
                last_sid, = raw.execute("INSERT INTO audit_events(action) VALUES('future') RETURNING id").fetchone()
                raw.execute("DELETE FROM audit_events WHERE id=%s", (last_sid,))
            self.assertEqual(server_database.enable_triggers(pg), expected)
            restored = root / "result.sqlite"
            server_database.export(pg, restored)
            with closing(sqlite3.connect(restored)) as result:
                self.assertEqual(result.execute("SELECT seq FROM sqlite_sequence WHERE name='audit_events'").fetchone(),
                                 (last_sid,))

    def test_parallel_claims_use_the_same_policy_on_postgres(self):
        @contextmanager
        def database(data):
            with disposable_schema(PG) as config, ExitStack() as guard:
                server_database.prepare(config, data / "queue.sqlite")
                yield server_database.open_server(config, data, guard)

        self.exercise_parallel_claims(database)

    def exercise_parallel_claims(self, database):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            now = time.time()
            with patch.object(app, "DATA", root):
                app.setup()
                with closing(app.db()) as con, con:
                    con.execute("UPDATE settings SET runners=2")
                    flow, steps = con.execute("SELECT name,steps FROM flows WHERE id=1").fetchone()
                    for key in ("small", "large", "closed", "manual"):
                        con.execute("INSERT INTO jobs(id,name,flow,steps,status) VALUES(?,?,?,?,'Queued')",
                                    (key, key + ".txt", flow, steps))
                    for key, size in (("small", 5), ("large", 10)):
                        con.execute("UPDATE report_jobs SET input_bytes=? WHERE job=?", (size, key))
                    for identifier, priority, options in (
                            (1, 10, {"processing_order": 3, "max_runners": 1}),
                            (2, 20, {"schedule": [[] for _ in range(7)]})):
                        con.execute("""INSERT INTO libraries(id,name,path,flow_id,options,enabled,library_priority)
                            VALUES(?,'fixture','/media',1,?,1,?)""", (identifier, json.dumps(options), priority))
                    con.executemany("INSERT INTO library_queue(job_id,library_id) VALUES(?,?)",
                                    [("small", 1), ("large", 1), ("closed", 2)])
                    uid = agents.local_uid()
                    sqlite_first, _ = agents.claim(con, app.CLAIM, root, uid, 0, now, local=True)
                    self.assertEqual(sqlite_first[0], "large")
            gate = Barrier(2)

            with database(root) as connect:
                def claim(slot):
                    with closing(connect()) as con, con:
                        gate.wait(timeout=5)
                        con.execute("BEGIN IMMEDIATE")
                        row, _ = agents.claim(con, app.CLAIM, root, uid, slot, now, local=True)
                        key = row[0]
                        changed = con.execute("UPDATE jobs SET status='Running',stage=? WHERE id=?",
                                              ("Local", key)).rowcount
                        self.assertEqual(changed, 1)
                        return key

                with ThreadPoolExecutor(max_workers=2) as workers:
                    self.assertCountEqual(workers.map(claim, (0, 1)), ["large", "manual"])
                with closing(connect()) as con:
                    self.assertCountEqual(con.execute("SELECT id FROM jobs WHERE status='Queued'").fetchall(),
                                          [("small",), ("closed",)])
                    value = "single' and backslash" + chr(92)
                    self.assertEqual(con.execute("SELECT '? %', CAST(? AS TEXT) /* ? % */", (value,)).fetchone(),
                                     ("? %", value))

    def test_shared_statements_and_errors_match_sqlite(self):
        from psycopg import connect as raw_connect

        import drop
        import formula_catalog
        import repository

        with tempfile.TemporaryDirectory() as folder, disposable_schema(PG) as pg, ExitStack() as guard:
            connect = server_database.open_server(pg, Path(folder), guard)
            with closing(connect()) as con, con:
                con.execute("INSERT INTO users(name,role) VALUES('member','viewer')")
                con.execute("INSERT INTO forms_recovery_emails VALUES('member','Member@example.test')")
                # A bare "user" means the connected role to PostgreSQL.
                self.assertEqual(con.execute("SELECT user FROM forms_recovery_emails WHERE user=?", ("member",)).fetchone(),
                                 ("member",))
                self.assertEqual(con.execute("SELECT 'the user' WHERE EXISTS(SELECT 1 FROM forms_recovery_emails "
                                             "WHERE email=? COLLATE NOCASE)", ("member@EXAMPLE.test",)).fetchone(),
                                 ("the user",))
                for name in ("First", "Second"):
                    drop.publish(con, {"action": "branding", "name": name, "heading": "Drop", "accent": "#112233",
                                       "css": "", "home": name})
                self.assertEqual(con.execute("SELECT name FROM portal_brand").fetchall(), [("Second",)])
                self.assertEqual(con.execute("SELECT home FROM portal_content").fetchall(), [("Second",)])
                formula = json.loads(con.execute("SELECT document FROM formulas").fetchone()[0])
                self.assertEqual(formula_catalog.store_import(con, {**formula, "Name": "Renamed default"}), "formula")
                repository.publish(con, {"action": "publish", "kind": "resource", "name": "note", "filename": "note.txt",
                                         "contents": "aGk=", "expected": 0}, verify_supplied_digest=False)
                created, = con.execute("SELECT created FROM repository_versions").fetchone()
                self.assertRegex(created, r"\A\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3}\Z")
                con.execute("INSERT INTO task_runs(task,name,action,cause,finished) VALUES(1,'t','a','c',CURRENT_TIMESTAMP)")
                finished, = con.execute("SELECT finished FROM task_runs").fetchone()
                self.assertRegex(finished, r"\A\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\Z")
            with closing(connect()) as con:
                with self.assertRaises(sqlite3.IntegrityError), con:
                    con.execute("INSERT INTO users(name,role) VALUES('member','viewer')")
                with self.assertRaises(sqlite3.OperationalError) as wrong, con:
                    con.execute("SELECT * FROM no_such_table")
                self.assertEqual(wrong.exception.sqlite_errorcode, sqlite3.SQLITE_ERROR)
                pid, = con.execute("SELECT pg_backend_pid()").fetchone()
                with closing(raw_connect(PG, autocommit=True)) as other:
                    other.execute("SELECT pg_terminate_backend(%s)", (pid,))
                for attempt in (lambda: con.execute("SELECT 1"), con.commit, lambda: con.executemany("SELECT ?", [(1,)])):
                    with self.assertRaises(sqlite3.OperationalError) as lost:
                        attempt()
                    self.assertEqual(lost.exception.sqlite_errorcode, sqlite3.SQLITE_BUSY)

    def test_transfer_rolls_back_created_relations_when_an_index_is_unsupported(self):
        with tempfile.TemporaryDirectory() as folder, disposable_schema(PG) as pg:
            path = Path(folder) / "queue.sqlite"
            with closing(sqlite3.connect(path)) as con, con:
                for table in ("flows", "jobs", "settings"):
                    con.execute(f"CREATE TABLE {table}(id INTEGER PRIMARY KEY, name TEXT)")
                    con.execute(f"INSERT INTO {table}(name) VALUES('fixture')")
                con.execute("CREATE INDEX extra ON settings(name) WHERE id>0")
            with self.assertRaisesRegex(ValueError, "Unsupported partial SQLite index"):
                server_database.prepare(pg, path)
            with server_database.postgres(pg, read_only=True) as con:
                self.assertFalse(con.execute("SELECT tablename FROM pg_tables WHERE schemaname=current_schema()").fetchall())
            with closing(sqlite3.connect(path)) as con, con:
                con.execute("DROP INDEX extra")
                con.execute("""CREATE TRIGGER report_insert AFTER INSERT ON jobs
                    BEGIN UPDATE settings SET name='locally customized'; END""")
            self.assertEqual(server_database.prepare(pg, path), {"flows": 1, "jobs": 1, "settings": 1})
            with server_database.postgres(pg, read_only=False) as con:
                con.execute("INSERT INTO jobs(name) VALUES('server fixture')")
                self.assertEqual(con.execute("SELECT name FROM settings").fetchall(), [("fixture",)])
            copy = path.with_name("copy.sqlite")
            server_database.export(pg, copy)
            with closing(sqlite3.connect(copy)) as con:
                con.execute("INSERT INTO jobs(name) VALUES('local fixture')")
                self.assertEqual(con.execute("SELECT name FROM settings").fetchall(), [("locally customized",)])

    def test_failure_scratch_transfers_and_recovers_on_postgres(self):
        for source_state in ("current", "legacy", "empty"):
            with self.subTest(source=source_state), disposable_schema(PG) as config:
                exercise_failure_scratch_transfer(self, config, source_state)

    def test_full_schema_round_trip(self):
        with tempfile.TemporaryDirectory() as folder, disposable_schema(PG) as pg:
            root = Path(folder).resolve()
            original = root / "source" / "queue.sqlite"
            restored = root / "restored" / "queue.sqlite"
            restored.parent.mkdir()
            with patch.object(app, "DATA", original.parent):
                app.setup()
                with closing(app.db()) as con, con:
                    con.execute("PRAGMA journal_mode=WAL")
                    con.execute("PRAGMA user_version=7")
                    con.execute("INSERT INTO jobs(rowid,id,name,status) VALUES(80,'seed','Épisode 🎬','Complete')")
                    sample = bytes(range(256)) * 2000
                    con.execute("INSERT INTO file_thumbnails VALUES('seed',?)", (sample,))
                    con.execute("INSERT INTO audit_events(id,action) VALUES(2048,'discarded')")
                    con.execute("DELETE FROM audit_events WHERE id=2048")
                    con.executemany("INSERT INTO plugin_settings VALUES(?,?)", [
                        ("Éxample", "{}"), ("éxample", "{}"),
                    ])
                    credential_store.save(con, "media_connections", "Example", {"access_token": "fixture-secret"})
                    schema = server_database.inventory(con)
                with closing(app.db()) as writer:
                    writer.execute("INSERT INTO jobs(id,name,status) VALUES('pending','Uncommitted','Queued')")
                    counts = server_database.prepare(pg, original)
                    self.assertGreaterEqual(len(counts), 125)
                    self.assertEqual(counts["jobs"], 1)
                    writer.rollback()
            with server_database.postgres(pg, read_only=True) as con:
                self.assertEqual(con.execute("SELECT rowid,name FROM jobs").fetchone(), (80, "Épisode 🎬"))
                self.assertEqual(con.execute("SELECT image FROM file_thumbnails").fetchone()[0], sample)
                self.assertNotIn("fixture-secret", con.execute("SELECT config FROM media_connections").fetchone()[0])
                with self.assertRaisesRegex(ValueError, "empty PostgreSQL schema"):
                    server_database.prepare(pg, original)

            sidecar = credential_store.key_path(restored)
            with self.assertRaisesRegex(ValueError, "Supply the source"):
                server_database.export(pg, restored)
            self.assertFalse(restored.exists())
            self.assertFalse(sidecar.exists())
            wrong_key = root / "wrong-key"
            wrong_key.write_bytes(b"x" * 32)
            wrong_key.chmod(0o600)
            with self.assertRaisesRegex(ValueError, "failed authentication"):
                server_database.export(pg, restored, wrong_key)
            self.assertFalse(restored.exists())
            self.assertFalse(sidecar.exists())

            counts2 = server_database.export(pg, restored, credential_store.key_path(original))
            self.assertEqual(counts, counts2)
            self.assertEqual(restored.stat().st_mode & 0o777, 0o600)
            self.assertEqual(sidecar.stat().st_mode & 0o777, 0o600)
            with closing(sqlite3.connect(restored)) as con:
                self.assertEqual(con.execute("PRAGMA user_version").fetchone(), (7,))
                self.assertEqual(con.execute("SELECT seq FROM sqlite_sequence WHERE name='audit_events'").fetchone(),
                                 (2048,))
                self.assertEqual(con.execute("SELECT rowid,name FROM jobs").fetchall(), [(80, "Épisode 🎬")])
                self.assertEqual(con.execute("SELECT image FROM file_thumbnails").fetchone()[0], sample)
                self.assertCountEqual(server_database.inventory(con), schema)

            with patch.object(app, "DATA", restored.parent):
                app.setup()
                with closing(app.db()) as con, con:
                    row = credential_store.load(con, "media_connections", "Example")
                    self.assertEqual(row, {"access_token": "fixture-secret"})
                    con.execute("DELETE FROM jobs WHERE id='seed'")
                    self.assertIsNone(con.execute("SELECT 1 FROM file_thumbnails WHERE job='seed'").fetchone())
