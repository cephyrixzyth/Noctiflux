"""Signed routes for tasks: scripts that run on a schedule or when something happens to a file.

    GET    /api/tasks                   every task with its last runs
    GET    /api/tasks/<id>              one task
    GET    /api/tasks/by-name/<name>    one task by its name
    POST   /api/tasks                   create: "name", "script" and optional "trigger", "schedule",
                                        "libraries", "enabled"
    PUT    /api/tasks/<id>              change the fields that are sent
    POST   /api/tasks/<id>/enable       let the task run
    POST   /api/tasks/<id>/disable      stop it from running
    POST   /api/tasks/<id>/run          run it now and answer with the result
    DELETE /api/tasks/<id>              remove a task
    POST   /api/tasks/delete            remove several: {"ids": [...]}
"""
import json
import sqlite3
from urllib.parse import unquote
from uuid import UUID

import audit_log
from public_api import DuplicateGlobalVariable
import public_tasks as store
import tasks

ROUTES = tuple(" ".join(line.split()[:2]).replace("<id>", "{id}").replace("<name>", "{name}")
               for line in __doc__.splitlines() if line.strip().startswith(("GET ", "POST ", "PUT ", "DELETE ")))
ROOT = "/api/tasks"
ACTOR = ("API", "api")
TRIGGERS = ("schedule", "file_added", "file_processing", "file_processed", "file_succeeded", "file_failed",
            "update_available", "updating")
FIELDS = ("name", "enabled", "trigger", "script", "schedule", "libraries")


class Missing(ValueError):
    pass


def _date(value):
    return None if not value or value.startswith(("0001-01-01", "1970-01-01")) else value


def run_record(entry):
    return {"ran_at": entry.get("runAt"), "success": bool(entry.get("success")), "log": entry.get("log") or "",
            "result": entry.get("returnValue")}


def publish(doc):
    """One task as the signed API shows it."""
    return {"id": doc["uid"], "name": doc["name"], "enabled": doc["enabled"],
            "trigger": TRIGGERS[store.TYPE_IDS.index(doc["type"])], "script": doc["script"],
            "schedule": doc["schedule"], "libraries": [item["uid"] for item in doc["libraries"] or ()],
            "created": doc["dateCreated"], "modified": doc["dateModified"], "last_run": _date(doc["lastRun"]),
            "runs": [run_record(entry) for entry in doc["runHistory"]]}


def accept(body):
    """The fields of a request, in the names the task store reads."""
    model = json.loads(body) if body else {}
    if not isinstance(model, dict):
        raise ValueError("Expected a JSON object")
    if set(model) - set(FIELDS):
        raise ValueError("Unknown field: " + ", ".join(sorted(set(model) - set(FIELDS))))
    if "trigger" in model and model["trigger"] not in TRIGGERS:
        raise ValueError("trigger is one of " + ", ".join(TRIGGERS))
    if "enabled" in model and type(model["enabled"]) is not bool:
        raise ValueError("enabled is true or false")
    schedule = model.get("schedule")
    if schedule is not None and (not isinstance(schedule, str) or len(schedule) != 672 or set(schedule) - {"0", "1"}):
        raise ValueError("schedule is 672 quarter hours of 0 and 1, Sunday first, or null")
    if "libraries" in model and (not isinstance(model["libraries"], list)
                                 or any(not isinstance(value, str) for value in model["libraries"])):
        raise ValueError("libraries is a list of library ids")
    return model


def _key(value):
    try:
        key = str(UUID(value))
    except (ValueError, AttributeError, TypeError):
        raise ValueError("Expected a task id") from None
    if key != value.lower():
        raise ValueError("Expected a task id")
    return key


def _record(con, identifier):
    uid = _key(identifier)
    record = next((row for row in store.catalog(con) if row["uid"] == uid), None)
    if record is None:
        raise Missing("No task has this id")
    return record


def _shown(con, record):
    return publish(store.document(con, record, store.library_refs(con)))


def _save(handler, con, fields, current=None):
    """Save the task that results from laying the sent fields over the current ones."""
    merged = {**(current or {"trigger": "schedule", "enabled": False, "schedule": None, "libraries": []}), **fields}
    if not merged.get("script"):
        raise ValueError("A task needs a script")
    model = {"name": merged.get("name"), "enabled": merged["enabled"], "script": merged["script"],
             "type": store.TYPE_IDS[TRIGGERS.index(merged["trigger"])], "schedule": merged["schedule"],
             "libraries": [{"uid": value} for value in merged["libraries"]]}
    if current:
        model["uid"] = current["id"]
    audit_log.watch(con, ROOT, ACTOR, handler.client_address[0], "save")
    return publish(store.save(con, model))


def _switch(handler, con, identifier, enabled):
    audit_log.watch(con, ROOT, ACTOR, handler.client_address[0], "enable" if enabled else "disable")
    with con:
        con.execute("BEGIN IMMEDIATE")
        record = _record(con, identifier)
        if modified := tasks.set_enabled(con, record["id"], enabled):
            record.update(enabled=enabled, modified=modified)
        return handler.reply(_shown(con, record))


def _delete(handler, con, ids):
    audit_log.watch(con, ROOT, ACTOR, handler.client_address[0], "delete")
    with con:
        con.execute("BEGIN IMMEDIATE")
        for record in store.catalog(con):
            if record["uid"] in ids:
                tasks.save(con, dict(id=record["id"], remove=True))
    return handler.reply(b"", code=204)


def _route(handler, con, suffix, body, data, wake, db):
    method = handler.command
    identifier, _, action = suffix.partition("/")
    if method == "GET":
        with con:
            con.execute("BEGIN")
            if not suffix:
                refs = store.library_refs(con)
                return handler.reply([publish(store.document(con, record, refs)) for record in store.catalog(con)])
            if identifier == "by-name":
                name = unquote(action).casefold()
                record = next((row for row in store.catalog(con) if row["name"].casefold() == name), None)
                if record is None:
                    raise Missing("No task has this name")
                return handler.reply(_shown(con, record))
            if not action:
                return handler.reply(_shown(con, _record(con, identifier)))
    elif method == "POST" and not suffix:
        return handler.reply(_save(handler, con, accept(body)), code=201)
    elif method == "POST" and suffix == "delete":
        model = json.loads(body) if body else {}
        if not isinstance(model, dict) or set(model) != {"ids"} or not isinstance(model["ids"], list) or not model["ids"]:
            raise ValueError('Send {"ids": [...]}')
        return _delete(handler, con, {_key(value) for value in model["ids"]})
    elif method == "POST" and action in ("enable", "disable"):
        return _switch(handler, con, identifier, action == "enable")
    elif method == "POST" and action == "run":
        record = _record(con, identifier)
        outcome = tasks.run_now(con, record["id"], data=data, db=db)
        if wake and outcome["success"]:
            wake.set()
        return handler.reply(run_record(outcome))
    elif method == "PUT" and suffix and not action:
        current = _shown(con, _record(con, identifier))
        return handler.reply(_save(handler, con, accept(body), current))
    elif method == "DELETE" and suffix and not action:
        return _delete(handler, con, {_record(con, identifier)["uid"]})
    return handler.reply({"error": "Unknown endpoint"}, code=404)


def serve(handler, con, suffix, body, *, data, wake, db=None):
    try:
        return _route(handler, con, suffix, body, data, wake, db)
    except Missing as error:
        return handler.reply({"error": str(error)}, code=404)
    except DuplicateGlobalVariable as error:
        return handler.reply({"error": str(error)}, code=409)
    except (ValueError, TypeError, sqlite3.IntegrityError) as error:
        return handler.reply({"error": str(error)}, code=400)
