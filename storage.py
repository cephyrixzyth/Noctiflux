"""Storage connections, and the folders on them that are fetched for processing."""
from contextlib import closing, suppress
import json
import logging
import os
from pathlib import Path
import shutil
import sqlite3
import threading
import time
from uuid import uuid4

import audit_log
import credential_store
import file_server_settings
import maintenance
import path_filters
import storage_clients

TABLE = "storage_connections"
SECRETS = credential_store.SEALED[TABLE]
FIELDS = {"s3": ("address", "bucket", "region", "folder", "user", "secret"),
          "webdav": ("address", "folder", "user", "secret"),
          "sftp": ("address", "folder", "user", "secret", "private_key", "passphrase")}
REQUIRED = {"s3": {"address": "the address", "bucket": "the bucket", "user": "the access key", "secret": "the secret key"},
            "webdav": {"address": "the address"},
            "sftp": {"address": "the server", "user": "the user name"}}
STORAGE_SCHEMAS = (
    (TABLE, f"CREATE TABLE {TABLE}(name TEXT PRIMARY KEY, document TEXT NOT NULL)"),
    ("storage_pulls", """CREATE TABLE storage_pulls(
        id INTEGER PRIMARY KEY, settings TEXT NOT NULL, state TEXT NOT NULL)"""),
    ("storage_pulled", """CREATE TABLE storage_pulled(
        pull INTEGER NOT NULL, path TEXT NOT NULL, stamp TEXT NOT NULL, fetched INTEGER NOT NULL,
        PRIMARY KEY(pull,path))"""),
)
# Names that other programs give to files they have not finished.
UNFINISHED = (".part", ".partial", ".crdownload", ".tmp", ".!qb")
SETTLE_SECONDS = 60
RETRY_SECONDS = 600
SPARE_BYTES = 2**30
changed = threading.Event()
log = logging.getLogger(__name__)
_running = {}  # What each fetch is doing now, by its id.
_running_lock = threading.Lock()


def setup(con):
    for _, schema in STORAGE_SCHEMAS:
        con.execute(schema.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))


# ----- connections

def connection(con, name):
    config = credential_store.load(con, TABLE, name)
    if config is None:
        raise ValueError(f"There is no storage connection called '{name}'")
    return config


def connections(con):
    result = []
    for name, in con.execute(f"SELECT name FROM {TABLE} ORDER BY lower(name)").fetchall():
        config = connection(con, name)
        result.append({"name": name, "stored": [field for field in SECRETS if config.get(field)],
                       **{field: value for field, value in config.items() if field not in (*SECRETS, "host_key")}})
    return result


def text(obj, field, limit=1024, lines=False):
    value = obj.get(field) or ""
    if not isinstance(value, str) or len(value) > limit or any(ord(letter) < 32 and not (lines and letter in "\r\n\t")
                                                               for letter in value):
        raise ValueError(f"Enter a valid text for {field.replace('_', ' ')}")
    return value if field in SECRETS else value.strip()


def read_connection(con, obj):
    """Check the form. What is stored is only kept for the same server and account."""
    name, kind = text(obj, "name", 80), obj.get("kind")
    if not name or "{" in name:
        raise ValueError("Enter a name for the connection")
    if kind not in FIELDS:
        raise ValueError("Choose S3, SFTP or WebDAV")
    config = {"kind": kind, **{field: text(obj, field, 20_000 if field == "private_key" else 1024, field == "private_key")
                               for field in FIELDS[kind]}}
    if obj.get("existing"):
        previous = connection(con, name)
        if all(previous.get(field) == config[field] for field in ("kind", "address", "user")):
            for field in SECRETS:
                if field in config and not config[field]:
                    config[field] = previous.get(field, "")
            if config.get("private_key") and text(obj, "secret"):
                config["private_key"] = config["passphrase"] = ""  # A new password replaces the key.
    elif con.execute(f"SELECT 1 FROM {TABLE} WHERE lower(name)=lower(?)", (name,)).fetchone():
        raise ValueError("Another connection already has this name")
    for field, called in REQUIRED[kind].items():
        if not config[field]:
            raise ValueError(f"Enter {called}")
    if kind == "sftp" and not config["secret"] and not config["private_key"]:
        raise ValueError("Enter the password or a private key")
    rooted = kind == "sftp" and config["folder"].startswith("/")
    config["folder"] = ("/" if rooted else "") + storage_clients.join(config["folder"])
    return name, {field: value for field, value in config.items() if value}


def save_connection(con, obj):
    name, config = read_connection(con, obj)
    con.commit()  # Hold nothing while the server answers.
    try:
        with storage_clients.connect(config) as client:
            client.check()
            if config["kind"] == "sftp":
                config["host_key"] = client.host_key
    except FileNotFoundError:
        raise ValueError("The folder was not found on the storage") from None
    except OSError as error:
        raise ValueError(f"Could not connect: {error.strerror or error}") from None
    with con:
        credential_store.save(con, TABLE, name, config)
    return name


def remove_connection(con, name):
    connection(con, name)
    if any(pull["connection"] == name for pull in pulls(con)):
        raise ValueError("Remove the folders that are fetched from this connection first")
    con.execute(f"DELETE FROM {TABLE} WHERE name=?", (name,))


# ----- folders to fetch

def pulls(con):
    return [{"id": key, **json.loads(settings), "state": json.loads(state)}
            for key, settings, state in con.execute("SELECT id,settings,state FROM storage_pulls ORDER BY id").fetchall()]


def save_pull(con, data, obj):
    name = text(obj, "connection", 80)
    connection(con, name)
    remote = storage_clients.join(text(obj, "remote"))
    raw = text(obj, "folder", 4096)
    folder = Path(raw)
    if not raw or not folder.is_absolute() or not folder.is_dir():
        raise ValueError("Choose an existing folder on the server for the files")
    folder = folder.resolve()
    if not file_server_settings.permitted_root(folder, data.resolve()):
        raise ValueError("Choose a folder outside Noctiflux's own folders")
    minutes, remove, enabled = obj.get("minutes"), obj.get("remove"), obj.get("enabled")
    if type(minutes) is not int or not 1 <= minutes <= 10080:
        raise ValueError("Enter between 1 and 10080 minutes")
    if type(remove) is not bool or type(enabled) is not bool:
        raise ValueError("Invalid settings for the folder")
    settings = {"connection": name, "remote": remote, "folder": str(folder), "minutes": minutes, "remove": remove, "enabled": enabled}
    key = obj.get("id")
    if key is None:
        return con.execute("INSERT INTO storage_pulls(settings,state) VALUES(?,'{}') RETURNING id", (json.dumps(settings),)).fetchone()[0]
    previous = next((pull for pull in pulls(con) if pull["id"] == key and type(key) is int), None)
    if previous is None:
        raise ValueError("This folder is no longer in the list")
    if (previous["connection"], previous["remote"], previous["folder"]) != (name, remote, str(folder)):
        con.execute("DELETE FROM storage_pulled WHERE pull=?", (key,))
    con.execute("UPDATE storage_pulls SET settings=?,state='{}' WHERE id=?", (json.dumps(settings), key))
    return key


def remove_pull(con, key):
    if type(key) is not int or not con.execute("DELETE FROM storage_pulls WHERE id=?", (key,)).rowcount:
        raise ValueError("This folder is no longer in the list")
    con.execute("DELETE FROM storage_pulled WHERE pull=?", (key,))


def wanted(path):
    """The names in the path of a file worth fetching, or None."""
    try:
        names = storage_clients.parts(path)
    except ValueError:
        return None
    odd = path != "/".join(names) or any(name.startswith(".") or "\\" in name for name in names)
    if odd or path.casefold().endswith(UNFINISHED) or os.name == "nt" and any(
            set(name) & set('<>:"|?*') or name.endswith((" ", ".")) for name in names):
        return None
    return names


def place(partial, target):
    """Give a finished file its name without ever replacing another one."""
    try:
        os.link(partial, target)
    except FileExistsError:
        return False
    except OSError:  # Some shares have no hard links.
        if target.exists():
            return False
        os.rename(partial, target)
    return True


def fetch(client, item, names, folder):
    """Download one file into its place below ``folder``. Answers False when a file is already there."""
    target = folder.joinpath(*names)
    if os.path.lexists(target):
        return False
    if shutil.disk_usage(folder).free < item.size + SPARE_BYTES:
        raise ValueError("Not enough free space in " + str(folder))
    staging = folder / path_filters.FETCH_FOLDER
    staging.mkdir(exist_ok=True)
    partial = staging / uuid4().hex
    try:
        with partial.open("xb") as writer:
            client.fetch(item.path, item.size, writer)
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.parent.resolve().is_relative_to(folder):
            raise ValueError(f"{target.parent} leads out of the folder")
        return place(partial, target)
    finally:
        partial.unlink(missing_ok=True)
        with suppress(OSError):
            staging.rmdir()


def current(con, pull):
    """Whether nobody has changed, paused or removed this fetch in the meantime."""
    row = con.execute("SELECT settings FROM storage_pulls WHERE id=?", (pull["id"],)).fetchone()
    return row and json.loads(row[0]) == {name: pull[name] for name in json.loads(row[0])} and not maintenance.draining.is_set()


def run(con, pull, *, now=None):
    """Fetch what is new in one folder."""
    key, folder = pull["id"], Path(pull["folder"])
    # Counts with whole seconds, so that both databases give back what was stored.
    now = int(time.time() if now is None else now)
    known = {path: (stamp, fetched) for path, stamp, fetched in con.execute(
        "SELECT path,stamp,fetched FROM storage_pulled WHERE pull=?", (key,)).fetchall()}
    con.commit()
    count, waiting, skipped = 0, 0, []
    if not folder.is_dir():
        raise ValueError(f"{folder} is not available. Check that its disk or share is connected.")
    with storage_clients.connect(connection(con, pull["connection"])) as client:
        settled = client.config["kind"] == "s3"  # An object appears there only once it is complete.
        found = {}
        for item in client.files(pull["remote"]):
            inside = item.path.removeprefix(pull["remote"]).lstrip("/")
            if names := wanted(inside):
                found[item.path] = (item, names)
        gone = known.keys() - found.keys()
        with con:
            con.executemany("DELETE FROM storage_pulled WHERE pull=? AND path=?", [(key, path) for path in gone])
        for path, (item, names) in sorted(found.items()):
            if not current(con, pull):
                break
            con.commit()
            mark = f"{item.size}:{item.stamp}"
            stamp, fetched = known.get(path, (None, 0))
            if stamp != mark:
                fetched = 0
            if fetched <= 0:
                if not settled:
                    # Somebody may still be writing it, so it has to look the same a minute later.
                    # Until it is fetched, the negative time says when it was first seen like this.
                    if not fetched:
                        remember(con, key, path, mark, -now)
                    if not fetched or now + fetched < SETTLE_SECONDS:
                        waiting += 1
                        continue
                _running[key] = "/".join(names)
                if not fetch(client, item, names, folder):
                    skipped.append("/".join(names))
                    continue
                count += 1
                remember(con, key, path, mark, now)
            if pull["remove"] and client.size(path) == item.size:  # Otherwise it was replaced meanwhile.
                client.remove(path)
    return count, waiting, skipped


def remember(con, key, path, stamp, fetched):
    with con:
        con.execute("""INSERT INTO storage_pulled(pull,path,stamp,fetched) VALUES(?,?,?,?)
            ON CONFLICT(pull,path) DO UPDATE SET stamp=excluded.stamp,fetched=excluded.fetched""", (key, path, stamp, fetched))


def attempt(con, pull, *, now=None):
    """Run one fetch and store how it went."""
    now, state = time.time() if now is None else now, dict(pull["state"])
    try:
        count, waiting, skipped = run(con, pull, now=now)
        state = {"fetched": state.get("fetched", 0) + count, "waiting": waiting, "skipped": len(skipped), "example": (skipped or [None])[0]}
        state["next"] = now + (min(SETTLE_SECONDS + 1, pull["minutes"] * 60) if waiting else pull["minutes"] * 60)
    except (OSError, ValueError, sqlite3.Error) as error:
        con.rollback()
        log.warning("Could not fetch files from %s: %s", pull["connection"], error)
        reason = str(error) if isinstance(error, ValueError) else getattr(error, "strerror", None) or "the connection failed"
        state.update(error=reason, next=now + min(RETRY_SECONDS, pull["minutes"] * 60))
    state["checked"] = now
    with con:
        con.execute("UPDATE storage_pulls SET state=? WHERE id=? AND settings=?", (json.dumps(state), pull["id"], json.dumps(
            {name: value for name, value in pull.items() if name not in ("id", "state")})))
    return state


def start(database, data):
    def fetch_one(pull):
        try:
            with closing(database()) as con:
                attempt(con, pull)
        except Exception:
            log.exception("Could not fetch files")
        finally:
            with _running_lock:
                _running.pop(pull["id"], None)

    def work():
        while True:
            changed.clear()
            try:
                if not maintenance.draining.is_set():
                    with closing(database()) as con:
                        due = [pull for pull in pulls(con) if pull["enabled"] and pull["state"].get("next", 0) <= time.time()]
                    for pull in due:
                        with _running_lock:
                            if pull["id"] in _running or len(_running) >= 4:
                                continue
                            _running[pull["id"]] = ""
                        # One each, so that a slow server does not hold up the others.
                        threading.Thread(target=fetch_one, args=(pull,), name="storage-fetch", daemon=True).start()
            except Exception:
                log.exception("Could not read the folders to fetch")
            changed.wait(10)

    threading.Thread(target=work, name="storage", daemon=True).start()


# ----- the console page

def details(con):
    return {"connections": connections(con), "pulls": [{**pull, "running": pull["id"] in _running,
            "current": _running.get(pull["id"]) or None} for pull in pulls(con)]}


def problems(con):
    """What the dashboard has to point out."""
    return [{"folder": pull["folder"], "connection": pull["connection"], "reason": pull["state"]["error"]}
            for pull in pulls(con) if pull["enabled"] and pull["state"].get("error")]


def act(con, data, obj, actor, ip):
    action = obj.get("action")

    def note(key, what, name):
        audit_log.observed(con, "System", key, what, name, *actor, ip)

    if action == "save-connection":
        name = save_connection(con, obj)
        with con:
            note("storage-" + name, "Saved", "Storage connection " + name)
            # A corrected password should show at once.
            for pull in pulls(con):
                if pull["connection"] == name:
                    con.execute("UPDATE storage_pulls SET state='{}' WHERE id=?", (pull["id"],))
    elif action == "remove-connection":
        with con:
            name = text(obj, "name", 80)
            remove_connection(con, name)
            note("storage-" + name, "Removed", "Storage connection " + name)
    elif action == "save-pull":
        with con:
            key = save_pull(con, data, obj)
            note(f"storage-fetch-{key}", "Saved", "Fetched folder")
    elif action == "remove-pull":
        with con:
            remove_pull(con, obj.get("id"))
            note(f"storage-fetch-{obj['id']}", "Removed", "Fetched folder")
    elif action == "run-pull":
        with con:
            pull = next((pull for pull in pulls(con) if pull["id"] == obj.get("id")), None)
            if pull is None:
                raise ValueError("This folder is no longer in the list")
            con.execute("UPDATE storage_pulls SET state=? WHERE id=?", (json.dumps({**pull["state"], "next": 0}), pull["id"]))
    else:
        raise ValueError("Unknown action")
    changed.set()
