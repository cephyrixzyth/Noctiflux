"""Workflow services shared by agent transports."""

import json
import threading
import time
from contextlib import closing
from datetime import datetime, timezone
from urllib.parse import urlsplit

import file_properties
from native_media import VideoTimeSpan, duration_ticks


DEFAULT_EXPIRATION = 24 * 60 * 60
NOTIFICATION_LEVELS = (*file_properties.NOTIFICATION_LEVELS, "Critical")
LINK_FIELDS = ("url", "actionurl", "actionlabel", "secondaryactionurl", "secondaryactionlabel")
_cache = {}
_cache_lock = threading.Lock()
_next_cleanup = 0.0


def cache_key(key):
    if not isinstance(key, str) or len(key) > 4096:
        raise ValueError("Expected a cache key")
    return key


def cache_get(key):
    key = cache_key(key)
    with _cache_lock:
        entry = _cache.get(key)
        if entry and entry[1] > time.monotonic():
            return entry[0]
        _cache.pop(key, None)
    return None


def cache_store(key, value, duration):
    global _next_cleanup
    key = cache_key(key)
    if value is not None and not isinstance(value, str):
        raise ValueError("Expected a JSON string")
    if duration is not None and (not isinstance(duration, str) or len(duration) > 32):
        raise ValueError("Expected a TimeSpan expiration")
    seconds = DEFAULT_EXPIRATION if duration is None else duration_ticks(duration) / 10_000_000
    with _cache_lock:
        now = time.monotonic()
        if now >= _next_cleanup:
            for stale in [name for name, (_, expires) in _cache.items() if expires <= now]:
                _cache.pop(stale)
            _next_cleanup = now + 60
        _cache[key] = value, now + seconds
    return True


def script_cache(message):
    if not isinstance(message, dict):
        raise ValueError("Invalid script cache request")
    action, key = message.get("operation"), message.get("key")
    if action == "get":
        return cache_get(key)
    if action != "set":
        raise ValueError("Unknown script cache operation")
    minutes, value = message.get("minutes"), message.get("value")
    if minutes is not None and (type(minutes) is not int or not -(2**31) <= minutes < 2**31):
        raise ValueError("Expected signed 32-bit cache minutes")
    if isinstance(value, str) and value.strip():
        cache_store(key, value, VideoTimeSpan(minutes * 60) if minutes and minutes > 0 else None)
    return None


def notification_text(value, maximum):
    if value is not None and (not isinstance(value, str) or len(value) > maximum):
        raise ValueError("Invalid notification field")
    return value


def insert_notification(con, severity, title, message, fields=None):
    if type(severity) is not int or not 0 <= severity < len(NOTIFICATION_LEVELS):
        raise ValueError("Invalid notification severity")
    title = notification_text(title, 500)
    message = notification_text(message, 8192)
    if not title or not title.strip():
        raise ValueError("A notification title is required")
    fields = fields or {}
    actions = {key: notification_text(fields.get(key), 4096 if key.endswith("url") else 200) for key in LINK_FIELDS}
    for key, value in actions.items():
        if value and key.endswith("url"):
            url = urlsplit(value)
            if (url.scheme not in ("", "http", "https") or url.username is not None
                    or url.scheme and not url.hostname
                    or not url.scheme and (url.netloc or not value.startswith("/"))
                    or any(ord(char) < 32 or char == "\\" for char in value)):
                raise ValueError("Expected an HTTP or local notification link")
    stamp = fields.get("createdat")
    date = datetime.fromisoformat(stamp) if stamp else datetime.now(timezone.utc)
    date = (date if date.tzinfo else date.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
    con.execute("INSERT INTO notifications(title,message,severity,created,actions) VALUES(?,?,?,?,?)",
                (title, message, NOTIFICATION_LEVELS[severity], date.strftime("%Y-%m-%d %H:%M:%S"),
                 json.dumps({key: value for key, value in actions.items() if value})))


def record_script_notification(db, payload):
    with closing(db()) as con, con:
        insert_script_notification(con, payload)


def insert_script_notification(con, payload):
    if not isinstance(payload, dict):
        raise ValueError("Invalid notification")
    severity = payload.get("severity")
    if type(severity) is not int or not 0 <= severity < len(file_properties.NOTIFICATION_LEVELS):
        raise ValueError("Invalid notification severity")
    insert_notification(con, severity, payload.get("title"), payload.get("message"))
