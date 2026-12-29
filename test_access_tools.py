"""AI assistants (MCP), the command line program, the settings file and the installable app, against a running server."""
from contextlib import closing
from http.client import HTTPConnection
import io
import json
import os
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
import tempfile
import unittest
from threading import Event
from unittest.mock import patch

import app
import languages
import mcp_server
import noctiflux_cli
import public_api
import settings_file
from test_two_step import TwoStep as Base


class Desk(Base):
    def setUp(self):
        super().setUp()
        self.con = self.enterContext(closing(app.db()))
        public_api.configure(self.con, {"enabled": True, "token": "fixture-token"})
        import flow_defaults
        import blueprint

        call(self.con, "POST", "/api/blueprints", blueprint.encode(next(row for row in flow_defaults.definitions() if row["name"] == "Picture to WebP")) | {"enabled": True})
        self.media = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"NOCTIFLUX_NATIVE_PATH_MAP": json.dumps({str(self.media): str(self.media)})}))
        self.addCleanup(self.con.rollback)


for name in dir(Base):
    if name.startswith("test"):
        setattr(Desk, name, None)


class AssistantTests(Desk):
    def rpc(self, method, params=None, *, token="work", id_=1, headers=None):
        token = mcp_server.tokens(self.con).get(token, token)
        self.con.rollback()
        with closing(HTTPConnection("127.0.0.1", self.port, timeout=20)) as con:
            message = {"jsonrpc": "2.0", "method": method, **({"params": params} if params is not None else {}), **({"id": id_} if id_ is not None else {})}
            con.request("POST", "/mcp", json.dumps(message), {"Host": f"localhost:{self.port}", "Authorization": f"Bearer {token}", "Content-Type": "application/json", **(headers or {})})
            answer = con.getresponse()
            text = answer.read()
            return answer.status, json.loads(text) if answer.headers.get('Content-Type') == 'application/json' else None

    def tool(self, name, token="work", **arguments):
        answer = self.rpc("tools/call", {"name": name, "arguments": arguments}, token=token)[1]
        if "error" in answer:
            return answer["error"]
        text = answer["result"]["content"][0]["text"]
        return ("refused", text) if answer["result"]["isError"] else json.loads(text)

    def test_opening_and_tokens(self):
        code, answer = self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}})
        self.assertEqual((code, answer["result"]["protocolVersion"], answer["result"]["serverInfo"]["name"]), (200, "2025-06-18", "noctiflux"))
        self.assertEqual(self.rpc("initialize", {"protocolVersion": "1999-01-01"})[1]["result"]["protocolVersion"], mcp_server.VERSIONS[0])
        self.assertEqual(self.rpc("notifications/initialized", id_=None), (202, None))
        self.assertEqual(self.rpc("ping")[1]["result"], {})
        self.assertEqual(self.rpc("resources/list")[1]["error"]["code"], -32601)
        for wrong in ("fixture-token", "", "x", "\u00e4"):
            self.assertEqual(self.rpc("ping", token=wrong)[0], 401)
        self.assertEqual(self.rpc("ping", headers={"Origin": "http://evil.example"})[0], 403)
        self.assertEqual(self.ask("GET", "/mcp")[0], 401)
        public_api.configure(self.con, {"token": "another-token"})
        self.con.commit()
        old = mcp_server.hmac.new(b"fixture-token", b"noctiflux assistant work", "sha256").hexdigest()
        self.assertEqual(self.rpc("ping", token=old)[0], 401)
        public_api.configure(self.con, {"enabled": False})
        self.con.commit()
        with patch.object(mcp_server, "tokens", wraps=mcp_server.tokens):
            self.assertEqual(self.ask("GET", "/mcp")[0], 404)

    def test_what_each_token_may_do(self):
        look = {tool["name"] for tool in self.rpc("tools/list", token="look")[1]["result"]["tools"]}
        work = self.rpc("tools/list")[1]["result"]["tools"]
        self.assertEqual((look, {tool["name"] for tool in work}), (set(mcp_server.READ), {*mcp_server.READ, *mcp_server.WORK}))
        self.assertTrue(all(tool["description"] and tool["inputSchema"]["type"] == "object" for tool in work))
        self.assertIn("Unknown tool", self.tool("pause_processing", token="look")["message"])
        self.assertEqual(self.tool("pause_processing", minutes=5), {"paused": True})
        self.assertTrue(self.tool("server_status")["pause"]["paused"])
        self.assertEqual(self.tool("resume_processing"), {"paused": False})

    def test_work_with_files(self):
        path = self.media / "a.txt"
        path.write_text("hello")
        flow = next(row for row in self.tool("list_blueprints") if row["kind"] == "process")
        self.assertEqual(self.tool("process_files", paths=[str(path)], blueprint=flow["name"].upper()), {"queued": 1})
        row = self.tool("list_files", search="a.txt")["files"][0]
        self.assertEqual((row["name"], row["status"], self.tool("file_details", id=row["id"])["path"]), ("a.txt", "queued", str(path)))
        self.assertEqual(self.tool("list_files", status="failed")["total"], 0)
        self.assertEqual(self.tool("cancel_files", ids=[row["id"]]), {"cancelled": 1})
        self.assertEqual(self.tool("retry_files", ids=[row["id"]]), {"queued": 1})
        self.assertIsInstance(self.tool("list_libraries"), list)
        self.assertEqual(self.tool("search_library", text="nothing")["count"], 0)
        for name, given in (("process_files", {"paths": [str(path)], "blueprint": "nope"}), ("file_details", {"id": "../status"}), ("file_details", {}), ("list_files", {"status": "x"}),
                            ("list_files", {"limit": 0}), ("list_files", {"more": 1}), ("process_files", {"paths": "x", "blueprint": "y"}), ("scan_library", {"library": "nope"})):
            with self.subTest(name, given=given):
                self.assertEqual(self.tool(name, **given)[0], "refused")


class CommandLineTests(Desk):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, {"NOCTIFLUX_URL": self.origin.replace("localhost", "127.0.0.1"), "NOCTIFLUX_API_TOKEN": "fixture-token", "XDG_CONFIG_HOME": str(self.media / "c")}))

    def run_it(self, *words):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(app.Handler, "log_message"), redirect_stdout(out), redirect_stderr(err):
            code = noctiflux_cli.main(words)
        return code, out.getvalue(), err.getvalue()

    def test_a_file_from_start_to_end(self):
        path = self.media / "b\x1b[2J.txt"
        path.write_text("x")
        flow = next(row for row in json.loads(self.run_it("blueprints", "--json")[1]) if row["kind"] == "process")["name"]
        self.assertEqual(self.run_it("add", str(path), "-b", flow), (0, "1 queued\n", ""))
        code, shown, _ = self.run_it("files")
        self.assertIn("queued", shown)
        self.assertNotIn("\x1b", shown)
        id_ = json.loads(self.run_it("files", "--json", "--search", "[2J")[1])["files"][0]["id"]
        for command in ("prioritize", "cancel", "retry"):
            self.assertEqual(self.run_it(command, id_)[0], 0, command)
        self.assertEqual(self.run_it("wait", id_, "--timeout", "0.0001")[0], 2)
        for words in (("status",), ("libraries",), ("search", "nothing"), ("scan",), ("log", id_), ("pause", "5"), ("resume",), ("api", "get", "files/counts")):
            self.assertEqual(self.run_it(*words)[0], 0, words)
        self.assertEqual(self.run_it("add", str(path), "-b", "nope")[0], 2)

    def test_setup(self):
        with patch.dict(os.environ), patch("sys.stdin", io.StringIO("fixture-token\n")):
            address = os.environ.pop("NOCTIFLUX_URL")
            del os.environ["NOCTIFLUX_API_TOKEN"]
            self.assertIn("setup", self.run_it("status")[2])
            self.assertEqual(self.run_it("setup", address)[0], 0)
            self.assertEqual(noctiflux_cli.settings_path().stat().st_mode & 0o777, 0o600)
            self.assertEqual(self.run_it("status")[0], 0)
        with patch.dict(os.environ, {"NOCTIFLUX_API_TOKEN": "wrong"}):
            self.assertIn("401", self.run_it("status")[2])


class SettingsFileTests(Desk):
    def setUp(self):
        super().setUp()
        self.file = self.media / "noctiflux.yaml"
        self.enterContext(patch.dict(os.environ, {"NOCTIFLUX_SETTINGS_FILE": str(self.file), "RADARR_KEY": "sec\"ret: 1"}))
        (self.media / "films").mkdir()

    def apply(self, text):
        self.file.write_text(text, encoding="utf-8")
        self.con.rollback()
        return {row["name"]: row["problem"] for row in settings_file.apply(app.db, app.DATA, Event())}

    def test_export_and_apply_give_the_same(self):
        import libraries

        with self.con:
            flow = self.con.execute("SELECT id FROM flows").fetchone()[0]
            libraries.create(self.con, {"name": "Films", "path": str(self.media / "films"), "flow": flow, "enabled": False, "extensions": ["mkv"]})
        first = settings_file.export(self.con, app.db, app.DATA)
        self.assertEqual(set(self.apply(first).values()), {""})
        self.assertEqual(settings_file.export(self.con, app.db, app.DATA), first)
        self.assertEqual(self.apply(first), {})

    def test_entries(self):
        text = f"""
variables: {{place: "${{RADARR_KEY}}", count: 5, on: yes}}
integrations:
  Radarr:
    server_url: http://radarr:7878
    api_key: ${{RADARR_KEY}}
    mapping: {{/movies: /media/films}}
blueprints:
  - file: one.json
libraries:
  - {{name: Films, path: "{self.media}/films", blueprint: Mine, extensions: [mkv, mp4], enabled: false}}
"""
        import plugin_settings

        source = next(row for row in call(self.con, "GET", "/api/blueprints") if row["kind"] == "process")
        blueprint = call(self.con, "GET", "/api/blueprints/" + source["id"]) | {"name": "Mine"}
        (self.media / "one.json").write_text(json.dumps(blueprint))
        done = self.apply(text)
        self.assertEqual(set(done.values()), {""}, done)
        self.assertEqual({row["name"]: row["value"] for row in call(self.con, "GET", "/api/variables")}, {"place": 'sec"ret: 1', "count": "5", "True": "true"})
        self.assertEqual(plugin_settings.values(self.con, "Radarr")["mapping"], [{"Key": "/movies", "Value": "/media/films"}])
        self.assertEqual(settings_file.export(self.con, app.db, app.DATA).count('sec"ret'), 1)
        self.assertEqual(self.apply(text), {})
        # A change on the page stays, until the entry itself changes.
        library = next(row for row in call(self.con, "GET", "/api/libraries") if row["name"] == "Films")
        self.assertEqual((library["enabled"], library["extensions"]), (False, ["mkv", "mp4"]))
        (self.media / "one.json").write_text(json.dumps(blueprint | {"summary": "New"}))
        self.assertEqual(self.apply(text), {"blueprints: Mine": ""})
        mine = [row for row in call(self.con, "GET", "/api/blueprints") if row["name"] == "Mine"]
        self.assertEqual([row.get("summary") for row in mine], ["New"])
        self.assertEqual(self.apply(text.replace("enabled: false", "priority: high, enabled: false")).keys(), {"libraries: Films"})

    def test_problems_do_not_stop_the_rest(self):
        done = self.apply("variables: {a: '${NOT_SET}', b: 1}\nintegrations: {Nope: {x: 1}}\nblueprints: [{file: missing.json}]\nlibraries: [{name: X, path: /x, blueprint: nope}]")
        self.assertEqual([name for name, problem in done.items() if not problem], ["variables: b"])
        self.assertEqual(len(done), 5)
        self.assertIn("variables: a", self.apply("variables: {a: '${NOT_SET}', b: 1}"))
        for wrong in ("a: b", "- 1", "variables: [1]", "x: [", "libraries: {a: 1}"):
            with self.subTest(wrong), self.assertRaises(ValueError):
                self.apply(wrong)
        settings_file.start(app.db, app.DATA, Event())


def call(con, method, path, body=None):
    import api_calls

    return api_calls.run(con, method, path, body, data=app.DATA, wake=Event(), db=app.db)


class LanguageTests(unittest.TestCase):
    def test_files_of_your_own_add_to_the_ones_that_come_along(self):
        data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (data / "languages").mkdir()
        (data / "languages" / "de.json").write_text('{"name": "Deutsch", "texts": {"Queue": "Schlange"}}')
        (data / "languages" / "nl.json").write_text('{"name": "Nederlands", "texts": {"Queue": "Wachtrij"}}')
        (data / "languages" / "it.json").write_text('{"texts": 1}')
        self.assertEqual([entry["code"] for entry in languages.read(data)], ["de", "es", "fr", "nl"])
        german = languages.read(data, "de")["texts"]
        self.assertEqual((german["Queue"], german["Save"]), ("Schlange", "Speichern"))
        self.assertIsNone(languages.read(data, "../de"))
        for code in ("de", "es", "fr"):
            for text, other in languages.read(data, code)["texts"].items():
                self.assertEqual(text.count("{}"), other.count("{}"), text)


class AppTests(Desk):
    def test_what_a_browser_asks_for(self):
        manifest = json.loads(self.ask("GET", "/noctiflux.webmanifest")[2])
        for path in ("/service-worker.js", "/server-away"):
            self.assertEqual(self.ask("GET", path)[0], 200)
        with closing(HTTPConnection("127.0.0.1", self.port, timeout=20)) as con:
            for icon in manifest["icons"]:
                con.request("GET", icon["src"], headers={"Host": f"localhost:{self.port}"})
                answer = con.getresponse()
                picture = answer.read()
                self.assertEqual((answer.status, f"{int.from_bytes(picture[16:20])}x{int.from_bytes(picture[20:24])}"), (200, icon["sizes"]))
        self.assertEqual(self.ask("GET", "/command-line")[0], 401)
        self.assertEqual(self.ask("GET", "/settings-file")[0], 401)


del Base

if __name__ == "__main__":
    unittest.main()
