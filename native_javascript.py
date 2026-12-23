"""Function and saved Flow script execution."""
from copy import deepcopy
from decimal import Decimal
import json
import os
import math
import posixpath
import platform
import re
import sys

import script_documents
from pathlib import Path
from time import monotonic
from uuid import UUID

# Seconds one web request from a blueprint script may take.
HTTP_TIME = 100

from native_variables import Double, FOLDER_VARIABLE_SCOPE, assign_workflow_value, expand, format_value, lookup, workflow_items

INLINE = "function.javascript"
PARAMETER_CAPABILITY = "namedJavaScriptParameters"
PARAMETER_HEADER = "X-Named-JavaScript-Parameters"
SCOPE_CAPABILITY = "namedJavaScriptScope"
SCOPE_HEADER = "X-Named-JavaScript-Scope"
IMPORT_CAPABILITY = "extendedJavaScriptImports"
IMPORT_HEADER = "X-Extended-JavaScript-Imports"
DYNAMIC_CAPABILITY = "dynamicJavaScriptImports"
DYNAMIC_HEADER = "X-Dynamic-JavaScript-Imports"
SCRIPTS = object()
PARAMETERS = object()
BUILDER_MODEL = "FfmpegBuilderModel"


def name_from_element(kind):
    if isinstance(kind,str) and kind.lower().startswith("script:"):
        name = kind[7:]
        if name.strip() and len(name)<=200 and not any(ord(c)<32 for c in name):
            return name
    return None


def output_count(kind, model, declared=None):
    if not isinstance(model,dict):
        return None
    if name_from_element(kind):
        return declared if type(declared) is int and 0<=declared<=255 else None
    code, count = model.get("code"),model.get("outputs")
    if set(model)<={"code","outputs"} and (code is None or isinstance(code,str) and len(code.encode())<=128*1024):
        return count if type(count) is int and 1<=count<=255 else None
    return None


def inline_node(node):
    from native_url import supports
    return node.get("native")==INLINE and not supports(INLINE,node.get("model",{}))


def saved_document(kind, bundle):
    if name := name_from_element(kind):
        return (bundle or {}).get("documents", {}).get(name.lower())
    return None


def is_part_parameter_key(key):
    if not isinstance(key, str):
        return False
    part, separator, name = key.partition(".")
    if not separator or not script_documents.NAME.fullmatch(name):
        return False
    try:
        return str(UUID(part)) == part
    except ValueError:
        return False


def shared_key(specifier, module=""):
    if specifier.startswith(("./", "../")):
        specifier = posixpath.normpath(posixpath.join(posixpath.dirname(module), specifier))
    return specifier.removesuffix(".js")


def queue_bundle(con, plans, *, record_inline=False):
    from native_builder import PRE_EXECUTE
    import task_scripts
    nodes = [node for plan in plans if isinstance(plan,dict) for node in plan.get("nodes",[])]
    saved = [name_from_element(node.get("native")) for node in nodes]
    needed = {name.lower() for name in saved if name}
    inline = list(dict.fromkeys(node["model"].get("code") or "" for node in nodes
                               if inline_node(node) or node.get("native") == PRE_EXECUTE))
    if not needed and not inline:
        return None
    documents = task_scripts.scripts(con, 0)
    files = {doc["name"].lower():doc for doc in documents if doc["name"].lower() in needed}
    files.update({doc["uid"].lower():doc for doc in documents if doc["uid"].lower() in needed})
    for name in sorted(needed-files.keys()):
        raise ValueError(f"Flow script is missing: {name}")
    for node,name in zip(nodes,saved):
        if name:
            doc = files[name.lower()]
            if len(node["ports"])!=len(doc["outputs"]):
                raise ValueError(f"Reopen the flow to update the outputs for {name}")
    known = task_scripts.shared_modules(con)
    modules = {}
    sources = {doc["code"] for doc in files.values() if not doc.get("language")}
    sources.update(inline)
    required, optional = [], []
    extended_imports = dynamic_imports = all_shared = False

    def capture_dynamic(references, module=""):
        nonlocal dynamic_imports, all_shared
        dynamic_imports |= bool(references)
        for specifier, _ in references:
            if specifier is None:
                all_shared = True
            elif script_documents.dynamic_shared_path(specifier):
                target = specifier if module else script_documents.flow_import_specifier(specifier)
                optional.append(shared_key(target, module))

    for source in sorted(sources):
        references = script_documents.flow_imports(source)
        required.extend(shared_key(script_documents.flow_import_specifier(ref.specifier)) for ref in references)
        extended_imports |= script_documents.requires_extended_imports(source, references)
        _, dynamic, _ = script_documents.module_references(source, flow=True)
        capture_dynamic(dynamic)
    while required or optional:
        if not required and all_shared:
            break
        pending = required if required else optional
        target = pending.pop()
        if target in modules:
            continue
        if target not in known:
            if pending is required:
                raise ValueError(f"Shared script is unavailable: {target}")
            continue
        code = modules[target] = known[target]
        references, dynamic, _ = script_documents.module_references(code)
        pending.extend(shared_key(ref.specifier, target) for ref in references)
        capture_dynamic(dynamic, target)
    if all_shared:
        modules.update(known)
    bundle = dict(documents=files, modules=modules)
    if extended_imports:
        bundle["extendedImports"] = True
    if dynamic_imports:
        bundle["dynamicImports"] = True
    if record_inline and inline:
        bundle["inlineSources"] = inline
    return bundle


def serializable(source):
    result = {}
    for key, value in workflow_items(source):
        try:
            result[key] = json.loads(json.dumps(value, allow_nan=False))
        except (TypeError, ValueError):
            continue
    return result


def variable_tree(variables):
    nested = {}
    for key,value in sorted(serializable(variables).items(),key=lambda item:item[0].count(".")):
        path = key.split(".")
        current = nested
        for field in path[:-1]:
            if not isinstance(current.get(field),dict):
                current[field] = {}
            current = current[field]
        current[path[-1]] = value
    return nested


class ScriptObject(dict):
    def __str__(self):
        return "System.Dynamic.ExpandoObject"


class ScriptArray(list):
    def __str__(self):
        return "System.Object[]"


def script_value(value):
    if isinstance(value,dict):
        return ScriptObject((key,script_value(part)) for key,part in value.items())
    if isinstance(value,list):
        return ScriptArray(script_value(part) for part in value)
    if type(value) in (int,float):
        return Double(value)
    return value


_MISSING = object()


def update_variables(variables,before,after, convert=lambda value: value):
    original_keys = {key for key in variables if isinstance(key, str)}
    alias_parents = {key[:index] for key in original_keys for index, char in enumerate(key) if char == "."}

    def without_aliased_members(previous, updated, key):
        result = dict(updated)
        for name in previous.keys() | updated.keys():
            path = key + "." + name
            if path in original_keys:
                if name in previous:
                    result[name] = previous[name]
                else:
                    result.pop(name, None)
            elif path in alias_parents and isinstance(previous.get(name),dict) and isinstance(updated.get(name),dict):
                result[name] = without_aliased_members(previous[name], updated[name], path)
        return result

    def change(previous,updated,key):
        if isinstance(previous,dict) and isinstance(updated,dict):
            if ((key == "video_info.details" and key in variables)
                    or isinstance(variables.get(key), ScriptObject) and key not in alias_parents):
                if previous == updated and set(duration_paths(previous)) == set(duration_paths(updated)):
                    return False
                assign_workflow_value(variables, key, convert(updated))
                return True
            changed = False
            for name in previous.keys()|updated.keys():
                changed |= change(previous.get(name,_MISSING),updated.get(name,_MISSING),key+"."+name)
            if changed and isinstance(variables.get(key),dict):
                original = variables[key]
                value = without_aliased_members(original, updated, key) if key in alias_parents else updated
                assign_workflow_value(variables, key, convert(value))
            return changed
        if type(previous) is type(updated):
            if isinstance(previous,list):
                if (json.dumps(previous,sort_keys=True)==json.dumps(updated,sort_keys=True)
                        and set(duration_paths(previous)) == set(duration_paths(updated))):
                    return False
            elif previous==updated:
                return False
        if updated is _MISSING:
            for name in list(variables):
                if isinstance(name,str) and (name==key or name.startswith(key+".")):
                    variables.pop(name)
        else:
            for name in list(variables):
                if isinstance(name,str) and name.startswith(key+"."):
                    variables.pop(name)
            assign_workflow_value(variables, key, convert(updated))
        return True
    keys = dict.fromkeys((*before, *after))
    for key in sorted(keys, key=lambda name: name.count(".")):
        change(before.get(key,_MISSING),after.get(key,_MISSING),key)


def arguments(doc, model, variables, part_id):
    try:
        part_id = str(UUID(part_id))
    except ValueError:
        pass
    args = []
    for param in doc["parameters"]:
        name = param["name"]
        key = f"{part_id}.{name}"
        if key in variables:
            args.append(variables[key])
            continue
        value = model.get(name)
        if isinstance(value, str) and value.strip():
            value = expand(value, variables, strip_missing=False)
        elif isinstance(value, dict):
            # The reference exposes a saved JSON object as its JsonElement kind.
            value = {"ValueKind": 1}
        args.append(value)
    return args


def duration_paths(value, path=()):
    from native_media import VideoTimeSpan

    if isinstance(value, VideoTimeSpan):
        yield path
    elif isinstance(value, dict):
        for key, item in value.items():
            if isinstance(key, str):
                components = (key,) if path else tuple(key.split("."))
                yield from duration_paths(item, path + components)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from duration_paths(item, path + (str(index),))


def builder_duration_paths(model):
    """Where the builder model keeps a duration as text."""
    if not isinstance(model, dict):
        return
    from native_media import TIME_SPAN

    def held(container, key, *path):
        if isinstance(container, dict) and isinstance(container.get(key), str) and TIME_SPAN.fullmatch(container[key]):
            yield (BUILDER_MODEL, *path, key)

    def members(container, key):
        items = container.get(key) if isinstance(container, dict) else None
        return enumerate(items) if isinstance(items, list) else ()

    yield from held(model, "CutDuration")
    yield from held(model, "StartTime")
    info = model.get("VideoInfo")
    for kind in ("VideoStreams", "AudioStreams"):
        for index, stream in members(info, kind):
            yield from held(stream, "Duration", "VideoInfo", kind, str(index))
        for index, track in members(model, kind):
            if isinstance(track, dict):
                yield from held(track.get("Stream"), "Duration", kind, str(index), "Stream")
    for index, chapter in members(info, "Chapters"):
        yield from held(chapter, "Start", "VideoInfo", "Chapters", str(index))
        yield from held(chapter, "End", "VideoInfo", "Chapters", str(index))


def duration_slot(tree, path):
    def member(container, key):
        if not isinstance(key, str):
            return None
        if isinstance(container, dict):
            return key if key in container else None
        if isinstance(container, list) and key.isascii() and key.isdecimal():
            if len(key) <= len(str(len(container))):
                index = int(key)
                if index < len(container):
                    return index
        return None

    current = tree
    for key in path[:-1]:
        slot = member(current, key)
        if slot is None:
            return None
        current = current[slot]
    slot = member(current, path[-1])
    return None if slot is None else (current, slot)


def durations_as_seconds(tree, paths):
    """A script reads each duration as a number of seconds."""
    from native_media import duration_ticks

    for path in paths:
        if found := duration_slot(tree, path):
            container, slot = found
            try:
                container[slot] = duration_ticks(container[slot]) / 10_000_000
            except (TypeError, ValueError):
                continue


def restore_durations(tree, paths, typed=True):
    """Store the seconds a script returns as the duration text the other steps read."""
    from native_media import VideoTimeSpan, duration_ticks

    for path in paths:
        if not (found := duration_slot(tree, path)):
            continue
        container, slot = found
        value = container[slot]
        if type(value) in (int, float) and math.isfinite(value) and abs(value) < 2**40:
            value = VideoTimeSpan(value)
            container[slot] = value if typed else str(value)
        elif typed and type(value) is str:
            try:
                duration_ticks(value)
            except ValueError:
                continue
            container[slot] = str.__new__(VideoTimeSpan, value)



def script_original_size(value):
    if type(value) in (bool, int):
        size = int(value)
    elif type(value) is float and math.isfinite(value):
        size = round(value)
    elif isinstance(value, str) and re.fullmatch(r"[+-]?[0-9]{1,19}", value.strip()):
        size = int(value)
    else:
        size = None
    if size is None or not -(2**63) <= size < 2**63:
        raise ValueError("No public methods with the specified arguments were found.")
    return size

PLATFORM_FLAGS = ("IsWindows", "IsLinux", "IsMac", "IsArm", "IsDocker")
RUNNER_PATHS = ("TempPath", "TempPathHost", "LibraryPath", "RelativeFile")
RUNNER_FLAGS = (*PLATFORM_FLAGS, "IsDirectory")


def runner_platform():
    from native_media import in_docker

    return dict(IsWindows=sys.platform == "win32", IsLinux=sys.platform.startswith("linux"),
                IsMac=sys.platform == "darwin", IsArm=platform.machine().lower().startswith(("arm", "aarch64")),
                IsDocker=in_docker())


def runner_context(uid, workspace, library_path=None, relative=None, *, directory=False, plugin_names=None):
    from native_files import script_mapping_rules

    leaf = f"Runner-{uid}"
    path = Path(workspace).resolve() / leaf
    host_root = os.environ.get("TempPathHost")
    return dict(RunnerUid=uid, TempPath=str(path), TempPathHost=str(Path(host_root) / leaf if host_root else path),
                LibraryPath=library_path, RelativeFile=relative, IsDirectory=directory,
                PathMappings=script_mapping_rules(), PluginNames=plugin_names or ["Basic"], **runner_platform())


def read_runner_context(value):
    if not isinstance(value, dict) or value.keys() - {"PathMappings", "PluginNames"} != {"RunnerUid", *RUNNER_PATHS, *RUNNER_FLAGS}:
        return None
    names = value.get("PluginNames", [])
    if not isinstance(names, list) or any(not isinstance(name, str) or len(name) > 4096 for name in names):
        return None
    rules = value.get("PathMappings", {})
    if (not isinstance(rules, dict) or any(not isinstance(target, str) for target in rules.values())
            or any(not isinstance(source, str) or "\0" in source + target or len(source + target) > 8192
                   for source,target in rules.items())):
        return None
    try:
        uid = str(UUID(value["RunnerUid"]))
    except (TypeError, ValueError, AttributeError):
        return None
    if any(type(value[key]) is not bool for key in RUNNER_FLAGS):
        return None
    for key in RUNNER_PATHS:
        text = value[key]
        if not isinstance(text, str):
            if text is None and key in ("LibraryPath", "RelativeFile"):
                continue
            return None
        if len(text) > 4096 or any(ord(char) < 32 for char in text):
            return None
        if key in ("TempPath", "TempPathHost") and text.replace(chr(92), "/").rsplit("/", 1)[-1] != f"Runner-{uid}":
            return None
    return {**value, "RunnerUid": uid}


def apply_workflow_metadata(identities, prior, document):
    from native_plugins import metadata_changes_from_script, save_metadata_snapshot

    def ordered(name):
        value = document.get(name)
        if value is None:
            return None
        keys = document.get(name + "Keys")
        if not isinstance(value, dict) or not isinstance(keys, list) or any(not isinstance(key, str) for key in keys):
            raise ValueError("Invalid workflow metadata result")
        if len(keys) != len(value) or set(keys) != value.keys():
            raise ValueError("Invalid workflow metadata keys")
        return {key: value[key] for key in keys}

    original = ordered("original")
    current = ordered("current")
    same = bool(original is not None and document.get("same"))
    if same:
        current = original
    if same == prior["same"] and all(
        value == prior[name] and list(value or {}) == list(prior[name] or {})
        for name, value in (("original", original), ("current", current))
    ):
        return
    types = {}

    def collect(value, old, path):
        if isinstance(value,dict):
            old = old if isinstance(old,dict) else {}
            for name,item in value.items():
                escaped = name.replace("~","~0").replace("/","~1")
                collect(item,old.get(name),path+"/"+escaped)
        elif isinstance(value,list):
            old = old if isinstance(old,list) else []
            for index,item in enumerate(value):
                collect(item,old[index] if index<len(old) else None,f"{path}/{index}")
        elif value==old and type(value) is type(old):
            if path in prior["types"]:
                types[path] = prior["types"][path]
        elif type(value) in (int,float):
            types[path] = "double"

    for name,value in (("original",original),("current",current)):
        collect(value,prior[name],name)
    save_metadata_snapshot(identities,dict(original=original,current=current,same=same,types=types))
    metadata_changes_from_script(prior,identities)


def run_flow_code(code, variables, path, original, log, *, arguments=None, entry=False, ffmpeg_args=None,
                  working_reference=None, parameter_names=None, retain_on_error=False,
                  keep_failed_updates=False, working_file_access=None, runner=None, working_directory=None,
                  on_step_info=None, cancelled=None):
    import task_scripts
    from file_properties import ACCESS, ANNOTATION_ACTIONS, TAG_IDENTIFIER_ACTIONS, TAG_NAME_ACTIONS
    from graph import _FOLDER_INPUT_SIZE, _RUN_IDENTITIES, _WORKING_SIZES
    from native_plugins import metadata_payload
    from public_statistics import RECORD_ACTIONS

    from native_shell import FlowProcesses, approved

    bundle = variables.get(SCRIPTS,{})
    modules = bundle.get("modules") or {}
    processes = None
    if approved(code,0) and all(approved(source,0) for source in modules.values()):
        processes = FlowProcesses(Path(__file__).resolve().parent, cancelled)
    flat = FOLDER_VARIABLE_SCOPE in variables
    tree = serializable(variables) if flat else variable_tree(variables)
    # Durations are stored as text. A script reads and writes them as seconds.
    spans = []
    for name, value in workflow_items(variables):
        if name != BUILDER_MODEL:
            prefix = (name,) if name in tree else tuple(name.split("."))
            spans.extend(duration_paths(value, prefix))
    builder_spans = list(builder_duration_paths(tree.get(BUILDER_MODEL)))
    script_tree = tree
    if spans or builder_spans:
        script_tree = deepcopy(tree)
        durations_as_seconds(script_tree, spans + builder_spans)
    temp = str(Path(original).parent)
    context = (runner if runner is not None else
               dict(TempPath=temp, TempPathHost=temp, RunnerUid=None,
                    RelativeFile=variables.get("libraryFile.RelativePath"), LibraryPath=variables.get("library.path"),
                    IsDirectory=Path(path).is_dir(),
                    **runner_platform()))
    facts = {key:value for key,value in context.items() if key not in ("PathMappings", "SplitScratch")}
    size = variables.get("file.size", 0)
    size, last_valid_size = variables.get(_WORKING_SIZES, (size, size if isinstance(size, (int, float)) and size > 1 else 0))
    flow = dict(**facts, TempPathName=context["TempPath"].replace(chr(92), "/").rsplit("/", 1)[-1],
                FileName=variables.get("file.original.path",str(original)),
                WorkingFile=working_reference or (variables.get("file.path", str(path))
                                                  if working_file_access else str(path)),
                WorkingFileName=Path(working_reference).name if working_reference else variables.get("file.name",Path(path).name),
                WorkingFileSize=0 if working_reference else size, LastValidWorkingFileSize=last_valid_size,
                OriginalIsDirectory=_FOLDER_INPUT_SIZE in variables)
    from native_url import tool

    tool_paths = {}
    for name in ("ffmpeg","ffprobe"):
        try:
            tool_paths[name] = tool("NOCTIFLUX_" + name.upper(), name)
        except ValueError:
            continue
    flow["ConfiguredToolPaths"] = tool_paths
    identities = variables.setdefault(_RUN_IDENTITIES, {})
    prior_metadata = metadata_payload(identities)
    flow["WorkflowMetadata"] = {
        **prior_metadata,
        **{name+"Keys":list(prior_metadata[name]) for name in ("original", "current")
           if prior_metadata[name] is not None},
    }
    flow["VariableKeys"] = [name for name, _ in workflow_items(variables)]
    parent_keys = {key[:index] for key in flow["VariableKeys"] for index, char in enumerate(key) if char == "."}
    aliases = {name:value for name,value in serializable({key:variables[key] for key in parent_keys & variables.keys()}).items()
               if value != lookup(tree, name)}
    if aliases:
        flow["VariableAliases"] = aliases
    flow["ProcessorCount"] = getattr(os, "process_cpu_count", os.cpu_count)() or 1
    override = os.environ.get("CPU_THREADS", "").strip()
    if re.fullmatch(r"[+-]?[0-9]{1,10}", override):
        threads = int(override)
        if -(2**31) <= threads < 2**31:
            flow["CpuThreadsOverride"] = threads
    if working_directory is not None:
        flow["IsDirectory"] = working_directory
    properties = variables.get(ACCESS)
    def cache_access(message):
        return properties("script-cache", None, message)

    def notification_access(message):
        return properties("notify", message["title"], [message["severity"], message["message"]])

    def file_property_access(message):
        action = message.get("action")
        name, value = message.get("name"), message.get("value")
        if action == "step-info":
            steps, expiry = message.get("steps"), message.get("expiry")
            if not isinstance(name, str) or type(steps) is not int or not -(2**31) <= steps < 2**31:
                raise ValueError("Expected a name and a number of steps")
            if expiry is not None and type(expiry) not in (int, float):
                raise ValueError("Expected expiry as a number of seconds")
            if on_step_info:
                on_step_info(name, value, steps, expiry)
            return None
        if action in TAG_NAME_ACTIONS or action in TAG_IDENTIFIER_ACTIONS or action in ANNOTATION_ACTIONS.values():
            return properties(action,None,value) if properties else None
        if action in RECORD_ACTIONS:
            return properties(action,name,value) if properties else None
        if action == "set-script-meta-reference":
            from public_metadata import script_project

            if not isinstance(value,dict) or not isinstance(value.get("metadata"),dict):
                raise ValueError("Invalid script media reference")
            metadata = value["metadata"]
            if type(seconds := metadata.get("duration")) in (int, float):
                from native_media import VideoTimeSpan

                metadata = {**metadata, "duration": str(VideoTimeSpan(seconds))}
            payload = {**value, "metadata":script_project(metadata)}
            return properties("set-meta-reference",None,payload) if properties else None
        if action == "set-original-size":
            size = script_original_size(value)
            properties(action, None, size)
            amount, unit = format_value(size, "size").split(" ", 1)
            return f"{Decimal(amount):.2f} {unit}"
        if action == "get" and name is None:
            raise ValueError("Value cannot be null. (Parameter 'key')")
        if action not in ("get", "set") or not isinstance(name, str):
            raise ValueError("Invalid property request")
        if not name or (action == "set" and not name.strip()):
            return None
        if isinstance(value, str) and not value.strip():
            value = None
        return properties(action, name, value)

    def apply_raw_variables(state, raw):
        if isinstance(raw, dict):
            for name,value in raw.items():
                if name in aliases and name in state and value != aliases[name]:
                    state[name] = script_value(value)

    def format_script_variables(message):
        text = message.get("text")
        snapshot = message.get("variables")
        strip_missing = message.get("stripMissing")
        if not isinstance(text,str) or not isinstance(snapshot,dict) or type(strip_missing) is not bool:
            raise ValueError("Invalid script variable format request")
        before = deepcopy(tree) if spans else tree
        restore_durations(before, spans)
        restore_durations(snapshot, spans)
        restore_durations(snapshot, builder_spans, typed=False)
        state = dict(variables)
        update_variables(state, before, snapshot, script_value)
        if flat:
            state[FOLDER_VARIABLE_SCOPE] = state[FOLDER_VARIABLE_SCOPE] - snapshot.keys()
        apply_raw_variables(state, message.get("rawVariables"))
        return expand(text, state, strip_missing=strip_missing)

    import script_files
    import webhook_http

    roots = []

    def file_access(message):
        if not roots:
            # Asked once, at the first file call: the working folder, the job's library, then the other libraries.
            folders = [temp, variables.get("library.path")]
            if properties:
                from file_properties import SCRIPT_LIBRARIES

                try:
                    folders += script_files.on_this_worker(properties(SCRIPT_LIBRARIES, None, None))
                except (OSError, ValueError):
                    log("Warn: The list of libraries is unavailable, so files reaches only this job's folders")
            roots.extend(script_files.job_roots(*folders))
        return script_files.run(None, None, message, roots=roots)

    def http_access(message):
        return webhook_http.request(None, monotonic() + HTTP_TIME, message)

    def log_script(message):
        level,_,content = message.partition(" ")
        log(level.title()+": "+content)

    result = task_scripts.run_engine(code,script_tree,mode="FlowScript",modules=modules,flow=flow,
                                    parameters=arguments,entry=entry,script_parameters=variables.get(PARAMETERS),
                                    cache_access=cache_access if properties else None,ffmpeg_args=ffmpeg_args,
                                    parameter_names=parameter_names, dynamic_imports=bundle.get("dynamicImports", False),
                                    retain_on_error=retain_on_error or keep_failed_updates,
                                    working_file_access=working_file_access, variable_access=format_script_variables,
                                    file_property_access=file_property_access if properties or on_step_info else None,
                                    flow_processes=processes,
                                    notification_access=notification_access if properties else None,
                                    file_access=file_access, http_access=http_access,
                                    cancelled=cancelled, on_log=log_script)
    if cancelled is not None and cancelled():
        raise InterruptedError("Processing cancelled")
    if result.get("ok") or retain_on_error or keep_failed_updates:
        if isinstance(result.get("variables"), dict):
            returned = result["variables"]
            restore_durations(tree, spans)
            restore_durations(returned, spans)
            restore_durations(returned, builder_spans, typed=False)
            key = BUILDER_MODEL
            if key in tree and tree[key] != returned.get(key):
                from native_builder import apply_script_model_edits
                if apply_script_model_edits(variables, tree[key], returned.get(key)):
                    tree.pop(key)
                    returned = {name: value for name, value in returned.items() if name != key}
            update_variables(variables, tree, returned, script_value if retain_on_error else lambda value: value)
            if flat:
                variables[FOLDER_VARIABLE_SCOPE] = variables[FOLDER_VARIABLE_SCOPE] - returned.keys()
            apply_raw_variables(variables, result.get("rawVariables"))
        if isinstance(result.get("parameters"),dict):
            variables[PARAMETERS] = result["parameters"]
    if isinstance(metadata := result.get("workflowMetadata"), dict):
        apply_workflow_metadata(identities,prior_metadata,metadata)
    if not result.get("ok"):
        message = result.get("error","JavaScript failed")
        raise ValueError(("Failed executing script: " if retain_on_error else "") + message)
    return result


def evaluate(node,variables,path,original,log, *, working_reference=None, failure_flow=False,
             working_file_access=None, runner=None, working_directory=None, on_step_info=None,
             cancelled=None):
    name = name_from_element(node["native"])
    doc = saved_document(node["native"], variables.get(SCRIPTS))
    if name and doc is None:
        raise ValueError(f"Flow script is missing: {name}")
    code = doc["code"] if doc else node["model"].get("code")
    if not code:
        raise ValueError("No code specified in Function script")
    from graph import ScriptFlowFailure

    saved_script = bool(doc)
    if doc and not script_documents.has_flow_entry(code):
        line = len(re.findall(r"\r\n|[\r\n\u2028\u2029]", code.strip())) + 5
        log("Failed executing script: Error while loading module: error in module 'Script': "
            f"Unexpected token 'export' (Script:{line}:1)")
        raise ScriptFlowFailure("A Flow script needs a Script function")
    try:
        args = arguments(doc, node["model"], variables, node["id"]) if doc else []
        names = [field["name"] for field in doc["parameters"]] if doc else []
        result = run_flow_code(code, variables, path, original, log, arguments=args, entry=bool(name),
                               working_reference=working_reference, parameter_names=names,
                               retain_on_error=failure_flow, keep_failed_updates=saved_script,
                               working_file_access=working_file_access, runner=runner, working_directory=working_directory,
                               on_step_info=on_step_info, cancelled=cancelled)
    except ValueError as error:
        if not saved_script and not failure_flow:
            raise
        detail = str(error).removeprefix("Failed executing script: ").removeprefix("Error: ")
        log("Failed executing script: " + detail)
        raise ScriptFlowFailure(str(error)) from error
    port = result.get("value")
    if type(port) not in (int,float) or (not failure_flow and int(port)!=port):
        raise ValueError("JavaScript must return an integer output")
    port = int(port)
    if port < 0:
        reason = result.get("failure") or ""
        diagnostic = reason or "JavaScript returned a negative output"
        if saved_script or failure_flow:
            if reason:
                log(reason)
            raise ScriptFlowFailure(diagnostic, reason)
        raise ValueError(diagnostic)
    if port>len(node["ports"]):
        raise ValueError(f"Unexpected output: {port}")
    return port
