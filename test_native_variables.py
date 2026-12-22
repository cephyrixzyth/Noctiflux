import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

import graph
import interchange
import native_variables as nv
import runner


class VariableFlowTests(unittest.TestCase):
    def test_remote_manual_origin_variables_follow_worker_visibility(self):
        from libraries import MANUAL_LIBRARY_UID
        from native_files import agent_mappings
        from remote import needs_remote_input

        template = "{file.original.path}|{file.original_name}|{file.original.relative_name}|{file.original.size}"
        steps = {"start": "before", "nodes": [
            {"id": "before", "native": interchange.LOG, "model": {"message": template, "log_type": 2},
             "ports": {"1": "assign"}},
            {"id": "assign", "native": nv.SET, "model": {"variable": "file.original.path", "value": "assigned"},
             "ports": {"1": "after"}},
            {"id": "after", "native": interchange.LOG, "model": {"message": "{file.original.path}", "log_type": 2},
             "ports": {"1": None}},
        ]}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            mapped = root / "mapped"
            mapped.mkdir()
            (mapped / "origin.txt").write_bytes(b"hello")
            logical = str(root / "server" / "origin.txt")

            for label, mappings, expected in (("download", {}, ""),
                                              ("mapped", {str(root / "server"): str(mapped)}, str(mapped / "origin.txt"))):
                with self.subTest(label=label), agent_mappings(mappings):
                    workspace = root / f"worker-{label}"
                    workspace.mkdir()
                    (workspace / "input").write_bytes(b"hello")
                    logs = []
                    runner.run_with_outcome(steps, "origin.txt", workspace, logical, lambda *_: None,
                                            library_uid=MANUAL_LIBRARY_UID, transferred_input=True,
                                            remote_input=needs_remote_input(logical), source_relative="origin.txt",
                                            on_log=lambda part, line: logs.append((part, line)))
                    self.assertIn(("before", f"Info: {expected}|{logical}| |5"), logs)
                    self.assertIn(("after", "Info: assigned"), logs)

    def test_log_variables_shipped_formatter(self):
        state = {"raw": bytes([0, 127, 255]), "data": {"number": 1.0, "nil": None, "last": {}},
                 "history": nv.ExecutedFlowElements([nv.ExecutedNode()]), "text": "end  "}
        prefix = "Variables: \nraw: [0, 127, 255]\n"
        node = "history: [Noctiflux.Shared.Models.ExecutedNode]\n"
        self.assertEqual(nv.log_variables(state, True), prefix + "data.number: 1\nnull\n" + node + "text: end\n")
        self.assertEqual(nv.log_variables(state, False), prefix + "data: [[number, 1], [nil, ], "
                         "[last, System.Collections.Generic.Dictionary`2[System.String,System.Object]]]\n"
                         + node + "text: end  \n")

    def test_if_string_reference_cases(self):
        model = {"variable":"flag", "outputs":6, "options":[None,"abc","ABC"," x ","True","17"]}
        self.assertEqual(interchange.native_outputs(nv.IF_STRING,model),6)
        for value, port in [("",1), ("abc",2), ("ABC",3), (" x ",4), (True,5), (17,6), (None,2)]:
            self.assertEqual(nv.evaluate(nv.IF_STRING, model, {"flag":value}), port)
        for value in (" ", "Abc", "x"):
            with self.assertRaisesRegex(ValueError, "Failed to locate value in options"):
                nv.evaluate(nv.IF_STRING, model, {"flag":value})
        with self.assertRaisesRegex(ValueError, "No Options configured"):
            nv.evaluate(nv.IF_STRING, {"variable":"flag"}, {"flag":"abc"})

    def test_assigned_singles_match_reference_string_options(self):
        options = ["0.1","1","1E-05","0.0001","100000000","1E+09","1.2345679"]
        values = ["0.1","1.0","0.00001","0.0001","100000000.0","1000000000.0","1.23456789"]
        for port, raw in enumerate(values, 1):
            variables = {}
            nv.evaluate(nv.SET, {"variable":"x","value":raw}, variables)
            self.assertEqual(nv.evaluate(nv.IF_STRING, {"variable":"x","options":options}, variables), port)
        self.assertEqual(str(nv.Single(-0.0)), "-0")
        self.assertEqual(str(nv.Single(float.fromhex("0x1.fffffep127"))), "3.4028235E+38")

    def test_if_string_logs_all_options_before_returning_match(self):
        messages = []
        port = nv.evaluate(nv.IF_STRING, {"variable":"x","options":["a",None]},
                           {"x":"a"}, messages.append)
        self.assertEqual(port, 1)
        self.assertEqual(messages, ["Info: Value is: a", "Info: Option[0] = a",
                                    "Info: Option[1] = null", "Info: Index of option: 0"])

    def test_if_boolean_routes_native_values(self):
        model = {"variable":"flag"}
        self.assertEqual(interchange.native_outputs(nv.IF_BOOLEAN, model), 2)
        for value, port in [(True,1), (False,2), ("TrUe",1), ("1",1), (" true ",2),
                            (1,2), (None,2), ("yes",2)]:
            with self.subTest(value=value):
                self.assertEqual(nv.evaluate(nv.IF_BOOLEAN, model, {"flag":value}), port)
        self.assertEqual(nv.evaluate(nv.IF_BOOLEAN, {}, {}), 2)

    def test_saved_native_flow_routes_on_assignment(self):
        kinds = [interchange.INPUT, nv.EXISTS, nv.SET, nv.MATCH, interchange.COMPLETE, interchange.FAIL]
        models = [{}, {"variable":"test.ready"}, {"variable":"test.ready","value":"false"},
                  {"variable_name":"test.ready","input":"=false"}, {}, {"reason":"Unexpected branch"}]
        ids = [str(uuid4()) for _ in kinds]
        links = [[(1,1)],[(1,5),(2,2)],[(1,3)],[(1,4),(2,5)],[],[]]
        self.assert_saved_flow(kinds,models,links,ids)

    def test_log_contains_matches_the_full_log(self):
        lines = ["first line", "second line"]
        for expression, port in [("!second", 2), ("!missing", 1), ("first line\nsecond line", 1),
                                 ("=first line", 2), ("   ", 2)]:
            with self.subTest(expression=expression):
                self.assertEqual(graph.log_contains({"text": expression}, {}, lines)[0], port)

    def test_saved_if_string_feeds_log_contains(self):
        kinds = [interchange.INPUT, nv.SET, nv.IF_STRING, interchange.LOG_CONTAINS,
                 interchange.COMPLETE, interchange.FAIL]
        models = [{}, {"variable":"sample","value":"0.1"},
                  {"variable":"sample","options":["other","0.1"],"outputs":2},
                  {"text":"Index of option: 1"}, {}, {"reason":"Unexpected condition or log branch"}]
        links = [[(1,1)], [(1,2)], [(1,5),(2,3)], [(1,4),(2,5)], [], []]
        self.assert_saved_flow(kinds,models,links,[str(uuid4()) for _ in kinds])

    def assert_saved_flow(self,kinds,models,links,ids):
        parts = []
        for i,kind in enumerate(kinds):
            label,inputs,outputs,typ,icon = interchange.TYPES[kind]
            if outputs is None:
                outputs = models[i]["outputs"]
            parts.append(dict(id=ids[i],name=label,element=kind,settings=models[i],inputs=inputs,
                              outputs=outputs,type=typ,links=[
                                  dict(output=port,input=1,target=ids[target]) for port,target in links[i]]))
        doc=dict(kind="process",id=str(uuid4()),name="Variable branching",steps=parts)
        saved=interchange.from_native(doc)["steps"]
        self.assertFalse(graph.is_native_draft(saved),saved.get("diagnostics"))
        graph.validate(saved,["Copy file"])
        con=sqlite3.connect(":memory:")
        self.addCleanup(con.close)
        con.execute("CREATE TABLE flows(id,name,steps)")
        con.execute("INSERT INTO flows VALUES(1,?,?)",(doc["name"],json.dumps(saved)))
        _,encoded=graph.snapshot(con,1)
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder)/"input").write_bytes(b"fixture")
            visited=[]
            logs=[]
            runner.run_with_outcome(json.loads(encoded),"fixture.txt",folder,"fixture.txt",
                                    lambda key,label:visited.append(key),
                                    on_log=lambda key,line:logs.append((key,line)))
            if nv.IF_STRING in kinds:
                self.assertIn((ids[2],"Info: Index of option: 1"),logs)
            self.assertEqual(visited,ids[:5])
            self.assertEqual((Path(folder)/"output").read_bytes(),b"fixture")

    def test_literal_types_and_nested_lookup(self):
        variables={"record":{"title":"Hello"}}
        for raw,expected in [("TRUE",True),("0005",5),("12.5",12.5),("{record.title}","Hello"),("2147483648","2147483648")]:
            nv.evaluate(nv.SET,{"variable":"sample.value","value":raw},variables)
            self.assertEqual(variables["sample.value"],expected)
        self.assertEqual(nv.evaluate(nv.EXISTS,{"variable":"record.title"},variables),1)

    def test_strip_missing_reference_cases(self):
        variables = {"x":"mixed Case","a.b":{"c":7},"empty":"","flag":False}
        cases = [
            ("a[{missing}]b", "a b"), ("a/{missing}/b","a/ /b"),
            ("abc{missing}{bad}def","abc def"), ("  hello  ", "hello"), ("  {missing}  ", ""), ("x ({missing})", "x"),
            ("{x!}", "MIXED CASE"), ("{X}", ""), ("{flag}", "False"),
            ("{a.b.c}", "7"), ("{empty}", ""), ("pre ({empty}) post", "pre post"),
            ("[{empty}] tail", "tail"), ("{x}/{missing}", "mixed Case/"),
        ]
        for source, expected in cases:
            with self.subTest(source=source):
                self.assertEqual(nv.expand(source, variables), expected)

    def test_second_pass_with_nested_and_case_variant_tokens(self):
        values = {"outer":"{inner}", "inner":"MiXeD", "missingRef":"{absent}", "dollar":"$$"}
        for text, kept, stripped in [("{outer}", "MiXeD", "MiXeD"), ("{missingRef}", "{absent}", ""),
                ("{inner!} {INNER!}", "MIXED MIXED", "MIXED MIXED"), ("{INNER!}", "{INNER!}", "{INNER!}"),
                ("{dollar!}", "$", "$")]:
            self.assertEqual(nv.expand(text, values, strip_missing=False), kept)
            self.assertEqual(nv.expand(text, values), stripped)

    def test_numeric_replacement_groups(self):
        for value, expected in [("$01", "$01"), ("$00", "{v!}"), ("$000", "{v!}"), ("${00}", "{v!}"),
                                ("$10", "$10"), ("$0x", "{v!}X"), ("$+", "{v!}"), ("$$0", "$0")]:
            self.assertEqual(nv.expand("A{v!}B", {"v":value}), "A"+expected+"B")
        with self.assertRaises(ValueError):
            nv.expand("{v!}", {"v":"$2147483648"})

    def test_named_formatters_and_pipelines(self):
        variables = {"x":"The Mixed Case & A/B  test.txt", "n":1536}
        expected = {
            "upper":"THE MIXED CASE & A/B  TEST.TXT", "lower":"the mixed case & a/b  test.txt",
            "the":"Mixed Case & A/B  test.txt, The", "dots":"The.Mixed.Case.&.A/B..test.txt",
            "nospaces":"TheMixedCase&A/Btest.txt", "count":"30",
            "urlencode":"The+Mixed+Case+%26+A%2fB++test.txt",
            "htmlencode":"The Mixed Case &amp; A/B  test.txt",
            "unknown":variables["x"], "lower,dots":variables["x"],
            "upper|dots":"THE.MIXED.CASE.&.A/B..TEST.TXT",
        }
        for fmt,result in expected.items():
            with self.subTest(fmt=fmt):
                self.assertEqual(nv.expand("{x|"+fmt+"}",variables), result)
        self.assertEqual(nv.expand("{n|count}",variables),"4")

    def test_reference_size_and_bitrate(self):
        for value,size,rate in [("1536","1.54 KB","1.5 kbps"),("1024","1.02 KB","1 kbps"),
                                ("-1000","-1000 B","-1000 bps"),("1000000","1 MB","1 Mbps"),
                                ("12.34","12.34","12.34")]:
            for fmt,expected in (("size",size),("FILESIZE",size),("bitrate",rate)):
                self.assertEqual(nv.expand("{x|"+fmt+"}",{"x":value}),expected)
        self.assertEqual(nv.expand("{x|htmlencode}",{"x":"é😄"}),"&#233;&#128516;")

    def test_reference_filename_and_channel_layout_aliases(self):
        for alias in ("safe","filename","file"):
            for original,expected in [('A: B','A - B'),('A:B','AB'),('a / b..','a  b'),('a\tb','ab')]:
                self.assertEqual(nv.expand("{x|"+alias+"}",{"x":original}),expected)
        for alias in ("channels","channellayout","channel_layout"):
            for original,expected in [("4","Quad"),("6","5.1"),("10","9.1"),("3.5","3.5"),("StErEo","Stereo")]:
                self.assertEqual(nv.expand("{x|"+alias+"}",{"x":original}),expected)

    def test_numeric_tick_formatting(self):
        pattern = "{x|yyyy-MM-dd HH:mm:ss.fffffff}"
        self.assertEqual(nv.expand(pattern, {"x":638425694451234567}), "2024-02-03 15:04:05.1234567")
        self.assertEqual(nv.expand(pattern, {"x":1.9}), "0001-01-01 00:00:00.0000001")
        self.assertEqual(nv.expand(pattern, {"x":"638425694451234567"}), "638425694451234567")
        self.assertEqual(nv.expand("{x|upper|yyyy}", {"x":638425694451234567}), "638425694451234567")
        with self.assertRaises(ValueError):
            nv.expand(pattern, {"x":-2.5})

    def test_fractional_filename_patterns(self):
        variables = {"x":"2025-12-31T23:59:59.1200000"}
        for pattern, expected in [("HH.mm.ss.fff", "23.59.59.120"),
                                  ("yyyyMMdd_HHmmss.fffffff", "20251231_235959.1200000"),
                                  ("HH:mm:ss.FFFFFFF", variables["x"])]:
            self.assertEqual(nv.expand("{x|" + pattern + "}", variables), expected)
        with self.assertRaises(ValueError):
            nv.expand("{x|HH:mm:ss.ffffffff}", variables)

    def test_reference_title_and_date_patterns(self):
        for alias in ("title","name"):
            for raw,expected in [("the acdc","AC/DC"),("foo'brien","O'Brien"),("star wars iv","Star Wars IV"),
                                 ("mccloud-and-macdonald","McCloud-And-MacDonald"),("u.s.a.","U.S.A.")]:
                self.assertEqual(nv.expand("{x|"+alias+"}",{"x":raw}),expected)
        for fmt,expected in [("date","4/7/2025"),("HH:mm:ss","17:06:38"),("MMM dd yyyy","Apr 07 2025"),
                             ("yyyy-MM-dd","2025-04-07"),("fff","123"),("dddd","Monday")]:
            self.assertEqual(nv.expand("{x|"+fmt+"}",{"x":"2025-04-07T17:06:38.123"}),expected)
            self.assertEqual(nv.expand("{x|"+fmt+"}",{"x":"bad input"}),"bad input")

    def test_fraction_precision_and_job_clock(self):
        from unittest.mock import patch
        for raw, pattern, expected in [
            ("2025-12-31T23:59:59.1234567","fffffff","1234567"),
            ("2025-12-31T23:59:59.00000005","fffffff","0000001"),
            ("2025-12-31T23:59:59.99999999","yyyy-MM-dd HH:mm:ss","2026-01-01 00:00:00"),
        ]:
            self.assertEqual(nv.expand("{x|"+pattern+"}", {"x":raw}), expected)
        self.assertEqual(nv.expand("{time.processing}", {}), "")
        with patch("native_variables.time.monotonic_ns",return_value=86_400_000_000_100):
            self.assertEqual(nv.expand("{time.processing_seconds}",{nv.STARTED_AT:0}),"1.00:00:00.0000001")
