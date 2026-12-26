"""The guided library setup: what can be done with files, where they may be, and what a folder holds."""
import copy
import os
import time
from pathlib import Path
from uuid import uuid4

import flow_defaults
import interchange
import job_lifecycle
import libraries
import public_workflows

# key: (starter blueprint, file type, what the person wants, what they get)
GOALS = {
    "video-hevc": ("Video to HEVC", "video", "Shrink videos", "Converts to HEVC. Much smaller files that most devices from the last ten years can play."),
    "video-av1": ("Video to AV1", "video", "Shrink videos as far as possible", "Converts to AV1. The smallest files, but slower to make and only newer devices play them."),
    "music-mp3": ("Music to MP3", "audio", "Make music play anywhere", "Converts to MP3."),
    "music-flac": ("Music to FLAC", "audio", "Keep music lossless", "Converts to FLAC."),
    "picture-jpeg": ("Picture to JPEG", "image", "Make pictures open anywhere", "Saves pictures as JPEG at quality 80."),
    "picture-webp": ("Picture to WebP", "image", "Shrink pictures", "Saves pictures as WebP at quality 80."),
    "comic-cbz": ("Comic to CBZ", "comic_book", "Tidy up comics", "Repacks comics as CBZ, which comic readers prefer."),
    "book-epub": ("Book to EPUB", "ebook", "Make books fit any reader", "Converts books to EPUB."),
}
COUNTED = ("video", "audio", "image", "comic_book", "ebook")
# A look at a folder is a hint, so it gives up early on a large or slow one.
LOOK_ENTRIES = 5000
LOOK_SECONDS = 1.5
SYSTEM_FOLDERS = {"app", "bin", "boot", "dev", "etc", "home", "lib", "lib32", "lib64", "libx32", "lost+found", "opt", "proc",
                  "root", "run", "sbin", "snap", "sys", "tmp", "usr", "var"}


def goals():
    return [dict(key=key, blueprint=name, file_type=kind, title=title, text=text)
            for key, (name, kind, title, text) in GOALS.items()]


def places(data):
    """Folders worth starting from: mounted media first, then the account's own folder."""
    private = Path(data).resolve()
    if os.name == "nt":
        found = [Path(drive) for drive in os.listdrives()]
    else:
        try:
            found = sorted(entry for entry in Path("/").iterdir() if entry.name not in SYSTEM_FOLDERS
                           and not entry.name.startswith("."))
        except OSError:
            found = []
    found.append(Path.home())
    result = []
    for folder in found:
        try:
            if folder.resolve().is_relative_to(private) or not folder.is_dir():
                continue
            with os.scandir(folder) as entries:
                if any(not entry.name.startswith(".") for entry in entries):
                    result.append(str(folder))
        except (OSError, RuntimeError):
            continue
    return result


def look(folder, private):
    """Count the media in a folder and its subfolders, up to a limit."""
    kinds = {}
    for kind in COUNTED:
        for extension in libraries.PRESET_EXTENSIONS[kind]:
            kinds.setdefault(extension, kind)
    counts, seen, deadline = dict.fromkeys(COUNTED, 0), 0, time.monotonic() + LOOK_SECONDS
    for parent, folders, names in os.walk(folder):
        folders[:] = [name for name in folders if not name.startswith(".") and Path(parent, name) != private]
        for name in names:
            seen += 1
            if not name.startswith(".") and (kind := kinds.get(name.rpartition(".")[2].lower())):
                counts[kind] += 1
            if seen >= LOOK_ENTRIES:
                return counts, True
        seen += len(folders)
        if seen >= LOOK_ENTRIES or time.monotonic() >= deadline:
            return counts, True
    return counts, False


def folder(data, path):
    listing = job_lifecycle.manual_sources(data, path)
    counts, partial = look(listing["path"], Path(data).resolve()) if listing["selectable"] else ({}, False)
    return dict(path=listing["path"], parent=listing["parent"], selectable=listing["selectable"],
                folders=[dict(name=entry["name"], path=entry["path"]) for entry in listing["entries"] if entry["directory"]],
                counts=counts, partial=partial, writable=os.access(listing["path"], os.W_OK))


def new_folder(data, parent, name):
    """Create one folder inside an existing one and return its path."""
    if (not isinstance(name, str) or not (name := name.strip()) or len(name) > 200 or name.startswith(".")
            or any(character in '/\\:*?"<>|' or ord(character) < 32 for character in name)):
        raise ValueError("Use a folder name without slashes or special characters")
    if not isinstance(parent, str) or not parent:
        raise ValueError("Choose where to create the folder")
    listing = job_lifecycle.manual_sources(data, parent)
    if not listing["selectable"]:
        raise ValueError("Choose a folder outside Noctiflux data")
    target = Path(listing["path"]) / name
    try:
        target.mkdir()
    except FileExistsError:
        raise ValueError("A file or folder with that name already exists") from None
    except OSError as error:
        raise ValueError(f"Noctiflux cannot create a folder there: {error.strerror or error}") from None
    return str(target)


def blueprint(con, key):
    """Return the saved blueprint behind a goal, adding the starter when it is not there."""
    if key not in GOALS:
        raise ValueError("Choose what to do with the files")
    if not con.in_transaction:
        con.execute("BEGIN IMMEDIATE")
    name = GOALS[key][0]
    document = next(copy.deepcopy(seed) for seed in flow_defaults.definitions() if seed["name"] == name)
    saved = public_workflows.flow_catalog(con)
    for matches in (lambda flow: flow["id"] == document["id"],
                    lambda flow: flow["name"].casefold() == name.casefold() and flow["kind"] == "process"):
        if (found := next((flow for flow, entry in saved.items() if matches(entry)), None)) is not None:
            return found
    # Deleted starters keep their identity so that they can be recovered, so a new one gets its own.
    document["id"] = str(uuid4())
    interchange.rename_parts(document, {part["id"]: str(uuid4()) for part in document["steps"]})
    taken = {row[0].casefold() for row in con.execute("SELECT name FROM flows")}
    title, number = name, 2
    while title.casefold() in taken:
        title, number = f"{name} ({number})", number + 1
    written = public_workflows.write_flow(con, None, {**document, "name": title, "enabled": True}, check_references=False)
    return public_workflows.find_flow(public_workflows.flow_catalog(con), written["id"])[0]
