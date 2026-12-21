"""Run installed managed elements in Noctiflux processing workers."""

import json
import os
import signal



def metadata_payload(identities):
    return dict(original=identities.get("OriginalMetadata"), current=identities.get("Metadata"),
                types=identities.get("MetadataTypes", {}), same=identities.get("MetadataFromOriginal", False),
                originalRevision=identities.get("OriginalMetadataRevision", 0),
                currentRevision=identities.get("MetadataRevision", 0))


def update_metadata_revision(identities, key):
    revision = key + "Revision"
    identities[revision] = identities.get(revision, 0) + 1


def metadata_changes_from_script(before, identities):
    after = metadata_payload(identities)
    for name, key in (("original", "OriginalMetadata"), ("current", "Metadata")):
        prefix = name + "/"
        def snapshot(doc):
            types = {path:kind for path,kind in doc["types"].items() if path.startswith(prefix)}
            return json.dumps([list(doc[name] or {}), doc[name], types], sort_keys=True)
        if snapshot(before) != snapshot(after) or name == "current" and before["same"] != after["same"]:
            update_metadata_revision(identities, key)


def save_metadata_snapshot(identities, snapshot):
    identities.update(OriginalMetadata=snapshot["original"], Metadata=snapshot["current"],
                      MetadataFromOriginal=snapshot["same"])
    existing = {key:value for key,value in identities.get("MetadataTypes", {}).items()
                if not key.startswith(("original/", "current/"))}
    identities["MetadataTypes"] = {**existing, **snapshot["types"]}


def host_events(stream):
    while line := stream.readline():
        if not line.endswith(b"\n"):
            stream.seek(-len(line), os.SEEK_CUR)
            return
        yield json.loads(line)


def forward_step_info(event, callback):
    value = event["value"]
    if event.get("timeSpan"):
        from native_builder import estimated_time
        value = estimated_time(value)
    callback(event["stepInfo"], value, event["steps"], event["expiry"])


def kill_process_group(process):
    if os.name == "posix":
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    elif process.poll() is None:
        process.kill()


def windows_host_job(pid):
    """Attach the waiting plugin host so closing the job also stops its children."""
    import ctypes
    from ctypes import wintypes

    class BasicLimits(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
            ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD),
        ]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", BasicLimits), ("IoInfo", ctypes.c_ulonglong * 6),
            ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    functions = {
        "CreateJobObjectW": (wintypes.HANDLE, (ctypes.c_void_p, wintypes.LPCWSTR)),
        "SetInformationJobObject": (wintypes.BOOL, (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)),
        "OpenProcess": (wintypes.HANDLE, (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)),
        "AssignProcessToJobObject": (wintypes.BOOL, (wintypes.HANDLE, wintypes.HANDLE)),
        "CloseHandle": (wintypes.BOOL, (wintypes.HANDLE,)),
    }
    for name, (result, parameters) in functions.items():
        function = getattr(kernel, name)
        function.restype, function.argtypes = result, parameters

    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())

    def close_job():
        if not kernel.CloseHandle(job):
            raise ctypes.WinError(ctypes.get_last_error())

    try:
        limits = ExtendedLimits()
        limits.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            raise ctypes.WinError(ctypes.get_last_error())
        handle = kernel.OpenProcess(0x0100 | 0x0001, False, pid)  # PROCESS_SET_QUOTA | PROCESS_TERMINATE
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if not kernel.AssignProcessToJobObject(job, handle):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            kernel.CloseHandle(handle)
    except BaseException:
        close_job()
        raise
    return close_job
