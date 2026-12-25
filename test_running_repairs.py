import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import app
import job_lifecycle
import libraries
import library_api
import library_lifecycle
import public_workflows
import tasks


class ServerTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.data, self.watched = self.root / "data", self.root / "watched"
        self.watched.mkdir()
        patcher = patch.object(app, "DATA", self.data)
        patcher.start()
        self.addCleanup(patcher.stop)
        app.setup()
        opened = closing(app.db())
        self.con = opened.__enter__()
        self.addCleanup(self.con.close)
        self.flow, = self.con.execute("SELECT id FROM flows LIMIT 1").fetchone()

    def library(self, **options):
        with self.con:
            libraries.create(self.con, {"name": "Watched", "path": str(self.watched), "flow": self.flow, "settle": 0,
                                        **options})
        library, = libraries.snapshot(self.con)
        return library

    def scan(self, library):
        libraries.scan(self.con, self.data, threading.Event(), library["id"], self.watched, library, 1)


class LibraryTests(ServerTest):
    def test_deleting_a_file_that_is_already_gone_removes_its_record(self):
        folder = self.watched / "season"
        folder.mkdir()
        gone, unmounted = self.watched / "gone.txt", folder / "unmounted.txt"
        for path in (gone, unmounted):
            path.write_text(path.name)
        self.scan(self.library())
        jobs = dict(self.con.execute("SELECT relative,job FROM job_sources"))
        gone.unlink()
        self.assertIsNone(job_lifecycle.delete(self.con, self.data, [jobs["gone.txt"]], True, lambda *_: None))
        folder.rename(self.root / "elsewhere")
        with self.assertLogs(level="WARNING"):
            self.assertIn("Not all", job_lifecycle.delete(
                self.con, self.data, [jobs["season/unmounted.txt"]], True, lambda *_: None))
        self.assertEqual(self.con.execute("SELECT id FROM jobs").fetchall(), [(jobs["season/unmounted.txt"],)])

    def test_changing_one_output_setting_keeps_the_others(self):
        output = self.root / "output"
        output.mkdir()
        library = self.library(destination=str(output), output_mode="new_location", unprocessed="move",
                               completion="delete_file")

        def change(settings):
            with self.con:
                public_workflows.save_library(self.con, libraries.snapshot(self.con), {
                    "Uid": library["library_uid"], **library_api.accept({"output": settings})}, partial=True)
            saved, = libraries.snapshot(self.con)
            return saved["output_mode"], saved["destination"], saved["unprocessed"], saved["completion"]

        self.assertEqual(change({"on_completion": "keep"}), ("new_location", str(output), "move", "keep"))
        self.assertEqual(change({next(key for key, wire in library_api.OUTPUT.items() if wire == "AlwaysMove"): False}),
                         ("new_location", str(output), "leave", "keep"))

    def test_a_requested_rescan_does_not_hold_the_request(self):
        library = self.library()
        started, release = threading.Event(), threading.Event()

        def slow(*args, **kwargs):
            started.set()
            release.wait(10)

        with patch.object(libraries, "scan_pending", side_effect=slow) as scan:
            library_lifecycle.finish(self.con, self.data, threading.Event(), "rescan", {library["library_uid"]}, db=app.db)
            self.assertTrue(started.wait(5))
            release.set()
        self.assertEqual(scan.call_args.kwargs["selected"], {library["library_uid"]})


class SchedulingTests(ServerTest):
    def test_an_unusable_schedule_does_not_stop_other_tasks(self):
        with self.con:
            for name in ("Broken", "Working"):
                tasks.save(self.con, {"name": name, "trigger": "Schedule", "action": "Pause queue", "enabled": True,
                                      "schedule": {"timezone": "UTC", "days": list(range(7)),
                                                   "times": [f"{hour:02}:{minute:02}" for hour in range(24)
                                                             for minute in (0, 15, 30, 45)]}})
            self.con.execute("UPDATE system_tasks SET schedule='{}' WHERE name='Broken'")
        with self.assertLogs(level="ERROR"):
            tasks.tick(self.con)
        self.assertEqual(self.con.execute("SELECT name FROM task_runs").fetchall(), [("Working",)])
        with self.assertNoLogs(level="ERROR"):
            tasks.tick(self.con)

    def test_interrupted_failure_actions_continue_after_a_restart(self):
        import failure_flows

        with patch.object(failure_flows.threading, "Thread") as thread:
            later = time.time() + 3600
            with self.con:
                self.con.execute("PRAGMA foreign_keys=OFF")
                run, = self.con.execute("""INSERT INTO failure_runs(job,handler,steps,status,element,flow,reason,filename)
                    VALUES('job','Handler','[]','Function running','','','','') RETURNING id""").fetchone()
                self.con.execute("INSERT INTO failure_sleeps(run,wake,next_position,fields) VALUES(?,?,0,'{}')", (run, later))
            failure_flows.start(app.db, self.data)
        self.assertEqual(self.con.execute("SELECT wake FROM failure_sleeps").fetchone(), (0,))
        names = [call.kwargs["name"] for call in thread.call_args_list]
        self.assertEqual(sum(name.startswith("failure-actions") for name in names), failure_flows.ACTION_WORKERS)


class WorkshopWaitTests(unittest.TestCase):
    def wait(self, replies):
        import compute

        calls = []
        source = tempfile.NamedTemporaryFile(suffix=".srt")
        self.addCleanup(source.close)
        source.write(b"1\n00:00:01,000 --> 00:00:02,000\nHello\n")
        source.flush()

        def exchange(config, method, route, *args, **kwargs):
            calls.append((method, route.rpartition("/")[2]))
            if method == "POST":
                return {"id": "11111111-1111-1111-1111-111111111111"}
            reply = replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply

        with patch.object(compute, "workshop_call", side_effect=exchange), patch.object(compute.time, "sleep"):
            try:
                return compute.workshop_request({"token": "x"}, "subtitle-language", {}, [Path(source.name)], ("job", None, None)), calls
            except ValueError as error:
                return str(error), calls

    def test_one_failed_status_check_does_not_lose_the_task(self):
        silent = ValueError("Could not reach the Workshop service")
        result, calls = self.wait([{"status": 1}, silent, {"status": 2, "result": {"language": "en", "languageCode": "en"}}])
        self.assertNotIn(("POST", "cancel"), calls)
        self.assertNotEqual(result, "The Workshop stopped answering")
        result, calls = self.wait([silent] * 5)
        self.assertEqual(result, "The Workshop stopped answering")
        self.assertEqual(calls[-1], ("POST", "cancel"))


if __name__ == "__main__":
    unittest.main()
