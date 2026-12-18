"""The signed Docker Mod API shares the desk's stored definitions."""
from urllib.parse import parse_qs, quote
from uuid import UUID

import docker_mods
from public_files import boolean, fields

ROOT = "/api/dockermod"
ROUTES = [
    f"GET {ROOT}", f"GET {ROOT}/{{uid}}", f"POST {ROOT}", f"DELETE {ROOT}",
    f"GET {ROOT}/export/{{uid}}", f"PUT {ROOT}/state/{{uid}}", f"POST {ROOT}/move",
]


def uids(model):
    raw = model.get("uids")
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("Provide a Uids array")
    return list(dict.fromkeys(str(UUID(uid)) for uid in raw))


def download(handler, doc):
    filename = quote(doc["name"] + ".sh", safe="")
    return handler.reply(docker_mods.export(doc).encode(), kind="application/octet-stream",
                         headers={"Content-Disposition": "attachment; filename*=UTF-8''" + filename})


def serve(handler, con, suffix, body, sync):
    actor = ("Signed API", "api")
    ip = handler.client_address[0]
    method = handler.command
    try:
        if method == "GET":
            if not suffix:
                return handler.reply(docker_mods.list_mods(con))
            exporting = suffix.startswith("export/")
            uid = str(UUID(suffix.removeprefix("export/")))
            doc = docker_mods.get(con, uid)
            if exporting:
                return download(handler, doc) if doc else handler.reply(b"", code=404)
            return handler.reply(doc) if doc else handler.reply(b"", code=204)
        if method == "POST" and not suffix:
            doc = docker_mods.save(con, fields(body), actor, ip)
            sync()
            return handler.reply(doc)
        if method == "DELETE" and not suffix:
            docker_mods.delete(con, uids(fields(body)), actor, ip)
            sync()
            return handler.reply(b"")
        query = {key.lower(): values[-1] for key, values in parse_qs(handler.path.partition("?")[2]).items()}
        if method == "POST" and suffix == "move":
            up = boolean(query["up"]) if "up" in query else False
            docker_mods.move(con, uids(fields(body)), up, actor, ip)
            sync()
            return handler.reply(b"")
        if method == "PUT" and suffix.startswith("state/"):
            uid = str(UUID(suffix.removeprefix("state/")))
            enable = boolean(query["enable"]) if "enable" in query else None
            doc = docker_mods.set_state(con, uid, enable, actor, ip)
            if doc is None:
                return handler.reply(b"DockerMod not found.", kind="text/plain; charset=utf-8", code=400)
            sync()
            return handler.reply(True)
    except (ValueError, TypeError, AttributeError) as error:
        return handler.reply({"error": str(error)}, code=400)
    return handler.reply({"error": "Unknown endpoint"}, code=404)
