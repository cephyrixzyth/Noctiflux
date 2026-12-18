"""Read DVD-Video title information from a folder or a local disc image."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from struct import Struct, error as StructError
from typing import Callable, TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from dvd_volume import Volume


SECTOR_BYTES = 2048
TICKS_PER_SECOND = 10_000_000
SHORT_TITLE_SECONDS = 120
MAX_IFO_BYTES = 32 * 1024 * 1024
U16 = Struct(">H")
U32 = Struct(">I")
PROGRAM = Struct(">HH")
AUDIO_FORMATS = {0: ("AC3", 0x80), 2: ("MPEG", 0x1C0), 3: ("MPEG", 0x1C0),
                 4: ("LPCM", 0xA0), 6: ("DTS", 0x88)}
AUDIO_PURPOSE = {2: "Visually impaired", 3: "Commentary", 4: "Alternate commentary"}
SUBTITLE_PURPOSE = {2: "Large", 3: "Children", 5: "Captions", 6: "Large captions",
                    7: "Children's captions", 9: "Forced", 13: "Commentary",
                    14: "Large commentary", 15: "Children's commentary"}


@dataclass(frozen=True)
class Cell:
    first_sector: int
    last_sector: int
    duration: float


@dataclass(frozen=True)
class Audio:
    stream_id: int
    codec: str
    channels: int
    language: str
    purpose: str


@dataclass(frozen=True)
class Subtitle:
    stream_id: int
    language: str
    purpose: str
    forced: bool
    captions: bool


@dataclass(frozen=True)
class Video:
    pal: bool
    widescreen: bool
    width: int
    height: int


@dataclass(frozen=True)
class Title:
    number: int
    title_set: int
    angles: int
    duration: float
    chapters: tuple[float, ...]
    cells: tuple[Cell, ...]
    audio: tuple[Audio, ...]
    subtitles: tuple[Subtitle, ...]
    video: Video
    palette: tuple[int, ...]


@dataclass(frozen=True)
class Disc:
    folder: Path
    titles: tuple[Title, ...]
    volume: Optional[Volume] = None
    source_present: Optional[Callable[[], bool]] = None

    def require_source(self):
        if self.source_present is not None and not self.source_present():
            raise ValueError("The DVD has been removed or replaced.")

    @property
    def label(self):
        if self.volume:
            return self.volume.label
        return self.folder.parent.name if self.folder.name.upper() == "VIDEO_TS" else self.folder.name

    @property
    def main(self):
        return max(self.titles, key=lambda title: (title.duration, len(title.chapters)))

    def visible_titles(self, selected=(), show_all=False):
        main = self.main
        return tuple(title for title in self.titles if show_all or title is main
                     or title.number in selected or title.duration >= SHORT_TITLE_SECONDS)


def table(data, pointer, entry_size):
    start = U32.unpack_from(data, pointer)[0] * SECTOR_BYTES
    if not start or start + 8 > len(data):
        raise ValueError("A DVD title table is missing.")
    count = U16.unpack_from(data, start)[0]
    end = start + U32.unpack_from(data, start + 4)[0] + 1
    if start + 8 + count * entry_size > end or end > len(data):
        raise ValueError("A DVD title table is incomplete.")
    return start, count, end


def playback_ticks(data, offset):
    hours, minutes, seconds, frame = data[offset:offset + 4]
    values = tuple((n >> 4) * 10 + (n & 15) for n in (hours, minutes, seconds, frame & 63))
    rate = 25 if frame >> 6 == 1 else 29.97
    return (values[0] * 3600 + values[1] * 60 + values[2]) * TICKS_PER_SECOND + int(
        values[3] / rate * TICKS_PER_SECOND)


def language(data, position, code):
    value = data[position:position + 2].decode("ascii", errors="replace").lower()
    return value if code == 1 and len(value) == 2 and value.isascii() and value.isalpha() else ""


def audio_streams(data, pgc):
    for slot in range(min(8, U16.unpack_from(data, 514)[0])):
        control = U16.unpack_from(data, pgc + 12 + slot * 2)[0]
        if control & 0x8000:
            offset = 516 + slot * 8
            flags = data[offset]
            codec, base = AUDIO_FORMATS.get(flags >> 5, ("Unknown", 0x80))
            yield Audio(base + ((control >> 8) & 7), codec, (data[offset + 1] & 7) + 1,
                        language(data, offset + 2, (flags >> 2) & 3),
                        AUDIO_PURPOSE.get(data[offset + 5], ""))


def subtitle_streams(data, pgc, widescreen):
    found = set()
    for slot in range(min(32, U16.unpack_from(data, 596)[0])):
        control = pgc + 28 + slot * 4
        if not data[control] & 0x80:
            continue
        stream_id = 0x20 + (data[control + int(widescreen)] & 31)
        if stream_id in found:
            continue
        found.add(stream_id)
        offset = 598 + slot * 6
        purpose = data[offset + 5]
        yield Subtitle(stream_id, language(data, offset + 2, data[offset] & 3),
                       SUBTITLE_PURPOSE.get(purpose, ""), purpose == 9, 5 <= purpose <= 7)


def title_record(data, number, title_set, title_index, angles):
    parts, count, end = table(data, 200, 4)
    if not 1 <= title_index <= count:
        raise ValueError("A DVD title index is invalid.")
    start = parts + U32.unpack_from(data, parts + 8 + (title_index - 1) * 4)[0]
    stop = parts + U32.unpack_from(data, parts + 8 + title_index * 4)[0] if title_index < count else end
    if not parts + 8 + count * 4 <= start < stop <= end or (stop - start) % PROGRAM.size:
        raise ValueError("A DVD chapter table is invalid.")
    programs = {}
    for chain, program in PROGRAM.iter_unpack(data[start:stop]):
        programs.setdefault(chain, []).append(program)

    chains, count, end = table(data, 204, 8)
    cells, chapters = [], set()
    duration = 0
    first_chain = None
    for chain, entries in programs.items():
        if not 1 <= chain <= count:
            continue
        pgc = chains + U32.unpack_from(data, chains + 12 + (chain - 1) * 8)[0]
        if not chains + 8 + count * 8 <= pgc <= end - 236:
            raise ValueError("A DVD program chain is invalid.")
        if first_chain is None:
            first_chain = pgc
        program_count, cell_count = data[pgc + 2:pgc + 4]
        program_map = pgc + U16.unpack_from(data, pgc + 230)[0]
        playback = pgc + U16.unpack_from(data, pgc + 232)[0]
        if not (pgc + 236 <= program_map <= end - program_count and
                pgc + 236 <= playback <= end - cell_count * 24):
            raise ValueError("A DVD cell or program table is incomplete.")
        starts = {}
        for cell in range(cell_count):
            offset = playback + cell * 24
            flags = data[offset]
            if (flags >> 4) & 3 == 1 and flags >> 6 in (2, 3):
                continue
            runtime = playback_ticks(data, offset + 4)
            first = U32.unpack_from(data, offset + 8)[0]
            last = U32.unpack_from(data, offset + 20)[0]
            if last < first:
                raise ValueError("A DVD cell has an invalid sector range.")
            starts[cell + 1] = duration
            cells.append(Cell(first, last, runtime / TICKS_PER_SECOND))
            duration += runtime
        for program in entries:
            if 1 <= program <= program_count:
                chapter_start = starts.get(data[program_map + program - 1])
                if chapter_start is not None:
                    chapters.add(chapter_start)
    if not cells:
        raise ValueError("The DVD title contains no playback cells.")

    flags = U16.unpack_from(data, 512)[0]
    pal = (flags >> 12) & 3 == 1
    widescreen = (flags >> 10) & 3 == 3
    size = (flags >> 3) & 7
    height = (576 if pal else 480) // (2 if size == 3 else 1)
    video = Video(pal, widescreen, {1: 704, 2: 352, 3: 352}.get(size, 720), height)
    return Title(number, title_set, max(1, angles), duration / TICKS_PER_SECOND,
                 tuple(tick / TICKS_PER_SECOND for tick in sorted(chapters)), tuple(cells),
                 tuple(audio_streams(data, first_chain)), tuple(subtitle_streams(data, first_chain, widescreen)),
                 video, tuple(U32.unpack_from(data, first_chain + 164 + i * 4)[0] for i in range(16)))


def read_ifo(read_file, name, signature):
    data = read_file(name)
    if not data.startswith(signature) or not 256 <= len(data) <= MAX_IFO_BYTES:
        raise ValueError(f"{name} is not a valid DVD navigation file.")
    return data


def open_folder(source):
    source = Path(source)
    if source.suffix.lower() == ".ifo" and source.is_file():
        source = source.parent
    if not source.is_dir():
        raise ValueError("Choose a DVD folder or an IFO file inside it.")
    members = {path.name.upper(): path for path in source.iterdir()}
    if "VIDEO_TS.IFO" not in members:
        source = members.get("VIDEO_TS")
        if source is None or not source.is_dir():
            raise ValueError("The selected folder does not contain VIDEO_TS.IFO.")
        members = {path.name.upper(): path for path in source.iterdir()}
    if "VIDEO_TS.IFO" not in members:
        raise ValueError("The selected folder does not contain VIDEO_TS.IFO.")

    def read_file(name):
        if name not in members:
            raise ValueError(f"{name} is missing.")
        with members[name].open("rb") as stream:
            return stream.read(MAX_IFO_BYTES + 1)

    return Disc(source, read_titles(read_file))


def open_image(source, *, device=None):
    from dvd_volume import open_image as open_volume

    volume = open_volume(source, device=device)
    with volume.open() as stream:
        def read_file(name):
            if name not in volume.files:
                raise ValueError(f"{name} is missing.")
            member = volume.files[name]
            return member.read(stream, 0, min(member.size, MAX_IFO_BYTES + 1))

        return Disc(volume.path, read_titles(read_file), volume)


def read_titles(read_file):
    manager = read_ifo(read_file, "VIDEO_TS.IFO", b"DVDVIDEO-VMG")
    start, count, _ = table(manager, 196, 12)
    titles, sets, errors = [], {}, []
    for index in range(count):
        offset = start + 8 + index * 12
        title_set, title_index = manager[offset + 6:offset + 8]
        try:
            if title_set not in sets:
                name = f"VTS_{title_set:02d}_0.IFO"
                sets[title_set] = read_ifo(read_file, name, b"DVDVIDEO-VTS")
            titles.append(title_record(sets[title_set], index + 1, title_set, title_index, manager[offset + 1]))
        except (OSError, ValueError, StructError) as exc:
            errors.append(str(exc))
    if not titles:
        raise ValueError(errors[0] if errors else "The DVD contains no playable titles.")
    return tuple(titles)
