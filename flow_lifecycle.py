"""Retain deleted processing flows and reserve their identities for recovery."""
import json
import sqlite3
from uuid import uuid4

import interchange


class Conflict(ValueError):
    pass


TYPE_LINKS_TABLE = "flow_type_links"
TYPE_LINKS_SCHEMA = "CREATE TABLE flow_type_links(flow INTEGER PRIMARY KEY,uid TEXT NOT NULL UNIQUE)"
CREATION_ORDER_TABLE = "flow_creation_order"
CREATION_ORDER_SCHEMA = """CREATE TABLE flow_creation_order(
    id INTEGER PRIMARY KEY AUTOINCREMENT,kind INTEGER NOT NULL,flow INTEGER NOT NULL,UNIQUE(kind,flow))"""
CREATION_ORDER_TRIGGERS = {}
for _table, _kind in (("flows", 0), ("failure_flows", 1)):
    CREATION_ORDER_TRIGGERS["remember_" + _table + "_creation"] = (_table, f"""
        CREATE TRIGGER remember_{_table}_creation AFTER INSERT ON {_table} BEGIN
            INSERT INTO flow_creation_order(kind,flow) VALUES({_kind},NEW.id);
        END""".strip())
    CREATION_ORDER_TRIGGERS["forget_" + _table + "_creation"] = (_table, f"""
        CREATE TRIGGER forget_{_table}_creation AFTER DELETE ON {_table} BEGIN
            DELETE FROM flow_creation_order WHERE kind={_kind} AND flow=OLD.id;
        END""".strip())


def setup(con):
    con.execute("""CREATE TABLE IF NOT EXISTS deleted_flows(
        id INTEGER PRIMARY KEY,name TEXT NOT NULL,steps TEXT NOT NULL,publication TEXT,audit_uid TEXT,
        deleted TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    setup_type_links(con)
    if isinstance(con, sqlite3.Connection) and con.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='flows'").fetchone():
        setup_creation_order(con, "flows")


def setup_type_links(con):
    con.execute(TYPE_LINKS_SCHEMA.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))


def setup_creation_order(con, table):
    con.execute(CREATION_ORDER_SCHEMA.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))
    for target, ddl in CREATION_ORDER_TRIGGERS.values():
        if target == table:
            con.execute(ddl.replace("CREATE TRIGGER ", "CREATE TRIGGER IF NOT EXISTS ", 1))


def backfill_creation_order(con):
    rows = con.execute("""SELECT 0,f.id,f.steps FROM flows f
        LEFT JOIN flow_creation_order o ON o.kind=0 AND o.flow=f.id WHERE o.id IS NULL
        UNION ALL
        SELECT 1,f.id,COALESCE(w.document,i.document) FROM failure_flows f
        LEFT JOIN failure_working_documents w ON w.handler=f.id
        LEFT JOIN native_failure_imports i ON i.handler=f.id
        LEFT JOIN flow_creation_order o ON o.kind=1 AND o.flow=f.id WHERE o.id IS NULL""").fetchall()
    def sort_key(row):
        kind, key, encoded = row
        saved = json.loads(encoded) if encoded else None
        doc = (saved if kind else saved.get("blueprint")) if isinstance(saved,dict) else None
        created = doc.get("DateCreated") if isinstance(doc,dict) else None
        return (created if isinstance(created,str) else "", kind, key)
    for kind, key, _ in sorted(rows,key=sort_key):
        con.execute("INSERT INTO flow_creation_order(kind,flow) VALUES(?,?)", (kind,key))


def creation_order(con, key, failure):
    return con.execute("SELECT id FROM flow_creation_order WHERE kind=? AND flow=?", (int(failure),key)).fetchone()[0]


def inherit_creation_order(con, key, failure, order):
    con.execute("UPDATE flow_creation_order SET id=? WHERE kind=? AND flow=?", (order,int(failure),key))


NEXT_ID = """SELECT COALESCE(MAX(id),0)+1 FROM (
    SELECT MAX(id) AS id FROM flows UNION ALL SELECT MAX(id) FROM deleted_flows
    UNION ALL SELECT MAX(flow) FROM flow_type_links) AS reserved"""


def create(con,name,steps,*,reserved=None):
    if not con.in_transaction:
        con.execute("BEGIN IMMEDIATE")
    setup(con)
    # Library assignments, pinned subflows and revision histories reference the integer ID.
    key = reserved if reserved is not None else con.execute(NEXT_ID).fetchone()[0]
    return con.execute("INSERT INTO flows(id,name,steps) VALUES(?,?,?) RETURNING id",(key,name,steps)).fetchone()[0]


def linked_id(con,uid):
    row = con.execute("SELECT flow FROM flow_type_links WHERE uid=?", (uid,)).fetchone()
    return row[0] if row else None



def failure_reference(con, *, uid=None, flow=None):
    """Return the current failure handler for a library's saved workflow identity."""
    if flow is not None:
        row = con.execute("SELECT uid FROM flow_type_links WHERE flow=?", (flow,)).fetchone()
        if row is None:
            return None
        uid, = row
    if uid is None:
        return None
    return con.execute("""SELECT ?, f.id, f.name, f.steps FROM failure_flows f
        JOIN failure_export_ids e ON e.handler=f.id
        LEFT JOIN native_failure_imports i ON i.handler=f.id
        WHERE COALESCE(REPLACE(i.uid,'-',''),e.uid)=REPLACE(?,'-','')""", (uid,uid)).fetchone()


def reserve_type_change(con,uid,flow=None):
    key = linked_id(con,uid)
    if key is None:
        key = con.execute(NEXT_ID).fetchone()[0] if flow is None else flow
        con.execute("INSERT INTO flow_type_links(flow,uid) VALUES(?,?)", (key,uid))
    elif flow is not None and key != flow:
        raise Conflict("Another saved flow uses that workflow UUID.")
    return key


def record_revision(con,key,name,steps):
    con.execute("INSERT INTO revisions SELECT ?,COALESCE(MAX(revision),0)+1,?,? FROM revisions WHERE flow=?",
                (key, name, steps, key))


def update(con, key, name, steps, version=None):
    if not con.in_transaction:
        con.execute("BEGIN IMMEDIATE")
    old = con.execute("SELECT name,steps FROM flows WHERE id=?", (key,)).fetchone()
    if not old:
        raise ValueError("Unknown flow")
    count = con.execute("SELECT count(*) FROM revisions WHERE flow=?", (key,)).fetchone()[0]
    if version is not None and version != count:
        raise ValueError("This flow has a newer revision. Reopen it before saving.")
    record_revision(con,key,*old)
    con.execute("UPDATE flows SET name=?,steps=? WHERE id=?", (name, steps, key))


def deleted(con):
    return [dict(id=key,name=name,deleted=stamp) for key,name,stamp in
            con.execute("SELECT id,name,deleted FROM deleted_flows ORDER BY deleted DESC,id DESC")]


def duplicate(con,key):
    if not con.in_transaction:
        con.execute("BEGIN IMMEDIATE")
    row=con.execute("SELECT name,steps FROM flows WHERE id=?",(key,)).fetchone()
    if not row:
        raise Conflict("This flow is no longer available.")
    base,encoded=row
    number=2
    while True:
        suffix=f" ({number})"
        name=base[:200-len(suffix)]+suffix
        if not con.execute("SELECT 1 FROM flows WHERE name COLLATE NOCASE=?",(name,)).fetchone():
            break
        number+=1
    steps=json.loads(encoded)
    doc=steps.get("blueprint") if isinstance(steps,dict) else None
    if doc:
        doc.update(Name=name,Uid=str(uuid4()))
        parts=doc.get("steps") or []
        ids={part["Uid"]:str(uuid4()) for part in parts if isinstance(part,dict) and isinstance(part.get("Uid"),str)}
        for part in parts:
            if not isinstance(part,dict) or not isinstance(part.get("Uid"),str):
                continue
            part["Uid"]=ids[part["Uid"]]
            outputs=part.get("links")
            links=list(outputs) if isinstance(outputs,list) else []
            if part.get("error_link"):
                links.append(part["error_link"])
            for link in links:
                if isinstance(link,dict) and isinstance(link.get("target"),str) and link["target"] in ids:
                    link["target"]=ids[link["target"]]
        properties=doc.get("Properties")
        fields=properties.get("Fields") if isinstance(properties,dict) else None
        for field in fields if isinstance(fields,list) else []:
            path=field.get("FlowElementField") if isinstance(field,dict) else None
            if isinstance(path,str):
                prefix,dot,prop=path.partition(".")
                if dot and prefix in ids:
                    field["FlowElementField"]=ids[prefix]+dot+prop
        steps=interchange.from_native(doc)["steps"]
    return create(con,name,json.dumps(steps))


def used_ids(con,flows,*,include_native_subflows=True):
    used={key for (key,) in con.execute("SELECT DISTINCT flow_id FROM libraries")}
    referenced_uids=set()
    for flow in flows:
        steps=flow["steps"]
        if not isinstance(steps,dict):
            continue
        doc=steps.get("blueprint") or {}
        parts=doc.get("steps") if doc else steps.get("nodes")
        for part in parts or []:
            if not isinstance(part,dict):
                continue
            if not doc and type(part.get("subflow")) is int:
                used.add(part["subflow"])
            kind=part.get("element" if doc else "native")
            uid=interchange.subflow_reference(kind) if include_native_subflows else None
            if kind in (interchange.GOTO_FLOW,interchange.FOLDER_ITERATOR,interchange.LIST_ITERATOR):
                model=part.get("settings" if doc else "model")
                ref=model.get(interchange.target_setting(kind)) if isinstance(model,dict) else None
                key=interchange.flow_uid_key(ref)
                uid=ref[key] if key else None
            if isinstance(uid,str):
                referenced_uids.add(uid.lower())
    for flow in flows:
        steps=flow["steps"]
        if isinstance(steps,dict) and str((steps.get("blueprint") or {}).get("Uid","")).lower() in referenced_uids:
            used.add(flow["id"])
    return used


def remove(con,key,version,*,allow_native_subflow_references=False):
    if not con.in_transaction:
        con.execute("BEGIN IMMEDIATE")
    row=con.execute("SELECT name,steps FROM flows WHERE id=?",(key,)).fetchone()
    if row is None:
        raise Conflict("This flow is no longer available.")
    count=con.execute("SELECT count(*) FROM revisions WHERE flow=?",(key,)).fetchone()[0]
    if version != count:
        raise Conflict("The flow has changed. Reopen it before deleting.")
    flows=[dict(id=i,steps=json.loads(steps)) for i,steps in con.execute("SELECT id,steps FROM flows")]
    if key in used_ids(con,flows,include_native_subflows=not allow_native_subflow_references):
        raise Conflict("You cannot delete a flow that is in use.")
    publication=con.execute("SELECT uid,extensions,max_bytes,preview_mode FROM drop_flows WHERE flow=?",(key,)).fetchone()
    con.execute("INSERT INTO audit_objects VALUES('Flow',?,?) ON CONFLICT DO NOTHING",(str(key),uuid4().hex))
    uid=con.execute("SELECT uid FROM audit_objects WHERE kind='Flow' AND object_key=?",(str(key),)).fetchone()[0]
    con.execute("""INSERT INTO deleted_flows(id,name,steps,publication,audit_uid) VALUES(?,?,?,?,?)""",
                (key,*row,json.dumps(list(publication)) if publication else None,uid))
    con.execute("DELETE FROM flows WHERE id=?",(key,))


def recover(con,key):
    con.execute("BEGIN IMMEDIATE")
    saved=con.execute("SELECT name,steps,publication,audit_uid FROM deleted_flows WHERE id=?",(key,)).fetchone()
    if not saved:
        raise Conflict("This flow is no longer in deleted flows.")
    name,steps,publication,audit_uid=saved
    if con.execute("SELECT 1 FROM flows WHERE id=?",(key,)).fetchone():
        raise Conflict("Another flow is using this identifier.")
    definition=json.loads(steps)
    uid=definition.get("blueprint",{}).get("Uid") if isinstance(definition,dict) else None
    if uid and con.execute("""SELECT 1 FROM flows WHERE lower(json_extract(steps,'$.blueprint.Uid'))=lower(?)""",(uid,)).fetchone():
        raise Conflict("Another flow is using this Hellfiles identifier.")
    if audit_uid:
        con.execute("INSERT OR IGNORE INTO audit_objects VALUES('Flow',?,?)",(str(key),audit_uid))
    con.execute("INSERT INTO flows(id,name,steps) VALUES(?,?,?)",(key,name,steps))
    if publication:
        con.execute("INSERT INTO drop_flows(flow,uid,extensions,max_bytes,preview_mode) VALUES(?,?,?,?,?)",
                    (key,*json.loads(publication)))
    con.execute("DELETE FROM deleted_flows WHERE id=?",(key,))
