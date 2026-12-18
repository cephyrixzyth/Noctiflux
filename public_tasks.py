"""Task management on the existing scheduler and history."""
from datetime import datetime
import json
from uuid import UUID

from libraries import MANUAL_LIBRARY_UID
import tasks
from public_files import database_date, guid


NAMES = ("Schedule","FileAdded","FileProcessing","FileProcessed","FileProcessSuccess","FileProcessFailed",
         "HellfilesServerUpdateAvailable","HellfilesServerUpdating")
TYPE_IDS = (0, 1, 2, 3, 4, 5, 100, 101)
MIN_DATE = database_date(None)


def catalog(con):
    columns = ("id","uid","name","enabled","trigger","action","library","schedule","script","library_filter","created","modified","source_last_run")
    rows = con.execute(f"SELECT {','.join(columns)} FROM system_tasks ORDER BY name COLLATE NOCASE,id")
    return [dict(zip(columns,row)) for row in rows]


def library_refs(con):
    refs = {
        uid:(key,dict(uid=uid,name=name,type="Hellfiles.Shared.Models.Library"))
        for key,name,uid in con.execute("SELECT id,name,json_extract(options,'$.library_uid') FROM libraries")
        if uid
    }
    refs[MANUAL_LIBRARY_UID] = (None,dict(uid=MANUAL_LIBRARY_UID,name="Manually Added",type="Hellfiles.Shared.Models.Library"))
    return refs


def mask(raw):
    schedule = json.loads(raw)
    if "quarters" in schedule:
        return schedule["quarters"]
    if not schedule:
        return None
    days,times = schedule["days"],schedule["times"]
    return "".join("1" if (day+6)%7 in days and f"{hour:02}:{quarter*15:02}" in times else "0"
                   for day in range(7) for hour in range(24) for quarter in range(4))


def history(con,key,*,include_script_logs=True):
    rows = con.execute("""SELECT run_at,queued,finished,detail,status,result,action FROM task_runs
                        WHERE task=? AND status IN ('Complete','Failed') ORDER BY finished DESC,id DESC LIMIT 10""", (key,))
    records = [(finished, json.loads(result) if result else tasks.result(
        run_at or database_date(queued), status=="Complete", detail), action)
        for run_at,queued,finished,detail,status,result,action in rows]
    last_run = database_date(records[0][0]) if records else MIN_DATE
    runs = []
    for _, entry, action in reversed(records):
        if type(value := entry.get("returnValue")) is bool:
            entry["returnValue"] = int(value)
        if action == "Run script" and not include_script_logs:
            entry["log"] = ""
        runs.append(entry)
    return last_run,runs


def document(con,record,refs):
    last_run,runs = history(con,record["id"])
    source_run = record.get("source_last_run")
    if source_run and (last_run==MIN_DATE or datetime.fromisoformat(source_run)>datetime.fromisoformat(last_run)):
        last_run = source_run
    selected = json.loads(record["library_filter"])
    if not selected and record["library"]:
        selected = [uid for uid,(key,_) in refs.items() if key==record["library"]]
    script = record["script"] or next(uid for uid,action in tasks.BUILTIN_SCRIPTS.items() if action==record["action"])
    return dict(uid=record["uid"],name=record["name"],enabled=bool(record["enabled"]),
                type=TYPE_IDS[tasks.TRIGGERS.index(record["trigger"])],script=script,schedule=mask(record["schedule"]),
                libraries=[refs[uid][1] for uid in selected if uid in refs] or None,
                dateCreated=record["created"],dateModified=record["modified"],
                lastRun=last_run,runHistory=runs)


def to_desk(model,record,refs):
    script = str(guid(model["script"])) if "script" in model else None
    action = tasks.BUILTIN_SCRIPTS.get(script,"Run script")
    trigger = model.get("type",0)
    if isinstance(trigger,str):
        trigger = next((i for i,name in enumerate(NAMES) if name.casefold()==trigger.casefold()),-1)
    elif type(trigger) is int and trigger in TYPE_IDS:
        trigger = TYPE_IDS.index(trigger)
    elif type(trigger) is not int or trigger != 6:
        raise ValueError("Unsupported task trigger")
    if type(trigger) is not int or trigger not in range(len(NAMES)):
        raise ValueError("Unsupported task trigger")
    libraries = model.get("libraries")
    if libraries is None:
        libraries = []
    if not isinstance(libraries,list):
        raise ValueError("Choose watched libraries")
    selected = []
    for reference in libraries:
        uid = next((v for k,v in reference.items() if k.casefold()=="uid"),None) if isinstance(reference,dict) else None
        uid = str(guid(uid))
        if uid not in refs:
            raise ValueError("Watched library not found")
        selected.append(uid)
    existing = record or {}
    target = existing.get("library")
    if action=="Rescan library" and selected:
        target = next((refs[uid][0] for uid in selected if refs[uid][0] is not None), target)
    schedule = {"quarters": model.get("schedule")}
    if trigger==0 and existing.get("schedule"):
        existing_value = json.loads(existing["schedule"])
        if "quarters" not in existing_value and "timezone" in existing_value and mask(existing["schedule"])==schedule["quarters"]:
            schedule = existing_value
    return dict(id=existing.get("id"),name=model.get("name"),enabled=model.get("enabled",False),
                action=action,script=script,library=target,libraryFilter=selected,
                trigger=tasks.TRIGGERS[trigger],schedule=schedule)


def save(con,model):
    with con:
        con.execute("BEGIN IMMEDIATE")
        uid = guid(model["uid"]) if "uid" in model else UUID(int=0)
        items = catalog(con)
        record = next((r for r in items if r["uid"]==str(uid)),None)
        refs = library_refs(con)
        key = tasks.save(con,to_desk(model,record,refs),uid=str(uid) if uid.int else None,wire_schedule=True)
        result = next(r for r in catalog(con) if r["id"]==key)
        return document(con,result,refs)
