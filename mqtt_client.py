"""The small part of MQTT 3.1.1 that Noctiflux needs: publish and subscribe without acknowledgements."""
import select
import ssl
import struct
import time

import outbound_guard

KEEP_ALIVE = 60
LARGEST = 64 * 1024
REFUSALS = {1: "the broker does not support MQTT 3.1.1", 2: "the client name is not accepted", 3: "the broker is not available",
            4: "the user name or password is wrong", 5: "the user name or password is wrong, or the account is not allowed"}


def text(value):
    raw = value.encode()
    return struct.pack("!H", len(raw)) + raw


def packet(kind, body):
    size, length = bytearray(), len(body)
    while True:
        length, digit = divmod(length, 128)
        size.append(digit | (128 if length else 0))
        if not length:
            return bytes([kind]) + bytes(size) + body


class Client:
    """A connection to a broker, which publishes ``will`` (topic, message) when this side disappears."""

    def __init__(self, host, port, name, *, user="", password="", tls=False, will=None, timeout=15):
        self.socket = outbound_guard.dial((host, port), timeout)
        try:
            if tls:
                self.socket = ssl.create_default_context().wrap_socket(self.socket, server_hostname=host)
            flags = 2  # A clean session.
            body = text(name)
            if will:
                flags |= 4 | 32
                body += text(will[0]) + text(will[1])
            if user:
                flags |= 128
                body += text(user)
                if password:
                    flags |= 64
                    body += text(password)
            self.send(0x10, text("MQTT") + bytes([4, flags]) + struct.pack("!H", KEEP_ALIVE) + body)
            kind, answer = self.read()
            if kind >> 4 != 2 or len(answer) != 2:
                raise ValueError("The other side is not an MQTT broker")
            if answer[1]:
                raise ValueError("The broker refused the connection: " + REFUSALS.get(answer[1], f"code {answer[1]}"))
            self.asked = time.monotonic()
        except BaseException:
            self.socket.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *error):
        self.socket.close()

    def send(self, kind, body=b""):
        self.socket.sendall(packet(kind, body))

    def exactly(self, count):
        raw = b""
        while len(raw) < count:
            if not (part := self.socket.recv(count - len(raw))):
                raise ConnectionError("The broker closed the connection")
            raw += part
        return raw

    def read(self):
        kind, length = self.exactly(1)[0], 0
        for place in range(4):
            digit = self.exactly(1)[0]
            length |= (digit & 127) << 7 * place
            if not digit & 128:
                break
        else:
            raise ValueError("The other side is not an MQTT broker")
        if length > LARGEST:
            raise ValueError("The broker sent a message that is too large")
        body = self.exactly(length)
        self.heard = time.monotonic()
        return kind, body

    def publish(self, topic, message, retain=False):
        self.send(0x30 | retain, text(topic) + message.encode())

    def subscribe(self, *topics):
        self.send(0x82, struct.pack("!H", 1) + b"".join(text(topic) + b"\0" for topic in topics))

    def wait(self, seconds):
        """The next message as (topic, message), or None when none came in time."""
        until = time.monotonic() + seconds
        while (left := until - time.monotonic()) > 0:
            now = time.monotonic()
            if now - self.heard > KEEP_ALIVE * 1.5:
                raise ConnectionError("The broker no longer answers")
            if now - self.asked > KEEP_ALIVE / 2:
                self.send(0xC0)
                self.asked = now
            pending = getattr(self.socket, "pending", lambda: 0)()
            if not pending and not select.select([self.socket], [], [], min(left, 5))[0]:
                continue
            kind, body = self.read()
            if kind >> 4 == 9 and 128 in body[2:]:
                raise ValueError("The broker does not allow this account to subscribe")
            if kind >> 4 == 3 and len(body) >= 2:
                size = struct.unpack("!H", body[:2])[0]
                start = 2 + size + (2 if kind & 6 else 0)
                return body[2:2 + size].decode("utf-8", "replace"), body[start:].decode("utf-8", "replace")
        return None

    def leave(self):
        self.send(0xE0)
