"""Native failure handlers and their provider-specific request payloads."""
from http.client import HTTPException
import hashlib
import json
import os
import chat_notifications
import plugin_settings
import re
import file_properties
import native_variables as variables
import native_web_request
import native_javascript
import native_shell
from urllib.error import HTTPError,URLError
from urllib.parse import quote, urlencode
from urllib.request import Request

from outbound_guard import urlopen

PROVIDERS={
 "notify.email":"Email",
 "notify.desk":"Local",
 "notify.apprise":"Apprise",
 "notify.discord":"Discord",
 "notify.gotify":"Gotify",
 "notify.pushover":"Pushover",
 "notify.pushbullet":"Pushbullet",
 "notify.telegram":"Telegram",
 **chat_notifications.PROVIDERS}
CONFIG={
    "Email":("NOCTIFLUX_SMTP_HOST","NOCTIFLUX_SMTP_FROM"),
    "Local":(),
    "Apprise":("NOCTIFLUX_APPRISE_URL",),
    "Discord":("NOCTIFLUX_DISCORD_WEBHOOK",),
    "Gotify":("NOCTIFLUX_GOTIFY_URL","NOCTIFLUX_GOTIFY_TOKEN"),
    "Pushbullet":("NOCTIFLUX_PUSHBULLET_TOKEN",),
    "Pushover":("NOCTIFLUX_PUSHOVER_TOKEN","NOCTIFLUX_PUSHOVER_USER"),
    "Telegram":("NOCTIFLUX_TELEGRAM_TOKEN","NOCTIFLUX_TELEGRAM_CHAT"),
    **chat_notifications.NEEDED}
FIELDS={"file.path","file.original.path","FailedElement","FlowName","FailureReason","Filename","JobId"}
DISCORD_COLORS={"Success":8447519,"Warning":15124255,"Error":15155743,"Failure":12984294}
TOKEN=re.compile(r"\{\{\s*([\w.]+)\s*\}\}|\{([\w.]+)\}")
IF=re.compile(r"\{\{\s*if FailureReason\s*\}\}(.*?)\{\{\s*end\s*\}\}",re.S)


def render(text,fields):
    text=IF.sub(lambda m:m[1] if fields.get("FailureReason") else "",text)
    def replace(match):
        name=match[1] or match[2]
        value = variables.lookup(fields,name)
        return "" if value is None else str(value)
    return TOKEN.sub(replace,text)


def supports_apprise(model):
    tags = model.get("tag")
    return (set(model) <= {"message","tag","message_type"}
            and all(model.get(k) is None or isinstance(model[k],str) for k in ("message","message_type"))
            and (tags is None or isinstance(tags,list) and all(isinstance(t,str) for t in tags)))


def validate(step):
    if step.get("action") == "NativeFunction":
        kind = step.get("kind")
        saved = native_javascript.name_from_element(kind)
        count = native_javascript.output_count(kind,step.get("model"),step.get("outputs"))
        if count is not None and (kind == native_javascript.INLINE
                                  or (saved and isinstance(step.get("part"),str) and step["part"])):
            return
        raise ValueError("Invalid failure Function settings")
    if step.get("action") == "NativeCommand":
        kind, model = step.get("kind"), step.get("model")
        if (isinstance(kind,str) and kind in native_shell.COMMAND_TYPES
                and native_shell.output_count(model) is not None
                and len(model["code"].encode("utf-8")) <= 128 * 1024):
            return
        raise ValueError("Invalid failure script settings")
    if step.get("action") == "NativeWebRequest":
        model = step.get("model")
        if (step.get("kind") == native_web_request.KIND and isinstance(model, dict)
                and native_web_request.supports(model)):
            return
        raise ValueError("Invalid failure Web Request settings")
    if step.get("action") == "NativeTerminal":
        from interchange import COMPLETE, FAIL
        model = step.get("model")
        if step.get("kind") == COMPLETE and model == {}:
            return
        if step.get("kind") == FAIL and isinstance(model,dict) and not set(model)-{"reason"}:
            reason = model.get("reason")
            if reason is None or isinstance(reason,str):
                return
        raise ValueError("Invalid terminal failure action")
    if step.get("action") == "NativeCondition":
        from interchange import MATCH, PATTERN_MATCH, EXTENSION, FAIL_MATCH, LOG_CONTAINS, LOG_IMAGE, RANDOM, native_outputs
        if step.get("kind") not in (variables.EXISTS, variables.MATCH, variables.ANY, variables.ALL, variables.IF_STRING, variables.IF_BOOLEAN, MATCH, PATTERN_MATCH, EXTENSION, FAIL_MATCH, LOG_CONTAINS, LOG_IMAGE, RANDOM) or native_outputs(step["kind"],step.get("model")) is None:
            raise ValueError("Invalid failure condition")
        return
    if step.get("action") == "NativeSleep":
        from interchange import SLEEP, native_outputs
        if native_outputs(SLEEP,step.get("model")) != 1:
            raise ValueError("Expected integer milliseconds for Sleep")
        return
    if step.get("action") == "NativeTag":
        model = step.get("model")
        if not isinstance(model,dict) or not file_properties.supports(file_properties.TAG,model):
            raise ValueError("Invalid failure handler tags")
        return
    if step.get("action") == "NativeSetVariable":
        model = step.get("model")
        if not variables.supports(variables.SET,model) or not model["variable"].strip():
            raise ValueError("Invalid failure variable assignment")
        return
    if step.get("action") == "NativeLog":
        from interchange import LOG, LOG_VARIABLES, MATCH, PATTERN_MATCH, EXTENSION, FAIL_MATCH, LOG_CONTAINS, LOG_IMAGE, RANDOM, native_outputs
        kind = step.get("kind")
        if kind not in (LOG, LOG_VARIABLES) or native_outputs(kind,step.get("model")) != 1:
            raise ValueError("Invalid failure logging settings")
        return
    provider=step.get("provider")
    m=step.get("model")
    if provider not in PROVIDERS.values() or not isinstance(m,dict):raise ValueError("Unsupported native provider")
    if provider=="Email":
        import native_email
        if not native_email.supports(m):raise ValueError("Invalid email settings")
        return
    if provider=="Local":
        if set(m)-{"title","message","notification_type"} or type(m.get("notification_type",0)) is not int or m.get("notification_type",0) not in range(4):
            raise ValueError("Invalid notification type or setting")
        if not isinstance(m.get("title"),str) or not m["title"].strip():
            raise ValueError("A notification title is required")
        for value in (m["title"],m.get("message") or ""):
            if not isinstance(value,str):
                raise ValueError("Invalid notification text")
            render(value,{})
        return
    extra={"Apprise":{"tag","message_type"},"Discord":{"message_type","title"},"Gotify":{"priority","title"},
           "Telegram":set(),"Pushbullet":{"title"},"Pushover":{"priority","expire","retry","title"},
           "ntfy":{"title","priority"},"Slack":{"title"},"Teams":{"title"},"Matrix":{"title"}}[provider]
    if provider=="Pushbullet" and not str(m.get("title") or "").strip():raise ValueError("A Pushbullet title is required")
    if set(m)-({"message"}|extra):raise ValueError("Unsupported native provider setting")
    for k in ("message","title"):
        val=m.get(k) if m.get(k) is not None else ""
        if not isinstance(val,str) or len(val)>4096 or (k=="message" and not val):raise ValueError("Invalid notification "+k)
        sample=render(val,{f:"x" for f in FIELDS})
        if "{{" in sample or "}}" in sample:raise ValueError("Unsupported notification template")
    if provider=="Discord" and m.get("message_type") is not None and not isinstance(m["message_type"],str):raise ValueError("Unsupported message type")
    if provider=="Apprise" and not supports_apprise(m):raise ValueError("Expected Apprise tags")
    if provider == "ntfy" and not chat_notifications.supports("notify.ntfy",m):raise ValueError("Invalid provider priority")
    if provider in ("Gotify","Pushover") and type(m.get("priority",0)) is not int:raise ValueError("Invalid provider priority")
    if provider=="Pushover" and (not -2<=m.get("priority",0)<=2 or any(type(m.get(k,2)) is not int for k in ("retry","expire"))):raise ValueError("Invalid Pushover priority or interval")


def action_type(kind):
    from interchange import COMPLETE, FAIL, SLEEP, LOG, LOG_VARIABLES, MATCH, PATTERN_MATCH, EXTENSION
    from interchange import FAIL_MATCH, LOG_CONTAINS, LOG_IMAGE, RANDOM

    if kind in (COMPLETE,FAIL):
        return "NativeTerminal"
    if kind == SLEEP:
        return "NativeSleep"
    if kind == file_properties.TAG:
        return "NativeTag"
    if kind == variables.SET:
        return "NativeSetVariable"
    if kind in (variables.EXISTS,variables.MATCH,variables.ANY,variables.ALL,variables.IF_STRING,
                variables.IF_BOOLEAN,MATCH,PATTERN_MATCH,EXTENSION,FAIL_MATCH,LOG_CONTAINS,LOG_IMAGE,RANDOM):
        return "NativeCondition"
    if kind in (LOG,LOG_VARIABLES):
        return "NativeLog"
    if kind == native_javascript.INLINE or native_javascript.name_from_element(kind):
        return "NativeFunction"
    if kind == native_web_request.KIND:
        return "NativeWebRequest"
    if isinstance(kind,str) and kind in native_shell.COMMAND_TYPES:
        return "NativeCommand"
    if isinstance(kind,str) and kind in PROVIDERS:
        return "NativeNotification"
    return None


def action_element(step):
    from interchange import SLEEP

    action = step["action"]
    if action in ("NativeCondition","NativeTerminal","NativeLog","NativeWebRequest","NativeFunction","NativeCommand"):
        return step["kind"]
    if action == "NativeNotification":
        return next(kind for kind, provider in PROVIDERS.items() if provider == step["provider"])
    return {"NativeSetVariable": variables.SET, "NativeSleep": SLEEP, "NativeTag": file_properties.TAG}.get(action)


def can_route_error(kind, action):
    return (action in ("NativeSetVariable","NativeCondition","NativeSleep","NativeWebRequest","NativeFunction","NativeCommand")
            or (isinstance(kind,str) and PROVIDERS.get(kind) == "Email"))


def authored_output_links(links, count):
    selected = {}
    for link in links:
        if link is None:
            for port in range(1, count + 1):
                selected.setdefault(port, None)
            break
        if not isinstance(link, dict):
            raise ValueError("Invalid failure handler connection")
        port = link.get("output", 0)
        if type(port) is int and 1 <= port <= count:
            selected.setdefault(port, link)
    return selected.items()


def compile_handler(doc, *, node_order=None, authored=False):
    parts = doc.get("steps")
    if doc.get("kind") != "failure" or not isinstance(parts, list) or not parts:
        raise ValueError("Expected a failure input")
    nodes = {}
    for part in parts:
        uid = part.get("id") if isinstance(part, dict) else None
        if not isinstance(uid, str) or not uid or uid in nodes:
            raise ValueError("Failure handler nodes require unique identifiers")
        nodes[uid] = part
    starts = [part for part in parts if part.get("element") == "flow.failure_input"]
    if len(starts) != 1:
        raise ValueError("Expected one failure input")
    from graphlib import TopologicalSorter, CycleError
    from interchange import CONNECTION_DEFAULTS, LOG, native_outputs
    from collections import deque

    start = starts[0]["id"]
    pending = deque([start] if authored else nodes)
    actions = {}
    edges = {}
    order = TopologicalSorter()
    branched = False
    while pending:
        uid = pending.popleft()
        if uid in edges:
            continue
        part = nodes[uid]
        kind = part.get("element")
        model = part.get("settings",{})
        count = 1
        if uid != start:
            action = action_type(kind)
            if not action:
                raise ValueError("Unsupported failure action")
            if authored and kind == LOG and (model is None or isinstance(model, dict)):
                values = model or {}
                model = {key: values[key] for key in ("log_type", "message") if key in values}
            step = {"action":action,"model":model}
            if isinstance(label := part.get("name"), str) and label.strip():
                step["display_name"] = label
            if action in ("NativeTerminal","NativeCondition","NativeLog","NativeFunction","NativeWebRequest","NativeCommand"):
                step["kind"] = kind
            if action == "NativeFunction" and kind != native_javascript.INLINE:
                step.update(part=uid, outputs=part.get("outputs"))
                if model is None:
                    step["model"] = {}
            if action == "NativeNotification":
                step["provider"] = PROVIDERS[kind]
            validate(step)
            actions[uid] = step
            if action == "NativeTerminal":
                count = 0
            elif action == "NativeCommand":
                count = native_shell.output_count(step["model"])
                branched = True
            elif action in ("NativeCondition","NativeFunction"):
                count = native_outputs(kind,step["model"],part.get("outputs"))
                branched = True
            elif action == "NativeWebRequest" or action == "NativeNotification" and step["provider"] != "Local":
                count = 2
                branched = True
        order.add(uid)
        edges[uid] = {}
        error = part.get("error_link")
        if error and error != CONNECTION_DEFAULTS:
            target = error.get("target") if isinstance(error,dict) else None
            if (uid == start or not can_route_error(kind,actions[uid]["action"])
                    or not isinstance(target,str) or target not in nodes
                    or error != {"input":1,"output":-1,"target":target}):
                raise ValueError("Unsupported failure error connection")
            edges[uid][-1] = target
            order.add(target,uid)
            if authored:
                pending.append(target)
            branched = True
        links = part.get("links") or []
        if authored:
            for port, link in authored_output_links(links, count):
                target = link.get("target") if link is not None else None
                if isinstance(target, str) and target in nodes:
                    endpoint = target
                    pending.append(target)
                else:
                    endpoint = (uid, port)
                    if link is None:
                        diagnostic = "Execution error: Object reference not set to an instance of an object."
                        result = "Failed"
                    else:
                        diagnostic = f"Couldn't find output, flow completed: {port}"
                        result = "Complete"
                    actions[endpoint] = {"action": "NativeLinkExit", "result": result, "diagnostic": diagnostic}
                    edges[endpoint] = {}
                    branched = True
                edges[uid][port] = endpoint
                order.add(endpoint, uid)
        else:
            for link in links:
                port = link.get("output") if isinstance(link,dict) else None
                target = link.get("target") if isinstance(link,dict) else None
                if (type(port) is not int or not 1 <= port <= count or port in edges[uid]
                        or not isinstance(target,str) or target not in nodes or link.get("input") != 1):
                    raise ValueError("Invalid failure handler connection")
                edges[uid][port] = target
                order.add(target,uid)
    try:
        sorted_nodes = list(order.static_order())
    except CycleError as exc:
        raise ValueError("Unsupported failure flow cycle") from exc
    reached = {start}
    for uid in sorted_nodes:
        if uid not in reached:
            raise ValueError("Disconnected failure handler nodes")
        reached.update(edges[uid].values())
    positions = {uid:i for i,uid in enumerate(sorted_nodes[1:])}
    if node_order is not None:
        node_order.extend(sorted_nodes[1:])
    steps = []
    for uid in sorted_nodes[1:]:
        step = actions[uid]
        if branched:
            step["routes"] = {str(port):positions[target] for port,target in edges[uid].items()}
        steps.append(step)
    return steps


def handler_plans_match(left, right):
    if len(left) != len(right):
        return False
    for previous, current in zip(left, right):
        if previous == current:
            continue
        if "display_name" in previous and "display_name" in current:
            return False
        if {key: value for key, value in previous.items() if key != "display_name"} != {
                key: value for key, value in current.items() if key != "display_name"}:
            return False
    return True


def with_saved_step_names(encoded, source):
    try:
        document = json.loads(source)
        parts = document.get("steps") if isinstance(document, dict) else None
        if not isinstance(parts, list) or not any(isinstance(part, dict) and part.get("name") for part in parts):
            return encoded
        wanted = compile_handler(document, authored=True)
        previous = json.loads(encoded)
    except ValueError:
        return encoded
    if isinstance(previous, list) and previous != wanted and handler_plans_match(previous, wanted):
        return json.dumps(wanted)
    return encoded


def runner_label_text(label):
    label = re.sub(r"Ffmpeg builder ", "FFmpeg Builder: ", label.strip(), flags=re.IGNORECASE)
    return label.replace("  ", " ").strip()


def runner_step_title(identifier, name=None):
    if isinstance(name, str) and name.strip():
        return runner_label_text(name)
    if (separator := identifier.rfind(".")) > 0:
        import elements

        title = elements.short(identifier)
    elif (separator := identifier.rfind(":")) > 0:
        title = identifier[separator + 1:]
    else:
        title = identifier
    return runner_label_text(title)


def entry_step_label(document):
    from interchange import FAILURE_INPUT

    parts = document.get("steps") if isinstance(document, dict) else None
    if isinstance(parts, list):
        for part in parts:
            if isinstance(part, dict) and part.get("element") == FAILURE_INPUT:
                label = part.get("name")
                return (runner_label_text(label) or None) if isinstance(label, str) else None
    return None


def store_entry_step(con, handler, document):
    con.execute("UPDATE failure_flows SET entry_step=? WHERE id=?", (entry_step_label(document), handler))


def refresh_step_names(con):
    handlers = con.execute("""SELECT f.id,f.steps,COALESCE(w.document,i.document),f.entry_step
        FROM failure_flows f LEFT JOIN failure_working_documents w ON w.handler=f.id
        LEFT JOIN native_failure_imports i ON i.handler=f.id
        WHERE w.handler IS NOT NULL OR i.handler IS NOT NULL""").fetchall()
    for handler, encoded, source, saved_entry in handlers:
        try:
            entry = entry_step_label(json.loads(source))
        except ValueError:
            entry = saved_entry
        updated = with_saved_step_names(encoded, source)
        if updated != encoded or entry != saved_entry:
            con.execute("UPDATE failure_flows SET steps=?,entry_step=? WHERE id=?", (updated, entry, handler))


def setup(con):
    con.execute("""CREATE TABLE IF NOT EXISTS deleted_failure_flows(id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,snapshot TEXT NOT NULL,deleted TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    con.execute("CREATE TABLE IF NOT EXISTS native_failure_imports(uid TEXT PRIMARY KEY,handler INTEGER NOT NULL,document TEXT NOT NULL,revisions TEXT NOT NULL)")
    con.execute("CREATE TABLE IF NOT EXISTS failure_working_documents(handler INTEGER PRIMARY KEY, document TEXT NOT NULL)")
    con.execute("""CREATE TABLE IF NOT EXISTS failure_local_revisions(
        id INTEGER PRIMARY KEY, handler INTEGER NOT NULL, name TEXT NOT NULL, steps TEXT NOT NULL, document TEXT)""")
    con.execute("CREATE INDEX IF NOT EXISTS failure_revision_lookup ON failure_local_revisions(handler,id)")
    con.execute("CREATE TABLE IF NOT EXISTS native_notification_payloads(run INTEGER,step INTEGER,model TEXT NOT NULL,PRIMARY KEY(run,step))")


def handler_state(con,handler):
    row = con.execute("""SELECT f.name,f.steps,COALESCE(w.document,i.document)
                         FROM failure_flows f LEFT JOIN native_failure_imports i ON i.handler=f.id
                         LEFT JOIN failure_working_documents w ON w.handler=f.id WHERE f.id=?""",(handler,)).fetchone()
    if row is None:
        raise ValueError("Unknown failure handler")
    return tuple(row)


def record_revision(con,handler,state):
    con.execute("INSERT INTO failure_local_revisions(handler,name,steps,document) VALUES(?,?,?,?)",(handler,*state))


def store_working_document(con, handler, document):
    con.execute("""INSERT INTO failure_working_documents(handler,document) VALUES(?,?)
        ON CONFLICT(handler) DO UPDATE SET document=excluded.document""", (handler, document))
    store_entry_step(con, handler, json.loads(document))


def local_revisions(con, handler):
    return list(con.execute(
        "SELECT name,steps,document FROM failure_local_revisions WHERE handler=? ORDER BY id", (handler,)))


def imported_revisions(con, handler):
    stored = con.execute("SELECT revisions FROM native_failure_imports WHERE handler=?",(handler,)).fetchone()
    return json.loads(stored[0]) if stored else []


def transferred_revision(name, encoded, document):
    revision = {"failureRevision": {"steps": encoded, "document": document}}
    if document:
        revision["blueprint"] = {**json.loads(document), "name": name}
    else:
        revision["name"] = name
        revision["Steps"] = json.loads(encoded)
    return json.dumps(revision)


def transfer_revisions(con, handler, flow, document):
    from flow_lifecycle import record_revision as record_flow_revision

    for saved in imported_revisions(con, handler):
        record_flow_revision(con, flow, saved["name"], transferred_revision(saved["name"], None, json.dumps(saved)))
    for name, encoded, source in local_revisions(con, handler):
        record_flow_revision(con, flow, name, transferred_revision(name, encoded, source))
    name, steps, _ = handler_state(con, handler)
    record_flow_revision(con, flow, name, transferred_revision(name, steps, json.dumps(document)))


def transferred_revisions(con, handler):
    import flow_lifecycle
    from interchange import to_native
    from uuid import UUID

    imported, exported = con.execute("""SELECT i.uid,e.uid FROM failure_export_ids e
        LEFT JOIN native_failure_imports i ON i.handler=e.handler WHERE e.handler=?""", (handler,)).fetchone()
    identity = UUID(imported or exported)
    flow = flow_lifecycle.linked_id(con, str(identity))
    if flow is None:
        return
    for name, encoded in con.execute("SELECT name,steps FROM revisions WHERE flow=? ORDER BY revision", (flow,)):
        revision = json.loads(encoded)
        if isinstance(revision, dict) and "failureRevision" in revision:
            state = revision["failureRevision"]
            preview = revision.get("blueprint") or {"name": name, "Steps": revision["Steps"]}
            yield preview, (name, state["steps"], state["document"])
        else:
            try:
                preview = to_native(name, revision, namespace=identity)
            except (KeyError, ValueError):
                preview = {"name": name, "Steps": revision}
            yield preview, {"flow": flow, "name": name, "steps": encoded}


def revision_catalog(con,handler):
    current = handler_state(con,handler)
    documents = imported_revisions(con,handler)
    states = [None] * len(documents)
    for name,encoded,source in local_revisions(con,handler):
        steps = json.loads(encoded)
        doc = json.loads(source) if source else None
        if doc and handler_plans_match(compile_handler(doc, authored=True), steps):
            preview = {**doc,"name":name}
        else:
            preview = {"name":name,"Steps":steps}
        documents.append(preview)
        states.append((name,encoded,source))
    historical = list(transferred_revisions(con, handler))
    documents = [preview for preview, _ in historical] + documents
    states = [state for _, state in historical] + states
    identity = con.execute("SELECT uid FROM failure_export_ids WHERE handler=?",(handler,)).fetchone()[0]
    stamp = hashlib.sha256(json.dumps([identity,current,documents,states],sort_keys=True).encode()).hexdigest()
    return documents,states,stamp


class RevisionConflict(ValueError):
    pass


def restore_revision(con,handler,index,expected):
    documents,states,stamp = revision_catalog(con,handler)
    if expected != stamp:
        raise RevisionConflict("The handler or its revisions changed. Reopen the revision history.")
    if type(index) is not int or not 0 <= index < len(documents):
        raise ValueError("Unknown failure handler revision")
    target = states[index]
    if isinstance(target, dict):
        return target
    if target is None:
        doc = documents[index]
        name = doc.get("name")
        uid = con.execute("SELECT uid FROM native_failure_imports WHERE handler=?",(handler,)).fetchone()[0]
        if doc.get("id") != uid or not isinstance(name,str) or not name.strip():
            raise ValueError("Invalid failure handler revision")
        target = (name,json.dumps(compile_handler(doc, authored=True)),json.dumps(doc))
    elif target[1] is None:
        name, _, source = target
        target = (name, json.dumps(compile_handler(json.loads(source), authored=True)), source)
    elif target[2]:
        name, encoded, source = target
        target = (name, with_saved_step_names(encoded, source), source)
    current = handler_state(con,handler)
    if current == target:
        return
    record_revision(con,handler,current)
    name,steps,source = target
    con.execute("UPDATE failure_flows SET name=?,steps=? WHERE id=?",(name,steps,handler))
    if source:
        store_working_document(con, handler, source)
    else:
        con.execute("DELETE FROM failure_working_documents WHERE handler=?",(handler,))
        imported = con.execute("SELECT document FROM native_failure_imports WHERE handler=?", (handler,)).fetchone()
        store_entry_step(con, handler, json.loads(imported[0]) if imported else None)


def import_handler(con,doc,revisions):
    steps=compile_handler(doc, authored=True)
    uid=doc["id"]
    previous=con.execute("SELECT handler,document,revisions FROM native_failure_imports WHERE uid=?",(uid,)).fetchone()
    if previous:
        handler,saved,history=previous
        baseline=json.loads(saved)
        if baseline==doc:
            if revisions is not None and json.loads(history)!=revisions:
                con.execute("UPDATE native_failure_imports SET revisions=? WHERE uid=?",(json.dumps(revisions),uid))
                return "revision history updated"
            return "unchanged"
        current=handler_state(con,handler)
        if (json.loads(current[2]) != baseline or current[0] != baseline["name"] or
                not handler_plans_match(json.loads(current[1]), compile_handler(baseline, authored=True))):
            return "local edits; default update deferred"
        if revisions is None:
            revisions=json.loads(history)
            if con.execute("SELECT 1 FROM failure_local_revisions WHERE handler=? LIMIT 1",(handler,)).fetchone():
                record_revision(con,handler,current)
            elif not revisions or revisions[-1]!=baseline:
                revisions.append(baseline)
        con.execute("DELETE FROM failure_working_documents WHERE handler=?",(handler,))
        con.execute("UPDATE failure_flows SET name=?,steps=?,enabled=COALESCE(?,enabled) WHERE id=?",
                    (doc["name"],json.dumps(steps),doc.get("enabled"),handler))
    else:
        handler,=con.execute("INSERT INTO failure_flows(name,steps,is_default,enabled) VALUES(?,?,0,?) RETURNING id",
                             (doc["name"],json.dumps(steps),doc.get("enabled",True))).fetchone()
    con.execute("""INSERT INTO native_failure_imports(uid,handler,document,revisions) VALUES(?,?,?,?)
        ON CONFLICT(uid) DO UPDATE SET handler=excluded.handler,document=excluded.document,revisions=excluded.revisions""",
        (uid,handler,json.dumps(doc),json.dumps(revisions or [])))
    store_entry_step(con, handler, doc)
    return "failure handler"


def save_handler(con, handler, doc, *, rename_only=False):
    if handler is None:
        import_handler(con, doc, None)
        handler, = con.execute("SELECT handler FROM native_failure_imports WHERE uid=?", (doc["id"],)).fetchone()
    else:
        current = handler_state(con, handler)
        steps = current[1] if rename_only else json.dumps(compile_handler(doc, authored=True))
        record_revision(con, handler, current)
        store_working_document(con, handler, json.dumps(doc))
        con.execute("UPDATE failure_flows SET name=?,steps=?,enabled=? WHERE id=?",
                    (doc["name"], steps, doc["enabled"], handler))
    con.execute("UPDATE failure_flows SET is_default=? WHERE id=? AND is_default<>?",
                (doc["default"], handler, doc["default"]))
    return handler


def duplicate_handler(con,handler):
    from uuid import uuid4

    from interchange import rename_parts
    source = con.execute("SELECT name,steps FROM failure_flows WHERE id=?",(handler,)).fetchone()
    if source is None:
        raise ValueError("Unknown failure handler")
    base,steps = source
    number = 2
    while True:
        suffix = f" ({number})"
        name = base[:200-len(suffix)] + suffix
        if not con.execute("SELECT 1 FROM failure_flows WHERE name=? COLLATE NOCASE",(name,)).fetchone():
            break
        number += 1
    actions = json.loads(steps)
    for step in actions:
        if step["action"] in ("Notify","Apprise","Discord","Gotify","Pushbullet","Pushover","Telegram",*chat_notifications.CONFIG):
            step.setdefault("title",base)
    if not con.execute("SELECT 1 FROM native_failure_imports WHERE handler=?",(handler,)).fetchone():
        con.execute("INSERT INTO failure_flows(name,steps,is_default) VALUES(?,?,0)",(name,json.dumps(actions)))
        return
    try:
        doc = export_handler(con,handler)
    except ValueError:
        # Local actions can include literal braces that native graphs cannot encode.
        con.execute("INSERT INTO failure_flows(name,steps,is_default) VALUES(?,?,0)",(name,json.dumps(actions)))
        return
    doc.update(name=name,id=str(uuid4()),revision=1)
    doc.pop("default",None)
    ids = {part["id"]:str(uuid4()) for part in doc["steps"]}
    rename_parts(doc,ids)
    import_handler(con,doc,[])
    if any("action" in step and not step["action"].startswith("Native") for step in actions):
        con.execute("""UPDATE failure_flows SET steps=? WHERE id=(
            SELECT handler FROM native_failure_imports WHERE uid=?)""",(json.dumps(actions),doc["id"]))


def empty_document(identifier, name):
    from uuid import UUID, uuid5

    identity = UUID(identifier)
    entry = dict(id=str(uuid5(identity,"entry")),element="flow.failure_input",
                 inputs=0,outputs=1,type="source",settings={},x=80,y=60)
    return dict(id=str(identity),name=name,revision=1,kind="failure",steps=[entry])


def export_handler(con,handler):
    name,encoded,document = handler_state(con,handler)
    identifier, = con.execute("SELECT uid FROM failure_export_ids WHERE handler=?",(handler,)).fetchone()
    return encode_handler(identifier,name,json.loads(encoded),document)


def encode_handler(identifier, name, steps, document=None):
    from uuid import UUID,uuid5
    from interchange import LOG,LOG_IMAGE,TYPES,native_outputs

    order = []
    if document:
        doc = json.loads(document)
        original = compile_handler(doc,node_order=order,authored=True)
    else:
        doc = empty_document(identifier, name)
        original = []
    doc["name"] = name
    current = list(steps)
    if handler_plans_match(current, original):
        return doc
    for index,step in enumerate(current):
        if step["action"] not in ("Log","Notify",*PROVIDERS.values()):
            continue
        message = step["message"]
        if "{{" in message or "}}" in message:
            raise ValueError("Escaped braces cannot be exported as a native message")
        if step["action"]=="Log":
            action = dict(action="NativeLog",kind=LOG,model={"log_type":2,"message":message})
        else:
            provider = "Local" if step["action"]=="Notify" else step["action"]
            model = {"message":message}
            if provider in ("Local","Discord","Gotify","Pushbullet",*chat_notifications.CONFIG):
                model["title"] = step.get("title",name)
            action = dict(action="NativeNotification",provider=provider,model=model)
        if "routes" in step:
            action["routes"] = step["routes"]
        current[index] = action
    parts = {part["id"]:part for part in doc["steps"]}
    from collections import defaultdict,deque

    def element(step):
        kind = action_element(step)
        if kind is None:
            raise ValueError("This failure action has no native Noctiflux representation")
        return kind

    exact = defaultdict(deque)
    remaining = defaultdict(deque)
    saved_ids = set()
    for uid,step in zip(order,original):
        kind = element(step)
        if native_javascript.name_from_element(kind):
            saved_ids.add(uid)
        else:
            exact[kind,json.dumps(step["model"],sort_keys=True)].append(uid)
    matched = []
    requested_script_ids = set()
    for step in current:
        kind = element(step)
        if native_javascript.name_from_element(kind):
            uid = step["part"]
            if uid in requested_script_ids or uid in parts and uid not in saved_ids:
                raise ValueError("Saved script nodes require distinct part identities")
            requested_script_ids.add(uid)
            matched.append(uid if uid in saved_ids else None)
        else:
            candidates = exact[kind,json.dumps(step["model"],sort_keys=True)]
            matched.append(candidates.popleft() if candidates else None)
    used = set(matched)
    for uid,step in zip(order,original):
        if uid not in used and uid not in saved_ids:
            remaining[element(step)].append(uid)
    bottom = max((p.get("y") or 0 for p in parts.values()),default=0)
    for i,step in enumerate(current):
        kind = element(step)
        if matched[i] is None and remaining[kind]:
            matched[i] = remaining[kind].popleft()
        if matched[i] is None:
            saved = native_javascript.name_from_element(kind)
            uid = step["part"] if saved else str(uuid5(UUID(doc["id"]),f"failure-action:{i}:{kind}"))
            while uid in parts:
                uid = str(uuid5(UUID(uid),"added"))
            label,inputs,outputs,typ,icon = TYPES.get(kind,(step.get("provider"),1,2,"notify",None))
            if step.get("provider")=="Pushbullet":
                icon="svg:pushbullet"
            if saved:
                label,inputs,outputs,typ,icon = saved,1,step["outputs"],"script","svg:javascript"
            elif step["action"] == "NativeCommand":
                outputs = native_shell.output_count(step["model"])
            elif outputs is None or kind == native_javascript.INLINE:
                outputs = native_outputs(kind,step["model"])
            bottom += 100
            parts[uid] = dict(id=uid,element=kind,inputs=inputs,outputs=outputs,type=typ,
                              label=label,x=80,y=bottom,settings=step["model"])
            if icon:
                parts[uid]["icon"] = icon
            doc["steps"].append(parts[uid])
            matched[i] = uid
    start = next(p for p in doc["steps"] if p["element"]=="flow.failure_input")
    keep = set(matched) | {start["id"]}
    doc["steps"] = [p for p in doc["steps"] if p["id"] in keep]
    if not order or matched[0] != order[0]:
        start["links"] = [{"input":1,"output":1,"target":matched[0]}]
    old_steps = {uid:(i,step) for i,(uid,step) in enumerate(zip(order,original))}
    def connections(step,index,uids):
        routes = step.get("routes")
        if routes is None:
            return {"1":uids[index+1]} if index+1 < len(uids) else {}
        return {port:uids[target] for port,target in routes.items()}

    for index,(uid,new) in enumerate(zip(matched,current)):
        part = parts[uid]
        if "display_name" in new:
            part["name"] = new["display_name"]
        if part.get("settings",{}) != new["model"]:
            part["settings"] = new["model"]
            kind = part["element"]
            if new["action"] == "NativeCommand":
                part["outputs"] = native_shell.output_count(new["model"])
            elif kind == native_javascript.INLINE or kind in TYPES and TYPES[kind][2] is None:
                part["outputs"] = native_outputs(kind,new["model"])
        if native_javascript.name_from_element(element(new)):
            part["element"] = new["kind"]
            part["outputs"] = new["outputs"]
        routes = connections(new,index,matched)
        if element(new)==LOG_IMAGE and "2" in routes:
            part["outputs"] = 2
        prior = old_steps.get(uid)
        if prior is None or connections(prior[1],prior[0],order) != routes:
            part["links"] = [{"input":1,"output":int(port),"target":target}
                                         for port,target in routes.items() if port!="-1"]
            if "-1" in routes:
                part["error_link"] = {"input":1,"output":-1,"target":routes["-1"]}
            else:
                part.pop("error_link",None)
    rebuilt_order = []
    rebuilt = compile_handler(doc,node_order=rebuilt_order,authored=True)
    by_uid = {uid:(step,connections(step,i,rebuilt_order))
              for i,(uid,step) in enumerate(zip(rebuilt_order,rebuilt))}
    for i,(uid,step) in enumerate(zip(matched,current)):
        result,edges = by_uid[uid]
        if (any(result.get(k)!=step.get(k) for k in ("kind","action","provider","model","part","outputs"))
                or edges != connections(step,i,matched)):
            raise ValueError("Export would change failure action routing")
    return doc


def send(provider,title,body,model):
    env=os.environ
    config = plugin_settings.current(provider)
    headers={"Content-Type":"application/json"}
    method="POST"
    if provider=="Email":
        import native_email
        return "Delivered" if native_email.send(model["recipients"],title,body)==1 else "Delivery failed"
    if provider=="Discord":
        if config:
            identifier = quote(config.get("webhook_id", ""), safe="")
            token = quote(config.get("webhook_token", ""), safe="")
            url = f"https://discord.com/api/webhooks/{identifier}/{token}" if identifier and token else None
        else:
            url=env.get("NOCTIFLUX_DISCORD_WEBHOOK")
        if not body.strip():return "No message to send"
        message_type = model.get("message_type","standard") or ""
        body = body.replace(r"\r\n","\r\n").replace(r"\n","\n")
        payload = {"username":"Noctiflux","allowed_mentions":{"parse":[]}}
        if message_type.lower()=="basic":
            payload["content"] = body
        else:
            payload["embeds"] = [{"title":title if title.strip() else message_type or "Information",
                                  "description":body,"color":DISCORD_COLORS.get(message_type,2056678)}]
    elif provider=="Gotify":
        url = config.get("server_url") if config else env.get("NOCTIFLUX_GOTIFY_URL")
        token = config.get("access_token") if config else env.get("NOCTIFLUX_GOTIFY_TOKEN")
        if not token or not token.strip() or not url or not url.strip():return "Destination missing"
        if not body.strip():return "No message to send"
        url = url.rstrip("/")
        if not url.endswith("/message"):
            url += "/message"
        headers["X-Gotify-Key"]=token
        priority=model.get("priority",2)
        payload={"title":title if title.strip() else "Noctiflux","message":body,"priority":priority if priority>=0 else 2}
    elif provider=="Apprise":
        if config:
            server, endpoint = config.get("server_url"), config.get("endpoint")
            url = server.rstrip("/") + "/" + endpoint.lstrip("/") if server and endpoint else None
        else:
            url=env.get("NOCTIFLUX_APPRISE_URL")
        if not body.strip():return "No message to send"
        message_type = model.get("message_type")
        payload={"body":body,"tag":";".join(model["tag"]) if model.get("tag") else "all",
                 "type":message_type if message_type and message_type.strip() else "info"}
    elif provider=="Pushbullet":
        token = config.get("api_token") if config else env.get("NOCTIFLUX_PUSHBULLET_TOKEN")
        if not token or not token.strip():return "Destination missing"
        if not body.strip():return "No message to send"
        url="https://api.pushbullet.com/v2/pushes"
        headers["Authorization"]="Bearer "+token
        payload={"type":"note","title":title,"body":body}
    elif provider=="Pushover":
        url="https://api.pushover.net/1/messages.json"
        if config:
            key, user = config.get("api_token"), config.get("user_key")
        else:
            key,user=env.get("NOCTIFLUX_PUSHOVER_TOKEN"),env.get("NOCTIFLUX_PUSHOVER_USER")
        if not key or not key.strip() or not user or not user.strip():return "Destination missing"
        if not body.strip():return "No message to send"
        payload={"token":key,"user":user,"message":body,"priority":model.get("priority",2)}
        if payload["priority"]==2:payload.update(retry=max(30,min(86400,model.get("retry",2))),
                                                  expire=max(1,min(86400,model.get("expire",2))))
        headers["Content-Type"]="application/x-www-form-urlencoded"
    elif provider=="Telegram":
        if config:
            token, chat = config.get("bot_token"), config.get("chat_id")
        else:
            token,chat=env.get("NOCTIFLUX_TELEGRAM_TOKEN"),env.get("NOCTIFLUX_TELEGRAM_CHAT")
        if not token or not token.strip() or not chat or not chat.strip():return "Destination missing"
        url=f"https://api.telegram.org/bot{token}/sendMessage"
        headers["Content-Type"]="application/x-www-form-urlencoded"
        payload={"chat_id":chat,"text":body}
    elif provider in chat_notifications.CONFIG:
        if not body.strip():return "No message to send"
        prepared = chat_notifications.request(provider,config or chat_notifications.from_environment(provider,env),title,body,model)
        if prepared is None:return "Destination missing"
        url,headers,payload,method = prepared
    else:raise ValueError("Unknown notification provider")
    if not url:return "Destination missing"
    data=(urlencode(payload) if provider in ("Pushover","Telegram") else json.dumps(payload)).encode()
    req=Request(url,data=data,headers=headers,method=method)
    try:
        with urlopen(req,timeout=15) as response:
            return "Delivered" if 200<=response.status<300 else "Delivery failed"
    except HTTPError as exc:
        exc.close()
        return "Delivery failed"
    # A malformed address raises HTTPException, whose text can hold the token.
    except (URLError,OSError,ValueError,HTTPException):return "Delivery unknown"
