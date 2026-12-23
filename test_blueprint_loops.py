import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

import blueprint
import graph
import native_executor
from test_public_api import SignedRequests


def step(element, name=None, **fields):
    return {"id": name or str(uuid4()), "element": element, **fields}


class BlueprintLoopTests(SignedRequests, unittest.TestCase):
    def setUp(self):
        import app
        import public_api

        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        with patch.object(app, "DATA", self.root / "server"):
            app.setup()
            self.con = app.db()
        self.addCleanup(self.con.close)
        self.token = public_api.configure(self.con, {"enabled": True, "rotate": True})["token"]

    def store(self, name, kind, steps, **fields):
        code, saved = self.send("POST", "/api/blueprints", {
            "format": blueprint.FORMAT, "name": name, "kind": kind, "enabled": True, "steps": steps, **fields})
        self.assertEqual(code, 200, saved)
        return saved

    def run_saved(self, saved, **context):
        key, = self.con.execute("SELECT id FROM flows WHERE name=?", (saved["name"],)).fetchone()
        plan = json.loads(graph.snapshot(self.con, key)[1])
        source = self.root / "input"
        source.write_text("fixture")
        logs = []
        list(graph.iterate(plan, lambda: "a.txt", lambda: source, on_log=lambda _, message: logs.append(message),
                           library_context={"customVariables": context}))
        return logs

    def loop(self, *body):
        module = self.store("Each " + uuid4().hex, "module", list(body))
        return self.store("Loop " + uuid4().hex, "process", [
            step("file.input", "start", routes={"Done": "loop"}),
            step("loop.list", "loop", settings={"module": module["id"], "list": "{CurrentList}"}, routes={"Done": "end"}),
            step("log.write", "end", settings={"message": "after the loop", "log_type": 2})])

    def test_step_limit_applies_to_each_item_of_a_loop(self):
        message = {"message": "item {IterationIndex}", "log_type": 2}
        saved = self.loop(step("subflow.input", "in", routes={"Done": "a"}),
                          step("log.write", "a", settings=message, routes={"Done": "b"}),
                          step("log.write", "b", settings=message, routes={"Done": "out"}),
                          step("subflow.output_1", "out"))
        logs = self.run_saved(saved, CurrentList=[str(number) for number in range(300)])
        self.assertEqual(logs.count("Info: item 300"), 2)
        self.assertEqual(logs[-1], "Info: after the loop")

    def test_an_item_that_never_ends_still_meets_the_limit(self):
        message = {"message": "again", "log_type": 2}
        saved = self.loop(step("subflow.input", "in", routes={"Done": "a"}),
                          step("log.write", "a", settings=message, routes={"Done": "b"}),
                          step("log.write", "b", settings=message, routes={"Done": "a"}),
                          step("subflow.output_1", "out"))
        with self.assertRaisesRegex(graph.NativeFlowFailure, "maximum number|Too many"):
            self.run_saved(saved, CurrentList=["one"])

    def test_module_exit_follows_the_element_not_its_title(self):
        for title in ("Finished", "Step 1", ""):
            with self.subTest(title=title):
                module = self.store("Exit " + uuid4().hex, "module", [
                    step("subflow.input", "in", routes={"Done": "out"}), step("subflow.output_2", "out", title=title)])
                saved = self.store("Caller " + uuid4().hex, "process", [
                    step("file.input", "start", routes={"Done": "call"}),
                    step("module:" + module["id"], "call", outcomes=2, routes={"1": "one", "2": "two"}),
                    step("log.write", "one", settings={"message": "one", "log_type": 2}),
                    step("log.write", "two", settings={"message": "two", "log_type": 2})])
                self.assertEqual(self.run_saved(saved), ["Info: two"])

    def test_copy_and_import_accept_plain_step_ids(self):
        saved = self.store("Plain ids", "process", [
            step("file.input", "start", routes={"Done": "copy"}),
            step("file.copy", "copy", settings={"destination_path": "/media"}, on_error="end"),
            step("flow.complete", "end")])
        for code, body in (self.send("POST", f"/api/blueprints/{saved['id']}/copy"),
                           self.send("POST", "/api/blueprints/import", {k: v for k, v in saved.items() if k != "id"})):
            self.assertEqual(code, 201, body)
            first, second, third = body["steps"]
            self.assertFalse({"start", "copy", "end"} & {first["id"], second["id"], third["id"]})
            self.assertEqual(first["routes"], {"Done": second["id"]})
            self.assertEqual(second["on_error"], third["id"])

    def test_copied_drop_form_fields_follow_their_steps(self):
        import interchange

        doc = {"steps": [{"id": "a", "links": None}, {"id": "b"}], "properties": {"fields": [{"fills": "a.quality"}]},
               "fields": [{"variable": "b.format", "show_if": "a.quality"}, {"variable": "loose", "show_if": None}]}
        interchange.rename_parts(doc, {"a": "x", "b": "y"})
        self.assertEqual(doc["properties"]["fields"], [{"fills": "x.quality"}])
        self.assertEqual(doc["fields"], [{"variable": "y.format", "show_if": "x.quality"},
                                         {"variable": "loose", "show_if": None}])

    def test_a_locked_blueprint_can_be_unlocked(self):
        for kind, first in (("process", "file.input"), ("failure", "flow.failure_input")):
            with self.subTest(kind=kind):
                saved = self.store("Locked " + kind, kind, [
                    step(first, routes={"Done": (last := step("log.write", settings={"message": "x", "log_type": 2}))["id"]}),
                    last], locked=True)
                root = "/api/blueprints/" + saved["id"]
                self.assertEqual(self.send("POST", root + "/rename", {"name": "Other " + kind})[0], 400)
                self.assertEqual(self.send("DELETE", root)[0], 400)
                code, body = self.send("POST", root + "/unlock")
                self.assertEqual((code, body.get("locked")), (200, None), body)
                self.assertEqual(self.send("POST", root + "/rename", {"name": "Other " + kind})[0], 200)
                self.assertEqual(self.send("DELETE", root)[0], 200)

    def test_a_saved_script_added_to_a_failure_blueprint_keeps_its_step_type(self):
        import native_notifications

        part = str(uuid4())
        doc = native_notifications.encode_handler(str(uuid4()), "Handler", [
            {"action": "NativeFunction", "kind": "Script:Scorer", "part": part, "outputs": 2, "model": {}}])
        self.assertEqual(next(step["type"] for step in doc["steps"] if step["id"] == part), "script")

    def test_malformed_id_lists_get_an_answer(self):
        for path in ("delete", "export"):
            for body in ([1, 2], {"ids": [5]}, {"ids": "x"}):
                with self.subTest(path=path, body=body):
                    self.assertEqual(self.send("POST", "/api/blueprints/" + path, body)[0], 400)


class ProgramArgumentTests(unittest.TestCase):
    def test_a_quoted_variable_stays_one_argument(self):
        variables = {"file.path": '/in/a" --delete "b.mkv', "extra": "-x 1", "My Dir": "/two words"}
        self.assertEqual(native_executor.expanded_arguments('-i "{file.path}" {extra} "--o={extra}" ""', variables),
                         ["-i", '/in/a" --delete "b.mkv', "-x", "1", "--o=-x 1", ""])
        self.assertEqual(native_executor.expanded_arguments('{My Dir}', variables), ["/two", "words"])

    @unittest.skipUnless(os.name == "posix", "uses a shell script")
    def test_cancelling_stops_the_program(self):
        with tempfile.TemporaryDirectory() as folder:
            command = Path(folder) / "slow"
            command.write_text("#!/bin/sh\necho started\nsleep 30\n")
            command.chmod(0o700)
            stop = threading.Event()
            threading.Timer(0.5, stop.set).start()
            begun = time.monotonic()
            with patch.dict(os.environ, NOCTIFLUX_EXECUTOR_COMMANDS=json.dumps({"slow": str(command)})):
                with self.assertRaises(InterruptedError):
                    native_executor.execute({"file_name": "slow"}, {}, folder, lambda message: None, stop.is_set)
            self.assertLess(time.monotonic() - begun, 10)


if __name__ == "__main__":
    unittest.main()
