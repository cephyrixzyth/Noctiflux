"""Read optical media through the Linux CD-ROM interface."""

from contextlib import contextmanager
import ctypes
from dataclasses import dataclass
import errno
import fcntl
from functools import lru_cache
import os
from pathlib import Path
import re
import stat
from struct import Struct
import sys

from disc_audio import AUDIO_SECTOR, Track
from disc_mounts import AudioDisc, copy_sector_pcm
from dvd_volume import OpticalDevice, detect_device


READ_TOC_HEADER = 0x5305
READ_TOC_ENTRY = 0x5306
READ_AUDIO = 0x530E
DRIVE_STATUS = 0x5326
DISC_STATUS = 0x5327
TIMED_MEDIA_CHANGE = 0x5396
CURRENT_SLOT = (1 << 31) - 1
DISC_READY = 4
AUDIO_TYPES = {100, 105}
FORMAT_LBA = 1
DATA_TRACK = 4
LEAD_OUT = 0xAA
EXTRA_SESSION_SECTORS = 11400
TOC_ENTRY = Struct('@BBBxiB3x')
MEDIA_TIMESTAMP = Struct('@qQ')
BLOCK_DEVICES = Path('/sys/class/block')


class ReadAudio(ctypes.Structure):
    _fields_ = [('sector', ctypes.c_int), ('format', ctypes.c_ubyte),
                ('frames', ctypes.c_int), ('buffer', ctypes.c_void_p)]


@dataclass(frozen=True)
class Drive:
    path: Path
    label: str
    kind: str
    stamp: tuple = ()
    device: object = None

    def present(self):
        if not self.stamp:
            return False
        try:
            with open_drive(self.path) as fd:
                return current_media(self.path, fd) == self.stamp
        except (OSError, ValueError):
            return False


@contextmanager
def open_drive(path):
    if path.parent != Path('/dev') or not re.fullmatch(r'sr[0-9]+', path.name):
        raise ValueError('Select a Linux optical device.')
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    try:
        if not stat.S_ISBLK(os.fstat(fd).st_mode):
            raise ValueError('The optical drive is no longer available.')
        yield fd
    finally:
        os.close(fd)


@lru_cache(maxsize=1)
def boot_id():
    return Path('/proc/sys/kernel/random/boot_id').read_text().strip()


def current_media(path, fd):
    if fcntl.ioctl(fd, DRIVE_STATUS, CURRENT_SLOT) != DISC_READY:
        return ()
    timestamp = bytearray(MEDIA_TIMESTAMP.size)
    try:
        fcntl.ioctl(fd, TIMED_MEDIA_CHANGE, timestamp)
        changed_at, _ = MEDIA_TIMESTAMP.unpack(timestamp)
    except OSError:
        changed_at = None
    try:
        disk_sequence = int((BLOCK_DEVICES / path.name / 'diskseq').read_text())
    except (OSError, ValueError):
        disk_sequence = None
    if changed_at is None and disk_sequence is None:
        raise OSError(errno.ENOTSUP, 'The optical driver does not report media changes.')
    return boot_id(), os.fstat(fd).st_ino, changed_at, disk_sequence


def raw_device(path):
    node = BLOCK_DEVICES / path.name
    size = int((node / 'size').read_text()) * 512
    block = int((node / 'queue' / 'logical_block_size').read_text())
    if not (512 <= block <= 65536 and block & (block - 1) == 0 and size >= 32768 and size % block == 0):
        raise ValueError('The optical drive did not report a readable disc size.')
    return OpticalDevice(path, size, block)


@lru_cache(maxsize=24)
def classify_device(device, stamp):
    return detect_device(device)


def media(path, label):
    try:
        with open_drive(path) as fd:
            stamp = current_media(path, fd)
            if not stamp:
                return Drive(path, label, 'No disc')
            if fcntl.ioctl(fd, DISC_STATUS) in AUDIO_TYPES:
                return Drive(path, label, 'Audio CD', stamp)
        device = raw_device(path)
        return Drive(path, label, classify_device(device, stamp), stamp, device)
    except PermissionError:
        return Drive(path, label, 'Permission denied')
    except (OSError, ValueError):
        return Drive(path, label, 'Unreadable disc')


def drives():
    found = []
    for device in sorted(Path('/dev').glob('sr*')):
        if not re.fullmatch(r'sr[0-9]+', device.name):
            continue
        try:
            model = (BLOCK_DEVICES / device.name / 'device' / 'model').read_text().strip()
        except OSError:
            model = ''
        label = f'{model} ({device.name})' if model else device.name
        found.append(media(device, label))
    return tuple(found)


def toc_entry(fd, number):
    buffer = bytearray(TOC_ENTRY.pack(number, 0, FORMAT_LBA, 0, 0))
    fcntl.ioctl(fd, READ_TOC_ENTRY, buffer)
    _, control, _, address, _ = TOC_ENTRY.unpack(buffer)
    if sys.byteorder == 'little':
        control >>= 4
    return address, not bool(control & DATA_TRACK)


def read_toc(fd):
    header = bytearray(2)
    fcntl.ioctl(fd, READ_TOC_HEADER, header)
    first, last = header
    if not 1 <= first <= last <= 99:
        raise ValueError('The audio CD has an invalid track range.')
    entries = [toc_entry(fd, number) for number in range(first, last+1)]
    lead_out, _ = toc_entry(fd, LEAD_OUT)
    ends = [entry[0] for entry in entries[1:]] + [lead_out]
    tracks = []
    for index, ((start, audio), stop) in enumerate(zip(entries, ends)):
        if not 0 <= start < stop <= 450_000:
            raise ValueError('The audio CD has an invalid track layout.')
        if audio and index+1 < len(entries) and not entries[index+1][1]:
            audio_end = stop - EXTRA_SESSION_SECTORS
            if audio_end > start:
                stop = audio_end
        number = first + index
        tracks.append(Track(number, start, stop, audio, f'Track {number:02d}', ''))
    if not any(track.audio for track in tracks):
        raise ValueError('This disc has no audio tracks.')
    return tuple(tracks), lead_out


def require_media(drive, fd):
    if current_media(drive.path, fd) != drive.stamp:
        raise ValueError('The audio CD has been removed or replaced.')


def read_sectors(fd, sector, count):
    pcm = ctypes.create_string_buffer(count * AUDIO_SECTOR)
    request = ReadAudio(sector, FORMAT_LBA, count, ctypes.addressof(pcm))
    fcntl.ioctl(fd, READ_AUDIO, bytearray(bytes(request)))
    return pcm.raw


class LinuxAudioDisc(AudioDisc):
    def copy_pcm(self, track, write, check=lambda: None):
        if track not in self.tracks or not track.audio:
            raise ValueError('Choose an audio track from this CD.')
        with open_drive(self.mount.path) as fd:
            return copy_sector_pcm(track, lambda sector,count: read_sectors(fd,sector,count),
                                   write, check, lambda: require_media(self.mount,fd))



def open_audio(drive):
    with open_drive(drive.path) as fd:
        require_media(drive, fd)
        tracks, lead_out = read_toc(fd)
        require_media(drive, fd)
    return LinuxAudioDisc(drive, tracks, lead_out)
