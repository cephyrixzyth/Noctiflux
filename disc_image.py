"""Reads films from DVD and Blu-ray discs and from images of them, as far as they are not copy-protected.

Noctiflux does not remove copy protection. A disc that has it is recognized and left alone.
"""
import ctypes
import ctypes.util
from pathlib import Path
import re
import struct
from typing import NamedTuple

SECTOR = 2048
CLOCK = 90000
PROTECTED = "This disc is copy-protected. Noctiflux reads only discs without copy protection"


class Track(NamedTuple):
    number: int  # The id of the stream, as FFmpeg shows it.
    kind: str
    language: str
    note: str = ""


class Title(NamedTuple):
    key: int
    seconds: float
    chapters: tuple  # The second at which each one starts.
    tracks: tuple
    parts: tuple
    palette: tuple = ()
    wide: bool = False


# Files on the disc

class Folder:
    """A disc that was copied as files."""
    def __init__(self, path):
        self.root = Path(path)

    def find(self, name):
        place = self.root
        for part in name.split("/"):
            place = next((entry for entry in place.iterdir() if entry.name.upper() == part.upper()), None) if place.is_dir() else None
            if place is None:
                return None
        return place

    def names(self, folder):
        place = self.find(folder)
        return sorted(entry.name.upper() for entry in place.iterdir()) if place and place.is_dir() else []

    def size(self, name):
        place = self.find(name)
        return place.stat().st_size if place and place.is_file() else None

    def blocks(self, name, start=0, amount=None, step=SECTOR * 512):
        with self.find(name).open("rb") as file:
            file.seek(start)
            while amount is None or amount > 0:
                raw = file.read(step if amount is None else min(step, amount))
                if not raw:
                    return
                amount = None if amount is None else amount - len(raw)
                yield raw

    def label(self):
        return self.root.name

    def close(self):
        pass


class _Entry(ctypes.Structure):
    _fields_ = [("kind", ctypes.c_uint), ("name", ctypes.c_char_p)]


def library():
    try:
        found = ctypes.CDLL(ctypes.util.find_library("udfread") or "libudfread.so.0")
    except OSError:
        raise ValueError("Reading discs needs libudfread, which is not installed. It comes with libbluray") from None
    pointer, text = ctypes.c_void_p, ctypes.c_char_p
    for name, result, arguments in (("udfread_init", pointer, ()), ("udfread_open", ctypes.c_int, (pointer, text)), ("udfread_close", None, (pointer,)), ("udfread_get_volume_id", text, (pointer,)),
                                    ("udfread_opendir", pointer, (pointer, text)), ("udfread_readdir", ctypes.POINTER(_Entry), (pointer, ctypes.POINTER(_Entry))), ("udfread_closedir", None, (pointer,)),
                                    ("udfread_file_open", pointer, (pointer, text)), ("udfread_file_close", None, (pointer,)), ("udfread_file_size", ctypes.c_int64, (pointer,)),
                                    ("udfread_file_seek", ctypes.c_int64, (pointer, ctypes.c_int64, ctypes.c_int)), ("udfread_file_read", ctypes.c_ssize_t, (pointer, pointer, ctypes.c_size_t))):
        function = getattr(found, name)
        function.restype, function.argtypes = result, arguments
    return found


class Image:
    """A disc in a drive, or an image of one. DVD-Video and Blu-ray both have a UDF file system."""
    def __init__(self, path):
        self.udf, self.path = library(), Path(path)
        self.disc = self.udf.udfread_init()
        if self.udf.udfread_open(self.disc, str(path).encode()) < 0:
            self.udf.udfread_close(self.disc)
            self.disc = None
            raise ValueError("This is no DVD or Blu-ray, or it cannot be read")

    def close(self):
        if self.disc:
            self.udf.udfread_close(self.disc)
            self.disc = None

    def names(self, folder):
        place = self.udf.udfread_opendir(self.disc, f"/{folder}".encode())
        if not place:
            return []
        found, entry = [], _Entry()
        while self.udf.udfread_readdir(place, ctypes.byref(entry)):
            found.append(entry.name.decode("utf-8", "replace"))
        self.udf.udfread_closedir(place)
        return sorted(name for name in found if name not in (".", ".."))

    def size(self, name):
        file = self.udf.udfread_file_open(self.disc, f"/{name}".encode())
        if not file:
            return None
        size = self.udf.udfread_file_size(file)
        self.udf.udfread_file_close(file)
        return size

    def blocks(self, name, start=0, amount=None, step=SECTOR * 512):
        file = self.udf.udfread_file_open(self.disc, f"/{name}".encode())
        if not file:
            raise ValueError(f"{name} is missing on this disc")
        buffer = ctypes.create_string_buffer(step)
        try:
            if start and self.udf.udfread_file_seek(file, start, 0) != start:
                raise ValueError(f"{name} is shorter than the disc says")
            left = self.udf.udfread_file_size(file) - start
            left = left if amount is None else min(left, amount)
            while left > 0:
                count = self.udf.udfread_file_read(file, buffer, min(step, left))
                if count <= 0:
                    raise ValueError("The disc cannot be read. It may be scratched or copy-protected")
                left -= count
                yield ctypes.string_at(buffer, count)
        finally:
            self.udf.udfread_file_close(file)

    def label(self):
        # The ISO 9660 name is there on nearly every DVD, the UDF name on a Blu-ray.
        name = (self.udf.udfread_get_volume_id(self.disc) or b"").decode("utf-8", "replace").strip()
        try:
            with self.path.open("rb") as file:
                file.seek(16 * SECTOR)
                raw = file.read(SECTOR)
            if raw[1:6] == b"CD001" and (plain := raw[40:72].decode("ascii", "ignore").strip("\0 ")):
                name = name or plain
        except OSError:
            pass
        return name


def opened(path):
    return Folder(path) if Path(path).is_dir() else Image(path)


def whole(disc, name, most=8 * 1024 * 1024):
    return b"".join(disc.blocks(name, 0, most))


def tidy_label(label):
    """A name for people from the name of a disc, such as THE_FILM_D1."""
    text = " ".join(re.sub(r"[_.]+", " ", label).split())
    if re.fullmatch(r"(?i)|dvd ?(video|volume)?|logical volume id(entifier)?|cdrom|new|undefined|untitled|blu-?ray|bd-?rom|video ts", text):
        return ""
    return " ".join(word.capitalize() if word.isupper() and len(word) > 2 else word for word in text.split()) if text.isupper() else text


# DVD-Video

def number(raw, start, size=2):
    return int.from_bytes(raw[start:start + size], "big")


def clock(raw):
    """A playing time in seconds. The digits are written as they are read."""
    hours, minutes, seconds, frames = (10 * (byte >> 4) + (byte & 15) for byte in (raw[0], raw[1], raw[2], raw[3] & 0x3F))
    return hours * 3600 + minutes * 60 + seconds + frames / (25 if raw[3] >> 6 == 1 else 30000 / 1001)


def two_letters(raw):
    text = raw.decode("ascii", "ignore")
    return text.lower() if re.fullmatch(r"[A-Za-z]{2}", text) else ""


class Cell(NamedTuple):
    first: int
    last: int
    video: int
    number: int
    seconds: float


def dvd_titles(disc):
    main = whole(disc, "VIDEO_TS/VIDEO_TS.IFO")
    if main[:12] != b"DVDVIDEO-VMG":
        raise ValueError("The contents of this DVD cannot be read")
    table = number(main, 0xC4, 4) * SECTOR
    result, sets = [], {}
    for entry in range(number(main, table)):
        row = main[table + 8 + entry * 12:][:12]
        if len(row) < 12:
            break
        vts, place = row[6], row[7]
        if vts not in sets:
            name = f"VIDEO_TS/VTS_{vts:02}_0.IFO"
            sets[vts] = whole(disc, name) if disc.size(name) else b""
        if title := dvd_title(sets[vts], entry + 1, vts, place):
            result.append(title)
    return result


def dvd_title(raw, key, vts, place):
    if raw[:12] != b"DVDVIDEO-VTS":
        return None
    parts, chains = number(raw, 0xC8, 4) * SECTOR, number(raw, 0xCC, 4) * SECTOR
    if not 0 < place <= number(raw, parts):
        return None
    begin = number(raw, parts + 8 + 4 * (place - 1), 4)
    end = number(raw, parts + 8 + 4 * place, 4) if place < number(raw, parts) else number(raw, parts + 4, 4) + 1
    marks = [(number(raw, parts + at), number(raw, parts + at + 2)) for at in range(begin, min(end, len(raw) - parts) - 3, 4)]
    cells, chapters, first = [], [], None
    for chain in dict.fromkeys(chain for chain, _ in marks):
        if not 0 < chain <= number(raw, chains):
            continue
        base = chains + number(raw, chains + 8 + 8 * (chain - 1) + 4, 4)
        programs, count = raw[base + 2], raw[base + 3]
        starts, plays, places = (number(raw, base + at) for at in (0xE6, 0xE8, 0xEA))
        if not count or not starts or not plays or not places:
            continue
        first = first or base
        own, before = {}, len(cells)
        for cell in range(count):
            play, where = raw[base + plays + 24 * cell:][:24], raw[base + places + 4 * cell:][:4]
            own[cell + 1] = len(cells)
            # Of a scene with several camera angles only the first is taken.
            if play[0] & 0x30 != 0x10 or play[0] >> 6 < 2:
                cells.append(Cell(number(play, 8, 4), number(play, 20, 4), number(where, 0), where[3], clock(play[4:8])))
        for wanted, program in marks:
            if wanted == chain and 0 < program <= programs:
                chapters.append(own.get(raw[base + starts + program - 1], before))
    if not cells or first is None:
        return None
    times = [sum(cell.seconds for cell in cells[:at]) for at in range(len(cells))]
    wide = raw[0x200] & 0x0C == 0x0C
    tracks = []
    for entry in range(min(8, number(raw, 0x202))):
        about, control = raw[0x204 + 8 * entry:][:8], number(raw, first + 0x0C + 2 * entry)
        start = {0: 0x80, 2: 0x1C0, 3: 0x1C0, 4: 0xA0, 6: 0x88}.get(about[0] >> 5)
        if control & 0x8000 and start is not None:
            tracks.append(Track(start + (control >> 8 & 7), "audio", two_letters(about[2:4]) if about[0] & 0x0C == 4 else "",
                                {2: "For the visually impaired", 3: "Commentary", 4: "Commentary 2"}.get(about[5], "")))
    for entry in range(min(32, number(raw, 0x254))):
        about, control = raw[0x256 + 6 * entry:][:6], number(raw, first + 0x1C + 4 * entry, 4)
        if control & 0x80000000:
            tracks.append(Track(0x20 + (control >> 16 & 31 if wide else control >> 24 & 31), "subtitle", two_letters(about[2:4]),
                                {3: "Children", 5: "Captions", 6: "Captions, large", 7: "Captions for children", 9: "Forced", 13: "Commentary", 14: "Commentary, large", 15: "Commentary for children"}.get(about[5], "")))
    palette = tuple(rgb(raw[first + 0xA4 + 4 * entry:][:4]) for entry in range(16))
    unique = list({track.number: track for track in reversed(tracks)}.values())[::-1]
    return Title(key, sum(cell.seconds for cell in cells), tuple(times[at] for at in dict.fromkeys(chapters) if at < len(times)), tuple(unique), (vts, tuple(cells), tuple(dict.fromkeys(chapters))), palette, wide)


def rgb(raw):
    _, light, red, blue = raw
    light, red, blue = 1.164 * (light - 16), red - 128, blue - 128
    return "".join(f"{max(0, min(255, round(value))):02x}" for value in (light + 1.596 * red, light - .813 * red - .391 * blue, light + 2.018 * blue))


class Area:
    """The picture and sound of one set of titles, which is spread over files of 1 GB."""
    def __init__(self, disc, vts):
        self.disc, self.files, start = disc, [], 0
        for part in range(1, 10):
            name = f"VIDEO_TS/VTS_{vts:02}_{part}.VOB"
            if (size := disc.size(name)) is None:
                break
            self.files.append((start, size, name))
            start += size

    def sectors(self, first, last):
        begin, end = first * SECTOR, (last + 1) * SECTOR
        for start, size, name in self.files:
            if begin < start + size and end > start:
                low = max(begin, start)
                for block in self.disc.blocks(name, low - start, min(end, start + size) - low):
                    for at in range(0, len(block) - SECTOR + 1, SECTOR):
                        yield block[at:at + SECTOR]


def stamp(raw, at):
    return (raw[at] >> 1 & 7) << 30 | raw[at + 1] << 22 | (raw[at + 2] >> 1) << 15 | raw[at + 3] << 7 | raw[at + 4] >> 1


def put_stamp(raw, at, value):
    value &= (1 << 33) - 1
    raw[at:at + 5] = bytes((raw[at] & 0xF1 | (value >> 30 & 7) << 1, value >> 22 & 255, (value >> 15 & 127) << 1 | 1, value >> 7 & 255, (value & 127) << 1 | 1))


class DvdCopy:
    """Copies a title into one file with times that run on, and writes down where chapters and subtitles start."""
    def __init__(self, disc, title):
        self.area, self.title = Area(disc, title.parts[0]), title
        self.chapters, self.subtitles, self.seen, self.size = [], {}, set(), 0
        self.expected = sum(cell.last - cell.first + 1 for cell in title.parts[1]) * SECTOR

    def run(self, target, progress=lambda share: None):
        _, cells, chapters = self.title.parts
        end, shift, taken, read = None, 0, True, 0
        for place, cell in enumerate(cells):
            starting = place in chapters
            for sector in self.area.sectors(cell.first, cell.last):
                read += SECTOR
                if read % (SECTOR * 16384) == 0:
                    progress(read / self.expected)
                if sector[:4] != b"\0\0\1\xba":
                    raise ValueError(PROTECTED if any(sector) else "The disc cannot be read. It may be scratched")
                if sector[38:42] == b"\0\0\1\xbf" and sector[1024:1028] == b"\0\0\1\xbf":
                    # Between the pieces of this scene there can be pieces of another camera angle.
                    taken = number(sector, 1055) == cell.video and sector[1058] == cell.number
                    if taken:
                        begin = number(sector, 57, 4)
                        shift = -begin if end is None else end - begin
                        end = number(sector, 61, 4) + shift
                        if starting:
                            self.chapters.append((begin + shift) / CLOCK)
                            starting = False
                if taken:
                    target.write(self.moved(sector, shift))
                    self.size += SECTOR
        return self

    def moved(self, sector, shift):
        at, raw = 14 + (sector[13] & 7), None
        while at + 9 <= SECTOR and sector[at:at + 3] == b"\0\0\1":
            stream, length = sector[at + 3], number(sector, at + 4)
            if stream == 0xBD or 0xC0 <= stream <= 0xEF:
                if sector[at + 6] & 0x30:
                    raise ValueError(PROTECTED)
                stamps, head = sector[at + 7] >> 6, sector[at + 8]
                if stream == 0xBD and at + 9 + head < SECTOR:
                    part = sector[at + 9 + head]
                    self.seen.add(part)
                    if 0x20 <= part < 0x40 and stamps & 2:
                        self.subtitles.setdefault(part, []).append(((stamp(sector, at + 9) + shift) / CLOCK, self.size))
                elif stream < 0xE0:
                    self.seen.add(0x100 + stream)
                if shift and stamps & 2:
                    raw = raw or bytearray(sector)
                    put_stamp(raw, at + 9, stamp(sector, at + 9) + shift)
                    if stamps == 3:
                        put_stamp(raw, at + 14, stamp(sector, at + 14) + shift)
            at += 6 + length
        return raw or sector


def index_of(copy, track, size):
    """A VobSub index that points into the copied title, so that its subtitles keep their colors and times."""
    lines = ["# VobSub index file, v7 (do not modify this line!)", f"size: {size[0]}x{size[1]}", "palette: " + ", ".join(copy.title.palette), "langidx: 0", f"id: {track.language or 'un'}, index: 0"]
    for second, place in copy.subtitles[track.number]:
        thousandths = max(0, round(second * 1000))
        lines.append(f"timestamp: {thousandths // 3600000:02}:{thousandths // 60000 % 60:02}:{thousandths // 1000 % 60:02}:{thousandths % 1000:03}, filepos: {place:09x}")
    return "\n".join(lines) + "\n"


# Blu-ray

CODED = {0x1B: "video", 0x20: "video", 0x24: "video", 0x02: "video", 0xEA: "video", 0x80: "audio", 0x81: "audio", 0x82: "audio", 0x83: "audio", 0x84: "audio", 0x85: "audio", 0x86: "audio", 0x90: "subtitle"}


def bluray_titles(disc):
    result, seen = [], set()
    for name in disc.names("BDMV/PLAYLIST"):
        if re.fullmatch(r"(?i)\d{5}\.mpls", name) and (title := bluray_title(whole(disc, f"BDMV/PLAYLIST/{name}"), int(name[:5]))):
            clips = tuple(clip for clip, *_ in title.parts)
            # Many discs list the same film again, or lists that repeat one clip.
            if title.parts not in seen and max(map(clips.count, clips)) < 3:
                seen.add(title.parts)
                result.append(title)
    return result


def bluray_title(raw, key):
    if raw[:4] != b"MPLS":
        return None
    try:
        at, marks = number(raw, 8, 4), number(raw, 12, 4)
        items, at, parts, tracks, starts, total = number(raw, at + 6), at + 10, [], {}, [], 0
        for item in range(items):
            length, several = number(raw, at), raw[at + 12] & 0x10 if number(raw, at) > 12 else 0
            begin, end = number(raw, at + 14, 4), number(raw, at + 18, 4)
            parts.append((raw[at + 2:at + 7].decode("ascii"), begin, end))
            starts.append((total, begin))
            total += end - begin
            if item == 0:
                table = at + 34 + (2 + 10 * (raw[at + 34] - 1) if several else 0)
                entry = table + 16
                for _ in range(sum(raw[table + 4:table + 8])):
                    about = entry + 1 + raw[entry]
                    if raw[entry + 1] == 1 and (kind := CODED.get(raw[about + 1])) and kind != "video":
                        language = raw[about + 3:about + 6] if kind == "audio" else raw[about + 2:about + 5]
                        tracks[number(raw, entry + 2)] = Track(number(raw, entry + 2), kind, language.decode("ascii", "ignore").strip("\0 ").lower())
                    entry = about + 1 + raw[about]
            at += 2 + length
        chapters = []
        for entry in range(number(raw, marks + 4)):
            row = raw[marks + 6 + 14 * entry:][:14]
            if row[1] == 1 and number(row, 2) < len(starts):
                before, begin = starts[number(row, 2)]
                chapters.append(max(0, before + number(row, 4, 4) - begin) / 45000)
    except (IndexError, UnicodeDecodeError, struct.error):
        return None
    return Title(key, total / 45000, tuple(sorted(set(chapters))), tuple(tracks.values()), tuple(parts)) if parts and total else None


def moved_packets(block, shift):
    """The packets of a clip with later times. Times stand only in packets where a picture or a piece of sound begins."""
    import numpy

    raw = bytearray(block[:len(block) // 192 * 192])
    rows = numpy.frombuffer(raw, numpy.uint8).reshape(-1, 192)
    ahead = rows[:, 7] & 0x20 != 0
    clocks = ahead & (rows[:, 8] > 0) & (rows[:, 9] & 0x10 != 0)
    begins, clocks = numpy.flatnonzero((rows[:, 5] & 0x40 != 0) & (rows[:, 7] & 0x10 != 0)).tolist(), numpy.flatnonzero(clocks).tolist()
    del rows
    for row in clocks:
        at = row * 192 + 10
        base = (int.from_bytes(raw[at:at + 4], "big") << 1 | raw[at + 4] >> 7) + shift & (1 << 33) - 1
        raw[at:at + 5] = (base >> 1).to_bytes(4, "big") + bytes(((base & 1) << 7 | raw[at + 4] & 0x7F,))
    for row in begins:
        at = row * 192 + 8
        at += 1 + raw[at] if raw[at - 1] & 0x20 else 0
        if at + 19 <= (row + 1) * 192 and raw[at:at + 3] == b"\0\0\1" and raw[at + 6] & 0xC0 == 0x80 and (stamps := raw[at + 7] >> 6) & 2:
            put_stamp(raw, at + 9, stamp(raw, at + 9) + shift)
            if stamps == 3:
                put_stamp(raw, at + 14, stamp(raw, at + 14) + shift)
    return bytes(raw)


class BlurayCopy:
    """The clips of a title, one after the other."""
    def __init__(self, disc, title):
        self.disc, self.parts, self.names = disc, title.parts, [f"BDMV/STREAM/{clip}.m2ts" for clip, *_ in title.parts]
        sizes = [disc.size(name) or disc.size(name.replace(".m2ts", ".M2TS")) for name in self.names]
        if not all(sizes):
            raise ValueError("Parts of this movie are missing on the disc")
        self.size = sum(sizes)
        self.names = [name if disc.size(name) else name.replace(".m2ts", ".M2TS") for name in self.names]
        # The start of each block of 6144 bytes is readable on protected discs as well, the rest is not.
        middle = sizes[0] // 2 // 6144 * 6144
        raw = b"".join(disc.blocks(self.names[0], middle, 6144))
        if any(raw[at] != 0x47 for at in range(4, len(raw), 192)):
            raise ValueError(PROTECTED)

    def start(self, amount):
        return b"".join(self.disc.blocks(self.names[0], 0, amount))

    def blocks(self):
        before, first = 0, self.parts[0][1]
        for name, (_, begin, end) in zip(self.names, self.parts):
            # The clock of each clip starts anew. The disc says with which time, in steps of 1/45000 of a second.
            shift = 2 * (before - begin + first)
            for block in self.disc.blocks(name, step=6144 * 170):
                yield moved_packets(block, shift) if shift else block
            before += end - begin


def titles(disc):
    """("dvd" or "bluray", titles) of a disc."""
    if any(name.upper() == "INDEX.BDMV" for name in disc.names("BDMV")) or disc.names("BDMV/PLAYLIST"):
        return "bluray", bluray_titles(disc)
    if disc.size("VIDEO_TS/VIDEO_TS.IFO"):
        return "dvd", dvd_titles(disc)
    raise ValueError("This disc holds no DVD or Blu-ray movie")


def wanted(found, which, minutes):
    """The titles to take: the longest one, or all from a number of minutes on."""
    long = [title for title in found if title.seconds >= minutes * 60]
    if which == "longest":
        return [max(found, key=lambda title: (round(title.seconds), len(title.chapters), len(title.tracks)))] if found else []
    # Some discs have one more title that plays all the others in a row.
    parts = {title.key: set(title.parts[1] if title.parts and isinstance(title.parts[0], int) else title.parts) for title in long}
    return [title for title in long if not (len(long) > 2 and sum(other.key != title.key and parts[other.key] < parts[title.key] for other in long) >= len(long) - 1)]
