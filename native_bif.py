"""Generate Emby seek-preview indexes from a working video."""
import child_process
from contextlib import ExitStack
from pathlib import Path
import os
import shutil
import struct
import subprocess
from media_ops import preview_directory

import native_files
from native_variables import expand

KIND = "emby.make_bif"


def write_bif(output, frames):
    offset = 64 + 8 * (len(frames) + 1)
    output.write(struct.pack("<8sIII44x", b"\x89BIF\r\n\x1a\n", 0, len(frames), 10000))
    for index, frame in enumerate(frames):
        output.write(struct.pack("<II", index, offset))
        offset += frame.stat().st_size
    output.write(struct.pack("<II", 0xffffffff, offset))
    for frame in frames:
        with frame.open("rb") as source:
            shutil.copyfileobj(source, output)


def execute(model, path, variables, log=None):
    ffmpeg = shutil.which((os.environ.get("NOCTIFLUX_CONVERT_FFMPEG") or "ffmpeg").strip())
    if not ffmpeg:
        if log:
            log("Error: FFmpeg tool not found.")
        raise ValueError("FFmpeg tool not found.")
    if path is None or not Path(path).is_file():
        if log:
            log(f"Error: Failed to get local file: {path}")
        raise ValueError(f"Failed to get local file: {path}")
    if log:
        log("Info: Thumbnail width 320, interval 10 seconds")
    original = Path(variables["file.original.path"])
    filename = expand(model.get("destination_file") or "", variables).strip() or original.name.rpartition(".")[0] + "-320-10"
    if not filename.lower().endswith(".bif"):
        filename += ".bif"
    folder = expand(model.get("destination_path") or "", variables)
    destination = Path(folder) if folder.strip() else original.parent
    output_path = destination / filename.lstrip("/" + chr(92))
    failure = "Failed to generate BIF file"
    try:
        with preview_directory("bif-", log) as work:
            result = child_process.run([ffmpeg,"-hide_banner","-i",str(path),
                                     "-an","-sn","-dn","-vf","fps=1/10,scale=320:-2","-q:v","3",
                                     str(work / "%06d.jpg")],stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            frames = sorted(work.glob("*.jpg"))
            if result.returncode and log:
                log(f"Warning: FFmpeg exited with code: {result.returncode}")
            if not frames:
                if log:
                    log("Error: FFmpeg failed to extract any frames.")
                return 2
            if log:
                log(f"Info: Extracted {len(frames)} frames")
            with (work / "preview.bif").open("w+b") as bif:
                write_bif(bif, frames)
                bif.seek(0)
                failure = "Failed to create directory"
                root, parts = native_files.mapping(output_path)
                if not parts:
                    raise ValueError("Expected a BIF filename")
                with native_files.directory_fd(root) as fd, ExitStack() as stack:
                    parent = native_files.descend(fd,parts[:-1],stack,create=True)[-1]
                    failure = "Failed to move BIF file"
                    native_files.publish(bif,parent,parts[-1],overwrite=True)
            if log:
                log(f"Info: BIF file created: {output_path}")
            return 1
    except (ValueError,OSError,struct.error) as error:
        if log:
            log(f"Error: {failure}: {error}")
        return 2
