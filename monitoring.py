"""Tell other programs how the server is doing: a page for Prometheus, and MQTT for Home Assistant."""
from contextlib import closing
from hashlib import sha256
import hmac
import json
import logging
import secrets
import sqlite3
import threading
import time

import audit_log
import credential_store
import dashboard
import maintenance
import mqtt_client
import processing_guards
import queue_controls
from worker_api import STATUS

TABLE = "monitoring_settings"
STORAGE_SCHEMAS = ((TABLE, f"CREATE TABLE {TABLE}(name TEXT PRIMARY KEY, document TEXT NOT NULL)"),)
PATH = "/metrics"
CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
FRESH_SECONDS = 5
SEND_SECONDS = 15
SEND_ANYWAY = 300
RETRY_SECONDS = 30
STATUSES = {"waiting": 0, "running": 2, "finished": 1, "failed": 4, "on_hold": -3, "out_of_schedule": -1, "disabled": -2}

changed = threading.Event()
_state = {}
_figures = {}
_reading = threading.Lock()
log = logging.getLogger(__name__)


def setup(con):
    for _, schema in STORAGE_SCHEMAS:
        con.execute(schema.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))


# The numbers

def figures(con, data):
    now = time.time()
    view = dashboard.snapshot(con, data, now, files=True, libraries=False, reports=True, agents=True, server=True)
    counts = view["counts"]
    files = {name: counts.get(code, 0) for name, code in STATUSES.items()}
    files["failed"] = max(0, files["failed"] - view["cancelled"])  # The Queue page counts these together.
    libraries = []
    for name, path in con.execute("SELECT name,path FROM libraries ORDER BY id").fetchall():
        try:
            libraries.append((name, processing_guards.free_space(path)))
        except OSError:
            continue  # A disk that is away has no free space to report.
    guards = view["safeguards"]
    return dict(files=files, saved=view["saved"]["before"] - view["saved"]["after"], processed=view["saved"]["before"],
                workers=[(worker["name"], STATUS.get(worker["status"], "offline")) for worker in view["agents"]],
                paused=is_paused(con, now), free=libraries, approvals=guards["waiting"], damaged=guards["damaged"],
                problems=len(view["backups"]) + len(view["storage"]) + len(view["feeds"]) + len(view["torrents"]))


def is_paused(con, now=None):
    paused, until = con.execute("SELECT paused,paused_until FROM settings WHERE id=1").fetchone()
    return bool(paused) or (until or 0) > (time.time() if now is None else now)


def recent_figures(con, data):
    """Several readers in a row get the same numbers."""
    with _reading:
        if time.monotonic() - _figures.get("at", -FRESH_SECONDS) >= FRESH_SECONDS or _figures["data"] != data:
            _figures.update(value=figures(con, data), at=time.monotonic(), data=data)
        return _figures["value"]


def exposition(numbers):
    lines = []

    def metric(name, kind, about, *values):
        lines.extend((f"# HELP noctiflux_{name} {about}", f"# TYPE noctiflux_{name} {kind}"))
        for labels, value in values:
            shown = ",".join('{}="{}"'.format(key, text.replace("\\", r"\\").replace('"', r'\"').replace("\n", r"\n"))
                             for key, text in labels.items())
            lines.append(f"noctiflux_{name}{'{' + shown + '}' if shown else ''} {value}")

    # Libraries and workers can share a name, and a series may be listed only once.
    free, states = {}, {}
    for name, value in numbers["free"]:
        free[name] = min(value, free.get(name, value))
    for name, state in numbers["workers"]:
        states[name] = max(int(state in ("idle", "working")), states.get(name, 0))
    metric("info", "gauge", "Version of the server.", ({"version": maintenance.VERSION}, 1))
    metric("files", "gauge", "Files by state.", *(({"state": state}, count) for state, count in numbers["files"].items()))
    metric("paused", "gauge", "1 while processing is paused.", ({}, int(numbers["paused"])))
    metric("saved_bytes", "gauge", "Space saved by processing. Negative when files grew.", ({}, numbers["saved"]))
    metric("processed_bytes", "gauge", "Size of the originals that were processed.", ({}, numbers["processed"]))
    metric("library_free_bytes", "gauge", "Free space on the disk of a library.", *(({"library": name}, value) for name, value in free.items()))
    metric("worker_up", "gauge", "1 while a worker is available.", *(({"worker": name}, value) for name, value in states.items()))
    metric("approvals_waiting", "gauge", "Results that wait for approval.", ({}, numbers["approvals"]))
    metric("damaged_files", "gauge", "Files that the health check could not read.", ({}, numbers["damaged"]))
    metric("problems", "gauge", "Backups, storage, feeds and torrents that need attention.", ({}, numbers["problems"]))
    return "\n".join(lines) + "\n"


def digest(token):
    return sha256(token.encode()).hexdigest()


def serve(handler, con, data):
    """Answer /metrics for a reader that knows the token."""
    known = (credential_store.load(con, TABLE, "prometheus") or {}).get("digest")
    if not known:
        return handler.send_error(404)
    kind, _, token = (handler.headers.get("Authorization") or "").partition(" ")
    if kind.lower() != "bearer" or not hmac.compare_digest(digest(token.strip()), known):
        return handler.reply(b"A valid token is needed\n", "text/plain", code=401, headers={"WWW-Authenticate": "Bearer"})
    return handler.reply(exposition(recent_figures(con, data)).encode(), CONTENT_TYPE, headers={"Cache-Control": "no-store"})


# MQTT

def discovery(config):
    """Describe the server as one device, so that Home Assistant adds it without further setup."""
    base = config["base"]
    parts = {
        "waiting": dict(name="Waiting files", icon="mdi:tray-full", state_class="measurement"),
        "running": dict(name="Running jobs", icon="mdi:cog-play", state_class="measurement"),
        "finished": dict(name="Finished files", icon="mdi:check-all", state_class="measurement"),
        "failed": dict(name="Failed files", icon="mdi:alert-circle-outline", state_class="measurement"),
        "saved": dict(name="Space saved", device_class="data_size", unit_of_measurement="B", suggested_unit_of_measurement="GB",
                      state_class="measurement"),
        "free": dict(name="Lowest free space", device_class="data_size", unit_of_measurement="B",
                     suggested_unit_of_measurement="GB", state_class="measurement"),
        "approvals": dict(name="Waiting for approval", icon="mdi:account-check-outline", state_class="measurement"),
        "damaged": dict(name="Damaged files", icon="mdi:file-alert-outline", state_class="measurement"),
        "workers": dict(name="Available workers", icon="mdi:server", state_class="measurement"),
    }
    components = {key: {"platform": "sensor", "value_template": "{{ value_json." + key + " }}", **values}
                  for key, values in parts.items()}
    components["problem"] = {"platform": "binary_sensor", "name": "Needs attention", "device_class": "problem",
                             "value_template": "{{ value_json.problem }}"}
    # The one that is not in use is named without details, which removes it from an earlier setup.
    components["processing"] = {"platform": "switch", "name": "Processing", "icon": "mdi:play-pause", "command_topic": base + "/processing/set",
                                "value_template": "{{ value_json.processing }}"} if config["control"] else {"platform": "switch"}
    components["active"] = {"platform": "binary_sensor"} if config["control"] else {
        "platform": "binary_sensor", "name": "Processing", "device_class": "running", "value_template": "{{ value_json.processing }}"}
    for key, values in components.items():
        if len(values) > 1:
            values["unique_id"] = f"{config['device']}_{key}"
    return {"device": {"identifiers": [config["device"]], "name": config["name"], "manufacturer": "Noctiflux",
                       "sw_version": maintenance.VERSION},
            "origin": {"name": "Noctiflux", "sw_version": maintenance.VERSION}, "components": components,
            "state_topic": base + "/state", "availability_topic": base + "/status"}


def report(numbers):
    files = numbers["files"]
    return {**{key: files[key] for key in ("waiting", "running", "finished", "failed")}, "saved": numbers["saved"],
            "free": min((value for _, value in numbers["free"]), default=None), "approvals": numbers["approvals"],
            "damaged": numbers["damaged"], "workers": sum(state in ("idle", "working") for _, state in numbers["workers"]),
            "problem": "ON" if numbers["problems"] else "OFF", "processing": "OFF" if numbers["paused"] else "ON"}


def connect(config, will=True):
    return mqtt_client.Client(config["host"], config["port"], config["device"], user=config.get("user", ""),
                              password=config.get("password", ""), tls=config["tls"],
                              will=(config["base"] + "/status", "offline") if will else None)


def topic(config):
    return f"{config['prefix']}/device/{config['device']}/config"


def command(database, message, wake):
    """Pause or resume, as asked by the switch in Home Assistant."""
    if message not in ("ON", "OFF"):
        return
    with closing(database()) as con, con:
        queue_controls.set_paused(con, message == "OFF")
        audit_log.observed(con, "System", "processing-pause", "Updated", "Processing paused", "Home Assistant", "system")
    _figures.clear()
    wake()


def session(database, data, config, wake, stop):
    """Stay connected until ``stop`` is set or the connection breaks."""
    base = config["base"]
    with connect(config) as client:
        client.subscribe(config["prefix"] + "/status", *([base + "/processing/set"] if config["control"] else []))

        def introduce():
            client.publish(topic(config), json.dumps(discovery(config)), retain=True)
            client.publish(base + "/status", "online", retain=True)

        introduce()
        _state.update(connected=time.time(), problem=None)
        sent, at = None, 0
        while not stop.is_set():
            with closing(database()) as con:
                current = json.dumps(report(recent_figures(con, data)))
            if current != sent or time.monotonic() - at > SEND_ANYWAY:
                client.publish(base + "/state", current, retain=True)
                sent, at = current, time.monotonic()
            until = time.monotonic() + SEND_SECONDS
            while not stop.is_set() and time.monotonic() < until:
                if (received := client.wait(1)) is None:
                    continue
                where, message = received
                if config["control"] and where == base + "/processing/set":
                    command(database, message, wake)
                    break
                if where == config["prefix"] + "/status" and message == "online":
                    introduce()  # Home Assistant has started again.
                    sent = None
                    break
        client.publish(base + "/status", "offline", retain=True)
        client.leave()


def start(database, data, wake):
    def work():
        while True:
            changed.clear()
            try:
                with closing(database()) as con:
                    config = credential_store.load(con, TABLE, "mqtt")
                if not config or not config["enabled"]:
                    _state.clear()
                    changed.wait()
                    continue
                session(database, data, config, wake, changed)
            except (OSError, ValueError, sqlite3.Error) as error:
                if _state.get("problem") != str(error):
                    log.warning("MQTT: %s", error)
                _state.clear()
                _state["problem"] = str(error)
                changed.wait(RETRY_SECONDS)

    threading.Thread(target=work, name="monitoring", daemon=True).start()


# Settings

def details(con):
    config = credential_store.load(con, TABLE, "mqtt") or {}
    return dict(prometheus=bool(credential_store.load(con, TABLE, "prometheus")),
                mqtt={**{key: config.get(key, default) for key, default in dict(
                    enabled=False, host="", port=1883, tls=False, user="", prefix="homeassistant", name="Noctiflux", control=False).items()},
                    "has_password": bool(config.get("password"))},
                connected=_state.get("connected"), problem=_state.get("problem"))


def read_mqtt(con, obj):
    previous = credential_store.load(con, TABLE, "mqtt") or {}
    config = {}
    for key, called, required in (("host", "the address of the broker", True), ("user", "a user name", False),
                                  ("password", "a password", False), ("prefix", "the discovery prefix", True), ("name", "a name", True)):
        value = obj.get(key) or ""
        if not isinstance(value, str) or len(value) > 500 or any(ord(letter) < 32 for letter in value) or required and not value.strip():
            raise ValueError(f"Enter {called}")
        config[key] = value if key == "password" else value.strip()
    if any(letter in config["prefix"] for letter in "+# ") or config["prefix"].strip("/") != config["prefix"]:
        raise ValueError("Enter the discovery prefix, such as homeassistant")
    if any(letter in config["host"] for letter in "/@ "):
        raise ValueError("Enter only the name or the IP address of the broker")
    if type(obj.get("port")) is not int or not 0 < obj["port"] < 65536:
        raise ValueError("Enter a port from 1 to 65535")
    if any(type(obj.get(key)) is not bool for key in ("enabled", "tls", "control")):
        raise ValueError("Invalid settings for MQTT")
    config.update({key: obj[key] for key in ("port", "enabled", "tls", "control")})
    if not config["password"] and all(previous.get(key) == config[key] for key in ("host", "port", "user")):
        config["password"] = previous.get("password", "")
    device = previous.get("device") or "noctiflux_" + secrets.token_hex(5)
    return previous, {**config, "device": device, "base": device.replace("_", "/")}


def save_mqtt(con, obj):
    previous, config = read_mqtt(con, obj)
    con.commit()  # Hold nothing while the broker answers.
    if config["enabled"]:
        try:
            # A name of its own: a broker drops the older of two clients with the same one.
            connect({**config, "device": config["device"] + "_test"}, will=False).__exit__()
        except OSError as error:
            raise ValueError(f"Could not connect: {error.strerror or error}") from None
    with con:
        credential_store.save(con, TABLE, "mqtt", config)
    if previous.get("enabled") and (not config["enabled"] or any(previous[key] != config[key] for key in ("host", "port", "prefix"))):
        forget(previous)


def forget(config):
    """Take the device out of Home Assistant."""
    try:
        with connect({**config, "device": config["device"] + "_test"}, will=False) as client:
            client.publish(topic(config), "", retain=True)
            client.publish(config["base"] + "/state", "", retain=True)
            client.leave()
    except (OSError, ValueError) as error:
        log.warning("MQTT: the device could not be removed: %s", error)


def act(con, obj, actor, ip):
    action, answer = obj.get("action"), {}
    if action == "mqtt":
        save_mqtt(con, obj)
        changed.set()
    elif action == "token":
        answer["token"] = token = secrets.token_urlsafe(32)
        with con:
            credential_store.save(con, TABLE, "prometheus", {"digest": digest(token)})
    elif action == "no-token":
        with con:
            con.execute(f"DELETE FROM {TABLE} WHERE name='prometheus'")
    else:
        raise ValueError("Unknown action")
    with con:
        audit_log.observed(con, "System", "monitoring", "Saved", "Home Assistant" if action == "mqtt" else "Prometheus", *actor, ip)
    return answer
