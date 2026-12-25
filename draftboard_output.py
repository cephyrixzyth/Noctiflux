"""Named server-side destinations for independently completing Draftboard jobs."""
from __future__ import annotations

import json
import os
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID, uuid4

import audit_log
from dvd_nfo import JOB_FILENAME
import libraries
import library_inputs
import native_files

INVALID_PATH_CHARS = set('<>:"|?*{}')
RUNTIME = Path(__file__).resolve().parent


def setup(con):
    con.execute("""CREATE TABLE IF NOT EXISTS draftboard_output_folders(
        uid TEXT PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE UNIQUE, path TEXT NOT NULL,
        identity TEXT NOT NULL)""")
    con.execute("""CREATE TABLE IF NOT EXISTS draftboard_delivery(
        job TEXT PRIMARY KEY, name TEXT NOT NULL, root TEXT NOT NULL, identity TEXT NOT NULL,
        relative TEXT NOT NULL, delivered TEXT)""")


def folders(con, *, admin=False):
    rows = con.execute("SELECT uid,name,path FROM draftboard_output_folders ORDER BY name COLLATE NOCASE,uid")
    return [dict(uid=uid, name=name, path=path) if admin else dict(uid=uid, name=name)
            for uid, name, path in rows]


def folder_uid(value):
    try:
        return str(UUID(value))
    except (ValueError, AttributeError, TypeError):
        raise ValueError("Unknown output folder.") from None


def save(con, model, data, actor, ip):
    if not isinstance(model, dict):
        raise ValueError("Choose an output folder name and path.")
    name = model.get("name")
    raw = model.get("path")
    if not isinstance(name, str) or not isinstance(raw, str):
        raise ValueError("Choose an output folder name and path.")
    name = name.strip()
    if not name or len(name) > 200 or any(unicodedata.category(c) == "Cc" for c in name):
        raise ValueError("Enter an output folder name of up to 200 characters.")
    root = Path(raw.strip())
    try:
        root = root.expanduser()
        if not root.is_absolute():
            raise ValueError("Choose an absolute server folder path.")
        root = root.resolve(strict=True)
        for protected in (RUNTIME, data.resolve()):
            if root.is_relative_to(protected) or protected.is_relative_to(root):
                raise ValueError("Choose a folder outside the Noctiflux application and its data directory.")
        with library_inputs.parent_directory(root) as handle:
            identity = json.dumps(native_files.identity(library_inputs.directory_stat(handle)))
    except (OSError, RuntimeError):
        raise ValueError("Choose an existing server folder.") from None
    key = folder_uid(model["uid"]) if model.get("uid") else str(uuid4())
    exists = con.execute("SELECT 1 FROM draftboard_output_folders WHERE uid=?", (key,)).fetchone()
    if model.get("uid") and not exists:
        raise ValueError("Unknown output folder.")
    if con.execute("SELECT 1 FROM draftboard_output_folders WHERE name=? AND uid!=?", (name, key)).fetchone():
        raise ValueError("An output folder already uses that name.")
    con.execute("""INSERT INTO draftboard_output_folders VALUES(?,?,?,?)
        ON CONFLICT(uid) DO UPDATE SET name=excluded.name,path=excluded.path,identity=excluded.identity""",
        (key, name, str(root), identity))
    audit_log.observed(con, "Draftboard output folder", key, "Updated" if exists else "Created",
                       "Destination", *actor, ip)


def remove(con, uid, actor, ip):
    key = folder_uid(uid)
    if con.execute("DELETE FROM draftboard_output_folders WHERE uid=?", (key,)).rowcount:
        audit_log.observed(con, "Draftboard output folder", key, "Removed", "Destination", *actor, ip)


def relative_path(value):
    if not isinstance(value, str) or not value or len(value) > 1000:
        raise ValueError("Invalid output path.")
    parts = [part.strip() for part in value.replace(chr(92), "/").split("/")]
    if any(not part or part in (".", "..") or len(part.encode()) > 255
           or any(c in INVALID_PATH_CHARS or unicodedata.category(c) == "Cc" for c in part)
           for part in parts):
        raise ValueError("Invalid output path.")
    return "/".join(parts)


def choose(con, raw):
    try:
        selected = json.loads(raw)
        if not isinstance(selected, dict):
            raise ValueError
    except (ValueError, TypeError, RecursionError):
        raise ValueError("Invalid output selection.") from None
    fields = {name.casefold(): value for name,value in selected.items()}
    row = con.execute("SELECT name,path,identity FROM draftboard_output_folders WHERE uid=?",
                      (folder_uid(fields.get("folderuid")),)).fetchone()
    if row is None:
        raise ValueError("Unknown output folder.")
    return (*row, relative_path(fields.get("relativepath")))


def planned(steps, *, dvd_nfo=False):
    definition = json.loads(steps)
    definition["serverDelivery"] = True
    if dvd_nfo:
        definition["dvdNfo"] = True
    return json.dumps(definition)


def assign(con, key, selection):
    con.execute("INSERT INTO draftboard_delivery(job,name,root,identity,relative) VALUES(?,?,?,?,?)",
                (key, *selection))


def stage_file(stack, directory, source, filename):
    if isinstance(directory, Path):
        staged = libraries.stage_delivery(directory, source, filename, lambda _: None)
        stack.callback(libraries.remove_delivery_stage, directory, staged)
        return staged
    with source.open("rb") as content:
        return stack.enter_context(native_files.staged_copy(content, directory))


def publish_file(directory, staged, filename, *, replace):
    if isinstance(directory, Path):
        libraries.publish_delivery_stage(directory, staged, replace=replace)
        return
    if replace:
        os.replace(staged,filename,src_dir_fd=directory,dst_dir_fd=directory)
    else:
        os.link(staged,filename,src_dir_fd=directory,dst_dir_fd=directory,follow_symlinks=False)
    os.fsync(directory)


@dataclass
class Publication:
    label: str
    request_parent: str
    directory: int | Path
    staged: str | dict
    filename: str
    nfo: str | dict = ""
    nfo_warning: str = ""

    def commit(self, con, key):
        try:
            publish_file(self.directory, self.staged, self.filename, replace=True)
        except OSError:
            raise ValueError("Could not save the file to the configured output folder.") from None
        delivered = "/".join(filter(None,(self.request_parent,self.filename)))
        con.execute("UPDATE draftboard_delivery SET delivered=? WHERE job=?", (delivered,key))
        message = f"Saved output to {self.label}/{delivered}"
        if self.nfo:
            sidecar = Path(self.filename).with_suffix(".nfo").name
            try:
                publish_file(self.directory, self.nfo, sidecar, replace=False)
            except FileExistsError:
                return message + f"\nAn existing NFO was preserved at {sidecar}."
            except OSError:
                return message + "\nCould not save the movie NFO to the configured output folder."
            return message + f"\nSaved movie NFO as {sidecar}."
        return message + self.nfo_warning


def prepare(stack, con, key, definition, source, name):
    if not isinstance(definition, dict) or not definition.get("serverDelivery"):
        return None
    row = con.execute("SELECT name,root,identity,relative FROM draftboard_delivery WHERE job=?", (key,)).fetchone()
    if row is None:
        raise ValueError("Server output destination is unavailable.")
    label, root, expected, relative = row
    dirs, _, requested = relative.rpartition("/")
    suffix = Path(name).suffix
    result = Path(requested).stem + suffix if suffix else requested
    if relative_path(result) != result or "/" in result:
        raise ValueError("Invalid processed filename.")
    try:
        parent = stack.enter_context(library_inputs.parent_directory(root))
        if native_files.identity(library_inputs.directory_stat(parent)) != json.loads(expected):
            raise ValueError("The configured output folder changed after upload.")
        for part in dirs.split("/") if dirs else ():
            parent = library_inputs.open_child(parent,part,stack,create=True)
        if isinstance(parent, Path):
            library_inputs.child_path(parent, result)
        staged = stage_file(stack, parent, source, result)
    except OSError:
        raise ValueError("Could not save the file to the configured output folder.") from None
    publication = Publication(label,dirs,parent,staged,result)
    if definition.get("dvdNfo") is True:
        try:
            publication.nfo = stage_file(stack, parent, source.with_name(JOB_FILENAME),
                                         Path(result).with_suffix(".nfo").name)
        except (OSError, ValueError):
            publication.nfo_warning = "\nCould not prepare the movie NFO for delivery."
    return publication
