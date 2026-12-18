"""Locate the VIDEO_TS files in an ISO 9660 or UDF DVD image."""

from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import os
import stat
from struct import Struct, error as StructError
from typing import Optional

from disc_audio import open_cue
from disc_dvd import SECTOR_BYTES


U16, U32, U64 = Struct("<H"), Struct("<I"), Struct("<Q")
MAX_DIRECTORY_BYTES = 16 * 1024 * 1024


def number(layout, data, offset):
    return layout.unpack_from(data, offset)[0]


@dataclass(frozen=True)
class ImageFile:
    size: int
    extents: tuple

    def read(self, stream, offset, size):
        if offset < 0 or size < 0 or offset + size > self.size:
            raise ValueError("A DVD file range extends past its recorded size.")
        blocks = []
        for position, length in self.extents:
            if offset >= length:
                offset -= length
                continue
            count = min(size, length - offset)
            stream.seek(position + offset)
            block = stream.read(count)
            if len(block) != count:
                raise ValueError("The DVD image ended unexpectedly.")
            blocks.append(block)
            size -= count
            offset = 0
            if not size:
                return b"".join(blocks)
        if size:
            raise ValueError("A DVD file has incomplete extents.")
        return b"".join(blocks)


class AlignedReader:
    def __init__(self, stream, block_size):
        self.stream = stream
        self.block_size = block_size
        self.offset = 0

    def seek(self, offset):
        self.offset = offset

    def read(self, size):
        if not size:
            return b""
        start = self.offset
        block = self.block_size
        aligned_start = start // block * block
        aligned_end = (start + size + block - 1) // block * block
        self.stream.seek(aligned_start)
        data = self.stream.read(aligned_end - aligned_start)[start - aligned_start:start - aligned_start + size]
        self.offset += len(data)
        return data


@dataclass(frozen=True)
class OpticalDevice:
    path: Path
    size: int
    block_size: int

    @contextmanager
    def open(self):
        def readonly(path, flags):
            return os.open(path, flags | os.O_NONBLOCK | os.O_NOFOLLOW)

        with open(self.path, "rb", buffering=0, opener=readonly) as source:
            mode = os.fstat(source.fileno()).st_mode
            if not (stat.S_ISCHR(mode) or stat.S_ISBLK(mode)):
                raise ValueError("The selected optical device is no longer available.")
            yield AlignedReader(source, self.block_size)


@dataclass(frozen=True)
class Volume:
    path: Path
    label: str
    files: dict
    image_size: int
    device: Optional[OpticalDevice] = None

    def open(self):
        return self.device.open() if self.device else self.path.open("rb")

    def capacity(self):
        return self.device.size if self.device else self.path.stat().st_size


class Image:
    def __init__(self, stream, size):
        self.stream = stream
        self.size = size
        self.partition = 0

    def sector(self, index):
        return self.extent(index, SECTOR_BYTES).read(self.stream, 0, SECTOR_BYTES)

    def extent(self, sector, size):
        position = sector * SECTOR_BYTES
        if position + size > self.size:
            raise ValueError("A DVD image extent is outside the file.")
        return ImageFile(size, ((position, size),))

    def directory(self, entry):
        if entry.size > MAX_DIRECTORY_BYTES:
            raise ValueError("A DVD directory is too large.")
        return entry.read(self.stream, 0, entry.size)

    def iso_pvd(self):
        for index in range(16, min(64, self.size // SECTOR_BYTES)):
            sector = self.sector(index)
            if sector[1:6] != b"CD001" or sector[0] == 255:
                break
            if sector[0] == 1:
                return sector
        return None

    def iso_directory(self, entry):
        records = self.directory(entry)
        offset = 0
        while offset < len(records):
            length = records[offset]
            if not length:
                offset = (offset // SECTOR_BYTES + 1) * SECTOR_BYTES
                continue
            record = records[offset:offset + length]
            offset += length
            if len(record) < 34 or len(record) < 33 + record[32]:
                raise ValueError("An ISO DVD directory record is truncated.")
            raw = record[33:33 + record[32]]
            if raw in (b"\x00", b"\x01"):
                continue
            name = raw.decode("ascii", errors="replace").split(";", 1)[0].upper()
            start = number(U32, record, 2) + record[1]
            file = self.extent(start, number(U32, record, 10))
            yield name, file, record[25]

    def iso_root(self, primary):
        if primary is None or number(U16, primary, 128) != SECTOR_BYTES:
            raise ValueError("The disc has no supported ISO 9660 volume.")
        root = self.extent(number(U32, primary, 158), number(U32, primary, 166))
        return self.iso_directory(root)

    def iso_files(self, primary):
        video = next((entry for name, entry, flags in self.iso_root(primary)
                      if name == "VIDEO_TS" and flags & 2), None)
        if video is None:
            raise ValueError("The ISO volume has no VIDEO_TS folder.")
        files, pending = {}, {}
        for name, entry, flags in self.iso_directory(video):
            if flags & 2 or name in files:
                continue
            size, extents = pending.pop(name, (0, ()))
            combined = (size + entry.size, extents + entry.extents)
            if flags & 128:
                pending[name] = combined
            else:
                files[name] = ImageFile(*combined)
        return files

    def udf_entry(self, location):
        entry = self.sector(self.partition + location)
        tag = number(U16, entry, 0)
        if tag not in (261, 266):
            raise ValueError("A UDF DVD file entry is invalid.")
        size = number(U64, entry, 56)
        attributes = 168 if tag == 261 else 208
        start = attributes + 8 + number(U32, entry, attributes)
        stop = start + number(U32, entry, attributes + 4)
        if stop > len(entry):
            raise ValueError("A UDF DVD allocation table is truncated.")
        kind = number(U16, entry, 34) & 7
        if kind == 3 and size <= stop - start:
            return ImageFile(size, (((self.partition + location) * SECTOR_BYTES + start, size),))
        if kind not in (0, 1):
            raise ValueError("The UDF DVD uses unsupported allocation descriptors.")
        step = 8 if kind == 0 else 16
        if (stop - start) % step:
            raise ValueError("A UDF DVD allocation descriptor is truncated.")
        extents = []
        remaining = size
        for offset in range(start, stop, step):
            allocation = number(U32, entry, offset)
            if allocation >> 30 or (kind == 1 and number(U16, entry, offset + 8) != 0):
                raise ValueError("The DVD uses an unsupported UDF extent.")
            length = min(remaining, allocation)
            address = self.partition + number(U32, entry, offset + 4)
            extents.extend(self.extent(address, length).extents)
            remaining -= length
        if remaining:
            raise ValueError("A UDF DVD file has incomplete extents.")
        return ImageFile(size, tuple(extents))

    def udf_directory(self, location):
        records = self.directory(self.udf_entry(location))
        offset = 0
        while offset + 38 <= len(records):
            if number(U16, records, offset) != 257:
                break
            flags, length = records[offset + 18:offset + 20]
            implementation = number(U16, records, offset + 36)
            name_start = offset + 38 + implementation
            end = name_start + length
            if end > len(records):
                raise ValueError("A UDF DVD directory record is truncated.")
            if not flags & 12 and length:
                compression = records[name_start]
                if compression in (8, 16):
                    encoding = "latin1" if compression == 8 else "utf-16-be"
                    name = records[name_start + 1:end].decode(encoding, errors="replace").upper()
                    yield name, number(U32, records, offset + 24), flags
            offset = (end + 3) & ~3

    def udf_root(self):
        anchor = self.sector(256)
        if number(U16, anchor, 0) != 2:
            raise ValueError("The DVD has no UDF volume anchor.")
        start, length = number(U32, anchor, 20), number(U32, anchor, 16)
        base, file_set = None, None
        for index in range(start, start + min(32, length // SECTOR_BYTES)):
            data = self.sector(index)
            tag = number(U16, data, 0)
            if tag == 5:
                base = number(U32, data, 188)
            elif tag == 6 and number(U32, data, 212) == SECTOR_BYTES:
                file_set = number(U32, data, 252)
            elif tag == 8:
                break
        if base is None or file_set is None:
            raise ValueError("The UDF DVD has no readable file set.")
        self.partition = base
        descriptor = self.sector(base + file_set)
        if number(U16, descriptor, 0) != 256:
            raise ValueError("The UDF DVD file set is missing.")
        return self.udf_directory(number(U32, descriptor, 404))

    def udf_files(self):
        video = next((location for name, location, flags in self.udf_root()
                      if name == "VIDEO_TS" and flags & 2), None)
        if video is None:
            raise ValueError("The UDF volume has no VIDEO_TS folder.")
        return {name: self.udf_entry(location) for name, location, flags in self.udf_directory(video)
                if not flags & 2}


def open_image(path, *, device=None):
    source = path = Path(path)
    if device:
        path = device.path
    elif source.suffix.lower() == ".cue":
        cue = open_cue(source)
        if (len(cue.tracks) != 1 or len(cue.segments) != 1 or cue.tracks[0].audio or cue.tracks[0].start
                or cue.segments[0].sector_bytes != SECTOR_BYTES or cue.segments[0].encoding != "BINARY"):
            raise ValueError("Choose a DVD CUE sheet with one 2048-byte data track.")
        path = cue.segments[0].source
    capacity = device.size if device else path.stat().st_size
    with device.open() if device else path.open("rb") as stream:
        image = Image(stream, capacity)
        primary = image.iso_pvd()
        for browse in (image.udf_files, lambda: image.iso_files(primary)):
            try:
                files = browse()
                if "VIDEO_TS.IFO" in files:
                    break
            except (ValueError, StructError):
                continue
        else:
            raise ValueError("The image does not contain a readable DVD VIDEO_TS folder.")
        label = primary[40:72].decode("ascii", errors="replace").strip(" \x00") if primary else ""
        sectors = number(U32, primary, 80) if primary else 0
        if not sectors:
            end = max(offset + length for entry in files.values() for offset, length in entry.extents)
            sectors = (end + SECTOR_BYTES - 1) // SECTOR_BYTES
    return Volume(path, label or (source.name if device else source.stem), files, sectors * SECTOR_BYTES, device)


def detect_device(device):
    with device.open() as source:
        image = Image(source, device.size)
        folders = set()
        for browse in (image.udf_root, lambda: image.iso_root(image.iso_pvd())):
            try:
                folders.update(name for name, _, flags in browse() if flags & 2)
            except (ValueError, StructError):
                continue
        if "BDMV" in folders:
            return "Blu-ray"
        if "VIDEO_TS" in folders:
            return "DVD"
        return "Data disc"
