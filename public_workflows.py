"""Signed flow and library operations backed by the processing desk's data."""
import json
import math
import re
from datetime import datetime, timezone
from uuid import UUID, uuid4, uuid5

import audit_log
import flow_lifecycle
import graph
import interchange
import libraries
import library_lifecycle
import library_media
import job_lifecycle
from native_variables import Single
from operations import OPS


FLOW_FIELDS = ("Uid", "Name", "Enabled", "Revision", "Type", "Tags", "ReadOnly", "steps",
               "Default", "Description", "Icon", "Properties", "Fields", "FileDropOptions",
               "DateCreated", "DateModified", "SubFlows")
FLOW_WIRE_FIELDS = tuple(key for key in FLOW_FIELDS if key != "SubFlows")
PART_FIELDS = ("Uid", "Name", "Color", "ReadOnly", "element", "x", "y", "Icon",
               "Label", "Inputs", "Outputs", "CustomColor", "links", "error_link",
               "Type", "settings")
LINK_FIELDS = ("Input", "Output", "target")
SINGLE_LITERAL = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
PROPERTY_FIELDS = ("Description", "Author", "Outputs", "Fields", "Variables")
FLOW_FIELD_TEXT = ("Name", "Description", "FlowElementField", "Suffix", "IfName", "IfValue")
FLOW_FIELD_TEXT_DEFAULTS = {"Name": "", "IfName": "", "IfValue": ""}
FLOW_FIELD_INTEGERS = ("Type", "IntMinimum", "IntMaximum")
FLOW_FIELD_FLAGS = ("Required", "Inverse", "IfNot")
FLOW_FIELD_KEYS = (*FLOW_FIELD_TEXT, *FLOW_FIELD_INTEGERS, *FLOW_FIELD_FLAGS, "Options", "DefaultValue")
DROP_OPTION_FIELDS = ("Tokens", "Extensions", "MaxFileSize", "PreviewMode")
DROP_FIELD_MEMBERS = ("Name", "Variable", "Description", "ConditionField", "ConditionValue", "Type", "Data")
DROP_OPTION_DEFAULTS = {"Tokens": 0, "Extensions": [], "MaxFileSize": 0, "PreviewMode": 0}
FLOW_DEFAULTS = {"Enabled": True, "Revision": 0, "ReadOnly": False, "Default": False}
SIGNED_SAVE_DEFAULTS = {**FLOW_DEFAULTS, "Enabled": False, "Type": 0}
PART_WIRE_DEFAULTS = {"ReadOnly": False, "x": 0, "y": 0, "Inputs": 0, "Outputs": 0, "Type": 0}
FLOW_TEXT_WHITESPACE = (" \t\n\v\f\r\u0085\u00a0\u1680"
                        "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
                        "\u2028\u2029\u202f\u205f\u3000")
MIN_DATE = "0001-01-01T00:00:00"
BLUEPRINT_ROUTES = ("GET /api/blueprints", "GET /api/blueprints/{id}", "PUT /api/blueprints",
                    "DELETE /api/blueprints/{id}", "POST /api/blueprints/delete", "POST /api/blueprints/check",
                    "POST /api/blueprints/{id}/enable", "POST /api/blueprints/{id}/disable",
                    "POST /api/blueprints/{id}/rename", "POST /api/blueprints/{id}/copy",
                    "POST /api/blueprints/{id}/default", "GET /api/blueprints/{id}/export",
                    "POST /api/blueprints/export", "POST /api/blueprints/import",
                    "GET /api/blueprints/failure-default", "POST /api/blueprints/restore-starters",
                    "GET /api/blueprints/elements", "GET /api/blueprints/choices", "GET /api/blueprints/variables")
class Missing(ValueError):
    pass


class InvalidFlowModel(ValueError):
    pass


def utc_now():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def uid(value):
    if not isinstance(value, str):
        raise ValueError("Expected a GUID")
    return str(UUID(value))


def get_bool(value):
    if type(value) is bool:
        return value
    if isinstance(value, str) and value.casefold() in ("true", "false"):
        return value.casefold() == "true"
    raise ValueError("Expected true or false")


def valid_name(value):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 200 or any(ord(c) < 32 for c in value):
        raise ValueError("Use a name between 1 and 200 printable characters")
    return value.strip()


def camel(key):
    return key[:1].lower() + key[1:]


def model_fields(value, fields, *, outbound=False):
    if not isinstance(value, dict):
        raise ValueError("Expected an object")
    names = {field.casefold(): field for field in fields}
    result = {}
    for key, value in value.items():
        name = names.get(key.casefold(), key)
        result[camel(name) if outbound else name] = value
    return result


def flow_int32(value, *, accepts_text=True):
    if accepts_text and isinstance(value, str) and re.fullmatch(r"[+-]?[0-9]+", value):
        try:
            value = int(value)
        except ValueError as error:
            raise InvalidFlowModel from error
    if type(value) is not int or not -(2 ** 31) <= value < 2 ** 31:
        raise InvalidFlowModel
    return value


def flow_field(value, *, for_storage=False):
    if value is None:
        return None
    if not isinstance(value, dict):
        raise InvalidFlowModel
    raw = model_fields(value, FLOW_FIELD_KEYS)
    field = FLOW_FIELD_TEXT_DEFAULTS | raw
    for key in FLOW_FIELD_INTEGERS:
        field[key] = flow_int32(raw.get(key, 0), accepts_text=key != "Type")
    for key in FLOW_FIELD_FLAGS:
        flag = raw.get(key, False)
        if type(flag) is not bool:
            raise InvalidFlowModel
        field[key] = flag
    for key in FLOW_FIELD_TEXT:
        text = field.get(key)
        if text is not None:
            if not isinstance(text, str):
                raise InvalidFlowModel
            field[key] = text.strip(FLOW_TEXT_WHITESPACE)
    options = field.get("Options")
    if options is not None:
        if not isinstance(options, list) or any(item is not None and not isinstance(item, str) for item in options):
            raise InvalidFlowModel
        field["Options"] = [item.strip(FLOW_TEXT_WHITESPACE) if item is not None else None for item in options]
    # Retain explicit nulls before a later projection reapplies the text defaults.
    return {key: field[key] for key in FLOW_FIELD_KEYS
            if field.get(key) is not None or (for_storage and key in FLOW_FIELD_TEXT_DEFAULTS)}


def flow_output(value):
    if not isinstance(value, dict):
        raise InvalidFlowModel
    raw = model_fields(value, ("Key", "Value"))
    label = raw.get("Value")
    if label is not None and not isinstance(label, str):
        raise InvalidFlowModel
    output = {"Key": flow_int32(raw.get("Key", 0))}
    if label is not None:
        output["Value"] = label
    return output


def flow_properties(value, *, for_storage=False):
    if value is not None and not isinstance(value, dict):
        raise InvalidFlowModel
    raw = model_fields(value or {}, PROPERTY_FIELDS)
    outputs, fields, variables = (raw.get(key) for key in ("Outputs", "Fields", "Variables"))
    if (outputs is not None and not isinstance(outputs, list)
            or fields is not None and not isinstance(fields, list)
            or variables is not None and not isinstance(variables, dict)):
        raise InvalidFlowModel
    result = {"Fields": [flow_field(field, for_storage=for_storage) for field in fields or ()],
              "Variables": variables or {}}
    if outputs is not None:
        result["Outputs"] = [flow_output(output) for output in outputs]
    return result


def wire_members(doc, keys):
    return {key: doc[key] for key in keys if doc.get(key) is not None}


def signed_flow_part(part):
    data = {**PART_WIRE_DEFAULTS, **wire_members(part, PART_FIELDS)}
    if isinstance(data.get("links"), list):
        data["links"] = [wire_members(link, LINK_FIELDS) if isinstance(link, dict) else link
                                     for link in data["links"]]
    if isinstance(data.get("error_link"), dict):
        data["error_link"] = wire_members(data["error_link"], LINK_FIELDS)
    return data


def signed_flow_output(doc):
    data = description_fields(translate_flow(doc))
    try:
        data["Properties"] = flow_properties(data.get("Properties"))
    except InvalidFlowModel:
        pass
    if isinstance(data.get("steps"), list):
        data["steps"] = [signed_flow_part(part) for part in data["steps"]]
    if isinstance(data.get("Fields"), list):
        data["Fields"] = [wire_members({"Type": 0, "Data": {}, **model_fields(field, DROP_FIELD_MEMBERS)},
                                       DROP_FIELD_MEMBERS) if isinstance(field, dict) else field
                          for field in data["Fields"]]
    if isinstance(data.get("FileDropOptions"), dict):
        data["FileDropOptions"] = wire_members({**DROP_OPTION_DEFAULTS, **data["FileDropOptions"]}, DROP_OPTION_FIELDS)
    return wire_members(data, FLOW_WIRE_FIELDS)


def description_fields(doc):
    result = dict(doc)
    value = doc.get("Description")
    if value is None:
        result.pop("Description", None)
    elif isinstance(value, str):
        result["Description"] = value.strip(FLOW_TEXT_WHITESPACE)
    properties = doc.get("Properties")
    if isinstance(properties, dict) and "Description" in properties:
        result["Properties"] = {key: value for key, value in properties.items() if key != "Description"}
    return result


def flow_single(value):
    if type(value) not in (int, float) and not (isinstance(value, str) and SINGLE_LITERAL.fullmatch(value)):
        raise InvalidFlowModel
    try:
        number = Single(value)
    except OverflowError as error:
        raise InvalidFlowModel from error
    if not math.isfinite(number):
        raise InvalidFlowModel
    return json.loads(str(number))


def bind_part_members(part):
    for name in ("Type", "Inputs", "Outputs"):
        if name in part:
            part[name] = flow_int32(part[name], accepts_text=name != "Type")
    for name in ("x", "y"):
        if name in part:
            part[name] = flow_single(part[name])
    if "ReadOnly" in part and type(part["ReadOnly"]) is not bool:
        raise InvalidFlowModel
    for name in ("Name", "Color"):
        value = part.get(name)
        if value is not None:
            if not isinstance(value, str):
                raise InvalidFlowModel
            part[name] = value.strip(FLOW_TEXT_WHITESPACE)
    if part.get("settings") is not None and not isinstance(part["settings"], dict):
        raise InvalidFlowModel


def translate_link(link, *, outbound=False, signed=False):
    if link is None:
        return None
    link = model_fields(link, LINK_FIELDS, outbound=outbound)
    if not signed:
        return link
    link = {**interchange.CONNECTION_DEFAULTS, **link}
    link["Input"] = flow_int32(link["Input"])
    link["Output"] = flow_int32(link["Output"])
    identifier = link["target"]
    normalized = uid(identifier)
    if normalized != identifier.lower():
        raise InvalidFlowModel
    link["target"] = normalized
    return wire_members(link, LINK_FIELDS)


def translate_flow(doc, *, outbound=False, signed=False):
    if outbound:
        doc = description_fields(doc)
    data = model_fields(doc, FLOW_FIELDS, outbound=outbound)
    def key(name):
        return camel(name) if outbound else name
    if isinstance(data.get(key("Properties")), dict):
        data[key("Properties")] = model_fields(data[key("Properties")], PROPERTY_FIELDS, outbound=outbound)
    if isinstance(data.get(key("FileDropOptions")), dict):
        data[key("FileDropOptions")] = model_fields(data[key("FileDropOptions")], DROP_OPTION_FIELDS, outbound=outbound)
    submitted_parts = data.get(key("steps"))
    if signed and submitted_parts is not None and not isinstance(submitted_parts, list):
        raise InvalidFlowModel
    if isinstance(submitted_parts, list):
        parts = []
        for part in submitted_parts:
            if signed and part is None:
                parts.append(None)
                continue
            part = model_fields(part, PART_FIELDS, outbound=outbound)
            if signed:
                bind_part_members(part)
            connections = part.get(key("links"))
            if isinstance(connections, list):
                part[key("links")] = [translate_link(link, outbound=outbound, signed=signed)
                                                  for link in connections]
            elif signed and connections is not None:
                raise InvalidFlowModel
            error = part.get(key("error_link"))
            if isinstance(error, dict):
                part[key("error_link")] = translate_link(error, outbound=outbound, signed=signed)
            elif signed and error is not None:
                raise InvalidFlowModel
            parts.append(part)
        data[key("steps")] = parts
    return data


def flow_record(name, encoded, key, namespace, reserved=None):
    steps = json.loads(encoded)
    assigned = reserved or str(uuid5(namespace, f"flow:{key}"))
    try:
        doc = interchange.to_native(name, steps, namespace=UUID(assigned))
    except (KeyError, ValueError):
        return None
    doc["Name"] = name
    try:
        doc["Uid"] = uid(doc.get("Uid"))
    except ValueError:
        doc["Uid"] = assigned
    doc.setdefault("DateCreated", MIN_DATE)
    doc.setdefault("DateModified", MIN_DATE)
    return {**FLOW_DEFAULTS, **doc}


def flow_namespace(con):
    return UUID(con.execute("SELECT uid FROM public_workflow_namespace WHERE id=1").fetchone()[0])


def flow_catalog(con):
    namespace = flow_namespace(con)
    records = con.execute("""SELECT f.id,f.name,f.steps,l.uid FROM flows f
        LEFT JOIN flow_type_links l ON l.flow=f.id ORDER BY f.name COLLATE NOCASE,f.id""")
    return {key: doc for key, name, raw, reserved in records
            if (doc := flow_record(name, raw, key, namespace, reserved)) is not None}


def find_flow(catalog, value):
    wanted = uid(value)
    for key, doc in catalog.items():
        if str(doc["Uid"]).lower() == wanted:
            return key, doc
    raise Missing("Flow not found")


def find_saved_flow(catalog, failures, identifier):
    try:
        key, doc = find_flow(catalog, identifier)
        return key, doc, False
    except Missing:
        key, doc = find_flow(failures, identifier)
        return key, doc, True


def flow_ref(doc):
    return dict(uid=doc["Uid"], name=doc["Name"], type="Noctiflux.Shared.Models.Flow")


def summary(doc, used):
    doc = description_fields(doc)
    fields = ("Uid", "Name", "Type", "Tags", "Default", "ReadOnly", "Description", "Icon")
    result = {**wire_members(doc, fields), "FolderFlow": False}
    if used:
        ordered = sorted(used, key=lambda reference: reference["type"] != "Noctiflux.Shared.Models.Flow")
        result["UsedBy"] = [model_fields(reference, ("Uid", "Name", "Type")) for reference in ordered]
    return result


def flow_uses(con, catalog, *, signed_summary=False):
    uses = {key: [] for key in catalog}
    keys = {str(doc["Uid"]).lower(): key for key, doc in catalog.items()}
    for key, name, options in con.execute("SELECT flow_id,name,options FROM libraries ORDER BY id"):
        if key in uses:
            uses[key].append(dict(uid=json.loads(options)["library_uid"], name=name, type="Noctiflux.Shared.Models.Library"))
    for doc in catalog.values():
        seen = set()
        for part in doc["steps"]:
            kind = part.get("element")
            if signed_summary and kind != interchange.GOTO_FLOW:
                continue
            target = interchange.subflow_reference(kind)
            if kind in (interchange.GOTO_FLOW, interchange.FOLDER_ITERATOR, interchange.LIST_ITERATOR):
                reference = (part.get("settings") or {}).get(interchange.target_setting(kind))
                tag = interchange.flow_uid_key(reference)
                target = reference[tag] if tag else None
            key = keys.get(str(target).lower())
            if key is not None and key not in seen:
                uses[key].append(flow_ref(doc))
                seen.add(key)
    return uses


def failure_flow_callers(con, failures):
    if not failures or not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='flows'").fetchone():
        return {}
    targets = {("failure", key):doc for key, doc in failures.items()}
    uses = flow_uses(con, flow_catalog(con) | targets)
    return {key:uses["failure", key] for key in failures}


def flow_revision(doc, previous, *, bump_revision=False):
    doc = dict(doc)
    doc["Name"] = valid_name(doc.get("Name"))
    now = utc_now()
    doc["DateCreated"] = previous["DateCreated"] if previous else now
    doc["DateModified"] = now
    if bump_revision:
        revision = doc["Revision"]
        if type(revision) is not int or not 0 <= revision < 2**31 - 1:
            raise ValueError("Expected a nonnegative 32-bit flow revision")
        doc["Revision"] = revision + 1
    return doc


def write_flow(con, key, doc, previous=None, *, bump_revision=False, check_references=True, reserved=None):
    doc = flow_revision(doc, previous, bump_revision=bump_revision)
    name = doc["Name"]
    steps = interchange.from_native(doc)["steps"]
    graph.validate(steps, OPS)
    encoded = json.dumps(steps)
    if key is None:
        key = flow_lifecycle.create(con, name, encoded, reserved=reserved)
    else:
        flow_lifecycle.update(con, key, name, encoded)
    if graph.is_native_draft(steps) or previous and previous["Type"] == 3 and doc["Type"] != 3:
        con.execute("DELETE FROM drop_flows WHERE flow=?", (key,))
    if not graph.is_native_draft(steps):
        if check_references:
            graph.snapshot(con, key, allow_disabled=True)
        if doc["Type"]==3 and doc.get("Enabled", True):
            import drop
            drop.publish_native(con,key,doc["Uid"],doc.get("FileDropOptions"))
    return doc


def convert_flow(con, key, previous, doc, *, was_failure, bump_revision=False, saved_steps=None):
    import failure_flows
    import native_notifications

    order = flow_lifecycle.creation_order(con,key,was_failure)
    flow = flow_lifecycle.reserve_type_change(con, previous["Uid"], None if was_failure else key)
    if was_failure:
        native_notifications.transfer_revisions(con, key, flow, previous)
        failure_flows.detach_handler(con, key)
        if "steps" not in doc and saved_steps is not None:
            steps = json.loads(saved_steps)
            graph.validate(steps, OPS)
            flow_lifecycle.create(con, doc["Name"], saved_steps, reserved=flow)
            graph.snapshot(con, flow, allow_disabled=True)
        else:
            doc = write_flow(con, None, doc, previous, reserved=flow, bump_revision=bump_revision)
        flow_lifecycle.inherit_creation_order(con,flow,False,order)
        return doc
    name, steps = con.execute("SELECT name,steps FROM flows WHERE id=?", (flow,)).fetchone()
    flow_lifecycle.record_revision(con, flow, name, steps)
    con.execute("DELETE FROM flows WHERE id=?", (flow,))
    doc = flow_revision(doc, previous, bump_revision=bump_revision)
    handler = native_notifications.save_handler(con, None, doc)
    flow_lifecycle.inherit_creation_order(con,handler,True,order)
    if saved_steps is not None:
        con.execute("UPDATE failure_flows SET steps=? WHERE id=?", (saved_steps,handler))
    return doc


def restore_processing_revision(con, handler, target):
    import flow_packages

    previous = flow_packages.failure_catalog(con)[handler]
    if previous["ReadOnly"]:
        raise ValueError("Flow is read-only")
    name = save_flow_name(con, target["name"], handler, True, unique=False)
    steps, flow = target["steps"], target["flow"]
    doc = flow_record(name, steps, flow, flow_namespace(con)) or {"Name": name, "Type": 0}
    doc["Uid"] = previous["Uid"]
    convert_flow(con, handler, previous, doc, was_failure=True, saved_steps=steps)


def restore_failure_revision(con, key, version, revision):
    import native_notifications

    if type(key) is not int or type(version) is not int or type(revision) is not int:
        raise ValueError("Choose a workflow revision.")
    previous = flow_catalog(con).get(key)
    if previous is None:
        raise flow_lifecycle.Conflict("This flow is no longer available.")
    if previous["ReadOnly"]:
        raise ValueError("Flow is read-only")
    if version != con.execute("SELECT count(*) FROM revisions WHERE flow=?", (key,)).fetchone()[0]:
        raise flow_lifecycle.Conflict("The flow has changed. Reopen the revision history.")
    row = con.execute("SELECT name,steps FROM revisions WHERE flow=? AND revision=?", (key,revision)).fetchone()
    if not row:
        raise ValueError("Unknown workflow revision.")
    name, encoded = row
    saved = json.loads(encoded)
    if not isinstance(saved, dict) or "failureRevision" not in saved:
        raise ValueError("Choose a failure workflow revision.")
    state = saved["failureRevision"]
    doc = saved.get("blueprint") or native_notifications.empty_document(previous["Uid"], name)
    name = save_flow_name(con, name, key, False, unique=False)
    doc = {**FLOW_DEFAULTS, **doc, "Uid": previous["Uid"], "Name": name, "Type": 1}
    convert_flow(con, key, previous, doc, was_failure=False, saved_steps=state["steps"])


def save_flow_name(con, base, key, failure, *, unique):
    names = {name.casefold() for name, in con.execute("""SELECT name FROM flows WHERE id IS NOT ?
        UNION ALL SELECT name FROM failure_flows WHERE id IS NOT ?""",
        (None if failure else key, key if failure else None))}
    if not unique and base.casefold() in names:
        raise ValueError("Flow name already exists")
    name, number = base, 1
    while name.casefold() in names:
        number += 1
        ending = f" ({number})"
        name = base[:200-len(ending)] + ending
    return name


def duplicate_flow(con, key, *, as_drop=False, document=None):
    if not con.in_transaction:
        con.execute("BEGIN IMMEDIATE")
    if document is None:
        row = con.execute("SELECT name,steps FROM flows WHERE id=?", (key,)).fetchone()
        if row is None:
            raise flow_lifecycle.Conflict("This flow is no longer available.")
        name, encoded = row
        steps = json.loads(encoded)
        stored = steps.get("blueprint") if isinstance(steps, dict) else None
        if as_drop or (stored and stored.get("Type") == 3):
            reserved = con.execute("SELECT uid FROM flow_type_links WHERE flow=?", (key,)).fetchone()
            document = flow_record(name, encoded, key, flow_namespace(con), reserved[0] if reserved else None)
    if document and (as_drop or document["Type"] == 3):
        saved = None
        if document["Type"] == 3:
            saved = con.execute("""SELECT p.extensions,p.max_bytes,p.preview_mode,COALESCE(q.cost,0)
                FROM drop_flows p LEFT JOIN drop_prices q ON q.flow=p.flow WHERE p.flow=?""", (key,)).fetchone()
            if saved:
                extensions, limit, preview, tokens = saved
                document = {**document, "FileDropOptions": {
                    "Extensions": json.loads(extensions) if extensions is not None else [],
                    "MaxFileSize": limit or 0, "PreviewMode": preview, "Tokens": tokens,
                }}
        import flow_packages
        copied = flow_packages.import_flow(con, document, as_drop=as_drop)
        new_key = con.execute("SELECT id FROM flows WHERE name=?", (copied["Name"],)).fetchone()[0]
        if saved:
            # Preserve saved portal controls, including a literal zero-byte ceiling.
            con.execute("UPDATE drop_flows SET extensions=?,max_bytes=?,preview_mode=? WHERE flow=?",
                        (*saved[:3], new_key))
        return new_key
    new_key = flow_lifecycle.duplicate(con, key)
    if as_drop:
        # Local-only operations keep their existing executable definition.
        import drop
        drop.publish(con, {"flow": new_key, "published": True})
    return new_key


def signed_audit(con, handler, route, action):
    audit_log.watch(con, route, getattr(handler, "audit_actor", ("Signed API", "api")), handler.client_address[0], action)


def store_document(con, handler, doc, catalog, failures, *, unique=False):
    """Save one checked document as a new or existing workflow and return it as stored."""
    import failure_flows  # noqa: F401
    import native_notifications

    identifier = uid(doc.get("Uid", str(UUID(int=0))))
    implicit_uid = UUID(identifier).int == 0
    try:
        key, previous, was_failure = find_saved_flow(catalog, failures, identifier)
    except Missing:
        key, previous, was_failure = None, None, False
    if previous and previous["ReadOnly"]:
        raise ValueError("Flow is read-only")
    doc = description_fields({**SIGNED_SAVE_DEFAULTS, **doc})
    doc["Uid"] = str(uuid4()) if implicit_uid else identifier
    kind = doc.get("Type")
    if type(kind) is not int or kind not in (0, 1, 2, 3):
        raise ValueError("Invalid flow type")
    failure = kind == 1
    if not previous and flow_lifecycle.linked_id(con, doc["Uid"]) is not None:
        raise flow_lifecycle.Conflict("Recover the deleted workflow before saving it.")
    doc["Name"] = save_flow_name(con, valid_name(doc.get("Name")), key, was_failure, unique=unique)
    if type(doc["Enabled"]) is not bool or type(doc["ReadOnly"]) is not bool or type(doc["Default"]) is not bool:
        raise ValueError("Expected boolean flow settings")
    doc = interchange.clear_part_editor_fields(interchange.normalize_part_names(doc, authored=True))
    signed_audit(con, handler, "/failures" if failure else "/flows", "save")
    if previous and was_failure != failure:
        doc = convert_flow(con, key, previous, doc, was_failure=was_failure, bump_revision=True)
    elif failure:
        if implicit_uid and not con.execute("SELECT 1 FROM failure_flows LIMIT 1").fetchone():
            doc["Default"] = True
        doc = flow_revision(doc, previous, bump_revision=True)
        native_notifications.save_handler(con, key, doc)
    else:
        doc = write_flow(con, key, doc, previous, bump_revision=True)
    return doc


def linked_failures(con, failures):
    by_uid = {doc["Uid"]: doc for doc in failures.values()}
    return {key: by_uid[identifier] for key, identifier in con.execute("SELECT flow,uid FROM flow_type_links")
            if identifier in by_uid}


def library_flows(con):
    import flow_packages

    catalog = flow_catalog(con)
    if con.execute("SELECT 1 FROM flow_type_links LIMIT 1").fetchone():
        catalog.update(linked_failures(con, flow_packages.failure_catalog(con)))
    return catalog


LIBRARY_SIMPLE_FIELDS = {
    "Name": "name", "Path": "path", "Enabled": "enabled", "Extensions": "extensions",
    "Filters": "include", "ExclusionFilters": "exclude", "ExcludeHidden": "exclude_hidden",
    "Priority": "priority", "FileSizeDetectionInterval": "file_access_interval",
    "WaitTimeSeconds": "wait_time_seconds",
}
LIBRARY_SWITCHES = {"DisableFileSystemEvents": "disable_filesystem_events",
                    "IgnoreFileSizeChanges": "ignore_file_size_changes", "DownloadsDirectory": "downloads_directory",
                    "SkipFileAccessTests": "skip_file_access_tests"}
LIBRARY_QUEUE_FIELDS = {"HoldMinutes": "hold_minutes", "MaxRunners": "max_runners", "ProcessingOrder": "processing_order"}
DETECTION_FIELDS = {"DetectFileCreation": "created", "DetectFileLastWritten": "modified", "DetectFileSize": "size"}
RANGE_MODES = ("any", "greater", "less", "between", "outside", "after", "before")
DETECTION_WIRE_FIELDS = tuple(key + suffix for key in DETECTION_FIELDS
                              for suffix in ("", "Lower", "Upper", "Date") if key != "DetectFileSize" or suffix != "Date")
LIBRARY_FIELDS = (*LIBRARY_SIMPLE_FIELDS, *LIBRARY_SWITCHES, *LIBRARY_QUEUE_FIELDS, *library_media.WIRE, *DETECTION_WIRE_FIELDS, "Uid", "UseFormula", "Flow", "Folders", "TopLevelOnly",
                  "ScanInterval", "Schedule", "FileTypes", "OutputOptions", "Description",
                  "LastScanned", "LastScannedAgo", "DateCreated", "DateModified")
FILE_TYPES = {value: key for key, value in libraries.FILE_TYPE_IDS.items()}
CLEANUP = ("keep", "delete_file", "delete_folder")
COMPLETION_NAMES = ("KeepOriginal", "DeleteFile", "DeleteFolder")
def date_string(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat().replace("+00:00", "Z")


def detection_fields(rules):
    result = {}
    for key, selector in DETECTION_FIELDS.items():
        rule = rules.get(selector, {})
        mode = rule.get("mode", "any")
        result[camel(key)] = RANGE_MODES.index(mode)
        result[camel(key) + "Lower"] = 0 if mode in ("after", "before") else rule.get("lower", 0)
        result[camel(key) + "Upper"] = rule.get("upper", 0)
        if selector != "size":
            date = None
            if mode in ("after", "before"):
                date = rule["signed_date"] if "signed_date" in rule else date_string(rule["lower"])
            result[camel(key) + "Date"] = date
    return result


def set_detection(existing, fields):
    rules = {**existing}
    for key, selector in DETECTION_FIELDS.items():
        if key not in fields:
            continue
        mode_id = fields[key]
        if type(mode_id) is not int or not 0 <= mode_id < len(RANGE_MODES):
            raise ValueError(f"Invalid detection mode for {selector}")
        mode = RANGE_MODES[mode_id]
        if mode == "any":
            rules.pop(selector, None)
            continue
        params = {"mode": mode, "lower": fields.get(key + "Lower", 0)}
        if mode in ("between", "outside"):
            params["upper"] = fields.get(key + "Upper", 0)
        elif mode in ("after", "before"):
            params = {"mode": mode, "signed_date": libraries.bind_detection_date(fields.get(key + "Date"))}
        rules[selector] = params
    return rules


def formula_ref(con, identifier):
    row = con.execute("SELECT name FROM formulas WHERE uid=?", (identifier,)).fetchone()
    return dict(uid=identifier, name=row[0], type="Noctiflux.Shared.Models.Formula") if row else None


def library_time(timestamp, *, fractional=False):
    scanned = date_string(timestamp) if timestamp else MIN_DATE
    then = datetime.fromtimestamp(timestamp, timezone.utc) if timestamp else datetime.min.replace(tzinfo=timezone.utc)
    elapsed = datetime.now(timezone.utc) - then
    days, rest = (elapsed.days, elapsed.seconds) if elapsed.days >= 0 else (0, 0)
    hours, rest = divmod(rest, 3600)
    minutes, seconds = divmod(rest, 60)
    duration = (f"{days}." if days else "") + f"{hours:02}:{minutes:02}:{seconds:02}"
    if fractional and elapsed.days >= 0:
        duration += f".{elapsed.microseconds:06}0"
    return scanned, duration


def library_doc(con, lib, flows):
    doc = {camel(key): lib[value] for key, value in LIBRARY_SIMPLE_FIELDS.items() if value in lib}
    for key in ("Filters", "ExclusionFilters"):
        local = LIBRARY_SIMPLE_FIELDS[key]
        if not lib.get(local) and lib.get("filter_syntax", {}).get(local) != "simple":
            doc.pop(camel(key), None)
    doc.setdefault("fileSizeDetectionInterval", lib.get("settle", 0))
    doc.setdefault("waitTimeSeconds", 0)
    last_scan, elapsed = library_time(lib.get("last_scan"))
    dates = lib.get("native_dates", {})
    formula = lib.get("formula")
    reference = formula_ref(con, formula) if formula else (flow_ref(flows[lib["flow"]]) if lib["flow"] in flows else None)
    output = dict(replaceOriginal=lib.get("output_mode") == "replace",
                  outputDestination=lib.get("destination", ""),
                  alwaysMove=lib.get("unprocessed") == "move",
                  onCompletion=COMPLETION_NAMES[CLEANUP.index(lib.get("completion", "keep"))])
    doc.update(uid=lib["library_uid"], flow=reference, useFormula=bool(formula),
               folders=lib.get("input_type") == "folder", topLevelOnly=not lib.get("recursive", True),
               scanInterval=lib["interval"], schedule=libraries.schedule_to_slots(lib.get("schedule")),
               fileTypes=libraries.FILE_TYPE_IDS[libraries.file_type_mode(lib)],
               lastScanned=last_scan, lastScannedAgo=elapsed,
               outputOptions=output, dateCreated=dates.get("created", MIN_DATE),
               dateModified=dates.get("modified", MIN_DATE), description=lib.get("description", ""))
    doc.update({camel(key): lib.get(local, False) for key, local in LIBRARY_SWITCHES.items()})
    doc.update({camel(key): lib.get(local, 0) for key, local in LIBRARY_QUEUE_FIELDS.items()})
    doc.update({camel(key): lib.get(local, library_media.default_for(local)) for key, local in library_media.WIRE.items()})
    doc.update(detection_fields(lib.get("detection", {})))
    return doc


def find_library(items, value):
    wanted = uid(value)
    for item in items:
        if item["library_uid"] == wanted:
            return item
    raise Missing("Library not found")


def manual_library_doc(con):
    settings = libraries.manual_library_settings(con)
    if settings is None:
        return None
    doc = library_doc(con, {"library_uid": libraries.MANUAL_LIBRARY_UID,
                            "name": "Manually Added", "enabled": True, "flow": None,
                            "file_type": "custom", "interval": 0, "priority": 0,
                            "exclude_hidden": False}, {})
    for field in ("flow", "outputOptions", "description"):
        doc.pop(field, None)
    doc.update(settings)
    doc["lastScanned"], doc["lastScannedAgo"] = library_time(0, fractional=True)
    return {field: value for field, value in doc.items() if value is not None}


def manual_library_fields(fields):
    derived = {"Uid", "Name", "Enabled", "Schedule", "LastScanned", "LastScannedAgo",
               "DateCreated", "DateModified"}
    document = {camel(field): fields[field] for field in LIBRARY_FIELDS
                if field in fields and fields[field] is not None and field not in derived}
    for field in ("MaxRunners", "HoldMinutes", "ProcessingOrder", "Priority"):
        try:
            document[camel(field)] = flow_int32(fields.get(field, 0))
        except InvalidFlowModel:
            raise ValueError(f"Invalid {field}") from None
    return document


def save_manual_library(con, fields):
    previous = libraries.manual_library_settings(con) or {}
    timestamp = libraries.manual_library_timestamp()
    document = manual_library_fields(fields)
    document.update(dateCreated=previous.get("dateCreated", timestamp), dateModified=timestamp)
    libraries.save_manual_library_settings(con, document)
    return manual_library_doc(con)


def save_library(con, items, raw, *, partial=False, imported_schedule=None, imported_dates=None):
    fields = model_fields(raw, LIBRARY_FIELDS)
    identifier = uid(fields.get("Uid", str(UUID(int=0))))
    existing = next((item for item in items if item["library_uid"] == identifier), None)
    obj = dict(existing or {})
    if existing is None:
        obj.update(settle=0, file_access_interval=0)
    for key, local in (LIBRARY_SIMPLE_FIELDS | LIBRARY_QUEUE_FIELDS | library_media.WIRE).items():
        if key in fields:
            obj[local] = fields[key]
    full_document = not partial and {"Name", "Path", "Flow"} <= fields.keys()
    replace_defaults = full_document or imported_dates is not None
    filter_syntax = dict(obj.get("filter_syntax", {}))
    for key in ("Filters", "ExclusionFilters"):
        local = LIBRARY_SIMPLE_FIELDS[key]
        if fields.get(key) is None and (key in fields or replace_defaults or existing is None):
            obj[local] = []
            filter_syntax.pop(local, None)
        elif key in fields and (fields[key] == [] or not existing or fields[key] != existing.get(local, [])):
            filter_syntax[local] = "simple"
    obj["filter_syntax"] = filter_syntax
    if "Extensions" in fields or existing is None or replace_defaults:
        obj["extensions"] = fields.get("Extensions")
        filter_syntax["extensions"] = "simple"
    obj["detection"] = set_detection(obj.get("detection", {}), fields)
    obj["library_uid"] = identifier if UUID(identifier).int else str(uuid4())
    now = utc_now()
    obj["description"] = fields.get("Description", obj.get("description", ""))
    obj["native_dates"] = {"created": obj.get("native_dates", {}).get("created", now), "modified": now}
    if imported_dates is not None:
        obj["native_dates"] = imported_dates
        obj["schedule"] = imported_schedule
    elif "Schedule" in fields:
        slots = fields["Schedule"]
        schedule = libraries.schedule_from_slots(slots)
        if not slots or slots != libraries.schedule_to_slots(obj.get("schedule")):
            obj["schedule"] = schedule
    elif full_document:
        obj["schedule"] = None
    if "WaitTimeSeconds" in fields:
        value = fields["WaitTimeSeconds"]
        if isinstance(value, str) and re.fullmatch(r"[+-]?[0-9]+", value):
            obj["wait_time_seconds"] = int(value)
    elif replace_defaults:
        obj["wait_time_seconds"] = 0
    if "Flow" in fields:
        reference = model_fields(fields["Flow"], ("Uid", "Name", "Type"))
        target = uid(reference.get("Uid"))
        if get_bool(fields.get("UseFormula", False)):
            if not formula_ref(con, target):
                raise Missing("Formula not found")
            obj.update(formula=target, flow=0)
        else:
            try:
                flow, _ = find_flow(flow_catalog(con), target)
            except Missing:
                flow = libraries.assign_failure_flow(con, target)
                if flow is None:
                    raise
            obj.update(formula=None, flow=flow, processor="flow")
    if "Folders" in fields:
        obj["input_type"] = "folder" if get_bool(fields["Folders"]) else "file"
    if "TopLevelOnly" in fields:
        obj["recursive"] = not get_bool(fields["TopLevelOnly"])
    for key, local in LIBRARY_SWITCHES.items():
        if key in fields:
            obj[local] = get_bool(fields[key])
    if "SkipAlreadyProcessed" in fields:
        obj["skip_already_processed"] = get_bool(fields["SkipAlreadyProcessed"])
    if "FileTypes" in fields:
        mode = fields["FileTypes"]
        if type(mode) is not int or mode not in FILE_TYPES:
            raise ValueError("Unknown library file type")
        obj["file_type"] = FILE_TYPES[mode]
    if "ScanInterval" in fields:
        obj["interval"] = fields["ScanInterval"]
    if "OutputOptions" in fields and fields["OutputOptions"] is not None:
        output = model_fields(fields["OutputOptions"], ("ReplaceOriginal", "OutputDestination", "AlwaysMove", "OnCompletion"))
        destination = output.get("OutputDestination") or ""
        replace = get_bool(output.get("ReplaceOriginal", False))
        cleanup = output.get("OnCompletion", 0)
        if isinstance(cleanup, str):
            cleanup = next((i for i, name in enumerate(COMPLETION_NAMES) if name.casefold() == cleanup.casefold()), -1)
        if type(cleanup) is not int or not 0 <= cleanup < len(CLEANUP):
            raise ValueError("Invalid library completion option")
        obj.update(destination=destination, output_mode="replace" if replace else ("new_location" if destination else "existing"),
                   completion=CLEANUP[cleanup], unprocessed="move" if get_bool(output.get("AlwaysMove", False)) else "leave")
    unhandled = {key for key in fields if key not in LIBRARY_FIELDS and fields[key] not in (None, False, "", [], {})}
    if unhandled:
        raise ValueError("Unsupported library settings: " + ", ".join(sorted(unhandled)))
    for field in ("Enabled", "ExcludeHidden"):
        if field in fields and type(fields[field]) is not bool:
            raise ValueError(f"Expected boolean {field}")
    libraries.create(con, obj, activate_dispatch=imported_dates is None and UUID(identifier).int != 0,
                     retain_disabling_scan=(full_document or partial) and imported_dates is None)
    return find_library(libraries.snapshot(con), obj["library_uid"])
