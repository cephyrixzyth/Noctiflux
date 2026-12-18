"""Read optical drives through the Windows storage and CD-ROM APIs."""

from contextlib import contextmanager
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from hashlib import sha256
import msvcrt
import os
from pathlib import Path
import re
from struct import Struct

from disc_audio import AUDIO_SECTOR, Track
from disc_mounts import AudioDisc, copy_sector_pcm
from dvd_volume import AlignedReader, OpticalDevice, detect_device


kernel = ctypes.WinDLL('kernel32', use_last_error=True)


def api(name, returns, arguments):
    method = getattr(kernel, name)
    method.restype = returns
    method.argtypes = arguments
    return method


DWORD_PTR = ctypes.POINTER(wintypes.DWORD)
get_drives = api('GetLogicalDrives', wintypes.DWORD, [])
get_drive_type = api('GetDriveTypeW', wintypes.UINT, [wintypes.LPCWSTR])
create_file = api('CreateFileW', wintypes.HANDLE, [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                  wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE])
close_handle = api('CloseHandle', wintypes.BOOL, [wintypes.HANDLE])
device_ioctl = api('DeviceIoControl', wintypes.BOOL, [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID,
                   wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, DWORD_PTR, wintypes.LPVOID])
get_volume_information = api('GetVolumeInformationW', wintypes.BOOL,
                             [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD, DWORD_PTR,
                              DWORD_PTR, DWORD_PTR, wintypes.LPWSTR, wintypes.DWORD])

DRIVE_CDROM = 5
GENERIC_READ = 0x80000000
FILE_READ_ATTRIBUTES = 0x80
FILE_SHARE_ALL = 7
OPEN_EXISTING = 3
INVALID_HANDLE = ctypes.c_void_p(-1).value
NO_MEDIA_ERRORS = {21, 1112}
GET_GEOMETRY_EX = 0x24050
READ_TOC_EX = 0x24054
READ_TOC_LEGACY = 0x24000
READ_CDDA = 0x2403E
CHECK_VERIFY = 0x2D0800
ALLOW_EXTENDED_VOLUME_READ = 0x90083
CDDA = 2
RAW_READ = Struct('<qII')


def drive_handle(path, access):
    root = str(path)
    if not re.fullmatch(r'[A-Za-z]:\\', root) or get_drive_type(root) != DRIVE_CDROM:
        raise ValueError('Select a Windows optical drive.')
    handle = create_file('\\\\.\\' + root[:2], access, FILE_SHARE_ALL, None, OPEN_EXISTING, 0, None)
    if handle == INVALID_HANDLE:
        raise ctypes.WinError(ctypes.get_last_error())
    return handle


@contextmanager
def open_drive(path, access=GENERIC_READ):
    handle = drive_handle(path, access)
    try:
        yield handle
    finally:
        close_handle(handle)


def query(handle, code, length, request=b''):
    result = ctypes.create_string_buffer(length) if length else None
    count = wintypes.DWORD()
    source = ctypes.create_string_buffer(request) if request else None
    if not device_ioctl(handle, code, source, len(request), result, length, ctypes.byref(count), None):
        raise ctypes.WinError(ctypes.get_last_error())
    return result.raw[:count.value] if result is not None else b''


def volume_info(path):
    name = ctypes.create_unicode_buffer(256)
    serial = wintypes.DWORD()
    if get_volume_information(str(path), name, len(name), ctypes.byref(serial), None, None, None, 0):
        return name.value, serial.value, 0
    return '', None, ctypes.get_last_error()


def media_counter(path):
    with open_drive(path, FILE_READ_ATTRIBUTES) as handle:
        data = query(handle, CHECK_VERIFY, 4)
    return int.from_bytes(data, 'little') if len(data) == 4 else None


def toc_bytes(handle):
    try:
        return query(handle, READ_TOC_EX, 804, bytes(4))
    except OSError as error:
        if error.winerror not in {1, 50, 87}:
            raise
        legacy = bytearray(query(handle, READ_TOC_LEGACY, 804))
        for offset in range(4, len(legacy) - 7, 8):
            minute, second, frame = legacy[offset + 5:offset + 8]
            sector = (minute * 60 + second) * 75 + frame - 150
            legacy[offset + 4:offset + 8] = sector.to_bytes(4, 'big', signed=True)
        return bytes(legacy)


def parse_toc(data):
    if len(data) < 12:
        raise ValueError('The audio CD has an incomplete table of contents.')
    limit = min(len(data), int.from_bytes(data[:2], 'big') + 2)
    first, last = data[2:4]
    if not 1 <= first <= last <= 99 or limit < 4 + (last-first+2)*8:
        raise ValueError('The audio CD has an invalid track range.')
    rows = {}
    for offset in range(4, limit-7, 8):
        _, control, number, _, *address = data[offset:offset+8]
        rows[number] = int.from_bytes(address, 'big'), not bool(control & 4)
    if any(number not in rows for number in (*range(first,last+1), 0xAA)):
        raise ValueError('The audio CD has an incomplete track layout.')
    lead_out = rows[0xAA][0]
    tracks = []
    for number in range(first,last+1):
        start,audio = rows[number]
        stop,next_audio = rows[number+1 if number < last else 0xAA]
        if not 0 <= start < stop <= 450_000:
            raise ValueError('The audio CD has an invalid track layout.')
        if audio and number < last and not next_audio and stop-start > 11400:
            stop -= 11400
        tracks.append(Track(number,start,stop,audio,f'Track {number:02d}',''))
    return tuple(tracks),lead_out


@dataclass(frozen=True)
class WindowsDevice(OpticalDevice):
    @contextmanager
    def open(self):
        handle = drive_handle(self.path, GENERIC_READ)
        try:
            try:
                query(handle, ALLOW_EXTENDED_VOLUME_READ, 0)
            except OSError:
                pass
            fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        except BaseException:
            close_handle(handle)
            raise
        with os.fdopen(fd, 'rb', buffering=0) as source:
            yield AlignedReader(source, self.block_size)



@dataclass(frozen=True)
class Drive:
    path: Path
    label: str
    kind: str
    stamp: tuple = ()
    device: object = None

    def present(self):
        try:
            return bool(self.stamp) and stamp_for(self.path, self.kind) == self.stamp
        except (OSError, ValueError):
            return False


def stamp_for(path, kind, toc=None):
    generation = media_counter(path)
    if kind == 'Audio CD':
        if toc is None:
            with open_drive(path) as handle:
                toc = toc_bytes(handle)
        return generation, sha256(toc).hexdigest()
    _, serial, _ = volume_info(path)
    return generation, serial


def geometry(path, handle):
    data = query(handle, GET_GEOMETRY_EX, 128)
    if len(data) < 32:
        return None
    block,size = Struct('<Iq').unpack_from(data,20)
    if 512 <= block <= 65536 and block & (block-1) == 0 and size >= 32768 and size % block == 0:
        return WindowsDevice(path,size,block)
    return None


def media(path):
    label = path.drive
    device = None
    try:
        counter = media_counter(path)
        name,serial,_ = volume_info(path)
        label = f'{name} ({label})' if name else label
        if (path/'BDMV').is_dir():
            return Drive(path,label,'Blu-ray',(counter,serial))
        try:
            with open_drive(path) as handle:
                if (path/'VIDEO_TS').is_dir():
                    device = geometry(path,handle)
                else:
                    toc = toc_bytes(handle)
                    tracks, _ = parse_toc(toc)
                    if any(track.audio for track in tracks):
                        return Drive(path,label,'Audio CD',(counter,sha256(toc).hexdigest()))
                    device = geometry(path,handle)
        except (OSError,ValueError):
            if not (path/'VIDEO_TS').is_dir():
                raise
        kind = 'DVD' if (path/'VIDEO_TS').is_dir() else detect_device(device) if device else 'Data disc'
        return Drive(path,label,kind,(counter,serial),device)
    except PermissionError:
        _, _, problem = volume_info(path)
        return Drive(path,label,'No disc' if problem in NO_MEDIA_ERRORS else 'Permission denied')
    except OSError as error:
        return Drive(path,label,'No disc' if error.winerror in NO_MEDIA_ERRORS else 'Unreadable disc')
    except ValueError:
        return Drive(path,label,'Unreadable disc')


def drives():
    mask = get_drives()
    paths = (Path(chr(65+index) + ':\\') for index in range(26) if mask & (1 << index))
    return tuple(media(path) for path in paths if get_drive_type(str(path)) == DRIVE_CDROM)


def require_media(drive, handle):
    toc = toc_bytes(handle)
    if stamp_for(drive.path,'Audio CD',toc) != drive.stamp:
        raise ValueError('The audio CD has been removed or replaced.')
    return toc


def read_sectors(handle, sector, count):
    length = count * AUDIO_SECTOR
    data = query(handle, READ_CDDA, length, RAW_READ.pack(sector * 2048, count, CDDA))
    if len(data) != length:
        raise OSError('The drive returned an incomplete CD audio sector.')
    return data


class WindowsAudioDisc(AudioDisc):
    def copy_pcm(self, track, write, check=lambda: None):
        if track not in self.tracks or not track.audio:
            raise ValueError('Choose an audio track from this CD.')
        with open_drive(self.mount.path) as handle:
            return copy_sector_pcm(track, lambda sector,count: read_sectors(handle,sector,count),
                                   write, check, lambda: require_media(self.mount,handle))


def open_audio(drive):
    with open_drive(drive.path) as handle:
        tracks, lead_out = parse_toc(require_media(drive, handle))
    if not any(track.audio for track in tracks):
        raise ValueError('This disc has no audio tracks.')
    return WindowsAudioDisc(drive, tracks, lead_out)
