import sqlite3
import unittest
from types import SimpleNamespace

import agents
from native_collation import _invariant_collator
import queue_controls as q
import reporting


class QueueTests(unittest.TestCase):
    def test_cancel_local_remote_and_retry(self):
        con=sqlite3.connect(":memory:")
        self.addCleanup(con.close)
        con.executescript("CREATE TABLE jobs(id,status,stage,result);CREATE TABLE leases(job,token);"
                          "INSERT INTO jobs VALUES('local','Running','',''),('remote','Running','',''),"
                          "('function','Running','','');"
                          "INSERT INTO leases VALUES('remote','worker'),('function','script-worker');")
        q.setup(con)
        q.apply(con,'local','cancel')
        self.assertTrue(q.stopped(con,'local'))
        self.assertEqual(con.execute("SELECT status FROM jobs WHERE id='local'").fetchone()[0],'Stopping')
        q.apply(con,'remote','cancel')
        self.assertEqual(con.execute("SELECT job FROM leases").fetchall(), [("function",)])
        reporting.begin_step("function","script-worker","part","Function")
        self.addCleanup(reporting.clear_step,"function")
        self.addCleanup(reporting.finish_script_abort,"script-worker")
        self.assertTrue(reporting.mark_remote_function("function","script-worker","part",True))
        self.assertTrue(q.apply(con,"function","cancel"))
        self.assertFalse(con.execute("SELECT * FROM leases").fetchall())
        self.assertEqual(con.execute("SELECT status FROM jobs WHERE id='function'").fetchone()[0],"Stopping")
        self.assertEqual(reporting.script_abort("script-worker").part,"part")
        q.apply(con,'remote','retry')
        q.apply(con,'remote','priority',100)
        q.apply(con,'remote','force')
        self.assertEqual(con.execute("SELECT priority,forced,stop FROM job_controls WHERE job='remote'").fetchone(),(100,1,0))

    def test_agent_alphabetical_order_uses_watched_path_and_manual_upload_name(self):
        candidates = [
            SimpleNamespace(source_path="/fixture/subdir-z/a.txt", name="a.txt", relative="subdir-z/a.txt", display_name="first", queue_age=0),
            SimpleNamespace(source_path="/fixture/subdir-a/z.txt", name="z.txt", relative="subdir-a/z.txt", display_name="last", queue_age=1),
        ]
        def rank(candidate):
            return agents.candidate_rank(candidate, lambda: 0, 6, 0)

        self.assertEqual(sorted(candidates, key=rank), list(reversed(candidates)))
        manual = [SimpleNamespace(source_path=None, name=name, display_name=display, queue_age=i)
                  for i, (name, display) in enumerate((("z.txt", "alpha"), ("a.txt", "zeta")))]
        self.assertEqual([entry.name for entry in sorted(manual, key=rank)], ["a.txt", "z.txt"])
        if _invariant_collator() is not None:
            for candidate, name in zip(candidates, ("beta.txt", "Äther.txt"), strict=True):
                candidate.source_path = "/fixture/" + name
            self.assertEqual(sorted(candidates, key=rank), list(reversed(candidates)))

    def test_agent_size_order_breaks_ties_by_queue_priority_then_age(self):
        candidates = [
            SimpleNamespace(name="older-low", size=30, queue_priority=-3, queue_age=1),
            SimpleNamespace(name="older-high", size=30, queue_priority=3, queue_age=2),
            SimpleNamespace(name="later-high", size=30, queue_priority=3, queue_age=3),
            SimpleNamespace(name="smaller", size=10, queue_priority=-3, queue_age=4),
            SimpleNamespace(name="larger", size=60, queue_priority=-3, queue_age=5),
        ]
        tied = ["older-high", "later-high", "older-low"]
        for mode, expected in ((2, ["smaller", *tied, "larger"]), (3, ["larger", *tied, "smaller"])):
            with self.subTest(mode=mode):
                ranked = sorted(candidates, key=lambda item: agents.candidate_rank(item, lambda: item.size, mode, 0))
                self.assertEqual([item.name for item in ranked], expected)
