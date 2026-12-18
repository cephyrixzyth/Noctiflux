"""Per-run System.IO stream handles for webhook JavaScript."""

import base64
from contextlib import ExitStack, closing
import ctypes
from dataclasses import dataclass
import errno
import io
import os
from pathlib import Path
import stat
import struct
import sys

import library_inputs
import native_files as fs
from webhook_buffer import BinaryStream
from webhook_files import requested_path
from webhook_mutations import check_time, descend, entry, scope


FILE_ACCESS = (os.O_RDONLY, os.O_WRONLY, os.O_RDWR)
FILE_IO_MODE = ("r", "w", "r+")
LIMIT = 1024 * 1024
MAX_OFFSET = 2**53-1
DELETE_ON_CLOSE = 0x04000000
SEQUENTIAL_SCAN = 0x08000000
RANDOM_ACCESS = 0x10000000
ASYNCHRONOUS = 0x40000000
WRITE_THROUGH = 0x80000000
OPTION_MASK = DELETE_ON_CLOSE | SEQUENTIAL_SCAN | RANDOM_ACCESS | ASYNCHRONOUS | WRITE_THROUGH | 0x4000


def integer(payload, key, minimum, maximum):
    value = payload.get(key)
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"Invalid stream {key}")
    return value


def utf16_units(value):
    data = value.encode("utf-16-le")
    return "".join(chr(int.from_bytes(data[i:i+2], "little")) for i in range(0, len(data), 2))


def preallocate(fd, length):
    try:
        if sys.platform == "darwin":
            import fcntl

            # Darwin fstore_t with F_ALLOCATEALL and F_PEOFPOSMODE.
            fcntl.fcntl(fd, 42, struct.pack("@Iiqqq", 4, 3, 0, length, 0))
        elif sys.platform.startswith("linux"):
            fallocate = getattr(ctypes.CDLL(None, use_errno=True), "fallocate", None)
            if fallocate is not None and fallocate(fd, 1, ctypes.c_longlong(0), ctypes.c_longlong(length)):
                error = ctypes.get_errno()
                raise OSError(error, os.strerror(error))
    except OSError as error:
        # Follow the Unix runtime's allocation hint and fail on space/size errors.
        if error.errno in (errno.EFBIG, errno.ENOSPC):
            raise


def encode_utf8(text):
    # Normalize JavaScript surrogate pairs and use U+FFFD for an unpaired surrogate.
    return text.encode("utf-16-le", errors="surrogatepass").decode("utf-16-le", errors="replace").encode("utf-8")


def unlink_owned(parent, name, identity):
    current = entry(parent, name)
    if current is None or fs.identity(current) != identity:
        return
    claimed = fs.fresh()
    try:
        fs.rename_exclusive(parent, name, parent, claimed)
    except FileNotFoundError:
        return
    held = entry(parent, claimed)
    if held is not None and fs.identity(held) == identity:
        os.unlink(claimed, dir_fd=parent)
    elif held is not None:
        try:
            fs.rename_exclusive(parent, claimed, parent, name)
        except OSError as error:
            raise ValueError(f"File changed while closing the stream; retained the entry as {claimed}") from error


def open_posix(root, path, mode, access, share, options, allocation, permissions, deadline):
    import fcntl

    flags = FILE_ACCESS[access-1] | os.O_NOFOLLOW | os.O_NONBLOCK
    if mode in (1, 2, 4, 6):
        flags |= os.O_CREAT
    if mode == 1:
        flags |= os.O_EXCL
    if options & WRITE_THROUGH:
        flags |= os.O_SYNC
    with ExitStack() as stack, ExitStack() as owners:
        parent = descend(stack, root, path.parent)
        check_time(deadline)
        fd = os.open(path.name, flags, 0o666 if permissions is None else permissions, dir_fd=parent)
        owners.callback(os.close, fd)
        details = os.fstat(fd)
        if not stat.S_ISREG(details.st_mode):
            raise ValueError("Expected a regular file")
        if access & 2 and details.st_nlink > 1:
            raise ValueError("Cannot write a shared hard link")
        try:
            fcntl.flock(fd, (fcntl.LOCK_SH if share else fcntl.LOCK_EX) | fcntl.LOCK_NB)
        except OSError as error:
            if error.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                raise
        if options & (RANDOM_ACCESS | SEQUENTIAL_SCAN) and hasattr(os, "posix_fadvise"):
            advice = os.POSIX_FADV_RANDOM if options & RANDOM_ACCESS else os.POSIX_FADV_SEQUENTIAL
            try:
                os.posix_fadvise(fd, 0, 0, advice)
            except OSError as error:
                if error.errno not in (errno.ENOTSUP, errno.ENOSYS):
                    raise
        check_time(deadline)
        if mode in (2, 5):
            os.ftruncate(fd, 0)
        if allocation and mode in (1, 2):
            try:
                preallocate(fd, allocation)
            except OSError:
                unlink_owned(parent, path.name, fs.identity(details))
                raise
        floor = os.lseek(fd, 0, os.SEEK_END) if mode == 6 else None
        delete_parent = os.dup(parent) if options & DELETE_ON_CLOSE else None
        if delete_parent is not None:
            owners.callback(os.close, delete_parent)
        file = io.FileIO(fd, FILE_IO_MODE[access-1])
        owners.pop_all()
    return file, floor, delete_parent


def open_windows(root, path, mode, access, share, options, allocation, deadline):
    import windows_files as windows

    creates = mode in (1, 2, 4, 6)
    disposition = windows.CREATE_NEW if mode == 1 else windows.OPEN_ALWAYS if creates else windows.OPEN_EXISTING
    requested_access = (windows.GENERIC_READ, windows.GENERIC_WRITE,
                        windows.GENERIC_READ | windows.GENERIC_WRITE)[access-1]
    native_options = options & (SEQUENTIAL_SCAN | RANDOM_ACCESS | WRITE_THROUGH | 0x4000)
    with library_inputs.parent_directory(root, path.parent.relative_to(root).parts) as parent, ExitStack() as owners:
        check_time(deadline)
        name = library_inputs.child_path(parent, path.name)
        # Delay truncation and deletion until the opened file has passed the link check.
        if options & DELETE_ON_CLOSE:
            flags = windows.FILE_SHARE_READ_WRITE | windows.FILE_SHARE_DELETE
            probe = windows.open_handle(name, windows.FILE_READ_ATTRIBUTES, disposition, directory=False, share=flags)
            probe_fd = windows.descriptor(probe, os.O_RDONLY)
            try:
                if access & 2 and os.fstat(probe_fd).st_nlink > 1:
                    raise ValueError("Cannot write a shared hard link")
                handle = windows.reopen_with_delete_on_close(probe_fd, requested_access, share & 7, native_options)
            finally:
                os.close(probe_fd)
        else:
            handle = windows.open_handle(name, requested_access, disposition, directory=False,
                                         share=share & 7, options=native_options)
        fd = windows.descriptor(handle, FILE_ACCESS[access-1])
        owners.callback(os.close, fd)
        if access & 2 and os.fstat(fd).st_nlink > 1:
            raise ValueError("Cannot write a shared hard link")
        check_time(deadline)
        if mode in (2, 5):
            os.ftruncate(fd, 0)
        if allocation:
            windows.allocate_file(fd, allocation)
        floor = os.lseek(fd, 0, os.SEEK_END) if mode == 6 else None
        file = io.FileIO(fd, FILE_IO_MODE[access-1])
        owners.pop_all()
    return file, floor


@dataclass
class Stream:
    file: io.FileIO
    access: int
    kind: str
    path: Path
    floor: int | None
    delete_parent: int | None = None
    binary: BinaryStream | None = None
    text: io.TextIOWrapper | None = None
    pending: str = ""

    def close(self):
        try:
            try:
                if self.binary is not None:
                    self.binary.flush(closing=True)
            finally:
                if self.delete_parent is not None:
                    unlink_owned(self.delete_parent, self.path.name, fs.identity(os.fstat(self.file.fileno())))
        finally:
            if self.delete_parent is not None:
                os.close(self.delete_parent)
            if self.text is not None:
                self.text.close()
            else:
                self.file.close()


class StreamSession:
    def __init__(self, db, data, deadline):
        self.db = db
        self.data = data
        self.deadline = deadline
        self.handles = {}
        self.next_handle = 1

    def close(self):
        for stream in self.handles.values():
            try:
                stream.close()
            except (OSError, ValueError):
                pass
        self.handles.clear()

    def open(self, payload):
        if len(self.handles) >= 32:
            raise ValueError("Too many open webhook file streams")
        mode = integer(payload, "mode", 1, 6)
        access = integer(payload, "access", 1, 3)
        share = integer(payload, "share", 0, 23)
        settings = {"options": 0, "allocation": 0, "bufferSize": 4096, **payload}
        options = integer(settings, "options", -2**31, 2**31-1) & 0xffffffff
        kind = payload.get("kind")
        if (kind not in ("binary", "reader", "writer") or share & ~23
                or (mode in (1, 2, 5, 6) and not access & 2)
                or (mode == 6 and access != 2)
                or (kind == "reader" and access != 1) or (kind == "writer" and access != 2)
                or options & ~OPTION_MASK):
            raise ValueError("Invalid stream mode, access, or sharing")
        allocation = integer(settings, "allocation", 0, MAX_OFFSET)
        buffer_size = integer(settings, "bufferSize", 0, LIMIT)
        permissions = payload.get("permissions")
        if permissions is not None and (type(permissions) is not int or not 0 <= permissions <= 0o1777
                                        or mode in (3, 5)):
            raise ValueError("Invalid Unix creation permissions")
        requested = requested_path(payload.get("filename"))
        with closing(self.db()) as con:
            roots = [(Path(path), enabled) for path, enabled in con.execute("SELECT path,enabled FROM libraries ORDER BY id")
                     if Path(path).is_absolute()]
        creates = mode in (1, 2, 4, 6)
        writes = bool(access & 2)
        deletes = bool(options & DELETE_ON_CLOSE)
        root, path = scope(requested, roots, self.data.resolve(), destructive=writes or creates or deletes)
        if path == root:
            raise ValueError("Expected a regular file")
        if os.name == "nt":
            if permissions is not None:
                raise ValueError("Unix creation permissions are unavailable on Windows")
            if allocation and mode not in (1, 2):
                raise ValueError("Preallocation requires Create or CreateNew")
            file, floor = open_windows(root, path, mode, access, share, options, allocation, self.deadline)
            delete_parent = None
        else:
            file, floor, delete_parent = open_posix(
                root, path, mode, access, share, options, allocation, permissions, self.deadline)
        stream = Stream(file, access, kind, path, floor, delete_parent)
        try:
            if kind == "reader":
                sample = file.read(4)
                file.seek(0)
                if sample.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
                    encoding = "utf-32"
                elif sample.startswith((b"\xff\xfe", b"\xfe\xff")):
                    encoding = "utf-16"
                else:
                    encoding = "utf-8-sig"
                stream.text = io.TextIOWrapper(file, encoding=encoding, errors="replace", newline="")
            elif kind == "writer":
                stream.text = io.TextIOWrapper(file, encoding="utf-8", newline="")
            else:
                stream.binary = BinaryStream(file, buffer_size, self.deadline)
        except BaseException:
            stream.close()
            raise
        key = self.next_handle
        self.next_handle += 1
        self.handles[key] = stream
        return {"id": key, "name": str(path), "read": bool(access & 1), "write": writes,
                "async": bool(options & ASYNCHRONOUS), "newLine": os.linesep}

    def __call__(self, payload):
        check_time(self.deadline)
        action = payload.get("action")
        try:
            if action == "open":
                return self.open(payload)
            if action == "encode-utf8":
                text = payload.get("value")
                if not isinstance(text, str) or len(text) > LIMIT:
                    raise ValueError("Expected UTF-8 text up to 1 MiB")
                encoded = encode_utf8(text)
                if len(encoded) > LIMIT:
                    raise ValueError("UTF-8 output exceeds 1 MiB")
                return base64.b64encode(encoded).decode("ascii")
            if action == "decode-utf8":
                return self.bytes(payload).decode("utf-8", errors="replace")
            key = integer(payload, "id", 1, MAX_OFFSET)
            stream = self.handles.get(key)
            if action == "close":
                if stream is not None:
                    del self.handles[key]
                    stream.close()
                return None
            if stream is None:
                raise ValueError("File stream is closed")
            if action == "flush":
                (stream.text or stream.binary).flush()
                if payload.get("disk") is True and stream.access & 2:
                    os.fsync(stream.file.fileno())
                return None
            if stream.kind == "reader":
                return self.read_text(stream, action)
            if stream.kind == "writer":
                if action != "text-write" or not isinstance(payload.get("value"), str):
                    raise ValueError("Expected text for a stream write")
                value = payload["value"]
                if len(value.encode()) > LIMIT:
                    raise ValueError("Text write exceeds 1 MiB")
                stream.text.write(value)
                return None
            return self.binary(stream, action, payload)
        except OSError as error:
            raise ValueError(error.strerror or "File stream operation failed") from None

    def bytes(self, payload):
        encoded = payload.get("value")
        if not isinstance(encoded, str) or len(encoded) > (LIMIT+2)//3*4:
            raise ValueError("Binary payload exceeds 1 MiB")
        value = base64.b64decode(encoded, validate=True)
        if len(value) > LIMIT:
            raise ValueError("Binary payload exceeds 1 MiB")
        return value

    def binary(self, stream, action, payload):
        file = stream.binary
        if action == "length":
            return file.length()
        if action == "position":
            return file.position()
        if action == "seek":
            offset = integer(payload, "offset", -MAX_OFFSET, MAX_OFFSET)
            origin = integer(payload, "origin", 0, 2)
            file.flush_write()
            base = (0, file.position(), file.length())[origin]
            position = base+offset
            if not (stream.floor or 0) <= position <= MAX_OFFSET:
                raise ValueError("Cannot seek to the requested file position")
            return file.seek(position)
        if action == "read" and stream.access & 1:
            count = integer(payload, "count", 0, LIMIT)
            return base64.b64encode(file.read(count)).decode("ascii")
        if stream.access & 2:
            if action == "truncate":
                size = integer(payload, "length", stream.floor or 0, MAX_OFFSET)
                file.truncate(size)
                return None
            if action in ("write", "write-byte"):
                value = self.bytes(payload)
                if action == "write-byte" and len(value) != 1:
                    raise ValueError("Expected one byte")
                file.write(value, single_byte=action == "write-byte")
                return None
        raise ValueError("This file stream does not support the requested operation")

    def read_text(self, stream, action):
        reader = stream.text
        if action in ("peek", "read-character", "at-end"):
            if not stream.pending:
                stream.pending = utf16_units(reader.read(1))
            if action == "at-end":
                return not stream.pending
            if not stream.pending:
                return -1
            value = ord(stream.pending[0])
            if action == "read-character":
                stream.pending = stream.pending[1:]
            return value
        pending, stream.pending = stream.pending, ""
        if action == "read-line":
            if pending == "\n":
                return ""
            if pending == "\r":
                first = reader.read(1)
                if first != "\n":
                    stream.pending = utf16_units(first)
                return ""
            value = pending + reader.readline(LIMIT+1)
            if not value:
                return None
            value = value.removesuffix("\n").removesuffix("\r")
        elif action == "read-to-end":
            value = pending + reader.read(LIMIT+1)
        else:
            raise ValueError("Unsupported text stream operation")
        if len(value.encode("utf-8", errors="surrogatepass")) > LIMIT:
            raise ValueError("Text read exceeds 1 MiB")
        return value
