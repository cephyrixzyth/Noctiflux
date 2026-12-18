"""Rolling server and processing-node logs for the console."""

from collections import deque
from contextlib import contextmanager, nullcontext, suppress
from datetime import date, datetime, timezone
import hashlib
import json
import logging
import os
import re
import stat


FOLDER = "service-logs"
LEVELS = {name: getattr(logging, name) for name in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")}
DEFAULT = {"level": "INFO", "retentionDays": 2, "jobRetentionDays": 90, "logEveryRequest": False,
           "verboseLibraries": False, "logQueueMessages": False}
LOG_FILE = re.compile(r"(?P<source>server|node-[a-f0-9]{16})-(?P<day>[0-9]{4}-[0-9]{2}-[0-9]{2})-(?P<part>[0-9]{6})\.jsonl\Z")
AGENT_LEVEL = re.compile(r"\[(DBUG|DEBUG|INFO|INFORMATION|WARN|WARNING|ERRR|ERROR|FATAL|CRITICAL)\]", re.IGNORECASE)
ALIASES = {"DBUG": "DEBUG", "INFORMATION": "INFO", "WARN": "WARNING", "ERRR": "ERROR", "FATAL": "CRITICAL"}
MAX_BYTES = 2 * 1024 * 1024
MAX_VIEW = 2000
MAX_DAYS = 2_147_483_647
active = None


def setup(con):
    con.execute("CREATE TABLE IF NOT EXISTS service_log_settings(id INTEGER PRIMARY KEY CHECK(id=1), document TEXT NOT NULL)")


def settings(con):
    row = con.execute("SELECT document FROM service_log_settings WHERE id=1").fetchone()
    return {**DEFAULT, **(json.loads(row[0]) if row else {})}


def save(con, values):
    if "jobRetentionDays" not in values:
        values = {**values, "jobRetentionDays": settings(con)["jobRetentionDays"]}
    if set(values) != DEFAULT.keys() or values["level"] not in LEVELS:
        raise ValueError("Choose a log level and supply the logging settings")
    days = (values["retentionDays"], values["jobRetentionDays"])
    if any(type(value) is not int or not 0 <= value <= MAX_DAYS for value in days):
        raise ValueError("Choose a nonnegative number of days of log retention")
    if any(type(values[key]) is not bool for key in ("logEveryRequest", "verboseLibraries", "logQueueMessages")):
        raise ValueError("Choose true or false for each logging switch")
    con.execute("INSERT INTO service_log_settings VALUES(1,?) ON CONFLICT(id) DO UPDATE SET document=excluded.document",
                (json.dumps(values),))
    return values


def enabled(option):
    return active is not None and active.configuration[option]


def now():
    return datetime.now(timezone.utc)


class Store(logging.Handler):
    def __init__(self, data, configuration=None):
        super().__init__()
        self.folder = data / FOLDER
        self.configuration = dict(DEFAULT if configuration is None else configuration)
        self.slots = {}
        self.retention_checked = None

    def configure(self, values):
        with self.lock:
            self.configuration = dict(values)
            self.retention_checked = None
            self.prune(now().date())

    def hold_folder(self):
        if os.name == "nt":
            from windows_files import hold_directory

            return hold_directory(self.folder)
        return nullcontext()

    def prune(self, today):
        if today == self.retention_checked or not self.configuration["retentionDays"]:
            return
        cutoff = date.fromordinal(max(1, today.toordinal() - self.configuration["retentionDays"] + 1)).isoformat()
        if self.folder.is_dir() and not self.folder.is_symlink():
            with self.hold_folder():
                for path in self.folder.iterdir():
                    match = LOG_FILE.fullmatch(path.name)
                    if match and match["day"] < cutoff and path.is_file() and not path.is_symlink():
                        with suppress(FileNotFoundError):
                            path.unlink()
        self.slots = {key: part for key, part in self.slots.items() if key[1] >= cutoff}
        self.retention_checked = today

    def emit(self, record):
        minimum = LEVELS[self.configuration["level"]]
        if record.levelno < minimum:
            return
        source = getattr(record, "service_source", None)
        timestamp = now()
        try:
            message = self.format(record)[:8192]
            self.append(timestamp, source, record.levelname, record.name, message)
        except OSError:
            self.handleError(record)

    def append(self, timestamp, node, level, logger, message):
        if node:
            node = node.encode(errors="replace").decode()
        message = message.encode(errors="replace").decode()
        source = "node-" + hashlib.sha256(node.encode()).hexdigest()[:16] if node else "server"
        day = timestamp.date().isoformat()
        row = dict(time=timestamp.isoformat(), source=node or "Server", level=level, logger=logger, message=message)
        encoded = (json.dumps(row, ensure_ascii=True, separators=(",", ":")) + "\n").encode()
        with self.lock:
            self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            if self.folder.is_symlink():
                raise OSError("The service log directory must be local")
            self.prune(timestamp.date())
            key = source, day
            prefix = f"{source}-{day}"
            if key not in self.slots:
                parts = (int(match["part"]) for path in self.folder.glob(prefix + "-*.jsonl")
                         if (match := LOG_FILE.fullmatch(path.name)))
                self.slots[key] = max(parts, default=0)
            part = self.slots[key]
            path = self.folder / f"{prefix}-{part:06d}.jsonl"
            if path.exists() and path.lstat().st_size + len(encoded) > MAX_BYTES:
                part += 1
                self.slots[key] = part
                path = self.folder / f"{prefix}-{part:06d}.jsonl"
            if os.name == "nt":
                from windows_files import open_regular

                with self.hold_folder():
                    fd = open_regular(path, append=True)
            else:
                fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            with os.fdopen(fd, "ab") as output:
                if not stat.S_ISREG(os.fstat(output.fileno()).st_mode):
                    raise OSError("Invalid service log file")
                output.write(encoded)

    @contextmanager
    def entries(self, key):
        if not LOG_FILE.fullmatch(key):
            raise FileNotFoundError
        if os.name == "nt":
            from windows_files import open_regular

            with self.hold_folder():
                fd = open_regular(self.folder / key)
        else:
            folder = os.open(self.folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                fd = os.open(key, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
            finally:
                os.close(folder)
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise FileNotFoundError
            yield self.read(handle, info.st_size), info

    @staticmethod
    def read(handle, size):
        # Take a byte snapshot so a view or download has a fixed end during appends.
        while size > 0:
            line = handle.readline(min(size, 65536))
            if not line:
                break
            size -= len(line)
            try:
                row = json.loads(line)
                if all(isinstance(row[key], str) for key in ("time", "source", "level", "logger", "message")):
                    yield row
            except (UnicodeError, ValueError, TypeError, KeyError):
                continue

    def catalog(self):
        if not self.folder.is_dir() or self.folder.is_symlink():
            return []
        files = []
        for path in self.folder.iterdir():
            match = LOG_FILE.fullmatch(path.name)
            if match is None or not path.is_file() or path.is_symlink():
                continue
            with suppress(OSError):
                with self.entries(path.name) as (rows, info):
                    row = next(rows, None)
                    if row:
                        files.append(dict(id=path.name, source=row["source"], day=match["day"],
                                          bytes=info.st_size, modified=info.st_mtime))
        return sorted(files, key=lambda item: (item["modified"], item["id"]), reverse=True)

    def search(self, key, query):
        level, text, higher = (query.get(name, [default])[0] for name, default in
                               (("level", ""), ("q", ""), ("higher", "1")))
        if (level and level not in LEVELS) or len(text) > 512 or higher not in ("0", "1"):
            raise ValueError("Invalid log filter")
        text = text.casefold()
        with self.entries(key) as (rows, _):
            matches = deque(maxlen=MAX_VIEW)
            count = 0
            for row in rows:
                if level and row["level"] != level and (
                        higher == "0" or LEVELS.get(row["level"], 0) < LEVELS[level]):
                    continue
                if text and text not in formatted(row).casefold():
                    continue
                matches.append(row)
                count += 1
        return dict(entries=list(matches), matches=count)


def formatted(row):
    return f'{row["time"]} [{row["level"]}] {row["logger"]}: {row["message"]}'


def start(data, configuration):
    global active
    active = Store(data)
    active.configure(configuration)
    root = logging.getLogger()
    if not root.handlers:
        stderr = logging.StreamHandler()
        stderr.setLevel(logging.WARNING)
        root.addHandler(stderr)
    root.addHandler(active)
    root.setLevel(logging.DEBUG)
    return active


def for_data(data):
    return active if active is not None and active.folder == data / FOLDER else Store(data)


def external(node, message):
    match = AGENT_LEVEL.search(message)
    level = match[1].upper() if match else "INFO"
    log = logging.getLogger("processing-node")
    log.log(LEVELS[ALIASES.get(level, level)], "%s", message, extra={"service_source": node})
