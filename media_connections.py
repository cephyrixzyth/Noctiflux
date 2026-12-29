"""Server-wide defaults for media server and library management plugins."""
import json
import os
from contextlib import closing, contextmanager
from contextvars import ContextVar
from urllib.parse import urlsplit

import credential_store

SERVICES = ("Jellyfin", "Emby", "Plex", "Radarr", "Sonarr", "Lidarr", "Readarr", "Kodi", "Navidrome", "Audiobookshelf")
NAMED = ("Kodi", "Navidrome")  # These sign in with a user name and a password.
server_db = None
_job_settings = ContextVar("media_connection_settings", default=None)


def setup(con, connect):
    global server_db
    con.execute("CREATE TABLE IF NOT EXISTS media_connections(service TEXT PRIMARY KEY, config TEXT NOT NULL)")
    server_db = connect


def settings(service, con=None):
    if service not in SERVICES:
        raise ValueError("Unknown media service")
    if con is not None:
        saved = credential_store.load(con, "media_connections", service)
        if saved is not None:
            return saved
    prefix = "NOCTIFLUX_" + service.upper() + "_"
    credential = "API_KEY" if service in ("Radarr", "Sonarr", "Lidarr", "Readarr") else "PASSWORD" if service in NAMED else "TOKEN"
    config = {"server_url": os.getenv(prefix+"SERVER", ""), "access_token": os.getenv(prefix+credential, ""),
              "mapping": json.loads(os.getenv(prefix+"MAPPING", "[]"))}
    if (service == "Emby" or service in NAMED) and (user := os.getenv(prefix+"USER")):
        config["user"] = user
    return config


def origin(server):
    url = urlsplit(server)
    return url.scheme, url.hostname, url.port or {"https": 443, "http": 80}.get(url.scheme)


def for_plan(con, plan):
    from native_arr import KINDS
    from native_jellyfin import KIND, EMBY
    from native_plex import UPDATER, ANALYZE
    from library_refresh import SERVICES as REFRESHED
    import watched
    services = {**REFRESHED, KIND: "Jellyfin", EMBY: "Emby", UPDATER: "Plex", ANALYZE: "Plex"}
    services.update({kind: kind.split(".")[1] for kind in KINDS})
    plans = plan["definitions"].values() if isinstance(plan, dict) and "definitions" in plan else (plan,)
    needed = set()
    uses_plex = False
    for definition in plans:
        if isinstance(definition, dict):
            for node in definition.get("nodes", []):
                service = services.get(node.get("native")) or watched.provider(node)
                model = node.get("model") or {}
                if not service:
                    continue
                uses_plex |= service == "Plex"
                server = model.get("server_url") or ""
                credential = model.get("api_key") or model.get("access_token") or ""
                dynamic = service in ("Radarr", "Sonarr") and ("{" in server or "{" in credential)
                if not server.strip() or not credential.strip() or dynamic:
                    needed.add(service)
    configs = {}
    if uses_plex and "Plex" not in needed:
        saved = credential_store.load(con, "media_connections", "Plex")
        if saved is not None:
            configs["Plex"] = {"ignore_certificate_errors": saved.get("ignore_certificate_errors", False)}
    for service in needed:
        saved = credential_store.load(con, "media_connections", service)
        if saved is not None:
            configs[service] = saved
    return configs


@contextmanager
def job_settings(configs):
    token = _job_settings.set(configs)
    try:
        yield
    finally:
        _job_settings.reset(token)


def current(service):
    active = _job_settings.get()
    if active is not None:
        return active[service] if service in active else settings(service)
    if server_db is not None:
        with closing(server_db()) as con:
            return settings(service, con)
    return settings(service)


def resolve(service, model):
    override = model.get("server_url") or ""
    if override.strip() and model.get("access_token"):
        return override, model["access_token"], model.get("mapping") or []
    config = current(service)
    server = override or config["server_url"]
    token = model.get("access_token") or (config["access_token"] if origin(server) == origin(config["server_url"]) else "")
    mapping = model.get("mapping") or [] if override.strip() else config["mapping"]
    return server, token, mapping


def user(service, model, server):
    """The user name that goes with ``server``: the saved one belongs to the saved address only."""
    config = current(service)
    return model.get("user") or (config.get("user") or "" if origin(server) == origin(config["server_url"]) else "")


def save(con, data):
    service = data.get("service")
    if service not in SERVICES:
        raise ValueError("Unknown media service")
    con.execute("BEGIN IMMEDIATE")
    if data.get("reset") is True:
        con.execute("DELETE FROM media_connections WHERE service=?", (service,))
        return
    server = data.get("server_url")
    if not isinstance(server, str) or urlsplit(server).scheme not in ("http", "https") or not urlsplit(server).hostname:
        raise ValueError("Enter an HTTP or HTTPS server address")
    mapping = data.get("mapping", [])
    if not isinstance(mapping, list) or not all(isinstance(p, dict) and isinstance(p.get("Key"), str)
            and (p.get("Value") is None or isinstance(p["Value"], str)) for p in mapping):
        raise ValueError("Enter path mappings with Key and Value fields")
    previous = settings(service, con)
    token = data.get("access_token", previous["access_token"] if origin(server) == origin(previous["server_url"]) else "")
    if not isinstance(token, str) or not token.strip() and service != "Kodi" or any(ord(c)<32 for c in token):
        raise ValueError("Enter an access token")
    config = {"server_url": server, "access_token": token, "mapping": mapping}
    if (service == "Emby" or service in NAMED) and ("user" in data or "user" in previous):
        user = data.get("user", previous.get("user", ""))
        if not isinstance(user,str) or any(ord(char)<32 for char in user):
            raise ValueError("Enter a user name")
        config["user"] = user.strip()
    if service == "Plex":
        ignore = data.get("ignore_certificate_errors", previous.get("ignore_certificate_errors", False))
        if type(ignore) is not bool:
            raise ValueError("Expected a boolean for ignore_certificate_errors")
        config["ignore_certificate_errors"] = ignore
    credential_store.save(con, "media_connections", service, config)
