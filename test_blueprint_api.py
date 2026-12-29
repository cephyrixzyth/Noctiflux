import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import public_api
from test_public_api import SignedRequests


class BlueprintApiTests(SignedRequests, unittest.TestCase):
    def setUp(self):
        import app
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.data = Path(scratch.name) / "server"
        with patch.object(app, "DATA", self.data):
            app.setup()
            self.con = app.db()
        self.addCleanup(self.con.close)
        self.token = public_api.configure(self.con, {"enabled": True, "rotate": True})["token"]

    def test_palette_lists_elements_with_settings_and_outcomes(self):
        code, rows = self.send("GET", "/api/blueprints/elements")
        self.assertEqual(code, 200)
        by_id = {row["id"]: row for row in rows}
        check = by_id["video.is_hevc"]
        self.assertEqual((check["label"], check["group"], check["outcomes"]), ("Is HEVC", "Video", ["Yes", "No"]))
        code, names = self.send("GET", "/api/blueprints/variables")
        self.assertEqual(code, 200)
        self.assertIn("file.path", names)
        self.assertNotIn("file.FullName", names)
        copy = by_id["file.copy"]
        self.assertIn("destination_path", [field["name"] for field in copy["settings"]])
        self.assertNotIn("DestinationPath", [field["name"] for field in copy["settings"]])
        self.assertTrue(all(field.get("help") for field in copy["settings"] if field["name"] == "destination_path"))

    def test_save_read_list_update_and_delete(self):
        import blueprint
        import flow_defaults
        starter = blueprint.encode(next(d for d in flow_defaults.definitions() if d["name"] == "Picture to WebP"))
        self.assertEqual(self.send("GET", "/api/blueprints"), (200, []))
        code, saved = self.send("POST", "/api/blueprints", starter)
        self.assertEqual(code, 200, saved)
        self.assertEqual((saved["id"], saved["name"], saved["kind"]), (starter["id"], "Picture to WebP", "process"))
        self.assertEqual([step["element"] for step in saved["steps"]], ["image.input", "image.convert", "library.deliver"])
        code, listed = self.send("GET", "/api/blueprints")
        self.assertEqual((code, [(row["name"], row["steps"]) for row in listed]), (200, [("Picture to WebP", 3)]))
        code, read = self.send("GET", "/api/blueprints/" + saved["id"])
        self.assertEqual((code, read), (200, saved))
        convert = next(step for step in read["steps"] if step["element"] == "image.convert")
        convert["settings"]["quality"] = 55
        code, updated = self.send("POST", "/api/blueprints", {**read, "enabled": True, "summary": "Smaller pictures"})
        self.assertEqual(code, 200, updated)
        self.assertEqual((updated["enabled"], updated["summary"], updated["revision"] > saved["revision"]),
                         (True, "Smaller pictures", True))
        self.assertEqual(next(s for s in updated["steps"] if s["element"] == "image.convert")["settings"]["quality"], 55)

    def test_saved_modules_appear_as_elements_and_jumps_name_a_blueprint(self):
        import blueprint
        import elements
        import flow_defaults
        import uuid
        first, last = str(uuid.uuid4()), str(uuid.uuid4())
        module = {"format": blueprint.FORMAT, "name": "Shared steps", "kind": "module", "steps": [
            {"id": first, "element": "subflow.input", "at": [96, 96], "routes": {elements.outcomes("subflow.input")[0]: last}},
            {"id": last, "element": "subflow.output_1", "at": [360, 96]}]}
        code, saved_module = self.send("POST", "/api/blueprints", module)
        self.assertEqual((code, saved_module.get("kind")), (200, "module"), saved_module)
        rows = {row["id"]: row for row in self.send("GET", "/api/blueprints/elements")[1]}
        entry = rows["module:" + saved_module["id"]]
        self.assertEqual((entry["label"], entry["group"], entry["saved"]), ("Shared steps", "Modules", True))
        base = blueprint.encode(next(d for d in flow_defaults.definitions() if d["kind"] == "process"))
        base.pop("id", None)
        code, target = self.send("POST", "/api/blueprints", {**base, "name": "Target"})
        self.assertEqual(code, 200, target)
        source = next(item for item in base["steps"] if rows[item["element"]].get("source"))
        jump = {"id": str(uuid.uuid4()), "element": "flow.goto", "at": [360, 96],
                "settings": {"blueprint": target["id"], "update_blueprint_used": True}}
        step = {"id": str(uuid.uuid4()), "element": "module:" + saved_module["id"], "at": [360, 240],
                "routes": {"1": jump["id"]}}
        start = {**source, "routes": {next(iter(source["routes"])): step["id"]}}
        code, saved = self.send("POST", "/api/blueprints", {**base, "name": "Caller", "steps": [start, step, jump]})
        self.assertEqual(code, 200, saved)
        by_element = {item["element"]: item for item in saved["steps"]}
        self.assertEqual(by_element["flow.goto"]["settings"]["blueprint"], target["id"])
        self.assertIn("module:" + saved_module["id"], by_element)
        listed = {row["name"]: row for row in self.send("GET", "/api/blueprints")[1]}
        self.assertIsInstance(listed["Caller"]["run"], int)
        users = [{"id": saved["id"], "name": "Caller", "kind": "blueprint"}]
        self.assertEqual((listed["Target"]["used_by"], listed["Shared steps"]["used_by"]), (users, users))
        code, exported = self.send("GET", "/api/blueprints/" + saved["id"] + "/export")
        self.assertEqual(json.loads(exported)["requires"], [saved_module["id"]])
        self.assertNotIn("run", {key for key in listed["Shared steps"] if listed["Shared steps"]["kind"] == "failure"})

    def test_enable_rename_copy_export_import_and_starters(self):
        import blueprint
        import flow_defaults
        starter = blueprint.encode(next(d for d in flow_defaults.definitions() if d["name"] == "Picture to WebP"))
        saved = self.send("POST", "/api/blueprints", starter)[1]
        root = "/api/blueprints/" + saved["id"]
        code, on = self.send("POST", root + "/enable")
        self.assertEqual((code, on["enabled"]), (200, True))
        self.assertFalse(self.send("POST", root + "/disable")[1]["enabled"])
        code, renamed = self.send("POST", root + "/rename", {"name": "Pictures, smaller"})
        self.assertEqual((code, renamed["name"], renamed["id"]), (200, "Pictures, smaller", saved["id"]))
        self.assertEqual(self.send("POST", root + "/rename", {"name": ""})[0], 400)
        code, copy = self.send("POST", root + "/copy")
        self.assertEqual((code, copy["name"], copy["kind"]), (201, "Pictures, smaller (2)", "process"))
        self.assertNotEqual(copy["id"], saved["id"])
        self.assertTrue(set(step["id"] for step in copy["steps"]).isdisjoint(step["id"] for step in saved["steps"]))
        first = copy["steps"][0]
        self.assertEqual(list(first["routes"].values()), [copy["steps"][1]["id"]])
        code, form = self.send("POST", root + "/copy", {"as_drop_form": True})
        self.assertEqual((code, form["kind"]), (201, "drop"))
        self.assertEqual(self.send("POST", root + "/default")[0], 400)
        code, exported = self.send("GET", root + "/export")
        exported = json.loads(exported)
        self.assertEqual(code, 200)
        self.assertEqual((exported["format"], exported["name"]), ("noctiflux.blueprint", "Pictures, smaller"))
        self.assertNotIn("id", exported)
        self.assertNotIn("enabled", exported)
        code, imported = self.send("POST", "/api/blueprints/import", exported)
        self.assertEqual((code, imported["name"], imported["enabled"]), (201, "Pictures, smaller (4)", True))
        self.assertEqual([step["element"] for step in imported["steps"]], [step["element"] for step in saved["steps"]])
        self.assertEqual(len(self.send("GET", "/api/blueprints")[1]), 4)
        self.assertEqual(self.send("POST", "/api/blueprints/delete", {"ids": [copy["id"], "not-an-id"]})[0], 400)
        self.assertEqual(self.send("POST", "/api/blueprints/delete", {"ids": [copy["id"], imported["id"]]}),
                         (200, {"deleted": [copy["id"], imported["id"]]}))
        self.assertEqual(len(self.send("GET", "/api/blueprints")[1]), 2)
        self.assertEqual(self.send("GET", "/api/blueprints/failure-default")[0], 404)
        self.assertEqual(self.send("POST", "/api/blueprints/restore-starters", {"replace": False}), (200, {"restored": True}))
        code, listed = self.send("GET", "/api/blueprints")
        self.assertGreater(len(listed), 10)
        handler = next(row for row in listed if row["kind"] == "failure")
        code, chosen = self.send("POST", "/api/blueprints/" + handler["id"] + "/default", {"default": True})
        self.assertEqual((code, chosen["default"]), (200, True))
        self.send("POST", "/api/blueprints/" + handler["id"] + "/enable")
        self.assertEqual(self.send("GET", "/api/blueprints/failure-default")[1]["id"], handler["id"])

    def test_check_reports_whether_a_blueprint_can_run(self):
        import blueprint
        import flow_defaults
        starter = blueprint.encode(next(d for d in flow_defaults.definitions() if d["kind"] == "process"))
        code, reply = self.send("POST", "/api/blueprints/check", starter)
        self.assertEqual((code, reply["runnable"], reply["problems"]), (200, True, []), reply)
        self.assertEqual(self.send("GET", "/api/blueprints"), (200, []))
        jump = {"id": "00000000-0000-4000-8000-0000000000aa", "element": "flow.goto", "at": [0, 0],
                "settings": {"blueprint": "00000000-0000-4000-8000-0000000000bb"}}
        code, reply = self.send("POST", "/api/blueprints/check", {**starter, "steps": [*starter["steps"], jump]})
        self.assertEqual(code, 200, reply)

    def test_failure_blueprints_and_plain_errors(self):
        import blueprint
        import flow_defaults
        alert = blueprint.encode(next(d for d in flow_defaults.definitions() if d["name"] == "Failure to Gotify"))
        code, saved = self.send("POST", "/api/blueprints", alert)
        self.assertEqual((code, saved["kind"]), (200, "failure"))
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM failure_flows").fetchone()[0], 1)
        for change, reason in (({"steps": []}, "exactly one source step"), ({"kind": "loop"}, "kind must be"),
                               ({"format": "x"}, "Not a Noctiflux blueprint")):
            code, reply = self.send("POST", "/api/blueprints", {**alert, **change})
            self.assertEqual(code, 400)
            self.assertIn(reason, reply["error"])


class BlueprintConsoleTests(unittest.TestCase):
    def test_console_session_reads_and_writes_with_the_design_permission(self):
        import http.client
        import json
        import threading
        from contextlib import closing
        from http.server import ThreadingHTTPServer
        from urllib.parse import urlencode
        import app
        import auth
        import blueprint
        import console_permissions as permissions
        import flow_defaults

        password = "blueprint fixture password"
        starter = blueprint.encode(next(d for d in flow_defaults.definitions() if d["name"] == "Music to MP3"))
        with tempfile.TemporaryDirectory() as temp, patch.object(app, "DATA", Path(temp)):
            app.setup()
            with closing(app.db()) as con, con:
                auth.account(con, "designer", password, permissions.role_for_mask(permissions.FLAGS["Flows"]))
                auth.account(con, "reader", password, permissions.role_for_mask(permissions.FLAGS["Reports"]))
            with ThreadingHTTPServer(("127.0.0.1", 0), app.Handler) as server, patch.object(app, "PORT", server.server_port):
                threading.Thread(target=server.serve_forever, daemon=True).start()
                try:
                    def request(method, path, cookie="", data=None, form=False, extra=None):
                        headers = {"Cookie": cookie, "Origin": f"http://127.0.0.1:{server.server_port}", **(extra or {})}
                        body = None
                        if data is not None:
                            body = urlencode(data) if form else json.dumps(data)
                            headers["Content-Type"] = "application/x-www-form-urlencoded" if form else "application/json"
                        with closing(http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)) as client:
                            client.request(method, path, body=body, headers=headers)
                            reply = client.getresponse()
                            return reply.status, reply.headers, reply.read()

                    def login(user):
                        code, headers, _ = request("POST", "/login", data={"user": user, "password": password}, form=True)
                        self.assertEqual(code, 303)
                        return headers["Set-Cookie"].split(";")[0]

                    self.assertEqual(request("GET", "/blueprints")[0], 401)
                    reader = login("reader")
                    self.assertEqual(request("GET", "/blueprints", reader)[0], 403)
                    self.assertEqual(request("POST", "/blueprints", reader, starter)[0], 403)
                    designer = login("designer")
                    code, _, body = request("POST", "/blueprints", designer, starter)
                    self.assertEqual(code, 200, body)
                    saved = json.loads(body)
                    code, _, body = request("GET", "/blueprints", designer)
                    self.assertEqual((code, [row["name"] for row in json.loads(body)]), (200, ["Music to MP3"]))
                    code, _, body = request("GET", "/blueprints/" + saved["id"], designer)
                    self.assertEqual((code, json.loads(body)), (200, saved))
                    # The editor names the revision it opened; a second save from that copy is refused.
                    opened = {"X-Blueprint-Revision": str(saved["revision"])}
                    code, _, body = request("POST", "/blueprints", designer, saved, extra=opened)
                    self.assertEqual(code, 200, body)
                    self.assertNotEqual(json.loads(body)["revision"], saved["revision"])
                    code, _, body = request("POST", "/blueprints", designer, saved, extra=opened)
                    self.assertEqual(code, 409, body)
                    saved = json.loads(request("GET", "/blueprints/" + saved["id"], designer)[2])
                    code, _, body = request("GET", "/blueprints/elements", designer)
                    self.assertEqual(code, 200)
                    self.assertIn("audio.to_mp3", [row["id"] for row in json.loads(body)])
                    self.assertEqual(request("GET", "/blueprints/editor")[0], 401)
                    self.assertEqual(request("GET", "/blueprints/editor", reader)[0], 403)
                    code, headers, body = request("GET", "/blueprints/editor", designer)
                    self.assertEqual((code, headers["Content-Type"]), (200, "text/html; charset=utf-8"))
                    self.assertIn(b'src="/blueprints/editor.js"', body)
                    code, headers, body = request("GET", "/blueprints/editor.js", designer)
                    self.assertEqual((code, headers["Content-Type"]), (200, "text/javascript"))
                    self.assertIn(b"noctiflux.blueprint", body)
                    code, headers, body = request("GET", "/blueprints/fields.js", designer)
                    self.assertEqual((code, headers["Content-Type"]), (200, "text/javascript"))
                    self.assertEqual(request("GET", "/blueprints/fields.js", reader)[0], 403)
                    self.assertEqual(json.loads(request("GET", "/blueprints/choices", designer)[2])["tags"], [])
                    palette = {row["id"]: row for row in json.loads(request("GET", "/blueprints/elements", designer)[2])}
                    self.assertTrue(palette["file.input"].get("source"))
                    self.assertNotIn("source", palette["file.copy"])
                    self.assertEqual(request("DELETE", "/blueprints/" + saved["id"], designer)[0], 200)
                    self.assertEqual(json.loads(request("GET", "/blueprints", designer)[2]), [])
                    with closing(app.db()) as con:
                        actors = {row[0] for row in con.execute("SELECT actor FROM audit_log")} if con.execute(
                            "SELECT 1 FROM sqlite_master WHERE name='audit_log'").fetchone() else set()
                    self.assertNotIn("Signed API", actors)
                finally:
                    server.shutdown()


if __name__ == "__main__":
    unittest.main()
