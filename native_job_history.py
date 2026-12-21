"""Terminal jobs imported without their input and output snapshots."""

from collections import Counter
from datetime import datetime, timezone
import json
import re
from uuid import UUID

import reporting
import native_job_logs


TERMINAL = {1: "Complete", 4: "Failed"}
READ_ONLY = "Imported history has no processing snapshot. Add the source file to run it again."


def setup(con):
    con.execute("""CREATE TABLE IF NOT EXISTS native_job_history(
        job TEXT PRIMARY KEY, document TEXT)""")
    con.execute("""CREATE TRIGGER IF NOT EXISTS retire_native_job_history AFTER DELETE ON jobs
        BEGIN UPDATE native_job_history SET document=NULL WHERE job=OLD.id; END""")
    native_job_logs.setup(con)


def read(con, key):
    row = con.execute("SELECT document FROM native_job_history WHERE job=?", (key,)).fetchone()
    return json.loads(row[0]) if row and row[0] else None


def require_live(con, key):
    if con.execute("SELECT 1 FROM native_job_history WHERE job=? AND document IS NOT NULL", (key,)).fetchone():
        raise ValueError(READ_ONLY)


def identifier(value):
    if value in (None, ""):
        return None
    guid = UUID(value)
    return str(guid) if guid.int else None


def date(value):
    if not value:
        return None
    stamp = datetime.fromisoformat(value)
    if stamp.year == 1:
        return None
    return stamp.astimezone(timezone.utc).replace(tzinfo=None) if stamp.tzinfo else stamp


def date_text(value):
    stamp = date(value)
    if stamp is None:
        return None
    result = stamp.isoformat(sep=" ")
    fraction = re.match(r"^\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d[.,]\d{6}(\d)", value)
    if fraction and fraction[1] != "0":
        result = stamp.isoformat(sep=" ", timespec="microseconds") + fraction[1]
    return result


def json_field(row, field, expected):
    raw = row.get(field)
    if not raw:
        return None
    parsed = json.loads(raw)
    if parsed is not None and not isinstance(parsed, expected):
        raise ValueError(f"Invalid stored {field}")
    return parsed


def integer(value, lower=0, upper=2**63-1):
    if type(value) is not int or not lower <= value <= upper:
        raise ValueError("Invalid stored integer")
    return value


def file_size(value):
    if value is None:
        return None
    size = integer(value,-(2**63))
    return size if size >= 0 else None


def prepare(row):
    name = row["Name"]
    if not isinstance(name, str) or not name or any(ord(c) < 32 for c in name):
        raise ValueError("Invalid stored file name")
    relative = (row.get("RelativePath") or name.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]).replace("\\", "/")
    if not relative or any(ord(c) < 32 for c in relative):
        raise ValueError("Invalid stored relative path")
    output = row.get("OutputPath") or None
    document = {
        "name": name, "relativePath": relative, "outputPath": output,
        "dateModified": date_text(row.get("DateModified")),
        "creationTime": date_text(row.get("CreationTime")),
        "lastWriteTime": date_text(row.get("LastWriteTime")),
        "holdUntil": date_text(row.get("HoldUntil")),
        "agentUid": identifier(row.get("AgentUid")), "workerUid": identifier(row.get("WorkerUid")),
        "processOnAgentUid": identifier(row.get("ProcessOnAgentUid")),
        "flags": integer(row.get("Flags") or 0), "order": integer(row.get("ProcessingOrder") or 0, -(2**31)),
        "isDirectory": bool(row.get("IsDirectory")),
        "noLongerExistsAfterProcessing": bool(row.get("NoLongerExistsAfterProcessing")),
        "originalMetadata": json_field(row,"OriginalMetadata",dict),
        "finalMetadata": json_field(row,"FinalMetadata",dict),
        "customVariables": json_field(row,"CustomVariables",dict),
        "additional": json_field(row,"Additional",dict),
    }
    if isinstance(row.get("LibraryName"), str):
        document["libraryName"] = row["LibraryName"]
    for field, key in (("OriginalSize", "unmeasuredOriginalBytes"), ("FinalSize", "unmeasuredFinalBytes")):
        value = row.get(field)
        if type(value) is int and value < 0:
            document[key] = value
    additional = document["additional"] or {}
    tags = tuple(dict.fromkeys(uid for raw in (row.get("Tags") or "").split(";") if (uid := identifier(raw))))
    nodes = []
    for node in json_field(row,"ExecutedNodes",list) or []:
        part = identifier(node["FlowPartUid"])
        ticks = integer(node["ProcessingTime"],upper=(2**63-1)//100)
        depth = integer(node.get("Depth",0),-(2**31),2**31-1)
        port = node.get("Output")
        if port is not None:
            integer(port,-(2**31),2**31-1)
        node_uid, node_name = node.get("NodeUid"), node.get("NodeName")
        if any(value is not None and not isinstance(value,str) for value in (node_uid,node_name)):
            raise ValueError("Invalid stored flow element")
        nodes.append((part,port,depth,ticks*100,node_uid,node_name))
    return document, additional, tags, nodes


def store(con, key, row):
    document, additional, tags, nodes = prepare(row)
    status = TERMINAL[row["Status"]]
    dates = [row.get(field) for field in ("DateCreated","ProcessingStarted","ProcessingEnded")]
    input_bytes, output_bytes = (file_size(row.get(field)) for field in ("OriginalSize","FinalSize"))
    library = identifier(row.get("LibraryUid"))
    flow = identifier(row.get("FlowUid"))
    optimization = additional.get("OptimizeInfo")
    optimized = json.dumps(optimization,allow_nan=False) if isinstance(optimization,dict) else None
    if status == "Complete" and optimized is not None and (position := row.get("optimization_source_position")) is not None:
        document["optimizationSourcePosition"] = position
    if (position := row.get("detection_source_position")) is not None:
        document["detectionSourcePosition"] = position
    if status == "Complete" and (position := row.get("processing_source_position")) is not None:
        document["processingSourcePosition"] = position
    encoded = json.dumps(document,allow_nan=False)
    agent = row.get("AgentName") or None
    failure = (row.get("FailureReason") or "") if status == "Failed" else ""
    name = document["relativePath"].rsplit("/",1)[-1] or document["name"]
    con.execute("INSERT INTO jobs(id,name,flow,steps,status,stage,result) VALUES(?,?,?,NULL,?,?,?)",
                (key,name,row.get("FlowName") or "",status,failure,""))
    # Older Noctiflux databases created a File added receipt for every inserted row.
    con.execute("DELETE FROM task_runs WHERE job=? AND status='Pending' AND cause='File added'",(key,))
    con.execute("INSERT INTO native_job_history VALUES(?,?)", (key,encoded))
    # Media snapshots are unavailable, so probing the local job directory would invent a measurement.
    marker = '{"status":"imported"}'
    con.execute("""UPDATE report_jobs SET queued=?,started=?,finished=?,input_bytes=?,output_bytes=?,
                   agent=?,input_media=?,output_media=?,optimization=? WHERE job=?""",
                (*map(date_text,dates), input_bytes,output_bytes,agent,marker,marker,optimized,key))
    if library:
        con.execute("INSERT INTO report_library VALUES(?,?,?)",(key,library,row.get("LibraryName")))
    if flow:
        con.execute("INSERT INTO file_flow_used(job,uid) VALUES(?,?)",(key,flow))
    if isinstance(additional.get("DisplayName"),str) and additional["DisplayName"]:
        con.execute("INSERT INTO file_display_names VALUES(?,?)",(key,additional["DisplayName"]))
    traits = additional.get("Traits")
    if isinstance(traits,list) and all(item is None or isinstance(item,str) for item in traits):
        con.execute("INSERT INTO file_traits VALUES(?,?)",(key,json.dumps(traits)))
    props = additional.get("Properties")
    if isinstance(props,dict):
        con.executemany("INSERT INTO file_properties VALUES(?,?,?)",
                        ((key,name,value) for name,value in props.items() if isinstance(value,str)))
    con.executemany("INSERT INTO file_tags VALUES(?,?)",((key,tag) for tag in tags))
    stamp = next((parsed for value in reversed(dates) if (parsed := date(value)) is not None), None)
    counts = Counter()
    for part,port,depth,duration,uid,label in nodes:
        reporting.record_result(con,key,part,port,depth,duration,uid,label)
        if uid and stamp:
            counts[(uid,part or "")] += 1
    if counts:
        second = int(stamp.replace(tzinfo=timezone.utc).timestamp())
        con.executemany("INSERT INTO report_elements(job,element,stamp,visits,part) VALUES(?,?,?,?,?)",
                        ((key,uid,second,visits,part) for (uid,part),visits in counts.items()))
