import subprocess
import sys
import threading
import time
import unittest

import child_process


class ChildProcessTests(unittest.TestCase):
    def test_plain_call_outside_a_job(self):
        result = child_process.run([sys.executable, "-c", "print('ok')"], capture_output=True, text=True)
        self.assertEqual(result.stdout.strip(), "ok")

    def test_output_input_and_check_inside_a_job(self):
        with child_process.watching(lambda: False):
            result = child_process.run([sys.executable, "-c", "import sys;print(sys.stdin.read().upper())"],
                                       input="abc", capture_output=True, text=True, check=True)
            self.assertEqual(result.stdout.strip(), "ABC")
            with self.assertRaises(subprocess.CalledProcessError):
                child_process.run([sys.executable, "-c", "raise SystemExit(3)"], check=True)
            with self.assertRaises(subprocess.TimeoutExpired):
                child_process.run([sys.executable, "-c", "import time;time.sleep(30)"], timeout=0.5)

    def test_cancelling_the_job_stops_the_child(self):
        stop = threading.Event()
        threading.Timer(0.5, stop.set).start()
        started = time.monotonic()
        with child_process.watching(stop.is_set), self.assertRaises(InterruptedError):
            child_process.run([sys.executable, "-c", "import time;time.sleep(30)"])
        self.assertLess(time.monotonic() - started, 5)

    def test_runner_decorator_reads_the_cancelled_argument(self):
        @child_process.watched
        def job(name, cancelled=None):
            return child_process._state.cancelled
        check = lambda: False
        self.assertIs(job("x", cancelled=check), check)
        self.assertIsNone(getattr(child_process._state, "cancelled", None))


if __name__ == "__main__":
    unittest.main()
