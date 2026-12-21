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
        doc = {**workflows.FLOW_DEFAULTS, "DateCreated":workflows.MIN_DATE,
               "DateModified":workflows.MIN_DATE, **doc, "Enabled":bool(enabled), "Default":bool(default)}
        doc["Uid"] = workflows.uid(doc["Uid"])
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
    if doc["Type"] != 2:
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
        doc["Enabled"] = True
    return import_flow(con, doc, as_drop=as_drop)


def filename(name):
    return re.sub(r"[\\/\x00-\x1f\x7f]", "_", name) + ".json"


def export_selection(handler, con, ids):
    if not isinstance(ids, list) or not ids or any(type(key) is not int or not 0 < key < 2**63 for key in ids):
        raise ValueError("Select one or more saved flows")
    catalog = workflows.flow_catalog(con)
    selected = set(ids)
    if not selected <= catalog.keys():
        return handler.reply({"error": "A selected flow is no longer available for export"}, code=404)
    return reply_export(handler, [doc for key, doc in catalog.items() if key in selected], catalog.values())


def reply_export(handler, selected, rows):
    subflows = {doc["Uid"]: doc for doc in rows if doc["Type"]==2}
    if len(selected) == 1:
        content = portable(selected[0], subflows)
        name = filename(selected[0]["Name"])
    else:
        target = BytesIO()
        with ZipFile(target, "w", compression=ZIP_DEFLATED) as archive:
            used = set()
            for doc in selected:
                candidate = filename(doc["Name"])
                if candidate.casefold() in used:
                    candidate = filename(doc["Name"]+" "+doc["Uid"])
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
    old_ids = [workflows.uid(part.get("Uid")) for part in parts]
    if len(set(old_ids)) != len(old_ids):
        raise ValueError("Flow part identifiers must be unique")
    replacements = {value:str(uuid4()) for value in old_ids}
    doc = json.loads(UID_PATTERN.sub(lambda match: replacements.get(match[0].lower(), match[0]), json.dumps(doc)))
    doc = {**workflows.FLOW_DEFAULTS, **doc}
    doc = interchange.clear_part_editor_fields(doc)
    doc.pop("SubFlows", None)
    identifier = workflows.uid(doc.get("Uid", EMPTY_UID))
    taken = {flow["Uid"] for flow in workflows.flow_catalog(con).values()}
    taken.update(flow["Uid"] for flow in failure_catalog(con).values())
    taken.update(str(UUID(value)) for value, in con.execute("SELECT uid FROM native_failure_imports"))
    taken.update(value for value, in con.execute("SELECT uid FROM flow_type_links"))
    if identifier == EMPTY_UID or identifier in taken:
        identifier = str(uuid4())
    kind = doc.get("Type", 0)
    if type(kind) is not int or kind not in (0, 1, 2, 3):
        raise ValueError("Invalid flow type")
    if type(doc["Enabled"]) is not bool:
        raise ValueError("Expected boolean flow settings")
    if as_drop and kind == 0:
        kind = 3
    doc.update(Uid=identifier, Name=unique_name(con, workflows.valid_name(doc.get("Name"))),
               Type=kind, read_only=False, Default=False)
    if kind == 1:
        now = workflows.utc_now()
        doc.update(DateCreated=now, DateModified=now)
        native_notifications.import_handler(con, doc, None)
    else:
        doc = workflows.write_flow(con, None, doc, check_references=False)
    return doc


def set_default(con, identifier, enabled):
    identifier = workflows.uid(identifier)
    key = next((key for key, doc in failure_catalog(con).items() if doc["Uid"] == identifier), None)
    if key is None:
        if any(doc["Uid"]==identifier for doc in workflows.flow_catalog(con).values()):
            raise ValueError("Flow not a failure flow.")
        raise workflows.Missing("Flow not found.")
    if enabled:
        con.execute("UPDATE failure_flows SET is_default=0 WHERE is_default=1 AND id!=?", (key,))
    con.execute("UPDATE failure_flows SET is_default=? WHERE id=? AND is_default!=?", (enabled,key,enabled))
