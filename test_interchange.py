import json
from contextlib import closing
import sqlite3
import unittest

import graph
import interchange as ff


class InterchangeTests(unittest.TestCase):
    def setUp(self):
        self.doc = {"name": "Validate filename", "kind": "process", "properties": {"fields": [], "variables": {}}, "steps": []}
        for key, kind, model, links in [
            ("input", ff.INPUT, {}, [(1, "match")]),
            ("match", ff.MATCH, {"value": "*.txt"}, [(1, "ok"), (2, "fail")]),
            ("ok", ff.COMPLETE, {}, []),
            ("fail", ff.FAIL, {"reason": "Unexpected file"}, []),
        ]:
            label, inputs, outputs, typ, icon = ff.TYPES[kind]
            self.doc["steps"].append(dict(id=key, name=label, element=kind, type=typ, inputs=inputs,
                                          outputs=outputs, settings=model, icon=icon,
                                          links=[dict(input=1, output=n, target=dst) for n, dst in links]))

    def test_literal_script_ports_and_draft_preservation(self):
        for kind, code in ((ff.CSHARP, "return 2;"), (ff.POWERSHELL, "exit 2"), (ff.BATCH, "@exit /b 2")):
            with self.subTest(kind=kind):
                part = self.doc["steps"][1]
                part.update(element=kind, type="process", settings={"code":code, "outputs":2})
                part["links"][0]["target"] = "fail"
                part["links"][1]["target"] = "ok"
                flow = ff.from_native(self.doc)
                self.assertFalse(graph.is_native_draft(flow["steps"]))
                self.assertEqual(ff.to_native(flow["name"], flow["steps"]), self.doc)
                visited = []
                list(graph.iterate(flow["steps"], lambda:"a.txt", lambda:None,
                                   on_result=lambda *row: visited.append(row[:2])))
                self.assertIn(("match", 2), visited)
                self.assertIn(("ok", 0), visited)
                part["settings"]["code"] += "\nadditional_statement"
                draft = ff.from_native(self.doc)
                self.assertTrue(graph.is_native_draft(draft["steps"]))
                self.assertEqual(ff.to_native(draft["name"], draft["steps"]), self.doc)

    def test_extraction_nodes_accept_palette_and_legacy_types(self):
        import elements
        import native_extract_audio
        import native_extract_subtitles

        declarations = elements.table()
        entry, extract = self.doc["steps"][:2]
        entry.update(element="video.input", settings={})
        for kind in (native_extract_audio.KIND, native_extract_subtitles.KIND):
            declaration = declarations[kind]
            self.assertEqual(ff.TYPES[kind][3], declaration["type"])
            for node_type in (declaration["type"], "logic"):
                with self.subTest(kind=kind, node_type=node_type):
                    extract.update(element=kind, settings=declaration["defaults"], type=node_type)
                    flow = ff.from_native(self.doc)
                    self.assertFalse(graph.is_native_draft(flow["steps"]))
                    self.assertEqual(ff.to_native(flow["name"], flow["steps"]), self.doc)

    def test_command_templates_resolve_zero_declared_outputs_after_source_approval(self):
        import os
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch

        import native_shell

        examples = ((ff.SHELL, 'echo "fixture"\nexit 2', ".sh"),
                    (ff.BATCH, 'ECHO fixture\nEXIT /B 2', ".bat"),
                    (ff.POWERSHELL, 'Write-Output "fixture"\nexit 2', ".ps1"),
                    (ff.CSHARP, 'Console.WriteLine("fixture");\nreturn 2;', ".cs"))
        with TemporaryDirectory() as directory, patch.dict(os.environ, NOCTIFLUX_TRUSTED_SHELL_DIR=directory):
            with patch("native_csharp.sdk", return_value="/fixture/dotnet"):
                for kind, code, suffix in examples:
                    with self.subTest(kind=kind):
                        part = self.doc["steps"][1]
                        part.update(element=kind, type="process", outputs=0, settings={"code": code, "outputs": 2})
                        self.assertTrue(graph.is_native_draft(ff.from_native(self.doc)["steps"]))
                        (Path(directory) / (native_shell.digest(code) + suffix)).write_text(code)
                        accepted = ff.from_native(self.doc)
                        self.assertFalse(graph.is_native_draft(accepted["steps"]))
                        self.assertEqual(accepted["steps"]["nodes"][1]["ports"], {"1": "ok", "2": "fail"})
                        self.assertEqual(ff.to_native(accepted["name"], accepted["steps"]), self.doc)
                        part["outputs"] = 1
                        self.assertTrue(graph.is_native_draft(ff.from_native(self.doc)["steps"]))

    def test_volume_adjustment_accepts_the_palette_port_count(self):
        from native_builder import ADJUST_VOLUME, START

        entry, element = self.doc["steps"][:2]
        entry.update(element="video.input", settings={})
        entry["links"][0]["target"] = "builder"
        self.doc["steps"].insert(1, dict(id="builder", element=START, type="build_start", inputs=1,
                                       outputs=1, settings={}, links=[dict(input=1, output=1, target="match")]))
        for outputs in (1, 2, 3):
            with self.subTest(outputs=outputs):
                element.update(element=ADJUST_VOLUME, type="build_step", outputs=outputs, settings={"volume_percent": 100})
                flow = ff.from_native(self.doc)
                self.assertEqual(graph.is_native_draft(flow["steps"]), outputs == 3)
                self.assertEqual(ff.to_native(flow["name"], flow["steps"]), self.doc)

    def test_failure_input_accepts_the_published_type_and_preserves_legacy_documents(self):
        self.doc["kind"] = "failure"
        part = self.doc["steps"][0]
        part["element"] = ff.FAILURE_INPUT
        for declared_type in (None, "source", "failure", "logic"):
            with self.subTest(declared_type=declared_type):
                if declared_type is None:
                    part.pop("type")
                else:
                    part["type"] = declared_type
                flow = ff.from_native(self.doc)
                self.assertEqual(graph.is_native_draft(flow["steps"]), declared_type == "logic")
                self.assertEqual(ff.to_native(flow["name"], flow["steps"]), self.doc)
                if declared_type != "logic":
                    self.assertEqual(flow["steps"]["start"], part["id"])
        self.doc["kind"] = "process"
        part["type"] = "failure"
        self.assertTrue(graph.is_native_draft(ff.from_native(self.doc)["steps"]))

    def test_unset_file_transfer_destinations_are_worker_errors(self):
        import os
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch

        import native_files
        from runner import run_with_outcome

        if os.name != "posix":
            self.skipTest("Native file transfers require POSIX support")
        part = self.doc["steps"][1]
        for kind, reason in native_files.MISSING_DESTINATION_REASONS.items():
            _, _, outputs, node_type, _ = ff.TYPES[kind]
            for model in ({}, {"destination_path": None}, {"destination_path": ""}, {"destination_path": "  "}):
                with self.subTest(kind=kind, model=model), TemporaryDirectory() as directory:
                    part.update(element=kind, outputs=outputs, type=node_type, settings=model)
                    part["links"] = [dict(input=1, output=1, target="ok")]
                    part.pop("error_link", None)
                    source = Path(directory) / "input"
                    source.write_bytes(b"fixture")
                    with patch.dict(os.environ, {"NOCTIFLUX_NATIVE_PATH_MAP": "{}"}):
                        flow = ff.from_native(self.doc)["steps"]
                        self.assertFalse(graph.is_native_draft(flow))
                        self.assertFalse(native_files.needs_provenance(flow))
                        with self.assertRaises(graph.ExplicitFlowFailure) as outcome:
                            run_with_outcome(flow, "sample.txt", directory, "sample.txt", lambda *_: None)
                        self.assertEqual(outcome.exception.reported_reason, reason)
                        self.assertTrue(outcome.exception.retained_input)
                        self.assertEqual(outcome.exception.final_size, len(b"fixture"))
                        self.assertEqual(source.read_bytes(), b"fixture")
                        part["error_link"] = dict(input=1, output=-1, target="ok")
                        with_edge = ff.from_native(self.doc)["steps"]
                        self.assertFalse(graph.is_native_draft(with_edge))
                        run_with_outcome(with_edge, "sample.txt", directory, "sample.txt", lambda *_: None)
                        self.assertEqual((Path(directory) / "output").read_bytes(), b"fixture")

    def test_unset_basic_models_are_worker_decisions(self):
        from native_variables import EXISTS, SET

        part = self.doc["steps"][1]
        cases = (
            (ff.MATCH, {"value": None}, None),
            (EXISTS, {}, "Variable not set"),
            (SET, {"variable": None, "value": None}, "No variable name defined"),
        )
        for kind, model, reason in cases:
            with self.subTest(kind=kind):
                _, _, outputs, node_type, _ = ff.TYPES[kind]
                part.update(element=kind, outputs=outputs, type=node_type, settings=model)
                part["links"] = [dict(input=1, output=1, target="ok")]
                flow = ff.from_native(self.doc)
                self.assertFalse(graph.is_native_draft(flow["steps"]))
                self.assertEqual(ff.to_native(flow["name"], flow["steps"]), self.doc)
                execute = lambda: list(graph.iterate(flow["steps"], lambda: "a.txt", lambda: None))
                if reason:
                    with self.assertRaises(graph.ExplicitFlowFailure) as raised:
                        execute()
                    self.assertEqual(raised.exception.reported_reason, reason)
                else:
                    execute()

    def test_zero_declared_dynamic_ports_preserve_model_and_links(self):
        from native_javascript import INLINE

        part = self.doc["steps"][1]
        for kind, model in ((INLINE, {"code": "return 2;", "outputs": 2}), (ff.RANDOM, {"outputs": 2})):
            with self.subTest(kind=kind):
                part.update(element=kind, outputs=0, type=ff.TYPES[kind][3], settings=model)
                flow = ff.from_native(self.doc)
                self.assertFalse(graph.is_native_draft(flow["steps"]))
                self.assertEqual(ff.to_native(flow["name"], flow["steps"]), self.doc)
                part["outputs"] = 3
                self.assertTrue(graph.is_native_draft(ff.from_native(self.doc)["steps"]))

    def test_executor_import_and_worker(self):
        import os
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        import native_executor
        import runner

        model = {"file_name":"inspect", "arguments":'one "two words"', "success_code":7,
                 "output_variable":"out", "output_error_variable":"err"}
        self.doc["steps"][1].update(element=native_executor.KIND, type="process", settings=model)
        flow = ff.from_native(self.doc)
        self.assertFalse(graph.is_native_draft(flow["steps"]))
        self.assertEqual(ff.to_native(flow["name"], flow["steps"]), self.doc)
        with tempfile.TemporaryDirectory() as directory:
            job = Path(directory)
            command = job / "inspect"
            command.write_text("#!/bin/sh\nprintf '%s' \"$2\"\nprintf issue >&2\nexit 7\n")
            command.chmod(0o700)
            (job/"input").write_bytes(b"fixture")
            with patch.dict(os.environ, NOCTIFLUX_EXECUTOR_COMMANDS=json.dumps({"inspect":str(command)})):
                runner.run_with_outcome(flow["steps"], "sample.txt", job, "/library/sample.txt", lambda *args:None)
                variables, logs = {}, []
                self.assertEqual(native_executor.execute(dict(model, success_code=0), variables, job, logs.append), 2)
                self.assertEqual(variables, {"out":"two words"+os.linesep, "err":"issue"+os.linesep})
                self.assertCountEqual(logs[:-1], ["two words", "issue"])
                self.assertEqual(logs[-1], "Info: Unsuccessful exit code returned: 7")

    def test_executor_timeout_routes_to_error(self):
        import os
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        import native_executor

        part = self.doc["steps"][1]
        part.update(element=native_executor.KIND, type="process",
                    settings={"file_name":"slow", "timeout":1, "output_variable":"captured"},
                    error_link={"input":1, "output":-1, "target":"ok"})
        part["links"][0]["target"] = "fail"
        flow = ff.from_native(self.doc)
        self.assertFalse(graph.is_native_draft(flow["steps"]))
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            command = root/"slow"
            command.write_text("#!/bin/sh\necho started\nsleep 3\necho finished\n")
            command.chmod(0o700)
            source = root/"input"
            source.write_text("fixture")
            messages, failures = [], []
            with patch.dict(os.environ, NOCTIFLUX_EXECUTOR_COMMANDS=json.dumps({"slow":str(command)})):
                list(graph.iterate(flow["steps"], lambda:"sample.txt", lambda:source,
                                   on_log=lambda node,msg:messages.append(msg),
                                   on_error=lambda node,msg:failures.append((node,msg))))
            self.assertEqual(failures, [("match", "Process failed to complete")])
            self.assertIn("started", messages)
            self.assertNotIn("finished", messages)

    def test_docker_execute_routes_imported_workflow(self):
        import os
        from pathlib import Path
        import tempfile
        from unittest.mock import patch
        import native_docker
        import runner

        part = self.doc["steps"][1]
        part.update(element=native_docker.KIND, type="process", settings={
            "image": "example", "command": ('inspect "{temp}/a b" "{AgentName}" "{NodeName}" "{libraryFile.RelativePath}" '
                                            '"{library.name}" "{libraryFile.Uid}" "{file.path}" "{folder.path}" "{file.original.path}"'),
            "additional_outputs": ["branch-two"],
        })
        part["links"][0]["target"] = "fail"
        part["links"][1]["target"] = "ok"
        flow = ff.from_native(self.doc)
        self.assertFalse(graph.is_native_draft(flow["steps"]))
        self.assertEqual(ff.to_native(flow["name"], flow["steps"]), self.doc)
        with tempfile.TemporaryDirectory() as folder:
            job = Path(folder)
            cli = job / "docker"
            cli.write_text("#!/usr/bin/env python3\nimport sys\nfrom pathlib import Path\n"
                           "mount = Path(sys.argv[4].removesuffix(':/temp'))\n"
                           "path = sys.argv[-3]\nassert path.startswith('/temp/')\n"
                           "(mount / 'seen.txt').write_bytes((mount / path.removeprefix('/temp/')).read_bytes())\n"
                           "print('branch-two', file=sys.stderr)\nsys.exit(7)\n")
            cli.chmod(0o700)
            (job / "input").write_bytes(b"document")
            logs = []
            with patch.dict(os.environ, NOCTIFLUX_DOCKER_CLI=str(cli)):
                runner.run_with_outcome(flow["steps"], "sample.txt", job, "/library/sample.txt",
                                        lambda *args: None, agent_name="worker A", source_relative="nested/sample.txt",
                                        library_context={"library.name":"Music", "libraryFile.Uid":"fixture-uid"},
                                        on_log=lambda node, msg: logs.append(msg))
            self.assertEqual(logs.count("Info: Arg: worker A"), 2)
            self.assertIn("Info: Arg: nested/sample.txt", logs)
            self.assertIn("Info: Arg: Music", logs)
            self.assertIn("Info: Arg: fixture-uid", logs)
            self.assertIn("Info: Additional output[2] detected: branch-two", logs)
            self.assertIn("Info: Arg: " + str(job.resolve()) + ":/temp", logs)
            self.assertIn("Info: Arg: /temp/a b", logs)
            self.assertIn("Info: Arg: /temp", logs)
            self.assertIn("Info: Arg: /library/sample.txt", logs)
            self.assertEqual((job / "seen.txt").read_bytes(), b"document")
            self.assertEqual((job / "output").read_bytes(), b"document")
        for invalid in (False, {}, "", 0):
            part["settings"]["volumes"] = invalid
            self.assertTrue(graph.is_native_draft(ff.from_native(self.doc)["steps"]))

    def test_music_meta_workflow_variables(self):
        import tempfile
        from pathlib import Path
        import native_music
        import runner

        music=self.doc["steps"][1]
        music.update(element=native_music.KIND,type="process",outputs=1,icon="fas fa-music",settings={},
                     links=[dict(input=1,output=1,target="ok")])
        self.doc["steps"][2].update(element=ff.LOG,type="logic",outputs=1,settings={"log_type":2,
            "message":"{music.artist}|{music.album}|{music.year}|{music.track.number}|{music.track.name}"})
        self.doc["steps"].pop()
        flow=ff.from_native(self.doc)
        self.assertFalse(graph.is_native_draft(flow["steps"]))
        self.assertEqual(ff.to_native(flow["name"],flow["steps"]),self.doc)
        tags=bytearray()
        for code,value in [(b"TPE1","Björk"),(b"TALB","Album"),(b"TYER","1999"),
                           (b"TRCK","2/12"),(b"TIT2","Title")]:
            field=bytes([0])+value.encode("latin1")
            tags.extend(code+len(field).to_bytes(4,"big")+bytes(2)+field)
        size=bytes((len(tags)>>shift)&127 for shift in (21,14,7,0))
        tagged=b"ID3"+bytes([3,0,0])+size+tags
        for payload,expected in [(tagged,"Björk|Album|1999|12|Title"),
                                 (b"untagged","Artist|Record|1992|7|")]:
            with self.subTest(expected=expected), tempfile.TemporaryDirectory() as temp:
                job=Path(temp)
                (job/"input").write_bytes(payload)
                logs=[]
                runner.run_with_outcome(flow["steps"],"07 (1992).mp3",job,"/lib/07 (1992).mp3",
                                        lambda *args:None,source_relative="Artist/Record/07 (1992).mp3",
                                        on_log=lambda node,msg:logs.append(msg))
                self.assertIn("Info: "+expected,logs)
                self.assertEqual((job/"output").read_bytes(),payload)

    def test_jellyfin_tile_publication_order(self):
        from pathlib import Path
        from native_trickplay import tile_number
        names = ["10.jpg", "2147483648.jpg", "2.jpg", "unindexed.jpg", "-1.jpg", "0.jpg"]
        self.assertEqual(sorted(names, key=lambda name: tile_number(Path(name))),
                         ["-1.jpg", "0.jpg", "2.jpg", "10.jpg", "2147483648.jpg", "unindexed.jpg"])

    def test_jellyfin_trickplay_setup_errors(self):
        import native_trickplay
        from unittest.mock import patch

        for tool, reason in [(None, "FFmpeg tool not found."), ("/ffmpeg", "Failed to get local file: None")]:
            messages = []
            with patch.object(native_trickplay.shutil, "which", return_value=tool):
                with self.assertRaises(ValueError) as failure:
                    native_trickplay.execute({}, None, {}, messages.append)
            self.assertEqual(str(failure.exception), reason)
            self.assertEqual(messages, ["Error: " + reason])

    def test_jellyfin_multisheet_workflow(self):
        import os
        import shutil
        import subprocess
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        import native_trickplay
        import runner

        if not shutil.which("ffmpeg"):
            self.skipTest("Requires FFmpeg")
        self.doc["steps"][1].update(element=native_trickplay.KIND,type="process",icon="svg:jellyfin",
                                    settings={"destination_path":"/archive/previews","destination_name":"seek"})
        flow=ff.from_native(self.doc)
        self.assertFalse(graph.is_native_draft(flow["steps"]))
        self.assertEqual(ff.to_native(flow["name"],flow["steps"]),self.doc)
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp).resolve()
            with patch.dict(os.environ,NOCTIFLUX_NATIVE_PATH_MAP=json.dumps({"/archive":str(root)})):
                for frames,expected in [(101,{"0.jpg","1.jpg"}),(2,{"0.jpg"})]:
                    job=root/str(frames)
                    job.mkdir()
                    subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","testsrc2=size=32x18:rate=1/10",
                                    "-frames:v",str(frames),"-f","matroska",str(job/"input")],check=True)
                    runner.run_with_outcome(flow["steps"],"movie.mkv",job,"/archive/movie.mkv",lambda *args:None)
                    self.assertEqual((job/"input").read_bytes(),(job/"output").read_bytes())
                    directory=root/"previews/seek.trickplay/320 - 10x10"
                    self.assertEqual({p.name for p in directory.iterdir()},expected|{".jellyfin-trickplay"})
                    self.assertEqual((directory/".jellyfin-trickplay").stat().st_size,0)
                    for name in expected:
                        self.assertTrue((directory/name).read_bytes().startswith(bytes.fromhex("ffd8ff")))

                for configured, expected_name in [("", ".trickplay"), ("/custom.TRICKPLAY", "custom.TRICKPLAY")]:
                    status = native_trickplay.execute(
                        {"destination_name": configured}, job/"input",
                        {"file.original.path": "/archive/plain"}, None)
                    self.assertEqual(status, 1)
                    self.assertTrue((root/expected_name/native_trickplay.SIZE_FOLDER/"0.jpg").is_file())

                messages = []
                job = root/"101"
                destination = root/"partial.trickplay"/native_trickplay.SIZE_FOLDER
                def fail_second(source, target, name, **kwargs):
                    if name == "1.jpg":
                        raise OSError("sheet write failed")
                    return publish(source, target, name, **kwargs)
                publish = native_trickplay.native_files.publish
                with patch.object(native_trickplay.native_files, "publish", side_effect=fail_second):
                    result = native_trickplay.execute({}, job/"input", {"file.original.path":"/archive/partial.mkv"}, messages.append)
                self.assertEqual(result, 2)
                self.assertEqual(messages[-1], "Error: Failed to move trickplay image: sheet write failed")
                self.assertEqual([entry.name for entry in destination.iterdir()], ["0.jpg"])

    def test_emby_bif_workflow(self):
        import os
        import shutil
        import struct
        import subprocess
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        import native_bif
        import runner

        if not shutil.which("ffmpeg"):
            self.skipTest("Requires FFmpeg")
        part=self.doc["steps"][1]
        part.update(element=native_bif.KIND,type="process",icon="svg:emby",
                    settings={"destination_path":"/archive/previews","destination_file":"seek"})
        flow=ff.from_native(self.doc)
        steps=flow["steps"]
        self.assertFalse(graph.is_native_draft(steps))
        self.assertEqual(ff.to_native(flow["name"],steps),self.doc)
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp).resolve()
            job=root/"job"
            job.mkdir()
            subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","color=size=160x90:rate=1",
                            "-t","20","-f","matroska",str(job/"input")],check=True)
            with patch.dict(os.environ,NOCTIFLUX_NATIVE_PATH_MAP=json.dumps({"/archive":str(root)})):
                messages=[]
                runner.run_with_outcome(steps,"movie.mkv",job,"/archive/movie.mkv",lambda *args:None,
                                        on_log=lambda node,message:messages.append(message))
                self.assertIn("Info: Thumbnail width 320, interval 10 seconds",messages)
                self.assertIn("Info: Extracted 2 frames",messages)
                self.assertIn("Info: BIF file created: /archive/previews/seek.bif",messages)
                self.assertEqual((job/"input").read_bytes(),(job/"output").read_bytes())
                preview=(root/"previews/seek.bif").read_bytes()
                self.assertEqual(struct.unpack_from("<8sIII",preview),(bytes.fromhex("894249460d0a1a0a"),0,2,10000))
                self.assertEqual(struct.unpack_from("<II",preview,80),(0xffffffff,len(preview)))
                for name, expected in [("", "-320-10.bif"), ("/seek.BIF", "seek.BIF")]:
                    with patch.dict(os.environ, NOCTIFLUX_CONVERT_FFMPEG="  " + shutil.which("ffmpeg") + "  "):
                        status = native_bif.execute({"destination_file":name}, job/"input",
                                                    {"file.original.path":"/archive/plain"}, messages.append)
                    self.assertEqual(status, 1)
                    self.assertEqual((root/expected).read_bytes(), preview)
                    self.assertEqual(messages[-1], f"Info: BIF file created: /archive/{expected}")
                (root/"blocked").write_text("occupied")
                (root/"occupied.bif").mkdir()
                for folder, name, diagnostic in [
                    ("/archive/blocked", "seek", "Failed to create directory"),
                    ("/archive", "occupied", "Failed to move BIF file"),
                ]:
                    status = native_bif.execute({"destination_path":folder, "destination_file":name},
                                                job/"input", {"file.original.path":"/archive/movie.mkv"}, messages.append)
                    self.assertEqual(status, 2)
                    self.assertTrue(messages[-1].startswith(f"Error: {diagnostic}: "), messages[-1])
                self.assertEqual((root/"blocked").read_text(), "occupied")
                self.assertTrue((root/"occupied.bif").is_dir())
                failed=root/"failed"
                failed.mkdir()
                (failed/"input").write_bytes(b"invalid media")
                with self.assertRaisesRegex(ValueError,"Unexpected file"):
                    runner.run_with_outcome(steps,"bad.mkv",failed,"/archive/bad.mkv",lambda *args:None)
                self.assertEqual((root/"previews/seek.bif").read_bytes(),preview)

    def test_bif_missing_ffmpeg_takes_error_connection(self):
        import os
        from unittest.mock import patch
        import native_bif
        part=self.doc["steps"][1]
        part.update(element=native_bif.KIND,type="process",settings={},
                    error_link=dict(input=1,output=-1,target="ok"))
        steps=ff.from_native(self.doc)["steps"]
        errors=[]
        with patch.dict(os.environ,NOCTIFLUX_CONVERT_FFMPEG="/missing/fixture/ffmpeg"):
            list(graph.iterate(steps,lambda:"movie.mkv",lambda:None,
                               on_error=lambda key,msg:errors.append((key,msg))))
        self.assertEqual(errors,[("match","FFmpeg tool not found.")])

    def test_saved_graph_refresh_preserves_frozen_job_and_source(self):
        self.doc["steps"][1]["element"] = ff.FAIL_MATCH
        self.doc["steps"][1]["settings"] = {"reason": "missing"}
        old = ff.from_native(self.doc)["steps"]
        old["nodes"][1] = {"id":"match","condition":"Failure reason contains",
                           "value":"missing","yes":"ok","no":"fail"}
        with closing(sqlite3.connect(":memory:")) as con, con:
            con.execute("CREATE TABLE flows(id INTEGER PRIMARY KEY,name TEXT,steps TEXT)")
            con.execute("INSERT INTO flows VALUES(1,?,?)", ("Renamed locally", json.dumps(old)))
            before = graph.snapshot(con,1)
            ff.refresh_saved_flows(con)
            after = graph.snapshot(con,1)
            self.assertEqual(after[0], "Renamed locally")
            self.assertEqual(json.loads(after[1]), ff.from_native(self.doc)["steps"])
            self.assertEqual(json.loads(before[1]), old)
            changes = con.total_changes
            ff.refresh_saved_flows(con)
            self.assertEqual(changes, con.total_changes)

    def test_log_image_missing_input_finishes_at_undeclared_second_output(self):
        part = self.doc["steps"][1]
        part.update(element=ff.LOG_IMAGE, outputs=1, settings={"image_file":" "},
                    links=[dict(input=1, output=1, target="ok")],
                    error_link=dict(input=1, output=-1, target="fail"))
        flow = ff.from_native(self.doc)
        self.assertFalse(graph.is_native_draft(flow["steps"]))
        messages = []
        operations = list(graph.iterate(flow["steps"], lambda:"sample.png", lambda:None,
                                        on_log=lambda _,message:messages.append(message)))
        self.assertEqual(operations, ["Copy file"])
        self.assertEqual(messages, ["Warning: No image defined"])
        self.assertEqual(ff.to_native(flow["name"], flow["steps"]), self.doc)

    def test_template_output_path_roundtrip_and_unresolved_execution(self):
        self.doc["steps"] = self.doc["steps"][:2]
        self.doc["steps"][1].update(element=ff.OUTPUT_PATH, outputs=0, settings={}, links=[])
        flow = ff.from_native(self.doc)
        self.assertFalse(graph.is_native_draft(flow["steps"]))
        self.assertEqual(ff.to_native(flow["name"], flow["steps"]), self.doc)
        messages = []
        with self.assertRaisesRegex(ValueError, "cannot be used in an executed flow"):
            list(graph.iterate(flow["steps"],lambda:"x",lambda:None,on_log=lambda _,v:messages.append(v)))
        self.assertEqual(messages, ["Error: This templating flow element cannot be used in an executed flow"])

    def test_goto_flow_pins_target_and_exits_the_calling_chain(self):
        from uuid import uuid4
        uid = str(uuid4())
        target = ff.to_native("Target", {"start":"log","nodes":[dict(id="log",native=ff.LOG,
                            model={"message":"Received {marker} on {file.name}","log_type":2},ports={"1":None})]})
        target.update(id=uid,enabled=False)
        source = {"start":"set","nodes":[{"id":"set","set":"marker","value":"value","next":"goto"},
                  dict(id="goto",native=ff.GOTO_FLOW,model={"blueprint":{"id":uid,"name":"Old target name"}},ports={})]}
        outer = {"start":"child","nodes":[{"id":"child","subflow":2,"next":"unexpected"},
                                           {"id":"unexpected","fail":"Caller resumed","next":None}]}
        with closing(sqlite3.connect(":memory:")) as con:
            con.execute("CREATE TABLE flows(id INTEGER PRIMARY KEY,name,steps)")
            for key, data in enumerate((ff.from_native(target)["steps"],source,outer),1):
                con.execute("INSERT INTO flows VALUES(?,?,?)",(key,str(key),json.dumps(data)))
            with self.assertRaisesRegex(ValueError,"Flow is disabled"):
                graph.snapshot(con,1)
            _,encoded = graph.snapshot(con,3)
            con.execute("DELETE FROM flows WHERE id=1")
            messages = []
            list(graph.iterate(json.loads(encoded),lambda:"example.txt",lambda:None,on_log=lambda _,s:messages.append(s)))
            self.assertIn("Info: Received value on example.txt",messages)
            _, missing = graph.snapshot(con,3)
            with self.assertRaises(graph.MissingGotoTarget):
                list(graph.iterate(json.loads(missing), lambda:"example.txt", lambda:None))

    def test_import_export_branch_execution(self):
        first = ff.from_native(self.doc)
        restored = ff.from_native(ff.to_native(first["name"], first["steps"]))
        for flow in (first, restored):
            self.assertEqual(list(graph.iterate(flow["steps"], lambda: "example.TXT", lambda: None)), ["Copy file", "Copy file"])
            with self.assertRaisesRegex(ValueError, "Unexpected file"):
                list(graph.iterate(flow["steps"], lambda: "other.dat", lambda: None))

    def test_disconnected_native_part_round_trips_without_executing(self):
        self.doc["steps"][1]["links"].pop()
        flow = ff.from_native(self.doc)
        steps = flow["steps"]
        graph.validate(steps, ["Copy file"])
        self.assertEqual([node["id"] for node in steps["nodes"]], ["input", "match", "ok"])
        self.assertEqual(list(graph.iterate(steps, lambda: "example.bin", lambda: None)), ["Copy file"])
        self.assertEqual(ff.to_native(flow["name"], steps), self.doc)

    def test_suffix_uses_original_and_handles_dotfiles(self):
        flow = ff.from_native(self.doc)
        name = ".TXT"
        it = graph.iterate(flow["steps"], lambda: name, lambda: None)
        self.assertEqual(next(it), "Copy file")
        name = "converted.zip"
        self.assertEqual(list(it), ["Copy file"])

    def test_flow_variables_initialize_each_run(self):
        self.doc["properties"]["variables"]={"suffix":"txt"}
        self.doc["steps"][1]["settings"]["value"]="*.{suffix}"
        steps=ff.from_native(self.doc)["steps"]
        self.assertFalse(graph.is_native_draft(steps))
        for _ in range(2):
            self.assertEqual(list(graph.iterate(steps,lambda:"input.TXT",lambda:None)),["Copy file","Copy file"])
            with self.assertRaisesRegex(ValueError,"Unexpected file"):
                list(graph.iterate(steps,lambda:"input.png",lambda:None))

    def test_file_extension_checks_working_and_original_names(self):
        node = self.doc["steps"][1]
        for ext, matches in (("kv",True),(".mp3",True),("MKV",True),("*.mp3",False),("",False)):
            with self.subTest(ext=ext):
                node.update(element=ff.EXTENSION, settings={"extensions":[ext]})
                steps = ff.from_native(self.doc)["steps"]
                run = graph.iterate(steps, lambda:"video.MKV", lambda:None, source_name="/source/music.MP3")
                if matches:
                    self.assertEqual(list(run), ["Copy file","Copy file"])
                else:
                    with self.assertRaisesRegex(ValueError,"Unexpected file"):
                        list(run)
        node["settings"]["extensions"] = []
        with self.assertRaisesRegex(ValueError,"No extensions specified"):
            list(graph.iterate(ff.from_native(self.doc)["steps"],lambda:"x",lambda:None))

    def test_native_name_matching_operators(self):
        for pattern in ("=PLAYLIST.txt", "play*", "!*.zip", "/^play.*[.]txt$/"):
            with self.subTest(pattern=pattern):
                self.doc["steps"][1]["settings"]["value"] = pattern
                flow = ff.from_native(self.doc)
                result = list(graph.iterate(flow["steps"], lambda: "Playlist.txt", lambda: None))
                self.assertEqual(result, ["Copy file", "Copy file"])

    def test_rejects_unsupported_elements_and_settings_together(self):
        self.doc["steps"][0]["element"] = "Unknown.Input"
        self.doc["steps"][1]["settings"]["value"] = ["/list.*/"]
        flow = ff.from_native(self.doc)
        self.assertRegex(flow["steps"]["diagnostics"][0], r"Unknown.Input.*model settings")
        self.assertEqual(ff.to_native(flow["name"], flow["steps"]), self.doc)

    def test_hidden_failure_branches_cannot_be_lost(self):
        self.doc["steps"][0]["FailureConnection"] = {"target": "fail"}
        flow = ff.from_native(self.doc)
        self.assertIn("FailureConnection", flow["steps"]["diagnostics"][0])
        with self.assertRaisesRegex(ValueError, "pass-through"):
            ff.to_native("Archive", ["Gzip compress"])

    def test_template_metadata_round_trips_with_executable_flow(self):
        self.doc["properties"]["fields"]=[{"name":"extension","type":"choice","options":["txt","jpg"],
                                            "required":True,"default":"jpg"}]
        self.doc["properties"]["variables"]={"extension":"txt"}
        self.doc["steps"][1]["settings"]["value"]="*.{extension}"
        flow=ff.from_native(self.doc)
        self.assertFalse(graph.is_native_draft(flow["steps"]))
        self.assertEqual(ff.to_native(flow["name"],flow["steps"]),self.doc)
        self.assertEqual(list(graph.iterate(flow["steps"],lambda:"x.txt",lambda:None)),["Copy file","Copy file"])

    def test_lossless_nested_draft_edit_export_and_block_enqueue(self):
        self.doc["properties"]["fields"] = [{"config": [None, False, {"uid": "unknown"}]}]
        self.doc["steps"][1]["settings"]["nested"] = {"list": [1, "queued", []]}
        draft = ff.from_native(self.doc)
        self.assertTrue(graph.is_native_draft(draft["steps"]))
        graph.validate(draft["steps"], ["Copy file"])
        original = ff.to_native(draft["name"], draft["steps"])
        self.assertEqual(original, self.doc)
        original["steps"][1]["settings"]["nested"]["list"][1] = "edited"
        edited = ff.from_native(original)
        self.assertEqual(ff.to_native(edited["name"], edited["steps"]), original)
        self.assertNotEqual(ff.to_native(draft["name"], draft["steps"]), original)
        with self.assertRaisesRegex(ValueError, "cannot run"):
            list(graph.iterate(edited["steps"], lambda: "file", lambda: None))
        con = sqlite3.connect(":memory:")
        self.addCleanup(con.close)
        con.execute("CREATE TABLE flows(id INTEGER PRIMARY KEY,name TEXT,steps TEXT)")
        con.execute("INSERT INTO flows VALUES(1,?,?)", (edited["name"], json.dumps(edited["steps"])))
        parent = {"start": "n", "nodes": [{"id": "n", "subflow": 1, "next": None}]}
        con.execute("INSERT INTO flows VALUES(2,'parent',?)", (json.dumps(parent),))
        for flow_id in (1, 2):
            with self.assertRaisesRegex(ValueError, "cannot run"):
                graph.snapshot(con, flow_id)
        del edited["steps"]["nativeDraft"]
        with self.assertRaisesRegex(ValueError, "native Noctiflux document"):
            graph.validate(edited["steps"], ["Copy file"])

    def test_safe_native_preserves_ids_coordinates_optional_fields(self):
        self.doc["steps"][0]["x"] = 235
        self.doc["steps"][0]["color"] = ""
        del self.doc["steps"][0]["settings"]
        self.doc["id"] = "unchanged"
        flow = ff.from_native(self.doc)
        self.assertFalse(graph.is_native_draft(flow["steps"]))
        graph.validate(flow["steps"], ["Copy file"])
        self.assertEqual(ff.to_native(flow["name"], flow["steps"]), self.doc)

    def test_execution_identity_survives_custom_part_name(self):
        part = self.doc["steps"][0]
        part["name"] = "Operator label"
        self.doc["steps"][1]["settings"]["value"] = "*list*"
        steps = ff.from_native(self.doc)["steps"]
        results = []
        list(graph.iterate(steps, lambda:"playlist", lambda:None,
                           source_name="/library/PLAYLISTS/song", on_result=lambda *row:results.append(row)))
        self.assertEqual(results[0][0], part["id"])
        self.assertEqual(results[0][4:], (part["element"], "Operator label"))

    def test_native_back_edge_is_retained_as_a_runnable_graph(self):
        entry, choice, complete = self.doc["steps"][:3]
        choice["links"][1]["target"] = choice["id"]
        self.doc["steps"] = [entry, choice, complete]
        flow = ff.from_native(self.doc)
        self.assertFalse(graph.is_native_draft(flow["steps"]))
        self.assertEqual(graph.validate(flow["steps"], ["Copy file"]), {"input", "match", "ok"})
        self.assertEqual(ff.to_native(flow["name"], flow["steps"]), self.doc)
        detached = {key:value for key, value in flow["steps"].items() if key != "blueprint"}
        with self.assertRaisesRegex(ValueError, "cycle"):
            graph.validate(detached, ["Copy file"])

    def test_original_full_library_path_contains_and_upload_basename(self):
        self.doc["steps"][1]["settings"]["value"] = "*list*"
        flow = ff.from_native(self.doc)
        self.assertFalse(graph.is_native_draft(flow["steps"]))
        self.assertEqual(list(graph.iterate(flow["steps"], lambda: "song", lambda: None,
                                            source_name="/library/PLAYLISTS/song")), ["Copy file", "Copy file"])
        with self.assertRaisesRegex(ValueError, "Unexpected file"):
            list(graph.iterate(flow["steps"], lambda: "song", lambda: None))

    def test_shared_delete_then_original_file_completes_without_opening_the_missing_path(self):
        import os
        from pathlib import Path
        import tempfile
        from unittest.mock import patch
        import native_files
        import runner

        self.doc["steps"][1].update(element=native_files.DELETE_PATH, type="process", outputs=1, settings={},
                                    links=[{"input":1,"output":1,"target":"restore"}])
        self.doc["steps"].insert(2, dict(id="restore", name="Original File", element=graph.ORIGINAL_FILE,
                                          type="logic", inputs=1, outputs=1, settings={},
                                          links=[{"input":1,"output":1,"target":"ok"}]))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            library, workspace = root/"library", root/"job"
            library.mkdir()
            workspace.mkdir()
            source = library/"original.txt"
            source.write_bytes(b"queued content")
            snapshot = workspace/"input"
            snapshot.write_bytes(source.read_bytes())
            facts = native_files.provenance(library, source.name, source.stat())
            with patch.dict(os.environ, NOCTIFLUX_NATIVE_PATH_MAP=json.dumps({str(library):str(library)})):
                outcome = runner.run_with_outcome(ff.from_native(self.doc)["steps"], source.name, workspace,
                                                  str(source), lambda *_:None, provenance=facts)
            self.assertFalse(outcome.has_output)
            self.assertEqual(outcome.missing_original, ("match", 0))
            self.assertFalse(source.exists())
            self.assertEqual(snapshot.read_bytes(), b"queued content")

    def test_native_size_comparison_uses_immutable_original(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        compare = self.doc["steps"][1]
        compare.update(element="file.size_changed", outputs=3, settings={})
        compare["links"][0]["output"] = 3  # larger -> complete
        flow = ff.from_native(self.doc)
        self.assertFalse(graph.is_native_draft(flow["steps"]))
        with TemporaryDirectory() as dest:
            small, large = (Path(dest) / name for name in ("small", "large"))
            small.write_bytes(b"x")
            large.write_bytes(b"xyz")
            current = small
            it = graph.iterate(flow["steps"], lambda: "test.txt", lambda: current)
            self.assertEqual(next(it), "Copy file")
            current = large
            self.assertEqual(list(it), ["Copy file"])
            with self.assertRaisesRegex(ValueError, "Unexpected file"):
                list(graph.iterate(flow["steps"], lambda: "test.txt", lambda: current))

    def test_trusted_shell_outputs_zero_nested_stop_and_revocation(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        import native_shell
        shell = self.doc["steps"][1]
        shell.update(element=ff.SHELL, settings={"code": "exit 0", "outputs": 2})
        calls = []
        def execute(language, model, working, original, variables, *, source_name=None, **_):
            calls.append((language, str(working), original, source_name))
            return 0, None
        adapter = SimpleNamespace(SCRIPT_TYPES={ff.SHELL:1}, supported_model=lambda model: model == shell["settings"],
                                  script_input=native_shell.script_input, execute=execute)
        with patch.dict("sys.modules", native_shell=adapter):
            child = ff.from_native(self.doc)["steps"]
            self.assertFalse(graph.is_native_draft(child))
            parent = {"start":"a", "nodes":[{"id":"a","subflow":2,"next":"b"},{"id":"b","fail":"unexpected","next":None}]}
            frozen = {"root":"1","definitions":{"1":parent, "2":child}}
            self.assertEqual(list(graph.iterate(frozen, lambda:"x", lambda:"original",source_name="/lib/x")), ["Copy file"])
            self.assertEqual(calls, [(1,"original","original","/lib/x")])
            adapter.supported_model = lambda model: False
            self.assertTrue(graph.is_native_draft(ff.from_native(self.doc)["steps"]))
            with self.assertRaisesRegex(ValueError,"trusted shell script"):
                list(graph.iterate(child,lambda:"x",lambda:None))

    def test_named_trace_can_cancel_during_decision(self):
        calls = []
        def trace(node, label):
            calls.append((node, label))
            if node == "match":
                raise InterruptedError("Stop requested")
        child = ff.from_native(self.doc)["steps"]
        parent = {"start":"nested", "nodes":[{"id":"nested","subflow":2,"next":None}]}
        frozen = {"root":"1","definitions":{"1":parent, "2":child}}
        with self.assertRaisesRegex(InterruptedError, "Stop requested"):
            list(graph.iterate(frozen, lambda:"x.txt", lambda:None, on_node=trace))
        self.assertEqual(calls, [("nested", "Run subflow"), ("input", "File Source"), ("match", "File Name Check")])

    def test_caught_native_error_reports_original_text_and_matches_reason(self):
        from copy import deepcopy
        import native_media as media
        input_, route, complete, fail = self.doc["steps"]
        size = deepcopy(route)
        size.update(id="measure",element=media.COMPARE_SIZE, settings={}, outputs=3,
                    links=[{"input":1,"output":2,"target":"ok"}],
                    error_link={"input":1,"output":-1,"target":"match"})
        input_["links"][0]["target"] = "measure"
        route.update(element=ff.FAIL_MATCH, settings={"reason":""})
        self.doc["steps"].insert(1,size)
        flow = ff.from_native(self.doc)
        self.assertFalse(graph.is_native_draft(flow["steps"]))
        from unittest.mock import patch
        caught = []
        with patch.object(media,"evaluate",side_effect=ValueError("File not found")):
            ops = list(graph.iterate(flow["steps"], lambda:"x", lambda:"physical", on_error=lambda *event:caught.append(event)))
            self.assertEqual(ops, ["Copy file","Copy file"])
            self.assertEqual(caught,[("measure","File not found")])
            route["settings"]["reason"] = "not found"
            self.assertEqual(list(graph.iterate(ff.from_native(self.doc)["steps"],lambda:"x",lambda:"physical",
                                                on_error=lambda *event:None)), ["Copy file","Copy file"])
            route["settings"]["reason"] = "no space"
            with self.assertRaisesRegex(ValueError, "Unexpected file"):
                list(graph.iterate(ff.from_native(self.doc)["steps"],lambda:"x",lambda:"physical"))
            del size["error_link"]
            # Remaining failure branch is deliberately disconnected, so remove it.
            self.doc["steps"] = [input_,size,complete]
            with self.assertRaisesRegex(ValueError,"File not found"):
                list(graph.iterate(ff.from_native(self.doc)["steps"],lambda:"x",lambda:"physical"))

    def test_builder_executor_caught_failure_preserves_prior_file_and_trace(self):
        import shutil
        import subprocess
        from tempfile import TemporaryDirectory
        from pathlib import Path
        import native_builder as builder
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            self.skipTest("Requires FFmpeg/FFprobe")
        sequence = [
            ("video","video.input",{},[(1,"start")]),
            ("start",builder.START,{},[(1,"mkv")]), ("mkv",builder.MKV,{},[(1,"exec")]),
            ("exec",builder.EXECUTOR,{},[(1,"ok")]), ("ok",ff.COMPLETE,{},[]),
            ("match",ff.FAIL_MATCH,{"reason":"Disk quota"},[(1,"fail"),(2,"ok")]),
            ("fail",ff.FAIL,{"reason":"Unhandled"},[]),
        ]
        parts=[]
        for key,kind,model,links in sequence:
            label,inputs,outputs,typ,icon=ff.TYPES[kind]
            parts.append({"id":key,"element":kind,"label":label,"inputs":inputs,"outputs":outputs,
                          "type":typ,"settings":model,"links":[{"input":1,"output":port,"target":dst} for port,dst in links]})
        parts[3]["error_link"]={"input":1,"output":-1,"target":"match"}
        flow = ff.from_native({"name":"Native MKV","kind": "process","steps":parts})["steps"]
        self.assertFalse(graph.is_native_draft(flow))
        with TemporaryDirectory() as temp:
            source = Path(temp) / "movie.mp4"
            subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","color=s=64x64:r=2:d=1","-c:v","mpeg4",str(source)],check=True)
            got=[]
            for op in graph.iterate(flow,lambda:source.name,lambda:source,on_error=lambda *event:got.append(event)):
                if isinstance(op,builder.BuilderOperation):
                    self.assertTrue(op.catch_error)
                    op.failure = "No space left on device"
            self.assertEqual(got,[("exec","No space left on device")])
            out=Path(temp)/"output"
            operations=list(graph.iterate(flow,lambda:source.name,lambda:source))
            self.assertIsInstance(operations[0],builder.BuilderOperation)
            self.assertEqual(operations[0].run(source,out,source.name),"movie.mkv")
            info=subprocess.check_output(["ffprobe","-v","error","-show_entries","format=format_name","-of","csv=p=0",str(out)],text=True)
            self.assertIn("matroska",info)
