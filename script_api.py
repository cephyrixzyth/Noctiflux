"""Signed routes for saved scripts.

    GET    /api/scripts                 every script; type=flow, system or shared for one kind
    GET    /api/scripts/<id>            one script, with what uses it
    GET    /api/scripts/<id>/code       its source as text
    GET    /api/scripts/<id>/export     its source as a file with a header that carries its settings
    POST   /api/scripts                 create: "name", "code", "type", "language", "description", "author",
                                        "parameters", "outputs"; a JavaScript flow script that starts with a
                                        header comment takes these from the header
    PUT    /api/scripts/<id>            change the fields that are sent
    POST   /api/scripts/<id>/copy       a new script with the same source
    POST   /api/scripts/validate        {"code", "language"}: check the source without saving
    POST   /api/scripts/import          {"filename", "type", "source"}: save an exported file as a new script
    DELETE /api/scripts/<id>            remove a script nothing uses
    POST   /api/scripts/delete          remove several: {"ids": [...]}
"""
import json
import sqlite3
from uuid import UUID

import public_scripts as store
import script_documents
import task_scripts
from agent_fileserver import attachment_disposition

ROUTES = tuple(" ".join(line.split()[:2]).replace("<id>", "{id}") for line in __doc__.splitlines()
               if line.strip().startswith(("GET ", "POST ", "PUT ", "DELETE ")))
ROOT = "/api/scripts"
ACTOR = ("API", "api")
TYPES = script_documents.TYPES
LANGUAGES = ("javascript", "shell", "batch", "powershell", "csharp")
PARAMETER_TYPES = ("string", "int", "bool", "select", "multi_select")
USERS = {"Noctiflux.Shared.Models.Flow": "blueprint", "Noctiflux.Shared.Models.NoctifluxTask": "task",
         "Noctiflux.Shared.Models.Agent": "worker"}
FIELDS = ("name", "code", "type", "language", "description", "author", "parameters", "outputs")


class Missing(ValueError):
    pass


class InUse(ValueError):
    pass


def publish(doc):
    """One script as the signed API shows it."""
    shown = {
        "id": doc["uid"], "name": doc["name"], "type": TYPES[doc["type"]],
        "language": LANGUAGES[doc.get("language") or 0], "code": doc["code"],
        "description": doc.get("description") or "", "author": doc.get("author") or "",
        "parameters": [{"name": item["name"], "type": PARAMETER_TYPES[item.get("type") or 0],
                        "description": item.get("description") or "",
                        **({"options": item["options"]} if item.get("options") else {})}
                       for item in doc.get("parameters") or ()],
        "outputs": [item["value"] for item in doc.get("outputs") or ()],
        "created": doc.get("dateCreated"), "modified": doc.get("dateModified"),
    }
    shown["used_by"] = [{"id": item["uid"], "name": item["name"], "kind": USERS.get(item["type"], "blueprint")}
                        for item in doc.get("usedBy") or ()]
    return shown


def _choice(value, label, names):
    if value not in names:
        raise ValueError(f"{label} is one of " + ", ".join(names))
    return names.index(value)


def accept(body, allowed=FIELDS):
    """The fields of a request, in the names the script store reads."""
    model = json.loads(body) if body else {}
    if not isinstance(model, dict):
        raise ValueError("Expected a JSON object")
    if set(model) - set(allowed):
        raise ValueError("Unknown field: " + ", ".join(sorted(set(model) - set(allowed))))
    result = dict(model)
    if "type" in model:
        result["type"] = _choice(model["type"], "type", TYPES[:3])
    if "language" in model:
        result["language"] = _choice(model["language"], "language", LANGUAGES)
    if "parameters" in model:
        rows = model["parameters"]
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ValueError("parameters is a list of objects")
        result["parameters"] = [{**row, "type": _choice(row.get("type", "string"), "A parameter type", PARAMETER_TYPES)}
                                for row in rows]
    if "outputs" in model:
        labels = model["outputs"]
        if not isinstance(labels, list) or any(not isinstance(label, str) for label in labels):
            raise ValueError("outputs is a list of labels")
        result["outputs"] = [{"key": index, "value": label} for index, label in enumerate(labels, 1)]
    return result


def _portable(model):
    """A JavaScript flow script sent without its header comment gets one from the fields."""
    code = model.get("code")
    if model.get("type", 0) == 0 and not model.get("language") and isinstance(code, str) \
            and script_documents.COMMENT.match(code.lstrip()) is None:
        model["parameters"], model["outputs"] = script_documents.normalized_fields(model, 0)
        model["code"] = script_documents.export(model)
    return store.save_fields(model)


def _key(value):
    try:
        key = str(UUID(value))
    except (ValueError, AttributeError, TypeError):
        raise ValueError("Expected a script id") from None
    if key != value.lower():
        raise ValueError("Expected a script id")
    return key


def _read(con, identifier):
    doc = task_scripts.get(con, _key(identifier))
    if doc is None:
        raise Missing("No script has this id")
    return doc


def _save(handler, con, model, operation, **options):
    return task_scripts.save(con, model, actor=ACTOR, address=handler.client_address[0], check_flow_entry=False,
                             audit_parameters={"route": ROOT, "operation": operation}, **options)


def _delete(handler, con, ids):
    try:
        task_scripts.delete(con, ids, ACTOR, handler.client_address[0],
                            audit_parameters={"route": ROOT, "operation": "delete"})
    except ValueError as error:
        raise InUse(str(error)) from None
    return handler.reply(b"", code=204)


def _route(handler, con, suffix, body):
    method = handler.command
    identifier, _, action = suffix.partition("/")
    if method == "GET":
        if not suffix:
            query = handler.path.partition("?")[2]
            kind = None
            if query:
                name, _, value = query.partition("=")
                if name != "type":
                    raise ValueError("Unknown filter: " + name)
                kind = _choice(value, "type", TYPES[:3])
            return handler.reply([publish(task_scripts.usage(con, doc)) for doc in task_scripts.scripts(con, kind)])
        doc = _read(con, identifier)
        if not action:
            return handler.reply(publish(task_scripts.usage(con, doc)))
        if action == "code":
            return handler.reply(doc["code"].encode(), kind="text/plain; charset=utf-8")
        if action == "export":
            extension = script_documents.EXTENSIONS[doc.get("language") or 0]
            source = script_documents.export(doc, add_native_header=True).encode()
            return handler.reply(source, kind="application/octet-stream",
                                 headers={"Content-Disposition": attachment_disposition(doc["name"] + extension)})
    elif method == "POST" and not suffix:
        saved = _save(handler, con, _portable(accept(body)), "save")
        return handler.reply(publish(saved), code=201)
    elif method == "POST" and suffix == "validate":
        model = accept(body, ("code", "language"))
        code, language = model.get("code"), model.get("language", 0)
        try:
            task_scripts.validate(code, language=language)
        except ValueError:
            if language or not isinstance(code, str) or "export" not in code:
                raise
            task_scripts.validate(code, kind=2)
        return handler.reply(b"", code=204)
    elif method == "POST" and suffix == "import":
        model = json.loads(body) if body else {}
        if not isinstance(model, dict) or set(model) - {"filename", "type", "source"}:
            raise ValueError('Send {"filename", "type", "source"}')
        kind = _choice(model.get("type", "flow"), "type", TYPES[:3])
        document = script_documents.imported(model.get("filename"), model.get("source"), kind)
        return handler.reply(publish(_save(handler, con, document, "import", unique=True)), code=201)
    elif method == "POST" and suffix == "delete":
        model = json.loads(body) if body else {}
        if not isinstance(model, dict) or set(model) != {"ids"} or not isinstance(model["ids"], list) or not model["ids"]:
            raise ValueError('Send {"ids": [...]}')
        return _delete(handler, con, [_key(value) for value in model["ids"]])
    elif method == "POST" and action == "copy":
        return handler.reply(publish(_save(handler, con, _read(con, identifier), "duplicate", unique=True)), code=201)
    elif method == "PUT" and suffix and not action:
        current = _read(con, identifier)
        change = accept(body)
        merged = {**{key: current[key] for key in FIELDS if key in current}, **change, "uid": current["uid"]}
        return handler.reply(publish(_save(handler, con, _portable(merged), "save")))
    elif method == "DELETE" and suffix and not action:
        return _delete(handler, con, [_read(con, identifier)["uid"]])
    return handler.reply({"error": "Unknown endpoint"}, code=404)


def serve(handler, con, suffix, body):
    try:
        return _route(handler, con, suffix, body)
    except Missing as error:
        return handler.reply({"error": str(error)}, code=404)
    except InUse as error:
        return handler.reply({"error": str(error)}, code=409)
    except (ValueError, TypeError, sqlite3.IntegrityError) as error:
        return handler.reply({"error": str(error)}, code=400)
