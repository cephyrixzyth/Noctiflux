"""Register a native file drop target when the host Tk build supports it."""

import sys
import tkinter as tk


def register_file_drop(root, widget, receive):
    try:
        from vendor_tkdnd.tkinterdnd2 import COPY, DND_FILES, REFUSE_DROP, TkinterDnD

        TkinterDnD.require(root)
        widget.drop_target_register(DND_FILES)
    except (ImportError, OSError, RuntimeError, tk.TclError):
        if sys.platform != "win32":
            return False
        from desktop_windows_drop import register_windows_drop
        try:
            return register_windows_drop(widget, receive)
        except (OSError, tk.TclError):
            return False

    def drop(event):
        try:
            files = root.tk.splitlist(event.data)
        except tk.TclError:
            return REFUSE_DROP
        return COPY if receive(files) else REFUSE_DROP

    widget.dnd_bind("<<Drop:DND_Files>>", drop)
    return True
