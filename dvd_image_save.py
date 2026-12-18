"""Save the data track of an opened DVD as ISO or BIN/CUE."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory

from disc_audio import publish_image_piece
from dvd_protection import require_clear_image_chunk, vob_ranges


def save(disc, destination, *, check=lambda: None, progress=lambda written, total: None):
    if disc.volume is None:
        raise ValueError("Open a DVD disc image before saving its data track.")
    destination = Path(destination).expanduser()
    suffix = destination.suffix.lower()
    if suffix not in (".iso", ".cue"):
        raise ValueError("Choose an ISO file or the CUE file for a BIN/CUE pair.")
    binary = destination if suffix == ".iso" else destination.with_suffix(".bin")
    if suffix == ".cue" and any(character in binary.name for character in '"\\:\r\n'):
        raise ValueError("Choose an image filename without quotation marks, backslashes, or colons.")
    if any(path.exists() or path.is_symlink() for path in (destination, binary)):
        raise FileExistsError("A DVD image file already exists at that location.")

    ranges = vob_ranges(disc.volume)
    total = disc.volume.image_size
    if total <= 0 or total > disc.volume.capacity():
        raise ValueError("The DVD image is shorter than its recorded data track.")
    disc.require_source()
    with TemporaryDirectory(prefix=".hellfiles-dvd-", dir=destination.parent) as temporary:
        stage = Path(temporary)
        staged_binary = stage / "image"
        with disc.volume.open() as source, staged_binary.open("wb") as target:
            written = 0
            while written < total:
                check()
                disc.require_source()
                amount = min(1024 * 1024, total - written)
                data = source.read(amount)
                if len(data) != amount:
                    raise ValueError("The opened DVD image changed while saving.")
                require_clear_image_chunk(data, written, ranges)
                target.write(data)
                written += amount
                progress(written, total)
            target.flush()
            os.fsync(target.fileno())
        disc.require_source()
        if suffix == ".iso":
            check()
            publish_image_piece(staged_binary, binary, check)
            return (binary,)

        staged_cue = stage / "image.cue"
        with staged_cue.open("wb") as target:
            target.write(f'FILE "{binary.name}" BINARY\n  TRACK 01 MODE1/2048\n    INDEX 01 00:00:00\n'.encode("utf-8"))
            target.flush()
            os.fsync(target.fileno())
        check()
        publish_image_piece(staged_binary, binary, check)
        saved = binary.lstat()
        try:
            check()
            publish_image_piece(staged_cue, destination, check)
        except BaseException:
            try:
                if os.path.samestat(saved, binary.lstat()):
                    binary.unlink()
            except FileNotFoundError:
                pass
            raise
    return destination, binary
