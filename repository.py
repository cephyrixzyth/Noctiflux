"""Local immutable resources and templates with self-contained flow references."""
import base64
from datetime import datetime, timezone
import hashlib
import flow_lifecycle
import json
import console_permissions
import mimetypes
from pathlib import PurePath
import re
import uuid
from urllib.parse import quote

import graph
import interchange
import native_files
from operations import OPS

LIMIT = 1024 * 1024
WEBHOOK_FORMAT = "noctiflux.webhook/1"
WEBHOOK_FIELDS = {"code", "route", "method", "mode", "timeout", "auth", "algorithm", "signatureHeader"}


def setup(con):
    con.executescript("""
        CREATE TABLE IF NOT EXISTS repository_items(
          id INTEGER PRIMARY KEY, kind TEXT NOT NULL, name TEXT NOT NULL COLLATE NOCASE,
          UNIQUE(kind,name));
        CREATE TABLE IF NOT EXISTS repository_versions(
          item INTEGER NOT NULL, version INTEGER NOT NULL, filename TEXT NOT NULL,
          digest TEXT NOT NULL, body BLOB NOT NULL, created TEXT DEFAULT CURRENT_TIMESTAMP,
          PRIMARY KEY(item,version));
    """)
    for table, column in (("repository_items", "resource_uid"), ("repository_versions", "mime_type")):
        if column not in {row[1] for row in con.execute(f"PRAGMA table_info({table})")}:
            con.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")
    setup_source_created(con)
    con.execute("CREATE UNIQUE INDEX IF NOT EXISTS repository_resource_uid ON repository_items(resource_uid)")
    for key, in con.execute("SELECT id FROM repository_items WHERE kind='resource' AND resource_uid IS NULL").fetchall():
        con.execute("UPDATE repository_items SET resource_uid=? WHERE id=?", (str(uuid.uuid4()), key))


def setup_source_created(con):
    if not any(row[1]=="source_created" for row in con.execute("PRAGMA table_info(repository_items)")):
        con.execute("ALTER TABLE repository_items ADD COLUMN source_created TEXT")


def kind_filter(webhook_only):
    return "i.kind='webhook'" if webhook_only else "i.kind IN ('resource','template')"


def snapshot(con, *, webhook_only=False):
    items = {}
    for key,kind,name,version,filename,digest,size,stamp in con.execute(f"""
        SELECT i.id,i.kind,i.name,v.version,v.filename,v.digest,length(v.body),v.created
          FROM repository_items i JOIN repository_versions v ON i.id=v.item
          WHERE {kind_filter(webhook_only)}
          ORDER BY i.name,i.id,v.version DESC
    """):
        item=items.setdefault(key,dict(id=key,kind=kind,name=name,versions=[]))
        item["versions"].append(dict(version=version,filename=filename,digest=digest,bytes=size,created=stamp))
    return list(items.values())


def text_name(value):
    if not isinstance(value,str) or not 1<=len(value.strip())<=200 or any(ord(c)<32 for c in value):
        raise ValueError("Supply a name of 1 to 200 printable characters")
    return value.strip()


def version_record(con,key,version, *, webhook_only=False):
    if type(key) != int or type(version) != int or min(key,version)<1:
        raise ValueError("Select an existing version")
    row=con.execute(f"""SELECT i.kind,i.name,v.filename,v.digest,v.body FROM repository_items i
        JOIN repository_versions v ON v.item=i.id
        WHERE {kind_filter(webhook_only)} AND i.id=? AND v.version=?""",(key,version)).fetchone()
    if not row:
        raise ValueError("Version is unavailable")
    if hashlib.sha256(row[4]).hexdigest()!=row[3]:
        raise ValueError("Version checksum mismatch")
    return row


def unique_webhook_name(con, name, *, catalogue=False, item=None):
    if catalogue:
        query = "SELECT id FROM repository_items WHERE kind='webhook' AND name COLLATE NOCASE=? AND id<>?"
    else:
        query = "SELECT id FROM webhooks WHERE name COLLATE NOCASE=? AND id<>?"
    label, number = name, 2
    while con.execute(query, (label.lower(), item or -1)).fetchone():
        suffix = f" ({number})"
        label = name[:200 - len(suffix)] + suffix
        number += 1
    return label


def share_webhook(con, hook):
    if type(hook) is not int or hook < 1:
        raise ValueError("Choose an existing webhook")
    row = con.execute("SELECT name,route,config FROM webhooks WHERE id=?", (hook,)).fetchone()
    if not row:
        raise ValueError("Unknown webhook")
    name, route, config = row
    cfg = json.loads(config)
    if not cfg["description"].strip() or not cfg["code"].strip():
        raise ValueError("Add a description and code before sharing")
    uid = cfg.get("repositoryUid")
    if not uid:
        uid = cfg["repositoryUid"] = str(uuid.uuid4())
        con.execute("UPDATE webhooks SET config=? WHERE id=?", (json.dumps(cfg), hook))
    fields = {key: cfg[key] for key in ("code", "method", "mode", "timeout", "auth")}
    if cfg["auth"] == "Signature":
        fields.update(algorithm=cfg["algorithm"], signatureHeader=cfg["signatureHeader"])
    document = {"format": WEBHOOK_FORMAT, "uid": uid, "name": name, "description": cfg["description"],
                "help": cfg["help"], "webhook": {**fields, "route": route}}
    body = json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    if len(body) > LIMIT:
        raise ValueError("Maximum webhook package size is 1 MiB")
    stored = con.execute("SELECT id FROM repository_items WHERE kind='webhook' AND resource_uid=?", (uid,)).fetchone()
    item = stored[0] if stored else None
    label = unique_webhook_name(con, name, catalogue=True, item=item)
    if item is None:
        item, = con.execute("INSERT INTO repository_items(kind,name,resource_uid) VALUES('webhook',?,?) RETURNING id",
                            (label, uid)).fetchone()
    else:
        con.execute("UPDATE repository_items SET name=? WHERE id=?", (label, item))
    current, = con.execute("SELECT COALESCE(MAX(version),0) FROM repository_versions WHERE item=?", (item,)).fetchone()
    created = datetime.now(timezone.utc).replace(tzinfo=None).isoformat(sep=" ", timespec="milliseconds")
    con.execute("""INSERT INTO repository_versions(item,version,filename,digest,body,mime_type,created)
                   VALUES(?,?,?,?,?,?,?)""",
                (item, current + 1, "webhook.json", hashlib.sha256(body).hexdigest(), body, "application/json", created))
    return {"id": item, "version": current + 1}


def import_webhook(con, document):
    import webhooks

    if (not isinstance(document, dict) or set(document) != {"format", "uid", "name", "description", "help", "webhook"}
            or document["format"] != WEBHOOK_FORMAT):
        raise ValueError("Choose a Noctiflux webhook package")
    identifier = document["uid"]
    if not isinstance(identifier, str) or not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", identifier):
        raise ValueError("Invalid webhook package identity")
    fields = document["webhook"]
    required = {"code", "route", "method", "mode", "timeout", "auth"}
    if not isinstance(fields, dict) or not required <= fields.keys() <= WEBHOOK_FIELDS:
        raise ValueError("Invalid webhook package settings")
    suggested = fields["route"]
    if not isinstance(suggested, str):
        raise ValueError("Invalid webhook package route")
    base = suggested.lower().replace(" ", "-").strip("-") or "webhook"
    if not webhooks.ROUTE.fullmatch(base):
        raise ValueError("Invalid webhook package route")
    name = text_name(document["name"])
    source = "repository:" + identifier
    existing = con.execute("SELECT id,name,route,config FROM webhooks WHERE source_uid=?", (source,)).fetchone()
    options = {**fields, "description": document["description"], "help": document["help"]}
    if existing:
        key, name, route, raw = existing
        previous = json.loads(raw)
        options.update(id=key, name=name, route=route, enabled=previous["enabled"], ips=previous["ips"],
                       httpOrigins=previous.get("httpOrigins", []))
        result = webhooks.save(con, options)
        if previous["auth"] != fields["auth"]:
            rotated = webhooks.save(con, {"action": "rotate", "id": key})
            if fields["auth"] != "None":
                result["credential"] = rotated["credential"]
    else:
        route, number = base, 2
        while (route in (".", "..", webhooks.FENRUS_SLUG)
               or con.execute("SELECT 1 FROM webhooks WHERE route COLLATE NOCASE=?", (route,)).fetchone()):
            suffix = f"-{number}"
            route = base[:100 - len(suffix)] + suffix
            number += 1
        options.update(name=unique_webhook_name(con, name), route=route)
        result = webhooks.save(con, options)
        con.execute("UPDATE webhooks SET source_uid=? WHERE id=?", (source, result["id"]))
    return {**result, "route": route, "updated": existing is not None}


def webhook_action(con, obj):
    action = obj.get("action")
    if action == "repository":
        return snapshot(con, webhook_only=True)
    if action == "preview-webhook":
        return json.loads(version_record(con, obj.get("item"), obj.get("version"), webhook_only=True)[4])
    if not con.in_transaction:
        con.execute("BEGIN IMMEDIATE")
    if action == "share-webhook":
        return share_webhook(con, obj.get("id"))
    if action == "import-webhook":
        document = obj.get("document")
        if "item" in obj:
            document = json.loads(version_record(con, obj["item"], obj.get("version"), webhook_only=True)[4])
        return import_webhook(con, document)
    raise ValueError("Unknown webhook repository action")


def package(con,source):
    if type(source) != int:
        raise ValueError("Choose an existing blueprint")
    name, encoded = graph.snapshot(con, source, portable=True)
    frozen = json.loads(encoded)
    scripts = frozen.pop("scriptBundle", {}) if isinstance(frozen, dict) else {}
    if isinstance(frozen, dict) and "definitions" in frozen:
        root = frozen["root"]
        definitions = frozen["definitions"]
        names = frozen["flowNames"]
    else:
        root = str(source)
        definitions = {root: frozen}
        names = {root: name}
    flows = {key: dict(name=names[key], steps=steps) for key, steps in definitions.items()}
    bundle = dict(format=1,root=root,flows=flows)
    if scripts:
        import task_scripts
        bundle["scripts"] = list(scripts["documents"].values()) + [
            doc for doc in task_scripts.scripts(con,2) if "Shared/"+doc["name"] in scripts["modules"]]
    return json.dumps(bundle,ensure_ascii=False,sort_keys=True,separators=(",",":")).encode()


def cleanup_patterns(fields):
    groups = {
        "audio":"mp3,wav,ogg,aac,wma,flac,alac,m4a,m4p",
        "video":"avi,ts,mp4,mkv,mpe,mpg,mpeg,mov,mpv,flv,wmv,webm,avchd,h265,h264",
        "image":"jpeg,jpe,jpg,tiff,tif,gif,png,webp,tga,pbm,bmp",
        "comic":"cbz,cbr,cb7,pdf,gz,bz2",
    }
    patterns = []
    for field in fields or []:
        if field.get("type") == "output":
            patterns = list(field.get("options") or [])
    for index in reversed(range(len(patterns))):
        group = groups.get(patterns[index])
        if group:
            patterns.pop(index)
            patterns.extend(r"\." + ext + "$" for ext in group.split(","))
    return patterns


def output_fields(fields, move_id):
    result = []
    for field in fields:
        if field.get("type") != "output":
            result.append(field)
            continue
        common = {"required":False, "show_unless":False}
        save = dict(common, show_if="Output_File", show_value="Save to Folder")
        result.extend([
            dict(common, name="Output_File", type="choice", description="Where the newly converted file should be saved to",
                 options=["Replace Original","Save to Folder"], show_if="", show_value=""),
            dict(save, name="Destination_Folder", type="folder", description="The folder where the converted file will be saved to",
                 fills=move_id + ".destination_path"),
            dict(save, name="Delete_Original", type="flag", description="If the original file should be deleted or not",
                 fills=move_id + ".delete_original"),
        ])
        if field.get("options"):
            result.append(dict(common, name="Delete_Directory_If_Empty", type="flag",
                               description="If the source directory should be deleted if it is now empty",
                               show_if="Delete_Original", show_value="true"))
    return result


def resolve_output_path(steps, options):
    if not isinstance(steps, dict):
        return steps
    nodes = [node for node in steps["nodes"] if node.get("native") == interchange.OUTPUT_PATH]
    document = steps.get("blueprint")
    parts = [part for part in (document or {}).get("steps", [])
             if part.get("element") == interchange.OUTPUT_PATH]
    fields = ((document or {}).get("properties") or {}).get("fields") or []
    configured = any(f.get("name") == "Output_File" and f.get("type") == "choice" and
                     f.get("options") == ["Replace Original","Save to Folder"] for f in fields)
    if not nodes and not parts and not (configured and "outputMode" in options):
        return steps
    mode = options.get("outputMode")
    if mode == "Replace Original":
        kind = native_files.REPLACE_ORIGINAL
        model = {"preserve_original_dates":False}
    elif mode == "Save to Folder":
        kind = native_files.MOVE
        model = {"destination_path":options.get("outputFolder"), "destination_file":None, "move_folder":False,
                 "delete_original":options.get("deleteOriginal",False), "additional_files":[], "additional_files_from_original":False,
                 "preserve_original_dates":False}
    else:
        raise ValueError("Choose Replace Original or Save to Folder for the template output")
    if not native_files.supports(kind, model):
        raise ValueError("Configure a matching native path mapping for the template output")
    label, inputs, outputs, node_type, icon = interchange.TYPES[kind]
    if document:
        props = document.setdefault("properties", {})
        variables = props.get("variables") or {}
        props["variables"] = variables
        variables["Output_File"] = mode
        folder = options.get("outputFolder") or "/media"
        variables["Destination_Folder"] = folder
        delete = options.get("deleteOriginal", False)
        if type(delete) is not bool:
            raise ValueError("Delete Original must be a boolean")
        patterns = cleanup_patterns(props.get("fields"))
        cleanup = options.get("deleteDirectoryIfEmpty",False)
        has_cleanup = bool(patterns) or any(f.get("name")=="Delete_Directory_If_Empty" and f.get("type")=="flag" for f in fields)
        if type(cleanup) is not bool or (cleanup and not (delete and has_cleanup and mode=="Save to Folder")):
            raise ValueError("Directory cleanup requires source deletion and template file patterns")
        if has_cleanup:
            variables["Delete_Directory_If_Empty"] = cleanup
        if configured and not parts:
            by_id = {p["id"]:p for p in document["steps"]}
            for field in fields:
                key = {"Destination_Folder":"destination_path","Delete_Original":"delete_original"}.get(field.get("name"))
                if not key:
                    continue
                uid,_,attribute = (field.get("fills") or "").rpartition(".")
                move = by_id.get(uid)
                if attribute != key or not move or move["element"] != native_files.MOVE:
                    raise ValueError("Template output field has an invalid Move File binding")
                move["settings"][key] = (folder if mode=="Save to Folder" else "{Destination_Folder}") if key=="destination_path" else delete
        occupied = {part["id"] for part in document["steps"]}
        for part in parts:
            branches = []
            for uid, target_kind, target_model in (
                    ("98e82bb5-b852-46c5-bd89-5c700b387b8f",native_files.REPLACE_ORIGINAL,{"preserve_original_dates":False}),
                    ("bc419bf3-a2e6-4a3b-927f-a577f0eda010",native_files.MOVE,
                     {"destination_path":folder if mode=="Save to Folder" else "{Destination_Folder}",
                      "destination_file":None,"move_folder":False,"delete_original":delete,
                      "additional_files":[],"additional_files_from_original":False,"preserve_original_dates":False})):
                if uid in occupied:
                    uid = str(uuid.uuid4())
                occupied.add(uid)
                _, ins, outs, typ, image = interchange.TYPES[target_kind]
                branches.append(dict(id=uid, name="", label="", element=target_kind,
                                     x=part.get("x",0), y=part.get("y",0),
                                     inputs=ins, outputs=outs, type=typ, icon=image, settings=target_model))
            part.update(name="Output_File", label="", element="logic.if_text",
                        inputs=1, outputs=2, type="logic", icon="fas fa-question",
                        settings={"outputs":2,"options":["Replace Original","Save to Folder"],"variable":"Output_File"},
                        links=[{"input":1,"output":n,"target":branch["id"]}
                                           for n,branch in enumerate(branches,1)])
            if patterns:
                test_id = "00e14acb-e0e2-4fc2-9167-724648c48352"
                delete_id = "a67d7cb9-108f-433e-99f5-55377d99cfd8"
                test_id = str(uuid.uuid4()) if test_id in occupied else test_id
                delete_id = str(uuid.uuid4()) if delete_id in occupied else delete_id
                occupied.update((test_id,delete_id))
                branches[1]["links"] = [{"input":1,"output":1,"target":test_id}]
                for uid,title,target_kind,model in (
                        (test_id,"Delete Directory If Empty","logic.if_true",{"variable":"Delete_Directory_If_Empty"}),
                        (delete_id,"Delete Source Folder If Empty",native_files.DELETE,{"if_empty":True,"include_patterns":patterns})):
                    _,ins,outs,typ,image = interchange.TYPES[target_kind]
                    branches.append(dict(id=uid,name=title,label="",element=target_kind,settings=model,
                                         x=part.get("x",0),y=part.get("y",0)+220,
                                         inputs=ins,outputs=outs,type=typ,icon=image))
                branches[-2]["links"] = [{"input":1,"output":1,"target":delete_id}]
            if part is parts[0] and props.get("fields"):
                props["fields"] = output_fields(props["fields"], branches[1]["id"])
            index = document["steps"].index(part) + 1
            document["steps"][index:index] = branches
        compiled = interchange.from_native(document)["steps"]
        graph.require_executable(compiled)
        return compiled
    for node in nodes:
        node.update(native=kind, model=model, ports={str(n):None for n in range(1,outputs+1)})
    return steps


def instantiate(con,obj):
    kind,repo_name,_,digest,body=version_record(con,obj["id"],obj["version"])
    if kind!="template" or digest!=obj.get("digest"):
        raise ValueError("Select a matching template version and checksum")
    bundle=json.loads(body)
    if bundle.get("format")!=1:
        raise ValueError("Unsupported template format")
    name=text_name(obj.get("name",repo_name))
    if bundle.get("scripts"):
        import task_scripts
        registered = {doc["name"].lower():doc for doc in task_scripts.scripts(con)}
        for doc in bundle["scripts"]:
            saved = registered.get(doc["name"].lower())
            if saved:
                fields = ("code","type","language","parameters","outputs")
                if any(doc.get(field)!=saved.get(field) for field in fields):
                    raise ValueError("Template needs a different version of script "+doc["name"])
            else:
                options = {key:value for key,value in doc.items() if key!="uid"}
                task_scripts.save(con,options)
    definitions=bundle["flows"]
    root=bundle["root"]
    if root not in definitions:
        raise ValueError("Template entry blueprint is missing")
    native_ids = {}
    for definition in definitions.values():
        steps = definition["steps"]
        document = steps.get("blueprint") if isinstance(steps,dict) else None
        if document and document.get("id"):
            original = document["id"].lower()
            if original in native_ids:
                raise ValueError("Template contains duplicate native flow identifiers")
            native_ids[original] = str(uuid.uuid4())
    mapped={}
    for old,definition in definitions.items():
        steps = definition["steps"]
        if isinstance(steps,dict):
            document = steps.get("blueprint")
            if document and document.get("id"):
                document["id"] = native_ids[document["id"].lower()]
            parts = document["steps"] if document else steps["nodes"]
            for part in parts:
                kind_key = "element" if document else "native"
                kind = part.get(kind_key)
                child_uid = interchange.subflow_reference(kind)
                if child_uid in native_ids:
                    part[kind_key] = kind[:8] + native_ids[child_uid]
                elif kind in (interchange.GOTO_FLOW, interchange.FOLDER_ITERATOR, interchange.LIST_ITERATOR):
                    model = part.get("settings",part.get("model",{}))
                    reference = model.get(interchange.target_setting(kind))
                    ref_key = interchange.flow_uid_key(reference)
                    if ref_key and isinstance(reference[ref_key],str):
                        uid = reference[ref_key].lower()
                        if uid in native_ids:
                            reference[ref_key] = native_ids[uid]
            if document:
                steps = interchange.from_native(document)["steps"]
        definition["steps"] = resolve_output_path(steps, obj)
        graph.validate(definition["steps"],OPS)
        label=name if old==root else (name+" / "+definition["name"])[:200]
        mapped[old]=flow_lifecycle.create(con,label,"[]")
    for old,definition in definitions.items():
        steps=definition["steps"]
        if isinstance(steps,dict):
            for node in steps["nodes"]:
                if "subflow" in node:
                    ref=str(node["subflow"])
                    if ref not in mapped:
                        raise ValueError("Template dependency is missing")
                    node["subflow"]=mapped[ref]
        con.execute("UPDATE flows SET steps=? WHERE id=?",(json.dumps(steps),mapped[old]))
    graph.snapshot(con,mapped[root])
    return mapped[root]


class ScopeDenied(ValueError):
    pass


def save(con,obj,*,role="admin"):
    if not con.in_transaction:
        con.execute("BEGIN IMMEDIATE")
    con.execute("SAVEPOINT repository_save")
    try:
        scripts = console_permissions.allows(role, "Scripts", legacy=True)
        if obj.get("action") == "instantiate":
            if not scripts:
                kind, _, _, _, body = version_record(con, obj["id"], obj["version"])
                if kind == "template" and json.loads(body).get("scripts"):
                    raise ScopeDenied("Scripts permission is required to import this template")
            value = instantiate(con, obj)
        else:
            value = publish(con, obj)
            if not scripts and obj.get("kind") == "template":
                _, _, _, _, body = version_record(con, value, obj["expected"] + 1)
                if json.loads(body).get("scripts"):
                    raise ScopeDenied("Scripts permission is required to publish this template")
        con.execute("RELEASE repository_save")
        return value
    except Exception:
        con.execute("ROLLBACK TO repository_save")
        con.execute("RELEASE repository_save")
        raise


def publish(con,obj,*,mime_type=None,verify_supplied_digest=True):
    if obj.get("action")!="publish" or obj.get("kind") not in ("resource","template"):
        raise ValueError("Select a template or resource to publish")
    kind=obj["kind"]
    name=text_name(obj["name"])
    current, = con.execute("""SELECT COALESCE(MAX(v.version),0) FROM repository_items i JOIN repository_versions v ON v.item=i.id
                              WHERE i.kind=? AND i.name=?""", (kind, name)).fetchone()
    if type(obj.get("expected"))!=int or obj["expected"]!=current:
        raise ValueError("Repository version changed. Refresh and retry.")
    if kind=="resource":
        filename=text_name(obj["filename"])
        if filename in (".","..") or "/" in filename or "\\" in filename:
            raise ValueError("Use a filename without directory components")
        encoded=obj["contents"]
        if not isinstance(encoded,str) or len(encoded)>4*((LIMIT+2)//3):
            raise ValueError("Maximum resource size is 1 MiB")
        body=base64.b64decode(encoded,validate=True)
    else:
        filename="template.json"
        body=package(con,obj["flow"])
    if len(body)>LIMIT:
        raise ValueError("Maximum version size is 1 MiB")
    digest=hashlib.sha256(body).hexdigest()
    if kind=="resource" and verify_supplied_digest and obj.get("digest")!=digest:
        raise ValueError("Resource checksum mismatch")
    return store(con, kind, name, filename, body, mime_type)


def store(con, kind, name, filename, body, mime_type=None):
    """Keep contents as the newest version of a template or resource."""
    name = text_name(name)
    if len(body) > LIMIT or filename in (".", "..") or "/" in filename or "\\" in filename:
        raise ValueError("This file cannot be stored")
    row = con.execute("SELECT id FROM repository_items WHERE kind=? AND name=?", (kind, name)).fetchone()
    key = row[0] if row else con.execute(
        "INSERT INTO repository_items(kind,name,resource_uid) VALUES(?,?,?) RETURNING id",
        (kind, name, str(uuid.uuid4()) if kind == "resource" else None)).fetchone()[0]
    current, = con.execute("SELECT COALESCE(MAX(version),0) FROM repository_versions WHERE item=?", (key,)).fetchone()
    con.execute("""INSERT INTO repository_versions(item,version,filename,digest,body,mime_type,created)
                   VALUES(?,?,?,?,?,?,strftime('%Y-%m-%d %H:%M:%f','now'))""",
                (key, current + 1, filename, hashlib.sha256(body).hexdigest(), body, mime_type))
    return key


def resources(con, *, uid=None, include_body=False):
    body = ",v.body" if include_body else ""
    rows = con.execute(f"""
        SELECT i.id,i.resource_uid,i.name,v.version,v.filename,v.mime_type,v.digest,v.created,
               COALESCE(i.source_created,first.created){body}
        FROM repository_items i
        JOIN repository_versions v ON v.item=i.id AND v.version=(
            SELECT MAX(version) FROM repository_versions WHERE item=i.id
        )
        JOIN repository_versions first ON first.item=i.id AND first.version=1
        WHERE i.kind='resource' AND (CAST(? AS TEXT) IS NULL OR i.resource_uid=?)
    """, (uid, uid))
    return sorted(rows, key=lambda row: row[2].lower())


def resource_mime(filename, explicit):
    if explicit is not None:
        return explicit or None
    known = mimetypes.guess_type(filename)[0]
    extension = PurePath(filename).suffix.lstrip(".")
    return known or (f"application/{extension}" if extension else None)


def resource_bytes(body,digest):
    if hashlib.sha256(body).hexdigest()!=digest:
        raise ValueError("Resource checksum mismatch")
    return body


def resource_payload(con):
    return [
        dict(name=name, mime=resource_mime(filename,mime), digest=digest,
             data=base64.b64encode(body).decode("ascii"))
        for _,_,name,_,filename,mime,digest,_,_,body in resources(con,include_body=True)
    ]



def download(handler,con,role="admin"):
    match=re.fullmatch(r"/repository-file/([0-9]{1,18})/([0-9]{1,18})",handler.path)
    if not match:
        return handler.send_error(404)
    try:
        kind,_,filename,digest,body=version_record(con,*map(int,match.groups()))
    except ValueError as error:
        return handler.reply(dict(error=str(error)),code=409 if "checksum" in str(error) else 404)
    if not console_permissions.allows(role, "Resources" if kind == "resource" else "Flows", legacy=True):
        return handler.send_error(403)
    if kind == "template" and not console_permissions.allows(role, "Scripts", legacy=True) and json.loads(body).get("scripts"):
        return handler.send_error(403)
    handler.send_response(200)
    handler.send_header("Content-Type","application/octet-stream")
    handler.send_header("Content-Disposition","attachment; filename*=UTF-8''"+quote(filename,safe=""))
    handler.send_header("Content-Length",str(len(body)))
    handler.send_header("ETag",'"'+digest+'"')
    handler.send_header("X-Content-Type-Options","nosniff")
    handler.end_headers()
    handler.wfile.write(body)
