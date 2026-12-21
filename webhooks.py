"""Inbound local webhooks backed by isolated, resource-limited QuickJS workers."""
import base64
from contextlib import closing
from email.parser import BytesParser
from email.policy import default
from functools import partial
import hmac
import ipaddress
import json
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import threading
import time
from urllib.parse import parse_qsl, unquote, urlsplit

import credential_store
import webhook_files
import webhook_http
import webhook_mutations
import webhook_streams

METHODS=("GET","POST","PUT","DELETE")
MODES=("None","Text","JSON")
AUTH=("Token","Signature","None")
ALGS={"SHA-1":"sha1","SHA-256":"sha256","SHA-512":"sha512"}
TOKEN=re.compile(r"[A-Za-z0-9!#$%&'*+.^_`|~-]+")
ROUTE = re.compile(r"[a-zA-Z0-9.\-+_]{1,100}")
PREFIX = "/webhook/"
ENGINE=Path(__file__).with_name("webhook_engine.mjs")
BLOCK_HEADERS={"content-type","content-length","set-cookie","connection","keep-alive","transfer-encoding",
               "upgrade","proxy-authenticate","proxy-authorization","trailer","te","content-encoding",
               "content-security-policy","x-content-type-options","cache-control","referrer-policy"}
BODY_LIMIT=1024*1024
FENRUS_SLUG = "fenrus"
FENRUS_ROUTE = PREFIX + FENRUS_SLUG
FENRUS_SETTINGS = "dashboard"
FENRUS_TABLE = "fenrus_settings"
FENRUS_SCHEMA = f"CREATE TABLE {FENRUS_TABLE}(name TEXT PRIMARY KEY, document TEXT NOT NULL)"


def setup(con):
    con.executescript("""
        CREATE TABLE IF NOT EXISTS webhooks(
          id INTEGER PRIMARY KEY, route TEXT NOT NULL UNIQUE COLLATE NOCASE,
          name TEXT NOT NULL, config TEXT NOT NULL, secret TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS webhook_runs(
          id INTEGER PRIMARY KEY, hook INTEGER NOT NULL, started REAL NOT NULL, finished REAL,
          status INTEGER, request TEXT NOT NULL, result TEXT, logs TEXT);
        CREATE INDEX IF NOT EXISTS hook_runs ON webhook_runs(hook,id);
        CREATE TABLE IF NOT EXISTS webhook_calls(hook INTEGER,time REAL NOT NULL);
        CREATE INDEX IF NOT EXISTS hook_calls ON webhook_calls(hook,time);
        CREATE TABLE IF NOT EXISTS webhook_failures(ip TEXT,time REAL NOT NULL);
        CREATE INDEX IF NOT EXISTS hook_failures ON webhook_failures(ip,time);
        CREATE TABLE IF NOT EXISTS webhook_bans(ip TEXT PRIMARY KEY,until REAL);
    """)
    setup_fenrus(con)
    con.execute("""UPDATE webhook_runs SET finished=?,status=500,result='Server restarted',logs='[]'
                 WHERE finished IS NULL""",(time.time(),))
    setup_import_fields(con)


def setup_fenrus(con):
    con.execute(FENRUS_SCHEMA.replace("CREATE TABLE", "CREATE TABLE IF NOT EXISTS", 1))


def setup_import_fields(con):
    if not any(row[1]=="source_uid" for row in con.execute("PRAGMA table_info(webhooks)")):
        con.execute("ALTER TABLE webhooks ADD COLUMN source_uid TEXT")
    con.execute("CREATE UNIQUE INDEX IF NOT EXISTS webhook_source_uid ON webhooks(source_uid)")


def reset_call_window(con):
    con.execute("DELETE FROM webhook_calls")


def retain_runs(con,key):
    con.execute("""DELETE FROM webhook_runs WHERE hook=? AND finished IS NOT NULL AND id NOT IN (
        SELECT id FROM (
            SELECT id FROM webhook_runs WHERE hook=? ORDER BY started DESC,id DESC LIMIT 20
        ) AS retained_runs
    )""",(key,key))


def parse_ip(rule):
    if not isinstance(rule,str) or not rule or len(rule)>100:
        raise ValueError("Invalid IP restriction")
    if rule=="localhost":return ("local",None)
    if "*" in rule:
        octets=rule.split(".")
        if len(octets)!=4 or any(x!="*" and (not x.isascii() or not x.isdigit() or int(x)>255) for x in octets):
            raise ValueError("Invalid wildcard IPv4 address")
        return ("wild",octets)
    if "-" in rule:
        first,last=map(ipaddress.ip_address,rule.split("-",1))
        if first.version!=last.version or first>last:raise ValueError("Invalid address range")
        return ("range",(first,last))
    return ("network",ipaddress.ip_network(rule,strict=False))


def allowed_ip(value,rules):
    ip=ipaddress.ip_address(value)
    for rule in rules:
        kind,arg=parse_ip(rule)
        if kind=="local" and ip.is_loopback:return True
        if kind=="network" and ip.version==arg.version and ip in arg:return True
        if kind=="range" and ip.version==arg[0].version and arg[0]<=ip<=arg[1]:return True
        if kind=="wild" and ip.version==4 and all(x=="*" or int(x)==int(y) for x,y in zip(arg,str(ip).split("."))):
            return True
    return not rules


def snapshot(con,include_admin=False):
    if not include_admin:return []
    result=[]
    for key,route,name,cfg in con.execute("SELECT id,route,name,config FROM webhooks ORDER BY name,id"):
        result.append(dict(id=key,route=route,name=name,**json.loads(cfg),runs=[
            dict(id=r[0],started=r[1],finished=r[2],status=r[3],importedSuccess=r[4])
            for r in con.execute("""SELECT id,started,finished,status,json_extract(request,'$.ImportedSuccess')
                FROM webhook_runs WHERE hook=? ORDER BY started DESC,id DESC LIMIT 20""",(key,))]))
    return result


def save(con,obj):
    key=obj.get("id")
    if not con.in_transaction:con.execute("BEGIN IMMEDIATE")
    existing=con.execute("SELECT config FROM webhooks WHERE id=?",(key,)).fetchone() if type(key)==int else None
    if key is not None and existing is None:
        raise ValueError("Unknown webhook")
    action=obj.get("action","save")
    if action=="history":
        row=con.execute("SELECT request,result,logs FROM webhook_runs WHERE hook=? AND id=?",(key,obj["run"])).fetchone()
        if not row:raise ValueError("Unknown webhook run")
        return dict(request=json.loads(row[0]),result=row[1],logs=json.loads(row[2] or "[]"))
    if action=="delete" and key is not None:
        if con.execute("SELECT 1 FROM webhook_runs WHERE hook=? AND finished IS NULL",(key,)).fetchone():
            raise ValueError("Wait for active runs before deleting this webhook")
        for table in ("webhook_runs","webhook_calls"):con.execute(f"DELETE FROM {table} WHERE hook=?",(key,))
        con.execute("DELETE FROM webhooks WHERE id=?",(key,))
        return dict(ok=True)
    if action=="rotate" and key is not None:
        credential=secrets.token_urlsafe(32)
        con.execute("UPDATE webhooks SET secret=? WHERE id=?",(credential,key))
        return dict(credential=credential)
    if action!="save":raise ValueError("Unknown webhook action")
    route=obj.get("route","")
    if not isinstance(route,str) or not ROUTE.fullmatch(route) or route.lower() in (".","..",FENRUS_SLUG):
        raise ValueError("Invalid or reserved webhook route")
    name=obj.get("name","")
    if not isinstance(name,str) or not 1<=len(name.strip())<=200:raise ValueError("Enter a webhook name")
    cfg={k:obj.get(k,d) for k,d in dict(enabled=True,description="",help="",method="POST",mode="None",auth="Token",
             algorithm="SHA-256",signatureHeader="X-Signature",timeout=30,ips=[],code="").items()}
    if cfg["method"] not in METHODS or cfg["mode"] not in MODES or cfg["auth"] not in AUTH or cfg["algorithm"] not in ALGS:
        raise ValueError("Select a supported method, response and authentication scheme")
    if type(cfg["timeout"])!=int or not 1<=cfg["timeout"]<=300 or type(cfg["enabled"])!=bool:
        raise ValueError("Timeout must be 1 to 300 seconds")
    if not isinstance(cfg["signatureHeader"],str) or not TOKEN.fullmatch(cfg["signatureHeader"]) or len(cfg["signatureHeader"])>80:
        raise ValueError("Invalid signature header")
    if not isinstance(cfg["ips"],list) or len(cfg["ips"])>100:raise ValueError("Too many IP restrictions")
    for ip in cfg["ips"]:parse_ip(ip)
    saved = json.loads(existing[0]) if existing else {}
    if saved.get("repositoryUid"):
        cfg["repositoryUid"] = saved["repositoryUid"]
    saved_origins=saved.get("httpOrigins",[])
    outbound=webhook_http.origins(obj.get("httpOrigins",saved_origins))
    if outbound:
        cfg["httpOrigins"]=outbound
    if any(not isinstance(cfg[k],str) or len(cfg[k])>65536 for k in ("help","description","code")):
        raise ValueError("Invalid webhook text")
    if con.execute("SELECT id FROM webhooks WHERE route COLLATE NOCASE=? AND id<>?",(route.lower(),key or -1)).fetchone():
        raise ValueError("That route already exists")
    if key is None:
        credential=secrets.token_urlsafe(32)
        key, = con.execute("INSERT INTO webhooks(route,name,config,secret) VALUES(?,?,?,?) RETURNING id",
                           (route,name.strip(),json.dumps(cfg),credential)).fetchone()
        return dict(id=key,credential=credential) if cfg["auth"]!="None" else dict(id=key)
    con.execute("UPDATE webhooks SET route=?,name=?,config=? WHERE id=?",(route,name.strip(),json.dumps(cfg),key))
    return dict(id=key)


def fail_ip(con,ip,now):
    con.execute("DELETE FROM webhook_failures WHERE time<=?",(now-600,))
    con.execute("INSERT INTO webhook_failures VALUES(?,?)",(ip,now))
    if con.execute("SELECT count(*) FROM webhook_failures WHERE ip=?",(ip,)).fetchone()[0]>=10:
        con.execute("""INSERT INTO webhook_bans(ip,until) VALUES(?,?)
                    ON CONFLICT(ip) DO UPDATE SET until=excluded.until""",(ip,now+900))
        con.execute("DELETE FROM webhook_failures WHERE ip=?",(ip,))


def fenrus_configuration(con):
    row = con.execute("SELECT document FROM fenrus_settings WHERE name=?", (FENRUS_SETTINGS,)).fetchone()
    return json.loads(row[0]) if row else {"enabled": False, "access_token": ""}


def fenrus_settings(con, *, show_token=False):
    config = fenrus_configuration(con)
    result = {"enabled": config["enabled"], "hasToken": bool(config["access_token"]), "route": FENRUS_ROUTE}
    if show_token and result["hasToken"]:
        result["token"] = credential_store.load(con, "fenrus_settings", FENRUS_SETTINGS)["access_token"]
    return result


def configure_fenrus(con, options):
    if options.keys() - {"enabled", "rotate", "token"}:
        raise ValueError("Unknown Fenrus setting")
    previous = credential_store.load(con, "fenrus_settings", FENRUS_SETTINGS) or {"enabled": False, "access_token": ""}
    enabled = options.get("enabled", previous["enabled"])
    rotate = options.get("rotate", False)
    token = options.get("token", "")
    if type(enabled) is not bool or type(rotate) is not bool:
        raise ValueError("Choose whether to enable the dashboard or rotate its token")
    if not isinstance(token, str) or len(token) > 512 or any(not 33 <= ord(char) <= 126 for char in token):
        raise ValueError("Enter up to 512 printable ASCII characters without spaces")
    if rotate and token:
        raise ValueError("Choose a generated token or enter an existing one")
    generated = rotate or (enabled and not (token or previous["access_token"]))
    if generated:
        token = secrets.token_hex(16)
    credential_store.save(con, "fenrus_settings", FENRUS_SETTINGS,
                          {"enabled": enabled, "access_token": token or previous["access_token"]})
    result = fenrus_settings(con)
    if generated:
        result["token"] = token
    return result


def handles(path):
    return path[:len(PREFIX)].lower() == PREFIX


def fenrus_token(headers, query):
    header = ",".join(headers.get_all("X-Webhook-Token", ()))
    if header.strip():
        return header
    query_token = ",".join(value for name, value in parse_qsl(query, keep_blank_values=True, max_num_fields=1024)
                           if name.casefold() == "token")
    if query_token.strip():
        return query_token
    scheme, _, token = headers.get("Authorization", "").partition(" ")
    return token.strip() if scheme.casefold() == "bearer" else ""


def fenrus_admit(con, handler, query, ip, now):
    config = fenrus_configuration(con)
    if not config["enabled"]:
        fail_ip(con, ip, now)
        return 404
    if handler.command != "GET":
        return 405
    try:
        supplied = fenrus_token(handler.headers, query)
    except ValueError:
        supplied = ""
    token = credential_store.load(con, "fenrus_settings", FENRUS_SETTINGS)["access_token"]
    if not token or not hmac.compare_digest(token.encode(), supplied.encode()):
        fail_ip(con, ip, now)
        return 401
    return 200


def fenrus_dashboard(con, data):
    from maintenance import VERSION, components, observe
    from public_files import prepare_queries, signed_status_counts
    from public_statistics import storage

    prepare_queries(con, data, named_rows=False)
    with con:
        con.execute("BEGIN")
        counts = {row["Status"]: row["Count"] for row in signed_status_counts(con)}
        libraries = [{"Library": row["library"], "TotalFiles": row["totalFiles"],
                      "FinalSize": row["finalSize"], "OriginalSize": row["originalSize"]} for row in storage(con)]
    latest, _, _ = observe(con)
    return {"Processing": counts.get(2, 0), "Failed": counts.get(4, 0), "Disabled": counts.get(-2, 0),
            "OutOfSchedule": counts.get(-1, 0), "Processed": counts.get(1, 0), "Unprocessed": counts.get(0, 0),
            "UpdateAvailable": bool(latest and components(latest) > components(VERSION)), "Libraries": libraries}


def authenticate(cfg,key,headers,query,raw):
    if cfg["auth"]=="None":return True
    if cfg["auth"]=="Token":
        bearer=headers.get("Authorization","").split()
        candidates=[v for k,v in query if k.lower()=="token"]+[headers.get("X-Webhook-Token","")]
        if len(bearer)==2 and bearer[0].lower()=="bearer":candidates.append(bearer[1])
        return any(hmac.compare_digest(key.encode(),v.encode()) for v in candidates)
    alg=ALGS[cfg["algorithm"]]
    value=headers.get(cfg["signatureHeader"],"").strip()
    if value.lower().startswith(alg+"="):value=value[len(alg)+1:]
    digest=hmac.digest(key.encode(),raw,alg)
    return (hmac.compare_digest(value.lower().encode(),digest.hex().encode()) or
            hmac.compare_digest(value.encode(),base64.b64encode(digest)))


def request_fields(pairs, *, query=False):
    groups = {}
    names = {}
    for name, value in pairs:
        key = name.lower()
        values = groups.setdefault(key, [])
        # The reference query parser uses the second spelling while its small key list is active.
        if not values or (query and len(values) == 1 and len(groups) <= 10):
            names[key] = name
        values.append(value)
    return {names[key]: ",".join(value for value in values if value)
            for key, values in groups.items() if not query or key != "token"}


def form_fields(raw,ctype):
    if ctype.lower().startswith("application/x-www-form-urlencoded"):
        return request_fields(parse_qsl(raw.decode("utf-8","replace"),keep_blank_values=True,max_num_fields=1024))
    if ctype.lower().startswith("multipart/form-data"):
        pairs = []
        msg=BytesParser(policy=default).parsebytes(b"Content-Type: "+ctype.encode("ascii","replace")+b"\r\n\r\n"+raw)
        for part in msg.iter_parts():
            name=part.get_param("name",header="Content-Disposition")
            if name and part.get_filename() is None and not part.is_multipart():
                pairs.append((name, (part.get_payload(decode=True) or b"").decode("utf-8", "replace")))
        fields = request_fields(pairs)
        if len(fields) > 1024:
            raise ValueError("Too many form fields")
        return fields
    return {}


def write_response(handler,status,body=b"",ctype="text/plain; charset=utf-8",headers=None):
    handler.send_response(status)
    handler.send_header("Content-Type",ctype)
    handler.send_header("Content-Length",str(len(body)))
    handler.send_header("Cache-Control","no-store")
    handler.send_header("X-Content-Type-Options","nosniff")
    handler.send_header("Referrer-Policy","no-referrer")
    for name,value in (headers or {}).items():handler.send_header(name,value)
    handler.end_headers()
    if body:handler.wfile.write(body)


def run_engine(cfg,request,counts,variables=None,helpers=None,*,modules=None):
    from script_documents import split_flow_imports
    from task_scripts import run_channel, script_environment

    timeout=300 if cfg["mode"]=="None" else cfg["timeout"]
    try:
        imports, code = split_flow_imports(cfg["code"])
    except ValueError as error:
        return 500, "Script failed", {}, [str(error)]
    args = dict(code=code, imports=imports, modules=modules or {}, request=request, status=counts,
                mode=cfg["mode"], timeout=timeout, variables=variables or {})
    if helpers:
        deadline=time.monotonic()+timeout
        handlers={**helpers,"http":partial(webhook_http.request,frozenset(cfg.get("httpOrigins",[])),deadline)}
        if "filesystemMutation" in handlers:
            handlers["filesystemMutation"]=partial(handlers["filesystemMutation"],deadline=deadline)
        streams=None
        if "filesystemStream" in handlers:
            streams=handlers["filesystemStream"](deadline)
            handlers["filesystemStream"]=streams
        args["helpers"]=list(handlers)
        result=run_channel(args,"--webhook-helpers",handlers,timeout,teardown=streams.close if streams else None)
    else:
        try:
            proc=subprocess.run([shutil.which("node") or "node","--max-old-space-size=64",str(ENGINE)],
                input=json.dumps(args).encode(),stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=timeout,
                env=script_environment(),check=True)
            result=json.loads(proc.stdout)
        except subprocess.TimeoutExpired:
            return 504,"Webhook timed out",{},[]
        except (OSError,subprocess.SubprocessError,ValueError):
            return 500,"Webhook engine failed",{},[]
    logs=result.get("log",[])
    if not result.get("ok"):
        return (504 if result.get("timeout") else 500),"Script failed",{},[*logs,result.get("error","Script failed")]
    status=result.get("status")
    if type(status)!=int or not 200<=status<=599:return 500,"Invalid response status",{},logs
    headers={}
    for k,v in result.get("headers",{}).items():
        if not TOKEN.fullmatch(k) or k.lower() in BLOCK_HEADERS or not isinstance(v,str):continue
        if v.isascii() and all(32<=ord(c)<=126 for c in v):headers[k]=v
    body=result["body"] if status not in (204,304) else ""
    if len(body.encode())>BODY_LIMIT:return 500,"Response exceeds 1 MiB",{},logs
    return status,body,headers,logs


def finish(db,key,run,cfg,request,counts,variables=None,helpers=None,*,modules=None):
    try:
        status,body,headers,logs=run_engine(cfg,request,counts,variables,helpers,modules=modules)
    except Exception:
        status,body,headers,logs=500,"Script failed",{},["Webhook execution failed"]
    history = "False" if cfg["mode"] == "None" and status >= 400 else body
    with closing(db()) as con,con:
        con.execute("UPDATE webhook_runs SET finished=?,status=?,result=?,logs=? WHERE id=?",
                    (time.time(),status,history[:4000],json.dumps(logs),run))
        retain_runs(con,key)
    return status,body,headers


def process_request(db,data,wake,ip,route,payload):
    import public_files

    filename=payload.get("filename")
    if not isinstance(filename,str) or not filename.strip() or "\x00" in filename:
        raise ValueError("Filename not set")
    if ".." in Path(filename).parts:
        raise ValueError("Invalid source path")
    with closing(db()) as con:
        public_files.prepare_queries(con,data)
        public_files.process_file(con,data,wake,ip,filename,None,
                                  actor="Webhook "+route,actor_type="webhook")
    wake.set()
    return True


def reserve_run(con, hook, request):
    now = time.time()
    con.execute("DELETE FROM webhook_calls WHERE time<=?", (now - 60,))
    calls, = con.execute("SELECT count(*) FROM webhook_calls WHERE hook=?", (hook,)).fetchone()
    if calls >= 60:
        return None
    con.execute("INSERT INTO webhook_calls VALUES(?,?)", (hook, now))
    active, = con.execute("SELECT count(*) FROM webhook_runs WHERE hook=? AND finished IS NULL", (hook,)).fetchone()
    if active >= 5:
        return None
    run, = con.execute("INSERT INTO webhook_runs(hook,started,request) VALUES(?,?,?) RETURNING id",
                       (hook, now, json.dumps(request))).fetchone()
    return run


def handle(handler,db,*,workflow_variables=None,data=None,wake=None):
    from agent_workflow_services import record_script_notification
    from task_scripts import shared_modules

    parsed=urlsplit(handler.path);ip=handler.client_address[0]
    suffix = parsed.path[len(PREFIX):]
    route = unquote(suffix.removesuffix("/")).lower()
    request_path = unquote(parsed.path)
    dashboard = route == FENRUS_SLUG
    if not ROUTE.fullmatch(route):
        route = None
    # The request line normally contains the query token. Keep it out of HTTP logs.
    handler.requestline=f"{handler.command} {parsed.path} {handler.request_version}"
    with closing(db()) as con:
        now=time.time()
        with con:
            con.execute("BEGIN IMMEDIATE")
            con.execute("DELETE FROM webhook_bans WHERE until<=?",(now,))
            if con.execute("SELECT 1 FROM webhook_bans WHERE ip=?",(ip,)).fetchone():
                return write_response(handler,429)
            if dashboard:
                status = fenrus_admit(con, handler, parsed.query, ip, now)
            else:
                row=con.execute("SELECT id,config,secret FROM webhooks WHERE route COLLATE NOCASE=?", (route,)).fetchone()
                cfg=json.loads(row[1]) if row else {}
                if not row or not cfg["enabled"]:
                    fail_ip(con,ip,now)
                    return write_response(handler,404)
                if not allowed_ip(ip,cfg["ips"]):
                    fail_ip(con,ip,now)
                    return write_response(handler,403)
        if dashboard:
            if status != 200:
                return write_response(handler, status)
            body = json.dumps(fenrus_dashboard(con, data), separators=(",", ":")).encode()
            return write_response(handler, 200, body, "application/json")
        if handler.command!=cfg["method"]:return write_response(handler,405,headers={"Allow":cfg["method"]})
        try:
            length=int(handler.headers.get("Content-Length","0"))
            if handler.headers.get("Transfer-Encoding") or length<0:return write_response(handler,400)
            if length>BODY_LIMIT:return write_response(handler,413)
            raw=handler.rfile.read(length)
            if len(raw)!=length:return write_response(handler,400)
            query=parse_qsl(parsed.query,keep_blank_values=True,max_num_fields=1024)
            if not authenticate(cfg,row[2],handler.headers,query,raw):
                with con:
                    con.execute("BEGIN IMMEDIATE");fail_ip(con,ip,time.time())
                return write_response(handler,401)
            ctype=handler.headers.get("Content-Type","")
            body=raw.decode("utf-8","replace")
            try:as_json=json.loads(body)
            except (ValueError,RecursionError):as_json=None
            private={"authorization","cookie","proxy-authorization","x-webhook-token",cfg["signatureHeader"].lower()}
            request=dict(Method=handler.command,Path=request_path,IPAddress=ip,ContentType=ctype,Json=as_json,
                         Form=form_fields(raw,ctype),Body=body,Query=request_fields(query,query=True),
                         Headers=request_fields((k.lower(),v) for k,v in handler.headers.items() if k.lower() not in private))
        except (ValueError,OverflowError):return write_response(handler,400)
        # History includes only bounded previews, and excludes uploaded file contents for multipart forms.
        preview=body[:4000] if not ctype.lower().startswith("multipart/form-data") else "[multipart form]"
        record=dict(Method=request["Method"],Path=request_path,IPAddress=ip,ContentType=ctype,
                    Query=request["Query"],Headers=request["Headers"],Body=preview)
        with con:
            con.execute("BEGIN IMMEDIATE")
            run = reserve_run(con, row[0], record)
            if run is not None:
                states=dict(con.execute("SELECT status,count(*) FROM jobs GROUP BY status"))
                variables=workflow_variables(con) if workflow_variables is not None else None
                modules = shared_modules(con) if "import" in cfg["code"] else None
        if run is None:
            return write_response(handler,429)
        counts=dict(Unprocessed=states.get("Queued",0),Processing=states.get("Running",0),
                    Processed=states.get("Complete",0),Failed=states.get("Failed",0))
    helpers=None
    if data is not None and wake is not None:
        helpers={"processFile":partial(process_request,db,data,wake,ip,parsed.path),
                 "fileInfo":partial(webhook_files.info,db,data,False),
                 "directoryInfo":partial(webhook_files.info,db,data,True),
                 "directoryEntries":partial(webhook_files.entries,db,data),
                 "filesystemMutation":partial(webhook_mutations.mutate,db,data),
                 "filesystemStream":partial(webhook_streams.StreamSession,db,data),
                 "notify":partial(record_script_notification,db)}
    args=(db,row[0],run,cfg,request,counts,variables,helpers)
    if cfg["mode"]=="None":
        threading.Thread(target=finish,args=args,kwargs={"modules":modules},daemon=True).start()
        return write_response(handler,202)
    status,body,headers=finish(*args,modules=modules)
    return write_response(handler,status,body.encode(),"application/json" if cfg["mode"]=="JSON" and status<500 else "text/plain; charset=utf-8",headers)
