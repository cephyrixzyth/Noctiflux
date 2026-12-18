"""Track signed SQLite cache membership, enumeration order and runtime ranks."""

from bisect import bisect_left
from contextlib import closing, contextmanager
import json
import logging
from math import isqrt
import os
import sqlite3
from struct import unpack
from threading import Lock, Thread
from time import sleep
from uuid import UUID


TABLE = "signed_search_cache_changes"
RANK_TABLE = "signed_queue_cache_ranks"
TRIGGERS = (
    ("search_cache_add_job", "INSERT ON jobs",
     "SELECT NEW.id,1 WHERE NOT EXISTS (SELECT 1 FROM replaced_library_jobs WHERE job=NEW.id)"),
    ("search_cache_remove_job", "DELETE ON jobs", "VALUES(OLD.id,0)"),
    ("search_cache_hide_job", "INSERT ON replaced_library_jobs", "VALUES(NEW.job,0)"),
    ("search_cache_show_job", "DELETE ON replaced_library_jobs",
     "SELECT OLD.job,1 WHERE EXISTS (SELECT 1 FROM jobs WHERE id=OLD.job)"),
)
RANK_TRIGGERS = {
    "signed_queue_rank_claim": f"""AFTER UPDATE OF status ON jobs
       WHEN OLD.status='Queued' AND NEW.status='Running'
       BEGIN
           UPDATE job_controls SET processing_order=projection.rank
           FROM {RANK_TABLE} AS projection
           WHERE job_controls.job=NEW.id AND projection.job=NEW.id
             AND job_controls.processing_order=projection.saved;
           DELETE FROM {RANK_TABLE} WHERE job=NEW.id;
       END""",
    "signed_queue_rank_remove": f"""AFTER DELETE ON jobs
       BEGIN DELETE FROM {RANK_TABLE} WHERE job=OLD.id; END""",
    "signed_queue_rank_hide": f"""AFTER INSERT ON replaced_library_jobs
       BEGIN DELETE FROM {RANK_TABLE} WHERE job=NEW.job; END""",
    "signed_queue_rank_requeue": f"""AFTER UPDATE OF status ON jobs
       WHEN OLD.status<>'Queued' AND NEW.status='Queued'
       BEGIN DELETE FROM {RANK_TABLE} WHERE job=NEW.id; END""",
}
LOCAL_SCHEMA = {TABLE, RANK_TABLE, *RANK_TRIGGERS, *(name for name, _, _ in TRIGGERS)}
PRIMES = (
    3, 7, 11, 17, 23, 29, 37, 47, 59, 71, 89, 107, 131, 163, 197, 239, 293, 353, 431, 521, 631, 761, 919,
    1103, 1327, 1597, 1931, 2333, 2801, 3371, 4049, 4861, 5839, 7013, 8419, 10103, 12143, 14591,
    17519, 21023, 25229, 30293, 36353, 43627, 52361, 62851, 75431, 90523, 108631, 130363, 156437,
    187751, 225307, 270371, 324449, 389357, 467237, 560689, 672827, 807403, 968897, 1162687, 1395263,
    1674319, 2009191, 2411033, 2893249, 3471899, 4166287, 4999559, 5999471, 7199369,
)


def capacity_at_least(minimum):
    index = bisect_left(PRIMES, minimum)
    if index < len(PRIMES):
        return PRIMES[index]
    candidate = minimum | 1
    while (candidate - 1) % 101 == 0 or any(candidate % divisor == 0
                                             for divisor in range(3, isqrt(candidate) + 1, 2)):
        candidate += 2
    return candidate


def _processor_count():
    process_count = getattr(os, "process_cpu_count", None)
    if process_count is not None:
        return process_count() or 1
    try:
        return len(os.sched_getaffinity(0)) or 1
    except (AttributeError, OSError):
        return os.cpu_count() or 1


class GuidOrder:
    """Track GUID bucket order, including the order changes caused by growth."""

    def __init__(self, processor_count):
        self.capacity = capacity_at_least(max(31, processor_count))
        self.locks = [0] * processor_count
        self.budget = self.capacity // len(self.locks)
        self.entries = {}
        self.buckets = {}
        self.ranks = None

    def _place(self, job, hash_code):
        bucket = hash_code % self.capacity
        self.buckets.setdefault(bucket, []).append(job)
        lock = bucket % len(self.locks)
        self.locks[lock] += 1
        return self.locks[lock]

    def _ordered(self):
        for bucket in sorted(self.buckets):
            yield from reversed(self.buckets[bucket])

    def add(self, job):
        if job in self.entries:
            return
        try:
            a, b, c, d = unpack("<4I", UUID(job).bytes_le)
        except ValueError:
            return
        hash_code = self.entries[job] = a ^ b ^ c ^ d
        self.ranks = None
        if self._place(job, hash_code) <= self.budget:
            return
        if len(self.entries) < self.capacity // 4:
            self.budget *= 2
            return
        old_order = list(self._ordered())
        self.capacity = capacity_at_least(self.capacity * 2)
        lock_count = len(self.locks)
        self.locks = [0] * (lock_count * 2 if lock_count < 1024 else lock_count)
        self.budget = max(1, self.capacity // len(self.locks))
        self.buckets.clear()
        for key in old_order:
            self._place(key, self.entries[key])

    def remove(self, job):
        hash_code = self.entries.pop(job, None)
        if hash_code is None:
            return
        bucket = hash_code % self.capacity
        chain = self.buckets[bucket]
        chain.remove(job)
        if not chain:
            del self.buckets[bucket]
        self.locks[bucket % len(self.locks)] -= 1
        self.ranks = None

    def rank(self, job):
        if self.ranks is None:
            self.ranks = {key: index for index, key in enumerate(self._ordered())}
        return self.ranks.get(job, len(self.ranks))


class SQLiteOrder:
    """Keep committed membership and signed query order on the same snapshot."""

    def __init__(self, con):
        self.lock = Lock()
        self.order = GuidOrder(_processor_count())
        self.applied = 0
        con.execute(f"""CREATE TABLE IF NOT EXISTS {TABLE}(
            seq INTEGER PRIMARY KEY, job TEXT NOT NULL, added INTEGER NOT NULL)""")
        con.execute(f"DELETE FROM {TABLE}")
        con.execute(f"""CREATE TABLE IF NOT EXISTS {RANK_TABLE}(
            job TEXT PRIMARY KEY, saved INTEGER NOT NULL, rank INTEGER NOT NULL)""")
        con.execute(f"DELETE FROM {RANK_TABLE}")
        for name, trigger in RANK_TRIGGERS.items():
            con.execute(f"CREATE TRIGGER IF NOT EXISTS {name} {trigger}")
        for name, event, change in TRIGGERS:
            con.execute(f"""CREATE TRIGGER IF NOT EXISTS {name} AFTER {event}
                            BEGIN INSERT INTO {TABLE}(job,added) {change}; END""")
        for job, in con.execute("""SELECT j.id FROM jobs j WHERE NOT EXISTS (
                                    SELECT 1 FROM replaced_library_jobs r WHERE r.job=j.id) ORDER BY j.rowid"""):
            self.order.add(job)
        # SQLite loads saved creation times at whole-second precision.
        self.loaded_list_files = set(self.order.entries)

    def refresh(self, con):
        for seq, job, change in con.execute(f"SELECT seq,job,added FROM {TABLE} WHERE seq>? ORDER BY seq",
                                           (self.applied,)):
            if change:
                self.order.add(job)
            else:
                self.order.remove(job)
                self.loaded_list_files.discard(job)
            self.applied = seq

    def queue_ranks(self, con, rows, *, list_view=False):
        if not rows:
            return []
        keys = [row["id"] for row in rows if not list_view or row["id"] not in self.loaded_list_files]
        projections = {(key, saved): rank for key, saved, rank in con.execute(
            f"SELECT job,saved,rank FROM {RANK_TABLE} WHERE job IN (SELECT value FROM json_each(?))",
            (json.dumps(keys),),
        )} if keys else {}
        return [projections.get((row["id"], row["signed_file_order"]), row["signed_file_order"]) for row in rows]

    def promote_ranks(self, con, before, ranked, requested):
        # Admitted files share the saved-order cache's current rank. Files
        # loaded at startup start with independent scheduler ranks.
        previous = dict(zip(before, self.queue_ranks(con, list(before.values())), strict=True))
        request_order = {}
        for rank, key in enumerate(requested, 1):
            request_order.setdefault(key, rank)
        shift = len(requested) + 1
        changed = []
        for saved, key in enumerate(ranked, 1):
            row = before.get(key)
            if row is None:
                continue
            live = previous[key] if key in self.loaded_list_files else saved
            if row["status"] == 0:
                if key in request_order:
                    live = request_order[key]
                elif live > 0:
                    live += shift
            if live != saved:
                changed.append((key, saved, live))
        con.execute(f"DELETE FROM {RANK_TABLE} WHERE job IN (SELECT value FROM json_each(?))", (json.dumps(ranked),))
        con.executemany(f"INSERT INTO {RANK_TABLE}(job,saved,rank) VALUES(?,?,?)", changed)

    @contextmanager
    def snapshot(self, con):
        with self.lock, con:
            con.execute("BEGIN")
            self.refresh(con)
            con.create_function("signed_search_rank", 1, self.order.rank)
            con.create_function("signed_loaded_list_file", 1, self.loaded_list_files.__contains__)
            try:
                yield
            finally:
                con.create_function("signed_search_rank", 1, None)
                con.create_function("signed_loaded_list_file", 1, None)

    def start_retention(self, database):
        def run():
            retained = 0
            while True:
                sleep(30)
                try:
                    with closing(database()) as con:
                        with self.lock:
                            self.refresh(con)
                            newest = self.applied
                        if newest != retained:
                            with con:
                                # Retain the newest sequence so subsequent rowids keep increasing.
                                con.execute(f"DELETE FROM {TABLE} WHERE seq<?", (newest,))
                            retained = newest
                except sqlite3.Error:
                    logging.getLogger(__name__).exception("Could not trim the signed Search cache changes")

        Thread(target=run, name="signed-search-order", daemon=True).start()
