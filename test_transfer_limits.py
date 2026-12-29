import io
import threading
import time
import unittest
from unittest.mock import patch

import outbound_guard
import storage_clients
import transfer_limits as limits


class TransferLimitTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(limits.set_limits, 0, 0)

    def timed(self, action):
        started = time.monotonic()
        action()
        return time.monotonic() - started

    def test_two_at_once_share_one_limit_and_the_other_direction_is_free(self):
        limits.set_limits(4, 0)

        def both():
            threads = [threading.Thread(target=lambda: [limits.passed(limits.DOWN, 250_000) for _ in range(8)]) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertAlmostEqual(self.timed(both), .9, delta=.3)
        self.assertLess(self.timed(lambda: limits.passed(limits.UP, 10**9)), .1)
        limits.set_limits(0, 0)
        self.assertLess(self.timed(lambda: limits.passed(limits.DOWN, 10**9)), .1)

    def test_the_lower_of_both_limits_counts(self):
        with patch.dict("os.environ", NOCTIFLUX_DOWNLOAD_LIMIT="3", NOCTIFLUX_UPLOAD_LIMIT="wrong"):
            for chosen, expected in ((0, 3), (2, 2), (9, 3)):
                limits.set_limits(chosen, 5)
                self.assertEqual([limits._limits[name] / limits.MEGABYTE for name in (limits.DOWN, limits.UP)], [expected, 5])

    def test_an_upload_in_blocks_takes_its_time(self):
        limits.set_limits(0, 4)
        content = bytes(3_000_000)
        self.assertAlmostEqual(self.timed(lambda: self.assertEqual(b"".join(storage_clients.blocks(io.BytesIO(content), len(content))), content)), .5, delta=.3)


if __name__ == "__main__":
    unittest.main()
