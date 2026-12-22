"""Administration for active Noctiflux processing agents."""
import json
import time
from datetime import datetime, timezone
from uuid import UUID, uuid4

import agents
import agent_workspace
import audit_log
from native_files import agent_mapping_path, is_mapping_path
import task_scripts
from public_files import database_date, number, timestamp_date
from public_workflows import valid_name


ROOT = "/api/workers"
MIN_DATE = database_date(None)
DEFAULT = dict(
    uid=str(UUID(int=0)), name=None, dateCreated=MIN_DATE,dateModified=MIN_DATE,
    tempPath=None,configPath=None,basePath=None,address=None,icon=None,lastSeen=MIN_DATE,
    enabled=False,priority=0,operatingSystem=0,architecture=0,version=None,gpuIndex=0,
    preExecuteScript=None,flowRunners=0,processingOrder=None,
    mappings=None,variables=None,schedule=None,disableSchedule=False,dontChangeOwner=False,
    dontSetPermissions=False,permissions=None,hardwareInfo=None,permissionsFiles=None,
    permissionsFolders=None,allLibraries=0,libraries=None,maxFileSizeMb=0,processedFiles=0,
    videoCodecs=[],videoResolutions=[],costAudio=0,costSD=0,cost720p=0,cost1080p=0,cost4k=0,
    costUndetermined=0,status=0,
)
EDITABLE = ("name","address","icon","enabled","priority","flowRunners","processingOrder",
            "mappings","variables","schedule","disableSchedule","allLibraries","libraries","maxFileSizeMb",
            "videoCodecs","videoResolutions","preExecuteScript","tempPath","permissions",*agent_workspace.FIELDS,*agents.EDITABLE_COSTS)
PRESENTATION = ("uid","dateCreated","dateModified","lastSeen","status","processedFiles","operatingSystem",
                "architecture","version","hardwareInfo","configPath","basePath")
ORDER_NAMES = ("asfound","random","smallestfirst","largestfirst","newestfirst","oldestfirst","alphabetical")
LIBRARY_NAMES = ("all","only","allexcept")
AUDIT_BOOLS = {"enabled","disableSchedule","dontChangeOwner","dontSetPermissions"}
AUDIT_INTS = {"priority","flowRunners","processingOrder","allLibraries","maxFileSizeMb",
              "permissionsFiles","permissionsFolders",*agents.EDITABLE_COSTS}
AUDIT_FIELDS = {field: audit_log.BOOL if field in AUDIT_BOOLS else audit_log.INT if field in AUDIT_INTS else None
                for field in EDITABLE}
API_ACTOR = ("Signed API","api")


class Missing(ValueError):
    pass


class Busy(ValueError):
    pass


def utc_now():
    return datetime.now(timezone.utc).isoformat().replace("+00:00","Z")


def agent_state(profile, now, capacity, running, seen, local, offset):
    if not profile.get("enabled", True):
        return 3
    if not local and (not seen or now-seen>agents.AGENT_SEEN_SECONDS):
        return 0
    if not agents.active_at(profile,now,offset):
        return 4
    if capacity == 0:
        return 8
    return 2 if running else 1


def completed_count(con, uid, local):
    if local:
        return con.execute("""SELECT COUNT(*) FROM report_jobs r JOIN jobs j ON j.id=r.job
                              WHERE j.status='Complete' AND r.agent='Local'""").fetchone()[0]
    return con.execute("""
        SELECT COUNT(*) FROM report_jobs r JOIN jobs j ON j.id=r.job JOIN nodes n ON n.name=r.agent
        WHERE j.status='Complete' AND n.uid=?
    """,(uid,)).fetchone()[0]


def display_name(uid, config, known, local):
    return config.get("name") or (agents.LOCAL_NAME if uid == local else known.get("name") or uid)


def queue_targets(con):
    local = agents.local_uid()
    return sorted(
        (dict(uid=uid, name=display_name(uid, config, known, local)) for uid, config, known in agents.roster(con)),
        key=lambda item: (item["name"].casefold(), item["uid"]),
    )


def catalog(con):
    local = agents.local_uid()
    local_limit = con.execute("SELECT runners FROM settings").fetchone()[0]
    now = time.time()
    result = {}
    for uid, config, known in agents.roster(con):
        internal = uid == local
        reported = ("operatingSystem", "architecture", "version", "basePath", "configPath", "hardwareInfo")
        runtime = agents.host_information() if internal else {key: known[key] for key in reported if key in known}
        default_name = agents.LOCAL_NAME if internal else known.get("name") or uid
        address = agents.LOCAL_ADDRESS if internal else config.get("address") or default_name
        display = display_name(uid, config, known, local)
        capacity = agents.runner_limit(config, known, local=internal, local_limit=local_limit)
        running = agents.active_count(con,uid,now,internal)
        seen = now if internal else known.get("seen")
        result[uid] = {
            **DEFAULT, **runtime, **config, "uid":uid, "name":display,"address":address,
            "enabled":config.get("enabled",True), "lastSeen":timestamp_date(seen),
            "flowRunners":capacity if capacity is not None else 1,
            "processedFiles":completed_count(con,uid,internal),
            "status":agent_state(config,now,capacity,running,seen,internal,known.get("offset")),
        }
    return result


def list_agents(con, *, summary=False):
    local = agents.local_uid()
    values = sorted(catalog(con).values(),key=lambda a: (a["uid"] != local,a["name"].casefold(),a["uid"]))
    if not summary:
        return values
    return [{**DEFAULT, **{key:item[key] for key in ("uid","name","operatingSystem","architecture")}} for item in values]


def db_agent(con, uid):
    item = catalog(con).get(uid)
    if item is None:
        raise Missing("Agent not found")
    return item


def parse_uid(raw):
    if not isinstance(raw,str):
        raise ValueError("Expected a GUID")
    return str(UUID(raw))


def text(value, key, length=512):
    if value is None:
        return None
    if not isinstance(value,str) or len(value)>length or any(ord(c)<32 for c in value):
        raise ValueError(f"Invalid {key}")
    return value.strip()


def enum(value, label, names):
    if isinstance(value,str) and value.casefold() in names:
        return names.index(value.casefold())
    return number(value,label,maximum=len(names)-1)


def key_values(raw, key):
    if raw is None:
        return None
    if not isinstance(raw,list):
        raise ValueError(f"Expected a list of {key}")
    entries = {}
    for item in raw:
        if not isinstance(item,dict):
            raise ValueError(f"Invalid {key} entry")
        entry = {name.casefold():value for name,value in item.items()}
        name,value = entry.get("key"),entry.get("value")
        if not isinstance(name,str) or not name.strip() or not isinstance(value,str) or "\x00" in name+value:
            raise ValueError(f"Expected a key and text for {key}")
        if key == "mappings" and is_mapping_path(name):
            agent_mapping_path(name)
            agent_mapping_path(value)
        entries[name] = {"key": name, "value":value}
    return list(entries.values())


def library_references(con, raw):
    if raw is None:
        return None
    if not isinstance(raw,list):
        raise ValueError("Expected a list of libraries")
    current = {uid:name for uid,name in con.execute("SELECT json_extract(options,'$.library_uid'),name FROM libraries")}
    from libraries import MANUAL_LIBRARY_UID
    current[MANUAL_LIBRARY_UID] = "Manually Added"
    references = {}
    for item in raw:
        if not isinstance(item,dict):
            raise ValueError("Invalid library reference")
        values = {name.casefold():value for name,value in item.items()}
        uid = parse_uid(values.get("uid"))
        label = current.get(uid) or text(values.get("name"),"library name",200)
        if not label:
            raise ValueError("Library not found")
        references[uid] = {"uid":uid,"name":label,"type":"Noctiflux.Shared.Models.Library"}
    return list(references.values())


def write(con, uid, config):
    now = utc_now()
    config.setdefault("dateCreated", now)
    config["dateModified"] = now
    con.execute("""INSERT INTO agent_profiles VALUES(?,?)
        ON CONFLICT(uid) DO UPDATE SET document=excluded.document""",(uid,json.dumps(config)))
    con.execute("DELETE FROM retired_agents WHERE uid=?",(uid,))


def log_change(con, uid, action, before, after, actor, ip, route, operation):
    changes = audit_log.document_delta(before, after, AUDIT_FIELDS)
    if changes:
        audit_log.record(con,"Agent",uid,action,changes,*actor,ip,stable_uid=uid,
                         parameters={"route":route,"operation":operation})


def agent_settings(con, model, uid, existing):
    result = agents.profile(con,uid)
    allowed = {k.casefold():k for k in EDITABLE}
    neutral = (None,0,False,"",[],{},str(UUID(int=0)))
    unknown = [key for key,value in model.items()
               if key not in allowed and key not in {k.casefold() for k in PRESENTATION} and value not in neutral]
    if unknown:
        raise ValueError("Unsupported agent settings: "+", ".join(sorted(unknown)))
    for key,value in model.items():
        if name := allowed.get(key):
            result[name]=value
    result["name"] = valid_name(result.get("name") or (existing or {}).get("name"))
    result["address"] = text(result.get("address") or (existing or {}).get("address") or result["name"],"agent address")
    result["icon"] = text(result.get("icon"),"icon")
    for field in ("enabled","disableSchedule","dontChangeOwner","dontSetPermissions"):
        if field in result and type(result[field]) is not bool:
            raise ValueError(f"Expected {field} to be boolean")
    if "tempPath" in result:
        result["tempPath"] = text(result["tempPath"],"temporary directory",2048) or None
    if "permissions" in model and "permissionsfiles" not in model:
        result["permissionsFiles"] = model["permissions"]
    for field in ("permissionsFiles","permissionsFolders"):
        if result.get(field) is not None:
            result[field] = agent_workspace.mode_digits(result[field])
    if "permissionsFiles" in result:
        mode = result["permissionsFiles"]
        result["permissions"] = f"{mode:03d}" if mode is not None else None
    result["enabled"] = result.get("enabled",True)
    schedule = result.get("schedule")
    if schedule and (not isinstance(schedule,str) or len(schedule)!=672 or set(schedule)-{"0","1"}):
        raise ValueError("A schedule needs 672 quarter-hour settings")
    result["schedule"] = schedule or agents.ALL_HOURS
    for name, bounds in (("priority",(-2**31,2**31-1)),("maxFileSizeMb",(0,10_000_000)),("flowRunners",(0,100))):
        if name in result:
            result[name] = number(result[name],name,minimum=bounds[0],maximum=bounds[1])
    for name in agents.EDITABLE_COSTS:
        if name in result:
            result[name] = number(result[name],name)
    if "videoCodecs" in result:
        values = result["videoCodecs"] if result["videoCodecs"] is not None else []
        if not isinstance(values,list) or any(not isinstance(item,str) or not item.strip() for item in values):
            raise ValueError("Expected a list of video codec names")
        result["videoCodecs"] = list(dict.fromkeys(text(item,"video codec",100) for item in values))
    if "videoResolutions" in result:
        values = result["videoResolutions"] if result["videoResolutions"] is not None else []
        if not isinstance(values,list):
            raise ValueError("Expected a list of video resolutions")
        names = ("unknown","rsd","r720p","r1080p","r2k","r4k")
        result["videoResolutions"] = list(dict.fromkeys(enum(value,"video resolution",names) for value in values))
    if "preExecuteScript" in result:
        raw = result["preExecuteScript"]
        script_uid = parse_uid(raw) if raw is not None else None
        if script_uid and UUID(script_uid).int:
            document = task_scripts.get(con,script_uid)
            if not document or document["type"] != 1:
                raise ValueError("Choose an existing System script")
            result["preExecuteScript"] = script_uid
        else:
            result["preExecuteScript"] = None
    if result.get("processingOrder") is not None:
        result["processingOrder"] = enum(result["processingOrder"],"processing order",ORDER_NAMES)
    result["allLibraries"] = enum(result.get("allLibraries",0),"library access",LIBRARY_NAMES)
    result["libraries"] = library_references(con,result.get("libraries"))
    result["mappings"] = key_values(result.get("mappings"),"mappings")
    result["variables"] = key_values(result.get("variables"),"variables")
    if uid == agents.local_uid():
        result["address"] = agents.LOCAL_ADDRESS
        result["name"] = (existing or {}).get("name",agents.LOCAL_NAME)
        if "flowRunners" in result:
            con.execute("UPDATE settings SET runners=?",(result.pop("flowRunners"),))
    elif result["address"].casefold() == agents.LOCAL_ADDRESS.casefold():
        raise ValueError("Use the internal agent identifier for NoctifluxServer")
    if any(item["address"].casefold()==result["address"].casefold() and item["uid"]!=uid for item in catalog(con).values()):
        raise ValueError("Agent address already in use")
    return result


def save_profile(con, model, *, actor=None, ip=None, route="/agent-settings"):
    uid = parse_uid(model["uid"]) if model.get("uid") else str(UUID(int=0))
    if not UUID(uid).int:
        uid = str(uuid4())
    before = catalog(con).get(uid)
    config = agent_settings(con,model,uid,before)
    old = agents.profile(con,uid)
    if any(config.get(key)!=old.get(key) for key in ("preExecuteScript","tempPath")):
        con.execute("DELETE FROM agent_preflight WHERE agent=?",(uid,))
    write(con,uid,config)
    result = db_agent(con,uid)
    if actor is not None:
        log_change(con,uid,"Created" if before is None else "Updated",before,result,actor,ip,route,"save")
    return result


def register(con, address, ip):
    address = text(address,"agent address")
    if not address:
        raise ValueError("Expected an agent address")
    with con:
        con.execute("BEGIN IMMEDIATE")
        for item in catalog(con).values():
            if item["address"].casefold()==address.casefold():
                return item
        uid = str(uuid4())
        write(con,uid,dict(name=valid_name(address),address=address,enabled=True,
                           flowRunners=1,schedule=agents.ALL_HOURS))
        result = db_agent(con,uid)
        log_change(con,uid,"Registered",None,result,API_ACTOR,ip,ROOT,"register")
        return result


def delete(con, uids, ip):
    selected = {str(UUID(key)) for key in uids}
    if agents.local_uid() in selected:
        raise ValueError("The internal agent cannot be removed")
    known = catalog(con)
    if any(agents.active_count(con,uid,time.time(),False) for uid in selected & known.keys()):
        raise Busy("Wait for the agent's active jobs before removing it")
    for uid in sorted(selected & known.keys()):
        con.execute("INSERT OR IGNORE INTO retired_agents VALUES(?)",(uid,))
        con.execute("DELETE FROM agent_profiles WHERE uid=?",(uid,))
        log_change(con,uid,"Removed",known[uid],None,API_ACTOR,ip,ROOT,"delete")
