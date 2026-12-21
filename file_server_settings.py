"""Persistent configuration and allowed roots for the agent File Server."""

import json
import os
import sys
from pathlib import Path

import audit_log


# The pinned server uses 755 when its folder mode is unset.
DEFAULT_FILES = 644
DEFAULT_FOLDERS = 755
APP_ROOT = Path(__file__).resolve().parent


def setup(con):
    con.execute("""CREATE TABLE IF NOT EXISTS file_server_settings(
        id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL, paths TEXT NOT NULL,
        file_mode INTEGER NOT NULL, folder_mode INTEGER NOT NULL)""")


def settings(con):
    row = con.execute("SELECT enabled,paths,file_mode,folder_mode FROM file_server_settings WHERE id=1").fetchone()
    if row is None:
        enabled = (os.getenv("NOCTIFLUX_ORIGINAL_AGENT_JOBS") == "1" and
                   os.getenv("NOCTIFLUX_ORIGINAL_AGENT_FILE_SERVER") == "1")
        return dict(enabled=enabled, paths=[], fileMode=DEFAULT_FILES, folderMode=DEFAULT_FOLDERS)
    enabled, paths, file_mode, folder_mode = row
    return dict(enabled=bool(enabled), paths=json.loads(paths), fileMode=file_mode, folderMode=folder_mode)


def permitted_root(root, data):
    return (root.is_absolute() and root != root.parent and
            not any(root.is_relative_to(protected) or protected.is_relative_to(root)
                    for protected in (data, APP_ROOT)))


def library_roots(con, data):
    for raw, in con.execute("SELECT DISTINCT path FROM libraries ORDER BY path"):
        root = Path(raw)
        if permitted_root(root, data):
            yield root


def allowed_roots(con, data, config):
    roots = {*library_roots(con, data), *(Path(path) for path in config["paths"])}
    return sorted((root for root in roots if permitted_root(root, data)),
                  key=lambda path: (-len(path.parts), str(path)))


def view(con, data):
    return {**settings(con), "libraryPaths": [str(path) for path in library_roots(con, data.resolve())],
            "linux": sys.platform.startswith("linux")}


def permission_digits(value):
    text = str(value)
    if type(value) not in (str, int) or not 1 <= len(text) <= 3 or set(text) - set("01234567"):
        raise ValueError("Enter one to three octal permission digits")
    number = int(text)
    if number == 0:
        raise ValueError("Enter a permission mode from 1 to 777")
    return number


def save(con, data, body, actor, ip):
    enabled, paths = body.get("enabled"), body.get("paths")
    if type(enabled) is not bool or not isinstance(paths, list) or len(paths) > 256:
        raise ValueError("Choose whether to enable File Server and enter allowed paths")
    data = data.resolve()
    roots = []
    for raw in paths:
        if (not isinstance(raw, str) or len(raw) > 4096 or not Path(raw).is_absolute()
                or any(ord(character) < 32 for character in raw) or (os.name != "nt" and "\\" in raw)):
            raise ValueError("Enter each allowed directory using its absolute path")
        try:
            root = Path(raw)
            if os.name == "nt":
                from native_files import agent_mapping_path
                from windows_files import reserved_name

                root = Path(agent_mapping_path(raw))
                if any(reserved_name(part) for part in root.parts[1:]):
                    raise ValueError("Choose a Windows directory")
            root = root.resolve()
        except (OSError, RuntimeError, ValueError):
            raise ValueError("Choose an allowed directory") from None
        if not permitted_root(root, data) or (root.exists() and not root.is_dir()):
            raise ValueError("Choose a directory outside Noctiflux installation and data storage")
        if str(root) not in roots:
            roots.append(str(root))
    with con:
        con.execute("BEGIN IMMEDIATE")
        before = settings(con)
        file_mode = permission_digits(body.get("fileMode", before["fileMode"]))
        folder_mode = permission_digits(body.get("folderMode", before["folderMode"]))
        con.execute("""INSERT INTO file_server_settings VALUES(1,?,?,?,?) ON CONFLICT(id)
                    DO UPDATE SET enabled=excluded.enabled, paths=excluded.paths,
                    file_mode=excluded.file_mode, folder_mode=excluded.folder_mode""",
                    (enabled, json.dumps(roots), file_mode, folder_mode))
        if before != settings(con):
            audit_log.observed(con, "File Server", "settings", "Updated", "Settings", *actor, ip)
        return view(con, data)
