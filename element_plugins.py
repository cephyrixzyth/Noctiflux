"""Operator-installed elements written in Python.

A plugin is a folder holding ``plugin.json`` and ``plugin.py``. The folders live under the
directory named by ``HELLFILES_ELEMENT_PLUGINS``. Only someone with access to that directory
on the server or worker can install one; nothing uploaded through the interface is loaded.

``plugin.json``::

    {"id": "acme", "name": "Acme tools",
     "elements": [{"id": "acme.stamp", "label": "Stamp File", "group": "Acme",
                   "icon": "fas fa-stamp", "outcomes": ["Stamped", "Skipped"],
                   "fields": [{"name": "Text", "kind": "text", "default": "", "help": "Text to add."}]}]}

``plugin.py`` defines one function per element, named after the part of the element id that
follows the plugin id (``stamp`` above, dots become underscores). It receives a ``Step`` and
returns the outcome to follow: its number counted from 1, its name, or nothing for the first.
Raising an exception fails the step.
"""
from functools import lru_cache
import importlib.util
import json
import os
from pathlib import Path
import re

IDENTIFIER = re.compile(r"[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*")
FIELD = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}")
# kind -> (accepted Python types, editor input, default)
KINDS = {"text": ((str,), 13, ""), "flag": ((bool,), 2, False), "integer": ((int,), 6, 0),
         "decimal": ((int, float), 7, 0), "choice": ((str,), 3, ""), "list": ((list,), 8, [])}
MAX_OUTCOMES = 10


class PluginError(ValueError):
    pass


class Step:
    """What a plugin function may read and change while its step runs."""

    def __init__(self, element, settings, file, variables, log):
        self.element = element
        self.settings = settings
        self.file = file
        self.variables = variables
        self._log = log
        self.new_file = None

    def log(self, message):
        """Add a line to the run's log."""
        self._log(str(message))

    def use_file(self, path):
        """Continue the run with another file."""
        self.new_file = os.fspath(path)


def _field(plugin, raw):
    if not isinstance(raw, dict) or not isinstance(raw.get("name"), str) or not FIELD.fullmatch(raw["name"]):
        raise PluginError(f"{plugin}: a setting needs a plain name")
    kind = raw.get("kind", "text")
    if kind not in KINDS:
        raise PluginError(f"{plugin}: setting {raw['name']} has an unknown kind")
    types, _, fallback = KINDS[kind]
    default = raw.get("default", fallback)
    if type(default) is bool and kind != "flag" or not isinstance(default, types):
        raise PluginError(f"{plugin}: the default of {raw['name']} does not fit its kind")
    options = raw.get("options") or []
    if kind == "choice" and (not options or not all(isinstance(option, str) for option in options)):
        raise PluginError(f"{plugin}: choice setting {raw['name']} needs text options")
    return {"name": raw["name"], "kind": kind, "default": default, "options": list(options),
            "help": raw.get("help") if isinstance(raw.get("help"), str) else None}


def _load(folder):
    manifest = json.loads((folder / "plugin.json").read_text(encoding="utf-8"))
    plugin = manifest.get("id") if isinstance(manifest, dict) else None
    if not isinstance(plugin, str) or not IDENTIFIER.fullmatch(plugin) or "." in plugin:
        raise PluginError(f"{folder.name}: plugin.json needs a lowercase id")
    source = folder / "plugin.py"
    spec = importlib.util.spec_from_file_location("hellfiles_plugin_" + plugin, source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    found = {}
    for raw in manifest.get("elements") or []:
        uid = raw.get("id") if isinstance(raw, dict) else None
        if not isinstance(uid, str) or not IDENTIFIER.fullmatch(uid) or not uid.startswith(plugin + "."):
            raise PluginError(f"{plugin}: element ids must start with '{plugin}.'")
        function = getattr(module, uid[len(plugin) + 1:].replace(".", "_"), None)
        if not callable(function):
            raise PluginError(f"{plugin}: plugin.py has no function for {uid}")
        outcomes = raw.get("outcomes") or ["Done"]
        if (not isinstance(outcomes, list) or not 1 <= len(outcomes) <= MAX_OUTCOMES
                or not all(isinstance(name, str) and name for name in outcomes) or len(set(outcomes)) != len(outcomes)):
            raise PluginError(f"{plugin}: {uid} needs 1 to {MAX_OUTCOMES} distinct outcome names")
        fields = [_field(plugin, field) for field in raw.get("fields") or []]
        if len({field["name"] for field in fields}) != len(fields):
            raise PluginError(f"{plugin}: {uid} repeats a setting name")
        label = raw.get("label")
        found[uid] = {"uid": uid, "label": label if isinstance(label, str) and label else uid,
                      "group": raw.get("group") if isinstance(raw.get("group"), str) else manifest.get("name") or plugin,
                      "icon": raw.get("icon") if isinstance(raw.get("icon"), str) else "fas fa-puzzle-piece",
                      "outcomes": outcomes, "fields": fields, "function": function, "plugin": plugin}
    return found


@lru_cache(maxsize=1)
def installed():
    """Return every plugin element by identifier. Loaded once per process."""
    configured = os.environ.get("HELLFILES_ELEMENT_PLUGINS")
    if not configured:
        return {}
    found = {}
    for folder in sorted(path for path in Path(configured).resolve(strict=True).iterdir()
                         if (path / "plugin.json").is_file()):
        for uid, element in _load(folder).items():
            if uid in found:
                raise PluginError(f"{uid} is defined by two plugins")
            found[uid] = element
    return found


def owns(kind):
    return isinstance(kind, str) and kind in installed()


def rows():
    """Describe the plugin elements in the shape the element registry uses."""
    result = []
    for element in installed().values():
        fields = []
        for order, field in enumerate(element["fields"]):
            row = {"order": order, "type": field["kind"], "name": field["name"], "inputType": KINDS[field["kind"]][1]}
            if field["options"]:
                row["parameters"] = {"Options": [{"Label": option, "Value": option} for option in field["options"]]}
            if field["help"]:
                row["help"] = field["help"]
            fields.append(row)
        outputs = len(element["outcomes"])
        result.append({"uid": element["uid"], "name": element["label"], "group": element["group"],
                       "icon": element["icon"], "type": 3 if outputs > 1 else 2, "inputs": 1, "outputs": outputs,
                       "outcomes": list(element["outcomes"]), "fields": fields, "tabs": [],
                       "model": {field["name"]: field["default"] for field in element["fields"]},
                       "noEditorOnAdd": not fields, "plugin": element["plugin"]})
    return result


def settings(kind, model):
    """Return the checked settings for a step, with defaults filled in."""
    element = installed()[kind]
    if not isinstance(model, dict):
        raise PluginError("Settings must be an object")
    known = {field["name"]: field for field in element["fields"]}
    if set(model) - set(known):
        raise PluginError("Unknown setting: " + ", ".join(sorted(set(model) - set(known))))
    result = {}
    for name, field in known.items():
        value = model.get(name)
        if value is None:
            value = field["default"]
        types = KINDS[field["kind"]][0]
        if type(value) is bool and field["kind"] != "flag" or not isinstance(value, types):
            raise PluginError(f"Setting {name} must be {field['kind']}")
        if field["kind"] == "choice" and value not in field["options"] and value != field["default"]:
            raise PluginError(f"Setting {name} is not one of its options")
        result[name] = list(value) if isinstance(value, list) else value
    return result


def outputs(kind, model):
    """Return the number of outcomes, or None when the settings are not valid."""
    try:
        settings(kind, model)
    except PluginError:
        return None
    return len(installed()[kind]["outcomes"])


def run(kind, model, file, variables, log):
    """Run one plugin step. Returns the outcome number and the file to continue with, if it changed."""
    element = installed()[kind]
    step = Step(kind, settings(kind, model), file, variables, log)
    chosen = element["function"](step)
    names = element["outcomes"]
    if chosen is None:
        port = 1
    elif type(chosen) is int and 1 <= chosen <= len(names):
        port = chosen
    elif isinstance(chosen, str) and chosen in names:
        port = names.index(chosen) + 1
    else:
        raise PluginError(f"{element['label']} returned an outcome it does not declare: {chosen!r}")
    return port, step.new_file
