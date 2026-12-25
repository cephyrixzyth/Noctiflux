"""Generate and deliver the thumbnail files attached to a completed Draftboard movie."""
from contextlib import ExitStack
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs

import agent_workspace
import desktop_media_extras as extras
import former_names
import library_inputs
import native_files
from path_filters import MOVE_STAGE_PREFIX
from local_formulas import ConversionCancelled, capture_media_job
from native_trickplay import SIZE_FOLDER

DIRECTORY = "draftboard-thumbnails"
MANIFEST = "manifest.json"


def options(definition):
    if isinstance(definition, dict):
        doc = definition.get("formulaDocument")
        if isinstance(doc, dict) and doc.get("MediaType") == "Video":
            data = doc.get("Data")
            if isinstance(data, dict):
                return data.get("Extras")
    return None


def requested(definition):
    return extras.selected(options(definition))


def relative_name(path, original, basename):
    if (not native_files.leaf(original) or not native_files.leaf(basename) or ":" in original
            or ":" in basename or not isinstance(path, str)):
        return None
    if path == f"{original}-320-10.bif":
        return f"{basename}-320-10.bif"
    prefix = f"{original}.trickplay/{SIZE_FOLDER}/"
    if path.startswith(prefix):
        filename = path.removeprefix(prefix)
        if is_tile(filename):
            return f"{basename}.trickplay/{SIZE_FOLDER}/{filename}"
    return None


def prepare(stack, movie, name, definition, measured, cancelled, warnings, progress=None):
    selection = options(definition)
    if not extras.selected(selection):
        return None
    if not native_files.leaf(name):
        warnings.append("Could not create thumbnails for the output filename.")
        return None
    work = Path(stack.enter_context(TemporaryDirectory(prefix=".draftboard-extras-", dir=movie.parent)))
    staged = work / "sidecars"
    staged.mkdir()
    alias = staged / name
    try:
        os.link(movie, alias, follow_symlinks=False)
        duration = (measured.get("output") or {}).get("duration_seconds")
        with capture_media_job(None, cancelled, progress):
            extras.generate(alias, selection, duration)
    except ConversionCancelled:
        return None
    except (OSError, ValueError, OverflowError) as error:
        warnings.append(f"Could not create thumbnails: {error}")
        return None
    alias.unlink()
    base = alias.stem
    files = sorted(path.relative_to(staged).as_posix() for path in staged.rglob("*") if path.is_file())
    if not files:
        return None
    if any(relative_name(path, base, base) is None for path in files):
        warnings.append("Could not publish the generated thumbnail filenames.")
        return None
    return staged, {"baseName": base, "files": files}


def signature(movie):
    st = movie.stat()
    return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns]


def store(pending, movie):
    staged, manifest = pending
    proof = {**manifest, "movie": signature(movie)}
    (staged / MANIFEST).write_text(json.dumps(proof), encoding="utf-8")
    extras.publish([(staged, movie.parent / DIRECTORY)], staged.parent)


def is_sidecar(path):
    if path.name.endswith("-320-10.bif"):
        return True
    return (len(path.parts) >= 3 and path.parts[-3].endswith(".trickplay")
            and path.parts[-2] == SIZE_FOLDER and is_tile(path.name))


def is_tile(filename):
    return filename == ".jellyfin-trickplay" or re.fullmatch(r"[0-9]{1,10}\.jpg", filename) is not None


def validate_tiles(directory):
    with os.scandir(directory) as entries:
        if any(not entry.is_file(follow_symlinks=False) or not is_tile(entry.name) for entry in entries):
            raise ValueError("Existing thumbnail folder contains other files")


def stage_directory():
    return MOVE_STAGE_PREFIX + native_files.fresh().removeprefix(".noctiflux-")


def publish_windows(directory, base, index, tiles):
    with ExitStack() as stack:
        work = library_inputs.child_path(directory, stage_directory())
        work.mkdir()
        stack.callback(shutil.rmtree, work, ignore_errors=True)
        items = []
        if index:
            source, name = index
            target = library_inputs.child_path(directory, name)
            verify_windows_target(target, stat.S_ISREG)
            copy = work / "preview.bif"
            shutil.copyfile(source, copy)
            items.append((copy, target))
        if tiles:
            folder = f"{base}.trickplay"
            library_inputs.child_path(directory, folder).mkdir(exist_ok=True)
            parent = library_inputs.open_child(directory, folder, stack)
            target = library_inputs.child_path(parent, SIZE_FOLDER)
            if verify_windows_target(target, stat.S_ISDIR):
                validate_tiles(target)
            copy = work / "tiles"
            copy.mkdir()
            for source, name in tiles:
                shutil.copyfile(source, library_inputs.child_path(copy, name))
            items.append((copy, target))
        extras.publish(items, work)


def verify_windows_target(target, kind):
    try:
        before = target.lstat()
    except FileNotFoundError:
        return False
    if before.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT or not kind(before.st_mode):
        raise ValueError("Thumbnail destination has an unexpected file type")
    return True


def publish_named(pending, directory, filename):
    staged, manifest = pending
    base = Path(filename).stem
    index = None
    tiles = []
    for member in manifest["files"]:
        relative = relative_name(member, manifest["baseName"], base)
        if relative is None:
            raise ValueError("Invalid thumbnail output path")
        path = PurePosixPath(relative)
        if len(path.parts) == 1:
            index = staged / member, path.name
        else:
            tiles.append((staged / member, path.name))
    if isinstance(directory, Path):
        return publish_windows(directory, base, index, tiles)
    with ExitStack() as stack:
        items = []
        if index:
            path, name = index
            with path.open("rb") as source:
                temp = stack.enter_context(native_files.staged_copy(
                    source, directory, staging_name=native_files.fresh() + ".fftemp"))
            items.append((directory, temp, name, False))
        if tiles:
            dest = native_files.descend(directory, (f"{base}.trickplay",), stack, create=True)[-1]
            try:
                current = os.open(SIZE_FOLDER, native_files.DIRECTORY, dir_fd=dest)
            except FileNotFoundError:
                pass
            else:
                stack.callback(os.close, current)
                validate_tiles(current)
            temporary = stage_directory()
            os.mkdir(temporary, 0o700, dir_fd=dest)
            stack.callback(shutil.rmtree, temporary, dir_fd=dest, ignore_errors=True)
            tile_dir = native_files.descend(dest, (temporary,), stack)[-1]
            agent_workspace.apply(tile_dir, directory=True)
            for source_path, filename in tiles:
                with source_path.open("rb") as source, native_files.staged_copy(source, tile_dir) as temp:
                    os.rename(temp, filename, src_dir_fd=tile_dir, dst_dir_fd=tile_dir)
            os.fsync(tile_dir)
            items.append((dest, temporary, SIZE_FOLDER, True))
        installed, old = [], []
        try:
            for dest, temp, name, is_directory in items:
                try:
                    before = os.stat(name, dir_fd=dest, follow_symlinks=False)
                except FileNotFoundError:
                    before = None
                if before is not None:
                    kind = stat.S_ISDIR if is_directory else stat.S_ISREG
                    if not kind(before.st_mode):
                        raise ValueError("Thumbnail destination has an unexpected file type")
                    backup = stage_directory() if is_directory else native_files.fresh() + ".fftemp"
                    os.replace(name, backup, src_dir_fd=dest, dst_dir_fd=dest)
                    old.append((dest, backup, name, is_directory))
                os.replace(temp, name, src_dir_fd=dest, dst_dir_fd=dest)
                installed.append((dest, name, temp))
                os.fsync(dest)
        except BaseException:
            for dest, name, temp in reversed(installed):
                os.replace(name, temp, src_dir_fd=dest, dst_dir_fd=dest)
            for dest, backup, name, _ in reversed(old):
                os.replace(backup, name, src_dir_fd=dest, dst_dir_fd=dest)
            raise
        for dest, backup, _, is_directory in old:
            if is_directory:
                shutil.rmtree(backup, dir_fd=dest)
            else:
                os.unlink(backup, dir_fd=dest)


def commit(pending, movie, publication, warnings):
    if pending is None:
        return
    try:
        if publication is None:
            store(pending, movie)
        else:
            publish_named(pending, publication.directory, publication.filename)
    except (OSError, ValueError) as error:
        warnings.append(f"Could not deliver thumbnails: {error}")


def for_library(pending, warnings):
    if pending is None:
        return None

    def publish(directory, filename):
        try:
            publish_named(pending, directory, filename)
        except (OSError, ValueError) as error:
            warnings.append(f"Could not deliver library thumbnails: {error}")

    return publish


def manifest(folder):
    try:
        root = former_names.installed(folder / DIRECTORY)
        if root.is_symlink() or (root / MANIFEST).is_symlink():
            return None
        model = json.loads((root / MANIFEST).read_text(encoding="utf-8"))
        if model["movie"] != signature(folder / "output"):
            return None
        base, files = model["baseName"], model["files"]
        if not isinstance(files, list) or not files or any(relative_name(path, base, base) is None for path in files):
            return None
        return {"baseName": base, "files": files}
    except (OSError, TypeError, ValueError, KeyError):
        return None


def respond(handler, folder, query=None):
    result = manifest(folder)
    if result is None:
        return handler.send_error(404)
    if query is None:
        return handler.reply(result, headers={"Cache-Control": "no-store"})
    with ExitStack() as stack:
        try:
            params = parse_qs(query, max_num_fields=4)
            names = params.get("path", [])
            if len(names) != 1 or names[0] not in result["files"]:
                return handler.send_error(404)
            path = PurePosixPath(names[0])
            directory = stack.enter_context(library_inputs.parent_directory(
                former_names.installed(folder / DIRECTORY), path.parts[:-1]))
            source = stack.enter_context(library_inputs.open_file(directory, path.name))
            st = os.fstat(source.fileno())
        except (OSError, ValueError):
            return handler.send_error(404)
        try:
            handler.send_response(200)
            handler.send_header("Content-Type", "image/jpeg" if path.suffix == ".jpg" else "application/octet-stream")
            handler.send_header("Content-Length", str(st.st_size))
            handler.send_header("Cache-Control", "no-store")
            handler.end_headers()
            shutil.copyfileobj(source, handler.wfile)
        except OSError:
            handler.close_connection = True
