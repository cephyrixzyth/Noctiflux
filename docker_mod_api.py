"""Signed routes for Docker Mods: shell scripts that prepare the container at start.

    GET    /api/docker-mods                 every mod, in the order they run
    GET    /api/docker-mods/<id>            one mod
    GET    /api/docker-mods/<id>/export     the mod as a shell script file
    POST   /api/docker-mods                 create: "name", "code" and optional "description", "author",
                                            "help", "icon", "enabled"
    PUT    /api/docker-mods/<id>            change the fields that are sent
    POST   /api/docker-mods/<id>/enable     run it at start
    POST   /api/docker-mods/<id>/disable    leave it out
    POST   /api/docker-mods/move            {"ids": [...], "direction": "up" or "down"}
    DELETE /api/docker-mods/<id>            remove a mod
    POST   /api/docker-mods/delete          remove several: {"ids": [...]}
"""
from urllib.parse import quote
from uuid import UUID

import docker_mods
from signed_common import Missing, body, guarded, ids, key, routes

ROOT = "/api/docker-mods"
ROUTES = routes(__doc__)
FIELDS = (*docker_mods.FIELDS, "enabled")


def uids(model):
    raw = model.get("uids")
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("Provide a list of ids")
    return list(dict.fromkeys(str(UUID(uid)) for uid in raw))


def download(handler, doc):
    filename = quote(doc["name"] + ".sh", safe="")
    return handler.reply(docker_mods.export(doc).encode(), kind="application/octet-stream",
                         headers={"Content-Disposition": "attachment; filename*=UTF-8''" + filename})


def publish(doc):
    return dict(id=doc["uid"], name=doc["name"], description=doc.get("description"), author=doc.get("author"),
                help=doc.get("help"), icon=doc.get("icon"), code=doc["code"], enabled=doc["enabled"],
                built_in=bool(doc.get("repository")), order=doc["order"],
                created=doc["dateCreated"], modified=doc["dateModified"])


def _one(con, uid):
    doc = docker_mods.get(con, uid)
    if doc is None:
        raise Missing("No Docker Mod has this id")
    return doc


def _route(handler, con, suffix, raw, sync):
    actor, ip, method = ("Signed API", "api"), handler.client_address[0], handler.command
    identifier, _, action = suffix.partition("/")
    if method == "GET" and not suffix:
        return handler.reply([publish(doc) for doc in docker_mods.list_mods(con)])
    if method == "POST" and not suffix:
        doc = docker_mods.save(con, body(raw, FIELDS, ("name", "code")), actor, ip)
        sync()
        return handler.reply(publish(doc), code=201)
    if method == "POST" and suffix == "delete":
        docker_mods.delete(con, ids(raw), actor, ip)
        sync()
        return handler.reply(b"", code=204)
    if method == "POST" and suffix == "move":
        model = body(raw, ("ids", "direction"), ("ids", "direction"))
        if model["direction"] not in ("up", "down") or not isinstance(model["ids"], list) or not model["ids"]:
            raise ValueError('Send {"ids": [...], "direction": "up" or "down"}')
        docker_mods.move(con, [key(value) for value in model["ids"]], model["direction"] == "up", actor, ip)
        sync()
        return handler.reply(b"", code=204)
    if not identifier:
        return NotImplemented
    uid = key(identifier)
    if method == "GET" and not action:
        return handler.reply(publish(_one(con, uid)))
    if method == "GET" and action == "export":
        return download(handler, _one(con, uid))
    if method == "PUT" and not action:
        _one(con, uid)
        doc = docker_mods.save(con, {**body(raw, FIELDS), "uid": uid}, actor, ip)
    elif method == "POST" and action in ("enable", "disable"):
        _one(con, uid)
        docker_mods.set_state(con, uid, action == "enable", actor, ip)
        sync()
        return handler.reply(b"", code=204)
    elif method == "DELETE" and not action:
        _one(con, uid)
        docker_mods.delete(con, [uid], actor, ip)
        sync()
        return handler.reply(b"", code=204)
    else:
        return NotImplemented
    sync()
    return handler.reply(publish(doc))


def serve(handler, con, suffix, raw, sync):
    return guarded(handler, lambda: _route(handler, con, suffix, raw, sync))
