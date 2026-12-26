import contextlib
import sqlite3
import unittest
import failure_flows as f
from interchange import LOG


class FailureFlows(unittest.TestCase):
    def test_restore_suspended_step_from_saved_cursor(self):
        from interchange import LOG_IMAGE

        sleeps = [
            {"action": "NativeSleep", "display_name": "Review A", "routes": {"1": 3}},
            {"action": "NativeSleep", "display_name": "Review B", "routes": {"1": 3}},
            {"action": "NativeSleep", "display_name": "Final wait", "routes": {}},
            {"action": "NativeCondition", "kind": LOG_IMAGE},
        ]
        self.assertEqual(f.suspended_runner_step(sleeps, "Sleeping", 100, 3, None), "Sleep")
        self.assertEqual(f.suspended_runner_step(sleeps, "Sleeping", 100, None, None), "Final wait")
        self.assertEqual(f.suspended_runner_step(sleeps, "Sleeping", 0, 3, 3),
                         f.runner_step_name(sleeps[3]))
        self.assertIsNone(f.suspended_runner_step(sleeps, "Sleeping", 0, 3, None))
        self.assertIsNone(f.suspended_runner_step(sleeps, "Request pending", 0, 3, None))
        self.assertIsNone(f.suspended_runner_step(sleeps, "Rendering", 0, len(sleeps), None))

    def test_deferred_handler_reuses_metadata_identity_and_publishes_mutations(self):
        from pathlib import Path
        import shutil
        from tempfile import TemporaryDirectory

        import file_properties
        from interchange import FAILURE_INPUT, SLEEP
        from native_javascript import INLINE
        import task_scripts

        if not shutil.which("node"):
            self.skipTest("Requires the JavaScript engine")
        with TemporaryDirectory() as temporary, sqlite3.connect(":memory:") as db:
            self.addCleanup(db.close)
            data = Path(temporary)
            source = data / "fixture"
            source.mkdir()
            (source / "input").write_bytes(b"Retained input")
            db.executescript("CREATE TABLE jobs(id,stage,flow,name,status);CREATE TABLE events(job,message);")
            task_scripts.setup(db)
            f.setup(db)
            document = {
                "id":"d0df53c5-ba2a-492f-b5e9-1acfdd9d0d21","name":"Metadata fixture","kind": "failure",
                "steps":[
                    {"id":"start","element":FAILURE_INPUT,
                     "links":[{"input":1,"output":1,"target":"delay"}]},
                    {"id":"delay","element":SLEEP,"settings":{"milliseconds":1},
                     "links":[{"input":1,"output":1,"target":"function"}]},
                    {"id":"function","element":INLINE,"type":"process","inputs":1,"outputs":1,"settings":{
                        "outputs":1,"code":"""
if (job.original_metadata !== job.metadata) throw Error('Metadata alias lost');
if (job.metadata.Accuracy !== 1.23456789012345) throw Error('Metadata precision lost');
job.metadata.Title = 'Handler';
return 1;
"""}
                    }
                ],
            }
            f.configure(db,{"action":"import","document":document})
            db.commit()
            handler = f.snapshot(db)["flows"][0]["id"]
            f.configure(db,{"action":"default","id":handler})
            db.execute("INSERT INTO jobs VALUES ('fixture','Primary','Flow','fixture.txt','Running')")
            metadata = {"Title":"Original","Accuracy":1.23456789012345}
            file_properties.store_workflow_metadata(db,"fixture",metadata,metadata,context={
                "original":metadata,"current":metadata,"same":True,
                "types":{"original/Accuracy":"double","current/Accuracy":"double"},
                "originalRevision":1,"currentRevision":1,
            })
            db.execute("UPDATE jobs SET status='Failed'")
            db.commit()

            f.tick(db)
            with db:
                db.execute("UPDATE failure_sleeps SET wake=0")
            f.tick(db)
            self.assertTrue(f.dispatch_deferred_action(db,data))
            f.tick(db)
            snapshot = file_properties.read_workflow_metadata_context(db,"fixture")
            self.assertEqual(snapshot["original"], {"Title":"Handler","Accuracy":1.23456789012345})
            self.assertEqual(snapshot["current"], snapshot["original"])
            self.assertTrue(snapshot["same"])
            self.assertEqual(db.execute("SELECT status FROM failure_runs").fetchone(), ("Complete",))

    def test_runner_scratch_is_retained_until_failure_handler_finishes(self):
        from contextlib import ExitStack
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from uuid import uuid4

        import agent_workspace
        import native_javascript

        with TemporaryDirectory() as temporary, sqlite3.connect(":memory:") as db:
            self.addCleanup(db.close)
            parent = Path(temporary).resolve()
            worker = parent / "worker"
            (worker / "nested").mkdir(parents=True)
            (worker / "empty").mkdir()
            (worker / "nested" / "artifact.bin").write_bytes(b"Retained worker bytes")
            data = parent / "server"
            folder = data / "fixture"
            folder.mkdir(parents=True)
            db.executescript("CREATE TABLE jobs(id,stage,flow,name,status);CREATE TABLE events(job,message);")
            f.setup(db)
            db.execute("INSERT INTO failure_runs(job,handler,steps) VALUES ('fixture','Current','[]')")
            context = native_javascript.runner_context(str(uuid4()), worker)
            with agent_workspace.snapshot_script_scratch(worker) as archive, ExitStack() as guard:
                scratch = agent_workspace.stage_script_scratch(guard, folder, archive)
                f.bind_script_context(db, "fixture", context, staged=scratch)
            delivered = f.script_scratch_path(folder, context)
            f.clean_script_scratch(db, data)
            self.assertEqual((delivered / "temp" / "nested" / "artifact.bin").read_bytes(), b"Retained worker bytes")
            self.assertTrue((delivered / "temp" / "empty").is_dir())
            self.assertEqual(db.execute("SELECT scratch_owned FROM failure_runs").fetchone(), (1,))
            db.execute("UPDATE failure_runs SET status='Complete'")
            f.clean_script_scratch(db, data)
            self.assertFalse(delivered.exists())
            self.assertEqual(db.execute("SELECT scratch_owned FROM failure_runs").fetchone(), (0,))

            db.execute("UPDATE failure_runs SET status='Pending'")
            cwd = parent / "worker-cwd"
            (cwd / "relative").mkdir(parents=True)
            (cwd / "relative" / "result.bin").write_bytes(b"Retained relative result")
            with agent_workspace.snapshot_script_scratch(worker, cwd) as archive, ExitStack() as guard:
                scratch = agent_workspace.stage_script_scratch(guard, folder, archive)
                f.bind_script_context(db, "fixture", context, staged=scratch)
            self.assertEqual((delivered / "cwd" / "relative" / "result.bin").read_bytes(), b"Retained relative result")
            self.assertFalse((delivered / "temp" / "relative").exists())
            self.assertEqual((delivered / "temp" / "nested" / "artifact.bin").read_bytes(), b"Retained worker bytes")
            db.execute("DELETE FROM failure_runs WHERE job='fixture' AND status='Pending'")
            self.assertTrue(delivered.is_dir())
            f.clean_script_scratch(db, data)
            self.assertFalse(delivered.exists())
            self.assertEqual(db.execute("SELECT COUNT(*) FROM retired_failure_scratch").fetchone(), (0,))

    def test_completed_runner_context_binds_only_to_the_pending_failure(self):
        from json import loads
        from pathlib import Path
        from uuid import uuid4

        import native_javascript

        with sqlite3.connect(":memory:") as db:
            self.addCleanup(db.close)
            db.executescript("CREATE TABLE jobs(id,stage,flow,name,status);CREATE TABLE events(job,message);")
            f.setup(db)
            db.execute("""INSERT INTO failure_runs(job,handler,steps,status)
                          VALUES ('fixture','Previous','[]','Complete'),('fixture','Current','[]','Pending')""")
            context = native_javascript.runner_context(str(uuid4()), Path.cwd(), "/media", "asset.txt")
            f.bind_script_context(db, "fixture", {**context, "TempPath": "/wrong/path"})
            self.assertEqual(db.execute("SELECT runner_context FROM failure_runs").fetchall(), [(None,), (None,)])
            f.bind_script_context(db, "fixture", context)
            first, second = db.execute("SELECT runner_context FROM failure_runs ORDER BY id").fetchall()
            self.assertEqual(first, (None,))
            self.assertEqual(loads(second[0]), context)

    def test_native_web_request_round_trip_and_all_routes(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from threading import Thread
        from interchange import LOG, SLEEP
        from native_web_request import KIND

        calls = []
        class Receiver(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"])).decode()
                calls.append((self.path, self.headers["X-Failed"], body))
                if self.path == "/disconnect":
                    self.close_connection = True
                    return
                status = 422 if self.path == "/rejected" else 200
                data = b'{"number":1.2345678901234,"list":[1]}'
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        receiver = ThreadingHTTPServer(("127.0.0.1",0),Receiver)
        Thread(target=receiver.serve_forever,daemon=True).start()
        self.addCleanup(receiver.server_close)
        self.addCleanup(receiver.shutdown)
        doc = {
            "kind": "failure","name":"On failure","id":"d0df53c5-ba2a-492f-b5e9-1acfdd9d0d21",
            "steps":[
                {"id":"start","element":"flow.failure_input",
                 "links":[{"input":1,"output":1,"target":"request"}]},
                {"id":"request","element":KIND,"type":"notify","inputs":1,"outputs":2,
                 "settings":{"url":f"http://127.0.0.1:{receiver.server_port}/{{file.stem}}",
                          "method":"POST","content_type":"text/plain","response_variable":"received",
                          "body":"{FlowName}|{FailureReason}",
                          "headers":[{"Key":"X-Failed","Value":"{FailedElement}"}]},
                 "links":[{"input":1,"output":1,"target":"delay"},
                                      {"input":1,"output":2,"target":"rejected"}],
                 "error_link":{"input":1,"output":-1,"target":"error"}},
                {"id":"delay","element":SLEEP,"settings":{"milliseconds":1},
                 "links":[{"input":1,"output":1,"target":"sent"}]},
                {"id":"sent","element":LOG,"settings":{"log_type":2,
                 "message":"Sent {web.status_code} {received.number} {received.list}"}},
                {"id":"rejected","element":LOG,"settings":{"log_type":2,"message":"Rejected {web.status_code}"}},
                {"id":"error","element":LOG,"settings":{"log_type":2,"message":"Offline {web.status_code}"}},
            ],
        }
        with sqlite3.connect(":memory:") as db:
            self.addCleanup(db.close)
            db.executescript("CREATE TABLE jobs(id,stage,flow,name,status);CREATE TABLE events(job,message);")
            f.setup(db)
            f.configure(db,{"action":"import","document":doc})
            db.commit()
            handler = f.snapshot(db)["flows"][0]
            self.assertEqual(f.native.export_handler(db,handler["id"]),doc)
            f.configure(db,{"action":"default","id":handler["id"]})
            for name in ("sent","rejected","disconnect","abandoned"):
                db.execute("INSERT INTO jobs VALUES(?,'Transcode','Movie',?,'Running')",(name,name+".txt"))
            db.execute("UPDATE jobs SET status='Failed',stage='transcoder failed'")
            db.commit()

            f.tick(db)
            self.assertEqual(calls,[])
            with db:
                db.execute("UPDATE failure_runs SET status='Request sending' WHERE job='abandoned'")
                db.execute("UPDATE failure_sleeps SET wake=0 WHERE run=(SELECT id FROM failure_runs WHERE job='abandoned')")
            for _ in range(4):
                self.assertTrue(f.dispatch_deferred_action(db,None))
            self.assertFalse(f.dispatch_deferred_action(db,None))
            f.tick(db)
            with db:
                db.execute("UPDATE failure_sleeps SET wake=0")
            f.tick(db)
            self.assertEqual(sorted(calls),[(path,"Transcode","Movie|transcoder failed")
                                           for path in ("/disconnect","/rejected","/sent")])
            self.assertEqual(dict(db.execute("SELECT job,message FROM events WHERE message LIKE 'On failure · Info: %'")),{
                "sent":"On failure · Info: Sent 200 1.2345678901234 [1]",
                "rejected":"On failure · Info: Rejected 422",
                "disconnect":"On failure · Info: Offline",
                "abandoned":"On failure · Info: Offline",
            })
            self.assertEqual(db.execute("SELECT DISTINCT status FROM failure_runs").fetchall(),[("Complete",)])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM failure_sleeps").fetchone(),(0,))
            self.assertEqual(db.execute("SELECT DISTINCT status FROM jobs").fetchall(),[("Failed",)])

    def test_inline_function_uses_native_outputs_and_preserves_variables_after_error(self):
        from pathlib import Path
        import shutil
        from tempfile import TemporaryDirectory

        import native_javascript
        import task_scripts
        from interchange import LOG, SLEEP

        if not shutil.which("node"):
            self.skipTest("Requires the JavaScript engine")
        with TemporaryDirectory() as folder, sqlite3.connect(":memory:") as db:
            self.addCleanup(db.close)
            data = Path(folder)
            db.executescript("CREATE TABLE jobs(id,stage,flow,name,status);CREATE TABLE events(job,message);")
            task_scripts.setup(db)
            f.setup(db)
            parts = [
                {"id":"start","element":"flow.failure_input"},
                {"id":"function","element":native_javascript.INLINE,"type":"process","settings":{
                    "outputs":2,"code":"""
vars.set("result.score", 1.2345678901234);
vars.set("result.samples", [1, 2]);
vars.set("result.file", vars.get("file.name"));
if (vars.get("file.name") === 'error.txt') throw new Error('broken fixture');
if (vars.get("file.name") === 'zero.txt') return 0;
return 2.9;
"""}},
                {"id":"delay","element":SLEEP,"settings":{"milliseconds":1}},
                {"id":"log","element":LOG,"settings":{"log_type":2,
                 "message":"{result.file} {result.score} {result.samples} {file.original.size}"}},
            ]
            entries = ((0, 1, "function"),(1, 2, "delay"),(2, 1, "log"))
            for part, port, target in entries:
                parts[part].setdefault("links",[]).append({"input":1,"output":port,"target":target})
            parts[1]["error_link"] = {"input":1,"output":-1,"target":"log"}
            document = {"id":"d0df53c5-ba2a-492f-b5e9-1acfdd9d0d21","name":"Function fixture","kind": "failure","steps":parts}
            f.configure(db,{"action":"import","document":document})
            db.commit()
            handler = f.snapshot(db)["flows"][0]
            self.assertEqual(f.native.export_handler(db,handler["id"]),document)
            f.configure(db,{"action":"default","id":handler["id"]})
            for name in ("branch","error","zero"):
                (data/name).mkdir()
                (data/name/"input").write_bytes(b"file bytes")
                db.execute("INSERT INTO jobs VALUES(?,'FailFlow','Test flow',?,'Running')",(name,name+".txt"))
            db.execute("UPDATE jobs SET status='Failed',stage='independent failure'")
            db.commit()

            f.tick(db)
            for _ in range(3):
                self.assertTrue(f.dispatch_deferred_action(db,data))
            self.assertFalse(f.dispatch_deferred_action(db,data))
            f.tick(db)
            with db:
                db.execute("UPDATE failure_sleeps SET wake=0")
            f.tick(db)
            self.assertEqual(dict(db.execute(
                "SELECT job,message FROM events WHERE message LIKE 'Function fixture · Info: %'")),{
                    "branch":"Function fixture · Info: branch.txt 1.2345678901234 [1,2] 10",
                    "error":"Function fixture · Info: error.txt 1.2345678901234 [1,2] 10",
            })
            self.assertEqual(db.execute("SELECT DISTINCT status FROM failure_runs").fetchall(),[("Complete",)])
            self.assertEqual(db.execute("SELECT DISTINCT status,stage FROM jobs").fetchall(),
                             [("Failed","independent failure")])

    def test_named_failure_script_keeps_its_state_through_a_rename_and_sleep(self):
        from pathlib import Path
        import shutil
        from tempfile import TemporaryDirectory

        import task_scripts
        from interchange import LOG, SLEEP

        if not shutil.which("node"):
            self.skipTest("Requires the JavaScript engine")
        with TemporaryDirectory() as folder, sqlite3.connect(":memory:") as db:
            self.addCleanup(db.close)
            data = Path(folder)
            db.executescript("CREATE TABLE jobs(id,stage,flow,name,status);CREATE TABLE events(job,message);")
            task_scripts.setup(db)
            f.setup(db)
            model = {"type":0,"name":"Branch scorer",
                     "code":"function Script(Suffix){vars.set('result', 'old/'+Suffix); return 2;}",
                     "parameters":[{"name":"Suffix","type":0}],"outputs":[{"value":"No"},{"value":"Yes"}]}
            script = task_scripts.save(db,model)
            identifier = "d0df53c5-ba2a-492f-b5e9-1acfdd9d0d21"
            part_id = "a2f5c7d9-9ff9-49fb-ac5a-7d1dff2edc98"
            document = {"id":identifier,"name":"Script failure","kind": "failure","steps":[
                {"id":"start","element":"flow.failure_input",
                 "links":[{"input":1,"output":1,"target":"delay"}]},
                {"id":"delay","element":SLEEP,"settings":{"milliseconds":60000},
                 "links":[{"input":1,"output":1,"target":part_id}]},
                {"id":part_id,"element":"Script:Branch scorer","type":"script","outputs":2,
                 "settings":{"Suffix":"{FailedElement}"},
                 "links":[{"input":1,"output":2,"target":"log"}]},
                {"id":"log","element":LOG,"settings":{"log_type":2,"message":"script value {result}"}},
            ]}
            f.configure(db,{"action":"import","document":document})
            db.commit()
            handler = f.snapshot(db)["flows"][0]["id"]
            f.configure(db,{"action":"default","id":handler})
            for name in ("one","two"):
                (data/name).mkdir()
                (data/name/"input").write_bytes(b"fixture bytes")
            db.execute("INSERT INTO jobs VALUES('one','First','Fixture','one.txt','Running')")
            db.execute("UPDATE jobs SET status='Failed',stage='failure' WHERE id='one'")
            db.commit()
            f.tick(db)
            with self.assertRaisesRegex(ValueError,"still uses"):
                task_scripts.delete(db,[script["uid"]],("admin","admin"),"local")
            updated = task_scripts.save(db,{**model,"uid":script["uid"],"name":"Renamed scorer",
                 "code":"function Script(Suffix){vars.set('result', 'new/'+Suffix); return 2;}"})
            self.assertEqual(updated["usedBy"],[{"uid":identifier,"name":"Script failure",
                                                "type":"Noctiflux.Shared.Models.Flow"}])
            saved = f.native.export_handler(db,handler)
            self.assertEqual((saved["steps"][2]["id"], saved["steps"][2]["element"]),
                             (part_id,"Script:Renamed scorer"))
            db.execute("INSERT INTO jobs VALUES('two','Second','Fixture','two.txt','Running')")
            db.execute("UPDATE jobs SET status='Failed',stage='failure' WHERE id='two'")
            db.commit()
            f.tick(db)
            with db:
                db.execute("UPDATE failure_sleeps SET wake=0")
            f.tick(db)
            for _ in range(2):
                self.assertTrue(f.dispatch_deferred_action(db,data))
            self.assertFalse(f.dispatch_deferred_action(db,data))
            f.tick(db)
            self.assertEqual(dict(db.execute("SELECT job,message FROM events WHERE message LIKE '%script value%'")),{
                "one":"Script failure · Info: script value old/First",
                "two":"Script failure · Info: script value new/Second",
            })

    def test_default_snapshot_and_single_execution(self):
        db=sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript("CREATE TABLE jobs(id,stage,flow,name,status);CREATE TABLE events(job,message);")
        f.setup(db)
        f.configure(db,{"name":"first","default":True,"steps":[{"action":"Notify","message":"{FailedElement}/{Filename}"}]})
        db.commit()
        db.execute("INSERT INTO jobs VALUES('a','Encoder','Video','film','Running')")
        db.execute("UPDATE jobs SET status='Failed',stage='no video'")
        db.commit()
        f.configure(db,{"name":"second","default":True,"steps":[{"action":"Log","message":"{FlowName}: {FailureReason}"}]})
        db.commit()
        f.tick(db);f.tick(db)
        self.assertEqual(db.execute("SELECT message FROM notifications").fetchall(),[('Encoder/film',)])
        self.assertEqual(db.execute("SELECT handler,status FROM failure_runs").fetchall(),[('first','Complete')])
        self.assertEqual(db.execute("SELECT count(*) FROM failure_flows WHERE is_default=1").fetchone()[0],1)
        with self.assertRaises(ValueError): f.validate([dict(action='Notify',message='{FlowName.__class__}')])

    def test_delete_default_retains_pending_execution_and_allows_reimport(self):
        from interchange import LOG
        with sqlite3.connect(":memory:") as db:
            self.addCleanup(db.close)
            db.executescript("CREATE TABLE jobs(id,stage,flow,name,status);CREATE TABLE events(job,message);")
            f.setup(db)
            doc = {"id":"83501700-ade9-45f9-a561-38d75d91f687","name":"Dispatch","kind":"failure",
                   "steps":[{"id":"in","element":"flow.failure_input",
                             "links":[{"input":1,"output":1,"target":"log"}]},
                            {"id":"log","element":LOG,"settings":{"message":"failed","log_type":2}}]}
            f.configure(db,{"action":"import","document":doc})
            db.commit()
            handler = f.snapshot(db)["flows"][0]["id"]
            f.configure(db,{"action":"default","id":handler})
            db.execute("INSERT INTO jobs VALUES('a','Encoder','Video','film','Running')")
            db.execute("UPDATE jobs SET status='Failed'")
            db.commit()
            f.configure(db,{"action":"delete","id":handler})
            db.commit()
            f.tick(db)
            self.assertEqual(db.execute("SELECT handler,status FROM failure_runs").fetchall(),[("Dispatch","Complete")])
            self.assertEqual(f.snapshot(db)["flows"],[])
            self.assertEqual(f.configure(db,{"action":"import","document":doc}),"failure handler")
            self.assertFalse(f.snapshot(db)["flows"][0]["is_default"])

    def test_long_imported_handler_can_be_enabled_and_executed(self):
        from interchange import LOG
        with sqlite3.connect(":memory:") as db:
            self.addCleanup(db.close)
            db.executescript("CREATE TABLE jobs(id,stage,flow,name,status);CREATE TABLE events(job,message);")
            f.setup(db)
            parts = [{"id":"entry","element":"flow.failure_input"}]
            for number in range(40):
                uid = str(number)
                parts[-1]["links"] = [{"input":1,"output":1,"target":uid}]
                parts.append({"id":uid,"element":LOG,"settings":{"log_type":2,"message":uid}})
            f.configure(db,{"action":"import","document":{"kind": "failure","name":"Long handler",
                        "id":"d0df53c5-ba2a-492f-b5e9-1acfdd9d0d21","steps":parts}})
            db.commit()
            handler = f.snapshot(db)["flows"][0]
            f.configure(db,dict(handler,default=True))
            db.execute("INSERT INTO jobs VALUES('job','step','flow','file','Running')")
            db.execute("UPDATE jobs SET status='Failed'")
            db.commit()
            f.tick(db)
            self.assertEqual([row[0] for row in db.execute("SELECT message FROM events ORDER BY rowid")],
                             [f"Long handler · Info: {i}" for i in range(40)])

    def test_file_extension_routes_failed_jobs(self):
        from interchange import EXTENSION, LOG
        with sqlite3.connect(":memory:") as db:
            self.addCleanup(db.close)
            db.executescript("CREATE TABLE jobs(id,stage,flow,name,status);CREATE TABLE events(job,message);")
            f.setup(db)
            parts = [{"id":"entry","element":"flow.failure_input"},
                     {"id":"check","element":EXTENSION,"settings":{"extensions":[".mkv"]}},
                     {"id":"match","element":LOG,"settings":{"log_type":2,"message":"matched"}},
                     {"id":"other","element":LOG,"settings":{"log_type":2,"message":"other"}}]
            for index,port,target in [(0,1,"check"),(1,1,"match"),(1,2,"other")]:
                parts[index].setdefault("links",[]).append({"input":1,"output":port,"target":target})
            steps = f.native.compile_handler({"kind": "failure","steps":parts})
            f.configure(db,{"name":"Extensions","steps":steps,"default":True})
            for filename in ("video.MKV","audio.flac"):
                db.execute("INSERT INTO jobs VALUES(?, 'step','flow',?,'Running')",(filename,filename))
            db.execute("UPDATE jobs SET status='Failed'")
            db.commit()
            f.tick(db)
            self.assertEqual(dict(db.execute("SELECT job,message FROM events")),
                             {"video.MKV":"Extensions · Info: matched","audio.flac":"Extensions · Info: other"})

    def test_terminal_actions_end_only_the_failure_handler(self):
        from interchange import COMPLETE, EXTENSION, FAIL
        with sqlite3.connect(":memory:") as db:
            self.addCleanup(db.close)
            db.executescript("CREATE TABLE jobs(id,stage,flow,name,status);CREATE TABLE events(job,message);")
            f.setup(db)
            parts = [{"id":"start","element":"flow.failure_input"},
                     {"id":"branch","element":EXTENSION,"settings":{"extensions":[".txt"]}},
                     {"id":"end","element":COMPLETE},
                     {"id":"fail","element":FAIL,"settings":{"reason":"handler stopped on {file.name}"}}]
            for index,port,target in [(0,1,"branch"),(1,1,"end"),(1,2,"fail")]:
                parts[index].setdefault("links",[]).append({"input":1,"output":port,"target":target})
            steps = f.native.compile_handler({"kind": "failure","steps":parts})
            f.configure(db,{"name":"Recovery","steps":steps,"default":True})
            for name in ("one.txt","two.wav"):
                db.execute("INSERT INTO jobs VALUES(?, 'node','flow',?,'Running')",(name,name))
            db.execute("UPDATE jobs SET status='Failed',stage='original error'")
            db.commit()
            f.tick(db)
            self.assertEqual(dict(db.execute("SELECT job,status FROM failure_runs")),
                             {"one.txt":"Complete","two.wav":"Failed"})
            self.assertEqual(db.execute("SELECT DISTINCT status,stage FROM jobs").fetchall(),
                             [("Failed","original error")])
            self.assertEqual(db.execute("SELECT job,message FROM events").fetchall(),
                             [("two.wav","Recovery · Info: Failing flow: handler stopped on two.wav"),
                              ("two.wav","Recovery · handler stopped on {file.name}")])

    def test_export_rewired_handler_preserves_node_identity_and_routes(self):
        from interchange import EXTENSION, LOG
        with sqlite3.connect(":memory:") as db:
            self.addCleanup(db.close)
            db.executescript("CREATE TABLE jobs(id,stage,flow,name,status);CREATE TABLE events(job,message);")
            f.setup(db)
            parts = [{"id":"entry","element":"flow.failure_input"},
                     {"id":"check","element":EXTENSION,"settings":{"extensions":[".txt"]}},
                     {"id":"a","element":LOG,"settings":{"log_type":2,"message":"A"}},
                     {"id":"b","element":LOG,"settings":{"log_type":2,"message":"B"}}]
            for index,port,target in [(0,1,"check"),(1,1,"a"),(1,2,"b")]:
                parts[index].setdefault("links",[]).append({"input":1,"output":port,"target":target})
            doc = {"name":"Branch test","id":"d0df53c5-ba2a-492f-b5e9-1acfdd9d0d21","kind": "failure","steps":parts}
            f.configure(db,{"action":"import","document":doc})
            db.commit()
            handler = f.snapshot(db)["flows"][0]
            routes = handler["steps"][0]["routes"]
            routes["1"],routes["2"] = routes["2"],routes["1"]
            f.configure(db,dict(handler,default=True))
            exported = f.native.export_handler(db,handler["id"])
            self.assertEqual(exported["steps"][1]["links"][0]["target"],"b")
            db.commit()
            f.configure(db,dict(handler,steps=f.native.compile_handler(exported),default=True))
            for filename in ("one.txt","two.wav"):
                db.execute("INSERT INTO jobs VALUES(?, 'step','flow',?,'Running')",(filename,filename))
            db.execute("UPDATE jobs SET status='Failed'")
            db.commit()
            f.tick(db)
            self.assertEqual(dict(db.execute("SELECT job,message FROM events")),
                             {"one.txt":"Branch test · Info: B","two.wav":"Branch test · Info: A"})

    def test_pattern_matching_leaves_the_database_writable(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from interchange import PATTERN_MATCH

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/"queue.sqlite"

            def match(model, variables, name, log):
                with contextlib.closing(sqlite3.connect(path,timeout=0)) as writer, writer:
                    writer.execute("INSERT INTO jobs VALUES('other','','flow','other.txt','Queued')")
                self.assertEqual((model,variables,name),({"pattern":"a+"},{"file.path":"aaa.txt"},"aaa.txt"))
                if fails:
                    log("Pattern error: broken")
                    raise ValueError("Pattern error: broken")
                variables["PatternMatch"] = "aaa"
                return 1

            with contextlib.closing(sqlite3.connect(path)) as db, patch("graph.pattern_match",side_effect=match):
                db.executescript("CREATE TABLE jobs(id,stage,flow,name,status);CREATE TABLE events(job,message);")
                f.setup(db)
                f.configure(db,{"name":"Pattern","default":True,"steps":[
                    {"action":"NativeCondition","kind":PATTERN_MATCH,"model":{"pattern":"a+"}},
                    {"action":"NativeLog","kind":LOG,"model":{"log_type":2,"message":"{PatternMatch}"}}]})
                for job, fails, status, messages in (
                        ("good",False,"Complete",["Pattern · Info: aaa"]),
                        ("bad",True,"Failed",["Pattern · Pattern error: broken"]*2)):
                    db.execute("INSERT INTO jobs VALUES(?,'step','flow','aaa.txt','Running')",(job,))
                    db.execute("UPDATE jobs SET status='Failed' WHERE id=?",(job,))
                    db.commit()
                    f.tick(db)
                    f.tick(db)
                    self.assertEqual(db.execute("SELECT status FROM failure_runs WHERE job=?",(job,)).fetchone(),(status,))
                    self.assertEqual([row[0] for row in db.execute("SELECT message FROM events WHERE job=?",(job,))],messages)

    def test_preview_render_allows_queue_writes_and_resumes_once(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from interchange import LOG_IMAGE
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/"queue.sqlite"
            with sqlite3.connect(path) as db:
                self.addCleanup(db.close)
                db.executescript("CREATE TABLE jobs(id,stage,flow,name,status);CREATE TABLE events(job,message);")
                f.setup(db)
                f.configure(db,{"name":"Preview","default":True,"steps":[
                    {"action":"Log","message":"Started"},
                    {"action":"NativeCondition","kind":LOG_IMAGE,"model":{"image_file":"{file.path}"}},
                    {"action":"Log","message":"Finished"}]})
                db.execute("INSERT INTO jobs VALUES('image','step','flow','image.png','Running')")
                db.execute("UPDATE jobs SET status='Failed'")
                db.commit()
                f.tick(db)
                self.assertEqual(db.execute("SELECT status FROM failure_runs").fetchone(),("Rendering",))
            db.close()
            def render(*args):
                with sqlite3.connect(path,timeout=0) as writer:
                    writer.execute("INSERT INTO jobs VALUES('other','','flow','other.png','Queued')")
                writer.close()
                return 1,["data:image/jpeg;base64,AA==:640x480"]
            with sqlite3.connect(path) as resumed, patch("graph.image_log_entries",side_effect=render) as encoder:
                self.addCleanup(resumed.close)
                f.tick(resumed)
                f.tick(resumed)
                encoder.assert_called_once()
                self.assertEqual(resumed.execute("SELECT status FROM failure_runs").fetchone(),("Complete",))
                self.assertEqual(resumed.execute("SELECT message FROM events ORDER BY rowid").fetchall(),
                                 [("Preview · Started",),("data:image/jpeg;base64,AA==:640x480 [Preview]",),
                                  ("Preview · Finished",)])
