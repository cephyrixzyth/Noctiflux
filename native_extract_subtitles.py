"""Publish subtitle tracks selected by the native Subtitle Extractor node."""
import child_process
import json
import variable_names
import re
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

import library_inputs
import native_files
from native_builder import start, title_language_fields
from native_convert import image_helper
from native_optimize import encoder_executable
from native_variables import expand
from media_ops import INPUT_OPTIONS

KIND = "subtitle.extract"
STRINGS = ("language", "title", "output_file", "file_name_format")
FLAGS = ("extract_all", "forced_only", "only_text_subtitles", "extract_as_srt_and_sup")
def image_codec(codec):
    normalized = (codec or "").replace("_", "").replace("-", "")
    return bool(re.search(r"dvbsub|pgs|xsub|vobsub|dvdsub|arib", normalized, re.I))



def supports(model):
    return (set(model) <= {*STRINGS, *FLAGS}
            and all(model.get(k) is None or isinstance(model[k], str) for k in STRINGS)
            and all(type(model.get(k, False)) is bool for k in FLAGS))


def match_tracks(model, tracks, log):
    patterns = [model.get("title"), model.get("language")]
    if not tracks or not any(patterns):
        return [True] * len(tracks)
    rows = [patterns, *([track.get("title"), track.get("lang")] for track in tracks)]
    dotnet, helper = image_helper()
    result = child_process.run([dotnet, str(helper), "subtitle-track-match"],
                            input=json.dumps(rows), text=True, capture_output=True, timeout=30)
    if result.returncode:
        raise ValueError("Subtitle track matcher failed: " + result.stderr[:500])
    decisions = json.loads(result.stdout)
    for message in decisions["messages"]:
        log(message)
    return decisions["selected"]


def source_extension(path):
    leaf = str(path).rsplit("/", 1)[-1]
    dot = leaf.rfind(".")
    return leaf[dot:] if 0 <= dot < len(leaf) - 1 else ""


def clean_name(name, extensions):
    if not name or not name.strip():
        return ""
    for ext in extensions:
        ext = (ext or "").strip().lstrip(".")
        if ext:
            name = re.sub(r"\." + re.escape(ext) + r"(?=\.|\s*$)", "", name, flags=re.I)
    name = re.sub(r"\(\s*\)|\[\s*\]", "", name)
    name = re.sub(r"\s*\.(\s*\.)+\s*", ".", name)
    return re.sub(r"\s{2,}", " ", name).strip().strip(" .-_")


def with_extension(name, track, convert):
    codec = track["codec"].lower()
    if not convert and codec in ("srt", "sup", "ass"):
        ext = codec
    else:
        ext = "sup" if image_codec(codec) else "srt"
    return re.sub(r"\.(srt|sup|ass)$", "", name, flags=re.I).rstrip(".") + "." + ext


def metadata(track, index):
    title = track["title"]
    lang = track["lang"]
    forced = track["forced"] or re.search(r"\bforced\b", title, re.I)
    hearing = track["hearing_impaired"] or re.search(r"\b(sdh|hi|cc|closed captions|hearing impaired)\b", title, re.I)
    values = {"Forced": "Forced" if forced else "", "HearingImpaired": "SDH" if hearing else "",
              "Default": "Default" if track["default"] else "", "Commentary": "Commentary" if "comment" in title.lower() else ""}
    values["Type"] = next((values[k] for k in ("Forced", "HearingImpaired", "Commentary", "Default") if values[k]), "")
    values.update(Language=lang, LanguageName=title_language_fields(lang)[0] if lang else "",
                  Codec=track["codec"], Index=index, Title=title)
    return {"subtitle."+variable_names.snake(k): v for k, v in values.items()}


def extract(model, path, original, variables, log):
    ffmpeg = encoder_executable(variables)
    tracks = start(path, original)["subtitle_order"]
    candidates = [(i, track) for i, track in enumerate(tracks)
                  if (not model.get("forced_only") or track["forced"])
                  and (not model.get("only_text_subtitles") or not image_codec(track["codec"]))]
    selected = match_tracks(model, [track for _, track in candidates], log)
    used = set()
    by_language = {}
    count = 0
    attempted = False
    for (index, track), matched in zip(candidates, selected, strict=True):
        if not matched:
            continue
        attempted = True
        variables.update(metadata(track, index))
        all_tracks = model.get("extract_all", False)
        template = model.get("file_name_format") if all_tracks else model.get("output_file")
        if template and (not all_tracks or template.strip()):
            name = expand(template, variables)
            if all_tracks:
                name = clean_name(name, (source_extension(original), source_extension(variables["file.name"])))
                if not name:
                    name = Path(original).name.removesuffix(source_extension(original))
                if "/" not in name and "\\" not in name:
                    name = str(Path(original).parent/name)
        else:
            lang = track["lang"]
            ordinal = by_language.get(lang, 0)
            by_language[lang] = ordinal + 1
            name = (str(Path(original).with_suffix(""))+"."+lang+(f".{ordinal}" if ordinal else "")).replace("..", ".")
        target = with_extension(name, track, model.get("extract_as_srt_and_sup"))
        ordinal = 0
        while target.casefold() in used:
            ordinal += 1
            target = with_extension(f"{name}.{ordinal}", track, model.get("extract_as_srt_and_sup"))
        used.add(target.casefold())
        log(f"Info: Extracting subtitle codec '{track['codec']}' to '{target}'")
        try:
            root, parts = native_files.sidecar_destination(Path(path).parent, target)
            with library_inputs.parent_directory(root, parts[:-1]) as parent, TemporaryDirectory(dir=Path(path).parent) as temp:
                out = Path(temp)/parts[-1]
                codec = {".sup":"copy", ".srt":"srt", ".ass":"ass"}[out.suffix]
                result = child_process.run([ffmpeg, "-nostdin", "-v", "error", *INPUT_OPTIONS, "-i", str(path),
                                         "-map", f"0:s:{index}", "-c:s", codec, str(out)], capture_output=True)
                if result.returncode:
                    raise ValueError(result.stderr.decode(errors="replace").strip())
                native_files.publish_sidecar(out, parent, parts[-1])
            count += 1
            if not all_tracks:
                variables["subtitle.file_name"] = target
                return 1
        except (OSError, ValueError) as error:
            log("Warning: " + str(error))
            if not all_tracks:
                break
    log(f"Info: Extracted {count} subtitle" + ("" if count == 1 else "s") if attempted else "Info: No subtitles found to extract")
    return 1 if count else 2
