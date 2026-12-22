import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

MANIFEST = {"id": "sample", "name": "Sample tools", "elements": [
    {"id": "sample.size_gate", "label": "Size Gate", "outcomes": ["Small", "Large"],
     "fields": [{"name": "Limit", "kind": "integer", "default": 10, "help": "Largest small file, in bytes."},
                {"name": "Note", "kind": "text"}]},
    {"id": "sample.copy_upper", "label": "Uppercase Copy"}]}
SOURCE = '''
from pathlib import Path

def size_gate(step):
    size = Path(step.file).stat().st_size
    step.variables["sample.Size"] = size
    step.log(f"{step.settings['Note']} {size} bytes")
    return "Small" if size <= step.settings["Limit"] else "Large"

def copy_upper(step):
    target = Path(step.file).with_suffix(".upper")
    target.write_text(Path(step.file).read_text().upper())
    step.use_file(target)
'''


def chain(*nodes):
    return {"start": "0", "nodes": [{"id": str(i), "next": str(i + 1) if i + 1 < len(nodes) else None, **node}
                                    for i, node in enumerate(nodes)]}


class ElementPluginTests(unittest.TestCase):
    def setUp(self):
        import element_plugins
        import elements
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        plugin = self.folder / "plugins" / "sample"
        plugin.mkdir(parents=True)
        (plugin / "plugin.json").write_text(json.dumps(MANIFEST))
        (plugin / "plugin.py").write_text(SOURCE)
        self.enterContext(patch.dict(os.environ, NOCTIFLUX_ELEMENT_PLUGINS=str(plugin.parent)))
        for cached in (element_plugins.installed, elements.registry, elements.table):
            cached.cache_clear()
            self.addCleanup(cached.cache_clear)
        self.plugins = element_plugins

    def test_registry_describes_plugin_elements(self):
        import elements
        self.assertEqual(elements.label("sample.size_gate"), "Size Gate")
        self.assertEqual(elements.outcomes("sample.size_gate"), ["Small", "Large"])
        self.assertEqual(elements.field_help("sample.size_gate"), {"Limit": "Largest small file, in bytes."})
        row = elements.table()["sample.copy_upper"]
        self.assertEqual((row["group"], row["outputs"], row["defaults"]), ("Sample tools", 1, {}))
        self.assertEqual(elements.label("file.copy"), "Copy File")

    def test_settings_are_checked_against_the_manifest(self):
        self.assertEqual(self.plugins.outputs("sample.size_gate", {}), 2)
        self.assertEqual(self.plugins.settings("sample.size_gate", {"Limit": 3}), {"Limit": 3, "Note": ""})
        for bad in ({"Limit": "3"}, {"Limit": True}, {"Other": 1}, {"Note": 5}):
            self.assertIsNone(self.plugins.outputs("sample.size_gate", bad), bad)

    def test_step_runs_logs_sets_variables_and_picks_an_outcome(self):
        data = self.folder / "input.txt"
        data.write_text("hello")
        logs, variables = [], {}
        for limit, expected in ((10, 1), (2, 2)):
            port, target = self.plugins.run("sample.size_gate", {"Limit": limit, "Note": "seen"}, str(data),
                                            variables, logs.append)
            self.assertEqual((port, target), (expected, None))
        self.assertEqual((variables["sample.Size"], logs[0]), (5, "seen 5 bytes"))
        port, target = self.plugins.run("sample.copy_upper", {}, str(data), variables, logs.append)
        self.assertEqual((port, Path(target).read_text()), (1, "HELLO"))

    def test_blueprint_follows_the_plugin_outcome(self):
        import importlib
        import graph
        import interchange
        importlib.reload(interchange)
        self.addCleanup(importlib.reload, interchange)
        self.assertEqual(interchange.native_outputs("sample.size_gate", {"Limit": 1}), 2)
        data = self.folder / "input.txt"
        data.write_text("hello")
        plan = chain({"native": "sample.size_gate", "model": {"Limit": 1, "Note": "gate"}, "ports": {"1": None, "2": "1"}},
                     {"native": interchange.LOG_VARIABLES, "model": {"recursive": False}, "ports": {"1": None}})
        logs = []
        list(graph.iterate(plan, lambda: "input.txt", lambda: str(data), on_log=lambda key, message: logs.append(message)))
        self.assertEqual(logs[0], "Info: gate 5 bytes")
        self.assertIn("sample.Size: 5", logs[1].splitlines())

    def test_blueprint_with_plugin_elements_compiles(self):
        import importlib
        import blueprint
        import interchange
        importlib.reload(interchange)
        self.addCleanup(importlib.reload, interchange)
        first, second = "935069a2-186e-5b54-81a0-ee12efefce89", "f614790b-b2c2-5a75-b403-ea3287e84091"
        document = blueprint.decode({
            "format": "noctiflux.blueprint", "name": "Plugin steps", "kind": "process", "steps": [
                {"id": first, "element": "file.input", "at": [96, 96], "routes": {"Done": second}},
                {"id": second, "element": "sample.copy_upper", "at": [360, 96]}]})
        self.assertTrue(interchange.compile_native(document))

    def test_bad_manifests_are_refused(self):
        plugin = self.folder / "plugins" / "sample"
        for change, reason in (({"id": "Bad Id"}, "lowercase id"),
                               ({"elements": [{"id": "other.thing"}]}, "must start with"),
                               ({"elements": [{"id": "sample.missing"}]}, "no function"),
                               ({"elements": [{"id": "sample.size_gate", "outcomes": ["A", "A"]}]}, "distinct outcome")):
            with self.subTest(reason=reason):
                (plugin / "plugin.json").write_text(json.dumps({**MANIFEST, **change}))
                self.plugins.installed.cache_clear()
                with self.assertRaisesRegex(self.plugins.PluginError, reason):
                    self.plugins.installed()


if __name__ == "__main__":
    unittest.main()
