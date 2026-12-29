"""Confined native file operations using operator path mappings and scanner provenance."""
import file_clone
import ctypes
import errno
import fnmatch
import json
import os
import posixpath
import re
import shutil
import stat
import struct
import sys
import time
import uuid
from contextvars import ContextVar
from contextlib import ExitStack, contextmanager
from pathlib import Path, PurePosixPath, PureWindowsPath

import agent_workspace
from native_variables import expand, TOKEN as VARIABLE_TOKEN
from ordinal_case import ORDINAL_CASE

COPY = "file.copy"
MOVE = "file.move"
MISSING_DESTINATION_REASONS = {COPY: "", MOVE: "Failed to get move destination"}
REPLACE_ORIGINAL = "file.replace_source"
DELETE_PATH = "file.delete"
DELETE_ORIGINAL = "file.delete_source"
DELETE = "folder.delete_source"
TYPES = {DELETE_PATH: ("Delete",1,1,2,"far fa-trash-alt"), REPLACE_ORIGINAL: ("Replace Original",1,1,2,"fas fa-file"), DELETE_ORIGINAL: ("Delete Original",1,1,2,"far fa-trash-alt"),
         COPY: ("Copy File",1,1,2,"far fa-copy"), MOVE: ("Move File",1,2,2,"fas fa-file-export"),
         DELETE: ("Delete Source Folder",1,2,2,"far fa-trash-alt")}
REMOVED = object()
REMOVED_CONTAINER = object()
RETAINED_SOURCE_FOLDER = object()
PUBLISHED_WORKING = object()
PATTERN_ALIAS_RECOVERY = object()
DIRECTORY = os.O_RDONLY | getattr(os,"O_DIRECTORY",0) | getattr(os,"O_NOFOLLOW",0)
READ = os.O_RDONLY | getattr(os,"O_NOFOLLOW",0) | getattr(os,"O_NONBLOCK",0)


class MissingTransferDestination(ValueError):
    def __init__(self, kind):
        self.reported_reason = MISSING_DESTINATION_REASONS[kind]
        super().__init__(self.reported_reason or "No destination specified")


class UnreadableCopySource(ValueError):
    @staticmethod
    def message(path):
        return f"Failed to copy file: Access to the path '{path}' is denied."

    def __init__(self, path):
        self.source = path
        super().__init__(self.message(path))


class PatternAliasRemoved(FileNotFoundError):
    def __init__(self, path, size):
        self.size = size
        super().__init__(f"Failed to move file: Could not find file '{path}'.")


def signature(st):
    return f"{st.st_dev}:{st.st_ino}:{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}"


def creation_ns(st,target=None):
    if sys.platform.startswith("linux") and hasattr(st, "st_ctime_ns"):
        return min(st.st_ctime_ns, st.st_mtime_ns) // 100 * 100
    if hasattr(st,"st_birthtime_ns"):
        return st.st_birthtime_ns
    if sys.platform=="darwin" and target is not None:
        attrs = (ctypes.c_uint32*6)(5,0x200,0,0,0,0)
        result = ctypes.create_string_buffer(20)
        libc = ctypes.CDLL(None,use_errno=True)
        if isinstance(target,int):
            status = libc.fgetattrlist(target,attrs,result,len(result),0)
        elif isinstance(target,tuple):
            parent,name=target
            status = libc.getattrlistat(parent,os.fsencode(name),attrs,result,len(result),1)
        else:
            status = libc.getattrlist(os.fsencode(target),attrs,result,len(result),1)
        if status==0:
            size,seconds,nanos = struct.unpack("=Iqq",result.raw)
            if size==len(result):
                return seconds*1_000_000_000+nanos
    stamp = getattr(st,"st_birthtime",None)
    return round(stamp*1_000_000_000) if stamp is not None else None


def identity(st):
    return [st.st_dev,st.st_ino]


def relative_parts(value, *, allow_backslash=False):
    if not isinstance(value,str) or not value or "\x00" in value or not allow_backslash and "\\" in value:
        raise ValueError("Invalid relative path")
    parts = value.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError("Invalid relative path component")
    return parts


def absolute(value):
    if not isinstance(value,str) or not value.startswith("/"):
        raise ValueError("Expected an absolute mapped path")
    relative_parts(value[1:])  # Mapping the filesystem root is disallowed.
    return Path(value)


def canonical_posix_output_path(reported, *, parent_segments=False):
    """Normalize a POSIX output spelling for comparison with an authorized path."""
    if (isinstance(reported, str) and 0 < len(reported) <= 4096
            and reported.startswith("/") and not reported.startswith("//")
            and reported.rsplit("/", 1)[-1] not in ("", ".", "..")
            and (parent_segments or ".." not in reported.split("/")) and "\\" not in reported
            and all(ord(character) >= 32 for character in reported)):
        return posixpath.normpath(reported)
    return None


def same_posix_path_spelling(path, reported):
    canonical = canonical_posix_output_path(reported, parent_segments=True)
    return canonical is not None and canonical == path


def portable_path(value):
    """Parse an absolute path reported by a server or a processing host."""
    if not isinstance(value, str) or not value or "\0" in value:
        raise ValueError("Expected an absolute Noctiflux path")
    path = PurePosixPath(value) if value.startswith("/") and not value.startswith("//") else PureWindowsPath(value)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("Expected an absolute Noctiflux path")
    return path


def is_mapping_path(value):
    return value.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", value) is not None


def agent_mapping_path(value):
    path = portable_path(value)
    if isinstance(path, PurePosixPath):
        absolute(value)
    elif path.drive.startswith(("\\\\?\\", "\\\\.\\")) or any(ord(char) < 32 for char in value):
        raise ValueError("Expected a Windows drive or UNC path")
    return path


_agent_path_mappings = ContextVar("agent_path_mappings", default=None)
_script_mapping_rules = ContextVar("script_mapping_rules", default=None)


@contextmanager
def agent_mappings(config, *, script=None):
    token = _agent_path_mappings.set(config)
    scripts = _script_mapping_rules.set(script)
    try:
        yield
    finally:
        _script_mapping_rules.reset(scripts)
        _agent_path_mappings.reset(token)


def mappings():
    try:
        value = json.loads(os.environ.get("NOCTIFLUX_NATIVE_PATH_MAP","{}"))
        if not isinstance(value, dict):
            raise ValueError("Expected a JSON path mapping")
        value.update((source, target) for source, target in (_agent_path_mappings.get() or {}).items()
                     if source.startswith("/") and not source.startswith("//")
                     and target.startswith("/") and not target.startswith("//"))
        return {absolute(k):absolute(v) for k,v in value.items()}
    except (ValueError,TypeError) as exc:
        raise ValueError("Invalid NOCTIFLUX_NATIVE_PATH_MAP") from exc


def script_mapping_rules():
    try:
        configured = json.loads(os.environ.get("NOCTIFLUX_NATIVE_PATH_MAP", "{}"))
    except ValueError:
        configured = {}
    if not isinstance(configured, dict):
        configured = {}
    override = _script_mapping_rules.get()
    selected = override if override is not None else (_agent_path_mappings.get() or {})
    return {source:target for source,target in {**configured, **selected}.items() if isinstance(target, str)}


_SCRIPT_PATH_SUBSTITUTION = re.compile(r"\$([$&`'+_]|[0-9]+|\{[0-9]+\})")


def _replace_script_path_prefix(path, prefix, replacement):
    def expand(match):
        def substitute(token):
            code = token[1]
            if code == "$":
                return "$"
            if code in ("&", "+") or set(code.strip("{}")) == {"0"}:
                return match[0]
            if code == "`":
                return ""
            if code == "'":
                return path[match.end():]
            if code == "_":
                return path
            return token[0]
        return _SCRIPT_PATH_SUBSTITUTION.sub(substitute, replacement)

    return re.sub("^" + re.escape(prefix), expand, path, flags=re.IGNORECASE)


def script_path_mapping(path, *, reverse=False, rules=None, separator=None):
    if not path:
        return ""
    if rules is None:
        rules = script_mapping_rules()
    if not reverse:
        if not rules:
            return path
        path = path.replace(chr(92), "/")
        for source, target in rules.items():
            if source and target:
                prefix = source.replace(chr(92), "/")
                destination = target.replace(chr(92), "/")
                path = _replace_script_path_prefix(path, prefix, destination)
        path = path.replace("/", separator or os.sep)
        return path.replace("/", chr(92)) if path.startswith("//") else path
    for source, target in rules.items():
        if source and target:
            for prefix in (target, target.replace(chr(92), "/"), target.replace("/", chr(92))):
                path = _replace_script_path_prefix(path, prefix, source)
    first_slash, first_backslash = path.find("/"), path.find(chr(92))
    if first_slash != -1 and first_backslash != -1:
        if first_backslash < first_slash:
            return path.replace("/", chr(92))
        return path.replace(chr(92), "/")
    return path


def mapping(logical):
    logical = absolute(str(logical))
    for key, local in sorted(mappings().items(),key=lambda item:len(item[0].parts),reverse=True):
        if logical.is_relative_to(key):
            return local, logical.relative_to(key).parts
    raise ValueError(f"No operator path mapping for {logical}")


def windows_path_rules():
    config = json.loads(os.environ.get("NOCTIFLUX_NATIVE_PATH_MAP", "{}"))
    if not isinstance(config, dict):
        raise ValueError("Expected a JSON path mapping")
    config.update(_agent_path_mappings.get() or {})
    return config


def windows_output_mapping(value, *, rules=None):
    """Resolve a workflow-supplied destination through an operator mapping."""
    logical = agent_mapping_path(value)
    matches = []
    for source, target in (windows_path_rules() if rules is None else rules).items():
        prefix = agent_mapping_path(source)
        if type(prefix) is type(logical) and logical.is_relative_to(prefix):
            local = agent_mapping_path(target)
            if isinstance(local, PureWindowsPath):
                matches.append((len(prefix.parts), Path(local), logical.relative_to(prefix).parts))
    if not matches:
        raise ValueError(f"No operator path mapping for {logical}")
    return max(matches, key=lambda match: match[0])[1:]


def windows_mapped_server_path(value, *, rules=None):
    """Find the server path represented by a mapped path on a Windows worker."""
    try:
        local = agent_mapping_path(value)
    except ValueError:
        return None
    if not isinstance(local, PureWindowsPath):
        return None
    rules = windows_path_rules() if rules is None else rules
    best = 0
    candidates = set()
    for source, target in rules.items():
        server, guest = agent_mapping_path(source), agent_mapping_path(target)
        if not isinstance(server, PurePosixPath) or not isinstance(guest, PureWindowsPath) or not local.is_relative_to(guest):
            continue
        if len(guest.parts) > best:
            best = len(guest.parts)
            candidates.clear()
        if len(guest.parts) == best:
            candidates.add(str(server.joinpath(*local.relative_to(guest).parts)))
    if len(candidates) == 1:
        server, = candidates
        root, parts = windows_output_mapping(server, rules=rules)
        if PureWindowsPath(root).joinpath(*parts) == local:
            return server
    return None


def source_folder_mapping(value):
    return windows_output_mapping(value) if os.name == "nt" else mapping(value)


def mapped_source_path(value):
    """Translate an input path to the worker filesystem when a mapping applies."""
    try:
        root, parts = source_folder_mapping(value)
    except ValueError:
        return Path(value)
    return root.joinpath(*parts)


def windows_pattern_filename(path):
    """Match the Windows filename rule for an explicitly selected working path."""
    separator = chr(92) if chr(92) in path else "/"
    return path.rsplit(separator, 1)[-1]


def pattern_replacement_pairs(configured):
    """Bind the ordered Key and Value strings without changing the stored rule model."""
    if configured is None:
        return []
    if not isinstance(configured, list):
        return None
    pairs = []
    for rule in configured:
        if not isinstance(rule, dict):
            return None
        fields = {}
        for name, value in rule.items():
            property_name = name.translate(ORDINAL_CASE)
            if property_name in ("KEY", "VALUE"):
                if value is not None and not isinstance(value, str):
                    return None
                fields[property_name] = value
        pairs.append((fields.get("KEY"), fields.get("VALUE")))
    return pairs


def windows_runner_path_uses_remote_service(target, workspace):
    """Check whether an authored runner path loses the local service prefix."""
    root = PureWindowsPath(workspace)
    return PureWindowsPath(target).is_relative_to(root) and not target.startswith(str(root))


def reported_file_path(value, *, relative=False):
    if relative and not is_mapping_path(value):
        parts = relative_parts(value.replace(chr(92), "/"))
        if not all(leaf(part) and ":" not in part for part in parts):
            raise ValueError("Invalid reported file path")
        return PurePosixPath(*parts)
    return agent_mapping_path(value)


def mapped_file_size(logical):
    """Read the live size through the configured directory mapping."""
    root, parts = mapping(logical)
    if parts:
        try:
            with directory_fd(root) as fd, ExitStack() as stack:
                parent = descend(fd, parts[:-1], stack)[-1]
                entry = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
                if stat.S_ISREG(entry.st_mode):
                    return entry.st_size
        except OSError:
            pass
    return None


def deletes_working_file(model):
    return model.get("file_name") in (None, "")


def transfer_destination_unset(kind, model):
    destination = model.get("destination_path")
    return kind in MISSING_DESTINATION_REASONS and (
        destination is None or isinstance(destination, str) and not destination.strip())


def supports(kind,model):
    if not isinstance(model, dict):
        return False
    if kind == DELETE_PATH and deletes_working_file(model):
        return os.name in ("posix", "nt") and not set(model) - {"file_name"}
    if os.name == "nt" and kind == DELETE_PATH:
        target = model.get("file_name")
        return not set(model) - {"file_name"} and isinstance(target, str) and bool(target.strip())
    if os.name == "nt" and kind == DELETE_ORIGINAL:
        return not model
    if os.name != "posix" and not (os.name == "nt" and kind == DELETE):
        return False
    if kind == DELETE_PATH:
        target = model.get("file_name")
        return (not set(model) - {"file_name"} and isinstance(target, str)
                and bool(target.strip()) and bool(mappings()))
    if kind == REPLACE_ORIGINAL:
        return set(model) <= {"preserve_original_dates"} and type(model.get("preserve_original_dates",False)) is bool and bool(mappings())
    if kind == DELETE_ORIGINAL:
        return not model and bool(mappings())
    if kind == DELETE:
        patterns = model.get("include_patterns")
        options = (_agent_path_mappings.get() or json.loads(os.environ.get("NOCTIFLUX_NATIVE_PATH_MAP", "{}"))
                   if os.name == "nt" else mappings())
        if (not options or set(model) - {"if_empty", "include_patterns", "top_most_only"}
                or type(model.get("if_empty", False)) is not bool or type(model.get("top_most_only", False)) is not bool):
            return False
        if patterns is not None and (not isinstance(patterns, list) or
                                     not all(isinstance(pattern, str) for pattern in patterns)):
            return False
        if not model.get("if_empty"):
            return True
        try:
            source_folder_patterns(patterns or [], model.get("top_most_only", False))
        except re.error:
            return False
        return True
    if kind == COPY:
        if "move_folder" in model or "delete_original" in model:
            return False
        model = dict(model)
        model["move_folder"] = model.pop("copy_folder", False)
    if kind not in (MOVE,COPY) or set(model) - {"input_file","destination_path","destination_file","move_folder","delete_original",
                                       "additional_files","additional_files_from_original","preserve_original_dates"}:
        return False
    if any(type(model.get(k,False)) is not bool for k in ("move_folder","delete_original","additional_files_from_original","preserve_original_dates")):
        return False
    patterns = model.get("additional_files")
    if patterns is not None and not (isinstance(patterns,list) and all(isinstance(p,str) for p in patterns)):
        return False
    path_template = model.get("destination_path")
    if not transfer_destination_unset(kind, model):
        if not isinstance(path_template,str):
            return False
        try:
            if VARIABLE_TOKEN.search(path_template):
                if not mappings():
                    return False
            else:
                mapping(path_template.replace(chr(92),"/"))
        except ValueError:
            return False
    input_file = model.get("input_file")
    if input_file is not None and not isinstance(input_file,str):
        return False
    destination = model.get("destination_file")
    return destination is None or isinstance(destination,str) and (
        not destination or leaf(VARIABLE_TOKEN.sub("value",destination)))


def leaf(value):
    return isinstance(value,str) and value not in (".","..","") and not any(c in value for c in "/\\{}\0") and all(ord(c)>=32 for c in value)


def posix_backslash_leaf(value):
    """Recognize a literal POSIX leaf with a safe slash-form display path."""
    return (os.name != "nt" and isinstance(value, str) and "\\" in value and "/" not in value
            and all(leaf(part) and ":" not in part for part in value.split("\\")))


def needs_script_source(steps):
    if not isinstance(steps, dict) or steps.get("nativeDraft"):
        return False
    from native_javascript import inline_node, saved_document
    from native_shell import SAVED_SCRIPT_TYPES

    bundle = steps.get("scriptBundle")
    plans = steps["definitions"].values() if "definitions" in steps else (steps,)
    for plan in plans:
        if not isinstance(plan, dict):
            continue
        for node in plan.get("nodes", []):
            kind = node.get("native")
            document = saved_document(kind, bundle)
            if (kind == SAVED_SCRIPT_TYPES[1] or inline_node(node)
                    or document and (document.get("language") or 0) in (0, 1)):
                return True
    return False


# Elements that save a file beside the original unless they are given a folder, and those that look at the files around it.
# Without a line here a library does not tell the job where its original is, and these elements then fail.
BESIDE_ORIGINAL = ("subtitle.download", "lyrics.download", "audio.split_tracks", "video.save_clip", "video.save_contact_sheet", "video.save_web_stream",
                   "video.save_versions", "video.save_comparison", "subtitle.combine_languages", "subtitle.label_speakers", "file.save_repair_data", "pdf.split", "meta.save_trailer", "meta.save_poster", "ai.summarize", "ai.read_aloud", "ai.separate_voices", "video.extract_disc")
WITH_NEIGHBOURS = frozenset(("audio.add_replay_gain", "audio.split_tracks", "video.save_comparison", "video.find_intro", "subtitle.combine_languages", "subtitle.label_speakers", "file.repair",
                             "ai.summarize", "ai.add_chapters", "ai.suggest_name", "ai.decide"))


def needs_provenance(steps,include_optional=False):
    if not isinstance(steps,dict) or steps.get("nativeDraft"):
        return False
    if include_optional and needs_script_source(steps):
        return True
    if "definitions" in steps:
        return any(needs_provenance(item,include_optional) for item in steps["definitions"].values())
    from native_tmdb import EXISTS, NFO, NFO_SIBLING
    from native_url import INPUT, publication
    nodes = steps.get("nodes",[])
    from native_convert import AUDIO_FILE, AUDIO_FLAC, REMOVE_ADS, ALBUM_ART, EMBED_ARTWORK, TAG_NORMALIZER
    from native_builder import ADD_INPUT, MERGE_SUBTITLE, COMSKIP
    from native_book import COMIC_INFO, LEGACY_COMIC_TYPES
    if include_optional and any(n.get("native") in (ADD_INPUT, MERGE_SUBTITLE) and n["model"].get("use_source_directory",n.get("native") == MERGE_SUBTITLE) for n in nodes):
        return True
    if include_optional and any(LEGACY_COMIC_TYPES.get(n.get("native"), n.get("native")) in
                                (AUDIO_FILE,AUDIO_FLAC,ALBUM_ART,COMSKIP,REMOVE_ADS,COMIC_INFO,"library.deliver",
                                 "file.rename", "text.replace_pattern")
                                or (n.get("native")==EXISTS and n["model"].get("file_name")==NFO_SIBLING) for n in nodes):
        return True
    if any(n.get("native")==EMBED_ARTWORK for n in nodes):
        return True
    if (include_optional or "formulaDocument" not in steps) and any(n.get("native")==TAG_NORMALIZER and (n["model"].get("use_common") or n["model"].get("tags_to_keep") is None
           or "cover_art" in n["model"]["tags_to_keep"]) for n in nodes):
        return True
    if include_optional and any(n.get("native") in WITH_NEIGHBOURS for n in nodes):
        return True
    url_input = any(n.get("id") == steps.get("start") and n.get("native") == INPUT for n in nodes)
    return any((n.get("native") in TYPES or (n.get("native") in (NFO, *BESIDE_ORIGINAL) and n["model"].get("save_as", "file") == "file" and
                (include_optional or not (n["model"].get("destination_path") or "").strip())))
               and not (n.get("native") == DELETE_PATH and deletes_working_file(n["model"]) and not include_optional)
               and not transfer_destination_unset(n.get("native"), n.get("model", {}))
               and not (url_input and n.get("native")==MOVE and publication(n.get("model",{}))) for n in nodes)


def needs_source_folder_ancestors(plan):
    if not isinstance(plan, dict) or plan.get("nativeDraft"):
        return False
    if "definitions" in plan:
        return any(needs_source_folder_ancestors(flow) for flow in plan["definitions"].values())
    return any(node.get("native") == DELETE and node["model"].get("if_empty")
               and not node["model"].get("top_most_only") for node in plan.get("nodes", []))


def source_folder_models(plan):
    if not isinstance(plan, dict) or plan.get("nativeDraft"):
        return ()
    if "definitions" in plan:
        return tuple(model for flow in plan["definitions"].values() for model in source_folder_models(flow))
    return tuple(node["model"] for node in plan.get("nodes", []) if node.get("native") == DELETE)


def source_folder_tree_models(plan):
    return tuple(model for model in source_folder_models(plan) if not model.get("if_empty"))


def source_folder_start_depth(parts, folder):
    return len(parts) - int(not folder)


def source_folder_tree_depth(model, parts, folder):
    if folder:
        return len(parts)
    if model.get("top_most_only"):
        return len(parts) - 1
    return int(len(parts) > 1)


def capture_source_folder_trees(facts, models):
    if not models or facts.get("folder_root_link"):
        return
    import library_inputs
    from folder_input import member_junction, removal_entries, removal_members

    parts = relative_parts(facts["relative"])
    is_folder = facts.get("input_type") == "folder"
    initial = source_folder_start_depth(parts, is_folder)
    conditional = any(model.get("if_empty") and (is_folder or os.name == "nt" or not model.get("top_most_only"))
                      for model in models)
    targets = {source_folder_tree_depth(model, parts, is_folder)
               for model in models if not model.get("if_empty")} - {0}
    if conditional and initial:
        targets.add(initial)
    if not targets:
        return
    with library_inputs.parent_directory(facts["root"]) as root, ExitStack() as stack:
        folders = [root]
        for name in parts if is_folder else parts[:-1]:
            folders.append(library_inputs.open_child(folders[-1], name, stack))
        observed = [library_inputs.directory_stat(folder) for folder in folders]
        identities = [identity(entry) for entry in observed]
        if is_folder:
            if signature(observed[-1]) != facts["signature"]:
                raise ValueError("Source folder changed while queueing cleanup")
        elif facts["directories"] != identities:
            raise ValueError("Library directory changed while queueing cleanup")
        trees = {}
        for depth in sorted(targets):
            members = removal_members(folders[depth])
            entries = removal_entries(members)
            if signature(library_inputs.directory_stat(folders[depth])) != signature(observed[depth]):
                raise ValueError("Source folder contents changed while queueing cleanup")
            trees[str(depth)] = {"signature": signature(observed[depth]), "entries": entries}
            if any(len(record) > 3 for record in members.values()):
                trees[str(depth)]["links"] = True
                trees[str(depth)]["junctions"] = sorted(name for name, record in members.items() if member_junction(record))
                if trees[str(depth)]["junctions"] or conditional and depth == initial:
                    facts["windows_source_links"] = True
        if conditional and is_folder and any(model.get("if_empty") and not model.get("top_most_only") for model in models):
            facts["ancestor_files"] = {"/".join(parts[:depth]): observed_regular_files(folders[depth])
                                       for depth in range(1, initial)}
    facts["directories"] = identities
    facts["source_folder_trees"] = trees
    if conditional and initial:
        tree = trees[str(initial)]
        facts["conditional_prune"] = is_folder or tree.get("links", False) or any(
            name.endswith("/") for name in tree["entries"])


def delete_working_file(path):
    path = Path(path)
    if os.name == "nt":
        import library_inputs
        from windows_files import remove_directory, remove_open_file

        try:
            with library_inputs.parent_directory(path.parent) as parent:
                info = library_inputs.stat_child(parent, path.name)
                if stat.S_ISDIR(info.st_mode):
                    remove_directory(library_inputs.child_path(parent, path.name), recursive=True)
                else:
                    with library_inputs.open_file(parent, path.name, delete=True) as source:
                        remove_open_file(source.fileno())
        except FileNotFoundError:
            pass
        return
    with directory_fd(path.parent) as parent:
        try:
            mode = os.stat(path.name, dir_fd=parent, follow_symlinks=False).st_mode
            if stat.S_ISDIR(mode):
                shutil.rmtree(path.name, dir_fd=parent)
            else:
                os.unlink(path.name, dir_fd=parent)
        except FileNotFoundError:
            pass


@contextmanager
def directory_fd(path):
    path = absolute(str(path))
    if path in mappings().values():
        # The operator chose this folder, so a link on the way to it is deliberate. Links below it are still refused.
        path = Path(os.path.realpath(path))
    parts = path.parts[1:]
    with ExitStack() as stack:
        fd = os.open("/",DIRECTORY)
        stack.callback(os.close,fd)
        for part in parts:
            fd = os.open(part,DIRECTORY,dir_fd=fd)
            stack.callback(os.close,fd)
        yield fd


def descend(fd,parts,stack,create=False,*,mode=None):
    fds=[fd]
    for name in parts:
        created = False
        if create:
            try:
                os.mkdir(name,0o755,dir_fd=fds[-1])
                created = True
            except FileExistsError:
                pass
        child=os.open(name,DIRECTORY,dir_fd=fds[-1])
        stack.callback(os.close,child)
        fds.append(child)
        if created:
            if mode is None:
                agent_workspace.apply(child,directory=True)
            else:
                os.fchmod(child,mode)
    return fds


def predicate_link_mode(root, root_fd, parts):
    """Classify a symbolic link's target inside the mapped root."""
    visited = set()
    while parts:
        if parts in visited or len(visited) == 40:
            raise ValueError("Symbolic link cycle in predicate path")
        visited.add(parts)
        with ExitStack() as stack:
            try:
                parent = descend(root_fd, parts[:-1], stack)[-1]
                info = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
            except (FileNotFoundError, NotADirectoryError):
                return None
            if not stat.S_ISLNK(info.st_mode):
                return info.st_mode
            target = Path(os.readlink(parts[-1], dir_fd=parent))
        absolute_target = Path(os.path.normpath(root.joinpath(*parts[:-1], target)))
        if not absolute_target.is_relative_to(root):
            raise ValueError("Symbolic link leaves the mapped path")
        parts = absolute_target.relative_to(root).parts
    return os.fstat(root_fd).st_mode


@contextmanager
def predicate_stat(root, parts):
    """Read an entry's timestamps and resolve its type using rooted directory handles."""
    root = Path(root)
    parts = tuple(parts)
    with directory_fd(root) as root_fd, ExitStack() as stack:
        parent = descend(root_fd, parts[:-1], stack)[-1]
        name = parts[-1] if parts else None
        info = os.stat(name, dir_fd=parent, follow_symlinks=False) if name else os.fstat(parent)
        mode = predicate_link_mode(root, root_fd, parts) if stat.S_ISLNK(info.st_mode) else info.st_mode
        yield info, mode, parent, name


def observed_regular_files(folder, omit=None):
    import library_inputs

    files={}
    for name in library_inputs.list_directory(folder):
        if name==omit:
            continue
        try:
            entry=library_inputs.stat_child(folder,name)
        except FileNotFoundError:
            if isinstance(folder,Path):  # Ignore Windows reparse points.
                continue
            raise
        if stat.S_ISREG(entry.st_mode):
            if isinstance(folder,Path):
                try:
                    entry=library_inputs.current_file_stat(folder,name)
                except OSError:
                    continue
            files[name]=signature(entry)
    return files

def provenance(root,relative,st,with_siblings=True,with_ancestors=False,*,metadata_only=False):
    """Capture an immutable source and its directory identities before queueing."""
    import library_inputs

    root=Path(root) if os.name=="nt" else absolute(str(root))
    parts=relative_parts(relative)
    with library_inputs.parent_directory(root) as base, ExitStack() as stack:
        folders=[base]
        for name in parts[:-1]:
            folders.append(library_inputs.open_child(folders[-1],name,stack))
        parent, filename = folders[-1], parts[-1]
        stat_source = library_inputs.stat_child if metadata_only else library_inputs.current_file_stat
        source = stat_source(parent, filename)
        if not stat.S_ISREG(source.st_mode) or signature(source)!=signature(st):
            raise ValueError("Source changed while collecting provenance")

        siblings=observed_regular_files(folders[-1],parts[-1]) if with_siblings else {}
        ancestor_files={"/".join(parts[:i]):observed_regular_files(folder)
                        for i,folder in enumerate(folders[1:-1],1)} if with_ancestors else {}
        created = creation_ns(source, (parent, filename))
        if signature(stat_source(parent, filename)) != signature(source):
            raise ValueError("Source changed while collecting provenance")
        return {"root":str(root),"relative":relative,"signature":signature(st),
                "modified_ns":st.st_mtime_ns,"created_ns":created,
                "mode":st.st_mode,
                "directories":[identity(library_inputs.directory_stat(folder)) for folder in folders],
                "siblings":siblings,"ancestor_files":ancestor_files}


def checked_file(fd,name,expected=None):
    handle=os.open(name,READ,dir_fd=fd)
    try:
        current=os.fstat(handle)
        if not stat.S_ISREG(current.st_mode) or (expected is not None and signature(current)!=expected):
            raise ValueError("Source identity changed since enqueue")
        return os.fdopen(handle,"rb")
    except BaseException:
        os.close(handle)
        raise


def fresh():
    return ".noctiflux-"+uuid.uuid4().hex


@contextmanager
def claim_verified(parent,name,expected):
    with checked_file(parent,name,expected) as pinned:
        before=os.fstat(pinned.fileno())
        holding=fresh()
        os.mkdir(holding,0o700,dir_fd=parent)
        hold=os.open(holding,DIRECTORY,dir_fd=parent)
        try:
            os.rename(name,"claimed",src_dir_fd=parent,dst_dir_fd=hold)
            try:
                claimed=os.stat("claimed",dir_fd=hold,follow_symlinks=False)
                if identity(before)!=identity(claimed) or (before.st_size,before.st_mtime_ns)!=(claimed.st_size,claimed.st_mtime_ns):
                    raise ValueError("Source changed during removal")
                yield hold,pinned
            finally:
                try:
                    restored=link_exclusive(hold,"claimed",parent,name)
                except FileNotFoundError:
                    pass  # The operation committed the claimed entry.
                except OSError as exc:
                    raise ValueError(f"Source changed; recover the held entry from {holding}") from exc
                else:
                    if restored:
                        os.unlink("claimed",dir_fd=hold)
        finally:
            os.close(hold)
            try:
                os.rmdir(holding,dir_fd=parent)
            except OSError as exc:
                if exc.errno!=errno.ENOTEMPTY:
                    raise


def remove_verified(parent,name,expected,*,logical=None,reason="Deleted"):
    """Delete a verified file. One with a logical path is an original that the recycle bin may keep."""
    import recycle_bin

    if isinstance(parent, Path):
        from library_inputs import open_file
        from windows_files import remove_open_file

        with open_file(parent, name, expected, delete=True) as selected:
            if logical is None:
                remove_open_file(selected.fileno())
            else:
                recycle_bin.discard_open(selected, logical, reason)
        return
    with claim_verified(parent,name,expected) as (hold,_):
        if logical is None:
            os.unlink("claimed",dir_fd=hold)
        else:
            recycle_bin.discard(hold,"claimed",logical,reason)


def remove_selected_working_file(source, original, previous, renamed_signature):
    """Delete only the external working entry verified when it was selected."""
    from library_inputs import parent_directory

    root = Path(source["root"])
    if not any(root.is_relative_to(mapped) for mapped in mappings().values()):
        return
    parts = relative_parts(source["relative"])
    target_root, target_parts = root, parts
    if previous:
        if not renamed_signature:
            return
        target_root, target_parts = source_folder_mapping(str(previous))
    if not target_parts or target_root.joinpath(*target_parts) == Path(original):
        return
    expected = renamed_signature if previous else source["signature"]
    try:
        with parent_directory(root) as base, ExitStack() as stack:
            original_parent = verified_source_directories(base, parts[:-1], source["directories"], stack)[-1]
            parent = (stack.enter_context(parent_directory(target_root, target_parts[:-1]))
                      if previous and target_root.joinpath(*target_parts[:-1]) != root.joinpath(*parts[:-1])
                      else original_parent)
            remove_verified(parent, target_parts[-1], expected)
    except FileNotFoundError:
        pass


def set_darwin_attribute(target, attribute, value):
    attrs = (ctypes.c_uint32*6)(5,attribute,0,0,0,0)
    libc = ctypes.CDLL(None,use_errno=True)
    if isinstance(target,tuple):
        parent,name=target
        status=libc.setattrlistat(parent,os.fsencode(name),attrs,ctypes.byref(value),ctypes.sizeof(value),1)
    else:
        status=libc.fsetattrlist(target,attrs,ctypes.byref(value),ctypes.sizeof(value),0)
    if status:
        number = ctypes.get_errno()
        raise OSError(number, os.strerror(number))


def set_darwin_creation_ns(target, created):
    stamp = (ctypes.c_long*2)(*divmod(created,1_000_000_000))
    set_darwin_attribute(target,0x200,stamp)  # ATTR_CMN_CRTIME


def set_darwin_flags(target, flags):
    set_darwin_attribute(target,0x40000,ctypes.c_uint32(flags))  # ATTR_CMN_FLAGS


def preserve_dates(fd,source,on_warning):
    created = source.get("created_ns")
    modified = source.get("modified_ns")
    if modified is not None:
        try:
            os.utime(fd,ns=(os.fstat(fd).st_atime_ns,modified))
        except OSError as exc:
            if on_warning:
                on_warning(f"Could not preserve modification time: {exc}")
    if created is not None and sys.platform == "darwin":
        try:
            set_darwin_creation_ns(fd, created)
        except OSError as exc:
            if on_warning:
                on_warning("Could not preserve creation time: "+exc.strerror)


@contextmanager
def staged_copy(source, dest, dates=None, on_warning=None, *, keep_descriptor=False, staging_name=None):
    temp = staging_name or fresh()
    handle = os.open(temp, os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW, 0o600, dir_fd=dest)
    try:
        with os.fdopen(handle,"wb") as out:
            before = signature(os.fstat(source.fileno()))
            file_clone.copy(source, out)
            out.flush()
            if dates:
                preserve_dates(out.fileno(),dates,on_warning)
            agent_workspace.apply(out.fileno())
            os.fsync(out.fileno())
            if signature(os.fstat(source.fileno())) != before:
                raise ValueError("Working file changed during delivery")
            if keep_descriptor:
                yield temp,out
                return
        yield temp
    finally:
        try:
            os.unlink(temp,dir_fd=dest)
        except FileNotFoundError:
            pass


def publish(source,dest,name,dates=None,on_warning=None,*,overwrite=False):
    with staged_copy(source,dest,dates,on_warning,keep_descriptor=True) as (temp,output):
        if overwrite:
            os.replace(temp,name,src_dir_fd=dest,dst_dir_fd=dest)
        else:
            if link_exclusive(dest,temp,dest,name):
                os.unlink(temp,dir_fd=dest)
        return signature(os.fstat(output.fileno()))


def sidecar_destination(workspace, target):
    """Resolve a sidecar path within the workspace or an operator mapping."""
    if os.name == "nt":
        if is_mapping_path(target):
            root, parts = windows_output_mapping(target)
        else:
            root, parts = workspace, relative_parts(target.replace("\\", "/"))
    else:
        root, parts = mapping(target) if Path(target).is_absolute() else (workspace, relative_parts(target))
    if not parts:
        raise ValueError("Expected a sidecar filename")
    return root, parts


def publish_sidecar(source, parent, name):
    if isinstance(parent, Path):
        from libraries import publish_delivery_stage, remove_delivery_stage, stage_delivery

        record = stage_delivery(parent, source, name, lambda record: None)
        try:
            publish_delivery_stage(parent, record, replace=True)
        finally:
            remove_delivery_stage(parent, record)
    else:
        with source.open("rb") as reader:
            publish(reader, parent, name, overwrite=True)


def publish_renamed_working(source, directory, name):
    from library_inputs import open_child, parent_directory

    root, parts = source_folder_mapping(str(directory))
    with parent_directory(root) as parent, ExitStack() as stack:
        for component in parts:
            parent = open_child(parent, component, stack, create=True)
        publish_sidecar(Path(source), parent, name)


def move_published(parent,name,expected,destination,new_name,dates,on_warning):
    source_folder = os.fstat(parent)
    destination_folder = os.fstat(destination)
    if os.path.samestat(source_folder,destination_folder) and name == new_name:
        with checked_file(parent,name,expected):
            return expected
    from native_move import move
    return move(parent,name,expected,destination,new_name,dates,on_warning)


def retain_pattern_alias(root, parent, name, expected, logical, *, alias):
    """Commit a recovery copy outside the job before removing the source alias."""
    from tempfile import mkdtemp
    from library_inputs import list_directory, open_file, parent_directory
    from server_backups import directory as backup_directory

    root = root() if callable(root) else Path(root)
    backups = backup_directory(root, create=True)
    recovery = backups / "pattern-replacer-recovery"
    recovery.mkdir(mode=0o700, exist_ok=True)
    windows = isinstance(parent, Path)
    if not windows:
        with parent_directory(root) as parent_root, parent_directory(backups) as parent_backups:
            os.fsync(parent_root)
            os.fsync(parent_backups)
    with parent_directory(recovery) as directory:
        if not windows:
            info = os.fstat(directory)
            if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
                raise ValueError("Invalid Pattern Replacer recovery directory")
        with open_file(parent, name, expected, delete=windows) as original:
            if windows:
                from windows_files import move_write_through, remove_open_file

                names = list_directory(parent)
                if name not in names or alias in names:
                    raise ValueError("Pattern Replacer alias changed during recovery")
            info = os.fstat(original.fileno())
            folder = Path(mkdtemp(dir=recovery, prefix=".pending-" if windows else None))
            try:
                with (folder / "input").open("xb") as saved:
                    copy_original_snapshot(original, saved, info)
                    saved.flush()
                    os.fsync(saved.fileno())
                with (folder / "source.json").open("x", encoding="utf-8") as receipt:
                    json.dump({"path": str(logical), "signature": expected, "mode": stat.S_IMODE(info.st_mode)}, receipt)
                    receipt.write("\n")
                    receipt.flush()
                    os.fsync(receipt.fileno())
                if windows:
                    move_write_through(folder, folder.with_name(folder.name.removeprefix(".pending-")))
                else:
                    with parent_directory(folder) as record:
                        os.fsync(record)
                    os.fsync(directory)
            except BaseException:
                shutil.rmtree(folder)
                raise
            if windows:
                remove_open_file(original.fileno())
    if not windows:
        remove_verified(parent, name, expected)


def retire_pattern_scratch(source, path, expected):
    """Remove a verified runner scratch entry once the flow has finished reading it."""
    from library_inputs import parent_directory

    root = Path(source["root"])
    parts = relative_parts(path.relative_to(root).as_posix())
    if parts[:-1] != relative_parts(source["relative"])[:-1]:
        raise ValueError("Pattern Replacer scratch changed directories")
    with parent_directory(root) as base, ExitStack() as stack:
        parent = verified_source_directories(base, parts[:-1], source["directories"], stack)[-1]
        try:
            remove_verified(parent, parts[-1], expected)
        except FileNotFoundError:
            pass


def rename_library_file(source, new_name, *, previous=None, destination=None, local=False, snapshot=None,
                        previous_signature=None, posix_literal=False, pattern_recovery=None):
    """Move the queued regular file between verified library or mapped directories."""
    from library_inputs import child_path, current_file_stat, directory_stat, list_directory, open_child, open_file, parent_directory

    if not (leaf(new_name) or posix_literal and posix_backslash_leaf(new_name)):
        raise ValueError("Invalid working filename")
    parts = relative_parts(source["relative"])
    logical_root = agent_mapping_path(source["root"])
    try:
        root, prefix = source_folder_mapping(source["root"])
    except ValueError:
        if not local:
            return False
        root, prefix = Path(source["root"]), ()
    name = previous.name if previous else parts[-1]
    before = previous_signature or source["signature"]
    with parent_directory(root, prefix) as library, ExitStack() as stack:
        original_parent = verified_source_directories(library, parts[:-1], source["directories"], stack)[-1]

        def open_destination(location, *, create=False):
            logical = agent_mapping_path(str(location))
            if logical.is_relative_to(logical_root):
                parent, segments = library, logical.relative_to(logical_root).parts
            else:
                base, segments = source_folder_mapping(str(location))
                parent = stack.enter_context(parent_directory(base))
            for component in segments:
                parent = open_child(parent, component, stack, create=create)
            return parent

        original_directory = logical_root.joinpath(*parts[:-1])
        parent = open_destination(previous.parent) if previous and previous.parent != original_directory else original_parent
        target = (open_destination(destination, create=True)
                  if destination is not None and agent_mapping_path(str(destination)) != original_directory else original_parent)
        same_directory = os.path.samestat(directory_stat(parent), directory_stat(target))
        case_only = name != new_name and name.casefold() == new_name.casefold() and same_directory
        names = list_directory(parent) if case_only else ()
        cross_volume = directory_stat(parent).st_dev != directory_stat(target).st_dev
        dates = {key: source.get(key) for key in ("created_ns", "modified_ns")} if cross_volume else None
        try:
            if case_only and name not in names:
                raise FileNotFoundError(name)
            current = current_file_stat(parent, name)
        except FileNotFoundError:
            if not isinstance(parent, Path) and not case_only:
                from native_move import move

                try:
                    return move(parent, name, before, target, new_name, dates, None)
                except FileNotFoundError:
                    pass  # A completed move can have already cleared its journal.
            with open_file(target, new_name) as entry:
                moved = os.fstat(entry.fileno())
                if signature(moved).rsplit(":", 1)[0] != before.rsplit(":", 1)[0]:
                    if not cross_volume or snapshot is None:
                        raise ValueError("Renamed source identity changed since enqueue")
                    from library_output import same_bytes

                    with Path(snapshot).open("rb") as original:
                        if not same_bytes(original, entry) or signature(os.fstat(entry.fileno())) != signature(moved):
                            raise ValueError("Renamed source identity changed since enqueue")
                return signature(moved)
        else:
            if previous:
                observed = signature(current)
                if observed.rsplit(":", 1)[0] != before.rsplit(":", 1)[0]:
                    raise ValueError("Renamed source identity changed since enqueue")
                before = observed
            if pattern_recovery is not None and same_directory and name != new_name:
                # The filesystem can resolve aliases that string comparison misses.
                names = names if case_only else list_directory(parent)
                if new_name not in names:
                    try:
                        alias = current_file_stat(target, new_name)
                    except FileNotFoundError:
                        pass
                    else:
                        if os.path.samestat(current, alias):
                            logical = previous or logical_root.joinpath(*parts)
                            retain_pattern_alias(pattern_recovery, parent, name, before, logical, alias=new_name)
                            raise PatternAliasRemoved(logical, current.st_size)
            if isinstance(parent, Path):
                from windows_files import rename_open_file

                with open_file(parent, name, before, exclusive_writer=True, delete=True) as entry:
                    if cross_volume:
                        from libraries import publish_delivery_stage, remove_delivery_stage, stage_delivery_from_reader
                        from windows_files import remove_open_file, update_file_time

                        def preserve_stage_dates(record):
                            stage_path = child_path(target, record["stage"])
                            if dates["created_ns"] is not None:
                                update_file_time(stage_path, dates["created_ns"], creation=True)
                            if dates["modified_ns"] is not None:
                                update_file_time(stage_path, dates["modified_ns"])

                        stage = stage_delivery_from_reader(target, entry, new_name, preserve_stage_dates)
                        try:
                            if signature(os.fstat(entry.fileno())) != before:
                                raise ValueError("Source changed during cross-volume rename")
                            publish_delivery_stage(target, stage, replace=True)
                            remove_open_file(entry.fileno())
                        finally:
                            remove_delivery_stage(target, stage)
                    else:
                        rename_open_file(entry.fileno(), child_path(target, new_name),
                                         replace=not case_only or new_name in names)
            else:
                from native_move import move

                return move(parent, name, before, target, new_name, dates, None)
        return signature(current_file_stat(target, new_name))


def working_file_source(workspace, target):
    path = Path(target)
    if path.is_absolute() and path.is_relative_to(workspace):
        return workspace, relative_parts(path.relative_to(workspace).as_posix())
    return sidecar_destination(workspace, target)


def script_directory_path(workspace, temp, target):
    if not isinstance(target, str) or not target or any(c in target for c in "\x00\r\n"):
        raise ValueError("Invalid directory")
    path = Path(target)
    if path.is_absolute():
        if path.is_relative_to(workspace):
            relative = path.relative_to(workspace)
            return workspace, relative_parts(relative.as_posix()) if relative.parts else ()
        return source_folder_mapping(target)
    base = temp.relative_to(workspace)
    return workspace, (*base.parts, *relative_parts(target, allow_backslash=os.name == "nt"))


def script_directory_size(workspace, temp, target):
    from folder_input import inventory_and_size
    from library_inputs import parent_directory

    try:
        root, parts = script_directory_path(workspace, temp, target)
        with parent_directory(root, parts) as folder:
            return inventory_and_size(folder)[1]
    except (OSError, ValueError):
        return 0


def script_create_directory(workspace, temp, target):
    from library_inputs import open_child, parent_directory

    try:
        root, parts = script_directory_path(workspace, temp, target)
        with parent_directory(root) as directory, ExitStack() as stack:
            for part in parts:
                directory = open_child(directory, part, stack, create=True)
        return True
    except (OSError, ValueError):
        return False


def script_copy_file(workspace, source, target_root, target_parts, *, create=False):
    from libraries import publish_delivery_stage, remove_delivery_stage, stage_delivery_from_reader
    from library_inputs import open_child, open_file, parent_directory, stat_child

    root, parts = working_file_source(workspace, str(source))
    if not parts or not target_parts:
        raise ValueError("Expected a regular file")
    name = target_parts[-1]
    with ExitStack() as scope:
        parent = scope.enter_context(parent_directory(root, parts[:-1]))
        reader = scope.enter_context(open_file(parent, parts[-1]))
        source_info = os.fstat(reader.fileno())
        folder = scope.enter_context(parent_directory(target_root))
        for subdirectory in target_parts[:-1]:
            folder = open_child(folder, subdirectory, scope, create=create)
        try:
            existing = stat_child(folder, name)
        except FileNotFoundError:
            existing = None
        if existing is None or not os.path.samestat(source_info, existing):
            record = stage_delivery_from_reader(folder, reader, name, lambda record: None)
            try:
                if signature(os.fstat(reader.fileno())) != signature(source_info):
                    raise ValueError("Source changed during copy")
                publish_delivery_stage(folder, record, replace=True)
            finally:
                remove_delivery_stage(folder, record)
    return str(target_root.joinpath(*target_parts))


def script_copy_to_temp(workspace, temp, source, name):
    if not leaf(name):
        raise ValueError("Invalid working filename")
    return script_copy_file(workspace, source, temp, (name,))


def script_move_scratch_file(workspace, temp, source, destination, *, cwd=None):
    from library_inputs import child_path, current_file_stat, directory_stat, open_child, open_file, parent_directory

    owned = (temp,) if cwd is None else (temp, cwd)
    source = Path(source)
    source_root = next((root for root in owned if source.is_relative_to(root)), None)
    if source_root is None:
        raise ValueError("Expected a working file in the runner temporary directory")
    source_parts = relative_parts(source.relative_to(source_root).as_posix())
    root, target_parts = script_directory_path(workspace, temp, destination)
    if not target_parts or not leaf(target_parts[-1]):
        raise ValueError("Invalid destination filename")
    resolved_target = Path(root).joinpath(*target_parts)
    if resolved_target.is_relative_to(workspace) and not any(resolved_target.is_relative_to(root) for root in owned):
        raise ValueError("The destination must be in the runner temporary directory")
    name, target_name = source_parts[-1], target_parts[-1]
    with parent_directory(source_root, source_parts[:-1]) as parent, parent_directory(root) as target, ExitStack() as stack:
        observed = current_file_stat(parent, name)
        if not stat.S_ISREG(observed.st_mode):
            raise ValueError("The current working file is unavailable")
        expected = signature(observed)
        for part in target_parts[:-1]:
            target = open_child(target, part, stack, create=True)
        if name == target_name and os.path.samestat(directory_stat(parent), directory_stat(target)):
            return
        if isinstance(parent, Path):
            from windows_files import rename_open_file

            with open_file(parent, name, expected, exclusive_writer=True, delete=True) as reader:
                rename_open_file(reader.fileno(), child_path(target, target_name), replace=True)
        else:
            dates = {"modified_ns": observed.st_mtime_ns,
                     "created_ns": creation_ns(observed, (parent, name))}
            move_published(parent, name, expected, target, target_name, dates, None)


def script_working_file_size(workspace, target):
    from library_inputs import open_file, parent_directory

    directory, parts = working_file_source(workspace, target)
    try:
        with parent_directory(directory, parts[:-1]) as parent, open_file(parent, parts[-1]) as reader:
            return os.fstat(reader.fileno()).st_size
    except FileNotFoundError:
        return None


class FileOperation:
    """Something an element does to the working file: ``run(src, dst, name)`` writes the result and returns its name."""


class SelectWorkingFile:
    def __init__(self, target, keep_previous, catch_error, *, capture_source=False, workspace=None):
        self.target = target
        self.keep_previous = keep_previous
        self.catch_error = catch_error
        self.failure = None
        self.capture_source = capture_source
        self.source = None
        self.workspace = workspace

    def run(self,src,dst,name):
        import library_inputs

        workspace = (self.workspace or Path(src).parent).resolve()
        root, parts = working_file_source(workspace, self.target)
        with library_inputs.parent_directory(root, parts[:-1]) as parent:
            with library_inputs.open_file(parent, parts[-1]) as reader, Path(dst).open("xb") as out:
                selected = os.fstat(reader.fileno())
                before = signature(selected)
                file_clone.copy(reader, out)
                if signature(os.fstat(reader.fileno())) != before:
                    raise ValueError("Selected file changed during copy")
                if self.capture_source:
                    self.source = provenance(root, "/".join(parts), selected, with_siblings=False)
                folder_stat = library_inputs.directory_stat(parent)
                self.file_dates = (creation_ns(selected, reader.fileno()), selected.st_mtime_ns)
                self.folder_dates = (creation_ns(folder_stat, parent), folder_stat.st_mtime_ns)
        self.output_path = Path(dst)
        return parts[-1]


class EditedScriptInput:
    def __init__(self, reader, expected):
        self.reader = reader
        self.expected = expected

    def run(self, src, dst, name):
        observed = os.fstat(self.reader.fileno())
        if signature(observed) != self.expected:
            raise ValueError("The script working source changed before output capture")
        self.reader.seek(0)
        with Path(dst).open("xb") as output:
            file_clone.copy(self.reader, output)
            if output.tell() != observed.st_size or signature(os.fstat(self.reader.fileno())) != self.expected:
                raise ValueError("The script working source changed during output capture")
        self.output_path = Path(dst)
        return name


class ScriptWorkingFile(SelectWorkingFile):
    previous_may_be_missing = True

    def run(self, src, dst, name):
        if os.name == "nt":
            workspace = (self.workspace or Path(src).parent).resolve()
            target = Path(self.target)
            if not target.is_absolute() or not target.is_relative_to(workspace):
                raise ValueError("Script working file must be inside the Windows job directory")
            if ".." in target.relative_to(workspace).parts:
                raise ValueError("Expected a regular script working file")
        return super().run(src, dst, name)


def date_compare(model, variables, working, original_time=None, *, folder=False,
                 selected_name=None, selected_time=None):
    from datetime import datetime,timezone
    from native_media import NativeMediaFailure

    target = expand(model.get("path" if folder else "file_name") or "",variables)
    if selected_time is not None and (not target or target in (selected_name, str(working))):
        stamp = selected_time
    elif original_time is not None and (not target or target==variables.get("file.original_name")):
        stamp = original_time
    else:
        path = Path(target) if target else Path(working)
        missing = f"Directory '{path}' does not exist" if folder else "File does not exist"
        try:
            if not target or path == Path(working):
                date_path = path.parent if folder and path.is_file() else path
                st = date_path.stat()
                if not (stat.S_ISDIR(st.st_mode) if folder else stat.S_ISREG(st.st_mode)):
                    raise NativeMediaFailure(missing)
                created = creation_ns(st, date_path) if not model.get("date") else None
            else:
                root, parts = mapping(target) if path.is_absolute() else (Path(working).parent, relative_parts(target))
                with predicate_stat(root, parts) as (st, mode, parent, name):
                    if folder and (mode is None or stat.S_ISREG(mode)):
                        st = os.fstat(parent)
                        mode, name = st.st_mode, None
                    if mode is not None and not (stat.S_ISDIR(mode) if folder else stat.S_ISREG(mode)):
                        raise NativeMediaFailure(missing)
                    created = creation_ns(st, (parent, name) if name else parent) if not model.get("date") else None
        except (FileNotFoundError, NotADirectoryError) as exc:
            raise NativeMediaFailure(missing) from exc
        stamp = st.st_mtime_ns if model.get("date") else created
        if stamp is None:
            stamp = min(st.st_mtime_ns,st.st_ctime_ns)
    comp = model.get("date_comparision")
    if comp is None:
        raise NativeMediaFailure("Comparison is null")
    mode = comp.get("Comparison",0)
    first,second = comp.get("Value1",0),comp.get("Value2",0)
    if mode==1:
        return 1
    if mode in (32,64):
        raw = comp.get("DateValue") or "0001-01-01"
        date = datetime.fromisoformat(raw)
        delta = (date if date.tzinfo else date.replace(tzinfo=timezone.utc)) - datetime(1970,1,1,tzinfo=timezone.utc)
        digits = re.search(r"\d{2}:\d{2}:\d{2}\.(\d+)",raw)
        fraction = int(digits[1][:7].ljust(7,"0")) if digits else 0
        limit = (delta.days*86400+delta.seconds)*10_000_000+fraction
    else:
        limit = time.time_ns()//100-first*600_000_000
    if mode in (2,32):
        matched = stamp//100>limit
    elif mode in (4,64):
        matched = stamp//100<=limit
    else:
        now = time.time_ns()//100
        newest, oldest = now-min(first,second)*600_000_000, now-max(first,second)*600_000_000
        between = oldest<=stamp//100<=newest
        matched = between if mode==8 else not between
    return 1 if matched else 2


def touch(target,working):
    if not target:
        target = str(working)
    path = Path(target)
    if path == Path(working) or not path.is_absolute():
        root = Path(working).parent
        parts = [path.name] if path.is_absolute() else relative_parts(target)
    else:
        root,parts = mapping(target)
    with directory_fd(root) as base, ExitStack() as stack:
        fd = base
        prior = None
        created = False
        if parts:
            parent = descend(base,parts[:-1],stack)[-1]
            try:
                prior = os.stat(parts[-1],dir_fd=parent,follow_symlinks=False)
                fd = os.open(parts[-1],READ,dir_fd=parent)
            except FileNotFoundError:
                fd = os.open(parts[-1],os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW,0o600,dir_fd=parent)
                created = True
            stack.callback(os.close,fd)
        st = os.fstat(fd)
        if not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)):
            raise ValueError("Expected a file or folder")
        if prior and not os.path.samestat(prior,st):
            raise ValueError("Touch target changed while opening")
        os.utime(fd,ns=((prior or st).st_atime_ns,time.time_ns()))
        if created:
            agent_workspace.apply(fd)


def is_guid_filename(stem):
    value=stem.strip()
    if re.fullmatch(r"[0-9a-fA-F]{32}",value):
        return True
    if value.startswith("{") and "," in value:
        # Guid X format permits whitespace and short hexadecimal components.
        compact="".join(value.split())
        number=r"0[xX]([0-9a-fA-F]+)"
        pattern=r"\{"+",".join([number]*3)+r",\{"+",".join([number]*8)+r"\}\}"
        match=re.fullmatch(pattern,compact)
        return bool(match and all(int(token,16)<1<<bits for token,bits in
                                  zip(match.groups(),(32,16,16,8,8,8,8,8,8,8,8))))
    if (value.startswith("{") and value.endswith("}")) or (value.startswith("(") and value.endswith(")")):
        value=value[1:-1]
    return bool(re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}",value))


def set_filedrop_dates(path, dates, on_warning=None):
    if os.name == "nt":
        from windows_files import update_file_time

        if dates.get("modified_ns") is not None:
            update_file_time(path, dates["modified_ns"])
        if dates.get("created_ns") is not None:
            update_file_time(path, dates["created_ns"], creation=True)
    else:
        with path.open("rb") as source:
            preserve_dates(source.fileno(), dates, on_warning)


def publish_filedrop_file(source, destination, name, on_warning=None):
    descriptor = source.fileno()
    info = os.fstat(descriptor)
    dates = {"created_ns": creation_ns(info, descriptor), "modified_ns": info.st_mtime_ns}
    if isinstance(destination, Path):
        from libraries import publish_delivery_stage, remove_delivery_stage, stage_delivery_from_reader
        from library_inputs import child_path

        def preserve_stage(record):
            set_filedrop_dates(child_path(destination, record["stage"]), dates, on_warning)
            if signature(os.fstat(descriptor)) != signature(info):
                raise ValueError("Working file changed during delivery")

        receipt = stage_delivery_from_reader(destination, source, name, preserve_stage)
        try:
            publish_delivery_stage(destination, receipt, replace=True)
        finally:
            remove_delivery_stage(destination, receipt)
    else:
        publish(source, destination, name, dates, on_warning, overwrite=True)


def move_to_user_folder(folder,working,name,library_name,log,bound=None,upload=None):
    from library_inputs import open_child, parent_directory

    if not isinstance(folder,str) or not folder.strip():
        raise ValueError("No user output directory in variables")
    filename=Path(name).name
    if is_guid_filename(Path(filename).stem):
        filename=Path(library_name).stem+Path(filename).suffix
    if not leaf(filename):
        raise ValueError("Invalid output filename")
    destination=Path(folder)/filename
    if log:
        log("Info: Full Output Path: "+str(destination))
    if bound and folder==bound[0]:
        root=bound[1]
        parts=Path(folder).relative_to(root).parts
    else:
        root,parts=mapping(folder)
    with parent_directory(root) as parent, ExitStack() as stack:
        for component in parts:
            parent = open_child(parent, component, stack, create=True)
        with Path(working).open("rb") as source:
            if upload:
                upload.consume(parent, filename, source)
            else:
                publish_filedrop_file(source, parent, filename, log)
    return destination


def write_text(model, variables, working, *, workspace=None, transferred_input=False):
    target = expand(model.get("file") or "",variables)
    if not target.strip():
        raise ValueError("No file set")
    template = model.get("text") or ""
    if target.lower().endswith(".csv"):
        fields = [expand(part,variables) for part in re.split("[;,]",template) if part]
        line = ",".join('"'+value.replace('"','""')+'"' for value in (fields or [working]))
    else:
        line = expand(template,variables) or working
    content = (line + os.linesep).encode("utf-8")
    if os.name == "nt":
        from library_inputs import child_path, parent_directory
        from windows_files import open_regular

        if workspace is None or transferred_input and windows_runner_path_uses_remote_service(target, workspace):
            root, parts = source_folder_mapping(target)
        else:
            root, parts = working_file_source(workspace, target)
        if not parts:
            raise ValueError("Expected a text filename")
        with parent_directory(root, parts[:-1]) as parent:
            fd = open_regular(child_path(parent, parts[-1]), append=True)
            with os.fdopen(fd, "wb") as output:
                output.write(content)
        return

    import fcntl

    root,parts = mapping(target)
    if not parts:
        raise ValueError("Expected a text filename")
    with directory_fd(root) as fd, ExitStack() as stack:
        parent = descend(fd,parts[:-1],stack)[-1]
        flags = os.O_WRONLY|os.O_CREAT|os.O_APPEND|os.O_NOFOLLOW|os.O_NONBLOCK
        with os.fdopen(os.open(parts[-1],flags,0o600,dir_fd=parent),"ab") as output:
            if not stat.S_ISREG(os.fstat(output.fileno()).st_mode):
                raise ValueError("Expected a regular file")
            fcntl.flock(output,fcntl.LOCK_EX)
            output.write(content)
            output.flush()
            agent_workspace.apply(output.fileno())


def transfer_additional(patterns,variables,folder,candidates,dest,stem,excluded,on_warning,*,copy):
    if os.path.samestat(os.fstat(folder),os.fstat(dest)):
        return
    for pattern in patterns:
        mask = expand(pattern,variables)
        if re.fullmatch(r"\.[a-zA-Z0-9]+",pattern):
            mask = "*"+mask
        require_stem = re.search(r"\*\.[a-zA-Z0-9]+$",mask)
        for entry in list(candidates):
            if entry in excluded or not leaf(entry) or not fnmatch.fnmatchcase(entry,mask):
                continue
            if require_stem and not entry.lower().startswith(stem.lower()):
                continue
            stamp = candidates.pop(entry)
            try:
                with checked_file(folder,entry,stamp) as reader:
                    observed = signature(os.fstat(reader.fileno()))
                    publish(reader,dest,entry,overwrite=True)
                    if not copy:
                        remove_verified(folder,entry,observed)
            except (OSError,ValueError) as exc:
                if on_warning:
                    on_warning(f"Could not {'copy' if copy else 'move'} additional file {entry}: {exc}")


def record_restored_replacement(source, changes, save=None):
    filename = relative_parts(source["relative"])[-1]
    entries = {name: [before, after] for local, name, before, after in changes
               if local and (name == filename or source.get("siblings", {}).get(name) in (before, after))}
    if entries and save:
        save(entries)
    for name, (_, stamp) in entries.items():
        if name == filename:
            source["signature"] = stamp
        else:
            source["siblings"][name] = stamp


def recover_watched_replacement(source, job, save=None, on_committed=None):
    from native_move import entry_info, replacement_directory, resume_replacement

    if os.name == "nt" or not source or source.get("input_type") == "folder" or source.get("folder_root_link"):
        return
    try:
        local, prefix = mapping(source["root"])
    except ValueError:
        return
    parts = relative_parts(source["relative"])
    with ExitStack() as stack:
        try:
            base = stack.enter_context(directory_fd(local))
            library = descend(base, prefix, stack)[-1]
            folders = descend(library, parts[:-1], stack)
        except OSError:
            return  # Other source effects can have retired this directory.
        parent = folders[-1]
        if entry_info(parent, replacement_directory(parts[-1])) is None:
            return
        if [identity(os.fstat(folder)) for folder in folders] != source["directories"]:
            raise ValueError("Replacement journal is outside the queued source directory")

        def restored(part, changes):
            callback = (lambda entries: save(part, entries)) if save else None
            record_restored_replacement(source, changes, callback)

        if resume_replacement(parent, parts[-1], source["signature"], job, restored, on_committed,
                              logical=Path(source["root"], *parts[:-1])):
            if on_committed:
                return True
            raise ValueError("A previous Replace Original already installed its result before interruption")


def mapped_delete(selected, workspace, variables, source):
    """Remove a named entry in the workspace or under an operator mapping."""
    import library_inputs
    import recycle_bin

    windows = os.name == "nt"
    if windows:
        from windows_files import extended_path, remove_directory, remove_open_file

    resolve_mapping = windows_output_mapping if windows else mapping
    local_path_type = PureWindowsPath if windows else PurePosixPath
    source_path = None
    if isinstance(source, dict) and source.get("root") and source.get("relative"):
        source_path = agent_mapping_path(source["root"]).joinpath(*relative_parts(source["relative"]))
    if is_mapping_path(selected):
        logical = agent_mapping_path(selected)
    else:
        base = source_path.parent if source_path else workspace
        logical = base.joinpath(*relative_parts(selected.replace(chr(92), "/")))
    in_workspace = isinstance(logical, local_path_type) and logical.is_relative_to(workspace)
    if in_workspace:
        root, parts = workspace, logical.relative_to(workspace).parts
    else:
        root, parts = resolve_mapping(str(logical))
    if not parts:
        raise ValueError("Delete cannot remove a mapped root")
    target = root.joinpath(*parts)
    if workspace.is_relative_to(target) or target == workspace / "input":
        raise ValueError("Delete cannot remove the queued input snapshot")

    local_source = None
    if source_path:
        try:
            source_root, source_parts = resolve_mapping(str(source_path))
            local_source = source_root.joinpath(*source_parts)
        except ValueError:
            if isinstance(source_path, local_path_type):
                local_source = Path(source_path)
    original = local_source == target
    contains_source = local_source is not None and local_source.is_relative_to(target)
    expected = source.get("signature") if original else None
    if local_source and target.parent == local_source.parent and not original and "siblings" in source:
        siblings = source["siblings"]
        expected = siblings.get(logical.name)
        if expected is None and isinstance(logical, PureWindowsPath):
            expected = next((stamp for item, stamp in siblings.items()
                             if item.casefold() == logical.name.casefold()), None)

    try:
        with library_inputs.parent_directory(root, parts[:-1]) as parent:
            if expected and source.get("directories") and (
                    identity(library_inputs.directory_stat(parent)) != source["directories"][-1]):
                raise ValueError("Source directory changed since enqueue")
            if windows:
                path = library_inputs.child_path(parent, parts[-1])
                info = os.lstat(extended_path(path))
                if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    raise ValueError("Delete cannot follow a reparse point")
            else:
                path = target
                info = library_inputs.stat_child(parent, parts[-1])
            if contains_source and variables.get(REMOVED):
                raise ValueError("A new entry occupies the removed source path")
            if stat.S_ISDIR(info.st_mode):
                if expected is not None and signature(info) != expected:
                    raise ValueError("Source identity changed since enqueue")
                if original and source.get("input_type") == "folder":
                    import folder_input

                    with library_inputs.parent_directory(path) as directory:
                        if folder_input.inventory(directory) != source["entries"]:
                            raise ValueError("Source folder contents changed since enqueue")
                if contains_source and not original:
                    original_parent = local_source.parent.relative_to(target)
                    directories = source.get("directories") or []
                    if len(directories) > len(original_parent.parts) and (
                            identity(info) != directories[-1 - len(original_parent.parts)]):
                        raise ValueError("Containing directory changed since enqueue")
                    try:
                        with library_inputs.parent_directory(path, original_parent.parts) as recorded_parent:
                            current = (library_inputs.stat_child if source.get("input_type") == "folder"
                                       else library_inputs.current_file_stat)
                            if signature(current(recorded_parent, local_source.name)) != source["signature"]:
                                raise ValueError("Source identity changed since enqueue")
                    except FileNotFoundError:
                        pass
                if not in_workspace and recycle_bin.keep_folder(parent, parts[-1], logical, "Deleted"):
                    pass
                elif windows:
                    remove_directory(path, recursive=True)
                else:
                    shutil.rmtree(parts[-1], dir_fd=parent)
            elif windows:
                with library_inputs.open_file(parent, parts[-1], expected, delete=True) as opened:
                    if in_workspace:
                        remove_open_file(opened.fileno())
                    else:
                        recycle_bin.discard_open(opened, logical, "Deleted")
            else:
                remove_verified(parent, parts[-1], expected or signature(info), logical=None if in_workspace else logical)
    except FileNotFoundError:
        if os.path.lexists(extended_path(target) if windows else target):
            raise
    if contains_source:
        variables[REMOVED] = True
        if not original:
            variables[REMOVED_CONTAINER] = True
    return 1


def verified_source_directories(library, components, identities, stack):
    from library_inputs import directory_stat, open_child

    folders = [library]
    if identity(directory_stat(library)) != identities[0]:
        raise ValueError("Library directory changed since enqueue")
    for index, name in enumerate(components, 1):
        folders.append(open_child(folders[-1], name, stack))
        if identity(directory_stat(folders[-1])) != identities[index]:
            raise ValueError("Library directory changed since enqueue")
    return folders


def open_original_stream(stack, provenance, *, use_mapping=True):
    """Open a regular file under the recorded original or operator-mapped directories."""
    import library_inputs

    try:
        relative = relative_parts(provenance["relative"])
        root = Path(provenance["root"])
        mapped = None
        if use_mapping:
            try:
                logical = agent_mapping_path(provenance["root"]).joinpath(*relative)
                mapped = source_folder_mapping(str(logical))
            except ValueError:
                pass
        if mapped is None:
            if not root.is_absolute():
                return None
            location = root.joinpath(*relative)
            directories = provenance.get("directories") or ()
            if len(directories) != len(relative):
                return None
            parent = stack.enter_context(library_inputs.parent_directory(root))
            parent = verified_source_directories(parent, relative[:-1], directories, stack)[-1]
        else:
            local_root, suffix = mapped
            location = local_root.joinpath(*suffix)
            parent = stack.enter_context(library_inputs.parent_directory(location.parent))
        reader = stack.enter_context(library_inputs.open_file(parent, location.name))
        return location, parent, reader
    except (OSError, ValueError):
        return None


def open_original_source(stack, provenance, *, use_mapping=True):
    if opened := open_original_stream(stack, provenance, use_mapping=use_mapping):
        location, parent, reader = opened
        return location, parent, location.name, os.fstat(reader.fileno())
    return None


def copy_original_snapshot(reader, output, initial):
    """Stage one stable generation of an already verified source."""
    shutil.copyfileobj(reader, output, 1024 * 1024)
    if output.tell() != initial.st_size or signature(os.fstat(reader.fileno())) != signature(initial):
        raise ValueError("Original file changed while preparing the input")


def original_snapshot_times(reader, info):
    return {"created_ns": creation_ns(info, reader.fileno()), "modified_ns": info.st_mtime_ns, "mode": info.st_mode}


def same_source_folder_members(current, queued):
    for name, stamp in current.items():
        saved = queued.get(name)
        if saved is None:
            return False
        if name.endswith("/"):
            if stamp.split(":", 2)[:2] != saved.split(":", 2)[:2]:
                return False
        elif stamp != saved:
            return False
    return True


def delete_source_folder_tree(model, source, variables, recovery):
    from folder_input import entry_info, removal_inventory, retire_folder
    from library_inputs import directory_stat, open_child, parent_directory
    from source_recovery import holding_name

    if not isinstance(source, dict) or not all(key in source for key in ("root", "relative", "signature")):
        raise ValueError("Verified library enqueue provenance is required for source folder cleanup")
    parts = relative_parts(source["relative"])
    is_folder = source.get("input_type") == "folder"
    depth = source_folder_tree_depth(model, parts, is_folder)
    if not depth:
        return 2
    queued = source.get("source_folder_trees", {}).get(str(depth))
    if queued is None:
        raise ValueError("No queued snapshot was recorded for the selected source folder")
    local, prefix = source_folder_mapping(source["root"])
    name = parts[depth - 1]
    with parent_directory(local, prefix) as library, ExitStack() as stack:
        parent = verified_source_directories(library, parts[:depth-1], source["directories"], stack)[-1]

        def store(progress):
            return recovery({"source": source["signature"], "destination": None, "installed": None,
                             "delete": True, "consumed": None, "prune": progress})["effect"]

        effect = recovery()["effect"] if recovery else None
        progress = effect["prune"] if effect else None
        if progress is None:
            try:
                with ExitStack() as inspection:
                    folder = open_child(parent, name, inspection)
                    info = directory_stat(folder)
                    if identity(info) != source["directories"][depth]:
                        raise ValueError("Source folder identity changed since enqueue")
                    entries = removal_inventory(folder)
                    if (not same_source_folder_members(entries, queued["entries"])
                            or signature(directory_stat(folder)) != signature(info)):
                        raise ValueError("Source folder contents changed since enqueue")
            except FileNotFoundError:
                return 2
            progress = {"depth": depth, "signature": signature(info), "entries": entries,
                        "complete": False, "skipped": False, "tree": True}
            if junctions := [name for name in queued.get("junctions", []) if name in entries]:
                progress["junctions"] = junctions
            if recovery:
                effect = store(progress)
        if effect:
            token = f"{effect['token']}:{depth}"
        else:
            token = json.dumps((source["root"], source["relative"], source["signature"], depth))

        def finish(retired=True, *, retained=False):
            nonlocal progress
            progress = {**progress, "complete": True, "skipped": not retired}
            if retained:
                progress["retained"] = True
            if recovery:
                store(progress)

        if not progress["complete"] or entry_info(parent, holding_name(token, "folder")) is not None:
            retire_folder(parent, name, progress, token, completed=progress["complete"],
                          finish=finish, reject_replacement=True, logical=Path(source["root"], *parts[:depth]))
        if progress.get("retained"):
            retained_source_result(variables, source, progress, parent / name)
            return 2
    variables[REMOVED] = True
    variables[REMOVED_CONTAINER] = True
    return 1


def evaluate(kind,model,working,original,name,variables,source,original_working=None,on_name=None,on_warning=None,on_location=None,*,recovery=None,
             selected_source=None, replacement_rollback=None, replacement_job=None, replacement_part="",
             deferred_source=None):
    if not supports(kind,model):
        raise ValueError("Native file settings require explicit path mappings and supported options")
    if kind in MISSING_DESTINATION_REASONS:
        destination_path = expand(model.get("destination_path") or "", variables)
        if not destination_path.strip():
            raise MissingTransferDestination(kind)
    if source and source.get("folder_root_link") and kind in (DELETE_ORIGINAL, DELETE):
        from folder_input import linked_root_blocked, remove_linked_root

        if kind == DELETE and model.get("if_empty") and (not recovery or not recovery()["effect"]):
            top_only = model.get("top_most_only", False)
            patterns = source_folder_patterns(model.get("include_patterns") or [], top_only)
            if linked_root_blocked(source, patterns, top_only):
                return 2
        remove_linked_root(source, recovery)
        variables[REMOVED] = True
        variables[REMOVED_CONTAINER] = True
        return 1
    if kind == DELETE and not model.get("if_empty"):
        return delete_source_folder_tree(model, source, variables, recovery)
    if os.name == "nt" and kind == DELETE_ORIGINAL:
        if not isinstance(source, dict) or not all(source.get(key) for key in ("root", "relative", "signature")):
            raise ValueError("Verified enqueue provenance is required to delete the original")
        selected = agent_mapping_path(source["root"]).joinpath(*relative_parts(source["relative"]))
        return mapped_delete(str(selected), Path(original).parent, variables, source)
    folder_prune = kind == DELETE and isinstance(source, dict) and source.get("input_type") == "folder"
    recorded_source = (isinstance(source, dict) and all(
        field in source for field in ("root", "relative", "signature", "directories"))
        and (folder_prune or "siblings" in source))
    if kind == DELETE_PATH:
        selected = expand(model["file_name"], variables)
        if os.name == "nt":
            return mapped_delete(selected, Path(original).parent, variables, source)
        selected = selected.strip().replace(chr(92), "/")
        if not selected:
            raise ValueError("Delete path resolved to an empty filename")
        target = Path(selected)
        if target.is_absolute():
            absolute(selected)
        else:
            relative_parts(selected)
        original_path = Path(source["root"], *relative_parts(source["relative"])) if recorded_source else None
        if original_path and not target.is_absolute():
            target = original_path.parent / target
        if original_path is None or target.parent != original_path.parent or (
                target != original_path and target.name not in source["siblings"]):
            return mapped_delete(selected, Path(original).parent, variables, source)
        if not leaf(target.name):
            raise ValueError("Invalid delete filename")
        if target == original_path:
            kind = DELETE_ORIGINAL
        else:
            sibling = target.name
    if not recorded_source:
        raise ValueError("Verified library enqueue provenance is required for native file operations")
    parts=relative_parts(source["relative"])
    original_library_path = Path(source["root"], *parts)
    if len(source["directories"]) != len(parts) + int(folder_prune):
        raise ValueError("Incomplete library directory provenance")
    if kind == DELETE and (recovery or folder_prune or os.name == "nt"):
        from library_inputs import parent_directory

        if recovery is None:
            receipt = None

            def recovery(plan=None):
                nonlocal receipt
                if plan is not None:
                    token = receipt["token"] if receipt else uuid.uuid4().hex
                    receipt = {**plan, "token": token}
                return {"effect": receipt}

        local, prefix = source_folder_mapping(source["root"])
        with parent_directory(local, prefix) as library:
            return recoverable_prune(library, model, source, parts, variables, recovery)
    source_record = source
    local, prefix=mapping(source["root"])
    with directory_fd(local) as base, ExitStack() as stack:
        lib=descend(base,prefix,stack)[-1]
        checkpoint = recovery() if recovery and kind in (MOVE, DELETE_ORIGINAL) else None
        effect = checkpoint["effect"] if checkpoint and checkpoint["removal_prepared"] else None
        filename = parts[-1]
        try:
            folders = verified_source_directories(lib, parts[:-1], source["directories"], stack)
            parent = folders[-1]
        except FileNotFoundError:
            if not (effect and checkpoint.get("prune_started")):
                raise
            parent = None  # The later cleanup can retire the directory used by this earlier node.
        if kind == DELETE_PATH:
            from native_move import entry_info
            from source_recovery import holding_name, retire_original

            expected = source["siblings"][sibling]
            token = json.dumps((source["root"], source["relative"], source["signature"], sibling, expected),
                               ensure_ascii=True, separators=(",", ":"))
            if entry_info(parent, sibling) is not None or entry_info(parent, holding_name(token, "original")) is not None:
                retire_original(parent, sibling, expected, token, original_path.parent / sibling)
            return 1
        if parent is None:
            if kind == DELETE_ORIGINAL:
                variables[REMOVED] = True
                return 1
        elif variables.get(REMOVED):
            try:
                os.stat(filename,dir_fd=parent,follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise ValueError("A new file occupies the original source path")
        elif kind == DELETE_ORIGINAL:
            if recovery is not None:
                from source_recovery import retire_original

                if effect is None:
                    try:
                        with checked_file(parent,filename,source["signature"]):
                            effect = recovery(dict(source=source["signature"], destination=None,
                                                   installed=None, delete=True, consumed=None))["effect"]
                    except FileNotFoundError:
                        pass
                if effect:
                    retire_original(parent,filename,source["signature"],effect["token"],original_library_path)
            else:
                try:
                    remove_verified(parent,filename,source["signature"],logical=original_library_path)
                except FileNotFoundError:
                    try:
                        os.stat(filename,dir_fd=parent,follow_symlinks=False)
                    except FileNotFoundError:
                        pass
                    else:
                        raise
            variables[REMOVED] = True
        else:
            if kind == COPY and deferred_source:
                explicit = expand(model.get("input_file") or "", variables)
                if not explicit or Path(explicit) in (Path(working), Path(deferred_source)):
                    current = os.stat(filename, dir_fd=parent, follow_symlinks=False)
                    if not stat.S_ISREG(current.st_mode) or signature(current) != source["signature"]:
                        raise ValueError("Source identity changed since enqueue")
                    raise UnreadableCopySource(deferred_source)
            try:
                pinned = stack.enter_context(checked_file(parent,filename,source["signature"]))
            except FileNotFoundError:
                if not (kind == MOVE and effect and checkpoint["removal_prepared"]):
                    raise
            else:
                if model.get("preserve_original_dates") and "modified_ns" not in source:
                    st = os.fstat(pinned.fileno())
                    source = {**source,"modified_ns":st.st_mtime_ns,"created_ns":creation_ns(st,pinned.fileno())}
        if kind == DELETE_ORIGINAL:
            return 1
        if kind == REPLACE_ORIGINAL:
            if variables.get(REMOVED):
                raise ValueError("Original file was already removed")
            target = Path(filename).stem + Path(name).suffix
            if not leaf(target):
                raise ValueError("Invalid replacement filename")
            logical = Path(source["root"]).joinpath(*parts[:-1], target)
            if Path(working)==Path(original) and target==filename:
                variables[PUBLISHED_WORKING] = (Path(working), logical, source["signature"])
                return 1
            consume = None
            expected_target = source.get("siblings", {}).get(target)
            selected_destination = False
            if selected_source:
                selected_parts = relative_parts(selected_source["relative"])
                selected_root = stack.enter_context(directory_fd(Path(selected_source["root"])))
                selected_parent = verified_source_directories(
                    selected_root, selected_parts[:-1], selected_source["directories"], stack)[-1]
                selected_name = selected_parts[-1]
                expected = selected_source["signature"]
                same_parent = os.path.samestat(os.fstat(parent), os.fstat(selected_parent))
                selected_destination = same_parent and selected_name == target and target != filename
                if selected_destination:
                    expected_target = expected
                elif not same_parent or selected_name not in (filename, target):
                    stack.enter_context(checked_file(selected_parent, selected_name, expected))
                    consume = selected_parent, selected_name, expected
            entries = []
            if target != filename:
                try:
                    destination = os.stat(target, dir_fd=parent, follow_symlinks=False)
                except FileNotFoundError:
                    if selected_destination:
                        raise
                else:
                    if not stat.S_ISREG(destination.st_mode) or signature(destination) != expected_target:
                        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST))
                    entries.append((parent, target, expected_target))
            entries.append((parent, filename, source["signature"]))
            if consume:
                entries.append(consume)

            def remember_restored(changes):
                record_restored_replacement(source_record, changes, replacement_rollback)
                if selected_source:
                    for local, leaf_name, before, after in changes:
                        if (leaf_name == selected_name and selected_source["signature"] == before
                                and (local == selected_destination or local and selected_name == filename)):
                            selected_source["signature"] = after
                            break

            with directory_fd(Path(working).parent) as job, checked_file(job,Path(working).name) as reader:
                from native_move import journaled_replace

                dates = source if model.get("preserve_original_dates") else None
                private = consume and not any(Path(selected_source["root"]).is_relative_to(mapped)
                                              for mapped in mappings().values())
                finish = None
                if private:
                    entries.pop()  # This attempt recreates its private work files when replayed.
                    finish = lambda: remove_verified(*consume)
                manifest = [{"name": leaf_name, "signature": expected,
                             "selected": None if folder == parent else
                             {key: selected_source[key] for key in ("root", "relative", "directories")}}
                            for folder, leaf_name, expected in entries]
                installed = journaled_replace(parent, filename, target, reader, manifest, dates, on_warning,
                                              replacement_job, replacement_part, lambda _, changes: remember_restored(changes),
                                              before_commit=finish, logical=original_library_path.parent)
            if target==filename:
                source_record["signature"] = installed
            else:
                variables[REMOVED]=True
            variables[PUBLISHED_WORKING] = (Path(working), logical, installed)
            if on_name:
                on_name(target)
            if on_location:
                on_location(logical)
            return 1
        if kind==DELETE:
            return prune(model,source,parts,folders,variables)
        work=Path(working)
        original=Path(original)
        explicit=expand(model.get("input_file") or "",variables)
        selected=Path(explicit) if explicit else work
        publication = variables.get(PUBLISHED_WORKING) if kind == MOVE else None
        if publication and publication[0] == work and selected == publication[1]:
            selected = work
        if selected.parent!=original.parent or not leaf(selected.name):
            raise ValueError("Input file must be a direct child of this job's working directory")
        template = model.get("destination_file") or ""
        dest_name = expand(template,variables)
        if selected != work and not template.strip():
            dest_name = selected.name
        dest_name = dest_name or filename
        if not leaf(dest_name):
            raise ValueError("Destination filename is outside its mapped folder")
        if selected == work and Path(dest_name).suffix:
            dest_name = dest_name[:dest_name.rfind(".")+1] + Path(name).suffix.lstrip(".")
            if not leaf(dest_name):
                raise ValueError("Invalid working file extension")
        workdir=stack.enter_context(directory_fd(selected.parent))
        reader=stack.enter_context(checked_file(workdir,selected.name))
        logical_folder = Path(destination_path.replace(chr(92), "/"))
        destbase,sub=mapping(str(logical_folder))
        destination_root=stack.enter_context(directory_fd(destbase))
        copy = kind == COPY
        keep_folders = model.get("copy_folder" if copy else "move_folder")
        dest_parts=(*sub,*parts[:-1]) if keep_folders else sub
        # Destination entry must never alias the original or a job workspace.
        dest_path=destbase.joinpath(*dest_parts,dest_name)
        moving_original = selected==original if original_working is None else original_working
        same_source = dest_path == local.joinpath(*prefix,*parts)
        same_file = same_source and moving_original and selected==work and not variables.get(REMOVED)
        if (same_source and not same_file) or dest_path.is_relative_to(original.parent):
            raise ValueError("Destination overlaps this job's source or working directory")
        dest=descend(destination_root,dest_parts,stack,create=True)[-1]
        logical_name = logical_folder.joinpath(*(parts[:-1] if keep_folders else ()),dest_name)
        remove_original = bool(not copy and not same_file and not variables.get(REMOVED)
                               and ((moving_original and not explicit) or model.get("delete_original")))
        published_source = None
        if publication and publication[0] == selected == work and not same_file:
            published_root,published_parts = mapping(publication[1])
            if not published_parts:
                raise ValueError("Expected a published working file")
            published_base = stack.enter_context(directory_fd(published_root))
            published_parent = descend(published_base,published_parts[:-1],stack)[-1]
            published_source = published_parent,published_parts[-1],publication[2]
        installed = None
        if effect:
            from source_recovery import replay_move

            if effect["destination"] != str(logical_name) or effect["delete"] != remove_original or selected != work:
                raise ValueError("Published move changed since its checkpoint")
            installed = replay_move(dest,dest_name,logical_name,checkpoint,reader,published_source,
                                    publication[1] if published_source else None)
        elif not same_file:
            dates = source if model.get("preserve_original_dates") else None
            if published_source:
                installed = move_published(*published_source,dest,dest_name,dates,on_warning)
            else:
                installed = publish(reader,dest,dest_name,dates,on_warning,overwrite=True)
        if selected == work and installed:
            variables[PUBLISHED_WORKING] = (work,logical_name,installed)
            if on_location:
                on_location(logical_name)
        if on_name is not None and selected == work and (installed or not copy):
            on_name(dest_name)
        # Preserve the runner's own working snapshot for subsequent nodes.
        if not copy and explicit and selected not in (work,original):
            remove_verified(workdir,selected.name,signature(os.fstat(reader.fileno())))
        patterns = model.get("additional_files")
        if patterns and not effect:
            from_library = model.get("additional_files_from_original") or (moving_original and not explicit)
            folder = parent if from_library else workdir
            if from_library:
                candidates = dict(source["siblings"])
            else:
                candidates = {entry:None for entry in os.listdir(workdir)
                              if not entry.startswith(".noctiflux-") and entry not in ("input","output")
                              and not re.fullmatch(r"step-\d+",entry)}
            transfer_additional(patterns,variables,folder,candidates,dest,Path(filename).stem,
                            {filename} if from_library else {selected.name,work.name,original.name},on_warning,copy=copy)
        if recovery and not effect and kind == MOVE and selected == work and installed:
            consumed = [str(publication[1]), publication[2]] if published_source and Path(publication[1]) != logical_name else None
            effect = recovery(dict(source=source["signature"], destination=str(logical_name),
                                   installed=installed, delete=remove_original, consumed=consumed))["effect"]
        if remove_original:
            # Moving an unchanged original is not a deletion: it is at its destination now.
            kept = None if moving_original and not explicit else original_library_path
            try:
                if parent is not None:
                    if effect:
                        from source_recovery import retire_original

                        retire_original(parent,filename,source["signature"],effect["token"],kept)
                    else:
                        remove_verified(parent,filename,source["signature"],logical=kept)
            except (ValueError,OSError) as exc:
                if on_warning:
                    on_warning(f"File delivered, original removal failed: {exc}")
                return 2
            variables[REMOVED]=True
        return 1


def move_folder(model, variables, working, log):
    source = expand(model.get("source_path") or "", variables) or working
    source_root, source_parts = mapping(source)
    if not source_parts:
        raise ValueError("Cannot move a mapped root")
    with ExitStack() as stack:
        source_fd = stack.enter_context(directory_fd(source_root))
        try:
            parent = descend(source_fd, source_parts[:-1], stack)[-1]
            info = os.stat(source_parts[-1], dir_fd=parent, follow_symlinks=False)
            if not stat.S_ISDIR(info.st_mode):
                raise NotADirectoryError(source)
        except (FileNotFoundError, NotADirectoryError):
            raise ValueError("Directory does not exists: " + source) from None
        destination = expand(model.get("destination_path") or "", variables)
        if not destination:
            raise ValueError("No destination path set")
        target = Path(destination)
        if model.get("create_subfolder"):
            log("Info: Creating sub folder: " + source_parts[-1])
            target /= source_parts[-1]
        target_root, target_parts = mapping(str(target))
        if not target_parts:
            raise ValueError("Cannot replace a mapped root")
        log("Info: Moving Directory: " + source)
        log("Info: Destination Directory: " + str(target))
        if source_root.joinpath(*source_parts) == target_root.joinpath(*target_parts):
            raise ValueError("Source and destination path must be different.")
        try:
            target_fd = stack.enter_context(directory_fd(target_root))
            target_parent = descend(target_fd, target_parts[:-1], stack)[-1]
            rename_exclusive(parent, source_parts[-1], target_parent, target_parts[-1])
        except FileExistsError:
            raise ValueError(f"Cannot create '{target}' because a file or directory with the same name already exists.") from None
        except FileNotFoundError:
            raise ValueError(f"Could not find a part of the path '{source}'.") from None
        except OSError as error:
            if error.errno == errno.EXDEV:
                copy_folder_across(source_root.joinpath(*source_parts), target_root.joinpath(*target_parts), log)
                return target if source == working else None
            if error.errno == errno.EINVAL:
                raise ValueError("Invalid argument") from None
            raise
    return target if source == working else None


def copy_folder_across(source, target, log):
    """Move a folder to another file system: copy it, then remove the source."""
    if os.path.lexists(target):
        raise ValueError(f"Cannot create '{target}' because a file or directory with the same name already exists.")
    log("Info: The destination is on another file system, copying the folder")
    try:
        shutil.copytree(source, target, symlinks=True)
    except BaseException:
        shutil.rmtree(target, ignore_errors=True)
        raise
    shutil.rmtree(source)


def rename_exclusive(old_fd, old, new_fd, new):
    """Rename within open directories without replacing an existing entry."""
    rename_with_flags(old_fd, old, new_fd, new, darwin_flags=4, linux_flags=1)


def rename_with_flags(old_fd, old, new_fd, new, *, darwin_flags, linux_flags):
    """Apply kernel rename flags to paths relative to open directories."""
    libc = ctypes.CDLL(None, use_errno=True)
    paths = (old_fd, os.fsencode(old), new_fd, os.fsencode(new))
    if sys.platform == "darwin":
        result = libc.renameatx_np(*paths, darwin_flags)
    elif sys.platform.startswith("linux"):
        renameat2 = getattr(libc, "renameat2", None)
        if renameat2 is not None:
            result = renameat2(*paths, linux_flags)
        else:
            # Alpine's musl does not expose a renameat2 wrapper.
            syscall = {"aarch64": 276, "x86_64": 316}.get(os.uname().machine)
            if syscall is None or ctypes.sizeof(ctypes.c_void_p) != 8:
                raise OSError(errno.ENOTSUP, "Atomic rename flags are unavailable")
            result = libc.syscall(ctypes.c_long(syscall), *paths, linux_flags)
    else:
        raise OSError(errno.ENOTSUP, "Atomic rename flags are unavailable")
    if result:
        number = ctypes.get_errno()
        if number in FLAGS_UNSUPPORTED and sys.platform.startswith("linux"):
            # Network shares, older FUSE mounts and Docker Desktop folders reject the flags.
            return (rename_without_replacing if linux_flags == 1 else swap_entries)(old_fd, old, new_fd, new)
        raise OSError(number, os.strerror(number))


FLAGS_UNSUPPORTED = {errno.EINVAL, errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP}
LINKS_UNSUPPORTED = {errno.EPERM, errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EMLINK}


def link_exclusive(old_fd, old, new_fd, new):
    """Give an entry a second name that must be free. Where the file system has no hard
    links the entry is moved instead; the answer is whether the first name still exists."""
    try:
        os.link(old, new, src_dir_fd=old_fd, dst_dir_fd=new_fd, follow_symlinks=False)
        return True
    except OSError as error:
        if error.errno not in LINKS_UNSUPPORTED:
            raise
    rename_exclusive(old_fd, old, new_fd, new)
    return False


def rename_without_replacing(old_fd, old, new_fd, new):
    try:
        os.link(old, new, src_dir_fd=old_fd, dst_dir_fd=new_fd, follow_symlinks=False)
    except OSError as error:
        if error.errno not in LINKS_UNSUPPORTED:
            raise
    else:
        return os.unlink(old, dir_fd=old_fd)
    try:
        os.stat(new, dir_fd=new_fd, follow_symlinks=False)
    except FileNotFoundError:
        # Not atomic: another writer could take the name between the check and the rename.
        return os.rename(old, new, src_dir_fd=old_fd, dst_dir_fd=new_fd)
    raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), os.fsdecode(new))


def swap_entries(old_fd, old, new_fd, new):
    spare = ".noctiflux-swap-" + uuid.uuid4().hex
    try:
        # Keeps the second name present throughout when hard links exist.
        os.link(new, spare, src_dir_fd=new_fd, dst_dir_fd=new_fd, follow_symlinks=False)
    except OSError as error:
        if error.errno not in LINKS_UNSUPPORTED:
            raise
        os.rename(new, spare, src_dir_fd=new_fd, dst_dir_fd=new_fd)
        try:
            os.rename(old, new, src_dir_fd=old_fd, dst_dir_fd=new_fd)
        except BaseException:
            os.rename(spare, new, src_dir_fd=new_fd, dst_dir_fd=new_fd)
            raise
    else:
        try:
            os.rename(old, new, src_dir_fd=old_fd, dst_dir_fd=new_fd)
        except BaseException:
            os.unlink(spare, dir_fd=new_fd)
            raise
    os.rename(spare, old, src_dir_fd=new_fd, dst_dir_fd=old_fd)


def remove_directory(container,child,folder,expected):
    # Stage the directory itself. Checking an open descriptor immediately
    # after rename binds the removal to the observed inode even under renames.
    holding=fresh()
    os.mkdir(holding,0o700,dir_fd=container)
    hold=os.open(holding,DIRECTORY,dir_fd=container)
    claimed=False
    staged=[]
    try:
        os.rename(child,"folder",src_dir_fd=container,dst_dir_fd=hold)
        claimed=True
        entry=os.stat("folder",dir_fd=hold,follow_symlinks=False)
        if identity(entry)!=identity(os.fstat(folder)) or not stat.S_ISDIR(entry.st_mode):
            raise ValueError("Source directory changed during pruning")
        if set(os.listdir(folder))!=set(expected):
            return False
        for index,(name,stamp) in enumerate(expected.items()):
            with checked_file(folder,name,stamp) as pinned:
                before=os.fstat(pinned.fileno())
                ticket=f"sidecar-{index}"
                os.rename(name,ticket,src_dir_fd=folder,dst_dir_fd=hold)
                staged.append((name,ticket))
                after=os.stat(ticket,dir_fd=hold,follow_symlinks=False)
                if identity(before)!=identity(after) or (before.st_size,before.st_mtime_ns)!=(after.st_size,after.st_mtime_ns):
                    raise ValueError("Sidecar changed during pruning")
        try:
            os.rmdir("folder",dir_fd=hold)
        except OSError as exc:
            if exc.errno in (errno.ENOTEMPTY,errno.EEXIST):
                return False
            raise
        claimed=False
        for _,ticket in staged:
            os.unlink(ticket,dir_fd=hold)
        return True
    finally:
        try:
            if claimed:
                # Keep the holding area if an external change makes restoration
                # ambiguous. Report its name so the retained bytes are findable.
                try:
                    for old,ticket in reversed(staged):
                        rename_exclusive(hold,ticket,folder,old)
                    rename_exclusive(hold,"folder",container,child)
                except OSError as exc:
                    raise ValueError(f"Concurrent source changes; recover retained entries in {holding}") from exc
            os.rmdir(holding,dir_fd=container)
        finally:
            os.close(hold)


def source_folder_pattern(expression, top_only):
    # Existing top-only Noctiflux flows also accept simple extension globs.
    if expression.startswith("*.") and (not top_only or re.fullmatch(r"\*\.[a-zA-Z0-9]+", expression)):
        suffix = expression[1:].casefold()
        return lambda location: location.casefold().endswith(suffix)
    try:
        pattern = re.compile(expression.strip(), re.IGNORECASE)
    except re.error:
        if top_only:
            raise
        return lambda location: True
    if top_only:
        return pattern.search
    return lambda location: expression in location or pattern.search(location)


def source_folder_patterns(patterns, top_only):
    return [source_folder_pattern(expression, top_only) for expression in patterns]


def prune_members(source, parts, depth, source_index, folder, patterns):
    from folder_input import entry_info
    from library_inputs import list_directory

    names = list_directory(folder)
    location = Path(source["root"]).joinpath(*parts[:depth])
    if names and (not patterns or any(pattern(str(location / name)) for name in names for pattern in patterns)):
        return None
    saved = ({**source["siblings"], parts[-1]: source["signature"]}
             if depth == source_index and source.get("input_type") != "folder" else
             source.get("ancestor_files", {}).get("/".join(parts[:depth]), {}))
    expected = {}
    for name in names:
        entry = entry_info(folder, name)
        if entry is None or not stat.S_ISREG(entry.st_mode) or saved.get(name) != signature(entry):
            return None
        expected[name] = saved[name]
    return expected


def prune(model, source, parts, folders, variables):
    source_index = len(folders) - 1
    if not source_index:
        return 2
    top_only = model.get("top_most_only", False)
    patterns = source_folder_patterns(model.get("include_patterns") or [], top_only)
    for i in range(source_index, 0, -1):
        folder = folders[i]
        expected = prune_members(source, parts, i, source_index, folder, patterns)
        if expected is None or not remove_directory(folders[i-1], parts[i-1], folder, expected):
            return 2
        if i == source_index:
            variables[REMOVED] = True
            variables[REMOVED_CONTAINER] = True
        if top_only:
            break
    return 1


def linked_directory_location(link, scope):
    from windows_files import extended_path

    target = os.readlink(extended_path(link))
    if target.startswith("\\\\?\\UNC\\"):
        target = "\\\\" + target[8:]
    else:
        target = target.removeprefix("\\\\?\\")
    physical = Path(os.path.abspath(link.parent / target))
    if not physical.is_absolute():
        raise ValueError("Linked directory needs an absolute Windows path")
    if physical.is_relative_to(scope):
        return scope, physical.relative_to(scope).parts
    return source_folder_mapping(str(physical))


def linked_directory_files(folder, name, source):
    from folder_input import member_directory, removal_members
    from library_inputs import parent_directory

    link = folder.joinpath(*name.split("/"))
    try:
        scope, _ = source_folder_mapping(source["root"])
        local, parts = linked_directory_location(link, scope)
        with parent_directory(local, parts) as linked:
            contents = removal_members(linked)
            if any(len(member) > 3 for member in contents.values()):
                return None
            return [f"{name}/{child}" for child, member in contents.items() if not member_directory(member)]
    except (FileNotFoundError, NotADirectoryError):
        return []
    except (OSError, ValueError):
        return None


def conditional_prune_members(source, parts, depth, first_depth, folder, patterns, top_only):
    from folder_input import member_directory, removal_entries, removal_members

    directory = source.get("input_type") == "folder"
    tree = source.get("source_folder_trees", {}).get(str(depth)) if depth == first_depth else None
    if not tree or not (directory or tree.get("links") or any(name.endswith("/") for name in tree["entries"])):
        return prune_members(source, parts, depth, first_depth, folder, patterns), False

    members = removal_members(folder)
    entries = removal_entries(members)
    if not same_source_folder_members(entries, tree["entries"]):
        return None, True
    directory_links = [name for name, info in members.items() if len(info) > 4 and info[4]]
    if top_only and (directory_links or any(name.endswith("/") for name in entries)):
        return None, True
    names = [name for name, info in members.items() if not member_directory(info)
             and not (len(info) > 4 and info[4])]
    for name in directory_links:
        linked = linked_directory_files(folder, name, source)
        if linked is None:
            return None, True
        names.extend(linked)
    location = Path(source["root"]).joinpath(*parts[:depth])
    if names and (not patterns or any(pattern(str(location / name)) for name in names for pattern in patterns)):
        return None, True
    return entries, True


def retained_source_result(variables, source, progress, folder):
    if source.get("input_type") == "folder":
        from folder_input import retained_entries

        variables[RETAINED_SOURCE_FOLDER] = (folder, source["directories"][progress["depth"]], retained_entries(progress))
    else:
        variables[REMOVED] = True
        variables[REMOVED_CONTAINER] = True


def recoverable_prune(library, model, source, parts, variables, recovery):
    from folder_input import entry_info, retire_folder
    from library_inputs import directory_stat, open_child, open_file
    from source_recovery import holding_name

    folder_source = source.get("input_type") == "folder"
    source_index = source_folder_start_depth(parts, folder_source)
    if identity(directory_stat(library)) != source["directories"][0]:
        raise ValueError("Library directory changed since enqueue")
    if not source_index:
        return 2
    top_only = model.get("top_most_only", False)
    patterns = source_folder_patterns(model.get("include_patterns") or [], top_only)
    effect = recovery()["effect"]
    progress = effect["prune"] if effect else None
    depth = progress["depth"] if progress else source_index

    def store(plan):
        return recovery({"source": source["signature"], "destination": None, "installed": None,
                         "delete": True, "consumed": None, "prune": plan})["effect"]

    if depth < source_index:
        variables[REMOVED] = True
        variables[REMOVED_CONTAINER] = True
    while depth:
        if progress and progress["signature"] is None:
            return 2
        with ExitStack() as stack:
            directories = verified_source_directories(library, parts[:depth-1], source["directories"], stack)
            parent, name = directories[-1], parts[depth-1]
            if progress is None:
                with ExitStack() as inspection:
                    folder = open_child(parent, name, inspection)
                    st = directory_stat(folder)
                    if identity(st) != source["directories"][depth]:
                        raise ValueError("Library directory changed since enqueue")
                    if depth == source_index and not folder_source:
                        if variables.get(REMOVED):
                            if entry_info(folder, parts[-1]) is not None:
                                raise ValueError("A new file occupies the original source path")
                        else:
                            with open_file(folder, parts[-1], source["signature"]):
                                pass
                    members, tree = conditional_prune_members(source, parts, depth, source_index, folder, patterns, top_only)
                if members is None:
                    store({"depth": depth, "signature": None, "entries": {}, "complete": True, "skipped": True})
                    return 2
                plan = {"depth": depth, "signature": signature(st), "entries": members,
                        "complete": False, "skipped": False}
                if tree:
                    plan["tree"] = True
                    queued = source.get("source_folder_trees", {}).get(str(depth), {})
                    if junctions := [name for name in queued.get("junctions", []) if name in members]:
                        plan["junctions"] = junctions
                effect = store(plan)
                progress = effect["prune"]
            token = f"{effect['token']}:{depth}"
            if not progress["complete"] or entry_info(parent, holding_name(token, "folder")) is not None:
                def finish(retired, *, retained=False):
                    nonlocal progress
                    finished = {**progress, "complete": True, "skipped": not retired}
                    if retained:
                        finished["retained"] = True
                    progress = store(finished)["prune"]

                retire_folder(parent, name, progress, token,
                              completed=progress["complete"], finish=finish, pruning=True)
            if progress.get("retained"):
                retained_source_result(variables, source, progress, parent / name)
        if progress["skipped"]:
            return 2
        variables[REMOVED] = True
        variables[REMOVED_CONTAINER] = True
        if top_only:
            break
        progress = None
        depth -= 1
    return 1
