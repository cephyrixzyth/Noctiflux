"""A deferred FFmpeg stream plan for supported builder elements."""
import agent_workspace
import child_process
import copy
import compute
import json
import math
import os
import re
import tempfile
import shutil
import shlex
import subprocess
import sys
import time
from contextlib import ExitStack, contextmanager
from ctypes import c_float
from functools import partial
from dataclasses import dataclass
from fractions import Fraction
from hashlib import file_digest
from pathlib import Path

from media_ops import INPUT_OPTIONS, encoder_device_args, planned_video_filters, subtitle_input, burn_subtitle_file, burn_subtitle_filter, ffmpeg_with_progress, ffmpeg_affinity_options
import native_optimize
import native_builder_hardware
import video_looks
from native_builder_model import builder_language, parsed_interlace, script_builder_model, source_model
from native_media import NativeMediaFailure, TRIM_END_CREDITS as CREDITS
from media_subtitle_codecs import is_image_subtitle, subtitle_output_codec
START = "build.start"
MKV = "build.remux_to_mkv"
REMUX_FORMATS = {"build.remux_to_" + suffix.lower(): extension for suffix, extension in
                 (("MP4","mp4"), ("Mkv","mkv"), ("Mov","mov"), ("Mxf","mxf"), ("TS","ts"), ("Webm","webm"))}
REMOVE = "build.language_remover"
LANGUAGE = "build.audio_set_language"
GENERATE_SUBTITLE = "build.subtitle_generator"
TRANSLATE_SUBTITLE = "build.subtitle_translator"
RESOLVE_SUBTITLE = "build.subtitle_resolver"
SYNC_SUBTITLE = "build.subtitle_sync"
IMAGE_SUBTITLE = "build.image_subtitle_converter"
SUBTITLE_LANGUAGE = "build.subtitle_detect_language"
BURN_SUBTITLE = "build.subtitle_burn_in"
ADD_AUDIO = "build.audio_add_track"
FIELD_AUDIO = "build.legacy_audio_converter"
AUDIO = "build.audio_convert"
AUDIO_LANGUAGE = "build.audio_language_converter"
LEGACY_VIDEO_CODEC = "build.legacy_video_codec"
VIDEO_BITRATE = "build.legacy_video_bitrate"
VIDEO = "build.video_bitrate_encode"
CUSTOM_VIDEO_FILTER = "build.custom_video_filter"
AUDIO_PROFILER = "build.audio_profiler"
REPLACE_PARAMETERS = "build.parameter_replacer"
COMSKIP = "build.comskip_chapters"
MANUAL_VIDEO = "build.video_manual"
MANUAL_DEFAULT = "hevc_nvenc -preset hq -crf 23"
SET_DEVICE = "build.set_device"
GPU_SELECTOR = "build.gpu_selector"
X265_POOLS = "build.x265_pools"
AUTO_CHAPTERS = "build.auto_chapters"
PRORES = "build.prores"
VIDEO_ENCODE = "build.video_encode"
ENCODE_SPEEDS = ("veryslow","slower","slow","medium","fast","faster","veryfast","superfast","ultrafast")
SIMPLE = "build.video_encode_simple"
SIMPLE_CODECS = ("h264", "h265", "h265 8BIT", "h265 10BIT", "av1", "av1 10BIT", "vp9")
OPTIMIZED_MANUAL = "build.video_encode_optimized_manual"
OPTIMIZED = "build.video_encode_optimized"
CHANGE_LANGUAGE = "build.change_language_code"
ADJUST_VOLUME = "build.audio_adjust_volume"
NORMALIZE = "build.audio_normalization"
SET_FPS = "build.set_fps"
SCALER = "build.scaler"
ASPECT_RATIO = "build.aspect_ratio"
DENOISE = "build.denoise"
DEINTERLACE = "build.deinterlace"
CLUSTER_CROP = "build.crop_black_bars_clustered"
CROP = "build.crop_black_bars"
TRIM = "build.trim_silence"
METADATA_REMOVER = "build.metadata_remover"
HDR_TO_SDR = "build.hdr_to_sdr"
STANDARDIZE_DOVI = "build.standardize_dolby_vision"
STRIP_DOVI = "build.strip_dovi"
CUSTOM_PARAMETERS = "build.custom_parameters"
DISABLE_METADATA = "build.omit_tool_metadata"
METADATA_FIELDS = ("video","audio","subtitle","remove_images","remove_title","remove_language","remove_additional_metadata")
TRIM_CLIP = "build.trim"
DURATION_START = "build.duration_start"
VIDEO_TAG = "build.video_tag"
REMOVE_ATTACHMENTS = "build.remove_attachments"
DETECT_AUDIO_LANGUAGE = "build.audio_detect_language"
PRE_EXECUTE = "build.pre_execute"
MERGE_SUBTITLE = "build.subtitle_track_merge"
WATERMARK = "build.watermark"
ADD_INPUT = "build.add_input_file"
TRACK_SORTER = "build.track_sorter"
TRACK_REMOVER = "build.track_remover"
LEGACY_TRACK_REMOVER = "build.legacy_audio_track_remover"
FORMAT_REMOVER = "build.subtitle_format_remover"
SUBTITLE_FORMATS = set("mov_text ssa ass xsub dvbsub dvdsub dvb_teletext hdmv_pgs_subtitle text subrip srt ttml webvtt".split())
ORIGINAL_DEFAULT = "build.default_original_language"
LANGUAGE_FROM_TITLE = "build.set_language_from_title"
KEEP_ORIGINAL = "build.keep_original_language"
SET_FORCED = "build.set_forced"
TRACK_FLAGS = "build.set_track_flags"
SET_DEFAULT = "build.set_default_track"
CLEAR_DEFAULT = "build.legacy_subtitle_clear_default"
HAS_SUBTITLES = "build.has_subtitles"
TITLES = "build.set_track_titles"
EXECUTOR = "build.run"
TYPES = {kind: (label, 1, outputs, typ, "fas fa-film") for kind,label,outputs,typ in [
    (START,"FFmpeg Builder: Start",1,4),
    (REMOVE,"FFmpeg Builder: Language Remover",2,6), (LANGUAGE,"FFmpeg Builder: Set Language",2,6),
    (AUDIO,"FFmpeg Builder: Audio Convert",2,6), (AUDIO_LANGUAGE,"FFmpeg Builder: Audio Language Converter",2,6),
    (SIMPLE,"FFmpeg Builder: Video Encode",1,6), (OPTIMIZED_MANUAL,"FFmpeg Builder: Video Encode Optimized Manual",2,6), (OPTIMIZED,"FFmpeg Builder: Video Encode Optimized",2,6), (NORMALIZE,"FFmpeg Builder: Audio Normalization",2,6),
    (DEINTERLACE,"FFMPEG Builder: Deinterlace",2,6), (CROP,"FFmpeg Builder: Crop Black Bars",2,6), (CLUSTER_CROP,"FFMPEG Builder: Crop Black Bars (Clustered)",2,6), (TRIM,"FFmpeg Builder: Trim Silence",2,6),
    (TITLES,"FFmpeg Builder: Set Track Titles",2,6), (VIDEO,"FFmpeg Builder: Bitrate Encode",1,6), (EXECUTOR,"FFmpeg Builder: Executor",2,5)
]}
for kind, extension in REMUX_FORMATS.items():
    TYPES[kind] = ("FFmpeg Builder: Remux to " + extension.upper(), 1, 1, 6, "svg:" + extension)
TYPES[CREDITS] = ("FFMPEG Builder: Trim End Credits", 1, 2, 6, "fas fa-cut")
TYPES[VIDEO_ENCODE] = ("FFmpeg Builder: Video Encode",1,1,6,"far fa-file-video")
TYPES[HDR_TO_SDR] = ("FFmpeg Builder: HDR to SDR",1,2,6,"far fa-file-video")
TYPES[STANDARDIZE_DOVI] = ("FFMPEG Builder: Standardize Dolby Vision", 1, 2, 6, "fas fa-sliders-h")
TYPES[STRIP_DOVI] = ("FFMPEG Builder: Strip Dolby Vision (DOVI)", 1, 2, 6, "fas fa-film")
TYPES[CUSTOM_PARAMETERS] = ("FFMPEG Builder: Custom Parameters", 1, 1, 6, "fas fa-plus-square")
TYPES[DISABLE_METADATA] = ("FFMPEG Builder: Disable Noctiflux Metadata", 1, 1, 6, "fas fa-comment-slash")
TYPES[METADATA_REMOVER] = ("FFmpeg Builder: Metadata Remover", 1, 1, 6, "fas fa-remove-format")
TYPES[CUSTOM_VIDEO_FILTER] = ("FFmpeg Builder: Custom Video Filter", 1, 1, 6, "fas fa-filter")
TYPES.update(video_looks.TYPES)
TYPES[GENERATE_SUBTITLE] = ("FFmpeg Builder: Subtitle Generator",1,2,6,"fas fa-closed-captioning")
TYPES[TRANSLATE_SUBTITLE] = ("FFmpeg Builder: Subtitle Translator",1,2,6,"fas fa-language")
TYPES[RESOLVE_SUBTITLE] = ("FFmpeg Builder: Subtitle Resolver",1,2,6,"fas fa-closed-captioning")
TYPES[SYNC_SUBTITLE] = ("FFmpeg Builder: Subtitle Sync",1,2,6,"fas fa-clock")
TYPES[IMAGE_SUBTITLE] = ("FFmpeg Builder: Image Subtitle Converter",1,2,6,"fas fa-closed-captioning")
TYPES[SUBTITLE_LANGUAGE] = ("FFmpeg Builder: Subtitle Detect Language",1,2,6,"fas fa-language")
TYPES[BURN_SUBTITLE] = ("FFmpeg Builder: Subtitle Burn In",1,2,6,"fas fa-fire")
TYPES[ADD_AUDIO] = ("FFmpeg Builder: Audio Add Track",1,2,6,"fas fa-volume-off")
TYPES[FIELD_AUDIO] = ("FFmpeg Builder: Audio Converter",1,2,6,"fas fa-comments")
TYPES[AUDIO_PROFILER] = ("FFmpeg Builder: Audio Profiler",1,2,6,"fas fa-volume-up")
TYPES[REPLACE_PARAMETERS] = ("FFmpeg Builder: Parameter Replacer",1,1,6,"fas fa-exchange-alt")
TYPES[COMSKIP] = ("FFmpeg Builder: Comskip Chapters", 1, 2, 6, "far fa-file-video")
TYPES[MANUAL_VIDEO] = ("FFmpeg Builder: Video Encode Manual", 1, 1, 6, "far fa-file-video")
TYPES[SET_DEVICE] = ("FFmpeg Builder: Set Device", 1, 1, 6, "fas fa-plug")
TYPES[GPU_SELECTOR] = ("FFmpeg Builder: GPU Selector", 1, 1, 6, "fas fa-microchip")
TYPES[X265_POOLS] = ("FFMPEG Builder: x265 Pools", 1, 1, 6, "fas fa-microchip")
TYPES[AUTO_CHAPTERS] = ("FFMPEG Builder: Auto Chapters", 1, 2, 6, "fas fa-video")
TYPES[LEGACY_VIDEO_CODEC] = ("FFMPEG Builder: Video Codec", 1, 2, 6, "fas fa-video")
TYPES[VIDEO_BITRATE] = ("FFMPEG Builder: Video Bitrate", 1, 1, 6, "fas fa-video")
TYPES[PRORES] = ("FFMPEG Builder: Prores", 1, 1, 6, "fas fa-video")
TYPES[TRIM_CLIP] = ("FFMPEG Builder: Trim", 1, 2, 6, "fas fa-cut")
TYPES[DURATION_START] = ("FFMPEG Builder: Duration/Start", 1, 2, 6, "fas fa-clock")
TYPES[VIDEO_TAG] = ("FFmpeg Builder: Video Tag", 1, 1, 6, "fas fa-tag")
TYPES[REMOVE_ATTACHMENTS] = ("FFmpeg Builder: Remove Attachments", 1, 1, 6, "fas fa-paperclip")
TYPES[DETECT_AUDIO_LANGUAGE] = ("FFmpeg Builder: Audio Detect Language",1,2,6,"fas fa-language")
TYPES[PRE_EXECUTE] = ("FFMPEG Builder: Pre-Execute",1,1,6,"fas fa-mortar-pestle")
TYPES[MERGE_SUBTITLE] = ("FFMPEG Builder: Subtitle Track Merge",1,2,6,"fas fa-comment-medical")
TYPES[WATERMARK] = ("FFMPEG Builder: Watermark",1,1,6,"far fa-copyright")
TYPES[ADD_INPUT] = ("FFmpeg Builder: Add Input File",1,2,6,"fas fa-plus")
TYPES[TRACK_SORTER] = ("FFmpeg Builder: Track Sorter", 1, 2, 6, "fas fa-sort-alpha-down")
TYPES[TRACK_REMOVER] = ("FFMPEG Builder: Track Remover", 1, 2, 6, "fas fa-eraser")
TYPES[LEGACY_TRACK_REMOVER] = ("FFMPEG Builder: Track Remover (Obsolete)", 1, 2, 6, "fas fa-eraser")
TYPES[FORMAT_REMOVER] = ("FFMPEG Builder: Subtitle Format Remover", 1, 2, 6, "fas fa-comment")
TYPES[ORIGINAL_DEFAULT] = ("FFMPEG Builder: Default Original Language", 1, 2, 6, "fas fa-globe")
TYPES[CHANGE_LANGUAGE] = ("FFMPEG Builder: Change Language Code", 1, 2, 6, "fas fa-language")
TYPES[ADJUST_VOLUME] = ("FFMPEG Builder: Audio Adjust Volume", 1, 2, 6, "fas fa-volume-up")
TYPES[DENOISE] = ("FFMPEG Builder: Denoise", 1, 1, 6, "fas fa-video")
TYPES[SCALER] = ("FFMPEG Builder: Video Scaler", 1, 2, 6, "fas fa-expand")
TYPES[ASPECT_RATIO] = ("FFMPEG Builder: Aspect Ratio", 1, 2, 6, "fas fa-percent")
TYPES[SET_FPS] = ("FFMPEG Builder: Set FPS", 1, 2, 6, "fas fa-stopwatch")
TYPES[LANGUAGE_FROM_TITLE] = ("FFMPEG Builder: Set Language From Title", 1, 2, 6, "fas fa-language")
TYPES[KEEP_ORIGINAL] = ("FFMPEG Builder: Keep Original Language", 1, 2, 6, "fas fa-globe")
TYPES[SET_FORCED] = ("FFMPEG Builder: Set Forced", 1, 2, 6, "fas fa-hammer")
TYPES[TRACK_FLAGS] = ("FFMPEG Builder: Set Track Flags", 1, 2, 6, "fas fa-flag-checkered")
TYPES[SET_DEFAULT] = ("FFMPEG Builder: Set Default Track", 1, 2, 6, "fas fa-flag")
TYPES[CLEAR_DEFAULT] = ("FFmpeg Builder: Subtitle Clear Default", 1, 2, 6, "fas fa-comment-slash")
TYPES[HAS_SUBTITLES] = ("FFmpeg Builder: Has Subtitles", 1, 2, 6, "fas fa-closed-captioning")
STATE = object()
START_PLAN_CACHE = object()
COMSKIP_TOOLS = object()
COMSKIP_TOOL_NAMES = {"comskip", "comskipini", "comskip.ini"}
STREAM_TYPES = {"Both": ("audio","subtitle"), "Audio": ("audio",), "Subtitle": ("subtitle",)}
TEXT_SIDECAR_FORMATS = (
    "aqtitle,ass,jacosub,microdvd,pjs,realtext,sami,srt,stl,"
    "subviewer,subviewer1,tedcaptions,vplayer,webvtt"
)
CONTAINERS = {"mkv":"matroska","mp4":"mp4","m4v":"mp4","mov":"mov","ts":"mpegts","avi":"avi",
              "webm":"webm","mxf":"mxf","mpg":"mpeg","mpeg":"mpeg","flv":"flv"}


def canon(language):
    language = str(language or "").strip().lower()
    return LANGUAGE_ALIASES.get(language,language)


def language_matches(expression, language, variables, *, use_original_codes=False):
    from file_properties import string_matches
    negate = expression.startswith("!")
    term = expression[1:] if negate else expression
    if re.fullmatch(r"/[a-zA-Z-]+(?:\|[a-zA-Z-]+)*/", term):
        matched = any(language_matches(item, language, variables, use_original_codes=use_original_codes)
                      for item in term[1:-1].split("|"))
    else:
        original = variables.get("OriginalLanguage")
        if isinstance(original, str) and original.strip():
            term = re.sub("OriginalLanguage", lambda _: original, term, flags=re.IGNORECASE)
            term = term.replace("original", original).replace("orig", original)
        value = language or ""
        matched = term.casefold() == value.casefold()
        if not matched and term.strip():
            normalized = canon(value)
            name = LANGUAGE_NAMES.get(normalized)
            if use_original_codes:
                iso3, iso1 = original_language_codes(value)
                aliases = (value, iso3, iso1, name)
            else:
                aliases = [normalized, name]
                aliases.extend(alias for alias, code in LANGUAGE_ALIASES.items() if code == normalized)
            if re.fullmatch(r"[a-zA-Z][a-zA-Z(){}-]*", term):
                term = "=" + term
            matched = any(alias and string_matches(term, alias) for alias in aliases)
    return matched != negate


def code(value):
    return isinstance(value,str) and re.fullmatch("[a-z]{2,3}|orig",value) is not None


def integer(value,minimum,maximum):
    return type(value) is int and minimum <= value <= maximum


def replacement_tokens(text):
    tokens = []
    current = []
    quoted = False
    for char in text:
        if char == '"':
            quoted = not quoted
        elif not quoted and char.isspace():
            if current:
                tokens.append("".join(current))
                current.clear()
        else:
            current.append(char)
    if current:
        tokens.append("".join(current))
    return tokens


def replace_parameters(arguments,rules):
    result = list(arguments)
    for rule in rules:
        pattern = replacement_tokens(rule["Key"])
        if not pattern:
            continue
        replacement = replacement_tokens(rule["Value"])
        index = 0
        while index <= len(result)-len(pattern):
            if result[index:index+len(pattern)] == pattern:
                result[index:index+len(pattern)] = replacement
                index += len(replacement)
            else:
                index += 1
    return result


METADATA_OPTION = r"-metadata(?::s(?::[vas])?(?::[0-9]+)?)?"
MISPLACED_METADATA_QUOTE = re.compile(
    rf'(?P<quoted>"[^"]*")|(?<!\S)(?P<option>{METADATA_OPTION})\s+'
    r'(?P<key>[a-zA-Z0-9_.-]+)=\s*"(?P<value>[^"\r\n]*)"(?=\s|$)'
)


def split_custom_parameter_tokens(parameters):
    return [part[1:-1] if part.startswith('"') and part.endswith('"') else part
            for part in re.split(r'("[^"]+"|[^\s"]+)', parameters) if part.strip()]


def parse_custom_parameters(parameters):
    return validate_custom_parameter_tokens(split_custom_parameter_tokens(parameters))


def builder_custom_parameters(parameters):
    """Recognize a misplaced metadata quote while validating every output option."""
    def normalize(match):
        if match["quoted"] is not None:
            return match[0]
        return f'{match["option"]} "{match["key"]}={match["value"]}"'

    normalized = MISPLACED_METADATA_QUOTE.sub(normalize, parameters)
    if normalized != parameters:
        parse_custom_parameters(normalized)
        return split_custom_parameter_tokens(parameters), True
    return parse_custom_parameters(parameters), False


def encoder_custom_parameters(plan):
    if plan.get("malformed_metadata_quote"):
        raise NativeMediaFailure(
            "FFmpeg Builder failed: quote the complete custom metadata argument, including its key and equals sign.",
            reported_reason="Video encoding failed. See the log for details.",
        )
    return plan.get("custom_parameters") or ()


def validate_custom_parameter_tokens(tokens):
    if len(tokens) % 2:
        raise ValueError("Each custom output option requires a value")
    for option, value in zip(tokens[::2], tokens[1::2]):
        if re.fullmatch(METADATA_OPTION, option):
            pattern = r"[a-zA-Z0-9_.-]+=[^\x00]*"
        elif re.fullmatch(r"-(?:max_muxing_queue_size|threads|g|bf|ar|ac)(?::(?:[vas](?::[0-9]+)?|[0-9]+))?", option):
            pattern = r"[0-9]+"
        elif re.fullmatch(r"-b:[vas](?::[0-9]+)?", option):
            pattern = r"[0-9]+(?:\.[0-9]+)?[kKmMgG]?"
        elif re.fullmatch(r"-(?:codec|c)(?::(?:[vas](?::[0-9]+)?|[0-9]+))?", option):
            pattern = r"[a-zA-Z0-9_]+"
        elif re.fullmatch(r"-disposition(?::(?:[vasdt](?::[0-9]+)?|[0-9]+))?", option):
            pattern = r"(?:0|[+-]?[a-z_]+(?:[+-][a-z_]+)*)"
        elif re.fullmatch(r"-crf(?::(?:v(?::[0-9]+)?|[0-9]+))?", option):
            pattern = r"[0-9]+(?:\.[0-9]+)?"
        elif option == "-movflags" or re.fullmatch(r"-(?:preset|pix_fmt|tune|profile|level)(?::(?:[va](?::[0-9]+)?|[0-9]+))?", option):
            pattern = r"[+a-zA-Z0-9_.-]+"
        else:
            raise ValueError("Unsupported custom output option: " + option)
        if not re.fullmatch(pattern, value):
            raise ValueError("Invalid value for custom output option: " + option)
    return tokens


def validate(kind,model):
    if kind not in TYPES or not isinstance(model,dict):
        raise ValueError("Unknown FFmpeg builder element or invalid model")
    if kind == OPTIMIZED_MANUAL:
        model = dict(model)
        parameters = model.pop("encoding_parameters",None)
        if parameters is not None and not isinstance(parameters, str):
            raise ValueError("Encoding parameters must be text")
        native_optimize.validate({"mode":0,**model},encoder_resolved=False,manual=True)
        return
    if kind == OPTIMIZED:
        native_optimize.validate(model,encoder_resolved=False)
        return
    fields = {
        **video_looks.FIELDS,
        TRIM_CLIP: ("trim_start", "trim_end"),
        HDR_TO_SDR: (), STRIP_DOVI: (), STANDARDIZE_DOVI: ("remove_hdr_ten_plus","use_crop_fix"), CUSTOM_PARAMETERS: ("parameters","force_encode"), DISABLE_METADATA: ("disable",), METADATA_REMOVER: METADATA_FIELDS, REMOVE_ATTACHMENTS: (), VIDEO_TAG: ("tag",), DURATION_START: ("duration","start"),
        KEEP_ORIGINAL: ("stream_type", "additional_languages", "keep_only_first", "first_if_none", "treat_empty_as_original"),
        SET_FORCED: ("custom_track_selection","track_selection_options"),
        LANGUAGE_FROM_TITLE: ("stream_type",), TRACK_FLAGS: ("stream_type","default","forced","hearing_impaired","custom_track_selection","track_selection_options"),
        DETECT_AUDIO_LANGUAGE: ("max_samples","sample_duration_seconds","min_split_duration_seconds"),
        PRE_EXECUTE: ("code",),
        MERGE_SUBTITLE: ("subtitles","match_filename","pattern","use_source_directory","title","language","default","forced","hearing_impaired","delete_afterwards"),
        WATERMARK: ("image","opacity","position","width","height","x_pos","y_pos"),
        ADD_INPUT: ("pattern","use_source_directory"),
        TRACK_SORTER: ("stream_type","sorters","set_first_default"),
        TRACK_REMOVER: ("stream_type","custom_track_selection","track_selection_options"),
        LEGACY_TRACK_REMOVER: ("stream_type","remove_all","remove_index","pattern","match_type","UseLanguageCode","not_matching"),
        ORIGINAL_DEFAULT: ("stream_type","make_first"), SET_DEFAULT: ("stream_type","language","index"), FORMAT_REMOVER: ("remove_all","subtitles_to_remove"), CLEAR_DEFAULT: ("leave_forced","set_forced_default"),
        HAS_SUBTITLES: ("subtitle_type","languages","include_deleted"),
        START: (), **dict.fromkeys(REMUX_FORMATS, ()), "build.remux_to_mp4": ("use_hvc1",), LANGUAGE: ("stream_type","language"), REMOVE: ("stream_type","languages","not_matching"),
        GENERATE_SUBTITLE: ("full_subtitles","force_subtitles","language"),
        TRANSLATE_SUBTITLE: ("source_language","target_language"),
        RESOLVE_SUBTITLE: ("languages","remove_others","type_standard","type_forced","type_sdh","convert_image_subtitles","default_track","default_language","default_forced"),
        SYNC_SUBTITLE: ("sync_all","languages","max_offset_seconds","fix_framerate","convert_to_srt"),
        IMAGE_SUBTITLE: ("convert_all","languages"),
        SUBTITLE_LANGUAGE: (),
        BURN_SUBTITLE: ("custom_track_selection","track_selection_options"),
        ADD_AUDIO: ("codec","channels","language","bitrate","bitrate_per_channel","sample_rate","remove_title","new_title","title_separator","index","filter","custom_track_selection","track_selection_options"),
        FIELD_AUDIO: ("codec","pcm_format","channels","bitrate","bitrate_per_channel","field","pattern","not_matching"),
        AUDIO: ("codec","pcm_format","channels","bitrate","bitrate_per_channel","sample_rate","custom_track_selection","track_selection_options"),
        AUDIO_LANGUAGE: ("languages","remove_others","codec","channels","bitrate"),
        CUSTOM_VIDEO_FILTER: ("filter","hardware_filter"),
        AUDIO_PROFILER: (),
        REPLACE_PARAMETERS: ("replacements",),
        COMSKIP: ("run_comskip_if_no_edl",),
        MANUAL_VIDEO: ("parameters",),
        SET_DEVICE: ("device",),
        GPU_SELECTOR: ("index",),
        X265_POOLS: ("pool_size", "use_processor_count"),
        AUTO_CHAPTERS: ("minimum_length","percent","replace_existing","rename_existing","chapter_name_format","hardware_decoding"),
        LEGACY_VIDEO_CODEC: ("video_codec","video_codec_parameters","force","disable_other_video_streams"),
        VIDEO_BITRATE: ("bitrate", "percent"),
        PRORES: ("encoder","profile","quality","pixel_format"),
        VIDEO_ENCODE: ("encoder","codec","quality","speed"),
        SIMPLE: ("encoder","codec","quality","speed"),
        CHANGE_LANGUAGE: ("replacements",),
        ADJUST_VOLUME: ("volume_percent","all_audio","pattern","not_matching"),
        NORMALIZE: ("all_audio","pattern","not_matching","mode","TwoPass","target","target_loudness","loudness_range","true_peak"),
        DENOISE: ("strength",),
        SCALER: ("resolution", "force", "only_if_larger"),
        ASPECT_RATIO: ("aspect_ratio","adjustment_mode","custom_width","custom_height"),
        CLUSTER_CROP: ("detection_mode","analysis_frames","min_crop_difference","consistency_threshold","cropdetect_limit","cropdetect_round","cluster_tolerance_percent","min_crop_resolution_percent","significant_alternative_crop_percent"),
        SET_FPS: ("fps","only_if_higher"), DEINTERLACE: ("mode",), CROP: ("cropping_threshold",), CREDITS: ("min_credits_duration", "padding"), TRIM: ("minimum_silence_duration","silence_threshold_db"),
        TITLES: ("stream_type","format","separator","commentary_format"),
        VIDEO: ("codec","encoder","bitrate"), EXECUTOR: ("hardware_decoding","strictness","keep_model","refresh_metadata")
    }
    unknown = set(model) - set(fields[kind])
    if unknown:
        raise ValueError("Unsupported builder setting(s): " + ", ".join(sorted(unknown)))
    if kind == CUSTOM_PARAMETERS and model.get("parameters") is not None and not isinstance(model["parameters"], str):
        raise ValueError("Parameters must be text")
    if kind == CUSTOM_PARAMETERS:
        parameters = model.get("parameters") or ""
        if "{" not in parameters:
            builder_custom_parameters(parameters)
    if kind in (TRACK_REMOVER, TRACK_FLAGS, SET_FORCED, AUDIO, BURN_SUBTITLE, ADD_AUDIO):
        if model.get("stream_type") is not None and not isinstance(model["stream_type"], str):
            raise ValueError("StreamType must be text")
        options = model.get("track_selection_options") or []
        if not isinstance(options, list):
            raise ValueError("TrackSelectionOptions must be a list")
        for option in options:
            if (not isinstance(option, dict) or not isinstance(option.get("Key"), str)
                    or not isinstance(option.get("Value"), str)
                    or option["Key"].lower() not in ("codec", "title", "index", "channels", "language", "bitrate")):
                raise ValueError("Unsupported track selection condition")
    if kind == TRACK_FLAGS and any(model.get(key) is not None and not isinstance(model[key], str)
                                   for key in ("default", "forced", "hearing_impaired")):
        raise ValueError("Track flag actions must be text")
    if kind == LEGACY_TRACK_REMOVER:
        if not isinstance(model.get("pattern") or "", str) or not isinstance(model.get("stream_type") or "", str):
            raise ValueError("Pattern and StreamType must be text")
        if not integer(model.get("remove_index", 0), -2147483648, 2147483647):
            raise ValueError("RemoveIndex must be an integer")
        if model.get("match_type", 0) not in (0, 1, 2, 3, "Title", "Language", "Codec"):
            raise ValueError("Unsupported track match type")
    if kind in (SET_DEFAULT, ORIGINAL_DEFAULT):
        if (model.get("stream_type") not in (None, "", "Audio", "Subtitle", "Both")
                or not isinstance(model.get("language") or "", str)
                or not integer(model.get("index", 0), -2147483648, 2147483647)):
            raise ValueError("Invalid default track settings")
    if kind == FORMAT_REMOVER and model.get("subtitles_to_remove") is not None:
        formats = model["subtitles_to_remove"]
        if not isinstance(formats, list) or not all(isinstance(value, str) for value in formats):
            raise ValueError("SubtitlesToRemove must be a list of format names")
    if kind in (DURATION_START, TRIM_CLIP):
        from native_media import duration_ticks
        for value in model.values():
            if not isinstance(value,str):
                raise ValueError("Start and Duration must be TimeSpan strings")
            duration_ticks(value)
    if kind == VIDEO_TAG and model.get("tag") is not None and not isinstance(model["tag"],str):
        raise ValueError("Tag must be a string")
    if kind == HAS_SUBTITLES:
        languages = model.get("languages")
        if languages is not None and (not isinstance(languages,list) or
                                      any(x is not None and not isinstance(x,str) for x in languages)):
            raise ValueError("Languages must be a list of subtitle language expressions")
        if model.get("subtitle_type") is not None and not isinstance(model["subtitle_type"],str):
            raise ValueError("SubtitleType must be a string")
    if kind == LANGUAGE and any(value is not None and not isinstance(value, str) for value in model.values()):
        raise ValueError("Stream type and language must be text")
    if kind == REMOVE:
        languages = model.get("languages")
        if languages is not None and (not isinstance(languages, list) or not all(isinstance(x,str) for x in languages)):
            raise ValueError("Languages must be a list of strings")
    if kind == ADD_AUDIO:
        if model.get("codec","aac") not in (None,"","ORIGINAL","aac","ac3","dts","eac3","mp3","opus","mlp"):
            raise ValueError("Unsupported added audio track codec")
        if type(model.get("index",1)) is not int or model.get("channels",2) not in (0,1,2,6,8):
            raise ValueError("Invalid audio track index or channel count")
    if kind == DETECT_AUDIO_LANGUAGE and any(type(value) is not int for value in model.values()):
        raise ValueError("Audio language sampling settings must be integers")
    if kind == AUDIO_LANGUAGE:
        languages = model.get("languages")
        if languages is not None and (not isinstance(languages, list) or not all(isinstance(lang, str) for lang in languages)):
            raise ValueError("Languages must be a list of strings")
    for flag in (*METADATA_FIELDS,"sync_all","fix_framerate","convert_to_srt","use_crop_fix","remove_hdr_ten_plus","only_if_higher","make_first","remove_all","force_encode","disable","refresh_metadata","leave_forced","set_forced_default","use_hvc1","include_deleted","not_matching","remove_others","custom_track_selection","bitrate_per_channel"):
        if flag in model and type(model[flag]) is not bool:
            raise ValueError("Expected boolean " + flag)
    if kind in (AUDIO,FIELD_AUDIO,AUDIO_LANGUAGE):
        codecs = {"aac","ac3","dts","eac3","flac","opus"} if kind == AUDIO_LANGUAGE else {*AUDIO_ENCODERS, "pcm"}
        codec = model.get("codec","aac" if kind == FIELD_AUDIO else None)
        if kind in (AUDIO,FIELD_AUDIO) and isinstance(codec, str):
            codec = codec.lower()
        if not (kind == AUDIO and codec is None) and (not isinstance(codec, str) or codec not in codecs):
            raise ValueError("Unsupported audio codec")
        channels = model.get("channels", 0)
        valid_channels = integer(channels, 0, 8) or (kind in (AUDIO,FIELD_AUDIO) and channels == 1000)
        if not valid_channels or not integer(model.get("bitrate",0),0,2048):
            raise ValueError("Invalid audio channels or bitrate")
    if kind in (AUDIO,FIELD_AUDIO):
        if not re.fullmatch(r"pcm_(?:s8|s(?:16|24|32|64)(?:le|be)|f(?:16le|24le|32le|32be|64le|64be))", str(model.get("pcm_format","pcm_s16le"))):
            raise ValueError("Unsupported PCM format")
        if model.get("sample_rate",0) not in (0,1,8000,16000,22050,24000,32000,44100,48000,88200,96000,176400,192000):
            raise ValueError("Unsupported audio sample rate")
    if kind == CUSTOM_VIDEO_FILTER and (not isinstance(model.get("filter") or "",str) or type(model.get("hardware_filter",False)) is not bool):
        raise ValueError("Expected filter text and a hardware filter switch")
    if kind == COMSKIP and type(model.get("run_comskip_if_no_edl",False)) is not bool:
        raise ValueError("Expected a Comskip detection switch")
    if kind == MANUAL_VIDEO and model.get("parameters") is not None and not isinstance(model["parameters"],str):
        raise ValueError("Expected video encoding parameters")
    if kind == SET_DEVICE and model.get("device") is not None and not isinstance(model["device"],str):
        raise ValueError("Expected a device name or path")
    if kind == GPU_SELECTOR and type(model.get("index",1)) is not int:
        raise ValueError("GPU index must be an integer")
    if kind == X265_POOLS and (type(model.get("pool_size", 6)) is not int
                               or type(model.get("use_processor_count", True)) is not bool):
        raise ValueError("Expected integer pool size and boolean processor count setting")
    if kind == LEGACY_VIDEO_CODEC:
        if any(not isinstance(model.get(key) or "", str) for key in ("video_codec", "video_codec_parameters")):
            raise ValueError("Video codec and encoder parameters must be text")
    if kind == VIDEO_BITRATE:
        rate = model.get("bitrate", 0)
        if type(rate) not in (int, float) or not math.isfinite(rate) or rate < 0 or type(model.get("percent", False)) is not bool:
            raise ValueError("Expected a nonnegative bitrate and a boolean percentage setting")
    if kind == PRORES:
        encoder = model.get("encoder")
        if encoder is not None and not (isinstance(encoder, str) or type(encoder) is int
                                        or type(encoder) is float and math.isfinite(encoder)):
            raise ValueError("ProRes encoder must be text or a finite number")
        if not all(type(model.get(key, 0)) is int for key in ("profile", "quality")):
            raise ValueError("ProRes profile and quality must be integers")
        if model.get("pixel_format") is not None and not isinstance(model["pixel_format"], str):
            raise ValueError("ProRes pixel format must be text")
    if kind == VIDEO_ENCODE:
        if model.get("codec") is not None and not isinstance(model["codec"], str):
            raise ValueError("Video codec must be text")
        if model.get("speed","medium") not in ENCODE_SPEEDS or not integer(model.get("quality",28),0,51):
            raise ValueError("Invalid video encoding speed or quality")
    if kind == SIMPLE:
        codec = model.get("codec","h264")
        encoder = model.get("encoder")
        if codec not in SIMPLE_CODECS or (encoder is not None and not isinstance(encoder,str)):
            raise ValueError("Unsupported codec or encoder for a video quality preset")
        if not integer(model.get("quality",5),1,9) or not integer(model.get("speed",3),1,5):
            raise ValueError("Simple encoding accepts Quality 1–9 and Speed 1–5")
    if kind == KEEP_ORIGINAL:
        additional = model.get("additional_languages")
        if additional is not None and (not isinstance(additional, list) or not all(isinstance(x,str) for x in additional)):
            raise ValueError("Additional languages must be a list of strings")
    if kind in (CHANGE_LANGUAGE,REPLACE_PARAMETERS,TRACK_SORTER):
        replacements = model.get("sorters" if kind == TRACK_SORTER else "replacements")
        if replacements is not None and (not isinstance(replacements, list) or any(
                not isinstance(pair, dict) or not all(isinstance(pair.get(key), str) for key in ("Key", "Value"))
                for pair in replacements)):
            raise ValueError("Replacements must be a list of text key-value pairs")
    if kind == ADJUST_VOLUME:
        if not integer(model.get("volume_percent", 0), -2147483648, 2147483647):
            raise ValueError("Volume percent must be a 32-bit integer")
        if not isinstance(model.get("pattern") or "", str) or any(
                type(model.get(key, False)) is not bool for key in ("all_audio", "not_matching")):
            raise ValueError("Invalid audio track selection")
    if kind == NORMALIZE:
        if (not isinstance(model.get("pattern") or "", str)
                or type(model.get("all_audio",False)) is not bool or type(model.get("TwoPass",False)) is not bool
                or not integer(model.get("mode",0),0,2) or not integer(model.get("target",0),0,3)):
            raise ValueError("Invalid audio normalization settings")
        compute.loudnorm_filter(normalization_target(model))
    if kind == DENOISE and type(model.get("strength", 50)) is not int:
        raise ValueError("Denoise strength must be an integer")
    if kind == SCALER:
        resolution = model.get("resolution")
        if resolution is not None and not isinstance(resolution, str):
            raise ValueError("Expected a text resolution")
        if any(type(model.get(key, False)) is not bool for key in ("force", "only_if_larger")):
            raise ValueError("Scaler switches must be boolean")
    if kind == ASPECT_RATIO and model.get("aspect_ratio") is not None:
        aspect_ratio(model)
    if kind == SET_FPS:
        fps = model.get("fps", 0)
        if type(fps) not in (int, float) or not -3.4028234663852886e38 <= fps <= 3.4028234663852886e38:
            raise ValueError("Expected a finite frame rate")
    if kind in video_looks.TYPES:
        video_looks.validate(kind, model)
    if kind == DEINTERLACE and not integer(model.get("mode", 0), 0, 3):
        raise ValueError("Deinterlace mode must be between 0 and 3")
    if kind == CROP and not integer(model.get("cropping_threshold",10),0,4096):
        raise ValueError("Use a nonnegative pixel threshold for cropping")
    if kind == CREDITS and any(not integer(value, -(2**31), 2**31-1) for value in model.values()):
        raise ValueError("Credits duration and padding must be integers")
    if kind == TRIM and any(type(value) is not int for value in model.values()):
        raise ValueError("Silence duration and threshold must be integers")
    if kind == TITLES:
        if (model.get("stream_type") not in (None,"","Both","Video","Audio","Subtitle")
                or any(value is not None and not isinstance(value, str) for value in (model.get("format"), model.get("separator")))
                or model.get("commentary_format") not in (None, "", "Leave", "Commentary")):
            raise ValueError("Unsupported track title formatter")
    if kind == VIDEO:
        if str(model.get("codec","")).lower() not in BITRATE_CODECS:
            raise ValueError("Choose H.264, HEVC, AV1 or VP9 for bitrate encoding")
        if model.get("encoder") is not None and not isinstance(model["encoder"],str):
            raise ValueError("Encoder must be a name")
        if not integer(model.get("bitrate"),1,2**31-1):
            raise ValueError("Bitrate must be positive in Kbps")
    if kind == EXECUTOR:
        if str(model.get("hardware_decoding")).lower() not in ("none","true","false","1","0","auto"):
            raise ValueError("Hardware decoding must be off, on or automatic")
        if type(model.get("keep_model",False)) is not bool:
            raise ValueError("KeepModel must be a boolean")
        strictness = model.get("strictness")
        if strictness is not None and (not isinstance(strictness,str) or
                strictness.strip() and strictness not in ("experimental","unofficial","normal","strict","very")):
            raise ValueError("Unsupported executor strictness")


def supports(kind,model):
    try:
        validate(kind,model)
        return True
    except (TypeError,ValueError):
        return False


def stream_bitrate(stream):
    # Container summaries and streams outside the audio/video parsers use whole kb/s.
    tagged = stream.get("tags", {}).get("BPS")
    if tagged and str(tagged).isdigit() and stream.get("codec_type") == "video":
        return int(tagged)
    rate = stream.get("bit_rate")
    if rate and str(rate).isdigit():
        return int(rate) // 1000 * 1000
    return int(tagged) if tagged and str(tagged).isdigit() else 0


def start(path,name,*,probe_limits=None,report=None):
    from native_media import apply_track_labels, audio_channels, parsed_frame_rate, parsed_stream_bitrate, parsed_video_duration, probe_stream_blocks, stream_duration, tagged_stream_duration
    if report is None:
        cmd = ["ffprobe","-hide_banner","-v","info",*INPUT_OPTIONS]
        if probe_limits:
            cmd.extend(("-probesize", f"{probe_limits[0]}M", "-analyzeduration", str(probe_limits[1])))
        cmd.extend(("-show_streams","-show_format","-show_chapters","-print_format","json","-i",str(path)))
        probe=child_process.run(cmd,stdin=subprocess.DEVNULL,capture_output=True,timeout=30)
        if probe.returncode:
            raise ValueError("FFmpeg Builder could not read the working media")
        info = json.loads(probe.stdout)
        output = probe.stderr.decode(errors="replace")
    else:
        from native_media import builder_probe_from_report

        output = report
        info = builder_probe_from_report(output)
    blocks = probe_stream_blocks(output)
    tracks=[]
    for s in info.get("streams",[]):
        if s["codec_type"] in ("audio","subtitle"):
            apply_track_labels(s,blocks.get(s["index"]))
        if s["codec_type"] == "video":
            duration = parsed_video_duration(blocks.get(s["index"],""), output)
        elif s["codec_type"] == "audio":
            duration = tagged_stream_duration(blocks.get(s["index"],"")) or 0
        else:
            duration = stream_duration(s,info.get("format",{}).get("duration"))
        if s["codec_type"] in ("video","audio"):
            bitrate = int(parsed_stream_bitrate(blocks.get(s["index"],"")))
        else:
            bitrate = stream_bitrate(s)
        tracks.append(dict(index=s["index"],kind=s["codec_type"],
                           duration=duration,codec=s.get("codec_name"),lang=s.get("tags",{}).get("language",""),
                           bitrate=bitrate,source_bitrate=bitrate,channels=s.get("channels",0),picture=bool(s.get("disposition",{}).get("attached_pic")),
                           source_codec=s.get("codec_name"),color_range=s.get("color_range"),
                           color_primaries=s.get("color_primaries"),color_space=s.get("color_space"),
                           transfer=s.get("color_transfer"),dolby_vision=any("dovi" in str(item.get("side_data_type","")).lower() for item in s.get("side_data_list",[])),
                           dv_profile=next((item["dv_profile"] for item in s.get("side_data_list",[]) if "dv_profile" in item), None),
                           dv_level=next((item["dv_level"] for item in s.get("side_data_list",[]) if "dv_level" in item), None),
                           hdr=s.get("color_transfer") in ("arib-std-b67", "smpte2084"),
                           source_fps=s.get("avg_frame_rate") or "0/1", interlaced=False, pix=s.get("pix_fmt",""), width=s.get("width",0),height=s.get("height",0),
                           source_title=s.get("tags",{}).get("title",""),source_language=s.get("tags",{}).get("language",""),
                           title=s.get("tags",{}).get("title",""),layout=s.get("channel_layout",""),rate=s.get("sample_rate"),
                           default=bool(s.get("disposition",{}).get("default")),
                           source_default=bool(s.get("disposition",{}).get("default")),
                           hearing_impaired=bool(s.get("disposition",{}).get("hearing_impaired")),
                           source_forced=bool(s.get("disposition",{}).get("forced")),
                           forced=bool(s.get("disposition",{}).get("forced")),
                           commentary=bool(s.get("disposition",{}).get("comment")), opts={}, added=False))
    for track in tracks:
        if track["kind"] == "video":
            header = blocks.get(track["index"], "").partition("\n")[0]
            track["parsed_fps"] = parsed_frame_rate(header)
            track["interlaced"] = parsed_interlace(header)
    if not tracks:
        raise ValueError("FFmpeg Builder needs media streams")
    for audio_index, audio in enumerate(track for track in tracks if track["kind"] == "audio"):
        audio["source_audio_index"] = audio_index
        header = blocks.get(audio["index"], "").partition("\n")[0]
        audio["source_channel_layout"] = audio_channels(header)
    container_bitrate = stream_bitrate(info.get("format", {}))
    probe_bitrate = container_bitrate or sum(track["source_bitrate"] for track in tracks if track["kind"] in ("video", "audio"))
    incomplete_audio = any(not track.get("channels") or not str(track.get("rate") or "").isdigit()
                           or int(track["rate"]) <= 0 for track in tracks if track["kind"] == "audio")
    primary = next((track for track in tracks if track["kind"] == "video" and not track["picture"]), None)
    if primary and not primary["bitrate"]:
        total_rate = container_bitrate
        audio_rate = sum(track["bitrate"] or 64000 * (track["channels"] or 2)
                         for track in tracks if track["kind"] == "audio")
        primary["bitrate"] = max(0, total_rate - audio_rate)
    ext=Path(name).suffix.lower().lstrip(".")
    video_duration=max((track["duration"] or 0 for track in tracks if track["kind"]=="video" and not track["picture"]),default=0)
    source_info = source_model(path, tracks, blocks, info, output, container_bitrate)
    return dict(script_source_info=source_info,streams=tracks,source_ext=ext,source_probe_bitrate=probe_bitrate,incomplete_source_audio=incomplete_audio,optimizer_video_duration=video_duration,optimizer_source_bitrate=native_optimize.source_video_bitrate(tracks,stream_bitrate(info.get("format",{})),Path(path).stat().st_size),container_bitrate=stream_bitrate(info.get("format", {})),chapters=info.get("chapters", []),subtitle_order=[s for s in tracks if s["kind"] == "subtitle"],audio_order=[s for s in tracks if s["kind"] == "audio"],ext=ext,dirty=False,path=str(path),
                duration=float(info.get("format",{}).get("duration") or 0),source_video_duration=primary["duration"] if primary else 0,
                source_video_fps=primary.get("parsed_fps") if primary else None,
                formats=info.get("format",{}).get("format_name","").split(","))


def wanted(model,variables):
    result=[]
    for lang in model["languages"]:
        alias = lang.replace("{", "").replace("}", "").strip().casefold()
        if alias in ("original", "orig", "originallanguage"):
            original = str(variables.get("OriginalLanguage") or "")
            value = ORIGINAL_LANGUAGE_CODES.get(original.casefold(), (None, None))[0]
        else:
            value = lang
        if value is not None and value not in result:
            result.append(value)
    return result


AUDIO_ENCODERS = {"aac":"aac", "ac3":"ac3", "dts":"dca", "eac3":"eac3", "flac":"flac",
                  "mp3":"libmp3lame", "opus":"libopus", "libvorbis":"libvorbis"}


def audio_converter_matches(track,model):
    field = model.get("field")
    if not field:
        return True
    keys = {"Language":("new_lang","lang"),"Title":("new_title","title"),"Codec":("planned_codec","codec")}
    if field not in keys:
        return False
    current,source = keys[field]
    value = track.get(current) or track.get(source)
    if not value:
        return False
    pattern = model.get("pattern") or ""
    if any(char in pattern for char in "?|^$*"):
        try:
            match = re.search(pattern,value,re.IGNORECASE) is not None
        except re.error:
            return False
    elif field == "Language":
        match = canon(pattern)==canon(value)
    else:
        match = pattern.casefold()==value.casefold()
    return match != model.get("not_matching",False)


def audio_settings(track,model,per_channel,variables):
    channels=model.get("channels",0)
    bitrate=model.get("bitrate",0)
    codec = model["codec"]
    encoder = model.get("pcm_format", "pcm_s16le") if codec == "pcm" else ("mlp" if codec=="mlp" else AUDIO_ENCODERS[codec])
    tool_codec = encoder if codec in ("pcm", "opus") else codec
    override = variables.get(tool_codec.upper() + "_Codec") or variables.get(tool_codec + "_codec")
    if override and not (isinstance(override, str) and override.endswith("_codec")):
        if not isinstance(override, str) or not re.fullmatch(r"[A-Za-z0-9_]+", override):
            raise ValueError(f"Invalid {tool_codec.upper()} encoder name")
        encoder = override
    opts={"c":encoder}
    effective_channels = 0 if channels == 1000 else channels or track.get("planned_channels", track["channels"])
    if effective_channels:
        output_channels = min(6, effective_channels) if codec == "ac3" else effective_channels
        opts["ac"] = str(output_channels)
    elif channels == 1000 and codec in ("opus", "eac3", "dts", "ac3"):
        if track["channels"] in (4, 5):
            opts["ac"] = "4"
        elif track["channels"] == 6:
            opts["ac"] = "6"
        elif track["layout"].split("(")[0] == "6.1":
            opts["ac"] = "6" if codec == "ac3" else "8"
    if per_channel and bitrate:
        count = 6 if effective_channels == 8 and codec == "eac3" else effective_channels
        if bitrate == 1:
            bitrate = int(count * track["bitrate"] / 1000 / max(1, track["channels"]))
        else:
            bitrate *= count
    if bitrate == 1:
        if track["bitrate"]:
            opts["b"] = f'{track["bitrate"] / 1000:g}k'
            opts["metadata:s"] = f'BPS={track["bitrate"]}'
    elif bitrate > 1:
        opts["b"] = str(bitrate) + "k"
        opts["metadata:s"] = f"BPS={bitrate * 1000}"
    rate = model.get("sample_rate", 0)
    if rate == 1:
        rate = track.get("rate")
    if rate:
        opts["ar"]=str(rate)
    return opts


def audio_source_layout(track):
    if "source_channel_layout" in track:
        return track["source_channel_layout"]
    layout = track["layout"].split("(")[0]
    return c_float(float(layout)).value if re.fullmatch(r"\d+\.\d", layout) else track["channels"]


def audio_source_rank(track, channels, codec):
    count = audio_source_layout(track)
    same_codec = track["codec"] == codec
    if channels in (1, 2) and channels == count:
        score = 1_000_000_000
    elif channels == 1 and count <= 2.1:
        score = 5_000_000
    elif channels in (1, 2) and same_codec:
        score = 1_000_000
    else:
        score = count + (1000 if same_codec else 0)
    return -score, not same_codec, track["index"]


def profile_audio(plan,variables):
    sources = [s for s in plan["audio_order"] if not s["added"]]
    if not sources:
        return False
    profiles = variables.pop("SetAudioProfiles",None)
    if isinstance(profiles,str):
        try:
            profiles = json.loads(profiles)
        except ValueError as exc:
            raise ValueError("SetAudioProfiles must contain a JSON array of profiles") from exc
    if not profiles:
        return False
    if not isinstance(profiles,list) or not all(isinstance(p,dict) for p in profiles):
        raise ValueError("SetAudioProfiles must contain an array of profiles")
    from native_variables import expand
    sources = [s for s in sources if not s["commentary"] and "commentary" not in s["source_title"].lower()] or sources
    candidates = {}
    fallback = next((p for p in profiles if p.get("IsFallback")),None)
    for profile in profiles:
        if profile.get("IsFallback"):
            continue
        requested = profile.get("Languages") or []
        languages = set()
        for lang in requested:
            expression = "{OriginalLanguage}" if lang.lower() in ("orig","original","originallanguage") else lang
            resolved = expand(expression,variables).strip()
            if resolved:
                languages.add(canon(resolved))
        layout = profile["ChannelLayout"]
        groups = {}
        for track in sources:
            language = track["source_language"]
            if requested and canon(language) not in languages:
                continue
            if audio_source_layout(track) >= layout or profile.get("AllowLowerChannels"):
                groups.setdefault(language.lower() if language.strip() else "unknown",[]).append(track)
        for language,group in groups.items():
            selected = max(group,key=lambda t:(min(audio_source_layout(t),layout),t["codec"]==profile["Codec"].lower(),audio_source_layout(t),-t["index"]))
            source_layout = audio_source_layout(selected)
            key = (selected["index"],min(source_layout,layout),language)
            preference = (abs(source_layout-layout)<0.1,profile["Codec"].lower()==selected["codec"])
            if key not in candidates or preference > candidates[key][0]:
                candidates[key] = (preference,profile,selected)
    selections = [(profile,source) for _,profile,source in candidates.values()]
    if not selections and fallback:
        selections.append((fallback,max(sources,key=lambda t:(audio_source_layout(t),t["codec"]==fallback["Codec"].lower(),-t["index"]))))
    if not selections:
        return False
    outputs = []
    total = 0
    duration = variables.get("video_info.duration")
    if not isinstance(duration,(float,int)) or isinstance(duration,bool) or duration <= 0:
        duration = next((s["duration"] for s in plan["streams"] if s["kind"]=="video"),0)
    for profile,source in selections:
        layout = min(profile["ChannelLayout"],audio_source_layout(source))
        channels = int(layout) + round((layout-int(layout))*10)
        codec = profile["Codec"].lower()
        if codec == "eac3" and channels == 8:
            channels = 6
        if codec not in AUDIO_ENCODERS:
            raise ValueError("Unsupported audio profile codec")
        settings = {"codec":codec,"channels":channels,"bitrate":profile.get("BitratePerChannel",0),"sample_rate":profile.get("SampleRate",0)}
        track = copy.deepcopy(source)
        track["opts"] = audio_settings(source,settings,True,variables)
        track.update(added=True, planned_codec=codec, planned_channels=channels,
                     default=False, default_changed=True)
        target = profile.get("NormalizationMode",0)
        if target:
            try:
                normalize(plan, {"mode":1,"target":target if target in (1,2) else 0},
                          tracks=[track], variables=variables, seek=None)
            except (ValueError,OSError,subprocess.TimeoutExpired):
                pass
        outputs.append(track)
        if duration > 0 and settings["bitrate"] > 0:
            total += round(settings["bitrate"]*channels*1000*duration/8)
    plan["streams"] = [s for s in plan["streams"] if s["kind"]!="audio"]+outputs
    plan["audio_order"] = outputs
    plan["dirty"] = True
    variables["TotalAudioSize"] = total
    return True


def generator_language_tag(value):
    language = (value or "").strip().lower()
    common = {"eng":"en","en":"en","ger":"de","deu":"de","de":"de","fre":"fr","fra":"fr","fr":"fr",
              "spa":"es","es":"es","ita":"it","it":"it","rus":"ru","ru":"ru"}
    return common.get(language) or original_language_codes(language)[0]


def generate_subtitles(plan,model,*,reference_audio=None,log=None):
    import subtitle_ops
    tracks = [s for s in plan["streams"] if s["kind"]=="audio"]
    language = model.get("language") or "eng"
    if not tracks or not (model.get("full_subtitles",True) or model.get("force_subtitles")):
        if log:
            log("Info: No audio streams available for subtitle generation" if not tracks else
                "Warning: No subtitles specified for generation, nothing to do..")
        return False
    audio = reference_audio
    if audio is None:
        requested = generator_language_tag(language)
        audio = next((s for s in tracks if any(tag and generator_language_tag(tag) == requested
                     for tag in (s["lang"],s["source_language"]))),None)
        reason = "Selected language-matching audio stream for subtitles"
        if audio is None:
            audio = next((s for s in tracks if s["default"] or s.get("source_default")),None)
            reason = "No language match found, using default audio stream"
        if audio is None:
            audio = tracks[0]
            reason = "No language/default audio match found, using first audio stream"
        if log:
            log(f"Info: {reason}")
    with tempfile.TemporaryDirectory() as folder:
        has_workshop = compute.configured()
        extract = ["ffmpeg", "-nostdin", "-v", "error", *INPUT_OPTIONS, "-i", plan["path"],
                   "-map", f'0:{audio["index"]}']
        source = Path(folder) / "source.wav"
        if reference_audio is not None and has_workshop:
            unmodified = source.with_suffix(".mka")
            try:
                subtitle_ops.run([*extract, "-c:a", "copy", unmodified])
                source = unmodified
            except ValueError:
                if log:
                    log("Warning: Could not copy the reference audio. Preparing PCM audio for Workshop.")
        if source.suffix == ".wav":
            subtitle_ops.run([*extract, "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", source])
        options = {"forced_language":language} if model.get("force_subtitles") else {}
        if has_workshop:
            raw = str(language).strip().lower()
            target = {
                "en":"eng", "fr":"fra", "fre":"fra", "de":"deu", "ger":"deu",
                "es":"spa", "it":"ita", "ru":"rus",
            }.get(raw, raw)
            # The resolver translates its master transcript in a separate Workshop task.
            options.update(full_subtitles=model.get("full_subtitles",True),
                           target_language=None if reference_audio is not None else target)
            result = compute.request("subtitle-speech",options,source)
        else:
            result = subtitle_ops.process("subtitle-speech",source,**options)
        text = result.get("srt","")
        generated = []
        if text.strip() and model.get("full_subtitles", True):
            generated.append((text, result.get("language") or language, False))
        if model.get("force_subtitles"):
            forced = result.get("forced_srt","")
            if forced.strip():
                generated.append((forced, language, True))
    if not generated:
        if log:
            log("Warning: No subtitle tracks were generated")
        return False
    for text, detected_language, forced in generated:
        tag = generator_language_tag(detected_language)
        title = title_language_fields(tag)[0] or "subtitle"
        if forced:
            title += " (Forced)"
        track = dict(index=-1,kind="subtitle",duration=audio["duration"],codec="subrip",lang=tag,new_lang=tag,
                     source_language=tag,title=title,new_title=title,source_title=title,source_forced=forced,
                     forced=forced,forced_changed=True,default=False,default_changed=True,hearing_impaired=False,
                     commentary=False,bitrate=0,source_bitrate=0,channels=0,opts={},added=True,subtitle_text=text)
        if reference_audio is not None:
            detected = (result.get("language") or "").strip() or reference_audio["lang"].strip() or "eng"
            track["detected_language"] = detected.lower()
        plan["streams"].append(track)
        plan["subtitle_order"].append(track)
    plan["force_encode"] = True
    return True


def clean_sdh_text(text):
    newline = "\r\n" if "\r\n" in text else "\n"
    normalized = text.replace("\r\n","\n").replace("\r","\n").strip()
    cues = []
    for block in re.split(r"\n\s*\n+", normalized):
        lines = [line.strip() for line in block.split("\n") if line.strip()]
        timing = next((i for i,line in enumerate(lines) if "-->" in line), None)
        if timing is None:
            continue
        dialogue = []
        for line in lines[timing+1:]:
            dashed = line.startswith("-")
            line = re.sub(r"^(-\s*)?[A-Za-z0-9_\s.\-]{1,30}:\s*", "", line)
            line = re.sub(r"\[.*?\]|\(.*?\)|\{.*?\}", "", line)
            line = re.sub(r"[♪♫#][^♪♫#\r\n]*[♪♫#]|[♪♫#]+", "", line)
            line = re.sub(r"\s{2,}", " ", line).strip()
            if line and line != "-":
                dialogue.append("- " + line if dashed and not line.startswith("-") else line)
        if dialogue:
            cues.append(newline.join([str(len(cues)+1),lines[timing],*dialogue]))
    result = (newline*2).join(cues)
    return result + newline if result and text.endswith("\n") else result


def read_subtitle_text(plan,track):
    if "subtitle_text" in track and track["codec"] in ("srt","subrip"):
        return track["subtitle_text"]
    filename, mapping = subtitle_input(plan,track)
    return subprocess.check_output(["ffmpeg","-nostdin","-v","error","-i",filename,"-map",mapping,
                                    "-f","srt","-"]).decode("utf-8-sig")


def translate_subtitle(plan, source, target, track=None, *, strip_sdh=False, require_configured_provider=False, log=None):
    if track is None:
        active = {id(s) for s in plan["streams"] if s["kind"] == "subtitle"}
        candidates = [s for s in plan["subtitle_order"] if id(s) in active]
        if not candidates:
            if log:
                log("Info: No subtitle streams available for translation")
            return False
        if source.casefold() == target.casefold():
            if log:
                log("Warning: Source and target language are the same, nothing to translate.")
            return False
        available = [s for s in candidates if (s.get("codec") or "").strip() and
                     not is_image_subtitle(s["codec"])] or candidates
        track = next((s for s in available if any(original_language_matches(tag or "",source)
                     for tag in (s["lang"],s.get("source_language")))),None)
        if track is None:
            if log:
                log("Info: No language match found, using first available subtitle stream")
            track = available[0]
        elif log:
            log("Info: Selected language-matching subtitle stream for translation")
        target = original_language_codes(target)[0]
    src = canon(track["lang"]) or source
    text = read_subtitle_text(plan,track)
    if not text.strip():
        raise ValueError("Extracted subtitle file is empty.")
    if strip_sdh:
        text = clean_sdh_text(text)
        if not text.strip():
            return False
    codes = [original_language_codes(lang)[1] for lang in (src,target)]
    if compute.configured():
        with tempfile.TemporaryDirectory() as folder:
            cue_file = Path(folder,"source.srt")
            cue_file.write_text(text,encoding="utf-8")
            options = {"source": codes[0], "target": codes[1]}
            if require_configured_provider:
                options["require_configured_provider"] = True
            response = compute.request("subtitle-translation", options, cue_file)
            translated_text = response.get("srt") if isinstance(response,dict) else None
            if not isinstance(translated_text,str) or not translated_text.strip():
                raise ValueError("Compute worker returned no translated subtitles")
    else:
        import subtitle_ops
        translated_text = subtitle_ops.translate_text(text,*codes)
    title = title_language_fields(target)[0] or target
    # The provider supplies an SRT sidecar for a WebVTT replacement. Keep its codec
    # in the resolver's spelling so choosing SRT does not re-encode the sidecar.
    codec = "srt" if require_configured_provider else "subrip"
    translated = dict(track,codec=codec,subtitle_text=translated_text,lang=target,new_lang=target,source_language=target,
                      title=title,new_title=title,source_title=title,added=True,forced=False,source_forced=False,
                      opts=dict(track["opts"]),
                      default=False,default_changed=True,forced_changed=True,hearing_impaired=False,hearing_impaired_changed=True)
    translated.pop("external_input",None)
    plan["streams"].append(translated)
    plan["subtitle_order"].append(translated)
    plan["force_encode"] = plan["dirty"] = True
    return True


def subtitle_resolver_settings(model, variables, log):
    from native_variables import variable_text
    settings = dict(model)
    for key, prop, label in (
        ("SetSubtitleLanguages","languages","Subtitle languages set to"),
        ("SetConvertImageSubtitles","convert_image_subtitles","Subtitle image conversion set to"),
        ("SetSubtitleCodec","SubtitleCodec","Subtitle codec set to"),
        ("SetSubtitleTypeStandard","type_standard","Subtitle type standard to"),
        ("SetSubtitleTypeForced","type_forced","Subtitle type forced to"),
        ("SetSubtitleTypeSDH","type_sdh","Subtitle type SDH to"),
        ("SetSubtitleDefaultTrack","default_track","Subtitle default track to"),
        ("SetSubtitleDefaultLanguage","default_language","Subtitle default language to"),
        ("SetSubtitleDefaultForced","default_forced","Subtitle default forced to"),
    ):
        actual = next((k for k in variables if isinstance(k,str) and k.lower()==key.lower()),None)
        raw = variables.pop(actual) if actual is not None else None
        if raw is None:
            continue
        if prop in ("languages","default_language"):
            items = raw if isinstance(raw,(list,tuple,str,bytes,bytearray)) else [raw]
            value = [variable_text(item) for item in items]
            if prop == "languages" and not value:
                continue
            display = ", ".join(value)
        elif prop == "SubtitleCodec":
            value = display = variable_text(raw)
        else:
            text = variable_text(raw).strip().lower()
            if isinstance(raw,(int,float)):
                value = bool(raw)
            elif text in ("true","1","yes","on","false","0","no","off"):
                value = text in ("true","1","yes","on")
            else:
                continue
            display = str(value)
        settings[prop] = value
        if log:
            log(f"Info: {label}: {display}")
    return settings


def convert_resolver_text_track(plan, track, *, preserve_disposition=False):
    source, mapping = subtitle_input(plan, track)
    converted = child_process.run(["ffmpeg", "-v", "error", "-nostdin", "-i", source, "-map", mapping,
                                "-f", "srt", "-"], capture_output=True)
    if converted.returncode or not converted.stdout.strip():
        return False
    language = canon(track["lang"])
    title = title_language_fields(language)[0] or language
    replacement = dict(track, codec="subrip", subtitle_text=converted.stdout.decode("utf-8-sig"),
                       title=title, source_title=title, new_title=title, new_lang=language,
                       forced=False, source_forced=False, forced_changed=True, default=False, default_changed=True,
                       hearing_impaired=False, hearing_impaired_changed=True, added=True)
    if preserve_disposition:
        replacement.update(forced=track["forced"], source_forced=track.get("source_forced", False),
                           hearing_impaired=track["hearing_impaired"], source_title=track.get("source_title", ""))
    replacement.pop("external_input", None)
    plan["streams"].remove(track)
    plan["streams"].append(replacement)
    plan["subtitle_order"].append(replacement)
    plan.setdefault("deleted_subtitles", []).append(track)
    return True


def resolve_subtitles(plan, model, log=None):
    requested = ((language or "").strip().lower() for language in model.get("languages",["eng"]) or [])
    languages = list(dict.fromkeys(filter(None,requested)))
    if not languages:
        if log:
            log("Warning: No target languages specified for subtitle resolution.")
        return False
    changed = False
    def category(track):
        if track["forced"] or track.get("source_forced"):
            return "type_forced"
        if track["hearing_impaired"] or re.search(r"\b(sdh|cc|hearing\s*impaired)\b",track["title"]+" "+track.get("source_title",""),re.I):
            return "type_sdh"
        return "type_standard"
    def requested_track(track):
        return any(original_language_matches(track["lang"], lang) for lang in languages)
    def translate_master(track, source, target, *, require_configured_provider=False):
        try:
            options = {"require_configured_provider": True} if require_configured_provider else {}
            return translate_subtitle(plan, source, original_language_codes(target)[0], track, **options)
        except InterruptedError:
            raise
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            if log:
                log(f"Error: Master track translation failed: {exc}")
            return False

    if model.get("remove_others",True):
        retained_streams = []
        for track in plan["streams"]:
            if track["kind"] != "subtitle" or requested_track(track):
                retained_streams.append(track)
                continue
            plan.setdefault("deleted_subtitles",[]).append(track)
            if log:
                log(f"Info: Marked subtitle track for removal (language={track['lang']}, title={track['title']})")
            changed = True
        plan["streams"] = retained_streams
    deleted = plan.get("deleted_subtitles", [])
    active_forced = {canon(track["lang"]) for track in plan["streams"]
                     if track["kind"] == "subtitle" and category(track) == "type_forced"}
    order = plan["subtitle_order"]
    for index, track in enumerate(order):
        language = canon(track["lang"])
        if (not requested_track(track) or language in active_forced or track not in deleted
                or category(track) != "type_forced"):
            continue
        following = next((item for item in order[index+1:] if item in plan["streams"]),None)
        position = plan["streams"].index(following) if following is not None else len(plan["streams"])
        plan["streams"].insert(position,track)
        deleted.remove(track)
        active_forced.add(language)
        changed = True
    delayed_webvtt = set()
    has_workshop = compute.configured()
    for track in list(plan["streams"]):
        codec = (track.get("codec") or "").lower()
        if track["kind"] != "subtitle" or not requested_track(track) or codec not in ("", "webvtt", "none"):
            continue
        if has_workshop and codec == "webvtt":
            delayed_webvtt.add(id(track))
            continue
        changed |= convert_resolver_text_track(plan, track)
    active_ids = {id(s) for s in plan["streams"]}
    eligible = (s for s in plan["subtitle_order"] if id(s) in active_ids
                and category(s) != "type_forced" and not is_image_subtitle(s["codec"]))
    master = min(eligible,key=lambda s: category(s) == "type_sdh",default=None)
    if master is not None:
        try:
            text = read_subtitle_text(plan,master)
        except (OSError, ValueError, subprocess.SubprocessError):
            text = ""
        if category(master) == "type_sdh":
            text = clean_sdh_text(text)
        master = dict(master,subtitle_text=text,codec="subrip") if text.strip() else None
        if master is not None and log:
            log("Info: Found existing text subtitle track to use as master source for translations.")
    for language in languages:
        tracks = [s for s in plan["streams"] if s["kind"] == "subtitle" and original_language_matches(s["lang"],language)]
        webvtt_fallback = any(id(track) in delayed_webvtt for track in tracks)
        text_tracks = [track for track in tracks if not is_image_subtitle(track["codec"])]
        if any(id(track) not in delayed_webvtt and category(track) == "type_standard" for track in text_tracks):
            continue
        sdh = next((s for s in text_tracks if category(s)=="type_sdh"),None)
        bitmap = next((s for s in tracks if is_image_subtitle(s["codec"]) and category(s) != "type_forced"),None)
        webvtt_sdh = sdh is not None and id(sdh) in delayed_webvtt
        if not model.get("type_standard", True) and not webvtt_sdh and (
                sdh is not None or bitmap is not None or not compute.configured()):
            continue
        if sdh is None and bitmap is not None:
            if not model.get("convert_image_subtitles",True):
                continue
            if log:
                log(f"Info: Converting image subtitle track for language '{language}' to text.")
            if convert_image_subtitles(plan,{},selected=bitmap,clean_sdh=category(bitmap)=="type_sdh"):
                converted = plan["streams"][-1]
                tag = original_language_codes(language)[0]
                title = title_language_fields(tag)[0] or tag
                converted.update(lang=tag,new_lang=tag,source_language=tag,title=title,new_title=title,source_title=title)
                plan["subtitle_order"].remove(converted)
                plan["subtitle_order"].insert(0,converted)
                if master is None:
                    master = converted
                changed = True
                continue
        if sdh is None:
            if master is not None:
                if log:
                    log(f"Info: Translating master text track to target language '{language}'.")
                changed |= translate_master(master, canon(master["lang"]) or "eng", language,
                                            require_configured_provider=webvtt_fallback)
                continue
            if log:
                log("Info: No master text track available. Running initial transcription benchmark from audio track.")
            audio = [s for s in plan["streams"] if s["kind"] == "audio"]
            reference = next((s for s in audio if s["default"]),next(iter(audio),None))
            previously_forced = plan.get("force_encode",False)
            try:
                transcribed = reference is not None and generate_subtitles(
                    plan,{"language":reference["lang"].strip() or "eng"},reference_audio=reference)
            except InterruptedError:
                raise
            except (ValueError, OSError, subprocess.SubprocessError) as exc:
                if log:
                    log(f"Error: Audio transcription failed: {exc}")
                transcribed = False
            if not transcribed:
                if log:
                    log("Error: Failed to generate base transcription tracking for loop resolution.")
                continue
            generated = plan["streams"][-1]
            generated["subtitle_text"] = clean_sdh_text(generated["subtitle_text"])
            detected = generated.pop("detected_language")
            matches_request = original_language_matches(detected,language)
            tag = original_language_codes(language if matches_request else detected)[0]
            title = title_language_fields(tag)[0]
            generated.update(lang=tag,new_lang=tag,source_language=tag,title=title,new_title=title,source_title=title)
            if generated["subtitle_text"].strip():
                master = generated
            if not matches_request:
                if log:
                    log(f"Info: Audio transcribed as language '{detected}'. Translating content to requested track language '{language}'.")
                translated = translate_master(generated, detected, language,
                                              require_configured_provider=webvtt_fallback)
                changed |= translated
                keep_detected = any(original_language_matches(lang,detected) for lang in languages)
                already_present = any(s is not generated and s["kind"] == "subtitle" and category(s) != "type_forced"
                                      and original_language_matches(s["lang"],detected) for s in plan["streams"])
                if not keep_detected or already_present:
                    plan["streams"].remove(generated)
                    plan["subtitle_order"].remove(generated)
                    plan["force_encode"] = previously_forced or translated
                else:
                    changed = True
                continue
            # Prefer the generated standard track to its bitmap fallback during deduplication.
            plan["subtitle_order"].remove(generated)
            plan["subtitle_order"].insert(0,generated)
            changed = True
            continue
        if log:
            log(f"Info: Converting SDH text subtitle track for language '{language}' to standard text.")
        text = clean_sdh_text(read_subtitle_text(plan,sdh))
        if not text.strip():
            continue
        tag = original_language_codes(language)[0]
        title = title_language_fields(tag)[0] or tag
        codec = "srt" if webvtt_sdh else "subrip"
        standard = dict(sdh,subtitle_text=text,codec=codec,lang=tag,new_lang=tag,source_language=tag,
                        title=title,new_title=title,source_title=title,hearing_impaired=False,hearing_impaired_changed=True,
                        default=False,default_changed=True,added=True,opts={})
        standard.pop("external_input",None)
        standard.pop("planned_codec",None)
        plan["streams"][plan["streams"].index(sdh)] = standard
        plan["subtitle_order"].insert(0,standard)
        plan.setdefault("deleted_subtitles",[]).append(sdh)
        plan["force_encode"] = True
        changed = True
    codec = model.get("SubtitleCodec")
    if delayed_webvtt:
        standard_languages = [track["lang"] for track in plan["streams"]
                              if track["kind"] == "subtitle" and id(track) not in delayed_webvtt
                              and category(track) == "type_standard" and not is_image_subtitle(track["codec"])]
        for track in list(plan["streams"]):
            if id(track) not in delayed_webvtt:
                continue
            kind = category(track)
            if kind == "type_standard" and any(
                    original_language_matches(track["lang"], language) for language in standard_languages):
                plan["streams"].remove(track)
                plan.setdefault("deleted_subtitles", []).append(track)
                changed = True
            elif kind == "type_forced" and not (codec and codec.strip()) and "c" not in track["opts"]:
                track["preserve_webvtt"] = True
                changed = True
            else:
                changed |= convert_resolver_text_track(plan, track, preserve_disposition=kind != "type_standard")
    active = {id(s) for s in plan["streams"] if s["kind"] == "subtitle"}
    for language in languages:
        retained = set()
        for track in plan["subtitle_order"]:
            if id(track) not in active or not original_language_matches(track["lang"],language):
                continue
            kind = category(track)
            enabled = model.get(kind,True)
            if enabled and kind not in retained:
                retained.add(kind)
                continue
            active.remove(id(track))
            plan.setdefault("deleted_subtitles",[]).append(track)
            if log:
                label = {"type_standard":"standard","type_forced":"forced","type_sdh":"SDH"}[kind]
                reason = "duplicate" if enabled else "unwanted"
                log(f"Info: Removed {reason} {label} subtitle track for language '{language}' (title={track['title']}).")
            changed = True
    plan["streams"] = [s for s in plan["streams"] if s["kind"] != "subtitle" or id(s) in active]
    candidates = [track for track in plan["streams"] if track["kind"] == "subtitle"]
    def subtitle_rank(track):
        position = next((i for i,lang in enumerate(languages)
                         if original_language_matches(track["lang"],lang)),len(languages))
        return (id(track) not in active,position,category(track) != "type_forced")
    if len(plan["subtitle_order"]) > 1 and log:
        log("Info: Sorting subtitle streams to match user configuration profile order (Forced tracks prioritized).")
    history = sorted(plan["subtitle_order"],key=subtitle_rank)
    ordered = [track for track in history if id(track) in active]
    if ordered != candidates or history != plan["subtitle_order"]:
        iterator = iter(ordered)
        plan["streams"] = [next(iterator) if track["kind"] == "subtitle" else track for track in plan["streams"]]
        plan["subtitle_order"] = history
        candidates = ordered
        changed = True
    if codec and codec.strip():
        for track in plan["subtitle_order"]:
            current = track["opts"].get("c",track["codec"])
            if current == codec or any(is_image_subtitle(name) for name in (current,track["codec"])):
                continue
            if log:
                log(f"Info: Forcing subtitle codec to '{codec}' for language '{track['lang']}' (title={track['title']}).")
            track["opts"]["c"] = codec
            track["planned_codec"] = codec
            plan["dirty"] = True
    for track in candidates:
        if track["default"]:
            track.update(default=False,default_changed=True)
            changed = True
    if model.get("default_track"):
        if model.get("default_forced"):
            candidates = [track for track in candidates if category(track) == "type_forced"]
        preferences = model.get("default_language") or []
        selected = next((track for lang in preferences for track in candidates
                         if original_language_matches(track["lang"],lang)), None) if preferences else next(iter(candidates),None)
        if selected is not None:
            selected.update(default=True,default_changed=True)
            if log:
                forced = category(selected) == "type_forced"
                log(f"Info: Set subtitle track as default: language={selected['lang']}, title={selected['title']}, forced={forced}")
            changed = True
    plan["dirty"] |= changed
    return changed


def one_subtitle_passage(path, suffix):
    text = path.read_text(encoding="utf-8-sig")
    if suffix == "ass":
        pattern = r"^Dialogue:[^,]*,(\d+:\d{2}:\d{2}\.\d{2}),(\d+:\d{2}:\d{2}\.\d{2}),"
    else:
        pattern = r"^(\d+:\d{2}:\d{2},\d{3}) --> (\d+:\d{2}:\d{2},\d{3})"
    def time_key(stamp):
        return tuple(map(int,re.split(r"[:,.]",stamp)))
    spans = sorted((time_key(a),time_key(b)) for a,b in re.findall(pattern,text,re.M))
    if not spans:
        return False
    end = spans[0][1]
    for start, stop in spans[1:]:
        if start > end:
            return False
        end = max(end,stop)
    return True


def sync_ass_cues(args, original, synced):
    # Align a timing-only SRT, then update the original ASS event timestamps.
    lines = original.read_text(encoding="utf-8-sig").splitlines(keepends=True)
    cues = []
    events = {}
    for index, line in enumerate(lines):
        if not line.startswith("Dialogue:"):
            continue
        fields = line.split(",", 9)
        if len(fields) != 10:
            continue
        times = []
        for value in fields[1:3]:
            hour, minute, second = value.strip().split(":")
            times.append(f"{int(hour):02d}:{minute}:{second.replace('.', ',')}0")
        events[index] = fields
        cues.append(f"{len(cues)+1}\n{times[0]} --> {times[1]}\ncue{index}\n\n")
    if not cues:
        return False
    timing_input = original.with_suffix(".srt")
    timing_output = synced.with_suffix(".srt")
    timing_input.write_text("".join(cues),encoding="utf-8")
    timing_output.unlink(missing_ok=True)
    args[args.index("-i")+1] = str(timing_input)
    args[args.index("-o")+1] = str(timing_output)
    if child_process.run(args,capture_output=True).returncode or not timing_output.exists():
        return False
    timestamp = r"(\d+:\d{2}:\d{2},\d{3})"
    pattern = timestamp + " --> " + timestamp + r"\ncue(\d+)\b"
    for start, end, key in re.findall(pattern,timing_output.read_text(encoding="utf-8-sig")):
        index = int(key)
        fields = events.pop(index,None)
        if fields is None:
            return False
        for position, value in enumerate((start,end),1):
            hours, rest = value.split(":",1)
            fields[position] = str(int(hours)) + ":" + rest[:-1].replace(",",".")
        lines[index] = ",".join(fields)
    if events:
        return False
    synced.write_text("".join(lines),encoding="utf-8")
    return True


def sync_subtitle_files(wav,original,synced,options):
    installed = Path(__file__).resolve().parent.parent / "tools/subsync-313/bin/ffsubsync"
    tool = shutil.which("ffsubsync") or shutil.which(str(installed))
    if not tool:
        raise ValueError("Subtitle Sync requires ffsubsync")
    suffix = options["format"]
    args = [tool,str(wav),"-i",str(original),"-o",str(synced),"--max-offset-seconds",str(options["max_offset"])]
    if "vad" in options:
        args.extend(["--vad",options["vad"]])
    single_passage = one_subtitle_passage(original,suffix)
    if single_passage:
        # Matching silence can outweigh the only continuous spoken passage.
        args.extend(["--non-speech-label","0.5"])
    if not options["fix_framerate"] or single_passage:
        args.append("--no-fix-framerate")
    if suffix == "ass":
        if not sync_ass_cues(args,original,synced):
            return ""
    elif child_process.run(args,capture_output=True).returncode or not synced.is_file():
        return ""
    return synced.read_text(encoding="utf-8-sig")


def sync_subtitles(plan, model, log=None):
    audio = [s for s in plan["streams"] if s["kind"] == "audio"]
    if not audio:
        if log:
            log("Info: No audio streams available to synchronize subtitles against.")
        return False
    preferred = [track for track in audio if all(
        "commentary" not in (track.get(field) or "").casefold()
        for field in ("title", "source_title"))] or audio
    languages = model.get("languages") or []
    selected = 0
    synchronized = 0
    with agent_workspace.scratch(plan.get("working_path", plan["path"])) as folder:
        active = {id(track) for track in plan["streams"] if track["kind"] == "subtitle"}
        for sub in list(plan["subtitle_order"]):
            if id(sub) not in active:
                continue
            if is_image_subtitle(sub.get("codec")):
                if log:
                    log(f"Info: Skipping image subtitle track: {sub['index']}")
                continue
            language = sub["lang"] or ""
            if not model.get("sync_all",True) and not any(original_language_matches(v or "",language) for v in languages):
                continue
            selected += 1
            suffix = "ass" if sub["codec"] in ("ass","ssa") and not model.get("convert_to_srt") else "srt"
            original = Path(folder, "input." + suffix)
            synced = Path(folder, "output." + suffix)
            synced.unlink(missing_ok=True)
            try:
                if "subtitle_text" in sub:
                    text_source = Path(folder,"generated." + ("ass" if sub["codec"] == "ass" else "srt"))
                    text_source.write_text(sub["subtitle_text"],encoding="utf-8")
                    source, mapping = text_source, "0:s:0"
                else:
                    source, mapping = subtitle_input(plan,sub)
                extracted = child_process.run(["ffmpeg","-nostdin","-v","error","-y","-i",source,"-map",mapping,original],capture_output=True)
                readable = extracted.returncode == 0 and original.read_text(encoding="utf-8-sig").strip()
            except (OSError,ValueError,subprocess.SubprocessError):
                readable = False
            if not readable:
                if log:
                    log(f"Warning: Failed to read subtitle track, skipping: {sub['index']}")
                continue
            reference = next((s for s in preferred if any(original_language_matches(tag or "",language)
                              for tag in (s["lang"],s["source_language"]))), None)
            if reference is None:
                reference = next((s for s in preferred if s["default"] or s.get("source_default")),None)
                if log:
                    log("Info: No language-matching audio found, using default audio stream as sync reference" if reference else
                        "Info: No language-matching or default audio found, using first audio stream as sync reference")
                reference = reference or preferred[0]
            wav = Path(folder, f'reference-{reference["index"]}.wav')
            if not wav.exists():
                extraction = child_process.run(["ffmpeg","-nostdin","-v","error","-i",plan["path"],"-map",f'0:{reference["index"]}',
                                "-ac","1","-ar","16000",wav],capture_output=True)
                if extraction.returncode:
                    raise ValueError("Failed extracting audio for subtitle sync: "+extraction.stderr.decode(errors="replace").strip())
            options = {"format":suffix,"max_offset":model.get("max_offset_seconds",60),
                       "fix_framerate":model.get("fix_framerate",True)}
            try:
                if compute.configured():
                    synced_text = compute.request("subtitle-sync",options,wav,original)["text"]
                else:
                    synced_text = sync_subtitle_files(wav,original,synced,options)
            except InterruptedError:
                raise
            except (ValueError,OSError,subprocess.SubprocessError) as exc:
                if log:
                    log(f"Warning: Subtitle sync failed for track {sub['index']}: {exc}")
                continue
            if not synced_text.strip():
                continue
            replacement = dict(sub,subtitle_text=synced_text,codec="ass" if suffix=="ass" else "subrip",
                               added=True,opts={},new_lang=sub["lang"],new_title=sub["title"],default_changed=True,
                               forced_changed=True,hearing_impaired_changed=True)
            replacement.pop("external_input",None)
            replacement.pop("planned_codec",None)
            plan["streams"][plan["streams"].index(sub)] = replacement
            order = plan["subtitle_order"]
            order.insert(order.index(sub)+1 if sub in order else len(order),replacement)
            plan.setdefault("deleted_subtitles",[]).append(sub)
            synchronized += 1
    if synchronized:
        plan["dirty"] = True
        if log:
            log(f"Info: Successfully synchronized {synchronized} subtitle track(s).")
    elif log:
        log("Warning: No subtitle tracks were synchronized." if selected else
            "Info: No text subtitle tracks matched the sync criteria.")
    return synchronized > 0


BITMAP_CONTAINERS = {"hdmv_pgs_subtitle":"sup","dvd_subtitle":"mkv","dvdsub":"mkv",
                     "dvb_subtitle":"mkv","dvbsub":"mkv","xsub":"avi"}


WORKSHOP_BITMAP_LANGUAGE_ALIASES = {
    "en": "eng", "es": "spa", "de": "deu", "ger": "deu", "fr": "fra", "fre": "fra",
    "it": "ita", "ru": "rus", "pt": "por",
}


def bitmap_subtitle_text(plan,stream,root):
    import subtitle_ops
    source,mapping = subtitle_input(plan,stream)
    container = plan.get("bitmap_subtitle_container") or BITMAP_CONTAINERS[stream["codec"]]
    bitmap = root / ("subtitle." + container)
    options = (["-protocol_whitelist","file,pipe","-format_whitelist","vobsub,sup"]
               if "external_input" in stream else INPUT_OPTIONS)
    subtitle_ops.run(["ffmpeg","-y","-nostdin","-v","error","-copyts",*options,"-i",source,
                      "-map",mapping,"-c:s","copy",bitmap])
    language = (stream.get("lang") or "").strip().lower() or "eng"
    hint = WORKSHOP_BITMAP_LANGUAGE_ALIASES.get(language, language)
    result = (compute.request("subtitle-pgs",{"language":hint},bitmap) if compute.configured()
              else subtitle_ops.process("subtitle-pgs",bitmap,language=hint))
    return result["srt"]


def convert_image_subtitles(plan,model,*,selected=None,clean_sdh=False,log=None):
    languages = model.get("languages") or []
    images = [selected] if selected is not None else [
        stream for stream in plan["streams"] if stream["kind"] == "subtitle" and is_image_subtitle(stream["codec"])]
    if not images:
        if log:
            log("Info: No image-based subtitle tracks found to convert.")
        return False
    if not model.get("convert_all",True):
        images = [stream for stream in images if any(original_language_matches(v or "",stream["lang"] or "") for v in languages)]
    if not images:
        if log:
            log("Info: No image subtitle tracks matched the conversion criteria.")
        return False
    converted = 0
    with tempfile.TemporaryDirectory() as tmp:
        for stream in images:
            if stream["codec"] not in BITMAP_CONTAINERS:
                continue
            language = stream["lang"] or ""
            try:
                text = bitmap_subtitle_text(plan,stream,Path(tmp))
            except InterruptedError:
                raise
            except (ValueError,OSError,subprocess.TimeoutExpired):
                continue
            if clean_sdh:
                text = clean_sdh_text(text)
            if not text.strip():
                continue
            new = copy.deepcopy(stream)
            new.pop("external_input", None)
            lang = original_language_codes(language)[0]
            title = stream["title"] if (stream["title"] or "").strip() else title_language_fields(lang)[0]
            new.update(codec="subrip",subtitle_text=text,lang=lang,new_lang=lang,source_language=lang,
                       new_title=title,title=title,source_title=title,
                       default=False,source_default=False,default_changed=True,forced=stream["source_forced"],
                       forced_changed=True,hearing_impaired=False,hearing_impaired_changed=True,added=True)
            plan["streams"].remove(stream)
            plan["streams"].append(new)
            plan["subtitle_order"].append(new)
            plan.setdefault("deleted_subtitles",[]).append(stream)
            converted += 1
    if converted:
        plan["dirty"] = plan["force_encode"] = True
        if log:
            log(f"Info: Successfully converted {converted} image subtitle track(s) to text.")
    elif log:
        log("Warning: No image subtitle tracks were successfully converted.")
    return converted > 0


def detect_audio_languages(plan, model, log=None):
    import subtitle_ops
    from collections import Counter
    limit = model.get("max_samples", 5)
    sample = model.get("sample_duration_seconds", 60)
    minimum = model.get("min_split_duration_seconds", 180)
    limit, sample, minimum = (n if n > 0 else default for n, default in
                              ((limit, 5), (sample, 60), (minimum, 180)))
    duration = next((s["duration"] for s in plan["streams"] if s["kind"] == "video"), 0)
    updated = 0
    for track in plan["streams"]:
        if track["kind"] != "audio":
            continue
        language = track.get("lang") or ""
        if not language.strip():
            language = track.get("source_language") or ""
        if language.strip() and language.casefold() != "und":
            continue
        windows = [(0, 0)]
        if duration >= minimum:
            span = duration * .6
            count = min(limit, max(1, int(span / sample)))
            windows = [(max(0, (duration - sample) / 2), sample)] if count == 1 else [
                (duration * .2 + i * (span - sample) / (count - 1), sample) for i in range(count)]
        votes = Counter()
        spellings = {}
        with tempfile.TemporaryDirectory() as folder:
            for index,(start,length) in enumerate(windows):
                wav = Path(folder) / f"sample-{index}.wav"
                timing = ["-ss", str(start), "-t", str(length)] if length else []
                try:
                    subtitle_ops.run(["ffmpeg","-nostdin","-v","error","-y",*timing,*INPUT_OPTIONS,
                                  "-i",plan["path"],"-map",f'0:{track["index"]}',"-ac","1","-ar","16000",wav])
                except (ValueError,OSError,subprocess.TimeoutExpired) as exc:
                    if log:
                        log(f"Warning: Failed to extract audio sample for language detection: {exc}")
                    continue
                try:
                    if compute.configured():
                        language = compute.request("audio-language",{},wav).get("language")
                    else:
                        language = subtitle_ops.detect_audio_language(wav)
                except InterruptedError:
                    raise
                except (ValueError,OSError,subprocess.TimeoutExpired) as exc:
                    if log:
                        log(f"Warning: Audio language detection failed: {exc}")
                    continue
                if language and language.strip():
                    key = language.casefold()
                    votes[key] += 1
                    spellings.setdefault(key, language)
        if votes:
            language = spellings[votes.most_common(1)[0][0]]
            if len(windows) > 1 and log:
                log(f"Info:   Vote result: {language} ({votes[language.casefold()]}/{sum(votes.values())} samples)")
            track["new_lang"] = track["lang"] = track["source_language"] = language
            updated += 1
    if log:
        log(f"Info: Language detection completed. Updated {updated} track(s).")
    return updated > 0


def detect_subtitle_languages(plan,log=None):
    import subtitle_ops
    updated = 0
    identified = {} if plan.get("draftboard_video_formula") and compute.configured() else None
    tracks = [s for s in plan["streams"] if s["kind"] == "subtitle"]
    if not tracks:
        if log:
            log("Info: No subtitle streams available for language detection.")
        return False
    def process(task,path):
        return compute.request(task,{},path) if compute.configured() else subtitle_ops.process(task,path)
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        for index,stream in enumerate(tracks):
            current = stream["lang"] or ""
            if not current.strip():
                current = stream.get("source_language") or ""
            if current.strip() and current.casefold() not in ("und","unknown"):
                if log:
                    log(f"Info: Skipping subtitle track {index}, language already set: {current}")
                continue
            subtitle = root/"subtitle.srt"
            options = ["-protocol_whitelist","file,pipe","-format_whitelist","srt,ass,vobsub,sup,microdvd,subviewer,realtext"] if "external_input" in stream else INPUT_OPTIONS
            try:
                if "subtitle_text" in stream:
                    subtitle.write_text(stream["subtitle_text"],encoding="utf-8")
                elif stream["codec"] in BITMAP_CONTAINERS:
                    subtitle.write_text(bitmap_subtitle_text(plan,stream,root),encoding="utf-8")
                else:
                    source,mapping = subtitle_input(plan,stream)
                    subtitle_ops.run(["ffmpeg","-y","-nostdin","-v","error",*options,"-i",source,
                                      "-map",mapping,"-c:s","srt",subtitle])
                content_key = None
                if identified is not None:
                    with subtitle.open("rb") as content:
                        content_key = file_digest(content, "sha256").digest()
                detected = identified.get(content_key) if content_key is not None else None
                if detected is None:
                    result = process("subtitle-language",subtitle)
                    detected = (result.get("language") or "").strip()
            except InterruptedError:
                raise
            except (ValueError,OSError,subprocess.TimeoutExpired) as exc:
                if log:
                    log(f"Warning: Failed to detect language for subtitle track {index}: {exc}")
                continue
            if detected.casefold() in ("","und","unknown"):
                if log:
                    log(f"Warning: Failed to identify language for subtitle track {index}.")
                continue
            if content_key is not None:
                identified[content_key] = detected
            language = original_language_codes(detected)[0]
            if log:
                log(f"Info: Detected language for subtitle track {index}: {language}")
            stream["new_lang"] = stream["source_language"] = stream["lang"] = language
            updated += 1
    if log:
        log(f"Info: Subtitle language detection completed. Updated {updated} track(s).")
    plan["dirty"] |= updated > 0
    return updated > 0


def add_audio_track(plan,model,variables):
    from native_variables import expand
    codec = model.get("codec","aac")
    if not codec or codec=="ORIGINAL":
        return 1
    audio = [s for s in plan["streams"] if s["kind"]=="audio"]
    channels = model.get("channels",2)
    language = expand(model.get("language","eng") or "",variables)
    if model.get("custom_track_selection"):
        source = next((s for i,s in enumerate(audio) if track_selected(s,i,model,variables)),None)
    else:
        try:
            language_pattern = re.compile(language,re.IGNORECASE)
        except re.error:
            language_pattern = None
        def rank(track):
            tag = track["source_language"]
            if not language or tag and (tag.lower()==language or language_pattern and language_pattern.search(tag)):
                priority = 0
            else:
                priority = 100 if tag else 50
            return priority,audio_source_rank(track,channels,codec)[0],track["index"]
        candidates = [s for s in audio if not s["commentary"] and
                      "commentary" not in (s["source_title"]+" "+s["source_language"]).lower()]
        source = min(candidates,key=rank,default=None)
    if source is None:
        return 2
    track = copy.deepcopy(source)
    track.update(added=True,planned_codec=codec,planned_channels=channels or source["channels"])
    track["lang"] = track["new_lang"] = language or source["lang"]
    expression = expand(model.get("filter") or "",variables)
    copy_audio = (source["codec"]==codec and channels in (0,source["channels"]) and model.get("bitrate",0)<2 and not expression.strip())
    track["opts"] = {} if copy_audio else audio_settings(source,{**model,"codec":codec,"channels":channels},model.get("bitrate_per_channel",False),variables)
    if expression.strip():
        track["audio_filters"] = [expression]
    if model.get("remove_title"):
        track["title"] = track["new_title"] = ""
    elif model.get("new_title"):
        name,short,long = title_language_fields(track["lang"])
        values = {"lang":name,"lang-iso1":short,"lang-iso2":long,"codec":codec.upper(),
                  "codec-cc":COMMERCIAL_CODECS.get(codec.upper(),codec.upper())}
        values.update(channel_title_fields(channels or audio_source_layout(source),codec))
        rate = model.get("sample_rate",0)
        if rate == 1:
            rate = int(source["rate"] or 0)
        if rate:
            values.update(dict.fromkeys(("sample","sample-rate","samplerate"),f"{rate/1000:g}kHz"))
        bitrate = source["bitrate"] if copy_audio else model.get("bitrate",0)
        if not copy_audio and model.get("bitrate_per_channel"):
            bitrate *= int(track["opts"].get("ac") or source["channels"])
        if bitrate >= 1:
            values["bitrate"] = f"{bitrate/1000:.1f}".removesuffix(".0")+"Kbps"
        template = expand(model["new_title"],variables)
        track["title"] = track["new_title"] = format_track_title(template,model.get("title_separator") or " / ",values)
    position = max(0,min(len(audio),model.get("index",1)))
    anchor = audio[position] if position<len(audio) else audio[-1]
    offset = next(i for i,s in enumerate(plan["streams"]) if s is anchor)
    plan["streams"].insert(offset+(position==len(audio)),track)
    plan["audio_order"].insert(position,track)
    plan["dirty"] = True
    return 1


def add_languages(plan,model,variables):
    tracks=plan["streams"]
    deleted = plan.setdefault("deleted_audio", [])
    sources = [s for s in tracks + deleted if s["kind"] == "audio" and not s["added"]]
    additions=[]
    for language in wanted(model,variables):
        channels = model.get("channels", 0)
        minimum = c_float({6: 5.1, 8: 7.1}.get(channels, channels)).value - c_float(0.1).value
        candidates = [s for s in sources if language_matches(language, s["source_language"], variables)
                      and audio_source_layout(s) > minimum and "comment" not in s["source_title"].lower() and not s["commentary"]]
        if not candidates:
            continue
        source = min(candidates, key=lambda track: audio_source_rank(track, channels, model["codec"]))
        can_copy = source["codec"] == model["codec"] and (channels == 0 or abs(channels - audio_source_layout(source)) < 0.05)
        out = dict(source, added=True, planned_codec=model["codec"])
        # The replacement starts from the input stream, so its encoding plan
        # does not carry over filters or output options from the old track.
        out.pop("audio_filters", None)
        out.pop("volume_uses_container_encoder", None)
        out.pop("planned_channels", None)
        out["lang"] = out["new_lang"] = source["source_language"]
        out["opts"] = {} if can_copy and model.get("bitrate", 0) <= 2 else audio_settings(out, model, True, variables)
        planned_channels = int(out["opts"].get("ac", source["channels"]))
        if not channels:
            out["opts"].pop("ac", None)
        out["planned_channels"] = planned_channels
        title_channels = planned_channels if channels and out["opts"] else round(audio_source_layout(source), 1)
        if title_channels < 1.9:
            layout = "Mono"
        elif title_channels < 2.1:
            layout = "Stereo"
        elif title_channels < 3:
            layout = "2.1"
        elif title_channels < 6.1:
            layout = "5.1"
        elif title_channels < 8.1:
            layout = "7.1"
        else:
            layout = f"{title_channels:g}"
        out["title"] = out["new_title"] = f"{title_language_fields(language)[0]} ({layout})"
        additions.append((out, planned_channels))
    if not additions:
        return False
    if model.get("remove_others"):
        deleted.extend(track for track in tracks if track["kind"] == "audio")
        tracks[:] = [track for track in tracks if track["kind"] != "audio"]
        insert = next((i for i, track in enumerate(tracks) if track["kind"] == "subtitle"), len(tracks))
        tracks[insert:insert] = [out for out, _ in additions]
        plan["audio_order"].extend(out for out, _ in additions)
    else:
        for out, planned_channels in additions:
            related = [track for track in tracks if track["index"] == out["index"]]
            if related:
                insert = tracks.index(related[-1]) + 1
            else:
                insert = next((i for i, track in enumerate(tracks) if track["index"] > out["index"]), len(tracks))
            tracks.insert(insert, out)
            order = plan["audio_order"]
            last = max(i for i, track in enumerate(order) if track["index"] == out["index"])
            order.insert(last + 1, out)
            for track in related:
                if (track.get("planned_channels") or track["channels"]) == planned_channels:
                    tracks.remove(track)
                    deleted.append(track)
    return True


def scan_filter(path, seek, options, *, decoder=(), timeout=90, ffmpeg="ffmpeg", cancelled=None,
                processor_affinity=None, affinity_log=None):
    position = [] if seek is None else ["-ss", str(seek)]
    cmd=[ffmpeg,"-nostdin","-hide_banner","-loglevel","info",*INPUT_OPTIONS,*decoder,
         *position,"-i",str(path),*options,"-f","null","-"]
    scan = ffmpeg_with_progress(cmd, cancelled=cancelled, timeout=timeout,
                                processor_affinity=processor_affinity, affinity_log=affinity_log)
    if scan.returncode:
        raise ValueError("FFmpeg filter scan failed: "+scan.stderr.decode(errors="replace")[-1200:])
    return scan.stderr.decode(errors="replace")


def normalization_target(model):
    preset = model.get("target", 0)
    if preset == 3:
        return (model.get("target_loudness") or -14, model.get("loudness_range") or 8, model.get("true_peak") or -1)
    return ((-14, 8, -1), (-28, 4, -3), (-24, 11, -2))[preset]


ORIGINAL_LANGUAGE_CODES = json.loads(Path(__file__).with_name("original_language_codes.json").read_text(encoding="utf-8"))


def original_language_codes(language):
    iso2, iso1 = ORIGINAL_LANGUAGE_CODES.get(language.casefold(), (None, None))
    return iso2 or language, iso1 or language


def original_language_matches(language, wanted):
    if not language.strip() or not wanted.strip():
        return False
    if language.casefold() in wanted.casefold():
        return True
    left = original_language_codes(language)
    right = original_language_codes(wanted)
    if left[0] == right[0] or left[1] == right[1]:
        return True
    try:
        return re.search(wanted, language, re.IGNORECASE) is not None
    except re.error:
        return False


def keep_original_language(plan, model, original):
    if not isinstance(original, str) or not original.strip():
        return False
    changes = 0
    tracks = plan["streams"]
    wanted = [original, *(model.get("additional_languages") or [])]
    for kind in STREAM_TYPES.get(model.get("stream_type"), ()):
        order = plan[kind + "_order"]
        before = {id(track) for track in tracks if track["kind"] == kind}
        retained = set()
        languages = set()
        for track in order:
            language = track["lang"] or ""
            keep = not language.strip() and model.get("treat_empty_as_original")
            if keep or any(original_language_matches(language, term) for term in wanted):
                code = original_language_codes(language or original)[0]
                if not model.get("keep_only_first") or code not in languages:
                    retained.add(id(track))
                    languages.add(code)
        changes += len(before ^ retained)
        if order and not retained and model.get("first_if_none"):
            retained.add(id(order[0]))
            if id(order[0]) in before:
                changes -= 1
        deleted_key = "deleted_audio" if kind == "audio" else "deleted_subtitles"
        plan[deleted_key] = [track for track in order if id(track) not in retained]
        tracks[:] = [track for track in tracks if track["kind"] != kind or id(track) in retained]
        for index, track in enumerate(order):
            if id(track) in retained and id(track) not in before:
                following = {id(item) for item in order[index+1:]}
                pos = next((i for i,item in enumerate(tracks) if id(item) in following or
                            (item["kind"] != kind and item["index"] > track["index"])), len(tracks))
                tracks.insert(pos, track)
    return changes > 0


def chapter_scene_log(path, video, threshold, hardware, variables, log):
    ffmpeg = native_optimize.encoder_executable(variables)
    scene_filter = f"select='gt(scene,{threshold})',showinfo"
    options = ["-an", "-sn", "-vf"]
    if hardware:
        height = min(video.get("height") or 720, 720)
        disabled = {str(k).lower() for k, v in variables.items() if v is True}
        for device, flag, scale in (("cuda", "nonvidia", f"scale_cuda=w=-2:h={height}"),
                                    ("qsv", "noqsv", f"scale_qsv=w=-1:h={height}"),
                                    ("vaapi", "novaapi", f"scale_vaapi=w=-2:h={height}"),
                                    ("videotoolbox", "novideotoolbox", f"scale=-2:{height}")):
            if flag in disabled or (device == "videotoolbox" and sys.platform != "darwin"):
                continue
            decoder = ["-hwaccel", device]
            if device != "videotoolbox":
                decoder.extend(["-hwaccel_output_format", device])
                scale += ":format=nv12,hwdownload,format=nv12"
            try:
                scan_filter(path, 0, [*options, scale, "-frames:v", "1"], decoder=decoder, timeout=15, ffmpeg=ffmpeg)
            except (ValueError, subprocess.TimeoutExpired):
                continue
            try:
                return scan_filter(path, 0, [*options, scale + "," + scene_filter], decoder=decoder, timeout=None, ffmpeg=ffmpeg,
                                   **ffmpeg_affinity_options(variables, log))
            except ValueError:
                break
    try:
        return scan_filter(path, 0, [*options, scene_filter], timeout=None, ffmpeg=ffmpeg, **ffmpeg_affinity_options(variables, log))
    except ValueError:
        return None


@contextmanager
def comskip_library_folder(provenance):
    import native_files as files
    parts = files.relative_parts(provenance["relative"])
    local,prefix = files.mapping(provenance["root"])
    with files.directory_fd(local) as base, ExitStack() as stack:
        root = files.descend(base,prefix,stack)[-1]
        folders = files.descend(root,parts[:-1],stack)
        if [files.identity(os.fstat(fd)) for fd in folders] != provenance["directories"]:
            raise ValueError("Library directory changed since enqueue")
        with files.checked_file(folders[-1],parts[-1],provenance["signature"]):
            yield folders[-1],Path(parts[-1])


def comskip_sibling(provenance,name):
    import native_files as files
    if not provenance or name not in provenance["siblings"]:
        return None
    with comskip_library_folder(provenance) as (parent,_):
        with files.checked_file(parent,name,provenance["siblings"][name]) as reader:
            return reader.read()


def publish_comskip_files(provenance,generated):
    import native_files as files
    with comskip_library_folder(provenance) as (parent,original):
        for suffix in (".txt",".edl",".log"):
            output = generated.with_suffix(suffix)
            if not output.is_file():
                continue
            name = original.with_suffix(suffix).name
            if name == original.name:
                continue
            expected = provenance["siblings"].get(name)
            if expected:
                with files.checked_file(parent,name,expected):
                    pass
            with output.open("rb") as reader:
                files.publish(reader,parent,name,overwrite=bool(expected))
            provenance["siblings"][name] = files.signature(os.stat(name,dir_fd=parent,follow_symlinks=False))


def comskip_variable(variables, name):
    return next((value for key, value in (variables or {}).items() if str(key).casefold() == name), None)


def comskip_tool(variables, name):
    value = comskip_variable(variables, name)
    if isinstance(value, str) and value:
        return value
    return comskip_variable((variables or {}).get(COMSKIP_TOOLS), name)


def comskip_config(source, provenance, variables, folder, log):
    from native_variables import variable_text

    ini = variable_text(comskip_variable(variables, "comskipini"))
    if not ini:
        ini = comskip_tool(variables, "comskipini") or comskip_tool(variables, "comskip.ini") or ""
    config = Path(folder) / "comskip.ini"
    if ini.strip():
        if ini.find("\n") > 0:
            log("Using comskip.ini variable contents")
            config.write_bytes(ini.encode("utf-8"))
            return config
        log("Using comskip.ini file variable")
        return Path(ini).resolve()

    if provenance and "comskip.ini" in provenance["siblings"]:
        log("Using comskip.ini found with input file.")
        config.write_bytes(comskip_sibling(provenance, "comskip.ini"))
        return config
    adjacent = source.with_name("comskip.ini")
    if adjacent.is_file():
        log("Using comskip.ini found with input file.")
        return adjacent

    log("Using default comskip.ini file")
    defaults = json.loads(Path(__file__).with_name("comskip_defaults.json").read_text())
    config.write_bytes("".join(f"{key}={value}\n" for key,value in defaults.items()).encode("utf-8"))
    return config


def comskip_edl(source,run_detector,provenance,variables,*,publish_results=False,log=lambda message: None):
    edl = source.with_suffix(".edl")
    data = edl.read_text(encoding="utf-8-sig") if edl.is_file() else None
    if data is None and provenance:
        sidecar = comskip_sibling(provenance,Path(provenance["relative"]).with_suffix(".edl").name)
        data = sidecar.decode("utf-8-sig") if sidecar is not None else None
    if data is None and run_detector:
        log("No edl file found, attempting to run comskip")
        tool = comskip_tool(variables, "comskip")
        override = os.environ.get("NOCTIFLUX_COMSKIP") or (tool if isinstance(tool, str) else None)
        executable = shutil.which(override or "comskip")
        if not override and not executable:
            executable = shutil.which(str(Path.home()/".local/share/noctiflux/tools/comskip"))
        if not executable:
            log("Failed to create EDL file")
            return None
        executable = str(Path(executable).resolve())
        with tempfile.TemporaryDirectory() as folder:
            config = comskip_config(source, provenance, variables, folder, log)
            try:
                child_process.run([executable,"--ini="+str(config),"--output",folder,str(source)],
                               cwd=folder,stdin=subprocess.DEVNULL,capture_output=True)
            except OSError:
                log("Failed to create EDL file")
                return None
            generated = Path(folder)/source.with_suffix(".txt").name
            if publish_results and provenance:
                publish_comskip_files(provenance,generated)
            if not generated.is_file():
                log("Failed to create EDL file")
                return None
            data = generated.read_text(encoding="utf-8-sig")
    return data


COMSKIP_SECONDS = re.compile(r"[+-]?(?:[0-9][0-9,]*(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")


def comskip_breakpoints(data):
    from native_variables import Single

    for line in re.split(r"[\r\n]+", data):
        fields = re.split(r"[ \t]+", line.strip(" \t"), maxsplit=2)
        if len(fields) < 2:
            continue
        values = [field.rstrip("\x00").strip(" \t\r\n\v\f") for field in fields[:2]]
        if any(not COMSKIP_SECONDS.fullmatch(value) for value in values):
            continue
        try:
            start, end = (Single(value.replace(",", "")) for value in values)
        except (ValueError, OverflowError):
            continue
        if math.isfinite(start) and math.isfinite(end):
            yield start, end


def chapter_milliseconds(seconds):
    from native_variables import Single

    millis = seconds * 1000
    return int(Single(millis) if isinstance(seconds, Single) else millis)


def comskip_chapters(plan,run_detector,provenance,variables=None,log=lambda message: None):
    if len(plan.get("chapters",[])) > 3:
        return False
    video = next((track for track in plan["streams"] if track["kind"] == "video"),None)
    if not video:
        raise ValueError("No video available for Comskip chapters")
    source = Path(plan["path"]).resolve()
    data = comskip_edl(source,run_detector,provenance,variables,log=log)
    if data is None:
        return False
    from native_variables import Single

    intervals = []
    previous = Single(0)
    for start, end in comskip_breakpoints(data):
        if start >= previous:
            intervals.append((previous,start))
            previous = end
    if not intervals:
        return False
    intervals.append((previous,Single(video["duration"] or 0)))
    plan["chapter_intervals"] = intervals
    plan["chapter_titles"] = [f"Chapter {i+1}" for i in range(len(intervals))]
    plan["dirty"] = True
    return True


def auto_chapters(plan, model, variables, log=lambda message: None):
    template = (model.get("chapter_name_format") or "").strip() or "Chapter {index}"
    for alias in ("{chapter}", "{number}", "{num}"):
        template = template.replace(alias, "{index}")
    existing = plan.get("chapters", [])
    if len(existing) > 3 and not model.get("replace_existing"):
        titles = [template.replace("{index}", str(i + 1)) for i in range(len(existing))]
        if not model.get("rename_existing") or titles == [c.get("tags", {}).get("title", "") for c in existing]:
            return False
    else:
        video = next((s for s in plan["streams"] if s["kind"] == "video" and not s["picture"]), None)
        if not video:
            return False
        minimum = model.get("minimum_length", 60)
        if minimum < 30:
            minimum = 60
        threshold = model.get("percent", 45) / 100
        log = chapter_scene_log(plan["path"], video, threshold, model.get("hardware_decoding"), variables, log)
        if log is None:
            return False
        last = 0.0
        intervals = []
        for match in re.finditer(r"pts_time:(\d+\.\d+)", log):
            current = float(match[1])
            if abs(current - last) >= minimum:
                intervals.append((last, current))
                last = current
        duration = video.get("duration") or 0
        if abs(duration - last) > minimum:
            intervals.append((last, duration))
        if not intervals:
            return False
        plan["chapter_intervals"] = intervals
        titles = [template.replace("{index}", str(i + 1)) for i in range(len(intervals))]
    plan["chapter_titles"] = titles
    return True


def legacy_video_encoder(codec, variables):
    hevc = codec.lower() in ("hevc", "h265")
    prefix = "hevc" if hevc else "h264"
    disabled = {str(key).lower() for key, value in variables.items() if value is True}
    for suffix, flags, settings in (
            ("nvenc", {"nonvidia"}, {"preset": "hq"} if hevc else {}),
            ("qsv", {"noqsv"}, {"global_quality": "28", "load_plugin": "hevc_hw"} if hevc else {}),
            ("amf", {"noamf", "noamd"}, {}), ("vaapi", {"novaapi"}, {})):
        if disabled & flags:
            continue
        encoder = f"{prefix}_{suffix}"
        command = ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "color=s=128x128",
                   "-frames:v", "1", "-c:v", encoder]
        for option, value in settings.items():
            command.extend(["-" + option, value])
        try:
            probe = child_process.run([*command, "-f", "null", "-"], capture_output=True, timeout=15)
        except subprocess.TimeoutExpired:
            continue
        if probe.returncode == 0:
            return {"c": encoder, **settings}
    return {"c": "libx265" if hevc else "libx264"}


def legacy_codec_name(codec):
    value = codec.lower()
    if re.fullmatch(r"divx|xvid|m-?peg-4", value):
        return "mpeg4"
    if re.fullmatch(r"hevc|h[.x-]?265", value):
        return "h265"
    if re.fullmatch(r"h[.x-]?264", value):
        return "h264"
    return value


def audio_filter_tracks(plan,model,first_original=False):
    tracks=[track for track in plan["streams"] if track["kind"]=="audio"]
    pattern = model.get("pattern")
    if pattern:
        from operator import lt, le, gt, ge
        comparison = re.fullmatch(r"\s*(<=|>=|<|>)\s*(\d+)\s*", pattern)
        if comparison:
            compare = {"<": lt, "<=": le, ">": gt, ">=": ge}[comparison[1]]
            limit = int(comparison[2])
            active = {id(track) for track in tracks}
            tracks = [track for index, track in enumerate(plan["audio_order"])
                      if id(track) in active and compare(index, limit) != model.get("not_matching", False)]
        else:
            expression = re.compile(pattern, re.IGNORECASE)
            tracks = [track for track in tracks
                      if bool(expression.search(":".join(track.get(key) or "" for key in ("source_title", "source_language", "codec"))))
                      != model.get("not_matching", False)]
    elif not model.get("all_audio",False):
        if first_original:
            first = plan["audio_order"][:1]
            tracks = [track for track in tracks if first and track is first[0]]
        else:
            tracks=tracks[:1]
    return tracks


def normalize(plan,model,*,tracks=None,variables=None,seek=0):
    if tracks is None:
        tracks = audio_filter_tracks(plan, model)
    mode = 1 if model.get("TwoPass") else model.get("mode", 0)
    cache={}
    settings = normalization_target(model)
    target = compute.loudnorm_filter(settings)
    for track in tracks:
        index=track["index"]
        if index not in cache:
            filter_=target
            if mode:
                sample=[]
                duration = track.get("duration") or 0
                if duration < 2:
                    duration = max((s.get("duration") or 0 for s in plan["streams"]
                                    if s["kind"] == "video" and not s["picture"]), default=duration)
                if mode == 2 and duration > 300:
                    length = min(600, duration * 0.2)
                    sample=["-t",str(length)]
                if compute.configured():
                    observed=compute.request("loudness",{"index":index,"length":float(sample[1]) if sample else 0,"target":settings},plan["path"])
                else:
                    ffmpeg = native_optimize.encoder_executable(variables or {})
                    # A whole-track measurement takes as long as the track needs.
                    log=scan_filter(plan["path"],seek,["-map","0:"+str(index),*sample,"-af",target+":print_format=json"],
                                    timeout=None,ffmpeg=ffmpeg)
                    start=log.rfind("{")
                    if start==-1:
                        raise ValueError("FFmpeg returned no loudness measurements")
                    observed,_=json.JSONDecoder().raw_decode(log[start:])
                fields={"measured_I":"input_i","measured_LRA":"input_lra","measured_TP":"input_tp",
                        "measured_thresh":"input_thresh","offset":"target_offset"}
                values={k:float(observed[v]) for k,v in fields.items()}
                if workshop_filter := observed.get("filter"):
                    filter_ = workshop_filter
                elif all(math.isfinite(v) for v in values.values()):
                    linear = "true" if observed.get("linear") is True else "false"
                    filter_+=f":print_format=summary:linear={linear}"+"".join(f":{k}={v}" for k,v in values.items())
            cache[index]=filter_
        track.setdefault("audio_filters", []).append(cache[index])
    return bool(tracks)


def is_audio_reset_failure(stderr):
    message = stderr.lower()
    return (b"reconfiguring filter graph because audio parameters changed" in message
            and (b"NaN" in stderr or b"error submitting audio frame to the encoder" in message))


def ffmpeg_drop_support(help_text):
    option = re.search(rb"(?m)^-drop_changed(\[:<stream_spec>\])?\s", help_text)
    return bool(option), bool(option and option[1])


def decoded_dts(track):
    source_codec = track.get("source_codec", track.get("codec")) or ""
    return (bool(track["opts"] or track.get("audio_filters")) and
            source_codec.casefold() in ("dts", "dca", "dts-hd"))


@dataclass(frozen=True)
class AudioFormatFix:
    core_only: bool
    drop_changed: bool
    per_stream: bool

    def input_parameters(self, tracks, index):
        sources = [track for track in tracks if track["kind"] == "audio" and not track.get("deleted")
                   and track.get("source_audio_index") is not None and track.get("external_input", 0) == index]
        arguments = []
        if self.core_only:
            for track in sources:
                if decoded_dts(track):
                    arguments.extend((f'-core_only:a:{track["source_audio_index"]}', "1"))
        if self.drop_changed and sources:
            arguments.extend(("-drop_changed:a" if self.per_stream else "-drop_changed", "1"))
        return arguments


def audio_format_fix(stderr, tracks, help_text, log):
    core_only = any(track["kind"] == "audio" and not track.get("deleted")
                    and track.get("source_audio_index") is not None and decoded_dts(track) for track in tracks)
    supported, per_stream = ffmpeg_drop_support(help_text)
    changing_video = re.search(rb"\[vf#[^\]]*\] Reconfiguring filter graph", stderr)
    drop_changed = per_stream or (supported and not changing_video)
    if core_only or drop_changed:
        return AudioFormatFix(core_only, drop_changed, per_stream)
    suffix = " without dropping video frames" if supported else ""
    log("Audio format changed during the encode but this FFmpeg cannot stop the audio filters being rebuilt" + suffix)
    return None


def probe_audio_format_fix(stderr, tracks, executable, log):
    if not is_audio_reset_failure(stderr):
        return None
    try:
        help_text = child_process.run([executable, "-hide_banner", "-h", "long"],
                                   capture_output=True, timeout=15).stdout
    except (OSError, subprocess.TimeoutExpired):
        help_text = b""
    return audio_format_fix(stderr, tracks, help_text, log)


def audio_reset_options(stderr, tracks):
    if not is_audio_reset_failure(stderr):
        return []
    decoded = [s for s in tracks if s["kind"] == "audio" and (s.get("audio_filters") or s["opts"].get("c") not in (None, "copy"))]
    if not decoded:
        return []
    options = []
    for index in sorted({s["source_audio_index"] for s in decoded if s["codec"] in ("dts","dts-hd") and "source_audio_index" in s}):
        options.extend([f"-core_only:a:{index}", "1"])
    help_text = child_process.run(["ffmpeg", "-hide_banner", "-h", "full"], capture_output=True, timeout=15).stdout
    supported, per_stream = ffmpeg_drop_support(help_text)
    if per_stream:
        options.extend(["-drop_changed:a", "1"])
    elif supported and not re.search(rb"\[vf#[^\]]*\] Reconfiguring filter graph", stderr):
        options.extend(["-drop_changed", "1"])
    return options


def crop_sample_times(duration):
    seconds = int(duration)
    if seconds < 2:
        return ()
    if seconds < 10:
        return (1,)
    if seconds > 1200:
        return (60, 240, 360, 500, 800, 1200)
    if seconds > 360:
        return (60, 120, 240, 360)
    step = seconds // 5
    return tuple(step * i for i in range(1, 5))


def clustered_crop(plan, model, *, scan=None, required_frames=None, ffmpeg="ffmpeg"):
    from collections import Counter
    scan = scan or partial(scan_filter, ffmpeg=ffmpeg)
    track = next((s for s in plan["streams"] if s["kind"] == "video" and not s["picture"]), None)
    if track is None:
        return False
    presets = {"Default":(8,1,55,.09,2,10,1,9,15), "Deep":(15,2,60,.09,2,8,1,11,19),
               "Extreme":(25,1,55,.09,2,5,1,13,23)}
    mode = model.get("detection_mode","Default")
    if mode == "Custom":
        fields = ("analysis_frames","min_crop_difference","consistency_threshold","cropdetect_limit",
                  "cropdetect_round","cluster_tolerance_percent","min_crop_resolution_percent")
        settings = tuple(model.get(key,default) for key,default in zip(fields,(15,10,65,.1,5,5,50))) + (11,19)
    else:
        settings = presets.get(mode,presets["Default"])
    frames, difference, consistency, limit, rounding, tolerance, minimum, low, high = settings
    width, height, duration = track["width"], track["height"], int(track["duration"] or 0)
    if min(width, height, duration) < 1:
        return False
    segments = round(low + (high-low)*max(0,min(1,(duration-1200)/4200)))
    counts = Counter()
    detections = 0
    for i in range(1, segments - 2):
        seek = round(i * (duration / segments), 2)
        try:
            log = scan(plan["path"], seek, ["-vf", f"cropdetect={limit}:{rounding}:0",
                                           "-frames:v", str(frames)], timeout=30)
        except (ValueError, subprocess.TimeoutExpired):
            continue
        for line in log.splitlines():
            match = re.search(r"crop=(\d+):(\d+):(\d+):(\d+)", line)
            if match is None:
                continue
            detections += 1
            w,h,x,y = map(int,match.groups())
            if w >= width * (minimum / 100) and h >= height * (minimum / 100):
                counts[w,h,x,y] += 1
    sample_frames = model.get("analysis_frames", 15) if required_frames is None else required_frames
    required = max(1, math.ceil((segments - 3) * sample_frames * .1))
    if detections < required or not counts:
        return False
    horizontal = max(rounding, round(width * (tolerance / 100)))
    vertical = max(rounding, round(height * (tolerance / 100)))
    thresholds = (horizontal, vertical, horizontal, vertical)
    clusters = []
    for rect, count in counts.most_common():
        for seed, members in clusters:
            if all(abs(a-b) <= threshold for a,b,threshold in zip(rect, seed, thresholds)):
                members[rect] = count
                break
        else:
            clusters.append((rect,Counter({rect:count})))
    ranked = sorted(clusters,key=lambda c:c[1].total(),reverse=True)
    rect, members = ranked[0]
    if members.total()*100 < consistency*detections:
        return False
    for alternative, group in ranked[1:2]:
        if group.total()*100 <= detections*model.get("significant_alternative_crop_percent",30):
            continue
        def contains(a,b):
            return a[2]<=b[2] and a[3]<=b[3] and a[2]+a[0]>=b[2]+b[0] and a[3]+a[1]>=b[3]+b[1]
        if contains(alternative,rect):
            members = group
        elif not contains(rect,alternative):
            return False
    # Equal-frequency rectangles favor the smallest area, then the leftmost and topmost offsets.
    rect = min(members, key=lambda r: (-members[r], r[0] * r[1], r[2], r[3]))
    if rounding <= 0:
        raise ValueError("Crop detection rounding must be positive")
    w,h,x,y = (round(value / rounding) * rounding for value in rect)
    if width-w+height-h < model.get("min_crop_difference",10) or (w,h)==(width,height):
        return False
    track["crop"] = f"crop={w}:{h}:{x}:{y}"
    return True


def crop(plan,model,*,ffmpeg="ffmpeg"):
    if not any(s["kind"] == "video" for s in plan["streams"]):
        raise ValueError("No Video streams found.")
    track=next((s for s in plan["streams"] if s["kind"]=="video" and not s["picture"]),None)
    if not track:
        return False
    width,height=track["width"],track["height"]
    crops=[]
    for t in crop_sample_times(track["duration"] or 0):
        try:
            log = scan_filter(plan["path"], t, ["-vf", "cropdetect", "-frames:v", "25"],
                              timeout=30, ffmpeg=ffmpeg)
        except (ValueError, subprocess.TimeoutExpired):
            return False
        rectangles=[tuple(map(int,m)) for m in re.findall(r"crop=(\d+):(\d+):(\d+):(\d+)",log)]
        crops.extend((w,h,x,y) for w,h,x,y in rectangles if w>0 and h>0 and x+w<=width and y+h<=height)
    if not crops:
        return False
    w,h=max(c[0] for c in crops),max(c[1] for c in crops)
    left,top=min(c[2] for c in crops),min(c[3] for c in crops)
    if (w,h)==(width,height) or width-w+height-h<=model.get("cropping_threshold",10):
        return False
    track["crop"]=f"crop={w}:{h}:{left}:{top}"
    return True


def detect_trailing_silence(path, duration, threshold, minimum, *, ffmpeg, log, cancelled=None):
    from native_variables import Double

    if duration <= 0:
        log("Error: Invalid video duration detected.")
        return None
    window = max(600, duration * 0.2)
    seek = max(0, duration - window)
    log(f"Info: Video Duration: {Double(duration)} seconds")
    log(f"Info: Scan Window: {Double(window)} seconds")
    log(f"Info: Start time: {Double(seek)} seconds")
    seek_argument = f"{seek:.2f}".rstrip("0").rstrip(".")
    filter_value = f"silencedetect=noise={threshold}dB:d={minimum}"
    command = [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "info", *INPUT_OPTIONS,
               "-ss", seek_argument, "-i", str(path), "-af", filter_value, "-f", "null", "-"]
    try:
        result = ffmpeg_with_progress(command, cancelled=cancelled, timeout=None)
    except InterruptedError:
        raise
    except OSError as error:
        log(f"Error: Silence detection failed: {error}")
        return None
    output = b"\n".join((result.stdout or b"", result.stderr or b"")).decode(errors="replace")
    if not output.strip():
        log("Info: No output received from FFmpeg.")
        return None
    matches = re.findall(r"silence_(start|end):\s*(\d+(?:\.\d+)?)", output)
    if not matches:
        log("Info: No silence detected in the designated scan window.")
        return None
    start = None
    for event, stamp in matches:
        seconds = float(stamp)
        log(f"Info: Match {event} {Double(seconds)} seconds")
        if event == "start":
            start = seconds
        elif start is not None:
            if duration - (seek + seconds) <= 10:
                cut = seek + start
                log(f"Info: Valid trailing silence detected. Cut point: {cut:.2f}s")
                return cut
            start = None
    if start is not None:
        cut = seek + start
        log(f"Info: Unterminated silence reaching end of stream. Cut point: {cut:.2f}s")
        return cut
    return None


def trim(plan, model, *, variables=None, log=None, ffmpeg="ffmpeg", cancelled=None):
    from native_media import VideoTimeSpan, cached_video_info, duration_ticks

    log = log or (lambda _: None)
    path = Path(plan.get("working_path", plan["path"]))
    duration = plan["duration"]
    audio = any(track["kind"] == "audio" for track in plan["streams"])
    if plan.get("element_model"):
        snapshot = cached_video_info(path, variables if variables is not None else {}, log)
        source = snapshot.get("video_info.details") if snapshot is not None else None
        audio = bool(source and source.get("AudioStreams"))
        tracks = (source or {}).get("VideoStreams") or ()
        durations = (duration_ticks(track.get("Duration") or "00:00:00") / 10_000_000 for track in tracks)
        duration = next((seconds for seconds in durations if seconds > 0), 0)
    if not audio:
        log("Info: No audio streams found.")
        return False
    threshold = max(-60, min(-10, model.get("silence_threshold_db", -30)))
    minimum = max(1, min(600, model.get("minimum_silence_duration", 5)))
    cut = detect_trailing_silence(path, duration, threshold, minimum, ffmpeg=ffmpeg, log=log, cancelled=cancelled)
    if cut is None:
        log("Info: No trailing silence detected.")
        return False
    log(f"Info: Silence start confirmed at: {VideoTimeSpan(cut)}")
    plan.update(trim_end=cut, force_encode=True)
    return True


# ISO 639-2 registration authority table, https://www.loc.gov/standards/iso639-2/
LANGUAGE_NAMES = {}
LANGUAGE_ALIASES = {}
TITLE_LANGUAGES = {}
SHORT_LANGUAGE_CODES = {}
for bibliographic, terminology, short_code, english_names in json.loads(Path(__file__).with_name("iso639.json").read_text(encoding="utf-8")):
    language_code = terminology or bibliographic
    LANGUAGE_NAMES[language_code] = english_names.split("; ")[0]
    for alias in (short_code, bibliographic):
        if alias and alias != language_code:
            LANGUAGE_ALIASES[alias] = language_code
    for name in [bibliographic, terminology, *english_names.split("; ")]:
        if name:
            TITLE_LANGUAGES.setdefault(name.casefold(), language_code)
    if short_code:
        SHORT_LANGUAGE_CODES[short_code] = language_code

TITLE_LANGUAGE_EXCEPTIONS = json.loads(Path(__file__).with_name("title_language_exceptions.json").read_text(encoding="utf-8"))

IGNORED_TITLE_WORDS = set("ssa ass srt pgs sub subs alt del chan vote fang main sdh cc hi forced default commentary signs songs full aac ac3 eac3 dts truehd atmos flac opus pcm lpcm mp3 vorbis stereo mono surround".split())


def language_from_title(title):
    title = title.strip().casefold()
    if title in TITLE_LANGUAGE_EXCEPTIONS:
        return TITLE_LANGUAGE_EXCEPTIONS[title]
    exact = TITLE_LANGUAGES.get(title) or SHORT_LANGUAGE_CODES.get(title)
    if exact:
        return exact
    words = re.findall(r"[^\W\d_]+", title)
    for length in range(min(4, len(words)), 0, -1):
        for start in range(len(words) - length + 1):
            phrase = " ".join(words[start:start + length])
            if phrase not in IGNORED_TITLE_WORDS and (phrase not in SHORT_LANGUAGE_CODES or phrase in TITLE_LANGUAGES):
                code = TITLE_LANGUAGE_EXCEPTIONS.get(phrase, TITLE_LANGUAGES.get(phrase))
                if code:
                    return code
    return None


COMMERCIAL_CODECS = {
    "DTS": "Digital Theater Systems", "AC3": "Dolby Digital", "EAC3": "Dolby Digital Plus",
    "DOLBY DIGITAL": "Dolby Digital", "DOLBY DIGITAL PLUS": "Dolby Digital Plus",
    "DOLBY DIGITAL ATMOS": "Dolby Digital Atmos", "DOLBY TRUEHD": "Dolby TrueHD",
    "DTS-HD MASTER AUDIO": "DTS-HD Master Audio", "VORBIS": "Vorbis",
}

TITLE_FIELDS = (
    "lang-iso2!", "lang-iso1!", "lang!", "!lang-iso2", "!lang-iso1", "!lang",
    "lang-iso1", "lang-iso2", "lang", "!codec-cc", "codec-cc!", "codec-cc", "!codec", "!codec!", "codec",
    "default", "forced", "cc", "closedcaptions", "hi", "hearingimpared", "sdh", "numchannels",
    "channels", "bitrate", "samplerate", "sample-rate", "sample", "fps", "!resolution", "resolution",
    "!pixelformat!", "!pixelformat", "pixelformat", "!dynamicrange!", "!dynamicrange", "dynamicrange", "dimensions",
)


def format_track_title(template, separator, values, log=None):
    title = template
    for field in TITLE_FIELDS:
        if field == "fps" and "!fps" in title:
            field = "!fps"
        if field not in title:
            continue
        value = values.get(field.strip("!"), "")
        if field in values:
            value = values[field]
        elif field.startswith("!"):
            value = value.lower()
        elif field.endswith("!"):
            value = value.upper()
        previous = title
        token = field
        if field.startswith("!"):
            token = "lower-" + field[1:]
        elif field.endswith("!"):
            token = field[0] + "-upper"
        if token != field:
            title = title.replace(field,token)
        title = re.sub(re.escape(token) + r"(?=\s*\b|$)", lambda _:value, title, flags=re.I)
        if not value and separator:
            title = re.sub(r"\s*" + re.escape(separator) + r"\s*",lambda _:separator,title)
        if log:
            log(f"Info: Replaced field '{token}' in '{previous}' with '{title}'")
    delimiter = separator.strip()
    if delimiter:
        doubled = separator + separator
        for _ in range(99):
            if not title.endswith(separator):
                break
            title = title[:-len(separator)]
        for _ in range(99):
            if not title.startswith(separator):
                break
            title = title[len(separator):]
        while doubled in title:
            title = title.replace(doubled,separator).replace("  "," ")
        end, start = separator.rstrip(), separator.lstrip()
        for _ in range(99):
            if not title.endswith(end):
                break
            title = title[:-len(end)]
        for _ in range(99):
            if not title.startswith(start):
                break
            title = title[len(start):]
        for repeated in (doubled.lstrip(),doubled.rstrip()):
            while repeated in title and repeated != separator:
                title = title.replace(repeated,separator).replace("  "," ")
        literal = re.escape(delimiter)
        title = re.sub(literal + r"(?:\s*" + literal + r")+", lambda _: separator, title)
        while "  " in title:
            title = title.replace("  "," ")
    title = title.strip()
    return "" if title == delimiter else title



TITLE_LANGUAGE_DISPLAY = json.loads(Path(__file__).with_name("title_language_display.json").read_text(encoding="utf-8"))
ISO1_BY_LANGUAGE = {code: short for short, code in SHORT_LANGUAGE_CODES.items()}


def title_language_fields(tag):
    override = TITLE_LANGUAGE_DISPLAY.get(tag) or TITLE_LANGUAGE_DISPLAY.get(tag.casefold())
    if override:
        return [tag if value is None else value for value in override]
    code = canon(tag)
    return LANGUAGE_NAMES.get(code, tag), ISO1_BY_LANGUAGE.get(code, tag), code if code in LANGUAGE_NAMES else tag


SIDECAR_LANGUAGES = json.loads(Path(__file__).with_name("sidecar_languages.json").read_text(encoding="utf-8"))
SIDECAR_PRINT_NAMES = SIDECAR_LANGUAGES["short_names"]
SIDECAR_ISO_CODES = SIDECAR_LANGUAGES["iso2"]


def remove_sidecar_section(suffix, token):
    token = re.escape(token)
    for pattern in (rf"\.{token}(?:\.|$)", rf"\({token}(?:\)|$)", rf"-{token}(?:-|$)"):
        remainder, matched = re.subn(pattern, "", suffix, flags=re.IGNORECASE)
        if matched:
            remainder = remainder.replace("..", ".").replace("  ", " ").replace("--", "-")
            return remainder.strip(".-"), True
    return suffix, False


def sidecar_filename_info(source, stem):
    matched = stem.casefold().startswith(source.casefold())
    if source.casefold() == stem.casefold():
        return matched, "", set()
    suffix = stem[len(source):].lstrip(" .-_") if stem.startswith(source) else stem
    suffix, captions = remove_sidecar_section(suffix, "closedcaptions")
    if not captions:
        suffix, captions = remove_sidecar_section(suffix, "cc")
    flags = set()
    for token in ("forced", "default", "commentary"):
        suffix, present = remove_sidecar_section(suffix, token)
        if present:
            flags.add(token)
    if captions:
        flags.add("hearing_impaired")
    else:
        suffix, hearing_impaired = remove_sidecar_section(suffix, "hearing impaired")
        if hearing_impaired:
            flags.add("hearing_impaired")
    suffix, sdh = remove_sidecar_section(suffix, "sdh")
    label = ""
    for marker, pattern in ((".", r"(?:\.[A-Za-z]{2,3}){1,2}$"), ("(", r"\([A-Za-z]{2,3}\)")):
        remainder, count = re.subn(pattern, "", suffix)
        if not count:
            continue
        label = next((SIDECAR_PRINT_NAMES[code] for code in re.findall(re.escape(marker) + r"([a-z]{2})", suffix)
                      if code in SIDECAR_PRINT_NAMES), label)
        if label and marker == ".":
            for tag, present in (("HI", re.search(r"\.hi(?:\.|$)", suffix)),
                                 ("CC", captions or re.search(r"\.cc(?:\.|$)", suffix)),
                                 ("SDH", re.search(r"\.sdh(?:\.|$)", suffix))):
                if present:
                    label += f" ({tag})"
        elif label:
            for tag, present in (("HI", "(hi)" in stem.casefold()),
                                 ("CC", captions or "(cc)" in stem.casefold() or "closedcaptions" in stem.casefold()),
                                 ("SDH", "(sdh)" in stem.casefold())):
                if present:
                    label += f" ({tag})"
                    break
        if remainder.replace("  ", " ").strip().casefold() == source.casefold():
            matched = True
            break
    if not label:
        label = SIDECAR_ISO_CODES.get(suffix.casefold(), "")
    if sdh and label and not label.endswith("(SDH)"):
        label += " (SDH)"
    if sdh or label.endswith(("(HI)", "(CC)")):
        flags.add("hearing_impaired")
    return matched, label, flags


def native_sidecar_metadata(stem, original, working, model, variables):
    from native_variables import expand

    original_matched, original_label, original_flags = sidecar_filename_info(original, stem)
    working_matched, working_label, working_flags = sidecar_filename_info(working, stem)
    match_filename = model.get("match_filename")
    if match_filename and not (original_matched or working_matched):
        return None
    detected = working_label or original_label
    configured = expand(model.get("language") or "", variables)
    label = (detected or configured) if match_filename else (configured or detected)
    flags = original_flags | working_flags
    title = expand(model.get("title") or "", variables)
    if not title:
        title = label
        if "commentary" in flags:
            title = f"{title} (Commentary)" if title else "Commentary"
    token = label.partition(" ")[0]
    language = SIDECAR_ISO_CODES.get(token.casefold(), token).strip()
    return language, title, flags


def channel_title_fields(count, codec):
    numeric = f"{count:.1f}"
    if abs(count - 1) < 0.05:
        layout = "Mono"
    elif abs(count - 2) < 0.05:
        layout = "Stereo"
    elif abs(count - 6) < 0.05 or codec.lower() == "ac3":
        layout = "5.1"
    elif abs(count - 8) < 0.05:
        layout = "7.1"
    else:
        layout = numeric if count > 0 else ""
    return {"channels": layout, "numchannels": numeric}


def sort_tracks(plan, model, variables):
    from file_properties import string_matches
    from native_variables import NUMERIC_RANGE, matches_expression
    kind = {"Audio":"audio", "Subtitle":"subtitle"}.get(model.get("stream_type"))
    sorters = model.get("sorters") or []
    if not kind or not sorters:
        return False
    positions = [i for i, stream in enumerate(plan["streams"]) if stream["kind"] == kind]
    tracks = [plan["streams"][i] for i in positions]

    def sort_key(track):
        result = []
        for sorter in sorters:
            key = sorter["Key"].removesuffix("Desc")
            reverse = key != sorter["Key"]
            value = sorter["Value"]
            width = {"Bitrate":15,"Channels":2}.get(key, 1) if not value.strip() else 1
            if value.startswith("{") and value.endswith("}"):
                value = str(variables.get(value[1:-1], ""))
            else:
                value = str(variables.get(value, value))
            if key == "Language":
                score = int(not language_matches(value, track["lang"], variables))
            elif key in ("Default","Forced"):
                want = value == "1" or value.strip().lower() == "true"
                score = int(track[key.lower()] != want) if kind != "audio" or key != "Forced" else 0
            elif key in ("Bitrate","Channels") and kind == "audio":
                number = (track.get("planned_channels") or audio_source_layout(track)) if key == "Channels" else track.get("source_bitrate", track["bitrate"])
                if re.match(r"^\s*[<>=!]", value) or NUMERIC_RANGE.fullmatch(value.strip()):
                    score = int(not matches_expression(number, value.strip()))
                else:
                    score = round(number * (10 if key == "Channels" and not value.strip() else 1))
            else:
                actual = track.get("planned_codec", track["codec"]) if key == "Codec" else track.get(key.lower(), "")
                score = int(not string_matches(value, str(actual)))
            digits = str(score).zfill(width)
            if reverse:
                digits = digits.translate(str.maketrans("0123456789","9876543210")).lstrip("0") or "0"
            result.append(digits[:width].zfill(width))
        return result

    ordered = sorted(tracks, key=sort_key)
    changed = any(a is not b for a,b in zip(tracks, ordered))
    for index, (position, track) in enumerate(zip(positions, ordered)):
        plan["streams"][position] = track
        if model.get("set_first_default") and track["default"] != (index == 0):
            track["default"] = index == 0
            track["default_changed"] = changed = True
    order = plan[kind + "_order"]
    active = {id(track) for track in tracks}
    iterator = iter(ordered)
    order[:] = [next(iterator) if id(track) in active else track for track in order]
    return changed


def clean_override_title(title):
    title = re.sub(r"[\s,-]+(?=[)\]}])", "", title)
    title = re.sub(r"\([\s,-]*\)|\[[\s,-]*\]|\{[\s,-]*\}", "", title)
    title = re.sub(r"([\s,-]\s*)+([,-])", r"\2", title)
    title = re.sub(r"^[\s,-]+|[\s,-]+$", "", title)
    title = re.sub(r"\s*,\s*", ", ", title)
    return " ".join(re.sub(r"\s*-\s*", " - ", title).split())


def set_titles(plan,model,variables,log=None):
    from native_variables import expand, variable_text
    stream_type = model.get("stream_type") or "Audio"
    template = expand(model.get("format") or "", variables)
    override = False
    for key, target in (("SetAudioTitleFormat", "Audio"), ("SetSubtitleTitleFormat", "Subtitle")):
        actual = next((name for name in variables if isinstance(name,str) and name.lower() == key.lower()), None)
        if actual is not None:
            value = variables.pop(actual)
            if value is None:
                continue
            template = variable_text(value)
            if not template.strip():
                if log:
                    log(f"Info: {key} is empty, not setting subtitle title format")
                return False
            if log:
                log(f"Info: Using set {target.lower()} title format: {template}")
            stream_type = target
            override = True
            break
    types = ("video",) if stream_type == "Video" else STREAM_TYPES[stream_type]
    separator = model.get("separator") or " "
    if log:
        log(f"Info: Format: '{model.get('format') or ''}'")
        log("Info: Using variable formatter method" if override else f"Info: Separator: '{separator}'")
    changed=False
    tracks = []
    for kind in types:
        if kind in ("audio","subtitle"):
            tracks.extend(plan[kind + "_order"])
        else:
            tracks.extend(track for track in plan["streams"] if track["kind"] == kind)
    for track in tracks:
        titles = [(track.get(key) or "").lower() for key in ("title", "source_title")]
        languages = [(track.get(key) or "").lower() for key in ("lang", "source_language")]
        commentary = track["kind"] in ("audio", "subtitle") and (
            any("comment" in value or "trivia" in value for value in titles)
            or any("comment" in value for value in languages))
        if commentary and model.get("commentary_format"):
            if model.get("commentary_format") == "Leave":
                continue
            title = "Commentary"
        else:
            name, short, long = title_language_fields(track["lang"])
            codec = track.get("planned_codec") or track["opts"].get("c", track["codec"]) or ""
            values = {"lang": name, "lang-iso2": long, "lang-iso1": short,
                      "codec": codec.upper(), "default": "Default" if track["default"] else "",
                      "forced": "Forced" if track["forced"] else "", "channels": ""}
            if track["kind"] == "subtitle":
                labels = [track.get(key) or "" for key in ("title", "lang", "source_title", "source_language")]
                if any(re.search(r"\bHI\b|\bHEARING IMPAIRED\b", label, re.I) for label in labels):
                    values.update(hi="HI", hearingimpared="Hearing Impared")
                if any(re.search(r"\bCC\b|\bCLOSED CAPTIONS\b", label, re.I) for label in labels):
                    values.update(cc="CC", closedcaptions="Closed Captions")
                if any(re.search(r"\SDH\b", label, re.I) for label in labels):
                    values["sdh"] = "SDH"
            values["codec-cc"] = COMMERCIAL_CODECS.get(codec.upper(), codec.upper())
            if track["bitrate"] >= 1:
                values["bitrate"] = f'{track["bitrate"] / 1000:.1f}'.removesuffix(".0") + "Kbps"
            if track["kind"] == "video":
                from native_media import decoder_pixel_format
                from native_variables import Single
                fps = track.get("parsed_fps")
                if fps is None:
                    try:
                        fps = float(Fraction(track["source_fps"]))
                    except (ValueError, ZeroDivisionError):
                        fps = 0
                if fps > 0:
                    values["fps"] = f"{Single(fps)}FPS"
                pixel_format = decoder_pixel_format(track["pix"]) or ""
                values["!pixelformat!"] = pixel_format
                values["pixelformat"] = pixel_format.upper()
                values["dynamicrange"] = values["!dynamicrange!"] = "HDR" if track["hdr"] else "SDR"
                width, height = track["width"], track["height"]
                if min(width,height) < 100:
                    width = height = 0
                side = max(width,height)
                for low, high, label in ((600, 700, "480P"), (1220, 1340, "720P"),
                                         (1860, 1980, "1080P"), (2500, 2620, "1440P"), (3780, 3900, "4K")):
                    if low <= side <= high:
                        values["resolution"] = label
                        break
                values["dimensions"] = f"{width}x{height}"
            count = 0
            if track["kind"] == "audio":
                count = float(track["opts"].get("ac") or track.get("planned_channels") or audio_source_layout(track))
                if track.get("rate") and float(track["rate"]) > 0:
                    rate = f'{float(track["rate"]) / 1000:.1f}'.removesuffix(".0") + "kHz"
                    values.update(dict.fromkeys(("samplerate", "sample-rate", "sample"), rate))
            values.update(channel_title_fields(count, codec))
            if override:
                fields = {key: values[key] for key in ("lang", "lang-iso1", "lang-iso2", "forced", "hi", "cc")
                          if values.get(key)}
                fields["codec"] = values["codec-cc"]
                if any(values.get(key) for key in ("hi", "cc", "sdh")):
                    fields["sdh"] = "SDH"
                from native_variables import Single
                if count > 0:
                    fields["channels"] = Single(count)
                if track["bitrate"] > 0:
                    fields["bitrate"] = Single(track["bitrate"])
                if track.get("rate") and int(track["rate"]) > 0:
                    fields["samplerate"] = int(track["rate"])
                title = clean_override_title(expand(template, fields))
            else:
                title = format_track_title(template, separator, values, log)
        if title!=track["title"]:
            if log:
                log(f"Info: Title changed from '{track['title'] or ''}' to '{title}'")
            changed=True
            track["new_title"]=track["title"]=title
    if log:
        log("Info: Changes were made" if changed else "Info: No changes made")
    return changed


def dovi_tool_path():
    installed = Path(__file__).resolve().parent.parent / "tools" / "dovi_tool"
    return shutil.which("dovi_tool") or shutil.which(str(installed))


def extract_dovi(plan, model):
    import base64
    video = next((s for s in plan["streams"] if s["kind"] == "video" and not s["picture"]), {})
    if video.get("dv_profile") not in (5, 7) or not dovi_tool_path():
        return False
    options = ["--mode", "2"]
    if model.get("use_crop_fix"):
        options.append("--crop")
    if model.get("remove_hdr_ten_plus"):
        options.append("--drop-hdr10plus")
    with agent_workspace.scratch(plan["path"]) as folder:
        source = Path(plan["path"])
        rpu = Path(folder, "original.rpu")
        try:
            if source.suffix.lower() != ".mkv":
                hevc = Path(folder, "original.hevc")
                child_process.run(["ffmpeg","-nostdin","-v","error","-i",source,"-c:v","copy",hevc],
                               check=True,capture_output=True)
                source = hevc
            child_process.run([dovi_tool_path(),*options,"extract-rpu","-o",rpu,source],check=True,capture_output=True)
            data = rpu.read_bytes()
        except (OSError, subprocess.CalledProcessError):
            return False
    if not data:
        return False
    plan["dovi_restoration"] = (options, base64.b64encode(data).decode("ascii"))
    plan["dirty"] = True
    return True


def restore_dovi(dst, plan):
    import base64
    if plan["ext"] != "mkv":
        raise ValueError("Dolby Vision restoration requires MKV output")
    stream = next((s for s in start(dst,"output.mkv")["streams"] if s["kind"] == "video" and not s["picture"]), {})
    if stream.get("codec") != "hevc":
        raise ValueError("Dolby Vision restoration requires HEVC video")
    options, data = plan["dovi_restoration"]
    with tempfile.TemporaryDirectory(prefix="noctiflux-dovi-",dir=Path(dst).parent) as folder:
        root = Path(folder)
        raw, fixed, rpu, output = (root / name for name in ("converted.hevc","fixed.hevc","original.rpu","restored.mkv"))
        rpu.write_bytes(base64.b64decode(data))
        child_process.run(["mkvextract",dst,"tracks",f"0:{raw}"],capture_output=True,check=True)
        child_process.run([dovi_tool_path(),*options,"inject-rpu","--rpu-in",rpu,"--input",raw,"--output",fixed],
                       capture_output=True,check=True)
        cmd = ["mkvmerge","-o",output]
        if stream.get("source_fps") not in (None,"0/0","0/1"):
            cmd.extend(["--default-duration",f'0:{stream["source_fps"]}fps',"--fix-bitstream-timing-information","0"])
        child_process.run([*cmd,fixed,"-D",dst,"--track-order","1:0"],capture_output=True,check=True)
        os.replace(output,dst)


def estimated_time(seconds):
    if seconds < 1:
        return "1 second"
    for threshold, unit, label in ((120,1,"seconds"), (7200,60,"minutes"), (86400,3600,"hours")):
        if seconds < threshold:
            return f"{int(seconds/unit)} {label}"
    return f"{int(seconds/86400)} days"


def ffmpeg_status(line, source_fps):
    line = line.removeprefix(b"[info] ")
    if not line.startswith((b"frame=", b"size=")):
        return None, {}
    metrics = {}
    for name, pattern in (("FPS", rb"fps=\s?(\d+(?:\.\d+)?)"),
                          ("Speed", rb"speed=\s?(\d+(?:\.\d+)?)"),
                          ("Bitrate", rb"bitrate=\s?(\d+(?:\.\d+)?kbits)")):
        if match := re.search(pattern, line):
            metrics[name] = match[1].decode("ascii")
    frame = re.search(rb"frame=\s*(\d+)", line)
    fps = re.search(rb"fps=\s*(\d+(?:\.\d+)?)", line)
    measured = float(fps[1]) if fps else 0
    if fps and b"speed=N/A" in line and source_fps and source_fps > 0:
        metrics["Speed"] = f"{measured/source_fps:.2f}x"
    if timecode := re.search(rb"time=(\d+):(\d+):(\d+\.\d+)", line):
        hours, minutes, seconds = timecode.groups()
        return int(hours)*3600 + int(minutes)*60 + float(seconds), metrics
    if frame and int(frame[1]) > 0 and measured > 0:
        return round(int(frame[1])/measured, 7), metrics
    return None, metrics


def ffmpeg_codec_labels(args, video_index):
    if video_index is None:
        return None, None
    video = "copy"
    input_end = max((index for index, arg in enumerate(args) if arg == "-i"), default=0)
    selectors = ("", ":v", ":v:0", f":{video_index}")
    codec_flags = {flag + suffix for flag in ("-c","-codec") for suffix in selectors} | {"-vcodec"}
    for index in range(input_end+1, len(args)-1):
        if args[index] in codec_flags:
            video = args[index+1]
    decoder = "Copy" if video == "copy" else "CPU"
    if "-hwaccel" in args:
        option = args.index("-hwaccel")+1
        hardware = {"qsv":"QSV","cuda":"NVIDIA","amf":"AMD","vulkan":"Vulkan","vaapi":"VAAPI",
                    "dxva2":"dxva2","d3d11va":"d3d11va","opencl":"opencl","videotoolbox":"VideoToolbox"}
        decoder = hardware.get(args[option]) if option < len(args) else None
    encoder = None
    for suffix, label in (("_qsv","QSV"),("_nvenc","NVIDIA"),("_amf","AMF"),("_vaapi","VAAPI"),
                          ("_videotoolbox","VideoToolbox")):
        if video.endswith(suffix):
            encoder = label
            break
    if video.startswith(("libx","libvpx")):
        encoder = "CPU"
    return decoder, encoder


def enable_command_planner(variables):
    return str(variables.get("UseFFmpegCommand")).casefold() in ("true", "1")


def command_probe_limits(probe_size, analysis_duration, bitrate, incomplete_audio):
    if bitrate is None:
        return probe_size, analysis_duration
    seconds = min(10, analysis_duration // 1_000_000)
    if incomplete_audio:
        seconds = 30
        analysis_duration = max(analysis_duration, 30_000_000)
    minimum = math.ceil(max(0, bitrate) / 8 * seconds * 1.5 / 1_000_000)
    return min(1000, max(probe_size, minimum, 100 if incomplete_audio else 0)), analysis_duration


class BuilderOperation(str):
    def __new__(cls,plan,model,variables):
        value=super().__new__(cls,"FFmpeg Builder Executor")
        value.variables=variables
        value.plan=plan
        value.model=model
        value.log = lambda message: None
        value.original = None
        value.on_progress = None
        value.on_step_info = None
        value.cancelled = None
        value.keep_previous = model.get("keep_model",False)
        return value

    def run(self,src,dst,name):
        burn = next((s["burn_subtitle"] for s in self.plan["streams"] if "burn_subtitle" in s),None)
        steady = video_looks.wanted(self.plan)
        if burn is None and steady is None and not any("subtitle_text" in s for s in self.plan["streams"]):
            return self.encode(src,dst,name)
        with tempfile.TemporaryDirectory(prefix="noctiflux-subtitles-") as folder:
            if steady is not None:
                self.study(steady, folder)
            if burn is None:
                return self.encode(src,dst,name,subtitle_folder=Path(folder))
            subtitle=burn_subtitle_file(self.plan,burn,folder)
            return self.encode(src,dst,name,subtitle,Path(folder))

    def study(self, track, folder):
        """The first of the two passes that keep the picture steady."""
        plan = self.plan
        start, length = max(0, plan.get("start_time") or 0), plan.get("trim_end") or 0
        command = [native_optimize.encoder_executable(self.variables), "-nostdin", "-hide_banner", "-loglevel", "error", *INPUT_OPTIONS,
                   *(["-ss", str(start)] if start else []), *(["-t", str(length)] if length > 0 else []), "-i", plan["path"]]
        video_looks.study(command, plan, track, folder, self.log,
                          lambda args: ffmpeg_with_progress(args, cancelled=self.cancelled, timeout=None, **ffmpeg_affinity_options(self.variables, self.log)))

    def command(self,src,dst,subtitle,subtitle_folder,*,disable_hardware_decode=False,
                audio_fix=None, executable_override=None):
        plan=self.plan
        custom_parameters = encoder_custom_parameters(plan)
        if str(src)!=plan.get("working_path",plan["path"]):
            raise ValueError("Working file changed after FFmpeg Builder Start")
        ext=plan["ext"]
        if ext not in CONTAINERS:
            raise ValueError("Unrecognized output container; add a remux step")
        executable = executable_override or native_optimize.encoder_executable(self.variables)
        cmd=[executable,"-nostdin","-hide_banner","-loglevel","error","-y",*INPUT_OPTIONS]
        tone_mapping = any(s.get("tone_map") for s in plan["streams"])
        if subtitle is not None or tone_mapping:
            available = child_process.run([executable,"-filters"],capture_output=True).stdout
            if (subtitle is not None and not re.search(rb"\bsubtitles\s+V->V",available)) or (tone_mapping and b" zscale " not in available):
                from imageio_ffmpeg import get_ffmpeg_exe
                cmd[0] = get_ffmpeg_exe()
        video_tracks=[s for s in plan["streams"] if s["kind"]=="video" and not s["picture"]]
        if any(track["opts"].get("c") == "-q:v" for track in video_tracks):
            raise ValueError("The AV1 Intel QSV fallback did not select an encoder")
        from native_media import VideoTimeSpan
        start_time=max(0,plan.get("start_time") or 0)
        cut_duration=plan.get("trim_end") or 0
        expected_duration=cut_duration
        if cut_duration<=0:
            expected_duration=max((track.get("duration") or 0 for track in video_tracks),default=0)-start_time
        self.variables["FmpegModelFinalDuration"] = VideoTimeSpan(expected_duration or 0)
        decoding = str(self.model.get("hardware_decoding")).lower()
        automatic = decoding in ("auto", "none") and any(s["opts"].get("c") for s in video_tracks)
        command_enabled = enable_command_planner(self.variables)
        use_command = audio_fix is not None or disable_hardware_decode or command_enabled
        encoders = [track["opts"].get("c", "") for track in video_tracks]
        placements = {}
        if use_command:
            from native_media import DEFAULT_VIDEO_PROBE_LIMITS, VIDEO_PROBE_LIMITS
            limits = self.variables.get(VIDEO_PROBE_LIMITS, DEFAULT_VIDEO_PROBE_LIMITS)
            probe_size, analysis_duration = command_probe_limits(*limits, plan.get("source_probe_bitrate"),
                                                                 plan.get("incomplete_source_audio", False))
            cmd.extend(("-fflags", "+genpts", "-probesize", f"{probe_size}M", "-analyzeduration", str(analysis_duration)))
            decode = not disable_hardware_decode and decoding not in ("false", "0")
            capabilities = (native_builder_hardware.available_filters(cmd[0])
                            if any(native_builder_hardware.hardware_api(encoder) != "None" for encoder in encoders)
                            else frozenset())
            burn_filter = burn_subtitle_filter(subtitle, start_time) if subtitle is not None else None
            decoder, placements = native_builder_hardware.plan_video(
                video_tracks, plan.get("gpu_index", 1), plan.get("device"), decode, capabilities, burn_filter,
                windows=sys.platform == "win32")
            cmd.extend(decoder)
        else:
            uses_hardware_encoder = any(native_builder_hardware.hardware_api(encoder) != "None" for encoder in encoders)
            can_auto_decode = automatic and all(
                ("10" in s["pix"]) == ("10" in s["opts"].get("pix_fmt", s["pix"])) for s in video_tracks
            )
            if uses_hardware_encoder and (decoding in ("true", "1") or can_auto_decode):
                cmd.extend(["-hwaccel","auto"])
            cmd.extend(encoder_device_args(encoders,plan.get("gpu_index",1),plan.get("device")))
        if start_time:
            cmd += ["-ss",str(start_time)]
        if cut_duration>0:
            cmd += ["-t",str(cut_duration)]
        if audio_fix:
            cmd.extend(audio_fix.input_parameters(plan["streams"], 0))
        cmd += ["-i", plan["path"]]
        import native_files as files
        additional_inputs = plan.get("additional_inputs", [])
        text_sidecars = plan.get("text_sidecar_inputs", ())
        for index, (filename, signature) in enumerate(additional_inputs, 1):
            entry = Path(filename)
            if entry.is_symlink() or files.signature(entry.stat()) != signature:
                raise ValueError("Additional FFmpeg input changed after selection")
            if audio_fix:
                cmd.extend(audio_fix.input_parameters(plan["streams"], index))
            if index in text_sidecars:
                cmd.extend(("-protocol_whitelist", "file,pipe", "-format_whitelist", TEXT_SIDECAR_FORMATS))
            cmd += ["-i", filename]
        chapter_index = 1 + len(additional_inputs)
        chapter_data = None
        if plan.get("chapter_intervals"):
            lines = [";FFMETADATA1"]
            for start, end in plan["chapter_intervals"]:
                lines.extend(("[CHAPTER]", "TIMEBASE=1/1000", f"START={chapter_milliseconds(start)}", f"END={chapter_milliseconds(end)}"))
            chapter_data = ("\n".join(lines) + "\n").encode()
            cmd += ["-f", "ffmetadata", "-i", "pipe:0"]
        mapped = [s for s in plan["streams"] if s["kind"] != "attachment" or not plan.get("remove_attachments")]
        subtitle_codecs = {}
        for stream in mapped:
            if stream["kind"] != "subtitle":
                continue
            if "subtitle_text" in stream:
                source = "srt"
            elif stream.get("external_input") in text_sidecars and ext == "mkv":
                source = ext
            else:
                source = stream.get("source_ext", plan.get("source_ext", ext))
            codec = subtitle_output_codec(stream["codec"], source, ext)
            if (ext == "mkv" and stream["codec"] == "webvtt" and stream.get("preserve_webvtt")
                    and "c" not in stream["opts"]):
                codec = "webvtt"
            subtitle_codecs[id(stream)] = codec
        mapped = [s for s in mapped if subtitle_codecs.get(id(s),"copy") is not None]
        mappings = []
        next_input = chapter_index + int(chapter_data is not None)
        for s in mapped:
            if "subtitle_text" in s:
                suffix = "ass" if s["codec"] == "ass" else "srt"
                text_path = subtitle_folder/f"converted-{next_input}.{suffix}"
                text_path.write_text(s["subtitle_text"],encoding="utf-8")
                cmd.extend(["-i",str(text_path)])
                mappings.append(f"{next_input}:s:0")
                next_input += 1
            elif "external_input" in s:
                mappings.append(f'{s["external_input"]}:s:0')
            else:
                mappings.append("0:"+str(s["index"]))
        native_model = plan.get("element_model")
        if native_model:
            cmd.extend(custom_parameters)
        for i, mapping in enumerate(mappings):
            cmd.extend(["-map", f"[marked{i}]" if mapped[i].get("watermarks") else mapping])
        automatic_audio = {i for i, stream in enumerate(mapped)
                           if stream.get("volume_uses_container_encoder") and "c" not in stream["opts"]}
        cmd += ["-map_metadata", "-1" if plan.get("remove_metadata") else "0",
                "-map_chapters", str(chapter_index) if chapter_data else "0"]
        if not automatic_audio:
            cmd += ["-c", "copy"]
        for index,title in enumerate(plan.get("chapter_titles", [])):
            cmd += [f"-metadata:c:{index}", "title=" + title]
        if not plan.get("disable_metadata"):
            cmd += ["-metadata", "comment=Created by Noctiflux"]
        audio_has_default = native_model and any(s["kind"] == "audio" and s["default"] for s in mapped)
        for i,s in enumerate(mapped):
            codec = subtitle_codecs.get(id(s),"copy")
            if codec != "copy" or (automatic_audio and i not in automatic_audio and "c" not in s["opts"]):
                cmd.extend([f"-c:{i}", codec])
            placement = placements.get(id(s))
            for opt,val in s["opts"].items():
                if opt == "pix_fmt" and (placement["output"] == "Hardware" if placement else s["opts"].get("c", "").endswith("_vaapi")):
                    continue
                cmd += [f"-{opt}:{i}",val]
            if native_model and s["kind"] == "subtitle":
                flags = [flag for flag in ("default", "forced", "hearing_impaired") if s[flag]]
                cmd += [f"-disposition:{i}", "+".join(flags) or "0"]
            elif native_model and s["kind"] == "audio" and (audio_has_default or s.get("default_changed")
                                                            or s.get("default_script_changed")):
                cmd += [f"-disposition:{i}", "default" if s["default"] else "0"]
            else:
                flags = [("+" if s[flag] else "-") + flag for flag in ("default", "forced", "hearing_impaired")
                         if s.get(flag + "_changed") or s.get(flag + "_script_changed")]
                if flags:
                    cmd += [f"-disposition:{i}", "".join(flags)]
            if "tag" in s:
                cmd += [f"-tag:{i}",s["tag"]]
            if s.get("audio_filters"):
                if i not in automatic_audio and "c" not in s["opts"]:
                    codec={"mp3":"libmp3lame","opus":"libopus","vorbis":"libvorbis"}.get(s["codec"],s["codec"])
                    if codec not in ("libmp3lame","libopus","libvorbis","aac","ac3","eac3","flac","alac","pcm_s16le","pcm_s24le"):
                        raise ValueError("Choose a supported audio encoder before applying audio filters")
                    cmd += [f"-c:{i}",codec]
                cmd += [f"-filter:{i}",",".join(s["audio_filters"])]
                if i not in automatic_audio and "ar" not in s["opts"] and str(s["rate"]).isdigit():
                    cmd += [f"-ar:{i}", str(s["rate"])]
            if s.get("tone_map"):
                cmd.extend([f"-color_primaries:{i}","bt709",f"-color_trc:{i}","bt709",f"-colorspace:{i}","bt709"])
            if use_command:
                video_filters = placement["filters"] if placement else []
            else:
                video_filters = planned_video_filters(s,s["opts"])
                if not s["opts"] and s.get("denoise"):
                    video_filters.remove(s["denoise"])
                if s["opts"].get("c") in (None, "copy") and (fps_filter := s.get("fps_filter")):
                    video_filters.remove(fps_filter)
                if plan.get("element_model") and (s.get("crop") or s.get("scaling")):
                    if s["opts"].get("c") in (None, "copy"):
                        raise NativeMediaFailure("Video encoding is needed, but no encoding parameters set.")
                    if (scaling := s.get("scaling")) and (geometry := native_builder_hardware.scaling_geometry(
                            scaling, s.get("crop"), s["width"], s["height"], keep_zero=True)):
                        width, height, _, padding = geometry
                        normalized = f"scale={width}:{height}"
                        if padding:
                            normalized += "," + padding
                        video_filters[video_filters.index(scaling)] = normalized
                if subtitle is not None and "burn_subtitle" in s:
                    video_filters.append(burn_subtitle_filter(subtitle,plan.get("start_time",0)))
                video_filters.extend(f for f in s.get("custom_software_filters",[]) if f.strip())
                hardware_filters = [f for f in s.get("custom_hardware_filters",[]) if f.strip()]
                encoder = s["opts"].get("c","")
                if encoder.endswith("_vaapi") or (hardware_filters and encoder.endswith(("_nvenc","_qsv"))):
                    pixel_format = s["opts"].get("pix_fmt",s["pix"])
                    video_filters.append("format=p010le" if "10" in pixel_format else "format=nv12")
                    video_filters.append("hwupload_cuda" if encoder.endswith("_nvenc") else "hwupload")
                    video_filters.extend(hardware_filters)
            if video_filters or s.get("watermarks"):
                if "c" not in s["opts"]:
                    encoder={"h264":"libx264","hevc":"libx265","mpeg4":"mpeg4","mpeg2video":"mpeg2video"}.get(s["codec"])
                    if not encoder:
                        raise ValueError("Choose an output video encoder before applying video filters")
                    cmd += [f"-c:{i}",encoder]
                if s.get("watermarks"):
                    stages = []
                    base = f"[{mappings[i]}]"
                    if video_filters and not use_command:
                        stages.append(base + ",".join(video_filters) + f"[base{i}]")
                        base = f"[base{i}]"
                    for n,(index, filters, position) in enumerate(s["watermarks"]):
                        overlay = f"[{index}:v:0]"
                        if filters:
                            stages.append(overlay + ",".join(filters) + f"[wm{i}_{n}]")
                            overlay = f"[wm{i}_{n}]"
                        final_overlay = n+1 == len(s["watermarks"])
                        output = f"[marked{i}]" if final_overlay and not (use_command and video_filters) else f"[layer{i}_{n}]"
                        stages.append(base + overlay + "overlay=" + position + output)
                        base = output
                    if use_command and video_filters:
                        stages.append(base + ",".join(video_filters) + f"[marked{i}]")
                    cmd += ["-filter_complex",";".join(stages)]
                else:
                    cmd += [f"-filter:{i}",",".join(video_filters)]
            if "new_title" in s:
                cmd += [f"-metadata:s:{i}","title="+s["new_title"]]
            if "new_lang" in s:
                cmd += [f"-metadata:s:{i}","language="+s["new_lang"]]
        strictness = self.model.get("strictness")
        if command_enabled and plan.get("element_model"):
            if strictness is None:
                raise NativeMediaFailure("Object reference not set to an instance of an object.")
        elif not strictness or not strictness.strip():
            strictness = "-2"
        cmd += ["-strict", strictness]
        if not native_model:
            cmd.extend(custom_parameters)
        if plan.get("strip_dovi"):
            cmd.extend(["-bsf:v:0", "dovi_rpu=strip=1"])
        cmd+=["-f",CONTAINERS[ext],str(dst)]
        if any(s["kind"] == "audio" and (s.get("audio_filters") or s["opts"].get("c")) for s in mapped):
            cmd[cmd.index("-loglevel") + 1] = "info"
        cmd[1:] = replace_parameters(cmd[1:],plan.get("parameter_replacements",[]))
        if code := plan.get("pre_execute", "").strip():
            from native_javascript import run_flow_code

            try:
                response = run_flow_code(code, self.variables, src, self.original or src, self.log, ffmpeg_args=cmd[1:])
            except ValueError:
                self.log("PreExecute Exit Code: -1")
                raise
            port = response.get("value")
            if type(port) not in (int,float) or int(port)!=port:
                self.log("PreExecute Exit Code: -1")
                raise ValueError("FFmpeg Pre-Execute must return an integer exit code")
            self.log(f"PreExecute Exit Code: {int(port)}")
            if port < 0:
                raise ValueError(response.get("failure") or "FFmpeg Pre-Execute returned a negative exit code")
            if response["changed"]:
                self.log("Pre-Executor updated FFmpeg Arguments!")
            cmd[1:] = response["ffmpegArgs"]
        return cmd, mapped, subtitle_codecs, chapter_data, video_tracks, automatic, use_command

    def encode(self,src,dst,name,subtitle=None,subtitle_folder=None):
        plan = self.plan
        ext = plan["ext"]
        cmd, mapped, _, chapter_data, video_tracks, automatic, use_command = self.command(
            src, dst, subtitle, subtitle_folder)
        duration = plan.get("source_video_duration") or 0
        video_index = next((i for i,track in enumerate(mapped) if track["kind"] == "video" and not track["picture"]), None)
        from file_properties import ACCESS
        record = self.variables.get(ACCESS)

        def run_encode(args):
            if self.on_progress:
                self.on_progress(0)
            if self.on_step_info:
                for label in ("ETA", "FPS", "Speed", "Bitrate"):
                    self.on_step_info(label, None)
            if self.on_step_info or record:
                labels = zip(("Decoder", "Encoder"), ffmpeg_codec_labels(args, video_index))
                for label, value in labels:
                    if self.on_step_info:
                        self.on_step_info(label, value)
                    if record and value and value != "Copy":
                        record("record-running-total", label, value)
            started = time.monotonic()
            def report_time(seconds):
                if duration <= 0:
                    return
                percent = c_float(seconds / duration * 100).value
                if self.on_progress:
                    self.on_progress(min(100, percent))
                if self.on_step_info and percent > 0:
                    estimate = (time.monotonic() - started) * (100 - percent) / percent
                    self.on_step_info("ETA", estimated_time(estimate))

            def report_status(line):
                seconds, metrics = ffmpeg_status(line,plan.get("source_video_fps"))
                if self.on_step_info:
                    for name, value in metrics.items():
                        self.on_step_info(name,value)
                if seconds is not None:
                    report_time(seconds)

            def report_telemetry(microseconds, fps):
                if self.on_step_info:
                    self.on_step_info("FPS", str(fps) if fps is not None else None)
                report_time((microseconds // 10_000) / 100)

            observed = self.on_progress or self.on_step_info
            level = next((value for flag, value in zip(reversed(args[:-1]), reversed(args[1:]))
                          if flag in ("-loglevel", "-v")), "info").rsplit("+", 1)[-1]
            quiet = (level in {"quiet", "panic", "fatal", "error", "warning"}
                     or (level.lstrip("-").isdigit() and int(level) < 32))
            stats = observed and "-nostats" not in args
            status = report_status if stats and not quiet else None
            telemetry = report_telemetry if stats and quiet else None
            elapsed = (lambda microseconds: report_time((microseconds // 10_000) / 100)) if observed and not stats else None
            try:
                return ffmpeg_with_progress(args, elapsed=elapsed, status_line=status, telemetry=telemetry,
                                            cancelled=self.cancelled, input_data=chapter_data, stats_period=5,
                                            **ffmpeg_affinity_options(self.variables, self.log))
            except (InterruptedError, subprocess.TimeoutExpired):
                Path(dst).unlink(missing_ok=True)
                raise

        software_decoding = False
        result = run_encode(cmd)
        if result.returncode and b"unknown encoder 'libvorbis'" in result.stderr.lower():
            try:
                from imageio_ffmpeg import get_ffmpeg_exe
            except ImportError:
                pass
            else:
                cmd[0] = get_ffmpeg_exe()
                result = run_encode(cmd)
        if result.returncode and "-hwaccel" in cmd:
            message = result.stderr.lower()
            index = cmd.index("-hwaccel")
            filter_mismatch = (b"impossible to convert between the formats" in message
                               and b"error reinitializing filters" in message)
            windows_decoder_failed = (os.name == "nt" and automatic and b"device creation failed" in message
                                      and cmd[index+1:index+2] == ["auto"]
                                      and any(name in message for name in (b"dxva2", b"d3d11va", b"direct3d")))
            if filter_mismatch or windows_decoder_failed:
                if windows_decoder_failed:
                    self.log("Automatic hardware decoding could not start. Retrying with software decoding.")
                if use_command:
                    self.log("Hardware decoding produced unexpected frames, retrying with hardware decoding disabled")
                    software_decoding = True
                    cmd, _, _, chapter_data, _, _, _ = self.command(
                        src, dst, subtitle, subtitle_folder, disable_hardware_decode=True, executable_override=cmd[0])
                else:
                    cmd = cmd[:index] + cmd[index+2:]
                result = run_encode(cmd)
        if result.returncode:
            if use_command:
                fix = probe_audio_format_fix(result.stderr, mapped, cmd[0], self.log)
                if fix:
                    methods = [name for enabled, name in ((fix.core_only, "DTS core decoding"),
                               (fix.drop_changed, "changed audio frames dropped")) if enabled]
                    self.log("Audio format changed during the encode, retrying with " + " and ".join(methods))
                    cmd, _, _, chapter_data, _, _, _ = self.command(
                        src, dst, subtitle, subtitle_folder, disable_hardware_decode=software_decoding,
                        audio_fix=fix, executable_override=cmd[0])
                    result = run_encode(cmd)
            else:
                options = audio_reset_options(result.stderr, mapped)
                if options:
                    index = cmd.index("-i")
                    result = run_encode(cmd[:index] + options + cmd[index:])
        if result.returncode:
            Path(dst).unlink(missing_ok=True)
            detail = "FFmpeg Builder failed: " + result.stderr.decode(errors="replace")[-1400:]
            self.log(detail)
            raise NativeMediaFailure(detail, reported_reason="Video encoding failed. See the log for details.")
        if ext == "mkv" and self.model.get("refresh_metadata", True) and (mkvmerge := shutil.which("mkvmerge")):
            with tempfile.TemporaryDirectory(prefix="noctiflux-mkv-",dir=Path(dst).parent) as folder:
                fixed = Path(folder,"fixed.mkv")
                remux = child_process.run([mkvmerge,"-q","-o",fixed,dst],capture_output=True)
                if remux.returncode == 0 and fixed.is_file():
                    kinds = builder_stream_kinds(fixed, cmd[0])
                    expected = [stream["kind"] for stream in mapped]
                    if plan.get("element_model"):
                        # Matroska reports attachments after all media tracks, including merged sidecars.
                        expected.sort(key=lambda kind: kind == "attachment")
                    if kinds == expected:
                        os.replace(fixed,dst)
                    else:
                        self.log("Matroska metadata refresh changed the stream layout. Retaining the FFmpeg output.")
                else:
                    self.log("Matroska metadata refresh failed: "+remux.stderr.decode(errors="replace")[-500:])
        if plan.get("dovi_restoration"):
            restore_dovi(dst, plan)
        if self.model.get("refresh_metadata", True):
            from native_media import media_info, store_video_info

            updated = media_info(dst, variables=self.variables)
            if updated is not None:
                store_video_info(self.variables, updated)
        import native_files as files
        for filename, signature in plan.pop("delete_merged_inputs", {}).items():
            entry = Path(filename)
            if not entry.is_symlink() and entry.exists() and files.signature(entry.stat()) == signature:
                entry.unlink()
        if self.keep_previous or plan.get("element_model"):
            plan["working_path"] = str(dst)
        if any(track["opts"].get("c","copy")!="copy" for track in video_tracks):
            self.optimization=None
            for track in video_tracks:
                trial=track.get("optimizer_trial")
                if trial and trial[0]==track["opts"]:
                    self.optimization=trial[1]
                    break
        return str(Path(name).with_suffix("."+ext).name)


def builder_stream_kinds(path, ffmpeg):
    if ffprobe := shutil.which("ffprobe"):
        streams = child_process.run([ffprobe, "-v", "error", "-show_entries", "stream=codec_type",
                                  "-of", "json", path], capture_output=True, text=True)
        if streams.returncode:
            return None
        try:
            # Stream side data can append fields even to a single-column CSV probe.
            return [entry["codec_type"] for entry in json.loads(streams.stdout)["streams"]]
        except (json.JSONDecodeError, KeyError, TypeError):
            return None

    from native_media import DEFAULT_VIDEO_PROBE_LIMITS, builder_probe_from_report, read_media_report

    try:
        _, report, _ = read_media_report(ffmpeg, path, *DEFAULT_VIDEO_PROBE_LIMITS)
        return [stream["codec_type"] for stream in builder_probe_from_report(report)["streams"]]
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


BITRATE_CODECS = {"h264","h265","hevc","h265 8bit","h265 10bit","vp9","av1","av1 10bit"}


def bitrate_encode_settings(model, variables, log=None):
    from native_variables import parse_invariant_number, variable_text

    settings = dict(model)
    for field in ("encoder", "codec", "bitrate"):
        name = "SetVideo" + field
        key = next((key for key in variables if isinstance(key, str) and key.casefold() == name.casefold()), None)
        if key is None:
            continue
        raw = variables.pop(key)
        if raw is None:
            continue
        text = variable_text(raw)
        if field == "bitrate":
            try:
                rate = parse_invariant_number(text.rstrip("\0"))
            except ValueError:
                if log:
                    log(f"Info: Failed to convert variable '{name}' with value '{text}' to Int32.")
                continue
            if not rate >= 1:
                continue
            settings[field] = int(min(rate, 2**31 - 1))
        elif text.strip():
            settings[field] = text
        else:
            continue
        if log:
            log(f"Info: Video {field}: {settings[field]}")
    return settings


def bitrate_encode(plan, model, variables, log=None):
    from native_convert import HARDWARE_ENCODERS, hardware_available

    settings = bitrate_encode_settings(model, variables, log)
    requested_codec = settings.get("codec", "")
    codec = requested_codec.lower()
    if codec not in BITRATE_CODECS:
        raise NativeMediaFailure("Unknown codec: " + requested_codec)
    video = next((s for s in plan["streams"] if s["kind"] == "video" and not s["picture"]),None)
    if video is None:
        raise ValueError("No video stream available to encode")
    family = codec.split()[0]
    family = "hevc" if family == "h265" else family
    explicit = settings.get("encoder") or ""
    if "videotoolbox" in explicit.replace(" ","").lower():
        explicit = "Mac VideoToolbox"
    choices = {"Mac VideoToolbox":5,"NVIDIA":1,"Intel QSV":3,"AMD AMF":2,"VAAPI":4}
    if family == "av1":
        choices = {"NVIDIA":21,"Intel QSV":23,"AMD AMF":22}
    elif family == "vp9":
        choices = {"Intel QSV":13}
    elif family == "hevc":
        choices = {name:probe+10 for name,probe in choices.items()}
    disable = variables.get("HW_OFF")
    if explicit == "CPU" or os.environ.get("HW_OFF") == "1" or disable is True or str(disable) == "1":
        probe = None
    elif explicit in choices:
        probe = choices[explicit]
    else:
        probe = next((probe for name,probe in choices.items()
                      if (name != "Mac VideoToolbox" or sys.platform == "darwin")
                      and hardware_available(probe,variables,lambda _:None)),None)
    device = HARDWARE_ENCODERS[probe % 10][0] if probe else None
    software = {"h264":"libx264","hevc":"libx265","vp9":"libvpx-vp9","av1":"libsvtav1"}
    rate = settings["bitrate"]
    opts = {"c":family+"_"+device if device else software[family],"b":f"{rate}k"}
    if device or family != "av1":
        opts.update(minrate=f"{rate}k",maxrate=f"{rate}k",bufsize=f"{2*rate}k")
    ten_bit = "10bit" in codec or ("8bit" not in codec and "10" in video.get("pix","") and family in ("av1","hevc"))
    if ten_bit:
        use_p010 = device == "qsv" or family == "hevc" and device is not None
        opts["pix_fmt"] = "p010le" if use_p010 else "yuv420p10le"
        if family == "hevc":
            opts["profile"] = "1" if device == "amf" else "main10"
    elif family == "hevc" and ("8bit" in codec or device == "nvenc"):
        opts["pix_fmt"] = "yuv420p"
    if device == "qsv" and family == "hevc":
        opts["load_plugin"] = "hevc_hw"
    video["opts"] = opts
    video["planned_codec"] = family
    video["script_forced_change"] = True


def simple_encode_settings(model, variables, log=None):
    from native_variables import parse_invariant_number, variable_text

    settings = dict(model)
    for field, maximum in (("encoder",None),("codec",None),("quality",9),("speed",5)):
        name = "SetVideo" + field
        key = next((key for key in variables if isinstance(key,str) and key.casefold() == name.casefold()), None)
        if key is None:
            continue
        raw = variables.pop(key)
        if raw is None:
            continue
        text = variable_text(raw)
        value = text
        if maximum is None:
            if not text.strip():
                continue
        else:
            try:
                number = parse_invariant_number(text)
            except ValueError:
                if log:
                    log(f"Info: Failed to convert variable '{name}' with value '{text}' to Int32.")
                continue
            if not math.isfinite(number):
                continue
            value = int(number)
            if not 1 <= value <= maximum:
                continue
        settings[field] = value
        if log:
            log(f"Info: Video {field}: {value}")
    return settings


def quality_encoder_device(family, requested, plan, variables, log, *, advanced=False):
    from native_convert import hardware_available

    if not advanced:
        requested = requested.casefold()
    hardware_off = variables.get("HW_OFF")
    if requested == ("CPU" if advanced else "cpu") or os.environ.get("HW_OFF") == "1" or hardware_off is True or str(hardware_off) == "1":
        return "cpu"
    if family == "vp9":
        devices = {"Intel QSV":(13,"qsv")}
    else:
        offset = {"h264":0,"h265":10,"av1":20}[family]
        devices = {name:(offset+probe,device) for name,probe,device in
                   (("NVIDIA",1,"nvenc"),("Intel QSV",3,"qsv"),("AMD AMF",2,"amf"),("VAAPI",4,"vaapi"))}
        if family == "av1" and advanced:
            del devices["VAAPI"]
        if sys.platform == "darwin" and family != "av1":
            if "videotoolbox" in requested.casefold().replace(" ",""):
                return "videotoolbox"
            devices = {"Mac VideoToolbox":(offset+5,"videotoolbox"),**devices}
    if not advanced:
        devices = {name.casefold(): value for name, value in devices.items()}
    if requested in devices:
        return devices[requested][1]
    executable = native_optimize.encoder_executable(variables)
    logger = log or (lambda _: None)
    return next((device for probe,device in devices.values()
                 if hardware_available(probe,variables,logger,ffmpeg=executable,gpu_index=plan.get("gpu_index",1))),"cpu")


def simple_encoder_options(codec, device, input_pixel, model):
    family = codec.split()[0]
    modern_defaults = family == "av1" or device == "videotoolbox"
    quality = model.get("quality",5 if modern_defaults else 1)
    speed = model.get("speed",3 if modern_defaults else 2)
    preset = ("veryslow","slow","medium","fast","ultrafast")[speed-1]
    max_crf = 25 if family == "h264" else 30
    crf = str(round(max_crf-(quality-1)*(max_crf-18)/8))
    ten_bit = family in ("h265","av1") and (codec.endswith("10BIT") or
                                           ("10" in input_pixel and not codec.endswith("8BIT")))
    if family == "vp9":
        return ({"c":"vp9_qsv","global_quality":crf,"preset":preset} if device == "qsv"
                else {"c":"libvpx-vp9","preset":preset,"crf":crf})

    if family == "av1":
        if device == "nvenc":
            preset = ("p7","p5","p4","p3","p1")[speed-1]
            options = {"c":"av1_nvenc","rc":"constqp","qp":crf,"preset":preset,"spatial-aq":"1"}
        elif device == "qsv":
            options = {"c":"av1_qsv","global_quality":crf,"preset":str((1,3,4,5,7)[speed-1])}
        elif device == "amf":
            preset = ("high_quality","quality","balanced","balanced","speed")[speed-1]
            options = {"c":"av1_amf","qp":crf,"preset":preset}
        elif device == "vaapi":
            options = {"c":"av1_vaapi","qp":crf}
        else:
            options = {"c":"libsvtav1","crf":str(quality),"preset":str(speed*2)}
        if ten_bit:
            options["pix_fmt"] = "p010le" if device == "qsv" else "yuv420p10le"
        return options

    prefix = "hevc" if family == "h265" else family
    if device == "nvenc":
        preset = ("p7","p5","p3","p2","p1")[speed-1]
        options = {"c":prefix+"_nvenc","rc":"constqp","qp":crf,"preset":preset,"spatial-aq":"1"}
    elif device == "qsv":
        options = {"c":prefix+"_qsv","global_quality":crf,"preset":preset}
        if family == "h265":
            options["load_plugin"] = "hevc_hw"
    elif device == "amf":
        options = {"c":prefix+"_amf","qp":crf,"preset":str((10,8,6,4,0)[speed-1])}
    elif device == "vaapi":
        options = {"c":prefix+"_vaapi","qp":crf,"preset":preset}
    elif device == "videotoolbox":
        mapped = round(35+(quality-1)*50/8)
        options = {"c":prefix+"_videotoolbox","q":str(mapped),"preset":preset}
    else:
        options = {"c":"libx264" if family == "h264" else "libx265","crf":crf,"preset":preset}
    if ten_bit:
        options["pix_fmt"] = "yuv420p10le" if device == "cpu" else "p010le"
        options["profile"] = "2" if device == "amf" else "main10"
    elif codec.endswith("8BIT"):
        options["pix_fmt"] = "nv12"
    return options


def advanced_encoder_options(codec, device, input_pixel, model, variables, gpu_index):
    family = codec.split()[0]
    quality = model.get("quality", 28)
    speed = model.get("speed", "medium")
    rank = ENCODE_SPEEDS.index(speed)
    ten_bit = family in ("h265", "av1") and (codec.endswith("10BIT") or
                                             ("10" in input_pixel and not codec.endswith("8BIT")))
    codec_name = "hevc" if family == "h265" else family
    if device == "cpu":
        encoder = {"h264":"libx264", "h265":"libx265", "av1":"libsvtav1", "vp9":"libvpx-vp9"}[family]
        preset = str((1,2,4,6,8,9,10,11,13)[rank]) if family == "av1" else speed
        options = {"c":encoder, "preset":preset, "crf":str(quality)}
    elif device == "nvenc":
        presets = (7,6,5,4,3,2,1,1,1) if family == "av1" else (7,6,5,3,2,1,1,1,1)
        options = {"c":codec_name+"_nvenc", "rc":"constqp", "qp":str(quality),
                   "preset":f"p{presets[rank]}", "spatial-aq":"1"}
    elif device == "qsv":
        encoder = codec_name+"_qsv"
        preset = str(min(rank+1, 7)) if family == "av1" else speed
        quality_option = "global_quality"
        if family != "vp9" and (variables.get("ffmpeg") or variables.get("FFmpeg")):
            executable = native_optimize.encoder_executable(variables)
            quality_option = native_optimize.qsv_quality_option(executable, encoder, gpu_index)
        if family == "av1" and quality_option == "q":
            # The shipped AV1 fallback puts this option where the codec name belongs.
            options = {"c":"-q:v", "preset":preset}
            if ten_bit:
                options["pix_fmt"] = "yuv420p10le"
            return options
        options = {"c":encoder, quality_option:str(quality), "preset":preset}
        if family == "h265":
            options["load_plugin"] = "hevc_hw"
    elif device == "videotoolbox":
        mapped = round(82 - (max(1, min(51, quality)) - 1) * 0.64)
        options = {"c":codec_name+"_videotoolbox", "q":str(mapped), "preset":speed}
    else:
        preset = str((10,9,8,6,4,3,2,1,0)[rank]) if family != "av1" and device == "amf" else speed
        options = {"c":codec_name+"_"+device, "qp":str(quality), "preset":preset}
    if ten_bit:
        hardware_format = device == "qsv" or (family == "h265" and device != "cpu")
        options["pix_fmt"] = "p010le" if hardware_format else "yuv420p10le"
        if family == "h265":
            options["profile"] = "1" if device == "amf" else "main10"
    elif codec.endswith("8BIT"):
        options["pix_fmt"] = "nv12"
    return options


def simple_encode(plan,model,variables,log=None):
    video = next((s for s in plan["streams"] if s["kind"] == "video" and not s["picture"]),None)
    if video is None:
        raise ValueError("No active video stream for Simple encode")
    model = simple_encode_settings(model, variables, log)
    codec = model.get("codec","h264")
    if codec not in SIMPLE_CODECS:
        video["opts"].clear()
        if log:
            log(f"Info: Unknown codec: {codec}")
        return False
    family = codec.split()[0]
    device = quality_encoder_device(family,model.get("encoder") or "",plan,variables,log)
    video["opts"] = simple_encoder_options(codec,device,video.get("pix",""),model)
    video["planned_codec"] = "hevc" if family == "h265" else family
    plan["force_encode"] = True
    return True


def track_selected(track, index, model, variables):
    from native_variables import expand, matches_expression
    from file_properties import string_matches
    stream_type = track["kind"]
    for option in (model.get("track_selection_options") or []) if model.get("custom_track_selection") else []:
        key = option["Key"].lower()
        value = expand(option["Value"].replace("{orig}", "{OriginalLanguage}"), variables)
        if key == "language":
            matches = language_matches(value, track.get("lang"), variables)
        elif key in ("title", "codec"):
            actual = track.get("planned_codec", track.get("codec")) if key == "codec" else track.get("title")
            matches = string_matches(value, actual)
        elif key == "index" and index is None:
            matches = False
        elif (key == "channels" and stream_type != "audio"
              or key == "bitrate" and stream_type not in ("video", "audio")):
            matches = False
        else:
            number = index if key == "index" else track[key]
            if key == "channels":
                number = track.get("planned_channels", number)
            try:
                matches = abs(number - float(value)) < 0.05
            except ValueError:
                matches = matches_expression(number, value)
        if not matches:
            return False
    return True


def aspect_ratio(model):
    ratio = model.get("aspect_ratio")
    if ratio == "Custom":
        width, height = model.get("custom_width"), model.get("custom_height")
        if not all(type(value) is int and value > 0 for value in (width, height)):
            raise ValueError("Custom aspect ratio requires positive width and height")
    elif isinstance(ratio, str) and re.fullmatch(r"[1-9]\d*:[1-9]\d*", ratio):
        width, height = map(int, ratio.split(":"))
    else:
        raise ValueError("Expected a width:height aspect ratio")
    return width / height


def change_native_languages(plan, replacements, variables, log):
    from file_properties import string_matches

    loaded = variables.get("video_info.details")
    if not isinstance(loaded, dict):
        raise NativeMediaFailure("Failed to retrieve video info")

    def replace(language, match_log):
        changed = False
        for pair in replacements:
            if string_matches(language or "", pair["Key"], log=match_log):
                language = pair["Value"]
                changed = True
        return language, changed

    source = plan["script_source_info"]
    kinds = {"video": "VideoStreams", "audio": "AudioStreams", "subtitle": "SubtitleStreams"}
    originals = {stream["IndexString"]: stream for family in kinds.values() for stream in source[family]}
    changed = False
    for kind in kinds:
        deleted = "deleted_subtitles" if kind == "subtitle" else "deleted_" + kind
        active = (track for track in plan["streams"] if track["kind"] == kind)
        for track in (*active, *plan.get(deleted, ())):
            stream = originals.get(f"0:{track['index']}") if not track.get("added") else None
            value, matched = replace(builder_language(track, stream), log)
            if matched:
                track["builder_language"] = track["lang"] = value
                if kind != "video":
                    if value:
                        track["new_lang"] = value
                    else:
                        track.pop("new_lang", None)
                changed = True

    snapshots = ((source, log),) if source is loaded else ((source, None), (loaded, log))
    for snapshot, match_log in snapshots:
        for family in kinds.values():
            for stream in snapshot.get(family, ()):
                value, matched = replace(stream["Language"], match_log)
                if matched:
                    stream["Language"] = value
                    changed = True
    for track in plan["streams"]:
        stream = originals.get(f"0:{track['index']}") if not track.get("added") else None
        if stream is not None:
            track["source_language"] = stream["Language"] or ""
    return changed


def first_source_video(plan):
    originals = plan["script_source_info"]["VideoStreams"]
    if not originals:
        return None, None
    source = originals[0]
    index = int(source["IndexString"].split(":")[1])
    tracks = (*plan["streams"], *plan.get("deleted_video", ()))
    video = next((item for item in tracks if item["kind"] == "video"
                  and not item["added"] and item["index"] == index), None)
    return source, video


def initial_gpu_index(variables):
    from native_variables import parse_invariant_number

    value = next((item for key, item in variables.items()
                  if isinstance(key, str) and key.casefold() == "gpuindex"), None)
    if isinstance(value, str):
        try:
            value = parse_invariant_number(value.rstrip("\0"))
        except ValueError:
            return 1
    elif isinstance(value, bool) or not isinstance(value, (int, float)):
        return 1
    elif isinstance(value, float) and not math.isfinite(value):
        return 1
    return int(min(2**31 - 1, value)) if value >= 2 else 1


def denoise_settings(strength):
    if strength is None:
        return {"denoise_strength": None, "denoise": None}
    level = strength / 33.3
    return {"denoise_strength": strength,
            "denoise": (f"hqdn3d=luma_spatial={level:.1f}:chroma_spatial={level/1.5:.1f}"
                        f":luma_tmp={level*2:.1f}:chroma_tmp={level*1.5:.1f}")}


def apply_script_model_edits(variables, previous, updated):
    """Apply validated changes to the active builder plan after a flow script returns."""
    plan = variables.get(STATE)
    if plan is None or "script_source_info" not in plan or not isinstance(previous, dict) or not isinstance(updated, dict):
        return False
    edits = {}
    for field, key in (("ForceEncode", "force_encode"), ("RemoveAttachments", "remove_attachments"),
                       ("DisableNoctifluxMetadata", "disable_metadata")):
        if field in updated and updated[field] != previous.get(field):
            if type(updated[field]) is not bool:
                raise ValueError(f"Builder model {field} must be a boolean")
            edits[key] = updated[field]
    if "Extension" in updated and updated["Extension"] != previous.get("Extension"):
        extension = updated["Extension"]
        if not isinstance(extension, str) or not re.fullmatch(r"[a-zA-Z0-9]{1,16}", extension):
            raise ValueError("Builder model Extension must be a filename extension")
        edits["ext"] = extension
    if "GpuIndex" in updated and updated["GpuIndex"] != previous.get("GpuIndex"):
        index = updated["GpuIndex"]
        if type(index) is not int or not -(2**31) <= index < 2**31:
            raise ValueError("Builder model GpuIndex must be a 32-bit integer")
        edits["gpu_index"] = index
    if "CustomParameters" in updated and updated["CustomParameters"] != previous.get("CustomParameters"):
        parameters = updated["CustomParameters"]
        if not isinstance(parameters, list) or not all(isinstance(value, str) for value in parameters):
            raise ValueError("Builder model CustomParameters must be a list of text arguments")
        edits["custom_parameters"] = validate_custom_parameter_tokens(parameters.copy())
        edits["malformed_metadata_quote"] = False

    track_updates = []
    active_video = [track for track in plan["streams"] if track["kind"] == "video"]
    old_video = previous.get("VideoStreams")
    new_video = updated.get("VideoStreams")
    if isinstance(old_video, list) and isinstance(new_video, list) and len(old_video) == len(new_video):
        for track, old, new in zip(active_video, old_video, new_video):
            if not isinstance(old, dict) or not isinstance(new, dict) or old.get("Index") != new.get("Index"):
                continue
            if "Denoise" in new and new["Denoise"] != old.get("Denoise"):
                strength = new["Denoise"]
                if strength is not None and (type(strength) is not int or not -(2**31) <= strength < 2**31):
                    raise ValueError("Builder video Denoise must be a 32-bit integer or null")
                track_updates.append((track, denoise_settings(strength)))

    active_subtitles = [track for track in plan["streams"] if track["kind"] == "subtitle"]
    old_subtitles = previous.get("SubtitleStreams")
    new_subtitles = updated.get("SubtitleStreams")
    if isinstance(old_subtitles, list) and isinstance(new_subtitles, list) and len(old_subtitles) == len(new_subtitles):
        fields = {"IsDefault": "default", "IsForced": "forced", "IsHearingImpaired": "hearing_impaired"}
        for track, old, new in zip(active_subtitles, old_subtitles, new_subtitles):
            if not isinstance(old, dict) or not isinstance(new, dict) or old.get("Index") != new.get("Index"):
                continue
            patch = {key: new[field] for field, key in fields.items()
                     if field in new and new[field] != old.get(field)}
            if any(type(value) is not bool for value in patch.values()):
                raise ValueError("Builder subtitle disposition values must be booleans")
            for flag in tuple(patch):
                patch[flag + "_script_changed"] = True
            if "ForcedChange" in new and new["ForcedChange"] != old.get("ForcedChange"):
                if type(new["ForcedChange"]) is not bool:
                    raise ValueError("Builder subtitle ForcedChange must be a boolean")
                patch["script_forced_change"] = new["ForcedChange"]
            if patch:
                track_updates.append((track, patch))
    plan.update(edits)
    for track, patch in track_updates:
        track.update(patch)
    variables["FfmpegBuilderModel"] = script_builder_model(plan)
    return True


def prepare(kind, model, path, name, variables, *, provenance=None, log=None, cancelled=None,
            on_progress=None, on_step_info=None, require_video_info=False, original_name=None):
    """Plan one native element and publish its updates to the flow's builder variable."""
    result = _prepare(kind, model, path, name, variables, provenance=provenance, log=log,
                      cancelled=cancelled, on_progress=on_progress, on_step_info=on_step_info,
                      require_video_info=require_video_info, original_name=original_name)
    if (plan := variables.get(STATE)) is not None and "script_source_info" in plan:
        variables["FfmpegBuilderModel"] = script_builder_model(plan)
    return result


def _prepare(kind,model,path,name,variables,*,provenance=None,log=None,cancelled=None,
             on_progress=None,on_step_info=None,require_video_info=False,original_name=None):
    validate(kind,model)
    if kind == FIELD_AUDIO:
        model = {"codec":"aac",**model}
    if kind in (AUDIO,FIELD_AUDIO) and model.get("codec") is not None:
        model = {**model, "codec": model["codec"].lower()}
    if kind == X265_POOLS:
        cpu_count = getattr(os, "process_cpu_count", os.cpu_count)
        variables["_noctiflux_x265_pools"] = (cpu_count() or 1) if model.get("use_processor_count", True) else model.get("pool_size", 6)
        return 1, None
    if kind==START:
        from native_media import DEFAULT_VIDEO_PROBE_LIMITS, VIDEO_PROBE_LIMITS, VIDEO_REPORT, VIDEO_SNAPSHOT, cached_video_info, read_media_report
        emit = log or (lambda _: None)
        snapshot = None
        if require_video_info:
            if cached_video_info(Path(path), variables, emit) is None:
                reason = "No VideoInformation found"
                emit("Error: " + reason)
                raise ValueError(reason)
            snapshot = variables[VIDEO_SNAPSHOT]
        limits = variables.get(VIDEO_PROBE_LIMITS)
        if limits is None and enable_command_planner(variables):
            limits = DEFAULT_VIDEO_PROBE_LIMITS
        if snapshot is None:
            plan = start(path, name, probe_limits=limits)
        else:
            prior_snapshot, prior_name, prior_plan = variables.get(START_PLAN_CACHE, (None, None, None))
            if prior_snapshot is snapshot and prior_name == name:
                plan = copy.deepcopy(prior_plan)
            else:
                report = None
                if shutil.which("ffprobe") is None:
                    report = variables.get(VIDEO_REPORT)
                    if report is None:
                        ffmpeg = native_optimize.encoder_executable(variables)
                        _, report, _ = read_media_report(ffmpeg, Path(path), *(limits or DEFAULT_VIDEO_PROBE_LIMITS))
                plan = start(path, name, probe_limits=limits, report=report)
                variables[START_PLAN_CACHE] = (snapshot, name, copy.deepcopy(plan))
            emit(f"Info: FFMPEG Builder File: {path}")
            for track in plan["streams"]:
                if track["kind"] == "video":
                    emit(f"Info: Video Track '{track['codec']}' ({track['width']}x{track['height']})")
                elif track["kind"] in ("audio", "subtitle"):
                    emit(f"Info: {track['kind'].title()} Track: {track['codec']}")
        index = initial_gpu_index(variables)
        plan["element_model"] = require_video_info
        variables[STATE] = plan
        if index > 1:
            plan["gpu_index"] = index
            if log:
                log(f"Info: Setting GPU index to from variables: {index}")
        return 1,None
    plan=variables.get(STATE)
    if (plan and plan.get("element_model") and plan.get("working_path") == str(path) != plan["path"]
            and not Path(plan["path"]).exists()):
        # An earlier FFmpeg Builder run replaced the file it read. Continue from what it wrote.
        _prepare(START, {}, path, name, variables, log=log, require_video_info=True, original_name=original_name)
        plan=variables.get(STATE)
    if not plan or plan.get("working_path",plan["path"])!=str(path):
        raise ValueError("Start the FFmpeg Builder for this working file first")
    if kind == DETECT_AUDIO_LANGUAGE:
        changed = detect_audio_languages(plan, model, log)
        plan["dirty"] |= changed
        return (1 if changed else 2), None
    if kind == WATERMARK:
        import native_files
        from native_variables import expand
        filename = expand(model.get("image") or "", variables)
        image = Path(filename)
        if image.is_absolute() and any(image.is_relative_to(key) for key in native_files.mappings()):
            root, parts = native_files.mapping(filename)
            image = root.joinpath(*parts)
        elif not image.is_absolute():
            image = Path(path).parent / image
        if image.is_symlink() or not image.is_file():
            raise ValueError("Watermark image file is unavailable")
        video = next((s for s in plan["streams"] if s["kind"] == "video" and not s["picture"]), None)
        if video is None:
            raise ValueError("Watermark requires a video stream")
        def pixels(key, axis):
            measure = model.get(key) or {}
            value = measure.get("Value", 0)
            return round(c_float(video[axis] * c_float(value / 100).value).value) if measure.get("Percentage") else int(value)
        x, y = pixels("x_pos","width"), pixels("y_pos","height")
        position = ("(W-w)/2:(H-h)/2", f"{x}:{y}", f"W-w-{x}:{y}", f"W-w-{x}:H-h-{y}", f"{x}:H-h-{y}")[model.get("position",0)]
        inputs = plan.setdefault("additional_inputs", [])
        inputs.append((str(image), native_files.signature(image.stat())))
        filters = []
        opacity = model.get("opacity", 100)
        if 0 < opacity < 100:
            filters.extend(["format=rgba", f"colorchannelmixer=aa={opacity/100:g}"])
        width, height = pixels("width","width"), pixels("height","height")
        if width > 0 or height > 0:
            filters.append(f"scale={width if width > 0 else -1}:{height if height > 0 else -1}")
        video["watermarks"] = [(len(inputs), filters, position)]
        plan["force_encode"] = plan["dirty"] = True
        return 1, None
    if kind == PRE_EXECUTE:
        plan["pre_execute"] = model.get("code") or ""
        return 1, None
    if kind in (ADD_INPUT, MERGE_SUBTITLE):
        import native_files as files
        pattern = re.compile(model.get("pattern") or "", re.I)
        if model.get("use_source_directory", kind == MERGE_SUBTITLE) and provenance:
            parts = files.relative_parts(provenance["relative"])
            names = {**provenance["siblings"], parts[-1]:provenance["signature"]}
            base = Path(provenance["root"]).joinpath(*parts[:-1])
            local, prefix = files.mapping(provenance["root"])
            directory = local.joinpath(*prefix, *parts[:-1])
            matches = [(str(directory / entry), signature) for entry, signature in names.items()
                       if pattern.search(str(base / entry))]
        else:
            directory = Path(path).parent
            try:
                matches = [(str(entry), files.signature(entry.stat())) for entry in directory.iterdir()
                           if not entry.is_symlink() and entry.is_file() and pattern.search(str(entry))]
            except OSError:
                return 2, None
        if kind == MERGE_SUBTITLE:
            extensions = {str(ext).lower().lstrip(".") for ext in model.get("subtitles") or []}
            stems = {Path(name).stem.casefold(), Path(path).stem.casefold()}
            if provenance:
                stems.add(Path(provenance["relative"]).stem.casefold())
            added = False
            for filename, signature in matches:
                entry = Path(filename)
                ext = entry.suffix.lower().lstrip(".")
                if ext not in extensions or ext not in ("ass","idx","srt","ssa","sub","sup","txt"):
                    continue
                if plan.get("element_model"):
                    result = native_sidecar_metadata(entry.stem, Path(original_name or name).stem,
                                                     Path(name).stem, model, variables)
                    if result is None:
                        continue
                    language, title, tags = result
                    impaired = "hearing_impaired" in tags
                else:
                    stem = entry.stem.casefold()
                    tags = []
                    if model.get("match_filename"):
                        prefix = next((v for v in sorted(stems,key=len,reverse=True) if stem == v or (stem.startswith(v) and stem[len(v):len(v)+1] in ("."," ","-","("))), None)
                        if prefix is None:
                            continue
                        tags = [part.strip() for part in re.split(r"[.()\-]+", stem[len(prefix):]) if part.strip()]
                    language = model.get("language") or next((canon(v) for v in tags if canon(v) in LANGUAGE_NAMES), "")
                    title = model.get("title") or (title_language_fields(language)[0] if language else "")
                    impaired = any(v in tags for v in ("sdh","hi","cc","closedcaptions","hearing impaired"))
                    if not model.get("title"):
                        if title and impaired:
                            suffix = "CC" if "cc" in tags or "closedcaptions" in tags else "HI" if "hi" in tags else "SDH"
                            title += f" ({suffix})"
                        if "commentary" in tags:
                            title = (title + " (Commentary)") if title else "Commentary"
                codec = {"ass":"ass","ssa":"ass","idx":"dvd_subtitle","sup":"hdmv_pgs_subtitle"}.get(ext,"subrip")
                native_text_sidecar = plan.get("element_model") and ext in ("sub", "txt")
                if native_text_sidecar:
                    codec = ext
                elif ext in ("sub", "txt"):
                    if entry.is_symlink() or files.signature(entry.stat()) != signature:
                        raise ValueError("Subtitle sidecar changed after discovery")
                    probe = child_process.run(["ffprobe","-v","error","-protocol_whitelist","file,pipe",
                        "-format_whitelist",TEXT_SIDECAR_FORMATS,
                        "-select_streams","s:0","-show_entries","stream=codec_name","-of","csv=p=0",filename],
                        capture_output=True,text=True,timeout=30)
                    if probe.returncode or not probe.stdout.strip():
                        continue
                    codec = probe.stdout.strip()
                inputs = plan.setdefault("additional_inputs", [])
                inputs.append((filename, signature))
                if native_text_sidecar:
                    plan.setdefault("text_sidecar_inputs", set()).add(len(inputs))
                forced = bool(model.get("forced") or "forced" in tags)
                track = dict(kind="subtitle",index=-1,external_input=len(inputs),source_ext=ext,codec=codec,title=title,new_title=title,
                             source_title=title,lang=language,new_lang=language,source_language=language,
                             default=bool(model.get("default") or "default" in tags),forced=forced,source_forced=forced,
                             hearing_impaired=bool(model.get("hearing_impaired") or impaired),
                             default_changed=True,forced_changed=True,hearing_impaired_changed=True,added=True,
                             duration=0,bitrate=0,source_bitrate=0,channels=0,opts={},commentary="commentary" in tags)
                plan["streams"].append(track)
                plan["subtitle_order"].append(track)
                if model.get("delete_afterwards"):
                    plan.setdefault("delete_merged_inputs", {})[filename] = signature
                added = True
            plan["force_encode"] = plan.get("force_encode", False) or added
            plan["dirty"] |= added
            return (1 if added else 2), None
        plan.setdefault("additional_inputs", []).extend(matches)
        return (1 if matches else 2), None
    if kind == SET_DEVICE:
        from native_variables import expand
        device = expand(model.get("device") or "",variables)
        variables["_noctiflux_vaapi_device"] = device or "/dev/dri/renderD128"
        plan["device"] = device or "NONE"
        return 1,None
    if kind == GPU_SELECTOR:
        index = model.get("index",1)
        if index >= 1:
            plan["gpu_index"] = index
        return 1,None
    tracks=plan["streams"]
    if kind == GENERATE_SUBTITLE:
        return (1 if generate_subtitles(plan,model,log=log) else 2),None
    if kind == TRANSLATE_SUBTITLE:
        changed = translate_subtitle(plan,model.get("source_language") or "eng",model.get("target_language") or "spa",log=log)
        return (1 if changed else 2),None
    if kind == RESOLVE_SUBTITLE:
        settings = subtitle_resolver_settings(model,variables,log)
        return (1 if resolve_subtitles(plan,settings,log) else 2),None
    if kind == SYNC_SUBTITLE:
        return (1 if sync_subtitles(plan,model,log) else 2),None
    if kind == IMAGE_SUBTITLE:
        return (1 if convert_image_subtitles(plan,model,log=log) else 2),None
    if kind == SUBTITLE_LANGUAGE:
        return (1 if detect_subtitle_languages(plan,log) else 2),None
    if kind == BURN_SUBTITLE:
        subtitles = [s for s in tracks if s["kind"]=="subtitle"]
        sub = next((s for s in subtitles if track_selected(s,None,model,variables)),None)
        if sub is None or sub["codec"] not in ("subrip","srt","ass"):
            return 2,None
        video = next((s for s in tracks if s["kind"]=="video" and not s["picture"]),None)
        if video is None:
            raise ValueError("Subtitle burn-in requires a video track")
        video["burn_subtitle"] = sub.copy()
        tracks.remove(sub)
        plan.setdefault("deleted_subtitles",[]).append(sub)
        plan["dirty"] = True
        return 1,None
    if kind == ADD_AUDIO:
        return add_audio_track(plan,model,variables),None
    if kind == AUDIO_PROFILER:
        return (1 if profile_audio(plan,variables) else 2),None
    if kind == REPLACE_PARAMETERS:
        plan["parameter_replacements"] = model.get("replacements") or []
        return 1,None
    if kind == COMSKIP:
        return (1 if comskip_chapters(plan,model.get("run_comskip_if_no_edl",False),provenance,variables,log) else 2),None
    if kind in video_looks.TYPES:
        return video_looks.prepare(kind, model, plan, path, variables, log or (lambda message: None)), None
    if kind == CUSTOM_VIDEO_FILTER:
        from native_variables import expand
        expression = expand(model.get("filter") or "",variables)
        if not expression:
            raise ValueError("No filter specified")
        video = next((track for track in tracks if track["kind"] == "video"),None)
        if video is None:
            raise ValueError("No video stream available for custom filter")
        key = "custom_hardware_filters" if model.get("hardware_filter") else "custom_software_filters"
        video.setdefault(key,[]).append(expression)
        plan["dirty"] = True
        return 1,None
    if kind == HDR_TO_SDR:
        videos = [s for s in tracks if s["kind"]=="video" and not s["picture"]]
        if not videos:
            raise ValueError("HDR to SDR requires a video stream")
        video = next((s for s in videos if s.get("hdr") or s.get("dolby_vision")),None)
        if video is None:
            return 2,None
        transfer = "arib-std-b67" if video.get("transfer")=="arib-std-b67" else "smpte2084"
        video["tone_map"] = (f"zscale=primariesin=bt2020:transferin={transfer}:matrixin=bt2020nc:transfer=linear:npl=100:primaries=bt2020:matrix=bt2020nc,"
                             "format=gbrpf32le,zscale=primaries=bt709,tonemap=tonemap=hable:desat=0,"
                             "zscale=transfer=bt709:matrix=bt709:range=tv,sidedata=mode=delete:type=MASTERING_DISPLAY_METADATA,"
                             "sidedata=mode=delete:type=CONTENT_LIGHT_LEVEL")
        plan["dirty"] = True
        return 1,None
    if kind == STANDARDIZE_DOVI:
        return (1 if extract_dovi(plan, model) else 2), None
    if kind == STRIP_DOVI:
        from native_media import DOLBY_VISION, evaluate
        port = evaluate(DOLBY_VISION, {}, path, variables=variables)
        if port == 1:
            plan["strip_dovi"] = plan["force_encode"] = True
        return port, None
    if kind == CUSTOM_PARAMETERS:
        from native_variables import expand
        parameters = expand(model.get("parameters") or "", variables)
        if parameters.strip():
            tokens, malformed = builder_custom_parameters(parameters)
            plan.setdefault("custom_parameters", []).extend(tokens)
            if malformed:
                plan["malformed_metadata_quote"] = True
            # An earlier step such as Trim may already require an encode.
            plan["force_encode"] = plan.get("force_encode", False) or model.get("force_encode", False)
        return 1, None
    if kind == DISABLE_METADATA:
        plan["disable_metadata"] = model.get("disable", False)
        return 1, None
    if kind==METADATA_REMOVER:
        if model.get("remove_additional_metadata"):
            plan["remove_metadata"] = plan["dirty"] = True
        for track in list(tracks):
            if model.get(track["kind"]):
                if model.get("remove_title"):
                    plan["dirty"] |= bool(track["title"])
                    track["new_title"] = track["title"] = ""
                if track["kind"] in ("audio","subtitle"):
                    plan["dirty"] |= bool(track["lang"])
                    if model.get("remove_language"):
                        track["new_lang"] = track["lang"] = ""
            if model.get("remove_images") and track["picture"]:
                tracks.remove(track)
                plan["dirty"] = True
        return 1,None
    if kind == TRIM_CLIP:
        from native_media import VideoTimeSpan, duration_ticks

        raw_head, raw_tail = (duration_ticks(model.get(key, "00:00:00"))
                              for key in ("trim_start", "trim_end"))
        head, tail = max(0, raw_head), max(0, raw_tail)
        if not (head or tail):
            if log:
                log("Info: Neither Trim Start or Trim End have been set")
            return 2, None
        ticks_per_second = 10_000_000
        start_ticks = max(0, round((plan.get("start_time") or 0) * ticks_per_second))
        length = round((plan.get("trim_end") or 0) * ticks_per_second)
        if length > 0:
            end = start_ticks + length
        elif plan.get("element_model"):
            originals = plan["script_source_info"]["VideoStreams"]
            end = max((duration_ticks(stream["Duration"]) for stream in originals), default=0)
        else:
            duration = max((s["duration"] or 0 for s in tracks if s["kind"] == "video"), default=0)
            end = round(duration * ticks_per_second)
        if tail and end <= 0:
            if log:
                log("Info: Unable to trim the end, the video duration is unknown")
            return 2, None
        new_start = start_ticks + head
        remaining = end - tail - new_start
        if end > 0 and remaining <= 0:
            if log:
                log(f"Info: The video is too short to trim '{VideoTimeSpan.from_ticks(raw_head)}' "
                    f"from the start and '{VideoTimeSpan.from_ticks(raw_tail)}' from the end, "
                    f"duration '{VideoTimeSpan.from_ticks(end - start_ticks)}' ")
            return 2, None
        plan["start_time"] = new_start / ticks_per_second
        plan["trim_end"] = remaining / ticks_per_second if tail or length > 0 else None
        plan["force_encode"] = True
        if log:
            message = f"Info: Trimming the video to start at '{VideoTimeSpan.from_ticks(new_start)}'"
            if plan["trim_end"] is not None:
                message += f" for '{VideoTimeSpan.from_ticks(remaining)}'"
            log(message)
        return 1, None
    if kind==DURATION_START:
        from native_media import VideoTimeSpan, duration_ticks
        original_videos = plan["script_source_info"]["VideoStreams"]
        if not original_videos:
            raise ValueError("No video stream available for duration selection")
        total = duration_ticks(original_videos[0]["Duration"])
        start_ticks = duration_ticks(model.get("start","00:00:00"))
        duration = duration_ticks(model.get("duration","00:00:00"))
        reason = None
        if not start_ticks and not duration:
            reason = "Neither Duration or Start have been set"
        elif duration >= total:
            reason = "Video is shorter than the time requested."
        elif start_ticks > total:
            reason = "The video is shorter than the starting time"
        elif start_ticks + duration > total:
            reason = "The video is shorter than the starting time and duration combined"
        if reason:
            if log:
                log("Info: " + reason)
            return 2, None
        plan["start_time"] = start_ticks / 10_000_000
        plan["trim_end"] = duration / 10_000_000
        if log:
            log(f"Info: Cutting the video from '{VideoTimeSpan.from_ticks(start_ticks)}' "
                f"for '{VideoTimeSpan.from_ticks(duration)}'")
        return 1, None
    if kind==VIDEO_TAG:
        if model.get("tag"):
            first = next((s for s in tracks if s["kind"]=="video"),None)
            if first is None:
                raise ValueError("Sequence contains no elements")
            first["tag"] = str(model["tag"]).strip()
            plan["dirty"] = True
        return 1,None
    if kind==REMOVE_ATTACHMENTS:
        plan["remove_attachments"] = True
        return 1,None
    if kind == TRACK_REMOVER:
        stream_type = (model.get("stream_type") or "audio").lower()
        if stream_type not in ("audio", "subtitle", "video"):
            return 2, None
        candidates = [track for track in tracks if track["kind"] == stream_type]
        removed = False
        for index, track in enumerate(candidates):
            if track_selected(track, index, model, variables):
                tracks.remove(track)
                deleted_key = "deleted_subtitles" if stream_type == "subtitle" else "deleted_" + stream_type
                plan.setdefault(deleted_key, []).append(track)
                removed = True
        plan["dirty"] |= removed
        return (1 if removed else 2), None
    if kind == LEGACY_TRACK_REMOVER:
        from native_variables import expand
        stream_type = (model.get("stream_type") or "audio").lower()
        pattern = expand(model.get("pattern") or "", variables)
        matcher = re.compile(pattern, re.IGNORECASE) if pattern and not model.get("remove_all") else None
        match_type = model.get("match_type") or (2 if model.get("UseLanguageCode") else 1)
        field = "title"
        if match_type in (2, "Language") and stream_type != "video":
            field = "lang"
        elif match_type in (3, "Codec"):
            field = "codec"
        deleted = plan.setdefault("deleted_subtitles" if stream_type == "subtitle" else "deleted_" + stream_type, [])
        index = -1
        matched = False
        for track in sorted(tracks + deleted, key=lambda item: item["index"]):
            if track["kind"] != stream_type:
                continue
            active = track in tracks
            if active:
                index += 1
                if index < model.get("remove_index", 0):
                    continue
            value = track.get(field)
            if matcher and (not value or bool(matcher.search(value)) == bool(model.get("not_matching"))):
                continue
            matched = True
            if active:
                tracks.remove(track)
                deleted.append(track)
                plan["dirty"] = True
        return (1 if matched else 2), None
    if kind == FORMAT_REMOVER:
        values = model.get("subtitles_to_remove") or []
        selected = {value.lower() for value in values if value.strip() and value != "OTHER"}
        deleted = plan.setdefault("deleted_subtitles", [])
        matched = False
        for track in tracks[:] + deleted[:]:
            if track["kind"] != "subtitle":
                continue
            codec = track["codec"].lower().replace("dvd_subtitle", "dvdsub").replace("dvb_subtitle", "dvbsub")
            if model.get("remove_all") or codec in selected or (selected and "OTHER" in values and codec not in SUBTITLE_FORMATS):
                matched = True
                if track in tracks:
                    tracks.remove(track)
                    deleted.append(track)
                    plan["dirty"] = True
        return (1 if matched else 2), None
    if kind == SET_FPS:
        from native_variables import Double

        if plan.get("element_model"):
            original, video = first_source_video(plan)
            if original is None:
                raise ValueError("No video streams found.")
            if video is None:
                raise ValueError("FFMPEG Builder no video stream found")
            current = math.ceil(original["FramesPerSecond"])
        else:
            video = next((track for track in tracks if track["kind"] == "video" and not track["picture"]), None)
            if video is None:
                raise ValueError("No video streams found.")
            current = math.ceil(video["parsed_fps"])
        if current > 200:
            current //= 100
        target = c_float(model.get("fps", 0)).value
        target_label = f"{target:.3f}".rstrip("0").rstrip(".")
        if abs(current - target) < 0.05000000074505806:
            if log:
                log(f"Info: The frame rate '{target_label}fps' matches, so does not need changing")
            return 2, None
        relation = "higher" if current > target else "lower"
        comparison = f"Info: The frame rate '{current}fps' is {relation} than the desired '{target_label}fps'"
        if current < target and model.get("only_if_higher"):
            if log:
                log(comparison + ", and (Only If Higher) was selected, so no change needed")
            return 2, None
        if log:
            log(comparison + ", so will be changed")
        video["fps"] = target
        if target > 0:
            video["fps_filter"] = f"fps=fps={Double(target)}"
        else:
            video.pop("fps_filter", None)
        return 1, None
    if kind in (SCALER, ASPECT_RATIO):
        native_document = plan.get("element_model")
        if native_document:
            original, video = first_source_video(plan)
        else:
            video = next((item for item in tracks if item["kind"] == "video" and not item["picture"]), None)
        if video is None:
            reason = "No VideoInfo loaded" if kind == SCALER else "No valid video stream found."
            raise NativeMediaFailure(reason)
        if native_document:
            width, height = original["Width"], original["Height"]
        else:
            width, height = video["width"], video["height"]
        if kind == SCALER:
            from native_media import named_video_resolution

            resolution = model.get("resolution")
            if resolution is None:
                raise NativeMediaFailure("Object reference not set to an instance of an object.")
            resolution = resolution.strip()
            formula_maximum = re.fullmatch(r"-2:([1-9][0-9]*)", resolution) if not native_document else None
            if formula_maximum:
                video["scaling"] = f"scale=-2:min(ih\\,{formula_maximum[1]}):flags=lanczos"
                return 1, None
            widths = (2560, 3840, 1920, 1280, 854)
            resolution_labels = ("1440p", "4k", "1080p", "720p", "SD")
            selected = next((value for value in widths if resolution.startswith(str(value))), None)
            force = model.get("force", False)
            if "SetVideoResolution" in variables:
                override = variables.pop("SetVideoResolution")
                if override is None:
                    raise NativeMediaFailure("Object reference not set to an instance of an object.")
                text = str(override).lower()
                selected = next((value for value, key in zip(widths, ("1440", "4k", "1080", "720", "sd"))
                                 if key in text), None)
                if plan.get("draftboard_video_formula") and selected is None:
                    selected = {"1": 854, "2": 1280, "3": 1920, "4": 2560, "5": 3840}.get(text)
                if selected is None:
                    if log:
                        log("Warn: Invalid resolution given: " + text)
                    return 2, None
                force = True
            if log:
                log(f"Info: Target width: {selected or 1920}")
            if not force:
                if model.get("only_if_larger"):
                    if selected is None or width <= selected:
                        return 2, None
                elif selected is not None and named_video_resolution(width, height) == resolution_labels[widths.index(selected)]:
                    return 2, None
            if plan.get("draftboard_video_formula") and selected and width > 0 and height > 0:
                cropped = re.match(r"crop=([1-9][0-9]*):([1-9][0-9]*)(?::|$)", video.get("crop") or "")
                if cropped:
                    width, height = (int(value) for value in cropped.groups())
                scaled_height = max(2, 2 * round(selected * height / (2 * width)))
                video["scaling"] = f"scale={selected}:{scaled_height}"
            else:
                video["scaling"] = f"scale={selected or 1920}:-2:flags=lanczos"
            return 1, None
        if not height and not native_document:
            raise NativeMediaFailure("No valid video stream found.")
        current = width / height if height else math.nan
        ratio_text = "NaN" if math.isnan(current) else f"{current:.2f}"
        if log:
            log(f"Info: Current video dimensions: {width}x{height}, Aspect Ratio: {ratio_text}")
        if native_document and model.get("aspect_ratio") is None:
            raise NativeMediaFailure("Object reference not set to an instance of an object.")
        target = aspect_ratio(model)
        already_matches = abs(current - target) < 0.01
        if log:
            if model.get("aspect_ratio") == "Custom":
                log(f"Info: Target custom aspect ratio: {model['custom_width']}:{model['custom_height']} = {target:.2f}")
            else:
                log(f"Info: Target aspect ratio: {model['aspect_ratio']} = {target:.2f}")
            log(f"Info: Checking aspect ratio: current={ratio_text}, target={target:.2f}, result={already_matches}")
        if already_matches:
            if log:
                label = " custom" if model.get("aspect_ratio") == "Custom" else ""
                log(f"Info: The video is already in the desired{label} aspect ratio.")
            return 2, None
        mode = model.get("adjustment_mode") if native_document else model.get("adjustment_mode", "Stretch")
        if native_document and mode is None:
            mode = "Stretch"
        if mode == "Crop":
            w, h = (int(height * target), height) if current > target else (width, int(width / target))
            video["crop"] = f"crop={w}:{h}"
            if log:
                log(f"Info: Cropping to: {w}:{h}")
        elif mode == "AddBlackBars":
            w, h = (width, int(width / target)) if current > target else (int(height * target), height)
            scale = f"{width}:-2" if current > target else f"-2:{height}"
            video["scaling"] = f"scale={scale},pad={w}:{h}:(ow-iw)/2:(oh-ih)/2"
            if log:
                log("Info: Add Black Bars: " + video["scaling"].replace(",pad=", ", pad="))
        elif mode == "Stretch":
            video["scaling"] = f"scale={width}:{int(width / target)}:flags=lanczos"
            if log:
                log("Info: Stretching to: " + video["scaling"])
        else:
            raise NativeMediaFailure("Failed to generate a filter based on the adjustment mode.")
        return 1, None
    if kind == DENOISE:
        if not any(s["kind"] == "video" for s in tracks):
            raise ValueError("No video stream found")
        video = next((s for s in tracks if s["kind"] == "video" and not s["picture"]), None)
        if video is None:
            return 2, None
        video.update(denoise_settings(model.get("strength", 50)))
        return 1, None
    if kind == DEINTERLACE:
        video = next((s for s in tracks if s["kind"] == "video" and not s["picture"]), None)
        if not video or not video["interlaced"]:
            return 2, None
        video["deinterlace"] = "yadif=" + str(model.get("mode", 0))
        plan["dirty"] = True
        return 1, None
    if kind == CHANGE_LANGUAGE:
        from native_variables import matches_expression
        replacements = model.get("replacements") or []
        if plan.get("element_model"):
            return (1 if replacements and change_native_languages(plan, replacements, variables, log) else 2), None
        changed = False
        seen = set()
        for track in [*tracks, *plan["audio_order"], *plan["subtitle_order"]]:
            if id(track) in seen or track["kind"] not in ("video", "audio", "subtitle"):
                continue
            seen.add(id(track))
            for field in ("lang", "source_language"):
                for pair in replacements:
                    if matches_expression(track[field], pair["Key"]):
                        track[field] = pair["Value"]
                        if field == "lang":
                            track["new_lang"] = pair["Value"]
                        changed = True
        plan["dirty"] |= changed
        return (1 if changed else 2), None
    if kind == LANGUAGE_FROM_TITLE:
        kinds = STREAM_TYPES.get(model.get("stream_type") or "Both", ())
        changed = False
        for track in tracks:
            if track["kind"] in kinds and canon(track["lang"]) in ("", "und"):
                language = language_from_title(track["title"] or "")
                if language:
                    track["new_lang"] = track["lang"] = track["source_language"] = language
                    changed = True
        plan["dirty"] |= changed
        return (1 if changed else 2), None
    if kind == MANUAL_VIDEO:
        from native_variables import expand
        parameters = expand(model.get("parameters",MANUAL_DEFAULT) or "",variables,strip_missing=False).strip()
        if not parameters:
            raise ValueError("No encoding parameters specified")
        encoder,*tail = parameters.split(maxsplit=1)
        if not re.fullmatch(r"[a-zA-Z0-9_]+",encoder):
            raise ValueError("Invalid video encoder name")
        settings = legacy_video_encoder(encoder,variables) if parameters.lower() in ("hevc","h265","h264") else {"c":encoder}
        options = shlex.split(tail[0]) if tail else []
        if len(options) % 2:
            raise ValueError("Each manual encoder option requires a value")
        for option,value in zip(options[::2],options[1::2]):
            match = re.fullmatch(r"-([A-Za-z][A-Za-z0-9_-]*)(?::v(?::0)?)?",option)
            if not match:
                raise ValueError("Invalid manual video encoder option: "+option)
            settings[match[1]] = value
        track = next((track for track in tracks if track["kind"] == "video"),None)
        if track is None:
            raise ValueError("No video stream available for manual encoding")
        track["opts"] = settings
        plan["dirty"] = True
        return 1,None
    if kind == LEGACY_VIDEO_CODEC:
        from native_variables import expand
        requested = model.get("video_codec") or ""
        parameters = expand(model.get("video_codec_parameters") or requested, variables).strip()
        if not parameters:
            return 1, None
        encoder, *rest = parameters.split(maxsplit=1)
        if not re.fullmatch(r"[a-zA-Z0-9_]+", encoder):
            raise ValueError("Invalid video encoder name")
        options = parse_custom_parameters(rest[0]) if rest else []
        settings = (legacy_video_encoder(encoder, variables) if not rest and encoder.lower() in ("hevc", "h265", "h264")
                    else {"c": encoder})
        for key, value in zip(options[::2], options[1::2]):
            settings[key.removeprefix("-").removesuffix(":v")] = value
        changed = False
        for index, track in enumerate([s for s in tracks if s["kind"] == "video"]):
            if index and model.get("disable_other_video_streams"):
                tracks.remove(track)
                plan["dirty"] = True
            elif model.get("force") or legacy_codec_name(track["codec"]) != legacy_codec_name(requested):
                track["opts"] = settings.copy()
                changed = True
        plan["dirty"] |= changed
        return (1 if changed else 2), None
    if kind == SET_FORCED:
        subtitles = plan["subtitle_order"]
        # Set Forced calls the selector directly without passing a track index.
        selector = {**model, "custom_track_selection": True}
        selected = next((track for track in subtitles if track_selected(track, None, selector, variables)), None)
        if selected is None:
            return 2, None
        for track in subtitles:
            track["forced"] = track is selected
            track["forced_changed"] = True
        plan["force_encode"] = True
        return 1, None
    if kind == TRACK_FLAGS:
        audio = (model.get("stream_type") or "").lower() == "audio"
        group = [track for track in tracks if track["kind"] == ("audio" if audio else "subtitle")]
        selected = [track for index, track in enumerate(group) if track_selected(track, index, model, variables)]
        if not selected:
            if log:
                log("Info: No matching tracks found")
            return 2, None
        matched = {id(track) for track in selected}
        changed = False
        for track in group:
            for setting, flag in (("default", "default"), ("forced", "forced"), ("hearing_impaired", "hearing_impaired")):
                action = model.get(setting, "Leave")
                if action not in ("Set", "Clear") or (audio and flag != "default"):
                    continue
                if flag == "default" and action == "Set":
                    value = track is selected[0]
                elif id(track) in matched:
                    value = action == "Set"
                else:
                    continue
                if value != track[flag]:
                    track[flag] = value
                    track[flag + "_changed"] = True
                    changed = True
        if changed:
            plan["dirty"] = True
        elif log:
            log("Info: No track flags changed")
        return (1 if changed else 2), None
    if kind == ORIGINAL_DEFAULT:
        original = variables.get("OriginalLanguage")
        if not isinstance(original, str) or not original.strip():
            return 2, None
        changed = False
        active = {id(track) for track in tracks}
        for stream_type in STREAM_TYPES.get(model.get("stream_type"), ()):
            order = plan[stream_type + "_order"]
            selected = next((track for track in order if id(track) in active and track["lang"]
                             and canon(track["lang"]) == canon(original)), None)
            if selected is None:
                continue
            if model.get("make_first") and order[0] is not selected:
                order.remove(selected)
                order.insert(0, selected)
                tracks.remove(selected)
                first = next((i for i, track in enumerate(tracks) if track["kind"] == stream_type), len(tracks))
                tracks.insert(first, selected)
                changed = True
            for track in order:
                default = track is selected
                if id(track) in active and track["default"] != default:
                    track["default"] = default
                    track["default_changed"] = True
                    changed = True
        if changed:
            plan["force_encode"] = True
        return (1 if changed else 2), None
    if kind == TRACK_SORTER:
        changed = sort_tracks(plan, model, variables)
        plan["dirty"] |= changed
        return (1 if changed else 2), None
    if kind == SET_DEFAULT:
        from native_variables import expand
        language = expand(model.get("language") or "", variables)
        stream_type = model.get("stream_type") or "Audio"
        groups = []
        if stream_type in ("Audio", "Both"):
            groups.append(plan["audio_order"])
        if stream_type in ("Subtitle", "Both"):
            groups.append(plan["subtitle_order"])
        active = {id(s) for s in tracks}
        found = False
        for group in groups:
            if language:
                selected = next((i for i, s in enumerate(group)
                                 if s["lang"] and canon(s["lang"]) == canon(language)), None)
                if selected is None:
                    continue
            else:
                selected = model.get("index", 0)
                if selected >= len(group):
                    return 2, None
            found = True
            for i, track in enumerate(group):
                default = i == selected
                if track["default"] != default or (language and default):
                    track["default"] = default
                    track["default_changed"] = True
                    plan["dirty"] |= id(track) in active
        return (1 if found else 2), None
    if kind==CLEAR_DEFAULT:
        cleared = False
        forced_default = False
        for track in plan["subtitle_order"]:
            if track["default"]:
                if model.get("leave_forced") and track["source_forced"]:
                    forced_default = True
                    continue
                track["default"] = False
                cleared = True
            elif model.get("set_forced_default") and track["forced"] and not forced_default:
                track["default"] = True
                forced_default = True
            else:
                continue
            track["default_changed"] = True
            plan["dirty"] = True
        return (1 if cleared else 2), None
    if kind==HAS_SUBTITLES:
        from file_properties import string_matches
        from native_variables import expand
        languages = [x for x in model.get("languages") or [] if x and x.strip()]
        subtitle_type = model.get("subtitle_type") or ""
        candidates = [s for s in tracks if s["kind"]=="subtitle"]
        if model.get("include_deleted"):
            candidates.extend(plan.get("deleted_subtitles", []))
        for track in candidates:
            image = is_image_subtitle(track.get("codec"))
            if subtitle_type.strip() and image != (subtitle_type=="Image"):
                continue
            language = track.get("lang") or ""
            if not languages or (language.strip() and any(string_matches(expand(x,variables),language) for x in languages)):
                return 1,None
        return 2,None
    if kind==EXECUTOR:
        if not model.get("keep_model") and not plan.get("element_model"):
            del variables[STATE]
        extension_changed = plan["ext"].lower() != plan["source_ext"].lower()
        track_changed = any(track.get("script_forced_change") or track.get("denoise_strength") is not None
                            or track.get("fps_filter") or track.get("crop") or track.get("scaling")
                            for track in plan["streams"])
        if not (plan["dirty"] or plan.get("force_encode") or extension_changed or track_changed):
            return 2,None
        return 1,BuilderOperation(plan,dict(model),variables)
    changed=False
    if kind in REMUX_FORMATS:
        extension = REMUX_FORMATS[kind]
        changed = plan["ext"].lower() != extension
        plan["ext"] = extension
        if extension == "mp4" and model.get("use_hvc1"):
            first_video = next((s for s in tracks if s["kind"]=="video" and not s["picture"]), None)
            if first_video is not None:
                first_video["tag"] = "hvc1"
    elif kind == VIDEO_BITRATE:
        video = next((s for s in tracks if s["kind"] == "video" and not s["picture"]), None)
        if video is None:
            raise ValueError("No video stream found")
        # The plugin performs each bitrate conversion in System.Single before rounding.
        source = int(c_float(c_float(video.get("source_bitrate", video["bitrate"])).value / 1000).value)
        if source <= 0:
            source = int(c_float(c_float(plan.get("container_bitrate", 0)).value / 1000).value)
        if source <= 0 and video["duration"]:
            bytes_per_second = c_float(c_float(Path(path).stat().st_size).value / video["duration"]).value
            source = c_float(c_float(bytes_per_second * .75).value / 100).value
        target = c_float(model.get("bitrate", 0)).value
        if model.get("percent"):
            target = c_float(source * c_float(target / 100).value).value
        target = round(target)
        codec = video["codec"].lower()
        encoder = "libsvtav1" if "av1" in codec else "libx264" if "264" in codec else "libx265"
        video["opts"].update(c=encoder, b=f"{target}k", minrate=f"{int(target * .75)}k",
                             maxrate=f"{int(target * 1.25)}k", bufsize=f"{round(source)}k")
        changed = True
    elif kind == PRORES:
        video = next((s for s in tracks if s["kind"] == "video" and not s["picture"]), None)
        if video is None:
            raise ValueError("No video stream found")
        encoder = model.get("encoder")
        if type(encoder) in (int, float):
            encoder = str(encoder)
        video["opts"] = {"c": encoder or "prores",
                         "profile": str(max(0, min(3, model.get("profile", 0)))),
                         "qscale": str(max(0, min(32, model.get("quality", 0)))), "vendor": "apl0"}
        if (model.get("pixel_format") or "").strip():
            video["opts"]["pix_fmt"] = model["pixel_format"]
        plan["force_encode"] = True
        if log:
            for flag, label in (("c","Encoder"),("profile","Profile"),("qscale","Quality"),("pix_fmt","Pixel Format")):
                if flag in video["opts"]:
                    log(f"Info: Encoding Prores {label}: {video['opts'][flag]}")
        changed = True
    elif kind == VIDEO_ENCODE:
        video = next((s for s in tracks if s["kind"]=="video" and not s["picture"]),None)
        if video is None:
            raise ValueError("No active video stream to encode")
        codec = model.get("codec","h264")
        if codec not in ("h264","h265","h265 8BIT","h265 10BIT","av1","av1 10BIT","vp9"):
            video["opts"].clear()
            return 2, None
        family = codec.split()[0]
        device = quality_encoder_device(family, model.get("encoder") or "", plan, variables, log, advanced=True)
        video["codec"] = video["planned_codec"] = "hevc" if family == "h265" else family
        video["opts"] = advanced_encoder_options(codec, device, video["pix"], model, variables, plan.get("gpu_index",1))
        plan["force_encode"] = True
        changed = True
    elif kind==SIMPLE:
        changed=simple_encode(plan,model,variables,log)
    elif kind==OPTIMIZED_MANUAL:
        from native_variables import expand
        settings = dict(model)
        parameters = settings.pop("encoding_parameters", None)
        if not parameters or not parameters.strip():
            raise NativeMediaFailure("Encoding parameters are required")
        template = re.sub(r"\{(preset|compression|quality)\}", lambda m: "#" + m[1].lower() + "#", parameters, flags=re.I)
        template = expand(template,variables,strip_missing=False)
        changed=native_optimize.optimize(plan,{"mode":0,**settings},variables,
                                         manual_template=template,cancelled=cancelled,
                                         on_progress=on_progress,on_step_info=on_step_info,log=log)
    elif kind==OPTIMIZED:
        changed=native_optimize.optimize(plan,model,variables,cancelled=cancelled,
                                         on_progress=on_progress,on_step_info=on_step_info,log=log)
    elif kind == ADJUST_VOLUME:
        from decimal import Decimal

        if not plan["audio_order"]:
            if log:
                log("Info: No audio streams detected")
            return 2, None
        percent = model.get("volume_percent", 0)
        if percent == 100:
            if log:
                log("Info: Volume percent set to 100, no adjustment necassary")
            return 2, None
        selected = audio_filter_tracks(plan, model, first_original=True)
        volume = c_float(c_float(percent).value / 100).value
        number = format(Decimal(format(volume, ".7g")), ".7f").rstrip("0")
        if number.endswith("."):
            number += "0"
        if number.startswith("0."):
            number = number[1:]
        elif number.startswith("-0."):
            number = "-" + number[2:]
        for track in selected:
            track.setdefault("audio_filters", []).append(f"volume={number}")
            if plan.get("element_model"):
                track["volume_uses_container_encoder"] = True
        changed = bool(selected)
    elif kind == KEEP_ORIGINAL:
        changed = keep_original_language(plan, model, variables.get("OriginalLanguage"))
    elif kind == AUTO_CHAPTERS:
        changed = auto_chapters(plan, model, variables, log)
    elif kind==NORMALIZE:
        changed=normalize(plan,model,variables=variables)
    elif kind == CLUSTER_CROP:
        changed = clustered_crop(plan, model, ffmpeg=native_optimize.encoder_executable(variables))
    elif kind==CROP:
        changed=crop(plan,model,ffmpeg=native_optimize.encoder_executable(variables))
    elif kind == CREDITS:
        import native_credits
        changed = native_credits.trim(plan, model, variables=variables, log=log,
                                      ffmpeg=native_optimize.encoder_executable(variables))
    elif kind==TRIM:
        from native_variables import Double

        changed = trim(plan, model, variables=variables, log=log, cancelled=cancelled,
                       ffmpeg=native_optimize.encoder_executable(variables))
        if changed:
            variables["video_info.duration"] = Double(plan["trim_end"])
    elif kind==TITLES:
        changed=set_titles(plan,model,variables,log)
    elif kind==LANGUAGE:
        from native_variables import expand
        language = expand(model.get("language") or "", variables).lower()
        if not language:
            if log:
                log("Warning: No language set")
            return 2, None
        if log:
            log("Info: Language: " + language)
            log("Info: Stream Type: " + (model.get("stream_type") or ""))
        if "orig" in language:
            original = variables.get("OriginalLanguage")
            if not isinstance(original, str) or not original:
                if log:
                    log("Info: OriginalLanguage not found in variables.")
                return 2, None
            language = original_language_codes(original)[0]
            if log:
                log("Info: Using original language:" + language)
        for kind_name in STREAM_TYPES.get(model.get("stream_type") or "Audio", ()):
            for track in plan[kind_name + "_order"]:
                if (track["lang"] or "").lower() in ("", "und"):
                    track["new_lang"] = track["lang"] = track["source_language"] = language
                    changed = True
    elif kind==REMOVE:
        from native_variables import expand, variable_text
        key = next((key for key in variables if isinstance(key,str) and key.lower()=="setsubtitlelanguages"),None)
        if key is not None:
            raw = variables.pop(key)
            if raw is not None:
                items = raw if isinstance(raw,(tuple,list,str,bytes,bytearray)) else [raw]
                selected = [variable_text(item) for item in items]
                if selected:
                    model = {**model,"languages":selected,"stream_type":"Subtitle","not_matching":True}
                    if log:
                        log("Info: Subtitle languages set to: " + ", ".join(selected))
        if not model.get("languages"):
            if log:
                log("Warning: No languages set")
            return 2, None
        if log:
            log("Info: Languages: " + ",".join(model["languages"]))
            log("Info: Not Matching: " + str(bool(model.get("not_matching"))))
            for target in STREAM_TYPES.get(model.get("stream_type"), ()):
                log(f"Info: Processing {target.title()} Streams")
        languages = []
        for value in model["languages"]:
            expression = "{OriginalLanguage}" if value.lower() in ("orig", "original", "originallanguage") else value
            expanded = expand(expression, variables).strip()
            if expanded:
                languages.append(expanded)
        retained=[]
        for s in tracks:
            match = bool(s["lang"].strip()) and any(
                language_matches(term, s["lang"], variables, use_original_codes=True) for term in languages
            )
            remove=s["kind"] in STREAM_TYPES.get(model.get("stream_type"), ()) and match!=model.get("not_matching",False)
            if remove and s["kind"]=="subtitle":
                plan.setdefault("deleted_subtitles", []).append(s)
            if remove and s["kind"]=="audio":
                plan.setdefault("deleted_audio", []).append(s)
            if not remove:
                retained.append(s)
        changed=len(retained)!=len(tracks)
        if log:
            log(f"Info: Changes: {len(tracks)-len(retained)}")
        tracks[:]=retained
    elif kind in (AUDIO,FIELD_AUDIO,AUDIO_LANGUAGE):
        if kind==AUDIO_LANGUAGE:
            if model.get("languages") is None:
                raise NativeMediaFailure("Value cannot be null. (Parameter 'source')")
            changed=add_languages(plan,model,variables)
        else:
            for track in tracks:
                if track["kind"]!="audio":
                    continue
                selected = audio_converter_matches(track,model) if kind==FIELD_AUDIO else track_selected(track,None,model,variables)
                if selected:
                    if model.get("codec") is None:
                        raise ValueError("Audio Convert requires a codec for the selected audio track")
                    target_codec = model.get("pcm_format", "pcm_s16le") if model["codec"] == "pcm" else model["codec"]
                    bitrate = model.get("bitrate", 0)
                    rate = model.get("sample_rate", 0)
                    current_channels = track.get("planned_channels", track["channels"])
                    channels = model.get("channels", 0) or current_channels
                    comparable_channels = 6 if target_codec == "eac3" and channels == 8 else channels
                    if (target_codec == track["codec"] and comparable_channels == current_channels
                            and (bitrate < 2 or not track["bitrate"]
                                 # The track reports bits per second, the setting is in kilobits.
                                 or abs(track["bitrate"] / 1000 - bitrate) <= max(2, bitrate * 0.03))
                            and (rate <= 1 or str(rate) == track["rate"])):
                        continue
                    track["opts"].update(audio_settings(track,model,model.get("bitrate_per_channel",False),variables))
                    track["planned_codec"] = model["codec"]
                    track["planned_channels"] = 0 if channels == 1000 else channels
                    changed=True
    elif kind==VIDEO:
        bitrate_encode(plan,model,variables,log)
        changed = True
    if changed and kind in (VIDEO_ENCODE, SIMPLE, VIDEO, OPTIMIZED, OPTIMIZED_MANUAL) and "_noctiflux_x265_pools" in variables:
        for video in tracks:
            if video["kind"] == "video" and video["opts"].get("c") == "libx265":
                video["opts"]["x265-params"] = "pools=" + str(variables["_noctiflux_x265_pools"])
    plan["dirty"] |= changed
    return (1 if changed or kind in REMUX_FORMATS else 2), None
