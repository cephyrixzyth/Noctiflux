import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import graph
import interchange
import runner


class OriginalFileTests(unittest.TestCase):
    def test_worker_original_file_reports_the_server_path_after_a_verified_download(self):
        with tempfile.TemporaryDirectory() as folder:
            workspace = Path(folder)
            download = workspace / "download" / "sample.txt"
            download.parent.mkdir()
            download.write_bytes(b"queued original")
            source = str(workspace / "server-only" / download.name)
            flow = {"start": "derive", "nodes": [
                {"id": "derive", "op": "Gzip compress", "next": "restore"},
                {"id": "restore", "native": graph.ORIGINAL_FILE, "model": {}, "ports": {"1": None}},
            ]}
            outcome = runner.run_with_outcome(
                flow, download.name, workspace, source, lambda *_: None, transferred_input=True,
                downloaded_input=download, temporary_workspace=True)
            self.assertEqual(outcome.published_path, source)
            self.assertIsNone(outcome.logical_result)
            self.assertEqual((workspace / "output").read_bytes(), download.read_bytes())

    def test_retry_uses_fresh_step_paths_and_cleans_each_attempt(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            original = root / "input"
            original.write_bytes(b"Queued source")
            legacy = root / "step-0"
            legacy.write_bytes(b"Earlier release scratch")
            steps = []

            def apply(operation, source, destination, name):
                steps.append(destination)
                with destination.open("xb") as output:
                    output.write(source.read_bytes())
                if len(steps) == 1:
                    raise OSError("fixture interrupted the first attempt")
                return name

            with patch.object(runner, "apply", apply):
                with self.assertRaisesRegex(ValueError, "fixture interrupted"):
                    runner.run(["Copy file"], "sample.txt", root, str(original), lambda *_: None)
                self.assertEqual(list(root.glob("step-*")), [legacy])
                name = runner.run(["Copy file"], "sample.txt", root, str(original), lambda *_: None)
            self.assertEqual(name, "sample.txt")
            self.assertNotEqual(*steps)
            self.assertEqual(list(root.glob("step-*")), [legacy])
            self.assertEqual((root / "output").read_bytes(), original.read_bytes())

    def test_restore_and_follow_filename_branch(self):
        flow = {"start":"zip","nodes":[
            {"id":"zip","op":"Gzip compress","next":"restore"},
            {"id":"restore","native":graph.ORIGINAL_FILE,"model":{},"ports":{"1":"name"}},
            {"id":"name","condition":"Extension is","value":"txt","yes":None,"no":"fail"},
            {"id":"fail","fail":"Lost original extension","next":None}]}
        graph.validate(flow,["Gzip compress"])
        self.assertEqual(interchange.native_outputs(graph.ORIGINAL_FILE,{}),1)
        con = sqlite3.connect(":memory:")
        self.addCleanup(con.close)
        con.execute("CREATE TABLE flows(id,name,steps)")
        con.execute("INSERT INTO flows VALUES(1,'Restore input',?)",(json.dumps(flow),))
        _, serialized = graph.snapshot(con,1)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root/"input").write_bytes(b"original file")
            name = runner.run(json.loads(serialized),"sample.txt",root,"/library/sample.txt",lambda *_:None)
            self.assertEqual(name,"sample.txt")
            self.assertEqual((root/"input").read_bytes(),(root/"output").read_bytes())
            self.assertFalse(list(root.glob("step-*")))
