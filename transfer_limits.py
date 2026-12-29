"""A common speed limit for everything that this server or worker downloads, and one for what it uploads."""
import os
import threading
import time

import child_process

DOWN, UP = "download", "upload"
MEGABYTE = 1_000_000


def from_environment(name):
    try:
        return max(0.0, float(os.environ.get(f"NOCTIFLUX_{name.upper()}_LIMIT") or 0)) * MEGABYTE
    except ValueError:
        return 0.0


_limits = {name: from_environment(name) for name in (DOWN, UP)}
_free = {DOWN: 0.0, UP: 0.0}  # When the line is free again.
_turn = threading.Lock()


def set_limits(download, upload):
    """Megabytes in a second, 0 for no limit. A limit from the environment stays when it is lower."""
    with _turn:
        for name, chosen in ((DOWN, download), (UP, upload)):
            both = [value for value in (chosen * MEGABYTE, from_environment(name)) if value]
            _limits[name] = min(both, default=0.0)


def limit(name):
    """Bytes in a second for a client that keeps to a limit by itself, 0 for no limit."""
    return _limits[name]


def passed(name, size):
    """Call this after ``size`` bytes. It waits as long as they take at the chosen speed."""
    with _turn:
        limit = _limits[name]
        if not limit:
            return
        now = time.monotonic()
        # Up to a quarter of a second may be made up for, so that small delays elsewhere do not add up.
        _free[name] = max(_free[name], now - .25) + size / limit
        until = _free[name]
    while (left := until - time.monotonic()) > 0:
        child_process.check_cancelled()
        time.sleep(min(left, 1))
