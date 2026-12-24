"""Which folders agents may deliver finished files to through the server."""

import json
import os
from pathlib import Path

import audit_log


APP_ROOT = Path(__file__).resolve().parent


def setup(con):
    con.execute("""CREATE TABLE IF NOT EXISTS file_server_settings(
        id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL, paths TEXT NOT NULL,
        file_mode INTEGER NOT NULL, folder_mode INTEGER NOT NULL)""")


def settings(con):
    enabled, paths = con.execute("SELECT enabled,paths FROM file_server_settings WHERE id=1").fetchone() or (False, "[]")
    return dict(enabled=bool(enabled), paths=json.loads(paths))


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
    return {**settings(con), "libraryPaths": [str(path) for path in library_roots(con, data.resolve())]}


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
        # Nothing reads the two permission columns; they stay so that existing databases need no change.
        con.execute("""INSERT INTO file_server_settings VALUES(1,?,?,644,755) ON CONFLICT(id)
                    DO UPDATE SET enabled=excluded.enabled, paths=excluded.paths""", (enabled, json.dumps(roots)))
        if before != settings(con):
            audit_log.observed(con, "File Server", "settings", "Updated", "Settings", *actor, ip)
        return view(con, data)
