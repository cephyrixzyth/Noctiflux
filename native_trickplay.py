"""Jellyfin tiled seek-preview generation."""
import child_process
from contextlib import ExitStack
import os
import re
from pathlib import Path
import shutil
import subprocess
import stat
from media_ops import preview_directory

import native_files
from native_variables import expand

KIND = "jellyfin.make_trickplay"
SIZE_FOLDER = "320 - 10x10"


def tile_number(path):
    text = path.stem.strip()
    if re.fullmatch(r"[+-]?[0-9]+", text):
        value = int(text)
        if -(2**31) <= value < 2**31:
            return value
    return 2**31 - 1


def install_tiles(root, parts, tiles):
    if os.name != "posix":
        raise ValueError("Publishing native trickplay tiles requires a POSIX worker")
    import fcntl

    operation = "create directory"
    try:
        with native_files.directory_fd(root) as fd, ExitStack() as stack:
            parent = native_files.descend(fd, parts, stack, create=True)[-1]
            fcntl.flock(parent, fcntl.LOCK_EX)
            try:
                existing = os.stat(SIZE_FOLDER, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                existing = None
            if existing and stat.S_ISDIR(existing.st_mode):
                operation = "delete existing trickplay folder"
                shutil.rmtree(SIZE_FOLDER, dir_fd=parent)
            operation = "create directory"
            os.mkdir(SIZE_FOLDER, 0o755, dir_fd=parent)
            target = native_files.descend(parent, [SIZE_FOLDER], stack)[-1]
            operation = "move trickplay image"
            for tile in tiles:
                with tile.open("rb") as data:
                    native_files.publish(data, target, tile.name, overwrite=True)
    except (OSError, ValueError) as error:
        raise ValueError(f"Failed to {operation}: {error}") from error


def execute(model, path, variables, log):
    ffmpeg = shutil.which((os.environ.get("NOCTIFLUX_CONVERT_FFMPEG") or "ffmpeg").strip())
    if not ffmpeg:
        if log:
            log("Error: FFmpeg tool not found.")
        raise ValueError("FFmpeg tool not found.")
    if path is None or not Path(path).is_file():
        if log:
            log(f"Error: Failed to get local file: {path}")
        raise ValueError(f"Failed to get local file: {path}")
    original = Path(variables["file.original.path"])
    default_name = original.name.rpartition(".")[0]
    name = expand(model.get("destination_name") or "", variables).strip() or default_name
    if not name.lower().endswith(".trickplay"):
        name += ".trickplay"
    folder = expand(model.get("destination_path") or "", variables)
    destination = (Path(folder) if folder.strip() else original.parent) / name.lstrip("/" + chr(92))
    try:
        with preview_directory("trickplay-", log) as work:
            result = child_process.run([ffmpeg,"-hide_banner","-i",str(path),
                                     "-an","-sn","-dn","-vf","fps=1/10,scale=320:-2,tile=10x10",
                                     "-q:v","3","-start_number","0",str(work / "%d.jpg")],
                                    stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            if result.returncode and log:
                log(f"Warning: FFmpeg exited with code: {result.returncode}")
            tiles = sorted(work.glob("*.jpg"), key=tile_number)
            if not tiles:
                if log:
                    log("Error: FFmpeg failed to create any trickplay images.")
                return 2
            if log:
                log(f"Info: Created {len(tiles)} trickplay image(s)")
            marker = work / ".jellyfin-trickplay"
            marker.touch()
            root, parts = native_files.mapping(destination)
            try:
                install_tiles(root, parts, [*tiles, marker])
            except ValueError as error:
                if log:
                    log(f"Error: {error}")
                return 2
            if log:
                log(f"Info: Trickplay images created: {destination / SIZE_FOLDER}")
            return 1
    except (OSError, ValueError) as error:
        if log:
            log(f"Error: Failed to generate trickplay images: {error}")
        return 2
