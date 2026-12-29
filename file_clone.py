"""Copies that share their data with the original where the disk can do that (Btrfs, XFS and others), so they take no time and no space."""
import shutil
import sys

CLONE = 0x40049409  # Linux: FICLONE
BLOCK = 1024 * 1024


def copy(reader, writer, length=BLOCK):
    """Like ``shutil.copyfileobj``. Both must be open files at their start for the fast way."""
    if sys.platform.startswith("linux"):
        try:
            import fcntl

            source, target = reader.fileno(), writer.fileno()
            if reader.tell() == 0 and writer.tell() == 0:
                fcntl.ioctl(target, CLONE, source)
                writer.seek(0, 2)
                reader.seek(0, 2)
                return
        except (AttributeError, OSError, ValueError):
            pass  # Another disk, a disk that cannot do it, or not a file at all.
    shutil.copyfileobj(reader, writer, length)
