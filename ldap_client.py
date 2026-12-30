"""The small part of LDAP that signing in needs: STARTTLS, a bind with a password, and searches (RFC 4511 and 4515)."""
import re
import socket
import ssl
import time

import outbound_guard

HERE, BELOW = 0, 2  # Only the place itself, or everything below it as well.
SUCCESS, SIZE_LIMIT, NO_SUCH_OBJECT = 0, 4, 32
WRONG_NAME_OR_PASSWORD = {19, 32, 34, 48, 49, 53}
RESULTS = {1: "operations error", 2: "protocol error", 3: "time limit exceeded", 4: "size limit exceeded", 7: "this kind of sign-in is not supported", 8: "stronger sign-in required",
           10: "ask another server", 11: "administrative limit exceeded", 13: "encryption required", 16: "no such attribute", 18: "inappropriate matching", 32: "no such place", 34: "invalid name",
           48: "this kind of sign-in is not allowed", 49: "invalid name or password", 50: "not enough rights", 51: "busy", 52: "unavailable", 53: "unwilling to perform", 80: "other error"}
SEQUENCE, SET, INTEGER, TEXT, BOOLEAN, ENUMERATED = 0x30, 0x31, 0x02, 0x04, 0x01, 0x0A
BIND, BIND_ANSWER, UNBIND, SEARCH, ENTRY, DONE, EXTENDED, EXTENDED_ANSWER = 0x60, 0x61, 0x42, 0x63, 0x64, 0x65, 0x77, 0x78
STARTTLS = b"1.3.6.1.4.1.1466.20037"
LARGEST = 32 * 1024**2


class Refused(ValueError):
    """The directory answered with an error."""

    def __init__(self, code):
        super().__init__(RESULTS.get(code, f"error {code}"))
        self.code = code


def pack(tag, *parts):
    body = b"".join(parts)
    size = len(body)
    if size < 128:
        return bytes((tag, size)) + body
    length = size.to_bytes((size.bit_length() + 7) // 8, "big")
    return bytes((tag, 128 | len(length))) + length + body


def number(value, tag=INTEGER):
    return pack(tag, value.to_bytes(value.bit_length() // 8 + 1, "big", signed=True))


def unpack(data, place=0):
    """Tag, content and the place after one value."""
    try:
        tag, size = data[place], data[place + 1]
        place += 2
        if size & 128:
            count = size & 127
            if not 0 < count < 5 or place + count > len(data):
                raise ValueError
            size, place = int.from_bytes(data[place:place + count], "big"), place + count
        if place + size > len(data):
            raise ValueError
    except (IndexError, ValueError):
        raise ConnectionError("The answer is not LDAP") from None
    return tag, data[place:place + size], place + size


def values(data):
    place, found = 0, []
    while place < len(data):
        tag, content, place = unpack(data, place)
        found.append((tag, content))
    return found


def escape(text):
    """A text that stands for itself inside a filter."""
    return re.sub(r"[\\*()\0]", lambda match: f"\\{ord(match[0]):02x}", text)


def plain(text):
    if re.search(r"\\(?![0-9A-Fa-f]{2})", text):
        raise ValueError("The filter holds a \\ without two digits after it")
    return re.sub(rb"\\([0-9A-Fa-f]{2})", lambda match: bytes((int(match[1], 16),)), text.encode())


def compile_filter(text):
    """A filter such as (&(uid=anna)(!(cn=a*b))) in the form that is sent."""
    def item(place, depth):
        if depth > 50 or text[place:place + 1] != "(":
            raise ValueError("The filter is not complete")
        place += 1
        sign = text[place:place + 1]
        if sign and sign in "&|!":
            place, inner = place + 1, []
            while text[place:place + 1] == "(":
                part, place = item(place, depth + 1)
                inner.append(part)
            if text[place:place + 1] != ")" or not inner or sign == "!" and len(inner) != 1:
                raise ValueError("The filter is not complete")
            return pack({"&": 0xA0, "|": 0xA1, "!": 0xA2}[sign], *inner), place + 1
        end = text.find(")", place)
        match = re.fullmatch(r"([^=<>~:()]*)(:dn)?(?::([^=:()]+))?(:=|=|>=|<=|~=)([^()]*)", text[place:end], re.S) if end >= 0 else None
        if not match or match[4] != ":=" and (match[2] or match[3] or not match[1]) or match[4] == ":=" and not (match[1] or match[3]):
            raise ValueError("The filter is not complete")
        name, own, rule, sign, value = match.groups()
        name = name.strip()
        if sign == ":=":
            parts = [pack(0x81, rule.encode())] if rule else []
            parts += [pack(0x82, name.encode())] if name else []
            return pack(0xA9, *parts, pack(0x83, plain(value)), *([pack(0x84, b"\xff")] if own else [])), end + 1
        if sign == "=" and value == "*":
            return pack(0x87, name.encode()), end + 1
        if sign == "=" and "*" in value:
            first, *middle, last = value.split("*")
            pieces = [pack(0x80, plain(first))] if first else []
            pieces += [pack(0x81, plain(piece)) for piece in middle if piece]
            pieces += [pack(0x82, plain(last))] if last else []
            if not pieces:
                raise ValueError("The filter is not complete")
            return pack(0xA4, pack(TEXT, name.encode()), pack(SEQUENCE, *pieces)), end + 1
        return pack({"=": 0xA3, ">=": 0xA5, "<=": 0xA6, "~=": 0xA8}[sign], pack(TEXT, name.encode()), pack(TEXT, plain(value))), end + 1

    text = text.strip()
    result, end = item(0, 0)
    if end != len(text):
        raise ValueError("The filter is not complete")
    return result


class Connection:
    """One connection to a directory. Every request has `timeout` seconds."""

    def __init__(self, host, port, *, encrypted=False, starttls=False, certificate="", timeout=10):
        self.timeout, self.message = timeout, 0
        self.socket = outbound_guard.dial((host, port), timeout)
        try:
            if encrypted or starttls:
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                if certificate:
                    context.load_verify_locations(cadata=certificate + "\n")
                else:
                    context.load_default_certs()
                if not encrypted:
                    self.start_tls()
                self.socket = context.wrap_socket(self.socket, server_hostname=host)
        except BaseException:
            self.socket.close()
            raise

    def send(self, *request):
        self.message += 1
        self.deadline = time.monotonic() + self.timeout
        self.socket.settimeout(self.timeout)
        self.socket.sendall(pack(SEQUENCE, number(self.message), *request))

    def take(self, count):
        data = bytearray()
        while len(data) < count:
            left = self.deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("The directory took too long")
            self.socket.settimeout(left)
            part = self.socket.recv(min(count - len(data), 65536))
            if not part:
                raise ConnectionError("The directory closed the connection")
            data += part
        return bytes(data)

    def receive(self):
        """Tag and content of the next answer to the last request."""
        while True:
            head = self.take(2)
            if head[1] & 128:
                if not 0 < head[1] & 127 < 5:
                    raise ConnectionError("The answer is not LDAP")
                length = self.take(head[1] & 127)
                size = int.from_bytes(length, "big")
            else:
                size = head[1]
            if head[0] != SEQUENCE or size > LARGEST:
                raise ConnectionError("The answer is not LDAP")
            parts = values(self.take(size))
            if len(parts) < 2 or parts[0][0] != INTEGER:
                raise ConnectionError("The answer is not LDAP")
            answered = int.from_bytes(parts[0][1], "big")
            if answered == self.message:
                return parts[1]
            if answered == 0:  # The directory says that it hangs up.
                raise ConnectionError("The directory closed the connection")

    @staticmethod
    def code(content):
        parts = values(content)
        if not parts or parts[0][0] != ENUMERATED:
            raise ConnectionError("The answer is not LDAP")
        return int.from_bytes(parts[0][1], "big")

    def start_tls(self):
        self.send(pack(EXTENDED, pack(0x80, STARTTLS)))
        tag, content = self.receive()
        if tag != EXTENDED_ANSWER or self.code(content):
            raise ConnectionError("it does not offer STARTTLS")

    def bind(self, name, password):
        """Whether the directory accepts this name and password. Without a name it is asked for access for everybody."""
        self.send(pack(BIND, number(3), pack(TEXT, name.encode()), pack(0x80, password.encode())))
        tag, content = self.receive()
        if tag != BIND_ANSWER:
            raise ConnectionError("The answer is not LDAP")
        code = self.code(content)
        if code and code not in WRONG_NAME_OR_PASSWORD:
            raise Refused(code)
        return not code

    def search(self, base, text, attributes=(), scope=BELOW, most=0):
        """Entries as (name, {attribute in lower case: [bytes]}). A place that does not exist has none."""
        self.send(pack(SEARCH, pack(TEXT, base.encode()), number(scope, ENUMERATED), number(0, ENUMERATED), number(most), number(self.timeout), pack(BOOLEAN, b"\0"), compile_filter(text),
                       pack(SEQUENCE, *(pack(TEXT, name.encode()) for name in attributes or ("1.1",)))))
        found = []
        while True:
            tag, content = self.receive()
            if tag == ENTRY:
                (_, name), (_, held) = values(content)[:2]
                entry = {}
                for _, attribute in values(held):
                    (_, key), (_, inner) = values(attribute)[:2]
                    entry[key.decode(errors="replace").lower()] = [value for _, value in values(inner)]
                found.append((name.decode(errors="replace"), entry))
            elif tag == DONE:
                code = self.code(content)
                if code not in (SUCCESS, SIZE_LIMIT, NO_SUCH_OBJECT):
                    raise Refused(code)
                return found

    def close(self):
        try:
            self.send(pack(UNBIND))
            self.socket.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.socket.close()
