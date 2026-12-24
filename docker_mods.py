"""Docker Mod documents and reconciliation on containerized processing hosts."""
import json
import logging
import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4

from audit_log import observed
from native_media import in_docker

FIELDS = ("name", "description", "author", "help", "icon", "code")
HEADER_FIELDS = ("name", "description", "author", "icon")
DIVIDER = "# " + "-" * 100
HEADER = re.compile(r"(?ms)^# -{60,}\s*?\n(.*?)^# -{60,}[^\S\n]*\n")


def setup(con):
    con.execute("""CREATE TABLE IF NOT EXISTS docker_mods(
        uid TEXT PRIMARY KEY, position INTEGER NOT NULL, document TEXT NOT NULL)""")
    con.execute("""CREATE TABLE IF NOT EXISTS docker_mod_settings(
        id INTEGER PRIMARY KEY CHECK(id=1), on_server INTEGER NOT NULL)""")
    con.execute("INSERT OR IGNORE INTO docker_mod_settings VALUES(1,0)")


def on_server(con):
    return bool(con.execute("SELECT on_server FROM docker_mod_settings WHERE id=1").fetchone()[0])


def configure(con, enabled, actor, ip):
    if type(enabled) is not bool:
        raise ValueError("Choose whether to apply mods on server startup")
    with con:
        con.execute("BEGIN IMMEDIATE")
        if on_server(con) != enabled:
            con.execute("UPDATE docker_mod_settings SET on_server=? WHERE id=1", (enabled,))
            observed(con, "Docker Mods", "startup", "Updated", "Run on server startup", *actor, ip)


def get(con, uid):
    row = con.execute("SELECT position,document FROM docker_mods WHERE uid=?", (uid,)).fetchone()
    return dict(json.loads(row[1]), order=row[0]) if row else None


def list_mods(con):
    rows = con.execute("SELECT position,document FROM docker_mods ORDER BY position,uid")
    return [dict(json.loads(document), order=position) for position, document in rows]


def record(con, doc, position):
    con.execute("""INSERT INTO docker_mods VALUES(?,?,?)
        ON CONFLICT(uid) DO UPDATE SET position=excluded.position,document=excluded.document""",
        (doc["uid"], position, json.dumps({k: v for k, v in doc.items() if k != "order"}, ensure_ascii=False)))


def stamp():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def save(con, model, actor, ip):
    with con:
        con.execute("BEGIN IMMEDIATE")
        uid = UUID(model.get("uid", str(UUID(int=0))))
        existing = get(con, str(uid)) if uid.int else None
        doc = {key: model.get(key, (existing or {}).get(key)) for key in FIELDS}
        if any(value is not None and (not isinstance(value, str) or "\0" in value) for value in doc.values()):
            raise ValueError("Docker Mod text fields must be strings")
        doc["name"] = (doc["name"] or "").strip()
        if not doc["name"] or len(doc["name"]) > 200 or any(ord(c) < 32 for c in doc["name"]):
            raise ValueError("Enter a Docker Mod name of up to 200 characters")
        if not doc["code"] or not doc["code"].strip():
            raise ValueError("Docker Mod code is required")
        doc["code"] = doc["code"].replace("\r\n", "\n")
        for key in ("enabled", "repository"):
            doc[key] = model.get(key, (existing or {}).get(key, False))
            if type(doc[key]) is not bool:
                raise ValueError(f"{key.capitalize()} must be a boolean")
        order = model.get("order", 0)
        if type(order) is not int or not -(1 << 31) <= order < 1 << 31:
            raise ValueError("Order must be a signed 32-bit integer")
        mods = sorted(list_mods(con), key=lambda item: (item["order"], item["name"].lower()))
        for position, mod in enumerate(mods, 1):
            if mod["order"] != position:
                con.execute("UPDATE docker_mods SET position=? WHERE uid=?", (position, mod["uid"]))
            if existing and mod["uid"] == existing["uid"]:
                order = position
        if order < 1:
            order = len(mods) + 1
        now = stamp()
        doc.update(uid=str(uid if uid.int else uuid4()), order=order,
                   dateCreated=existing["dateCreated"] if existing else now, dateModified=now)
        record(con, doc, order)
        observed(con, "Docker Mod", doc["uid"], "Updated" if existing else "Created",
                 "Definition", *actor, ip)
    return doc


def set_state(con, uid, enabled, actor, ip):
    with con:
        con.execute("BEGIN IMMEDIATE")
        doc = get(con, uid)
        if doc is not None and enabled is not None and doc["enabled"] != enabled:
            doc.update(enabled=enabled, dateModified=stamp())
            record(con, doc, doc["order"])
            observed(con, "Docker Mod", uid, "Updated", "Enabled", *actor, ip)
        return doc


def delete(con, uids, actor, ip):
    with con:
        con.execute("BEGIN IMMEDIATE")
        for uid in uids:
            if con.execute("DELETE FROM docker_mods WHERE uid=?", (uid,)).rowcount:
                observed(con, "Docker Mod", uid, "Removed", "Definition", *actor, ip)


def move(con, uids, up, actor, ip):
    if not uids:
        return
    with con:
        con.execute("BEGIN IMMEDIATE")
        mods = sorted(list_mods(con), key=lambda item: (item["order"], item["name"].lower()))
        direction = -1 if up else 1
        selected = set(uids)
        positions = {mod["uid"]: index for index, mod in enumerate(mods)}
        for uid in (uids if up else reversed(uids)):
            index = positions.get(uid)
            if index is None:
                continue
            other = index + direction
            if 0 <= other < len(mods) and mods[other]["uid"] not in selected:
                positions[mods[other]["uid"]] = index
                positions[uid] = other
                mods[index], mods[other] = mods[other], mods[index]
        for position, mod in enumerate(mods, 1):
            if mod["order"] != position:
                con.execute("UPDATE docker_mods SET position=? WHERE uid=?", (position, mod["uid"]))
                observed(con, "Docker Mod", mod["uid"], "Updated", "Order", *actor, ip)


def export(doc):
    lines = [DIVIDER]
    for key in HEADER_FIELDS:
        value = doc[key]
        if value is None or (key in ("author", "icon") and not value):
            continue
        scalar = value if re.fullmatch(r"[\w][\w .-]*", value) else json.dumps(value, ensure_ascii=False)
        lines.append(f"# {key.capitalize()}: {scalar}")
    lines.append(DIVIDER)
    return "\n".join(lines) + "\n\n" + doc["code"]


def import_script(filename, code):
    if not isinstance(filename, str) or not filename.lower().endswith(".sh") or not isinstance(code, str):
        raise ValueError("Select a .sh Docker Mod script")
    code = code.replace("\r\n", "\n")
    model = {"name": Path(filename).stem, "code": code, "enabled": False}
    header = HEADER.search(code)
    if header:
        import yaml

        text = "\n".join(line.removeprefix("#").removeprefix(" ") for line in header[1].splitlines())
        try:
            metadata = yaml.safe_load(text)
        except yaml.YAMLError:
            raise ValueError("Invalid Docker Mod metadata") from None
        if isinstance(metadata, dict):
            for key in HEADER_FIELDS:
                value = metadata.get(key.capitalize())
                if isinstance(value, (str, int, float, bool)):
                    model[key] = str(value)
        model["code"] = (code[:header.start()] + code[header.end():]).strip("\n")
    return model


def available():
    return in_docker() and bool(os.environ.get("NOCTIFLUX_MOD_STATE"))


def manifest(con):
    keys = ("uid", "code", "name", "dateModified")
    return [{key: mod[key] for key in keys} for mod in list_mods(con) if mod["enabled"]]


def read_installed(path, log):
    """Return the mods this container has applied. Without a usable record, every enabled mod is applied again."""
    try:
        installed = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(installed, dict) and all(isinstance(mod, dict) and isinstance(mod.get("code"), str)
                                               and "name" in mod for mod in installed.values()):
            return installed
    except FileNotFoundError:
        return {}
    except ValueError:
        pass
    log("The record of applied Docker Mods is damaged. Applying the enabled mods again.")
    return {}


def reconcile(load_manifest, log=None):
    if not available():
        return
    import fcntl

    log = log or logging.getLogger(__name__).info
    root = Path(os.environ["NOCTIFLUX_MOD_STATE"])
    if not os.path.exists(root / "installed.json") and not load_manifest():
        # Nothing to do, so a state folder this account cannot write to does not matter.
        return
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    state_path = root / "installed.json"
    with (root / "lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        installed = read_installed(state_path, log)
        desired = {str(UUID(mod["uid"])): mod for mod in load_manifest()}

        def persist():
            pending = state_path.with_suffix(".pending")
            pending.write_text(json.dumps(installed), encoding="utf-8")
            pending.replace(state_path)

        with TemporaryDirectory(dir=root) as folder:
            script = Path(folder) / "mod.sh"

            def run(mod, *args):
                action = "Uninstalling" if args else "Applying"
                log(f"{action} Docker Mod {mod['name']}")
                script.write_text(mod["code"], encoding="utf-8")
                result = subprocess.run(["/bin/bash", str(script), *args], stdin=subprocess.DEVNULL, check=False)
                if result.returncode:
                    raise RuntimeError(f"Docker Mod {mod['name']} exited with status {result.returncode}")

            for uid, mod in reversed(list(installed.items())):
                if uid not in desired:
                    try:
                        run(mod, "--uninstall")
                    except (OSError, RuntimeError) as error:
                        # The mod is already gone from the catalog, so its script can no longer be corrected.
                        # Report the failure once and forget the mod instead of blocking every later job.
                        log(f"{error} while uninstalling. Its changes may still be in this container.")
                    del installed[uid]
                    persist()
            for uid, mod in desired.items():
                if installed.get(uid) != mod:
                    run(mod)
                    installed[uid] = mod
                    persist()
            ordered = {uid: installed[uid] for uid in desired}
            if list(ordered) != list(installed):
                installed = ordered
                persist()
