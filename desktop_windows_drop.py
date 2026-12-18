"""Accept Explorer file drops on a Windows Tk widget."""

import ctypes
from ctypes import wintypes


WM_DROPFILES = 0x0233
GWLP_WNDPROC = -4
DROP_FILE_COUNT = 0xFFFFFFFF


def register_windows_drop(widget, receive):
    user = ctypes.WinDLL("user32", use_last_error=True)
    shell = ctypes.WinDLL("shell32")
    proc_type = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT,
                                  ctypes.c_size_t, ctypes.c_ssize_t)
    set_proc = user.SetWindowLongPtrW if ctypes.sizeof(ctypes.c_void_p) == 8 else user.SetWindowLongW
    set_proc.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_void_p]
    set_proc.restype = ctypes.c_void_p
    call_proc = user.CallWindowProcW
    call_proc.argtypes = [ctypes.c_void_p, wintypes.HWND, wintypes.UINT,
                          ctypes.c_size_t, ctypes.c_ssize_t]
    call_proc.restype = ctypes.c_ssize_t
    shell.DragAcceptFiles.argtypes = [wintypes.HWND, wintypes.BOOL]
    shell.DragAcceptFiles.restype = None
    shell.DragFinish.argtypes = [wintypes.HANDLE]
    shell.DragFinish.restype = None
    shell.DragQueryFileW.argtypes = [wintypes.HANDLE, wintypes.UINT, wintypes.LPWSTR, wintypes.UINT]
    shell.DragQueryFileW.restype = wintypes.UINT
    hwnd = widget.winfo_id()

    @proc_type
    def dispatch(window, message, wparam, lparam):
        if message != WM_DROPFILES:
            return call_proc(previous, window, message, wparam, lparam)
        try:
            files = []
            count = shell.DragQueryFileW(wparam, DROP_FILE_COUNT, None, 0)
            for index in range(count):
                size = shell.DragQueryFileW(wparam, index, None, 0)
                if size:
                    path = ctypes.create_unicode_buffer(size + 1)
                    if shell.DragQueryFileW(wparam, index, path, size + 1):
                        files.append(path.value)
            if files:
                widget.after_idle(receive, tuple(files))
        finally:
            shell.DragFinish(wparam)
        return 0

    address = ctypes.cast(dispatch, ctypes.c_void_p)
    previous = set_proc(hwnd, GWLP_WNDPROC, address)
    if not previous:
        return False

    # Tk retains this callback for the lifetime of the widget's Windows procedure.
    def detach(event, callback=dispatch):
        shell.DragAcceptFiles(hwnd, False)
        set_proc(hwnd, GWLP_WNDPROC, previous)

    widget.bind("<Destroy>", detach, add="+")
    shell.DragAcceptFiles(hwnd, True)
    return True
