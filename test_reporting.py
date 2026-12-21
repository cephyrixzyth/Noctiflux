import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import reporting


class ReportingTests(unittest.TestCase):
    def test_recognizes_only_the_unset_destination_failure_for_transfers(self):
        from native_files import COPY, MOVE

        with tempfile.TemporaryDirectory() as folder, sqlite3.connect(":memory:") as con:
            con.execute("CREATE TABLE jobs(id TEXT PRIMARY KEY,status TEXT)")
            reporting.setup(con, Path(folder))
            for kind, job, reason in ((COPY, "copy", "Flow failed"),
                                      (MOVE, "move", "Failed to get move destination")):
                with self.subTest(kind=kind):
                    con.execute("INSERT INTO jobs VALUES(?,'Running')", (job,))
                    reporting.record_result(con, job, "part", -1, 0, 0, kind)
                    self.assertEqual(reporting.failed_native_element(con, job, reason), __import__("elements").short(kind))
                    self.assertIsNone(reporting.failed_native_element(con, job, "Another failure"))
                    self.assertIsNone(reporting.failed_native_element(con, job, reason, saved_script=True))

    def test_upgrade_keeps_detection_and_retains_previous_processing_times(self):
        with tempfile.TemporaryDirectory() as folder, sqlite3.connect(":memory:") as con:
            con.execute("CREATE TABLE jobs(id TEXT PRIMARY KEY,status TEXT)")
            data = Path(folder)
            reporting.setup(con, data)
            for name, ddl in reporting.JOB_CLOCK_TRIGGERS.items():
                con.execute(f"DROP TRIGGER {name}")
                con.execute(ddl.replace(reporting.RETAIN_JOB_TIMES, "").replace(reporting.JOB_CLOCK_SQL, "CURRENT_TIMESTAMP"))
            con.execute("DROP TABLE report_previous_job_times")
            # The new cleanup trigger is absent in a database saved by an older server.
            con.execute("DROP TRIGGER remove_report_previous_job_times")
            con.execute("INSERT INTO jobs VALUES('old','Queued')")
            original = con.execute("SELECT detected FROM report_file_detection WHERE job='old'").fetchone()[0]
            self.assertNotIn(".", original)
            reporting.setup(con, data)
            self.assertEqual(con.execute("SELECT detected FROM report_file_detection WHERE job='old'").fetchone(), (original,))
            con.execute("INSERT INTO jobs VALUES('new','Queued')")
            stamp = con.execute("SELECT detected FROM report_file_detection WHERE job='new'").fetchone()[0]
            self.assertRegex(stamp, r"\.\d{3}$")
            con.execute("UPDATE jobs SET status='Running' WHERE id='old'")
            con.execute("UPDATE jobs SET status='Complete' WHERE id='old'")
            times = con.execute("SELECT started,finished FROM report_jobs WHERE job='old'").fetchone()
            self.assertTrue(all("." in value for value in times))
            con.execute("UPDATE jobs SET status='Queued' WHERE id='old'")
            self.assertEqual(con.execute("SELECT started,finished FROM report_jobs WHERE job='old'").fetchone(), (None, None))
            self.assertEqual(con.execute("SELECT started,finished FROM report_previous_job_times WHERE job='old'").fetchone(), times)
            con.execute("UPDATE jobs SET status='Running' WHERE id='old'")
            self.assertEqual(con.execute("SELECT started,finished FROM report_previous_job_times WHERE job='old'").fetchone(), times)
            con.execute("DELETE FROM jobs WHERE id='old'")
            self.assertIsNone(con.execute("SELECT 1 FROM report_previous_job_times WHERE job='old'").fetchone())

    def test_step_info_expires_and_clears_with_the_active_attempt(self):
        job, stage = "detail-fixture", "Iterate"
        self.addCleanup(reporting.clear_step, job)
        with patch.object(reporting.time, "monotonic", return_value=10):
            reporting.begin_step(job, "first", "a", stage, info={"Item":("first.txt",None)})
            reporting.update_step_info(job, "first", "a", "Element", "Log")
            reporting.update_step_info(job, "other", "a", "Item", "wrong")
            reporting.update_step_info(job, "first", "b", "Item", "wrong")
            self.assertEqual(reporting.step_info(job, "Running", stage), {"Item":"first.txt","Element":"Log"})
            reporting.update_step_info(job, "first", "a", "Element", None)
            self.assertEqual(reporting.step_info(job, "Running", stage), {"Item":"first.txt"})
            self.assertEqual(reporting.step_info(job, "Stopping", stage), {})
        with patch.object(reporting.time, "monotonic", return_value=70):
            self.assertEqual(reporting.step_info(job, "Running", stage), {})
            reporting.update_step_info(job, "first", "a", "File", "second.txt")
            self.assertEqual(reporting.step_info(job, "Running", stage), {"File":"second.txt"})
            reporting.begin_step(job, "retry", "a", stage)
            self.assertEqual(reporting.step_info(job, "Running", stage), {})

    def test_step_progress_is_scoped_to_the_current_part_and_attempt(self):
        job, stage = "progress-fixture", "Encode"
        self.addCleanup(reporting.clear_step, job)
        def current():
            return reporting.step_percent(job, "Running", stage)

        reporting.begin_step(job, "first", "a", stage)
        reporting.update_step(job, "first", "a", 12.5)
        self.assertEqual(current(), 12.5)
        reporting.begin_step(job, "first", "b", stage)
        reporting.update_step(job, "first", "a", 90)
        self.assertEqual(current(), 0)
        reporting.begin_step(job, "retry", "a", stage)
        reporting.update_step(job, "first", "a", 95)
        reporting.clear_step(job, "first")
        self.assertEqual(current(), 0)
        reporting.update_step(job, "retry", "a", 65.75)
        for value in (True, -1, 101, float("nan"), "30"):
            reporting.update_step(job, "retry", "a", value)
        self.assertEqual(current(), 65.75)
        self.assertEqual(reporting.step_percent(job, "Cancelled", stage), 0)
        self.assertEqual(reporting.step_percent(job, "Running", "Saving"), 0)
        reporting.clear_step(job, "retry")
        reporting.update_step(job, "retry", "a", 99)
        self.assertEqual(current(), 0)

    def test_custom_step_details_keep_their_value_and_lifetime_across_steps(self):
        job = "custom-step-details"
        self.addCleanup(reporting.clear_step, job)
        with patch.object(reporting.time, "monotonic", return_value=10):
            reporting.begin_step(job, "attempt", "first", "First")
            reporting.update_step_info(job, "attempt", "first", "False", False, 3, 5)
            reporting.update_step_info(job, "attempt", "first", "Zero", 0, 2)
            reporting.update_step_info(job, "attempt", "first", "Object", {"value":[1, 2]}, 1)
            reporting.update_step_info(job, "attempt", "first", "Removed", "value", 3)
            reporting.update_step_info(job, "attempt", "first", "Removed", None, 3)
            self.assertEqual(reporting.step_info(job, "Running", "First"),
                             {"False":False, "Zero":0, "Object":{"value":[1, 2]}})
            reporting.begin_step(job, "attempt", "second", "Second")
            self.assertEqual(reporting.step_info(job, "Running", "Second"), {"False":False,"Zero":0})
        with patch.object(reporting.time, "monotonic", return_value=15):
            self.assertEqual(reporting.step_info(job, "Running", "Second"), {"Zero":0})
            reporting.begin_step(job, "attempt", "third", "Third")
            self.assertEqual(reporting.step_info(job, "Running", "Third"), {})
            reporting.update_step_info(job, "attempt", "third", "Missing", "value", 4)
            reporting.begin_step(job, "retry", "third", "Third")
            self.assertEqual(reporting.step_info(job, "Running", "Third"), {})

    def test_executed_node_serialization(self):
        result = dict(part="part", output=0, depth=-1, durationNs=195099, nodeUid="element", nodeName="Complete")
        self.assertEqual(reporting.executed_nodes([result]), [
            dict(NodeName="Complete", NodeUid="element", FlowPartUid="part", ProcessingTime=1950, Output=0, Depth=-1)
        ])

    def test_old_element_counts_and_duplicate_labels(self):
        with tempfile.TemporaryDirectory() as tmp:
            con = sqlite3.connect(':memory:')
            self.addCleanup(con.close)
            con.execute("CREATE TABLE jobs(id TEXT PRIMARY KEY,name,flow,status)")
            con.execute("CREATE TABLE report_elements(job TEXT,element TEXT,stamp INTEGER,visits INTEGER NOT NULL, PRIMARY KEY(job,element,stamp))")
            con.execute("INSERT INTO report_elements VALUES('job','Copy',1,3)")
            reporting.setup(con, Path(tmp))
            for part in ('first', 'second', 'first'):
                reporting.record_element(con, 'job', 'Copy', part)
            reporting.setup(con, Path(tmp))
            counts = {row['part']: row['visits'] for row in reporting.job_elements(con, 'job')}
            self.assertEqual(counts, {None: 3, 'first': 2, 'second': 1})

    def test_lifecycle_and_legacy(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            con = sqlite3.connect(':memory:')
            self.addCleanup(con.close)
            con.execute("CREATE TABLE jobs(id TEXT PRIMARY KEY,name,flow,status)")
            con.execute("INSERT INTO jobs VALUES ('old','old.txt','Copy','Complete')")
            reporting.setup(con,folder)
            con.execute("INSERT INTO jobs VALUES ('test','new.txt','Gzip','Queued')")
            con.execute("UPDATE jobs SET status='Running' WHERE id='test'")
            (folder / 'input').write_bytes(b'123')
            (folder / 'output').write_bytes(b'12')
            con.execute("UPDATE jobs SET status='Complete' WHERE id='test'")
            reporting.record_sizes(con,'test',folder)
            live,old = reporting.snapshot(con)
            self.assertIsNone(old['queued'])
            self.assertIsNone(old['input_bytes'])
            self.assertEqual((live['input_bytes'],live['output_bytes']), (3,2))
            self.assertTrue(all(live[k] for k in ('queued','started','finished')))
            reporting.record_element(con,'test','Copy','part')
            reporting.record_result(con,'test','old',1,0,500)
            self.assertEqual(reporting.node_results(con,'test')[0]['part'],'old')
            con.execute("UPDATE jobs SET status='Queued' WHERE id='test'")
            self.assertEqual(reporting.node_results(con,'test'), [])
            self.assertEqual(reporting.job_elements(con,'test'), [])
            reporting.record_element(con,'test','Copy','part')
            self.assertEqual(reporting.job_elements(con,'test')[0]['visits'],1)
            self.assertEqual(reporting.element_counts(con,0,2**62),[{'element':'Copy','count':2}])
            con.execute("UPDATE jobs SET status='Running' WHERE id='test'")
            reporting.record_result(con,'test','new',1,0,300)
            self.assertEqual([r['part'] for r in reporting.node_results(con,'test')], ['new'])
            con.execute("UPDATE jobs SET status='Queued' WHERE id='test'")
            reporting.setup(con,folder)
            live = reporting.snapshot(con)[0]
            self.assertIsNone(live['started'])
            self.assertIsNone(live['finished'])
            self.assertIsNone(live['output_bytes'])
            con.execute("DELETE FROM jobs WHERE id='test'")
            self.assertEqual(con.execute("SELECT COUNT(*) FROM report_jobs").fetchone()[0],1)

    def test_durable_media_export_migration_and_requeue(self):
        import json
        import shutil
        import subprocess
        from unittest.mock import patch
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            self.skipTest("Requires FFmpeg and FFprobe")
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            database = base / 'queue.sqlite'
            def db():
                return sqlite3.connect(database, timeout=0.1)
            key = 'a' * 32
            folder = base / key
            folder.mkdir()
            subprocess.run([
                'ffmpeg','-loglevel','error','-f','lavfi','-i','color=c=red:s=64x48:r=4:d=1',
                '-f','lavfi','-i','sine=d=1','-c:v','mpeg4','-c:a','pcm_s16le','-metadata:s:a:0','language=eng',
                '-f','matroska',str(folder/'input')
            ], check=True)
            shutil.copy(folder / 'input', folder / 'output')
            con = db()
            self.addCleanup(con.close)
            con.execute("CREATE TABLE jobs(id TEXT PRIMARY KEY,name,flow,status)")
            con.execute("INSERT INTO jobs VALUES (?, 'movie.mkv', 'Archive', 'Complete')", (key,))
            con.execute("CREATE TABLE report_jobs(job TEXT PRIMARY KEY,queued TEXT,started TEXT,finished TEXT,input_bytes INTEGER,output_bytes INTEGER)")
            con.execute("INSERT INTO report_jobs(job,queued) VALUES(?, '2026-11-15 15:00:00')", (key,))
            reporting.setup(con,base)
            con.commit()
            measure = reporting.measure_media
            def probe(*args):
                # A writer can acquire the database while migration measures the file.
                with db() as writer:
                    writer.execute("BEGIN IMMEDIATE")
                    writer.execute("UPDATE jobs SET name=name WHERE id=?", (key,))
                return measure(*args)
            with patch.object(reporting, 'measure_media', side_effect=probe):
                reporting.backfill(db,base)
            migrated = reporting.export(con)
            encoded = json.dumps(migrated)
            self.assertEqual(migrated['schema'],'noctiflux.reporting.v1')
            row = migrated['jobs'][0]
            self.assertEqual(row['queued'],'2026-11-15 15:00:00')
            self.assertEqual(row['input_media'],row['output_media'])
            streams = {s['kind']:s for s in row['input_media']['streams']}
            self.assertEqual((streams['video']['width'],streams['video']['height']),(64,48))
            self.assertEqual(streams['audio']['language'],'eng')
            self.assertEqual(streams['audio']['codec'],'pcm_s16le')
            self.assertAlmostEqual(row['input_media']['duration_seconds'],1.0,places=2)
            (folder/'input').unlink()
            (folder/'output').unlink()
            with patch.object(reporting,'_probe',side_effect=AssertionError('Export probed disk')):
                self.assertEqual(json.dumps(reporting.export(con)),encoded)
            import sys
            offline = subprocess.check_output([sys.executable,str(Path(reporting.__file__)),
                                               "--database",str(database)])
            self.assertEqual(json.loads(offline), migrated)
            con.execute("UPDATE jobs SET status='Queued' WHERE id=?", (key,))
            replay = reporting.snapshot(con)[0]
            self.assertIsNone(replay['input_media'])
            reporting.setup(con,base)
            self.assertIsNone(con.execute('SELECT job FROM report_backfill WHERE job=?',(key,)).fetchone())
            self.assertIsNone(replay['output_media'])
            con.execute("UPDATE jobs SET status='Failed' WHERE id=?", (key,))
            reporting.record_sizes(con,key,folder,media=dict(input={'status':'missing'},output=row['output_media']))
            self.assertEqual(reporting.snapshot(con)[0]['input_media'],{'status':'missing'})
            self.assertIsNone(reporting.snapshot(con)[0]['output_media'])
