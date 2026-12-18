"""Signed routes for libraries.

    GET    /api/libraries                every library, with its file count and sizes
    GET    /api/libraries/<id>           one library
    POST   /api/libraries                create a library
    PUT    /api/libraries/<id>           change the fields that are sent
    DELETE /api/libraries/<id>           remove a library and its file records
    POST   /api/libraries/delete         remove several: {"ids": [...]}
    POST   /api/libraries/<id>/enable    turn scanning and processing on
    POST   /api/libraries/<id>/disable   turn it off
    POST   /api/libraries/<id>/copy      {"name", "path"}: a new library with the same settings
    POST   /api/libraries/<id>/move      {"path", "update_output"}: point the library at a new folder
    POST   /api/libraries/rescan         {"ids": [...]}, or no body for every enabled library
    POST   /api/libraries/reset          {"ids": [...]}: forget the file records and scan again
"""
import json

import audit_log
import flow_lifecycle
import job_lifecycle
import libraries
import library_lifecycle
import library_media
import public_workflows as store

ROUTES = tuple(" ".join(line.split()[:2]).replace("<id>", "{id}") for line in __doc__.splitlines()
               if line.strip().startswith(("GET ", "POST ", "PUT ", "DELETE ")))

PLAIN = {"name": "Name", "path": "Path", "enabled": "Enabled", "description": "Description",
         "extensions": "Extensions", "include": "Filters", "exclude": "ExclusionFilters",
         "exclude_hidden": "ExcludeHidden", "priority": "Priority", "processing_order": "ProcessingOrder",
         "max_runners": "MaxRunners", "hold_minutes": "HoldMinutes"}
SCAN = {"interval": "ScanInterval", "schedule": "Schedule"}
DETECTION = {"settle_interval": "FileSizeDetectionInterval", "ignore_size_changes": "IgnoreFileSizeChanges",
             "skip_access_tests": "SkipFileAccessTests", "downloads_directory": "DownloadsDirectory"}
RULES = {"created": "DetectFileCreation", "modified": "DetectFileLastWritten", "size": "DetectFileSize"}
OUTPUT = {"replace_original": "ReplaceOriginal", "destination": "OutputDestination", "always_move": "AlwaysMove"}
MEDIA = {local: wire for wire, local in library_media.WIRE.items()}
INPUTS = ("files", "folders")
TOP = {*PLAIN, "blueprint", "formula", "input", "recursive", "file_types", "scan", "detection", "output", "media"}


def _lower(name):
    return name[0].lower() + name[1:]


def publish(doc, totals=None):
    """A library as the signed API shows it, from the stored description of it."""
    def get(wire, default=None):
        return doc.get(_lower(wire), default)

    reference = doc.get("flow") or {}
    formula = bool(doc.get("useFormula"))
    types = {number: name for name, number in libraries.FILE_TYPE_IDS.items()}
    result = {"id": doc["uid"]}
    result.update({key: get(wire) for key, wire in PLAIN.items()})
    result.update(blueprint=None if formula else reference.get("uid"), formula=reference.get("uid") if formula else None,
                  input=INPUTS[bool(doc.get("folders"))], recursive=not doc.get("topLevelOnly", False),
                  file_types=types.get(doc.get("fileTypes"), "custom"))
    last = doc.get("lastScanned")
    result["scan"] = {"interval": get("ScanInterval", 0), "schedule": get("Schedule"),
                      "watch": not doc.get("disableFileSystemEvents", False),
                      "last": None if not last or last.startswith(("0001", "1970")) else last}
    detection = {key: get(wire, 0 if key == "settle_interval" else False) for key, wire in DETECTION.items()}
    detection["wait_seconds"] = get("WaitTimeSeconds", 0)
    for key, wire in RULES.items():
        mode = store.RANGE_MODES[get(wire, 0)]
        rule = {"mode": mode}
        if mode in ("after", "before"):
            rule["date"] = get(wire + "Date")
        elif mode != "any":
            rule["lower"] = get(wire + "Lower", 0)
            if mode in ("between", "outside"):
                rule["upper"] = get(wire + "Upper", 0)
        detection[key] = rule
    result["detection"] = detection
    if "outputOptions" in doc:
        output = doc["outputOptions"]
        result["output"] = {**{key: output[_lower(wire)] for key, wire in OUTPUT.items()},
                            "on_completion": store.CLEANUP[store.COMPLETION_NAMES.index(output["onCompletion"])]}
    result["media"] = {key: get(wire) for key, wire in MEDIA.items()}
    result.update(created=doc.get("dateCreated"), modified=doc.get("dateModified"))
    if totals is not None:
        count, original, final = totals.get(doc["uid"], (0, 0, 0))
        result.update(files=count, original_bytes=original, final_bytes=final)
    return result


def _group(body, key, allowed):
    group = body.get(key)
    if group is None:
        return {}
    if not isinstance(group, dict) or set(group) - set(allowed):
        raise ValueError(f"Unknown field in {key}")
    return group


def accept(body):
    """Turn a signed request body into the fields the library store reads."""
    if not isinstance(body, dict):
        raise ValueError("Expected a JSON object")
    if set(body) - TOP:
        raise ValueError("Unknown field: " + ", ".join(sorted(set(body) - TOP)))
    fields = {wire: body[key] for key, wire in PLAIN.items() if key in body}
    if "blueprint" in body and "formula" in body and body["blueprint"] and body["formula"]:
        raise ValueError("Choose a blueprint or a formula, not both")
    for key in ("blueprint", "formula"):
        if body.get(key):
            if not isinstance(body[key], str):
                raise ValueError(f"Expected the id of a {key}")
            fields.update(Flow={"Uid": body[key]}, UseFormula=key == "formula")
    if "input" in body:
        if body["input"] not in INPUTS:
            raise ValueError("input is files or folders")
        fields["Folders"] = body["input"] == "folders"
    if "recursive" in body:
        if type(body["recursive"]) is not bool:
            raise ValueError("recursive is true or false")
        fields["TopLevelOnly"] = not body["recursive"]
    if "file_types" in body:
        if body["file_types"] not in libraries.FILE_TYPE_IDS:
            raise ValueError("Unknown library file type")
        fields["FileTypes"] = libraries.FILE_TYPE_IDS[body["file_types"]]
    scan = _group(body, "scan", (*SCAN, "watch"))
    fields.update({wire: scan[key] for key, wire in SCAN.items() if key in scan})
    if "watch" in scan:
        if type(scan["watch"]) is not bool:
            raise ValueError("watch is true or false")
        fields["DisableFileSystemEvents"] = not scan["watch"]
    detection = _group(body, "detection", (*DETECTION, *RULES, "wait_seconds"))
    fields.update({wire: detection[key] for key, wire in DETECTION.items() if key in detection})
    if "wait_seconds" in detection:
        if type(detection["wait_seconds"]) is not int:
            raise ValueError("wait_seconds is a whole number")
        fields["WaitTimeSeconds"] = detection["wait_seconds"]
    for key, wire in RULES.items():
        if key not in detection:
            continue
        rule = detection[key]
        if not isinstance(rule, dict) or rule.get("mode") not in store.RANGE_MODES or set(rule) - {"mode", "lower", "upper", "date"}:
            raise ValueError(f"Invalid detection rule for {key}")
        fields[wire] = store.RANGE_MODES.index(rule["mode"])
        for part in ("lower", "upper", "date"):
            if part in rule:
                fields[wire + part.capitalize()] = rule[part]
    output = _group(body, "output", (*OUTPUT, "on_completion"))
    if output:
        choice = output.get("on_completion", "keep")
        if choice not in store.CLEANUP:
            raise ValueError("Invalid library completion option")
        fields["OutputOptions"] = {**{wire: output[key] for key, wire in OUTPUT.items() if key in output},
                                   "OnCompletion": store.CLEANUP.index(choice)}
    media = _group(body, "media", MEDIA)
    fields.update({wire: media[key] for key, wire in MEDIA.items() if key in media})
    return fields


def _ids(body, items, *, manual=False):
    if not isinstance(body, dict) or set(body) != {"ids"} or not isinstance(body["ids"], list):
        raise ValueError("Send the ids of the libraries")
    chosen = {store.uid(identifier) for identifier in body["ids"]}
    result = [item for item in items if item["library_uid"] in chosen]
    if manual and libraries.MANUAL_LIBRARY_UID in chosen:
        result.append({"library_uid": libraries.MANUAL_LIBRARY_UID})
    return result


def _shown(con, item):
    return publish(store.library_doc(con, item, store.library_flows(con)))


def _read(con, identifier, items=None, totals=None):
    identifier = store.uid(identifier)
    if identifier == libraries.MANUAL_LIBRARY_UID:
        manual = store.manual_library_doc(con)
        if manual is None:
            raise store.Missing("Library not found")
        return publish(manual, totals)
    item = store.find_library(libraries.snapshot(con) if items is None else items, identifier)
    return publish(store.library_doc(con, item, store.library_flows(con)), totals)


def _change(handler, con, method, suffix, body, data, wake, db):
    identifier, _, action = suffix.partition("/")
    payload = json.loads(body) if body else None
    if method == "POST" and not suffix:
        action, identifier = "create", ""
    elif method == "POST" and suffix in ("delete", "rescan", "reset"):
        action, identifier = suffix, ""
    elif method == "PUT" and identifier and not action:
        action = "change"
    elif method == "DELETE" and identifier and not action:
        action, payload = "delete", {"ids": [identifier]}
    elif not (method == "POST" and identifier and action in ("enable", "disable", "copy", "move")):
        return handler.reply({"error": "Unknown endpoint"}, code=404)
    store.signed_audit(con, handler, "/libraries", action)
    result, code, scans = b"", 204, None
    with con:
        con.execute("BEGIN IMMEDIATE")
        items = libraries.snapshot(con)
        if identifier:
            identifier = store.uid(identifier)
            manual = identifier == libraries.MANUAL_LIBRARY_UID
            item = None if manual else store.find_library(items, identifier)
        if action == "create":
            fields = accept(payload)
            if not {"Name", "Path", "Flow"} <= fields.keys():
                raise ValueError("A library needs a name, a path and a blueprint or formula")
            result, code = _shown(con, store.save_library(con, items, fields)), 201
        elif action == "change":
            fields = {**accept(payload), "Uid": identifier}
            if manual:
                result, code = publish(store.save_manual_library(con, fields)), 200
            else:
                result, code = _shown(con, store.save_library(con, items, fields, partial=True)), 200
        elif action in ("delete", "reset"):
            targets = _ids(payload, items, manual=True)
            if action == "delete" and identifier and not targets:
                raise store.Missing("Library not found")

            def log(c, key):
                audit_log.observed(c, "Library file", key, "Removed", "Record",
                                   actor="Signed API", role="api", ip=handler.client_address[0])
            library_lifecycle.reset(con, targets, log, delete=action == "delete")
            if action == "reset":
                scans = {target["library_uid"] for target in targets
                         if target["library_uid"] != libraries.MANUAL_LIBRARY_UID}
        elif action == "rescan":
            targets = items if payload is None else _ids(payload, items)
            scans = {target["library_uid"] for target in targets if target["enabled"]}
        elif action == "copy":
            if manual:
                raise ValueError("The manual library cannot be copied")
            if (not isinstance(payload, dict) or set(payload) != {"name", "path"}
                    or not all(isinstance(value, str) and value.strip() for value in payload.values())):
                raise ValueError("Send a name and a path for the copy")
            copy = library_lifecycle.duplicate(con, items, item, payload["name"], payload["path"])
            result, code = _shown(con, copy), 201
        elif action == "move":
            if manual:
                raise ValueError("The manual library has no folder")
            if (not isinstance(payload, dict) or set(payload) - {"path", "update_output"}
                    or not isinstance(payload.get("path"), str) or not payload["path"].strip()
                    or type(payload.get("update_output", False)) is not bool):
                raise ValueError("Send the new path")
            library_lifecycle.migrate(con, data, item, payload["path"], payload.get("update_output", False))
            result, code = _read(con, identifier), 200
        else:
            enabled = action == "enable"
            if manual:
                settings = libraries.manual_library_settings(con)
                if settings is None:
                    raise store.Missing("Library not found")
                settings.update(enabled=enabled, dateModified=libraries.manual_library_timestamp())
                libraries.save_manual_library_settings(con, settings)
                result, code = publish(store.manual_library_doc(con)), 200
            else:
                dates = libraries.set_enabled(con, item["id"], enabled)
                if dates is not None:
                    item["native_dates"] = dates
                result, code = _shown(con, dict(item, enabled=enabled)), 200
        if action not in ("rescan", "reset", "delete"):
            libraries.rebuild_compact_savings(con)
    library_lifecycle.finish(con, data, wake, action, scans, defer_busy_with=db if action == "rescan" else None)
    return handler.reply(result, code=code)


def serve(handler, con, suffix, body, *, data=None, wake=None, db=None):
    try:
        if handler.command == "GET":
            if not suffix:
                totals = libraries.compact_savings(con)
                flows = store.library_flows(con)
                shown = [publish(store.library_doc(con, item, flows), totals) for item in libraries.snapshot(con)]
                if manual := store.manual_library_doc(con):
                    shown.append(publish(manual, totals))
                return handler.reply(sorted(shown, key=lambda item: item["name"].casefold()))
            if "/" in suffix:
                return handler.reply({"error": "Unknown endpoint"}, code=404)
            return handler.reply(_read(con, suffix, totals=libraries.compact_savings(con)))
        return _change(handler, con, handler.command, suffix, body, data, wake, db)
    except store.Missing as error:
        return handler.reply({"error": str(error)}, code=404)
    except (flow_lifecycle.Conflict, job_lifecycle.Busy) as error:
        return handler.reply({"error": str(error)}, code=409)
    except (ValueError, TypeError, KeyError) as error:
        return handler.reply({"error": str(error)}, code=400)
