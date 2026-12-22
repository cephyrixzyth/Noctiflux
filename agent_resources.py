"""Short-lived resource histories for processing agents."""

import logging
from collections import deque
from contextlib import closing
from math import isfinite
from threading import Lock
from time import monotonic, time



WINDOW_SECONDS = 60
SAMPLE_LIMIT = 50
INTERVAL = 2
METRICS = ("cpuusage", "memoryused", "memorytotal", "storageused", "storagetotal")
POLLING_FIELDS = dict(zip(METRICS, ("c", "u", "m", "v", "s"), strict=True))
_histories = {}
_lock = Lock()


def setup(con):
    con.execute("""CREATE TABLE IF NOT EXISTS agent_resource_settings(
        id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL)""")


def enabled(con):
    row = con.execute("SELECT enabled FROM agent_resource_settings WHERE id=1").fetchone()
    return row is None or bool(row[0])


def save(con, setting):
    if type(setting) is not bool:
        raise ValueError("Choose whether to display agent resource charts")
    if setting != enabled(con):
        con.execute("""INSERT INTO agent_resource_settings VALUES(1,?) ON CONFLICT(id)
                    DO UPDATE SET enabled=excluded.enabled""", (int(setting),))


def normalize(fields):
    if not isinstance(fields, dict):
        return None
    values = {key: fields.get(key) for key in METRICS}
    cpu = values["cpuusage"]
    try:
        valid_cpu = type(cpu) in (float, int) and cpu >= 0 and isfinite(cpu)
    except OverflowError:
        valid_cpu = False
    if not valid_cpu:
        values["cpuusage"] = None
    for used, total in (("memoryused", "memorytotal"), ("storageused", "storagetotal")):
        if not (type(values[used]) is int and type(values[total]) is int
                and 0 <= values[used] <= values[total] < 2**63 and values[total] > 0):
            values[used] = values[total] = None
    return values if any(value is not None for value in values.values()) else None


def polling_sample(fields):
    return {field: fields.get(field, fields.get(alias)) for field, alias in POLLING_FIELDS.items()}


def prune(now):
    for key, series in list(_histories.items()):
        while series and now - series[0][0] >= WINDOW_SECONDS:
            series.popleft()
        if not series:
            del _histories[key]


def record(data, uid, fields):
    if (values := normalize(fields)) is None:
        return
    with _lock:
        now = monotonic()
        prune(now)
        history = _histories.setdefault((data, uid), deque(maxlen=SAMPLE_LIMIT))
        history.append((now, dict(values, at=time())))


def clear(data):
    with _lock:
        for key in [key for key in _histories if key[0] == data]:
            del _histories[key]


def snapshot(data, identities):
    with _lock:
        prune(monotonic())
        return {uid: [sample for _, sample in _histories.get((data, uid), ())] for uid in identities}


def local_samples(db, data, uid, stop):
    from resource_sampler import Sampler

    sampler = Sampler(data)
    while not stop.is_set():
        try:
            if reading := sampler.sample():
                with closing(db()) as con:
                    if enabled(con):
                        record(data, uid, reading)
        except Exception:
            logging.getLogger(__name__).exception("Could not record local resource use")
        stop.wait(INTERVAL)
