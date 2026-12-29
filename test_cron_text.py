from datetime import datetime, timedelta
import random
import unittest

import cron_text


def runs(text, start, count):
    times, found = cron_text.parse(text), []
    for _ in range(count):
        start = cron_text.following(times, start)
        found.append(start.strftime("%a %d %b %H:%M"))
    return found


class CronTests(unittest.TestCase):
    def test_times(self):
        start = datetime(2026, 12, 29, 5, 31)  # A Tuesday.
        for text, expected in {
            "*/20 * * * *": ["Tue 29 Dec 05:40", "Tue 29 Dec 06:00"],
            "30 3 * * 1-5": ["Wed 30 Dec 03:30", "Thu 31 Dec 03:30", "Fri 01 Jan 03:30", "Mon 04 Jan 03:30"],
            "0 22 * * fri,SUN": ["Fri 01 Jan 22:00", "Sun 03 Jan 22:00"],
            "0 0 * * 7": ["Sun 03 Jan 00:00"],
            "0 0 13 * fri": ["Fri 01 Jan 00:00", "Fri 08 Jan 00:00", "Wed 13 Jan 00:00"],
            "5 4-8/2 1 jan *": ["Fri 01 Jan 04:05", "Fri 01 Jan 06:05", "Fri 01 Jan 08:05", "Sat 01 Jan 04:05"],
            "@monthly": ["Fri 01 Jan 00:00", "Mon 01 Feb 00:00"],
            "0 0 29 2 *": ["Tue 29 Feb 00:00"],
            "31 5 * * *": ["Wed 30 Dec 05:31"],
        }.items():
            with self.subTest(text):
                self.assertEqual(runs(text, start, len(expected)), expected)

    def test_the_next_time_is_the_first_that_fits(self):
        chance = random.Random(4)
        for _ in range(60):
            text = " ".join(chance.choice(options) for options in (("*/7", "5,50", "10-20/3"), ("*", "3", "9-17"), ("*", "1", "10-12"), ("*", "2,3"), ("*", "1-5", "6")))
            times, moment = cron_text.parse(text), datetime(2027, chance.randint(1, 12), chance.randint(1, 28), chance.randint(0, 23), 13)
            expected = cron_text.following(times, moment)
            slow = moment
            for _ in range(5000):
                slow += timedelta(minutes=1)
                if cron_text.fits(times, slow):
                    self.assertEqual(slow, expected, text)
                    break
            else:
                self.assertGreater(expected, slow)

    def test_mistakes(self):
        for text in ("", "* * * *", "60 * * * *", "* 24 * * *", "* * 0 * *", "* * * 13 *", "* * * * 8", "*/0 * * * *", "5-1 * * * *", "a * * * *", "* * * * mo", "1,,2 * * * *", "0 0 30 2 *", None, 5):
            with self.subTest(text), self.assertRaises(ValueError):
                cron_text.check(text)
        self.assertEqual(cron_text.check(" 0  3 * * * "), "0 3 * * *")


if __name__ == "__main__":
    unittest.main()
