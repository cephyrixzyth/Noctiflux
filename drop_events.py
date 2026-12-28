"""Live updates for the open pages of each FileDrop account."""
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
import threading
import time


@dataclass
class Account:
    histories: dict | None = None
    next_poll: float = 0
    lock: threading.Lock = field(default_factory=threading.Lock)


@dataclass
class Connection:
    owner: str
    account: Account
    selection: tuple[int, str] | None = None
    notices: deque = field(default_factory=lambda: deque(maxlen=32))


class Pages:
    def __init__(self):
        self._active = {}
        self._accounts = {}
        self._lock = threading.Lock()

    @contextmanager
    def connect(self, page, owner):
        client = None
        with self._lock:
            previous = self._active.get(page)
            if previous is None or previous.owner == owner:
                account = self._accounts.get(owner)
                if account is None:
                    account = self._accounts[owner] = Account()
                client = self._active[page] = Connection(owner, account)
        try:
            yield client
        finally:
            with self._lock:
                if client is not None and self._active.get(page) is client:
                    del self._active[page]
                    if not any(other.owner == owner for other in self._active.values()):
                        del self._accounts[owner]

    def select(self, page, owner, selection):
        with self._lock:
            client = self._active.get(page)
            if client is None or client.owner != owner:
                return False
            client.selection = selection
            return True

    def notify(self, owner, severity, message):
        packet = frame("custom", f"toast-{severity}: {message}")
        with self._lock:
            for client in self._active.values():
                if client.owner == owner:
                    client.notices.append(packet)

    def connected(self, page, client):
        with self._lock:
            return self._active.get(page) is client

    def drain(self, page, client):
        with self._lock:
            if self._active.get(page) is not client:
                return None
            notices = list(client.notices)
            client.notices.clear()
            return client.selection, notices

    @staticmethod
    def histories(client, read):
        """The account's submissions, read at most once a second for all of its pages."""
        account = client.account
        with account.lock:
            if time.monotonic() >= account.next_poll:
                account.histories = read()
                account.next_poll = time.monotonic() + 1
            return account.histories


def frame(event, value):
    line = str(value).replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    return f"event: {event}\ndata: {line}\n\n".encode()
