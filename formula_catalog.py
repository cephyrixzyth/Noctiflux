"""Versioned settings documents for media formulas."""
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID, uuid4



MODEL="Noctiflux.Shared.Models.Formula"
MEDIA={1:"Video",2:"Audio",3:"Image"}


def digest(doc):
    return hashlib.sha256(json.dumps(doc,sort_keys=True,separators=(",",":")).encode()).hexdigest()


def setup(con):
    con.execute("SAVEPOINT formula_setup")
    existed=con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='formulas'").fetchone()
    con.execute("""CREATE TABLE IF NOT EXISTS formulas(uid TEXT PRIMARY KEY,name TEXT NOT NULL,
                document TEXT NOT NULL,baseline TEXT NOT NULL)""")
    if not existed:
        for doc in json.loads(Path(__file__).with_name("formula_defaults.json").read_text()):
            store_import(con,doc)
    con.execute("RELEASE formula_setup")


def validate(doc):
    if not isinstance(doc,dict) or doc.get("MediaType") not in MEDIA.values() or not isinstance(doc.get("Data"),dict):
        raise ValueError("Choose a Noctiflux audio, image or video formula")
    if not isinstance(doc.get("Name"),str) or not 1<=len(doc["Name"].strip())<=200:
        raise ValueError("Enter a formula name of 1 to 200 characters")
    try:
        return str(UUID(doc["Uid"]))
    except (ValueError,AttributeError,TypeError,KeyError):
        raise ValueError("The formula needs a valid Uid") from None


class Conflict(ValueError):
    pass


def store_import(con,doc):
    uid=validate(doc)
    row=con.execute("SELECT document,baseline FROM formulas WHERE uid=?",(uid,)).fetchone()
    incoming=digest(doc)
    if row:
        saved=digest(json.loads(row[0]))
        if incoming==saved and incoming!=row[1]:
            con.execute("UPDATE formulas SET baseline=? WHERE uid=?",(incoming,uid))
        if incoming in (saved,row[1]):
            return "unchanged"
        if saved!=row[1]:
            return "local edits; default update deferred"
    con.execute("""INSERT INTO formulas VALUES(?,?,?,?) ON CONFLICT(uid) DO UPDATE SET
        name=excluded.name,document=excluded.document,baseline=excluded.baseline""",(uid,doc["Name"],json.dumps(doc),incoming))
    return "formula"


def mutate(con,obj):
    con.execute("BEGIN IMMEDIATE")
    action=obj.get("action")
    if action=="import":
        status=store_import(con,obj.get("document"))
        if status=="local edits; default update deferred":
            raise Conflict("This formula has local edits.")
        return {"result":status}
    uid=obj["uid"]
    row=con.execute("SELECT document FROM formulas WHERE uid=?",(uid,)).fetchone()
    if not row:
        raise Conflict("This formula is no longer available.")
    doc=json.loads(row[0])
    if obj.get("version")!=digest(doc):
        raise Conflict("This formula has changed. Reopen it before saving.")
    now=datetime.now(timezone.utc).replace(tzinfo=None,microsecond=0).isoformat()
    if action=="duplicate":
        name=doc["Name"]
        n=2
        while True:
            suffix=f" ({n})"
            candidate=name[:200-len(suffix)]+suffix
            if not con.execute("SELECT 1 FROM formulas WHERE name=? COLLATE NOCASE",(candidate,)).fetchone():
                break
            n+=1
        doc.update(Name=candidate,Uid=str(uuid4()),DateCreated=now,DateModified=now)
        store_import(con,doc)
        return {"uid":doc["Uid"]}
    if action=="delete":
        has_libraries=con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='libraries'").fetchone()
        if has_libraries and con.execute("SELECT 1 FROM libraries WHERE json_extract(options,'$.formula')=?",(uid,)).fetchone():
            raise Conflict("This formula is assigned to a watched library.")
        con.execute("DELETE FROM formulas WHERE uid=?",(uid,))
    elif action=="save":
        updated=obj["document"]
        if validate(updated)!=uid:
            raise ValueError("Editing a formula must preserve its Uid")
        if updated!=doc:
            updated["DateModified"]=now
            con.execute("UPDATE formulas SET name=?,document=? WHERE uid=?",(updated["Name"],json.dumps(updated),uid))
    else:
        raise ValueError("Unknown formula action")
    return {"uid":uid}


def snapshot(con):
    from server_formulas import server_ready
    result=[]
    for uid,raw in con.execute("SELECT uid,document FROM formulas ORDER BY name COLLATE NOCASE,uid"):
        doc=json.loads(raw)
        result.append(dict(uid=uid,serverReady=server_ready(doc),name=doc["Name"],media=doc["MediaType"],description=doc.get("Description",""),version=digest(doc)))
    return result
