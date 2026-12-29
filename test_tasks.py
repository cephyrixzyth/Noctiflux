import json
import sqlite3
import unittest
from datetime import datetime,timezone
from uuid import uuid4

import agent_workflow_services
import task_diagnostics
import task_scripts
import tasks


class SystemTaskTests(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE jobs(id TEXT PRIMARY KEY, status TEXT);
            CREATE TABLE settings(id INTEGER PRIMARY KEY, paused INTEGER);
            CREATE TABLE libraries(id INTEGER PRIMARY KEY, last_scan REAL, revision INTEGER);
            INSERT INTO settings VALUES(1,0);
            INSERT INTO libraries VALUES(1,120,1);
        """)
        tasks.setup(self.db)

    def test_cron_text_runs_once_for_each_fitting_minute_even_after_a_delay(self):
        config = tasks.schedule({"timezone": "Europe/Berlin", "cron": " 30  3 * * 1-5 "})
        self.assertEqual(config, {"timezone": "Europe/Berlin", "cron": "30 3 * * 1-5"})
        for wrong in ({"timezone": "Europe/Berlin", "cron": "61 3 * * *"}, {"timezone": "Nowhere", "cron": "* * * * *"}):
            with self.assertRaises(ValueError):
                tasks.schedule(wrong)

        def at(day, hour, minute, since=None):
            return tasks.active_slot(config, datetime(2026, 6, day, hour, minute, 20, tzinfo=timezone.utc), since)
        self.assertEqual(at(1, 1, 30), "2026-06-01 03:30 Europe/Berlin")  # A Monday, in summer time.
        self.assertIsNone(at(1, 1, 31))
        self.assertIsNone(at(6, 1, 30))
        self.assertEqual(at(1, 1, 34, datetime(2026, 6, 1, 1, 29, 50, tzinfo=timezone.utc)), "2026-06-01 03:30 Europe/Berlin")
        self.assertIsNone(at(1, 1, 34, datetime(2026, 6, 1, 1, 30, 50, tzinfo=timezone.utc)))

    def test_delayed_early_events_do_not_include_completion_fields(self):
        from contextlib import closing
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch

        import app
        import file_properties
        import reporting

        with TemporaryDirectory() as folder, patch.object(app, "DATA", Path(folder) / "data"):
            app.setup()
            job = uuid4().hex
            added = ("File added", "Queued")
            processing = ("File processing", "Running")

            def file_for(phase):
                cause, status = phase
                return tasks.script_variables(con, job, cause, app.DATA, status)["file"]

            with closing(app.db()) as con, con:
                con.execute("INSERT INTO jobs(id,name,status) VALUES(?,'sample.txt','Queued')", (job,))
                con.execute("UPDATE report_jobs SET queued='2027-01-02 01:00:00',input_bytes=16 WHERE job=?", (job,))
                admitted = file_for(added)
                con.execute("UPDATE jobs SET status='Running' WHERE id=?", (job,))
                con.execute("UPDATE report_jobs SET started='2027-01-02 01:01:00',agent='Worker' WHERE job=?", (job,))
                started = file_for(processing)
                con.execute("UPDATE jobs SET status='Complete' WHERE id=?", (job,))
                con.execute("UPDATE report_jobs SET finished='2027-01-02 01:02:00',output_bytes=8 WHERE job=?", (job,))
                file_properties.store_workflow_metadata(con, job, {"Video Codec":"h264"}, {"Video Codec":"hevc"})
                reporting.record_result(con, job, "part", 1, 0, 100000, "Fixture.Step", "Fixture Step")

                phase_fields = ("status","original_bytes","final_bytes","started","finished","seconds",
                                "failure","worker","output_path","steps","metadata","source_missing","modified")
                for state, phase in ((admitted,added),(started,processing)):
                    delayed = file_for(phase)
                    self.assertEqual({field:delayed[field] for field in phase_fields},
                                     {field:state[field] for field in phase_fields})
                completed = file_for(("File processed","Complete"))
                self.assertEqual(completed["final_bytes"],8)
                self.assertEqual(completed["metadata"]["final"],{"Video Codec":"hevc"})
                self.assertEqual(completed["steps"][0]["name"],"Fixture Step")
                con.execute("UPDATE report_jobs SET agent='Local' WHERE job=?", (job,))
                processed = tasks.script_variables(con, job, "File processed", app.DATA, "Cancelled")
                failure = tasks.script_variables(con, job, "File process failure", app.DATA, "Cancelled")
                self.assertEqual(processed["file"], failure["file"])
                cancelled = failure["file"]
                self.assertEqual(cancelled["status"], "failed")
                self.assertEqual(cancelled["failure"], "Aborted by user")
                self.assertEqual(cancelled["output_path"], cancelled["path"])
                self.assertEqual(processed["output_path"], cancelled["path"])
                self.assertNotIn("output_path", failure)

    def save(self,trigger,action,**extra):
        with self.db:
            tasks.save(self.db,dict(name=trigger,trigger=trigger,action=action,**extra))

    def test_restart_and_schedule_dedup(self):
        self.save('Schedule','Rescan library',library=1,
                  schedule=dict(timezone='America/Chicago',days=[0],times=['09:15']))
        now=datetime(2026,11,16,15,17,tzinfo=timezone.utc)
        self.assertTrue(tasks.tick(self.db,now))
        tasks.setup(self.db)
        self.assertFalse(tasks.tick(self.db,now))
        self.assertEqual(self.db.execute('SELECT last_scan,revision FROM libraries').fetchone(),(0,2))
        self.assertEqual(len(tasks.snapshot(self.db)['runs']),1)

    def test_background_global_collision_consumes_only_its_scheduled_slot(self):
        from contextlib import closing
        from datetime import timedelta
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch

        import app
        import public_api
        import public_tasks

        with TemporaryDirectory() as folder, patch.object(app, "DATA", Path(folder) / "data"):
            app.setup()
            with closing(app.db()) as con:
                with con:
                    primary = public_api.save_object(con, "variable", {"name": "GlobalTaskValue", "value": "primary"})
                    secondary = public_api.save_object(con, "variable", {"name": "OtherTaskValue", "value": "survivor"})
                    con.execute("""UPDATE public_objects SET name_key='globaltaskvalue',
                                document=json_set(document,'$.name','GlobalTaskValue')
                                WHERE kind='variable' AND uid=?""", (secondary["uid"],))
                    script = task_scripts.save(con, {"name": "Background task",
                        "code": "return vars.get('GlobalTaskValue') === 'survivor' ? 17 : 4;"})
                    scheduled = tasks.save(con, {"name": "Quarterly", "trigger": "Schedule", "action": "Run script",
                        "script": script["uid"], "schedule": {"quarters": "1" * 672}})
                    added = tasks.save(con, {"name": "File event", "trigger": "File added",
                        "action": "Run script", "script": script["uid"]})
                    con.execute("INSERT INTO jobs(id,name,status) VALUES(?,'collision.txt','Queued')", (uuid4().hex,))

                now = datetime(2026, 11, 24, 23, 15, tzinfo=timezone.utc)
                self.assertFalse(tasks.tick(con, now))
                self.assertEqual(tasks.snapshot(con)["runs"], [])
                self.assertEqual(public_tasks.history(con, scheduled)[1], [])
                self.assertEqual(public_tasks.history(con, added)[1], [])
                self.assertEqual(con.execute("SELECT task,status FROM task_runs").fetchall(),
                                 [(scheduled, "Suppressed")])

                public_api.delete_objects(con, "variable", [primary["uid"]])
                self.assertFalse(tasks.tick(con, now + timedelta(minutes=1)))
                with con:
                    con.execute("INSERT INTO jobs(id,name,status) VALUES(?,'recovery.txt','Queued')", (uuid4().hex,))
                self.assertTrue(tasks.tick(con, now + timedelta(minutes=2)))
                self.assertTrue(tasks.tick(con, now + timedelta(minutes=15)))
                for key in (added, scheduled):
                    receipt, = public_tasks.history(con, key)[1]
                    self.assertTrue(receipt["success"], receipt["log"])
                    self.assertEqual(receipt["returnValue"], 17)
                self.assertEqual(len(tasks.snapshot(con)["runs"]), 2)

    def test_event_rollback_and_transitions(self):
        self.save('File added','Pause queue')
        self.save('File process success','Resume queue')
        self.save('File processed','Rescan library',library=1)
        self.db.execute("INSERT INTO jobs VALUES('aborted','Queued')")
        self.db.rollback()
        self.assertFalse(tasks.tick(self.db))
        with self.db:self.db.execute("INSERT INTO jobs VALUES('real','Queued')")
        self.assertTrue(tasks.tick(self.db))
        self.assertEqual(self.db.execute('SELECT paused FROM settings').fetchone()[0],1)
        with self.db:
            self.db.execute("UPDATE jobs SET status='Complete'")
            self.db.execute("UPDATE jobs SET status='Complete'")
            self.db.execute("DELETE FROM libraries WHERE id=1")
        tasks.tick(self.db)
        self.assertEqual(self.db.execute('SELECT paused FROM settings').fetchone()[0],0)
        self.assertEqual([r['status'] for r in tasks.snapshot(self.db)['runs']],['Failed','Complete','Complete'])

    def test_only_active_cancellations_dispatch_terminal_file_tasks(self):
        self.save('File processed','Rescan library',library=1)
        self.save('File process success','Resume queue')
        self.save('File process failure','Pause queue')
        with self.db:
            self.db.executemany("INSERT INTO jobs VALUES(?,?)", (
                ('queued', 'Queued'), ('local', 'Running'), ('remote', 'Running'), ('history', 'Cancelled')))
            self.db.execute("UPDATE jobs SET status='Stopping' WHERE id='local'")
            self.assertEqual(self.db.execute("SELECT count(*) FROM task_runs").fetchone(), (0,))
            self.db.execute("UPDATE jobs SET status='Cancelled'")
            self.db.execute("UPDATE jobs SET status='Cancelled'")
        self.assertEqual(self.db.execute("SELECT job,cause,job_status FROM task_runs ORDER BY job,cause").fetchall(), [
            (job, cause, 'Cancelled') for job in ('local', 'remote')
            for cause in ('File process failure', 'File processed')])

    def test_invalid_or_disabled(self):
        with self.assertRaises(ValueError):
            self.save('Schedule','Resume queue',schedule=dict(timezone='UTC',days=[1],times=['12:01']))
        self.save('File added','Pause queue',enabled=False)
        with self.db:self.db.execute("INSERT INTO jobs VALUES('test','Queued')")
        self.assertFalse(tasks.tick(self.db))

    def test_server_quarter_schedule_survives_state_changes_and_runs_once(self):
        slots = list("0" * 672)
        slots[1] = slots[223] = slots[671] = "1"
        schedule = {"quarters": "".join(slots)}
        self.save("Schedule", "Rescan library", library=1, schedule=schedule, enabled=False)
        task = tasks.snapshot(self.db)["definitions"][0]
        sunday = datetime(2026, 11, 15, 0, 15).astimezone()
        self.assertFalse(tasks.tick(self.db, sunday))
        with self.db:
            tasks.save(self.db, {"id": task["id"], "toggleEnabled": True})
        self.assertTrue(tasks.tick(self.db, sunday))
        with self.db:
            self.assertIsNone(tasks.set_enabled(self.db, task["id"], True))
        self.assertFalse(tasks.tick(self.db, sunday.replace(minute=20)))
        self.assertFalse(tasks.tick(self.db, sunday.replace(minute=30)))
        self.assertTrue(tasks.tick(self.db, datetime(2026, 11, 17, 7, 45).astimezone()))
        self.assertTrue(tasks.tick(self.db, datetime(2026, 11, 21, 23, 45).astimezone()))
        state = tasks.snapshot(self.db)
        self.assertEqual(state["definitions"][0]["schedule"], schedule)
        self.assertEqual(len(state["runs"]), 3)

    def test_system_task_log_preserves_line_boundaries_and_displays_escaped_newlines(self):
        code = " \nint value = 2;\r\nlog.info('line\\nnext');  \n"
        failed = tasks.system_script_result("fixture", {"ok": False, "error": "fixture error"}, code, None)
        self.assertEqual(failed["log"], "[DBUG] Code: \n001: int value = 2;\r\n"
                                       "002: log.info('line\nnext');\n"
                                       "[ERRR] Failed executing script: fixture error")
        completed = tasks.system_script_result("fixture", {"ok": True, "taskScalar": True,
                                                          "log": [r"INFO first\nsecond\rthird"]}, code, None)
        self.assertEqual(completed["log"], "[INFO] first\nsecond\\rthird\n[INFO] Script result: True")

    def test_system_task_syntax_error_points_to_imported_module_source(self):
        if task_diagnostics.syntax_error("int value = 2;") is None:
            self.skipTest("Requires the packaged .NET task parser")
        code = "import {value} from './unused.js';\nint first = 1;\nreturn first;"
        execution = task_scripts.run_engine(code)
        self.assertFalse(execution["ok"])
        diagnostic = tasks.system_script_result("fixture", execution, code, None)
        self.assertTrue(diagnostic["log"].endswith(
            "Error while loading module: error in module 'Script': Unexpected identifier 'first' (Script:4:5)"),
            diagnostic)
        execution = task_scripts.run_engine("return MissingFixtureVariable;")
        error = tasks.system_script_result("fixture", execution, "return MissingFixtureVariable;", None)
        self.assertTrue(error["log"].endswith("MissingFixtureVariable is not defined"), error)

    def test_javascript_cache_shares_exact_values_and_keeps_writes_before_failure(self):
        key = uuid4().hex
        extra = key + "-object"
        agent_workflow_services.cache_store(key, '  ["stock",true]  ', None)
        code = r"""
          const existing = cache.get(vars.get("key"));
          cache.set(vars.get("extra"),{name:'é <>',empty:undefined,numbers:[1e-5,1e17],
                                       iso:new Date('2026-11-19T10:12:14.100Z')},2.5);
          const stored = cache.get(vars.get("extra"));
          const cyclic = {}; cyclic.self = cyclic;
          let circular;
          try { cache.set(vars.get("extra"),cyclic); }
          catch(error) { circular = error instanceof TypeError; }
          return {existing, stored, missing: cache.get("never-" + vars.get("key")), circular,
                  hidden: typeof __noctifluxCacheRequest, old: typeof CacheStore};
        """
        variables = {"key": key, "extra": extra}
        run = task_scripts.run_engine(code, variables)
        self.assertTrue(run["ok"], run)
        stored = {"name": "é <>", "numbers": [1e-5, 1e17], "iso": "2026-11-19T10:12:14.100Z"}
        self.assertEqual(run["value"], {"existing": ["stock", True], "stored": stored, "missing": None,
                                         "circular": True, "hidden": "undefined", "old": "undefined"})
        self.assertEqual(json.loads(agent_workflow_services.cache_get(extra)), stored)
        failed = task_scripts.run_engine("cache.set(vars.get('key'), 'committed before failure'); throw Error('fixture');",
                                         variables)
        self.assertFalse(failed["ok"])
        self.assertEqual(agent_workflow_services.cache_get(key), '"committed before failure"')
        agent_workflow_services.cache_store(key, "expires immediately", "00:00:00")
        self.assertIsNone(task_scripts.run_engine("return cache.get(vars.get('key'));", variables)["value"])

    def test_terminal_flow_error_cannot_commit_side_effects_from_the_guest_catch(self):
        writes = []

        def fail(message):
            self.assertEqual(message["operation"], "set-thumbnail")
            raise task_scripts.TerminalFlowScriptError("The image does not exist")

        def record(message):
            writes.append(message)

        result = task_scripts.run_engine("""
            log.info("before");
            try {
                job.set_thumbnail("absent.png");
            } catch (error) {
                log.info("catch");
                try { cache.set("fixture", "discarded"); } catch (error) {}
                try { job.set_property("fixture", "discarded"); } catch (error) {}
                while (true) {}
            }
            log.info("after");
            return 1;
        """, mode="FlowScript", retain_on_error=True, working_file_access=fail,
             cache_access=record, file_property_access=record)
        self.assertEqual(result, {"ok":False, "error":"The image does not exist", "log":["INFO before"]})
        self.assertEqual(writes, [])

    def test_flow_execute_requires_source_and_shared_approval(self):
        import json
        import os
        from pathlib import Path
        import sys
        from tempfile import TemporaryDirectory
        from unittest.mock import patch

        from native_javascript import SCRIPTS, run_flow_code
        from native_shell import digest

        command = json.dumps(sys.executable)
        code = """
            const lines = [];
            const result = job.run({command: """ + command + """, args: ["-u", "-c", "print('fixture')"],
                                    on_output: line => lines.push(line)});
            return [result, lines, result.completed, result.exit_code, typeof ExecuteArgs, typeof System];
        """
        dependency = "export const label = 'fixture';"
        variables = {SCRIPTS: {"modules": {"Shared/Label": dependency}}}
        with TemporaryDirectory() as directory, patch.dict(os.environ, NOCTIFLUX_TRUSTED_SHELL_DIR=directory):
            root = Path(directory)
            source = root / "input"
            (root / (digest(code) + ".js")).write_bytes(code.encode())
            with self.assertRaisesRegex(ValueError,"requires an identical operator-installed script and Shared modules"):
                run_flow_code(code,variables,source,source,lambda _: None)
            (root / (digest(dependency) + ".js")).write_bytes(dependency.encode())
            result = run_flow_code(code,variables,source,source,lambda _: None)
        process, lines, completed, exit_code, *old = result["value"]
        self.assertEqual(old, ["undefined", "undefined"])
        self.assertIs(completed, True)
        self.assertEqual(exit_code, 0)
        self.assertEqual(lines, ["fixture"])
        self.assertEqual(process, {"completed":True, "exit_code":0, "output":"fixture"+os.linesep, "error":""})

    def test_flow_execute_stops_worker_process_when_script_channel_closes(self):
        import sys
        from tempfile import TemporaryDirectory

        from native_shell import FlowProcesses

        with TemporaryDirectory() as directory:
            processes = FlowProcesses(directory)
            self.addCleanup(processes.close)
            request = processes.request({"action":"start", "command":sys.executable,
                                         "argumentList":["-c","import time; time.sleep(25)"]})
            child, _ = processes.running[request["id"]]
            processes.stop()
            with self.assertRaisesRegex(ValueError,"Processing cancelled"):
                processes.request({"action":"next","id":request["id"]})
            self.assertIsNotNone(child.process.poll())
            self.assertEqual(processes.running, {})

    def test_script_metadata_reference_converts_fields_and_ignores_empty_updates(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from file_properties import ACCESS
        from native_javascript import run_flow_code

        updates = []
        variables = {ACCESS: lambda action,name,value: updates.append((action,name,value))}
        code = """
            job.set_meta_reference(null, null, {title:"No id"});
            job.set_meta_reference("reference", null, {
                title:27, rating:false, season_number:"3", episode_number:4.25, type:"TV",
                release_date:new Date("2024-01-11T18:23:42.150Z"), duration:754,
                cast:[{actor:"Ada",role:"Lead",photo:"person.png"}]
            });
            job.set_meta_reference("ignored", "ignored", null);
            try {
                job.set_meta_reference("invalid", null, {duration:"00:12:34"});
                return 2;
            } catch(error) {
                return error instanceof TypeError ? 1 : 3;
            }
        """
        with TemporaryDirectory() as folder:
            path = Path(folder) / "input"
            result = run_flow_code(code,variables,path,path,lambda _: None)
        self.assertEqual(result["value"], 1)
        self.assertEqual(len(updates), 1)
        action, key, payload = updates[0]
        self.assertEqual((action,key,payload["metaId"],payload["metaIdAdditional"]),
                         ("set-meta-reference",None,"reference",""))
        metadata = payload["metadata"]
        self.assertEqual([metadata[field] for field in
                          ("title","rating","seasonNumber","episodeNumber","type","releaseDate","duration")],
                         ["27","false",3,4,1,"2024-01-11T18:23:42.150Z","00:12:34"])
        self.assertEqual(metadata["cast"], [{"actor":"Ada","role":"Lead","photo":"person.png"}])
        self.assertEqual(metadata["genres"], [])

    def test_script_statistics_preserve_writes_on_failure_and_convert_integer_values(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from file_properties import ACCESS
        from native_javascript import run_flow_code

        updates = []
        variables = {ACCESS:lambda *event: updates.append(event)}
        code = """
            job.record_statistic_running_totals("Codec", false);
            job.record_statistic_running_totals("Codec", " ");
            job.record_statistic_running_totals(null, "ignored");
            job.record_statistic_average("Duration", 3.5);
            job.record_statistic_average("Duration", "-2");
            try {
                job.record_statistic_average("Duration", null);
                return 2;
            } catch(error) {
                if (!(error instanceof TypeError)) return 3;
            }
            return job.fail("Test failure after statistics");
        """
        with TemporaryDirectory() as folder:
            source = Path(folder) / "input"
            result = run_flow_code(code,variables,source,source,lambda _: None)
        self.assertEqual((result["value"],result["failure"]),(-1,"Test failure after statistics"))
        self.assertEqual(updates,[("record-running-total","Codec","false"),
                                  ("record-average","Duration",4),
                                  ("record-average","Duration",-2)])

    def test_flow_variable_helpers_preserve_flat_and_nested_values_between_steps(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from native_javascript import run_flow_code

        variables = {}
        with TemporaryDirectory() as folder:
            path = Path(folder) / "input"
            first = run_flow_code('''
                vars.set('Tree', {Stem:"root"});
                job.update_variables({"Tree.Stem":"branch"});
                return [vars.get('Tree').Stem, job.get_variable("tree.stem")];
            ''', variables, path, path, lambda _:None)
            second = run_flow_code('''
                const before = [vars.get('Tree').Stem, job.get_variable("Tree.Stem"), job.get_variable("Tree").Stem];
                job.update_variables({"Tree.Stem":null});
                return [...before, vars.get('Tree').Stem, job.replace_variables("{Tree.Stem}")];
            ''', variables, path, path, lambda _:None)
        self.assertEqual(first["value"], ["root","branch"])
        self.assertEqual(second["value"], ["branch","branch","root",None,"root"])
        self.assertEqual(variables["Tree"]["Stem"], "root")
        self.assertNotIn("Tree.Stem", variables)

    def test_workflow_metadata_survives_serializing_a_failure_context(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from failure_flows import decode_fields, encode_fields
        from native_javascript import run_flow_code

        fields = {}
        with TemporaryDirectory() as folder:
            path = Path(folder) / "input"
            run_flow_code('''
                job.set_metadata({Title:"source", Total:12});
                job.set_metadata({Title:"current"});
                job.original_metadata.Tags = ["keep"];
                return 1;
            ''', fields, path, path, lambda _:None)
            resumed = decode_fields(encode_fields(fields))
            viewed = run_flow_code('''
                return [
                    job.original_metadata.Title,
                    job.original_metadata.Total,
                    job.original_metadata.Tags[0],
                    job.metadata.Title
                ];
            ''', resumed, path, path, lambda _:None)
        self.assertEqual(viewed["value"], ["source",12,"keep","current"])

    def test_workflow_metadata_is_a_plain_object_that_keeps_its_identity_and_key_order(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from native_javascript import run_flow_code

        fields = {}
        with TemporaryDirectory() as folder:
            path = Path(folder) / "input"
            first = run_flow_code("""
                job.set_metadata({Title:"first","Nested":{Name:"source"},Flag:true});
                job.set_metadata(job.original_metadata);
                delete job.metadata.Nested;
                job.metadata.Replacement = 17;
                job.metadata.Title = "changed";
                return [job.metadata===job.original_metadata, typeof job.metadata.Add, Array.isArray(Object.keys(job.metadata)),
                        Object.keys(job.metadata), job.original_metadata.Title, "Nested" in job.metadata];
            """, fields, path, path, lambda _:None)
            resumed = run_flow_code("""
                return [job.original_metadata===job.metadata,job.metadata.Title,
                        Object.keys(job.metadata),Object.values(job.metadata)];
            """, fields, path, path, lambda _:None)
        order = ["Title", "Flag", "Replacement"]
        self.assertEqual(first["value"], [True,"undefined",True,order,"changed",False])
        self.assertEqual(resumed["value"], [True,"changed",order,["changed",True,17]])

    def test_flow_javascript_outlasts_the_task_deadline_and_stops_on_abort(self):
        from threading import Event
        from unittest.mock import patch

        script = "const end = Date.now() + 750; while (Date.now() < end) {} return 1;"
        with patch.object(task_scripts, "TIMEOUT", 0.4):
            self.assertTrue(task_scripts.run_engine(script)["timeout"])
            result = task_scripts.run_engine(script, mode="FlowScript")
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["value"], 1)

        started = Event()
        cancelled_script = """
            cache.set("fixture", "ready");
            const end = Date.now() + 8000;
            while (Date.now() < end) {}
            return 1;
        """
        with patch.object(task_scripts, "FLOW_ABORT_GRACE", 0.35), self.assertRaisesRegex(
                task_scripts.FlowScriptKilled, r"^Unexpected exit code: \d+$"):
            task_scripts.run_engine(cancelled_script, mode="FlowScript", cache_access=lambda _: started.set(),
                                    cancelled=started.is_set)
        self.assertTrue(started.is_set())

        started.clear()
        result = task_scripts.run_engine('cache.set("fixture", "ready"); return 1;',
                                         mode="FlowScript", cache_access=lambda _: started.set(),
                                         cancelled=started.is_set)
        self.assertTrue(started.is_set() and result["ok"])

    def test_flow_log_reaches_the_workflow_thread_before_script_returns(self):
        from threading import Event, get_ident

        delivered = Event()
        observed = []
        workflow_thread = get_ident()

        def receive(message):
            self.assertEqual(get_ident(), workflow_thread)
            observed.append(message)
            delivered.set()

        def cache(_):
            return "available" if delivered.wait(3) else "missing"

        result = task_scripts.run_engine("""
            log.info("Script started");
            const state = cache.get("control");
            log.warn("Script finished");
            return state;
        """, mode="FlowScript", on_log=receive, cache_access=cache)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["value"], "available")
        self.assertEqual(observed, ["INFO Script started", "WARN Script finished"])
        self.assertEqual(result["log"], observed)

    def test_thumbnail_host_time_does_not_consume_the_javascript_deadline(self):
        from time import sleep
        from unittest.mock import patch

        def preview(message):
            self.assertEqual(message, {"operation":"set-thumbnail", "path":"fixture.png"})
            sleep(0.8)

        with patch.object(task_scripts, "TIMEOUT", 0.6):
            result = task_scripts.run_engine("""
                job.set_thumbnail("fixture.png");
                return 1;
            """, mode="FlowScript", working_file_access=preview)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["value"], 1)
