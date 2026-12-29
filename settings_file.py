"""Settings from a YAML file (NOCTIFLUX_SETTINGS_FILE), for servers that are set up by a script or kept in a repository.

An entry is applied when it is new or has changed in the file, so a change that is made on the page stays until the
entry itself changes. Nothing is removed when an entry leaves the file.
"""
from contextlib import closing
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import time

import api_calls
import libraries
import library_api
import plugin_settings
import public_api

STORAGE_SCHEMAS = (("settings_file_entries", "CREATE TABLE IF NOT EXISTS settings_file_entries(name TEXT PRIMARY KEY, digest TEXT NOT NULL, problem TEXT NOT NULL, applied REAL NOT NULL)"),)
LIMIT = 8 * 1024 * 1024
SECTIONS = ("variables", "integrations", "blueprints", "libraries")
OUTSIDE = re.compile(r"\$\{(file:)?([^{}]+)\}")
log = logging.getLogger("server")


def setup(con):
    for _, schema in STORAGE_SCHEMAS:
        con.execute(schema)


def location():
    value = os.environ.get("NOCTIFLUX_SETTINGS_FILE", "").strip()
    return Path(value) if value else None


def read(path):
    import yaml

    if path.stat().st_size > LIMIT:
        raise ValueError("The settings file is too large")
    try:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as error:
        where = getattr(error, "problem_mark", None)
        raise ValueError(f"The settings file is not valid YAML{f' (line {where.line + 1})' if where else ''}") from None
    document = {} if document is None else document
    if not isinstance(document, dict) or set(document) - set(SECTIONS):
        raise ValueError("The settings file may only have these parts: " + ", ".join(SECTIONS))
    for name in ("variables", "integrations"):
        if not isinstance(document.get(name) or {}, dict):
            raise ValueError(f"{name} is a list of names with their values")
    for name in ("blueprints", "libraries"):
        if not isinstance(document.get(name) or [], list):
            raise ValueError(f"Start each entry of {name} with a dash")
    return document


def filled(value):
    """${NAME} is an environment variable, ${file:/run/secrets/name} is what a file holds."""
    if isinstance(value, dict):
        return {key: filled(inner) for key, inner in value.items()}
    if isinstance(value, list):
        return [filled(inner) for inner in value]
    if not isinstance(value, str):
        return value

    def fetch(match):
        if match[1]:
            try:
                return Path(match[2]).read_text(encoding="utf-8").strip()
            except (OSError, UnicodeError):
                raise ValueError(f"The file {match[2]} cannot be read") from None
        if match[2] not in os.environ:
            raise ValueError(f"The environment variable {match[2]} is not set")
        return os.environ[match[2]]
    return OUTSIDE.sub(fetch, value)


def text(value):
    """YAML reads 5 and yes as a number and a truth value. Variables are texts."""
    return value if isinstance(value, str) else json.dumps(value) if isinstance(value, (bool, dict, list)) else "" if value is None else str(value)


def entries(document, folder):
    """Each entry as its key, a function that applies it, and what it says."""
    for name, value in (document.get("variables") or {}).items():
        yield f"variables: {name}", save_variable, (str(name), value)
    for name, value in (document.get("integrations") or {}).items():
        yield f"integrations: {name}", save_integration, (str(name), value)
    for number, value in enumerate(document.get("blueprints") or [], 1):
        if isinstance(value, dict) and set(value) == {"file"} and isinstance(value["file"], str):
            try:
                value = json.loads((folder / value["file"]).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                yield f"blueprints: {value['file']}", refuse, ("This blueprint file cannot be read",)
                continue
        yield f"blueprints: {value.get('name') if isinstance(value, dict) else number}", save_blueprint, (value,)
    for number, value in enumerate(document.get("libraries") or [], 1):
        yield f"libraries: {value.get('name') if isinstance(value, dict) else number}", save_library, (value,)


def refuse(con, call, problem):
    raise ValueError(problem)


def save_variable(con, call, name, value):
    value = {"name": name, "value": text(filled(value))}
    found = next((row for row in call("GET", "/api/variables") if row["name"] == name), None)
    if found is None:
        call("POST", "/api/variables", value)
    elif found["value"] != value["value"]:
        call("PUT", "/api/variables/" + found["id"], value)


def save_integration(con, call, name, value):
    if not isinstance(value, dict):
        raise ValueError("Write the fields of this integration below its name")
    schema = {field["name"]: field["kind"] for field in plugin_settings.lookup(con, name)[2]}
    model = {}
    for key, given in filled(value).items():
        if schema.get(key) == "mapping":
            if not isinstance(given, dict):
                raise ValueError(f"{key} is a list of paths there with the paths here")
            given = [{"Key": str(there), "Value": str(here)} for there, here in given.items()]
        model[key] = given if schema.get(key) in ("mapping", "boolean") else text(given)
    with con:
        con.execute("BEGIN IMMEDIATE")
        plugin_settings.save(con, name, {"values": model})


def save_blueprint(con, call, value):
    if not isinstance(value, dict) or not isinstance(value.get("name"), str):
        raise ValueError("Give the blueprint a name, or name its file")
    found = [row for row in call("GET", "/api/blueprints") if row["name"].casefold() == value["name"].strip().casefold()]
    if len(found) > 1:
        raise ValueError("More than one blueprint has this name")
    plain = {key: inner for key, inner in value.items() if key not in ("id", "revision", "created", "modified")}
    if found:
        call("PUT", "/api/blueprints", {"enabled": True, **plain, "id": found[0]["id"]})
    else:
        call("POST", "/api/blueprints/import", plain)


def save_library(con, call, value):
    if not isinstance(value, dict) or not isinstance(value.get("name"), str):
        raise ValueError("Give the library a name")
    value = filled(value)
    blueprints = call("GET", "/api/blueprints")
    for key in ("blueprint", "formula"):
        if value.get(key):
            found = [row for row in blueprints if value[key] in (row["id"], row["name"])]
            if len(found) != 1:
                raise ValueError(f"There is no single blueprint named {value[key]}")
            value[key] = found[0]["id"]
    found = next((row for row in call("GET", "/api/libraries") if row["name"].casefold() == value["name"].strip().casefold()), None)
    if found:
        call("PUT", "/api/libraries/" + found["id"], value)
    else:
        call("POST", "/api/libraries", value)


def apply(database, data, wake):
    """Apply what is new or changed. One entry that is wrong does not stop the others."""
    path = location()
    if path is None:
        return []
    document = read(path)
    done = []
    with closing(database()) as con:
        def call(method, address, body=None):
            return api_calls.run(con, method, address, body, data=data, wake=wake, db=database, actor=("Settings file", "api"))

        known = {name: (digest, problem) for name, digest, problem in con.execute("SELECT name,digest,problem FROM settings_file_entries").fetchall()}
        seen = set()
        for name, save, values in entries(document, path.parent):
            if name in seen:
                save, values = refuse, ("This name is used twice in the file",)
            seen.add(name)
            digest = hashlib.sha256(json.dumps([save.__name__, values], sort_keys=True, default=str).encode()).hexdigest()
            if known.get(name) == (digest, ""):
                continue
            problem = ""
            try:
                save(con, call, *values)
            except (ValueError, OSError, TypeError, KeyError) as error:
                problem = str(error) or "This entry is not valid"
                log.error("Settings file, %s: %s", name, problem)
            finally:
                con.rollback()
            with con:
                con.execute("""INSERT INTO settings_file_entries VALUES(?,?,?,?)
                    ON CONFLICT(name) DO UPDATE SET digest=excluded.digest,problem=excluded.problem,applied=excluded.applied""", (name, digest, problem, time.time()))
            done.append({"name": name, "problem": problem})
        with con:
            for name in set(known) - seen:
                con.execute("DELETE FROM settings_file_entries WHERE name=?", (name,))
    return done


def start(database, data, wake):
    """Before the first job: a server that is set up by its file must not start work with old settings."""
    if location() is None:
        return
    try:
        done = apply(database, data, wake)
        log.info("Settings file: %d entries applied, %d with a problem", sum(not row["problem"] for row in done), sum(bool(row["problem"]) for row in done))
    except (ValueError, OSError) as error:
        log.error("The settings file was not applied: %s", error)


def details(con):
    return {"path": str(location() or ""), "entries": [{"name": name, "problem": problem, "applied": applied} for name, problem, applied in
                                                       con.execute("SELECT name,problem,applied FROM settings_file_entries ORDER BY name").fetchall()]}


def tidy(value):
    if isinstance(value, dict):
        return {key: tidy(inner) for key, inner in value.items() if inner is not None}
    return value


def export(con, database, data):
    """The settings of now as such a file. Passwords and tokens are left as names of environment variables."""
    import yaml

    def call(method, address):
        return api_calls.run(con, method, address, data=data, wake=None, db=database)

    document = {"variables": {row["name"]: row["value"] for row in call("GET", "/api/variables")}, "integrations": {}, "blueprints": [], "libraries": []}
    for entry in plugin_settings.catalog():
        shown = plugin_settings.editor(con, entry["name"])
        fields = {key: {row["Key"]: row["Value"] or "" for row in value} if isinstance(value, list) else value for key, value in shown["values"].items() if value not in ("", [], None)}
        fields.update({key: "${" + re.sub(r"[^A-Z0-9]+", "_", f"{entry['name']}_{key}".upper()) + "}" for key in shown["stored"]})
        if fields:
            document["integrations"][entry["name"]] = fields
    names = {}
    for row in call("GET", "/api/blueprints"):
        names[row["id"]] = row["name"]
        blueprint = call("GET", "/api/blueprints/" + row["id"])
        document["blueprints"].append({key: value for key, value in blueprint.items() if key not in ("id", "revision", "created", "modified")})
    for row in call("GET", "/api/libraries"):
        if row["id"] == libraries.MANUAL_LIBRARY_UID:
            continue
        library = tidy({key: value for key, value in row.items() if key in library_api.TOP})
        library.get("scan", {}).pop("last", None)
        for key in ("blueprint", "formula"):
            if library.get(key):
                library[key] = names.get(library[key], library[key])
        document["libraries"].append(library)
    head = "# The settings of a Noctiflux server. Set NOCTIFLUX_SETTINGS_FILE to the path of this file.\n# Accounts, Settings pages and Storage places are not in it.\n"
    return head + yaml.safe_dump({key: value for key, value in document.items() if value}, sort_keys=False, allow_unicode=True, width=1000)
