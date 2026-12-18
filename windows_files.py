"""Windows handles that open local files without traversing reparse points."""

import ctypes
from contextlib import contextmanager
from ctypes import wintypes
import errno
import msvcrt
import os
import stat


FILE_READ_ATTRIBUTES = 0x80
FILE_WRITE_ATTRIBUTES = 0x100
FILE_APPEND_DATA = 0x04
DELETE_ACCESS = 0x00010000
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_READ = 0x01
FILE_SHARE_READ_WRITE = 0x03
FILE_SHARE_DELETE = 0x04
CREATE_NEW = 1
OPEN_EXISTING = 3
OPEN_ALWAYS = 4
FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
FILE_FLAG_DELETE_ON_CLOSE = 0x04000000
FILE_SQOS_ANONYMOUS = 0x00100000
FILE_TYPE_DISK = 1
FILE_ATTRIBUTE_TAG_INFO = 9
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

kernel = ctypes.WinDLL("kernel32", use_last_error=True)
create_file = kernel.CreateFileW
create_file.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
create_file.restype = wintypes.HANDLE
reopen_file = kernel.ReOpenFile
reopen_file.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD)
reopen_file.restype = wintypes.HANDLE
close_handle = kernel.CloseHandle
close_handle.argtypes = (wintypes.HANDLE,)
close_handle.restype = wintypes.BOOL
get_file_type = kernel.GetFileType
get_file_type.argtypes = (wintypes.HANDLE,)
get_file_type.restype = wintypes.DWORD
information = kernel.GetFileInformationByHandleEx
information.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
information.restype = wintypes.BOOL
set_information = kernel.SetFileInformationByHandle
set_information.argtypes = information.argtypes
set_information.restype = wintypes.BOOL
move_file = kernel.MoveFileExW
move_file.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD)
move_file.restype = wintypes.BOOL
set_file_time = kernel.SetFileTime
time_pointer = ctypes.POINTER(wintypes.FILETIME)
set_file_time.argtypes = (wintypes.HANDLE, time_pointer, time_pointer, time_pointer)
set_file_time.restype = wintypes.BOOL


class RenameInfo(ctypes.Structure):
    _fields_ = (("replace", wintypes.BOOL), ("directory", wintypes.HANDLE),
                ("length", wintypes.DWORD), ("name", wintypes.WCHAR))


class Overlapped(ctypes.Structure):
    _fields_ = (("internal", ctypes.c_size_t), ("internal_high", ctypes.c_size_t),
                ("offset", wintypes.DWORD), ("offset_high", wintypes.DWORD),
                ("event", wintypes.HANDLE))


lock_file = kernel.LockFileEx
lock_file.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                      wintypes.DWORD, ctypes.POINTER(Overlapped))
lock_file.restype = wintypes.BOOL


def extended_path(path):
    """Use the Win32 long-path form for a validated, absolute local path."""
    name = os.fspath(path)
    if name.startswith(("\\\\?\\", "\\\\.\\")):
        return name
    if not os.path.isabs(name) or not os.path.splitdrive(name)[0]:
        return name
    name = os.path.normpath(name)
    return ("\\\\?\\UNC\\" + name[2:]) if name.startswith("\\\\") else ("\\\\?\\" + name)


def canonical_path(path):
    """Resolve an existing path and return its usual drive or UNC spelling."""
    name = os.path.realpath(extended_path(path), strict=True)
    if name.startswith("\\\\?\\UNC\\"):
        return "\\\\" + name[8:]
    return name.removeprefix("\\\\?\\")


def open_handle(path, access, disposition, *, directory, share=FILE_SHARE_READ_WRITE, options=0, security=None,
                reparse_tag=None):
    flags = FILE_FLAG_OPEN_REPARSE_POINT | FILE_SQOS_ANONYMOUS | options
    if directory:
        flags |= FILE_FLAG_BACKUP_SEMANTICS
    # Omit delete sharing so the opened directory cannot be renamed during the child open.
    handle = create_file(extended_path(path), access, share, security, disposition, flags, None)
    if handle == INVALID_HANDLE_VALUE:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if get_file_type(handle) != FILE_TYPE_DISK:
            raise OSError(errno.EINVAL, "Expected a disk file", path)
        attributes = (wintypes.DWORD * 2)()
        if not information(handle, FILE_ATTRIBUTE_TAG_INFO, attributes, ctypes.sizeof(attributes)):
            raise ctypes.WinError(ctypes.get_last_error())
        if (bool(attributes[0] & stat.FILE_ATTRIBUTE_REPARSE_POINT) != (reparse_tag is not None)
                or (reparse_tag is not None and attributes[1] != reparse_tag)
                or bool(attributes[0] & stat.FILE_ATTRIBUTE_DIRECTORY) != directory):
            raise OSError(errno.EINVAL, "Expected a local file or directory of the requested type", path)
        return handle
    except BaseException:
        close_handle(handle)
        raise


@contextmanager
def hold_directory(path):
    handle = open_handle(path, FILE_READ_ATTRIBUTES, OPEN_EXISTING, directory=True)
    try:
        yield
    finally:
        close_handle(handle)


@contextmanager
def mutable_directory(path):
    handle = open_handle(path, FILE_READ_ATTRIBUTES | DELETE_ACCESS, OPEN_EXISTING, directory=True)
    try:
        yield handle
    finally:
        close_handle(handle)


def open_regular(path, *, append=False, exclusive_writer=False, delete=False):
    access = FILE_APPEND_DATA | FILE_READ_ATTRIBUTES if append else GENERIC_READ
    if delete:
        access |= DELETE_ACCESS
    share = FILE_SHARE_READ if exclusive_writer or delete else FILE_SHARE_READ_WRITE
    handle = open_handle(path, access, OPEN_ALWAYS if append else OPEN_EXISTING, directory=False, share=share)
    return descriptor(handle, os.O_APPEND if append else os.O_RDONLY)


def descriptor(handle, flags):
    try:
        return msvcrt.open_osfhandle(handle, flags | os.O_NOINHERIT | os.O_BINARY)
    except BaseException:
        close_handle(handle)
        raise


def lock_exclusive(fd):
    # The exclusive lock covers byte zero even when the lock file is empty.
    # Closing its handle releases the lock.
    if not lock_file(msvcrt.get_osfhandle(fd), 2, 0, 1, 0, ctypes.byref(Overlapped())):
        raise ctypes.WinError(ctypes.get_last_error())


def replace_receipt(source, destination):
    move_write_through(source, destination, replace=True)


def move_write_through(source, destination, *, replace=False):
    flags = 8 | (1 if replace else 0)  # MOVEFILE_WRITE_THROUGH, MOVEFILE_REPLACE_EXISTING.
    if not move_file(extended_path(source), extended_path(destination), flags):
        raise ctypes.WinError(ctypes.get_last_error())


def rename_open_file(fd, destination, *, replace=False):
    rename_handle(msvcrt.get_osfhandle(fd), destination, replace=replace)


def rename_handle(handle, destination, *, replace=False):
    name = extended_path(destination)
    encoded = name.encode("utf-16-le")
    size = RenameInfo.name.offset + len(encoded) + ctypes.sizeof(wintypes.WCHAR)
    buffer = ctypes.create_string_buffer(max(ctypes.sizeof(RenameInfo), size))
    info = RenameInfo.from_buffer(buffer)
    info.replace = replace
    info.length = len(encoded)
    ctypes.memmove(ctypes.addressof(buffer) + RenameInfo.name.offset, encoded, len(encoded))
    if not set_information(handle, 3, buffer, len(buffer)):
        error = ctypes.get_last_error()
        if error in (80, 183) or (error == 5 and os.path.lexists(name)):
            raise FileExistsError(errno.EEXIST, "Destination already exists", destination)
        raise ctypes.WinError(error)


def remove_open_file(fd):
    mark_for_removal(msvcrt.get_osfhandle(fd))


def mark_for_removal(handle):
    delete = wintypes.BOOL(True)
    if not set_information(handle, 4, ctypes.byref(delete), ctypes.sizeof(delete)):
        raise ctypes.WinError(ctypes.get_last_error())


def remove_directory(path, *, recursive=False):
    with mutable_directory(path) as handle:
        if recursive:
            with os.scandir(extended_path(path)) as entries:
                for entry in entries:
                    flags = os.lstat(entry.path).st_file_attributes
                    if not flags & stat.FILE_ATTRIBUTE_DIRECTORY:
                        os.unlink(entry.path)
                    elif flags & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                        os.rmdir(entry.path)
                    else:
                        remove_directory(entry.path, recursive=True)
        mark_for_removal(handle)


def update_file_time(path, nanoseconds, *, creation=False, directory=False, create=False):
    ticks = nanoseconds // 100 + 116_444_736_000_000_000
    if not 0 <= ticks < 1 << 63:
        raise ValueError("Timestamp is outside the Windows FILETIME range")
    timestamp = wintypes.FILETIME(ticks & 0xffffffff, ticks >> 32)
    value = ctypes.byref(timestamp)
    handle = open_handle(path, FILE_WRITE_ATTRIBUTES, OPEN_ALWAYS if create else OPEN_EXISTING,
                         directory=directory)
    try:
        if not set_file_time(handle, value if creation else None, None, None if creation else value):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        close_handle(handle)


def allocate_file(fd, length):
    allocation = ctypes.c_longlong(length)
    if not set_information(msvcrt.get_osfhandle(fd), 5, ctypes.byref(allocation), ctypes.sizeof(allocation)):
        error = ctypes.get_last_error()
        if error in (87, 112, 223):
            raise ctypes.WinError(error)


def reopen_with_delete_on_close(fd, access, share, options):
    handle = reopen_file(msvcrt.get_osfhandle(fd), access, share, options | FILE_FLAG_DELETE_ON_CLOSE)
    if handle == INVALID_HANDLE_VALUE:
        raise ctypes.WinError(ctypes.get_last_error())
    return handle


def read_write_available(path):
    try:
        handle = open_handle(path, GENERIC_READ | GENERIC_WRITE, OPEN_EXISTING, directory=False)
    except OSError:
        return False
    close_handle(handle)
    return True


def reserved_name(name):
    from pathlib import PureWindowsPath

    if hasattr(os.path, "isreserved"):
        return os.path.isreserved(name)
    return (PureWindowsPath(name).is_reserved() or name.endswith((".", " "))
            or any(ord(char) < 32 or char in ':*?"<>|' for char in name))
