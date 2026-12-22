"""The element registry: every built-in element, its ports, fields and wording."""
from functools import lru_cache
import json
import os
import re


@lru_cache(maxsize=1)
def registry():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "element_data.json")
    with open(path, encoding="utf-8") as stream:
        data = json.load(stream)
    import element_plugins
    for row in element_plugins.rows():
        if row["id"] in data["labels"]:
            raise ValueError(f"Plugin element {row['id']} uses a built-in identifier")
        data["elements"].append(row)
        data["labels"][row["id"]] = row["label"]
    return data


@lru_cache(maxsize=1)
def table():
    """Return every registered element by identifier."""
    data = registry()
    return {row["id"]: row for row in data["elements"] + data["modules"]}


def label(uid):
    """Return the registered display name, or None for an unregistered identifier."""
    return registry()["labels"].get(uid)


def short(uid):
    """Return the display name used for an element in logs and default step names."""
    return label(uid) or uid.rpartition(".")[2].replace("_", " ").title()


def outcomes(uid):
    """Return the names of an element's outcomes, in port order."""
    row = table().get(uid)
    return list(row["outcomes"]) if row else []


def field_help(uid):
    """Return the help text of an element's fields by field name."""
    row = table().get(uid)
    return {field["name"]: field["help"] for field in (row or {}).get("settings") or [] if field.get("help")}


def caption(uid):
    """Return the caption drawn on a placed element; empty when its own name is shown instead."""
    row = table().get(uid)
    if not row or row.get("caption") is False:
        return ""
    return row["label"]


SETTING_NAMES = {}


@lru_cache(maxsize=None)
def reference_settings(uid):
    """Stored names of the settings that point at a saved blueprint, module, worker or library."""
    row = table().get(uid) or {}
    return tuple(field["name"] for field in row.get("settings") or [] if field.get("kind") == "reference")


def setting_name(name):
    """The published name of a setting: lower case words joined by underscores."""
    if name in SETTING_NAMES:
        return SETTING_NAMES[name]
    name = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name)
    name = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", name)
    return re.sub(r"[\s-]+", "_", name).lower()


@lru_cache(maxsize=None)
def setting_names(uid):
    """Map each setting an element stores to its published name. Plugin elements keep their own names."""
    row = table().get(uid)
    if row is None or row.get("plugin"):
        return {}
    stored = [field["name"] for field in row.get("settings") or []] + list(row.get("defaults") or {})
    names = {}
    for name in stored:
        names.setdefault(name, setting_name(name))
    if len(set(names.values())) != len(names):
        raise ValueError(f"{uid}: two settings share a published name")
    return names


def publish_settings(uid, settings):
    names = setting_names(uid)
    result = {names.get(key, key): value for key, value in settings.items()}
    for stored in reference_settings(uid):
        target = settings.get(stored)
        if isinstance(target, dict) and isinstance(target.get("id"), str):
            result[names[stored]] = target["id"]
    return result


def stored_settings(uid, settings):
    names = {published: stored for stored, published in setting_names(uid).items()}
    result = {names.get(key, key): value for key, value in settings.items()}
    for stored in reference_settings(uid):
        if isinstance(result.get(stored), str):
            result[stored] = {"id": result[stored]}
    return result
