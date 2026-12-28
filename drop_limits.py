"""How many files one address may send to the portal without an account.

NOCTIFLUX_DROP_HOURLY_LIMIT  submissions per address in any hour, 100 unless set; 0 removes the limit
"""
from collections import deque
import ipaddress
import math
import os
import threading
import time

import desk_gate

DEFAULT = 100
WINDOW = 3600
TRACKED = 20_000


def read(text):
    if not text:
        return DEFAULT
    if not text.isascii() or not text.isdecimal() or len(text) > 9:
        raise ValueError("NOCTIFLUX_DROP_HOURLY_LIMIT needs a whole number of submissions, or 0 for no limit")
    return int(text)


HOURLY = read(os.environ.get("NOCTIFLUX_DROP_HOURLY_LIMIT"))


def household(address):
    """One visitor usually holds a whole IPv6 /64, so that counts as one address."""
    parsed = desk_gate.plain_address(address)
    if parsed is None or parsed.version == 4:
        return str(parsed or address)
    return str(ipaddress.ip_network((int(parsed), 64), strict=False))


class Visitors:
    """Counts kept in memory, so a restart clears them."""

    def __init__(self, limit=None):
        self.limit = HOURLY if limit is None else limit
        self._seen = {}
        self._lock = threading.Lock()

    def admit(self, address):
        """Count one submission. Returns 0, or the seconds to wait when the address has used its share."""
        if not self.limit:
            return 0
        key, now = household(address), time.monotonic()
        with self._lock:
            times = self._seen.pop(key, None) or deque()
            while times and times[0] <= now - WINDOW:
                times.popleft()
            wait = math.ceil(times[0] + WINDOW - now) if len(times) >= self.limit else 0
            if not wait:
                times.append(now)
            # The most recent visitors stay at the end, so the first ones are the oldest.
            self._seen[key] = times
            while len(self._seen) > TRACKED:
                del self._seen[next(iter(self._seen))]
            return wait
