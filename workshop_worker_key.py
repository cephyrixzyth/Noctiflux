"""Browser-managed worker credentials for the standalone Workshop service."""
from pathlib import Path
import os
import re
import stat
from tempfile import NamedTemporaryFile
from threading import Lock
from uuid import uuid4


KEY_FORMAT = re.compile(r"[!-~]{16,512}", re.ASCII)


class WorkerKey:
    def __init__(self, data):
        self.path = Path(data) / "worker-api-key"
        self.guard = Lock()
        self.state = (self.load(), 0)

    @property
    def value(self):
        return self.snapshot()[0]

    def snapshot(self):
        saved, revision = self.state
        return saved or os.environ.get("NOCTIFLUX_COMPUTE_TOKEN", ""), revision

    def load(self):
        try:
            if os.name == "nt":
                from windows_permissions import open_private

                fd = open_private(self.path)
            else:
                fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return ""
        with os.fdopen(fd, "rb") as source:
            mode = os.fstat(source.fileno()).st_mode
            if not stat.S_ISREG(mode) or (os.name != "nt" and mode & 0o077):
                raise ValueError("The Workshop worker key file must be private")
            value = source.read(513).decode("ascii")
        if not KEY_FORMAT.fullmatch(value):
            raise ValueError("The saved Workshop worker key is invalid")
        return value

    def change(self, value):
        if not isinstance(value, str) or not KEY_FORMAT.fullmatch(value):
            raise ValueError("Use 16 to 512 visible ASCII characters for the Workshop worker key")
        with self.guard:
            current, revision = self.snapshot()
            if os.name == "nt":
                self.write_windows(value)
            else:
                self.write_posix(value)
            self.state = (value, revision + int(current != value))

    def write_windows(self, value):
        from windows_files import move_write_through
        from windows_permissions import open_private

        temporary = self.path.parent / (".workshop-worker-key-" + uuid4().hex)
        try:
            with os.fdopen(open_private(temporary, create=True), "wb") as output:
                output.write(value.encode("ascii"))
                output.flush()
                os.fsync(output.fileno())
            move_write_through(temporary, self.path, replace=True)
        finally:
            temporary.unlink(missing_ok=True)

    def write_posix(self, value):
        with NamedTemporaryFile(dir=self.path.parent, prefix=".workshop-worker-key-", delete=False) as output:
            temporary = Path(output.name)
            try:
                output.write(value.encode("ascii"))
                output.flush()
                os.fsync(output.fileno())
                os.replace(temporary, self.path)
            finally:
                temporary.unlink(missing_ok=True)
