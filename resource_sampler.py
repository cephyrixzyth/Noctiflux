"""Read CPU counters, physical memory, and the work volume on supported hosts."""

import os
from functools import lru_cache
from pathlib import Path
import shutil
import subprocess
import sys


def linux():
    with open("/proc/stat", encoding="ascii") as stream:
        cpu = tuple(map(int, stream.readline().split()[1:9]))
    memory = {}
    with open("/proc/meminfo", encoding="ascii") as stream:
        for row in stream:
            name, _, amount = row.partition(":")
            if name in ("MemTotal", "MemAvailable", "MemFree"):
                memory[name] = int(amount.split()[0]) * 1024
    total = memory["MemTotal"]
    return cpu, (3, 4), total - memory.get("MemAvailable", memory.get("MemFree", 0)), total


@lru_cache(maxsize=1)
def darwin_host():
    from ctypes import CDLL, c_uint

    library = CDLL("/usr/lib/libSystem.B.dylib")
    library.mach_host_self.restype = c_uint
    return library, library.mach_host_self()


def darwin():
    from ctypes import byref, c_size_t, c_uint, c_uint64

    library, host = darwin_host()
    ticks = (c_uint * 4)()
    count = c_uint(4)
    if library.host_statistics(c_uint(host), 3, byref(ticks), byref(count)) or count.value != 4:
        raise OSError("Could not read Mach CPU counters")
    total = c_uint64()
    size = c_size_t(8)
    if library.sysctlbyname(b"hw.memsize", byref(total), byref(size), None, 0):
        raise OSError("Could not read physical memory size")
    stats = subprocess.run(["/usr/bin/vm_stat"], capture_output=True, check=True, text=True, timeout=3)
    pages = {}
    for row in stats.stdout.splitlines()[1:]:
        key, _, count = row.partition(":")
        if key in ("Pages active", "Pages wired down", "Pages occupied by compressor"):
            pages[key] = int(count.strip().rstrip("."))
    used = sum(pages.values()) * os.sysconf("SC_PAGE_SIZE")
    return tuple(ticks), (2,), min(used, total.value), total.value


def windows():
    from ctypes import Structure, WinDLL, byref, c_ulonglong, sizeof
    from ctypes.wintypes import BOOL, DWORD, FILETIME

    class MemoryStatus(Structure):
        _fields_ = [("length", DWORD), ("load", DWORD)] + [
            (field, c_ulonglong) for field in ("total", "available", "page", "available_page",
                                              "virtual", "available_virtual", "extended")
        ]

    kernel = WinDLL("kernel32", use_last_error=True)
    kernel.GetSystemTimes.restype = kernel.GlobalMemoryStatusEx.restype = BOOL
    idle, system, user = FILETIME(), FILETIME(), FILETIME()
    status = MemoryStatus(length=sizeof(MemoryStatus))
    if not kernel.GetSystemTimes(byref(idle), byref(system), byref(user)) or not kernel.GlobalMemoryStatusEx(byref(status)):
        raise OSError("Could not read Windows resource counters")
    idle_ticks, system_ticks, user_ticks = (row.dwHighDateTime << 32 | row.dwLowDateTime
                                            for row in (idle, system, user))
    return (user_ticks, system_ticks - idle_ticks, idle_ticks), (2,), status.total - status.available, status.total


class Sampler:
    def __init__(self, path):
        self.path = Path(path)
        self.previous = None

    def sample(self):
        reader = {"darwin": darwin, "linux": linux, "win32": windows}.get(sys.platform)
        cpu = memory_used = memory_total = None
        if reader is not None:
            try:
                counters, idle, memory_used, memory_total = reader()
                if self.previous is not None:
                    elapsed = tuple(new - old for new, old in zip(counters, self.previous, strict=True))
                    if sys.platform == "darwin":
                        elapsed = tuple(value % 2**32 for value in elapsed)
                    total = sum(elapsed)
                    if total > 0 and min(elapsed) >= 0:
                        cpu = 100 * (total - sum(elapsed[index] for index in idle)) / total
                self.previous = counters
            except (OSError, ValueError, KeyError, subprocess.SubprocessError):
                self.previous = None
        try:
            disk = shutil.disk_usage(self.path)
            storage_used, storage_total = disk.used, disk.total
        except OSError:
            storage_used = storage_total = None
        return dict(cpuusage=cpu, memoryused=memory_used, memorytotal=memory_total,
                    storageused=storage_used, storagetotal=storage_total)
