"""Properties attached to an individual queued file record."""
import base64
import json
import uuid
from unicodedata import normalize
import re

from native_variables import expand
import public_metadata
import public_statistics
import rehearsal
from source_recovery import ACTION as NATIVE_SOURCE_EFFECT
from source_recovery import REPLACEMENT_RECHECK as NATIVE_REPLACEMENT_RECHECK
from source_recovery import REPLACEMENT_ROLLBACK as NATIVE_REPLACEMENT_ROLLBACK

NOTIFICATION_LEVELS = ("Information","Success","Warning","Error")
SET, EXISTS = "property.set", "property.exists"
MATCHES = "property.matches"
TYPES = {SET:("Set File Property",1,1,3,"fas fa-file-signature"),
         MATCHES:("File Property Matches",1,2,3,"fas fa-question"),
         EXISTS:("File Property Exists",1,2,3,"fas fa-question")}
TAG = "file.tag"
TYPES[TAG] = ("Tag",1,1,3,"fas fa-tag")
ACCESS = object()
# Asks the server which library folders a blueprint script may use.
SCRIPT_LIBRARIES = "script-libraries"
COMIC_INFO_SOURCE = "apply-comic-info-to-source"
MAPPED_SCRIPT_SELECTION = "mapped-script-selection"
MAPPED_SCRIPT_RENAME = "mapped-script-rename"
TAG_NAME_ACTIONS = frozenset(("append-tags-by-name", "set-tags-by-name"))
TAG_IDENTIFIER_ACTIONS = frozenset(("append-tags-by-uid", "replace-tags-by-uid"))
EMPTY_TAG = str(uuid.UUID(int=0))
ANNOTATION_ACTIONS = {
    "displayname": "set-display-name",
    "mimetype": "set-output-mime",
    "traits": "set-traits",
}
WORKFLOW_METADATA_CONTEXT = "workflowMetadataContext"

TAG_ORDER_TABLE = "file_tag_orders"
TAG_ORDER_SCHEMA = "CREATE TABLE file_tag_orders(job TEXT PRIMARY KEY,document TEXT NOT NULL)"
TAG_ORDER_CLEANUP = """CREATE TRIGGER remove_file_tag_order AFTER DELETE ON jobs
    BEGIN DELETE FROM file_tag_orders WHERE job=OLD.id; END"""


def setup_workflow_metadata(con):
    con.executescript("""
        CREATE TABLE IF NOT EXISTS file_workflow_metadata(
            job TEXT PRIMARY KEY, original TEXT, final TEXT, context TEXT);
        CREATE TRIGGER IF NOT EXISTS clear_file_workflow_metadata AFTER UPDATE OF status ON jobs
        WHEN NEW.status='Queued' AND OLD.status!=NEW.status
        BEGIN DELETE FROM file_workflow_metadata WHERE job=NEW.id; END;
        CREATE TRIGGER IF NOT EXISTS remove_file_workflow_metadata AFTER DELETE ON jobs
        BEGIN DELETE FROM file_workflow_metadata WHERE job=OLD.id; END;
    """)
    if "context" not in {row[1] for row in con.execute("PRAGMA table_info(file_workflow_metadata)")}:
        con.execute("ALTER TABLE file_workflow_metadata ADD COLUMN context TEXT")


def setup(con):
    con.executescript("""CREATE TABLE IF NOT EXISTS file_properties(
        job TEXT NOT NULL,name TEXT NOT NULL,value TEXT NOT NULL,PRIMARY KEY(job,name));
        CREATE TABLE IF NOT EXISTS file_output_mime(job TEXT PRIMARY KEY,mime TEXT NOT NULL);
        CREATE TRIGGER IF NOT EXISTS clear_file_output_mime AFTER UPDATE OF status ON jobs
        WHEN NEW.status='Queued' AND OLD.status!=NEW.status BEGIN DELETE FROM file_output_mime WHERE job=NEW.id; END;
        CREATE TRIGGER IF NOT EXISTS remove_file_output_mime AFTER DELETE ON jobs
        BEGIN DELETE FROM file_output_mime WHERE job=OLD.id; END;
        CREATE TABLE IF NOT EXISTS file_traits(job TEXT PRIMARY KEY,traits TEXT NOT NULL);
        CREATE TRIGGER IF NOT EXISTS remove_file_traits AFTER DELETE ON jobs
        BEGIN DELETE FROM file_traits WHERE job=OLD.id; END;
        CREATE TABLE IF NOT EXISTS file_media_metadata(job TEXT PRIMARY KEY,payload TEXT NOT NULL);
        CREATE TRIGGER IF NOT EXISTS remove_file_media_metadata AFTER DELETE ON jobs
        BEGIN DELETE FROM file_media_metadata WHERE job=OLD.id; END;
        CREATE TABLE IF NOT EXISTS file_display_names(job TEXT PRIMARY KEY,name TEXT NOT NULL);
        CREATE TRIGGER IF NOT EXISTS remove_file_display_name AFTER DELETE ON jobs
        BEGIN DELETE FROM file_display_names WHERE job=OLD.id; END;
        CREATE TABLE IF NOT EXISTS file_flow_used(job TEXT PRIMARY KEY,uid TEXT NOT NULL,original_flow TEXT);
        CREATE TRIGGER IF NOT EXISTS remove_file_flow_used AFTER DELETE ON jobs
        BEGIN DELETE FROM file_flow_used WHERE job=OLD.id; END;
        CREATE TABLE IF NOT EXISTS file_thumbnails(job TEXT PRIMARY KEY,image BLOB NOT NULL);
        CREATE TRIGGER IF NOT EXISTS remove_file_thumbnail AFTER DELETE ON jobs
        BEGIN DELETE FROM file_thumbnails WHERE job=OLD.id; END;
        CREATE TABLE IF NOT EXISTS file_tags(job TEXT NOT NULL,uid TEXT NOT NULL,PRIMARY KEY(job,uid));
        CREATE TRIGGER IF NOT EXISTS remove_file_tags AFTER DELETE ON jobs
        BEGIN DELETE FROM file_tags WHERE job=OLD.id; END;
        CREATE TRIGGER IF NOT EXISTS remove_job_properties AFTER DELETE ON jobs
        BEGIN DELETE FROM file_properties WHERE job=OLD.id; END;""")
    con.execute(TAG_ORDER_SCHEMA.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))
    con.execute(TAG_ORDER_CLEANUP.replace("CREATE TRIGGER ", "CREATE TRIGGER IF NOT EXISTS ", 1))

    public_metadata.setup(con)
    setup_workflow_metadata(con)
    if "original_flow" not in {row[1] for row in con.execute("PRAGMA table_info(file_flow_used)")}:
        with con:
            con.execute("ALTER TABLE file_flow_used ADD COLUMN original_flow TEXT")
            for key, raw in con.execute("SELECT f.job,j.steps FROM file_flow_used f JOIN jobs j ON j.id=f.job"):
                plan = json.loads(raw) if raw else None
                if isinstance(plan,dict):
                    original = plan.get("flowNames", {}).get(str(plan.get("root")))
                    con.execute("UPDATE file_flow_used SET original_flow=? WHERE job=?", (original,key))
    con.execute("""CREATE TRIGGER IF NOT EXISTS reset_file_flow_used AFTER UPDATE OF status ON jobs
                WHEN NEW.status='Queued' AND OLD.status!=NEW.status BEGIN
                    UPDATE jobs SET flow=COALESCE((SELECT original_flow FROM file_flow_used WHERE job=NEW.id),flow)
                    WHERE id=NEW.id AND EXISTS(SELECT 1 FROM file_flow_used WHERE job=NEW.id);
                    DELETE FROM file_flow_used WHERE job=NEW.id;
                END""")


def flow_identity(con, job):
    row = con.execute("""SELECT j.flow,f.uid,j.steps FROM jobs j
                         LEFT JOIN file_flow_used f ON f.job=j.id WHERE j.id=?""",(job,)).fetchone()
    if not row:
        return None
    name, uid, raw = row
    if not uid and raw:
        plan = json.loads(raw)
        if isinstance(plan, dict):
            if "definitions" in plan:
                plan = plan["definitions"].get(str(plan.get("root")))
            if isinstance(plan, dict):
                uid = plan.get("blueprint", {}).get("id")
    return {"id":uid, "name":name}


def tag_ids(value):
    if not isinstance(value,list) or not all(isinstance(uid,str) for uid in value):
        raise ValueError("Expected tag identifiers")
    return [str(uuid.UUID(uid)) for uid in value]


def tag_list(con, job):
    entries = [uid for uid, in con.execute("SELECT uid FROM file_tags WHERE job=? ORDER BY rowid", (job,))]
    ordering = con.execute("SELECT document FROM file_tag_orders WHERE job=?", (job,)).fetchone()
    if ordering:
        ordered = json.loads(ordering[0])
        if list(dict.fromkeys(ordered)) == entries:
            return ordered
    return entries


def set_tag_order(con, job, tags, distinct):
    if len(tags) == len(distinct):
        con.execute("DELETE FROM file_tag_orders WHERE job=?", (job,))
    else:
        con.execute("""INSERT INTO file_tag_orders(job,document) VALUES(?,?)
            ON CONFLICT(job) DO UPDATE SET document=excluded.document""", (job, json.dumps(tags)))


def replace_job_tags(con, job, tags):
    distinct = list(dict.fromkeys(tags))
    con.execute("DELETE FROM file_tags WHERE job=?", (job,))
    con.executemany("INSERT INTO file_tags(job,uid) VALUES(?,?)", ((job,uid) for uid in distinct))
    set_tag_order(con, job, tags, distinct)


def delete_catalog_tags(con, keys):
    removed = set(keys)
    if not removed:
        return
    for job, document in con.execute("SELECT job,document FROM file_tag_orders").fetchall():
        original = json.loads(document)
        tags = [tag for tag in original if tag not in removed]
        if len(tags) != len(original):
            set_tag_order(con, job, tags, list(dict.fromkeys(tags)))
    con.executemany("DELETE FROM file_tags WHERE uid=?", ((uid,) for uid in removed))


def tag_name_key(name):
    return normalize("NFC",name).lower()


def apply_script_tags(con, job, action, names):
    from public_api import objects

    if not isinstance(names,list) or any(name is not None and not isinstance(name,str) for name in names):
        raise ValueError("Expected tag names")
    catalog = {}
    for item in objects(con,"tag"):
        catalog.setdefault(tag_name_key(item["name"]),item["uid"])
    selected = [catalog.get(tag_name_key(name),EMPTY_TAG) if name is not None else EMPTY_TAG for name in names]
    tags = list(dict.fromkeys(tag_list(con,job) + selected)) if action == "append-tags-by-name" else selected
    replace_job_tags(con,job,tags)
    return len(selected)


def store_workflow_metadata(con, job, original, final, *, context=None):
    if any(value is not None and not isinstance(value, dict) for value in (original, final)):
        raise ValueError("Expected workflow metadata dictionaries")
    if context is not None:
        revisions = ("originalRevision", "currentRevision")
        if (not isinstance(context, dict) or context.keys() != {"original", "current", "same", "types", *revisions}
                or context["original"] != original or context["current"] != final
                or type(context["same"]) is not bool
                or context["same"] and (original is None or original != final)
                or not isinstance(context["types"], dict)
                or any(not isinstance(value, str) for value in context["types"].values())
                or any(type(context[key]) is not int or context[key] < 0 for key in revisions)):
            raise ValueError("Invalid workflow metadata context")
    if original is None and final is None:
        return
    if original is not None and final is None:
        final = {}
    values = (original, final, context)
    payload = [json.dumps(value, allow_nan=False) if value is not None else None for value in values]
    con.execute("""INSERT INTO file_workflow_metadata(job,original,final,context) VALUES(?,?,?,?)
        ON CONFLICT(job) DO UPDATE SET original=excluded.original, final=excluded.final, context=excluded.context""",
        (job, *payload))


def read_workflow_metadata_context(con, job):
    row = con.execute("SELECT original,final,context FROM file_workflow_metadata WHERE job=?", (job,)).fetchone()
    if row is None:
        return None
    original, final, context = (json.loads(value) if value is not None else None for value in row)
    if context is not None:
        return context
    return dict(original=original, current=final, same=False, types={}, originalRevision=0, currentRevision=0)


def access(con,job,action,name,value=None,*,data=None):
    if action == NATIVE_SOURCE_EFFECT and data is not None:
        from source_recovery import checkpoint

        return checkpoint(con,data,job,name,value)
    if action == NATIVE_REPLACEMENT_ROLLBACK and data is not None:
        from source_recovery import replacement_rollback

        return replacement_rollback(con, job, name, value)
    if action == NATIVE_REPLACEMENT_RECHECK and data is not None:
        from source_recovery import replacement_recheck

        return replacement_recheck(con, job, name, value)
    if action == COMIC_INFO_SOURCE and data is not None:
        from library_output import apply_comic_info

        return apply_comic_info(con,data,job,name,value)
    if isinstance(action, str) and action in public_statistics.RECORD_ACTIONS:
        return public_statistics.record_workflow(con, action, name, value)
    if action == SCRIPT_LIBRARIES:
        return [row[0] for row in con.execute("SELECT path FROM libraries WHERE enabled=1 ORDER BY id") if row[0]]
    if action == "script-cache":
        from agent_workflow_services import script_cache

        return script_cache(value)
    if action=="set-original-size":
        if type(value) is not int or not -(2**63) <= value < 2**63:
            raise ValueError("Expected a signed 64-bit original size")
        con.execute("""INSERT INTO original_size_overrides(job,bytes) VALUES(?,?)
            ON CONFLICT(job) DO UPDATE SET bytes=excluded.bytes""", (job, value))
        con.execute("UPDATE report_jobs SET input_bytes=? WHERE job=?", (value,job))
        return
    if action == "linked-folder-original-size":
        from folder_input import payload_size
        from libraries import job_provenance

        facts = job_provenance(con, job)
        if not facts or "folder_size" not in facts:
            raise ValueError("Invalid linked folder size")
        payload = 0 if facts.get("folder_root_link") else payload_size(facts["entries"])
        if value is None:
            saved = con.execute("SELECT input_bytes FROM report_jobs WHERE job=?", (job,)).fetchone()
            return saved[0] if saved and isinstance(saved[0], int) and saved[0] >= payload else facts["folder_size"]
        if type(value) is not int or not payload <= value < 2**63:
            raise ValueError("Invalid linked folder size")
        con.execute("""UPDATE report_jobs SET input_bytes=? WHERE job=?
                       AND (SELECT status FROM jobs WHERE id=?)='Running'
                       AND NOT EXISTS(SELECT 1 FROM original_size_overrides WHERE job=?)""",
                    (value, job, job, job))
        return
    if action == rehearsal.NOTE:
        rehearsal.note(con, job, name, value)
        return
    if action=="list-properties":
        return dict(con.execute("SELECT name,value FROM file_properties WHERE job=?", (job,)))
    if action=="set-output-mime":
        if value is not None and not isinstance(value, str):
            raise ValueError("Unknown output MIME type")
        if not con.execute("UPDATE drop_submissions SET mime_type=? WHERE job=?", (value,job)).rowcount:
            if value is None:
                con.execute("DELETE FROM file_output_mime WHERE job=?", (job,))
            else:
                con.execute("""INSERT INTO file_output_mime(job,mime) VALUES(?,?)
                               ON CONFLICT(job) DO UPDATE SET mime=excluded.mime""", (job,value))
        return
    if action=="set-traits":
        if value is None:
            con.execute("DELETE FROM file_traits WHERE job=?", (job,))
            return
        if not isinstance(value,list) or any(item is not None and not isinstance(item,str) for item in value):
            raise ValueError("Expected file traits")
        con.execute("""INSERT INTO file_traits(job,traits) VALUES(?,?)
            ON CONFLICT(job) DO UPDATE SET traits=excluded.traits""", (job, json.dumps(value)))
        return
    if action == "store-workflow-metadata":
        if not isinstance(value, dict) or value.keys() - {"context"} != {"original", "final"}:
            raise ValueError("Invalid workflow metadata snapshot")
        store_workflow_metadata(con, job, value["original"], value["final"], context=value.get("context"))
        return
    if action=="set-meta-reference":
        if (not isinstance(value,dict) or set(value) != {"metaId","metaIdAdditional","metadata"}
                or any(value[k] is not None and not isinstance(value[k],str) for k in ("metaId","metaIdAdditional"))
                or value["metadata"] is not None and not isinstance(value["metadata"],dict)):
            raise ValueError("Invalid media reference")
        con.execute("""INSERT INTO file_media_metadata(job,payload) VALUES(?,?)
            ON CONFLICT(job) DO UPDATE SET payload=excluded.payload""", (job,json.dumps(value,allow_nan=False)))
        public_metadata.store(con,value)
        return
    if action=="set-media-metadata":
        if not isinstance(value,dict) or not isinstance(value.get("reference"),str):
            raise ValueError("Expected media metadata with a reference")
        con.execute("""INSERT INTO file_media_metadata(job,payload) VALUES(?,?)
            ON CONFLICT(job) DO UPDATE SET payload=excluded.payload""", (job,json.dumps(value,allow_nan=False)))
        public_metadata.store(con,value)
        return
    if action=="set-display-name":
        if value is None:
            con.execute("DELETE FROM file_display_names WHERE job=?", (job,))
            return
        if not isinstance(value,str):
            raise ValueError("Expected a display name")
        con.execute("""INSERT INTO file_display_names(job,name) VALUES(?,?)
            ON CONFLICT(job) DO UPDATE SET name=excluded.name""", (job, value))
        return
    if action == "set-flow-used":
        uid = str(uuid.UUID(name))
        if not isinstance(value,str) or not value.strip():
            raise ValueError("Expected a blueprint name")
        con.execute("""INSERT INTO file_flow_used(job,uid,original_flow) SELECT id,?,flow FROM jobs WHERE id=?
                       ON CONFLICT(job) DO UPDATE SET uid=excluded.uid""",(uid,job))
        con.execute("UPDATE jobs SET flow=? WHERE id=?",(value,job))
        return
    if action == "notify":
        if (not isinstance(name,str) or not name.strip() or not isinstance(value,list) or len(value)!=2
                or type(value[0]) is not int or value[0] not in range(4)
                or (value[1] is not None and not isinstance(value[1],str))):
            raise ValueError("Invalid notification")
        severity = NOTIFICATION_LEVELS[value[0]]
        con.execute("INSERT INTO notifications(job,title,message,severity) VALUES(?,?,?,?)",
                    (job,name,value[1],severity))
        return
    if action == "set-thumbnail":
        data = base64.b64decode(value,validate=True)
        if data[:4] != b"RIFF" or data[8:12] != b"WEBP":
            raise ValueError("Expected a WebP thumbnail")
        con.execute("""INSERT INTO file_thumbnails(job,image) VALUES(?,?)
            ON CONFLICT(job) DO UPDATE SET image=excluded.image""", (job,data))
        return
    if action in TAG_NAME_ACTIONS:
        return apply_script_tags(con,job,action,value)
    if action in TAG_IDENTIFIER_ACTIONS:
        from public_api import objects

        available = {row["uid"] for row in objects(con, "tag")}
        tags = [uid for uid in tag_ids(value) if uid in available]
        if action == "append-tags-by-uid":
            tags = list(dict.fromkeys(tag_list(con,job) + tags))
        replace_job_tags(con,job,tags)
        return
    if action in ("append-tags","replace-tags"):
        tags = tag_ids(value)
        if action == "append-tags":
            tags = tag_list(con,job) + tags
        replace_job_tags(con,job,list(dict.fromkeys(tags)))
        return
    if not isinstance(name,str) or not name:
        raise ValueError("No property set")
    if action=="get":
        row=con.execute("SELECT value FROM file_properties WHERE job=? AND name=?",(job,name)).fetchone()
        return row[0] if row else None
    if action!="set" or (value is not None and not isinstance(value,str)):
        raise ValueError("Invalid property request")
    if value:
        con.execute("""INSERT INTO file_properties(job,name,value) VALUES(?,?,?)
            ON CONFLICT(job,name) DO UPDATE SET value=excluded.value""", (job, name, value))
    else:
        con.execute("DELETE FROM file_properties WHERE job=? AND name=?",(job,name))



def native_snapshot(additional):
    if not isinstance(additional, dict):
        return None
    fields = {key.casefold(): value for key, value in additional.items() if isinstance(key, str)}
    properties = fields.get("properties")
    if not isinstance(properties, dict) or not all(
            isinstance(name, str) and isinstance(value, str)
            for name, value in properties.items()):
        return None
    return properties


def replace_native_snapshot(con, job, additional):
    if not isinstance(additional,dict):
        return
    properties = native_snapshot(additional)
    if properties is not None:
        con.execute("DELETE FROM file_properties WHERE job=?", (job,))
        con.executemany("INSERT INTO file_properties(job,name,value) VALUES(?,?,?)",
                        [(job, name, value) for name, value in properties.items()])
    for name,value in additional.items():
        action = ANNOTATION_ACTIONS.get(name.casefold()) if isinstance(name,str) else None
        if action:
            try:
                access(con,job,action,None,value)
            except ValueError:
                continue


def supports(kind,model):
    if kind==TAG:
        tags=model.get("tags")
        if set(model)-{"tags","replace"} or type(model.get("replace",False)) is not bool:
            return False
        try:
            return tags is None or isinstance(tags,list) and all(isinstance(t,str) and uuid.UUID(t) for t in tags)
        except ValueError:
            return False
    return (set(model)<=({"property","value"} if kind in (SET,MATCHES) else {"property"}) and
            all(v is None or isinstance(v,str) for v in model.values()))


def string_matches(expression, value, *, log=None):
    expression = expression.strip()
    value = (value or "").strip()
    negate = expression.startswith("!")
    if negate:
        expression = expression[1:]
    pattern, subject = expression.lower(), value.lower()
    relation = " contains "
    log_test = False
    if pattern in subject:
        matched = True
    elif pattern.startswith("*") and pattern.endswith("*"):
        if pattern == "*":
            raise ValueError("A wildcard substring requires two delimiters")
        matched = pattern[1:-1] in subject
    elif pattern.endswith("*"):
        matched = subject.startswith(pattern[:-1])
        relation = " starts with "
    elif pattern.startswith("*"):
        matched = subject.endswith(pattern[1:])
        relation = " ends with "
    elif pattern.startswith("="):
        matched = subject == pattern[1:]
        relation = " equals"
    else:
        aliases = {"true": "1", "false": "0", "1": "true", "0": "false"}
        matched = aliases.get(pattern) == value
        if matched:
            if log is not None:
                log("Info: Boolean match found")
            return not negate
        if len(pattern) > 2 and pattern.startswith("/") and pattern.endswith("/"):
            try:
                matched = re.search(expression[1:-1], value, re.IGNORECASE) is not None
                log_test = True
            except re.error:
                matched = False
            relation = " matches pattern "
            expression = expression[1:-1]
    if (matched or log_test) and log is not None:
        suffix = " (negated)" if negate else ""
        log(f"Info: Match found: '{value}'{relation}'{expression}'{suffix}")
    return matched != negate


def evaluate(kind,model,variables):
    if kind==TAG:
        store=variables.get(ACCESS)
        if store:
            store("replace-tags" if model.get("replace") else "append-tags",None,model.get("tags") or [])
        return 1
    name=expand(model.get("property") or "",variables)
    if not name:
        raise ValueError("No property set")
    store=variables.get(ACCESS)
    if store is None:
        raise ValueError("File properties require a queued file record")
    if kind==SET:
        store("set",name,expand(model.get("value") or "",variables) or None)
        return 1
    value = store("get",name,None)
    if kind == MATCHES:
        expected = expand(model.get("value") or "",variables)
        return 1 if string_matches(expected,value) else 2
    return 1 if (value or "").strip() else 2
