"""Routes for blueprints and the element palette.

Under the blueprints root (``/blueprints`` in the console, ``/api/blueprints`` for signed clients):

    GET    (root)                 list, with what uses each blueprint
    GET    <id>                   one blueprint
    PUT    (root)                 save
    DELETE <id>                   delete
    POST   delete                 {"ids": [...]}: delete several, all or none
    POST   check                  say whether a blueprint could run
    POST   <id>/enable|disable    switch it on or off
    POST   <id>/rename            {"name": ...}
    POST   <id>/copy              {"as_drop_form": true} to copy a process blueprint as a drop form
    POST   <id>/default           {"default": true|false}, failure blueprints only
    POST   <id>/unlock            let a blueprint that was saved as locked be changed and deleted again
    GET    <id>/export            the blueprint as a file
    POST   export                 {"ids": [...]}: one file, or a ZIP of several
    POST   import                 a blueprint, or {"blueprint": ..., "as_drop_form": true}
    GET    failure-default        the failure blueprint that runs when none is chosen
    POST   restore-starters       {"replace": true} also puts edited starters back
    GET    elements | choices | variables
"""
import json
from uuid import UUID

import blueprint
import elements
import variable_names
import flow_lifecycle
import flow_packages
import public_workflows as workflows

LIMIT = 8 * 1024 * 1024
ACTIONS = ("enable", "disable", "rename", "copy", "default", "unlock")


def saved_elements(con):
    """Saved modules and saved scripts, as elements a blueprint can place."""
    import flow_editor_catalog
    import task_scripts

    rows = []
    for doc in workflows.flow_catalog(con).values():
        if doc.get("kind") == "module":
            row = flow_editor_catalog.subflow_element(doc)
            rows.append(row | {"id": "module:" + doc["id"], "group": "Modules", "icon": None})
    for script in task_scripts.scripts(con, 0):
        row = flow_editor_catalog.script_element(script)
        rows.append(row | {"id": "script:" + script["uid"], "group": "Saved scripts", "icon": None})
    for row in rows:
        labels = [str(label) for label in row.pop("outcome_labels", None) or []]
        row["outcomes"] = [str(number) for number in range(1, max(row.get("outputs") or 0, len(labels)) + 1)]
        row["outcome_labels"] = {str(number): label for number, label in enumerate(labels, 1) if label}
    return rows


def palette(con=None):
    """Describe every element the editor can place."""
    rows = []
    saved = saved_elements(con) if con is not None else []
    for row in sorted([*elements.table().values(), *saved], key=lambda item: (item["group"], item["label"].casefold())):
        entry = {"id": row["id"], "label": row["label"], "group": row["group"], "icon": row.get("icon"),
                 "inputs": row.get("inputs", 0), "outcomes": list(row["outcomes"]), "settings": row["settings"],
                 "defaults": elements.publish_settings(row["id"], row.get("defaults") or {})}
        if row["id"].startswith(("module:", "script:")):
            entry["saved"] = True
            if row.get("outcome_labels"):
                entry["outcome_labels"] = row["outcome_labels"]
        if row.get("type") in ("source", "failure"):
            entry["source"] = True
        for key in ("tabs", "retired", "failure", "plugin"):
            if row.get(key):
                entry[key] = row[key]
        rows.append(entry)
    return rows


def choices(con):
    """The workers, libraries and tags a setting can point at."""
    import agents
    import public_api

    workers = []
    for uid, configured, connected in agents.roster(con):
        name = configured.get("name") or connected.get("name") or (agents.LOCAL_NAME if uid == agents.local_uid() else uid)
        workers.append({"id": uid, "name": name})
    libraries = [{"id": uid, "name": name} for name, uid in con.execute(
        "SELECT name,json_extract(options,'$.library_uid') FROM libraries ORDER BY name") if uid]
    return {"workers": sorted(workers, key=lambda item: item["name"].casefold()), "libraries": libraries,
            "tags": [{"id": tag["uid"], "name": tag["name"]} for tag in public_api.objects(con, "tag")]}


def readiness(con, doc):
    """Say whether a decoded blueprint could run as it stands, and why not."""
    import agent_flow_plans
    import failure_flows
    import graph
    import interchange

    if doc.get("kind") == "failure":
        steps = failure_flows.native.compile_handler(doc, authored=True)
        bundle = failure_flows.named_script_bundle(con, steps)
        problems = [bundle["error"]] if bundle and bundle.get("error") else []
        for step in steps:
            command = failure_flows.command_action(step, bundle)
            if command and (error := failure_flows.command_readiness(command)) and error not in problems:
                problems.append(error)
        return {"runnable": not problems, "problems": problems}
    steps = interchange.from_native(doc)["steps"]
    draft = graph.is_native_draft(steps)
    problems = list(steps.get("diagnostics", []))
    if not draft and (calls := agent_flow_plans.references(doc)):
        catalog, failures = documents(con)
        for reference in calls:
            try:
                child, target, is_failure = workflows.find_saved_flow(catalog, failures, reference)
                if is_failure:
                    if any(agent_flow_plans.flow_target(part) == reference and
                           part["element"] != interchange.GOTO_FLOW for part in doc["steps"]):
                        raise ValueError("Only Jump to Blueprint can lead to a failure handler")
                    interchange.compile_native(target)
                else:
                    graph.snapshot(con, child, allow_disabled=True)
            except ValueError as error:
                problems = [str(error)]
                break
    return {"runnable": not (draft or problems), "problems": problems}


def variables():
    """Every job variable a template can mention, by published name."""
    return sorted(variable_names.NAMES)


def summary(doc, used=()):
    saved = blueprint.encode(doc)
    row = {key: saved[key] for key in ("id", "name", "kind", "enabled", "summary", "icon", "tags", "revision", "default",
                                       "locked") if key in saved} | {"steps": len(saved["steps"])}
    if used:
        row["used_by"] = [{"id": item["uid"], "name": item["name"],
                           "kind": "library" if item["type"].endswith("Library") else "blueprint"} for item in used]
    return row


def listing(con):
    catalog, failures = documents(con)
    linked = workflows.linked_failures(con, failures)
    linked_keys = {doc["id"]: key for key, doc in linked.items()}
    failure_keys = {doc["id"]: linked_keys.get(doc["id"], (1, key)) for key, doc in failures.items()}
    uses = workflows.flow_uses(con, catalog | {failure_keys[doc["id"]]: doc for doc in failures.values()})
    rows = [summary(doc, uses[key]) | {"run": key} for key, doc in catalog.items()]
    rows += [summary(doc, uses[failure_keys[doc["id"]]]) for doc in failures.values()]
    return sorted(rows, key=lambda item: item["name"].casefold())


class Forbidden(Exception):
    pass


def guard_drop(handler, *documents, as_drop=False):
    """Only an administrator may create or change a drop form from the console."""
    actor = getattr(handler, "audit_actor", None)
    if actor is not None and actor[1] != "admin" and (as_drop or any(doc and doc.get("kind") == "drop" for doc in documents)):
        raise Forbidden


def change(con, handler, identifier, action, fields):
    """Enable, disable, rename, copy or mark as default one saved blueprint. Returns the stored document."""
    import native_notifications

    catalog, failures = documents(con)
    key, previous, failure = workflows.find_saved_flow(catalog, failures, identifier)
    route = "/failures" if failure else "/flows"
    guard_drop(handler, previous, as_drop=fields.get("as_drop_form") is True)
    if action == "copy":
        as_drop = fields.get("as_drop_form", False)
        if type(as_drop) is not bool:
            raise ValueError("as_drop_form must be true or false")
        workflows.signed_audit(con, handler, route, "duplicate")
        if previous["kind"] == "drop":
            key = workflows.duplicate_flow(con, key, document=previous, as_drop=as_drop)
            name, encoded = con.execute("SELECT name,steps FROM flows WHERE id=?", (key,)).fetchone()
            return workflows.flow_record(name, encoded, key, workflows.flow_namespace(con))
        return flow_packages.import_flow(con, previous, as_drop=as_drop)
    if action == "default":
        chosen = fields.get("default", True)
        if type(chosen) is not bool:
            raise ValueError("default must be true or false")
        if not failure:
            raise ValueError("Only a failure blueprint can be the default")
        workflows.signed_audit(con, handler, "/failures", "save")
        flow_packages.set_default(con, identifier, chosen)
        return flow_packages.failure_catalog(con)[key]
    if previous["read_only"] and action != "unlock" and not (failure and action in ("enable", "disable")):
        raise ValueError("This blueprint is locked")
    workflows.signed_audit(con, handler, route, "save")
    doc = dict(previous)
    if action == "rename":
        doc["name"] = workflows.valid_name(fields.get("name"))
        if doc["name"] != previous["name"]:
            if failure:
                native_notifications.save_handler(con, key, workflows.flow_revision(doc, previous), rename_only=True)
            else:
                doc = workflows.write_flow(con, key, doc, previous)
        return doc
    if action == "unlock":
        doc["read_only"] = False
        if not previous["read_only"]:
            return doc
        if failure:
            native_notifications.save_handler(con, key, workflows.flow_revision(doc, previous))
            return doc
        return workflows.write_flow(con, key, doc, previous)
    doc["enabled"] = action == "enable"
    if failure:
        con.execute("UPDATE failure_flows SET enabled=? WHERE id=?", (doc["enabled"], key))
        return doc
    return workflows.write_flow(con, key, doc, previous)


def named_ids(values):
    if not isinstance(values, list) or not values or not all(isinstance(value, str) for value in values):
        raise ValueError("Send the ids of one or more blueprints as a list")
    return list(dict.fromkeys(str(UUID(value)) for value in values))


def export(handler, con, identifiers):
    wanted = set(named_ids(identifiers))
    catalog, failures = documents(con)
    rows = [*catalog.values(), *failures.values()]
    selected = [doc for doc in rows if doc["id"] in wanted]
    if len(selected) != len(wanted):
        raise workflows.Missing("No such blueprint")
    return flow_packages.reply_export(handler, selected, rows)


def documents(con):
    catalog = workflows.flow_catalog(con)
    failures = flow_packages.failure_catalog(con)
    return catalog, failures


def serve(handler, con, suffix, body):
    """Answer one request. ``suffix`` is the path after the blueprints root."""
    method = handler.command
    try:
        if method == "GET":
            if suffix == "elements":
                return handler.reply(palette(con))
            if suffix == "choices":
                return handler.reply(choices(con))
            if suffix == "variables":
                return handler.reply(variables())
            if not suffix:
                return handler.reply(listing(con))
            if suffix == "failure-default":
                from failure_flows import DEFAULT_FOR_LOOKUP
                row = con.execute(DEFAULT_FOR_LOOKUP).fetchone()
                doc = flow_packages.failure_catalog(con).get(row[0]) if row else None
                if doc is None:
                    raise workflows.Missing("No default")
                return handler.reply(blueprint.encode(doc))
            if suffix.endswith("/export"):
                return export(handler, con, [suffix.removesuffix("/export")])
            catalog, failures = documents(con)
            _, doc, _ = workflows.find_saved_flow(catalog, failures, str(UUID(suffix)))
            return handler.reply(blueprint.encode(doc))
        if method in ("POST", "PUT") and suffix in ("", "check"):
            if body is None or len(body) > LIMIT:
                raise ValueError("Send one blueprint as JSON")
            # The editor names the revision it opened; a script that sends none is not checked.
            opened = (handler.headers.get("X-Blueprint-Revision") or "").strip()
            loaded_revision = int(opened) if opened.isdecimal() else None
            doc = blueprint.decode(json.loads(body))
            if suffix:
                return handler.reply(readiness(con, doc))
            if sum(part["type"] in ("source", "failure") for part in doc["steps"]) != 1:
                raise blueprint.BlueprintError("A blueprint needs exactly one source step")
            doc["properties"] = workflows.flow_properties(doc["properties"], for_storage=True)
            with con:
                con.execute("BEGIN IMMEDIATE")
                catalog, failures = documents(con)
                try:
                    earlier = workflows.find_saved_flow(catalog, failures, doc["id"])[1] if doc.get("id") else None
                except workflows.Missing:
                    earlier = None
                if (earlier and type(loaded_revision) is int and type(earlier.get("revision")) is int
                        and loaded_revision != earlier["revision"]):
                    # Another tab or person saved since this copy was opened.
                    raise flow_lifecycle.Conflict("This blueprint has a newer revision. Reopen it before saving.")
                guard_drop(handler, doc, earlier)
                stored = workflows.store_document(con, handler, doc, catalog, failures)
            return handler.reply(blueprint.encode(stored))
        if method == "POST" and suffix in ("export", "import", "restore-starters"):
            fields = json.loads(body) if body else {}
            if not isinstance(fields, dict):
                raise ValueError("Send a JSON object")
            if suffix == "export":
                return export(handler, con, fields.get("ids"))
            if suffix == "restore-starters":
                import flow_defaults
                if type(fields.get("replace", False)) is not bool:
                    raise ValueError("replace must be true or false")
                workflows.signed_audit(con, handler, "/flows", "restore")
                with con:
                    con.execute("BEGIN IMMEDIATE")
                    flow_defaults.restore(con, fields.get("replace", False))
                return handler.reply({"restored": True})
            incoming, as_drop = fields, False
            if not blueprint.is_blueprint(fields):
                incoming, as_drop = fields.get("blueprint"), fields.get("as_drop_form", False)
                if type(as_drop) is not bool:
                    raise ValueError("as_drop_form must be true or false")
            doc = blueprint.decode(incoming)
            if isinstance(incoming, dict) and "enabled" not in incoming:
                doc["enabled"] = True
            guard_drop(handler, doc, as_drop=as_drop)
            workflows.signed_audit(con, handler, "/failures" if doc["kind"] == "failure" else "/flows", "import")
            with con:
                con.execute("BEGIN IMMEDIATE")
                stored = flow_packages.import_flow(con, doc, as_drop=as_drop)
            return handler.reply(blueprint.encode(stored), code=201)
        if method == "POST" and suffix.count("/") == 1 and suffix.split("/")[1] in ACTIONS:
            identifier, action = suffix.split("/")
            fields = json.loads(body) if body else {}
            if not isinstance(fields, dict):
                raise ValueError("Send a JSON object")
            with con:
                con.execute("BEGIN IMMEDIATE")
                doc = change(con, handler, str(UUID(identifier)), action, fields)
            return handler.reply(blueprint.encode(doc), code=201 if action == "copy" else 200)
        if (method == "DELETE" and suffix) or (method == "POST" and suffix == "delete"):
            import failure_flows
            several = method == "POST"
            fields = json.loads(body) if several and body else {}
            if not isinstance(fields, dict):
                raise ValueError("Send a JSON object")
            wanted = named_ids(fields.get("ids") if several else [suffix])
            removed = []
            with con:
                con.execute("BEGIN IMMEDIATE")
                catalog, failures = documents(con)
                for identifier in wanted:
                    try:
                        key, doc, failure = workflows.find_saved_flow(catalog, failures, identifier)
                    except workflows.Missing:
                        if several:
                            continue
                        raise
                    if doc["read_only"]:
                        raise ValueError("This blueprint is locked")
                    guard_drop(handler, doc)
                    workflows.signed_audit(con, handler, "/failures" if failure else "/flows", "delete")
                    if failure:
                        failure_flows.remove_handler(con, key)
                    else:
                        version = con.execute("SELECT count(*) FROM revisions WHERE flow=?", (key,)).fetchone()[0]
                        flow_lifecycle.remove(con, key, version, allow_native_subflow_references=True)
                    removed.append(doc["id"])
            return handler.reply({"deleted": removed} if several else {"deleted": removed[0]})
    except Forbidden:
        return handler.reply({"error": "Only an administrator can change drop forms"}, code=403)
    except workflows.Missing:
        return handler.reply({"error": "No such blueprint"}, code=404)
    except flow_lifecycle.Conflict as error:
        return handler.reply({"error": str(error)}, code=409)
    except (ValueError, TypeError, KeyError) as error:
        return handler.reply({"error": str(error)}, code=400)
    return handler.reply({"error": "Unknown blueprint route"}, code=404)
