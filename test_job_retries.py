"""New attempts after a failure, on a real server and on a polling worker."""
import time
import unittest

import job_retries
import test_rehearsal
from test_rehearsal import step


class RetryTests(test_rehearsal.RehearsalTests):
    """Only borrows the server."""


for name in dir(RetryTests):
    if name.startswith("test_"):
        setattr(RetryTests, name, None)


class ServerTests(RetryTests):
    def setUp(self):
        super().setUp()
        self.needed = self.base / "needed.txt"
        self.db.execute("INSERT INTO system_tasks(name,enabled,trigger,action,schedule) VALUES('T',1,'File process failure','Pause queue','')")
        self.db.commit()

    def failing(self):
        return self.flow(step("file.input", "in", "Done", "pick"), step("file.select", "pick", "Done", "end", file=str(self.needed)), step("flow.complete", "end"))

    def job(self):
        return (self.jobs() or [{"id": "", "status": "", "stage": ""}])[-1]

    def failures(self):
        return self.db.execute("SELECT COUNT(*) FROM task_runs").fetchone()[0]

    def again(self, number):
        """Wait for the hold after a failure, and end it."""
        job = self.wait(lambda: self.job()["status"] == "Queued" and f"attempt {number} of" in self.job()["stage"] and self.job())
        ready = self.db.execute("SELECT ready FROM reprocess_queue WHERE job=?", (job["id"],)).fetchone()[0]
        self.assertEqual((job["result"], self.failures()), ("", 0))
        self.post("/job-action", {"id": job["id"], "action": "unhold"})
        return round((ready - time.time()) / 60)

    def test_waiting_longer_until_no_attempt_is_left(self):
        self.library(self.failing(), retries=2, retry_minutes=7)
        self.original()
        self.assertEqual([self.again(1), self.again(2)], [7, 14])
        self.wait(lambda: self.job()["status"] == "Failed")
        self.assertEqual((self.failures(), len(self.jobs())), (1, 1))
        # Trying by hand starts the count again.
        self.post("/settings", {"paused": False, "runners": 1})
        self.post("/job-action", {"id": self.job()["id"], "action": "retry"})
        self.wait(lambda: "attempt 1 of 2 in 7 minutes" in self.job()["stage"])

    def test_a_later_attempt_can_succeed(self):
        self.library(self.failing(), retries=1)
        self.original()
        self.wait(lambda: "attempt 1 of 1" in self.job()["stage"])
        self.needed.write_text("here")
        self.again(1)
        self.wait(lambda: self.job()["status"] == "Complete")
        self.assertEqual((self.failures(), self.db.execute("SELECT COUNT(*) FROM job_retries").fetchone()[0]), (0, 0))

    def test_a_worker_reports_the_same(self):
        self.work_remotely()
        self.library(self.failing(), retries=1)
        self.original()
        self.wait(lambda: self.jobs())
        self.worker()
        self.again(1)
        self.worker()
        self.wait(lambda: self.job()["status"] == "Failed")
        self.assertEqual(self.failures(), 1)

    def test_a_file_that_has_to_fail_is_not_tried_again(self):
        self.library(self.flow(step("file.input", "in", "Done", "no"), step("flow.fail", "no", reason="Unwanted")), retries=3)
        self.original()
        self.wait(lambda: self.job()["status"] == "Failed")
        self.assertEqual(self.failures(), 1)


class OptionTests(unittest.TestCase):
    def test_options(self):
        self.assertEqual(job_retries.options({}, {}), {"retries": 0, "retry_minutes": 5})
        self.assertEqual(job_retries.options({"retries": 3}, {"retry_minutes": 9}), {"retries": 3, "retry_minutes": 9})
        for wrong in ({"retries": 11}, {"retries": True}, {"retry_minutes": 0}, {"retry_minutes": "5"}):
            with self.assertRaises(ValueError):
                job_retries.options(wrong, {})
        self.assertEqual([job_retries.pause(5, tries) for tries in (0, 1, 2, 9)], [5, 10, 20, 1440])


del RetryTests
if __name__ == "__main__":
    unittest.main()
