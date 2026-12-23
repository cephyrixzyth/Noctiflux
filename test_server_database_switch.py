import gzip
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from contextlib import closing, contextmanager
from http.cookiejar import CookieJar
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPCookieProcessor, Request, build_opener
from uuid import uuid4

import server_database
import server_database_switch
import sqlite_journal


ROOT = Path(__file__).resolve().parent
PG = os.environ.get("NOCTIFLUX_TEST_SERVER_POSTGRES", "")
PASSWORD = "disposable switch fixture password"


def port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return str(listener.getsockname()[1])


class Desk:
    def __init__(self, data):
        self.data = data
        self.log = data.parent / "server.log"
        self.env = {**os.environ, "NOCTIFLUX_DATA": str(data), "PORT": port(), "NOCTIFLUX_DROP_PORT": port(),
                    "NOCTIFLUX_LISTEN": "127.0.0.1", "NOCTIFLUX_ADMIN_PASSWORD": PASSWORD}
        self.env.pop(server_database.SERVER_CONNECTION, None)
        self.client = build_opener(HTTPCookieProcessor(CookieJar()))

    def call(self, route, data=None, headers=None):
        url = "http://127.0.0.1:" + self.env["PORT"] + route
        with self.client.open(Request(url, data=data, headers=headers or {}), timeout=8) as response:
            return response.read()

    def json(self, route, value=None):
        if value is None:
            return json.loads(self.call(route))
        return json.loads(self.call(route, json.dumps(value).encode(), {"Content-Type": "application/json"}))

    def sign_in(self):
        self.call("/login", urlencode({"user": "admin", "password": PASSWORD}).encode(),
                  {"Content-Type": "application/x-www-form-urlencoded"})

    @contextmanager
    def running(self):
        with self.log.open("a") as log:
            process = subprocess.Popen([sys.executable, "app.py"], cwd=ROOT, env=self.env, stdout=log, stderr=log)
            try:
                for _ in range(150):
                    try:
                        self.call("/")
                        break
                    except OSError:
                        if process.poll() is not None:
                            raise RuntimeError("The server stopped during startup") from None
                        time.sleep(.1)
                yield process
            except BaseException:
                print(self.log.read_text()[-8000:], file=sys.stderr)
                raise
            finally:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)

    def process_file(self, body):
        key = json.loads(self.call("/upload", body, {"Content-Type": "application/octet-stream",
                                                     "X-Filename": "sample.txt", "X-Flow": "1"}))["id"]
        for _ in range(200):
            status = self.json("/job-status/" + key)
            if status["status"] in ("Complete", "Failed"):
                break
            time.sleep(.1)
        if status["status"] != "Complete":
            raise AssertionError(status)
        if gzip.decompress(self.call("/output/" + key)) != body:
            raise AssertionError("The output does not match the input")
        return key

    def switch(self, **target):
        pending = self.json("/server-database-settings", {"action": "switch", **target})
        for _ in range(300):
            try:
                state = self.json("/server-database-settings")
                if (state["last"] or {}).get("id") == pending["id"]:
                    return state
            except (OSError, ValueError):
                pass
            time.sleep(.1)
        raise TimeoutError("The switch did not finish")

    def flows(self):
        return {flow["name"] for flow in self.json("/api")["flows"]}


@unittest.skipUnless(PG, "Requires a disposable PostgreSQL server")
class SwitchTests(unittest.TestCase):
    def setUp(self):
        import psycopg

        self.admin = self.enterContext(closing(psycopg.connect(PG, autocommit=True)))
        self.names = []
        self.addCleanup(self.drop)
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.desk = Desk(self.folder / "data")

    def drop(self):
        for name in self.names:
            self.admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')

    def target(self):
        name = "nf_switch_" + uuid4().hex
        self.names.append(name)
        address = urlsplit(PG)
        return {"provider": "postgres", "host": address.hostname, "port": address.port or 5432,
                "user": address.username, "password": address.password or "", "name": name}

    def outage(self, name, seconds):
        self.admin.execute(f'ALTER DATABASE "{name}" WITH ALLOW_CONNECTIONS false')
        self.admin.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname=%s", (name,))
        time.sleep(seconds)
        self.admin.execute(f'ALTER DATABASE "{name}" WITH ALLOW_CONNECTIONS true')

    def test_switch_there_and_back_keeps_current_records(self):
        desk, target = self.desk, self.target()
        with desk.running():
            desk.sign_in()
            desk.json("/flows", {"name": "Made on SQLite", "steps": ["Copy file"]})
            first = desk.process_file(b"processed on SQLite")
            self.assertTrue(desk.json("/server-database-settings", {"action": "test", **target})["ok"])

            state = desk.switch(**target)
            self.assertEqual((state["provider"], state["last"]["outcome"]), ("postgres", "Applied"))
            self.assertIn("Made on SQLite", desk.flows())
            self.assertEqual(gzip.decompress(desk.call("/output/" + first)), b"processed on SQLite")
            desk.json("/flows", {"name": "Made on PostgreSQL", "steps": ["Copy file"]})
            second = desk.process_file(b"processed on PostgreSQL")

            self.outage(target["name"], 3)
            time.sleep(1)
            third = desk.process_file(b"processed after the outage")

            state = desk.switch(provider="sqlite")
            self.assertEqual((state["provider"], state["last"]["outcome"]), ("sqlite", "Applied"))
            self.assertLessEqual({"Made on SQLite", "Made on PostgreSQL"}, desk.flows())
            for key in (first, second, third):
                self.assertEqual(desk.json("/job-status/" + key)["status"], "Complete")
            desk.process_file(b"processed on SQLite again")

            # The old PostgreSQL copy is out of date by now, so it must not come back as the live database.
            state = desk.switch(**target)
            self.assertEqual((state["provider"], state["last"]["outcome"]), ("sqlite", "Failed"))
            self.assertIn("already holds Noctiflux records", state["last"]["message"])
            self.assertIn("Made on PostgreSQL", desk.flows())
            desk.process_file(b"processed after a refused switch")
        self.assertEqual(len([path for path in desk.data.glob("queue.sqlite.before-switch-*")
                              if path.suffix.removeprefix(".before-switch-").isdigit()]), 1)

    def test_refused_targets_say_why_and_leave_sqlite_running(self):
        import psycopg

        desk, used = self.desk, self.target()
        self.admin.execute(f'CREATE DATABASE "{used["name"]}"')
        with closing(psycopg.connect(PG, dbname=used["name"], autocommit=True)) as con:
            con.execute("CREATE TABLE someone_elses(id int)")
        with desk.running():
            desk.sign_in()
            for target, reason in ((used, "Choose an empty PostgreSQL schema"),
                                   ({**self.target(), "port": int(port())}, "Could not connect to PostgreSQL")):
                with self.subTest(reason=reason):
                    state = desk.switch(**target)
                    self.assertEqual((state["provider"], state["last"]["outcome"]), ("sqlite", "Failed"))
                    self.assertIn(reason, state["last"]["message"])
            with self.assertRaises(HTTPError) as refused:
                desk.json("/server-database-settings", {"action": "switch", "provider": "sqlite"})
            self.assertEqual(refused.exception.code, 400)
            desk.process_file(b"still on SQLite")

    def test_a_copy_finished_before_a_crash_is_recognized(self):
        data = self.folder / "data"
        data.mkdir()
        target = self.target()
        with server_database.server_database_triggers.bundled_database() as template:
            os.replace(template, data / "queue.sqlite")
        request = {"id": uuid4().hex, "target": server_database_switch.pack(data, target)}
        server_database_switch.write(data, {"active": {"provider": "sqlite"}, "pending": request, "last": None})

        def opened(settings, *, seed=None):
            from contextlib import ExitStack

            with ExitStack() as guard:
                connect = server_database.open_server(settings, data, guard, seed=seed)
                seed.activate(connect)
                with closing(connect()) as con, con:
                    con.execute("INSERT INTO flows(name,steps) VALUES('Marker','[]')")
                    return con.execute("SELECT count(*) FROM flows WHERE name='Marker'").fetchone()[0]

        state = server_database_switch.read(data)
        self.assertEqual(server_database_switch.attempt(data, state, None, opened), 1)
        # The server stopped before it could record the result, so the same request runs again.
        self.assertEqual(server_database_switch.attempt(data, state, None, opened), 2)
        other = {**state, "pending": {**request, "id": uuid4().hex}}
        with self.assertRaisesRegex(server_database.DatabaseUnavailable, "already holds Noctiflux records"):
            server_database_switch.attempt(data, other, None, opened)


class JournalTests(unittest.TestCase):
    def test_server_uses_a_write_ahead_log_and_folds_it_in_when_it_stops(self):
        with tempfile.TemporaryDirectory() as folder:
            desk = Desk(Path(folder).resolve() / "data")
            path = desk.data / "queue.sqlite"
            with desk.running():
                desk.sign_in()
                self.assertTrue(path.with_name("queue.sqlite-wal").exists())
                with closing(sqlite3.connect(path, timeout=0, isolation_level=None)) as reader:
                    reader.execute("BEGIN")
                    reader.execute("SELECT count(*) FROM flows").fetchone()
                    # With a rollback journal this open read would hold up every commit.
                    desk.json("/flows", {"name": "Saved during a read", "steps": ["Copy file"]})
                self.assertIn("Saved during a read", desk.flows())
            desk.env[sqlite_journal.SETTING] = "delete"
            with desk.running():
                self.assertFalse(path.with_name("queue.sqlite-wal").exists())
                with closing(sqlite3.connect(path)) as con:
                    self.assertEqual(con.execute("PRAGMA journal_mode").fetchone(), ("delete",))
                    self.assertTrue(con.execute("SELECT 1 FROM flows WHERE name='Saved during a read'").fetchone())

    def test_a_crash_before_a_switch_back_does_not_leak_its_journal(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path = root / "queue.sqlite"
            stale = sqlite3.connect(path)
            stale.execute("PRAGMA journal_mode=WAL")
            stale.execute("PRAGMA wal_autocheckpoint=0")
            stale.execute("CREATE TABLE stale(id)")
            stale.commit()
            copies = {suffix: Path(f"{path}{suffix}").read_bytes() for suffix in ("", "-wal", "-shm")}
            stale.close()
            for suffix, content in copies.items():
                Path(f"{path}{suffix}").write_bytes(content)
            sqlite_journal.set_aside(path, root / "aside")
            self.assertEqual({item.name for item in root.iterdir()}, {"aside", "aside-wal", "aside-shm"})
            with closing(sqlite3.connect(root / "aside")) as con:
                self.assertEqual(con.execute("SELECT count(*) FROM stale").fetchone(), (0,))

    def test_unknown_journal_setting_is_refused(self):
        with unittest.mock.patch.dict(os.environ, {sqlite_journal.SETTING: "memory"}):
            with self.assertRaisesRegex(ValueError, "must be wal or delete"):
                sqlite_journal.requested()


if __name__ == "__main__":
    unittest.main()
