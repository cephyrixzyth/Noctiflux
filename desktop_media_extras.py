"""Publish seek thumbnails beside a locally exported video."""
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory

from local_formulas import MEDIA_JOB, MEDIA_PROGRESS, ConversionCancelled, check_cancelled, run_media_encode
from media_ops import ffmpeg_with_progress
from native_bif import write_bif
from native_trickplay import SIZE_FOLDER, tile_number


OPTIONS = (("EmbyBif", "Emby BIF thumbnails"), ("JellyfinTrickplay", "Jellyfin trickplay"))
INTERVAL = 10
FILTER = f"fps=1/{INTERVAL},scale=320:-2"


def selected(extras):
    return isinstance(extras, dict) and any(extras.get(key) is True for key, _ in OPTIONS)


def prefer_keyframes(output):
    times = sorted({float(value) for value in re.findall(rb"pts_time:\s*([0-9]+(?:\.[0-9]+)?)", output)})
    if len(times) < 2 or not math.isfinite(times[-1]):
        return False
    gaps = [last - first for first, last in zip(times, times[1:])]
    return sum(gaps) / len(gaps) <= INTERVAL * 1.5 and max(gaps) <= INTERVAL * 2


def keyframes_only(ffmpeg, movie, cancelled):
    args = [ffmpeg, "-nostdin", "-hide_banner", "-nostats", "-skip_frame", "nokey",
            "-t", "120", "-i", str(movie), "-map", "0:v:0", "-vf", "showinfo", "-f", "null", "-"]
    try:
        result = ffmpeg_with_progress(args, cancelled=cancelled, timeout=120)
    except InterruptedError:
        raise ConversionCancelled() from None
    except subprocess.TimeoutExpired:
        return False
    return result.returncode == 0 and prefer_keyframes(result.stderr)


def publish(outputs, work):
    backups = []
    installed = []
    created = []
    try:
        for index, (staged, destination) in enumerate(outputs):
            parent = destination.parent
            if parent.is_symlink():
                raise ValueError("Thumbnail output folder is a symbolic link")
            if not parent.exists():
                parent.mkdir()
                created.append(parent)
            if destination.exists() or destination.is_symlink():
                backup = work / f"previous-{index}"
                os.replace(destination, backup)
                backups.append((backup, destination))
            os.replace(staged, destination)
            installed.append((staged, destination))
    except BaseException:
        for staged, destination in reversed(installed):
            os.replace(destination, staged)
        for backup, destination in reversed(backups):
            os.replace(backup, destination)
        for parent in reversed(created):
            parent.rmdir()
        raise


def generate(movie, extras, duration, *, ffmpeg=None):
    if not selected(extras):
        return
    movie = Path(movie)
    ffmpeg = ffmpeg or shutil.which("ffmpeg")
    if ffmpeg is None:
        raise ValueError("FFmpeg is required to create seek thumbnails")
    _, cancelled = MEDIA_JOB.get()
    check_cancelled(cancelled)
    if progress := MEDIA_PROGRESS.get():
        progress(0, "Creating thumbnails")
    bif = extras.get("EmbyBif") is True
    trickplay = extras.get("JellyfinTrickplay") is True

    with TemporaryDirectory(prefix=".hellfiles-extras-", dir=movie.parent) as directory:
        work = Path(directory)
        args = [ffmpeg, "-nostdin", "-hide_banner", "-y", "-v", "error"]
        if keyframes_only(ffmpeg, movie, cancelled):
            args += ["-skip_frame", "nokey"]
        args += ["-i", str(movie), "-an", "-sn", "-dn"]
        if bif and trickplay:
            filters = f"[0:v:0]{FILTER},split=2[bif][tiles];[tiles]tile=10x10[trickplay]"
        elif bif:
            filters = f"[0:v:0]{FILTER}[bif]"
        else:
            filters = f"[0:v:0]{FILTER},split=2[tiles][progress];[tiles]tile=10x10[trickplay]"
        args += ["-filter_complex", filters]
        bif_dir, tile_dir = work / "bif", work / "tiles"
        if bif:
            bif_dir.mkdir()
            args += ["-map", "[bif]", "-q:v", "3", str(bif_dir / "%06d.jpg")]
        if trickplay:
            tile_dir.mkdir()
            args += ["-map", "[trickplay]", "-q:v", "3", "-start_number", "0", str(tile_dir / "%d.jpg")]
        if not bif:
            args += ["-map", "[progress]", "-f", "null", "-"]
        run_media_encode(args, duration, label="Creating thumbnails")
        check_cancelled(cancelled)
        outputs = []
        if bif:
            frames = sorted(bif_dir.glob("*.jpg"))
            if not frames:
                raise ValueError("FFmpeg did not extract any BIF frames")
            path = work / "preview.bif"
            with path.open("wb") as output:
                write_bif(output, frames)
            outputs.append((path, movie.with_name(f"{movie.stem}-320-{INTERVAL}.bif")))
        if trickplay:
            tiles = sorted(tile_dir.glob("*.jpg"), key=tile_number)
            if not tiles:
                raise ValueError("FFmpeg did not extract any trickplay tiles")
            (tile_dir / ".jellyfin-trickplay").touch()
            outputs.append((tile_dir, movie.with_name(movie.stem + ".trickplay") / SIZE_FOLDER))
        check_cancelled(cancelled)
        publish(outputs, work)
