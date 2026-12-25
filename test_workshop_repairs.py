import json
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import workshop_generate
import workshop_models
import workshop_service
import workshop_vmaf


class TranslationTests(unittest.TestCase):
    def test_lines_are_translated_in_one_run(self):
        def translate(srt, source, target):
            return srt.replace("Hola", "Hello").replace("Adios", "Bye").replace("Nada", "")

        with (patch.object(workshop_generate.subtitle_ops, "TOOLS", Path("/nowhere")),
              patch.object(workshop_generate.subtitle_ops, "translate_text", side_effect=translate) as run,
              patch.dict("os.environ")):
            workshop_generate.os.environ.pop("NOCTIFLUX_WORKSHOP_ARGOS_PYTHON", None)
            self.assertEqual(workshop_generate.translate_lines(["Hola", "Nada", "Adios"], "spa", "eng"), ["Hello", None, "Bye"])
        run.assert_called_once()

    def test_a_failed_translation_keeps_the_line_or_fails_the_task(self):
        def broken(texts, source, target):
            raise ValueError("no model")

        lines = [(0, 1, "Hello"), (2, 3, "Hola")]
        result = workshop_generate.build_tracks(lines, ["eng", "spa"], "eng", "eng", True, True, broken)
        track, = result["tracks"]
        self.assertEqual((track["kind"], track["cueCount"]), ("full", 2))
        self.assertIn("Hola", track["content"])
        with self.assertRaisesRegex(ValueError, "no model"):
            workshop_generate.build_tracks(lines[1:], ["spa"], "eng", "eng", True, True, broken)
        with self.assertRaisesRegex(ValueError, "no model"):
            workshop_generate.build_tracks(lines, ["eng", "spa"], "eng", "eng", False, True, broken)


class VmafTests(unittest.TestCase):
    def test_empty_options_are_left_out(self):
        graph = workshop_vmaf.Request(Path("a"), Path("b"), 0, "", False).filter_graph(1)
        self.assertNotIn("fps=", graph)
        self.assertNotIn("format=", graph)
        graph = workshop_vmaf.Request(Path("a"), Path("b"), 6, "yuv420p", False).filter_graph(1)
        self.assertIn("fps=6,scale=1920x1080:flags=bicubic,format=yuv420p,setpts", graph)


class ServiceTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = workshop_service.Store(Path(folder.name), threading.BoundedSemaphore(1), 0)
        self.addCleanup(self.store.close)

    def task(self, state="Running", *, kind="subtitlelanguage", age=0, occupying=0):
        key = str(uuid4())
        stamp = time.time() - age
        with closing(self.store.connect()) as con, con:
            con.execute("""INSERT INTO tasks(id,kind,parameters,label,agent,created,started,completed,state,occupying)
                VALUES(?,?,'{}','Task','agent',?,?,?,?,?)""",
                        (key, kind, stamp, stamp, None if state == "Running" else stamp, state, occupying))
        return key

    def states(self):
        with closing(self.store.connect()) as con:
            return {key: (state, occupying) for key, state, occupying in con.execute("SELECT id,state,occupying FROM tasks")}

    def test_the_outcome_is_recorded_after_a_busy_database(self):
        key = self.task(occupying=1)
        connect = self.store.connect
        attempts = []

        def unreliable():
            attempts.append(1)
            if len(attempts) in (1, 3):
                raise workshop_service.sqlite3.OperationalError("database is locked")
            return connect()

        with (patch.object(self.store, "connect", side_effect=unreliable), patch.object(workshop_service.time, "sleep"),
              patch.object(self.store, "running_cancellation", return_value=0),
              patch.object(self.store, "run_backend", return_value={"result": {"language": "en"}}),
              self.assertLogs(workshop_service.LOG, "WARNING")):
            self.store.execute_claimed((key, "subtitlelanguage", "{}", {}))
        self.assertEqual(self.states(), {key: ("Complete", 0)})

    def test_abandoned_tasks_fail_and_free_their_slot(self):
        abandoned, held, fresh = self.task(age=600, occupying=1), self.task(age=600, occupying=1), self.task(occupying=1)
        self.store.executing.add(held)
        self.store.release_abandoned_tasks()
        self.assertEqual(self.states(), {abandoned: ("Failed", 0), held: ("Running", 1), fresh: ("Running", 1)})

    def test_old_finished_tasks_are_deleted_with_their_logs(self):
        month = 31 * 86400
        old, recent, running = self.task("Complete", age=month), self.task("Failed"), self.task(age=month)
        model = self.task("Complete", kind=workshop_models.TASK, age=month)
        for key in (old, recent):
            self.store.append_task_log(key, "Finished")
        with patch.dict("os.environ", {"NOCTIFLUX_WORKSHOP_TASK_DAYS": "0"}):
            self.store.remove_old_tasks()
        self.assertEqual(len(self.states()), 4)
        self.store.remove_old_tasks()
        self.assertEqual(set(self.states()), {recent, running, model})
        self.assertEqual([path.stem for path in self.store.task_logs.iterdir()], [recent])

    def test_a_task_that_reports_progress_is_not_stopped(self):
        clock = [0.0]
        reports = iter(range(1, 6))

        class Process:
            pid = returncode = 0
            stdin = type("Input", (), {"write": lambda *_: None, "flush": lambda *_: None, "fileno": lambda _: 0})()

            def __enter__(self):
                return self

            def __exit__(self, *_):
                pass

            def poll(self):
                clock[0] += 800
                return 0 if clock[0] > limit else None

        def progress(key, path, previous):
            return next(reports, previous)

        for limit, finishes in ((4000, True), (9000, False)):
            clock[0], reports = 0.0, iter(range(1, 6))
            with (self.subTest(limit=limit), patch.object(workshop_service.subprocess, "Popen", return_value=Process()),
                  patch.object(workshop_service.time, "monotonic", side_effect=lambda: clock[0]),
                  patch.object(self.store, "record_progress", side_effect=progress),
                  patch.object(workshop_service, "stop_backend"), patch.object(self.store, "running_cancellation", return_value=0),
                  self.assertRaises(json.JSONDecodeError if finishes else ValueError) as failure):
                self.store.run_backend("key", "subtitletranslator", {"parameters": {}, "settings": {}})
            self.assertEqual("timed out" in str(failure.exception), not finishes)


if __name__ == "__main__":
    unittest.main()
