"""Trial runs and results that wait for approval, on a real server and on a polling worker."""
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from zipfile import ZipFile

import app
import blueprint
import rehearsal


TOKEN = "rehearsal-fixture"
TEXT = b"the original text\n" * 400


def step(element, name, *routes, **settings):
    return {"id": name, "element": element, "settings": settings,
            **({"routes": dict(zip(routes[::2], routes[1::2]))} if routes else {})}


def zip_to(after):
    return step("archive.zip", "zip", "Done", after, destination_path="{temp}", set_working_file=True)


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@unittest.skipUnless(os.name == "posix", "Runs the server on Linux")
class RehearsalTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.media = self.base / "media"
        self.media.mkdir()
        (self.base / "tmp").mkdir()
        self.data = self.base / "data"
        self.env = {**os.environ, "NOCTIFLUX_DATA": str(self.data), "PORT": str(free_port()),
                    "NOCTIFLUX_DROP_PORT": str(free_port()), "NOCTIFLUX_LISTEN": "127.0.0.1",
                    "NOCTIFLUX_NODE_TOKEN": TOKEN, "TMPDIR": str(self.base / "tmp"),
                    "NOCTIFLUX_NATIVE_PATH_MAP": json.dumps({str(self.base): str(self.base)})}
        self.server = "http://127.0.0.1:" + self.env["PORT"]
        log = self.log = self.enterContext(tempfile.TemporaryFile("w+"))
        process = subprocess.Popen([sys.executable, "app.py"], cwd=app.ROOT, env=self.env, stdout=log, stderr=log)
        self.addCleanup(process.wait)
        self.addCleanup(process.terminate)
        for _ in range(200):
            try:
                self.state()
                break
            except OSError:
                if process.poll() is not None:
                    log.seek(0)
                    self.fail(log.read())
                time.sleep(.1)
        self.enterContext(patch.object(app, "DATA", self.data))
        self.db = self.enterContext(closing(app.db()))

    def post(self, path, body):
        try:
            with urlopen(Request(self.server + path, json.dumps(body).encode(),
                                 {"Content-Type": "application/json"})) as response:
                return json.load(response)
        except HTTPError as error:
            self.fail(f"{path}: {error.code} {error.read().decode()}")

    def state(self):
        with urlopen(self.server + "/safeguards") as response:
            return json.load(response)

    def wait(self, question, seconds=25):
        for _ in range(seconds * 10):
            if found := question():
                return found
            time.sleep(.1)
        self.log.seek(0)
        self.fail("Waited too long: " + json.dumps(self.jobs()) + "".join(
            line for line in self.log if "GET /safeguards" not in line)[-3000:])

    def jobs(self):
        return [dict(zip(("id", "name", "status", "stage", "result"), row))
                for row in self.db.execute("SELECT id,name,status,stage,result FROM jobs ORDER BY rowid").fetchall()]

    def messages(self):
        return [row[0] for row in self.db.execute("SELECT message FROM events ORDER BY rowid").fetchall()]

    def flow(self, *steps):
        name = "Flow " + str(time.monotonic_ns())
        self.post("/blueprints", {"format": blueprint.FORMAT, "name": name, "kind": "process", "enabled": True,
                                  "steps": list(steps)})
        return self.db.execute("SELECT id FROM flows WHERE name=?", (name,)).fetchone()[0]

    def library(self, flow, **options):
        self.post("/libraries", {"name": "Texts", "path": str(self.media), "flow": flow, "enabled": True,
                                 "settle": 0, "interval": 1, "extensions": ["txt"], **options})

    def original(self, name="a.txt"):
        path = self.media / name
        path.write_bytes(TEXT)
        os.utime(path, (time.time() - 3600,) * 2)
        return path

    def work_remotely(self):
        self.post("/settings", {"paused": False, "runners": 0})

    def worker(self):
        subprocess.run([sys.executable, "remote.py", "--server", self.server, "--name", "Worker", "--once"],
                       cwd=app.ROOT, env=self.env, check=True, timeout=60, capture_output=True)

    def held(self, remote=False):
        if remote:
            self.wait(lambda: [job for job in self.jobs() if job["status"] == "Queued"])
            self.worker()
        return self.wait(lambda: self.state()["waiting"])[0]

    def zipped(self, path):
        with ZipFile(path) as archive:
            return archive.read(archive.namelist()[0])

    REPLACE = (step("file.input", "in", "Done", "zip"), zip_to("swap"),
               step("file.replace_source", "swap"))

    def test_replacing_waits_for_approval_and_then_fills_the_recycle_bin(self):
        for remote in (False, True):
            with self.subTest(remote=remote):
                if remote:
                    self.work_remotely()
                else:
                    self.library(self.flow(*self.REPLACE), ask_first=True, recycle_days=5)
                source = self.original("remote.txt" if remote else "local.txt")
                entry = self.held(remote)
                self.assertEqual(source.read_bytes(), TEXT)
                self.assertEqual((entry["name"], entry["before"], entry["replaces"]), (source.name, len(TEXT), True))
                self.assertLess(entry["after"], len(TEXT))
                self.assertIn("Waiting for approval", self.jobs()[-1]["stage"])
                self.post("/safeguards", {"action": "approve", "id": entry["id"]})
                self.wait(lambda: not self.state()["waiting"])
                self.assertFalse(source.exists())
                self.assertEqual(self.zipped(source.with_name(source.name + ".zip")), TEXT)
                self.assertIn(str(source), [item["path"] for item in self.state()["bin"]["items"]])
                self.assertEqual(self.jobs()[-1]["stage"], "")
                self.assertTrue([line for line in self.messages() if line.startswith("Approved. ")])

    def test_rejecting_keeps_the_original_and_does_not_ask_again(self):
        self.library(self.flow(*self.REPLACE), ask_first=True)
        source = self.original()
        entry = self.held()
        self.post("/safeguards", {"action": "reject", "id": entry["id"]})
        self.assertEqual(self.state()["waiting"], [])
        time.sleep(4)
        self.assertEqual(source.read_bytes(), TEXT)
        self.assertEqual([path.name for path in self.media.iterdir()], [source.name])
        self.assertEqual(len(self.jobs()), 1)
        self.assertFalse((self.data / entry["id"] / "output").exists())

    def test_the_library_output_waits_too(self):
        for mode in ("replace", "new_location"):
            for remote in (False, True):
                with self.subTest(mode=mode, remote=remote):
                    folder = self.base / f"{mode}-{remote}"
                    folder.mkdir()
                    out = self.base / f"out-{mode}-{remote}"
                    out.mkdir()
                    self.work_remotely() if remote else self.post("/settings", {"paused": False, "runners": 1})
                    self.library(self.flow(step("file.input", "in", "Done", "zip"),
                                           zip_to("out"), step("library.deliver", "out")),
                                 name=folder.name, path=str(folder), ask_first=True, output_mode=mode,
                                 destination=str(out) if mode == "new_location" else "",
                                 completion="delete_file" if mode == "new_location" else "keep")
                    source = folder / "a.txt"
                    source.write_bytes(TEXT)
                    os.utime(source, (time.time() - 3600,) * 2)
                    entry = self.held(remote)
                    self.assertEqual((source.read_bytes(), list(out.iterdir())), (TEXT, []))
                    self.post("/safeguards", {"action": "approve", "id": entry["id"]})
                    self.wait(lambda: not self.state()["waiting"])
                    self.assertFalse(source.exists(), self.messages())
                    self.assertEqual(self.zipped((folder if mode == "replace" else out) / "a.txt.zip"), TEXT)

    def test_deleting_the_original_waits(self):
        copy = self.base / "copy.txt"
        self.library(self.flow(step("file.input", "in", "Done", "note"),
                               step("file.write_text", "note", "Done", "gone", file=str(copy), text="done"),
                               step("file.delete_source", "gone")), ask_first=True)
        source = self.original()
        entry = self.held()
        self.assertFalse(entry["replaces"])
        self.assertTrue(source.exists() and copy.exists())
        self.post("/safeguards", {"action": "approve", "id": entry["id"]})
        self.wait(lambda: not self.state()["waiting"])
        self.assertFalse(source.exists())

    def test_a_changed_original_is_not_overwritten(self):
        self.library(self.flow(*self.REPLACE), ask_first=True, interval=3600)
        source = self.original()
        entry = self.held()
        source.write_bytes(b"edited by its owner")
        self.post("/safeguards", {"action": "approve", "id": entry["id"]})
        failed = self.wait(lambda: [row for row in self.state()["waiting"] if row["error"]])
        self.assertEqual(failed[0]["state"], "waiting")
        self.assertEqual(source.read_bytes(), b"edited by its owner")

    def test_elements_that_cannot_wait_fail_before_they_change_anything(self):
        for number, last in enumerate((step("file.move", "x", destination_path=str(self.base / "moved")),
                                       step("text.replace_pattern", "x", replacements=[{"Key": "a", "Value": "b"}]),
                                       step("file.delete", "x", file_name=""))):
            with self.subTest(last["element"]):
                folder = self.base / f"library-{number}"
                folder.mkdir()
                self.library(self.flow(step("file.input", "in", "Done", "x"), last), name=folder.name,
                             path=str(folder), ask_first=True)
                source = folder / "a.txt"
                source.write_bytes(TEXT)
                os.utime(source, (time.time() - 3600,) * 2)
                self.wait(lambda: len(self.jobs()) == number + 1 and self.jobs()[-1]["status"] == "Failed")
                self.assertTrue([line for line in self.messages() if "cannot wait for approval" in line])
                self.assertEqual(source.read_bytes(), TEXT)

    def trial(self, flow, path, **values):
        self.post("/safeguards", {"action": "trial", "flow": flow, "path": str(path), **values})

    def ended_trial(self):
        return self.wait(lambda: [row for row in self.state()["trials"] if row["state"] in ("done", "failed")])[0]

    def test_a_trial_changes_nothing_and_leaves_no_job_behind(self):
        written = self.base / "written.txt"
        flow = self.flow(step("file.input", "in", "Done", "zip"), zip_to("note"),
                         step("file.write_text", "note", "Done", "swap", file=str(written), text="x"),
                         step("file.replace_source", "swap", "Done", "gone"), step("file.delete_source", "gone"))
        with self.db:
            self.db.execute("""INSERT INTO system_tasks(name,enabled,trigger,action,schedule)
                               VALUES('Task',1,'File processed','Clean Temp Directory','')""")
        source = self.original()
        for remote in (False, True):
            with self.subTest(remote=remote):
                if remote:
                    self.work_remotely()
                self.trial(flow, source)
                if remote:
                    self.wait(lambda: [job for job in self.jobs() if job["status"] == "Queued"])
                    self.worker()
                found = self.ended_trial()
                self.assertEqual((found["state"], found["error"]), ("done", None))
                self.assertEqual((found["before"], found["name"], found["output"]), (len(TEXT), "a.txt", "a.txt.zip"))
                self.assertEqual(len(found["skipped"]), 3)
                self.assertTrue([line for _, line in found["log"] if "Trial run: skipped" in line])
                self.assertFalse(written.exists())
                self.assertEqual([path.name for path in self.media.iterdir()], ["a.txt"])
                self.assertEqual(self.jobs(), [])
                for table in ("report_jobs", "task_runs", "failure_dispatch_guard", "rehearsal_notes"):
                    self.assertEqual(self.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0, table)
                with urlopen(f"{self.server}/rehearsal/{found['id']}/output") as response:
                    self.assertIn("a.txt.zip", response.headers["Content-Disposition"])
                    self.assertEqual(response.read()[:2], b"PK")
                self.post("/safeguards", {"action": "remove-trial", "id": found["id"]})
                self.wait(lambda: not (self.data / rehearsal.FOLDER / found["id"]).exists())
                self.assertEqual(self.state()["trials"], [])

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg is required")
    def test_an_estimate_tries_a_few_files_and_reckons_for_the_library(self):
        for number in range(5):
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"sine=f={200 + number}:d={4 + number}", str(self.media / f"{number}.wav")], check=True)
        (self.media / "note.txt").write_text("not media")
        flow = self.flow(step("file.input", "in", "Done", "zip"), zip_to("note"), step("file.replace_source", "note"))
        self.library(flow, extensions=["wav", "txt"], enabled=False)
        library = self.db.execute("SELECT id FROM libraries").fetchone()[0]
        self.post("/safeguards", {"action": "estimate", "library": library, "flow": flow, "count": 3})
        found = self.wait(lambda: [row for row in self.state()["estimates"] if row["state"] in ("done", "failed")])[0]
        self.assertEqual((found["state"], found["files"], found["tried"], found["done"]), ("done", 5, 3, 3), found)
        self.assertEqual(found["bytes"], sum(path.stat().st_size for path in self.media.glob("*.wav")))
        self.assertLessEqual(found["best"], found["after"])
        self.assertLessEqual(found["after"], found["worst"])
        self.assertLess(found["worst"], found["bytes"])
        self.assertEqual(len(list(self.media.iterdir())), 6)
        self.post("/safeguards", {"action": "remove-estimate", "id": found["id"]})
        self.assertEqual((self.state()["estimates"], self.state()["trials"]), ([], []))

    def test_an_estimate_picks_files_of_every_size(self):
        import savings
        files = [(str(size), size) for size in (1, 1, 1, 10, 20, 30, 40)]
        self.assertEqual(savings.pick(files, 3), ["20", "30", "40"])
        self.assertEqual(savings.pick([("one", 5)], 3), ["one"])
        details = {"bytes": 1000}
        trials = [{"state": "done", "before": 100, "after": 50, "took": 10}, {"state": "done", "before": 100, "after": 70, "took": 20}, {"state": "failed", "before": None, "after": None}]
        self.assertEqual(savings.total(details, trials), dict(tried=3, done=2, failed=1, after=600, best=500, worst=700, seconds=150))

    def test_a_failed_trial_starts_no_failure_blueprint(self):
        flow = self.flow(step("file.input", "in", "Done", "stop"), step("flow.fail", "stop", reason="not good"))
        self.trial(flow, self.original())
        found = self.wait(lambda: [row for row in self.state()["trials"] if row["state"] == "failed"])[0]
        self.assertIn("not good", found["error"])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM failure_runs").fetchone()[0], 0)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg is required")
    def test_a_long_video_is_tried_on_a_sample(self):
        source = self.media / "film.mkv"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=160x120:r=10:d=200",
                        "-f", "lavfi", "-i", "sine=d=200", "-g", "20", "-c:v", "mpeg4", "-c:a", "aac", str(source)],
                       check=True)
        self.trial(self.flow(step("file.input", "in")), source)
        found = self.ended_trial()
        self.assertEqual((found["state"], found["sampled"]), ("done", True))
        self.assertAlmostEqual(found["share"], .3, delta=.03)
        self.assertEqual(found["original"]["video"], "mpeg4")
        self.assertEqual(found["bytes"], source.stat().st_size)
        with urlopen(f"{self.server}/rehearsal/{found['id']}/input?frame=0.5") as response:
            self.assertEqual(response.read()[:2], b"\xff\xd8")


if __name__ == "__main__":
    unittest.main()
