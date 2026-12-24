"""Flow interchange and failure-flow selection."""
from io import BytesIO
import json
import re
from urllib.parse import quote
from uuid import UUID, uuid4
from zipfile import ZIP_DEFLATED, ZipFile

import blueprint
import interchange
import native_notifications
import public_workflows as workflows

UID_PATTERN = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
EMPTY_UID = str(UUID(int=0))


def failure_catalog(con):
    items = {}
    for key, default, enabled in con.execute("SELECT id,is_default,enabled FROM failure_flows ORDER BY name COLLATE NOCASE,id"):
        try:
            doc = native_notifications.export_handler(con, key)
        except ValueError:
            continue
        doc = {**workflows.FLOW_DEFAULTS, "created":workflows.MIN_DATE,
               "modified":workflows.MIN_DATE, **doc, "enabled":bool(enabled), "default":bool(default)}
        doc["id"] = workflows.uid(doc["id"])
        items[key] = doc
    return items


def flow_dependencies(doc, subflows):
    found = {}
    pending = [(doc, 0)]
    while pending:
        current, index = pending.pop()
        parts = current.get("steps", [])
        if index == len(parts):
            continue
        pending.append((current, index + 1))
        part = parts[index]
        uid = interchange.subflow_reference(part.get("element"))
        if isinstance(uid, str) and (key := uid.lower()) in subflows and key not in found:
            found[key] = None
            pending.append((subflows[key], 0))
    return list(found)


def portable(doc, subflows):
    """One saved design as a blueprint file that another install can import."""
    saved = blueprint.encode(doc)
    for key in ("enabled", "default", "locked", "created", "modified"):
        saved.pop(key, None)
    if doc["kind"] != "module":
        saved.pop("id", None)
    saved["revision"] = max(doc.get("revision", 0), 1)
    dependencies = flow_dependencies(doc, subflows)
    if dependencies:
        saved["requires"] = dependencies
    return json.dumps(saved, ensure_ascii=False, indent=2).encode()


def import_blueprint(con, incoming, as_drop=False):
    """Add a blueprint file as a new saved design and return the stored document."""
    doc = blueprint.decode(incoming)
    if "enabled" not in incoming:
        doc["enabled"] = True
    return import_flow(con, doc, as_drop=as_drop)


def filename(name):
    return re.sub(r"[\\/\x00-\x1f\x7f]", "_", name) + ".json"


def export_selection(handler, con, ids):
    if not isinstance(ids, list) or not ids or any(type(key) is not int or not 0 < key < 2**63 for key in ids):
        raise ValueError("Select one or more saved blueprints")
    catalog = workflows.flow_catalog(con)
    selected = set(ids)
    if not selected <= catalog.keys():
        return handler.reply({"error": "A selected blueprint is no longer available for export"}, code=404)
    return reply_export(handler, [doc for key, doc in catalog.items() if key in selected], catalog.values())


def reply_export(handler, selected, rows):
    subflows = {doc["id"]: doc for doc in rows if doc["kind"] == "module"}
    if len(selected) == 1:
        content = portable(selected[0], subflows)
        name = filename(selected[0]["name"])
    else:
        target = BytesIO()
        with ZipFile(target, "w", compression=ZIP_DEFLATED) as archive:
            used = set()
            for doc in selected:
                candidate = filename(doc["name"])
                if candidate.casefold() in used:
                    candidate = filename(doc["name"]+" "+doc["id"])
                used.add(candidate.casefold())
                archive.writestr(candidate, portable(doc, subflows))
        content, name = target.getvalue(), "Blueprints.zip"
    fallback = name.encode("ascii","replace").decode().replace('"', "_").replace("?", "_")
    return handler.reply(content, kind="application/octet-stream", headers={
        "Content-Disposition": f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(name, safe='')}"
    })


def unique_name(con, base):
    names = {name.casefold() for name, in con.execute("SELECT name FROM flows UNION ALL SELECT name FROM failure_flows")}
    name = base
    number = 1
    while name.casefold() in names:
        number += 1
        ending = f" ({number})"
        name = base[:200-len(ending)] + ending
    return name


def import_flow(con, incoming, as_drop=False):
    doc = incoming
    parts = doc.get("steps")
    if not isinstance(parts, list) or not parts:
        raise ValueError("steps")
    names = [part.get("id") if isinstance(part, dict) else None for part in parts]
    if not all(isinstance(name, str) and name for name in names):
        raise ValueError("Every step needs an id")
    plain = {}
    for name in names:
        try:
            plain[name] = workflows.uid(name)
        except ValueError:
            # A design written by hand can name its steps with plain words.
            plain[name] = str(uuid4())
    if len(set(plain.values())) != len(names):
        raise ValueError("Blueprint part identifiers must be unique")
    doc = interchange.rename_parts(json.loads(json.dumps(doc)), plain)
    replacements = {value:str(uuid4()) for value in plain.values()}
    doc = json.loads(UID_PATTERN.sub(lambda match: replacements.get(match[0].lower(), match[0]), json.dumps(doc)))
    doc = {**workflows.FLOW_DEFAULTS, **doc}
    doc = interchange.clear_part_editor_fields(doc)
    doc.pop("modules", None)
    identifier = workflows.uid(doc.get("id", EMPTY_UID))
    taken = {flow["id"] for flow in workflows.flow_catalog(con).values()}
    taken.update(flow["id"] for flow in failure_catalog(con).values())
    taken.update(str(UUID(value)) for value, in con.execute("SELECT uid FROM native_failure_imports"))
    taken.update(value for value, in con.execute("SELECT uid FROM flow_type_links"))
    if identifier == EMPTY_UID or identifier in taken:
        identifier = str(uuid4())
    kind = doc.get("kind", "process")
    if kind not in workflows.KINDS:
        raise ValueError("Invalid blueprint kind")
    if type(doc["enabled"]) is not bool:
        raise ValueError("Expected boolean blueprint settings")
    if as_drop and kind == "process":
        kind = "drop"
    doc.update(id=identifier, name=unique_name(con, workflows.valid_name(doc.get("name"))),
               kind=kind, read_only=False, default=False)
    if kind == "failure":
        now = workflows.utc_now()
        doc.update(created=now, modified=now)
        native_notifications.import_handler(con, doc, None)
    else:
        doc = workflows.write_flow(con, None, doc, check_references=False)
    return doc


def set_default(con, identifier, enabled):
    identifier = workflows.uid(identifier)
    key = next((key for key, doc in failure_catalog(con).items() if doc["id"] == identifier), None)
    if key is None:
        if any(doc["id"]==identifier for doc in workflows.flow_catalog(con).values()):
            raise ValueError("This blueprint is not a failure handler.")
        raise workflows.Missing("Flow not found.")
    if enabled:
        con.execute("UPDATE failure_flows SET is_default=0 WHERE is_default=1 AND id!=?", (key,))
    con.execute("UPDATE failure_flows SET is_default=? WHERE id=? AND is_default!=?", (enabled,key,enabled))
