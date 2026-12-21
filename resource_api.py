"""Signed routes for resources: versioned files that blueprints read as {resource.<name>}.

    GET    /api/resources               every resource, without its bytes
    GET    /api/resources/<id>          one resource with its bytes as base64 in "data"
    GET    /api/resources/by-name/<name>  the same, by name
    GET    /api/resources/<id>/content  the bytes themselves
    POST   /api/resources               create: "name", "data" (base64) and optional "mime_type"
    PUT    /api/resources/<id>          change the fields that are sent; new data becomes a new version
    DELETE /api/resources/<id>          remove a resource
    POST   /api/resources/delete        remove several: {"ids": [...]}
"""
import base64
import json
import sqlite3
from urllib.parse import unquote
from uuid import UUID

import audit_log
from native_variables import TOKEN
import repository
import resource_files
from public_files import database_date
from public_workflows import flow_catalog, flow_ref

ROUTES = tuple(" ".join(line.split()[:2]).replace("<id>", "{id}").replace("<name>", "{name}")
               for line in __doc__.splitlines() if line.strip().startswith(("GET ", "POST ", "PUT ", "DELETE ")))
MAX_BODY = 4 * ((repository.LIMIT + 2) // 3) + 16384
FIELDS = ("name", "mime_type", "data")


class Missing(ValueError):
    pass


def references(con):
    def strings(value):
        if isinstance(value, dict):
            for value in value.values():
                yield from strings(value)
        elif isinstance(value, list):
            for value in value:
                yield from strings(value)
        elif isinstance(value, str) and "resource." in value:
            yield value
    result = []
    for doc in flow_catalog(con).values():
        models = [part.get("settings") for part in doc["steps"]]
        names = {match[1] for value in (*strings(models), *strings((doc.get("properties") or {}).get("variables")))
                 for match in TOKEN.finditer(value) if match[1].startswith("resource.")}
        if names:
            result.append((flow_ref(doc), names))
    return result


def document(row, refs, *, include_body=False):
    """One resource as the signed API shows it."""
    _,uid,name,_,filename,mime,digest,modified,created,*content = row
    shown = dict(id=uid, name=name, mime_type=repository.resource_mime(filename,mime),
                 created=database_date(created), modified=database_date(modified),
                 used_by=[{"id": ref["uid"], "name": ref["name"]} for ref, names in refs if "resource." + name in names])
    if include_body:
        repository.resource_bytes(content[0], digest)
        shown["data"] = base64.b64encode(content[0]).decode("ascii")
    return shown


def store(con, model):
    name = repository.text_name(model.get("name"))
    requested = UUID(str(model.get("uid", UUID(int=0))))
    mime = model.get("mime_type")
    if mime is None:
        mime = ""
    if not isinstance(mime, str) or len(mime) > 200 or any(ord(c) < 32 for c in mime):
        raise ValueError("Invalid MIME type")
    filename = resource_files.filename(name, mime)
    encoded = model.get("data")
    if not isinstance(encoded, str) or len(encoded) > MAX_BODY:
        raise ValueError("Supply base64 resource data")
    rows = repository.resources(con)
    existing = next((row for row in rows if requested.int and row[1] == str(requested)), None)
    collision = next((row for row in rows if row[2].lower() == name.lower()), None)
    if collision and (existing is None or collision[0] != existing[0]):
        raise ValueError("Resource name already exists")
    expected = 0
    if existing:
        expected = existing[3]
        if existing[2] != name:
            con.execute("UPDATE repository_items SET name=? WHERE id=?", (name, existing[0]))
    key = repository.publish(con, dict(action="publish",kind="resource",name=name,filename=filename,
                                      expected=expected,contents=encoded),
                              mime_type=mime, verify_supplied_digest=False)
    if requested.int and existing is None:
        con.execute("UPDATE repository_items SET resource_uid=? WHERE id=?", (str(requested), key))
    uid = con.execute("SELECT resource_uid FROM repository_items WHERE id=?", (key,)).fetchone()[0]
    return key, uid, existing is not None


def save(con, model, address):
    with con:
        con.execute("BEGIN IMMEDIATE")
        _, uid, existing = store(con, model)
        audit_log.observed(con,"Resource",uid,"Updated" if existing else "Created","content","API","api",address)
        row = repository.resources(con,uid=uid,include_body=True)[0]
        return document(row,references(con),include_body=True)


def delete(con, ids, address):
    with con:
        con.execute("BEGIN IMMEDIATE")
        for uid in ids:
            rows = repository.resources(con,uid=uid)
            if rows:
                key = rows[0][0]
                con.execute("UPDATE repository_items SET kind=? WHERE id=?", ("deleted-resource:" + uid, key))
                audit_log.observed(con,"Resource",uid,"Removed","content","API","api",address)


def _key(value):
    try:
        key = str(UUID(value))
    except (ValueError, AttributeError, TypeError):
        raise ValueError("Expected a resource id") from None
    if key != value.lower():
        raise ValueError("Expected a resource id")
    return key


def _row(con, uid):
    rows = repository.resources(con, uid=uid, include_body=True) if uid else []
    if not rows:
        raise Missing("No resource has this id" if uid else "No resource has this name")
    return rows[0]


def _body(body):
    model = json.loads(body) if body else {}
    if not isinstance(model, dict):
        raise ValueError("Expected a JSON object")
    if set(model) - set(FIELDS):
        raise ValueError("Unknown field: " + ", ".join(sorted(set(model) - set(FIELDS))))
    return model


def _route(handler, con, suffix, body):
    method, address = handler.command, handler.client_address[0]
    identifier, _, action = suffix.partition("/")
    if method == "GET":
        with con:
            con.execute("BEGIN")
            if not suffix:
                refs = references(con)
                return handler.reply([document(row, refs) for row in repository.resources(con)])
            if identifier == "by-name":
                name = unquote(action).casefold()
                uid = next((row[1] for row in repository.resources(con) if row[2].casefold() == name), None)
                return handler.reply(document(_row(con, uid), references(con), include_body=True))
            row = _row(con, _key(identifier))
            if not action:
                return handler.reply(document(row, references(con), include_body=True))
            if action == "content":
                return handler.reply(repository.resource_bytes(row[9], row[6]),
                                     kind=repository.resource_mime(row[4], row[5]) or "application/octet-stream")
    elif method == "POST" and not suffix:
        return handler.reply(save(con, _body(body), address), code=201)
    elif method == "POST" and suffix == "delete":
        model = json.loads(body) if body else {}
        if not isinstance(model, dict) or set(model) != {"ids"} or not isinstance(model["ids"], list) or not model["ids"]:
            raise ValueError('Send {"ids": [...]}')
        delete(con, [_key(value) for value in model["ids"]], address)
        return handler.reply(b"", code=204)
    elif method == "PUT" and suffix and not action:
        row = _row(con, _key(identifier))
        current = {"name": row[2], "mime_type": row[5], "data": base64.b64encode(row[9]).decode("ascii")}
        return handler.reply(save(con, {**current, **_body(body), "uid": row[1]}, address))
    elif method == "DELETE" and suffix and not action:
        delete(con, [_row(con, _key(identifier))[1]], address)
        return handler.reply(b"", code=204)
    return handler.reply({"error": "Unknown endpoint"}, code=404)


def serve(handler, con, suffix, body):
    try:
        return _route(handler, con, suffix, body)
    except Missing as error:
        return handler.reply({"error": str(error)}, code=404)
    except (ValueError, TypeError, sqlite3.IntegrityError) as error:
        return handler.reply({"error": str(error)}, code=400)
