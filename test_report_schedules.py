import json
import os
import re
import sqlite3
import unittest
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from unittest.mock import patch

import report_schedules


@contextmanager
def server_timezone(name):
    import os
    from time import tzset
    from unittest.mock import patch

    try:
        with patch.dict(os.environ, {"TZ":name}):
            tzset()
            yield
    finally:
        tzset()


class ScheduledReports(unittest.TestCase):
    def test_server_calendar_windows_use_local_dates_and_the_reference_delivery_heuristics(self):
        from zoneinfo import ZoneInfo

        zone = ZoneInfo("America/Chicago")
        def at(year, month, day, hour=0, minute=0):
            return datetime(year, month, day, hour, minute, tzinfo=zone)

        for now, expected_begin, hours in (
            (at(2027,3,15,1), at(2027,3,14), 23),
            (at(2027,11,8,1), at(2027,11,7), 25),
        ):
            since, until = report_schedules.calendar_window(now, "daily", 1, None)
            self.assertEqual(since, expected_begin.timestamp())
            self.assertAlmostEqual(until-since, hours*3600-0.001, places=4)

        for now, previous in (
            (at(2027,2,28,5), at(2027,1,31)),
            (at(2028,2,29,5), at(2028,1,31)),
            (at(2028,3,31,5), at(2028,2,29)),
            (at(2028,1,31,5), at(2027,12,31)),
        ):
            window = report_schedules.calendar_window(now, "monthly", 31, None)
            self.assertEqual(window, (previous.timestamp(), now.replace(hour=0).timestamp()-0.001))
        self.assertIsNone(report_schedules.calendar_window(at(2027,2,27,1), "monthly", 31, None))
        self.assertIsNone(report_schedules.calendar_window(at(2027,3,1,1), "weekly", 7, None))
        self.assertEqual(report_schedules.calendar_window(at(2027,2,28,1), "weekly", 7, None),
                         (at(2027,2,21).timestamp(), at(2027,2,28).timestamp()-0.001))

        now = at(2027,3,15,5)
        yesterday = at(2027,3,14,1).timestamp()
        self.assertIsNone(report_schedules.calendar_window(now, "daily", 1, yesterday))
        self.assertIsNotNone(report_schedules.calendar_window(now.replace(hour=1), "daily", 1, yesterday))
        self.assertIsNone(report_schedules.calendar_window(now, "daily", 1, at(2027,3,14,23).timestamp()))
        self.assertIsNotNone(report_schedules.calendar_window(now, "daily", 1, at(2027,3,12).timestamp()))
        self.assertEqual(report_schedules.next_calendar_check(at(2027,2,27,23,57), "daily", 1),
                         at(2027,2,28).timestamp())
        self.assertEqual(report_schedules.next_calendar_check(at(2027,2,27,23,58), "daily", 1),
                         at(2027,2,28,1).timestamp())
        self.assertEqual(report_schedules.next_calendar_check(at(2027,2,28,23,58), "monthly", 31),
                         at(2027,3,31).timestamp())
        self.assertEqual(report_schedules.next_calendar_check(at(2027,2,28,23,58), "weekly", 7),
                         at(2027,3,7).timestamp())
        first_fall_hour = at(2027,11,7,1)
        self.assertEqual(report_schedules.next_calendar_check(first_fall_hour, "daily", 1),
                         first_fall_hour.replace(fold=1).timestamp())

    def test_server_calendar_delivery_excludes_today_and_preserves_custom_utc_rows(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import Mock, patch

        with TemporaryDirectory() as folder:
            def db():
                return sqlite3.connect(Path(folder)/"reports.sqlite")

            with closing(db()) as con, con:
                con.executescript("""
                    CREATE TABLE report_schedules(id INTEGER PRIMARY KEY,recipient,frequency,day,hour,minute,
                                                  since,due,status,last_due);
                    INSERT INTO report_schedules VALUES(1,'legacy@example.invalid','weekly',2,4,10,
                                                        0,9999999999,'Scheduled',NULL);
                """)
                report_schedules.setup(con)
                local = datetime(2027,2,28,0,35)
                now = local.replace(hour=1,minute=0).timestamp()
                with patch("report_schedules.time.time",return_value=local.timestamp()):
                    report_schedules.configure(con, {"name":"Calendar fixture","recipient":"fixture@example.invalid",
                        "timing":"server","frequency":"monthly","day":31,"report_type":"files"})
                legacy = next(item for item in report_schedules.snapshot(con) if item["id"] == 1)
                self.assertEqual((legacy["timing"],legacy["hour"],legacy["minute"],legacy["due"]),
                                 ("utc",4,10,9999999999))
            calendar = Mock(return_value=("Fixture", "Report", [], None))
            with patch.dict(report_schedules.SERVER_CALENDAR_REPORTS, {"files": calendar}), \
                    patch("native_email.send",return_value=1) as mail:
                self.assertFalse(report_schedules.deliver_one(db, now-1))
                self.assertTrue(report_schedules.deliver_one(db, now))
                self.assertEqual(calendar.call_args.args[1:],
                                 (datetime(2027,1,31).timestamp(), datetime(2027,2,28).timestamp()-0.001, None))
                self.assertFalse(report_schedules.deliver_one(db, now))
                self.assertEqual(mail.call_count,1)
            with closing(db()) as con:
                after = con.execute("SELECT last_due,due,status FROM report_schedules WHERE id=2").fetchone()
                self.assertEqual(after,(int(now),int(now+3600),"Delivered"))

    def test_scheduler_wakes_at_the_next_enabled_report_deadline(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from types import SimpleNamespace

        with TemporaryDirectory() as folder:
            def db():
                return sqlite3.connect(Path(folder) / "reports.sqlite")

            now = 1_798_848_000.5
            due = int(now) + 7
            delays = []

            def sleep(seconds):
                nonlocal now
                delays.append(seconds)
                if len(delays) == 2:
                    raise StopIteration
                now += seconds

            with closing(db()) as con, con:
                report_schedules.setup(con)
                schedule = {"recipient":"fixture@example.invalid", "frequency":"daily", "day":1,
                            "time":"01:00", "report_type":"files"}
                report_schedules.configure(con, {**schedule, "name":"Due report"})
                report_schedules.configure(con, {**schedule, "name":"Disabled earlier report", "enabled":False})
                con.execute("UPDATE report_schedules SET due=CASE WHEN enabled=1 THEN ? ELSE ? END", (due, due - 5))

            clock = SimpleNamespace(time=lambda:now, sleep=sleep)
            with patch.object(report_schedules.threading, "Thread") as thread:
                report_schedules.start(db)
            run = thread.call_args.kwargs["target"]
            with (patch.object(report_schedules, "time", clock),
                  patch("report_schedules.compose", return_value=("Fixture", "Report", [], None)),
                  patch("native_email.send", return_value=1) as relay,
                  self.assertRaises(StopIteration)):
                run()
            relay.assert_called_once()
            self.assertEqual(delays, [6.5, 15])
            with closing(db()) as con:
                rows = con.execute("SELECT name,last_due,status FROM report_schedules ORDER BY id").fetchall()
            self.assertEqual(rows, [("Due report", due, "Delivered"), ("Disabled earlier report", None, "Scheduled")])

    def test_calendar_codec_mail_uses_input_and_custom_utc_mail_uses_saved_direction(self):
        from collections import Counter
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch

        with TemporaryDirectory() as folder:
            def db():
                return sqlite3.connect(Path(folder) / "reports.sqlite")

            now = datetime(2027, 2, 28, 1).timestamp()
            model = {"recipient": "fixture@example.invalid", "frequency": "daily", "day": 1,
                     "report_type": "codecs", "timing": "server"}
            with closing(db()) as con, con, patch("report_schedules.time.time", return_value=now - 600):
                report_schedules.setup(con)
                report_schedules.configure(con, model)
                report_schedules.configure(con, {**model, "direction": "output"})
                report_schedules.configure(con, {**model, "direction": "both"})
                report_schedules.configure(con, {**model, "direction": "output", "timing": "utc", "time": "23:00"})
                con.execute("UPDATE report_schedules SET due=? WHERE timing='utc'", (now,))
                self.assertEqual([row["direction"] for row in report_schedules.snapshot(con)],
                                 ["input", "output", "both", "output"])
            counted = {("Input", "audio"): Counter({"opus": 3}),
                       ("Input", "video"): Counter({"av1": 3, "h264": 2}),
                       ("Output", "video"): Counter({"hevc": 1})}
            with patch("report_schedules.stream_report_counts", return_value=counted) as counts, \
                    patch("native_email.send", return_value=1) as mail:
                for _ in range(4):
                    self.assertTrue(report_schedules.deliver_one(db, now))
                self.assertFalse(report_schedules.deliver_one(db, now))
            self.assertEqual([call.args[4] for call in counts.call_args_list], ["input", "input", "input", "output"])
            for calendar in mail.call_args_list[:3]:
                report = calendar.kwargs
                self.assertIn("Subtitle codecs: 0", report["table"]["summary"])
                self.assertIn("Audio codecs: 1", report["table"]["summary"])
                self.assertIn("Average video occurrences: 2", report["table"]["summary"])
                self.assertEqual(report["table"]["sections"],
                                 [("Video codecs", ("Codec", "Count"), [("av1", 3), ("h264", 2)])])
                self.assertEqual(len(report["charts"]), 1)
            self.assertIn("Output video codecs", mail.call_args_list[-1].args[2])
            self.assertNotIn("table", mail.call_args_list[-1].kwargs)

    def test_calendar_language_mail_keeps_singletons_and_uses_input_for_every_saved_direction(self):
        from collections import Counter
        from pathlib import Path
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as folder:
            def db():
                return sqlite3.connect(Path(folder) / "reports.sqlite")

            now = datetime(2027, 2, 28, 1).timestamp()
            model = {"recipient": "fixture@example.invalid", "frequency": "daily", "day": 1,
                     "report_type": "languages", "timing": "server"}
            with closing(db()) as con, con, patch("report_schedules.time.time", return_value=now - 600):
                report_schedules.setup(con)
                report_schedules.configure(con, model)
                report_schedules.configure(con, {**model, "direction": "output"})
                report_schedules.configure(con, {**model, "direction": "both"})
                report_schedules.configure(con, {**model, "direction": "output", "timing": "utc", "time": "23:00"})
                con.execute("UPDATE report_schedules SET due=? WHERE timing='utc'", (now,))
                self.assertEqual([row["direction"] for row in report_schedules.snapshot(con)],
                                 ["input", "output", "both", "output"])
            audio = [("English", 8), ("Spanish", 3), ("French", 2), ("Swedish", 2),
                     ("Italian", 1), ("German", 1), ("Dutch", 1)]
            counted = {("Input", "audio"): Counter(dict(audio)), ("Input", "subtitle"): Counter({"French": 2}),
                       ("Output", "audio"): Counter({"German": 4, "Italian": 2})}
            with patch("report_schedules.stream_report_counts", return_value=counted) as counts, \
                    patch("native_email.send", return_value=1) as mail:
                for _ in range(4):
                    self.assertTrue(report_schedules.deliver_one(db, now))
                self.assertFalse(report_schedules.deliver_one(db, now))
            self.assertEqual([call.args[4] for call in counts.call_args_list], ["input", "input", "input", "output"])
            for calendar in mail.call_args_list[:3]:
                report = calendar.kwargs
                self.assertIn("Audio Languages: 7", report["table"]["summary"])
                self.assertIn("Subtitle Languages: 1", report["table"]["summary"])
                self.assertNotIn("Video Languages", report["table"]["summary"])
                self.assertEqual(report["table"]["sections"],
                                 [("Top Audio Languages", ("Language", "Count"), audio[:6]),
                                  ("Top Subtitle Languages", ("Language", "Count"), [("French", 2)])])
                self.assertEqual(len(report["charts"]), 2)
            self.assertIn("Output audio languages", mail.call_args_list[-1].args[2])
            self.assertNotIn("table", mail.call_args_list[-1].kwargs)

    def test_calendar_detected_mail_reports_the_detection_total_and_codec_rankings(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as folder:
            def db():
                return sqlite3.connect(Path(folder) / "reports.sqlite")

            now = datetime(2027, 2, 28, 1).timestamp()
            model = {"recipient": "fixture@example.invalid", "frequency": "daily", "day": 1,
                     "report_type": "detected-file-types", "timing": "server"}
            with closing(db()) as con, con, patch("report_schedules.time.time", return_value=now - 600):
                report_schedules.setup(con)
                report_schedules.configure(con, model)
                report_schedules.configure(con, {**model, "timing": "utc", "time": "23:00"})
                con.execute("UPDATE report_schedules SET due=? WHERE timing='utc'", (now,))
            detected = {"totalFiles": 6, "video": [{"codec": "h264", "count": 2},
                                                {"codec": "Undetermined", "count": 1}],
                        "audio": [], "image": [{"codec": "png", "count": 2}]}
            with patch("reporting.detected_file_types", return_value=detected), \
                    patch("native_email.send", return_value=1) as mail:
                self.assertTrue(report_schedules.deliver_one(db, now))
                self.assertTrue(report_schedules.deliver_one(db, now))
                self.assertFalse(report_schedules.deliver_one(db, now))
            report = mail.call_args_list[0].kwargs
            self.assertEqual(report["table"]["metrics"], [(None, "Total Files", "6"),
                             ("video", "Video Codecs", "2"), ("audio", "Audio Codecs", "0"),
                             ("image", "Image Codecs", "1")])
            self.assertEqual(report["table"]["sections"], [
                ("Top Video Codecs", ("Codec", "Count"), [("h264", 2), ("Undetermined", 1)]),
                ("Top Image Codecs", ("Codec", "Count"), [("png", 2)]),
            ])
            self.assertEqual(report["table"]["section_metrics"]["Top Video Codecs"], (
                ("top", "Top Video Codec", "h264"), ("least", "Least Video Codec", "Undetermined"),
                ("average", "Average Times", "2"),
            ))
            self.assertEqual(len(report["charts"]), 2)
            self.assertIn("Total files: 6", mail.call_args_list[-1].args[2])
            self.assertNotIn("table", mail.call_args_list[-1].kwargs)

    def test_calendar_library_mail_displays_losses_and_puts_manual_files_first(self):
        from libraries import MANUAL_LIBRARY_UID

        rows = [("library-b", "Library B", 2, 2, -2900, 2000),
                ("library-a", "Library A", 2, 2, 800, 3000),
                (MANUAL_LIBRARY_UID, None, 1, 1, 100, 400),
                ("library-zero", "Library Zero", 1, 1, 0, 0)]
        with patch("report_schedules.library_savings_rows", return_value=rows):
            _, _, charts, table = report_schedules.scheduled_library_savings(None, 0, 86399, None)
        self.assertEqual(charts, [])
        self.assertEqual(table["metrics"][1:], [("files", "Total Files", "6"), ("storage", "Total Loss", "2.00 KB")])
        self.assertEqual([title for title, _ in table["groups"]],
                         ["Manually Added", "Library A", "Library B", "Library Zero"])
        self.assertEqual(table["groups"][2][1], [
            ("library", "Total Files", "2"), (None, "Storage Saved", "2.9 KB"),
            (None, "Savings percentage", "-145.0%"),
        ])
        self.assertEqual(table["groups"][3][1][-1], (None, "Savings percentage", "0.0%"))
        with patch("report_schedules.library_savings_rows", return_value=[]):
            _, body, charts, table = report_schedules.scheduled_library_savings(None, 0, 86399, None)
        self.assertEqual((body, charts, table), ("", [], None))

    def test_on_demand_empty_state_matches_supported_report_types(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from uuid import uuid4

        import app
        import file_properties

        with TemporaryDirectory() as root, patch.object(app, "DATA", Path(root)/"data"):
            app.setup()
            with closing(app.db()) as con, con:
                def body(kind):
                    return report_schedules.on_demand(con, {"report":kind,"since":0,"until":20})[1]

                expected = {"files","files-processed","languages","library-savings",
                            "optimize-summary","optimized-files","processing-summary"}
                actual = {kind for kind in report_schedules.REPORT_KINDS if body(kind) == report_schedules.NO_MATCHING_DATA}
                self.assertEqual(actual, expected)
                self.assertIn("Video codecs: 0", body("codecs"))
                key = uuid4().hex
                con.execute("INSERT INTO jobs(id,name,flow,status) VALUES(?,'English.mkv','Fixture','Failed')",(key,))
                con.execute("UPDATE report_jobs SET finished='1970-01-01 00:00:10' WHERE job=?", (key,))
                self.assertEqual(body("processing-summary"), report_schedules.NO_MATCHING_DATA)

                con.execute("UPDATE jobs SET status='Complete' WHERE id=?", (key,))
                con.execute("UPDATE report_jobs SET finished='1970-01-01 00:00:10' WHERE job=?", (key,))
                file_properties.store_workflow_metadata(con,key,{"Audio Language":"eng"},None)
                self.assertNotEqual(body("languages"), report_schedules.NO_MATCHING_DATA)
                self.assertIn("English.mkv", body("files"))
                self.assertIn("Files processed: 1", body("processing-summary"))

    def test_summary_uses_finished_period_and_available_measurements(self):
        with closing(sqlite3.connect(":memory:")) as con:
            con.executescript("""
                CREATE TABLE jobs(id,name,status);
                CREATE TABLE report_library(job,uid,name);
                INSERT INTO report_library VALUES(1,'music','Music'),(2,'music','Music');
                CREATE TABLE report_jobs(job,started,finished,input_bytes,output_bytes);
                INSERT INTO jobs VALUES(1,'large','Complete'),(2,'small','Failed'),(3,'late','Complete');
                INSERT INTO report_jobs VALUES
                (1,'2027-01-02 12:00:00','2027-01-02 12:01:40',2000,500),
                (2,NULL,'2027-01-02 01:00:00',500,NULL),
                (3,NULL,'2027-01-03 00:00:01',8000,50);
            """)
            start=datetime(2027,1,2,tzinfo=timezone.utc).timestamp()
            charts=[]
            body=report_schedules.processing_summary(con,start,start+86400,charts)
            self.assertEqual(len(charts),5)
            self.assertIn("All Libraries | 1 | 2,000",body)
            day = datetime(2027,1,2,12,tzinfo=timezone.utc).astimezone().date()
            self.assertIn(f"{day} | All agents | 1 | 2,000 | 100",body)
            for value in ("Files processed: 1","Failed: 1","Measured input bytes: 2,000",
                          "Average input bytes: 2,000","Net bytes saved on measured completions: 1,500",
                          "Total: 100   Shortest: 100   Average: 100   Longest: 100",
                          "large — 2,000","Top storage savings (bytes)\nlarge — 1,500"):
                self.assertIn(value,body)
            self.assertNotIn("late",body)
            con.execute("ALTER TABLE report_jobs ADD COLUMN agent TEXT")
            con.execute("UPDATE report_jobs SET agent=CASE WHEN job=1 THEN 'East' ELSE 'West' END")
            charts=[]
            filtered=report_schedules.processing_summary(con,start,start+86400,charts,agent="East",
                filters={"breakdown":["agents","libraries"]})
            self.assertIn("Agent: East",filtered)
            self.assertIn("Files processed: 1",filtered)
            self.assertIn("Music | 1 | 2,000",filtered)
            self.assertIn("Failed: 1",filtered)
            self.assertNotIn("small",filtered)
            self.assertEqual(len(charts),5)
            empty=report_schedules.processing_summary(con,start-86400,start-1)
            self.assertIn("Files processed: 0",empty)
            self.assertIn("Average input bytes: Unknown",empty)

    def test_split_charts_follow_source_order_and_rank_bytes_independently(self):
        with closing(sqlite3.connect(":memory:")) as con:
            con.executescript("""
                CREATE TABLE jobs(id,name,status);
                CREATE TABLE report_jobs(job,agent,started,finished,input_bytes,output_bytes);
                CREATE TABLE report_library(job,uid,name);
                CREATE TABLE native_job_history(job,document);
                INSERT INTO jobs VALUES('x','first','Complete'),('a','second','Complete');
                INSERT INTO report_jobs VALUES
                ('x','West','2027-01-02 12:00:00','2027-01-02 12:01:00',500,400),
                ('a','East','2027-01-02 11:00:00','2027-01-02 11:01:30',1000,700);
                INSERT INTO report_library VALUES('x','x','West library'),('a','a','East library');
            """)
            start = datetime(2027, 1, 2, tzinfo=timezone.utc).timestamp()
            filters = {"breakdown": ["agents", "libraries"]}

            def plots():
                charts = []
                report_schedules.processing_summary(con, start, start + 86400, charts, filters=filters)
                return [chart.plot for chart in charts]

            trend, _, _, pie, bars = plots()
            self.assertEqual([series["label"] for series in trend["series"]], ["West", "East"])
            self.assertEqual(pie["points"], [("West library", 1), ("East library", 1)])
            self.assertEqual(bars["points"], [("East library", 1000), ("West library", 500)])
            con.executemany("INSERT INTO native_job_history VALUES(?,?)", (
                ("x", '{"processingSourcePosition": 2}'), ("a", '{"processingSourcePosition": 1}')))
            trend, _, _, pie, _ = plots()
            self.assertEqual([series["label"] for series in trend["series"]], ["East", "West"])
            self.assertEqual(pie["points"], [("East library", 1), ("West library", 1)])
            con.execute("UPDATE report_jobs SET finished='2027-01-03 00:00:00' WHERE job=3")
            inclusive = report_schedules.processing_summary(con,start,start+86400)
            self.assertIn("Files processed: 2",inclusive)

    def test_files_processed_ranks_time_and_size_from_successful_files(self):
        with closing(sqlite3.connect(":memory:")) as con:
            con.executescript("""
                CREATE TABLE jobs(id,name,status);
                CREATE TABLE report_jobs(job,agent,started,finished,input_bytes,output_bytes);
                INSERT INTO jobs VALUES(1,'large','Complete'), (2,'slow','Complete'), (3,'failed','Failed');
                INSERT INTO report_jobs VALUES
                (1,'West','2027-01-02 12:00:00','2027-01-02 12:01:00',8000,7000),
                (2,'Local','2027-01-02 13:00:00','2027-01-02 13:10:00',200,100),
                (3,'West','2027-01-02 12:00:00','2027-01-02 15:00:00',9000,NULL);
            """)
            start = int(datetime(2027, 1, 2, tzinfo=timezone.utc).timestamp())
            _, body, charts, table = report_schedules.on_demand(con, {
                "report": "files-processed", "since": start, "until": start + 86400,
            })
            self.assertIn("Files processed: 2", body)
            self.assertIn("Measured original bytes: 8,200", body)
            self.assertIn("Processing minutes: 11", body)
            self.assertEqual(len(charts), 3)
            sections = {title: rows for title, _, rows in table["sections"]}
            self.assertEqual(sections["Largest files"][0], ("large", "West", "8,000"))
            self.assertEqual(sections["Longest runs"][0], ("slow", "Internal Agent", "10"))
            self.assertNotIn("failed", body)

    def test_calendar_files_processed_uses_source_order_and_original_size_for_both_rankings(self):
        with closing(sqlite3.connect(":memory:")) as con:
            con.executescript(("""
                CREATE TABLE jobs(id,name,status);
                CREATE TABLE report_jobs(job,agent,started,finished,input_bytes,output_bytes);
                INSERT INTO jobs VALUES('b','first','Complete'), ('a','second','Complete'), ('c','failed','Failed');
                INSERT INTO report_jobs VALUES
                ('b','West','2027-01-02 12:00:00.9','2027-01-02 12:00:02.1',8000,7000),
                ('a','HellfilesServer','2027-01-02 13:00:00','2027-01-02 13:01:10',8000,100),
                ('c','West','2027-01-02 12:00:00','2027-01-02 15:00:00',9000,NULL);
            """))
            start = int(datetime(2027, 1, 2, tzinfo=timezone.utc).timestamp())
            _, _, _, table = report_schedules.scheduled_files_processed(con, start, start + 86400, None)
        self.assertEqual([(label, value) for _, label, value in table["metrics"][1:]], [
            ("Total Files", "2"), ("Total Size", "16.00 KB"), ("Total Time", "1 minute, 11 seconds"),
        ])
        sections = {title: rows for title, _, rows in table["sections"]}
        self.assertEqual(sections["Most Files"], [("West", "1"), ("Internal Processing Agent", "1")])
        ranked = [("first", "West", "8.00 KB"), ("second", "Internal Agent", "8.00 KB")]
        self.assertEqual(sections["Top Savings"], ranked)
        self.assertEqual(sections["Longest Time Taken"], ranked)

    def test_calendar_optimized_files_preserves_source_fields_and_precise_times(self):
        with closing(sqlite3.connect(":memory:")) as con:
            con.executescript("""
                CREATE TABLE jobs(id,name,status);
                CREATE TABLE report_jobs(job,agent,started,finished,input_bytes,output_bytes,optimization);
                CREATE TABLE native_job_history(job,document);
                CREATE TABLE file_display_names(job,name);
                INSERT INTO jobs VALUES('a','input','Complete'),('b','another','Complete'),('c','failed','Failed');
                INSERT INTO file_display_names VALUES('a','Zebra & Co');
                INSERT INTO native_job_history VALUES('b','{"name":"/original/ant.mkv"}');
                INSERT INTO report_jobs VALUES
                    ('a','West',NULL,'2027-01-02 01:01:00',10000,30000,
                     '{"Forced":true,"Vmaf":95.1236,"Encoder":"test","Quality":15.25,
                       "Resolution":"4K","Evaluations":3,"EstimatedSizePercent":50,"Time":"00:02:00.1234567"}'),
                    ('b',NULL,NULL,'2027-01-02 01:01:00',0,25,'{"Time":123}'),
                    ('c','West',NULL,'2027-01-02 01:01:00',0,0,'{}');
            """)
            start = int(datetime(2027, 1, 2, tzinfo=timezone.utc).timestamp())
            _, _, charts, report = report_schedules.scheduled_optimized_files(con, start, start + 86400, None)
            _, empty, _, no_table = report_schedules.scheduled_optimized_files(con, start + 86400, start + 172800, None)
        self.assertEqual(charts, [])
        self.assertEqual([(label, value) for _, label, value in report["metrics"][1:]], [
            ("Total Files", "2"), ("Average Time", "1 minute"), ("Total Savings", "-20.02 KB"),
        ])
        label, columns, records = report["sections"][0]
        self.assertEqual(label, "Files")
        self.assertEqual(columns, report_schedules.OPTIMIZED_FILES_COLUMNS)
        self.assertEqual(records, [
            ("/original/ant.mkv", "", "b", "False", "0.000", "", "0.000", "", "0",
             "-25", "0", "25", "0.000", "∞", "00:00:00.0000123"),
            ("Zebra & Co", "West", "a", "True", "95.124", "test", "15.250", "4K", "3",
             "-20,000", "10,000", "30,000", "50.000", "300.0%", "00:02:00.1234567"),
        ])
        self.assertEqual((empty, no_table), ("", None))

    def test_calendar_optimization_summary_keeps_ties_and_uses_distinct_time_formats(self):
        with closing(sqlite3.connect(":memory:")) as con:
            con.executescript("""
                CREATE TABLE jobs(id,name,status);
                CREATE TABLE report_jobs(job,agent,started,finished,input_bytes,output_bytes,optimization);
                CREATE TABLE native_job_history(job,document);
                CREATE TABLE file_display_names(job,name);
                INSERT INTO jobs VALUES('b','earlier','Complete'),('a','later','Complete');
                INSERT INTO native_job_history VALUES('b','{"optimizationSourcePosition":2}'),
                                                     ('a','{"optimizationSourcePosition":1}');
                INSERT INTO report_jobs VALUES
                    ('b',NULL,NULL,'2027-01-02 01:01:00',1000,421,
                     '{"Quality":17.25,"Vmaf":94.25,"Evaluations":4,"Time":"01:02:03.1234567"}'),
                    ('a',NULL,NULL,'2027-01-02 01:01:00',1000,321,
                     '{"Quality":17.25,"Vmaf":94.25,"Evaluations":4,"Time":620000000}'); 
            """)
            start = int(datetime(2027, 1, 2, tzinfo=timezone.utc).timestamp())
            _, _, charts, report = report_schedules.scheduled_optimize_summary(con, start, start + 86400, None)
        self.assertEqual(len(charts), 5)
        self.assertEqual(charts[1].plot["points"], [("94.5", 2)])
        self.assertEqual(len(report["sections"]), 10)
        _, headers, rows = report["sections"][0]
        self.assertEqual(headers, ("Name", "Result", "Percent", "Time"))
        self.assertEqual(rows, [
            ("later", "17.2 / 94.2 / 4", "0.0 % / 32.1 %", "1:02"),
            ("earlier", "17.2 / 94.2 / 4", "0.0 % / 42.1 %", "62:03"),
        ])
        self.assertEqual(report["section_metrics"]["Lowest Times"][-1], ("time-longest", "Longest Time", "2:03"))

    def test_calendar_completion_and_detection_share_the_sqlite_whole_second_cutoff(self):
        import reporting

        stamps = (
            "2027-01-01 23:59:59.9999999", "2027-01-02 00:00:00", "2027-01-02 00:00:00.0000001",
            "2027-01-02 23:59:59", "2027-01-02 23:59:59.0000001", "2027-01-02 23:59:59.999",
            "2027-01-03 00:00:00",
        )
        start = int(datetime(2027, 1, 2, tzinfo=timezone.utc).timestamp())
        with closing(sqlite3.connect(":memory:")) as con:
            con.executescript("""
                CREATE TABLE report_jobs(id,queued,finished);
                CREATE TABLE import_history(id,document);
                CREATE TABLE detection(id,detected);
            """)
            con.executemany("INSERT INTO report_jobs VALUES(?,?,?)",
                            [(index, stamp, stamp) for index, stamp in enumerate(stamps)])
            con.executemany("INSERT INTO import_history VALUES(?,?)", [(index, "{}") for index in (1, 4)])
            con.executemany("INSERT INTO detection VALUES(?,?)", enumerate(stamps))
            for use_detection in (False, True):
                with self.subTest(detection=use_detection):
                    clause, values = reporting.report_time_window(
                        con, start, start + 86399.999, reporting.SERVER_CALENDAR_PERIOD, detection=use_detection
                    )
                    self.assertEqual(con.execute(f"""
                        SELECT r.id FROM report_jobs r
                        LEFT JOIN detection d ON d.id=r.id
                        LEFT JOIN import_history h ON h.id=r.id
                        WHERE {clause} ORDER BY r.id
                    """, values).fetchall(), [(1,), (2,), (3,)])

    def test_oracle_calendar_boundary_uses_rounded_report_and_transfer_timestamps(self):
        from types import SimpleNamespace
        import report_transfer_order
        import reporting
        from server_mysql_runtime import Connection

        def connect(version):
            raw = SimpleNamespace(get_server_info=lambda: version)
            return Connection(raw, None, None, "cutoff-fixture", "utf8mb4_bin")

        since = int(datetime(2027, 1, 2, tzinfo=timezone.utc).timestamp())
        last = since + 86399.999
        period = reporting.SERVER_CALENDAR_PERIOD
        oracle, maria = connect("8.4.11"), connect("11.4.14-MariaDB")
        live, values = reporting.report_time_window(oracle, since, last, period)
        copied, prepared = report_transfer_order.transfer_window(oracle, since, last, period, False)
        self.assertIn("TIMESTAMPADD(SECOND", live)
        self.assertIn("SUBSTR(r.finished,21,1)", live)
        self.assertEqual(values, ("2027-01-02 00:00:00", "2027-01-03 00:00:00"))
        self.assertEqual((copied, prepared), (live.replace("r.finished", "raw_finished"), values))
        self.assertEqual(reporting.report_time_window(maria, since, last, period),
                         ("unixepoch(r.finished)>=? AND unixepoch(r.finished)<?", (since, since + 86400)))

    def test_calendar_files_preserves_source_fields_and_the_whole_second_cutoff(self):
        with closing(sqlite3.connect(":memory:")) as con:
            con.executescript(("""
                CREATE TABLE jobs(id,name,flow,status);
                CREATE TABLE report_jobs(job,agent,finished,input_bytes,output_bytes);
                CREATE TABLE job_sources(job,path);
                CREATE TABLE report_library(job,name);
                CREATE TABLE native_job_history(job,document);
                INSERT INTO jobs VALUES('a','alpha','','Complete'),('b','Alpha','Flow','Complete'),
                                       ('c','late','Flow','Complete');
                INSERT INTO native_job_history VALUES
                    ('a','{"libraryName":"","unmeasuredOriginalBytes":-2}'),
                    ('b','{"name":"Alpha","libraryName":"Imported label","unmeasuredFinalBytes":-1}');
                INSERT INTO report_jobs VALUES
                    ('a',NULL,'2027-01-02 23:59:59',NULL,20),
                    ('b','HellfilesServer','2027-01-02 00:00:00',30000,NULL),
                    ('c','Late', '2027-01-02 23:59:59.999',8000,1000);
            """))
            since = int(datetime(2027, 1, 2, tzinfo=timezone.utc).timestamp())
            _, _, _, table = report_schedules.scheduled_files(con, since, since + 86399.999, None)
            old_rows = []
            report_schedules.files_report(con, since, since + 86400, old_rows)
            _, body, _, empty = report_schedules.scheduled_files(con, since + 86400, since + 172800, None)
        self.assertEqual(table, ("Files", report_schedules.CALENDAR_FILE_COLUMNS, [
            ("Alpha", "HellfilesServer", "Imported label", "Flow", "30,000", "-1", "-0.0%"),
            ("alpha", "", "", "", "-2", "20", "-1,000.0%"),
        ]))
        self.assertTrue(all(row[1] == "Internal Agent" for row in old_rows if row[0] != "late"))
        self.assertEqual((body, empty), ("", None))

    def test_calendar_flow_elements_preserve_blank_groups_and_tied_visit_order(self):
        with closing(sqlite3.connect(":memory:")) as con:
            con.executescript("""
                CREATE TABLE jobs(id,status);
                CREATE TABLE report_jobs(job,attempt,finished);
                CREATE TABLE node_results(job,attempt,node_name,node_uid);
                CREATE TABLE report_elements(job,attempt,element,visits);
                INSERT INTO jobs VALUES('first','Complete'),('second','Complete'),('failed','Failed');
                INSERT INTO report_jobs VALUES
                    ('first',1,'2027-01-02 01:00:00'),('second',1,'2027-01-02 02:00:00'),
                    ('failed',1,'2027-01-02 03:00:00');
                INSERT INTO node_results VALUES
                    ('first',1,'Zebra','ZebraPart'),('first',1,'Alpha','AlphaPart'),
                    ('first',1,NULL,'Missing'),('first',1,'','Missing'),
                    ('second',1,'Alpha','AlphaPart'),('second',1,'Zebra','ZebraPart'),
                    ('second',1,NULL,'Missing'),('failed',1,'Failed','FailedPart');
            """)
            since = int(datetime(2027, 1, 2, tzinfo=timezone.utc).timestamp())
            _, _, _, table = report_schedules.scheduled_flow_elements(con, since, since + 86399.999, None)
            _, body, _, empty = report_schedules.scheduled_flow_elements(con, since + 86400, since + 172800, None)
        self.assertEqual(table, ("Flow Element Execution", ("Name", "Count"), [
            ("Zebra", "2"), ("Alpha", "2"), ("", "2"), ("", "1"),
        ]))
        self.assertEqual((body, empty), ("", None))

    def test_calendar_processing_summary_breaks_down_selected_groups_by_stored_names(self):
        with closing(sqlite3.connect(":memory:")) as con:
            con.executescript(("""
                CREATE TABLE jobs(id,name,status);
                CREATE TABLE report_jobs(job,agent,started,finished,input_bytes,output_bytes);
                CREATE TABLE report_library(job,uid,name);
                CREATE TABLE native_job_history(job,document);
                INSERT INTO jobs VALUES('a','first','Complete'),('b','second','Complete'),('c','third','Complete');
                INSERT INTO report_jobs VALUES
                    ('a','HellfilesServer','2027-01-02 13:00:00','2027-01-02 13:00:10',1000,800),
                    ('b','Local','2027-01-02 13:00:00','2027-01-02 13:00:20',2000,1600),
                    ('c','Local','2027-01-02 13:00:00','2027-01-02 13:00:30',3000,2400);
                INSERT INTO report_library VALUES('a','one','North'),('b','two','South'),('c','three','Different');
                INSERT INTO native_job_history VALUES('c','{"libraryName":"North"}');
            """))
            start = int(datetime(2027, 1, 2, tzinfo=timezone.utc).timestamp())
            selections = {"agents": ["local", "internal"], "libraries": ["one", "two", "three"]}
            with (server_timezone("UTC"), patch("reporting.file_filter", return_value=("", ()))):
                _, _, combined, _ = report_schedules.scheduled_processing_summary(con, start, start + 86399.999, {})
                _, _, split, _ = report_schedules.scheduled_processing_summary(con, start, start + 86399.999, selections)
        self.assertEqual([line["label"] for line in combined[0].plot["series"]], ["All agents"])
        self.assertEqual(combined[3].plot["points"], [("All Libraries", 3)])
        lines = split[0].plot["series"]
        self.assertEqual([(line["label"], sum(line["values"])) for line in lines], [("Internal Agent", 1), ("Local", 2)])
        self.assertEqual(split[3].plot["points"], [("North", 2), ("South", 1)])
        self.assertEqual(split[4].plot["points"], [("North", 4000), ("South", 2000)])
        self.assertEqual([chart.plot["title"] for chart in split[3:]], ["Libraries", "Library Size"])

    def test_calendar_processing_summary_keeps_precise_ranks_and_the_global_failure_total(self):
        with closing(sqlite3.connect(":memory:")) as con:
            con.executescript("""
                CREATE TABLE jobs(id,name,status);
                CREATE TABLE report_jobs(job,agent,started,finished,input_bytes,output_bytes);
                INSERT INTO jobs VALUES('b','fast','Complete'), ('a','slow','Complete'), ('c','failed','Failed');
                INSERT INTO report_jobs VALUES
                ('b','West','2027-01-02 12:00:00','2027-01-02 12:00:00.25',8000,10000),
                ('a','East','2027-01-02 13:00:00','2027-01-02 13:01:10',8000,100),
                ('c','Other','2027-01-02 12:00:00','2027-01-02 15:00:00',9000,NULL);
            """)
            start = int(datetime(2027, 1, 2, tzinfo=timezone.utc).timestamp())
            _, _, charts, result = report_schedules.scheduled_processing_summary(con, start, start + 86399, None, agent="West")
            _, body, _, empty = report_schedules.scheduled_processing_summary(con, start, start + 86399, None, agent="Other")
        self.assertEqual([(label, value) for _, label, value in result["metrics"][1:]],
                         [("Total Files", "1"), ("Failed Files", "1")])
        self.assertIn(("top", "Storage Sized", "-2.00 KB"), result["section_metrics"]["Biggest Savings"])
        time_metrics = result["section_metrics"]["Longest Running"]
        self.assertIn(("time-shortest", "Shortest Time", "250 milliseconds"), time_metrics)
        self.assertEqual([icon for icon, _, _ in time_metrics],
                         ["period", "time-shortest", "time-average", "time-longest"])
        tables = {title: rows for title, _, rows in result["sections"]}
        self.assertEqual(tables["Biggest Savings"], [])
        self.assertEqual(tables["Longest Running"], [("fast", "250 milliseconds")])
        self.assertEqual(len(charts), 5)
        self.assertEqual((body, empty), ("", None))

    def test_library_report_migrates_and_dispatches(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as folder:
            def db():
                return sqlite3.connect(Path(folder)/"queue")
            with closing(db()) as con,con:
                con.executescript("""
                    CREATE TABLE report_schedules(id INTEGER PRIMARY KEY,recipient,frequency,day,hour,minute,since,due,status,last_due);
                    INSERT INTO report_schedules VALUES(1,'old@example.invalid','daily',1,4,0,0,9999999999,'Scheduled',NULL);
                    CREATE TABLE report_library(job,uid,name);
                    CREATE TABLE report_jobs(job,finished,input_bytes,output_bytes);
                    CREATE TABLE jobs(id,status);
                    INSERT INTO report_library VALUES('a','u','Library'),('b','u','Library');
                    INSERT INTO jobs VALUES('a','Complete'),('b','Failed'),('c','Complete');
                    INSERT INTO report_jobs VALUES('a','2027-01-01',100,110),('b','2027-01-01',NULL,NULL),('c','2027-01-01',100,0);
                """)
                report_schedules.setup(con)
                self.assertEqual(report_schedules.snapshot(con)[0]["report_type"],"processing-summary")
                report_schedules.configure(con,dict(report_type="library-savings",recipient="test@example.invalid",
                                                    frequency="monthly",day=31,time="05:20"))
                con.execute("UPDATE report_schedules SET since=0,due=unixepoch('2027-01-02') WHERE id=2")
            with patch("native_email.send",return_value=1) as relay:
                self.assertTrue(report_schedules.deliver_one(db,1798848000))
                self.assertFalse(report_schedules.deliver_one(db,1798848000))
                recipients,subject,body=relay.call_args.args
                self.assertEqual((recipients,subject),(["test@example.invalid"],"Hellfiles library savings"))
                self.assertIn("Files processed in libraries: 1",body)
                self.assertIn("Total files processed: 2",body)
                self.assertIn("Net bytes saved on measured completions: 90",body)
                self.assertIn("Measured completions: 1   Net bytes saved: -10",body)
                self.assertIn("Storage saved: -10.0%",body)
                self.assertEqual(re.findall(r"^([^\n]+)\nProcessed:", body, re.M), ["Library", "Manually Added"])

    def test_named_reports_preserve_recipients_and_can_be_disabled(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as folder:
            def db():
                return sqlite3.connect(Path(folder) / "reports.sqlite")

            baseline = {"frequency": "daily", "day": 1, "time": "08:00", "report_type": "library-savings"}
            addresses = ["first@example.invalid", "second@example.invalid"]
            with closing(db()) as con, con:
                report_schedules.setup(con)
                report_schedules.configure(con, {**baseline, "name": "Zulu", "recipients": addresses, "enabled": False})
                report_schedules.configure(con, {**baseline, "name": "Alpha", "recipient": "alpha@example.invalid"})
                con.execute("UPDATE report_schedules SET due=86400")
                alpha, zulu = report_schedules.snapshot(con)
                self.assertEqual([alpha["name"], zulu["name"]], ["Alpha", "Zulu"])
                self.assertEqual(zulu["recipients"], addresses)
                self.assertFalse(zulu["enabled"])
                self.assertEqual(alpha["recipients"], ["alpha@example.invalid"])
                with self.assertRaisesRegex(ValueError, "valid email"):
                    report_schedules.configure(con, {**baseline, "recipients": ["one@example.invalid\r\ncc:two@example.invalid"]})

            with patch("report_schedules.library_savings", return_value="Fixture"), patch("native_email.send", return_value=1) as mail:
                self.assertTrue(report_schedules.deliver_one(db, 86400))
                self.assertFalse(report_schedules.deliver_one(db, 86400))
                self.assertEqual(mail.call_args.args[0], ["alpha@example.invalid"])
                with closing(db()) as con, con:
                    report_schedules.configure(con, {"action": "state", "id": zulu["id"], "enabled": True})
                    self.assertEqual(report_schedules.snapshot(con)[1]["due"], zulu["due"])
                self.assertTrue(report_schedules.deliver_one(db, 86400))
                self.assertEqual(mail.call_args.args[:2], (addresses, "Zulu"))
                self.assertEqual(mail.call_args.kwargs["report_title"], "Library Savings")
                self.assertFalse(report_schedules.deliver_one(db, 86400))

    def test_detected_file_types_counts_primary_streams_and_includes_unmeasured_files(self):
        import json
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        import reporting

        with tempfile.TemporaryDirectory() as folder:
            def db():
                return sqlite3.connect(Path(folder) / "reports.sqlite")

            def media(format_name, *streams):
                return json.dumps({"format": format_name, "streams": streams})

            def stream(kind, codec, **details):
                return {"kind": kind, "codec": codec, **details}

            with closing(db()) as con, con:
                report_schedules.setup(con)
                con.execute("CREATE TABLE jobs(id TEXT PRIMARY KEY, name TEXT, flow TEXT, status TEXT)")
                con.execute("CREATE TABLE native_job_history(job TEXT PRIMARY KEY, document TEXT)")
                reporting.setup(con, Path(folder))
                records = [
                    ("video", "1970-01-01 00:00:00", media("matroska,webm", stream("video", "av1"),
                       stream("video", "hevc"), stream("audio", "aac"), stream("audio", "flac"))),
                    ("cover", "1970-01-01 00:05:00", media("mp3", stream("video", "mjpeg", attached_picture=True),
                       stream("audio", "mp3"))),
                    ("image", "1970-01-01 01:00:00", media("png_pipe", stream("video", "png"))),
                    ("imported", "1970-01-01 01:00:00", None),
                    ("unmeasured", "1970-01-01 01:00:00", None),
                    ("later", "1970-01-02 00:00:00", media("ogg", stream("audio", "vorbis"))),
                ]
                for key, stamp, metadata in records:
                    con.execute("INSERT INTO jobs(id,status) VALUES(?,'Complete')", (key,))
                    con.execute("UPDATE report_file_detection SET detected=? WHERE job=?", (stamp, key))
                    con.execute("UPDATE report_jobs SET queued=?,input_media=? WHERE job=?", (stamp, metadata, key))
                con.execute("UPDATE jobs SET status='Queued' WHERE id='cover'")
                con.execute("UPDATE report_jobs SET input_media=? WHERE job='cover'", (records[1][2],))
                con.execute("INSERT INTO native_job_history VALUES('imported',?)", (json.dumps(
                    {"additional": {"MediaFileInfo": {"Audio": {"Codec": None}}}}),))
                con.execute("UPDATE report_file_detection SET detected='1970-01-02 00:00:00' WHERE job='imported'")
                self.assertEqual(reporting.detected_file_types(con,0,86400),{
                    "totalFiles": 5,
                    "video": [{"codec": "av1", "count": 1}],
                    "audio": [{"codec": "aac", "count": 1}, {"codec": "mp3", "count": 1},
                              {"codec": "Undetermined", "count": 1}],
                    "image": [{"codec": "png", "count": 1}],
                })
                report_schedules.configure(con, {"recipient":"case@example.invalid", "frequency":"daily", "day":1,
                    "time":"08:00", "report_type":"detected-file-types"})
                con.execute("UPDATE report_schedules SET since=0,due=86400")
            with patch("native_email.send",return_value=1) as mail:
                self.assertTrue(report_schedules.deliver_one(db,86400))
                addresses,subject,body=mail.call_args.args
                self.assertEqual(addresses,["case@example.invalid"])
                self.assertEqual(subject,"Hellfiles detected file types")
                self.assertIn("Total files: 5",body)
                self.assertIn("3. Undetermined: 1",body)
                self.assertNotIn("vorbis",body)
                self.assertEqual([label for label,image in mail.call_args.kwargs["charts"]],
                                 ["Video codecs","Audio codecs","Image codecs"])

    def test_saved_filters_intersect_groups_require_each_tag_and_preserve_due(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from uuid import UUID
        import app
        import reporting

        def identifier(number):
            return str(UUID(int=number))

        data = dict(report_type="files", frequency="daily", day=1, time="12:00", recipient="filters@example.invalid")
        agent, library, flow, first, second = [identifier(number) for number in range(91,96)]
        filters = {"agents":[agent], "libraries":[library], "flows":[flow], "tags":[first,second,first]}
        with TemporaryDirectory() as folder, patch.object(app,"DATA",Path(folder)/"data"):
            app.setup()
            with closing(app.db()) as con, con:
                con.execute("INSERT INTO nodes(name,seen,uid) VALUES('Worker',0,?)",(agent,))
                for job in ("match", "missing-tag", "other-library"):
                    con.execute("INSERT INTO jobs(id,name,status) VALUES(?,?,'Complete')",(job,job))
                    con.execute("UPDATE report_jobs SET agent='Worker',finished='1970-01-01 12:00:00' WHERE job=?",(job,))
                    con.execute("INSERT INTO file_flow_used(job,uid) VALUES(?,?)",(job,flow))
                    record_library = identifier(999) if job == "other-library" else library
                    con.execute("INSERT INTO report_library(job,uid,name) VALUES(?,?,'Fixture')",(job,record_library))
                    con.execute("INSERT INTO file_tags VALUES(?,?)",(job,first))
                    if job != "missing-tag":
                        con.execute("INSERT INTO file_tags VALUES(?,?)",(job,second))
                    con.execute("INSERT INTO report_elements(job,element,stamp,visits) VALUES(?,'Copy',1,1)",(job,))
                report_schedules.configure(con,{**data,"filters":filters})
                saved, = report_schedules.snapshot(con)
                self.assertEqual(saved["filters"]["tags"],[first,second])
                con.execute("INSERT INTO job_sources(job,path) VALUES('match','/fixture/match')")
                con.execute("UPDATE report_jobs SET input_bytes=0,output_bytes=3000 WHERE job='match'")
                rows = []
                report_schedules.files_report(con,0,86400,rows,filters=saved["filters"])
                self.assertEqual(rows,[("/fixture/match","Worker","Fixture","","0","3,000","∞")])
                self.assertEqual(reporting.element_counts(con,0,86400,filters={"libraries":[library]}),
                                 [{"element":"Copy","count":2}])
                report_schedules.configure(con,{**data,"id":saved["id"],"name":"Renamed"})
                edited, = report_schedules.snapshot(con)
                self.assertEqual((edited["filters"],edited["due"]),(saved["filters"],saved["due"]))
                report_schedules.configure(con,{**data,"id":saved["id"],"report_type":"codecs"})
                changed, = report_schedules.snapshot(con)
                self.assertEqual(changed["filters"],{})

    def test_report_presets_cover_calendar_days_and_rolling_windows(self):
        now = datetime(2028,5,31,13,45,20,tzinfo=timezone.utc)
        presets = {item["id"]: (item["since"],item["until"]) for item in report_schedules.report_periods(now)}

        def stamp(year,month,day,hour=0,minute=0,second=0):
            return int(datetime(year,month,day,hour,minute,second,tzinfo=timezone.utc).timestamp())

        self.assertEqual(presets["yesterday"],(stamp(2028,5,30),stamp(2028,5,31)))
        self.assertEqual(presets["last31"],(stamp(2028,4,30,13,45,20),stamp(2028,5,31,13,55,21)))
        self.assertEqual(presets["last3months"],(stamp(2028,2,29),stamp(2028,6,1)))
        self.assertEqual(len(presets),9)

    def test_precise_rolling_options_keep_wall_clock_bounds_and_legacy_seconds(self):
        from zoneinfo import ZoneInfo

        zone = ZoneInfo("America/Chicago")
        now = datetime(2026, 11, 26, 22, 6, 33, 371567, tzinfo=zone)
        options = {item["id"]: item for item in report_schedules.report_periods(now)}
        end = 1795752993371
        for key, duration in (("last24", 87000), ("last7", 605400), ("last31", 2682600)):
            preset = options[key]
            self.assertEqual((preset["sinceMs"], preset["untilMs"]), (end - duration * 1000, end))
            self.assertEqual((preset["since"], preset["until"]), (end // 1000 - duration, end // 1000 + 1))
            query = {"period": key, "sinceMs": preset["sinceMs"], "untilMs": preset["untilMs"]}
            self.assertEqual(report_schedules.on_demand_bounds(query), (end / 1000 - duration, end / 1000, "rolling"))
            for invalid in ({**query, "period": []}, {**query, "since": 0}, {**query, "sinceMs": False},
                            {**query, "untilMs": None}, {**query, "period": "today"}):
                with self.assertRaises(ValueError):
                    report_schedules.on_demand_bounds(invalid)
        self.assertNotIn("sinceMs", options["today"])

    def test_report_presets_and_custom_ranges_use_the_sqlite_whole_second_cutoff(self):
        start = int(datetime(2027, 1, 2, tzinfo=timezone.utc).timestamp())
        sample = json.dumps({"Quality": 18})
        jobs = {
            "before-start.mkv": "2027-01-01 23:59:59.9999999",
            "at-start.mkv": "2027-01-02 00:00:00",
            "whole-second.mkv": "2027-01-02 23:59:59",
            "zero-fraction.mkv": "2027-01-02 23:59:59.0000000",
            "next-tick.mkv": "2027-01-02 23:59:59.0000001",
            "next-microsecond.mkv": "2027-01-02 23:59:59.000001",
            "next-day.mkv": "2027-01-03 00:00:00",
        }
        with closing(sqlite3.connect(":memory:")) as con:
            con.executescript("""
                CREATE TABLE jobs(id,name,status,flow);
                CREATE TABLE report_jobs(job,agent,started,finished,input_bytes,output_bytes,optimization);
                CREATE TABLE native_job_history(job,document);
                CREATE TABLE job_sources(job,path);
                CREATE TABLE report_library(job,uid,name);
            """)
            for number, (name, finished) in enumerate(jobs.items()):
                con.execute("INSERT INTO jobs VALUES(?,?,'Complete','Fixture')", (number, name))
                con.execute("INSERT INTO report_jobs VALUES(?,'Fixture',?,?,100,80,?)",
                            (number, finished, finished, sample))
            for kind in ("optimize-summary", "optimized-files"):
                query = {"report": kind, "since": start, "until": start + 86400}
                for preset in ("today", "yesterday", "last3months", "last6months", "last12months"):
                    with self.subTest(kind=kind, preset=preset):
                        _, body, _, _ = report_schedules.on_demand(con, {**query, "period": preset})
                        self.assertEqual({name for name in jobs if name in body},
                                         {"at-start.mkv", "whole-second.mkv", "zero-fraction.mkv"})
                        self.assertIn("Optimized files: 3", body)
                        if kind == "optimized-files":
                            self.assertIn("Files processed: 3", body)
                for control in ({}, {"period": "last24"}):
                    _, body, _, _ = report_schedules.on_demand(con, {**query, **control})
                    self.assertIn("next-tick.mkv", body)
                    self.assertIn("next-microsecond.mkv", body)
                    self.assertNotIn("next-day.mkv", body)
                exact = {"report": kind, "period": "last24", "sinceMs": start * 1000 + 371,
                         "untilMs": (start + 86399) * 1000 + 371}
                _, body, _, _ = report_schedules.on_demand(con, exact)
                self.assertEqual({name for name in jobs if name in body},
                                 {"at-start.mkv", "whole-second.mkv", "zero-fraction.mkv"})
            for kind, metric in (("files", None), ("files-processed", "Files processed"),
                                 ("processing-summary", "Files processed"), ("library-savings", "Total files processed"),
                                 ("optimize-summary", "Optimized files")):
                query = {"report": kind, "since": start, "until": start + 86400}
                for preset in ("today", "custom"):
                    with self.subTest(kind=kind, preset=preset):
                        _, body, _, _ = report_schedules.on_demand(con, {**query, "period": preset})
                        if metric:
                            self.assertIn(f"\n{metric}: 3\n", body)
                        if kind in ("files", "files-processed", "processing-summary", "optimize-summary"):
                            self.assertEqual({name for name in jobs if name in body},
                                             {"at-start.mkv", "whole-second.mkv", "zero-fraction.mkv"})

    def test_library_savings_orders_titles_by_server_culture(self):
        start = int(datetime(2027, 1, 2, tzinfo=timezone.utc).timestamp())
        with closing(sqlite3.connect(":memory:")) as con:
            con.executescript("""
                CREATE TABLE jobs(id,name,status);
                CREATE TABLE report_jobs(job,finished,input_bytes,output_bytes);
                CREATE TABLE report_library(job,uid,name);
            """)
            for job, name in enumerate(("Zebra", "apple", "Äther"), 1):
                con.execute("INSERT INTO jobs VALUES(?,?,'Complete')", (job, name))
                con.execute("INSERT INTO report_jobs VALUES(?,'2027-01-02 12:30:00',5200,2600)", (job,))
                con.execute("INSERT INTO report_library VALUES(?,?,?)", (job, str(job), name))
            excluded = ("LC_ALL", "LC_MESSAGES", "LC_COLLATE", "LANG")
            defaults = {key: value for key, value in os.environ.items() if key not in excluded}
            for settings, expected, saved, percent, january in (
                ({"LC_ALL":"en_US.UTF-8"}, ["apple", "Äther", "Zebra"], "7,800", "50.0%", "Jan"),
                ({"LC_ALL":"sv_SE.UTF-8"}, ["apple", "Zebra", "Äther"], "7\u00a0800", "50,0\u00a0%", "jan."),
                ({"LANG":"en_US.UTF-8", "LC_COLLATE":"sv_SE.UTF-8"},
                 ["apple", "Äther", "Zebra"], "7,800", "50.0%", "Jan"),
                ({"LANG":"sv_SE.UTF-8", "LC_MESSAGES":"fr_FR.UTF-8", "LC_COLLATE":"sv_SE.UTF-8"},
                 ["apple", "Äther", "Zebra"], "7\u202f800", "50,0\u00a0%", "janv."),
                ({"LANG":"sv_SE.UTF-8", "LC_ALL":""}, ["apple", "Äther", "Zebra"], "7,800", "50.0%", "Jan"),
            ):
                with (self.subTest(locale=settings), server_timezone("UTC"),
                      patch.dict(os.environ, {**defaults, **settings, "TZ":"UTC"}, clear=True)):
                    body = report_schedules.library_savings(con, start, start + 86400)
                    self.assertTrue(body.startswith(f"Library savings for 2 {january} - 3 {january}\n"))
                    self.assertEqual(re.findall(r"^([^\n]+)\nProcessed:", body, re.M), expected)
                    self.assertIn(f"Net bytes saved on measured completions: {saved}", body)
                    self.assertEqual(re.findall(r"^Storage saved: (.+)$", body, re.M), [percent] * 3)

    def test_library_savings_labels_local_calendar_and_custom_end_dates(self):
        label = report_schedules.library_savings_period
        def utc(year, month, day, hour=0, minute=0):
            return datetime(year, month, day, hour, minute, tzinfo=timezone.utc).timestamp()

        with server_timezone("America/Chicago"), patch.dict(os.environ, {"LC_ALL":"fr_FR.UTF-8"}):
            start = utc(2027, 3, 14, 6)
            end = utc(2027, 3, 15, 5)
            self.assertEqual(label(start, end, "yesterday"), "14 mars - 14 mars")
            self.assertEqual(label(start, end, "custom"), "14 mars - 14 mars")
            self.assertEqual(label(start, end + 60, "custom"), "14 mars - 15 mars")
            self.assertEqual(label(start, end - .001, None), "14 mars - 14 mars")
            self.assertEqual(label(start, end, "rolling"), "14 mars - 15 mars")
            self.assertEqual(label(report_schedules.FIRST_REPORT_SECOND,
                                   report_schedules.LAST_REPORT_SECOND, "any"), "All Time")

        with server_timezone("UTC"), patch.dict(os.environ, {"LC_ALL":"C"}):
            horizon = datetime.now().year + 10
            self.assertEqual(label(utc(1999, 12, 31), utc(horizon, 1, 1), "custom"), "31 Dec - 31 Dec")
            self.assertEqual(label(utc(1999, 12, 31), utc(horizon + 1, 1, 1, 0, 1), "custom"), "All Time")
            self.assertEqual(label(utc(2000, 1, 1), utc(horizon + 1, 1, 1, 0, 1), "custom"), "1 Jan - 1 Jan")
            self.assertEqual(label(utc(1582, 10, 10), utc(1582, 10, 15), "custom"), "10 Oct - 14 Oct")

    def test_custom_report_picker_uses_server_wall_clock_and_preserves_epoch_bounds(self):
        bounds = report_schedules.on_demand_bounds
        with server_timezone("America/Chicago"):
            cases = (
                ("2026-11-25T00:00", "2026-11-25T23:59", 1795586400, 1795672800),
                ("2026-11-01T01:30", "2026-11-01T01:31", 1793518200, 1793518320),
                ("2026-03-08T02:30", "2026-03-08T03:31", 1772958600, 1772958720),
                ("2026-07-01T12:00", "2026-07-01T12:01", 1782925200, 1782925320),
            )
            for start, end, since, until in cases:
                with self.subTest(start=start, end=end):
                    local = {"period": "custom", "sinceLocal": start, "untilLocal": end}
                    numeric = {"period": "custom", "since": since, "until": until}
                    self.assertEqual(bounds(local), (since, until, "custom"))
                    self.assertEqual(bounds(local), bounds(numeric))
            self.assertEqual(bounds({"period": "custom", "sinceLocal": "2026-11-25T00:00"}),
                             (1795586400, report_schedules.LAST_REPORT_SECOND, None))
            self.assertEqual(bounds({"period": "custom", "untilLocal": "2026-11-25T23:59"}),
                             (0, 1795672800, "custom"))
            for option in ({"period": "today", "sinceLocal": "2026-11-25T00:00"},
                           {"period": "custom", "since": 0, "untilLocal": "2026-11-25T23:59"},
                           {"period": "custom", "sinceLocal": "2026-11-25T00:00Z"},
                           {"period": "custom", "untilLocal": "2026-02-29T00:00"},
                           {"period": "custom", "sinceLocal": "2026-11-25T03:30", "untilLocal": "2026-11-25T03:20"}):
                self.assertRaisesRegex(ValueError, "Invalid report period", bounds, option)
        with server_timezone("Asia/Kathmandu"):
            self.assertEqual(report_schedules.server_report_minute("2026-11-25T23:59"), 1795630440)

    def test_on_demand_media_and_element_periods_use_their_own_timestamps(self):
        start = int(datetime(2027, 1, 2, tzinfo=timezone.utc).timestamp())
        cutoff = "2027-01-02 23:59:59"
        late = cutoff + ".0000001"
        with closing(sqlite3.connect(":memory:")) as con:
            con.executescript("""
                CREATE TABLE jobs(id,name,status);
                CREATE TABLE report_jobs(job,queued,finished,attempt,input_media,output_media);
                CREATE TABLE report_file_detection(job,detected);
                CREATE TABLE native_job_history(job,document);
                CREATE TABLE file_workflow_metadata(job,original,final);
                CREATE TABLE node_results(job,attempt,node_name,node_uid);
                CREATE TABLE report_elements(job,attempt,element,visits);
                INSERT INTO jobs VALUES(1,'First','Complete'), (2,'Second','Complete'), (3,'Pending','Queued');
                INSERT INTO node_results VALUES(1,1,'First element',NULL), (2,1,'Late element',NULL);
            """)
            for job, created, finished, codec, language in (
                (1, late, cutoff, "h264", "eng"),
                (2, cutoff, late, "vp9", "deu"),
            ):
                con.execute("INSERT INTO report_jobs VALUES(?,?,?,1,NULL,NULL)", (job, created, finished))
                document = {"originalMetadata": {"Video Codec": codec, "Audio Language": language,
                                                "Audio 2 Language": "spa"},
                            "additional": {"MediaFileInfo": {"Video": {"Codec": codec}}}}
                con.execute("INSERT INTO native_job_history VALUES(?,?)", (job, json.dumps(document)))
            pending = json.dumps({"streams": [{"kind": "video", "codec": "av1"}]})
            con.execute("INSERT INTO report_jobs VALUES(3,?,NULL,1,?,NULL)", (late, pending))
            con.execute("INSERT INTO report_file_detection VALUES(3,?)", (cutoff,))

            for preset in ("today", "custom"):
                base = {"period": preset, "since": start, "until": start + 86400}
                def body(report):
                    return report_schedules.on_demand(con, {**base, "report": report})[1]

                with self.subTest(preset=preset):
                    detection = body("detected-file-types")
                    self.assertIn("Total files: 2", detection)
                    self.assertIn("vp9: 1", detection)
                    self.assertIn("av1: 1", detection)
                    self.assertNotIn("h264", detection)
                    codecs = body("codecs")
                    self.assertIn("h264: 1", codecs)
                    self.assertNotIn("vp9", codecs)
                    languages = body("languages")
                    self.assertIn("English: 1", languages)
                    self.assertIn("Spanish: 1", languages)
                    self.assertNotIn("German", languages)
                    elements = body("flow-element-execution")
                    self.assertIn("First element: 1", elements)
                    self.assertNotIn("Late element", elements)

    def test_optimization_duration_uses_native_history_ticks(self):
        start = int(datetime(2027, 1, 2, tzinfo=timezone.utc).timestamp())
        sample = {"Time": 2_000_000_000, "EstimatedSizePercent": 65, "Forced": True}
        with closing(sqlite3.connect(":memory:")) as con:
            con.executescript("""
                CREATE TABLE jobs(id,name,status);
                CREATE TABLE report_jobs(job,agent,started,finished,input_bytes,output_bytes,optimization);
                CREATE TABLE native_job_history(job,document);
                INSERT INTO jobs VALUES(1,'imported.mkv','Complete');
            """)
            con.execute("""INSERT INTO report_jobs VALUES(1,'Fixture','2027-01-02 11:01:00',
                        '2027-01-02 11:12:00',123000000,72000000,?)""", (json.dumps(sample),))
            _, detail, _, _ = report_schedules.on_demand(con, {
                "report": "optimized-files", "since": start, "until": start + 86400,
            })
            for expected in ("Optimization minutes: 3.33", "Processing minutes: 11.00",
                             "Estimated size (%): 65.00", "Final size (%): 58.54",
                             "Bytes saved: 51,000,000.00", "Forced encode: Yes",
                             "Optimized files: 1", "Average optimization minutes: 3.33",
                             "Net bytes saved: 51,000,000"):
                self.assertIn(expected, detail)
            _, summary, _, _ = report_schedules.on_demand(con, {
                "report": "optimize-summary", "since": start, "until": start + 86400,
            })
            self.assertIn("Optimization minutes\nLowest: 3.33   Highest: 3.33", summary)
            self.assertIn("Processing minutes\nLowest: 11.00   Highest: 11.00", summary)

    def test_optimize_summary_ranks_six_and_includes_metric_context(self):
        with closing(sqlite3.connect(":memory:")) as con:
            con.executescript("""
                CREATE TABLE jobs(id,name,status);
                CREATE TABLE report_jobs(job,agent,started,finished,input_bytes,output_bytes,optimization);
                CREATE TABLE native_job_history(job,document);
            """)
            insertion_order = [5, 1, 7, 3, 2, 0, 4, 6]
            for index in insertion_order:
                sample = {"Quality": 13 + index, "Vmaf": 94.25, "Evaluations": 3, "Time": 2_000_000_000,
                          "EstimatedSizePercent": 62.5}
                con.execute("INSERT INTO jobs VALUES(?,?,'Complete')", (index, f"file-{index}"))
                con.execute("""INSERT INTO report_jobs VALUES(?,'Fixture',?,
                            '2027-01-02 11:12:00',2000,1500,?)""",
                            (index, f"2027-01-02 11:0{index}:00", json.dumps(sample)))
            start = int(datetime(2027, 1, 2, tzinfo=timezone.utc).timestamp())
            _, message, charts, tables = report_schedules.on_demand(con, {
                "report": "optimize-summary", "since": start, "until": start + 86400,
            })
            self.assertEqual(len(charts), 5)
            self.assertTrue(all(chart.png.startswith(b"\x89PNG\r\n\x1a\n") for chart in charts))
            self.assertEqual(charts[1].plot["points"], [("94.5", 8)])
            self.assertIn("VMAF\nLowest: 94.25", tables["summary"])
            self.assertIn("Distribution: 94.5 (8)", tables["summary"])
            self.assertEqual(len(tables["sections"]), 10)
            low, high = tables["sections"][:2]
            self.assertEqual([row[0] for row in low[2]], [f"file-{i}" for i in range(6)])
            self.assertEqual([row[0] for row in high[2]], [f"file-{i}" for i in range(7, 1, -1)])
            for _, _, rows in tables["sections"][2:]:
                self.assertEqual([row[0] for row in rows], [f"file-{i}" for i in insertion_order[:6]])
            con.executemany("INSERT INTO native_job_history VALUES(?,?)", [
                (job, json.dumps({"optimizationSourcePosition": position}))
                for job, position in ((5, 3_000_000_002), (2, 3_000_000_001), (6, 3_000_000_000))
            ])
            _, _, _, ranked = report_schedules.on_demand(con, {
                "report": "optimize-summary", "since": start, "until": start + 86400,
            })
            for _, _, rows in ranked["sections"][2:]:
                self.assertEqual([row[0] for row in rows], [f"file-{i}" for i in [6, 1, 7, 3, 2, 0]])
            self.assertEqual(low[2][0], ("file-0", "13.00", "94.25", "3.00", "3.33", "62.50", "75.00"))
            self.assertIn("file-0 | 13.00 | 94.25 | 3.00 | 3.33 | 62.50 | 75.00", message)
            links = []
            _, _, _, preview = report_schedules.on_demand(con, {
                "report": "optimize-summary", "since": start, "until": start + 86400,
            }, file_links=links)
            self.assertEqual(preview, ranked)
            self.assertEqual(len(links), 60)
            for link in links:
                cell = ranked["sections"][link["section"]][2][link["row"]][0]
                self.assertEqual(cell, f"file-{link['id']}")

            name = "same 🎬\nfile"
            con.execute("UPDATE jobs SET name=? WHERE id IN (5,6)", (name,))
            live_name = "same local name"
            con.execute("UPDATE jobs SET name=? WHERE id IN (1,7)", (live_name,))
            detail = {"report": "optimized-files", "since": start, "until": start + 86400}
            links.clear()
            with_links = report_schedules.on_demand(con, detail, file_links=links)
            self.assertEqual(with_links, report_schedules.on_demand(con, detail))
            self.assertEqual({link["id"] for link in links}, set(insertion_order))
            self.assertEqual(len(links), 8)
            self.assertEqual([link["id"] for link in links if link["id"] in (5, 6)], [6, 5])
            self.assertEqual([link["id"] for link in links if link["id"] in (1, 7)], [1, 7])
            for link in links:
                label = with_links[1][link["start"]:link["start"] + link["length"]]
                value = {5: name, 6: name, 1: live_name, 7: live_name}.get(link["id"], f"file-{link['id']}")
                self.assertEqual(label, value)

    def test_resolution_keeps_optimization_summary_and_details_in_scope(self):
        import json
        standard = {"width":1280,"height":720,"quality":22,"vmaf":95,"evaluations":3,"encoder":"x265"}
        portrait = {**standard,"width":1080,"height":1920}
        imported = {"Resolution":"720P","Quality":21,"Vmaf":97,"Evaluations":4,"Encoder":"x265"}
        with closing(sqlite3.connect(":memory:")) as con:
            con.executescript("""
                CREATE TABLE jobs(id,name,status);
                CREATE TABLE report_jobs(job,agent,started,finished,input_bytes,output_bytes,optimization);
                CREATE TABLE native_job_history(job,document);
            """)
            for name,sample in (("native-hd",standard),("stored-HD",imported),("portrait",portrait)):
                con.execute("INSERT INTO jobs VALUES(?,?,'Complete')",(name,name))
                con.execute("INSERT INTO report_jobs VALUES(?,'Agent','1970-01-01 00:00:00','1970-01-01 00:02:00',100,50,?)",
                            (name,json.dumps(sample)))
            for kind in ("optimized-files","optimize-summary"):
                _, report, *_ = report_schedules.on_demand(con, {"report":kind,"since":0,"until":86400,
                                                                  "filters":{"resolutions":["720P"]}})
                self.assertIn("native-hd",report)
                self.assertIn("stored-HD",report)
                self.assertNotIn("portrait",report)
                if kind == "optimized-files":
                    self.assertIn("Files processed: 2",report)
            with self.assertRaisesRegex(ValueError,"Unsupported report filters"):
                report_schedules.on_demand(con,{"report":"files","filters":{"resolutions":["720p"]}})

    def test_month_end_delivery_retains_requested_day(self):
        def stamp(year, month, day):
            return datetime(year,month,day,8,30,tzinfo=timezone.utc).timestamp()
        for year, february in [(2027,28),(2028,29),(2100,28),(2400,29)]:
            with self.subTest(year=year):
                due=report_schedules.next_due(stamp(year,1,31),"monthly",31,8,30)
                self.assertEqual(due,stamp(year,2,february))
                self.assertEqual(report_schedules.next_due(due,"monthly",31,8,30),stamp(year,3,31))

    def test_language_treemap_uses_selected_direction_and_numbered_legend(self):
        import json
        import zlib
        with closing(sqlite3.connect(":memory:")) as con:
            con.executescript("""
                CREATE TABLE jobs(id,status);
                CREATE TABLE report_jobs(job,finished,input_media,output_media);
                CREATE TABLE native_job_history(job,document);
                CREATE TABLE file_workflow_metadata(job,original,final);
                INSERT INTO jobs VALUES(1,'Complete');
            """)
            streams = [{"kind":"audio","language":lang} for lang in ("eng","eng","eng","fra")]
            streams.append({"kind":"subtitle","language":"eng"})
            con.execute("INSERT INTO report_jobs VALUES(1,'2027-01-02',?,NULL)",(json.dumps({"streams":streams}),))
            charts=[]
            text=report_schedules.stream_report(con,0,2_000_000_000,"languages","input",charts)
            self.assertIn("1. English: 3\n2. French: 1",text)
            self.assertNotIn("subtitle",text)
            (title,png),=charts
            self.assertIn("Input audio languages",title)
            offset=png.index(b"IDAT")
            size=int.from_bytes(png[offset-4:offset],"big")
            scan=zlib.decompress(png[offset+4:offset+4+size])
            mid=120*(600*3+1)+1
            self.assertEqual(scan[mid:mid+3],scan[mid+448*3:mid+449*3])
            self.assertNotEqual(scan[mid:mid+3],scan[mid+450*3:mid+451*3])
            charts=[]
            report_schedules.stream_report(con,0,2_000_000_000,"languages","output",charts)
            self.assertFalse(charts)

    def test_browser_chart_quantities_support_external_database_numbers(self):
        from datetime import date
        from decimal import Decimal
        from report_charts import library_distribution, processing_trends

        day = date(2027, 1, 2)
        trends = processing_trends({"All agents": {day: (1, Decimal("153000"), Decimal("478"))}}, day, day)
        _, library_size = library_distribution([("All Libraries", 1, Decimal("153000"))])
        self.assertEqual([json.loads(json.dumps(chart.plot))["series"][0]["values"] for chart in trends],
                         [[1], [153000], [478]])
        self.assertEqual(json.loads(json.dumps(library_size.plot))["points"], [["All Libraries", 153000]])

    def test_custom_processing_reports_keep_days_without_files(self):
        from datetime import timedelta
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        import app

        first = datetime(2024, 1, 1, 12, tzinfo=timezone.utc)
        last = first.replace(hour=0) + timedelta(days=741)
        since = int(first.timestamp())
        until = int(last.timestamp())
        started = datetime.fromtimestamp(since + 60, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        ended = datetime.fromtimestamp(since + 90, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        expected = [(first.date() + timedelta(days=offset)).isoformat() for offset in range(741)]
        with (TemporaryDirectory() as folder, patch.object(app, "DATA", Path(folder)), server_timezone("UTC")):
            app.setup()
            with closing(app.db()) as con, con:
                con.execute("INSERT INTO jobs(id,name,status) VALUES('custom-calendar','calendar.txt','Complete')")
                con.execute("""UPDATE report_jobs SET started=?,finished=?,input_bytes=800,output_bytes=400
                    WHERE job='custom-calendar'""", (started, ended))
                for report in ("processing-summary", "files-processed"):
                    with self.subTest(report=report):
                        model = {"report":report, "since":since, "until":until}
                        _, _, daily, _ = report_schedules.on_demand(con, {**model, "period":"custom"})
                        _, _, sparse, _ = report_schedules.on_demand(con, {**model, "until":until - 1})
                        for chart, baseline, sample in zip(daily[:3], sparse[:3], (1, 800, 30), strict=True):
                            self.assertEqual(chart.plot["labels"], expected)
                            self.assertEqual(chart.plot["series"][0]["values"], [sample] + [0] * 740)
                            self.assertLess(len(baseline.plot["labels"]), len(expected))
                            self.assertEqual(chart.png, baseline.png)

    def test_short_custom_reports_project_reference_hourly_labels(self):
        from datetime import timedelta
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        import app

        first = datetime(2026, 3, 8, 22, tzinfo=timezone.utc)
        since = int(first.timestamp())
        until = since + 4 * 3600
        labels = [(first + timedelta(hours=offset)).isoformat().replace("+00:00", "Z") for offset in range(4)]
        with (TemporaryDirectory() as folder, patch.object(app, "DATA", Path(folder)), server_timezone("UTC")):
            app.setup()
            with closing(app.db()) as con, con:
                for key, day, hour, size in (("late", 8, 22, 100), ("evening", 8, 23, 900),
                                             ("morning", 9, 0, 600)):
                    start = f"2026-03-{day:02d} {hour:02d}:20:00"
                    end = f"2026-03-{day:02d} {hour:02d}:20:30"
                    con.execute("INSERT INTO jobs(id,name,status) VALUES(?,?,'Complete')", (key, key))
                    con.execute("UPDATE report_jobs SET started=?,finished=?,input_bytes=? WHERE job=?",
                                (start, end, size, key))
                for report, values in (("processing-summary", [1, 1, 1, 0]),
                                       ("files-processed", [0, 0, 1, 0])):
                    with self.subTest(report=report):
                        model = {"report":report, "since":since, "until":until, "period":"custom"}
                        _, body, charts, _ = report_schedules.on_demand(con, model)
                        self.assertIn("Files processed: 3", body)
                        self.assertEqual(charts[0].plot["labels"], labels)
                        self.assertEqual(charts[0].plot["interval"], "hour")
                        self.assertEqual(charts[0].plot["series"][0]["values"], values)
                        _, _, shifted, _ = report_schedules.on_demand(con, {**model, "since":since + 17 * 60})
                        self.assertEqual(shifted[0].plot["labels"][0], "2026-03-08T22:17:00Z")
                        self.assertEqual(shifted[0].plot["series"][0]["values"], [0, 0, 0, 0])

    def test_rolling_reports_label_utc_days_with_server_local_values(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        import app

        opening = datetime(2026, 11, 28, 4, 48, tzinfo=timezone.utc)
        cutoff = datetime(2026, 11, 29, 4, 58, tzinfo=timezone.utc)
        bounds = {"sinceMs": int(opening.timestamp()) * 1000,
                  "untilMs": int(cutoff.timestamp()) * 1000, "period": "last24"}
        with (TemporaryDirectory() as folder, patch.object(app, "DATA", Path(folder)),
              server_timezone("America/Chicago")):
            app.setup()
            with closing(app.db()) as con, con:
                for key, hour in (("afternoon", 20), ("evening", 23)):
                    con.execute("INSERT INTO jobs(id,name,status) VALUES(?,?,'Complete')", (key, key))
                    con.execute("UPDATE report_jobs SET started=?,finished=?,input_bytes=? WHERE job=?",
                                (f"2026-11-28 {hour}:20:00", f"2026-11-28 {hour}:20:30", 100, key))
                for report in ("processing-summary", "files-processed"):
                    with self.subTest(report=report):
                        _, body, charts, _ = report_schedules.on_demand(con, {"report": report, **bounds})
                        self.assertIn("Files processed: 2", body)
                        self.assertEqual(charts[0].plot["labels"], ["2026-11-28", "2026-11-29"])
                        self.assertEqual(charts[0].plot["series"][0]["values"], [2, 0])

    def test_calendar_month_charts_end_on_the_last_selected_utc_day(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from zoneinfo import ZoneInfo
        import app

        with TemporaryDirectory() as folder, patch.object(app, "DATA", Path(folder)):
            app.setup()
            with closing(app.db()) as con, con:
                for key, stamp in (("first", "2026-08-29 06:00:00"),
                                   ("last", "2026-11-29 15:00:00"),
                                   ("outside", "2026-11-30 00:00:00")):
                    con.execute("INSERT INTO jobs(id,name,status) VALUES(?,?,'Complete')", (key, key))
                    con.execute("UPDATE report_jobs SET started=?,finished=?,input_bytes=? WHERE job=?",
                                (stamp, stamp, 100, key))
                for zone, first, points in (("UTC", "2026-08-29", 93), ("Asia/Kathmandu", "2026-08-28", 94)):
                    clock = ZoneInfo(zone)
                    period = {"period": "last3months",
                              "since": int(datetime(2026, 8, 29, tzinfo=clock).timestamp()),
                              "until": int(datetime(2026, 11, 30, tzinfo=clock).timestamp())}
                    with server_timezone(zone):
                        for report in ("processing-summary", "files-processed"):
                            with self.subTest(zone=zone, report=report):
                                _, body, charts, _ = report_schedules.on_demand(con, {"report": report, **period})
                                self.assertIn("Files processed: 2", body)
                                plot = charts[0].plot
                                self.assertEqual(len(plot["labels"]), points)
                                self.assertEqual((plot["labels"][0], plot["labels"][-1]), (first, "2026-11-29"))
                                self.assertEqual(sum(plot["series"][0]["values"]), 2)

    def test_stream_report_prefers_saved_workflow_metadata(self):
        with closing(sqlite3.connect(":memory:")) as con:
            con.executescript("""
                CREATE TABLE jobs(id,status);
                CREATE TABLE report_jobs(job,finished,input_media,output_media);
                CREATE TABLE native_job_history(job,document);
                CREATE TABLE file_workflow_metadata(job,original,final);
                INSERT INTO jobs VALUES(1,'Complete'),(2,'Failed');
            """)
            probed = json.dumps({"streams":[{"kind":"video","codec":"probed"}]})
            before = json.dumps({"Video Codec":"h264","Audio Language":"fre","Audio 2 Language":"en"})
            after = json.dumps({"Video Codec":"hevc","Audio Language":"fra","Audio 2 Language":"jpn"})
            for job in (1,2):
                con.execute("INSERT INTO report_jobs VALUES(?,'2027-01-03 00:00:00',?,?)",(job,probed,probed))
            con.execute("INSERT INTO file_workflow_metadata VALUES(1,?,?)",(before,after))
            con.execute("INSERT INTO file_workflow_metadata VALUES(2,?,?)",
                        (json.dumps({"Video Codec":"failed-only"}),after))
            start = int(datetime(2027,1,2,tzinfo=timezone.utc).timestamp())
            input_report = report_schedules.stream_report(con,start,start+86400,"codecs","input")
            self.assertIn("h264: 1",input_report)
            self.assertNotIn("probed",input_report)
            self.assertNotIn("failed-only",input_report)
            output_report = report_schedules.stream_report(con,start,start+86400,"codecs","output")
            self.assertIn("hevc: 1",output_report)
            self.assertNotIn("h264: 1",output_report)
            input_languages = report_schedules.stream_report(con,start,start+86400,"languages","input")
            self.assertIn("French: 1",input_languages)
            self.assertIn("English: 1",input_languages)
            con.execute("UPDATE file_workflow_metadata SET final='{}' WHERE job=1")
            fallback = report_schedules.stream_report(con,start,start+86400,"codecs","output")
            self.assertIn("probed: 1",fallback)

    def test_media_reports_apply_source_order_to_eligible_rows(self):
        import reporting

        with closing(sqlite3.connect(":memory:")) as con:
            con.executescript("""
                CREATE TABLE jobs(id,status);
                CREATE TABLE report_jobs(job,queued,finished,input_media,output_media);
                CREATE TABLE native_job_history(job,document);
                CREATE TABLE file_workflow_metadata(job,original,final);
                CREATE TABLE report_file_detection(job,detected);
            """)
            stamp = "2027-01-02 12:00:00"
            source = [("first", "Complete", 3), ("local", "Complete", None),
                      ("last", "Complete", 1), ("failed", "Failed", 2)]
            for codec, state, position in source:
                con.execute("INSERT INTO jobs VALUES(?,?)", (codec, state))
                media = json.dumps({"streams": [{"kind": "video", "codec": codec}]})
                con.execute("INSERT INTO report_jobs VALUES(?,?,?,?,?)", (codec, stamp, stamp, media, None))
                con.execute("INSERT INTO report_file_detection VALUES(?,?)", (codec, stamp))
                if position is not None:
                    native = {"detectionSourcePosition": position,
                              "originalMetadata": {"Video Codec": codec},
                              "additional": {"MediaFileInfo": {"Video": {"Codec": codec}}}}
                    if state == "Complete":
                        native["processingSourcePosition"] = position
                    con.execute("INSERT INTO native_job_history VALUES(?,?)", (codec, json.dumps(native)))
            since = int(datetime(2027, 1, 2, tzinfo=timezone.utc).timestamp())
            due = since + 86400
            text = report_schedules.stream_report(con, since, due, "codecs", "input")
            self.assertIn("last: 1\nlocal: 1\nfirst: 1\n", text)
            self.assertNotIn("failed", text)
            detected = reporting.detected_file_types(con, since, due)
            self.assertEqual(detected["totalFiles"], 4)
            self.assertEqual([row["codec"] for row in detected["video"]], ["last", "local", "failed", "first"])

    def test_flow_element_report_uses_completed_latest_attempts(self):
        with closing(sqlite3.connect(":memory:")) as con:
            con.executescript("""
                CREATE TABLE jobs(id,status);
                CREATE TABLE report_jobs(job,finished,attempt);
                CREATE TABLE report_elements(job,element,stamp,visits,attempt);
                CREATE TABLE node_results(job,node_name,node_uid,attempt);
                INSERT INTO jobs VALUES(1,'Complete'),(2,'Failed'),(3,'Complete');
                INSERT INTO report_jobs VALUES(1,'1970-01-01 00:00:10',2),
                    (2,'1970-01-01 00:00:09',0),(3,'1970-01-01 00:00:08',1);
                INSERT INTO node_results VALUES
                    (1,'Old visit','Copy',1),(1,'Copy A','Copy',2),(1,'Copy A','Copy',2),
                    (1,'Copy B','Copy',2),(2,'Failed visit','Probe',0);
                INSERT INTO report_elements VALUES
                    (1,'Copy',7,3,2),(3,'Legacy visit',7,2,1),(3,'Previous legacy visit',6,20,0);
            """)
            _, text, _, table = report_schedules.on_demand(con, {
                "report":"flow-element-execution","since":0,"until":10,
            })
            self.assertEqual(table[2],[("Copy A",2),("Legacy visit",2),("Copy B",1)])
            self.assertNotIn("Old visit",text)
            self.assertNotIn("Failed visit",text)

    def test_scheduled_tables_survive_mail_serialization(self):
        from email import policy
        from email.parser import BytesParser
        import os
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        import native_email
        with tempfile.TemporaryDirectory() as folder:
            def db():
                return sqlite3.connect(Path(folder)/"db")
            with closing(db()) as con,con:
                report_schedules.setup(con)
                con.executescript("""
                    CREATE TABLE report_elements(job,element,stamp,visits,attempt);
                    INSERT INTO report_elements VALUES(1,'Read & write',5,3,0),(1,'Read & write',9,2,0);
                    CREATE TABLE node_results(job,node_name,node_uid,attempt);
                    CREATE TABLE jobs(id,name,flow,status);
                    INSERT INTO jobs VALUES(1,'<clip>','Encode','Complete');
                    CREATE TABLE report_jobs(job,agent,finished,input_bytes,output_bytes,attempt);
                    CREATE TABLE job_sources(job,path);
                    CREATE TABLE report_library(job,uid,name);
                    CREATE TABLE native_job_history(job,document);
                    INSERT INTO report_jobs VALUES(1,'West','1970-01-01 00:00:05',10,0,0);
                """)
                for kind in ("flow-element-execution","files"):
                    report_schedules.configure(con,dict(recipient="test@example.invalid",frequency="daily",
                                                        day=1,time="00:00",report_type=kind))
                con.execute("UPDATE report_schedules SET since=0,due=10")
            env={"HELLFILES_SMTP_HOST":"localhost","HELLFILES_SMTP_FROM":"sender@example.invalid","HELLFILES_SMTP_SECURITY":"plain"}
            with (patch.dict(os.environ, env, clear=True),
                  patch.object(native_email, "server_db", None),
                  patch.object(native_email, "ScheduledReportSMTP") as smtp):
                smtp.return_value.send_message.return_value={}
                for encoded in ("<td>Read &amp; write</td><td>5</td>", "<td>&lt;clip&gt;</td>"):
                    self.assertTrue(report_schedules.deliver_one(db,10))
                    message=smtp.return_value.send_message.call_args.args[0]
                    parsed=BytesParser(policy=policy.default).parsebytes(message.as_bytes(policy=policy.SMTP))
                    self.assertIn(encoded,parsed.get_body(("html",)).get_content())
                    self.assertIsNone(parsed.get_body(("plain",)))
