"""Transactional, redacted change history for editable desk objects."""
import hashlib
from datetime import datetime
import json
import re
import uuid
from urllib.parse import parse_qs,urlsplit

# Values are visible only for known, typed settings; arbitrary text is opaque.
PRIVATE="[redacted]"
ARCHIVED_DETAILS="archivedAudit"
BOOL="bool"
INT="int"
TABLES={
    "flows":("Flow",{"name":None,"steps":None}),
    "libraries":("Library",{"name":None,"path":None,"flow_id":INT,"enabled":BOOL,"options":"library","library_priority":INT,"revision":INT}),
    "webhooks":("Webhook",{"name":None,"route":None,"config":"webhook","secret":None}),
    "system_tasks":("Task",{"name":None,"enabled":BOOL,"trigger":{"Schedule","File added","File processing","File processed","File process success","File process failure",
                                                               "Server update available","Server updating"},
                            "action":{"Pause queue","Resume queue","Rescan library","Run script"},"library":INT,"schedule":None,
                            "script":None,"library_filter":None}),
    "settings":("Processing settings",{"paused":BOOL,"runners":INT,"paused_until":None,"scan_when_paused":BOOL}),
    "report_schedules":("Scheduled report",{"name":None,"recipient":None,"recipients":None,"enabled":BOOL,"agent":None,"filters":None,"frequency":{"daily","weekly","monthly"},
                        "day":INT,"hour":INT,"minute":INT,"direction":{"input","output","both"},
                        "report_type":{"processing-summary","library-savings","codecs","languages","files","flow-element-execution","files-processed","optimized-files","optimize-summary","detected-file-types"}}),
    "public_api_settings":("API settings",{"enabled":BOOL,"token":None}),
    "smtp_config":("Email settings",{"config":"smtp"}),
    "media_connections":("Media connection",{"config":"media"}),
    "failure_flows":("Failure flow",{"name":None,"steps":None,"is_default":BOOL}),
}
ROUTES={"/flows":["flows"],"/libraries":["libraries","flows"],"/webhooks":["webhooks"],"/tasks":["system_tasks"],"/api/tasks":["system_tasks"],
        "/report-schedules":["report_schedules"],"/smtp-settings":["smtp_config"],"/api-settings":["public_api_settings"],"/media-connections":["media_connections"],"/settings":["settings"],"/failures":["failure_flows"],"/repository":["flows"]}
LIB_FIELDS={"recursive":BOOL,"exclude_hidden":BOOL,"interval":INT,"settle":INT,"min_size":INT,"max_size":INT,
            "preserve_path":BOOL,"collision":{"skip","unique"},"output_mode":{"existing","replace","new_location"},
            "completion":{"keep","delete_file","delete_folder"},"unprocessed":{"leave","move"}}
SMTP_FIELDS={"HOST":None,"PORT":None,"USERNAME":None,"PASSWORD":None,"FROM":None,"FROM_NAME":None,
             "SECURITY":{"plain","tls","auto","starttls"}}
MEDIA_FIELDS={"server_url":None,"access_token":None,"mapping":None,"user":None,"ignore_certificate_errors":BOOL}
HOOK_FIELDS={"enabled":BOOL,"method":{"GET","POST","PUT","DELETE"},"mode":{"None","Text","JSON"},
             "auth":{"None","Token","Signature"},"algorithm":{"SHA-1","SHA-256","SHA-512"}}
LEGACY={"sign in":"Signed in","OIDC sign in":"Signed in (OIDC)","Configure webhook":"Webhook configuration",
        "Upload":"Uploaded file","/upload":"Uploaded file","/flows":"Flow request","/libraries":"Library request",
        "/tasks":"Task request","/webhooks":"Webhook request","/settings":"Processing settings request",
        "/job-action":"Job action","/jobs":"Job submitted","/access-rules":"Access rules changed",
        "/drop-settings":"Submission portal configuration","/repository":"Repository request","/failures":"Failure-flow request"}


def setup(con):
    con.executescript("""
      CREATE TABLE IF NOT EXISTS audit_objects(kind TEXT,object_key TEXT,uid TEXT UNIQUE,PRIMARY KEY(kind,object_key));
      CREATE TABLE IF NOT EXISTS audit_events(id INTEGER PRIMARY KEY AUTOINCREMENT,stamp TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        actor TEXT,actor_type TEXT,ip TEXT,action TEXT NOT NULL,kind TEXT,object_key TEXT,uid TEXT,revision INTEGER,
        changes TEXT NOT NULL DEFAULT '[]',legacy INTEGER UNIQUE);
      CREATE INDEX IF NOT EXISTS audit_object_history ON audit_events(uid,id DESC);
      CREATE INDEX IF NOT EXISTS audit_kind_history ON audit_events(kind,id DESC);
      CREATE INDEX IF NOT EXISTS audit_date_history ON audit_events(stamp DESC,id DESC);
      CREATE TABLE IF NOT EXISTS audit_plugins(object_key TEXT PRIMARY KEY,fingerprint TEXT NOT NULL);
    """)
    cols={r[1] for r in con.execute("PRAGMA table_info(audit_events)")}
    if "parameters" not in cols:con.execute("ALTER TABLE audit_events ADD COLUMN parameters TEXT NOT NULL DEFAULT '{}'")
    # Do not infer object identity from old free-form messages. Map only known
    # action prefixes, without copying their user-supplied arguments.
    cases=" ".join("WHEN {ref}.action='"+key+"' OR {ref}.action LIKE '"+key+" %' THEN '"+label+"'" for key,label in LEGACY.items())
    def safe(ref):
        return "CASE "+cases.format(ref=ref)+" ELSE 'Historical activity' END"
    con.execute("INSERT OR IGNORE INTO audit_events(stamp,actor,action,legacy) SELECT COALESCE(a.stamp,CURRENT_TIMESTAMP),a.user,"+
                safe("a")+",a.rowid FROM audit a WHERE a.rowid>COALESCE((SELECT max(legacy) FROM audit_events),0) ORDER BY a.rowid")
    con.execute("""CREATE TRIGGER IF NOT EXISTS audit_legacy_event AFTER INSERT ON audit BEGIN
                  INSERT INTO audit_events(stamp,actor,action,legacy) VALUES(COALESCE(NEW.stamp,CURRENT_TIMESTAMP),NEW.user,"""+
                safe("NEW")+",NEW.rowid); END")


def visible(value,policy):
    if value is None:return None
    if policy==BOOL and type(value) in (int,bool) and value in (0,1):return bool(value)
    if policy==INT and type(value) is int:return value
    if isinstance(policy,set) and isinstance(value,str) and value in policy:return value
    return PRIVATE


def document_delta(before, after, fields):
    changes = []
    for field, policy in fields.items():
        old, new = (before or {}).get(field), (after or {}).get(field)
        if old == new:
            continue
        change = {"field": field}
        if before is not None:
            change["before"] = visible(old, policy)
        if after is not None:
            change["after"] = visible(new, policy)
        changes.append(change)
    return changes


def delta(table,action,*values):
    changes=[]
    def add(field,old,new,policy):
        if action!="Updated" or old!=new:
            entry={"field":field}
            if action!="Created":entry["before"]=visible(old,policy)
            if action!="Deleted":entry["after"]=visible(new,policy)
            changes.append(entry)
    for i,(field,policy) in enumerate(TABLES[table][1].items()):
        old,new=values[2*i:2*i+2]
        if old==new and action=="Updated":continue
        if policy not in ("library","webhook","media","smtp"):
            add(field,old,new,policy);continue
        try:
            previous=json.loads(old) if old else {}
            current=json.loads(new) if new else {}
            if not isinstance(previous,dict) or not isinstance(current,dict):raise ValueError()
        except (TypeError,ValueError):
            add(field,old,new,None);continue
        allowed={"library":LIB_FIELDS,"webhook":HOOK_FIELDS,"media":MEDIA_FIELDS,"smtp":SMTP_FIELDS}[policy]
        for name in sorted(allowed):
            if name in previous or name in current:
                add(field+"."+name,previous.get(name),current.get(name),allowed[name])
        old_private={k:v for k,v in previous.items() if k not in allowed}
        new_private={k:v for k,v in current.items() if k not in allowed}
        if old_private or new_private:add(field+".other",old_private or None,new_private or None,None)
    return json.dumps(changes,separators=(",",":"))


def watch(con,route,actor,ip,operation=None):
    """Register transaction-local observers on this one authenticated connection."""
    if route not in ROUTES:return
    params={"route":route}
    if isinstance(operation,str) and operation in ("rotate","delete","recover","restore","duplicate","save","rescan","reset","migrate","instantiate","publish","import","enable","disable"):
        params["operation"]=operation
    if (observe := getattr(con, "set_audit_context", None)) is not None:
        observe(dict(actor=actor[0], role=actor[1], ip=ip, params=params, tables=ROUTES[route]))
        return
    con.create_function("hf_audit_delta",-1,delta)
    con.create_function("hf_audit_actor",0,lambda:actor[0])
    con.create_function("hf_audit_role",0,lambda:actor[1])
    con.create_function("hf_audit_ip",0,lambda:ip)
    con.create_function("hf_audit_params",0,lambda:json.dumps(params))
    for table in ROUTES.get(route,[]):
        kind,columns=TABLES[table]
        for verb,action in (("INSERT","Created"),("UPDATE","Updated"),("DELETE","Deleted")):
            ref="OLD" if verb=="DELETE" else "NEW"
            key_column = "service" if table=="media_connections" else "id"
            key=f"CAST({ref}.{key_column} AS TEXT)"
            args=[]
            for column in columns:
                args += ["NULL" if verb=="INSERT" else f'OLD."{column}"',
                         "NULL" if verb=="DELETE" else f'NEW."{column}"']
            change=f"hf_audit_delta('{table}','{action}',"+",".join(args)+")"
            # SQL object UIDs outlive their source rows. When the local DB
            # reuses an integer key, allocate a fresh UID for the next lifetime.
            uid=f"(SELECT uid FROM audit_objects WHERE kind='{kind}' AND object_key={key})"
            revision=f"(SELECT count(*) FROM revisions WHERE flow={ref}.id)" if table=="flows" else "NULL"
            condition=" WHEN "+" OR ".join(f'OLD."{col}" IS NOT NEW."{col}"' for col in columns) if verb=="UPDATE" else ""
            retire=f"DELETE FROM audit_objects WHERE kind='{kind}' AND object_key={key};" if verb=="DELETE" else ""
            con.execute(f"""CREATE TEMP TRIGGER IF NOT EXISTS audit_{table}_{verb} AFTER {verb} ON main.{table}{condition} BEGIN
                INSERT INTO audit_objects SELECT '{kind}',{key},lower(hex(randomblob(16))) WHERE NOT EXISTS(SELECT 1 FROM audit_objects WHERE kind='{kind}' AND object_key={key});
                INSERT INTO audit_events(actor,actor_type,ip,action,kind,object_key,uid,revision,changes,parameters)
                  VALUES(hf_audit_actor(),hf_audit_role(),hf_audit_ip(),'{action}','{kind}',{key},{uid},{revision},{change},hf_audit_params());
                {retire} END""")


def record(con,kind,key,action,changes,actor="system",role="system",ip=None,*,parameters=None,stable_uid=None):
    con.execute("INSERT INTO audit_objects VALUES(?,?,?) ON CONFLICT DO NOTHING", (kind,key,stable_uid or uuid.uuid4().hex))
    uid=con.execute("SELECT uid FROM audit_objects WHERE kind=? AND object_key=?",(kind,key)).fetchone()[0]
    con.execute("INSERT INTO audit_events(actor,actor_type,ip,action,kind,object_key,uid,changes,parameters) VALUES(?,?,?,?,?,?,?,?,?)",
                (actor,role,ip,action,kind,key,uid,json.dumps(changes),json.dumps(parameters or {})))
    if action=="Removed" and stable_uid is None:
        con.execute("DELETE FROM audit_objects WHERE uid=?",(uid,))


def observed(con,kind,key,action,field,actor="system",role="system",ip=None):
    change={"field":field,"before" if action=="Removed" else "after":PRIVATE}
    record(con,kind,key,action,[change],actor,role,ip)


def agent_registered(con, uid, ip):
    record(con,"Agent",uid,"Registered",[{"field":"processing node","after":PRIVATE}],
           "processing node","agent",ip,stable_uid=uid)


def named_key(value):
    return hashlib.sha256(value.encode()).hexdigest()


def observe_plugins(con,catalog):
    known=dict(con.execute("SELECT object_key,fingerprint FROM audit_plugins"))
    for name,spec in catalog.items():
        key=named_key(name)
        fp=hashlib.sha256(json.dumps(spec,separators=(",",":")).encode()).hexdigest()
        if known.pop(key,None)==fp:continue
        exists=con.execute("SELECT 1 FROM audit_plugins WHERE object_key=?",(key,)).fetchone()
        observed(con,"Plugin",key,"Configuration observed" if exists else "Discovered","installed configuration")
        con.execute("""INSERT INTO audit_plugins(object_key,fingerprint) VALUES(?,?)
                       ON CONFLICT(object_key) DO UPDATE SET fingerprint=excluded.fingerprint""", (key, fp))
    for key in known:
        observed(con,"Plugin",key,"Removed","installed configuration")
        con.execute("DELETE FROM audit_plugins WHERE object_key=?",(key,))


def agent_history_filter(con,key,conditions,args):
    try:
        uid=str(uuid.UUID(key))
    except ValueError:
        return False
    keys=[uid, *(named_key(name) for name, in con.execute("SELECT name FROM nodes WHERE uid=?",(uid,)))]
    conditions.append("kind='Agent' AND object_key IN ("+",".join("?" for _ in keys)+")")
    args.extend(keys)
    return True


def query(con,params):
    fields={"type":"kind","actor":"actor","action":"action"}
    conditions=[]; args=[]
    for key,col in fields.items():
        if params.get(key):
            conditions.append(col+"=?");args.append(params[key][0])
    if params.get("uid"):
        uid=params["uid"][0]
        agent=con.execute("SELECT object_key FROM audit_objects WHERE kind='Agent' AND uid=?",(uid,)).fetchone()
        if agent is None or not agent_history_filter(con,agent[0],conditions,args):
            conditions.append("uid=?")
            args.append(uid)
    if params.get("object"):
        kind = params.get("type", [""])[0]
        if kind in ("Media connection", "Script"):
            conditions.append("object_key=?")
            args.append(params["object"][0])
        elif kind!="Agent" or not agent_history_filter(con,params["object"][0],conditions,args):
            conditions.append("uid=(SELECT uid FROM audit_objects WHERE kind=? AND object_key=?)")
            args.extend((kind,params["object"][0]))
    for key,op in (("from",">="),("until","<")):
        if params.get(key):
            v=params[key][0]
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}(?: \d{2}:\d{2}:\d{2})?",v):raise ValueError("Use UTC dates")
            datetime.fromisoformat(v)
            conditions.append("stamp"+op+"?");args.append(v)
    if params.get("before"):
        cursor=int(params["before"][0])
        if not 0<cursor<2**63:raise ValueError("Invalid event cursor")
        anchor = con.execute("SELECT stamp FROM audit_events WHERE id=?", (cursor,)).fetchone()
        if anchor is None:
            conditions.append("id<?")
            args.append(cursor)
        else:
            conditions.append("(stamp<? OR (stamp=? AND id<?))")
            args.extend((anchor[0], anchor[0], cursor))
    where=" WHERE "+" AND ".join(conditions) if conditions else ""
    cur=con.execute("SELECT id,stamp,actor,actor_type,ip,action,kind,object_key,uid,revision FROM audit_events"+where+
                    " ORDER BY stamp DESC,id DESC LIMIT 51",args)
    names=[d[0] for d in cur.description]
    rows=[dict(zip(names,row)) for row in cur]
    return {"events":rows[:50],"next":rows[49]["id"] if len(rows)>50 else None}


def handle(handler,con):
    if handler.actor[1]!="admin":return handler.send_error(403)
    path=urlsplit(handler.path)
    if path.path=="/audit":
        # Backward-compatible three-column feed, using sanitized descriptions.
        return handler.reply([list(r) for r in con.execute("SELECT stamp,actor,action FROM audit_events ORDER BY id DESC LIMIT 500")])
    if path.path=="/audit/events":
        try:return handler.reply(query(con,parse_qs(path.query)))
        except (ValueError,TypeError):return handler.reply({"error":"Invalid audit filter"},code=400)
    if match:=re.fullmatch(r"/audit/events/(\d{1,18})",path.path):
        cur=con.execute("SELECT id,stamp,actor,actor_type,ip,action,kind,object_key,uid,revision,changes,parameters FROM audit_events WHERE id=?",(int(match[1]),))
        row=cur.fetchone()
        if row:
            result=dict(zip([d[0] for d in cur.description],row));result["changes"]=json.loads(result["changes"])
            result["parameters"]=json.loads(result["parameters"])
            archived=result["parameters"].pop(ARCHIVED_DETAILS,None)
            if isinstance(archived,dict):
                for field in ("operator_type","operator_uid","revision_uid","source_row_id"):
                    result[field]=archived.get(field)
                return handler.reply(result)
            role=result["actor_type"]
            sign_in = result["kind"]=="Authentication" and result["action"] in (
                "Signed in","Signed in (OIDC)","Sign-in failed","Sign-in blocked by lockout")
            result["operator_type"]="User" if sign_in or role in ("admin","operator","viewer","forms") else role
            result["operator_uid"]=str(uuid.uuid5(uuid.NAMESPACE_URL,"urn:noctiflux:operator:"+result["actor"])) if role else None
            result["revision_uid"]=str(uuid.uuid5(uuid.NAMESPACE_URL,"urn:noctiflux:revision:"+result["uid"]+":"+str(result["revision"]))) if result["revision"] is not None else None
            return handler.reply(result)
    return handler.send_error(404)
