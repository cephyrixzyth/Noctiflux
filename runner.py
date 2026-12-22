"""Shared processing-loop semantics for local and polling workers."""
import child_process
from contextlib import ExitStack
import shutil
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

import reprocess
import resource_files
import graph
import native_files
from native_media import NativeMediaFailure
from operations import apply
from task_scripts import FlowRunnerNoOutput, FlowScriptKilled


NO_OUTPUT_STAGE = "No output file"


@dataclass(frozen=True)
class Outcome:
    name: str
    library_output: bool
    optimization: dict | None = None
    formula_folder: str = ""
    has_output: bool = True
    missing_original: tuple[str, int] | None = None
    published_path: str | None = None
    terminal_output: dict | None = None
    folder_output_bytes: int | None = None
    reported_working_size: int | None = None
    csharp_edited_size: int | None = None
    shell_edited_size: int | None = None
    shell_original_size: int | None = None
    tagged_source_size: int | None = None
    logical_result: tuple[str, int] | None = None
    reported_published_path: str | None = None


def explicit_output(steps):
    if not isinstance(steps,dict):
        return False
    if "definitions" in steps:
        return any(explicit_output(definition) for definition in steps["definitions"].values())
    return "blueprint" in steps or any("native" in n for n in steps.get("nodes",[]))


def should_deliver(steps, visited):
    return visited or not explicit_output(steps)


def run(steps, initial_name, folder, source_name, trace, provenance=None, properties=None):
    return run_with_outcome(steps, initial_name, folder, source_name, trace, provenance, properties).name


def input_stamp(path):
    try:
        info = path.stat()
    except OSError:
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def declared_parts(steps):
    if isinstance(steps, list):
        return len(steps) or None
    if not isinstance(steps, dict):
        return None
    definitions = steps.get("definitions")
    if isinstance(definitions, dict):
        steps = definitions.get(steps.get("root"))
        if not isinstance(steps, dict):
            return None
    formula = steps.get("formulaDocument")
    if isinstance(formula, dict) and formula.get("MediaType") == "Video":
        return None
    document = steps.get("blueprint")
    parts = document.get("steps") if isinstance(document, dict) else None
    if not isinstance(parts, list):
        parts = steps.get("nodes")
    return len(parts) if isinstance(parts, list) and parts else None


@child_process.watched
def run_with_outcome(steps, initial_name, folder, source_name, trace, provenance=None, properties=None, agent_name="Built-in Worker", library_uid=None, cancelled=None, on_log=None, source_relative=None, source_times=None, mail_relay=None, on_result=None, drop_output=None, drop_root=None, drop_context=None, library_context=None, remote_input=False, transferred_input=False, resources=None, on_progress=None, on_iterator_visit=None, on_step_info=None, terminal_handoff=False, script_context=None, on_failed_scratch=None, drop_upload=None, temporary_workspace=False, downloaded_input=None, inline_library_output=None, *, report_native_title=False):
    startup_started = time.monotonic_ns()
    if native_files.needs_provenance(steps) and not provenance:
        raise ValueError("This native file operation requires a mapped watched-library source")
    if provenance and library_context:
        from source_recovery import RECHECK_CONTEXT, REPLACEMENT_CONTEXT, REPLACEMENT_RECHECK, REPLACEMENT_ROLLBACK

        if library_context.get(REPLACEMENT_CONTEXT):
            def save(part, changes):
                if not properties(REPLACEMENT_ROLLBACK, part, changes):
                    raise ValueError("Could not record restored replacement identities")

            def recheck(part):
                if not properties(REPLACEMENT_RECHECK, part, provenance["signature"]):
                    raise ValueError("Could not record the restored replacement queue state")

            callback = recheck if properties and library_context.get(RECHECK_CONTEXT) else None
            if native_files.recover_watched_replacement(provenance, library_context.get("libraryFile.Uid"),
                                                        save if properties else None, callback):
                raise reprocess.Request(0, None)
    original = downloaded_input if downloaded_input is not None else Path(folder)/"input"
    original_stamp = input_stamp(original)
    tagged_source = None
    working = original
    retained_shell_path = None
    working_deleted = False
    working_reference = None
    missing_original = None
    missing_logical = None
    if (drop_context and isinstance(steps, dict) and steps.get("blueprint", {}).get("kind") == "drop"
            and (output := drop_context.get("FileDropUserOutputDir"))):
        from drop import storage_relative

        destination = native_files.portable_path(output)
        storage = storage_relative(source_relative, drop_context.get("FileDropUserUid"), destination.name)
        if storage and tuple(destination.parts[-4:]) == (
                storage.parts[0], storage.parts[1], "processed", storage.parts[3]):
            initial_name = storage.name
            source_name = str(destination.parents[3].joinpath(*storage.parts))
    name = initial_name
    stage = "Flow"
    linear = isinstance(steps,list)
    # Server video formulas keep the original input as the encoder source across retries.
    formula = steps.get("formulaDocument") if isinstance(steps,dict) else None
    video_formula = isinstance(formula,dict) and formula.get("MediaType") == "Video"
    output_visited = False
    formula_folder = ""
    published_path = None
    reported_published_path = None
    temporary_selection = None
    temporary_media_output = None
    reported_size = None
    csharp_edited_size = None
    shell_edited_size = None
    shell_original_size = None
    terminal_output = None
    def terminal(part, original, rename):
        nonlocal terminal_output
        terminal_output = {"part": part, "original": original, "rename": rename}
    def published(value, *, shell_scratch=False, reported_path=None):
        nonlocal published_path, temporary_selection, reported_published_path
        if shell_scratch:
            temporary_selection = value
        else:
            published_path = value
            reported_published_path = reported_path
    def select_temporary(value):
        nonlocal temporary_selection
        temporary_selection = value
    def report_size(value, *, csharp_edit=False, shell_edit=False, shell_input=False):
        nonlocal reported_size, csharp_edited_size, shell_edited_size, shell_original_size
        if csharp_edit:
            csharp_edited_size = value
        elif shell_edit:
            shell_edited_size = value
        elif shell_input:
            shell_original_size = value
        else:
            reported_size = value
    def formula_output(relative,filename):
        nonlocal formula_folder,name,output_visited
        formula_folder,name,output_visited = relative,filename,True
    def visited():
        nonlocal output_visited
        output_visited = True
    def renamed(value):
        nonlocal name
        name=value
    def observe(key, label, *, signed_title=None):
        nonlocal stage
        stage = str(label)
        if report_native_title:
            trace(str(key), stage, signed_title=signed_title)
        else:
            trace(str(key), stage)
    def caught(key,message):
        (on_log or trace)(str(key), "Handled failure: " + str(message))
    optimization=None
    cleanup = ExitStack()
    attempt = uuid.uuid4().hex

    def remove_step(path):
        try:
            path.unlink(missing_ok=True)
        except OSError as error:
            (on_log or trace)("Output", f"Warning: Could not remove temporary step file: {error}")

    def retire_scratch(operation):
        from native_files import retire_pattern_scratch

        try:
            retire_pattern_scratch(operation.source, operation.path, operation.signature)
        except (OSError, ValueError) as error:
            (on_log or trace)("Output", f"Warning: Could not remove Pattern Replacer scratch: {error}")

    script_directory = None
    script_cwd = None
    failed = False

    def script_temp(path, *, cwd=False):
        nonlocal script_directory, script_cwd
        existing = script_cwd if cwd else script_directory
        if existing is None:
            path.mkdir(mode=0o700)
            cleanup.callback(shutil.rmtree, path, ignore_errors=True)
            if cwd:
                script_cwd = path
            else:
                script_directory = path

    try:
        if resources:
            resource_directory = cleanup.enter_context(tempfile.TemporaryDirectory(prefix="resources-", dir=Path(folder).resolve()))
            resource_variables = resource_files.materialize(resources,resource_directory,on_log or trace)
            library_context = {**(library_context or {}), **resource_variables}
        if on_result:
            on_result(str(uuid.uuid4()), 1, -1, time.monotonic_ns() - startup_started,
                      "flow.startup", "Startup")
        for index, operation in enumerate(graph.iterate(steps,lambda:name,lambda:working,
                                                       on_formula_output=formula_output,transferred_input=transferred_input,remote_input=remote_input,library_context=library_context,drop_context=drop_context,drop_output=drop_output,drop_root=drop_root,on_result=on_result,mail_relay=mail_relay,source_name=source_name,on_node=observe,on_error=caught,provenance=provenance,on_name=renamed,on_output=visited,properties=properties,agent_name=agent_name,library_uid=library_uid,cancelled=cancelled,source_times=source_times,source_relative=source_relative,on_log=on_log or trace,on_progress=on_progress,on_iterator_visit=on_iterator_visit,on_step_info=on_step_info,on_published=published,on_terminal_output=terminal if terminal_handoff else None,on_reported_size=report_size, script_temp=script_temp, script_context=script_context, drop_upload=drop_upload,
                                                       on_temporary_selection=select_temporary if temporary_workspace else None,
                                                       downloaded_original=downloaded_input is not None,
                                                       inline_library_output=inline_library_output, workspace=folder,
                                                       report_native_title=report_native_title)):
            if operation is graph.REFRESH_AUDIO_SOURCE:
                updated = input_stamp(original)
                if original_stamp and updated and updated != original_stamp:
                    tagged_source = updated, original_stamp[2]
                original_stamp = updated
                continue
            if isinstance(operation, graph.RestoreWorkingFile):
                restored = operation.retained_path or original
                if operation.retained_path is not None and restored != retained_shell_path:
                    raise ValueError("The Shell original is outside this run")
                if working not in (original, retained_shell_path) and working != restored and not operation.keep_previous:
                    working.unlink(missing_ok=working_deleted)
                optimization=None
                working = restored
                working_deleted = False
                working_reference = None
                name = initial_name
                missing_original = missing_logical = None
                continue
            if isinstance(operation, graph.RetireWorkingScratch):
                cleanup.callback(retire_scratch, operation)
                continue
            if isinstance(operation, graph.DeleteWorkingFile):
                if (operation.missing_original or operation.logical_result) and working not in (original, retained_shell_path, operation.path):
                    working.unlink(missing_ok=True)
                working = operation.path
                working_deleted = True
                working_reference = None
                optimization = None
                missing_original = operation.missing_original
                missing_logical = operation.logical_result
                continue
            if isinstance(operation, graph.RenameWorkingFile):
                import agent_workspace

                private = Path(cleanup.enter_context(agent_workspace.temporary(working.parent)))
                operation.path = private.joinpath(*operation.directories, operation.name)
                if operation.directories:
                    operation.path.parent.mkdir(parents=True)
                if working == original and operation.preserve_original:
                    shutil.copyfile(working, operation.path)
                else:
                    working.replace(operation.path)
                working = operation.path
                if operation.retain:
                    retained_shell_path = working
                continue
            if isinstance(operation, graph.VirtualWorkingFile):
                working = operation.activate(working, original, preserve_previous=working == retained_shell_path)
                working_reference = operation
                working_deleted = True
                optimization = None
                missing_original = missing_logical = None
                continue
            if linear:
                observe(index+1, operation)
            suffix = getattr(operation, "temporary_suffix", "")
            if suffix:
                out = Path(folder) / f"{uuid.uuid4()}{suffix}"
                operation.temporary_output = out
            else:
                out = Path(folder) / f"step-{attempt}-{index}"
            cleanup.callback(remove_step, out)
            try:
                next_name = apply(operation,working,out,name)
            except InterruptedError:
                raise
            except (OSError,ValueError,RuntimeError) as error:
                if not getattr(operation,"catch_error",False):
                    raise
                operation.failure = error if isinstance(error, NativeMediaFailure) else str(error)
                out.unlink(missing_ok=True)
                continue
            optimization=getattr(operation,"optimization",optimization)
            if suffix:
                operation.delivery_name = next_name
                name = out.name
                temporary_media_output = out
            else:
                name = next_name
            if getattr(operation, "retains_working", False):
                continue
            if working not in (original, retained_shell_path) and (video_formula or not getattr(operation,"keep_previous",False)):
                working.unlink(missing_ok=working_deleted or getattr(operation, "previous_may_be_missing", False))
            working = out
            working_deleted = getattr(operation, "no_output", False)
            working_reference = None
            missing_original = missing_logical = None
        final = Path(folder)/"output"
        if working_reference is not None:
            return Outcome(name, output_visited, has_output=False,
                           logical_result=(working_reference.reference, working_reference.size))
        if working_deleted and not working.exists():
            return Outcome(name, output_visited, has_output=False, missing_original=missing_original,
                           logical_result=missing_logical, shell_original_size=shell_original_size)
        if reported_published_path and not published_path and not output_visited:
            return Outcome(name, output_visited, has_output=False,
                           logical_result=(reported_published_path, working.stat().st_size))
        unreadable_size = (source_times or {}).get("access_deferred_size")
        if unreadable_size is not None and working == original and not output_visited and not working.exists():
            return Outcome(name, output_visited, has_output=False, logical_result=(source_name, unreadable_size))
        folder_output_bytes = None
        if ("folder_size" in (provenance or {}) and original_stamp
                and working.stat().st_size == original_stamp[2]):
            from folder_input import live_folder_size

            folder_output_bytes = live_folder_size(provenance, cancelled)
            if folder_output_bytes is None:
                folder_output_bytes = provenance["folder_size"]
        if working == temporary_media_output and provenance and not output_visited and not published_path and not drop_context:
            temporary_selection = str(working)
        if working==original:
            shutil.copyfile(working,final)
        else:
            working.replace(final)
        logical_result = None
        if temporary_selection:
            size = shell_edited_size if shell_edited_size is not None else reported_size
            if size is None:
                size = final.stat().st_size
            logical_result = temporary_selection, size
        tagged_source_size = None
        retained_terminal = terminal_output and terminal_output["original"]
        if (tagged_source and (not output_visited or retained_terminal)
                and published_path in (None, source_name) and input_stamp(original) == tagged_source[0]):
            retains_source = working == original
            if not retains_source and published_path and published_path == source_name:
                from library_output import same_bytes

                with original.open("rb") as tagged, final.open("rb") as output:
                    retains_source = same_bytes(tagged, output)
            if retains_source:
                tagged_source_size = tagged_source[1]
        return Outcome(name, output_visited, optimization or None, formula_folder, published_path=published_path,
                       terminal_output=terminal_output, folder_output_bytes=folder_output_bytes,
                       reported_working_size=reported_size, csharp_edited_size=csharp_edited_size,
                       shell_edited_size=shell_edited_size, shell_original_size=shell_original_size,
                       tagged_source_size=tagged_source_size,
                       logical_result=logical_result, reported_published_path=reported_published_path)
    except reprocess.Request:
        raise
    except graph.FolderLibraryOutputFailure as error:
        failed = True
        raise graph.FolderLibraryOutputFailure(f"{stage}: {error}", error.part, error.original, error.selected) from error
    except graph.NativeFlowFailure as error:
        failed = True
        working_stamp = input_stamp(working) if error.retained_input and working_reference is None else None
        error.retained_input = (not working_deleted and working_stamp is not None
                                and original_stamp is not None and working_stamp[2] == original_stamp[2]
                                and input_stamp(original) == original_stamp)
        if (isinstance(error, (graph.ExplicitFlowFailure, graph.ScriptFlowFailure))
                and not working_deleted and working_reference is None):
            generated = error.selected is None and working != original and not error.retained_input
            if generated:
                error.selected = str(working.absolute())
            if error.selected and (selected_stamp := input_stamp(working)) is not None:
                if error.final_size is None:
                    error.final_size = 0 if (provenance or {}).get("input_type") == "folder" else selected_stamp[2]
                if generated and working.parent == original.parent and working.name.startswith("step-"):
                    try:
                        working.unlink(missing_ok=True)
                    except OSError as cleanup_error:
                        (on_log or trace)(error.part, f"Warning: Could not remove failed working file: {cleanup_error}")
        raise
    except (FlowRunnerNoOutput, FlowScriptKilled):
        raise
    except Exception as error:
        failed = not isinstance(error, InterruptedError)
        raise ValueError(f"{stage}: {error}") from error
    finally:
        try:
            if failed and script_directory is not None and on_failed_scratch is not None:
                on_failed_scratch(script_directory, script_cwd)
        finally:
            original.with_name(".comic-info-original").unlink(missing_ok=True)
            cleanup.close()
