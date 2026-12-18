"""Signed routes for files: the queue, finished and failed files, and what can be done to them.

    GET    /api/files                  {"total", "files"}; filter with status, library, blueprint, worker, tag,
                                       search; order with sort; page with limit and offset
    GET    /api/files/counts           how many files are in each status
    GET    /api/files/libraries        the libraries that have files, by id
    GET    /api/files/<id>             one file with its steps, variables and metadata
    GET    /api/files/<id>/log         the processing log as text; source=server for the server's side,
                                       format=html with lines=N for a page of the last N lines; the log of a
                                       removed file stays readable
    GET    /api/files/<id>/log/download  the processing log as a file
    GET    /api/files/<id>/download    the result, or the original when there is no result
    GET    /api/files/<id>/thumbnail   the stored preview image
    POST   /api/files                  add files by path: {"paths", "blueprint", "worker", "variables"}
    POST   /api/files/scan             {"path", "library"}: queue one file of a library now
    POST   /api/files/lookup           {"ids"}: several files at once
    POST   /api/files/search           {"path", "library", "status", "from", "to", "finished_from",
                                       "finished_to", "order", "limit"}
    POST   /api/files/cancel           {"ids"}: stop running files and cancel queued ones
    POST   /api/files/prioritize       {"ids"}: move queued files to the front
    POST   /api/files/release          {"ids"}: end a hold
    POST   /api/files/force            {"ids"}: process even when the library is disabled or out of schedule
    POST   /api/files/unforce          {"ids"}: take that back
    POST   /api/files/reprocess        {"ids", "blueprint", "worker", "variables", "variable_mode", "bottom"}
    POST   /api/files/options          the same fields, without queueing finished files again
    POST   /api/files/status           {"ids", "status"}
    POST   /api/files/delete           {"ids", "from_disk"}; answers {"warning"} when something had to stay
    POST   /api/files/playback         {"path", "meta_id"}: where a connected media server plays this file
    DELETE /api/files/<id>             forget one file record
"""
import json
import posixpath
from urllib.parse import parse_qs
from uuid import UUID

import job_lifecycle
import public_files as store

ROUTES = tuple(" ".join(line.split()[:2]).replace("<id>", "{id}") for line in __doc__.splitlines()
               if line.strip().startswith(("GET ", "POST ", "PUT ", "DELETE ")))
STATUS = {"queued": 0, "done": 1, "processing": 2, "failed": 4, "on_hold": -3, "disabled": -2, "out_of_schedule": -1}
STATUS_NAMES = {number: name for name, number in STATUS.items()}
SORTS = {"size": "size", "size_desc": "sizedesc", "savings": "savings", "savings_desc": "savingsdesc",
         "time": "time", "time_desc": "timedesc"}
VARIABLE_MODES = ("keep", "merge", "replace")
MAX_PAGE = 1000


class Missing(ValueError):
    pass


def _date(value):
    if not value or value.startswith(("0001-01-01", "1970-01-01")):
        return None
    return value


def _seconds(span):
    """Seconds in a [-][d.]hh:mm:ss[.fffffff] duration."""
    if not span:
        return 0
    sign = -1 if span.startswith("-") else 1
    head, minutes, rest = span.lstrip("-").split(":")
    days, _, hours = head.rpartition(".")
    return sign * round((int(days or 0) * 24 + int(hours)) * 3600 + int(minutes) * 60 + float(rest), 3)


def _named(identifier, name):
    return {"id": identifier, "name": name} if identifier or name else None


def _doc(con, row, data):
    """The stored record, with the status the file is in right now."""
    doc = store.full(con, row, data)
    doc["status"] = row["status"] if row["active_status"] is None else row["active_status"]
    if store.awaiting_failure_handler(row):
        doc.update(failureReason="", finalSize=0, processingEnded=None)
    return doc


def publish(doc):
    """One file as the signed API shows it."""
    return {
        "id": doc["uid"], "path": doc["name"], "relative_path": doc["relativePath"] or None,
        "output_path": doc["outputPath"] or None, "status": STATUS_NAMES.get(doc["status"], "queued"),
        "failure": doc["failureReason"] or None,
        "blueprint": _named(doc["flowUid"], doc["flowName"]), "library": _named(doc["libraryUid"], doc["libraryName"]),
        "worker": _named(doc["agentUid"], doc["agentName"]) if doc["agentUid"] else None, "run_on": doc["processOnAgentUid"],
        "original_bytes": doc["originalSize"], "final_bytes": doc["finalSize"],
        "order": doc["order"], "forced": bool(doc["flags"] & 1), "is_folder": bool(doc["isDirectory"]),
        "source_missing": bool(doc["noLongerExistsAfterProcessing"]),
        "started": _date(doc["processingStarted"]), "finished": _date(doc["processingEnded"]),
        "seconds": _seconds(doc["processingTime"]), "hold_until": _date(doc["holdUntil"]),
        "source_created": _date(doc["creationTime"]), "source_modified": _date(doc["lastWriteTime"]),
        "steps": doc["executedNodes"], "variables": doc["customVariables"] or {}, "tags": doc["tags"] or [],
        "media": doc["additional"], "metadata": {"original": doc["originalMetadata"] or {}, "final": doc["finalMetadata"] or {}},
        "created": _date(doc["dateCreated"]), "modified": _date(doc["dateModified"]),
    }


SUMMARY = ("id", "path", "status", "failure", "blueprint", "library", "worker", "output_path", "original_bytes",
           "final_bytes", "forced", "seconds", "started", "finished", "created", "tags")


def summary(doc):
    shown = publish(doc)
    result = {key: shown[key] for key in SUMMARY}
    result["name"] = posixpath.basename(shown["path"].replace("\\", "/"))
    return result


def _key(value):
    try:
        key = UUID(value)
    except (ValueError, AttributeError, TypeError):
        raise ValueError("Expected a file id") from None
    if str(key) != value.lower():
        raise ValueError("Expected a file id")
    return key.hex


def _body(body, allowed, required=()):
    model = json.loads(body) if body else {}
    if not isinstance(model, dict):
        raise ValueError("Expected a JSON object")
    if set(model) - set(allowed):
        raise ValueError("Unknown field: " + ", ".join(sorted(set(model) - set(allowed))))
    if any(key not in model for key in required):
        raise ValueError("Missing field: " + ", ".join(key for key in required if key not in model))
    return model


def _ids(model):
    ids = model.get("ids")
    if not isinstance(ids, list) or not ids:
        raise ValueError("Send the ids of the files")
    return list(dict.fromkeys(_key(value) for value in ids))


def _status(value):
    if value not in STATUS:
        raise ValueError("status is one of " + ", ".join(STATUS))
    return STATUS[value]


def _whole(value, label, default, maximum=2**31 - 1):
    if value in (None, ""):
        return default
    if not (isinstance(value, int) and type(value) is int) and not (isinstance(value, str) and value.isdecimal()):
        raise ValueError(f"{label} is a whole number")
    return min(int(value), maximum)


def _row(con, identifier):
    row = store.file_row(con, _key(identifier))
    if row is None:
        raise Missing("No file has this id")
    return row


def _listing(con, data, query):
    unknown = set(query) - {"status", "library", "blueprint", "worker", "tag", "search", "sort", "limit", "offset"}
    if unknown:
        raise ValueError("Unknown filter: " + ", ".join(sorted(unknown)))
    scoped = {}
    if query.get("status"):
        scoped["status"] = str(_status(query["status"]))
    for key, local in (("library", "library"), ("blueprint", "flow"), ("worker", "agent"), ("tag", "tag")):
        if query.get(key):
            scoped[local] = str(UUID(_key(query[key])))
    if query.get("sort"):
        if query["sort"] not in SORTS:
            raise ValueError("sort is one of " + ", ".join(SORTS))
        scoped["sortby"] = SORTS[query["sort"]]
    limit = _whole(query.get("limit"), "limit", 100, MAX_PAGE)
    offset = _whole(query.get("offset"), "offset", 0)
    rows, _ = store.filtered_rows(con, scoped, compact=False, console=True)
    if needle := query.get("search", "").strip().casefold():
        rows = [row for row in rows if needle in (row["source"] or "").replace("\\", "/").casefold()]
    page = rows[offset:offset + limit] if limit else []
    return {"total": len(rows), "files": [summary(_doc(con, row, data)) for row in page]}


def _counts(con):
    counts = dict.fromkeys(STATUS, 0)
    for number, count in store.query_files(con, "SELECT status, COUNT(*) FROM files GROUP BY status"):
        if number in STATUS_NAMES:
            counts[STATUS_NAMES[number]] += count
    return counts


def _search(con, data, body):
    model = _body(body, ("path", "library", "status", "from", "to", "finished_from", "finished_to", "order", "limit"))
    query = {"limit": _whole(model.get("limit"), "limit", 500, MAX_PAGE)}
    if model.get("path") is not None:
        if not isinstance(model["path"], str):
            raise ValueError("path is text")
        query["path"] = model["path"].strip()
    if model.get("library"):
        query["library"] = str(UUID(model["library"]))
    if model.get("status"):
        query["status"] = _status(model["status"])
    for key, local in (("from", "fromdate"), ("to", "todate"), ("finished_from", "finishedprocessingfrom"),
                       ("finished_to", "finishedprocessingto")):
        if model.get(key):
            store.search_date_value(model[key])
            query[local] = model[key]
    if model.get("order") not in (None, "newest", "savings"):
        raise ValueError("order is newest or savings")
    query["orderby"] = int(model.get("order") == "savings")
    return [summary(_doc(con, row, data)) for row in store.search(con, query)]


def _options(model):
    """The reprocess fields in the names the queue code reads."""
    result = {"uids": model["ids"]}
    for key, local in (("blueprint", "flow"), ("worker", "agent")):
        if model.get(key):
            result[local] = {"uid": str(UUID(model[key]))}
    if model.get("variables") is not None:
        if not isinstance(model["variables"], dict):
            raise ValueError("variables is an object")
        result["customvariables"] = model["variables"]
    mode = model.get("variable_mode", "keep")
    if mode not in VARIABLE_MODES:
        raise ValueError("variable_mode is one of " + ", ".join(VARIABLE_MODES))
    result["mode"] = VARIABLE_MODES.index(mode)
    if type(model.get("bottom", False)) is not bool:
        raise ValueError("bottom is true or false")
    result["bottomofqueue"] = model.get("bottom", False)
    return result


def _post(handler, con, data, wake, suffix, body):
    ip = handler.client_address[0]
    if not suffix:
        model = _body(body, ("paths", "blueprint", "worker", "variables"), ("paths", "blueprint"))
        store.append_manually(con, data, ip, {"files": model["paths"], "flowuid": model["blueprint"],
                                              "agentuid": model.get("worker"), "customvariables": model.get("variables")})
        wake.set()
        return handler.reply(b"", code=204)
    if suffix == "scan":
        model = _body(body, ("path", "library"), ("path",))
        store.process_file(con, data, wake, ip, model["path"], store.optional_guid(model.get("library")))
        wake.set()
        return handler.reply(b"", code=204)
    if suffix == "lookup":
        keys = _ids(_body(body, ("ids",)))
        rows = [row for key in keys if (row := store.file_row(con, key)) is not None]
        return handler.reply([publish(_doc(con, row, data)) for row in rows])
    if suffix == "search":
        return handler.reply(_search(con, data, body))
    if suffix in ("cancel", "prioritize", "release", "force", "unforce"):
        keys = _ids(_body(body, ("ids",)))
        selection = {"uids": [str(UUID(key)) for key in keys]}
        if suffix in ("force", "unforce"):
            wanted = suffix == "force"
            forced = {row["id"]: bool(row["forced"]) for key in keys if (row := store.file_row(con, key)) is not None}
            selection["uids"] = [str(UUID(key)) for key, state in forced.items() if state != wanted]
            if selection["uids"]:
                store.perform_action(con, ip, "toggle-force", selection)
        else:
            action = {"cancel": "abort", "prioritize": "move-to-top", "release": "unhold"}[suffix]
            store.perform_action(con, ip, action, selection)
        wake.set()
        return handler.reply(b"", code=204)
    if suffix in ("reprocess", "options"):
        model = _body(body, ("ids", "blueprint", "worker", "variables", "variable_mode", "bottom"))
        model["ids"] = [str(UUID(key)) for key in _ids(model)]
        store.perform_action(con, ip, "reprocess" if suffix == "reprocess" else "set-process-options", _options(model))
        wake.set()
        return handler.reply(b"", code=204)
    if suffix == "status":
        model = _body(body, ("ids", "status"), ("status",))
        store.set_status(con, ip, _ids(model), _status(model["status"]), allow_running=True)
        wake.set()
        return handler.reply(b"", code=204)
    if suffix == "playback":
        from emby_playback import playback_url
        model = _body(body, ("path", "meta_id"), ("path",))
        return handler.reply({"url": playback_url(con, model["path"], model.get("meta_id")) or None})
    if suffix == "delete":
        model = _body(body, ("ids", "from_disk"))
        disk = model.get("from_disk", False)
        if type(disk) is not bool:
            raise ValueError("from_disk is true or false")
        return _delete(handler, con, data, _ids(model), disk)
    return handler.reply({"error": "Unknown endpoint"}, code=404)


def _delete(handler, con, data, keys, disk):
    ip = handler.client_address[0]
    action = "delete-files" if disk else "delete"
    issue = job_lifecycle.delete(con, data, keys, disk,
                                 lambda db, key: store.log_action(db, ip, key, action, event=False))
    if issue:
        return handler.reply({"warning": issue})
    return handler.reply(b"", code=204)


def _get(handler, con, data, suffix, query):
    if not suffix:
        return handler.reply(_listing(con, data, query))
    if suffix == "counts":
        return handler.reply(_counts(con))
    if suffix == "libraries":
        names = {}
        for identifier, name in store.query_files(con, "SELECT library_uid,library_name FROM files ORDER BY seq DESC"):
            if identifier:
                names.setdefault(identifier, name)
        return handler.reply(names)
    identifier, _, action = suffix.partition("/")
    key = _key(identifier)
    if action in ("log", "log/download"):
        unknown = set(query) - {"source", "format", "lines"}
        if unknown:
            raise ValueError("Unknown option: " + ", ".join(sorted(unknown)))
        source, layout = query.get("source", "runner"), query.get("format", "text")
        if source not in ("runner", "server"):
            raise ValueError("source is runner or server")
        if layout not in ("text", "html"):
            raise ValueError("format is text or html")
        _whole(query.get("lines"), "lines", 0)
        if action == "log/download":
            return store.signed_job_log(handler, con, data, key, "log/download", {})
        if source == "server":
            return store.signed_job_log(handler, con, data, key, "server-log", {})
        return store.signed_job_log(handler, con, data, key, "log",
                                    {"html": "true", "lines": query.get("lines", "")} if layout == "html"
                                    else {"html": "false"})
    row = _row(con, identifier)
    if not action:
        return handler.reply(publish(_doc(con, row, data)))
    if action == "thumbnail":
        image = con.execute("SELECT image FROM file_thumbnails WHERE job=?", (key,)).fetchone()
        if not image:
            raise Missing("This file has no thumbnail")
        return handler.reply(image[0], kind="image/webp")
    if action == "download":
        return store.download(handler, con, row, data, store.boolean(query.get("test", "false")))
    return handler.reply({"error": "Unknown endpoint"}, code=404)


def serve(handler, con, data, wake, suffix, body):
    store.prepare_queries(con, data)
    query = {name: values[-1] for name, values in parse_qs(handler.path.partition("?")[2]).items()}
    try:
        if handler.command == "GET":
            return _get(handler, con, data, suffix, query)
        if handler.command == "POST":
            return _post(handler, con, data, wake, suffix, body)
        if handler.command == "DELETE" and suffix and "/" not in suffix:
            _row(con, suffix)
            return _delete(handler, con, data, [_key(suffix)], False)
    except Missing as error:
        return handler.reply({"error": str(error)}, code=404)
    except job_lifecycle.Busy as error:
        return handler.reply({"error": str(error)}, code=409)
    except (ValueError, OSError) as error:
        return handler.reply({"error": str(error)}, code=400)
    return handler.reply({"error": "Unknown endpoint"}, code=404)
