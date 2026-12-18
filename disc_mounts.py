"""Discover mounted optical media and read macOS audio CD tracks."""

from array import array
from dataclasses import dataclass
from pathlib import Path
import plistlib
import re
from struct import Struct
import subprocess
import sys

from disc_audio import AUDIO_SECTOR, Track


CD_LEAD_IN = 150
MAX_TOC_BYTES = 1024 * 1024
PCM_FORMAT = b'\x00\x02'
PCM_44100 = bytes.fromhex('400eac44000000000000')
CHUNK_HEADER = Struct('>4sI')


@dataclass(frozen=True)
class Mount:
    path: Path
    kind: str
    stamp: tuple

    @property
    def label(self):
        return self.path.name

    @property
    def marker(self):
        return self.path / ('.TOC.plist' if self.kind == 'Audio CD'
                            else 'BDMV' if self.kind == 'Blu-ray' else 'VIDEO_TS')

    def present(self):
        try:
            return identify(self.marker) == self.stamp
        except OSError:
            return False


def identify(path):
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_mtime_ns


def mac_media(volumes=Path('/Volumes')):
    try:
        names = sorted(volumes.iterdir(), key=lambda path: path.name.casefold())
    except OSError:
        return ()
    found = []
    for path in names:
        if path.is_symlink():
            continue
        for marker, kind in (('.TOC.plist', 'Audio CD'), ('BDMV', 'Blu-ray'), ('VIDEO_TS', 'DVD')):
            item = path / marker
            try:
                matches = item.is_file() if kind == 'Audio CD' else item.is_dir()
                if matches:
                    found.append(Mount(path, kind, identify(item)))
                    break
            except OSError:
                continue
    return tuple(found)


def supports_native_drives():
    return sys.platform in {'darwin', 'win32'} or sys.platform.startswith('linux')


def mounted_media():
    if sys.platform == 'darwin':
        return mac_media()
    if sys.platform.startswith('linux'):
        from disc_linux import drives

        return drives()
    if sys.platform == 'win32':
        from disc_windows import drives

        return drives()
    return ()


@dataclass(frozen=True)
class AudioDisc:
    mount: Mount
    tracks: tuple
    lead_out: int
    title: str = ''
    artist: str = ''

    def copy_pcm(self, track, write, check=lambda: None):
        if track not in self.tracks or not track.audio:
            raise ValueError('Choose an audio track from this CD.')
        if not self.mount.present():
            raise ValueError('The audio CD has been removed or replaced.')
        for path in sorted(self.mount.path.iterdir()):
            match = re.match(r'^(\d+)', path.stem)
            if path.suffix.lower() == '.aiff' and match and int(match[1]) == track.number:
                break
        else:
            raise ValueError(f'Track {track.number} was not found on the disc.')

        remaining = track.stop - track.start
        unreadable = 0
        with path.open('rb') as stream:
            start, available = aiff_pcm(stream)
            for sector in range(0, remaining, 32):
                check()
                count = min(32, remaining - sector)
                offset = sector * AUDIO_SECTOR
                length = count * AUDIO_SECTOR
                try:
                    stream.seek(start + offset)
                    data = stream.read(min(length, max(0, available - offset)))
                except OSError:
                    if not self.mount.present():
                        raise ValueError('The audio CD has been removed or replaced.') from None
                    blocks = [read_sector(stream, start, available, index)
                              for index in range(sector, sector + count)]
                    unreadable += sum(len(block) < AUDIO_SECTOR for block in blocks)
                    data = b''.join(block[:len(block) - (len(block) % 2)].ljust(AUDIO_SECTOR, b'\0')
                                    for block in blocks)
                missing = length - len(data)
                unreadable += (missing + AUDIO_SECTOR - 1) // AUDIO_SECTOR
                samples = array('h')
                samples.frombytes(data[:len(data) - (len(data) % 2)].ljust(length, b'\0'))
                samples.byteswap()
                write(samples.tobytes())
        check()
        if not self.mount.present():
            raise ValueError('The audio CD has been removed or replaced.')
        return unreadable


def read_sector(stream, start, available, index):
    offset = index * AUDIO_SECTOR
    try:
        stream.seek(start + offset)
        data = stream.read(min(AUDIO_SECTOR, max(0, available - offset)))
    except OSError:
        data = b''
    return data


def aiff_pcm(stream):
    header = stream.read(12)
    if len(header) != 12 or header[:4] != b'FORM' or header[8:] not in (b'AIFF', b'AIFC'):
        raise ValueError('The track is not an AIFF audio file.')
    limit = int.from_bytes(header[4:8], 'big') + 8
    valid_format = False
    while stream.tell() + 8 <= limit:
        chunk = stream.read(8)
        if len(chunk) != 8:
            break
        name, size = CHUNK_HEADER.unpack(chunk)
        start = stream.tell()
        end = start + size
        if end > limit:
            break
        if name == b'COMM' and size >= 18:
            fmt = stream.read(min(size, 22))
            valid_format = (len(fmt) >= 18 and fmt[:2] == PCM_FORMAT and fmt[6:8] == b'\0\x10'
                            and fmt[8:18] == PCM_44100
                            and (header[8:] == b'AIFF' or fmt[18:22] == b'NONE'))
        elif name == b'SSND' and size >= 8 and valid_format:
            offset = stream.read(8)
            skip = int.from_bytes(offset[:4], 'big')
            if len(offset) == 8 and skip <= size - 8:
                return start + 8 + skip, size - 8 - skip
        stream.seek(end + (size & 1))
    raise ValueError('The track has no supported stereo CD audio data.')


def open_audio(mount):
    if sys.platform.startswith('linux'):
        from disc_linux import open_audio as load_linux_audio

        return load_linux_audio(mount)
    if sys.platform == 'win32':
        from disc_windows import open_audio as load_windows_audio

        return load_windows_audio(mount)
    return open_mac_audio(mount)


def open_mac_audio(mount):
    if mount.kind != 'Audio CD' or not mount.present():
        raise ValueError('The audio CD has been removed or replaced.')
    try:
        with mount.marker.open('rb') as source:
            data = source.read(MAX_TOC_BYTES + 1)
        if len(data) > MAX_TOC_BYTES:
            raise ValueError('The disc table of contents is too large.')
        session = plistlib.loads(data)['Sessions'][0]
        lead_out = int(session['Leadout Block']) - CD_LEAD_IN
        entries = sorted((int(track['Point']), int(track['Start Block']) - CD_LEAD_IN, not track.get('Data', False))
                         for track in session['Track Array'])
        ends = [row[1] for row in entries[1:]] + [lead_out]
        if (not entries or len({row[0] for row in entries}) != len(entries)
                or any(not 1 <= n <= 99 or not 0 <= start < end <= 450_000
                       for (n, start, _), end in zip(entries, ends))):
            raise ValueError('The disc has an invalid track layout.')
    except (KeyError, IndexError, OverflowError, TypeError, ValueError, plistlib.InvalidFileException) as exc:
        raise ValueError('The disc table of contents could not be read.') from exc
    tracks = tuple(Track(number, start, stop, audio, f'Track {number:02d}', '')
                   for (number, start, audio), stop in zip(entries, ends))
    if not any(track.audio for track in tracks):
        raise ValueError('This disc has no audio tracks.')
    return AudioDisc(mount, tracks, lead_out)


def open_audio_source(source, stamp):
    path = Path(source)
    if sys.platform.startswith('linux'):
        from disc_linux import Drive

        return open_audio(Drive(path, path.name, 'Audio CD', tuple(stamp)))
    if sys.platform == 'win32':
        from disc_windows import Drive

        return open_audio(Drive(path, path.drive, 'Audio CD', tuple(stamp)))
    return open_mac_audio(Mount(path, 'Audio CD', tuple(stamp)))


def mac_dvd_device(mount):
    from dvd_volume import OpticalDevice

    if not mount.present():
        return None
    try:
        data = subprocess.check_output(['/usr/sbin/diskutil', 'info', '-plist', str(mount.path)],
                                       stderr=subprocess.DEVNULL, timeout=8)
        info = plistlib.loads(data)
        device = info.get('DeviceNode', '')
        size, block = info.get('Size', 0), info.get('DeviceBlockSize', 0)
        if not (info.get('MountPoint') == str(mount.path)
                and re.fullmatch(r'/dev/disk[0-9]+(?:s[0-9]+)*', device)
                and isinstance(size, int) and isinstance(block, int)
                and 512 <= block <= 65536 and block & (block - 1) == 0
                and size >= 32768 and size % block == 0):
            return None
        path = Path(device.replace('/dev/disk', '/dev/rdisk', 1))
        return OpticalDevice(path, size, block) if mount.present() else None
    except (OSError, TypeError, ValueError, plistlib.InvalidFileException, subprocess.SubprocessError):
        return None


def open_dvd(mount):
    from dataclasses import replace
    import disc_dvd

    if mount.kind != 'DVD' or not mount.present():
        raise ValueError('The DVD has been removed or replaced.')
    if sys.platform.startswith('linux'):
        return replace(disc_dvd.open_image(mount.path, device=mount.device), source_present=mount.present)
    device = mount.device if sys.platform == 'win32' else mac_dvd_device(mount)
    if device is not None:
        try:
            disc = disc_dvd.open_image(mount.path, device=device)
        except (OSError, ValueError):
            disc = disc_dvd.open_folder(mount.path)
    else:
        disc = disc_dvd.open_folder(mount.path)
    if not mount.present():
        raise ValueError('The DVD has been removed or replaced.')
    return replace(disc, source_present=mount.present)


def copy_sector_pcm(track, read, write, check, require):
    missing = 0
    require()
    for sector in range(track.start, track.stop, 16):
        check()
        count = min(16, track.stop - sector)
        try:
            pcm = read(sector, count)
        except OSError:
            require()
            pieces = []
            for index in range(sector, sector + count):
                check()
                try:
                    pieces.append(read(index, 1))
                except OSError:
                    missing += 1
                    pieces.append(bytes(AUDIO_SECTOR))
            pcm = b''.join(pieces)
        write(pcm)
    check()
    require()
    return missing
