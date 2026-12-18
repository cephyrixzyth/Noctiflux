"""Signed routes for workers: the machines that process files.

    GET    /api/workers                 every worker, the built-in one first
    GET    /api/workers/<id>            one worker
    POST   /api/workers                 add a worker: needs "address"
    POST   /api/workers/register        {"address"}: the worker with this address, added when it is new
    PUT    /api/workers/<id>            change the fields that are sent
    POST   /api/workers/<id>/enable     let the worker take files
    POST   /api/workers/<id>/disable    stop giving it files
    DELETE /api/workers/<id>            remove a worker that has no active file
    POST   /api/workers/delete          remove several: {"ids": [...]}
"""
import json
from uuid import UUID

import agents
import public_agents as store

ROUTES = tuple(" ".join(line.split()[:2]).replace("<id>", "{id}") for line in __doc__.splitlines()
               if line.strip().startswith(("GET ", "POST ", "PUT ", "DELETE ")))
ACTOR = store.API_ACTOR
ROOT = store.ROOT

PLAIN = {"name": "name", "address": "address", "icon": "icon", "enabled": "enabled", "priority": "priority",
         "runners": "flowRunners", "schedule": "schedule", "ignore_schedule": "disableSchedule",
         "max_file_mb": "maxFileSizeMb", "pre_run_script": "preExecuteScript", "temp_path": "tempPath"}
PERMISSIONS = {"files": "permissionsFiles", "folders": "permissionsFolders", "keep_owner": "dontChangeOwner",
               "keep_permissions": "dontSetPermissions"}
COSTS = {"audio": "costAudio", "sd": "costSD", "720p": "cost720p", "1080p": "cost1080p", "4k": "cost4k",
         "undetermined": "costUndetermined"}
ORDERS = ("as_found", "random", "smallest_first", "largest_first", "newest_first", "oldest_first", "alphabetical")
LIBRARY_MODES = ("all", "only", "all_except")
RESOLUTIONS = ("unknown", "sd", "720p", "1080p", "2k", "4k")
STATUS = {0: "offline", 1: "idle", 2: "working", 3: "disabled", 4: "out_of_schedule", 8: "no_runners"}
SYSTEMS = {1: "windows", 2: "linux", 3: "macos", 5: "freebsd"}
ARCHITECTURES = {1: "x86", 2: "x64", 3: "arm32", 4: "arm64"}
TOP = {*PLAIN, "processing_order", "libraries", "video", "mappings", "variables", "permissions", "costs"}


def _date(value):
    return None if not value or value.startswith(("0001-01-01", "1970-01-01")) else value


def _pairs(rows):
    return [(row["key"], row["value"]) for row in rows or []]


def publish(item):
    """One worker as the signed API shows it."""
    order = item.get("processingOrder")
    shown = {"id": item["uid"]}
    shown.update((key, item.get(local)) for key, local in PLAIN.items())
    shown.update(
        built_in=item["uid"] == agents.local_uid(),
        schedule=item.get("schedule") or agents.ALL_HOURS, ignore_schedule=bool(item.get("disableSchedule")),
        max_file_mb=item.get("maxFileSizeMb") or 0,
        processing_order=ORDERS[order] if isinstance(order, int) and 0 <= order < len(ORDERS) else None,
        libraries={"mode": LIBRARY_MODES[item.get("allLibraries") or 0],
                   "ids": [entry["uid"] for entry in item.get("libraries") or []]},
        video={"codecs": item.get("videoCodecs") or [],
               "resolutions": [RESOLUTIONS[value] for value in item.get("videoResolutions") or []]},
        mappings=[{"from": source, "to": target} for source, target in _pairs(item.get("mappings"))],
        variables=dict(_pairs(item.get("variables"))),
        permissions={key: item.get(local) for key, local in PERMISSIONS.items()},
        costs={key: item.get(local) or 0 for key, local in COSTS.items()},
        status=STATUS.get(item["status"], "offline"), last_seen=_date(item["lastSeen"]),
        files_done=item["processedFiles"],
        system={"os": SYSTEMS.get(item["operatingSystem"]), "architecture": ARCHITECTURES.get(item["architecture"]),
                "version": item["version"], "hardware": item["hardwareInfo"], "base_path": item["basePath"],
                "config_path": item["configPath"]},
        created=_date(item["dateCreated"]), modified=_date(item["dateModified"]),
    )
    for key in ("keep_owner", "keep_permissions"):
        shown["permissions"][key] = bool(shown["permissions"][key])
    return shown


def _group(value, label, names):
    if not isinstance(value, dict):
        raise ValueError(f"{label} is an object")
    if set(value) - set(names):
        raise ValueError(f"Unknown {label} field: " + ", ".join(sorted(set(value) - set(names))))
    return value


def _choice(value, label, names):
    if value not in names:
        raise ValueError(f"{label} is one of " + ", ".join(names))
    return names.index(value)


def accept(body):
    """The fields of a request, in the names the worker store reads."""
    model = json.loads(body) if body else {}
    if not isinstance(model, dict):
        raise ValueError("Expected a JSON object")
    if set(model) - TOP:
        raise ValueError("Unknown field: " + ", ".join(sorted(set(model) - TOP)))
    result = {local.casefold(): model[key] for key, local in PLAIN.items() if key in model}
    if model.get("processing_order") is not None:
        result["processingorder"] = _choice(model["processing_order"], "processing_order", ORDERS)
    elif "processing_order" in model:
        result["processingorder"] = None
    if "libraries" in model:
        chosen = _group(model["libraries"], "libraries", ("mode", "ids"))
        if "mode" in chosen:
            result["alllibraries"] = _choice(chosen["mode"], "libraries.mode", LIBRARY_MODES)
        if "ids" in chosen:
            if not isinstance(chosen["ids"], list):
                raise ValueError("libraries.ids is a list")
            result["libraries"] = [{"uid": value} for value in chosen["ids"]]
    if "video" in model:
        video = _group(model["video"], "video", ("codecs", "resolutions"))
        if "codecs" in video:
            result["videocodecs"] = video["codecs"]
        if "resolutions" in video:
            if not isinstance(video["resolutions"], list):
                raise ValueError("video.resolutions is a list")
            result["videoresolutions"] = [_choice(value, "A video resolution", RESOLUTIONS)
                                          for value in video["resolutions"]]
    if "mappings" in model:
        rows = model["mappings"]
        if not isinstance(rows, list) or any(not isinstance(row, dict) or set(row) != {"from", "to"} for row in rows):
            raise ValueError('mappings is a list of {"from", "to"}')
        result["mappings"] = [{"key": row["from"], "value": row["to"]} for row in rows]
    if "variables" in model:
        if not isinstance(model["variables"], dict):
            raise ValueError("variables is an object")
        result["variables"] = [{"key": name, "value": value} for name, value in model["variables"].items()]
    for key, names in (("permissions", PERMISSIONS), ("costs", COSTS)):
        if key in model:
            result.update((local.casefold(), value) for name, value in _group(model[key], key, names).items()
                          for local in (names[name],))
    return result


def _key(value):
    try:
        key = str(UUID(value))
    except (ValueError, AttributeError, TypeError):
        raise ValueError("Expected a worker id") from None
    if key != value.lower():
        raise ValueError("Expected a worker id")
    return key


def _save(handler, con, model, wake, refresh_runners):
    with con:
        con.execute("BEGIN IMMEDIATE")
        result = store.save_profile(con, model, actor=ACTOR, ip=handler.client_address[0], route=ROOT)
    if result["uid"] == agents.local_uid() and refresh_runners:
        refresh_runners()
    wake.set()
    return result


def _switch(handler, con, uid, enabled, wake):
    with con:
        con.execute("BEGIN IMMEDIATE")
        item = store.db_agent(con, uid)
        config = agents.profile(con, uid)
        config["enabled"] = enabled
        store.write(con, uid, config)
        updated = store.db_agent(con, uid)
        store.log_change(con, uid, "Updated", item, updated, ACTOR, handler.client_address[0], ROOT,
                         "enable" if enabled else "disable")
    wake.set()
    return handler.reply(publish(updated))


def _remove(handler, con, uids, wake):
    with con:
        con.execute("BEGIN IMMEDIATE")
        store.delete(con, uids, handler.client_address[0])
    wake.set()
    return handler.reply(b"", code=204)


def _route(handler, con, suffix, body, wake, refresh_runners):
    method = handler.command
    if method == "GET":
        if not suffix:
            return handler.reply([publish(item) for item in store.list_agents(con)])
        if "/" not in suffix:
            return handler.reply(publish(store.db_agent(con, _key(suffix))))
    elif method == "POST" and not suffix:
        model = accept(body)
        if not model.get("address"):
            raise ValueError("A worker needs an address")
        return handler.reply(publish(_save(handler, con, model, wake, refresh_runners)), code=201)
    elif method == "POST" and suffix == "register":
        model = json.loads(body) if body else {}
        if not isinstance(model, dict) or set(model) != {"address"}:
            raise ValueError('Send {"address"}')
        known = len(store.catalog(con))
        item = store.register(con, model["address"], handler.client_address[0])
        wake.set()
        return handler.reply(publish(item), code=201 if len(store.catalog(con)) > known else 200)
    elif method == "POST" and suffix == "delete":
        model = json.loads(body) if body else {}
        if not isinstance(model, dict) or set(model) != {"ids"} or not isinstance(model["ids"], list) or not model["ids"]:
            raise ValueError('Send {"ids": [...]}')
        return _remove(handler, con, [_key(value) for value in model["ids"]], wake)
    elif method == "PUT" and suffix and "/" not in suffix:
        uid = _key(suffix)
        store.db_agent(con, uid)
        return handler.reply(publish(_save(handler, con, {**accept(body), "uid": uid}, wake, refresh_runners)))
    elif method == "POST" and suffix.endswith(("/enable", "/disable")) and suffix.count("/") == 1:
        uid, _, action = suffix.partition("/")
        return _switch(handler, con, _key(uid), action == "enable", wake)
    elif method == "DELETE" and suffix and "/" not in suffix:
        uid = _key(suffix)
        store.db_agent(con, uid)
        return _remove(handler, con, [uid], wake)
    return handler.reply({"error": "Unknown endpoint"}, code=404)


def serve(handler, con, suffix, body, *, wake, refresh_runners):
    try:
        return _route(handler, con, suffix, body, wake, refresh_runners)
    except store.Missing:
        return handler.reply({"error": "No worker has this id"}, code=404)
    except store.Busy as error:
        return handler.reply({"error": str(error)}, code=409)
    except (ValueError, TypeError) as error:
        return handler.reply({"error": str(error)}, code=400)
