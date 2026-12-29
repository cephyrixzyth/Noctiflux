"""The languages of the console: the ones that come with it, and files in the "languages" folder of the data folder.

A file maps the English text to the translated one, and {} stands for a part that changes. What a file leaves out
stays English. A file of your own adds to the one that comes with Noctiflux and wins over it.
"""
import json
import logging
from pathlib import Path
import re

OWN = Path(__file__).with_name("languages")
CODE = re.compile(r"[a-z]{2,3}(-[A-Za-z0-9]{2,8})?")
LIMIT = 2 * 1024 * 1024


def load(path):
    try:
        if path.stat().st_size > LIMIT:
            raise ValueError("too large")
        document = json.loads(path.read_text(encoding="utf-8"))
        texts = document["texts"]
        if not isinstance(document["name"], str) or not isinstance(texts, dict) or not all(isinstance(value, str) for value in texts.values()):
            raise ValueError("name or texts are missing")
        return document["name"][:60], texts
    except (OSError, ValueError, KeyError, TypeError) as error:
        logging.getLogger("server").warning("The language file %s cannot be used: %s", path.name, error)
        return None


def read(data, code=""):
    """All languages by name, or the texts of one."""
    files = {}
    for folder in (OWN, data / "languages"):
        for path in sorted(folder.glob("*.json")) if folder.is_dir() else ():
            if CODE.fullmatch(path.stem) and (not code or path.stem == code):
                files.setdefault(path.stem, []).append(path)
    found = {}
    for name, paths in files.items():
        known = [document for path in paths if (document := load(path))]
        if known:
            found[name] = {"name": known[-1][0], "texts": {key: value for _, texts in known for key, value in texts.items()}}
    if code:
        return found.get(code)
    return [{"code": name, "name": entry["name"]} for name, entry in sorted(found.items(), key=lambda item: item[1]["name"].casefold())]
