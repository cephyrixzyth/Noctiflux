"""Agent scratch storage and metadata for files published by a flow."""
import file_clone
import contextvars
import errno
import os
import re
import shutil
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from zipfile import BadZipFile, ZIP_STORED, ZipFile


FIELDS = ("dontChangeOwner","dontSetPermissions","permissionsFiles","permissionsFolders")
_policy = contextvars.ContextVar("agent_file_policy",default=None)


def mode_digits(value):
    if type(value) is bool or not isinstance(value,(str,int)) or not re.fullmatch(r"0?[0-7]{1,3}",str(value)):
        raise ValueError("Use one to three octal permission digits")
    return int(value)


def file_settings(config):
    return {key:config[key] for key in FIELDS if key in config}


def temporary(path=None):
    root = None
    if path:
        root = Path(path).expanduser()
        root.mkdir(parents=True,exist_ok=True)
        root = root.resolve(strict=True)
    return tempfile.TemporaryDirectory(prefix="Runner-",dir=root)


def pattern_recovery_root():
    """Keep worker recovery copies outside the lease and its scratch directory."""
    state = os.environ.get("XDG_STATE_HOME")
    directory = Path(state) if state else Path.home() / ".local/state"
    if not directory.is_absolute():
        directory = Path.home() / ".local/state"
    root = directory / "noctiflux" / "worker"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return root


SCRIPT_SCRATCH_LAYOUT = b"Noctiflux script workspace 1"
SCRIPT_TEMP = "temp"
SCRIPT_CWD = "cwd"


def snapshot_script_scratch(path, cwd=None):
    from folder_input import inventory, write_snapshot, write_snapshot_members
    from library_inputs import parent_directory

    result = tempfile.TemporaryFile()
    try:
        if cwd is None:
            with parent_directory(path) as directory:
                write_snapshot(directory, inventory(directory), result)
        else:
            with ZipFile(result, "w", ZIP_STORED) as archive:
                archive.comment = SCRIPT_SCRATCH_LAYOUT
                for root, prefix in ((path, SCRIPT_TEMP), (cwd, SCRIPT_CWD)):
                    with parent_directory(root) as directory:
                        write_snapshot_members(directory, inventory(directory), archive, prefix=prefix + "/")
        result.seek(0)
        return result
    except BaseException:
        result.close()
        raise


def scratch(working):
    """A temporary folder beside a job's working file, for data as large as the file itself."""
    return tempfile.TemporaryDirectory(prefix=".scratch-", dir=Path(working).resolve().parent)


def stage_script_scratch(stack, folder, archive=None):
    from native_files import relative_parts

    if os.name == "nt":
        from windows_files import reserved_name
    else:
        reserved_name = None
    path = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix=".scratch-transfer-", dir=folder)))
    (path / SCRIPT_TEMP).mkdir()
    (path / SCRIPT_CWD).mkdir()
    if archive is None:
        return path
    archive.seek(0, os.SEEK_END)
    length = archive.tell()
    try:
        with ZipFile(archive) as source:
            split = source.comment == SCRIPT_SCRATCH_LAYOUT
            members = source.infolist()
            if (any(member.compress_type != ZIP_STORED or member.file_size != member.compress_size for member in members)
                    or sum(member.file_size for member in members) > length):
                raise ValueError("Invalid runner scratch archive sizes")
            seen = set()
            for member in members:
                parts = relative_parts(member.filename.rstrip("/"))
                if split:
                    if len(parts) < 2 or parts[0] not in (SCRIPT_TEMP, SCRIPT_CWD):
                        raise ValueError("Invalid runner scratch archive layout")
                else:
                    parts.insert(0, SCRIPT_TEMP)
                key = tuple(part.casefold() for part in parts) if os.name == "nt" else tuple(parts)
                if key in seen or any(":" in part or (reserved_name and reserved_name(part)) or
                                      any(ord(c) < 32 for c in part) for part in parts):
                    raise ValueError("Ambiguous runner scratch path")
                seen.add(key)
                target = path.joinpath(*parts)
                if member.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with source.open(member) as reader, target.open("xb") as writer:
                        shutil.copyfileobj(reader, writer)
    except (BadZipFile, RuntimeError, NotImplementedError) as error:
        raise ValueError("Invalid runner scratch archive") from error
    return path


def promote(source, destination):
    try:
        source.replace(destination)
    except OSError as error:
        if error.errno!=errno.EXDEV:
            raise
        with tempfile.NamedTemporaryFile(dir=destination.parent,prefix=".result-",delete=False) as stage:
            staged = Path(stage.name)
            try:
                with source.open("rb") as reader:
                    file_clone.copy(reader, stage)
                stage.flush()
                os.fsync(stage.fileno())
                stage.close()
                staged.replace(destination)
            finally:
                staged.unlink(missing_ok=True)


@contextmanager
def using(config, warning):
    token = _policy.set((config,warning) if config and sys.platform.startswith("linux") else None)
    try:
        yield
    finally:
        _policy.reset(token)


def apply(fd, *, directory=False):
    policy = _policy.get()
    if not policy:
        return
    config, warning = policy
    if not config.get("dontSetPermissions",False):
        key, fallback = ("permissionsFolders",755) if directory else ("permissionsFiles",644)
        digits = config.get(key)
        try:
            os.fchmod(fd,int(str(fallback if digits is None else digits),8))
        except OSError as error:
            warning(f"Could not set output permissions: {error}")
    if not config.get("dontChangeOwner",False):
        import grp
        import pwd

        user, group = os.environ.get("PUID") or "nobody", os.environ.get("PGID") or "nogroup"
        try:
            uid = int(user) if user.isdecimal() else pwd.getpwnam(user).pw_uid
            gid = int(group) if group.isdecimal() else grp.getgrnam(group).gr_gid
            os.fchown(fd,uid,gid)
        except (KeyError,OSError,OverflowError) as error:
            warning(f"Could not change output owner: {error}")
