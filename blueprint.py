"""The Blueprint document: how a design is saved, exported and exchanged.

A blueprint lists its steps. Each step names an element, carries that element's settings and
says where each outcome leads, by outcome name::

    {"format": "noctiflux.blueprint", "id": "...", "name": "Video to HEVC", "kind": "process",
     "steps": [{"id": "...", "element": "video.is_hevc", "title": "Already there?", "at": [120, 230],
                "settings": {}, "routes": {"No": "<id of the next step>"}}]}

``decode`` turns a blueprint into the document the engine compiles, ``encode`` does the reverse.
"""
from uuid import UUID

import elements

FORMAT = "noctiflux.blueprint"
KINDS = ("process", "failure", "module", "drop")
REFERENCES = (("module:", "SubFlow:"), ("script:", "Script:"))
UNSET = "0001-01-01T00:00:00"
TOP = {"format", "id", "name", "summary", "author", "icon", "kind", "enabled", "default", "locked", "tags",
       "revision", "created", "modified", "variables", "inputs", "form", "outcomes", "drop", "steps", "requires"}
STEP = {"id", "element", "title", "at", "settings", "routes", "on_error", "color", "outcomes", "locked"}


class BlueprintError(ValueError):
    pass


def _element_out(uid):
    for ours, theirs in REFERENCES:
        if isinstance(uid, str) and uid.startswith(theirs):
            return ours + uid[len(theirs):]
    return uid


def _element_in(uid):
    for ours, theirs in REFERENCES:
        if uid.startswith(ours):
            return theirs + uid[len(ours):]
    return uid


INPUT_KINDS = ("text", "integer", "flag", "folder", "choice", "output", "slider", "amount")
INPUT_KEYS = {"name": "name", "description": "help", "default": "default", "options": "options",
              "min": "min", "max": "max", "required": "required", "inverse": "inverse",
              "show_if": "show_if", "show_value": "show_value", "show_unless": "show_unless",
              "fills": "fills", "suffix": "suffix"}
DROP_INPUT_KEYS = {"name": "name", "variable": "variable", "description": "help", "show_if": "show_if",
                   "show_value": "show_value", "type": "type", "data": "data"}


def _inputs_out(fields, drop):
    """Describe the inputs a module or a drop form asks for."""
    keys = DROP_INPUT_KEYS if drop else INPUT_KEYS
    result = []
    for field in fields or []:
        if not isinstance(field, dict):
            continue
        entry = {keys[key]: value for key, value in field.items() if key in keys and value is not None and value != ""
                 and (value is not False or key == "default")}
        if not drop:
            entry["kind"] = field.get("type", "text")
        result.append(entry | {key: value for key, value in field.items() if key not in keys and key != "type"})
    return result


def _inputs_in(fields, drop):
    if fields is None:
        return None
    if not isinstance(fields, list) or not all(isinstance(field, dict) for field in fields):
        raise BlueprintError("inputs must be a list of objects")
    keys = {published: stored for stored, published in (DROP_INPUT_KEYS if drop else INPUT_KEYS).items()}
    result = []
    for position, field in enumerate(fields, 1):
        entry = {keys.get(key, key): value for key, value in field.items() if key != "kind"}
        if not drop and "kind" in field:
            kind = field["kind"]
            if kind not in INPUT_KINDS:
                raise BlueprintError(f"Input {position}: kind must be one of " + ", ".join(INPUT_KINDS))
            entry["type"] = kind
        if not isinstance(entry.get("name"), str) or not entry["name"].strip():
            raise BlueprintError(f"Input {position}: give it a name")
        result.append(entry)
    return result


def _saved_type(element):
    """Saved modules and saved scripts are ordinary steps, never the source of a blueprint."""
    return "module" if element.startswith("SubFlow:") else "script" if element.startswith("Script:") else "source"


def _outcome_count(element, settings):
    """How many outcomes a step has when its own settings decide it, otherwise None."""
    settings = settings or {}
    declared = elements.table().get(element)
    if element == "logic.matches":
        return len(settings.get("match_conditions") or []) + 1
    if element == "docker.run":
        return len(settings.get("additional_outputs") or []) + 1
    if declared and any(field["name"] == "outputs" for field in declared["settings"]):
        count = settings.get("outputs")
        return count if type(count) is int and count > 0 else None
    return None


def _route_key(element, number):
    names = elements.outcomes(element)
    return names[number - 1] if 1 <= number <= len(names) else str(number)


def _route_number(element, key, where):
    names = elements.outcomes(element)
    if key in names:
        return names.index(key) + 1
    if isinstance(key, str) and key.isdecimal() and int(key) >= 1:
        return int(key)
    raise BlueprintError(f"{where}: '{key}' is not an outcome of {elements.short(element)}")


def encode(doc):
    """Describe an engine document as a blueprint."""
    properties = doc.get("properties") or {}
    result = {"format": FORMAT, "id": doc.get("id"), "name": doc.get("name"), "kind": doc.get("kind", "process")}
    optional = (("summary", doc.get("description") or properties.get("description")), ("author", properties.get("author")),
                ("icon", doc.get("icon")), ("tags", doc.get("tags")), ("variables", properties.get("variables")),
                ("inputs", _inputs_out(properties.get("fields"), False)),
                ("form", _inputs_out(doc.get("fields"), True) if doc.get("kind") == "drop" else None),
                ("outcomes", properties.get("outputs")), ("drop", doc.get("drop_options")))
    result.update({key: value for key, value in optional if value})
    result["enabled"] = bool(doc.get("enabled", False))
    for key, source in (("default", "default"), ("locked", "read_only")):
        if doc.get(source):
            result[key] = True
    if type(doc.get("revision")) is int:
        result["revision"] = doc["revision"]
    for key, source in (("created", "created"), ("modified", "modified")):
        if doc.get(source) and doc[source] != UNSET:
            result[key] = doc[source]
    steps = []
    for part in doc.get("steps") or []:
        element = part.get("element")
        step = {"id": part.get("id"), "element": _element_out(element)}
        if part.get("name"):
            step["title"] = part["name"]
        if isinstance(part.get("x"), (int, float)) and isinstance(part.get("y"), (int, float)):
            step["at"] = [part["x"], part["y"]]
        if part.get("settings"):
            step["settings"] = elements.publish_settings(element, part["settings"])
        routes = {_route_key(element, link["output"]): link["target"]
                  for link in part.get("links") or [] if isinstance(link, dict)}
        if routes:
            step["routes"] = routes
        failure = part.get("error_link")
        if isinstance(failure, dict) and failure.get("target"):
            step["on_error"] = failure["target"]
        declared = elements.table().get(element)
        if type(part.get("outputs")) is int and (declared is None or declared["outputs"] != part["outputs"]):
            step["outcomes"] = part["outputs"]
        if part.get("color"):
            step["color"] = part["color"]
        if part.get("read_only"):
            step["locked"] = True
        steps.append(step)
    result["steps"] = steps
    return result


def is_blueprint(value):
    return isinstance(value, dict) and value.get("format") == FORMAT


def decode(blueprint):
    """Turn a blueprint into the document the engine compiles. Raises BlueprintError with a plain reason."""
    if not is_blueprint(blueprint):
        raise BlueprintError("Not a Noctiflux blueprint")
    if set(blueprint) - TOP:
        raise BlueprintError("Unknown blueprint entries: " + ", ".join(sorted(set(blueprint) - TOP)))
    name = blueprint.get("name")
    if not isinstance(name, str) or not name.strip():
        raise BlueprintError("A blueprint needs a name")
    if blueprint.get("kind", "process") not in KINDS:
        raise BlueprintError("Blueprint kind must be one of: " + ", ".join(KINDS))
    kind = blueprint.get("kind", "process")
    steps = blueprint.get("steps")
    if not isinstance(steps, list) or not all(isinstance(step, dict) for step in steps):
        raise BlueprintError("A blueprint needs a list of steps")
    known = set()
    for position, step in enumerate(steps, 1):
        where = f"Step {position}"
        if set(step) - STEP:
            raise BlueprintError(f"{where}: unknown entries: " + ", ".join(sorted(set(step) - STEP)))
        if not isinstance(step.get("id"), str) or not step["id"] or step["id"] in known:
            raise BlueprintError(f"{where}: every step needs its own id")
        if not isinstance(step.get("element"), str) or not step["element"]:
            raise BlueprintError(f"{where}: missing element")
        known.add(step["id"])
    parts = []
    for position, step in enumerate(steps, 1):
        where = f"Step {position}"
        element = _element_in(step["element"])
        declared = elements.table().get(element)
        routes = step.get("routes") or {}
        if not isinstance(routes, dict):
            raise BlueprintError(f"{where}: routes must map outcomes to steps")
        links = []
        for key, target in routes.items():
            if target not in known:
                raise BlueprintError(f"{where}: outcome '{key}' leads to a step that does not exist")
            links.append({"input": 1, "output": _route_number(element, key, where), "target": target})
        if len({link["output"] for link in links}) != len(links):
            raise BlueprintError(f"{where}: an outcome is routed twice")
        links.sort(key=lambda link: link["output"])
        failure = step.get("on_error")
        if failure is not None and failure not in known:
            raise BlueprintError(f"{where}: on_error leads to a step that does not exist")
        at = step.get("at") or [0, 0]
        if (not isinstance(at, list) or len(at) != 2
                or not all(isinstance(value, (int, float)) and not isinstance(value, bool) for value in at)):
            raise BlueprintError(f"{where}: 'at' must be two numbers")
        settings = step.get("settings")
        if settings is not None and not isinstance(settings, dict):
            raise BlueprintError(f"{where}: settings must be an object")
        if settings:
            settings = elements.stored_settings(element, settings)
        outputs = _outcome_count(element, settings) or step.get("outcomes", declared["outputs"] if declared else max([link["output"] for link in links], default=0))
        parts.append({"id": step["id"], "name": step.get("title") or "", "color": step.get("color"),
                      "read_only": bool(step.get("locked", False)), "element": element,
                      "x": at[0], "y": at[1], "icon": None, "label": None,
                      "inputs": declared["inputs"] if declared else 1, "outputs": outputs, "custom_color": None,
                      "links": links or None,
                      "type": declared["type"] if declared else _saved_type(element), "settings": settings if settings else None})
        if failure:
            parts[-1]["error_link"] = {"input": 1, "output": -1, "target": failure}
    identifier = blueprint.get("id")
    if identifier is not None:
        try:
            identifier = str(UUID(identifier))
        except (ValueError, TypeError, AttributeError):
            raise BlueprintError("Blueprint id must be a UUID") from None
    properties = {"outputs": blueprint.get("outcomes") if kind == "module" else None,
                  "fields": _inputs_in(blueprint.get("inputs"), False) or [],
                  "variables": blueprint.get("variables") or {}}
    if blueprint.get("author"):
        properties["author"] = blueprint["author"]
    doc = {"name": name, "created": blueprint.get("created") or UNSET, "modified": blueprint.get("modified") or UNSET,
           "enabled": bool(blueprint.get("enabled", False)), "revision": blueprint.get("revision", 0), "kind": kind,
           "tags": blueprint.get("tags"), "read_only": bool(blueprint.get("locked", False)),
           "default": bool(blueprint.get("default", False)), "description": blueprint.get("summary") or "",
           "icon": blueprint.get("icon"), "properties": properties,
           "fields": _inputs_in(blueprint.get("form"), True) if kind == "drop" else None, "drop_options": blueprint.get("drop"),
           "steps": parts}
    if identifier is not None:
        doc = {"id": identifier, **doc}
    return doc
