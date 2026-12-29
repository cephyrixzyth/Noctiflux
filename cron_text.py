"""Times written the way cron does it: minute, hour, day of the month, month, day of the week."""
from datetime import timedelta
import re

MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()
DAYS = "sun mon tue wed thu fri sat".split()
SHORT = {"@hourly": "0 * * * *", "@daily": "0 0 * * *", "@midnight": "0 0 * * *", "@weekly": "0 0 * * 0", "@monthly": "0 0 1 * *",
         "@yearly": "0 0 1 1 *", "@annually": "0 0 1 1 *"}
FIELDS = (("minute", 0, 59, []), ("hour", 0, 23, []), ("day of the month", 1, 31, []), ("month", 1, 12, MONTHS), ("day of the week", 0, 7, DAYS))


def field(text, name, low, high, names):
    def number(value):
        value = value.lower()
        if value in names:
            return names.index(value) + low
        if not re.fullmatch(r"\d{1,2}", value) or not low <= int(value) <= high:
            raise ValueError(f"{value or text} is not a {name} ({low}–{high})")
        return int(value)
    result = set()
    for part in text.split(","):
        span, slash, step = part.partition("/")
        if slash and (not re.fullmatch(r"\d{1,2}", step) or not int(step)):
            raise ValueError(f"{part} needs a number above 0 after the slash")
        if span == "*":
            first, last = low, min(high, 6) if names is DAYS else high
        else:
            first, dash, last = span.partition("-")
            first = number(first)
            last = number(last) if dash else high if slash else first
            if last < first:
                raise ValueError(f"{part} ends before it begins")
        result.update(range(first, last + 1, int(step or 1)))
    return result


def parse(text):
    if not isinstance(text, str):
        raise ValueError("Enter the times as text, such as 30 3 * * 1-5")
    parts = SHORT.get(text.strip().lower(), text).split()
    if len(parts) != 5:
        raise ValueError("Enter five parts: minute, hour, day of the month, month and day of the week, such as 30 3 * * 1-5")
    minutes, hours, days, months, weekdays = (field(part, *about) for part, about in zip(parts, FIELDS))
    # As in cron: when both kinds of day are limited, either one is enough.
    either = not parts[2].startswith("*") and not parts[4].startswith("*")
    return minutes, hours, days, months, {day % 7 for day in weekdays}, either


def day_fits(times, moment):
    _, _, days, months, weekdays, either = times
    if moment.month not in months:
        return False
    in_month, in_week = moment.day in days, (moment.weekday() + 1) % 7 in weekdays
    return in_month or in_week if either else in_month and in_week


def fits(times, moment):
    return moment.minute in times[0] and moment.hour in times[1] and day_fits(times, moment)


def following(times, moment):
    """The next fitting minute on the clock after ``moment``, or None when there is none in the next eight years."""
    moment = moment.replace(second=0, microsecond=0) + timedelta(minutes=1)
    for _ in range(366 * 8):
        if day_fits(times, moment):
            for hour in sorted(times[1]):
                for minute in sorted(times[0]):
                    if (hour, minute) >= (moment.hour, moment.minute):
                        return moment.replace(hour=hour, minute=minute)
        moment = (moment + timedelta(days=1)).replace(hour=0, minute=0)
    return None


def check(text):
    """The text with single spaces, once it is known to happen at all."""
    from datetime import datetime

    if following(parse(text), datetime(2027, 1, 1)) is None:
        raise ValueError("This date never comes")
    return " ".join(text.split())
