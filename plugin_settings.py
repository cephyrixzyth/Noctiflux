"""Saved settings for the built-in integrations."""

from contextlib import contextmanager
from contextvars import ContextVar
import re
from urllib.parse import urlsplit

import chat_notifications
import credential_store
import media_connections


MEDIA = {name.casefold(): name for name in media_connections.SERVICES}
ARR = {"radarr", "sonarr"}
KEY = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,79}\Z", re.ASCII)
_job_settings = ContextVar("plugin_integration_settings", default={})


def setup(con):
    con.execute("""CREATE TABLE IF NOT EXISTS plugin_settings(
        package TEXT PRIMARY KEY COLLATE NOCASE, document TEXT NOT NULL)""")


def _field(name, kind="text", required=True):
    return {"name": name, "kind": kind, "required": required, "requireUnique": False}


_SERVER = (_field("server_url"), _field("access_token", "password"))
_ARR = (_field("server_url"), _field("api_key", "password"),
        {"name": "mapping", "kind": "mapping", "required": False, "requireUnique": True})
_MAPPING = _ARR[2]
_ACCOUNT = (_field("server_url"), _field("user"), _field("access_token", "password"), _MAPPING)
# Settings each built-in integration reads while a job runs.
INTEGRATIONS = {
    "AcoustID": (_field("api_key", "password"),),
    "Apprise": (_field("server_url"), _field("endpoint", required=False)),
    "Audiobookshelf": (*_SERVER, _MAPPING),
    "ClamAV": (_field("address"),),
    "Discord": (_field("webhook_id"), _field("webhook_token", "password")),
    "Emby": _SERVER,
    "Encryption": (_field("passphrase", "password", required=False), _field("public_keys", required=False), _field("private_key", "password", required=False)),
    "Gotenberg": (_field("server_url"),),
    "Gotify": _SERVER,
    "Jellyfin": _SERVER,
    "Kodi": (_field("server_url"), _field("user", required=False), _field("access_token", "password", required=False), _MAPPING),
    "Language model": (_field("server_url"), _field("model"), _field("api_key", "password", required=False)),
    "Lidarr": _ARR,
    "Navidrome": _ACCOUNT,
    "Nextcloud": (_field("url"), _field("username"), _field("password", "password")),
    "OpenSubtitles": (_field("api_key", "password"), _field("username", required=False),
                      _field("password", "password", required=False)),
    "Plex": _SERVER,
    "Pushbullet": (_field("api_token", "password"),),
    "Pushover": (_field("api_token", "password"), _field("user_key", "password")),
    "Radarr": _ARR,
    "Sonarr": _ARR,
    "Matrix": (_field("server_url"), _field("room_id"), _field("access_token", "password")),
    "ntfy": (_field("server_url", required=False), _field("topic"), _field("access_token", "password", required=False)),
    "qBittorrent": (_field("server_url"), _field("user", required=False), _field("access_token", "password", required=False), _MAPPING),
    "Readarr": _ARR,
    "SABnzbd": _ARR,
    "Slack": (_field("webhook_url", "password"),),
    "Teams": (_field("webhook_url", "password"),),
    "Trakt": (_field("client_id", "password"), _field("user")),
    "TheTVDB": (_field("api_key", "password"), _field("pin", "password", required=False)),
    "TMDB": (_field("access_token", "password"),),
    "Telegram": (_field("bot_token", "password"), _field("chat_id")),
}
_BY_KEY = {name.casefold(): name for name in INTEGRATIONS}


def catalog():
    return [{"filename": name, "name": name, "package": name, "configurable": True} for name in sorted(INTEGRATIONS, key=str.casefold)]


def lookup(con, name):
    package = _BY_KEY.get(name.casefold()) if isinstance(name, str) else None
    if package is None:
        raise ValueError("Integration is unavailable")
    return package, package, [dict(field) for field in INTEGRATIONS[package]]


def values(con, package, *, saved_only=False):
    key = package.casefold()
    if service := MEDIA.get(key):
        model = credential_store.load(con, "media_connections", service)
        if model is None:
            model = {} if saved_only else media_connections.settings(service)
        if key in ARR and "access_token" in model:
            model["api_key"] = model.pop("access_token")
    else:
        model = credential_store.load(con, "plugin_settings", package) or {}
    return model


def editor(con, filename):
    name, package, schema = lookup(con, filename)
    model = values(con, package)
    visible, stored = {}, []
    for field in schema:
        key, kind = field["name"], field["kind"]
        if kind == "password":
            if model.get(key):
                stored.append(key)
        elif key in model:
            visible[key] = model[key]
    return {"name": name, "package": package, "fields": schema, "values": visible, "stored": stored,
            "hint": chat_notifications.HINTS.get(package, ""), "testable": package in chat_notifications.TESTABLE}


def normalize(schema, model, *, required):
    result = {}
    for field in schema:
        key, kind = field["name"], field["kind"]
        if key not in model:
            if required and field["required"]:
                raise ValueError(f"Enter {key}")
            continue
        value = model[key]
        if value is None and not required:
            continue
        if kind == "boolean":
            if type(value) is not bool:
                raise ValueError(f"Expected a checkbox value for {key}")
        elif kind == "mapping":
            if not isinstance(value, list) or len(value) > 500:
                raise ValueError(f"Enter up to 500 pairs for {key}")
            if any(not isinstance(row, dict) or set(row) != {"Key", "Value"}
                   or not isinstance(row["Key"], str) or not row["Key"].strip()
                   or row["Value"] is not None and not isinstance(row["Value"], str) for row in value):
                raise ValueError(f"Enter valid path pairs for {key}")
            if field["requireUnique"] and len({row["Key"] for row in value}) != len(value):
                raise ValueError(f"Each source path in {key} must be unique")
        elif not isinstance(value, str) or len(value) > 8192 or any(ord(char) < 32 for char in value):
            raise ValueError(f"Enter a valid text value for {key}")
        elif required and field["required"] and not value.strip():
            raise ValueError(f"Enter {key}")
        elif key in ("server_url", "url") and value:
            parts = urlsplit(value)
            if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
                raise ValueError(f"Enter an HTTP or HTTPS address for {key}")
            if parts.port is not None and not 0 < parts.port <= 65535:
                raise ValueError(f"Enter a valid port for {key}")
        result[key] = value
    return result


def store(con, package, model):
    key = package.casefold()
    if service := MEDIA.get(key):
        storage = dict(model)
        if key in ARR:
            storage["access_token"] = storage.pop("api_key", "")
        storage.setdefault("server_url", "")
        storage.setdefault("access_token", "")
        storage.setdefault("mapping", [])
        credential_store.save(con, "media_connections", service, storage)
    else:
        credential_store.save(con, "plugin_settings", package, model)


def clear(con, package):
    con.execute("DELETE FROM plugin_settings WHERE lower(package)=lower(?)", (package,))
    if service := MEDIA.get(package.casefold()):
        con.execute("DELETE FROM media_connections WHERE service=?", (service,))


def save(con, filename, obj):
    name, package, schema = lookup(con, filename)
    if obj.get("reset") is True:
        clear(con, package)
        return name
    incoming = obj.get("values")
    valid = {field["name"] for field in schema}
    if not isinstance(incoming, dict) or set(incoming) - valid:
        raise ValueError("Choose fields declared by this integration")
    previous = values(con, package)
    for key in ("server_url", "url"):
        if key not in incoming or not isinstance(incoming[key], str):
            continue
        if media_connections.origin(previous.get(key, "")) != media_connections.origin(incoming[key]):
            for field in schema:
                if field["kind"] == "password" and field["name"] not in incoming:
                    previous.pop(field["name"], None)
    store(con, package, normalize(schema, {**previous, **incoming}, required=True))
    return name


def for_plan(con, plan):
    import download_programs
    import watched
    from ai_text import PROVIDERS as MODELS
    from native_nextcloud import UPLOAD
    from native_notifications import PROVIDERS
    from file_protection import PROVIDERS as PROTECTION
    from pdf_tools import PROVIDERS as DOCUMENTS
    from movie_extras import PROVIDERS as FILMS
    from music_tools import PROVIDER as ACOUSTID, RECOGNIZE
    from subtitle_download import DOWNLOAD, PROVIDER as OPENSUBTITLES

    providers = {**PROVIDERS, **PROTECTION, **DOCUMENTS, **FILMS, **MODELS, UPLOAD: "Nextcloud", DOWNLOAD: OPENSUBTITLES, RECOGNIZE: ACOUSTID}
    plans = plan["definitions"].values() if isinstance(plan, dict) and "definitions" in plan else (plan,)
    needed = {providers[node["native"]] for definition in plans if isinstance(definition, dict)
              for node in definition.get("nodes", []) if node.get("native") in providers
              and providers[node["native"]] not in ("Email", "Local")}
    needed.update(watched.TRAKT for definition in plans if isinstance(definition, dict) for node in definition.get("nodes", [])
                  if watched.provider(node) == watched.TRAKT)
    needed.update(name for definition in plans if isinstance(definition, dict) for node in definition.get("nodes", [])
                  if (name := download_programs.provider(node)))
    if isinstance(plan, dict):
        needed.update(package["name"] for package in plan.get("nativePluginPackages", {}).values())
    import native_storage

    storages = native_storage.for_nodes(con, [node for definition in plans if isinstance(definition, dict)
                                              for node in definition.get("nodes", [])])
    return {name.casefold(): model for name, model in
            (*((name, values(con, name)) for name in needed), *storages.items()) if model}


@contextmanager
def using(settings):
    token = _job_settings.set(settings)
    try:
        yield
    finally:
        _job_settings.reset(token)


def current(package):
    return _job_settings.get().get(package.casefold(), {})
