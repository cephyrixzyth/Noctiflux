import json
import os
import sqlite3
import stat
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch
from types import SimpleNamespace
from contextlib import closing
from pathlib import Path

import libraries


def queued_bytes(data, job):
    """Make the working copy the way a runner does when it takes the job, then read it."""
    with closing(sqlite3.connect(Path(data) / "queue.sqlite")) as con:
        if not libraries.ensure_input(con, Path(data), job):
            raise AssertionError("The library file is gone or has changed since it was queued")
    return (Path(data) / job / "input").read_bytes()


class LibraryTest(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "darwin", "Requires macOS file flags")
    def test_hidden_library_entries_and_ancestors_in_scans_and_filesystem_events(self):
        import app

        with tempfile.TemporaryDirectory(prefix="noctiflux-hidden-test-", dir=Path.home()) as directory:
            root = Path(directory).resolve()
            self.assertFalse(libraries.library_inputs.hidden_ancestor(root))
            data = root / "data"
            wake = threading.Event()
            with patch.object(app, "DATA", data):
                app.setup()
                with closing(app.db()) as con:
                    flow = con.execute("SELECT id FROM flows LIMIT 1").fetchone()[0]
                    for method in ("scan", "filesystem"):
                        for input_type in ("file", "folder"):
                            for hidden_part in ("none", "entry", "library", "ancestor"):
                                for exclude in (False, True):
                                    name = f"{method}-{input_type}-{hidden_part}-{exclude}"
                                    with self.subTest(library=name):
                                        ancestor = root / name
                                        watched = ancestor / "watched"
                                        watched.mkdir(parents=True)
                                        entry = watched / "entry"
                                        if input_type == "folder":
                                            entry.mkdir()
                                            (entry / "payload.txt").write_bytes(b"hidden fixture")
                                        else:
                                            entry.write_bytes(b"hidden fixture")
                                        parts = {"entry": entry, "library": watched, "ancestor": ancestor}
                                        if hidden_part in parts:
                                            os.chflags(parts[hidden_part], stat.UF_HIDDEN)
                                        with con:
                                            libraries.create(con, dict(name=name, path=str(watched), flow=flow,
                                                input_type=input_type, settle=0, exclude_hidden=exclude))
                                        options = next(row for row in libraries.snapshot(con) if row["name"] == name)
                                        number = options["id"]
                                        if method == "scan":
                                            libraries.scan(con, data, wake, number, watched, options, 1)
                                        else:
                                            libraries.filesystem_candidate(con, data, wake, number, watched, options, 1, entry)
                                        count, = con.execute("SELECT COUNT(*) FROM library_files WHERE library_id=?",
                                                             (number,)).fetchone()
                                        self.assertEqual(count, int(not exclude or hidden_part == "none"))

    def test_folder_detection_sizes_the_tree_and_queues_only_immediate_children(self):
        import app

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            data = root / "data"
            wake = threading.Event()
            with patch.object(app, "DATA", data):
                app.setup()
                with closing(app.db()) as con:
                    flow = con.execute("SELECT id FROM flows LIMIT 1").fetchone()[0]
                    for method in ("scan", "filesystem"):
                        watched = root / method
                        album = watched / "Album"
                        disc = album / "Disc"
                        disc.mkdir(parents=True)
                        payload = b"album fixture"
                        (disc / "track.txt").write_bytes(payload)
                        (disc / "alias.txt").symlink_to("track.txt")
                        (watched / "Empty").mkdir()
                        size = len(payload) + len("track.txt")
                        with con:
                            libraries.create(con, dict(name=method, path=str(watched), flow=flow, settle=0,
                                input_type="folder", recursive=True, min_size=size,
                                detection={"size": {"mode": "between", "lower": size, "upper": size}}))
                        options = next(item for item in libraries.snapshot(con) if item["name"] == method)
                        number = options["id"]
                        if method == "scan":
                            libraries.scan(con, data, wake, number, watched, options, 1)
                        else:
                            for folder in (disc, album, watched / "Empty"):
                                libraries.filesystem_candidate(con, data, wake, number, watched, options, 1, folder)
                        jobs = dict(con.execute(
                            "SELECT relative_path, job_id FROM library_files WHERE library_id=?", (number,)))
                        self.assertEqual(set(jobs), {"Album"})
                        with zipfile.ZipFile(data / jobs["Album"] / "input") as archive:
                            self.assertEqual(archive.namelist(), ["Disc/", "Disc/track.txt"])
                            self.assertEqual(archive.read("Disc/track.txt"), payload)

    def test_file_access_checks_handle_locks_and_capture_fresh_input_after_the_delay(self):
        import fcntl
        import app

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            watched, data = root / "watched", root / "data"
            watched.mkdir()
            shared, locked, fresh = (watched / name for name in ("shared.txt", "locked.txt", "fresh.txt"))
            for path in (shared, locked, fresh):
                path.write_bytes(b"fixture")
            older = time.time() - 20
            for path in (shared, locked):
                os.utime(path, (older, older))

            def grow(_):
                with fresh.open("ab") as output:
                    output.write(b" grew")

            wake = threading.Event()
            with shared.open("rb") as share, locked.open("rb") as lock, patch.object(app, "DATA", data):
                fcntl.flock(share, fcntl.LOCK_SH | fcntl.LOCK_NB)
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                app.setup()
                with closing(app.db()) as con:
                    flow = con.execute("SELECT id FROM flows LIMIT 1").fetchone()[0]
                    settings = dict(name="Access", path=str(watched), flow=flow, settle=0, file_access_interval=2)
                    with con:
                        libraries.create(con, settings)
                    options, = libraries.snapshot(con)
                    number = options["id"]
                    with patch("libraries.time.sleep", side_effect=grow) as wait:
                        libraries.scan(con, data, wake, number, watched, options, 1)
                        wait.assert_called_once_with(2)
                    jobs = dict(con.execute("SELECT relative_path, job_id FROM library_files"))
                    self.assertEqual(set(jobs), {shared.name, fresh.name})
                    self.assertEqual(queued_bytes(data, jobs[fresh.name]), b"fixture grew")
                    with con:
                        libraries.create(con, dict(settings, id=number, skip_file_access_tests=True))
                    options, = libraries.snapshot(con)
                    with patch("libraries.time.sleep") as wait:
                        libraries.filesystem_candidate(con, data, wake, number, watched, options, 2, locked)
                        wait.assert_not_called()
                    self.assertEqual(con.execute("SELECT COUNT(*) FROM library_files").fetchone(), (3,))

    def test_timed_size_check_captures_an_eligible_file_replaced_during_the_delay(self):
        import app

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            watched, data = root / "watched", root / "data"
            watched.mkdir()
            eligible, filtered = (watched / name for name in ("eligible.txt", "filtered.txt"))
            for path in (eligible, filtered):
                path.write_bytes(b"original input")
            replacement = b"new eligible input"
            updates = iter(((eligible, replacement), (filtered, b"tiny")))

            def replace_after_check(_):
                path, body = next(updates)
                staged = root / "replacement.txt"
                staged.write_bytes(body)
                staged.replace(path)

            with patch.object(app, "DATA", data):
                app.setup()
                with closing(app.db()) as con:
                    flow = con.execute("SELECT id FROM flows LIMIT 1").fetchone()[0]
                    with con:
                        libraries.create(con, dict(name="Size delay", path=str(watched), flow=flow, settle=0,
                                                   file_access_interval=2, min_size=5,
                                                   detection={"size": {"mode": "less", "lower": 16}}))
                    options, = libraries.snapshot(con)
                    with patch("libraries.time.sleep", side_effect=replace_after_check) as wait:
                        libraries.scan(con, data, threading.Event(), options["id"], watched, options, 1)
                    self.assertEqual([call.args for call in wait.call_args_list], [(2,), (2,)])
                    (name, job, source), = con.execute("""SELECT f.relative_path,f.job_id,s.path
                        FROM library_files f JOIN job_sources s ON s.job=f.job_id""").fetchall()
                    self.assertEqual((name, source), (eligible.name, str(eligible)))
                    self.assertEqual(queued_bytes(data, job), replacement)

    def test_overlapping_periodic_scans_admit_once_per_timer(self):
        import app
        import library_events

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            watched, data = root / "watched", root / "data"
            watched.mkdir()
            source = watched / "input.txt"
            source.write_bytes(b"original")
            wake = threading.Event()
            primary_finished = threading.Event()
            worker = threading.local()
            replacement = b"replacement captured by both timers"

            def replace_source():
                temporary = root / "replacement"
                temporary.write_bytes(replacement)
                temporary.replace(source)

            started = threading.Barrier(2, action=replace_source)

            def wait_for_source(seconds):
                self.assertEqual(seconds, 8)
                started.wait(timeout=10)
                if worker.peer:
                    self.assertTrue(primary_finished.wait(timeout=10))

            def scan(peer):
                worker.peer = peer
                try:
                    with closing(app.db()) as connection:
                        admission = library_events.startup_scan_admission(options, peer)
                        self.assertIsNotNone(admission)
                        libraries.complete_scan(connection, data, wake, library, watched, options, revision, admission)
                finally:
                    if not peer:
                        primary_finished.set()

            with patch.object(app, "DATA", data):
                app.setup()
                with closing(app.db()) as con:
                    flow, = con.execute("SELECT id FROM flows LIMIT 1").fetchone()
                    with con, patch.object(library_events, "_registration_at", float("inf")):
                        libraries.create(con, dict(name="Startup scan", path=str(watched), flow=flow, settle=0,
                                                   file_access_interval=8, disable_filesystem_events=True))
                    library, raw, revision = con.execute("SELECT id,options,revision FROM libraries").fetchone()
                    options = json.loads(raw)
                    with patch("libraries.time.sleep", side_effect=wait_for_source), ThreadPoolExecutor(2) as pool:
                        list(pool.map(scan, (False, True)))
                    libraries.scan(con, data, wake, library, watched, options, revision)
                    queue = con.execute("SELECT job,path,source_times FROM job_sources").fetchall()
                    self.assertEqual(len(queue), 2)
                    self.assertEqual(con.execute("SELECT count(*) FROM library_files").fetchone(), (1,))
                    self.assertEqual({json.loads(times)["_scan_admission"][1] for _, _, times in queue}, {False, True})
                    for job, name, _ in queue:
                        self.assertEqual(name, str(source))
                        self.assertEqual(queued_bytes(data, job), replacement)

    def test_periodic_scan_uses_its_own_completion_for_startup_registrations(self):
        import library_events

        with closing(sqlite3.connect(":memory:")) as con:
            con.execute("""CREATE TABLE libraries (id, path, options, last_scan, revision, enabled, library_priority)""")
            for id_, session in ((1, "current"), (2, "previous")):
                options = {"interval": 16, "library_uid": f"library-{id_}", library_events.SCAN_REGISTRATION_FIELD: session}
                con.execute("INSERT INTO libraries VALUES(?,?,?,100,1,1,0)", (id_, str(id_), json.dumps(options)))
            completed = {}
            with (patch.object(library_events, "_registration_session", "current"),
                  patch.object(libraries.time, "time", return_value=105),
                  patch.object(libraries, "complete_scan", return_value=105) as complete):
                libraries.scan_pending(con, Path("/unused"), threading.Event(), respect_pause=False,
                                       startup_completions=completed)
                libraries.scan_pending(con, Path("/unused"), threading.Event(), respect_pause=False,
                                       startup_completions=completed)
            complete.assert_called_once()
            self.assertEqual(complete.call_args.args[3], 1)
            self.assertEqual(complete.call_args.args[-1], ("current", False))
            self.assertEqual(completed, {(1, "library-1", 1): 105})

    def test_startup_scan_timer_survives_disable_until_reenable(self):
        import library_events

        options = json.dumps({"library_uid": "library", "interval": 16,
                              library_events.SCAN_REGISTRATION_FIELD: "startup-session"})
        registration, disabled, enabled, removed = (Mock() for _ in range(4))
        registration.execute.return_value.fetchall.return_value = [(1, options)]
        disabled.execute.return_value.fetchone.return_value = ("/library", options, 2, False)
        enabled.execute.return_value.fetchone.return_value = ("/library", options, 3, True)
        removed.execute.return_value.fetchone.return_value = None
        db = Mock(side_effect=(registration, disabled, enabled, removed))
        clock = SimpleNamespace(now=105)
        wake = threading.Event()
        data = Path("/unused")

        def advance(seconds):
            clock.now += seconds

        with (patch.object(library_events, "_registration_session", "startup-session"),
              patch.object(libraries.time, "monotonic", side_effect=lambda: clock.now),
              patch.object(libraries.time, "sleep", side_effect=advance),
              patch.object(libraries.threading, "Thread") as thread,
              patch.object(libraries, "scanning_paused", return_value=False),
              patch.object(libraries, "complete_scan") as scan):
            libraries.start_periodic_scan_peers(db, data, wake, register_at=110)
            thread.call_args.kwargs["target"]()
            peer = thread.call_args.kwargs
            peer["target"](*peer["args"])
        scan.assert_called_once_with(enabled, data, wake, 1, "/library", json.loads(options), 3,
                                     ("startup-session", True))
        self.assertEqual(db.call_count, 4)

    def test_skipped_access_check_records_unreadable_source_without_snapshot(self):
        import app

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            watched, data = root / "watched", root / "data"
            watched.mkdir()
            source = watched / "unreadable.txt"
            payload = b"unreadable input"
            source.write_bytes(payload)

            def blocked_open(*args, **kwargs):
                raise PermissionError("The fixture disallows reading the source")

            with patch.object(app, "DATA", data), patch.object(libraries.library_inputs, "open_file", blocked_open):
                app.setup()
                with closing(app.db()) as con:
                    flow = con.execute("SELECT id FROM flows LIMIT 1").fetchone()[0]
                    settings = dict(name="Access", path=str(watched), flow=flow, settle=0)
                    with con:
                        libraries.create(con, settings)
                    options, = libraries.snapshot(con)
                    number = options["id"]
                    wake = threading.Event()
                    libraries.scan(con, data, wake, number, watched, options, 1)
                    self.assertEqual(con.execute("SELECT COUNT(*) FROM library_files").fetchone(), (0,))
                    with con:
                        libraries.create(con, dict(settings, id=number, skip_file_access_tests=True))
                    options, = libraries.snapshot(con)
                    libraries.scan(con, data, wake, number, watched, options, 2)
                    job, size = con.execute("SELECT job, input_bytes FROM report_jobs").fetchone()
                    self.assertEqual(size, len(payload))
                    self.assertFalse((data / job / "input").exists())
                    self.assertEqual(libraries.deferred_original_size(con, job), len(payload))
            self.assertEqual(source.read_bytes(), payload)

    def test_media_eligibility_and_intact_snapshot_through_both_discovery_paths(self):
        import app

        inputs = {
            "included.mp4": b"h264 fixture bytes",
            "marked.mp4": b"h264 " + b"Noctiflux".swapcase() + b" marker",
            "other-codec.mp4": b"hevc fixture bytes",
            "unrecognized.mp4": b"nonmedia fixture bytes",
        }
        expected = {"included.mp4", "marked.mp4", "unrecognized.mp4"}

        def probe(path, *, pass_fds):
            fd, = pass_fds
            self.assertEqual(Path(path).stat().st_ino, os.fstat(fd).st_ino)
            content = os.read(fd, 1024)
            if content.startswith(b"nonmedia"):
                return {"status": "unrecognized"}
            return {"status": "measured", "duration_seconds": 60, "streams": [{
                "kind": "video", "codec": content.split()[0].decode(), "width": 64, "height": 48,
            }]}

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            data = root / "data"
            wake = threading.Event()
            with patch.object(app, "DATA", data), patch("reporting._probe", side_effect=probe):
                app.setup()
                with closing(app.db()) as con:
                    flow = con.execute("SELECT id FROM flows LIMIT 1").fetchone()[0]
                    for method in ("scan", "filesystem"):
                        watched = root / method
                        watched.mkdir()
                        for name, content in inputs.items():
                            (watched / name).write_bytes(content)
                        with con:
                            libraries.create(con, dict(name=method, path=str(watched), flow=flow, settle=0,
                                file_type="video", video_codecs=["h264"], video_resolutions=[1],
                                video_max_duration=1, skip_already_processed=True))
                        options = next(item for item in libraries.snapshot(con) if item["name"] == method)
                        number = options["id"]
                        if method == "scan":
                            libraries.scan(con, data, wake, number, watched, options, 1)
                        else:
                            for name in inputs:
                                libraries.filesystem_candidate(con, data, wake, number, watched, options, 1, watched / name)
                        jobs = dict(con.execute(
                            "SELECT relative_path, job_id FROM library_files WHERE library_id=?", (number,)))
                        self.assertEqual(set(jobs), expected)
                        for name, job in jobs.items():
                            self.assertEqual(queued_bytes(data, job), inputs[name])

    def test_media_admission_uses_the_reference_scanners_active_fields(self):
        import library_media

        stored = library_media.settings({
            "audio_codecs": ["MPEG1 Layer III"],
            "audio_min_duration": 1,
            "image_codecs": ["JPEG"],
            "image_max_width": 100,
            "image_max_height": 100,
        }, {})
        with patch.object(library_media, "measured") as probe:
            self.assertTrue(library_media.allows(0, "short.m4a", "audio", stored))
            probe.assert_not_called()
            probe.return_value = {"status": "measured", "streams": [
                {"kind": "video", "codec": "mjpeg", "width": 192, "height": 144}
            ]}
            self.assertTrue(library_media.allows(0, "large.jpg", "image", stored))
            probe.return_value["streams"][0]["codec"] = "png"
            self.assertFalse(library_media.allows(0, "small.png", "image", stored))
        self.assertEqual((stored["audio_min_duration"], stored["image_max_width"]), (1, 100))

    def test_classic_path_rules_and_ignore_markers_gate_both_discovery_paths(self):
        import app

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            watched, data = root / "watch", root / "data"
            watched.mkdir()
            names = ("Exact.txt", "other/Exact.txt", "keep/Season2.txt", "skip/Season3.txt",
                     "keep/Season4.txt", "keep/Season4.txt.ffignore", "keep/deep/Season5.txt",
                     "keep/deep/.ffignore", "stage.fftemp",
                     f".noctiflux-move-{'a'*64}/Season6.txt",
                     f"keep/.noctiflux-move-stage-{'b'*32}/Season7.txt")
            for name in names:
                path = watched / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("fixture")
            expected = {"Exact.txt", "keep/Season2.txt"}
            wake = threading.Event()
            with patch.object(app, "DATA", data):
                app.setup()
                with closing(app.db()) as con:
                    flow = con.execute("SELECT id FROM flows LIMIT 1").fetchone()[0]
                    with con:
                        libraries.create(con, dict(name="Native path rules", path=str(watched), flow=flow,
                            settle=0, exclude_hidden=False, include=["=" + str(watched / "exact.txt"), "/season[0-9]+[.]txt$/"],
                            exclude=["/skip/.*[.]txt$/"], filter_syntax={"include": "simple", "exclude": "simple"}))
                    options, = libraries.snapshot(con)
                    for name in names:
                        libraries.filesystem_candidate(con, data, wake, options["id"], watched, options, 1, watched / name)
                    self.assertEqual({row[0] for row in con.execute("SELECT relative_path FROM library_files")}, expected)
                    libraries.scan(con, data, wake, options["id"], watched, options, 1)
                    self.assertEqual({row[0] for row in con.execute("SELECT relative_path FROM library_files")}, expected)

    def test_library_claim_respects_hold_order_and_shared_runner_limit(self):
        import agents
        import app
        import native_files

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            watched, data = root / "watch", root / "data"
            watched.mkdir()
            with patch.object(app, "DATA", data):
                app.setup()
                with closing(app.db()) as con:
                    flow = con.execute("SELECT id FROM flows LIMIT 1").fetchone()[0]
                    with con:
                        libraries.create(con, dict(name="Queue", path=str(watched), flow=flow, hold_minutes=1))
                        con.execute("UPDATE settings SET runners=10")
                    start = time.time()
                    with native_files.directory_fd(watched) as fd:
                        for name, size, source_age in (("b.txt", 13, 0), ("c.txt", 4, 2), ("a.txt", 7, 1)):
                            (watched / name).write_bytes(b"x" * size)
                            job = libraries.enqueue(con, data, threading.Event(), 1, 1, name, fd, name,
                                                    os.stat(name, dir_fd=fd))
                            with con:
                                con.execute("UPDATE job_sources SET source_times=json_set(source_times,'$.created_ns',?) WHERE job=?",
                                            (1700000000000000000 + source_age * 1000000000, job))
                    holds = [ready for ready, in con.execute("SELECT ready FROM reprocess_queue")]
                    self.assertEqual(len(holds), 3)
                    self.assertTrue(all(start + 60 <= ready <= time.time() + 60 for ready in holds))

                    def claim(at, *, local=True):
                        agent = agents.local_uid() if local else remote_agent
                        return agents.claim(con, app.CLAIM, data, agent, 0 if local else -1, at, local=local)[0]

                    self.assertIsNone(claim(min(holds) - 0.01))
                    ready = max(holds) + 0.01
                    orders = {0: "bca", 2: "cab", 3: "bac", 4: "cab", 5: "bac", 6: "abc"}
                    for mode in range(7):
                        with self.subTest(mode=mode), con:
                            con.execute("UPDATE libraries SET options=json_set(options,'$.processing_order',?)", (mode,))
                            sequence = ""
                            for _ in holds:
                                job, name, _ = claim(ready)
                                sequence += name[0]
                                con.execute("UPDATE jobs SET status='Running' WHERE id=?", (job,))
                            self.assertEqual(sequence if mode in orders else "".join(sorted(sequence)), orders.get(mode, "abc"))
                            con.execute("UPDATE jobs SET status='Queued'")
                    with con:
                        remote_agent = agents.observe(con, "Polling", None, {}, ready)
                        con.execute("UPDATE libraries SET options=json_set(options,'$.max_runners',1)")
                        job, *_ = claim(ready, local=False)
                        con.execute("UPDATE jobs SET status='Stopping' WHERE id=?", (job,))
                        self.assertIsNone(claim(ready))
                        self.assertIsNone(claim(ready, local=False))
                        con.execute("UPDATE jobs SET status='Complete' WHERE id=?", (job,))
                        self.assertIsNotNone(claim(ready))

    def test_discovery_uses_processed_size_allowance_and_download_library_rules(self):
        import app
        import job_lifecycle
        import public_files

        cases = (
            ("empty", {"size": 0, "initial_size": 0}, "Complete", True),
            ("empty-growing", {"size": 1, "initial_size": 0}, "Complete", True),
            ("empty-ignored", {"size": 0, "initial_size": 0, "ignore_file_size_changes": True}, "Complete", False),
            ("boundary", {"size": 1032}, "Complete", False),
            ("outside", {"size": 1033}, "Complete", True),
            ("ignored", {"size": 1420, "ignore_file_size_changes": True}, "Complete", False),
            ("download", {"size": 1000, "downloads_directory": True}, "Complete", True),
            ("download-failed", {"size": 1500, "downloads_directory": True}, "Failed", False),
            ("download-with-ignore", {"size": 1000, "downloads_directory": True,
                                      "ignore_file_size_changes": True}, "Complete", True),
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            data = root / "data"
            data.mkdir()
            wake = threading.Event()
            with patch.object(app, "DATA", data):
                app.setup()
                with closing(app.db()) as con:
                    con.create_function("snapshot_bytes", 1, lambda key: public_files.snapshot_bytes(data, key))
                    flow = con.execute("SELECT id FROM flows LIMIT 1").fetchone()[0]
                    for number, (name, options, status, rediscover) in enumerate(cases, 1):
                        with self.subTest(name=name):
                            folder = root / name
                            folder.mkdir()
                            source = folder / "download.txt"
                            initial_size = options.get("initial_size", 1000)
                            original_bytes = b"a" * initial_size
                            source.write_bytes(original_bytes)
                            size = options["size"]
                            with con:
                                libraries.create(con, {"name": name, "path": str(folder), "settle": 0, "flow": flow,
                                                       **{key: value for key, value in options.items() if key not in {"size", "initial_size"}}})
                            model = next(item for item in libraries.snapshot(con) if item["name"] == name)
                            libraries.scan(con, data, wake, number, folder, model, 1)
                            prior = con.execute("SELECT job_id FROM library_files WHERE library_id=?", (number,)).fetchone()[0]
                            with con:
                                con.execute("UPDATE jobs SET status=? WHERE id=?", (status, prior))
                            if size != initial_size:
                                source.write_bytes(b"b" * size)
                            libraries.scan(con, data, wake, number, folder, model, 1)
                            current = con.execute("SELECT job_id FROM library_files WHERE library_id=?", (number,)).fetchone()[0]
                            self.assertEqual(current != prior, rediscover)
                            if rediscover:
                                self.assertIsNone(public_files.file_row(con, prior))
                                self.assertIsNotNone(public_files.file_row(con, current))
                                self.assertFalse((data / prior / "input").exists())
                                self.assertEqual(len(queued_bytes(data, current)), size)
                                public_files.process_file(con, data, wake, "127.0.0.1",
                                                          str(source), model["library_uid"])
                                self.assertEqual(con.execute("SELECT status FROM jobs WHERE id=?", (prior,)).fetchone(), ("Complete",))
                                with con:
                                    con.execute("DELETE FROM replaced_library_jobs WHERE job=?", (prior,))
                                    libraries.setup(con)
                                self.assertTrue(libraries.is_replaced(con, prior))
                                job_lifecycle.delete(con, data, [prior], True, lambda *_: None)
                                self.assertTrue(source.exists())
                                libraries.scan(con, data, wake, number, folder, model, 1)
                                self.assertEqual(con.execute("SELECT job_id FROM library_files WHERE library_id=?", (number,)).fetchone(), (current,))

    def test_watcher_edits_use_saved_roots_on_next_start(self):
        import library_events

        with tempfile.TemporaryDirectory() as directory, closing(sqlite3.connect(":memory:")) as con:
            root = Path(directory)
            original, replacement, eventless = (root / label for label in ("original", "replacement", "eventless"))
            for folder in (original, replacement, eventless):
                folder.mkdir()
            con.execute("CREATE TABLE libraries (id, path, options, revision, enabled)")

            def save(library, uid, folder, *, disable_events=False, enabled=True):
                options = json.dumps({"library_uid": uid, "disable_filesystem_events": disable_events})
                con.execute("DELETE FROM libraries WHERE id=?", (library,))
                con.execute("INSERT INTO libraries VALUES(?,?,?,1,?)", (library, str(folder), options, enabled))

            def watched(events):
                return {path for _, _, path, _, _ in events.sync(con)}

            def event_loop():
                observer = Mock(emitters=())
                observer.schedule.side_effect = lambda handler, path, *, recursive: Path(path)
                return library_events.LibraryEvents(observer, root, threading.Event())

            save(1, "original-library", original)
            save(2, "eventless-library", eventless, disable_events=True)
            events = event_loop()
            self.assertEqual(watched(events), {original})
            save(1, "original-library", replacement)
            save(2, "eventless-library", eventless)
            self.assertEqual(watched(events), {original})
            self.assertEqual(watched(event_loop()), {replacement, eventless})

            save(1, "original-library", original, disable_events=True)
            self.assertEqual(watched(events), set())
            save(1, "original-library", original)
            self.assertEqual(watched(events), {original})
            save(1, "original-library", original, enabled=False)
            self.assertEqual(watched(events), set())
            save(1, "new-library", replacement)
            self.assertEqual(watched(events), {replacement})

    def test_watcher_registration_uses_the_first_committed_model_even_between_polls(self):
        import app
        import library_events

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            data = root / "data"
            data.mkdir()
            paths = {name: root / name for name in ("control", "saved", "edited", "rapid", "original", "replacement")}
            for path in paths.values():
                path.mkdir()
            with patch.object(app, "DATA", data):
                app.setup()
                with closing(app.db()) as con:
                    flow = con.execute("SELECT id FROM flows LIMIT 1").fetchone()[0]

                    def register(name, enabled=False):
                        libraries.create(con, {"name": name, "path": str(paths[name]), "flow": flow, "enabled": enabled})
                        return con.execute("SELECT id FROM libraries WHERE name=?", (name,)).fetchone()[0]

                    def active_roots():
                        observer = Mock(emitters=())
                        observer.schedule.side_effect = lambda handler, path, *, recursive: Path(path)
                        events = library_events.LibraryEvents(observer, root, threading.Event())
                        return {path for _, _, path, _, _ in events.sync(con)}

                    with con:
                        register("control", enabled=True)
                        saved = register("saved")
                        edited = register("edited")
                        original = register("original", enabled=True)
                    with patch.object(library_events, "_registration_session", "current-server"):
                        with con:
                            rapid = register("rapid")
                            libraries.set_enabled(con, rapid, True)
                            libraries.set_enabled(con, saved, True)
                            libraries.create(con, {"id": edited, "name": "edited", "path": str(paths["edited"]),
                                                   "flow": flow, "enabled": False, "description": "still disabled"})
                            libraries.set_enabled(con, edited, True)
                            libraries.create(con, {"id": original, "name": "original", "path": str(paths["replacement"]),
                                                   "flow": flow, "enabled": True})
                        self.assertEqual(active_roots(), {paths["control"], paths["original"]})
                        self.assertTrue(all(library_events.REGISTRATION_FIELD not in item for item in libraries.snapshot(con)))
                    with patch.object(library_events, "_registration_session", "restarted-server"):
                        self.assertEqual(active_roots(), {paths[name] for name in ("control", "saved", "edited", "rapid", "replacement")})

    def test_attached_root_and_saved_root_keep_separate_inputs_with_the_same_name(self):
        import agents
        import app
        import library_events

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            original, replacement, data = (root / name for name in ("original", "replacement", "data"))
            original.mkdir()
            replacement.mkdir()
            wake = threading.Event()
            with patch.object(app, "DATA", data):
                app.setup()
                with closing(app.db()) as con:
                    flow, = con.execute("SELECT id FROM flows LIMIT 1").fetchone()
                    options = {"name": "Watched", "flow": flow, "path": str(original),
                               "settle": 0, "skip_file_access_tests": True, "max_runners": 3}
                    with con:
                        libraries.create(con, options)
                    previous = original / "previous.txt"
                    previous.write_bytes(b"tracked before edit")
                    folder, = libraries.snapshot(con)
                    library = folder["id"]
                    libraries.scan(con, data, wake, library, original, folder, 1)
                    prior, = con.execute("SELECT job FROM job_sources WHERE path=?", (str(previous),)).fetchone()

                    old = original / "same.txt"
                    new = replacement / "same.txt"
                    old.write_bytes(b"captured from original")
                    new.write_bytes(b"captured from replacement")
                    with con:
                        libraries.create(con, {**options, "id": library, "path": str(replacement)})
                        con.execute("UPDATE jobs SET status='Complete' WHERE id=?", (prior,))
                    self.assertEqual(libraries.tracked_source(con, prior).root, original)
                    observer = Mock(emitters=())
                    events = library_events.LibraryEvents(observer, data, wake)
                    active = events.sync(con)
                    (key,) = active
                    self.assertEqual(key[2], original)
                    current, revision = active[key]
                    for source in (previous, old, old):
                        libraries.filesystem_candidate(con, data, wake, library, original, current, revision, source)
                    libraries.scan(con, data, wake, library, replacement, current, revision)
                    jobs = {Path(path): job for path, job in con.execute("SELECT path,job FROM job_sources")}
                    self.assertEqual(set(jobs), {previous, old, new})
                    self.assertEqual(jobs[previous], prior)
                    self.assertEqual(libraries.tracked_source(con, jobs[old]).index_path, str(old))
                    self.assertEqual(libraries.tracked_source(con, jobs[new]).index_path, "same.txt")

                    old.write_bytes(b"updated content from original")
                    new.write_bytes(b"updated content from replacement")
                    for source in (old, new):
                        job = jobs[source]
                        with con:
                            con.execute("BEGIN IMMEDIATE")
                            selected, _ = agents.claim(con, app.CLAIM, data, agents.local_uid(), 0, time.time(),
                                                       local=True, only=job)
                            self.assertEqual(selected[0], job)
                        self.assertEqual(queued_bytes(data, job), source.read_bytes())
                        self.assertEqual(libraries.tracked_source(con, jobs[source]).root, source.parent)

                    with patch.object(library_events, "_registration_session", "next-server"):
                        restarted = library_events.LibraryEvents(Mock(emitters=()), data, wake)
                        self.assertEqual({key[2] for key in restarted.sync(con)}, {replacement})
                    self.assertEqual(con.execute("SELECT COUNT(*) FROM library_files").fetchone(), (3,))

    def test_watcher_startup_registers_mutations_before_loading_persisted_models(self):
        import library_events

        with tempfile.TemporaryDirectory() as directory, closing(sqlite3.connect(":memory:")) as con:
            root = Path(directory).resolve()
            saved, early, late = (root / name for name in ("saved", "early", "late"))
            for folder in (saved, early, late):
                folder.mkdir()
            con.execute("CREATE TABLE libraries (id, path, options, revision, enabled)")
            con.execute("INSERT INTO libraries VALUES(1,?,'{}',1,1)", (str(saved),))
            observer = Mock(emitters=())
            observer.schedule.side_effect = lambda handler, path, *, recursive: Path(path)
            events = library_events.LibraryEvents(observer, root, threading.Event())
            clock = SimpleNamespace(now=4.0)

            def active_roots():
                return {folder for _, _, folder, _, _ in events.sync(con)}

            with (patch.object(library_events, "_registration_at", 10.0),
                  patch.object(library_events, "time", SimpleNamespace(monotonic=lambda: clock.now))):
                self.assertEqual(active_roots(), set())
                early_options = {}
                library_events.retain_registration(early_options, early, True, ({}, early, False))
                con.execute("INSERT INTO libraries VALUES(2,?,?,1,1)", (str(early), json.dumps(early_options)))
                self.assertEqual(active_roots(), {early})
                clock.now = 11.0
                late_options = {}
                library_events.retain_registration(late_options, late, True, ({}, late, False))
                con.execute("INSERT INTO libraries VALUES(3,?,?,1,1)", (str(late), json.dumps(late_options)))
                self.assertEqual(active_roots(), {early, saved})

    def test_watcher_starts_the_overlap_peer_on_darwin_and_linux(self):
        import library_events

        for platform, roles in (("darwin", [False, True]), ("linux", [False, True]), ("win32", [False])):
            with self.subTest(platform=platform):
                observer, thread = Mock(), Mock()
                with (patch.dict(sys.modules, {"watchdog.observers":SimpleNamespace(Observer=observer)}),
                      patch.object(library_events.sys, "platform", platform),
                      patch.object(library_events.threading, "Thread", thread),
                      patch.object(library_events, "_registration_at", 0.0)):
                    library_events.start(Mock(), Path("/unused"), Mock())
                events = [call.kwargs["args"][0] for call in thread.call_args_list]
                self.assertEqual([watcher.startup_peer for watcher in events], roles)
                self.assertTrue(all(watcher.track_overlap == (len(roles) == 2) for watcher in events))
                self.assertEqual(observer.call_count, len(roles))
                self.assertEqual(thread.return_value.start.call_count, len(roles))

    def test_only_early_registered_watcher_has_a_startup_peer(self):
        import library_events

        with tempfile.TemporaryDirectory() as directory, closing(sqlite3.connect(":memory:")) as con:
            root = Path(directory).resolve()
            con.execute("CREATE TABLE libraries (id, path, options, revision, enabled)")
            clock = SimpleNamespace(now=4.0)

            def register(number, name, *, save=True):
                folder = root / name
                folder.mkdir()
                options = {}
                if save:
                    library_events.retain_registration(options, folder, True)
                con.execute("INSERT INTO libraries VALUES(?,?,?,1,1)", (number, str(folder), json.dumps(options)))

            observer = Mock(emitters=())
            observer.schedule.side_effect = lambda handler, path, *, recursive: Path(path)
            peer = library_events.LibraryEvents(observer, root, threading.Event(), track_overlap=True, startup_peer=True)
            with (patch.object(library_events, "_registration_at", 10.0),
                  patch.object(library_events, "time", SimpleNamespace(monotonic=lambda: clock.now))):
                register(1, "early")
                register(2, "persisted", save=False)
                self.assertEqual(peer.sync(con), {})
                clock.now = 11.0
                register(3, "settled")
                self.assertEqual({key[2].name for key in peer.sync(con)}, {"early"})
                with patch.object(library_events, "_registration_session", "restarted-server"):
                    self.assertEqual(peer.sync(con), {})

    def test_overlapping_watcher_admission_requires_two_unseen_reads(self):
        import app

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            watched, data = root / "watched", root / "data"
            watched.mkdir()
            racing, ordered, scanned = (watched / name for name in ("racing.txt", "ordered.txt", "scanned.txt"))
            for source in (racing, ordered, scanned):
                source.write_bytes(source.name.encode())
            wake = threading.Event()
            with patch.object(app, "DATA", data):
                app.setup()
                with closing(app.db()) as con:
                    flow, = con.execute("SELECT id FROM flows LIMIT 1").fetchone()
                    with con:
                        libraries.create(con, dict(name="Watch", path=str(watched), flow=flow, settle=0,
                                                   skip_file_access_tests=True))
                    library, raw, revision = con.execute("SELECT id,options,revision FROM libraries").fetchone()
                    options = json.loads(raw)

                def arrive(source, lane):
                    with closing(app.db()) as con:
                        libraries.filesystem_candidate(con, data, wake, library, watched, options, revision, source,
                                                       watcher_admission=("boot", lane))

                barrier = threading.Barrier(2, timeout=8)
                copy = libraries.shutil.copyfileobj

                def after_unseen_read(src, target, *args, **kwargs):
                    barrier.wait()
                    copy(src, target, *args, **kwargs)

                with patch.object(libraries.shutil, "copyfileobj", side_effect=after_unseen_read):
                    with ThreadPoolExecutor(max_workers=2) as pool:
                        first = pool.submit(arrive, racing, False)
                        second = pool.submit(arrive, racing, True)
                        first.result(timeout=12)
                        second.result(timeout=12)

                arrive(ordered, False)
                arrive(ordered, True)
                with closing(app.db()) as con:
                    libraries.scan(con, data, wake, library, watched, options, revision)
                arrive(scanned, False)
                arrive(scanned, True)

                with closing(app.db()) as con:
                    rows = con.execute("SELECT q.job_id,s.relative,s.source_times FROM library_queue q "
                                       "JOIN job_sources s ON s.job=q.job_id").fetchall()
                    self.assertEqual(sorted(row[1] for row in rows), ["ordered.txt", "racing.txt", "racing.txt", "scanned.txt"])
                    canonical = dict(con.execute("SELECT relative_path,job_id FROM library_files"))
                    self.assertEqual(set(canonical), {source.name for source in (racing, ordered, scanned)})
                    self.assertEqual({json.loads(raw)["_watcher_admission"][1] for _, name, raw in rows
                                      if name == racing.name}, {False, True})
                    for job, relative, _ in rows:
                        self.assertEqual(queued_bytes(data, job), relative.encode())

    def test_live_input_mode_edits_keep_the_registered_native_filter_until_restart(self):
        import library_events

        with tempfile.TemporaryDirectory() as directory, closing(sqlite3.connect(":memory:")) as con:
            root = Path(directory).resolve()
            folders_to_files = root / "folders-to-files"
            files_to_folders = root / "files-to-folders"
            folders_to_files.mkdir()
            files_to_folders.mkdir()
            con.execute("CREATE TABLE libraries (id, path, options, revision, enabled)")

            def save(library, folder, initial_mode, saved_mode):
                initial = {"input_type": initial_mode, "recursive": False}
                library_events.retain_registration(initial, folder, True)
                current = {"input_type": saved_mode, "recursive": True}
                library_events.retain_registration(current, folder, True, (initial, folder, True))
                con.execute("INSERT INTO libraries VALUES(?,?,?,2,1)", (library, str(folder), json.dumps(current)))

            def active():
                observer = Mock(emitters=())
                observer.schedule.side_effect = lambda handler, path, *, recursive: Path(path)
                events = library_events.LibraryEvents(observer, root, threading.Event())
                return events.sync(con)

            save(1, folders_to_files, "folder", "file")
            save(2, files_to_folders, "file", "folder")
            before_restart = active()
            self.assertEqual({key[0]: (key[3:], options["input_type"]) for key, (options, _) in before_restart.items()},
                             {1: ((True, True), "file"), 2: ((False, True), "folder")})

            def delivered(keys):
                observations = []

                def record(key, path, *, changed):
                    observations.append((key[0], path.relative_to(key[2]).as_posix()))

                for key in keys:
                    handler = library_events.WatchHandler(key, record)
                    for name, is_directory in (("album", True), ("top.txt", False), ("nested/deep.txt", False)):
                        target = key[2] / name
                        handler.dispatch(SimpleNamespace(event_type="moved", is_directory=is_directory,
                                                         src_path=str(target.with_suffix(".fftemp")), dest_path=str(target)))
                return set(observations)

            self.assertEqual(delivered(before_restart), {(1, "album"), (1, "top.txt"),
                                                        (2, "top.txt"), (2, "nested/deep.txt")})
            with patch.object(library_events, "_registration_session", "restarted-server"):
                self.assertEqual(delivered(active()), {(1, "top.txt"), (1, "nested/deep.txt"),
                                                       (2, "album"), (2, "top.txt")})

    def test_filesystem_event_filters_and_suppression_leave_full_scan_available(self):
        import app
        import library_events

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            watched, data = root / "watched", root / "data"
            watched.mkdir()
            data.mkdir()
            (watched / ".hidden").mkdir()
            ready = watched / "Ready.txt"
            suppressed = watched / "Suppress.txt"
            hidden = watched / ".hidden" / "inside.txt"
            stage = watched / "temporary.fftemp"
            for path in (ready, suppressed, hidden, stage):
                path.write_text(path.name)
            wake = threading.Event()
            with patch.object(app, "DATA", data):
                app.setup()
                with closing(app.db()) as con:
                    flow = con.execute("SELECT id FROM flows LIMIT 1").fetchone()[0]
                    with con:
                        libraries.create(con, {"name": "Watch", "path": str(watched), "flow": flow,
                                               "settle": 0, "schedule": [[] for _ in range(7)]})
                    library, raw, revision = con.execute("SELECT id,options,revision FROM libraries").fetchone()
                    options = json.loads(raw)
                    key = library, options["library_uid"], watched, False, True
                    events = library_events.LibraryEvents(None, data, wake)
                    handler = library_events.WatchHandler(key, events.record)
                    active = {key: (options, revision)}
                    clock = SimpleNamespace(now=time.monotonic())

                    def check_events():
                        for seconds in (5, 10, 10, 5):
                            clock.now += seconds
                            events.process(con, active)

                    with patch.object(library_events, "time", SimpleNamespace(monotonic=lambda: clock.now, time=time.time)):
                        library_events.ignore_path(str(suppressed).upper())
                        for path in (ready, suppressed, hidden, stage):
                            handler.dispatch(SimpleNamespace(event_type="created", is_directory=False, src_path=str(path)))
                        check_events()
                        ready.write_bytes(b"x" * 128)
                        events.record(key, ready)
                        check_events()
                        self.assertEqual(con.execute("SELECT COUNT(*) FROM jobs").fetchone(), (1,))
                        with con:
                            con.execute("UPDATE jobs SET status='Complete'")
                        events.record(key, ready)
                        check_events()
                        self.assertEqual(con.execute("SELECT COUNT(*) FROM jobs").fetchone(), (2,))
                    self.assertEqual(con.execute("SELECT relative_path FROM library_files").fetchall(), [(ready.name,)])
                    self.assertEqual(con.execute("SELECT last_scan FROM libraries").fetchone(), (0.0,))
                    libraries.scan_pending(con, data, wake)
                    seen = {name for name, in con.execute("SELECT relative_path FROM library_files")}
                    self.assertIn(suppressed.name, seen)
                    self.assertNotIn(str(hidden.relative_to(watched)), seen)

    def test_file_watcher_uses_native_directory_notifications(self):
        import library_events

        watched = Path("/fixture/library")
        key = 1, "library-uid", watched, False, True
        existing = watched / "arrival" / "existing.txt"
        moved = watched / "renamed" / "existing.txt"
        new_file = watched / "arrival" / "new.txt"
        events = (
            SimpleNamespace(event_type="created", is_directory=False, src_path=str(existing), is_synthetic=True),
            SimpleNamespace(event_type="moved", is_directory=False, src_path=str(existing),
                            dest_path=str(moved), is_synthetic=True),
            SimpleNamespace(event_type="created", is_directory=False, src_path=str(new_file), is_synthetic=False),
        )
        expectations = {"darwin": [(new_file, True)], "win32": [(new_file, True)],
                        "linux": [(new_file, True)]}
        for platform, expected in expectations.items():
            with self.subTest(platform=platform), patch.object(library_events.sys, "platform", platform):
                recorded = []
                handler = library_events.WatchHandler(key, lambda _, path, *, changed: recorded.append((path, changed)))
                for event in events:
                    handler.dispatch(event)
                self.assertEqual(recorded, expected)

    def test_folder_watcher_queues_renames_from_the_watched_tree(self):
        import library_events

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            watched = root / "library"
            key = 1, "library-uid", watched, True, True
            recorded = []
            handler = library_events.WatchHandler(key, lambda _, path, *, changed: recorded.append((path, changed)))

            def event(kind, source, destination="", *, is_directory=True):
                handler.dispatch(SimpleNamespace(event_type=kind, src_path=str(source), dest_path=str(destination),
                                                 is_directory=is_directory))

            event("created", watched / "new")
            event("modified", watched / "existing")
            event("modified", watched / "existing" / "child", is_directory=False)
            event("moved", root / "outside", watched / "arrived")
            event("moved", "", watched / "unpaired")
            event("moved", watched / "prior", watched / "upper" / "nested")
            event("moved", watched / "prior", watched / "pending.fftemp")
            event("moved", watched / "prepared.fftemp", watched / "renamed")
            self.assertEqual(recorded, [(watched / "renamed", False)])

    def test_watcher_checks_mtime_then_uses_the_current_bytes_at_admission(self):
        import app
        import library_events

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            watched, data = root / "watched", root / "data"
            watched.mkdir()
            data.mkdir()
            early, during, late, removed = (watched / f"{name}.txt" for name in ("early", "during", "late", "removed"))
            wake = threading.Event()
            with patch.object(app, "DATA", data):
                app.setup()
                with closing(app.db()) as con:
                    flow, = con.execute("SELECT id FROM flows LIMIT 1").fetchone()
                    with con:
                        libraries.create(con, {"name": "Watch", "path": str(watched), "flow": flow,
                                               "settle": 0, "schedule": [[] for _ in range(7)]})
                    library, raw, revision = con.execute("SELECT id,options,revision FROM libraries").fetchone()
                    options = json.loads(raw)
                    key = library, options["library_uid"], watched, False, True
                    events = library_events.LibraryEvents(None, data, wake)
                    active = {key: (options, revision)}
                    clock = SimpleNamespace(now=1000)

                    def tick(elapsed):
                        clock.now = 1000 + elapsed
                        events.process(con, active)

                    def write(source, payload):
                        source.write_bytes(payload)
                        os.utime(source, (clock.now, clock.now))
                        events.record(key, source, changed=True)

                    def input_bytes():
                        return {name: queued_bytes(data, job)
                                for name, job in con.execute("SELECT relative_path,job_id FROM library_files")}

                    with patch.object(library_events, "time", SimpleNamespace(monotonic=lambda: clock.now, time=time.time)):
                        for source in (early, during, late, removed):
                            write(source, b"original")
                        tick(5)
                        tick(12)
                        write(early, b"changed before the check")
                        removed.unlink()
                        tick(15)
                        tick(17)
                        tick(22)
                        write(during, b"changed during the check")
                        tick(25)
                        tick(27)
                        tick(28)
                        write(late, b"changed after the check")
                        self.assertEqual(input_bytes(), {})
                        tick(30)
                        self.assertEqual(input_bytes(), {"early.txt": b"changed before the check",
                                                        "late.txt": b"changed after the check"})
                        tick(51)
                        write(during, b"changed again")
                        tick(56)
                        tick(66)
                        tick(76)
                        self.assertNotIn("during.txt", input_bytes())
                    self.assertEqual(con.execute("SELECT last_scan FROM libraries").fetchone(), (0.0,))
                    libraries.scan_pending(con, data, wake)
                    self.assertEqual(input_bytes()["during.txt"], b"changed again")
                    self.assertNotIn("removed.txt", input_bytes())

    def test_watcher_respects_active_source_prefix_and_attempt_working_path(self):
        import app
        import library_events
        import reporting

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            watched, data = root / "watched", root / "data"
            watched.mkdir()
            data.mkdir()
            paths = [watched / path for path in (
                "Occupied-more/movie.txt", "Occupied/neighbor.txt", "Elsewhere/control.txt",
                "Elsewhere/selected.txt", "Elsewhere/stale.txt",
            )]
            for path in paths:
                path.parent.mkdir(exist_ok=True)
                path.write_bytes(path.name.encode())
            wake = threading.Event()
            with patch.object(app, "DATA", data):
                app.setup()
                with closing(app.db()) as con:
                    flow, = con.execute("SELECT id FROM flows LIMIT 1").fetchone()
                    with con:
                        libraries.create(con, {"name": "Watch", "path": str(watched), "flow": flow,
                                               "settle": 0, "extensions": [".txt"]})
                        con.execute("INSERT INTO jobs VALUES('watcher-running','movie.dat','fixture','[]','Running','','')")
                        con.execute("INSERT INTO job_sources(job,path,relative) VALUES(?,?,?)",
                                    ("watcher-running", str(watched / "Occupied-more" / "MOVIE.dat"), "MOVIE.dat"))
                        con.execute("INSERT INTO leases VALUES('watcher-running','active-token',?,'fixture')",
                                    (time.time() + 60,))
                    library, raw, revision = con.execute("SELECT id,options,revision FROM libraries").fetchone()
                    options = json.loads(raw)
                    key = library, options["library_uid"], watched, False, True
                    active = {key: (options, revision)}
                    events = library_events.LibraryEvents(None, data, wake)
                    clock = SimpleNamespace(now=1000)

                    def tick(elapsed):
                        clock.now = 1000 + elapsed
                        events.process(con, active)

                    def names():
                        return {name for name, in con.execute("SELECT relative_path FROM library_files")}

                    with patch.object(library_events, "time", SimpleNamespace(monotonic=lambda: clock.now, time=time.time)):
                        self.addCleanup(reporting.clear_step, "watcher-running")
                        reporting.begin_step("watcher-running", "expired-token", "p", "Sleep",
                                             working_path=str(watched / "Elsewhere" / "stale.dat"))
                        self.assertNotIn(library_events.path_stem(str(paths[4])), library_events.active_paths(con)[1])
                        reporting.begin_step("watcher-running", "active-token", "p", "Sleep",
                                             working_path=str(watched / "Elsewhere" / "SELECTED.dat"))
                        for path in paths:
                            events.record(key, path)
                        tick(10)
                        tick(20)
                        tick(25)
                        self.assertEqual(names(), {"Elsewhere/control.txt", "Elsewhere/stale.txt"})
                        tick(50)
                        self.assertEqual(names(), {"Elsewhere/control.txt", "Elsewhere/stale.txt", "Occupied/neighbor.txt"})
                    with con:
                        con.execute("UPDATE jobs SET status='Complete' WHERE id='watcher-running'")
                    self.assertEqual(library_events.active_paths(con), ((), set()))
                    self.assertEqual(con.execute("SELECT last_scan FROM libraries").fetchone(), (0.0,))
                    libraries.scan_pending(con, data, wake)
                    self.assertEqual(names(), {path.relative_to(watched).as_posix() for path in paths})

    def test_watch_event_retries_for_exclusive_file_access_until_its_budget_expires(self):
        import app
        import library_events

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            watched, data = root / "watched", root / "data"
            watched.mkdir()
            data.mkdir()
            release = {"control.txt": 0, "released.txt": 18, "expired.txt": 66}
            for filename in release:
                (watched / filename).write_bytes(filename.encode())
            wake = threading.Event()
            with patch.object(app, "DATA", data):
                app.setup()
                with closing(app.db()) as con:
                    flow, = con.execute("SELECT id FROM flows LIMIT 1").fetchone()
                    with con:
                        libraries.create(con, {"name": "Watch", "path": str(watched), "flow": flow,
                                               "settle": 0, "skip_file_access_tests": True})
                    library, raw, revision = con.execute("SELECT id,options,revision FROM libraries").fetchone()
                    options = json.loads(raw)
                    key = library, options["library_uid"], watched, False, True
                    active = {key: (options, revision)}
                    events = library_events.LibraryEvents(None, data, wake)
                    clock = SimpleNamespace(now=1000)
                    attempts = {filename: [] for filename in release}
                    first_seen = {}

                    def availability(_, path):
                        elapsed = clock.now - 1000
                        attempts[path.name].append(elapsed)
                        if elapsed < release[path.name]:
                            raise BlockingIOError("File is locked")
                        return True

                    def tick(elapsed):
                        clock.now = 1000 + elapsed
                        events.process(con, active)
                        for name, in con.execute("SELECT relative_path FROM library_files"):
                            first_seen.setdefault(name, elapsed)

                    with (patch.object(library_events, "time", SimpleNamespace(monotonic=lambda: clock.now, time=time.time)),
                          patch.object(library_events, "check_changed_file", side_effect=availability)):
                        for filename in release:
                            events.record(key, watched / filename, changed=True)
                        for elapsed in range(91):
                            tick(elapsed)
                        self.assertEqual(first_seen, {"control.txt": 30, "released.txt": 45})
                        self.assertEqual(attempts["expired.txt"], list(range(5, 63, 3)))
                        events.record(key, watched / "expired.txt", changed=True)
                        for elapsed in range(91, 121):
                            tick(elapsed)
                        self.assertEqual(first_seen["expired.txt"], 120)
                    self.assertEqual(con.execute("SELECT last_scan FROM libraries").fetchone(), (0.0,))

    def test_folder_original_size_is_published_by_completed_attempts(self):
        import app
        import job_records
        import public_files
        import queue_controls
        import reporting

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            watched, data = root / "library", root / "data"
            (watched / "album").mkdir(parents=True)
            payload = b"folder measurements"
            (watched / "album" / "track.txt").write_bytes(payload)
            with patch.object(app, "DATA", data):
                app.setup()
                with closing(app.db()) as con:
                    public_files.prepare_queries(con, data)
                    flow, = con.execute("SELECT id FROM flows LIMIT 1").fetchone()
                    with con:
                        libraries.create(con, dict(name="Albums", path=str(watched), flow=flow,
                                                   input_type="folder", settle=0))
                    libraries.scan_pending(con, data, threading.Event())
                    job, = con.execute("SELECT job_id FROM library_files").fetchone()
                    # A worker can have an internal size before the attempt records its result.
                    with con:
                        con.execute("UPDATE report_jobs SET input_bytes=? WHERE job=?", (len(payload), job))
                    for state in ("Queued", "Running", "Stopping"):
                        with con:
                            con.execute("UPDATE jobs SET status=? WHERE id=?", (state, job))
                        self.assertEqual(job_records.details(con, data, job)["original_bytes"], 0)
                        self.assertEqual(public_files.file_row(con, job)["original_size"], 0)
                    with con:
                        con.execute("UPDATE jobs SET status='Failed' WHERE id=?", (job,))
                        reporting.record_sizes(con, job, data / job)
                        queue_controls.apply(con, job, "retry")
                    self.assertEqual(job_records.details(con, data, job)["original_bytes"], len(payload))
                    self.assertEqual(public_files.file_row(con, job)["original_size"], len(payload))
                    with con:
                        con.execute("DELETE FROM jobs WHERE id=?", (job,))
                    self.assertFalse(con.execute("SELECT 1 FROM reported_folder_original_sizes").fetchone())

    def test_relative_path_preserves_empty_record_and_legacy_fallbacks(self):
        with closing(sqlite3.connect(":memory:")) as con:
            con.executescript("""
                CREATE TABLE job_sources(job TEXT,relative TEXT);
                CREATE TABLE library_files(job_id TEXT,relative_path TEXT);
                CREATE TABLE drop_submissions(job TEXT,relative TEXT);
                INSERT INTO job_sources VALUES('queued','');
                INSERT INTO library_files VALUES('queued','scan/file');
                INSERT INTO drop_submissions VALUES('queued','drop/file');
            """)
            self.assertEqual(libraries.original_relative(con,"queued"), "")
            con.execute("UPDATE job_sources SET relative=NULL")
            self.assertEqual(libraries.original_relative(con,"queued"), "scan/file")
            con.execute("DELETE FROM library_files")
            self.assertEqual(libraries.original_relative(con,"queued"), "drop/file")
            self.assertIsNone(libraries.original_relative(con,"absent"))

    def test_library_delivery_and_collision_recovery(self):
        with tempfile.TemporaryDirectory() as root:
            base = Path(root)
            watch = base / "watch"
            watch.mkdir()
            finished = watch / "finished"
            finished.mkdir()
            (watch / "album").mkdir()
            source = watch / "album" / "original.txt"
            source.write_text("original")
            (watch / "skip.mp3").write_bytes(b"audio")
            data = base / "data"
            data.mkdir()
            def db():
                return sqlite3.connect(data / "queue.sqlite")
            with closing(db()) as con, con:
                con.executescript("""CREATE TABLE jobs(id,name,flow,steps,status,stage,result);
                    CREATE TABLE flows(id INTEGER PRIMARY KEY,name,steps);
                    INSERT INTO flows VALUES(1,'Copy','["Copy file"]');""")
                libraries.setup(con)
                import reporting
                reporting.setup(con, data)
                params = dict(name="Media", path=str(watch), flow=1, settle=0,
                              destination=str(finished), collision="unique", file_type="ebook", extensions=["mp3"])
                libraries.create(con, params)
            libraries.scan_due(db, data, threading.Event())
            with closing(db()) as con, con:
                [(key,)] = con.execute("SELECT id FROM jobs").fetchall()
                import uuid
                self.assertEqual(libraries.workflow_library_context(con, key, "original.txt"), {
                    "libraryFile.Uid": str(uuid.UUID(key)), "libraryFile.Name": str(source.resolve()),
                    "library.name": "Media", "library.path": str(watch.resolve()),
                    "LibraryExtensions": {"Extensions":["mp3"], "Filters":[], "ExclusionFilters":[],
                                          "ExcludeHidden":True, "FileTypes":6},
                })
                options = json.loads(con.execute("SELECT options FROM libraries").fetchone()[0])
                for mode, replace in (("new_location", False), ("replace", True)):
                    options.update(output_mode=mode, unprocessed="move", completion="delete_file")
                    con.execute("UPDATE libraries SET options=?", (json.dumps(options),))
                    output = libraries.workflow_library_context(con, key, "original.txt")["LibraryOutput"]
                    self.assertEqual(output, {"ReplaceOriginal":replace, "OutputDestination":str(finished.resolve()),
                                              "AlwaysMove":True, "OnCompletion":1})
                options.update(output_mode="existing", unprocessed="leave", completion="keep")
                con.execute("UPDATE libraries SET options=?", (json.dumps(options),))
                uid = libraries.snapshot(con)[0]["library_uid"]
                self.assertEqual(libraries.job_library_uid(con,key),uid)
                import graph, interchange
                branch = {"start":"source","nodes":[
                    {"id":"source","native":interchange.LIBRARY,"model":{"library":{"id":uid,"name":"Old name"}},
                     "ports":{"1":"copy","2":None}},
                    {"id":"copy","op":"Copy file","next":None}]}
                for origin,expected in ((uid,["Copy file"]),(None,[])):
                    self.assertEqual(list(graph.iterate(branch,lambda:source.name,lambda:source,library_uid=origin)),expected)
                replacement_uid = "20264921-ec11-4c29-89f7-b72191762575"
                libraries.create(con,dict(params,id=1,library_uid="  "+replacement_uid+"  "))
                libraries.create(con,dict(params,id=1,library_uid=""))
                self.assertEqual(libraries.snapshot(con)[0]["library_uid"],replacement_uid)
                self.assertEqual(libraries.job_library_uid(con,key),uid)
                with self.assertRaisesRegex(ValueError,"already assigned"):
                    libraries.create(con,dict(params,name="Another library",library_uid=replacement_uid))
                output = data / key / "output"
                output.write_bytes(b"finished")
                (finished / "album").mkdir()
                collision = finished / "album" / source.name
                collision.write_bytes(b"untouched")
                original_save = libraries.save_receipt
                def interrupt_after_publish(receipt, record):
                    if "message" in record:
                        raise OSError("Simulated loss of completion receipt")
                    original_save(receipt, record)
                with patch.object(libraries, "save_receipt", interrupt_after_publish):
                    with self.assertRaises(OSError):
                        libraries.deliver(con, key, output, source.name)
                saved = finished / "album" / "original (1).txt"
                self.assertEqual(saved.read_bytes(), b"finished")
                message = libraries.deliver(con, key, output, source.name)
                self.assertIn(str(saved), message)
                self.assertEqual(libraries.deliver(con, key, output, source.name), message)
                self.assertEqual(set(saved.parent.iterdir()), {collision, saved})
                self.assertEqual(collision.read_bytes(), b"untouched")
                self.assertEqual(source.read_text(), "original")
                libraries.create(con, dict(params, id=1, action="rescan"))
            libraries.scan_due(db, data, threading.Event())
            with closing(db()) as con:
                self.assertEqual(con.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 1)
                libraries.reset_delivery(con, key)
                con.execute("UPDATE library_delivery SET collision='skip' WHERE job_id=?", (key,))
                self.assertIn("Skipped", libraries.deliver(con, key, output, source.name))
                self.assertEqual(collision.read_bytes(), b"untouched")
                libraries.reset_delivery(con, key)
                with patch.object(libraries.shutil, "copyfileobj", side_effect=OSError("disk full")):
                    with self.assertRaisesRegex(OSError, "disk full"):
                        libraries.deliver(con, key, output, "new.txt")
                self.assertEqual(set(saved.parent.iterdir()), {collision, saved})
                self.assertIsNone(libraries.deliver(con, "upload-job", output, "new.txt"))
                outside = base / "elsewhere"
                outside.mkdir()
                (finished / "redirect").symlink_to(outside)
                con.execute("UPDATE library_delivery SET subfolder='redirect' WHERE job_id=?", (key,))
                with self.assertRaises(OSError):
                    libraries.deliver(con, key, output, "new.txt")
                self.assertFalse(list(outside.iterdir()))

    def test_schedule_dispatch_and_scan_gates(self):
        monday = time.mktime((2026, 11, 16, 9, 0, 0, 0, 0, -1))
        schedule = [[[540, 600]]] + [[] for _ in range(6)]
        self.assertTrue(libraries.active(schedule, monday))
        self.assertFalse(libraries.active(schedule, monday + 3600))
        self.assertFalse(libraries.active(schedule, monday + 86400))
        with self.assertRaises(ValueError):
            libraries.validate_schedule([[[800, 10]]] + [[] for _ in range(6)])
        with closing(sqlite3.connect(":memory:")) as con:
            libraries.register(con)
            options = json.dumps({"schedule": [[] for _ in range(7)]})
            self.assertEqual(con.execute("SELECT library_active(?)", (options,)).fetchone()[0], 0)

    def test_detection_boundaries_and_birthtime(self):
        st = SimpleNamespace(st_size=10, st_birthtime=100, st_mtime=150)
        def matches(field, mode, limit, upper=None):
            rule = dict(mode=mode, lower=limit)
            if upper is not None:
                rule["upper"] = upper
            return libraries.detects(st, libraries.detection_rules({field: rule}), 200)
        self.assertTrue(matches("size", "between", 10, 20))
        self.assertFalse(matches("size", "outside", 10, 20))
        self.assertFalse(matches("created", "greater", 100))
        self.assertFalse(libraries.detects(st, {"created": {"mode": "greater", "lower": 100}}, 200.9))
        self.assertTrue(matches("modified", "less", 51))
        self.assertTrue(matches("modified", "after", 149))
        self.assertTrue(matches("created", "before", 101))
        st.st_birthtime = -100
        self.assertTrue(matches("created", "before", -99))
        del st.st_birthtime
        self.assertFalse(matches("created", "before", 101))

    def test_linux_creation_detection_uses_older_write_or_status_change_time(self):
        from native_files import creation_ns

        one_second = 1_000_000_000
        metadata = SimpleNamespace(st_mtime_ns=50 * one_second + 77, st_ctime_ns=100 * one_second)
        before_75 = {"created": {"mode": "before", "lower": 75}}
        older_than_60 = {"created": {"mode": "greater", "lower": 60}}
        with patch("native_files.sys.platform", "linux"):
            self.assertEqual(creation_ns(metadata), 50 * one_second)
            self.assertTrue(libraries.detects(metadata, before_75, 130))
            self.assertTrue(libraries.detects(metadata, older_than_60, 130))
            metadata.st_mtime_ns = 115 * one_second
            self.assertEqual(creation_ns(metadata), 100 * one_second)
            self.assertFalse(libraries.detects(metadata, before_75, 130))
            self.assertFalse(libraries.detects(metadata, older_than_60, 130))

    def test_first_claim_refreshes_the_selected_library_record(self):
        import agents
        import app

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            watched = root / "watch"
            watched.mkdir()
            source = watched / "input.txt"
            source.write_bytes(b"initial source")
            data = root / "data"
            with patch.object(app, "DATA", data):
                app.setup()
                with closing(app.db()) as con, con:
                    flow, = con.execute("SELECT id FROM flows LIMIT 1").fetchone()
                    libraries.create(con, dict(name="First claim", path=str(watched), flow=flow, settle=0))
                libraries.scan_due(app.db, data, threading.Event())
                with closing(app.db()) as con, con:
                    library, job = con.execute("SELECT library_id,job_id FROM library_files").fetchone()
                    libraries.create(con, dict(id=library, action="rescan"))
                updated = b"changed before the first claim" * 2
                source.write_bytes(updated)
                libraries.scan_due(app.db, data, threading.Event())
                self.assertFalse((data / job / "input").exists())
                with closing(app.db()) as con, con:
                    con.execute("BEGIN IMMEDIATE")
                    selected, _ = agents.claim(con, app.CLAIM, data, agents.local_uid(), 0, time.time(), local=True)
                    self.assertEqual(selected[0], job)
                    self.assertEqual(con.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 1)
                self.assertEqual(queued_bytes(data, job), updated)
                self.assertEqual(source.read_bytes(), updated)

                incoming = root / "replacement"
                replacement = b"replacement bytes selected for the first run" * 3
                incoming.write_bytes(replacement)
                incoming.replace(source)
                with closing(app.db()) as con, con:
                    con.execute("BEGIN IMMEDIATE")
                    selected, _ = agents.claim(con, app.CLAIM, data, agents.local_uid(), 0, time.time(), local=True)
                    self.assertEqual(selected[0], job)
                    self.assertEqual(con.execute("SELECT signature FROM library_files WHERE job_id=?", (job,)).fetchone(),
                                     (libraries.signature(source.stat()),))
                self.assertEqual((data / job / "input").read_bytes(), replacement)
                self.assertEqual(source.read_bytes(), replacement)

    def test_first_claim_backfills_source_for_existing_script_jobs(self):
        import agents
        import app
        from interchange import CSHARP
        from native_javascript import INLINE

        for kind in (CSHARP, INLINE):
            with self.subTest(script=kind), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                watched = root / "watched"
                watched.mkdir()
                source = watched / "file.txt"
                payload = b"watched script input"
                source.write_bytes(payload)
                data = root / "data"
                steps = {"start": "read", "nodes": [
                    {"id": "read", "native": kind, "model": {"code": "return 1;", "outputs": 1},
                     "ports": {"1": None}},
                ]}
                with patch.object(app, "DATA", data):
                    app.setup()
                    with closing(app.db()) as con, con:
                        flow = con.execute("INSERT INTO flows(name,steps) VALUES(?,?)",
                                           ("Read watched input", json.dumps(steps))).lastrowid
                        libraries.create(con, {"name": "Watched script", "path": str(watched), "flow": flow, "settle": 0})
                    with patch("native_files.needs_script_source", return_value=False):
                        libraries.scan_due(app.db, data, threading.Event())
                    with closing(app.db()) as con, con:
                        job, = con.execute("SELECT job_id FROM library_files").fetchone()
                        self.assertIsNone(libraries.job_provenance(con, job))
                        con.execute("BEGIN IMMEDIATE")
                        selected, _ = agents.claim(con, app.CLAIM, data, agents.local_uid(), 0, time.time(), local=True)
                        self.assertEqual(selected[0], job)
                        facts = libraries.job_provenance(con, job)
                        self.assertEqual((facts["root"], facts["relative"]), (str(watched), source.name))
                        self.assertEqual(facts["signature"], libraries.signature(source.stat()))
                    self.assertEqual(queued_bytes(data, job), payload)

    def test_first_folder_claim_refreshes_members_and_replaced_regular_directory(self):
        import agents
        import app

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            watched = root / "watch"
            source = watched / "album"
            source.mkdir(parents=True)
            notes = source / "notes.txt"
            notes.write_bytes(b"discovery")
            (source / "removed.txt").write_bytes(b"will disappear")
            data = root / "data"
            with patch.object(app, "DATA", data):
                app.setup()
                with closing(app.db()) as con, con:
                    flow, = con.execute("SELECT id FROM flows LIMIT 1").fetchone()
                    libraries.create(con, dict(name="Folder claim", path=str(watched), flow=flow,
                                               input_type="folder", settle=0))
                libraries.scan_due(app.db, data, threading.Event())
                with closing(app.db()) as con:
                    job, = con.execute("SELECT job_id FROM library_files").fetchone()
                snapshot = data / job / "input"
                with zipfile.ZipFile(snapshot) as archive:
                    self.assertEqual(archive.read("notes.txt"), b"discovery")

                notes.write_bytes(b"updated notes")
                (source / "removed.txt").unlink()
                (source / "added.txt").write_bytes(b"new member")
                with closing(app.db()) as con, con:
                    con.execute("BEGIN IMMEDIATE")
                    selected, _ = agents.claim(con, app.CLAIM, data, agents.local_uid(), 0, time.time(), local=True)
                    self.assertEqual(selected[0], job)
                with zipfile.ZipFile(snapshot) as archive:
                    self.assertEqual({name: archive.read(name) for name in archive.namelist()},
                                     {"notes.txt": b"updated notes", "added.txt": b"new member"})
                source.rename(root / "original")
                source.mkdir()
                notes.write_bytes(b"replacement folder")
                with closing(app.db()) as con, con:
                    con.execute("BEGIN IMMEDIATE")
                    selected, _ = agents.claim(con, app.CLAIM, data, agents.local_uid(), 0, time.time(), local=True)
                    self.assertEqual(selected[0], job)
                with zipfile.ZipFile(snapshot) as archive:
                    self.assertEqual({name: archive.read(name) for name in archive.namelist()},
                                     {"notes.txt": b"replacement folder"})
                self.assertEqual(notes.read_bytes(), b"replacement folder")
                self.assertEqual((root / "original" / notes.name).read_bytes(), b"updated notes")

    def test_claim_retires_a_missing_input_and_continues_to_the_next_candidate(self):
        import agents
        import app
        import job_lifecycle

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            watched = root / "watch"
            watched.mkdir()
            missing = watched / "a-missing.txt"
            missing.write_bytes(b"gone")
            retained = watched / "b-retained.txt"
            retained.write_bytes(b"available")
            data = root / "data"
            with patch.object(app, "DATA", data):
                app.setup()
                with closing(app.db()) as con, con:
                    flow, = con.execute("SELECT id FROM flows LIMIT 1").fetchone()
                    libraries.create(con, dict(name="Missing", path=str(watched), flow=flow, settle=0,
                                               processing_order=2))
                libraries.scan_due(app.db, data, threading.Event())
                missing.unlink()
                with closing(app.db()) as con, con:
                    jobs = dict(con.execute("SELECT name,id FROM jobs"))
                    con.execute("BEGIN IMMEDIATE")
                    selected, _ = agents.claim(con, app.CLAIM, data, agents.local_uid(), 0, time.time(), local=True)
                    self.assertEqual(selected[0], jobs[retained.name])
                    self.assertEqual(dict(con.execute("SELECT name,id FROM jobs")), {retained.name: selected[0]})
                    self.assertEqual(con.execute("SELECT job FROM retired_job_snapshots").fetchone(), (jobs[missing.name],))
                    self.assertFalse((data / jobs[missing.name] / "input").is_file())
                with closing(app.db()) as con:
                    self.assertEqual(job_lifecycle.reap(con, data), set())
                self.assertFalse((data / jobs[missing.name]).exists())
                self.assertEqual(retained.read_bytes(), b"available")

    def test_scan_restart_edit_and_rescan(self):
        with tempfile.TemporaryDirectory() as root:
            base = Path(root)
            data = base / "data"
            watch = base / "watch"
            data.mkdir()
            watch.mkdir()
            (watch / "sub").mkdir()
            original = watch / "sub" / "Example.TXT"
            original.write_bytes(b'original')
            for name in (".hidden.txt", "unwanted.txt", "wrong.mp4"):
                (watch / name).touch()
            (watch / "symlink.txt").symlink_to(original)
            def db():
                return sqlite3.connect(data / "queue.sqlite")
            with closing(db()) as con, con:
                con.executescript("""
                    CREATE TABLE jobs(id,name,flow,steps,status,stage,result);
                    CREATE TABLE flows(id INTEGER PRIMARY KEY,name,steps);
                    CREATE TABLE report_jobs(job PRIMARY KEY,input_bytes);
                """)
                con.execute("INSERT INTO flows VALUES(1,'Copy',?)", (json.dumps(['Copy file']),))
                libraries.setup(con)
                params = dict(name='Files', path=str(watch), flow=1, exclude=['unwanted*'],
                              extensions=['txt'], settle=0, priority=7)
                libraries.create(con, params)

            def run_scan():
                libraries.scan_due(db, data, threading.Event())
                with closing(db()) as con, con:
                    libraries.create(con, dict(id=1, action='rescan'))
                    return con.execute("SELECT id,name FROM jobs ORDER BY rowid").fetchall()

            jobs = run_scan()
            self.assertEqual(len(jobs), 1)
            self.assertEqual(queued_bytes(data, jobs[0][0]), b'original')
            with closing(db()) as con:
                self.assertEqual(con.execute("""SELECT l.library_priority FROM library_queue q
                    JOIN libraries l ON l.id=q.library_id WHERE q.job_id=?""", (jobs[0][0],)).fetchone()[0], 7)
            self.assertEqual(run_scan(), jobs)
            updated = b'updated data' * 6
            original.write_bytes(updated)
            self.assertEqual(run_scan(), jobs)
            self.assertEqual((data / jobs[0][0] / 'input').read_bytes(), b'original')
            with closing(db()) as con, con:
                con.execute("UPDATE jobs SET status='Complete' WHERE id=?", (jobs[0][0],))
            self.assertEqual(len(run_scan()), 2)
            with closing(db()) as con, con:
                libraries.create(con, dict(params, id=1, enabled=False))
            (watch / 'new.txt').touch()
            self.assertEqual(len(run_scan()), 2)
            with closing(db()) as con, con:
                self.assertFalse(libraries.snapshot(con)[0]["enabled"])
                libraries.create(con, dict(params, id=1, recursive=False))
            with closing(db()) as con, con:
                libraries.create(con, dict(params, id=1, recursive=False, schedule=[[] for _ in range(7)]))
            outside_window = run_scan()
            self.assertEqual(len(outside_window), 3)
            self.assertEqual(outside_window[-1][1], "new.txt")
            with closing(db()) as con, con:
                libraries.create(con, dict(params, id=1, recursive=False))
            self.assertEqual(run_scan(), outside_window)
            self.assertEqual(original.read_bytes(), updated)
            with closing(db()) as con:
                with self.assertRaises(ValueError):
                    libraries.create(con, dict(params, path=str(data)))


if __name__ == '__main__':
    unittest.main()
