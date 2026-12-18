"""The Blueprint document: how a design is saved, exported and exchanged.

A blueprint lists its steps. Each step names an element, carries that element's settings and
says where each outcome leads, by outcome name::

    {"format": "hellfiles.blueprint", "id": "...", "name": "Video to HEVC", "kind": "process",
     "steps": [{"id": "...", "element": "video.is_hevc", "title": "Already there?", "at": [120, 230],
                "settings": {}, "routes": {"No": "<id of the next step>"}}]}

``decode`` turns a blueprint into the document the engine compiles, ``encode`` does the reverse.
"""
from uuid import UUID

import elements

FORMAT = "hellfiles.blueprint"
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


INPUT_KINDS = {0: "text", 1: "integer", 2: "flag", 3: "folder", 4: "choice", 6: "slider"}
INPUT_KEYS = {"Name": "name", "Description": "help", "DefaultValue": "default", "Options": "options",
              "IntMinimum": "min", "IntMaximum": "max", "Required": "required", "Inverse": "inverse",
              "IfName": "show_if", "IfValue": "show_value", "IfNot": "show_unless",
              "FlowElementField": "fills", "Suffix": "suffix"}
DROP_INPUT_KEYS = {"Name": "name", "Variable": "variable", "Description": "help", "ConditionField": "show_if",
                   "ConditionValue": "show_value", "Type": "type", "Data": "data"}


def _inputs_out(fields, drop):
    """Describe the inputs a module or a drop form asks for."""
    keys = DROP_INPUT_KEYS if drop else INPUT_KEYS
    result = []
    for field in fields or []:
        if not isinstance(field, dict):
            continue
        entry = {keys[key]: value for key, value in field.items() if key in keys and value is not None and value != ""
                 and (value is not False or key == "DefaultValue")}
        if not drop:
            entry["kind"] = INPUT_KINDS.get(field.get("Type", 0), field.get("Type", 0))
        result.append(entry | {key: value for key, value in field.items() if key not in keys and key != "Type"})
    return result


def _inputs_in(fields, drop):
    if fields is None:
        return None
    if not isinstance(fields, list) or not all(isinstance(field, dict) for field in fields):
        raise BlueprintError("inputs must be a list of objects")
    keys = {published: stored for stored, published in (DROP_INPUT_KEYS if drop else INPUT_KEYS).items()}
    kinds = {name: number for number, name in INPUT_KINDS.items()}
    result = []
    for position, field in enumerate(fields, 1):
        entry = {keys.get(key, key): value for key, value in field.items() if key != "kind"}
        if not drop and "kind" in field:
            kind = field["kind"]
            if kind not in kinds and type(kind) is not int:
                raise BlueprintError(f"Input {position}: kind must be one of " + ", ".join(kinds))
            entry["Type"] = kinds.get(kind, kind)
        if not isinstance(entry.get("Name"), str) or not entry["Name"].strip():
            raise BlueprintError(f"Input {position}: give it a name")
        result.append(entry)
    return result


def _saved_type(element):
    """Saved modules and saved scripts are ordinary steps, never the source of a blueprint."""
    return 10 if element.startswith("SubFlow:") else 9 if element.startswith("Script:") else 0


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
    properties = doc.get("Properties") or {}
    result = {"format": FORMAT, "id": doc.get("Uid"), "name": doc.get("Name"), "kind": KINDS[doc.get("Type", 0)]}
    optional = (("summary", doc.get("Description") or properties.get("Description")), ("author", properties.get("Author")),
                ("icon", doc.get("Icon")), ("tags", doc.get("Tags")), ("variables", properties.get("Variables")),
                ("inputs", _inputs_out(properties.get("Fields"), False)),
                ("form", _inputs_out(doc.get("Fields"), True) if doc.get("Type") == 3 else None),
                ("outcomes", properties.get("Outputs")), ("drop", doc.get("FileDropOptions")))
    result.update({key: value for key, value in optional if value})
    result["enabled"] = bool(doc.get("Enabled", False))
    for key, source in (("default", "Default"), ("locked", "ReadOnly")):
        if doc.get(source):
            result[key] = True
    if type(doc.get("Revision")) is int:
        result["revision"] = doc["Revision"]
    for key, source in (("created", "DateCreated"), ("modified", "DateModified")):
        if doc.get(source) and doc[source] != UNSET:
            result[key] = doc[source]
    steps = []
    for part in doc.get("steps") or []:
        element = part.get("element")
        step = {"id": part.get("Uid"), "element": _element_out(element)}
        if part.get("Name"):
            step["title"] = part["Name"]
        if isinstance(part.get("x"), (int, float)) and isinstance(part.get("y"), (int, float)):
            step["at"] = [part["x"], part["y"]]
        if part.get("settings"):
            step["settings"] = elements.publish_settings(element, part["settings"])
        routes = {_route_key(element, link["Output"]): link["target"]
                  for link in part.get("links") or [] if isinstance(link, dict)}
        if routes:
            step["routes"] = routes
        failure = part.get("error_link")
        if isinstance(failure, dict) and failure.get("target"):
            step["on_error"] = failure["target"]
        declared = elements.table().get(element)
        if type(part.get("Outputs")) is int and (declared is None or declared["outputs"] != part["Outputs"]):
            step["outcomes"] = part["Outputs"]
        if part.get("Color"):
            step["color"] = part["Color"]
        if part.get("ReadOnly"):
            step["locked"] = True
        steps.append(step)
    result["steps"] = steps
    return result


def is_blueprint(value):
    return isinstance(value, dict) and value.get("format") == FORMAT


def decode(blueprint):
    """Turn a blueprint into the document the engine compiles. Raises BlueprintError with a plain reason."""
    if not is_blueprint(blueprint):
        raise BlueprintError("Not a Hellfiles blueprint")
    if set(blueprint) - TOP:
        raise BlueprintError("Unknown blueprint entries: " + ", ".join(sorted(set(blueprint) - TOP)))
    name = blueprint.get("name")
    if not isinstance(name, str) or not name.strip():
        raise BlueprintError("A blueprint needs a name")
    if blueprint.get("kind", "process") not in KINDS:
        raise BlueprintError("Blueprint kind must be one of: " + ", ".join(KINDS))
    kind = KINDS.index(blueprint.get("kind", "process"))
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
            links.append({"Input": 1, "Output": _route_number(element, key, where), "target": target})
        if len({link["Output"] for link in links}) != len(links):
            raise BlueprintError(f"{where}: an outcome is routed twice")
        links.sort(key=lambda link: link["Output"])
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
        outputs = step.get("outcomes", declared["outputs"] if declared else max([link["Output"] for link in links], default=0))
        parts.append({"Uid": step["id"], "Name": step.get("title") or "", "Color": step.get("color"),
                      "ReadOnly": bool(step.get("locked", False)), "element": element,
                      "x": at[0], "y": at[1], "Icon": None, "Label": None,
                      "Inputs": declared["inputs"] if declared else 1, "Outputs": outputs, "CustomColor": None,
                      "links": links or None,
                      "Type": declared["type"] if declared else _saved_type(element), "settings": settings if settings else None})
        if failure:
            parts[-1]["error_link"] = {"Input": 1, "Output": -1, "target": failure}
    identifier = blueprint.get("id")
    if identifier is not None:
        try:
            identifier = str(UUID(identifier))
        except (ValueError, TypeError, AttributeError):
            raise BlueprintError("Blueprint id must be a UUID") from None
    properties = {"Outputs": blueprint.get("outcomes") if kind == 2 else None,
                  "Fields": _inputs_in(blueprint.get("inputs"), False) or [],
                  "Variables": blueprint.get("variables") or {}}
    if blueprint.get("author"):
        properties["Author"] = blueprint["author"]
    doc = {"Name": name, "DateCreated": blueprint.get("created") or UNSET, "DateModified": blueprint.get("modified") or UNSET,
           "Enabled": bool(blueprint.get("enabled", False)), "Revision": blueprint.get("revision", 1), "Type": kind,
           "Tags": blueprint.get("tags"), "ReadOnly": bool(blueprint.get("locked", False)),
           "Default": bool(blueprint.get("default", False)), "Description": blueprint.get("summary") or "",
           "Icon": blueprint.get("icon"), "Properties": properties,
           "Fields": _inputs_in(blueprint.get("form"), True) if kind == 3 else None, "FileDropOptions": blueprint.get("drop"),
           "steps": parts}
    if identifier is not None:
        doc = {"Uid": identifier, **doc}
    return doc
