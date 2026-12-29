"""Conversion between linear steps and element documents, for supported elements and literal settings."""
import elements
from copy import deepcopy
import json
import re
import uuid

import graph
import native_collation
import native_arr
import native_plex
import native_trickplay
import native_executor
import native_javascript
import native_docker
import native_anilist
import native_music
import native_bif
import native_jellyfin
import native_email
from native_book import EBOOK

CONNECTION_DEFAULTS = {"input": 0, "output": 0, "target": str(uuid.UUID(int=0))}
SET_WORKING_FILE = "file.select"
PATTERN_REPLACE = "text.replace_pattern"
PATTERN_MATCH = "text.pattern_match"
FOLDER_DATE = "folder.date_check"
FILE_DATE = "file.date_check"
TOUCH = "file.touch"
WRITE_TEXT = "file.write_text"
MOVE_FOLDER = "folder.move"
CREATE_FOLDER = "folder.create"
FOLDER_EXISTS = "folder.exists"
HARD_LINKS = "file.has_hard_links"
INPUT = "file.input"
INPUT_FOLDER = "folder.input"
FAILURE_INPUT = "flow.failure_input"
LIBRARY = "library.is_source"
AGENT = "worker.is"
DROP_MOVE = "drop.move_to_user_folder"
LOG_CONTAINS = "log.contains"
HTML_LINKS = "web.links"
HTML_IMAGES = "web.image_links"
PDF_TO_TEXT = "pdf.to_text"
PDF_CONTAINS = "pdf.contains_text"
PDF_MATCHES = "pdf.matches_text"
FOLDER_ITERATOR = "loop.folder"
LIST_ITERATOR = "loop.list"
SUBFLOW_INPUT = "subflow.input"
SUBFLOW_OUTPUT = "subflow.output"
MAX_SUBFLOW_OUTPUT = 255
GOTO_FLOW = "flow.goto"
MISSING_GOTO_REASON = f"Failed to locate Flow defined in the {elements.short(GOTO_FLOW)} flow element."
OUTPUT_PATH = "path.template"
DISCORD = "notify.discord"
APPRISE = "notify.apprise"
PUSHOVER = "notify.pushover"
TELEGRAM = "notify.telegram"
GOTIFY = "notify.gotify"
PUSHBULLET = "notify.pushbullet"
NOTIFICATION = "notify.desk"
SET_THUMBNAIL = "file.set_thumbnail"
LOG_IMAGE = "log.image"
LOG_VARIABLES = "log.variables"
LOG = "log.write"
SLEEP = "flow.wait"
RANDOM = "logic.random"
RENAMER = "file.rename"
EXTENSION = "file.extension_is"
MATCH = "file.name_matches"
COMPLETE = "flow.complete"
FAIL = "flow.fail"
FAIL_MATCH = "flow.fail_reason_matches"
TYPES = {
    INPUT: ("Input File", 0, 1, 0, "far fa-file"),
    MATCH: ("File Name Matches", 1, 2, 3, "fas fa-equals"),
    COMPLETE: ("Complete Flow", 1, 0, 3, "fas fa-check-square"),
    FAIL_MATCH: ("Fail Reason Matches", 1, 2, 3, "fas fa-equals"),
    FAIL: ("Fail Flow", 1, 0, 3, "fas fa-exclamation-triangle"),
}
SHELL = "script.shell"
BATCH = "script.batch"
POWERSHELL = "script.powershell"
NATIVE_TYPES = {
    SET_WORKING_FILE: ("Set Working File",1,1,2,"fas fa-file-invoice-dollar"),
    PATTERN_REPLACE: ("Pattern Replacer",1,2,2,"fas fa-exchange-alt"),
    PATTERN_MATCH: ("Pattern Match",1,2,3,"fas fa-equals"),
    FOLDER_DATE: ("Folder Date Compare",1,2,3,"fas fa-calendar"),
    FILE_DATE: ("File Date Compare",1,2,3,"fas fa-calendar"),
    TOUCH: ("Touch",1,1,2,"fas fa-hand-point-right"),
    WRITE_TEXT: ("Write Text",1,1,2,"fas fa-file-signature"),
    MOVE_FOLDER: ("Move Folder",1,1,2,"fas fa-people-carry"),
    CREATE_FOLDER: ("Create Folder",1,1,2,"fas fa-folder"),
    FOLDER_EXISTS: ("Folder Exists",1,2,3,"fas fa-question"),
    HARD_LINKS: ("Has Hard Links",1,2,3,"fas fa-link"),
    LIBRARY: ("Is From Library",1,2,3,"fas fa-question"),
    AGENT: ("Is Processing On Agent",1,2,3,"fas fa-question"),
    DROP_MOVE: ("Move To User Folder",1,1,2,"fas fa-file-export"),
    LOG_CONTAINS: ("Log Contains",1,2,3,"fab fa-searchengin"),
    HTML_LINKS: ("HTML Link Parser",1,2,2,"fas fa-link"),
    HTML_IMAGES: ("HTML Image Parser",1,2,2,"fas fa-image"),
    PDF_TO_TEXT: ("PDF To Text File",1,2,2,"fas fa-file-pdf"),
    PDF_CONTAINS: ("PDF Contains Text",1,2,3,"fas fa-file-pdf"),
    PDF_MATCHES: ("PDF Matches Text",1,2,3,"fas fa-file-pdf"),
    SUBFLOW_INPUT: ("Subflow Input",0,1,0,"fas fa-sign-in-alt"),
    SUBFLOW_OUTPUT: ("Subflow Output",1,0,1,"fas fa-sign-out-alt"),
    FOLDER_ITERATOR: ("Folder Iterator",1,1,2,"fas fa-sitemap"),
    LIST_ITERATOR: ("List Iterator",1,1,2,"fas fa-sitemap"),
    GOTO_FLOW: ("Goto Flow",1,0,3,"fas fa-sitemap"),
    OUTPUT_PATH: ("Output Path",1,0,3,"fas fa-folder"),
    native_arr.RADARR_IMPORT: ("Radarr Manual Import",1,2,2,"svg:radarr"),
    native_arr.SONARR_IMPORT: ("Sonarr Manual Import",1,2,2,"svg:sonarr"),
    native_arr.SONARR_LOOKUP: ("Sonarr Lookup",1,2,2,"svg:sonarr"),
    native_arr.RADARR_LOOKUP: ("Radarr Lookup",1,2,2,"svg:radarr"),
    native_arr.RADARR_LANGUAGE: ("Radarr Get Original Language",1,2,2,"svg:radarr"),
    native_arr.SONARR_LANGUAGE: ("Sonarr Get Original Language",1,2,2,"svg:sonarr"),
    native_arr.RADARR: ("Radarr Refresh",1,2,2,"svg:radarr"),
    native_arr.SONARR: ("Sonarr Refresh",1,2,2,"svg:sonarr"),
    native_plex.UPDATER: ("Plex Updater",1,2,2,"svg:plex"),
    native_plex.ANALYZE: ("Plex Analyze",1,2,2,"svg:plex"),
    native_trickplay.KIND: ("Jellyfin Trickplay Generator",1,2,2,"svg:jellyfin"),
    native_executor.KIND: ("Executor", 1, 2, 2, "fas fa-terminal"),
    native_docker.KIND: ("Docker Execute", 1, None, 2, "fab fa-docker"),
    native_anilist.KIND: ("Anime Show Lookup",1,2,3,"fas fa-cat"),
    native_music.KIND: ("Music Meta",1,1,2,"fas fa-music"),
    native_bif.KIND: ("Emby BIF Generator",1,2,2,"svg:emby"),
    native_jellyfin.EMBY: ("Emby Updater",1,2,2,"svg:emby"),
    native_jellyfin.KIND: ("Jellyfin Updater",1,2,2,"svg:jellyfin"),
    native_email.KIND: ("Send Email",1,2,8,"fas fa-envelope"),
    DISCORD: ("Discord",1,2,8,"fab fa-discord"),
    APPRISE: ("Apprise",1,2,8,"svg:apprise"),
    PUSHOVER: ("Pushover",1,2,8,"svg:pushover"),
    TELEGRAM: ("Telegram",1,2,8,"fab fa-telegram-plane"),
    GOTIFY: ("Gotify",1,2,8,"svg:gotify"),
    PUSHBULLET: ("Pushbullet",1,2,8,"svg:pushbullet"),
    NOTIFICATION: ("Notification",1,1,8,"fas fa-bell"),
    SET_THUMBNAIL: ("Set Noctiflux Thumbnail",1,1,2,"fas fa-image"),
    LOG_IMAGE: ("Log Image",1,1,3,"far fa-image"),
    LOG_VARIABLES: ("Log Variables",1,1,3,"fas fa-at"),
    LOG: ("Log",1,1,3,"far fa-file-alt"),
    SLEEP: ("Sleep",1,1,3,"fas fa-clock"),
    RANDOM: ("Random",1,None,3,"fas fa-dice"),
    RENAMER: ("Renamer",1,1,2,"fas fa-font"),
    EXTENSION: ("File Extension",1,2,3,"far fa-file-excel"),
    MATCH: TYPES[MATCH],
    FAIL_MATCH: TYPES[FAIL_MATCH],
    graph.ORIGINAL_FILE: ("Original File", 1, 1, 3, "fas fa-file"),
    SHELL: ("Shell Script (.sh)", 1, None, 2, "svg:bash"),
    BATCH: ("Batch Script (.bat)", 1, None, 2, "svg:dos"),
    POWERSHELL: ("PowerShell Script (.ps1)", 1, None, 2, "svg:powershell"),
    "video.input": ("Video File", 0, 1, 0, "far fa-file-video"),
    "video.read_info": ("Read Video Info", 1, 2, 3, "far fa-file-video"),
    "video.size_per_hour": ("Size Per Hour", 1, 2, 3, "far fa-file-video"),
    "file.size_check": ("File Size", 1, 2, 3, "fas fa-balance-scale-right"),
    "file.size_within": ("File Size Within", 1, 2, 3, "fas fa-balance-scale-right"),
    "file.size_changed": ("File Size Compare", 1, 3, 3, "far fa-file"),
    "system.is_docker": ("Is Docker", 1, 2, 3, "fab fa-docker"),
}
import native_extract_audio
import native_extract_subtitles
import native_thumbnail
NATIVE_TYPES[native_thumbnail.KIND] = ("Create Thumbnail", 1, 2, 2, "fas fa-photo-video")
NATIVE_TYPES[native_extract_subtitles.KIND] = ("Subtitle Extractor", 1, 2, 2, "fas fa-comment-dots")
NATIVE_TYPES[native_extract_audio.KIND] = ("Video Extract Audio", 1, 2, 2, "fas fa-file-audio")
CHECKSUMS = {"checksum."+name.lower():name for name in ("MD5","SHA1","SHA256","SHA512")}
for kind,name in CHECKSUMS.items():
    NATIVE_TYPES[kind]=(name,1,1,3,"fas fa-file-contract")
from native_media import ALREADY_PROCESSED, HDR, DOLBY_VISION, INTERLACED, HAS_CODEC, BITRATE, DURATION_COMPARE, DURATION, RESOLUTION, BIT_CHECK, BIT_NODES, CODEC_NODES, CONTAINER_SIGNATURES, HAS_AUDIO, HOST_SYSTEMS
NATIVE_TYPES[HAS_AUDIO] = ("Video Has Audio", 1, 2, 3, "fas fa-question")
NATIVE_TYPES[HDR] = ("Video Is HDR", 1, 2, 3, "fas fa-question")
NATIVE_TYPES[ALREADY_PROCESSED] = ("Video Already Processed", 1, 2, 3, "fas fa-running")
NATIVE_TYPES[DOLBY_VISION] = ("Video Is Dolby Vision", 1, 2, 3, "fas fa-question")
NATIVE_TYPES[INTERLACED] = ("Video Is Interlaced", 1, 2, 3, "fas fa-question")
NATIVE_TYPES[HAS_CODEC] = ("Video Has Codec", 1, 2, 3, "fas fa-video")
NATIVE_TYPES[BITRATE] = ("Video Bitrate Greater Than", 1, 2, 3, "fas fa-video")
NATIVE_TYPES[DURATION_COMPARE] = ("Video Duration Compare", 1, 2, 3, "fas fa-clock")
NATIVE_TYPES[DURATION] = ("Video Duration", 1, 2, 3, "fas fa-clock")
NATIVE_TYPES[RESOLUTION] = ("Video Resolution", 1, 4, 3, "fas fa-video")
NATIVE_TYPES[BIT_CHECK] = ("Video Bit Check", 1, 4, 3, "fas fa-question")
for kind, bits in BIT_NODES.items():
    NATIVE_TYPES[kind] = (f"Video Is {bits} Bit", 1, 2, 3, "fas fa-question")
for kind, codec in CODEC_NODES.items():
    NATIVE_TYPES[kind] = ("Video Is " + codec, 1, 2, 3, "fas fa-question")
for kind, (article_label, _, _) in CONTAINER_SIGNATURES.items():
    NATIVE_TYPES[kind] = ("Video Is " + article_label.split()[-1], 1, 2, 3, "fas fa-question")
for host_kind in HOST_SYSTEMS:
    label = {"is_linux": "Is Linux", "is_macos": "Is MacOS", "is_windows": "Is Windows"}[host_kind.rsplit(".",1)[1]]
    NATIVE_TYPES[host_kind] = (label,1,2,3,"fas fa-desktop")
from native_builder import ADJUST_VOLUME, TYPES as BUILDER_TYPES
from native_convert import TYPES as CONVERT_TYPES
from native_files import TYPES as FILE_TYPES
from native_nextcloud import TYPES as NEXTCLOUD_TYPES
from native_storage import TYPES as STORAGE_TYPES
from pdf_ocr import TYPES as PDF_OCR_TYPES
from photo_tools import TYPES as PHOTO_TYPES
from music_tools import TYPES as MUSIC_TYPES
from fit_size import TYPES as FIT_TYPES
from video_outputs import TYPES as VIDEO_OUTPUT_TYPES
from episode_intros import TYPES as INTRO_TYPES
from subtitle_tools import TYPES as SUBTITLE_TOOL_TYPES
from file_protection import TYPES as PROTECTION_TYPES
from pdf_tools import TYPES as PDF_TOOL_TYPES
from ai_text import TYPES as AI_TEXT_TYPES
from disc_films import TYPES as DISC_TYPES
from ai_media import TYPES as AI_MEDIA_TYPES
from scene_encode import TYPES as SCENE_TYPES
from library_refresh import TYPES as LIBRARY_REFRESH_TYPES
from download_programs import TYPES as DOWNLOAD_PROGRAM_TYPES
from chat_notifications import TYPES as CHAT_TYPES
from watched import TYPES as WATCHED_TYPES
from movie_extras import TYPES as MOVIE_EXTRA_TYPES
from subtitle_download import TYPES as SUBTITLE_DOWNLOAD_TYPES
from native_tmdb import TYPES as TMDB_TYPES
from native_url import TYPES as URL_TYPES
from native_variables import ANY as MATCH_ANY, IF_STRING, TYPES as VARIABLE_TYPES
from file_properties import TYPES as PROPERTY_TYPES
NATIVE_TYPES.update(PROPERTY_TYPES)
NATIVE_TYPES.update(VARIABLE_TYPES)
NATIVE_TYPES.update(URL_TYPES)
NATIVE_TYPES[INPUT_FOLDER] = ("Input Folder", 0, 1, 0, "far fa-folder")
import reprocess
NATIVE_TYPES[reprocess.KIND] = ("Reprocess", 1, 0, 2, "fas fa-redo")
NATIVE_TYPES.update(NEXTCLOUD_TYPES)
NATIVE_TYPES.update(STORAGE_TYPES)
NATIVE_TYPES.update(PDF_OCR_TYPES)
NATIVE_TYPES.update(PHOTO_TYPES)
NATIVE_TYPES.update(MUSIC_TYPES)
NATIVE_TYPES.update(FIT_TYPES)
NATIVE_TYPES.update(VIDEO_OUTPUT_TYPES)
NATIVE_TYPES.update(INTRO_TYPES)
NATIVE_TYPES.update(SUBTITLE_TOOL_TYPES)
NATIVE_TYPES.update(PROTECTION_TYPES)
NATIVE_TYPES.update(PDF_TOOL_TYPES)
NATIVE_TYPES.update(AI_TEXT_TYPES)
NATIVE_TYPES.update(DISC_TYPES)
NATIVE_TYPES.update(AI_MEDIA_TYPES)
NATIVE_TYPES.update(SCENE_TYPES)
NATIVE_TYPES.update(LIBRARY_REFRESH_TYPES)
NATIVE_TYPES.update(DOWNLOAD_PROGRAM_TYPES)
NATIVE_TYPES.update(CHAT_TYPES)
NATIVE_TYPES.update(WATCHED_TYPES)
NATIVE_TYPES.update(MOVIE_EXTRA_TYPES)
NATIVE_TYPES.update(SUBTITLE_DOWNLOAD_TYPES)
NATIVE_TYPES.update(TMDB_TYPES)
NATIVE_TYPES.update(CONVERT_TYPES)
NATIVE_TYPES.update(FILE_TYPES)
NATIVE_TYPES.update(BUILDER_TYPES)
NATIVE_TYPES[native_javascript.INLINE] = ("Function",1,None,2,"svg:javascript")
TYPES.update(NATIVE_TYPES)
import element_plugins
for _row in element_plugins.rows():
    TYPES[_row["id"]] = NATIVE_TYPES[_row["id"]] = (_row["label"], 1, _row["outputs"], _row["type"], _row["icon"])
STEP_TYPES = ("source", "output", "process", "logic", "build_start", "build_end", "build_step", "failure",
              "notify", "script", "module")
for _types in (TYPES, NATIVE_TYPES):
    for _kind, _entry in list(_types.items()):
        _types[_kind] = (elements.label(_kind) or _entry[0], _entry[1], _entry[2],
                         _entry[3] if isinstance(_entry[3], str) else STEP_TYPES[_entry[3]], _entry[4])
SUFFIX = re.compile(r"[a-zA-Z0-9._ -]{1,128}")


def can_route_error(kind):
    return kind in NATIVE_TYPES or kind == FAIL or bool(native_javascript.name_from_element(kind))


def target_setting(kind):
    """The setting that names the blueprint or module an element hands the file to."""
    return "blueprint" if kind == GOTO_FLOW else "module"


def flow_uid_key(reference):
    if isinstance(reference,dict):
        return "id" if "id" in reference else None
    return None


def subflow_reference(kind):
    if isinstance(kind, str) and kind.lower().startswith("subflow:"):
        try:
            return str(uuid.UUID(kind[8:]))
        except ValueError:
            pass
    return None


def native_outputs(kind, model, declared=None):
    if kind == native_javascript.INLINE or native_javascript.name_from_element(kind):
        return native_javascript.output_count(kind,model,declared)
    if subflow_reference(kind):
        return declared if isinstance(model, dict) and type(declared) is int and declared >= 0 else None
    if not isinstance(kind, str) or kind not in NATIVE_TYPES or not isinstance(model, dict):
        return None
    if element_plugins.owns(kind):
        return element_plugins.outputs(kind, model)
    if kind == INPUT_FOLDER:
        return 1 if not model else None
    if kind == reprocess.KIND:
        try:
            reprocess.settings(model)
        except ValueError:
            return None
        return 0
    if kind in (AGENT,LIBRARY):
        field = "worker" if kind == AGENT else "library"
        reference = model.get(field)
        if set(model) - {field}:
            return None
        if reference is None:
            return 2
        if not isinstance(reference, dict):
            return None
        try:
            uuid.UUID(reference["id"])
        except (KeyError, ValueError, AttributeError, TypeError):
            return None
        return 2
    if kind == native_thumbnail.KIND:
        return 2 if native_thumbnail.supports(model) else None
    if kind == native_extract_subtitles.KIND:
        return 2 if native_extract_subtitles.supports(model) else None
    if kind == native_extract_audio.KIND:
        return 2 if native_extract_audio.supports(model) else None
    if kind == SET_WORKING_FILE:
        return 1 if (set(model)<= {"file","dont_delete_previous"} and (model.get("file") is None or isinstance(model["file"],str))
                     and type(model.get("dont_delete_previous",False)) is bool) else None
    if kind == RENAMER:
        return 1 if (set(model) <= {"pattern","destination_path"} and
                     (model.get("pattern") is None or isinstance(model["pattern"],str)) and
                     (model.get("destination_path") is None or isinstance(model["destination_path"],str))) else None
    if kind == PATTERN_REPLACE:
        return 2 if (set(model) <= {"replacements", "use_working_file_name"} and
                     type(model.get("use_working_file_name", False)) is bool) else None
    if kind == PATTERN_MATCH:
        return 2 if set(model)<= {"pattern"} and (model.get("pattern") is None or isinstance(model["pattern"],str)) else None
    if kind in (FILE_DATE,FOLDER_DATE):
        field = "path" if kind==FOLDER_DATE else "file_name"
        comparison = model.get("date_comparision")
        if set(model)-{field,"date","date_comparision"} or type(model.get("date",0)) is not int:
            return None
        if model.get(field) is not None and not isinstance(model[field],str):
            return None
        if comparison is not None and (not isinstance(comparison,dict) or set(comparison)-{"Comparison","Value1","Value2","DateValue"}
                or any(type(comparison.get(k,0)) is not int for k in ("Comparison","Value1","Value2"))
                or comparison.get("DateValue") is not None and not isinstance(comparison["DateValue"],str)):
            return None
        return 2
    if kind == TOUCH:
        return 1 if set(model)<= {"file_name"} and (model.get("file_name") is None or isinstance(model["file_name"],str)) else None
    if kind == WRITE_TEXT:
        return 1 if set(model)<= {"file","text"} and all(v is None or isinstance(v,str) for v in model.values()) else None
    if kind == MOVE_FOLDER:
        return 1 if (set(model) <= {"source_path","destination_path","create_subfolder"}
                     and all(model.get(k) is None or isinstance(model[k],str) for k in ("source_path","destination_path"))
                     and type(model.get("create_subfolder",False)) is bool) else None
    if kind in (CREATE_FOLDER,FOLDER_EXISTS):
        return (1 if kind == CREATE_FOLDER else 2) if set(model)<= {"path"} and (model.get("path") is None or isinstance(model["path"],str)) else None
    if kind == HARD_LINKS:
        count = model.get("count",0)
        return 2 if (set(model)<= {"count","file_name"} and type(count) is int and -(2**31)<=count<2**31
                     and (model.get("file_name") is None or isinstance(model["file_name"],str))) else None
    if kind in CHECKSUMS:
        return 1 if not model else None
    if kind == LOG_CONTAINS:
        return 2 if set(model) <= {"text"} and (model.get("text") is None or isinstance(model["text"],str)) else None
    if kind in (HTML_LINKS,HTML_IMAGES):
        return 2 if set(model)<={"path","pattern"} and all(value is None or isinstance(value,str) for value in model.values()) else None
    if kind == PDF_TO_TEXT:
        return 2 if set(model)<={"file"} and (model.get("file") is None or isinstance(model["file"],str)) else None
    if kind in (PDF_CONTAINS,PDF_MATCHES):
        return 2 if set(model)<={"text"} and (model.get("text") is None or isinstance(model["text"],str)) else None
    if kind == SUBFLOW_INPUT:
        return 1 if not model else None
    if kind == SUBFLOW_OUTPUT:
        output = model.get("output", 1)
        return 0 if set(model) <= {"output"} and type(output) is int and 1 <= output <= MAX_SUBFLOW_OUTPUT else None
    if kind in (GOTO_FLOW, LIST_ITERATOR, FOLDER_ITERATOR):
        ref = model.get(target_setting(kind))
        if kind == LIST_ITERATOR and model.get("list") is not None and not isinstance(model["list"], str):
            return None
        allowed = {GOTO_FLOW: {"blueprint","update_blueprint_used"}, LIST_ITERATOR: {"module","list"},
                   FOLDER_ITERATOR: {"module","folder","pattern","recursive"}}
        if set(model) - allowed[kind]:
            return None
        if kind == FOLDER_ITERATOR and (type(model.get("recursive", False)) is not bool or
                any(model.get(k) is not None and not isinstance(model[k], str) for k in ("folder", "pattern"))):
            return None
        if ref is not None:
            try:
                uuid.UUID(ref[flow_uid_key(ref)])
            except (KeyError, TypeError, ValueError, AttributeError):
                return None
        if kind == FOLDER_ITERATOR and declared == 2:
            return 2
        return 0 if kind == GOTO_FLOW else 1
    if kind == OUTPUT_PATH:
        return 0 if not model else None
    if kind in native_arr.KINDS:
        return 2 if native_arr.supports(model,kind) else None
    if kind == native_executor.KIND:
        return native_executor.outputs(model)
    if kind == native_docker.KIND:
        return native_docker.outputs(model)
    if kind == native_anilist.KIND:
        return 2 if set(model)<= {"use_folder_name"} and type(model.get("use_folder_name",False)) is bool else None
    if kind in (DROP_MOVE,native_music.KIND):
        return 1 if not model else None
    if kind == native_trickplay.KIND:
        return 2 if set(model)<= {"destination_name","destination_path"} and all(v is None or isinstance(v,str) for v in model.values()) else None
    if kind == native_bif.KIND:
        return 2 if set(model)<= {"destination_file","destination_path"} and all(v is None or isinstance(v,str) for v in model.values()) else None
    if kind in (native_jellyfin.KIND,native_jellyfin.EMBY,native_plex.UPDATER,native_plex.ANALYZE):
        return 2 if native_jellyfin.supports(model) else None
    if kind == native_email.KIND:
        return 2 if native_email.supports(model) else None
    if kind == DISCORD:
        return 2 if set(model)<= {"title","message","message_type"} and all(v is None or isinstance(v,str) for v in model.values()) else None
    if kind == APPRISE:
        from native_notifications import supports_apprise
        return 2 if supports_apprise(model) else None
    if kind == PUSHOVER:
        if set(model) <= {"message","priority","expire","retry"} and (model.get("message") is None or isinstance(model["message"],str)) and all(
                type(model.get(k,2)) is int for k in ("priority","expire","retry")):
            return 2
        return None
    if kind == TELEGRAM:
        return 2 if set(model)<= {"message"} and (model.get("message") is None or isinstance(model["message"],str)) else None
    if kind == GOTIFY:
        if set(model) <= {"title","message","priority"} and type(model.get("priority",2)) is int and all(
                model.get(k) is None or isinstance(model[k],str) for k in ("title","message")):
            return 2
        return None
    if kind == PUSHBULLET:
        return 2 if set(model) <= {"title","message"} and all(v is None or isinstance(v,str) for v in model.values()) else None
    if kind == NOTIFICATION:
        if (set(model) <= {"title","message","notification_type"} and
                type(model.get("notification_type",0)) is int and model.get("notification_type",0) in range(4) and
                all(model.get(k) is None or isinstance(model[k],str) for k in ("title","message"))):
            return 1
        return None
    if kind == SET_THUMBNAIL:
        if set(model) <= {"file_path","if_not_set"} and type(model.get("if_not_set",False)) is bool and (model.get("file_path") is None or isinstance(model["file_path"],str)):
            return 1
        return None
    if kind == LOG_IMAGE:
        if set(model) - {"image_file"} or (model.get("image_file") is not None and not isinstance(model["image_file"],str)):
            return None
        return 2 if declared == 2 else 1
    if kind == LOG_VARIABLES:
        return 1 if set(model) <= {"recursive"} and type(model.get("recursive",False)) is bool else None
    if kind == LOG:
        level = model.get("log_type",0)
        message = model.get("message")
        return 1 if set(model) <= {"message","log_type"} and type(level) is int and level in range(5) and (message is None or isinstance(message,str)) else None
    if kind == SLEEP:
        delay = model.get("milliseconds",0)
        return 1 if set(model) <= {"milliseconds"} and type(delay) is int and -(2**31)<=delay<2**31 else None
    if kind == RANDOM:
        count = model.get("outputs")
        return count if set(model) == {"outputs"} and type(count) is int and 2 <= count <= 10 else None
    if kind == EXTENSION:
        values = model.get("extensions")
        return 2 if set(model) <= {"extensions"} and (values is None or
                    isinstance(values,list) and all(x is None or isinstance(x,str) for x in values)) else None
    if kind == FAIL_MATCH:
        reason = model.get("reason")
        return 2 if set(model) <= {"reason"} and (reason is None or isinstance(reason,str)) else None
    if kind == MATCH:
        value = model.get("value")
        return 2 if set(model) <= {"value"} and (value is None or isinstance(value, str)) else None
    if kind == graph.ORIGINAL_FILE:
        return 1 if not model else None
    if kind in (BATCH, POWERSHELL):
        from native_shell import SCRIPT_TYPES, literal_script_output, supported_model
        if supported_model(model, SCRIPT_TYPES[kind]):
            return model["outputs"]
        return model["outputs"] if literal_script_output(kind, model) is not None else None
    if kind == SHELL:
        try:
            from native_shell import supported_model
        except ImportError:
            return None
        return model.get("outputs") if supported_model(model) else None
    if kind in PROPERTY_TYPES:
        from file_properties import supports
    elif kind in VARIABLE_TYPES:
        from native_variables import supports
    elif kind in URL_TYPES:
        from native_url import supports
    elif kind in NEXTCLOUD_TYPES:
        from native_nextcloud import supports
    elif kind in STORAGE_TYPES:
        from native_storage import supports
    elif kind in PDF_OCR_TYPES:
        from pdf_ocr import supports
    elif kind in PHOTO_TYPES:
        from photo_tools import supports
    elif kind in MUSIC_TYPES:
        from music_tools import supports
    elif kind in FIT_TYPES:
        from fit_size import supports
    elif kind in VIDEO_OUTPUT_TYPES:
        from video_outputs import supports
    elif kind in PROTECTION_TYPES:
        from file_protection import supports
    elif kind in DISC_TYPES:
        from disc_films import supports
    elif kind in AI_TEXT_TYPES:
        from ai_text import supports
    elif kind in AI_MEDIA_TYPES:
        from ai_media import supports
    elif kind in PDF_TOOL_TYPES:
        from pdf_tools import supports
    elif kind in SCENE_TYPES:
        from scene_encode import supports
    elif kind in SUBTITLE_TOOL_TYPES:
        from subtitle_tools import supports
    elif kind in INTRO_TYPES:
        from episode_intros import supports
    elif kind in DOWNLOAD_PROGRAM_TYPES:
        from download_programs import supports
    elif kind in MOVIE_EXTRA_TYPES:
        from movie_extras import supports
    elif kind in WATCHED_TYPES:
        from watched import supports
    elif kind in CHAT_TYPES:
        from chat_notifications import supports
    elif kind in LIBRARY_REFRESH_TYPES:
        from library_refresh import supports
    elif kind in SUBTITLE_DOWNLOAD_TYPES:
        from subtitle_download import supports
    elif kind in TMDB_TYPES:
        from native_tmdb import supports
    elif kind in FILE_TYPES:
        from native_files import supports
    elif kind in CONVERT_TYPES:
        from native_convert import supports
    elif kind in BUILDER_TYPES:
        from native_builder import supports
    else:
        from native_media import supports
    if not supports(kind,model):
        return None
    if kind == IF_STRING:
        return model.get("outputs", 0)
    if kind == MATCH_ANY:
        return len(model.get("match_conditions") or []) + 1
    if kind==EBOOK and declared==2:
        return 2
    return NATIVE_TYPES[kind][2]


def compile_native(doc, extension_elements=None):
    if not isinstance(doc, dict) or doc.get("kind") not in ("process", "failure", "module", "drop") or not isinstance(doc.get("steps"), list):
        raise ValueError("Expected a Noctiflux blueprint with steps")
    envelope = {"name", "id", "kind", "revision", "description", "icon", "properties", "steps", "modules", "tags",
                "enabled", "read_only", "default", "created", "modified"}
    unknown = set(doc) - envelope - {"fields", "drop_options"}
    unsupported = unknown | ({"fields"} if doc.get("fields") and doc["kind"] != "drop" else set())
    if doc.get("drop_options") and doc["kind"] != "drop":
        unsupported.add("drop_options")
    if unsupported:
        raise ValueError("Unsupported Noctiflux settings: " + ", ".join(sorted(unsupported)))
    if doc["kind"] == "drop":
        from drop_fields import schema
        schema(doc)
    if not isinstance(doc.get("name"), str) or not doc["name"].strip():
        raise ValueError("Expected a Noctiflux blueprint name")
    tags = doc.get("tags")
    if tags is not None and (not isinstance(tags,list) or not all(isinstance(tag,str) for tag in tags)):
        raise ValueError("Blueprint tags must be a list of strings")
    props = doc.get("properties", {})
    supported_properties = {"description", "author", "variables", "fields"}
    if doc["kind"] == "module":
        supported_properties.add("outputs")
    if not isinstance(props, dict) or any(v for k, v in props.items() if k not in supported_properties) or doc.get("modules"):
        raise ValueError("Flow parameters, bundled subflows or other execution properties require a native implementation")
    output_labels = props.get("outputs") if doc["kind"] == "module" else None
    if output_labels is not None and (not isinstance(output_labels, list) or not all(
            isinstance(item, dict) and type(item.get("Key", 0)) is int
            and (item.get("Value") is None or isinstance(item["Value"], str)) for item in output_labels)):
        raise ValueError("Subflow outputs must be a list of numbered labels")
    fields = props.get("fields")
    if fields is not None and (not isinstance(fields,list) or not all(
            isinstance(field,dict) and isinstance(field.get("name"),str) and field["name"].strip()
            for field in fields)):
        raise ValueError("Template fields must be a list of named fields")
    initial = props.get("variables")
    if initial is not None and not isinstance(initial,dict):
        raise ValueError("Initial blueprint variables must be a JSON object")
    parts = doc["steps"]
    extensions = extension_elements or {}
    if not parts:
        raise ValueError("Expected at least one Noctiflux part")
    part_ids = {part["id"] for part in parts if isinstance(part, dict) and isinstance(part.get("id"), str)}
    nodes, errors, starts = [], [], []
    for i, part in enumerate(parts):
        if not isinstance(part, dict):
            raise ValueError(f"Invalid part at position {i + 1}")
        key, kind = part.get("id"), part.get("element")
        label = f"{part.get('name') or part.get('label') or kind} ({key})"
        try:
            if isinstance(kind, str) and doc["kind"] == "module":
                if kind.endswith(SUBFLOW_INPUT):
                    kind = SUBFLOW_INPUT
                elif kind.endswith(SUBFLOW_OUTPUT) or kind.startswith(SUBFLOW_OUTPUT):
                    kind = SUBFLOW_OUTPUT
            elif kind in (SUBFLOW_INPUT, SUBFLOW_OUTPUT):
                raise ValueError("Subflow endpoints require a subflow definition")
            reference = subflow_reference(kind)
            script = native_javascript.name_from_element(kind)
            extension = extensions.get(kind) if isinstance(kind, str) else None
            if kind == FAILURE_INPUT and doc["kind"] == "failure":
                inputs, outputs = 0, 1
                node_type = "failure" if part.get("type") == "failure" else "source"
            elif reference or script:
                inputs, outputs, node_type = 1, part.get("outputs"), "script" if script else "module"
            elif isinstance(kind, str) and kind in TYPES:
                _, inputs, outputs, node_type, _ = TYPES[kind]
            elif extension:
                inputs, outputs, node_type = (extension[key] for key in ("inputs", "outputs", "type"))
                if outputs is None:
                    outputs = part.get("outputs")
                    if type(outputs) is not int or not 0 <= outputs <= 255:
                        raise ValueError("Expected a valid output count")
            else:
                raise ValueError(f"unsupported element {kind}")
            model = part.get("settings")
            if model is None:
                model = {}
            if not isinstance(model, dict):
                raise ValueError("invalid model")
            if kind == "logic.matches" and isinstance(model.get("match_conditions"), list):
                model = {**model, "match_conditions":[
                    {key[0].upper()+key[1:] if key in ("key","value") else key: value for key, value in entry.items()}
                    if isinstance(entry, dict) else entry for entry in model["match_conditions"]
                ]}
            if reference or script or kind in NATIVE_TYPES:
                outputs = native_outputs(kind, model, part.get("outputs"))
                if outputs is None:
                    if kind in URL_TYPES:
                        raise ValueError("Unsupported URL node settings or unrecognized function code")
                    if kind in (SHELL, BATCH, POWERSHELL):
                        raise ValueError("script model is unsupported or its source is not installed as trusted")
                    if kind in CONVERT_TYPES:
                        from native_convert import validate as validate_convert
                        validate_convert(kind,model)
                    if kind in BUILDER_TYPES:
                        from native_builder import validate as validate_builder
                        validate_builder(kind,model)
                    if kind in FILE_TYPES:
                        from native_files import COPY, MOVE, VARIABLE_TOKEN, mapping, mappings
                        if not mappings():
                            raise ValueError("No filesystem roots configured in NOCTIFLUX_NATIVE_PATH_MAP")
                        destination=model.get("destination_path")
                        if kind in (COPY,MOVE) and isinstance(destination,str) and not VARIABLE_TOKEN.search(destination):
                            mapping(destination.replace(chr(92),"/"))
                        raise ValueError("Unsupported native file operation settings")
                    raise ValueError("unsupported native media model settings")
            if (kind in ("audio.to_video", "video.remove_ads",
                         native_extract_subtitles.KIND, native_extract_audio.KIND)
                    and part.get("type") == "logic"):
                node_type = "logic"
            if kind == SHELL and part.get("type") == "logic":
                node_type = "logic"
            declared_outputs = part.get("outputs")
            if declared_outputs == 0 and kind in (
                    "logic.matches", native_javascript.INLINE, RANDOM,
                    SHELL, BATCH, POWERSHELL):
                declared_outputs = outputs
            if kind == ADJUST_VOLUME and declared_outputs == 1:
                # The palette declares one port, and the worker can return port two for no change.
                declared_outputs = outputs
            if doc["kind"] == "failure":
                # Failure editor documents can omit port metadata. Their actions define the ports.
                actual = (part.get("inputs", inputs), part.get("outputs", outputs), part.get("type", node_type))
            else:
                actual = (part.get("inputs"), declared_outputs, part.get("type"))
            if actual != (inputs, outputs, node_type):
                raise ValueError("unsupported port or element type")
            supported = {"id", "name", "element", "x", "y", "icon", "label", "inputs",
                         "outputs", "links", "type", "settings", "read_only", "color", "custom_color"}
            error_target = None
            if reference or script or kind in NATIVE_TYPES or kind == FAIL or extension:
                supported.add("error_link")
                error_edge = part.get("error_link")
                if error_edge is not None:
                    if (not isinstance(error_edge, dict) or set(error_edge) != {"input","output","target"}
                            or error_edge["input"] != 1 or error_edge["output"] != -1 or not isinstance(error_edge["target"], str)):
                        raise ValueError("unsupported error connection")
                    error_target = error_edge["target"]
            if set(part) - supported:
                raise ValueError("unsupported part settings: " + ", ".join(sorted(set(part) - supported)))
            links = {}
            connections = part.get("links")
            if connections is None:
                connections = []
            if not isinstance(connections, list):
                raise ValueError("invalid connections")
            # Goto advertises zero outputs in the editor. A saved SubFlow target
            # can still return to an explicitly stored output connection.
            max_port = MAX_SUBFLOW_OUTPUT if kind == GOTO_FLOW else outputs
            for edge in connections:
                if not isinstance(edge, dict) or set(edge) != {"input", "output", "target"}:
                    raise ValueError("unsupported connection")
                port = edge["output"]
                if type(port) is not int or not 1 <= port <= max_port or port in links or edge["input"] != 1 or not isinstance(edge["target"], str):
                    raise ValueError("invalid or ambiguous port")
                links[port] = edge["target"]
            if reference or script or kind in NATIVE_TYPES or extension:
                last_port = max(links, default=outputs) if kind == GOTO_FLOW else outputs
                node = {"native": kind, "model": deepcopy(model),
                        "ports": {str(i): links.get(i) for i in range(1, last_port + 1)}}
                if inputs == 0:
                    starts.append(key)
            elif kind == FAIL:
                reason = model.get("reason")
                if reason is None:
                    reason = ""
                if set(model) - {"reason"} or not isinstance(reason, str):
                    raise ValueError("Expected failure reason text")
                node = {"fail": reason, "next": None}
            else:
                if model:
                    raise ValueError("unsupported model settings")
                node = {"op": "Copy file", "next": links.get(1)}
                if kind in (INPUT, FAILURE_INPUT):
                    starts.append(key)
            if error_target in part_ids:
                node["error"] = error_target
            nodes.append({"id": key, **node})
        except (TypeError, ValueError) as exc:
            errors.append(f"{label}: {exc}")
    if errors:
        raise ValueError("Cannot import Noctiflux blueprint. " + "; ".join(errors))
    if len(starts) != 1:
        raise ValueError("Expected exactly one supported file input")
    steps = {"start": starts[0], "nodes": nodes}
    reachable = graph.validate(steps, ["Copy file"], allow_disconnected=True,
                               extension_elements=extensions, allow_cycles=True)
    steps["nodes"] = [node for node in nodes if node["id"] in reachable]
    return {"name": doc.get("name"), "steps": steps}


_GUID_DASHED = r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}"
_GUID_TEXT = re.compile(rf"(?:[0-9A-Fa-f]{{32}}|{_GUID_DASHED}|\{{{_GUID_DASHED}\}}|\({_GUID_DASHED}\))")
_GUID_HEX_FIELD = r"0[xX]([0-9A-Fa-f]+)"
_GUID_HEX = re.compile(r"\{" + ",".join([_GUID_HEX_FIELD] * 3) + r",\{"
                       + ",".join([_GUID_HEX_FIELD] * 8) + r"\}\}")


def is_part_guid(name):
    name = name.strip()
    if _GUID_TEXT.fullmatch(name):
        return True
    if not name.startswith("{") or "," not in name:
        return False
    match = _GUID_HEX.fullmatch("".join(name.split()))
    return bool(match and all(len(part.lstrip("0")) <= digits
                             for part, digits in zip(match.groups(), (8, 4, 4, *([2] * 8)), strict=True)))


def part_name_is_suffix(identifier, name):
    suffix = "." + name
    if identifier.endswith(suffix) or "".join(name.split()) == "".join(elements.short(identifier).split()):
        return True
    if identifier.isascii() and identifier.isprintable() and suffix.isascii() and suffix.isprintable():
        return False
    key = native_collation.invariant_sort_key(suffix)
    return any(native_collation.invariant_sort_key(identifier[index:]) == key
               for index, character in enumerate(identifier) if character == ".")


def normalize_part_names(doc, *, authored=False):
    parts = doc.get("steps") if isinstance(doc, dict) else None
    if not isinstance(parts, list):
        return doc
    changed = []
    for part in parts:
        if isinstance(part, dict) and isinstance(name := part.get("name"), str) and name:
            identifier = part.get("element")
            if authored:
                if is_part_guid(name):
                    changed.append({**part, "name": ""})
                    continue
                name = native_collation.invariant_lower(name.replace(" ", ""))
                if isinstance(identifier, str):
                    identifier = native_collation.invariant_lower(identifier)
            if isinstance(identifier, str) and part_name_is_suffix(identifier, name):
                part = {**part, "name": ""}
        changed.append(part)
    return {**doc, "steps": changed}


def rename_parts(doc, replacements):
    """Give steps new identifiers in place, along with the links and form bindings that name them."""
    def bound(value):
        prefix, dot, setting = value.partition(".")
        return replacements[prefix] + dot + setting if dot and prefix in replacements else value

    for part in doc.get("steps") or []:
        if not isinstance(part, dict):
            continue
        if isinstance(part.get("id"), str):
            part["id"] = replacements.get(part["id"], part["id"])
        links = part.get("links")
        for link in [*(links if isinstance(links, list) else ()), part.get("error_link")]:
            if isinstance(link, dict) and isinstance(link.get("target"), str):
                link["target"] = replacements.get(link["target"], link["target"])
    properties = doc.get("properties")
    inputs = properties.get("fields") if isinstance(properties, dict) else None
    for fields, keys in ((inputs, ("fills",)), (doc.get("fields"), ("variable", "show_if"))):
        for field in fields if isinstance(fields, list) else ():
            for key in keys if isinstance(field, dict) else ():
                if isinstance(field.get(key), str):
                    field[key] = bound(field[key])
    return doc


def clear_part_editor_fields(doc):
    parts = doc.get("steps") if isinstance(doc, dict) else None
    if not isinstance(parts, list):
        return doc
    clean = []
    for part in parts:
        if isinstance(part, dict):
            part = {**part, "read_only": False}
            part.pop("icon", None)
            part.pop("custom_color", None)
        clean.append(part)
    return {**doc, "steps": clean}


def from_native(doc):
    """Keep the native source authoritative. Compile only supported semantics."""
    if not isinstance(doc, dict) or doc.get("kind") not in ("process", "failure", "module", "drop") or not isinstance(doc.get("steps"), list):
        raise ValueError("Expected a Noctiflux definition with integer Type and a steps array")
    if not isinstance(doc.get("name"), str) or not doc["name"].strip():
        raise ValueError("Expected a Noctiflux blueprint name")
    if not all(isinstance(part, dict) for part in doc["steps"]):
        raise ValueError("Every Noctiflux part must be an object")
    try:
        compiled = compile_native(doc)
    except ValueError as exc:
        compiled = {"name": doc["name"], "steps": {"nodes": [], "nativeDraft": True, "diagnostics": [str(exc)]}}
    compiled["steps"]["blueprint"] = deepcopy(doc)
    return compiled


def refresh_saved_flows(con):
    """Rebuild executable graphs from retained source when the compiler improves."""
    for key, encoded in con.execute("SELECT id,steps FROM flows ORDER BY id").fetchall():
        steps = json.loads(encoded)
        if not isinstance(steps, dict) or "blueprint" not in steps:
            continue
        updated = from_native(steps["blueprint"])["steps"]
        if updated != steps and not graph.is_native_draft(updated):
            con.execute("UPDATE flows SET steps=? WHERE id=? AND steps=?",
                        (json.dumps(updated), key, encoded))


def to_native(name, steps, *, namespace=None):
    if isinstance(steps, dict) and "blueprint" in steps:
        doc = deepcopy(steps["blueprint"])
        # The application trims the display name when storing a flow.
        if name != doc["name"].strip() and name != doc["name"]:
            doc["name"] = name
        return doc
    if isinstance(steps, list):
        if steps != ["Copy file"]:
            raise ValueError("Only a single copy step can export as a pass-through Noctiflux blueprint")
        steps = {"start": "copy", "nodes": [{"id": "copy", "op": "Copy file", "next": None}]}
    nodes = {n["id"]: n for n in steps["nodes"]}
    def part_uid(key):
        return str(uuid.uuid5(namespace, key) if namespace else uuid.uuid4())
    uid = {key: part_uid("node:" + key) for key in nodes}
    parts = []

    def part(key, kind, model, links):
        label, inputs, outputs, node_type, icon = TYPES[kind]
        if kind in (EBOOK, LOG_IMAGE):
            outputs=len(links)
        elif outputs is None:
            outputs = native_outputs(kind,model)
        parts.append(dict(id=key, name="", label=label, element=kind,
                          inputs=inputs, outputs=outputs, type=node_type, icon=icon,
                          x=80, y=60 + 90 * len(parts), settings=model,
                          links=[{"input": 1, "output": n, "target": uid[target]}
                                             for n, target in links if target is not None]))

    first = steps["start"]
    if nodes[first].get("native") in NATIVE_TYPES and NATIVE_TYPES[nodes[first]["native"]][1] == 0:
        pass  # The native video input is emitted with its own ports below.
    elif nodes[first].get("op") == "Copy file" and nodes[first]["next"] is not None:
        part(uid[first], INPUT, {}, [(1, nodes[first]["next"])])
        nodes.pop(first)
    else:
        part(part_uid("input"), INPUT, {}, [(1, first)])
    for key, node in nodes.items():
        if node.get("native") in NATIVE_TYPES:
            part(uid[key], node["native"], deepcopy(node["model"]),
                 [(int(port), target) for port, target in node["ports"].items()])
        elif node.get("op") == "Copy file" and node.get("next") is None:
            part(uid[key], COMPLETE, {}, [])
        elif node.get("condition") in ("Original name ends with", "Original name contains") and SUFFIX.fullmatch(node["value"]):
            pattern = "*" + node["value"] + ("*" if node["condition"] == "Original name contains" else "")
            part(uid[key], MATCH, {"value": pattern}, [(1, node["yes"]), (2, node["no"])])
        elif "fail" in node:
            part(uid[key], FAIL, {"reason": node["fail"]}, [])
        else:
            raise ValueError(f"Node {key} has no supported Noctiflux equivalent")
        if node.get("error"):
            parts[-1]["error_link"] = {"input":1, "output":-1, "target":uid[node["error"]]}
    return dict(name=name, kind="process", revision=1, description="", icon="fas fa-file",
                properties={"fields": [], "variables": {}}, steps=parts)
