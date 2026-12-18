"""Per-handle buffering for seekable webhook FileStreams."""

import os

from webhook_mutations import check_time


class BinaryStream:
    def __init__(self, file, size, deadline):
        self.file = file
        self.size = size if size > 1 else 0
        self.deadline = deadline
        self.read_buffer = b""
        self.read_offset = 0
        self.write_buffer = bytearray()

    @property
    def unread(self):
        return len(self.read_buffer)-self.read_offset

    def position(self):
        return self.file.tell()-self.unread+len(self.write_buffer)

    def length(self):
        disk = os.fstat(self.file.fileno()).st_size
        return max(disk, self.position()) if self.write_buffer else disk

    def discard_read_buffer(self):
        if self.unread:
            self.file.seek(-self.unread, os.SEEK_CUR)
        self.read_buffer = b""
        self.read_offset = 0

    def write_raw(self, value, *, closing=False):
        pending = memoryview(value)
        while pending:
            if not closing:
                check_time(self.deadline)
            written = self.file.write(pending)
            if not written:
                raise ValueError("File write did not make progress")
            pending = pending[written:]

    def flush_write(self, *, closing=False):
        # Remove successfully written bytes as they go, so a short write followed
        # by a failure does not duplicate bytes if the script retries the flush.
        while self.write_buffer:
            if not closing:
                check_time(self.deadline)
            written = self.file.write(self.write_buffer)
            if not written:
                raise ValueError("File write did not make progress")
            del self.write_buffer[:written]

    def flush(self, *, closing=False):
        self.flush_write(closing=closing)
        self.discard_read_buffer()
        self.file.flush()

    def seek(self, position):
        read_start = self.file.tell()-len(self.read_buffer)
        if read_start <= position < read_start+len(self.read_buffer):
            self.read_offset = position-read_start
        else:
            self.file.seek(position)
            self.read_buffer = b""
            self.read_offset = 0
        return position

    def truncate(self, length):
        self.flush()
        self.file.truncate(length)
        if self.file.tell() > length:
            self.file.seek(length)

    def read(self, count):
        self.flush_write()
        short_fill = False
        if not self.unread:
            self.read_buffer = b""
            self.read_offset = 0
            if count >= self.size:
                return self.file.read(count)
            self.read_buffer = self.file.read(self.size)
            short_fill = len(self.read_buffer) < self.size
        amount = min(count, self.unread)
        start = self.read_offset
        self.read_offset += amount
        value = self.read_buffer[start:self.read_offset]
        if amount < count and not short_fill:
            self.discard_read_buffer()
            value += self.file.read(count-amount)
        return value

    def write(self, value, *, single_byte=False):
        self.discard_read_buffer()
        if not self.size:
            self.write_raw(value)
            return
        if single_byte:
            if len(self.write_buffer) >= self.size-1:
                self.flush_write()
            self.write_buffer.extend(value)
            return
        if self.write_buffer:
            space = self.size-len(self.write_buffer)
            self.write_buffer.extend(value[:space])
            if len(value) <= space:
                return
            value = value[space:]
            self.flush_write()
        if len(value) >= self.size:
            self.write_raw(value)
        else:
            self.write_buffer.extend(value)
