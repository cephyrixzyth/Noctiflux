"""Prepare immutable workflow definitions for the original processing agent."""

from copy import deepcopy
from hashlib import sha256
import json
import re
from uuid import NAMESPACE_URL, UUID, uuid5

import interchange
from native_builder import PRE_EXECUTE
import native_javascript
import script_documents


ACTIVE = "('Queued','Running','Stopping')"
MARKER = "originalAgentFlowUid"
DOCUMENTS = "originalAgentFlows"
ORIGINAL_PACKAGES = "originalAgentPluginVersions"
SCRIPT_SNAPSHOTS = "originalAgentScripts"
ITERATORS = (interchange.LIST_ITERATOR, interchange.FOLDER_ITERATOR)
MODEL_FLOW_REFERENCES = (*ITERATORS, interchange.GOTO_FLOW)
INLINE_SCRIPT_TYPES = (native_javascript.INLINE, PRE_EXECUTE)
SCRIPT_VARIABLE = re.compile(r"\{[A-Za-z_][A-Za-z0-9_.]*(?:\|[^{}]*)?\}")


def native_document(steps):
    document = steps.get("blueprint") if isinstance(steps, dict) else None
    return document if isinstance(document, dict) else None


def possible(document, *, allow_subflow=False):
    kinds = ("process", "module") if allow_subflow else ("process",)
    if not document or document.get("kind") not in kinds or not document.get("id"):
        return False
    return any(isinstance(part.get("element"), str) and
               (part["element"] in (*MODEL_FLOW_REFERENCES, *INLINE_SCRIPT_TYPES)
                or part["element"] not in interchange.TYPES)
               for part in document.get("steps", []))


def flow_target(part):
    kind = part.get("element")
    if kind in MODEL_FLOW_REFERENCES:
        model = part.get("settings")
        reference = model.get(interchange.target_setting(kind)) if isinstance(model, dict) else None
        key = interchange.flow_uid_key(reference)
        return flow_id(reference[key]) if key else None
    return interchange.subflow_reference(kind)


def references(document):
    return {target for part in document.get("steps", [])
            if (target := flow_target(part))}


def flow_id(value):
    try:
        return str(UUID(value)) if isinstance(value, str) else None
    except ValueError:
        return None


def saved_failures(con):
    from flow_packages import failure_catalog

    if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='failure_flows'").fetchone():
        return {}
    return failure_catalog(con)


def trusted_failure_command(kind, model):
    from native_shell import COMMAND_TYPES, approved, output_count

    language = COMMAND_TYPES.get(kind) if isinstance(kind,str) else None
    if language is None:
        return True
    # Original agents substitute variables into the code before executing it.
    return (output_count(model) is not None and not SCRIPT_VARIABLE.search(model["code"])
            and approved(model["code"], language))


def trusted_scripts(bundle):
    from native_shell import approved

    return (all(approved(doc["code"], doc["language"]) for doc in bundle["documents"].values())
            and all(approved(code, 0) for code in bundle["modules"].values())
            and all(approved(code, 0) for code in bundle.get("inlineSources", ())))


def unavailable_shared_alias(key):
    return "NoctifluxUnavailable_" + sha256(key.encode()).hexdigest()


def rewrite_script_imports(code, aliases, module=""):
    references, dynamic, module_metadata = script_documents.module_references(code, flow=not module)
    if module_metadata:
        raise ValueError("Module metadata cannot be pinned for the original agent")
    if not module and any(not code.startswith("import", ref.statement_start) for ref in references):
        raise ValueError("Only Shared modules can re-export dependencies")
    edits = []
    for ref in references:
        specifier = ref.specifier if module else script_documents.flow_import_specifier(ref.specifier)
        key = native_javascript.shared_key(specifier, module)
        if key not in aliases and module:
            # Optional dynamic dependencies may contain a missing static dependency.
            # The original loader must not resolve an unpinned live script instead.
            alias = unavailable_shared_alias(key)
        else:
            alias = aliases[key]
        edits.append((ref.start, ref.end, ("./" if module else "Shared/") + alias + ".js"))
    parent = module.rpartition("/")[0] if module else "Shared"
    return script_documents.rewrite_module_source(code, dynamic, edits, aliases=aliases, parent=parent)


def pinned_scripts(bundle, plans):
    from native_shell import SAVED_SCRIPT_TYPES

    if not bundle or not trusted_scripts(bundle):
        return {}, [], {}
    if any(node.get("native") in SAVED_SCRIPT_TYPES.values()
           for plan in plans for node in plan["nodes"]):
        return {}, [], {}
    modules = bundle["modules"]
    module_aliases = {}
    shared = []
    if modules:
        encoded = json.dumps(modules, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
        revision = sha256(encoded.encode("ascii")).hexdigest()
        ids = {key: uuid5(NAMESPACE_URL, f"noctiflux:agent-shared:{revision}:{key}") for key in sorted(modules)}
        module_aliases = {key: "NoctifluxPinned_" + uid.hex for key, uid in ids.items()}
        for key, uid in ids.items():
            code = rewrite_script_imports(modules[key], module_aliases, key)
            shared.append(dict(uid=str(uid), name=module_aliases[key],
                               code=code, type=2, language=0))
        if bundle.get("dynamicImports"):
            missing = {target for key, source in modules.items()
                       for ref in script_documents.module_references(source)[0]
                       if (target := native_javascript.shared_key(ref.specifier, key)) not in module_aliases}
            for target in sorted(missing):
                name = unavailable_shared_alias(target)
                uid = uuid5(NAMESPACE_URL, "noctiflux:unavailable-shared:" + target)
                code = "throw Error(" + json.dumps("Shared script is unavailable: " + target) + ");"
                shared.append(dict(uid=str(uid), name=name, code=code, type=2, language=0))
    snapshots, aliases = {}, {}
    for name, document in bundle["documents"].items():
        source = document["code"]
        language = document["language"]
        if language and SCRIPT_VARIABLE.search(source):
            return {}, [], {}
        key = document["uid"]
        if key not in snapshots:
            if not language:
                document = {**document, "code": rewrite_script_imports(source, module_aliases)}
            encoded = json.dumps(document, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
            uid = str(uuid5(UUID(key), "noctiflux:agent-script:" + sha256(encoded.encode("ascii")).hexdigest()))
            snapshots[key] = {**document, "uid": uid}
        aliases[name] = snapshots[key]
    inline = {code: rewrite_script_imports(code, module_aliases) for code in bundle.get("inlineSources", ())}
    return aliases, shared, inline


def pin_failure_assignment(steps, document):
    document = {**document, "default":False}
    plan = {**steps, "blueprint":document}
    if not all(trusted_failure_command(part.get("element"),part.get("settings"))
               for part in document["steps"]):
        return plan
    published = deepcopy(document)
    if bundle := steps.get("failureScriptBundle"):
        from failure_flows import function_node

        if "error" in bundle:
            return plan
        functions = [function_node(step) for step in steps["assignedFailure"] if step["action"] == "NativeFunction"]
        try:
            aliases, shared, inline = pinned_scripts(bundle,[{"nodes":functions}])
        except (KeyError, ValueError):
            return plan
        if not aliases:
            return plan
        for part in published["steps"]:
            element = part["element"]
            if (name := native_javascript.name_from_element(element)) and (script := aliases.get(name.lower())):
                part["element"] = "Script:" + script["uid"]
            elif element == native_javascript.INLINE and (code := (part.get("settings") or {}).get("code")) in inline:
                part["settings"]["code"] = inline[code]
        snapshots = {script["uid"]:script for script in (*aliases.values(),*shared)}
        plan[SCRIPT_SNAPSHOTS] = list(snapshots.values())
        payload = (published,snapshots)
    else:
        payload = document
    digest = sha256(json.dumps(payload,sort_keys=True).encode()).hexdigest()
    alias = str(uuid5(UUID(document["id"]), "noctiflux:assigned-failure:"+digest))
    return {**plan, MARKER:alias, DOCUMENTS:[{**published,"id":alias}]}


def configured_bundle(con):
    documents, scripts = {}, {}
    filedrop_transfers = set()
    identity = f"json_extract(steps,'$.{MARKER}')"
    for encoded, in con.execute(f"""SELECT MIN(steps) FROM jobs WHERE status IN {ACTIVE}
                                  AND {identity} IS NOT NULL GROUP BY {identity}"""):
        plan = json.loads(encoded)
        for document in plan[DOCUMENTS]:
            documents[document["id"]] = document
        if plan.get("blueprint", {}).get("kind") == "process":
            filedrop_transfers.update(doc["id"] for doc in plan[DOCUMENTS] if doc.get("kind") == "drop")
        for script in plan.get(SCRIPT_SNAPSHOTS, ()):
            scripts[script["uid"]] = script
    return documents, scripts.values(), filedrop_transfers


def configured_documents(con):
    return configured_bundle(con)[0].values()


def queued_native_documents(steps):
    if not isinstance(steps, dict):
        return ()
    return steps.get(DOCUMENTS) or tuple(
        doc for plan in steps.get("definitions", {"root": steps}).values() if (doc := native_document(plan)))


def missing_goto_parts(steps):
    documents = queued_native_documents(steps)
    targets = {flow_id(doc.get("id")) for doc in documents}
    return {part["id"].casefold(): part for doc in documents for part in doc.get("steps", ())
            if part.get("element") == interchange.GOTO_FLOW
            and (reference := flow_target(part)) and reference not in targets}


def goto_transfer_parts(steps, target_type):
    documents = queued_native_documents(steps)
    targets = {flow_id(doc.get("id")) for doc in documents if doc.get("kind") == target_type}
    return {part["id"].casefold() for doc in documents for part in doc.get("steps", ())
            if part.get("element") == interchange.GOTO_FLOW and flow_target(part) in targets}
