"""Library path selection shared by discovery and output cleanup."""

from fnmatch import fnmatchcase
import re


RULES = ("include", "exclude")
MARKER = ".ffignore"
MOVE_RECORD_PREFIX = ".noctiflux-move-"
MOVE_STAGE_PREFIX = ".noctiflux-move-stage-"
RECYCLE_FOLDER = ".noctiflux-recycle"
FETCH_FOLDER = ".noctiflux-fetch"  # Downloads that are not complete yet.
_MOVE_DIRECTORY = re.compile(r"\.noctiflux-move-(?:[a-f0-9]{64}|stage-[a-f0-9]{32})")


def move_directory(name):
    """Whether this is one of our own folders, which a scan passes over."""
    return name in (RECYCLE_FOLDER, FETCH_FOLDER) or _MOVE_DIRECTORY.fullmatch(name) is not None


def rules_allow(root, relative, options, *, invalid=False):
    from file_properties import string_matches

    syntax = options.get("filter_syntax", {})

    def matches(field):
        patterns = options.get(field, [])
        if syntax.get(field) == "simple":
            full_name = str(root / relative)
            return any(pattern.strip() and string_matches(pattern, full_name) for pattern in patterns)
        return any(fnmatchcase(str(relative), pattern) for pattern in patterns)

    try:
        return not matches("exclude") and (not options.get("include") or matches("include"))
    except ValueError:
        return invalid


def extension_allows(name, extensions, *, simple=False):
    if not extensions:
        return True
    name = name.lower()
    if not simple:
        return any(name.endswith("." + ext.lower().removeprefix(".")) for ext in extensions)
    for extension in extensions:
        # A null entry interrupts the reference's ordered check.
        if extension is None:
            return False
        if not extension:
            continue
        suffix = extension if extension.startswith(".") else "." + extension
        if name.endswith(suffix.lower()):
            return True
    return False


def ignored_ancestor(folder):
    return any((path / MARKER).is_file() for path in (folder, *folder.parents))


def control_file(name):
    return name.lower().endswith((MARKER, ".fftemp"))
