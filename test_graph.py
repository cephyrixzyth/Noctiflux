import json
import sqlite3
import unittest

import graph


def chain(*nodes):
    result = []
    for i, node in enumerate(nodes):
        result.append({"id": str(i), "next": str(i + 1) if i + 1 < len(nodes) else None, **node})
    return {"start": "0", "nodes": result}


class GraphTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.execute("CREATE TABLE flows(id INTEGER PRIMARY KEY,name TEXT,steps TEXT)")

    def save(self, key, steps):
        graph.validate(steps, ["Copy file", "Gzip compress"])
        self.db.execute("INSERT OR REPLACE INTO flows VALUES(?,?,?)", (key, str(key), json.dumps(steps)))

    def run_snapshot(self, encoded):
        return list(graph.iterate(json.loads(encoded), lambda: "input.txt", lambda: None))

    def test_native_runner_depth_and_failure_output(self):
        plan = chain({"fail":"example"})
        plan["blueprint"] = {"steps":[{"id":"0","element":"flow.startup"}]}
        results = []
        with self.assertRaisesRegex(ValueError, "example"):
            list(graph.iterate(plan, lambda:"input.txt", lambda:None,
                               on_result=lambda *result:results.append(result)))
        self.assertEqual(results[0][:3], ("0",-1,-1))

    def test_execution_history_visible_to_later_node(self):
        import interchange
        plan = chain({"set":"example", "value": "yes"}, {"native":interchange.LOG_VARIABLES,
                     "model":{"recursive": False}, "ports":{"1":None}})
        logs = []
        list(graph.iterate(plan, lambda:"sample.txt", lambda:None,
                           on_log=lambda key, message: logs.append(message)))
        self.assertIn("ExecutedFlowElements: [Noctiflux.Shared.Models.ExecutedNode]\n", logs[0])

    def test_csharp_size_history_across_working_files(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        import interchange
        with tempfile.TemporaryDirectory() as folder:
            files = [Path(folder)/str(i) for i in range(4)]
            for path, size in zip(files, [12, 1, 0, 8]):
                path.write_bytes(bytes(size))
            steps = chain({"op":"Copy file"}, {"op":"Copy file"}, {"op":"Copy file"},
                          {"native":interchange.CSHARP, "model":{"code":"return 1 + 0;", "outputs":1},
                           "ports":{"1":None}})
            for index, expected in enumerate([(12,12), (1,12), (0,12), (8,8)]):
                current = files[0]
                def step(model, variables, working_dir, log, **context):
                    self.assertEqual(context["sizes"], expected)
                    return 1
                with patch("native_csharp.execute", side_effect=step):
                    for count, _ in enumerate(graph.iterate(steps, lambda:current.name, lambda:current), 1):
                        current = files[min(index, count)]

    def test_virtual_working_file_failure_keeps_logical_path_and_last_valid_size(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from interchange import FAIL, SET_WORKING_FILE
        from runner import run_with_outcome

        reference = "Nextcloud:/Fixture/remote.dat"
        flow = chain({"native": SET_WORKING_FILE,
                      "model": {"file": reference, "dont_delete_previous": True}, "ports": {"1": "1"}},
                     {"fail": ""})
        flow["blueprint"] = {"steps": [
            {"id": "0", "element": SET_WORKING_FILE},
            {"id": "1", "element": FAIL},
        ]}
        for size, expected in [(0, 0), (1, 0), (2, 2), (832, 832)]:
            with self.subTest(size=size), TemporaryDirectory() as directory:
                original = Path(directory) / "input"
                original.write_bytes(b"x" * size)
                with self.assertRaises(graph.ExplicitFlowFailure) as raised:
                    run_with_outcome(flow, "original.dat", directory, "original.dat", lambda *args: None)
                self.assertEqual((raised.exception.selected, raised.exception.final_size), (reference, expected))
                self.assertFalse(raised.exception.retained_input)
                self.assertEqual(original.read_bytes(), b"x" * size)
                self.assertFalse(original.with_name("output").exists())
        for invalid in ("scheme:/bad\nname", "scheme:/bad\x00name", "X:/local", "scheme:" + "x" * 4096):
            with self.subTest(invalid=invalid[:32]):
                self.assertFalse(graph.valid_working_reference(invalid))

    def test_explicit_failure_records_retained_working_bytes_independently(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from interchange import FAIL
        from runner import run_with_outcome

        flow = chain({"fail": "Retained file failure"})
        flow["blueprint"] = {"steps": [{"id": "0", "element": FAIL}]}
        for size in (0, 1, 32):
            with self.subTest(size=size), TemporaryDirectory() as directory:
                input_path = Path(directory) / "input"
                input_path.write_bytes(b"a" * size)
                with self.assertRaises(graph.ExplicitFlowFailure) as raised:
                    run_with_outcome(flow, "file.txt", directory, "file.txt", lambda *args: None)
                self.assertTrue(raised.exception.retained_input)
                self.assertEqual(raised.exception.final_size, size)
                self.assertEqual(input_path.stat().st_size, size)

    def test_file_predicate_failure_preserves_source_size_and_reported_reason(self):
        from pathlib import Path
        from subprocess import CompletedProcess
        from tempfile import TemporaryDirectory
        from unittest.mock import patch

        from interchange import EXTENSION, PATTERN_MATCH
        from runner import run_with_outcome

        diagnostic = "Invalid pattern '[' at offset 1. Unterminated [] set."
        process = CompletedProcess([], 1, "", "System.Text.RegularExpressions.RegexParseException: " + diagnostic)
        for kind, model, reason in (
            (EXTENSION, {"extensions": None}, "No extensions specified"),
            (PATTERN_MATCH, {"pattern": "["}, ""),
        ):
            definition = chain({"native": kind, "model": model, "ports": {"1": None, "2": None}})
            definition["blueprint"] = {"steps": [{"id": "0", "element": kind}]}
            messages = []
            with (self.subTest(kind=kind), TemporaryDirectory() as directory,
                  patch("native_convert.image_helper", return_value=("dotnet", "fixture")),
                  patch("graph.subprocess.run", return_value=process)):
                path = Path(directory) / "input"
                path.write_bytes(b"fixture")
                with self.assertRaises(graph.ExplicitFlowFailure) as raised:
                    run_with_outcome(definition, "file.txt", directory, "file.txt", lambda *args: None,
                                     on_log=lambda part, message: messages.append(message))
                self.assertTrue(raised.exception.retained_input)
                self.assertEqual(raised.exception.final_size, 7)
                self.assertEqual(raised.exception.reported_reason, reason)
                self.assertEqual(path.read_bytes(), b"fixture")
            if kind == PATTERN_MATCH:
                self.assertIn("Pattern error: " + diagnostic, messages)

    def test_virtual_working_file_completion_reports_a_reference_without_creating_output(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from interchange import COMPLETE, SET_WORKING_FILE
        from runner import run_with_outcome

        reference = "Nextcloud:/Fixture/remote.dat"
        flow = chain({"native": SET_WORKING_FILE, "model": {"file": reference}, "ports": {"1": "1"}},
                     {"op": "Copy file"})
        flow["blueprint"] = {"steps": [
            {"id": "0", "element": SET_WORKING_FILE},
            {"id": "1", "element": COMPLETE},
        ]}
        for size, expected in ((0, 0), (1, 0), (2, 2), (832, 832)):
            with self.subTest(size=size), TemporaryDirectory() as directory:
                original = Path(directory) / "input"
                original.write_bytes(b"x" * size)
                outcome = run_with_outcome(flow, "original.dat", directory, "original.dat", lambda *args: None)
                self.assertEqual(outcome.logical_result, (reference, expected))
                self.assertFalse(outcome.has_output)
                self.assertFalse(original.with_name("output").exists())
                self.assertEqual(original.read_bytes(), b"x" * size)

    def test_complete_flow_reports_the_retained_watched_file_as_output(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from interchange import COMPLETE, INPUT
        from runner import run_with_outcome

        flow = chain({"op": "Copy file"}, {"op": "Copy file"})
        flow["blueprint"] = {"steps": [
            {"id": "0", "element": INPUT},
            {"id": "1", "element": COMPLETE},
        ]}
        with TemporaryDirectory() as directory:
            root = Path(directory)
            watched = root / "watched" / "sample.dat"
            watched.parent.mkdir()
            watched.write_bytes(b"watched contents")
            (root / "input").write_bytes(watched.read_bytes())
            outcome = run_with_outcome(flow, watched.name, root, str(watched), lambda *args: None)
            self.assertEqual(outcome.published_path, str(watched))
            self.assertEqual((root / "output").read_bytes(), b"watched contents")
            uploaded = run_with_outcome(flow, watched.name, root, watched.name, lambda *args: None)
            self.assertIsNone(uploaded.published_path)

    def test_reference_filename_variables(self):
        import interchange
        plan = chain({"native":interchange.LOG_VARIABLES, "model":{"recursive":False},
                     "ports":{"1":None}})
        for name, stem, full, ext in [
                ("plain","","/fixture/plain",""), (".hidden","","/fixture/",".hidden"),
                ("end.","end","/fixture/end","."), ("archive.tar.gz","archive.tar","/fixture/archive.tar",".gz"),
                (".hidden.txt",".hidden","/fixture/.hidden",".txt"), ("..hidden",".","/fixture/.",".hidden"),
                ("x.y/plain","","/fixture/x.y/plain","")]:
            with self.subTest(name=name):
                logs = []
                list(graph.iterate(plan, lambda:name, lambda:None, source_name="/fixture/"+name,
                                   on_log=lambda key, msg:logs.append(msg)))
                for key, value in (("file.stem",stem), ("file.original.file_stem",stem),
                                   ("file.original.path_stem",full), ("ext",ext)):
                    self.assertIn(f"{key}: {value}", logs[0].splitlines())

    def test_library_record_and_derived_filename_paths(self):
        import interchange
        plan = chain({"native":interchange.LOG_VARIABLES, "model":{"recursive":False}, "ports":{"1":None}})
        for root, source, stored, derived in [
                ("/media", "/media/album/input.txt", None, "album/input.txt"),
                ("/media", "/media/album/input.txt", "imported.txt", "album/input.txt"),
                ("/Media", "/media/input.txt", "imported.txt", None),
                ("/media/", "/media/input.txt", None, "nput.txt"),
                ("/media", "/media", None, None),
                ("/media", "/media/input.txt", "", "input.txt")]:
            with self.subTest(root=root, source=source, stored=stored):
                logs = []
                list(graph.iterate(plan, lambda:"input.txt", lambda:None, source_name=source,
                                   source_relative=stored, library_context={"library.path":root},
                                   on_log=lambda key, msg:logs.append(msg)))
                lines = logs[0].splitlines()
                self.assertIn("libraryFile.RelativePath: " + (stored if stored is not None else "null"), lines)
                filenames = [line for line in lines if line.startswith("file.original.relative_name: ")]
                self.assertEqual(filenames, [] if derived is None else ["file.original.relative_name: " + derived])

    def test_execution_duration_excludes_stage_reporting(self):
        from unittest.mock import patch
        now = [100]
        results = []
        def stage(*args):
            now[0] += 500
        with patch.object(graph.time, "monotonic_ns", side_effect=lambda:now[0]):
            actions = graph.iterate(chain({"op":"Copy file"}), lambda:"x", lambda:None,
                                    on_node=stage, on_result=lambda *row:results.append(row))
            self.assertEqual(next(actions), "Copy file")
            now[0] += 35
            self.assertEqual(list(actions), [])
        self.assertEqual(results[0][3], 35)

    def test_nested_execution_results(self):
        self.save(1, chain({"subflow": 2}))
        self.save(2, {"start":"choice","nodes":[{"id":"choice","condition":"Variable equals",
                    "variable":"missing","value":"yes","yes":None,"no":None}]})
        _, encoded = graph.snapshot(self.db, 1)
        visits = []
        list(graph.iterate(json.loads(encoded), lambda:"input.txt", lambda:None,
                           on_result=lambda *result: visits.append(result)))
        self.assertEqual([v[:3] for v in visits], [("choice",2,1), ("0",1,0)])
        self.assertTrue(all(v[3] >= 0 for v in visits))

    def test_nested_variables_and_edit_isolation(self):
        self.save(1, chain({"set": "kind", "value": "first"}, {"subflow": 2}))
        branch = {"start": "c", "nodes": [
            {"id": "c", "condition": "Variable equals", "variable": "kind", "value": "first", "yes": "s", "no": None},
            {"id": "s", "subflow": 3, "next": None},
        ]}
        self.save(2, branch)
        self.save(3, ["Copy file"])
        _, before = graph.snapshot(self.db, 1)
        self.save(3, ["Gzip compress"])
        self.assertEqual(self.run_snapshot(before), ["Copy file"])
        self.assertEqual(self.run_snapshot(graph.snapshot(self.db, 1)[1]), ["Gzip compress"])
        self.assertEqual(self.run_snapshot(graph.snapshot(self.db, 2)[1]), [])

    def test_changed_working_name_preserves_original_variables(self):
        flow={"start":"one","nodes":[{"id":"one","op":"Gzip compress","next":"current"},
              {"id":"current","condition":"Variable equals","variable":"file.extension","value":".gz","yes":"original","no":None},
              {"id":"original","condition":"Variable equals","variable":"file.original.name","value":"notes.txt","yes":"done","no":None},
              {"id":"done","op":"Copy file","next":None}]}
        name="notes.txt"
        steps=graph.iterate(flow,lambda:name,lambda:None,source_name="/library/notes.txt")
        self.assertEqual(next(steps),"Gzip compress")
        name="notes.txt.gz"
        self.assertEqual(list(steps),["Copy file"])

    def test_recursion_and_missing_flow(self):
        self.save(1, chain({"subflow": 2}))
        with self.assertRaisesRegex(ValueError, "Unknown saved flow"):
            graph.snapshot(self.db, 1)
        self.save(2, chain({"subflow": 1}))
        with self.assertRaisesRegex(ValueError, "recursively"):
            graph.snapshot(self.db, 1)
        self.save(2, chain({"subflow": 2}))
        with self.assertRaisesRegex(ValueError, "recursively"):
            graph.snapshot(self.db, 2)

    def test_disabled_native_subflow_can_run_as_a_dependency(self):
        import interchange
        from uuid import uuid4

        child_uid = str(uuid4())
        def part(key, kind, metadata, *, output=None, model=None):
            inputs, outputs, category = metadata
            return {"id": key, "element": kind, "inputs": inputs, "outputs": outputs,
                    "type": category, "settings": model or {}, "links": [
                        {"input": 1, "output": 1, "target": output}] if output else []}

        child = {"kind": "module", "id": child_uid, "name": "Disabled child", "enabled": False, "steps": [
            part("start", interchange.SUBFLOW_INPUT, (0,1,"source"), output="end"),
            part("end", interchange.SUBFLOW_OUTPUT, (1,0,"output"), model={"output": 1}),
        ]}
        parent = {"kind": "process", "name": "Caller", "steps": [
            part("start", interchange.INPUT, (0,1,"source"), output="call"),
            part("call", "SubFlow:"+child_uid, (1,1,"module"), output="done"),
            part("done", interchange.COMPLETE, (1,0,"logic")),
        ]}
        self.save(1, interchange.from_native(child)["steps"])
        self.save(2, interchange.from_native(parent)["steps"])
        with self.assertRaisesRegex(ValueError, "Flow is disabled"):
            graph.snapshot(self.db, 1)
        encoded = graph.snapshot(self.db, 2)[1]
        self.assertEqual(self.run_snapshot(encoded), ["Copy file", "Copy file"])
        observed = []

        def observe(part, caption, *, signed_title=None):
            observed.append((part, caption, signed_title))

        list(graph.iterate(json.loads(encoded), lambda: "input.txt", lambda: None,
                           on_node=observe, report_native_title=True))
        self.assertIn(("start", interchange.SUBFLOW_INPUT, "Disabled child"), observed)

    def test_saved_goto_follows_a_subflow_return_connection(self):
        import interchange
        from uuid import uuid4

        def part(key, kind, inputs, outputs, category, model=None, *, port=1, next_part=None):
            return {"id": key, "element": kind, "inputs": inputs, "outputs": outputs,
                    "type": category, "settings": model or {}, "links": [
                        {"input": 1, "output": port, "target": next_part}] if next_part else []}

        child_uid = str(uuid4())
        child = {"id": child_uid, "name": "Returning child", "kind": "module", "steps": [
            part("child", interchange.SUBFLOW_INPUT, 0, 1, "source", next_part="out"),
            part("out", interchange.SUBFLOW_OUTPUT, 1, 0, "output", {"output": 2}),
        ]}
        caller = {"id": str(uuid4()), "name": "Caller", "kind": "process", "steps": [
            part("start", interchange.INPUT, 0, 1, "source", next_part="goto"),
            part("goto", interchange.GOTO_FLOW, 1, 0, "logic", {"blueprint":{"id":child_uid}},
                 port=2, next_part="after"),
            part("after", interchange.LOG, 1, 1, "logic", {"message":"returned","log_type":2}),
        ]}
        self.save(1, interchange.from_native(child)["steps"])
        self.save(2, interchange.from_native(caller)["steps"])
        results = []
        snapshot = json.loads(graph.snapshot(self.db, 2)[1])
        list(graph.iterate(snapshot, lambda: "sample.txt", lambda: None,
                           on_result=lambda *entry: results.append(entry[:3])))
        self.assertEqual(results[-2:], [("goto",2,0), ("after",1,0)])

    def test_missing_goto_fails_at_execution_before_recording_a_node_result(self):
        import interchange
        from uuid import uuid4

        flow = {"id": str(uuid4()), "name": "Unresolved Goto", "kind": "process", "steps": [
            {"id":"input", "element":interchange.INPUT, "inputs":0, "outputs":1, "type":"source",
             "settings":{}, "links":[{"input":1, "output":1, "target":"transfer"}]},
            {"id":"transfer", "element":interchange.GOTO_FLOW, "inputs":1, "outputs":0, "type":"logic",
             "settings":{"blueprint":{"id":str(uuid4())}, "update_blueprint_used":True},
             "error_link":{"input":1, "output":-1, "target":"recovery"}},
            {"id":"recovery", "element":interchange.LOG, "inputs":1, "outputs":1, "type":"logic",
             "settings":{"message":"recovered", "log_type":2}},
        ]}
        self.save(1, interchange.from_native(flow)["steps"])
        steps = json.loads(graph.snapshot(self.db, 1)[1])
        results = []
        with self.assertRaises(graph.MissingGotoTarget) as failure:
            list(graph.iterate(steps, lambda:"sample.txt", lambda:None,
                               on_result=lambda *entry: results.append(entry[0])))
        self.assertEqual(str(failure.exception), interchange.MISSING_GOTO_REASON)
        self.assertEqual(failure.exception.part, "transfer")
        self.assertEqual(results, ["input"])

    def test_sequential_calls_can_share_a_subflow(self):
        self.save(1, chain({"subflow": 2}, {"subflow": 2}))
        self.save(2, ["Copy file"])
        self.assertEqual(self.run_snapshot(graph.snapshot(self.db, 1)[1]), ["Copy file", "Copy file"])

    def test_deep_saved_graph_uses_flow_frames(self):
        depth = 1024
        self.save(depth, ["Copy file"])
        for key in range(depth - 1, 0, -1):
            self.save(key, chain({"subflow": key + 1}))
        _, encoded = graph.snapshot(self.db, 1)
        self.assertEqual(len(json.loads(encoded)["definitions"]), depth)
        self.assertEqual(self.run_snapshot(encoded), ["Copy file"])

    def test_native_global_and_per_flow_element_limits(self):
        from interchange import INPUT, LOG

        global_limit = "Exceeded maximum number of flow elements to process"
        local_limit = "Too many flow elements in flow, processing aborted."
        for maximum, authored, diagnostic in (
            (None, 250, None), (None, 251, global_limit),
            ("15", 29, None), ("15", 30, local_limit),
            ("600", 299, None), ("600", 300, local_limit),
        ):
            with self.subTest(maximum=maximum, authored=authored):
                plan = chain({"op": "Copy file"}, *(
                    {"native": LOG, "model": {"log_type": 2, "message": str(step)},
                     "ports": {"1": str(step + 1) if step + 1 < authored else None}}
                    for step in range(1, authored)))
                plan["blueprint"] = {"kind": "process", "steps": [
                    {"id": str(step), "element": LOG if step else INPUT}
                    for step in range(authored)]}
                seen = []
                workflow = graph.iterate(
                    plan, lambda: "input.txt", lambda: None,
                    library_context={"globalVariables": {"MaxFlowElements": maximum}},
                    on_result=lambda key, *_: seen.append(key))
                if diagnostic:
                    with self.assertRaises(graph.NativeFlowFailure) as error:
                        list(workflow)
                    self.assertEqual(str(error.exception), diagnostic)
                    self.assertTrue(error.exception.retained_input)
                    self.assertEqual(len(seen), authored - 1)
                else:
                    self.assertEqual(list(workflow), ["Copy file"])
                    self.assertEqual(len(seen), authored)

    def test_linked_elements_fail_during_resolution_before_the_error_branch(self):
        import interchange
        from uuid import uuid4

        for index, (kind, label) in enumerate((
            (interchange.GOTO_FLOW, "Jump to Blueprint"),
            (interchange.LIST_ITERATOR, "List Iterator"),
            (interchange.FOLDER_ITERATOR, "Folder Iterator"),
        )):
            for configured in (False, True):
                with self.subTest(kind=kind, configured=configured):
                    reference = {"id": str(uuid4())} if configured else None
                    _, inputs, outputs, native_type, _ = interchange.TYPES[kind]
                    definition = {"id": str(uuid4()), "name": "Unresolved child", "kind": "process", "steps": [
                        {"id": "input", "element": interchange.INPUT, "inputs": 0, "outputs": 1,
                         "type": "source", "settings": {}, "links": [{"input": 1, "output": 1, "target": "caller"}]},
                        {"id": "caller", "element": kind, "inputs": inputs, "outputs": outputs,
                         "type": native_type, "settings": {interchange.target_setting(kind): reference},
                         "error_link": {"input": 1, "output": -1, "target": "recovery"}},
                        {"id": "recovery", "element": interchange.LOG, "inputs": 1, "outputs": 1,
                         "type": "logic", "settings": {"log_type": 2, "message": "unexpected recovery"}},
                    ]}
                    job_id = 2 * index + int(configured) + 1
                    compiled = interchange.from_native(definition)["steps"]
                    self.assertFalse(graph.is_native_draft(compiled))
                    self.save(job_id, compiled)
                    snapshot = json.loads(graph.snapshot(self.db, job_id)[1])
                    visited = []
                    with self.assertRaises(graph.NativeFlowFailure) as error:
                        list(graph.iterate(snapshot, lambda: "fixture.mkv", lambda: None,
                                           on_result=lambda *args: visited.append(args[0])))
                    reason = (f"Failed to locate Flow defined in the {label} flow element."
                              if configured else f"Failed to get flow from {label} model.")
                    self.assertEqual(str(error.exception), reason)
                    self.assertEqual(visited, ["input"])
