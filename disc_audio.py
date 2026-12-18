"""Read audio tracks from a local CUE image."""
from array import array
from dataclasses import dataclass
import errno
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import wave


SECTORS_PER_SECOND = 75
SAMPLE_RATE = 44100
SAMPLES_PER_SECTOR = SAMPLE_RATE // SECTORS_PER_SECOND
AUDIO_SECTOR = SAMPLES_PER_SECTOR * 4
FILE_LINE = re.compile(r'FILE\s+(?:"([^"]+)"|(\S+))\s+(\S+)', re.IGNORECASE)
TRACK_LINE = re.compile(r'TRACK\s+(\d{1,2})\s+(\S+)', re.IGNORECASE)
INDEX_LINE = re.compile(r'INDEX\s+01\s+(\d+):(\d\d):(\d\d)', re.IGNORECASE)
DATA_SECTORS = {"MODE1/2048":2048, "MODE2/2048":2048, "MODE2/2336":2336}


@dataclass(frozen=True)
class Segment:
    source: Path
    encoding: str
    start: int
    stop: int
    sector_bytes: int


@dataclass(frozen=True)
class Track:
    number: int
    start: int
    stop: int
    audio: bool
    title: str
    artist: str

    @property
    def bytes(self):
        return (self.stop - self.start) * AUDIO_SECTOR


@dataclass(frozen=True)
class Disc:
    tracks: tuple
    segments: tuple
    title: str
    artist: str

    @property
    def lead_out(self):
        return self.segments[-1].stop

    def copy_pcm(self, track, write, check=lambda: None):
        if track not in self.tracks or not track.audio:
            raise ValueError("Choose an audio track from this disc image.")
        for part in self.segments:
            start = max(track.start, part.start)
            stop = min(track.stop, part.stop)
            if start >= stop:
                continue
            if part.sector_bytes != AUDIO_SECTOR:
                raise ValueError("An audio track overlaps a data-only image file.")
            start -= part.start
            remaining = stop - part.start - start
            with (wave.open(str(part.source), "rb") if part.encoding == "WAVE" else part.source.open("rb")) as stream:
                if part.encoding == "WAVE":
                    stream.setpos(start * SAMPLES_PER_SECTOR)
                else:
                    stream.seek(start * AUDIO_SECTOR)
                while remaining:
                    check()
                    count = min(remaining, 64)
                    data = (stream.readframes(count * SAMPLES_PER_SECTOR) if part.encoding == "WAVE" else
                            stream.read(count * AUDIO_SECTOR))
                    if len(data) != count * AUDIO_SECTOR:
                        raise ValueError("The disc image changed while reading the track.")
                    if part.encoding == "MOTOROLA":
                        samples = array("h")
                        samples.frombytes(data)
                        samples.byteswap()
                        data = samples.tobytes()
                    write(data)
                    remaining -= count
        check()


def image_source(cue, filename):
    filename = filename.replace("\\", "/")
    if filename.startswith("/") or ":" in filename:
        raise ValueError("Choose a cue sheet with image files inside its folder.")
    path = (cue.parent / filename).resolve()
    if not path.is_relative_to(cue.parent):
        raise ValueError("Choose a cue sheet with image files inside its folder.")
    if not path.is_file():
        path = cue.with_suffix(path.suffix).resolve()
        if not path.is_relative_to(cue.parent) or not path.is_file():
            raise ValueError(f"The image file {filename} was not found.")
    return path


def make_segment(path, encoding, start, first_mode):
    sector = DATA_SECTORS.get(first_mode,AUDIO_SECTOR)
    if encoding == "WAVE":
        try:
            with wave.open(str(path),"rb") as source:
                if (source.getnchannels(),source.getsampwidth(),source.getframerate()) != (2,2,SAMPLE_RATE):
                    raise ValueError("A WAVE cue image must use stereo 44.1 kHz, 16-bit PCM.")
                count = source.getnframes() // SAMPLES_PER_SECTOR
        except (EOFError,wave.Error) as exc:
            raise ValueError("The WAVE cue image has invalid PCM data.") from exc
    else:
        count = path.stat().st_size // sector
    if not count:
        raise ValueError("The disc image file contains no complete sectors.")
    return Segment(path,encoding,start,start+count,sector)


def open_cue(path):
    cue = Path(path).resolve(strict=True)
    if cue.suffix.lower()==".bin":
        cue = cue.with_suffix(".cue").resolve(strict=True)
    if cue.suffix.lower() != ".cue":
        raise ValueError("Choose a CUE sheet or its paired BIN file.")
    if cue.stat().st_size > 2*1024*1024:
        raise ValueError("The cue sheet is too large.")
    text = cue.read_bytes()
    try:
        text = text.decode("utf-16" if text.startswith((b"\xff\xfe",b"\xfe\xff")) else "utf-8-sig")
    except UnicodeDecodeError:
        text = text.decode("cp1252",errors="replace")
    tracks, segments = [], []
    source = encoding = current = first_mode = None
    album = artist = ""

    def finish_segment():
        if source is not None:
            part = make_segment(source,encoding,segments[-1].stop if segments else 0,first_mode)
            if current is None or current["index"] is None:
                raise ValueError("Each track must have an INDEX 01.")
            if tracks[-1]["start"] >= part.stop:
                raise ValueError("A track starts beyond its image file.")
            segments.append(part)

    for line in map(str.strip,text.splitlines()):
        if match := FILE_LINE.fullmatch(line):
            finish_segment()
            source = image_source(cue,match[1] or match[2])
            encoding = match[3].upper()
            if encoding not in {"BINARY","MOTOROLA","WAVE"}:
                raise ValueError("Use a BINARY, MOTOROLA or WAVE cue image.")
            if source.suffix.lower() == ".wav":
                encoding = "WAVE"
            first_mode = current = None
        elif match := TRACK_LINE.fullmatch(line):
            if source is None or (current is not None and current["index"] is None):
                raise ValueError("Each track must have an image file and an INDEX 01.")
            number,mode = int(match[1]),match[2].upper()
            if not 1 <= number <= 99 or (tracks and number <= tracks[-1]["number"]):
                raise ValueError("Cue track numbers must be unique and in ascending order.")
            first_mode = first_mode or mode
            current = {"number":number,"audio":mode=="AUDIO","index":None,"title":"","artist":""}
            tracks.append(current)
        elif match := INDEX_LINE.fullmatch(line):
            minutes,seconds,frames = map(int,match.groups())
            if current is None or current["index"] is not None or seconds >= 60 or frames >= 75:
                raise ValueError("The cue sheet has an invalid INDEX 01.")
            index = (minutes*60+seconds)*SECTORS_PER_SECOND+frames
            current["index"] = index
            current["start"] = (segments[-1].stop if segments else 0)+index
            if len(tracks) > 1 and current["start"] <= tracks[-2]["start"]:
                raise ValueError("Cue track starts must be in ascending order.")
        else:
            parts = line.split(maxsplit=1)
            if len(parts)!=2:
                continue
            key, value = parts
            value = value.strip('"')
            if key.upper() == "TITLE":
                if current is None:
                    album = value
                else:
                    current["title"] = value
            elif key.upper() == "PERFORMER":
                if current is None:
                    artist = value
                else:
                    current["artist"] = value
    finish_segment()
    if not tracks:
        raise ValueError("The cue sheet has no tracks.")
    ends = [row["start"] for row in tracks[1:]] + [segments[-1].stop]
    return Disc(tuple(Track(row["number"],row["start"],end,row["audio"],
                           row["title"] or f'Track {row["number"]:02d}',row["artist"] or artist)
                      for row,end in zip(tracks,ends)),tuple(segments),album,artist)


def convert(cue, destination, number, title, start, stop, codec, bitrate, sample_rate, pattern, metadata=None, mount_stamp=None, *, cover=None):
    from local_formulas import MEDIA_JOB, audio, check_cancelled

    if mount_stamp is None:
        disc = open_cue(cue)
    else:
        from disc_mounts import open_audio_source

        disc = open_audio_source(cue, mount_stamp)
    track = next((item for item in disc.tracks if item.number == number and item.audio),None)
    if track is None or (track.start,track.stop) != (start,stop):
        raise ValueError("The selected track changed after it was queued.")
    log, cancelled = MEDIA_JOB.get()
    tags = {"FileName":f"{number:02d} {title}", "Title":title, "Track":number,
            "Album":disc.title,"AlbumArtist":disc.artist,"Artist":track.artist,"ArtistName":track.artist}
    if metadata:
        tags.update(metadata)
    with TemporaryDirectory(prefix="hellfiles-cd-") as temporary:
        work = Path(temporary)
        source = work/"track.wav"
        with wave.open(str(source),"wb") as wav:
            wav.setparams((2,2,SAMPLE_RATE,0,"NONE",""))
            unreadable = disc.copy_pcm(track,wav.writeframesraw,lambda:check_cancelled(cancelled))
            if unreadable and log:
                log(f"Replaced {unreadable} unreadable CD sectors with silence.", "Warning")
        artwork = None
        if cover:
            from disc_metadata import cover_extension

            artwork = work/("cover"+cover_extension(cover))
            artwork.write_bytes(cover)
        return audio(source,destination,codec,bitrate,sample_rate,pattern,tags=tags,cover=artwork)


def publish_image_piece(staged, destination, check):
    try:
        os.link(staged,destination)
        return
    except OSError as error:
        if error.errno not in (errno.EPERM,errno.ENOTSUP,errno.EXDEV,errno.ENOSYS):
            raise
    with staged.open("rb") as source:
        output = destination.open("xb")
        info = os.fstat(output.fileno())
        try:
            with output:
                while data := source.read(1024*1024):
                    check()
                    output.write(data)
                output.flush()
                os.fsync(output.fileno())
        except BaseException:
            try:
                if os.path.samestat(info,destination.lstat()):
                    destination.unlink()
            except FileNotFoundError:
                pass
            raise


def save_image(disc, cue_path, *, check=lambda: None, progress=lambda number: None):
    tracks = [track for track in disc.tracks if track.audio]
    if not tracks:
        raise ValueError("The disc has no audio tracks.")
    cue = Path(cue_path).expanduser().with_suffix(".cue")
    binary = cue.with_suffix(".bin")
    if any(ch in binary.name for ch in '"\\:\r\n'):
        raise ValueError("Choose an image filename without quotation marks, backslashes, or colons.")
    if any(path.exists() or path.is_symlink() for path in (cue,binary)):
        raise FileExistsError("A CUE or BIN file already exists at that location.")
    lines = [f'FILE "{binary.name}" BINARY']
    written_sectors = 0
    with TemporaryDirectory(prefix=".hellfiles-disc-",dir=cue.parent) as temporary:
        stage = Path(temporary)
        staged_binary = stage/"image.bin"
        with staged_binary.open("wb") as output:
            for track in tracks:
                check()
                progress(track.number)
                minutes,within_minute = divmod(written_sectors,60*SECTORS_PER_SECOND)
                seconds,frames = divmod(within_minute,SECTORS_PER_SECOND)
                lines.extend((f"  TRACK {track.number:02d} AUDIO",f"    INDEX 01 {minutes:02d}:{seconds:02d}:{frames:02d}"))
                disc.copy_pcm(track,output.write,check)
                written_sectors += track.stop - track.start
            output.flush()
            os.fsync(output.fileno())
        staged_cue = stage/"image.cue"
        with staged_cue.open("w",encoding="utf-8") as descriptor:
            descriptor.writelines(line+"\n" for line in lines)
            descriptor.flush()
            os.fsync(descriptor.fileno())
        check()
        publish_image_piece(staged_binary,binary,check)
        installed = binary.lstat()
        try:
            check()
            publish_image_piece(staged_cue,cue,check)
        except BaseException:
            try:
                if os.path.samestat(installed,binary.lstat()):
                    binary.unlink()
            except FileNotFoundError:
                pass
            raise
    return cue,binary
