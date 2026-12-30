"""The languages of the console: the ones that come with it, and files in the "languages" folder of the data folder.

A file maps the English text to the translated one, and {} stands for a part that changes ({2} for the second one).
What a file leaves out stays English. A regional version names the language it starts from as its "base" and holds
only what differs. A file of your own adds to the one that comes with Noctiflux and wins over it.
"""
from contextlib import closing
from functools import lru_cache
import html
import json
import logging
from pathlib import Path
import re
import sqlite3

import console_preferences

OWN = Path(__file__).with_name("languages")
CODE = re.compile(r"[a-z]{2,3}(-[A-Za-z0-9]{2,8})?")
LIMIT = 2 * 1024 * 1024
ENGLISH, ENGLISH_NAME = "en", "English (United States)"
# The row of console_preferences that holds the language of the server. No account has an empty name.
SERVER = ("", "server-language")


@lru_cache(64)
def parsed(path, _changed):
    document = json.loads(path.read_text(encoding="utf-8"))
    texts, base = document["texts"], document.get("base", "")
    if not isinstance(document["name"], str) or not isinstance(texts, dict) or not all(isinstance(value, str) for value in texts.values()):
        raise ValueError("name or texts are missing")
    if not isinstance(base, str) or base and not CODE.fullmatch(base):
        raise ValueError("the base is not a language")
    return document["name"][:60], base, texts


def load(path):
    try:
        about = path.stat()
        if about.st_size > LIMIT:
            raise ValueError("too large")
        return parsed(path, (about.st_mtime_ns, about.st_size))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        logging.getLogger("server").warning("The language file %s cannot be used: %s", path.name, error)
        return None


def files(data):
    found = {}
    for folder in (OWN, data / "languages"):
        for path in sorted(folder.glob("*.json")) if folder.is_dir() else ():
            if CODE.fullmatch(path.stem):
                found.setdefault(path.stem, []).append(path)
    return found


def read(data, code=""):
    """All languages by name, or the texts of one."""
    paths = files(data)
    if not code:
        names = {name: known[-1][0] for name, own in paths.items() if (known := [document for path in own if (document := load(path))])}
        names.setdefault(ENGLISH, ENGLISH_NAME)
        return [{"code": name, "name": names[name]} for name in sorted(names, key=lambda name: names[name].casefold())]
    name, layers, seen = "", [], set()
    while code and code not in seen:
        seen.add(code)
        known = [document for path in paths.get(code, ()) if (document := load(path))]
        if not known:
            break
        name = name or known[-1][0]
        layers.append({text: other for _, _, texts in known for text, other in texts.items()})
        code = next((base for _, base, _ in reversed(known) if base), "")
    if not layers:
        return None
    return {"name": name, "texts": {text: other for layer in reversed(layers) for text, other in layer.items()}}


def server(con):
    """The language of the sign-in page, the portal and everybody without a choice of their own."""
    row = con.execute("SELECT value FROM console_preferences WHERE account=? AND part=?", SERVER).fetchone()
    code = json.loads(row[0]).get("code") if row else None
    return code if isinstance(code, str) and CODE.fullmatch(code) else ENGLISH


def choose(con, data, code):
    if not isinstance(code, str) or code not in {entry["code"] for entry in read(data)}:
        raise ValueError("Choose a language from the list")
    console_preferences.put(con, *SERVER, {"code": code})


SPLIT = re.compile(r"(<script\b.*?</script>|<style\b.*?</style>|<!--.*?-->|<[^>]*>)", re.S | re.I)
PIECES = re.compile(r"( · |(?<=[.?!]) (?=[A-Z“]))")
LABELS = re.compile(r'(\s(?:placeholder|aria-label|title|alt)=")([^"]*)(")')


def gap(key):
    """What {} may hold. A text that is little more than its gaps, such as "{} to {}", would also fit half of all sentences."""
    return r"(\S+(?: \S+){0,2}?)" if key.count("{}") > 1 and len(re.sub(r"\{\}|[^A-Za-z]", "", key)) < 5 else "(.{1,300}?)"


def page(body, code, data):
    """An HTML page in the language of the server. A page with language.js translates itself and only learns the language."""
    if code == ENGLISH:
        return body
    text = body.decode("utf-8")
    if "/language.js" in text:
        return text.replace("<html ", f'<html data-language="{code}" ', 1).encode()
    known = read(data, code)
    if not known:
        return body
    texts = known["texts"]

    def sentence(plain):
        if plain in texts:
            return texts[plain]
        for key, found in texts.items():
            if "{}" in key and (match := re.fullmatch(gap(key).join(map(re.escape, key.split("{}"))), plain)):
                parts = iter(match.groups())
                return re.sub(r"\{(\d?)\}", lambda hole: match[int(hole[1])] if hole[1] else next(parts), found)
        return None

    def other(part):
        plain = html.unescape(" ".join(part.split()))
        found = texts.get(plain)
        if found is None:
            pieces = PIECES.split(plain)
            known = [sentence(piece) for piece in pieces]
            if not any(known):
                return part
            found = "".join(piece if made is None else made for piece, made in zip(pieces, known))
        return part[:len(part) - len(part.lstrip())] + html.escape(found, quote=True) + part[len(part.rstrip()):]

    parts = SPLIT.split(text)
    for index, part in enumerate(parts):
        if index % 2 == 0:
            parts[index] = other(part) if part.strip() else part
        elif not part.lower().startswith(("<script", "<style", "<!")):
            parts[index] = LABELS.sub(lambda match: match[1] + other(match[2]) + match[3], part)
    return "".join(parts).replace('<html lang="en"', f'<html lang="{code}"', 1).encode()


def server_page(db, body, data):
    try:
        with closing(db()) as con:
            code = server(con)
        return page(body, code, data)
    except (sqlite3.Error, ValueError):
        # A page in English is better than none, for example while the database is being switched.
        return body
