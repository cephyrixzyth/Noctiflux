"""Validation and traversal of saved Noctiflux flow definitions."""
import child_process
import elements
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from ctypes import c_float
from datetime import datetime, timezone
from functools import partial
import os
from native_convert import (REMOVE_ADS, ALBUM_ART, AUDIO_CONVERT, AUDIO_FILE, AUDIO_FLAC, AUDIO_PREDICATES,
                            AUDIO_STATE, AUDIO_TARGETS, EMBED_ARTWORK, TAG_NORMALIZER, IMAGE_TRANSFORMS,
                            image_info, positive_tag_number,
                            refresh_audio_state, update_image_variables)
import uuid
import hashlib
import native_extract_audio
import native_extract_subtitles
import native_thumbnail
import json
import re
import reprocess
import subprocess
import shutil
import time
from native_variables import (
    FOLDER_INTERNAL_FILE_FIELDS, FOLDER_VARIABLE_SCOPE, ORIGINAL_PATH_OVERRIDES, STARTED_AT, MissingVariableName,
    FLOW_ELEMENT_LIMIT, FLOW_VISIT_LIMIT, assign_workflow_value,
)
from native_variables import NAME as VARIABLE_REFERENCE, lookup, maximum_flow_elements
from pathlib import Path, PurePosixPath
from typing import NamedTuple

PREDICATES = ("Extension is", "Filename contains", "Size at least (bytes)", "Variable equals", "Original name ends with", "Original name contains", "Failure reason contains")
_ORIGINAL_LINK_COUNT = object()
_ORIGINAL_ACCESS_DEFERRED = object()
_SOURCE_DATES = object()
_ARCHIVE_INPUT_METADATA = object()
_DROP_DESTINATION = object()
_FOLDER_DATES = object()
_FOLDER_INPUT_SIZE = object()
_TERMINAL_HANDOFF = object()
_INLINE_LIBRARY_OUTPUT = object()
_INLINE_OUTPUT_VISIT = object()
DEFERRED_LIBRARY_OUTPUT = object()
LOCAL_LIBRARY_OUTPUT = object()
_SKIP_LIBRARY_DELIVERY = object()
_WORKING_IDENTITY = object()
_WORKING_REFERENCE = object()
_COMPLETED_AT_INPUT = object()
_EXPLICIT_ORIGINAL_RESTORE = object()
_SELECTED_LOCATION = object()
_PATTERN_PUBLISHED_SPELLING = object()
_PATTERN_SCRIPT_SOURCE = object()
_CSHARP_SCRATCH_SELECTION = object()
_SCRIPT_WORKING_SIZE = object()
_SELECTED_SOURCE = object()
_RENAMED_ORIGINAL = object()
_RENAMED_SIGNATURE = object()
_TRANSFERRED_INPUT = object()
_RETAINED_FOLDER_SOURCE = object()
_SELECTED_DATES = object()
_WINDOWS_SELECTION_SPELLING = object()
_WINDOWS_SELECTION_MAPPING = object()
_WINDOWS_RECORDED_SELECTION = object()
_ITERATOR_OUTPUT_SOURCE = object()
_ITERATOR_ORIGINAL = object()
_CSHARP_SOURCE_EDITS = object()
_CSHARP_ORIGINAL_EDIT = object()
_CSHARP_EDITED_SIZE = object()
_SHELL_ORIGINAL_FILE = object()
_SHELL_SOURCE = object()
_SHELL_SCRATCH_SELECTION = object()
_CSHARP_MISSING_WORKING = object()
_CSHARP_MISSING_ORIGINAL = object()
_SCRIPT_MEASURED_FOLDER = object()
_THUMBNAIL_SET = object()
_VIDEO_INFO_LOADED = object()
_FLOW_NAMES = object()
_EXECUTED_ELEMENTS = object()
_WORKING_SIZES = object()
_NODE_RESULT = object()
_STEP_PROGRESS = object()
_STEP_INFO = object()
_ITERATOR_VISIT = object()
_REPORT_NATIVE_TITLE = object()
_ITERATOR_PARENT = object()
_LOG_LINES = object()
_LOG = object()
_PLUGIN_CONTEXT = object()
_VIRTUAL_PLUGIN_INPUT = object()
_CANCELLED = object()
_RUN_IDENTITIES = object()
_SCRIPT_TEMP = object()
_SCRIPT_CONTEXT = object()
_COMIC_SOURCE_UPDATE = object()
_COMIC_SOURCE_SNAPSHOT = object()
_RUN_TEMP_ROOT = object()
_RUN_WORKSPACE = object()
_LAST_FAILURE = object()
_ORIGINAL_WORKING = object()
_FLAC_OUTPUT_NAME = object()
_AUDIO_SOURCE_VIEW = object()
_TAG_WATCHED_AUDIO_SOURCE = object()
REFRESH_AUDIO_SOURCE = object()
_REMOVED_ORIGINAL = object()
_DROP_OWNED_UPLOAD = object()
_SOURCE_EFFECTS = object()
_REPLACEMENT_ROLLBACK = object()
_REPLACEMENT_JOB = object()
_DELETED_WORKING = object()
_FLOW_ELEMENT_BUDGET = object()
ORIGINAL_FILE = "file.source"
VARIABLE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
WORKING_REFERENCE = re.compile(r"^\w{2,}:")


class ShellWorkingState(NamedTuple):
    path: Path
    reported_path: str
    size: int
    original_size: int | None
    restored_variable_size: int | None = None
    restored_path: Path | None = None


class ShellSource(NamedTuple):
    path: Path
    size: int
    selected_size: int
    downloaded: bool
    signature: str | None = None


class RestoreWorkingFile:
    def __init__(self, keep_previous=False, *, retained_path=None):
        self.keep_previous = keep_previous
        self.retained_path = retained_path


RESTORE_INPUT = RestoreWorkingFile()


class DeleteWorkingFile:
    def __init__(self, path, missing_original=None, *, logical_result=None):
        self.path = path
        self.missing_original = missing_original
        self.logical_result = logical_result


class RetireWorkingScratch(NamedTuple):
    source: dict
    path: Path
    signature: str


class RenameWorkingFile:
    def __init__(self, name, *, preserve_original=False, retain=False, directories=()):
        self.name = name
        self.preserve_original = preserve_original
        self.retain = retain
        self.directories = directories
        self.path = None


class VirtualWorkingFile:
    def __init__(self, reference, size, *, keep_previous=False):
        self.reference = reference
        self.size = size
        self.keep_previous = keep_previous
        self.path = None

    def activate(self, previous, original, *, preserve_previous=False):
        if previous != original and not (self.keep_previous or preserve_previous):
            previous.unlink(missing_ok=True)
        # Local file operations receive a missing scratch path for a logical reference.
        self.path = original.with_name(".working-reference-" + uuid.uuid4().hex)
        return self.path


def valid_working_reference(path):
    return (isinstance(path, str) and 0 < len(path) <= 4096 and WORKING_REFERENCE.match(path) is not None
            and not any(char in path for char in "\x00\r\n"))


def valid_reported_working_file(path):
    if valid_working_reference(path):
        return True
    from native_files import reported_file_path

    if not isinstance(path, str) or not 0 < len(path) <= 4096 or any(char in path for char in "\x00\r\n"):
        return False
    try:
        reported_file_path(path, relative=True)
    except ValueError:
        return False
    return True


def set_working_reference(reference, variables, node, *, previous_size=None, keep_previous=False):
    if not (valid_working_reference(reference) if previous_size is None else valid_reported_working_file(reference)):
        raise ValueError("Invalid logical working file")
    if previous_size is None:
        previous_size = variables.get(_WORKING_SIZES, (0, 0))[1]
    size = 0 if _FOLDER_INPUT_SIZE in variables else previous_size
    operation = VirtualWorkingFile(reference, size, keep_previous=keep_previous)
    if variables[_LOG]:
        variables[_LOG](node, f"Info: Setting working file to: {reference}")
    yield operation
    variables[_WORKING_REFERENCE] = operation
    variables[_ORIGINAL_WORKING] = False
    variables[_WORKING_SIZES] = (0, previous_size)
    return operation


def select_script_working_file(target, original_working, scratch, variables, node, *, keep_previous=False,
                               workspace=None, capture_source=False):
    if WORKING_REFERENCE.match(str(target)):
        yield from set_working_reference(str(target), variables, node)
        return
    from native_files import ScriptWorkingFile
    target = Path(target)
    if target == Path(original_working):
        return
    operation = ScriptWorkingFile(str(target), keep_previous, True, workspace=workspace, capture_source=capture_source)
    yield operation
    if operation.failure:
        raise ValueError(operation.failure)
    if variables[_LOG]:
        variables[_LOG](node, f"Info: Setting new working file: {target}")
    logical = operation.output_path if scratch and target.is_relative_to(scratch) else target
    variables[_SELECTED_LOCATION] = (operation.output_path, logical)
    variables[_ORIGINAL_WORKING] = False
    return operation


def reserved_working_file(target, original):
    original = Path(original)
    return target.parent == original.parent and target.name.casefold() in ("input", "output", original.name.casefold())


def windows_pattern_scratch(physical, reported, original, workspace):
    temporary = Path(original).parent
    return (temporary.is_relative_to(workspace) and physical.is_relative_to(temporary)
            and reported.is_relative_to(temporary) and not reserved_working_file(physical, original))


def select_shell_working_file(target, path, original, scratch, variables, node, *, report_scratch=False):
    from native_files import PATTERN_ALIAS_RECOVERY

    workspace = Path(original).parent
    private = target.is_relative_to(workspace)
    report_scratch = report_scratch and private
    available = (report_scratch and not reserved_working_file(target, original)
                 and (scratch is None or not target.is_relative_to(scratch)))
    capture_source = bool(variables.get(PATTERN_ALIAS_RECOVERY) and (not private or available))
    selected = yield from select_script_working_file(target, path, scratch, variables, node, workspace=workspace,
                                                     capture_source=capture_source)
    if selected is None:
        return
    staged = selected.output_path
    if report_scratch:
        # The server cannot reopen the command's scratch path for a signed download.
        rename = RenameWorkingFile(target.name)
        yield rename
        staged = rename.path
        variables[_SELECTED_LOCATION] = (rename.path, target)
        variables[_SHELL_SCRATCH_SELECTION] = (rename.path, str(target))
    if selected.source:
        variables[_PATTERN_SCRIPT_SOURCE] = (staged, selected.source, None, None)


class JavaScriptWorkingFile:
    """Track the script's working-file changes before the runner stages the final file."""

    def __init__(self, path, original, variables, *, workspace=None, last_valid_size=None, temp=None, scratch_aliases=(),
                 path_mappings=None, path_separator=None, cwd=None, create_cwd=None, log=None, original_source=None):
        self.initial_working = Path(path)
        self.workspace = Path(workspace or Path(path).parent).resolve()
        self.original = Path(original)
        self.temp = Path(temp) if temp else self.workspace
        self.scratch_aliases = scratch_aliases
        self.path_mappings = path_mappings
        self.path_separator = path_separator
        self.scratch_target = None
        self.cwd = cwd
        self.create_cwd = create_cwd
        self.log = log
        self.original_source = original_source
        self.working_folder = None
        self.file_transfer_wait = 0
        self.variables = variables
        self.changed = False
        self.target = None
        self.size = None
        self.keep_previous = False
        size = variables.get("file.size", 0)
        self.current_size, previous_valid = variables.get(_WORKING_SIZES, (size, 0))
        self.last_valid_size = previous_valid if last_valid_size is None else last_valid_size

    def cwd_path(self, target):
        from native_files import relative_parts

        if self.cwd is None:
            raise ValueError("The worker script directory is unavailable")
        name = target.replace(chr(92), "/") if os.name == "nt" else target
        return self.cwd.joinpath(*relative_parts(name))

    def scratch_path(self, target):
        from native_files import is_mapping_path, portable_path

        if isinstance(target, str):
            if self.cwd is not None and target and not is_mapping_path(target):
                try:
                    relative = self.cwd_path(target)
                except ValueError:
                    pass
                else:
                    if relative.exists():
                        return str(relative)
            for alias in self.scratch_aliases:
                try:
                    prefix = portable_path(alias)
                    location = portable_path(target)
                except ValueError:
                    continue
                if type(location) is type(prefix) and location.is_relative_to(prefix):
                    return str(self.temp.joinpath(*location.relative_to(prefix).parts))
        return target

    @contextmanager
    def file_transfer(self):
        from task_scripts import FILE_TRANSFER_HOST_TIMEOUT

        started = time.monotonic()
        try:
            yield started + FILE_TRANSFER_HOST_TIMEOUT - self.file_transfer_wait
        finally:
            self.file_transfer_wait += time.monotonic() - started

    def download_file(self, url):
        from native_files import portable_path
        from native_url import download_script_file

        workspace = self.original.parent.resolve()
        if self.temp == workspace or not self.temp.is_relative_to(workspace):
            raise ValueError("The worker temporary directory is unavailable")
        with self.file_transfer() as deadline:
            name = download_script_file(url, self.temp, deadline, self.log or (lambda _:None))
        if name:
            path = portable_path(self.scratch_aliases[0]) if self.scratch_aliases else self.temp
            return str(path / name)
        return ""

    def set_thumbnail(self, target):
        import base64

        import library_inputs
        from file_properties import ACCESS
        from native_files import working_file_source
        from task_scripts import FILE_TRANSFER_HOST_TIMEOUT, TerminalFlowScriptError

        if not target or not target.strip() or self.file_transfer_wait >= FILE_TRANSFER_HOST_TIMEOUT:
            return None
        current = (self.target or self.original) if self.changed else self.initial_working
        initial = self.variables.get("file.path")
        original_name = self.variables.get("file.original.path")
        workspace = self.original.parent.resolve()

        @contextmanager
        def open_image(value):
            if value in (str(current), initial) and not self.changed:
                path = current
            elif value == original_name:
                path = self.original
            else:
                path = self.scratch_path(value)
                if not Path(path).is_absolute():
                    path = self.temp / path
            root, parts = working_file_source(workspace, str(path))
            if not parts:
                raise ValueError("Expected a regular image file")
            with library_inputs.parent_directory(root, parts[:-1]) as parent:
                with library_inputs.open_file(parent, parts[-1]) as reader:
                    yield reader

        try:
            with self.file_transfer() as deadline:
                image = thumbnail_image(target, current, self.original, original_name, initial,
                                        self.log or (lambda _:None), open_image=open_image, deadline=deadline)
        except FileNotFoundError as error:
            raise TerminalFlowScriptError(f"Could not find file '{target}'.") from error
        except (TimeoutError, subprocess.TimeoutExpired):
            return None
        if image is not None and time.monotonic() < deadline:
            if store := self.variables.get(ACCESS):
                store("set-thumbnail", None, base64.b64encode(image).decode("ascii"))
            self.variables[_THUMBNAIL_SET] = True
        return None

    def log_image(self, target):
        from library_inputs import open_file, parent_directory
        from native_files import working_file_source
        from task_scripts import FILE_TRANSFER_HOST_TIMEOUT

        if not target or not target.strip() or self.file_transfer_wait >= FILE_TRANSFER_HOST_TIMEOUT:
            return
        log = self.log or (lambda _:None)
        with ExitStack() as files:
            try:
                root, parts = working_file_source(self.workspace, str(self.file_path(target)))
                if not parts:
                    return
                parent = files.enter_context(parent_directory(root, parts[:-1]))
                reader = files.enter_context(open_file(parent, parts[-1]))
            except (OSError, ValueError):
                return
            try:
                with self.file_transfer() as deadline:
                    entry, diagnostic = encoded_log_image(reader, timeout=max(0, deadline-time.monotonic()))
                if entry:
                    log(entry)
                else:
                    log(f"Warning: Failed logging image '{target}': {diagnostic}")
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                log(f"Warning: Failed logging image '{target}': {error}")

    def file_path(self, supplied):
        if supplied == self.variables.get("file.original.path"):
            return self.original
        if not self.changed and supplied == self.variables.get("file.path"):
            return self.initial_working
        target = Path(self.scratch_path(supplied))
        if not target.is_absolute() and self.cwd is not None:
            return self.cwd_path(supplied)
        return target

    def copy_file(self, source, target, set_working):
        from library_events import ignore_path
        from native_files import is_mapping_path, script_copy_file, working_file_source

        try:
            if not source or not source.strip():
                raise ValueError("CopyFile.Source was not supplied")
            if not target or not target.strip():
                raise ValueError("CopyFile.Destination was not supplied")
            if (not valid_reported_working_file(source) or not valid_reported_working_file(target)
                    or valid_working_reference(source) or valid_working_reference(target)):
                raise ValueError("Invalid copy file path")
            source_path = self.file_path(source)
            if not is_mapping_path(target) and self.cwd is not None:
                destination = self.cwd_path(target)
                if self.create_cwd is not None:
                    self.create_cwd(self.cwd, cwd=True)
            else:
                destination = Path(self.scratch_path(target))
            root, parts = working_file_source(self.workspace, str(destination))
            ignore_path(str(root.joinpath(*parts)))
            script_copy_file(self.workspace, source_path, root, parts, create=True)
        except (OSError, ValueError) as error:
            detail = "File does not exist" if isinstance(error, FileNotFoundError) else str(error)
            return {"operationResult":{"Value":False,"ValueOrDefault":False,"Error":detail,"IsFailed":True}}
        selected = self.request({"operation":"select","path":target,"keepPrevious":True}) if set_working else {}
        selected["operationResult"] = {"Value":True,"ValueOrDefault":True,"Error":None,"IsFailed":False}
        return selected

    def request(self, message):
        from native_files import (portable_path, reported_file_path, script_directory_size, script_working_file_size,
                                  windows_mapped_server_path)

        operation = message.get("operation")
        if operation == "has-plugin-null":
            from task_scripts import TerminalFlowScriptError

            raise TerminalFlowScriptError("Object reference not set to an instance of an object.")
        if operation == "file-exists":
            supplied = message.get("path")
            if not supplied:
                return False
            try:
                return script_working_file_size(self.workspace, str(self.file_path(supplied))) is not None
            except (OSError, ValueError):
                return False
        if operation == "copy-file":
            return self.copy_file(message.get("source"), message.get("path"), message.get("setWorking",False))
        if operation == "has-thumbnail":
            return self.variables.get(_THUMBNAIL_SET, False)
        if operation == "log-contains":
            from file_properties import string_matches

            pattern = message.get("pattern") or ""
            latest = message.get("lines", [])
            history = os.linesep.join((*self.variables.get(_LOG_LINES, ()), *latest))
            if message.get("regex"):
                return history.strip()
            return string_matches(pattern, history)
        if operation == "set-thumbnail":
            return self.set_thumbnail(message.get("path"))
        if operation == "log-image":
            return self.log_image(message.get("path"))
        if operation == "download-file":
            return self.download_file(message.get("url"))
        if operation in ("map-path", "unmap-path"):
            from native_files import script_path_mapping

            return script_path_mapping(message.get("path"), reverse=operation == "unmap-path",
                                       rules=self.path_mappings, separator=self.path_separator)
        if operation == "move-file":
            from tempfile import TemporaryDirectory

            from native_files import is_mapping_path, script_copy_to_temp, script_move_scratch_file

            destination = message.get("path")
            workspace = self.original.parent.resolve()
            try:
                if destination is None or destination == "":
                    raise ValueError("The value cannot be an empty string. (Parameter 'path')")
                if not valid_reported_working_file(destination) or valid_working_reference(destination):
                    raise ValueError("Invalid destination path")
                if self.temp == workspace or not self.temp.is_relative_to(workspace):
                    raise ValueError("The worker temporary directory is unavailable")
                if is_mapping_path(destination):
                    target = self.scratch_path(destination)
                else:
                    target = str(self.cwd_path(destination))
                    if self.create_cwd is not None:
                        self.create_cwd(self.cwd, cwd=True)
                roots = (self.temp,) if self.cwd is None else (self.temp, self.cwd)
                current = Path((self.target or self.original) if self.changed else self.initial_working)
                if not self.changed:
                    observed = self.scratch_path(self.variables.get("file.path"))
                    if observed and any(Path(observed).is_relative_to(root) for root in roots):
                        current = Path(observed)
                if any(current.is_relative_to(root) for root in roots):
                    script_move_scratch_file(workspace, self.temp, current, target, cwd=self.cwd)
                else:
                    with TemporaryDirectory(dir=self.temp, prefix=".move-file-") as stage:
                        staged = script_copy_to_temp(workspace, Path(stage), current, current.name)
                        script_move_scratch_file(workspace, self.temp, staged, target, cwd=self.cwd)
            except (OSError, ValueError) as error:
                detail = f"Is a directory : '{destination}'" if isinstance(error, IsADirectoryError) else str(error)
                return {"operationResult": {"Value":False, "ValueOrDefault":False, "Error":detail, "IsFailed":True}}
            selection = self.request({"operation":"select", "path":destination, "keepPrevious":True})
            selection["operationResult"] = {"Value":True, "ValueOrDefault":True, "Error":None, "IsFailed":False}
            return selection
        if operation in ("directory-size", "create-directory", "copy-to-temp"):
            from native_files import script_copy_to_temp, script_create_directory

            input_root = self.original.parent.resolve()
            if not self.temp.is_relative_to(input_root):
                raise ValueError("The worker temporary directory is unavailable")
            target = message.get("path")
            if operation == "directory-size":
                return script_directory_size(input_root, self.temp, self.scratch_path(target))
            if operation == "create-directory":
                return script_create_directory(input_root, self.temp, self.scratch_path(target))
            if not isinstance(target, str) or not target or not valid_reported_working_file(target):
                raise ValueError("Invalid source file")
            if not self.changed and target == self.variables.get("file.path"):
                source = self.initial_working
            else:
                source = Path(self.scratch_path(target))
                if not source.is_absolute():
                    source = self.temp / source
            name = reported_file_path(target, relative=True).name
            copied = script_copy_to_temp(input_root, self.temp, source, name)
            return str(portable_path(self.scratch_aliases[0]) / name) if self.scratch_aliases else copied
        folder_input = _FOLDER_INPUT_SIZE in self.variables
        mapped = None
        if operation == "reset":
            target = None
            logical = self.variables["file.original.path"]
            name = self.variables["file.original.name"]
            size = self.current_size if folder_input else self.original.stat().st_size
            keep_previous = False
        elif operation == "select":
            target = message.get("path")
            keep_previous = message.get("keepPrevious", False)
            if type(keep_previous) is not bool or not valid_reported_working_file(target):
                raise ValueError("Invalid JavaScript working file")
            logical = target
            target = self.scratch_path(target)
            if valid_working_reference(target):
                name = Path(target).name
                size = None
            else:
                if os.name == "nt" and not Path(target).is_relative_to(self.workspace):
                    mapped = windows_mapped_server_path(target)
                    if mapped:
                        target = mapped
                name = reported_file_path(target, relative=True).name
                size = script_working_file_size(self.workspace, target)
        else:
            raise ValueError("Unknown JavaScript working file action")
        if not self.changed:
            self.keep_previous = keep_previous
        self.changed = True
        self.target = target
        self.scratch_target = logical if target is not None and target != logical and not mapped else None
        self.size = size
        if size is not None:
            self.current_size = size
            if size > 1:
                self.last_valid_size = size
        fields = {}
        if size is not None and folder_input:
            directory_size = (self.variables[_FOLDER_INPUT_SIZE] if operation == "reset"
                              else script_directory_size(self.workspace, self.temp, str(Path(logical).parent)))
            fields = {"folder.path": logical, "folder.name": name, "folder.size": directory_size}
        elif size is not None:
            stem, extension = filename_parts(name)
            fields = {"file.path": logical, "file.name": name, "file.stem": stem,
                      "file.extension": extension, "file.size": size, "ext": extension}
            from library_inputs import parent_directory
            from native_files import working_file_source

            folder = reported_file_path(logical, relative=True).parent if logical else None
            if operation == "reset":
                if self.original_source and self.original_source[1] is not None:
                    self.working_folder = self.original_source[0].parent
                    directory_size = script_folder_size(self.original_source[1])
                else:
                    self.working_folder = self.original.parent
                    directory_size = self.variables.get("folder.original.size", 0)
            else:
                root, parts = working_file_source(self.workspace, target)
                self.working_folder = root.joinpath(*parts[:-1])
                if os.name == "nt" and target.startswith("/") and not target.startswith("//"):
                    fields["file.path"] = str(root.joinpath(*parts))
                try:
                    with parent_directory(root, parts[:-1]) as parent:
                        directory_size = script_folder_size(parent)
                except (OSError, ValueError):
                    directory_size = 0
            fields.update({"folder.path": str(folder) if folder and folder.parts else "",
                           "folder.name": folder.name if folder else "", "folder.size": directory_size})
        return {"WorkingFile": logical, "WorkingFileName": name, "WorkingFileSize": size or 0,
                "LastValidWorkingFileSize": self.last_valid_size, "IsDirectory": folder_input,
                "variables": fields}


def select_working_file(target, path, variables, keep_previous, *, logical_target=None, script_part=None):
    from file_properties import ACCESS, MAPPED_SCRIPT_SELECTION
    from native_files import SelectWorkingFile, relative_parts

    operation = SelectWorkingFile(target, keep_previous, True, capture_source=True)
    yield operation
    if operation.failure:
        raise ValueError(operation.failure)
    logical = Path(logical_target) if logical_target is not None else Path(target)
    variables.pop(_WINDOWS_SELECTION_MAPPING, None)
    variables.pop(_WINDOWS_RECORDED_SELECTION, None)
    if (os.name == "nt" and logical_target is None and operation.source
            and target.startswith("/") and not target.startswith("//")):
        server_path = PurePosixPath(target)
        root = Path(operation.source["root"])
        parts = relative_parts(operation.source["relative"])
        logical = root.joinpath(*parts)
        variables[_WINDOWS_SELECTION_MAPPING] = operation.output_path, root, server_path.parents[len(parts) - 1]
        if script_part and variables[_TRANSFERRED_INPUT] and (notify := variables.get(ACCESS)):
            if notify(MAPPED_SCRIPT_SELECTION, script_part, [str(server_path), str(logical)]) is True:
                variables[_WINDOWS_RECORDED_SELECTION] = operation.output_path
    elif logical_target is None and not logical.is_absolute():
        logical = Path(path).parent / logical
    variables[_SELECTED_LOCATION] = (operation.output_path, logical)
    variables[_SELECTED_SOURCE] = (operation.output_path, operation.source, None, None)
    variables[_SELECTED_DATES] = (operation.output_path, str(logical), operation.file_dates, operation.folder_dates)
    variables[_ORIGINAL_WORKING] = False
    return operation.output_path


def mapped_windows_selection(variables, working, selection, *, recorded=False):
    if recorded and variables.get(_WINDOWS_RECORDED_SELECTION) != working:
        return None
    selected = variables.get(_WINDOWS_SELECTION_MAPPING)
    if selected and selected[0] == working and selection.is_relative_to(selected[1]):
        _, root, logical = selected
        return str(logical.joinpath(*selection.relative_to(root).parts))
    return None


def move_watched_selection(path, logical, variables, provenance, *, element, posix_literal=False,
                           pattern_recovery=None, selection_key=_SELECTED_SOURCE):
    """Move a captured file through the verified original or selected source."""
    import native_files

    original_source = variables[_ORIGINAL_WORKING] and provenance
    if original_source and provenance.get("input_type") == "folder":
        raise NativeFlowFailure("File does not exist", element, True)
    if original_source and Path(path).stat().st_size != int(provenance["signature"].split(":")[2]):
        original_source = False
    if original_source:
        previous = variables.get(_RENAMED_ORIGINAL)
        signature = native_files.rename_library_file(
            provenance, logical.name, previous=previous.absolute() if previous else None,
            destination=logical.parent.absolute(), local=not variables[_TRANSFERRED_INPUT], snapshot=path,
            previous_signature=variables.get(_RENAMED_SIGNATURE), posix_literal=posix_literal,
            pattern_recovery=pattern_recovery)
        if signature:
            variables[_RENAMED_SIGNATURE] = signature
            variables[_RENAMED_ORIGINAL] = logical
            return "original", True
    if (selected := variables.get(selection_key)) and selected[0] == path and selected[1]:
        _, facts, previous, expected = selected
        signature = native_files.rename_library_file(
            facts, logical.name, previous=previous, previous_signature=expected,
            destination=logical.parent.absolute(), local=True, snapshot=path, posix_literal=posix_literal,
            pattern_recovery=pattern_recovery)
        variables[selection_key] = (path, facts, logical.absolute(), signature)
        return "selected", bool(original_source)
    return None, bool(original_source)


def script_source_paths(stack, path, original, variables, provenance):
    import library_inputs
    import native_files

    def checked_source(root, relative, signature):
        parts = native_files.relative_parts(relative)
        location = Path(root).joinpath(*parts)
        expected = variables.get(_CSHARP_SOURCE_EDITS, {}).get(location, signature)
        parent = stack.enter_context(library_inputs.parent_directory(Path(root), parts[:-1]))
        with library_inputs.open_file(parent, parts[-1], expected) as reader:
            checked = native_files.signature(os.fstat(reader.fileno()))
        return location, parent, parts[-1], checked

    source = None
    if _FOLDER_INPUT_SIZE in variables:
        from folder_input import verified_queued_folder
        from tempfile import TemporaryDirectory
        from zipfile import ZipFile

        if provenance and provenance.get("signature"):
            try:
                _, source, _ = stack.enter_context(verified_queued_folder(provenance))
            except (OSError, ValueError):
                pass
        if source is None:
            directory = Path(stack.enter_context(TemporaryDirectory(dir=Path(original).parent)))
            name = Path(variables["folder.original_name"]).name
            source = directory / name if native_files.leaf(name) else directory
            source.mkdir(exist_ok=True)
            with ZipFile(original) as archive:
                archive.extractall(source)
        source = source, None, None, None
    elif member := variables.get(_ITERATOR_OUTPUT_SOURCE):
        root, relative, entry = member
        try:
            source = checked_source(root, relative, native_files.signature(entry))
        except (OSError, ValueError):
            pass
    elif provenance and provenance.get("signature"):
        try:
            try:
                root, prefix = native_files.source_folder_mapping(provenance["root"])
            except ValueError:
                root, prefix = Path(provenance["root"]), ()
            if root.is_absolute():
                relative = "/".join((*prefix, provenance["relative"]))
                source = checked_source(root, relative, provenance["signature"])
        except (OSError, ValueError):
            pass
    if missing_original := variables.get(_CSHARP_MISSING_ORIGINAL):
        source = missing_original[0], None, None, None
    if (missing := variables.get(_CSHARP_MISSING_WORKING)) and missing[0] == path:
        return source, (missing[1], None, None, None)
    if path == original or variables[_ORIGINAL_WORKING]:
        return source, source
    if (selected := variables.get(_SELECTED_SOURCE)) and selected[0] == path and (facts := selected[1]):
        try:
            return source, checked_source(facts["root"], facts["relative"], facts["signature"])
        except (OSError, ValueError):
            pass
    return source, None


def run_original_shell(model, path, original, name, source_name, variables, provenance, node, log, named):
    import library_inputs
    import native_files
    import native_shell

    with ExitStack() as stack:
        original_source = variables.get(_SHELL_SOURCE)
        prior = variables.get(_SHELL_ORIGINAL_FILE)
        restored = prior if prior is not None and prior.path == path and prior.restored_path is not None else None
        restored_shared_path = (restored is not None and restored.restored_path == Path(source_name)
                                and variables.get(_DELETED_WORKING) == path)
        source = None
        if not original_source or not original_source.downloaded or restored_shared_path:
            source = native_files.open_original_source(stack, provenance)
        if source:
            working, directory, leaf, entry = source
        elif restored:
            working = restored.restored_path
            entry = None
            if not restored_shared_path:
                try:
                    entry = working.lstat()
                except FileNotFoundError:
                    pass
            if entry is not None and not original_source.downloaded:
                raise ValueError("Could not verify the restored Shell source")
        else:
            if native_files.leaf(name) and (original_source is None or Path(path).name != name):
                rename = RenameWorkingFile(name, preserve_original=True, retain=original_source is None)
                yield rename
                path = rename.path
            working = Path(path)
            entry = working.stat()
        size = entry.st_size if entry is not None else restored.size
        if original_source is None:
            original_source = ShellSource(working, size, size, not source)
            variables[_SHELL_SOURCE] = original_source
        same_working = prior is not None and prior.path == path
        restored_size = prior.restored_variable_size if same_working else None
        reported_size = prior.size if same_working else size
        original_size = variables["file.original.size"] if same_working else size
        variables.update({"file.path": str(working), "folder.path": str(working.parent),
                          "folder.name": working.parent.name, "file.size": reported_size if restored_size is None else restored_size,
                          "file.original.size": original_size})
        arguments = {"source_name": source_name, "log": log, "cancelled": variables.get(_CANCELLED),
                     "named": named, "validate_output": False}
        port, target = native_shell.execute(1, model, working, original, variables, **arguments)
        if target is not None and target != working:
            yield from select_shell_working_file(target, path, original, None, variables, node, report_scratch=True)
            return port
        if target is not None:
            restored_size = None
        reported_path = str(source_name) if source or restored_size is not None else str(working)
        reported_original = original_size if not original_source.downloaded else None
        try:
            if restored and source is None and (not original_source.downloaded or restored_shared_path):
                source = native_files.open_original_source(stack, provenance)
                if not source or source[0] != working:
                    raise FileNotFoundError(working)
                _, directory, leaf, _ = source
            if source:
                reader = stack.enter_context(library_inputs.open_file(directory, leaf))
                latest = os.fstat(reader.fileno())
            else:
                latest = working.stat()
        except FileNotFoundError:
            missing = original.with_name(".shell-missing-" + uuid.uuid4().hex)
            yield DeleteWorkingFile(missing, logical_result=(reported_path, reported_size))
            variables[_DELETED_WORKING] = missing
            variables[_WORKING_IDENTITY] = (name, missing)
            variables[_SHELL_ORIGINAL_FILE] = ShellWorkingState(missing, reported_path, reported_size, reported_original,
                                                               restored_size, working if restored_size is not None else None)
            return port
        if source:
            updated = native_files.signature(latest)
            expected = original_source.signature if same_working and original_source.signature else provenance["signature"]
            if not Path(path).is_file() or updated != expected:
                refresh = native_files.EditedScriptInput(reader, updated)
                yield refresh
                path = refresh.output_path
            original_source = original_source._replace(signature=updated)
        elif restored and working == original_source.path and working != path:
            yield RestoreWorkingFile(retained_path=working)
            path = working
        if restored and variables.get(_DELETED_WORKING) == restored.path:
            variables.pop(_DELETED_WORKING, None)
        if target is not None:
            variables["file.size"] = latest.st_size
            reported_size = latest.st_size
            if working == original_source.path:
                original_source = original_source._replace(selected_size=reported_size)
        variables[_SHELL_SOURCE] = original_source
        variables[_WORKING_IDENTITY] = (name, path)
        variables[_SHELL_ORIGINAL_FILE] = ShellWorkingState(path, reported_path, reported_size, reported_original,
                                                           restored_size, working if restored_size is not None else None)
        if port == 0:
            variables[_COMPLETED_AT_INPUT] = True
        return port


def script_folder_size(directory):
    from folder_input import inventory_and_size

    try:
        return inventory_and_size(directory)[1]
    except (OSError, ValueError):
        return 0


def initialize_script_file_folder_sizes(variables, original, working):
    from native_variables import Int64

    measured = {}
    for field, source in (("folder.original.size", original), ("folder.size", working)):
        if source is None or source[1] is None:
            continue
        path, directory, *_ = source
        folder = path.parent
        changed = False
        if field == "folder.size":
            changed = variables.get(_SCRIPT_MEASURED_FOLDER, folder) != folder
            variables[_SCRIPT_MEASURED_FOLDER] = folder
        if field in variables and not changed:
            continue
        if folder not in measured:
            measured[folder] = Int64(script_folder_size(directory))
        variables[field] = measured[folder]


def csharp_missing_working_file(original, physical, logical, variables):
    deleted = Path(original).with_name(".missing-csharp-source-" + uuid.uuid4().hex)
    variables[_CSHARP_MISSING_WORKING] = (deleted, physical)
    variables[_DELETED_WORKING] = deleted
    variables[_SELECTED_LOCATION] = (deleted, Path(logical))
    variables[_ORIGINAL_WORKING] = False
    return DeleteWorkingFile(deleted, logical_result=(logical, variables[_WORKING_SIZES][1]))


def valid_name(name):
    return isinstance(name, str) and VARIABLE_NAME.fullmatch(name) is not None


def is_native_draft(steps):
    return isinstance(steps, dict) and steps.get("nativeDraft") is True


def require_executable(steps):
    if is_native_draft(steps):
        raise ValueError("This draft contains unsupported features and cannot run")
    if isinstance(steps, dict):
        from interchange import FILE_TYPES, native_outputs
        from native_shell import SCRIPT_TYPES
        from script_documents import LANGUAGES
        for node in steps.get("nodes", []):
            if node.get("native") in FILE_TYPES and native_outputs(node["native"],node.get("model")) is None:
                raise ValueError("This flow requires configured native filesystem mappings")
            if node.get("native") in SCRIPT_TYPES and native_outputs(node["native"], node.get("model")) is None:
                language = LANGUAGES[SCRIPT_TYPES[node["native"]]].lower()
                raise ValueError(f"This flow requires a trusted {language} script on this processing node")


def validate(steps, ops, *, allow_disconnected=False, extension_elements=None, allow_cycles=False):
    """Validate connections and require acyclicity for Noctiflux-authored graphs."""
    if isinstance(steps, list):
        if not steps or any(op not in ops for op in steps):
            raise ValueError("Choose at least one supported step")
        return
    if not isinstance(steps, dict) or not isinstance(steps.get("nodes"), list):
        raise ValueError("Expected a flow graph")
    if any(key in steps for key in ("definitions","root","formulaDocument","scriptBundle","originalAgentPlugins",
                                    "originalAgentFlows","originalAgentFlowUid","originalAgentPluginVersions","originalAgentScripts",
                                    "nativePluginPackages")):
        raise ValueError("Snapshot fields are reserved for queued jobs")
    if "blueprint" in steps:
        from interchange import from_native
        expected = from_native(steps["blueprint"])["steps"]
        if expected != steps:
            raise ValueError("Edit the native Noctiflux document to change this imported flow")
        if is_native_draft(steps):
            return
        allow_cycles = True
    elif "nativeDraft" in steps or "diagnostics" in steps:
        raise ValueError("Imported flow state requires the native document")
    nodes = steps["nodes"]
    if not nodes:
        raise ValueError("Choose at least one graph node")
    edges = {}
    extensions = extension_elements or {}
    for node in nodes:
        if not isinstance(node, dict):
            raise ValueError("Expected a graph node")
        key = node.get("id")
        if not isinstance(key, str) or not 1 <= len(key) <= 64 or key in edges:
            raise ValueError("Each node needs a unique ID")
        if sum(key in node for key in ("op", "condition", "set", "subflow", "fail", "native")) != 1:
            raise ValueError("Choose one operation or condition per node")
        error_target = node.get("error")
        if error_target is not None and (not isinstance(error_target, str) or not ("native" in node or "fail" in node)):
            raise ValueError("Failure connection needs a supported node and destination")
        error_links = [error_target] if error_target is not None else []
        if "native" in node:
            from interchange import GOTO_FLOW, MAX_SUBFLOW_OUTPUT, native_outputs
            kind, ports = node["native"], node.get("ports")
            declared = len(ports) if isinstance(ports,dict) else None
            extension = extensions.get(kind)
            count = extension.get("outputs") if extension else native_outputs(kind, node.get("model"), declared)
            if extension and count is None:
                count = declared
            if count is None:
                raise ValueError("Unsupported or untrusted native model")
            if kind == GOTO_FLOW and declared is not None and declared <= MAX_SUBFLOW_OUTPUT:
                count = declared
            if not isinstance(ports, dict) or set(ports) != {str(i) for i in range(1, count + 1)}:
                raise ValueError("Native node needs its declared output ports")
            if any(value is not None and not isinstance(value, str) for value in ports.values()):
                raise ValueError("Native output must point to a node or Finish")
            edges[key] = [value for value in ports.values() if value is not None] + error_links
            continue
        if node.get("op") in ops:
            links = ["next"]
        elif "fail" in node:
            if not isinstance(node["fail"], str) or len(node["fail"]) > 1024 or node.get("next") is not None:
                raise ValueError("Failure must terminate the flow with a reason up to 1024 characters")
            links = ["next"]
        elif "set" in node:
            if not valid_name(node["set"]) or not isinstance(node.get("value"), str) or len(node["value"]) > 1024:
                raise ValueError("Supply a variable name and a text value up to 1024 characters")
            links = ["next"]
        elif "subflow" in node:
            if type(node["subflow"]) is not int or node["subflow"] <= 0:
                raise ValueError("Choose a saved flow")
            links = ["next"]
        elif node.get("condition") in PREDICATES:
            value = node.get("value")
            if node["condition"] == "Variable equals":
                reference = node.get("variable")
                if not isinstance(reference,str) or not VARIABLE_REFERENCE.fullmatch(reference) or not isinstance(value, str) or len(value) > 1024:
                    raise ValueError("Choose a valid variable name and comparison value")
            elif node["condition"] == PREDICATES[2]:
                if type(value) is not int or value < 0:
                    raise ValueError("Size must be a nonnegative integer")
            elif not isinstance(value, str) or not value.strip() or len(value) > 256:
                raise ValueError("Supply a condition value of 1 to 256 characters")
            links = ["yes", "no"]
        else:
            raise ValueError("Unknown graph operation or condition")
        if any(link not in node or not (node[link] is None or isinstance(node[link], str)) for link in links):
            raise ValueError("Each output must point to a node or Finish")
        edges[key] = [node[link] for link in links if node[link] is not None] + error_links
    start = steps.get("start")
    if not isinstance(start, str) or start not in edges:
        raise ValueError("Choose a starting node")
    seen, active = set(), set()

    stack = [(start, False)]
    while stack:
        key, leaving = stack.pop()
        if leaving:
            active.remove(key)
            seen.add(key)
        elif key not in edges:
            raise ValueError("Connection points to a missing node")
        elif key in active:
            if not allow_cycles:
                raise ValueError("Flow connections contain a cycle")
        elif key not in seen:
            active.add(key)
            stack.append((key, True))
            stack.extend((child, False) for child in reversed(edges[key]))

    if len(seen) != len(nodes) and not allow_disconnected:
        raise ValueError("Connect all nodes to the starting node")
    return seen


class FlowCall(NamedTuple):
    frame: object


def resolve_flow_calls(root):
    """Run child flows with their own frames and deliver their results to the caller."""
    stack = [root]
    result = error = None
    try:
        while stack:
            frame = stack[-1]
            try:
                if error is None:
                    instruction = frame.send(result)
                else:
                    failure, error = error, None
                    instruction = frame.throw(failure)
            except StopIteration as done:
                stack.pop()
                result = done.value
            except Exception as failure:
                stack.pop()
                error = failure
            else:
                result = None
                if isinstance(instruction, FlowCall):
                    stack.append(instruction.frame)
                else:
                    yield instruction
        if error is not None:
            raise error
        return result
    finally:
        for frame in reversed(stack):
            frame.close()


def snapshot(con, flow_id, *, allow_disabled=False, portable=False):
    """Read a consistent graph for an immutable job or private template."""
    rows = {str(key): (name, encoded) for key, name, encoded in con.execute("SELECT id,name,steps FROM flows")}
    root = str(flow_id)
    if root in rows:
        import agent_flow_plans

        name, encoded = rows[root]
        document = agent_flow_plans.native_document(json.loads(encoded))
        if agent_flow_plans.possible(document, allow_subflow=allow_disabled):
            if not allow_disabled and document.get("enabled") is False:
                raise ValueError(f"Flow is disabled: {name}")
    definitions = {}
    costs = {}
    active = set()
    recursive_root = False

    from interchange import GOTO_FLOW, FOLDER_ITERATOR, LIST_ITERATOR, compile_native, subflow_reference, flow_uid_key, target_setting
    from agent_flow_plans import saved_failures
    native_ids = None
    failures = {}

    def goto_target(reference, *, allow_missing=False):
        nonlocal native_ids
        if native_ids is None:
            native_ids = {}
            for saved, (_, encoded) in rows.items():
                definition = json.loads(encoded)
                uid = definition.get("blueprint", {}).get("id") if isinstance(definition,dict) else None
                if uid:
                    native_ids.setdefault(str(uid).lower(), []).append(saved)
            for doc in saved_failures(con).values():
                key = "failure:" + doc["id"]
                native_ids.setdefault(doc["id"], []).append(key)
                failures[key] = doc
        matches = native_ids.get(reference.lower(), [])
        if not matches and allow_missing:
            return None
        if len(matches) != 1:
            raise ValueError(f"Goto Flow needs one saved target for {reference}, found {len(matches)}")
        return matches[0]

    def visit(key, *, linked_native=False):
        nonlocal recursive_root
        if key in active:
            raise ValueError("Subflows cannot recursively call each other")
        if key in failures:
            doc = failures[key]
            steps = definitions.get(key) or {**compile_native(doc)["steps"], "blueprint": doc}
        elif key in rows:
            steps = definitions.get(key) or json.loads(rows[key][1])
            doc = steps.get("blueprint", {}) if isinstance(steps, dict) else {}
            linked = key != root and (doc.get("kind") == "module" or linked_native and doc.get("kind") in ("process", "drop"))
            if not allow_disabled and not linked and doc.get("enabled") is False:
                raise ValueError(f"Flow is disabled: {rows[key][0]}")
        else:
            raise ValueError(f"Unknown saved flow {key}")
        if key in costs:
            return costs[key]
        active.add(key)
        require_executable(steps)
        definitions[key] = steps
        nodes = steps if isinstance(steps, list) else steps["nodes"]
        cost = len(nodes)
        if isinstance(steps, dict):
            for node in nodes:
                reference = subflow_reference(node.get("native"))
                if reference or "subflow" in node or node.get("native") in (GOTO_FLOW, FOLDER_ITERATOR, LIST_ITERATOR):
                    if reference:
                        child = goto_target(reference, allow_missing=True)
                        if child in active:
                            recursive_root |= child == root
                            continue
                    elif "subflow" in node:
                        child = str(node["subflow"])
                    else:
                        ref = node["model"].get(target_setting(node["native"]))
                        child = goto_target(ref[flow_uid_key(ref)], allow_missing=True) if ref is not None else None
                    if child is None:
                        continue
                    cost += yield FlowCall(visit(child, linked_native=bool(reference) or node.get("native") == GOTO_FLOW))
                    if node.get("native") in (FOLDER_ITERATOR, LIST_ITERATOR) and definitions[child].get("blueprint", {}).get("kind") != "module":
                        raise ValueError("Iterator requires a subflow")
                    if cost > 8192:
                        raise ValueError("Expanded flow exceeds 8192 nodes")
        active.remove(key)
        costs[key] = cost
        return cost

    from native_javascript import queue_bundle
    next(resolve_flow_calls(visit(root)), None)
    scripts = queue_bundle(con,definitions.values())
    if len(definitions) == 1 and not recursive_root:
        if scripts:
            return rows[root][0],json.dumps({**definitions[root],"scriptBundle":scripts})
        return rows[root]
    names = {key: failures[key]["name"] if key in failures else rows[key][0] for key in definitions}
    envelope = {"root":root,"definitions":definitions,"flowNames":names}
    if scripts:
        envelope["scriptBundle"] = scripts
    return rows[root][0],json.dumps(envelope)


class NativeFlowFailure(ValueError):
    """A failure with a reason explicitly supplied by the flow."""

    def __init__(self, reason, element, retained_input):
        super().__init__(reason)
        self.element = element
        self.retained_input = retained_input


class ScriptFlowFailure(NativeFlowFailure):
    def __init__(self, diagnostic, reported_reason=""):
        super().__init__(diagnostic, None, False)
        self.reported_reason = reported_reason
        self.part = None
        self.selected = None
        self.final_size = None


class ExplicitFlowFailure(NativeFlowFailure):
    def __init__(self, reason, element, part, retained_input):
        super().__init__(reason or "Flow failed", element, retained_input)
        self.reported_reason = reason
        self.part = part
        self.selected = None
        self.final_size = None
        self.published_output = None


class MissingChecksumInput(ExplicitFlowFailure):
    @staticmethod
    def message(path):
        return f"Could not find file '{path}'."

    def __init__(self, part, path):
        super().__init__(self.message(path), None, part, False)
        self.selected = path
        self.final_size = 0


class MissingRunReference(ValueError):
    """The worker received a decision element with an unset library or node reference."""


class ShellOutputFailure(ExplicitFlowFailure):
    def __init__(self, port, part):
        super().__init__(f"Unexpected output: {port}", None, part, False)
        self.original_size = None

    def capture(self, path, reference, variables):
        capture_failed_working_file(self, path, reference, variables)
        if (source := variables.get(_SHELL_SOURCE)) and not source.downloaded:
            self.original_size = source.size
        if (selection := variables.get(_SHELL_SCRATCH_SELECTION)) and selection[0] == path:
            self.selected = selection[1]
        if (shell := variables.get(_SHELL_ORIGINAL_FILE)) and shell.path == path:
            self.selected, self.final_size = shell.reported_path, shell.size


def capture_failed_working_file(failure, path, reference, variables):
    if reference is not None:
        failure.selected = reference.reference
        failure.final_size = (0 if _FOLDER_INPUT_SIZE in variables
                              else variables.get(_WORKING_SIZES, (0, 0))[1])
    elif (selected := variables.get(_SELECTED_LOCATION)) and selected[0] == path:
        failure.selected = str(selected[1])
        if (path == variables.get(_DELETED_WORKING) and relocated_rename(variables)
                and failure.selected == variables["file.original.path"]):
            failure.final_size = variables[_WORKING_SIZES][1]
    if (size := variables.get(_SCRIPT_WORKING_SIZE)) and size[0] == path and failure.selected:
        failure.final_size = size[1]
    if failure.retained_input and _FOLDER_INPUT_SIZE not in variables:
        failure.final_size = variables.get(_WORKING_SIZES, (None, None))[0]


class MissingGotoTarget(NativeFlowFailure):
    """The runner could not load the flow referenced by this Goto."""

    def __init__(self, part, element, retained_input):
        from interchange import MISSING_GOTO_REASON

        super().__init__(MISSING_GOTO_REASON, element, retained_input)
        self.part = part


class FolderLibraryOutputFailure(ValueError):
    def __init__(self, reason, part, original, selected):
        super().__init__(reason)
        self.part, self.original, self.selected = part, original, selected


class _CompleteFlow(Exception):
    """Propagate native successful termination through nested subflows."""


class _FlowElementLimit(Exception):
    """The runner exhausted its element budget."""


class _FlowElementBudget:
    def __init__(self, maximum):
        self.remaining = max(30, maximum)
        self.per_flow = min(maximum * 2, 300)

    def visit(self):
        if self.remaining == 0:
            raise _FlowElementLimit(FLOW_ELEMENT_LIMIT)
        self.remaining -= 1


def source_effect(variables, node, provenance):
    from file_properties import ACCESS
    from source_recovery import ACTION, NODES
    from native_files import DELETE

    state = variables.get(_SOURCE_EFFECTS)
    if not state or node.get("native") not in NODES or not provenance:
        return None
    source, visits, prune_effects, tree_effects = state
    if node["native"] == DELETE and not (prune_effects if node["model"].get("if_empty") else tree_effects):
        return None
    if source != tuple(provenance.get(field) for field in ("root", "relative", "signature")):
        return None
    part = node["id"]
    visits[part] = visits.get(part, 0) + 1
    step = f"{part}:{visits[part]}"
    return lambda value=None: variables[ACCESS](ACTION, step, value)


def filename_parts(name):
    stem, separator, suffix = name.rpartition(".")
    return stem, separator + suffix if separator else ""


def original_file_variables(variables, source):
    stem, extension = filename_parts(source.name)
    for field, stem_field in (("name","stem"),("file_name","file_stem")):
        variables["file.original."+field] = source.name
        variables["file.original."+stem_field] = stem
    variables.update({"file.original.extension":extension,"file.original.path":str(source),
                      "file.original.path_stem":str(source).removesuffix(extension),
                      "file.original_name":str(source)})
    variables["folder.original.name"] = source.parent.name
    variables["folder.original.path"] = str(source.parent) if source.parent != Path(".") else ""


def transferred_original_variables(variables, source_name, remote_input, *, manual):
    from native_files import mapped_source_path, portable_path

    try:
        portable_path(source_name)
    except ValueError:
        return
    local_path = mapped_source_path(source_name)
    if not manual and (remote_input or local_path == Path(source_name)):
        return
    visible = {}
    original_file_variables(visible, local_path)
    del visible["file.original_name"]
    if remote_input:
        visible = dict.fromkeys(visible)
    # The alias identifies the server input even when the worker uses a different path syntax.
    visible["file.original_name"] = source_name
    library = variables.get("library.path")
    visible["file.original.relative_name"] = (
        str(local_path.relative_to(library))
        if not manual and library and local_path.is_relative_to(library) else None)
    variables[ORIGINAL_PATH_OVERRIDES] = visible


def relocated_rename(variables):
    renamed = variables.get(_RENAMED_ORIGINAL)
    return renamed is not None and renamed.absolute().parent != Path(variables["file.original.path"]).absolute().parent


def original_relative_name(variables, source, fallback=None):
    library_path = variables.get("library.path")
    if library_path:
        root = str(library_path).replace(chr(92), "/")
        full_name = str(source)
        if full_name.startswith(root) and len(full_name) > len(root):
            variables["file.original.relative_name"] = full_name[len(root) + 1:]
    elif fallback:
        variables["file.original.relative_name"] = fallback


def original_file_dates(variables, created, modified):
    variables[_SOURCE_DATES] = (created, modified)
    for field, ns, utc_key in (("modified",modified,"ORIGINAL_LAST_WRITE_UTC"),
                               ("created",created,"ORIGINAL_CREATE_UTC")):
        if ns is None:
            continue
        seconds, fraction = divmod(ns, 1_000_000_000)
        utc = datetime.fromtimestamp(seconds, timezone.utc)
        suffix = f".{fraction // 100:07}" if fraction >= 100 else ""
        local = utc.astimezone()
        prefix = "file." + field
        variables.update({utc_key:utc.replace(tzinfo=None).isoformat()+suffix+"+00:00",
                          prefix:local.replace(tzinfo=None).isoformat()+suffix,
                          prefix+".year":local.year,prefix+".month":local.month,prefix+".day":local.day})


def iterate(steps, get_name, get_path, source_name=None, on_node=None, on_error=None, provenance=None, on_name=None, on_output=None, properties=None, agent_name="Built-in Worker", library_uid=None, cancelled=None, on_log=None, source_relative=None, source_times=None, mail_relay=None, on_result=None, drop_output=None, drop_root=None, drop_context=None, library_context=None, remote_input=False, on_formula_output=None, transferred_input=False, on_progress=None, on_iterator_visit=None, on_step_info=None, on_published=None, on_terminal_output=None,
            on_reported_size=None, script_temp=None, script_context=None, drop_upload=None, on_temporary_selection=None,
            downloaded_original=False, inline_library_output=None, workspace=None, *, report_native_title=False):
    from native_files import PATTERN_ALIAS_RECOVERY, PUBLISHED_WORKING, is_mapping_path, needs_provenance, reported_file_path, source_folder_mapping
    if needs_provenance(steps) and not isinstance(provenance, dict):
        raise ValueError("Verified library enqueue provenance is required for native file operations")
    from file_properties import ACCESS, WORKFLOW_METADATA_CONTEXT
    from native_plugins import metadata_payload
    configured = (library_context or {}).get("agentUid") or os.environ.get("NOCTIFLUX_AGENT_UID")
    agent_uid = uuid.UUID(configured) if configured else uuid.uuid5(uuid.NAMESPACE_URL, "noctiflux:agent:"+agent_name)
    from interchange import CSHARP, LOG_CONTAINS
    from native_javascript import inline_node, name_from_element

    plans = steps.get("definitions",{}).values() if isinstance(steps,dict) and "definitions" in steps else (steps,)
    searchable = any(
        node.get("native") in (LOG_CONTAINS, CSHARP) or name_from_element(node.get("native")) or inline_node(node)
        for plan in plans if isinstance(plan,dict) for node in plan.get("nodes",[]))
    if not searchable and isinstance(steps, dict):
        searchable = any(doc.get("language") == 4
                         for doc in steps.get("scriptBundle", {}).get("documents", {}).values())
    lines = []
    def capture(callback):
        if not searchable:
            return callback
        def record(key,message,history=None,**details):
            label, separator, body = str(message).partition(": ")
            level = {"Info":"INFO", "Warning":"WARN", "Error":"ERRR", "Debug":"DBUG"}.get(label)
            if history is None and str(message).startswith("data:image/jpeg;base64,"):
                if callback:
                    callback(key,message,**details)
                return
            if history is not None:
                lines.append(history)
            elif separator and level:
                stamp = datetime.now().isoformat(sep=" ", timespec="milliseconds")
                lines.append(f"{stamp} [{level}] -> {body}")
            else:
                lines.append(str(message))
            if callback:
                callback(key,message,**details)
        return record
    from native_email import RELAY
    context = dict(library_context or {})
    from audio_source import CONTEXT as WATCHED_AUDIO_SOURCE

    tag_audio_source = context.pop(WATCHED_AUDIO_SOURCE, None)
    preserve_metadata_context = context.pop(WORKFLOW_METADATA_CONTEXT, False)
    pattern_recovery = context.pop(PATTERN_ALIAS_RECOVERY, None)
    comic_source_update = context.pop("comicInfoSourceUpdates", False)
    from source_recovery import (CONTEXT as SOURCE_EFFECT_CONTEXT, FOLDER_CONTEXT, FOLDER_PENDING,
                                 PRUNE_CONTEXT, TREE_CONTEXT, REPLACEMENT_CONTEXT)
    source_effects = context.pop(SOURCE_EFFECT_CONTEXT, False)
    replacement_rollback = context.pop(REPLACEMENT_CONTEXT, False)
    folder_effects = context.pop(FOLDER_CONTEXT, False)
    prune_effects = context.pop(PRUNE_CONTEXT, False)
    tree_effects = context.pop(TREE_CONTEXT, False)
    resuming_folder = context.pop(FOLDER_PENDING, False)
    if resuming_folder:
        try:
            if not (folder_effects and properties and provenance):
                raise ValueError("Folder recovery context is unavailable")
            source_folder_mapping(provenance["root"])
        except ValueError as error:
            raise ValueError("A compatible worker with the source path mapping is required to resume folder deletion") from error
    variables = dict(context.pop("globalVariables", {}))
    if tag_audio_source is not None:
        variables[_TAG_WATCHED_AUDIO_SOURCE] = tag_audio_source
    if properties and provenance and (folder_effects if provenance.get("input_type") == "folder" else source_effects):
        source_key = tuple(provenance.get(field) for field in ("root", "relative", "signature"))
        variables[_SOURCE_EFFECTS] = (source_key, {}, prune_effects, tree_effects)
    if replacement_rollback and properties and provenance and provenance.get("input_type") != "folder":
        variables[_REPLACEMENT_ROLLBACK] = tuple(provenance.get(field) for field in ("root", "relative", "signature"))
    if replacement_rollback:
        variables[_REPLACEMENT_JOB] = context.get("libraryFile.Uid")
    if comic_source_update:
        variables[_COMIC_SOURCE_UPDATE] = True
    agent_address = context.pop("agentAddress", None)
    custom = context.pop("customVariables", {})
    plugin_names = context.pop("scriptPluginNames", None)
    context.pop("agentUid", None)
    variables.update(context.pop("agentVariables", {}))
    from native_convert import FLUX_AUDIO_FORMULA, FLUX_IMAGE_CONVERTER, configured_image_converter
    from native_builder import COMSKIP_TOOLS, COMSKIP_TOOL_NAMES

    image_converter = configured_image_converter(variables)
    comskip_tools = {name:value for name, value in variables.items()
                     if isinstance(name, str) and name.casefold() in COMSKIP_TOOL_NAMES and isinstance(value, str)}
    if comskip_tools:
        variables[COMSKIP_TOOLS] = comskip_tools
    variables.update(custom)
    variables.update({_NODE_RESULT:on_result, _STEP_PROGRESS:on_progress, RELAY:mail_relay, _LOG_LINES:lines, _LOG:capture(on_log),
                      _CANCELLED:cancelled, ACCESS:properties, _ORIGINAL_WORKING:True, STARTED_AT:time.monotonic_ns()})
    if on_step_info:
        variables[_STEP_INFO] = on_step_info
    if on_iterator_visit:
        variables[_ITERATOR_VISIT] = capture(on_iterator_visit)
    variables[_REPORT_NATIVE_TITLE] = report_native_title
    variables[PATTERN_ALIAS_RECOVERY] = pattern_recovery
    variables.update(context)
    variables[_TRANSFERRED_INPUT] = transferred_input
    variables[DEFERRED_LIBRARY_OUTPUT] = transferred_input or bool(context.get(DEFERRED_LIBRARY_OUTPUT))
    variables[_TERMINAL_HANDOFF] = on_terminal_output if transferred_input else None
    variables[_INLINE_LIBRARY_OUTPUT] = inline_library_output
    from native_variables import ExecutedFlowElements
    variables[_EXECUTED_ELEMENTS] = ExecutedFlowElements()
    variables["ExecutedFlowElements"] = variables[_EXECUTED_ELEMENTS]
    variables.update(AgentName=agent_name, NodeName=agent_name)
    from native_media import in_docker
    docker = in_docker()
    if docker:
        variables["common"] = "/app/common"
    if provenance and provenance.get("root"):
        variables["library.path"] = str(provenance["root"])
    variables[_SCRIPT_TEMP] = script_temp
    variables[_RUN_IDENTITIES] = {
        "RunnerUid": str(uuid.uuid4()),
        "IsRemote":remote_input or bool(re.match(r"^https?://", str(source_name or get_name()), re.I)),
        "Agent": {"Uid":str(agent_uid), "Name":agent_name},
        "Library": {"Uid":str(library_uid or uuid.UUID(int=0)), "Name":variables.get("library.name"),
                    "Type":"Noctiflux.Shared.Models.Library"},
        "LibraryPath":variables.get("library.path"),
        "LibraryOutput":variables.pop("LibraryOutput", None),
        "LibraryExtensions":variables.pop("LibraryExtensions", None),
    }
    initial_path = get_path()
    if initial_path is not None:
        variables["temp"] = str(Path(initial_path).parent.resolve())
        variables[_RUN_TEMP_ROOT] = Path(variables["temp"]).parent
        variables[_RUN_WORKSPACE] = Path(workspace).resolve() if workspace is not None else Path(variables["temp"])
    if drop_context:
        variables.update(drop_context)
        drop_output=drop_context.get("FileDropUserOutputDir",drop_output)
    if drop_output:
        variables.update(FileDropUserOutputDir=drop_output,fdOutput=drop_output)
        if drop_root:
            variables[_DROP_DESTINATION]=(drop_output,Path(drop_root).resolve())
    if drop_upload:
        variables[_DROP_OWNED_UPLOAD] = drop_upload
    source = Path(str(source_name or get_name()).replace(chr(92),"/"))
    original_file_variables(variables, source)
    relative = source_relative if source_relative is not None else (provenance or {}).get("relative")
    variables["libraryFile.RelativePath"] = relative
    from libraries import MANUAL_LIBRARY_UID

    if initial_path is not None:
        from native_javascript import runner_context

        path = None if library_uid == MANUAL_LIBRARY_UID else variables.get("library.path")
        context = runner_context(variables[_RUN_IDENTITIES]["RunnerUid"], Path(initial_path).parent, path, relative,
                                 directory=(provenance or {}).get("input_type") == "folder", plugin_names=plugin_names)
        variables[_SCRIPT_CONTEXT] = context
        if script_context is not None:
            script_context.update(context)
    if (provenance or {}).get("input_type") != "folder":
        original_relative_name(variables, source, relative)
        if transferred_input and not drop_context:
            from native_shell import has_posix_command

            manual = library_uid == MANUAL_LIBRARY_UID
            if manual or provenance and has_posix_command(steps):
                transferred_original_variables(variables, str(source_name or get_name()), remote_input, manual=manual)
    if get_path() and Path(get_path()).is_file():
        st = Path(get_path()).stat()
        size = st.st_size
        if (provenance or {}).get("input_type") == "folder":
            from folder_input import live_folder_size
            from zipfile import ZipFile
            with ZipFile(get_path()) as archive:
                size = sum(member.file_size for member in archive.infolist() if not member.is_dir())
            if "folder_size" in provenance:
                measured = None if resuming_folder else live_folder_size(provenance, cancelled)
                if measured is not None:
                    size = measured
                    if properties:
                        properties("linked-folder-original-size", "", size)
                else:
                    size = (properties("linked-folder-original-size", "", None) if properties
                            else provenance["folder_size"])
            variables[_FOLDER_INPUT_SIZE] = size
            variables[FOLDER_VARIABLE_SCOPE] = FOLDER_INTERNAL_FILE_FIELDS
            variables.update({"folder.original_name":str(source), "folder.original.name":source.name,
                              "folder.original.path":str(source), "folder.original.size":size})
            if size > 0:
                variables["folder.size"] = size
            variables.pop("file.original.size", None)
        else:
            variables["file.original.size"] = size
        from native_files import creation_ns
        stamps = source_times or provenance or {}
        variables[_ORIGINAL_LINK_COUNT] = stamps.get("link_count",st.st_nlink)
        created = stamps["created_ns"] if "created_ns" in stamps else creation_ns(st,get_path())
        variables[_FOLDER_DATES] = (stamps.get("folder_created_ns"),stamps.get("folder_modified_ns"))
        modified = stamps.get("modified_ns", st.st_mtime_ns)
        original_file_dates(variables, created, modified)
        variables[_ARCHIVE_INPUT_METADATA] = (modified, stamps.get("mode", st.st_mode))
    elif source_times and "access_deferred_size" in source_times:
        size = source_times["access_deferred_size"]
        variables[_ORIGINAL_ACCESS_DEFERRED] = True
        variables["file.original.size"] = variables["file.size"] = size
        variables[_WORKING_SIZES] = size, size if size > 1 else 0
        variables[_ORIGINAL_LINK_COUNT] = source_times.get("link_count", 0)
        variables[_FOLDER_DATES] = source_times.get("folder_created_ns"), source_times.get("folder_modified_ns")
        original_file_dates(variables, source_times.get("created_ns"), source_times.get("modified_ns"))
    if _FOLDER_INPUT_SIZE in variables and "file.created" in variables:
        for suffix in ("", ".year", ".month", ".day"):
            variables["folder.date" + suffix] = variables["file.created" + suffix]
    if isinstance(steps, dict) and steps.get("scriptBundle"):
        from native_javascript import SCRIPTS
        variables[SCRIPTS] = steps["scriptBundle"]
    if isinstance(steps, dict) and "definitions" in steps:
        definitions = steps["definitions"]
        variables[_FLOW_NAMES] = steps.get("flowNames", {})
        steps = definitions[steps["root"]]
    else:
        definitions = {}
    if isinstance(steps, dict) and (steps.get("blueprint") or steps.get("nodes")):
        # Old-format graphs can call a blueprint that loops, so they need the same guard.
        variables[_FLOW_ELEMENT_BUDGET] = _FlowElementBudget(maximum_flow_elements(variables))
    if isinstance(steps,dict) and steps.get("formulaDocument") and transferred_input and provenance:
        import native_files
        if any(Path(provenance["root"]).is_relative_to(root) for root in native_files.mappings()):
            # File-server formula jobs use common tags from the mapped source folder.
            steps = {**steps,"nodes":[{**node,"model":{**node["model"],"use_common":True}}
                                      if node.get("native")==TAG_NORMALIZER else node for node in steps["nodes"]]}
    try:
        original_name, original_path = str(source_name or get_name()), get_path()
        doc = steps.get("formulaDocument") if isinstance(steps,dict) else None
        if doc and doc.get("FluxUpload"):
            if image_converter and doc.get("MediaType") == "Image":
                variables[FLUX_IMAGE_CONVERTER] = image_converter
            elif doc.get("MediaType") == "Audio" and not doc.get("DiscAudio"):
                variables[FLUX_AUDIO_FORMULA] = True
        if doc and doc.get("MediaType") == "Video":
            from server_video_formula import execution_plans
            sequences = execution_plans(doc["Data"], variables, flux_upload=bool(doc.get("FluxUpload")))
        else:
            sequences = (steps,)
        for sequence in sequences:
            yield from resolve_flow_calls(_iterate(
                sequence, get_name, get_path, variables, definitions, original_name, original_path, source_name,
                capture(on_node), capture(on_error), provenance, on_name, on_output, initial_overrides=custom))
    except _FlowElementLimit as error:
        retained = variables[_ORIGINAL_WORKING] and _RENAMED_ORIGINAL not in variables
        raise NativeFlowFailure(str(error), "Flow element limit", retained) from error
    except _CompleteFlow:
        pass
    else:
        if on_formula_output and isinstance(steps,dict) and "formulaDocument" in steps:
            from server_formulas import output_path
            formula = steps["formulaDocument"]
            if formula.get("FluxUpload") or library_uid and str(library_uid) != "22222222-2222-2222-2222-222222222222":
                on_formula_output(*output_path(formula,variables,get_name()))
            else:
                on_formula_output("",get_name())
    finally:
        if properties:
            metadata = metadata_payload(variables[_RUN_IDENTITIES])
            original, final = metadata["original"], metadata["current"]
            if original is not None or final is not None:
                snapshot = {"original": original, "final": final}
                if preserve_metadata_context:
                    snapshot["context"] = metadata
                properties("store-workflow-metadata", "", snapshot)
    if on_published and (published := variables.get(PUBLISHED_WORKING)):
        if published[0] == get_path() and published[1].name == get_name():
            if len(published) > 3 and published[3] and not published[1].is_file():
                raise ValueError("The workflow ended at an output that has already been moved")
            spelling = variables.get(_PATTERN_PUBLISHED_SPELLING)
            if mapped := mapped_windows_selection(variables, get_path(), published[1]):
                on_published(None, reported_path=mapped)
            elif spelling and spelling[0] is published:
                _, reported_path, logical_only = spelling
                on_published(None if logical_only else str(published[1]), reported_path=reported_path)
            else:
                on_published(str(published[1]))
    elif on_published and (selected := variables.get(_SELECTED_DATES)) and selected[0] == get_path():
        logical = Path(selected[1])
        if logical.is_absolute() and logical.name == get_name():
            if mapped := mapped_windows_selection(variables, get_path(), logical):
                on_published(None, reported_path=mapped)
            elif not logical.is_relative_to(Path(original_path).parent):
                on_published(str(logical))
            elif on_temporary_selection:
                on_temporary_selection(str(logical))
    elif (on_published and (selection := variables.get(_SHELL_SCRATCH_SELECTION))
          and selection[0] == get_path()):
        on_published(selection[1], shell_scratch=True)
    elif (on_published and downloaded_original and variables[_ORIGINAL_WORKING]
          and _RENAMED_ORIGINAL not in variables and _DELETED_WORKING not in variables
          and (restored_source := variables.get(_EXPLICIT_ORIGINAL_RESTORE))
          and is_mapping_path(restored_source) and reported_file_path(restored_source).name == get_name()):
        on_published(restored_source)
    elif on_published and variables.get(_COMPLETED_AT_INPUT) and variables[_ORIGINAL_WORKING]:
        shell_original = variables.get(_SHELL_ORIGINAL_FILE)
        shell_completed = shell_original is not None and shell_original.path == get_path()
        published_source = shell_original.reported_path if shell_completed else source_name
        if downloaded_original and not shell_completed and Path(original_path).name == get_name():
            on_published(str(original_path), shell_scratch=True)
        elif (published_source and is_mapping_path(str(published_source))
                and reported_file_path(str(published_source)).name == get_name()):
            if shell_completed and shell_original.original_size is None and shell_original.restored_variable_size is None:
                on_published(str(published_source), shell_scratch=True)
            else:
                on_published(str(published_source))
    if on_reported_size:
        shell = variables.get(_SHELL_ORIGINAL_FILE)
        if shell and shell.original_size is not None:
            on_reported_size(shell.original_size, shell_input=True)
        if (edited := variables.get(_CSHARP_EDITED_SIZE)) and edited[0] == get_path():
            on_reported_size(edited[1], csharp_edit=True)
        elif shell and shell.path == get_path():
            if shell.path.is_file() and shell.path.stat().st_size != shell.size:
                on_reported_size(shell.size, shell_edit=True)
        elif (size := variables.get(_SCRIPT_WORKING_SIZE)) and size[0] == get_path():
            if size[0].is_file() and size[0].stat().st_size < 2:
                on_reported_size(size[1])
        elif _FOLDER_INPUT_SIZE not in variables:
            final = get_path()
            if ((sizes := variables.get(_WORKING_SIZES)) is not None
                    and final.is_file() and final.stat().st_size < 2):
                on_reported_size(sizes[1])


def _iterate(steps, get_name, get_path, variables, definitions, original_name, original_path, source_name, on_node, on_error, provenance, on_name, on_output, depth=None, caller_continues=False, *, initial_overrides=None):
    """Evaluate conditions lazily against the current working file."""
    require_executable(steps)
    from interchange import (FAILURE_INPUT, target_setting, GOTO_FLOW, FOLDER_ITERATOR, LIST_ITERATOR,
                             SUBFLOW_INPUT, SUBFLOW_OUTPUT, subflow_reference, flow_uid_key)
    from native_builder import START as BUILDER_START
    from native_media import FlacSampleFormatFailure, NativeMediaFailure
    from native_files import PUBLISHED_WORKING, REMOVED, posix_backslash_leaf
    from file_properties import ACCESS
    if isinstance(steps, list):
        for op in steps:
            yield op
            variables[_ORIGINAL_WORKING] = False
        return
    nodes = {node["id"]: node for node in steps["nodes"]}
    initial = steps.get("blueprint",{}).get("properties",{}).get("variables")
    if initial:
        from native_javascript import SCRIPTS, is_part_parameter_key

        documents = variables.get(SCRIPTS, {}).get("documents", {})
        has_script_parameters = any(not doc.get("language") and doc.get("parameters") for doc in documents.values())
        overrides = initial_overrides or {}
        for key, value in initial.items():
            selected = value if has_script_parameters and is_part_parameter_key(key) else overrides.get(key, value)
            assign_workflow_value(variables, key, deepcopy(selected))
    document = steps.get("blueprint", {})
    parts = document.get("steps", [])
    explicit_startup = parts and parts[0].get("element") == "flow.startup"
    budget = variables.get(_FLOW_ELEMENT_BUDGET)
    flow_visits = int(depth is None and document.get("kind") in ("process", "drop") and not explicit_startup)
    if explicit_startup:
        depth = -1
    elif depth is None:
        depth = 0
    elif document.get("kind") == "failure":
        depth = 1
    native_parts = {part["id"]:part for part in parts}
    labels = {part["id"]: part.get("name") or part.get("label") or part.get("element")
              for part in steps.get("blueprint", {}).get("steps", [])} if on_node else {}
    key = steps["start"]
    while key is not None:
        working = (get_name(),get_path())
        if variables.get(_WORKING_IDENTITY) != working and (facts := variables.pop(_ITERATOR_ORIGINAL, None)):
            if FOLDER_VARIABLE_SCOPE in variables:
                variables[FOLDER_VARIABLE_SCOPE] = frozenset()
            iterator_original_variables(variables, *facts)
        reference = variables.get(_WORKING_REFERENCE)
        if reference is not None and reference.path != working[1]:
            variables.pop(_WORKING_REFERENCE)
            reference = None
        if reference is not None:
            variables[_WORKING_IDENTITY] = working
        elif variables.get(_WORKING_IDENTITY) != working:
            current = Path(str(working[0]).replace(chr(92),"/"))
            selected_path,logical = variables.get(_SELECTED_LOCATION,(None,None))
            if variables[_ORIGINAL_WORKING]:
                logical = variables.get(_RENAMED_ORIGINAL, Path(original_name))
            elif not selected_path or selected_path != working[1]:
                logical = Path(working[1]) if working[1] else current
            folder_input = _FOLDER_INPUT_SIZE in variables and working[1] == original_path
            retained_folder = variables[_ORIGINAL_WORKING] and bool(variables.get(_RETAINED_FOLDER_SOURCE))
            folder_scope = _FOLDER_INPUT_SIZE in variables
            folder = logical if folder_scope or retained_folder else logical.parent
            variables.update({"file.path":str(logical), "folder.name":folder.name,
                              "folder.path":str(folder) if folder != Path(".") else ""})
            filename = current.name
            if selected_path == working[1] and logical.name == working[0] and posix_backslash_leaf(logical.name):
                filename = logical.name
            stem, extension = filename_parts(filename)
            variables.update({"file.name":filename,"file.stem":stem,
                              "file.extension":extension,"ext":extension})
            if working[1] and Path(working[1]).is_file():
                if folder_input or retained_folder:
                    size = 0 if retained_folder else variables[_FOLDER_INPUT_SIZE]
                    if size or retained_folder:
                        variables["folder.size"] = size
                    variables.pop("file.size", None)
                else:
                    size = variables["file.size"] = Path(working[1]).stat().st_size
                    if folder_scope:
                        from native_files import script_directory_size

                        workspace = Path(working[1]).parent
                        variables["folder.size"] = script_directory_size(workspace, workspace, str(logical.parent))
                # Re-entering the original directory refreshes its template fields.
                # Its working size survives a restore until a new file supplies a size.
                if not folder_input or _WORKING_SIZES not in variables:
                    last_valid = variables.get(_WORKING_SIZES, (0, 0))[1]
                    variables[_WORKING_SIZES] = (size, size if size > 1 else last_valid)
            variables[_WORKING_IDENTITY] = working
        node = nodes[key]
        if budget is not None and key in native_parts:
            if flow_visits >= budget.per_flow:
                raise _FlowElementLimit(FLOW_VISIT_LIMIT)
            flow_visits += 1
            uid = native_parts[key].get("element") or ""
            if (node.get("native") not in (SUBFLOW_INPUT, SUBFLOW_OUTPUT)
                    and uid not in ("flow.execute", "flow.startup") ):
                budget.visit()
        observer = variables.get(_NODE_RESULT)
        def completed(output):
            duration = time.monotonic_ns() - started
            part = native_parts.get(key, {})
            uid = part.get("element") or ""
            if uid == "flow.execute":
                return
            fallback = elements.short(uid)
            name = part.get("name") or part.get("label") or fallback or node.get("op") or node.get("condition")
            level = depth
            if uid == "subflow.input":
                name = steps["blueprint"].get("name")
                uid = "FlowStart"
                level -= 1
            elif uid.startswith("SubFlow:"):
                name = part.get("label") or part.get("name")
                uid = "FlowEnd"
            elif uid == "flow.failure_input":
                level -= 1
            elif part.get("type") == "script":
                uid = "ScriptNode"
                name = "Script: " + (name or "")
            from native_variables import ExecutedNode
            variables[_EXECUTED_ELEMENTS].append(ExecutedNode(
                step=key, element=uid or None, name=name or None, output=output, depth=level,
                duration_ns=duration))
            if observer:
                observer(key, output, level, duration, uid or None, name or None)
        if on_node:
            label = labels.get(key) or node.get("op") or node.get("condition") or node.get("native")
            if not label:
                label = "Set variable" if "set" in node else "Run subflow" if "subflow" in node else "Fail flow"
            if variables.get(_REPORT_NATIVE_TITLE) and (part := native_parts.get(key)):
                from native_notifications import runner_step_title

                identifier = part.get("element") or ""
                name = document.get("name") if identifier == "subflow.input" else part.get("name")
                title = runner_step_title(identifier, name)
                on_node(key, label, signed_title=title or None)
            else:
                on_node(key, label)
        started = time.monotonic_ns()
        if _ITERATOR_PARENT in variables and node.get("native") != SUBFLOW_OUTPUT:
            uid = native_parts.get(key, {}).get("element") or node.get("op") or node.get("condition")
            if uid:
                variables[_STEP_INFO](variables[_ITERATOR_PARENT], "Element", elements.short(uid))
        if node.get("native") == SUBFLOW_INPUT:
            completed(1)
            key = node["ports"].get("1")
            continue
        if node.get("native") == SUBFLOW_OUTPUT:
            part = native_parts.get(key, {})
            label = part.get("name") or part.get("element") or ""
            digit = re.search(r"[0-9]$", label)
            output = node["model"].get("output", int(digit.group()) if digit else 0)
            return output
        native_kind = node.get("native")
        subflow_uid = subflow_reference(native_kind)
        if subflow_uid:
            subflow = next((plan for plan in definitions.values() if isinstance(plan, dict)
                            and str(plan.get("blueprint", {}).get("id", "")).lower() == subflow_uid), None)
            if subflow is None:
                part = native_parts.get(key, {})
                element = part.get("name") or part.get("label") or native_kind
                retained = variables[_ORIGINAL_WORKING] and _RENAMED_ORIGINAL not in variables
                failure = ExplicitFlowFailure(f"Failed to locate sub flow '{subflow_uid}'.", element, key, retained)
                capture_failed_working_file(failure, get_path(), variables.get(_WORKING_REFERENCE), variables)
                raise failure
        if native_kind in (GOTO_FLOW, FOLDER_ITERATOR, LIST_ITERATOR):
            target_labels = {GOTO_FLOW: elements.short(GOTO_FLOW), FOLDER_ITERATOR: "Folder Iterator", LIST_ITERATOR: "List Iterator"}
            part = native_parts.get(key, {})
            element = part.get("name") or part.get("label") or elements.short("flow.goto")
            retained = variables[_ORIGINAL_WORKING] and _RENAMED_ORIGINAL not in variables
            ref = node["model"].get(target_setting(native_kind))
            if ref is None:
                reason = f"Failed to get flow from {target_labels[native_kind]} model."
                raise NativeFlowFailure(reason, element, retained)
            reference = ref[flow_uid_key(ref)].lower()
            target_key = next((key for key, plan in definitions.items() if isinstance(plan, dict) and
                               str(plan.get("blueprint", {}).get("id", "")).lower() == reference), None)
            if target_key is None:
                if native_kind == GOTO_FLOW:
                    raise MissingGotoTarget(key, element, variables[_ORIGINAL_WORKING])
                reason = f"Failed to locate Flow defined in the {target_labels[native_kind]} flow element."
                raise NativeFlowFailure(reason, element, retained)
            target = definitions[target_key]
        if native_kind == GOTO_FLOW:
            if str(node["model"].get("update_blueprint_used")).lower()=="true":
                from file_properties import ACCESS
                store = variables.get(ACCESS)
                if store:
                    name_used = variables.get(_FLOW_NAMES, {}).get(target_key) or target["blueprint"]["name"]
                    store("set-flow-used", reference, name_used)
            target_type = target["blueprint"].get("kind")
            continues = caller_continues or (target_type == "module" and any(node["ports"].values()))
            execute = _iterate(target, get_name, get_path, variables, definitions, original_name, original_path,
                               source_name, on_node, on_error, provenance, on_name, on_output, depth+1, continues)
            if target_type not in ("failure", "module"):
                yield FlowCall(execute)
                completed(0)
                raise _CompleteFlow()
            failure = None
            try:
                port = yield FlowCall(execute)
            except _CompleteFlow:
                port = 0
            except InterruptedError:
                raise
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                failure = exc
            if target_type == "module" and failure is None:
                port = port or 0
                completed(port)
                key = node["ports"].get(str(port))
                continue
            reason = str(failure) if failure is not None else ""
            completed(-1)
            if node.get("error") is None:
                if isinstance(failure, NativeFlowFailure):
                    raise failure
                part = native_parts.get(key, {})
                raise NativeFlowFailure(reason, part.get("name") or part.get("label") or elements.short("flow.goto"),
                                        variables[_ORIGINAL_WORKING])
            variables[_LAST_FAILURE] = reason
            if on_error:
                on_error(key, reason)
            key = node["error"]
            continue
        if "native" in node or "fail" in node:
            try:
                if "fail" in node:
                    if variables[_LOG] and key in native_parts:
                        from native_variables import expand
                        variables[_LOG](key,"Info: Failing flow: "+expand(node["fail"],variables))
                    reason = node["fail"] or "Flow failed"
                    part = native_parts.get(key, {})
                    from interchange import FAIL
                    if part.get("element") == FAIL:
                        element = part.get("name") or part.get("label") or elements.short("flow.fail")
                        retained = variables[_ORIGINAL_WORKING] and _RENAMED_ORIGINAL not in variables
                        failure = ExplicitFlowFailure(node["fail"], element, key, retained)
                        capture_failed_working_file(failure, get_path(), reference, variables)
                        raise failure
                    raise ValueError(reason)
                if subflow_uid:
                    for field in subflow["blueprint"].get("properties", {}).get("fields", []) or []:
                        binding = field.get("fills")
                        if isinstance(binding, str) and binding.strip() and field["name"] in node["model"]:
                            variables[binding] = deepcopy(node["model"][field["name"]])
                    port = yield FlowCall(_iterate(
                        subflow, get_name, get_path, variables, definitions, original_name, original_path, source_name,
                        on_node, on_error, provenance, on_name, on_output, depth+1,
                        caller_continues or any(node["ports"].values())))
                    port = port or 0
                elif native_kind in (FOLDER_ITERATOR, LIST_ITERATOR):
                    port = run_iterator(node, target, variables, definitions, get_path(), get_name(), on_node, on_error, depth)
                else:
                    source_facts = provenance
                    if node.get("native") == TAG_NORMALIZER and steps.get("formulaDocument") and provenance:
                        import native_files
                        if not any(Path(provenance["root"]).is_relative_to(root) for root in native_files.mappings()):
                            # The staged media still has its own tags when sibling files are unavailable.
                            source_facts = None
                    builder_context = {"native_document": True} if document and node.get("native") == BUILDER_START else {}
                    port = yield from _run_native(node, get_name(), get_path(), original_path, original_name, source_name,
                                                  variables, source_facts, on_name, on_error, caller_continues, **builder_context)
                if port == 1 and node.get("native") == AUDIO_FILE and working[1] == original_path:
                    variables[_AUDIO_SOURCE_VIEW] = get_path()
                if port == 1 and (node.get("native") == AUDIO_CONVERT or node.get("native") in AUDIO_TARGETS):
                    audio, _, _, _, _ = refresh_audio_state(get_path(), variables)
                    if node.get("native") == AUDIO_FLAC:
                        tags = {key.casefold(): value for key, value in audio["format"].get("tags", {}).items()}
                        if track := positive_tag_number(str(tags.get("track", "")).partition("/")[0]):
                            variables["audio.track"] = track
                if port == 1 and node.get("native") in IMAGE_TRANSFORMS:
                    try:
                        info = image_info(get_path())
                    except (ValueError,OSError,subprocess.SubprocessError) as exc:
                        if on_error:
                            on_error(key,f"Could not refresh image metadata: {exc}")
                    else:
                        update_image_variables(info,variables,get_name())
            except (_CompleteFlow, reprocess.Request):
                completed(0)
                raise
            except InterruptedError:
                raise
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                from native_files import MissingTransferDestination, UnreadableCopySource
                from native_shell import CommandPlatformUnavailable

                completed(-1)
                if isinstance(exc, CommandPlatformUnavailable) and variables[_LOG]:
                    variables[_LOG](key, "Error: " + str(exc))
                if isinstance(exc, MissingTransferDestination) and variables[_LOG]:
                    variables[_LOG](key, "Error: No destination specified")
                    if exc.reported_reason:
                        variables[_LOG](key, "Error: " + exc.reported_reason)
                script_failure = isinstance(exc, ScriptFlowFailure)
                flac_failure = isinstance(exc, FlacSampleFormatFailure)
                if flac_failure and node.get("error") is None and variables[_LOG]:
                    variables[_LOG](key, "Error: " + str(exc))
                if script_failure and variables[_LOG]:
                    if node.get("error") is None:
                        variables[_LOG](key, "Flow Element returned error code: ScriptNode")
                        if exc.reported_reason:
                            variables[_LOG](key, "Final Failure Reason: " + exc.reported_reason)
                    elif exc.reported_reason:
                        variables[_LOG](key, "Clearing failure reason: " + exc.reported_reason)
                if node.get("error") is None:
                    from library_output import LibraryCleanupFailure

                    if isinstance(exc, ShellOutputFailure):
                        exc.capture(get_path(), variables.get(_WORKING_REFERENCE), variables)
                    if isinstance(exc, (NativeMediaFailure, LibraryCleanupFailure, MissingTransferDestination,
                                        UnreadableCopySource, MissingVariableName, MissingRunReference,
                                        CommandPlatformUnavailable)):
                        part = native_parts.get(key, {})
                        element = part.get("name") or part.get("label") or node["native"]
                        retained = variables[_ORIGINAL_WORKING] and _RENAMED_ORIGINAL not in variables
                        reason = exc.reported_reason if hasattr(exc, "reported_reason") else str(exc)
                        failure = ExplicitFlowFailure(reason, element, key, retained)
                        path = get_path()
                        capture_failed_working_file(failure, path, variables.get(_WORKING_REFERENCE), variables)
                        if (flac_failure and provenance and provenance.get("input_type") != "folder"
                                and (retained or path == variables.get(_AUDIO_SOURCE_VIEW))):
                            failure.selected = variables["file.original.path"]
                            failure.final_size = variables.get("file.original.size")
                        if isinstance(exc, UnreadableCopySource):
                            failure.selected = exc.source
                        if (isinstance(exc, LibraryCleanupFailure)
                                and (published := variables.get(PUBLISHED_WORKING)) and published[0] == path):
                            failure.published_output = (str(published[1]), published[2])
                        raise failure from exc
                    if isinstance(exc, NativeFlowFailure) and exc.element is None:
                        part = native_parts.get(key, {})
                        exc.element = part.get("name") or part.get("label") or node["native"]
                        if script_failure:
                            exc.element = "Script: " + exc.element
                    if (node.get("native") == "library.deliver"
                            and (provenance or {}).get("input_type") == "folder"):
                        original = bool(variables.get(_ORIGINAL_WORKING))
                        selected = variables.get(_SELECTED_DATES)
                        path = selected[1] if selected and selected[0] == get_path() else None
                        published = variables.get(PUBLISHED_WORKING)
                        if published and published[0] == get_path():
                            path = str(published[1])
                            original = (published[1] == Path(provenance["root"], provenance["relative"])
                                        and not variables.get(REMOVED))
                        raise FolderLibraryOutputFailure(str(exc), key, original, path) from exc
                    raise
                variables[_LAST_FAILURE] = "" if script_failure or flac_failure else str(exc)
                if on_error and not script_failure:
                    on_error(key, str(exc))
                key = node["error"]
                continue
            from native_convert import audio_mime
            if port == 1 and (node.get("native") in (AUDIO_FILE,AUDIO_CONVERT) or node.get("native") in AUDIO_TARGETS):
                from file_properties import ACCESS
                store = variables.get(ACCESS)
                if store:
                    store("set-output-mime",None,audio_mime(get_name()))
            if node.get("native") == "library.deliver" and not variables.pop(_SKIP_LIBRARY_DELIVERY, False) and on_output:
                on_output()
            completed(port)
            key = node["ports"].get(str(port))
            continue
        if "op" in node:
            native_kind = native_parts.get(key,{}).get("element")
            file_input = native_kind == "file.input"
            access_deferred = (variables.get(_ORIGINAL_ACCESS_DEFERRED) and variables[_ORIGINAL_WORKING]
                               and working[1] == original_path)
            direct_audio = (_TAG_WATCHED_AUDIO_SOURCE in variables and variables[_ORIGINAL_WORKING]
                            and working[1] == original_path)
            if native_kind == FAILURE_INPUT or file_input and (document.get("kind") == "drop" or access_deferred or direct_audio):
                completed(1)
                key = node["next"]
                continue
            completing = native_kind == "flow.complete"
            if completing and document.get("kind") == "failure":
                completed(0)
                return
            if completing:
                variables[_COMPLETED_AT_INPUT] = (variables[_ORIGINAL_WORKING]
                    and _RENAMED_ORIGINAL not in variables and _RETAINED_FOLDER_SOURCE not in variables
                    and _COMIC_SOURCE_SNAPSHOT not in variables and _DELETED_WORKING not in variables)
            published = variables.get(PUBLISHED_WORKING)
            selected = variables.get(_SELECTED_DATES)
            edited = variables.get(_CSHARP_EDITED_SIZE)
            flac = variables.get(_FLAC_OUTPUT_NAME)
            shell = variables.get(_SHELL_ORIGINAL_FILE)
            shell_selection = variables.get(_SHELL_SCRATCH_SELECTION)
            if completing and (access_deferred or reference is not None
                               or working[1] and working[1] == variables.get(_DELETED_WORKING)
                               or edited and edited[0] == working[1]
                               or flac and flac[0] == working[1]
                               or shell and shell.path == working[1]
                               or shell_selection and shell_selection[0] == working[1]
                               or published and published[0] == working[1]
                               or selected and selected[0] == working[1]):
                completed(0)
                raise _CompleteFlow()
            yield node["op"]
            if not completing and not file_input:
                variables[_ORIGINAL_WORKING] = False
            completed(0 if completing else 1)
            key = node["next"]
            continue
        if "subflow" in node:
            child = definitions[str(node["subflow"])]
            yield FlowCall(_iterate(
                child, get_name, get_path, variables, definitions, original_name, original_path, source_name,
                on_node, on_error, provenance, on_name, on_output, depth+1,
                caller_continues or node["next"] is not None))
            completed(1)
            key = node["next"]
            continue
        if "set" in node:
            variables[node["set"]] = node["value"]
            completed(1)
            key = node["next"]
            continue
        value = node["value"]
        if node["condition"] == "Original name ends with":
            matched = original_name.casefold().endswith(value.casefold())
        elif node["condition"] == "Original name contains":
            matched = value.casefold() in original_name.casefold()
        elif node["condition"] == "Failure reason contains":
            matched = value.casefold() in variables.get(_LAST_FAILURE, "").casefold()
        elif node["condition"] == "Variable equals":
            actual = lookup(variables,node["variable"])
            matched = isinstance(actual,(str,int,float)) and str(actual) == value
        elif node["condition"] == PREDICATES[0]:
            matched = Path(get_name()).suffix.casefold() == "." + value.lstrip(".").casefold()
        elif node["condition"] == PREDICATES[1]:
            matched = value.casefold() in get_name().casefold()
        else:
            matched = Path(get_path()).stat().st_size >= value
        completed(1 if matched else 2)
        key = node["yes"] if matched else node["no"]


def folder_iterator_files(model, variables):
    from native_variables import expand
    import native_files
    from collections import deque

    if not (model.get("folder") or "").strip():
        raise ValueError("No folder given")
    target = expand(model["folder"], variables)
    if not target:
        raise ValueError("Folder does not exist: ")
    folder = Path(target)
    root, parts = native_files.mapping(folder)
    pattern = model.get("pattern") or ""
    aliases = {"images": r"\.(jpg|jpeg|jpe|jp2|png|gif|bmp|webp)$",
               "videos": r"\.(ts|mp4|mkv|avi|mpe|mpeg|mov|mpv|flv|wmv|webm|avchd|h264|h265)$",
               "audio": r"\.(mp3|wav|ogg|aac|wma|flac|alac|m4a|m4p)$"}
    aliases["music"] = aliases["audio"]
    files = []
    pending = deque([()])
    with native_files.directory_fd(root) as base:
        while pending:
            relative = pending.popleft()
            with ExitStack() as stack:
                try:
                    fd = native_files.descend(base, (*parts, *relative), stack)[-1]
                except FileNotFoundError:
                    raise ValueError(f"Folder does not exist: {folder}") from None
                with os.scandir(fd) as entries:
                    for entry in entries:
                        path = str(folder.joinpath(*relative, entry.name))
                        if entry.is_dir(follow_symlinks=False) and model.get("recursive"):
                            pending.append((*relative, entry.name))
                        elif entry.is_file(follow_symlinks=False):
                            files.append(path)
    if not pattern.strip() or pattern in ("*", "*.*"):
        return files
    from native_convert import image_helper
    dotnet, helper = image_helper()
    expression = aliases.get(pattern.lower(), pattern)
    filtered = child_process.run([dotnet, str(helper), "folder-filter"], text=True,
                              input=json.dumps([expression, *files]), capture_output=True, timeout=30)
    if filtered.returncode:
        raise ValueError(filtered.stderr.strip() or "Folder filter failed")
    return json.loads(filtered.stdout)


def iterator_original_variables(variables, item, size, dates):
    source = Path(item.replace(chr(92), "/"))
    original_file_variables(variables, source)
    original_relative_name(variables, source)
    variables["file.original.size"] = size
    variables.pop("folder.original.size", None)
    if dates is not None:
        original_file_dates(variables, *dates)


def set_native_media_metadata(identities, metadata, types):
    from native_plugins import update_metadata_revision

    first = identities.get("OriginalMetadata") is None
    key = "OriginalMetadata" if first else "Metadata"
    identities[key] = metadata
    if not first:
        identities["MetadataFromOriginal"] = False
    update_metadata_revision(identities, key)
    prefix = "original/" if first else "current/"
    previous = identities.get("MetadataTypes", {})
    identities["MetadataTypes"] = {name: value for name, value in previous.items() if not name.startswith(prefix)}
    identities["MetadataTypes"].update({prefix + name: value for name, value in types.items()})


def run_iterator(node, child, variables, definitions, parent_path, parent_name, on_node, on_error, depth=0):
    from operations import apply
    from tempfile import TemporaryDirectory
    import native_files
    import shutil

    model = node["model"]
    from interchange import FOLDER_ITERATOR
    is_folder = node["native"] == FOLDER_ITERATOR
    if is_folder:
        noun = "file"
        items = folder_iterator_files(model, variables)
        if not items:
            if variables[_LOG]:
                variables[_LOG](node["id"], "Info: No files found to process")
            return 2
    else:
        noun = "item"
        key = (model.get("list") or "").lstrip("{").rstrip("}") or "CurrentList"
        items = variables.get(key)
        if not isinstance(items, list) or not items or any(v is not None and not isinstance(v, str) for v in items):
            raise ValueError("No list given")
    observe_child = variables.get(_ITERATOR_VISIT, on_node)
    progress = variables.get(_STEP_PROGRESS)
    info = variables.get(_STEP_INFO)
    active_part = variables.get(_ITERATOR_PARENT, node["id"])
    item_key = "File" if is_folder else "Item"
    total = len(items)
    if progress:
        progress(node["id"], 0)
    for index, item in enumerate(items, 1):
        if variables[_CANCELLED] and variables[_CANCELLED]():
            raise InterruptedError("Processing cancelled")
        item = item or ""
        local = {k:deepcopy(v) if isinstance(k, str) and v is not variables[_EXECUTED_ELEMENTS] else v for k,v in variables.items()}
        if observe_child is not on_node:
            local.pop(_REPORT_NATIVE_TITLE, None)
        local.update(IterationIndex=index, IterationTotal=total)
        local.pop(_WORKING_IDENTITY, None)
        local.pop(_WORKING_REFERENCE, None)
        local.pop(native_files.PUBLISHED_WORKING, None)
        local.pop(_ARCHIVE_INPUT_METADATA, None)
        parent_folder_input = _FOLDER_INPUT_SIZE in local
        local.pop(_FOLDER_INPUT_SIZE, None)
        local.pop(_SELECTED_LOCATION, None)
        local.pop(_SELECTED_SOURCE, None)
        local.pop(_WINDOWS_SELECTION_SPELLING, None)
        local.pop(_PATTERN_SCRIPT_SOURCE, None)
        local.pop(_CSHARP_SCRATCH_SELECTION, None)
        local.pop(_RENAMED_ORIGINAL, None)
        local.pop(_RENAMED_SIGNATURE, None)
        local.pop(_SELECTED_DATES, None)
        local.pop(_WINDOWS_SELECTION_MAPPING, None)
        local.pop(_WINDOWS_RECORDED_SELECTION, None)
        local.pop(_ITERATOR_OUTPUT_SOURCE, None)
        local.pop(_ITERATOR_ORIGINAL, None)
        local.pop(_REMOVED_ORIGINAL, None)
        local.pop(_DELETED_WORKING, None)
        local.pop(_CSHARP_MISSING_WORKING, None)
        local.pop(_CSHARP_MISSING_ORIGINAL, None)
        local.pop(_CSHARP_ORIGINAL_EDIT, None)
        local.pop(_SHELL_ORIGINAL_FILE, None)
        local.pop(_SHELL_SOURCE, None)
        local.pop(_SHELL_SCRATCH_SELECTION, None)
        local.pop(_COMIC_SOURCE_SNAPSHOT, None)
        local.pop(_VIRTUAL_PLUGIN_INPUT, None)
        local.pop(_STEP_PROGRESS, None)
        if info:
            local[_ITERATOR_PARENT] = active_part
            info(active_part, item_key, Path(item).name if is_folder else item)
        local[_ORIGINAL_WORKING] = True
        local[_RUN_IDENTITIES] = {key:value for key,value in variables[_RUN_IDENTITIES].items() if key not in (
            "OriginalMetadata", "Metadata", "MetadataTypes", "MetadataFromOriginal",
            "OriginalMetadataRevision", "MetadataRevision", "Parameters", "Library", "LibraryOutput",
        )}
        if context := variables.get(_PLUGIN_CONTEXT):
            parent_scope = context.get("ParameterScope", "")
            local[_PLUGIN_CONTEXT] = {**context, "ParameterScope":f"{parent_scope}/{uuid.uuid4().hex}"}
        if local[_LOG]:
            local[_LOG](node["id"], f"Info: Starting new {noun}: {item}")
        with TemporaryDirectory(dir=Path(parent_path).parent) as folder:
            local["temp"] = str(Path(folder).resolve())
            original = Path(folder) / "input"
            item_dates = folder_dates = None
            if item and item in (parent_name, variables.get("file.path")) and Path(parent_path).is_file():
                shutil.copyfile(parent_path, original)
                metadata = variables.get(_ARCHIVE_INPUT_METADATA) if variables[_ORIGINAL_WORKING] else None
                parent_stat = Path(parent_path).stat()
                local[_ARCHIVE_INPUT_METADATA] = metadata or (parent_stat.st_mtime_ns,parent_stat.st_mode)
                item_dates = (variables.get(_SOURCE_DATES) if metadata else
                              (native_files.creation_ns(parent_stat, parent_path), parent_stat.st_mtime_ns))
                folder_dates = variables.get(_FOLDER_DATES)
            elif Path(item).is_absolute():
                if any(Path(item).is_relative_to(root) for root in native_files.mappings()):
                    root, parts = native_files.mapping(item)
                    if parts:
                        with ExitStack() as stack:
                            fd = stack.enter_context(native_files.directory_fd(root))
                            try:
                                parent = native_files.descend(fd, parts[:-1], stack)[-1]
                                reader = stack.enter_context(native_files.checked_file(parent, parts[-1]))
                            except FileNotFoundError:
                                pass
                            else:
                                item_stat = os.fstat(reader.fileno())
                                item_dates = (native_files.creation_ns(item_stat, reader.fileno()), item_stat.st_mtime_ns)
                                parent_stat = os.fstat(parent)
                                folder_dates = (native_files.creation_ns(parent_stat, parent), parent_stat.st_mtime_ns)
                                local[_ARCHIVE_INPUT_METADATA] = (item_stat.st_mtime_ns,item_stat.st_mode)
                                local[_ITERATOR_OUTPUT_SOURCE] = (root, "/".join(parts), item_stat)
                                with original.open("wb") as out:
                                    shutil.copyfileobj(reader, out)
            if not is_folder and not original.is_file():
                local[_VIRTUAL_PLUGIN_INPUT] = item
            original_size = original.stat().st_size if original.is_file() else 0
            name = Path(item).name
            working = original
            if item_dates is not None:
                local[_SOURCE_DATES] = item_dates
            if folder_dates is not None:
                local[_FOLDER_DATES] = folder_dates
            if is_folder:
                if FOLDER_VARIABLE_SCOPE in local:
                    local[FOLDER_VARIABLE_SCOPE] = frozenset()
                iterator_original_variables(local, item, original_size, item_dates)
                if parent_folder_input:
                    local["file.original_name"] = variables["folder.original_name"]
                    folder_size = native_files.script_directory_size(original.parent, original.parent,
                                                                     str(Path(item).parent))
                    local["folder.size"] = local["folder.original.size"] = folder_size
            else:
                # List iteration selects an input without refreshing the inherited file variables.
                local[_WORKING_IDENTITY] = (name, working)
                local[_ITERATOR_ORIGINAL] = (item, original_size, item_dates)
            def renamed(value):
                nonlocal name
                name = value
            iterator = resolve_flow_calls(_iterate(child, lambda:name, lambda:working, local, definitions,
                                                   item, original, item, observe_child, on_error, None, renamed, None, depth+1))
            step = 0
            try:
                while True:
                    try:
                        operation = next(iterator)
                    except StopIteration as done:
                        result = done.value or 0
                        break
                    if isinstance(operation, RestoreWorkingFile):
                        working, name = original, Path(item).name
                        continue
                    if isinstance(operation, DeleteWorkingFile):
                        working = operation.path
                        continue
                    if isinstance(operation, VirtualWorkingFile):
                        working = operation.activate(working, original)
                        continue
                    step += 1
                    dest = Path(folder) / f"step-{step}"
                    try:
                        name = apply(operation, working, dest, name)
                    except InterruptedError:
                        raise
                    except (ValueError, OSError, RuntimeError) as error:
                        if not getattr(operation, "catch_error", False):
                            raise
                        operation.failure = str(error)
                    else:
                        if getattr(operation, "restores_virtual", False):
                            working = original
                        elif not getattr(operation, "retains_working", False):
                            working = dest
            finally:
                iterator.close()
                if info:
                    info(active_part, "Element", None)
                    info(active_part, item_key, None)
            if result not in (0, 1):
                # The pinned Folder Iterator logs the result wrapper. List Iterator logs its value.
                reported = "Noctiflux.Scripting.Result`1[System.Int32]" if is_folder else result
                raise ValueError(f"Unexpected result from {noun}: {reported}")
        if progress:
            fraction = c_float(index / total).value
            progress(node["id"], c_float(fraction * 100).value)
    return 1


def file_extension_output(model, name, original_name):
    extensions = model.get("extensions")
    if not extensions:
        from native_media import NativeMediaFailure

        raise NativeMediaFailure("No extensions specified")
    suffixes = tuple(ext.lower() for ext in extensions if ext)
    return 1 if name.lower().endswith(suffixes) or original_name.lower().endswith(suffixes) else 2


def failure_match_output(model, variables, reason):
    from native_variables import expand
    pattern = expand(model.get("reason") or "", variables)
    reason = (reason or "").strip()
    if not reason:
        return 2
    if pattern.strip() in ("", "*"):
        return 1
    from file_properties import string_matches
    return 1 if string_matches(pattern, reason) else 2


def random_output(outputs):
    # Basic seeds System.Random with the UTC millisecond on each execution.
    # Its first sample is linear modulo Int32.MaxValue for all 1000 such seeds.
    millisecond = time.time_ns() // 1_000_000 % 1000
    modulus = 2**31 - 1
    sample = (1559595546 - millisecond * 1025583828) % modulus
    return 1 + sample * outputs // modulus


def log_contains(model, variables, lines):
    from native_variables import expand
    from file_properties import string_matches
    text = expand(model.get("text") or "",variables)
    found = bool(text.strip()) and string_matches(text, os.linesep.join(lines))
    if found:
        message = f"Info: Found '{text}' in log."
    elif text:
        message = f"Warning: Did not find '{text}' in log."
    else:
        message = "Warning: No text defined"
    return (1 if found else 2),message


def pattern_match(model, variables, original_name, log=None):
    pattern = model.get("pattern")
    if not pattern:
        return 1
    from native_convert import image_helper
    dotnet, helper = image_helper()
    result = child_process.run([dotnet,str(helper),"pattern-match"],capture_output=True,text=True,
                            input=json.dumps([pattern,variables["file.path"],original_name]),timeout=30)
    if result.returncode:
        from native_media import NativeMediaFailure

        first_line = next(iter(result.stderr.splitlines()), "")
        _, kind, detail = first_line.partition("System.Text.RegularExpressions.RegexParseException: ")
        if kind:
            diagnostic = "Pattern error: " + detail
            if log:
                log(diagnostic)
            raise NativeMediaFailure(diagnostic, reported_reason="")
        raise ValueError("Pattern error: " + first_line if first_line else "Pattern match failed")
    match = json.loads(result.stdout)
    if match is None:
        return 2
    variables["PatternMatch"] = match
    return 1




@contextmanager
def workflow_image(target, working, original, original_name, working_name):
    import native_files
    with ExitStack() as stack:
        if target in (str(working), working_name):
            stream = stack.enter_context(Path(working).open("rb"))
        elif target == original_name:
            stream = stack.enter_context(Path(original).open("rb"))
        else:
            root, parts = native_files.mapping(target)
            if not parts:
                raise ValueError("Expected a mapped image file")
            try:
                fd = stack.enter_context(native_files.directory_fd(root))
                parent = native_files.descend(fd, parts[:-1], stack)[-1]
                stream = stack.enter_context(native_files.checked_file(parent, parts[-1]))
            except FileNotFoundError as error:
                error.filename = str(root.joinpath(*parts))
                raise
        yield stream


_HTTP_ERROR_NAMES = {
    300: "MultipleChoices", 301: "MovedPermanently", 302: "Found",
    303: "SeeOther", 304: "NotModified", 305: "UseProxy",
    306: "Unused", 307: "RedirectKeepVerb", 308: "PermanentRedirect",
    400: "BadRequest", 401: "Unauthorized", 402: "PaymentRequired",
    403: "Forbidden", 404: "NotFound", 405: "MethodNotAllowed",
    406: "NotAcceptable", 407: "ProxyAuthenticationRequired", 408: "RequestTimeout",
    409: "Conflict", 410: "Gone", 411: "LengthRequired",
    412: "PreconditionFailed", 413: "RequestEntityTooLarge", 414: "RequestUriTooLong",
    415: "UnsupportedMediaType", 416: "RequestedRangeNotSatisfiable", 417: "ExpectationFailed",
    421: "MisdirectedRequest", 422: "UnprocessableEntity", 423: "Locked",
    424: "FailedDependency", 426: "UpgradeRequired", 428: "PreconditionRequired",
    429: "TooManyRequests", 431: "RequestHeaderFieldsTooLarge", 451: "UnavailableForLegalReasons",
    500: "InternalServerError", 501: "NotImplemented", 502: "BadGateway",
    503: "ServiceUnavailable", 504: "GatewayTimeout", 505: "HttpVersionNotSupported",
    506: "VariantAlsoNegotiates", 507: "InsufficientStorage", 508: "LoopDetected",
    510: "NotExtended", 511: "NetworkAuthenticationRequired",
}


def thumbnail_image(target, working, original, original_name, working_name, log, *, open_image=None, deadline=None):
    from http.client import HTTPException
    from urllib.error import HTTPError
    from native_convert import image_helper
    from outbound_guard import urlopen

    dotnet, helper = image_helper()
    command = [dotnet, str(helper), "thumbnail"]

    def time_left(default):
        if deadline is None:
            return default
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Thumbnail preparation timed out")
        return min(default, remaining)

    if target.lower().startswith(("http:", "https:")):
        log("Info: URL specified for thumbnail image: " + target)
        limit = 10 * 1024 * 1024
        try:
            with urlopen(target, timeout=time_left(30)) as response:
                length = response.headers.get("Content-Length", "")
                if length.isdecimal() and int(length) > limit:
                    raise ValueError("File exceeds maximum allowed size.")
                data = response.read(limit + 1)
                if len(data) > limit:
                    raise ValueError("File size exceeded limit during download.")
        except HTTPError as error:
            error.close()
            log("Warning: Failed to download: " + _HTTP_ERROR_NAMES.get(error.code, str(error.code)))
            return None
        except (OSError, HTTPException, ValueError) as error:
            log("Warning: " + str(error))
            return None
        result = child_process.run(command, input=data, capture_output=True, timeout=time_left(60))
    else:
        source = open_image(target) if open_image else workflow_image(target, working, original, original_name, working_name)
        with source as reader:
            result = child_process.run(command, stdin=reader, capture_output=True, timeout=time_left(60))
    if result.returncode:
        log("Info: Failed creating thumbnail: " + result.stderr.decode(errors="replace").strip())
        return None
    return result.stdout


def encoded_log_image(reader, *, timeout=60):
    import base64
    from native_convert import image_helper

    dotnet, helper = image_helper()
    result = child_process.run([dotnet, str(helper), "log-image"], stdin=reader,
                            capture_output=True, timeout=timeout)
    if result.returncode:
        return None, result.stderr.decode(errors="replace").rstrip()
    data = base64.b64encode(result.stdout).decode("ascii")
    return "data:image/jpeg;base64," + data + ":640x480", None


def image_log_entries(target, working, original, original_name, working_name):
    if not target.strip():
        return 2, ["Warning: No image defined"]
    with ExitStack() as stack:
        try:
            reader = stack.enter_context(workflow_image(target, working, original, original_name, working_name))
        except FileNotFoundError as error:
            return 2, ["Info: Not an image: " + target, f"Info: Image '{error.filename}' does not exist"]
        except (OSError, ValueError) as error:
            return 2, [f"Warning: {error}"]
        entry, diagnostic = encoded_log_image(reader)
        if entry:
            return 1, [entry]
        return 2, ["Info: Not an image: " + target, f"Info: {diagnostic}"]


def restore_shell_original(original, path, source_name, provenance, variables, on_name, keep_previous):
    import library_inputs
    import native_files
    from libraries import MANUAL_LIBRARY_UID

    binding = variables[_SHELL_SOURCE]
    prior = variables.get(_SHELL_ORIGINAL_FILE)
    name = variables["file.original.name"]
    current = prior is not None and prior.path == path and variables[_ORIGINAL_WORKING]
    size = binding.size
    final_size = binding.selected_size
    original_size = None if binding.downloaded else binding.size
    physical = binding.path
    missing = False
    with ExitStack() as stack:
        if binding.downloaded:
            selection = variables.get(_SELECTED_LOCATION)
            library = variables[_RUN_IDENTITIES]["Library"]["Uid"]
            if library not in (MANUAL_LIBRARY_UID, str(uuid.UUID(int=0))):
                # A watched flow selects its library path even after downloading scratch.
                physical = Path(source_name)
                final_size = binding.size
                missing = True
            elif current and prior.restored_path is not None and prior.restored_path == path and path != binding.path:
                physical = path
                size, final_size = prior.restored_variable_size, prior.size
            elif (selection and selection[0] == path and selection[1].is_absolute()
                  and selection[1].is_relative_to(Path(original).parent)):
                # Original File keeps a selection already in the downloaded runner workspace.
                if path.name != selection[1].name:
                    rename = RenameWorkingFile(selection[1].name)
                    yield rename
                    path = rename.path
                physical = path
                size = final_size = path.stat().st_size
            elif binding.path.is_file():
                yield RestoreWorkingFile(keep_previous, retained_path=binding.path)
                path = binding.path
            else:
                missing = True
        else:
            source = native_files.open_original_source(stack, provenance)
            if source is None:
                missing = True
            elif source[0] != physical:
                return None
            else:
                _, directory, leaf, entry = source
                final_size = entry.st_size
                if not current:
                    size = final_size
                elif prior.restored_variable_size is not None:
                    size = prior.restored_variable_size
                elif physical != Path(source_name):
                    size = prior.size
                observed = native_files.signature(entry)
                if not current or observed != binding.signature:
                    reader = stack.enter_context(library_inputs.open_file(directory, leaf, observed))
                    restore = native_files.EditedScriptInput(reader, observed)
                    restore.keep_previous = keep_previous
                    yield restore
                    path = restore.output_path
                    variables[_SHELL_SOURCE] = binding._replace(signature=observed)
    if missing:
        path = original.with_name(".shell-missing-" + uuid.uuid4().hex)
        variables[_DELETED_WORKING] = path
        yield DeleteWorkingFile(path, logical_result=(str(source_name), final_size))
    else:
        variables.pop(_DELETED_WORKING, None)
    stem, extension = filename_parts(physical.name)
    variables.update({"file.path": str(physical), "folder.path": str(physical.parent),
                      "folder.name": physical.parent.name, "file.name": physical.name, "file.stem": stem,
                      "file.extension": extension, "ext": extension, "file.size": size})
    variables.pop(_SELECTED_DATES, None)
    variables.pop(_SHELL_SCRATCH_SELECTION, None)
    variables[_WORKING_IDENTITY] = (name, path)
    variables[_SHELL_ORIGINAL_FILE] = ShellWorkingState(path, str(source_name), final_size, original_size, size, physical)
    _, last_valid = variables.get(_WORKING_SIZES, (0, 0))
    variables[_WORKING_SIZES] = (final_size, final_size if final_size > 1 else last_valid)
    if on_name:
        on_name(name)
    return path


def restore_original_working_file(original, variables, on_name, *, keep_previous=False, shell_context=None):
    import native_files

    restored = original
    restored_shell = None
    variables.pop(native_files.PUBLISHED_WORKING, None)
    variables.pop(_SELECTED_SOURCE, None)
    variables.pop(_WINDOWS_SELECTION_SPELLING, None)
    if (upload := variables.get(_DROP_OWNED_UPLOAD)) and not upload.exists():
        working = Path(original).with_name(".missing-filedrop-" + uuid.uuid4().hex)
        variables[_DELETED_WORKING] = working
        variables[_SELECTED_LOCATION] = (working, upload.path)
        variables[_ORIGINAL_WORKING] = False
        variables.pop(_WORKING_IDENTITY, None)
        variables["file.size"] = 0
        if on_name:
            on_name(upload.path.name)
        yield DeleteWorkingFile(working, logical_result=(str(upload.path), 0))
        return
    removal = variables.get(_REMOVED_ORIGINAL)
    if removal is None and relocated_rename(variables):
        removal = (None, Path(original).with_name(".moved-original-" + uuid.uuid4().hex))
    if missing := variables.get(_CSHARP_MISSING_ORIGINAL):
        variables["file.size"] = 0
        variables[_WORKING_SIZES] = (0, variables[_WORKING_SIZES][1])
        operation = csharp_missing_working_file(original, *missing, variables)
        yield operation
        restored = operation.path
        if on_name:
            on_name(variables["file.original.name"])
    elif removal is None:
        if retained := variables.get(_RETAINED_FOLDER_SOURCE):
            from folder_input import RetainedFolderSnapshot

            snapshot = RetainedFolderSnapshot(*retained)
            yield snapshot
            restored = snapshot.output_path
            variables["file.size"] = 0
            variables[_WORKING_SIZES] = (0, 0)
            if on_name:
                on_name(variables["file.original.name"])
        elif edited := variables.get(_CSHARP_ORIGINAL_EDIT):
            import library_inputs

            physical, expected = edited
            with library_inputs.parent_directory(physical.parent) as parent:
                with library_inputs.open_file(parent, physical.name, expected) as reader:
                    restore = native_files.EditedScriptInput(reader, expected)
                    yield restore
            restored = restore.output_path
            if on_name:
                on_name(variables["file.original.name"])
        elif snapshot := variables.get(_COMIC_SOURCE_SNAPSHOT):
            restore = native_files.SelectWorkingFile(snapshot, keep_previous=False, catch_error=True)
            yield restore
            if restore.failure:
                raise ValueError(restore.failure)
            restored = restore.output_path
            if on_name:
                on_name(variables["file.original.name"])
        else:
            if shell_context and _SHELL_SOURCE in variables:
                restored_shell = yield from restore_shell_original(original, *shell_context, variables, on_name, keep_previous)
            if restored_shell is None:
                yield RestoreWorkingFile(keep_previous) if keep_previous else RESTORE_INPUT
            else:
                restored = restored_shell
        if renamed := variables.get(_RENAMED_ORIGINAL):
            variables[_SELECTED_LOCATION] = (original, renamed)
            if on_name:
                on_name(renamed.name)
        else:
            variables.pop(_SELECTED_LOCATION, None)
    else:
        part, deleted = removal
        _, previous_size = variables.get(_WORKING_SIZES, (0, 0))
        variables[_DELETED_WORKING] = deleted
        yield DeleteWorkingFile(deleted, (part, previous_size) if part else None)
        restored = deleted
        variables[_SELECTED_LOCATION] = (deleted, Path(variables["file.original.path"]))
        variables["file.size"] = 0
        variables[_WORKING_SIZES] = (0, previous_size)
        if on_name:
            on_name(variables["file.original.name"])
    if restored_shell is None:
        variables.pop(_WORKING_IDENTITY,None)
    variables[_ORIGINAL_WORKING] = removal is None and not missing
    identities = variables[_RUN_IDENTITIES]
    if identities.get("OriginalMetadata") is not None:
        from native_plugins import update_metadata_revision
        identities["Metadata"] = identities["OriginalMetadata"]
        identities["MetadataFromOriginal"] = True
        types = identities.get("MetadataTypes", {})
        identities["MetadataTypes"] = {key:value for key,value in types.items() if not key.startswith("current/")}
        identities["MetadataTypes"].update({"current/"+key.removeprefix("original/"):value for key,value in types.items()
                                             if key.startswith("original/")})
        update_metadata_revision(identities, "Metadata")
    return restored


def _run_native(node, name, path, original, original_name, source_name, variables, provenance, on_name, on_error,
                caller_continues=False, *, native_document=False):
    import native_files
    import native_variables
    from interchange import DROP_MOVE, FOLDER_DATE, FILE_DATE, TOUCH, RENAMER, PATTERN_REPLACE, PATTERN_MATCH, SET_WORKING_FILE, WRITE_TEXT, MOVE_FOLDER, CREATE_FOLDER, FOLDER_EXISTS, HARD_LINKS, AGENT, LIBRARY, CHECKSUMS, BUILDER_TYPES, CONVERT_TYPES, EXTENSION, FILE_TYPES, FAIL_MATCH, MATCH, LOG, LOG_CONTAINS, LOG_IMAGE, NOTIFICATION, APPRISE, DISCORD, GOTIFY, PUSHBULLET, PUSHOVER, TELEGRAM, HTML_LINKS, HTML_IMAGES, PDF_CONTAINS, PDF_MATCHES, PDF_TO_TEXT, OUTPUT_PATH, SET_THUMBNAIL, LOG_VARIABLES, RANDOM, SLEEP, CSHARP, NEXTCLOUD_TYPES, TMDB_TYPES, URL_TYPES, VARIABLE_TYPES, PROPERTY_TYPES
    import native_javascript
    import native_shell
    from interchange import INPUT_FOLDER

    kind = node["native"]
    import element_plugins
    if element_plugins.owns(kind):
        visible = {key: value for key, value in variables.items() if isinstance(key, str)}
        log = variables[_LOG]
        port, target = element_plugins.run(kind, node.get("model") or {}, path, visible,
                                           (lambda message: log(node["id"], "Info: " + message)) if log else (lambda message: None))
        for key, value in visible.items():
            if isinstance(key, str) and variables.get(key, visible) is not value:
                variables[key] = value
        if target is not None and target != path:
            yield from select_script_working_file(target, path, None, variables, node["id"])
        return port
    if kind == INPUT_FOLDER:
        if (provenance or {}).get("input_type") != "folder":
            raise ValueError("Input Folder requires a directory input")
        return 1
    saved_script = native_javascript.saved_document(kind, variables.get(native_javascript.SCRIPTS))
    saved_language = (saved_script or {}).get("language", 0)
    if saved_language:
        if not native_shell.approved(saved_script["code"], saved_language):
            raise ValueError(f"Flow script needs an identical operator-installed copy: {saved_script['name']}")
        kind = native_shell.SAVED_SCRIPT_TYPES[saved_language]
        node = {**node, "model": {"code": saved_script["code"], "outputs": len(saved_script["outputs"])}}
        if variables[_LOG]:
            from script_documents import LANGUAGES
            variables[_LOG](node["id"], f"Info: Executing {LANGUAGES[saved_language]} Script")
    reference = variables.get(_WORKING_REFERENCE)
    if kind == "library.deliver":
        generated = variables.get(_FLAC_OUTPUT_NAME)
        if generated and generated[0] == path and generated[0].name == name:
            name = generated[1]
            if on_name:
                on_name(name)
        def log_output(message):
            if variables[_LOG]:
                variables[_LOG](node["id"], message)
        def fail_output(reason):
            log_output("Error: " + reason)
            raise ValueError(reason)
        options = variables[_RUN_IDENTITIES].get("LibraryOutput")
        uses_fallback = options is None
        item_source = variables.get(_ITERATOR_OUTPUT_SOURCE) if uses_fallback else None
        def variable(name):
            return next((v for k, v in variables.items() if isinstance(k, str) and k.casefold() == name), None)
        flux_enabled = False
        continues = caller_continues or node["ports"].get("1") is not None
        published = variables.get(native_files.PUBLISHED_WORKING)
        continues_publication = bool(published and published[0] == path)
        local_native_output = bool(variables.get(LOCAL_LIBRARY_OUTPUT))
        windows_local = os.name == "nt" and not variables[DEFERRED_LIBRARY_OUTPUT]
        handoff = variables.get(_TERMINAL_HANDOFF) if not (uses_fallback or continues or continues_publication) else None
        inline_output = (variables[_INLINE_LIBRARY_OUTPUT] if not uses_fallback and not reference
                         and (continues or continues_publication)
                         and (provenance or {}).get("input_type") != "folder" else None)
        def moved(destination):
            variables[_SELECTED_LOCATION] = (path, destination)
            variables[_ORIGINAL_WORKING] = False
            variables.pop(_WORKING_IDENTITY, None)
        if uses_fallback:
            flux = variable("fluxfile")
            flux_enabled = flux != 0 if isinstance(flux, (int, float)) else str(flux).strip().lower() in ("true", "1", "yes", "on")
            if flux_enabled:
                directory = str(Path(original_name).parent).replace("/input", "/output").replace("\\input", "\\output")
                options = {"OutputDestination":directory, "AlwaysMove":True, "OnCompletion":1}
                log_output("Info: Original File: " + original_name)
                log_output("Info: Output Destination: " + directory)
            else:
                destination = variable("libraryoutputpath")
                if destination is None:
                    fail_output("Library Output is not configured.")
                options = {"OutputDestination":str(destination)}
        from native_variables import expand
        pattern = None if flux_enabled else variable("renamepattern")
        renamed = ""
        absolute_rename = False
        if pattern is not None:
            renamed = expand(str(pattern), variables)
            if handoff or inline_output:
                renamed = renamed.replace(chr(92), "/")
            absolute_rename = (os.name == "nt" or local_native_output or handoff or inline_output) and bool(
                Path(renamed).anchor or re.match(r"^[a-zA-Z]:", renamed))
            log_output("Info: Renaming pattern to '" + renamed + "'")
            relative = (variables.get("libraryFile.RelativePath") or "").replace(chr(92), "/")
            if "/" in relative:
                renamed = str(Path(relative).parent / renamed)
        def handoff_rename():
            if absolute_rename:
                fail_output("Rename pattern must be relative to the library output destination")
            token = renamed.replace(chr(92), "/") if renamed.strip() else ""
            if token and not all(native_files.leaf(part) for part in native_files.relative_parts(token)):
                fail_output("Invalid Library Output rename pattern")
            return token

        def handoff_output(original_working):
            handoff(node["id"], original_working, handoff_rename())

        def publish_inline(original_working):
            previous = variables.get(_INLINE_OUTPUT_VISIT)
            previous_visit = previous[1] if previous and previous[0] == path and continues_publication else None
            visit, result = inline_output(path, name, node["id"], original_working, handoff_rename(), previous_visit)
            destination = Path(result["path"])
            moved(destination)
            if on_name:
                on_name(destination.name)
            variables[_INLINE_OUTPUT_VISIT] = (path, visit)
            variables[native_files.PUBLISHED_WORKING] = (path, destination, result["signature"])
            variables[_SKIP_LIBRARY_DELIVERY] = True
            if result["removed"]:
                variables[native_files.REMOVED] = True

        def publish_local():
            if absolute_rename:
                fail_output("Rename pattern must be relative to the library output destination")
            from library_output import prune_after_move, run_local_node

            source_facts = provenance
            if item_source:
                source_facts = (item_source if isinstance(item_source, dict)
                                else native_files.provenance(*item_source, with_siblings=False))
                variables[_ITERATOR_OUTPUT_SOURCE] = source_facts
            original_working = variables[_ORIGINAL_WORKING] if item_source or options.get("ReplaceOriginal") else is_original
            destination, signature, removed, receipt = run_local_node(
                path, original, name, variables, source_facts, options=options, renamed=renamed,
                fallback=uses_fallback, original_working=original_working, part=node["id"])
            moved(destination)
            if on_name:
                on_name(destination.name)
            variables[native_files.PUBLISHED_WORKING] = (path, destination, signature, receipt)
            variables[_SKIP_LIBRARY_DELIVERY] = True
            if removed:
                variables[native_files.REMOVED] = True
                if not options.get("ReplaceOriginal") and options.get("OnCompletion") == 2:
                    prune_after_move(provenance, variables[_RUN_IDENTITIES].get("LibraryExtensions"), local=local_native_output)

        def move_model(destination, delete_original):
            model = {"destination_path":str(destination), "move_folder":False, "delete_original":delete_original}
            if renamed.strip():
                target = Path(destination) / renamed
                model.update(destination_path=str(target.parent), destination_file=target.name)
            return model
        if not options.get("ReplaceOriginal"):
            if not (options.get("OutputDestination") or "").strip():
                fail_output("Output Destination is not configured.")
            log_output("Info: Moving file to new location")
            library_file = variables.get("libraryFile.Name") or original_name
            if handoff or inline_output:
                is_original = variables[_ORIGINAL_WORKING] and path == original
            else:
                is_original = variables["file.path"].casefold() == library_file.casefold()
            log_output("Info: Is original file: " + str(is_original))
            if is_original and not options.get("AlwaysMove"):
                log_output("Info: Original file and not set as always move, skipping")
                if handoff:
                    handoff(node["id"], True, "")
                else:
                    variables[_SKIP_LIBRARY_DELIVERY] = True
                    if (local_native_output or windows_local) and not (uses_fallback or continues or continues_publication):
                        from library_output import verified_retained_original

                        if source := verified_retained_original(provenance, path):
                            variables[native_files.PUBLISHED_WORKING] = (path, source, provenance["signature"], None)
            elif _FOLDER_INPUT_SIZE in variables:
                fail_output("Cannot move directories")
            elif handoff:
                handoff_output(is_original)
            elif inline_output:
                publish_inline(is_original)
            elif item_source or local_native_output or (os.name == "nt" and (windows_local or uses_fallback or continues or renamed.strip() or continues_publication)):
                publish_local()
            elif uses_fallback or continues or renamed.strip():
                model = move_model(options["OutputDestination"], options.get("OnCompletion") in (1, 2))
                transfer_port = native_files.evaluate(native_files.MOVE, model, path, original, name, variables,
                                      provenance, original_working=is_original, on_name=on_name, on_location=moved,
                                      on_warning=lambda message:log_output("Warning: " + message))
                variables[_SKIP_LIBRARY_DELIVERY] = True
                if transfer_port == 1 and options.get("OnCompletion") == 2:
                    from library_output import prune_after_move
                    prune_after_move(provenance, variables[_RUN_IDENTITIES].get("LibraryExtensions"))
        elif handoff:
            handoff_output(variables[_ORIGINAL_WORKING] and path == original)
        elif inline_output:
            publish_inline(variables[_ORIGINAL_WORKING] and path == original)
        elif (provenance or {}).get("input_type") == "folder":
            publish_local()
        elif local_native_output or (os.name == "nt" and (windows_local or continues or renamed.strip() or continues_publication)):
            publish_local()
        elif continues or renamed.strip():
            operation, model = native_files.REPLACE_ORIGINAL, {}
            if renamed.strip():
                root = variables[_RUN_IDENTITIES].get("LibraryPath")
                if not root:
                    fail_output("Library path is required for renamed replacement")
                operation, model = native_files.MOVE, move_model(root, True)
            native_files.evaluate(operation, model, path, original, name, variables,
                                  provenance, original_working=variables[_ORIGINAL_WORKING],
                                  on_name=on_name, on_location=moved)
            variables[_SKIP_LIBRARY_DELIVERY] = True
        return 1
    if kind in (native_extract_audio.KIND, native_extract_subtitles.KIND) and not variables.get(_VIDEO_INFO_LOADED):
        if variables[_LOG]:
            variables[_LOG](node["id"], "Warning: No codec information loaded, use a 'VideoFile' flow element first")
        raise ValueError("Flow Element returned error code: " + elements.short(kind))
    import native_web_request
    import native_email
    import native_arr
    import native_plex
    import native_executor
    import native_docker
    import native_anilist
    import native_music
    import native_trickplay
    import native_bif
    import native_jellyfin
    if kind == reprocess.KIND:
        try:
            reprocess.execute(node["model"], uuid.UUID(variables[_RUN_IDENTITIES]["Agent"]["Uid"]))
        except ValueError as error:
            raise NativeFlowFailure(str(error), None, variables[_ORIGINAL_WORKING]) from error
    if kind == ORIGINAL_FILE:
        restored = yield from restore_original_working_file(original, variables, on_name,
                                                            shell_context=(path, source_name, provenance))
        if restored == original and variables[_ORIGINAL_WORKING]:
            variables[_EXPLICIT_ORIGINAL_RESTORE] = original_name
        port = 1
    elif kind == native_files.DELETE_PATH and (
            not (delete_path := native_variables.expand(node["model"].get("file_name") or "", variables))
            or Path(delete_path).is_absolute() and Path(delete_path) == Path(path)):
        working = Path(path)
        logical = Path(variables["file.path"])
        selected = variables.get(_SELECTED_LOCATION)
        logical_result = (str(logical), 0) if selected and selected[0] == working else None
        shared_input = False
        if variables[_ORIGINAL_WORKING] and provenance and logical == Path(provenance["root"], provenance["relative"]):
            if provenance.get("folder_root_link"):
                try:
                    native_files.source_folder_mapping(provenance["root"])
                    shared_input = True
                except ValueError:
                    pass
            else:
                shared_input = any(Path(provenance["root"]).is_relative_to(root) for root in native_files.mappings())
        if shared_input:
            if provenance.get("input_type") == "folder":
                import folder_input
                folder_input.remove_source(provenance, recovery=source_effect(variables, node, provenance))
            else:
                native_files.evaluate(native_files.DELETE_ORIGINAL, {}, path, original, name, variables, provenance,
                                      recovery=source_effect(variables, node, provenance))
        elif (captured := variables.get(_SELECTED_SOURCE)) and captured[0] == working and captured[1]:
            _, facts, previous, renamed_signature = captured
            native_files.remove_selected_working_file(facts, original, previous, renamed_signature)
        if working == Path(original):
            # Preserve the queued snapshot even when the mapped source is removed.
            working = working.with_name(".deleted-working-" + uuid.uuid4().hex)
        else:
            native_files.delete_working_file(working)
        part = None
        if shared_input:
            part = node["id"] if provenance.get("input_type") != "folder" else None
            variables[_REMOVED_ORIGINAL] = (part, working)
        variables[_DELETED_WORKING] = working
        yield DeleteWorkingFile(working, (part, 0) if part else None,
                                logical_result=logical_result if not part else None)
        variables[_SELECTED_LOCATION] = (working, logical)
        variables.pop(_WORKING_IDENTITY, None)
        variables[_ORIGINAL_WORKING] = False
        variables["file.size"] = 0
        variables[_WORKING_SIZES] = (0, 0)
        port = 1
    elif kind in (LIBRARY, AGENT):
        is_library = kind == LIBRARY
        current = variables[_RUN_IDENTITIES]["Library" if is_library else "Agent"]
        if current is None:
            reason = "Library is null in Flow" if is_library else "Agent is null in Flow"
            if variables[_LOG]:
                variables[_LOG](node["id"], "Error: " + reason)
            raise ValueError(reason)
        selected = node["model"].get("library" if is_library else "worker")
        if selected is None:
            raise MissingRunReference("Object reference not set to an instance of an object.")
        match = uuid.UUID(selected["id"]) == uuid.UUID(current["Uid"])
        port = 1 if match else 2
        if variables[_LOG]:
            action = "from library" if is_library else "processing on agent"
            name = (current.get("Name") if match else selected.get("name")) or ""
            prefix = "Is " if match else "Is not "
            variables[_LOG](node["id"], f"Info: {prefix}{action}: {name}")
    elif kind in CHECKSUMS:
        from native_media import VideoTimeSpan
        algorithm = CHECKSUMS[kind]
        started = time.monotonic_ns()
        try:
            with open(path, "rb") as working:
                digest = hashlib.file_digest(working, algorithm.lower()).hexdigest()
        except FileNotFoundError as error:
            raise MissingChecksumInput(node["id"], variables["file.path"]) from error
        elapsed = VideoTimeSpan((time.monotonic_ns() - started) / 1_000_000_000)
        variables[algorithm] = variables["Checksum"] = digest
        if variables[_LOG]:
            variables[_LOG](node["id"],f"Info: {algorithm} of working file: {digest}")
            variables[_LOG](node["id"],f"Info: Time taken to compute hash: {elapsed}")
        port = 1
    elif kind == LOG_CONTAINS:
        port,message = log_contains(node["model"],variables,variables[_LOG_LINES])
        variables[_LOG](node["id"],message)
    elif kind in (HTML_LINKS, HTML_IMAGES):
        from native_variables import expand
        from native_convert import image_helper
        model = node["model"]
        value = expand(model.get("path") or "",variables)
        target = value if value.strip() else variables["file.path"]
        try:
            with workflow_image(target,path,original,original_name,variables["file.path"]) as reader:
                raw = reader.read(10000001)
        except (OSError,ValueError):
            if target.find("\n") <= 0 and len(target.encode("utf-16-le")) <= 4000:
                raise ValueError("File does not exist: " + target) from None
            html = target
        else:
            if len(raw)>10000000:
                raise ValueError("File is to large to parse, limited to 10MB")
            encoding = "utf-8-sig"
            if raw.startswith((b"\xff\xfe\x00\x00",b"\x00\x00\xfe\xff")):
                encoding = "utf-32"
            elif raw.startswith((b"\xfe\xff",b"\xff\xfe")):
                encoding = "utf-16"
            html = raw.decode(encoding,errors="replace")
        dotnet,_ = image_helper()
        helper = os.environ.get("NOCTIFLUX_HTML_PARSER") or Path.home()/".local/share/noctiflux/tools/html-parser/HtmlParser.dll"
        base = variables.get("Url")
        result = child_process.run([dotnet,str(helper),"images" if kind==HTML_IMAGES else "links",
                                 base if isinstance(base,str) else "",expand(model.get("pattern") or "",variables)],
                                input=html.encode(),capture_output=True,timeout=120)
        if result.returncode:
            raise ValueError(result.stderr.decode(errors="replace"))
        items = json.loads(result.stdout)
        log = variables[_LOG]
        if log:
            if isinstance(base,str):
                log(node["id"],"Info: Base URL: " + base)
            log(node["id"],f"Info: Items Found: {len(items)}")
            for item in items:
                log(node["id"],"Info: Found item: " + item)
            if not items:
                log(node["id"],"Info: No items found")
        if items:
            variables["ImageUrls" if kind==HTML_IMAGES else "Links"] = items
            variables["CurrentList"] = items
        port = 1 if items else 2
    elif kind == PDF_TO_TEXT:
        from native_pdf import read, SaveExtractedText
        from native_variables import expand
        target = expand(node["model"].get("file") or "",variables)
        log = variables[_LOG]
        if log:
            log(node["id"], "Info: Extracting PDF to file: " + target)
        result = read(path)
        if result.returncode:
            raise ValueError("Failed to extract text: " + result.stderr.decode(errors="replace"))
        if not result.stdout.decode().strip():
            if log:
                log(node["id"], "Info: No text found in PDF file")
            port = 2
        else:
            operation = SaveExtractedText(target,result.stdout,True)
            yield operation
            if operation.failure:
                raise ValueError(operation.failure)
            variables[_SELECTED_LOCATION] = (operation.output_path, Path(path).parent / target)
            variables[_ORIGINAL_WORKING] = False
            if log:
                log(node["id"], "Info: Saved PDF text to file: " + target)
            port = 1
    elif kind in (PDF_CONTAINS, PDF_MATCHES):
        from native_pdf import read
        from native_variables import expand
        expression = expand(node["model"].get("text") or "", variables)
        contains = kind == PDF_CONTAINS
        verb = "contains" if contains else "match"
        log = variables[_LOG]
        if log:
            log(node["id"], f"Info: Checking if PDF {verb} text: {expression}")
        result = read(path,expression,matches=not contains)
        if result.returncode:
            prefix = "Failed to get contains text: " if contains else "Failed to find match text: "
            raise ValueError(prefix + result.stderr.decode(errors="replace"))
        matched = result.stdout == b"1"
        if log:
            description = verb if matched else ("does not contain" if contains else "does not match")
            log(node["id"], f"Info: PDF {description} the text: {expression}")
        port = 1 if matched else 2
    elif kind == OUTPUT_PATH:
        message = "This templating flow element cannot be used in an executed flow"
        if variables[_LOG]:
            variables[_LOG](node["id"], "Error: " + message)
        raise ValueError(message)
    elif kind in native_arr.KINDS:
        working=variables["file.path"]
        target=variables["file.original.path"] if working==str(path) else working
        def poster(url):
            import base64
            from file_properties import ACCESS
            def log(message):
                if variables[_LOG]:
                    variables[_LOG](node["id"],message)
            try:
                if not isinstance(url,str) or not url.lower().startswith(("http://","https://")):
                    raise ValueError("Expected an HTTP poster URL")
                image=thumbnail_image(url,path,original,original_name,working,log)
                if image:
                    variables[ACCESS]("set-thumbnail",None,base64.b64encode(image).decode("ascii"))
            except (OSError,ValueError,RuntimeError,subprocess.TimeoutExpired) as error:
                log("Warning: Failed to download poster: "+str(error))
        port=native_arr.execute(kind,node["model"],variables,target,on_poster=poster)
        if port==1 and kind==native_arr.RADARR_LOOKUP:
            from file_properties import ACCESS
            store=variables.get(ACCESS)
            if store:
                title=variables.get("movie.title") or ""
                year=variables["movie.year"]
                store("set-display-name",None,f"{title} ({year})" if int(year)>0 else title)
    elif kind in (native_plex.UPDATER,native_plex.ANALYZE):
        port=native_plex.execute(kind,node["model"],variables["file.path"],_FOLDER_INPUT_SIZE in variables and path==original)
    elif kind == native_executor.KIND:
        port = native_executor.execute(node["model"], variables, Path(original).parent.resolve(),
                                       lambda message: variables[_LOG] and variables[_LOG](node["id"], message))
    elif kind == native_docker.KIND:
        temp = Path(original).parent.resolve()
        port = native_docker.execute(node["model"], variables, temp,
                                     lambda message: variables[_LOG] and variables[_LOG](node["id"], message),
                                     runner_uid=variables[_RUN_IDENTITIES]["RunnerUid"],
                                     working=path, filename=name, workspace=variables[_RUN_WORKSPACE])
    elif kind == native_anilist.KIND:
        working=variables["file.path"]
        target=original_name if working==str(path) else working
        port=native_anilist.execute(node["model"],target,variables,
                                    lambda message:variables[_LOG] and variables[_LOG](node["id"],message))
    elif kind == native_music.KIND:
        native_music.populate(path,original_name,variables.get("file.original.relative_name"),variables)
        port=1
    elif kind == DROP_MOVE:
        from native_files import move_to_user_folder
        upload = variables.get(_DROP_OWNED_UPLOAD)
        bound = variables.get(_DROP_DESTINATION)
        original_upload = (upload if upload and path == original
                           and upload.matches_output_dir(variables.get("FileDropUserOutputDir"))
                           and upload.exists() else None)
        destination=move_to_user_folder(variables.get("FileDropUserOutputDir"),path,name,original_name,
                                        (lambda msg:variables[_LOG](node["id"],msg)) if variables[_LOG] else None,
                                        bound=bound, upload=original_upload)
        variables[_SELECTED_LOCATION]=(path,destination)
        variables[_ORIGINAL_WORKING]=False
        variables.pop(_WORKING_IDENTITY,None)
        if on_name:
            on_name(destination.name)
        port=1
    elif kind in (native_bif.KIND,native_trickplay.KIND):
        preview=native_bif if kind==native_bif.KIND else native_trickplay
        port=preview.execute(node["model"],path,variables,
                                (lambda message:variables[_LOG](node["id"],message)) if variables[_LOG] else None)
    elif kind in (native_jellyfin.KIND,native_jellyfin.EMBY):
        port=native_jellyfin.update(node["model"],variables["file.path"],
                                  is_directory=_FOLDER_INPUT_SIZE in variables and path==original,kind=kind)
    elif kind == native_email.KIND:
        port = native_email.execute(node["model"],variables)
    elif kind in (APPRISE,DISCORD,GOTIFY,PUSHBULLET,PUSHOVER,TELEGRAM):
        import native_notifications
        from native_variables import expand
        model = node["model"]
        title = expand(model.get("title") or "",variables,strip_missing=kind not in (DISCORD,GOTIFY))
        body = native_notifications.render(model.get("message") or "",variables)
        status = native_notifications.send(native_notifications.PROVIDERS[kind],title,body,model)
        port = 1 if status == "Delivered" else 2
        if port == 2 and variables[_LOG]:
            detail = "No API Token set" if kind == PUSHBULLET and status == "Destination missing" else status
            variables[_LOG](node["id"],"Warning: "+detail)
    elif kind == NOTIFICATION:
        import file_properties
        from native_variables import expand
        model = node["model"]
        title = expand(model.get("title") or "", variables)
        if not title.strip():
            raise ValueError("No title defined")
        message = expand(model.get("message") or "", variables)
        severity = model.get("notification_type", 0)
        store = variables.get(file_properties.ACCESS)
        if store:
            details = f"Info: Sending {file_properties.NOTIFICATION_LEVELS[severity]} notification: \n   Title: {title}"
            if message.strip():
                details += "\n   Message: " + message
            else:
                details += "\n"
            store("notify", title, [severity, message if message.strip() else ""])
        else:
            details = "Warning: Notifications are not available"
        if variables[_LOG]:
            variables[_LOG](node["id"], details)
        port = 1
    elif kind == SET_THUMBNAIL:
        import base64
        import file_properties
        from native_variables import expand
        model = node["model"]
        message = "Thumbnail already set"
        if not (model.get("if_not_set") and variables.get(_THUMBNAIL_SET)):
            target = expand(model.get("file_path") or "", variables).strip() or variables["file.path"]
            def log_thumbnail(line):
                if variables[_LOG]:
                    variables[_LOG](node["id"], line)
            image = thumbnail_image(target, path, original, original_name, variables["file.path"], log_thumbnail)
            if image is not None:
                store = variables.get(file_properties.ACCESS)
                if store:
                    store("set-thumbnail", None, base64.b64encode(image).decode("ascii"))
                variables[_THUMBNAIL_SET] = True
            message = "Thumbnail set"
        if variables[_LOG]:
            variables[_LOG](node["id"], "Info: " + message)
        port = 1
    elif kind == LOG_IMAGE:
        from native_variables import expand
        target = expand(node["model"].get("image_file") or "", variables)
        port, messages = image_log_entries(target, path, original, original_name, variables["file.path"])
        if variables[_LOG]:
            for message in messages:
                variables[_LOG](node["id"], message)
    elif kind == LOG_VARIABLES:
        from native_variables import log_variables
        if variables[_LOG]:
            variables[_LOG](node["id"],"Info: "+log_variables(variables,node["model"].get("recursive",False)))
        port = 1
    elif kind == LOG:
        from native_variables import expand
        message = expand(node["model"].get("message") or "",variables)
        level = ("Error","Warning","Info","Debug",None)[node["model"].get("log_type",0)]
        if level and variables[_LOG]:
            variables[_LOG](node["id"],f"{level}: {message}")
        port = 1
    elif kind == SLEEP:
        delay = node["model"].get("milliseconds",0)
        if not 1 <= delay <= 3600000:
            raise ValueError("Milliseconds must be between 1 and 3,600,000")
        deadline = time.monotonic()+delay/1000
        cancelled = variables[_CANCELLED]
        while True:
            if cancelled and cancelled():
                raise InterruptedError("Processing cancelled")
            remaining = deadline-time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(remaining,0.5) if cancelled else remaining)
        port = 1
    elif kind == RANDOM:
        port = random_output(node["model"]["outputs"])
        if variables[_LOG]:
            variables[_LOG](node["id"], f"Random output selected: {port}")
    elif kind == EXTENSION:
        port = file_extension_output(node["model"],name,original_name)
    elif kind == FAIL_MATCH:
        port = failure_match_output(node["model"],variables,variables.get(_LAST_FAILURE))
    elif kind == native_thumbnail.KIND:
        import base64
        from file_properties import ACCESS
        def log_capture(message):
            if variables[_LOG]:
                variables[_LOG](node["id"], message)
        if not variables.get(_VIDEO_INFO_LOADED):
            log_capture("Warning: No codec information loaded, use a 'VideoFile' flow element first")
            raise ValueError("No Video Information found.")
        preview = native_thumbnail.create(node["model"], path, original_name, variables, log_capture)
        port = 1 if preview else 2
        if preview:
            if variables.get(ACCESS):
                variables[ACCESS]("set-thumbnail", None, base64.b64encode(preview).decode("ascii"))
            variables[_THUMBNAIL_SET] = True
    elif kind == native_extract_subtitles.KIND:
        port = native_extract_subtitles.extract(node["model"], path, original_name, variables,
                          lambda message: variables[_LOG] and variables[_LOG](node["id"], message))
    elif kind == native_extract_audio.KIND:
        target = native_extract_audio.extract(node["model"], path, original_name, variables,
                         lambda message: variables[_LOG] and variables[_LOG](node["id"], message))
        port = 1 if target else 2
        if target and node["model"].get("set_working_file"):
            from native_files import SelectWorkingFile
            operation = SelectWorkingFile(target, False, True)
            yield operation
            if operation.failure:
                port = 2
            else:
                variables[_SELECTED_LOCATION] = (operation.output_path, Path(target))
                variables[_ORIGINAL_WORKING] = False
    elif kind == SET_WORKING_FILE:
        from native_files import windows_runner_path_uses_remote_service
        from native_variables import expand
        target = expand(node["model"].get("file") or "",variables)
        if not target.strip():
            raise ValueError("No file set")
        if WORKING_REFERENCE.match(target):
            if reference is None or reference.reference != target:
                yield from set_working_reference(target, variables, node["id"])
        elif reference is not None or target not in (str(path),variables.get("file.path")):
            if (os.name == "nt" and variables[_TRANSFERRED_INPUT]
                    and windows_runner_path_uses_remote_service(target, variables[_RUN_WORKSPACE])):
                reason = f"File or Folder '{target}' does not exist"
                if variables[_LOG]:
                    variables[_LOG](node["id"], "Error: " + reason)
                failure = ExplicitFlowFailure(reason, None, node["id"], False)
                capture_failed_working_file(failure, path, reference, variables)
                if failure.selected is None:
                    failure.selected = str(original if variables[_ORIGINAL_WORKING] else path)
                raise failure
            staged = yield from select_working_file(target, path, variables, node["model"].get("dont_delete_previous", False))
            if os.name == "nt":
                variables[_WINDOWS_SELECTION_SPELLING] = staged, target
        port = 1
    elif kind == RENAMER:
        from native_variables import expand
        import native_files
        pattern = node["model"].get("pattern")
        if not pattern:
            raise ValueError("No pattern specified")
        destination_pattern = node["model"].get("destination_path") or ""
        if variables[_LOG]:
            for _ in range(2):  # Execute and ComputeNewFilename both log their inputs.
                variables[_LOG](node["id"],f"Info: Pattern: {pattern}")
                variables[_LOG](node["id"],f"Info: Destination Path: {destination_pattern}")
        after = expand(pattern.replace(chr(92), "/"), variables).replace(chr(0), "")
        after = re.sub(r"\.(\.\w+)$", r"\1", after)
        for empty in ("()", "{}", "[]"):
            after = after.replace(empty, "")
        after = re.sub(" +", " ", after)
        after = re.sub(r"\s(\.\w+)$", r"\1", after)
        after = after.replace(" /", "/")
        if variables[_LOG]:
            variables[_LOG](node["id"],f"Info: New File: {after}")
        components = native_files.relative_parts(after)
        after = components[-1]
        stem, dot, extension = after.rpartition(".")
        if dot and extension:
            after = stem + dot + extension.lower()
        directory = Path(variables["file.path"]).parent
        destination = expand(destination_pattern, variables)
        if destination:
            directory = Path(destination.replace(chr(92), "/"))
            if not directory.is_absolute():
                native_files.reported_file_path(destination, relative=True)
        logical = directory.joinpath(*components[:-1], after)
        if variables[_LOG]:
            variables[_LOG](node["id"],f"Info: Renaming file to: {logical}")
        if logical.as_posix() == Path(variables["file.path"]).as_posix():
            return 1
        moved, original_source = move_watched_selection(path, logical, variables, provenance, element=elements.short("file.rename"))
        if moved == "original":
            if not relocated_rename(variables):
                original_file_variables(variables, logical)
                original_relative_name(variables, logical)
        elif moved is None:
            if destination or len(components) > 1:
                native_files.publish_renamed_working(path, logical.parent.absolute(), after)
            elif path != original and (original_source or Path(path).parent == logical.parent):
                operation = RenameWorkingFile(after)
                yield operation
                path = operation.path
                logical = path
        if on_name:
            on_name(after)
        variables[_SELECTED_LOCATION] = (path,logical)
        variables[_ORIGINAL_WORKING] = moved == "original"
        variables.pop(_WORKING_IDENTITY,None)
        port = 1
    elif kind == PATTERN_REPLACE:
        from file_properties import ACCESS, MAPPED_SCRIPT_RENAME
        from native_variables import expand
        from native_convert import image_helper
        from native_files import (PATTERN_ALIAS_RECOVERY, PUBLISHED_WORKING, REMOVED, PatternAliasRemoved,
                                  leaf, pattern_replacement_pairs, posix_backslash_leaf, same_posix_path_spelling,
                                  windows_pattern_filename)
        model = node["model"]
        script_source = variables.get(_PATTERN_SCRIPT_SOURCE)
        scratch_source = variables.get(_SHELL_SCRATCH_SELECTION)
        shell_private = scratch_source is not None and scratch_source[0] == path
        selection_key = _PATTERN_SCRIPT_SOURCE if script_source and script_source[0] == path else _SELECTED_SOURCE
        selected = variables.get(selection_key)
        script_private = False
        windows_selection = variables.get(_WINDOWS_SELECTION_SPELLING)
        if not (windows_selection and windows_selection[0] == path and selected and selected[0] == path
                and selection_key is _SELECTED_SOURCE):
            windows_selection = None
        if (csharp := variables.get(_CSHARP_SCRATCH_SELECTION)) and csharp[0] == path:
            temporary = csharp[1]
        else:
            context = variables.get(_SCRIPT_CONTEXT)
            temporary = Path(context["TempPath"]) if context else None
        if (temporary is not None or windows_selection) and selected and selected[0] == path and (facts := selected[1]):
            physical = selected[2] or Path(facts["root"], facts["relative"])
            reported = Path(variables["file.path"])
            if windows_selection:
                script_private = windows_pattern_scratch(physical, reported, original, variables[_RUN_WORKSPACE])
            else:
                script_private = physical.is_relative_to(temporary) and reported.is_relative_to(temporary)
        private = shell_private or script_private
        retire_scratch = None
        use_working = model.get("use_working_file_name")
        before = name if use_working else variables["file.original.name"]
        if use_working and windows_selection:
            before = windows_pattern_filename(windows_selection[1])
        pairs = pattern_replacement_pairs(model.get("replacements"))
        if pairs is None and variables[_LOG]:
            variables[_LOG](node["id"], "Error: Cannot bind the configured Replacements list")
        values = [before]
        for key, replacement in pairs or ():
            value = expand(replacement or "", variables)
            values.extend([key, "" if value == "EMPTY" else value])
        port = 2
        if len(values)>1:
            dotnet,helper = image_helper()
            result = child_process.run([dotnet,str(helper),"pattern-replace"],input=json.dumps(values),
                                    capture_output=True,text=True,timeout=30)
            if result.returncode:
                raise ValueError("Pattern replacement failed: "+result.stderr[:500])
            after = json.loads(result.stdout)
            if after != before:
                authored = after.split("/") if isinstance(after, str) else []
                if not authored or not authored[0] or authored[-1] in ("", ".", ".."):
                    raise ValueError("Invalid replacement filename")
                parts = [part for part in authored if part not in ("", ".")]
                current = Path(variables["file.path"])
                directories, filename = parts[:-1], parts[-1]
                if private and (directories or reserved_working_file(current.with_name(filename), original)):
                    selection_key = None
                literal = posix_backslash_leaf(filename)
                climbs = ".." in directories
                if (not all(part == ".." or leaf(part) for part in directories) or not (literal or leaf(filename))
                        or (directories and any(":" in part for part in parts))):
                    raise ValueError("Invalid replacement filename")
                logical = current.parent.joinpath(*parts) if directories else current.with_name(filename)
                if climbs:
                    selected = variables.get(selection_key)
                    if (not current.is_absolute() or not (variables[_ORIGINAL_WORKING] and provenance
                            or selected and selected[0] == path and selected[1])):
                        raise ValueError("Invalid replacement filename")
                    logical = Path(os.path.normpath(logical))
                if logical.as_posix() != current.as_posix():
                    try:
                        moved, _ = move_watched_selection(
                            path, logical, variables, provenance, element="Pattern Replacer", posix_literal=literal,
                            pattern_recovery=variables[PATTERN_ALIAS_RECOVERY], selection_key=selection_key)
                    except PatternAliasRemoved as failure:
                        missing = Path(path).with_name(".deleted-working-" + uuid.uuid4().hex)
                        if variables[_ORIGINAL_WORKING]:
                            variables[REMOVED] = True
                        variables[_DELETED_WORKING] = missing
                        variables[_SELECTED_LOCATION] = (missing, current)
                        variables[_ORIGINAL_WORKING] = False
                        variables[_WORKING_SIZES] = (0, failure.size)
                        variables.pop(_WORKING_IDENTITY, None)
                        reported = mapped_windows_selection(variables, path, current) or str(current)
                        yield DeleteWorkingFile(missing, logical_result=(reported, failure.size))
                        raise
                    if moved and private:
                        _, facts, _, signature = variables[selection_key]
                        retire_scratch = RetireWorkingScratch(facts, logical, signature)
                    elif moved:
                        signature = variables[_RENAMED_SIGNATURE] if moved == "original" else variables[selection_key][3]
                        if (moved == "selected" and (notify := variables.get(ACCESS))
                                and (previous := mapped_windows_selection(variables, path, current, recorded=True))
                                and (destination := mapped_windows_selection(variables, path, logical))
                                and previous != destination):
                            notify(MAPPED_SCRIPT_RENAME, node["id"], [destination, str(logical), previous])
                        publication = (path, logical, signature)
                        variables[PUBLISHED_WORKING] = publication
                        if literal:
                            spelling = logical.parent.as_posix().rstrip("/") + "/" + filename.replace("\\", "/")
                            variables[_PATTERN_PUBLISHED_SPELLING] = (publication, spelling, True)
                        elif climbs or after != "/".join(parts):
                            spelling = current.parent.as_posix().rstrip("/") + "/" + after
                            if same_posix_path_spelling(str(logical), spelling):
                                variables[_PATTERN_PUBLISHED_SPELLING] = (publication, spelling, False)
                    else:
                        if climbs:
                            raise ValueError("Invalid replacement filename")
                        operation = RenameWorkingFile(filename, preserve_original=True, directories=directories)
                        yield operation
                        path = logical = operation.path
                    variables[_ORIGINAL_WORKING] = moved == "original"
                if on_name:
                    on_name(filename)
                variables[_SELECTED_LOCATION] = (path, logical)
                if windows_selection:
                    variables[_WINDOWS_SELECTION_SPELLING] = path, str(logical)
                variables.pop(_WORKING_IDENTITY,None)
                port = 1
        if port == 2 and (selection_key is _PATTERN_SCRIPT_SOURCE or script_private):
            _, facts, previous, signature = selected
            logical = previous or Path(variables["file.path"])
            stamp = signature or facts["signature"]
            if private:
                retire_scratch = RetireWorkingScratch(facts, logical, stamp)
            else:
                variables[PUBLISHED_WORKING] = (path, logical, stamp)
        if retire_scratch:
            yield retire_scratch
            logical = retire_scratch.path
            if shell_private:
                variables[_SHELL_SCRATCH_SELECTION] = (path, str(logical))
            else:
                # A runner-owned file is gone by signed download time.
                publication = (path, logical, retire_scratch.signature)
                variables[PUBLISHED_WORKING] = publication
                variables[_PATTERN_PUBLISHED_SPELLING] = (publication, str(logical), True)
    elif kind == PATTERN_MATCH:
        logger = variables[_LOG]
        port = pattern_match(node["model"], variables, original_name, partial(logger, node["id"]) if logger else None)
    elif kind in (FILE_DATE,FOLDER_DATE):
        from native_files import date_compare
        folder = kind == FOLDER_DATE
        modified = bool(node["model"].get("date"))
        dates = variables.get(_FOLDER_DATES if folder else _SOURCE_DATES, (None, None))
        source_date = dates[modified] if variables[_ORIGINAL_WORKING] else None
        selected_name = selected_time = None
        if (selected := variables.get(_SELECTED_DATES)) and selected[0] == path:
            _, selected_name, file_dates, folder_dates = selected
            selected_time = (folder_dates if folder else file_dates)[modified]
        port = date_compare(node["model"], variables, path, source_date, folder=folder,
                            selected_name=selected_name, selected_time=selected_time)
    elif kind == TOUCH:
        from native_files import touch, mappings
        from native_variables import expand
        target = expand(node["model"].get("file_name") or "",variables)
        if not target:
            logical = Path(variables["file.path"])
            target = str(logical) if any(logical.is_relative_to(root) for root in mappings()) else str(path)
        touch(target,path)
        port = 1
    elif kind == WRITE_TEXT:
        from native_files import write_text
        transferred = variables[_TRANSFERRED_INPUT]
        working = variables["file.path"]
        if (os.name == "nt" and transferred and variables[_ORIGINAL_WORKING]
                and _RENAMED_ORIGINAL not in variables):
            working = str(original)
        write_text(node["model"], variables, working,
                   workspace=variables[_RUN_WORKSPACE], transferred_input=transferred)
        port = 1
    elif kind == MOVE_FOLDER:
        from native_files import move_folder
        def log_folder(message):
            if variables[_LOG]:
                variables[_LOG](node["id"], message)
        destination = move_folder(node["model"], variables, variables["file.path"], log_folder)
        if destination is not None:
            log_folder("Info: Updating working folder to: " + str(destination))
            variables[_SELECTED_LOCATION] = (path, destination)
            variables[_ORIGINAL_WORKING] = False
            variables.pop(_WORKING_IDENTITY, None)
            if on_name:
                on_name(destination.name)
        log_folder("Info: Directory moved")
        port = 1
    elif kind == CREATE_FOLDER:
        from native_variables import expand
        from native_files import mapping, directory_fd, descend
        target = expand(node["model"].get("path") or "",variables,strip_missing=False)
        if not target:
            raise ValueError("No path set")
        root,parts = mapping(target)
        with directory_fd(root) as fd, ExitStack() as stack:
            descend(fd,parts,stack,create=True)
        port = 1
    elif kind == FOLDER_EXISTS:
        from stat import S_ISDIR
        from native_variables import expand
        from native_files import mapping, predicate_stat
        target = expand(node["model"].get("path") or "",variables)
        if not target:
            if reference is not None:
                return 2
            if not path:
                raise ValueError("Path not set")
            working = Path(path)
            port = 1 if working.is_dir() or working.parent.is_dir() else 2
        else:
            try:
                root,parts = mapping(target)
                with predicate_stat(root, parts) as (_, mode, _, _):
                    port = 1 if mode is not None and S_ISDIR(mode) else 2
            except (FileNotFoundError,NotADirectoryError,ValueError):
                port = 2
    elif kind == HARD_LINKS:
        from native_variables import expand
        import native_files
        target = expand(node["model"].get("file_name") or "",variables)
        try:
            if target == original_name or (not target and variables[_ORIGINAL_WORKING]):
                links = variables.get(_ORIGINAL_LINK_COUNT,1)
            elif not target or target==str(path):
                links = Path(path).stat().st_nlink
            else:
                root,parts = native_files.mapping(target)
                with ExitStack() as stack:
                    fd = stack.enter_context(native_files.directory_fd(root))
                    if not parts:
                        raise ValueError("Expected a mapped file")
                    parent = native_files.descend(fd,parts[:-1],stack)[-1]
                    reader = stack.enter_context(native_files.checked_file(parent,parts[-1]))
                    links = os.fstat(reader.fileno()).st_nlink
        except (ValueError,OSError):
            links = 0
        port = 1 if links-1 >= max(1,node["model"].get("count",0)) else 2
    elif kind == MATCH:
        from file_properties import string_matches
        from native_variables import expand
        pattern = expand(node["model"].get("value") or "", variables)
        port = 1 if string_matches(pattern, original_name) else 2
        if variables[_LOG]:
            variables[_LOG](node["id"], "Matches" if port == 1 else "Does not match")
    elif not saved_language and (native_javascript.name_from_element(kind) or native_javascript.inline_node(node)):
        failure = None
        context = variables.get(_SCRIPT_CONTEXT)
        temp = Path(context["TempPath"]) if context else None
        create_temp = variables.get(_SCRIPT_TEMP)
        cwd = None
        if temp is not None and create_temp is not None:
            create_temp(temp)
            cwd = temp.with_name(".cwd-" + temp.name)
        def log_script(message):
            if variables[_LOG]:
                variables[_LOG](node["id"], message)

        step_info = variables.get(_STEP_INFO)
        active_part = variables.get(_ITERATOR_PARENT, node["id"])
        with ExitStack() as stack:
            live_original = None
            if _FOLDER_INPUT_SIZE not in variables:
                live_original, live_working = script_source_paths(stack, path, original, variables, provenance)
                initialize_script_file_folder_sizes(variables, live_original, live_working)
            changes = JavaScriptWorkingFile(path, original, variables, temp=temp, cwd=cwd, create_cwd=create_temp,
                                            log=log_script, original_source=live_original)
            try:
                port = native_javascript.evaluate(node, variables, path, original, log_script,
                                                  working_reference=reference.reference if reference else None,
                                                  working_file_access=changes.request,
                                                  on_step_info=partial(step_info, active_part) if step_info else None,
                                                  cancelled=variables.get(_CANCELLED),
                                                  runner=context, working_directory=(
                                                      _FOLDER_INPUT_SIZE in variables or Path(path).is_dir()))
            except ValueError as error:
                failure = error
        if changes.changed:
            if changes.target is None:
                path = yield from restore_original_working_file(original, variables, on_name,
                                                                keep_previous=changes.keep_previous)
                variables.pop(_SELECTED_DATES, None)
                reference = None
            elif changes.size is None:
                reference = yield from set_working_reference(changes.target, variables, node["id"],
                                                            previous_size=changes.last_valid_size,
                                                            keep_previous=changes.keep_previous)
                path = reference.path
            else:
                path = yield from select_working_file(changes.target, path, variables, changes.keep_previous,
                                                      logical_target=changes.scratch_target, script_part=active_part)
                reference = None
            if changes.size is not None:
                variables[_WORKING_SIZES] = (changes.size, changes.last_valid_size)
                if changes.working_folder is not None:
                    variables[_SCRIPT_MEASURED_FOLDER] = changes.working_folder
                if changes.size < 2:
                    variables[_SCRIPT_WORKING_SIZE] = (path, changes.last_valid_size)
        if isinstance(failure, ScriptFlowFailure):
            failure.part = node["id"]
            failure.retained_input = variables[_ORIGINAL_WORKING] and _RENAMED_ORIGINAL not in variables
            capture_failed_working_file(failure, path, reference, variables)
        if failure is not None:
            raise failure
        if port == 0:
            raise _CompleteFlow()
    elif kind == CSHARP:
        if saved_language and not node["model"]["code"]:
            if variables[_LOG]:
                variables[_LOG](node["id"], "Error: No code")
            failure = ScriptFlowFailure("No code", "No code")
            failure.part = node["id"]
            failure.retained_input = variables[_ORIGINAL_WORKING] and _RENAMED_ORIGINAL not in variables
            capture_failed_working_file(failure, path, reference, variables)
            raise failure
        from native_shell import literal_script_output
        port = None if saved_language else literal_script_output(kind, node["model"])
        if port is None:
            from native_csharp import execute
            from file_properties import ACCESS
            from native_plugins import metadata_changes_from_script, metadata_payload
            identities = variables[_RUN_IDENTITIES]
            prior_metadata = metadata_payload(identities)
            progress = variables.get(_STEP_PROGRESS)
            step_info = variables.get(_STEP_INFO)
            active_part = variables.get(_ITERATOR_PARENT, node["id"])
            selected = []
            with ExitStack() as stack:
                live_original, live_working = script_source_paths(stack, path, original, variables, provenance)
                if _FOLDER_INPUT_SIZE not in variables:
                    initialize_script_file_folder_sizes(variables, live_original, live_working)
                reported_original = live_original[0] if live_original else None
                reported_working, source_directory, source_leaf, initial_stamp = live_working or (None, None, None, None)
                script_input, scratch = stack.enter_context(native_shell.script_input(
                    path, original, name, node["model"])) if reported_working is None else (reported_working, None)
                scoped = FOLDER_VARIABLE_SCOPE in variables or reported_original is not None or reported_working is not None
                try:
                    port = execute(node["model"], variables, Path(path).parent,
                                   lambda message: variables[_LOG] and variables[_LOG](node["id"], message),
                                   notify=variables.get(ACCESS), original_file=original,
                                   working_file=reference.reference if reference else script_input,
                                   reported_original=reported_original, sizes=variables.get(_WORKING_SIZES, (0, 0)),
                                   original_directory=_FOLDER_INPUT_SIZE in variables,
                                   working_directory=_FOLDER_INPUT_SIZE in variables,
                                   identities=identities, local_root=variables[_RUN_TEMP_ROOT],
                                   file_properties=variables[ACCESS]("list-properties", None, None) if variables.get(ACCESS) else None,
                                   thumbnail_set=variables.get(_THUMBNAIL_SET, False), previous_log=variables[_LOG_LINES],
                                   on_log_entry=(lambda message, history: variables[_LOG](node["id"], message, history))
                                   if variables[_LOG] else None,
                                   on_progress=partial(progress, node["id"]) if progress else None,
                                   on_step_info=partial(step_info, active_part) if step_info else None,
                                   cancelled=variables.get(_CANCELLED), named=bool(saved_language),
                                   on_working_state=lambda target, keep, sizes: selected.append((target, keep, sizes)))
                finally:
                    metadata_changes_from_script(prior_metadata, identities)
                if source_directory is not None and 0 <= port <= node["model"]["outputs"]:
                    import library_inputs

                    try:
                        source_reader = stack.enter_context(library_inputs.open_file(source_directory, source_leaf))
                    except FileNotFoundError:
                        logical = variables["file.path"]
                        if reported_original == reported_working:
                            variables[_CSHARP_MISSING_ORIGINAL] = (reported_working, variables["file.original.path"])
                            variables.pop(_CSHARP_ORIGINAL_EDIT, None)
                        if not selected:
                            operation = csharp_missing_working_file(original, reported_working, logical, variables)
                            yield operation
                            variables[_WORKING_IDENTITY] = (name, operation.path)
                    else:
                            updated = native_files.signature(os.fstat(source_reader.fileno()))
                            if updated != initial_stamp:
                                edits = variables.get(_CSHARP_SOURCE_EDITS, {})
                                variables[_CSHARP_SOURCE_EDITS] = {**edits, reported_working: updated}
                                if reported_original == reported_working:
                                    variables[_CSHARP_ORIGINAL_EDIT] = (reported_working, updated)
                                if not selected:
                                    refresh = native_files.EditedScriptInput(source_reader, updated)
                                    yield refresh
                                    variables[_WORKING_IDENTITY] = (name, refresh.output_path)
                                    variables[_SELECTED_LOCATION] = (refresh.output_path, Path(variables["file.path"]))
                                    if (source := variables.get(_SELECTED_SOURCE)) and source[0] == path and source[1]:
                                        variables[_SELECTED_SOURCE] = (refresh.output_path, {**source[1], "signature": updated}, *source[2:])
                                    if _FOLDER_INPUT_SIZE not in variables:
                                        variables[_CSHARP_EDITED_SIZE] = (refresh.output_path, variables[_WORKING_SIZES][1])
                if selected:
                    target, keep, sizes = selected[-1]
                    mapped_target = None
                    if target is None:
                        yield from restore_original_working_file(original, variables, on_name)
                    else:
                        temporary = Path(original).resolve().parent
                        authored = Path(target)
                        private = authored.is_relative_to(temporary) and not reserved_working_file(authored, original)
                        if os.name == "nt" and not private:
                            mapped_target = native_files.windows_mapped_server_path(target)
                        capture = mapped_target or scoped or (
                            os.name == "nt" and variables[_TRANSFERRED_INPUT]
                            and temporary.is_relative_to(variables[_RUN_WORKSPACE]) and private)
                        if capture and not WORKING_REFERENCE.match(target):
                            staged = yield from select_working_file(mapped_target or target, path, variables, keep,
                                                                   script_part=active_part)
                            if private:
                                variables[_CSHARP_SCRATCH_SELECTION] = (staged, temporary)
                        else:
                            yield from select_script_working_file(target, path, scratch, variables, node["id"],
                                                                  keep_previous=keep)
                    if scoped or mapped_target:
                        variables[_WORKING_SIZES] = sizes
                    active_file = target or reported_original
                    if (_FOLDER_INPUT_SIZE not in variables and active_file
                            and not WORKING_REFERENCE.match(str(active_file))):
                        variables[_SCRIPT_MEASURED_FOLDER] = Path(active_file).parent
            if variables[_RUN_IDENTITIES].get("ThumbnailSet"):
                variables[_THUMBNAIL_SET] = True
        if port is None or port < 0:
            raise ValueError("Unsupported script or negative script result")
        if port > node["model"]["outputs"]:
            raise ValueError(f"Unexpected output: {port}")
        if port == 0:
            raise _CompleteFlow()
    elif kind in native_shell.SCRIPT_TYPES:
        model = node["model"]
        language = native_shell.SCRIPT_TYPES[kind]
        port = native_shell.literal_script_output(kind, model) if language != 1 and not saved_language else None
        if port is None:
            if (language in (2, 3) and os.name == "nt" and variables[_TRANSFERRED_INPUT]
                    and variables[_ORIGINAL_WORKING] and reference is None and path != original
                    and Path(path).parent == Path(variables["temp"]) and Path(path).name != name
                    and native_files.leaf(name)):
                from windows_files import reserved_name

                if not reserved_name(name):
                    # Expose the source filename on the private working copy.
                    rename = RenameWorkingFile(name)
                    yield rename
                    path = rename.path

            def log_script(message):
                if variables[_LOG]:
                    variables[_LOG](node["id"], message)

            if (language == 1 and variables[_ORIGINAL_WORKING]
                    and provenance and provenance.get("signature") and _FOLDER_INPUT_SIZE not in variables
                    and _RENAMED_ORIGINAL not in variables and not variables.get("FileDropFlowUid")
                    and not variables.get(_DROP_OWNED_UPLOAD) and reference is None):
                port = yield from run_original_shell(
                    model, path, original, name, source_name, variables, provenance, node["id"], log_script, bool(saved_language))
            else:
                with native_shell.script_input(path, original, name, model) as (script_input, scratch):
                    port, target = native_shell.execute(language, model, script_input, original, variables,
                                                        source_name=source_name, log=log_script,
                                                        cancelled=variables.get(_CANCELLED), named=bool(saved_language),
                                                        logical_working=reference is not None, validate_output=False)
                    if target is not None:
                        reports_source = (provenance and provenance.get("directories")
                                          and provenance.get("input_type") != "folder"
                                          and not variables.get(_DROP_OWNED_UPLOAD))
                        yield from select_shell_working_file(target, path, original, scratch, variables, node["id"],
                                                            report_scratch=reports_source)
        if not 0 <= port <= model["outputs"]:
            raise ShellOutputFailure(port, node["id"])
        if port == 0:
            raise _CompleteFlow()
    elif kind in PROPERTY_TYPES:
        from file_properties import evaluate
        port = evaluate(kind,node["model"],variables)
    elif kind == native_web_request.KIND:
        port = native_web_request.execute(node["model"], variables, lambda message: variables[_LOG](node["id"], message) if variables[_LOG] else None)
    elif kind in VARIABLE_TYPES:
        from native_variables import evaluate
        port = evaluate(kind, node["model"], variables,
                        lambda message: variables[_LOG] and variables[_LOG](node["id"], message))
    elif kind in NEXTCLOUD_TYPES:
        from native_nextcloud import upload_resource
        destination = upload_resource(node["model"], path, variables,
                                      log=lambda message: variables[_LOG] and variables[_LOG](node["id"],message))
        if node["model"].get("set_working_file"):
            yield from set_working_reference(destination, variables, node["id"])
        port = 1
    elif kind in TMDB_TYPES:
        from native_tmdb import evaluate
        port = evaluate(kind,node["model"],path,name,variables,source_name,provenance,
                        log=lambda message: variables[_LOG] and variables[_LOG](node["id"],message))
    elif kind in FILE_TYPES and _url_delivery(node, variables):
        from native_url import publish
        port = publish(node["model"],path,original,variables,on_name)
    elif kind in FILE_TYPES:
        from native_files import evaluate
        was_removed = variables.get(native_files.REMOVED, False)
        was_original = variables[_ORIGINAL_WORKING]
        def moved(destination):
            variables[_SELECTED_LOCATION] = (path,destination)
            variables[_ORIGINAL_WORKING] = False
            variables.pop(_WORKING_IDENTITY,None)
        selected = variables.get(_SELECTED_SOURCE)
        selected_source = selected[1] if selected and selected[0] == path else None
        deferred_source = (variables["file.original.path"] if kind == native_files.COPY and was_original
                           and variables.get(_ORIGINAL_ACCESS_DEFERRED) and path == original else None)
        rollback = None
        if kind == native_files.REPLACE_ORIGINAL and provenance and (anchor := variables.get(_REPLACEMENT_ROLLBACK)):
            if anchor == tuple(provenance.get(field) for field in ("root", "relative", "signature")):
                from file_properties import ACCESS
                from source_recovery import REPLACEMENT_ROLLBACK

                def rollback(changes):
                    if not variables[ACCESS](REPLACEMENT_ROLLBACK, node["id"], changes):
                        raise ValueError("Could not record the restored source identity")
                    if changed := changes.get(Path(anchor[1]).name):
                        updated = (*anchor[:2], changed[1])
                        variables[_REPLACEMENT_ROLLBACK] = updated
                        if (effect := variables.get(_SOURCE_EFFECTS)) and effect[0] == anchor:
                            variables[_SOURCE_EFFECTS] = (updated, *effect[1:])

        port = evaluate(kind,node["model"],path,original,name,variables,provenance,
                        original_working=was_original,on_name=on_name,on_location=moved,
                        recovery=source_effect(variables, node, provenance), selected_source=selected_source,
                        deferred_source=deferred_source,
                        replacement_rollback=rollback,
                        replacement_job=variables.get(_REPLACEMENT_JOB), replacement_part=node["id"],
                        on_warning=(lambda msg:on_error(node["id"],msg)) if on_error else None)
        retained_folder = variables.pop(native_files.RETAINED_SOURCE_FOLDER, None)
        if retained_folder:
            variables[_RETAINED_FOLDER_SOURCE] = retained_folder
        if retained_folder and was_original:
            from folder_input import RetainedFolderSnapshot

            snapshot = RetainedFolderSnapshot(*retained_folder)
            yield snapshot
            variables[_SELECTED_LOCATION] = (snapshot.output_path, Path(original_name))
            variables.pop(_WORKING_IDENTITY, None)
            variables["file.size"] = 0
            variables[_WORKING_SIZES] = (0, 0)
        if (not was_removed and variables.get(native_files.REMOVED)
                and ((kind == native_files.DELETE and port in (1, 2))
                     or (port == 1 and kind in (native_files.MOVE, native_files.DELETE_PATH, native_files.DELETE_ORIGINAL)))):
            deleted = Path(original).with_name(".missing-original-" + uuid.uuid4().hex)
            variables[_REMOVED_ORIGINAL] = (node["id"], deleted)
            if was_original and kind != native_files.MOVE:
                if path != original:
                    native_files.delete_working_file(path)
                reported_size = variables.get(_WORKING_SIZES, (0, 0))[1] if variables.get(native_files.REMOVED_CONTAINER) else None
                if (reported_size is None and kind in (native_files.DELETE_PATH, native_files.DELETE_ORIGINAL)
                        and provenance and provenance.get("input_type") != "folder"):
                    reported_size = 0
                if ((kind == native_files.DELETE and (provenance or {}).get("input_type") == "folder")
                        or (provenance or {}).get("folder_root_link")):
                    reported_size = 0
                report = (node["id"], reported_size) if reported_size is not None else None
                variables[_DELETED_WORKING] = deleted
                yield DeleteWorkingFile(deleted, report)
                variables[_SELECTED_LOCATION] = (deleted, Path(original_name))
                variables.pop(_WORKING_IDENTITY, None)
                variables[_ORIGINAL_WORKING] = False
                variables["file.size"] = 0
                variables[_WORKING_SIZES] = (0, reported_size or 0)
    elif kind in BUILDER_TYPES or kind in CONVERT_TYPES or kind in URL_TYPES:
        if kind in URL_TYPES:
            from native_url import prepare
        elif kind in CONVERT_TYPES:
            from native_convert import prepare
        else:
            from native_builder import prepare
        from native_media import NativeMediaFailure
        from native_audiobook import BOOK, FOLDER
        from native_book import COMIC, COMIC_INFO, EXTRACTED_COMIC_METADATA, ZIP, SEVEN_ZIP, write_comic_info
        context = {"original":original,"original_name":original_name,"provenance":provenance} if kind in (AUDIO_FILE,TAG_NORMALIZER,EMBED_ARTWORK,ALBUM_ART,ZIP,SEVEN_ZIP,BOOK,FOLDER) else {}
        if kind == AUDIO_FLAC:
            context["original_name"] = original_name
        if kind == ZIP and variables[_ORIGINAL_WORKING]:
            context["archive_metadata"] = variables.get(_ARCHIVE_INPUT_METADATA)
        from native_builder import (ADD_INPUT, ADJUST_VOLUME, ASPECT_RATIO, AUTO_CHAPTERS, CHANGE_LANGUAGE, COMSKIP, DURATION_START, EXECUTOR, LANGUAGE, MERGE_SUBTITLE, OPTIMIZED,
                                    OPTIMIZED_MANUAL, REMOVE, RESOLVE_SUBTITLE, SCALER, SET_FPS, SIMPLE, START, TITLES, TRIM_CLIP, VIDEO)
        if kind == START:
            context["require_video_info"] = native_document
        if kind == MERGE_SUBTITLE:
            context["original_name"] = original_name
        if kind in (OPTIMIZED, OPTIMIZED_MANUAL):
            context["cancelled"] = variables[_CANCELLED]
            if progress := variables.get(_STEP_PROGRESS):
                context["on_progress"] = partial(progress, node["id"])
            if info := variables.get(_STEP_INFO):
                context["on_step_info"] = partial(info, variables.get(_ITERATOR_PARENT, node["id"]))
        if kind in (ADD_INPUT, MERGE_SUBTITLE) and node["model"].get("use_source_directory",kind == MERGE_SUBTITLE) or kind in (COMSKIP,REMOVE_ADS) and variables[_ORIGINAL_WORKING]:
            context["provenance"] = provenance
        if (kind in CONVERT_TYPES or kind in (ADJUST_VOLUME,ASPECT_RATIO,AUTO_CHAPTERS,CHANGE_LANGUAGE,COMSKIP,DURATION_START,TITLES,LANGUAGE,REMOVE,RESOLVE_SUBTITLE,SCALER,SET_FPS,SIMPLE,START,OPTIMIZED,OPTIMIZED_MANUAL,TRIM_CLIP,VIDEO)) and kind not in URL_TYPES and variables[_LOG]:
            context["log"] = lambda message: variables[_LOG](node["id"],message)
        from native_book import EBOOK
        if kind==EBOOK and "2" in node["ports"] and Path(name).suffix.lower()=="."+node["model"]["format"]:
            return 2
        first_wave_predicate = (kind in AUDIO_PREDICATES and AUDIO_STATE not in variables
                                and Path(original_name or name).suffix.casefold() == ".wav")
        port, operation = prepare(kind, node["model"], path, name, variables, **context)
        if ((kind in (AUDIO_FILE, AUDIO_FLAC) or first_wave_predicate)
                and path == original and variables[_ORIGINAL_WORKING]
                and _RENAMED_ORIGINAL not in variables
                and not variables.get(native_files.REMOVED)
                and (tag_source := variables.get(_TAG_WATCHED_AUDIO_SOURCE)) is not None):
            if stamp := tag_source(node["id"]):
                provenance["signature"] = stamp
                yield REFRESH_AUDIO_SOURCE
                variables.pop(_WORKING_IDENTITY, None)
                if kind == AUDIO_FILE:
                    operation = None
        if metadata := variables.pop(EXTRACTED_COMIC_METADATA, None):
            set_native_media_metadata(variables[_RUN_IDENTITIES], metadata, {})
        if operation is not None:
            from file_properties import ACCESS, COMIC_INFO_SOURCE
            store = variables.get(ACCESS)
            update_comic = (getattr(operation,"kind",None) == COMIC_INFO and provenance and store and variables.get(_COMIC_SOURCE_UPDATE)
                            and variables[_ORIGINAL_WORKING] and not variables.get(native_files.REMOVED))
            if update_comic:
                operation.archived_at = time.localtime()[:6]
            if kind == EXECUTOR:
                operation.original = original
                operation.cancelled = variables[_CANCELLED]
                if progress := variables.get(_STEP_PROGRESS):
                    operation.on_progress = lambda percent: progress(node["id"], percent)
                if info := variables.get(_STEP_INFO):
                    active_part = variables.get(_ITERATOR_PARENT, node["id"])
                    operation.on_step_info = lambda name,value: info(active_part,name,value)
                if variables[_LOG]:
                    operation.log = lambda message: variables[_LOG](node["id"], message)
            operation.catch_error = True
            operation.failure = None
            yield operation
            if operation.failure is not None:
                if isinstance(operation.failure, NativeMediaFailure):
                    raise operation.failure
                if kind in URL_TYPES and getattr(operation, "explicit_failure", False):
                    raise NativeFlowFailure(operation.failure, None, variables[_ORIGINAL_WORKING])
                raise ValueError(operation.failure)
            if kind == AUDIO_FLAC and (temporary := getattr(operation, "temporary_output", None)):
                variables[_FLAC_OUTPUT_NAME] = (temporary, operation.delivery_name)
            if kind in URL_TYPES and getattr(operation, "thumbnail_set", False):
                variables[_THUMBNAIL_SET] = True
            if kind in (ZIP,SEVEN_ZIP):
                from file_properties import ACCESS
                store = variables.get(ACCESS)
                if store:
                    store("set-output-mime",None,"application/zip" if kind==ZIP else "application/x-7z-compressed")
            if getattr(operation,"kind",None)==COMIC:
                from file_properties import ACCESS
                mime = {"cbz":"application/zip", "cb7":"application/x-7z-compressed", "pdf":"application/pdf"}
                if store := variables.get(ACCESS):
                    store("set-output-mime", None, mime[node["model"]["format"].lower()])
                    if operation.comic_traits:
                        store("set-traits", None, operation.comic_traits)
            if kind in (ZIP,BOOK):
                variables[_SELECTED_LOCATION] = (operation.output_path,Path(operation.target))
                if kind == ZIP:
                    variables[native_files.PUBLISHED_WORKING] = (operation.output_path,Path(operation.target),
                                                                 operation.target_signature)
            variables[_ORIGINAL_WORKING] = False
            if update_comic:
                if variables[_CANCELLED] and variables[_CANCELLED]():
                    raise InterruptedError("Processing cancelled")
                changed = store(COMIC_INFO_SOURCE, node["id"], list(operation.archived_at))
                destination = Path(changed["path"])
                if tuple(changed["archived_at"]) != operation.archived_at and operation.model["xml"] is not None:
                    source_snapshot = variables.get(_COMIC_SOURCE_SNAPSHOT, original)
                    write_comic_info(source_snapshot, operation.output_path, operation.model["xml"], tuple(changed["archived_at"]))
                variables[_SELECTED_LOCATION] = (operation.output_path, destination)
                if destination == Path(original_name):
                    provenance["signature"] = changed["signature"]
                    snapshot = Path(original).resolve().with_name(".comic-info-original")
                    shutil.copyfile(operation.output_path, snapshot)
                    variables[_COMIC_SOURCE_SNAPSHOT] = snapshot
                    variables[_ORIGINAL_WORKING] = True
                else:
                    variables[native_files.REMOVED] = True
                    deleted = Path(original).with_name(".missing-original-" + uuid.uuid4().hex)
                    variables[_REMOVED_ORIGINAL] = (node["id"], deleted)
    else:
        from native_media import COMPARE_SIZE, READ_INFO, VIDEO_FILE, evaluate
        if kind == COMPARE_SIZE and _FOLDER_INPUT_SIZE in variables:
            raise ValueError("Original file does not exists, cannot check size")
        def log_media(message):
            if variables[_LOG]:
                variables[_LOG](node["id"], message)
        if kind == COMPARE_SIZE and source_name and Path(source_name).is_absolute():
            from native_files import mapped_file_size, mappings
            from native_media import compare_file_sizes, file_size
            if any(Path(source_name).is_relative_to(root) for root in mappings()):
                source_bytes = mapped_file_size(source_name)
                working_bytes = source_bytes if variables[_ORIGINAL_WORKING] else file_size(path)
                return compare_file_sizes(source_bytes, working_bytes, variables, log_media)
        port = evaluate(kind, node["model"], path, original, variables=variables,
                        folder_size=variables.get(_FOLDER_INPUT_SIZE) if path == original else None,
                        log=log_media)
        if port == 1 and kind in (VIDEO_FILE, READ_INFO):
            from file_properties import ACCESS
            from native_media import STREAM_METADATA, VIDEO_TRAITS, record_video_statistics
            store = variables.get(ACCESS)
            if store and VIDEO_TRAITS in variables:
                store("set-traits", None, variables[VIDEO_TRAITS])
            if store and kind == VIDEO_FILE and STREAM_METADATA in variables:
                record_video_statistics(variables, original_name, store)
            # Path.GetExtension includes the leading dot even for a dotfile.
            basename = Path(name).name
            _, dot, ext = basename.rpartition(".")
            if not dot or not ext:
                message = "Failed processing VideoFile: startIndex cannot be larger than length of string. (Parameter 'startIndex')"
                if kind == READ_INFO:
                    log_media("Warning: " + message)
                    return 2
                raise ValueError(message)
            variables[_VIDEO_INFO_LOADED] = True
            if store:
                ext = ext.lower()
                subtype = {"avi":"x-msvideo","mkv":"x-matroska","mov":"quicktime","wmv":"x-ms-wmv",
                           "flv":"x-flv","3gp":"3gpp","mpg":"mpeg","m4v":"x-m4v","ts":"mp2t"}.get(ext,ext)
                store("set-output-mime",None,"video/"+subtype)
            if STREAM_METADATA in variables:
                metadata, types = variables[STREAM_METADATA]
                set_native_media_metadata(variables[_RUN_IDENTITIES], metadata, types)
    if port == 0:
        raise _CompleteFlow()
    # The shipped Log Image node returns 2 on invalid input but declares one output.
    if kind == LOG_IMAGE and port == 2:
        return port
    if type(port) is not int or str(port) not in node["ports"]:
        raise ValueError(f"Native node selected an undeclared output: {port}")
    return port


def _url_delivery(node, variables):
    from native_url import URL, publication
    from native_files import MOVE
    return node["native"] == MOVE and URL in variables and publication(node["model"])
