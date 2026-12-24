import copy
import json
import unittest

import blueprint
import flow_defaults
import interchange


def compiled(doc):
    if doc["kind"] == "failure":
        import native_notifications
        return {"handler": native_notifications.compile_handler(doc, authored=True)}
    steps = interchange.from_native(doc)["steps"]
    return {key: value for key, value in steps.items() if key != "blueprint"}


class BlueprintTests(unittest.TestCase):
    def test_starters_survive_a_round_trip_and_compile_the_same(self):
        for doc in flow_defaults.definitions():
            with self.subTest(name=doc["name"]):
                saved = blueprint.encode(doc)
                self.assertEqual(json.loads(json.dumps(saved)), saved)
                back = blueprint.decode(saved)
                self.assertFalse(compiled(back).get("nativeDraft"), compiled(back).get("diagnostics"))
                self.assertEqual(compiled(back), compiled(doc))
                self.assertEqual(blueprint.encode(back), saved)

    def test_routes_use_outcome_names(self):
        doc = next(item for item in flow_defaults.definitions() if item["name"] == "Video to HEVC")
        saved = blueprint.encode(doc)
        check = next(step for step in saved["steps"] if step["element"] == "video.is_hevc")
        self.assertEqual(list(check["routes"]), ["No"])
        self.assertEqual((saved["kind"], check["title"]), ("process", "Already there?"))
        numbered = copy.deepcopy(saved)
        next(s for s in numbered["steps"] if s["element"] == "video.is_hevc")["routes"] = {"2": check["routes"]["No"]}
        self.assertEqual(compiled(blueprint.decode(numbered)), compiled(doc))

    def test_references_and_dynamic_outcomes(self):
        module = "0d5b4d2e-7d43-4a53-8a5f-0e1c2e9a7b11"
        doc = {"id": "5f0c7a0e-1111-4222-8333-444455556666", "name": "Calls a module", "kind": "process", "steps": [
            {"id": "a", "element": "file.input", "outputs": 1, "x": 1, "y": 2,
             "links": [{"input": 1, "output": 1, "target": "b"}]},
            {"id": "b", "element": "SubFlow:" + module, "outputs": 3, "settings": {"output": 1},
             "links": [{"input": 1, "output": 3, "target": "c"}],
             "error_link": {"input": 1, "output": -1, "target": "c"}},
            {"id": "c", "element": "flow.fail", "outputs": 0, "settings": {"reason": "stop"}}]}
        saved = blueprint.encode(doc)
        call = saved["steps"][1]
        self.assertEqual((call["element"], call["outcomes"], call["routes"], call["on_error"]),
                         ("module:" + module, 3, {"3": "c"}, "c"))
        back = blueprint.decode(saved)
        self.assertEqual(back["steps"][1]["element"], "SubFlow:" + module)
        self.assertEqual(back["steps"][1]["links"], doc["steps"][1]["links"])
        self.assertEqual(back["steps"][1]["error_link"], doc["steps"][1]["error_link"])

    def test_plain_reasons_for_bad_documents(self):
        good = blueprint.encode(flow_defaults.definitions()[0])
        cases = (({"format": "other"}, "Not a Noctiflux blueprint"), ({"name": " "}, "needs a name"),
                 ({"kind": "loop"}, "kind must be"), ({"extra": 1}, "Unknown blueprint entries: extra"),
                 ({"id": "nope"}, "must be a UUID"),
                 ({"steps": [{**good["steps"][0], "routes": {"Done": "missing"}}]}, "does not exist"),
                 ({"steps": [{**good["steps"][1], "routes": {"Maybe": good["steps"][1]["id"]}}]}, "is not an outcome of"),
                 ({"steps": [good["steps"][0], good["steps"][0]]}, "its own id"))
        for change, reason in cases:
            with self.subTest(reason=reason):
                with self.assertRaisesRegex(blueprint.BlueprintError, reason):
                    blueprint.decode({**good, **change})

    def test_settings_are_published_in_lower_case_and_stored_unchanged(self):
        import elements
        import flow_defaults
        self.assertEqual(elements.setting_name("DestinationPath"), "destination_path")
        self.assertEqual(elements.setting_name("UseHEVC"), "use_hevc")
        for uid in elements.table():
            elements.setting_names(uid)
        for doc in flow_defaults.definitions():
            saved = blueprint.encode(doc)
            for step in saved["steps"]:
                self.assertFalse([key for key in step.get("settings") or {} if key[:1].isupper()], doc["name"])
            for before, after in zip(doc["steps"], blueprint.decode(saved)["steps"]):
                self.assertEqual(before.get("settings") or None, after.get("settings") or None, doc["name"])

    def test_inputs_use_plain_names_and_survive_a_round_trip(self):
        stored = [{"name": "Quality", "type": "slider", "description": "Lower is smaller", "default": 60,
                   "min": 1, "max": 100, "required": False},
                  {"name": "Keep", "type": "flag", "default": False}, {"name": "Mode", "type": "choice", "options": ["Fast|f", "Slow|s"]}]
        doc = copy.deepcopy(next(d for d in flow_defaults.definitions() if d["kind"] == "process"))
        doc.setdefault("properties", {})["fields"] = stored
        published = blueprint.encode(doc)["inputs"]
        self.assertEqual(published[0], {"name": "Quality", "help": "Lower is smaller", "default": 60, "min": 1, "max": 100,
                                        "kind": "slider"})
        self.assertEqual(published[1:], [{"name": "Keep", "default": False, "kind": "flag"},
                                         {"name": "Mode", "options": ["Fast|f", "Slow|s"], "kind": "choice"}])
        back = blueprint.decode(blueprint.encode(doc))["properties"]["fields"]
        self.assertEqual([(f["name"], f["type"], f.get("default")) for f in back],
                         [("Quality", "slider", 60), ("Keep", "flag", False), ("Mode", "choice", None)])
        with self.assertRaisesRegex(blueprint.BlueprintError, "give it a name"):
            blueprint.decode({**blueprint.encode(doc), "inputs": [{"kind": "text"}]})

    def test_templates_keep_variable_names(self):
        doc = next(d for d in flow_defaults.definitions() if d["kind"] == "process")
        doc = copy.deepcopy(doc)
        doc["steps"][-1]["element"] = "file.copy"
        doc["steps"][-1]["settings"] = {"destination_path": "{library.path}/{file.stem}", "additional_files": ["{file.size}"]}
        saved = blueprint.encode(doc)
        self.assertEqual(saved["steps"][-1]["settings"],
                         {"destination_path": "{library.path}/{file.stem}", "additional_files": ["{file.size}"]})
        self.assertEqual(blueprint.decode(saved)["steps"][-1]["settings"], doc["steps"][-1]["settings"])

    def test_settings_decide_how_many_outcomes_a_step_has(self):
        entry = {"key": "{file.name}", "value": "clip"}
        for element, settings, count in (
                ("logic.if_text", {"outputs": 4, "variable": "kind", "options": ["a", "b", "c"]}, 4),
                ("logic.random", {"outputs": 5}, 5),
                ("function.javascript", {"outputs": 3, "code": "return 3;"}, 3),
                ("logic.matches", {"match_conditions": [entry, entry]}, 3),
                ("docker.run", {"image": "tool", "additional_outputs": ["other"]}, 2)):
            # The count kept from an earlier save must not win over the settings.
            for earlier in ({}, {"outcomes": 9}):
                with self.subTest(element=element, earlier=earlier):
                    doc = blueprint.decode({"format": "noctiflux.blueprint", "name": "Outcomes", "steps": [
                        {"id": "3f0c5f0e-6a3c-4d53-9d0a-0b7f7a3f1c01", "element": "file.input",
                         "routes": {"Done": "3f0c5f0e-6a3c-4d53-9d0a-0b7f7a3f1c02"}},
                        {"id": "3f0c5f0e-6a3c-4d53-9d0a-0b7f7a3f1c02", "element": element, "settings": settings,
                         "routes": {str(count): "3f0c5f0e-6a3c-4d53-9d0a-0b7f7a3f1c03"}, **earlier},
                        {"id": "3f0c5f0e-6a3c-4d53-9d0a-0b7f7a3f1c03", "element": "flow.complete"}]})
                    self.assertEqual(doc["steps"][1]["outputs"], count)
                    self.assertFalse(compiled(doc).get("nativeDraft"), compiled(doc).get("diagnostics"))


if __name__ == "__main__":
    unittest.main()
