"""Collections: blueprints and resources that people share as one file on any web server.

A collection is a JSON file. Anybody can save one from the Repository tab and put it on a website or into a public
code repository. Who adds its address sees what is in it and picks what to take.
"""
import base64
import hashlib
import json
import re
from urllib.parse import urlsplit

import audit_log
import outbound_guard
import repository

STORAGE_SCHEMAS = (("shared_collections", "CREATE TABLE IF NOT EXISTS shared_collections(address TEXT PRIMARY KEY, name TEXT NOT NULL)"),)
FORMAT = "noctiflux.collection/1"
LARGEST = 32 * 1024 * 1024
MOST = 500


def setup(con):
    for _, schema in STORAGE_SCHEMAS:
        con.execute(schema)


def details(con):
    return {"collections": [{"address": address, "name": name} for address, name in
                            con.execute("SELECT address,name FROM shared_collections ORDER BY lower(name),address").fetchall()]}


def text(value, limit=2000):
    return value.strip() if isinstance(value, str) and len(value) <= limit and "\0" not in value else ""


def raw_address(address):
    """The page of a file on GitHub or GitLab leads to the file itself."""
    if found := re.fullmatch(r"https://github\.com/([^/]+/[^/]+)/blob/(.+)", address):
        return "https://raw.githubusercontent.com/" + "/".join(found.groups())
    return re.sub(r"^(https://gitlab\.com/.+?/-)/blob/", r"\1/raw/", address)


def fetch(address):
    if not isinstance(address, str) or len(address) > 2000 or urlsplit(address).scheme not in ("http", "https") or not urlsplit(address).hostname:
        raise ValueError("Enter the address of a collection, starting with https://")
    try:
        with outbound_guard.urlopen(raw_address(address), timeout=30) as response:
            body = response.read(LARGEST + 1)
    except (OSError, outbound_guard.http.client.HTTPException) as error:
        raise ValueError(f"The collection could not be read: {outbound_guard.reason(error)}") from None
    if len(body) > LARGEST:
        raise ValueError("This collection is larger than 32 MB")
    return read(body)


def read(body):
    try:
        document = json.loads(body)
        if document["format"] != FORMAT:
            raise ValueError
        entries = [entry(item) for item in document["items"][:MOST]]
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        raise ValueError("This address does not lead to a Noctiflux collection") from None
    return {"name": text(document.get("name"), 200) or "Collection", "description": text(document.get("description")), "items": entries}


def entry(item):
    """One checked entry. What does not fit makes the whole collection invalid."""
    kind, name, body = item["kind"], repository.text_name(item["name"]), base64.b64decode(item["contents"], validate=True)
    if kind not in ("template", "resource") or len(body) > repository.LIMIT or hashlib.sha256(body).hexdigest() != item["digest"]:
        raise ValueError
    scripts = 0
    if kind == "template":
        bundle = json.loads(body)
        if bundle["format"] != 1 or bundle["root"] not in bundle["flows"]:
            raise ValueError
        scripts = len(bundle.get("scripts") or ())
    return {"kind": kind, "name": name, "description": text(item.get("description")), "filename": "template.json" if kind == "template" else
            repository.text_name(item["filename"]), "digest": item["digest"], "body": body, "scripts": scripts}


def shown(con, address, collection):
    """The collection without its contents, and what of it is already here."""
    here = {(kind, name.lower()): (version, digest) for kind, name, version, digest in con.execute("""
        SELECT i.kind,i.name,v.version,v.digest FROM repository_items i JOIN repository_versions v ON v.item=i.id
        WHERE i.kind IN ('template','resource') AND v.version=(SELECT MAX(version) FROM repository_versions WHERE item=i.id)""").fetchall()}
    return {"address": address, "name": collection["name"], "description": collection["description"], "items": [
        {**{key: item[key] for key in ("kind", "name", "description", "digest", "scripts")}, "bytes": len(item["body"]),
         "state": "new" if (known := here.get((item["kind"], item["name"].lower()))) is None else "here" if known[1] == item["digest"] else "other"}
        for item in collection["items"]]}


def save_file(con, obj):
    chosen, name = obj.get("items"), repository.text_name(obj.get("name"))
    if not isinstance(chosen, list) or not 0 < len(chosen) <= MOST:
        raise ValueError("Choose what goes into the collection")
    items = []
    for key in chosen:
        row = con.execute("SELECT MAX(version) FROM repository_versions WHERE item=?", (key,)).fetchone() if type(key) is int else None
        kind, label, filename, digest, body = repository.version_record(con, key, row and row[0])
        items.append({"kind": kind, "name": label, "filename": filename, "digest": digest, "contents": base64.b64encode(body).decode()})
    return {"file": {"format": FORMAT, "name": name, "description": text(obj.get("description")), "items": items}}


def act(con, obj, actor, ip):
    action = obj.get("action")
    if action == "save-file":
        return save_file(con, obj)
    address = text(obj.get("address"))
    if action == "remove":
        with con:
            if con.execute("DELETE FROM shared_collections WHERE address=?", (address,)).rowcount:
                audit_log.observed(con, "System", "shared-collections", "Removed", address, *actor, ip)
        return details(con)
    if action not in ("open", "add", "take"):
        raise ValueError("Unknown action")
    collection = fetch(address)
    if action == "add":
        with con:
            con.execute("INSERT INTO shared_collections VALUES(?,?) ON CONFLICT(address) DO UPDATE SET name=excluded.name", (address, collection["name"]))
            audit_log.observed(con, "System", "shared-collections", "Added", address, *actor, ip)
    if action == "take":
        # The person has seen exactly this content. The file behind the address can have changed since.
        item = next((item for item in collection["items"] if item["digest"] == obj.get("digest") and item["kind"] == obj.get("kind")
                     and item["name"] == obj.get("name")), None)
        if item is None:
            raise ValueError("The collection has changed. Open it again.")
        with con:
            repository.store(con, item["kind"], item["name"], item["filename"], item["body"])
            audit_log.observed(con, "System", "shared-collections", "Took over", f"{item['name']} from {address}", *actor, ip)
    return {**details(con), "opened": shown(con, address, collection)}
