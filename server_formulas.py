"""Compile formula settings into pinned worker operations."""
import json
import variable_names
import re
from pathlib import Path

import native_convert as media
from native_files import leaf
from native_variables import expand, format_value

SUPPORTED_MEDIA = ("Audio", "Image")
DRAFTBOARD_AUDIO_TAGS = ("Title", "AlbumArtist", "Artist", "CoverArt", "Album", "Track", "Disc", "Year", "Genres")


def server_ready(doc):
    if doc["MediaType"] == "Video":
        from server_video_formula import unsupported
        return not unsupported(doc["Data"])
    return doc["MediaType"] in SUPPORTED_MEDIA


def snapshot(con, uid):
    row = con.execute("SELECT document FROM formulas WHERE uid=?", (uid,)).fetchone()
    if not row:
        raise ValueError("Choose an existing formula")
    return compile_document(json.loads(row[0]))


TOP_LEVEL_FIELDS = {
    "Audio": ("Codec", "RenamePattern", "RenameCustomPattern", "BitrateKbps",
              "SampleRate", "Normalization", "NormalizeTags"),
    "Image": ("Format", "Quality", "ResizeWidth", "ResizeHeight", "ResizeMode"),
    "Video": ("Container", "LookupMethod", "TrimSilence", "DefaultLanguage", "Video", "Audio", "Subtitle", "Extras"),
}


def draftboard_snapshot(media, source, *, disc_audio=False):
    try:
        raw = json.loads(source)
        if not isinstance(raw, dict):
            raise ValueError
    except (ValueError, RecursionError):
        raise ValueError("Invalid formula provided.") from None
    values = {name.casefold(): value for name, value in raw.items()}
    data = {name: values[name.casefold()] for name in TOP_LEVEL_FIELDS[media] if name.casefold() in values}
    if media == "Video":
        for track_type, template in (("Audio", "{lang} ({codec}, {channels|channels})"),
                                     ("Subtitle", "{lang} ({sdh}) ({forced})")):
            if isinstance(data.get(track_type), dict):
                data[track_type] = {"TitleFormat": template, **data[track_type]}
    if media == "Video" and "Extras" in data:
        value = data["Extras"]
        if not isinstance(value, dict):
            raise ValueError("Choose a valid set of video thumbnails.")
        normalized = {key.casefold(): setting for key, setting in value.items()}
        data["Extras"] = {key: normalized.get(key.casefold(), False)
                          for key in ("EmbyBif", "JellyfinTrickplay")}
        if any(type(setting) is not bool for setting in data["Extras"].values()):
            raise ValueError("Choose thumbnail options as on or off.")
    document = {"Name": "Draftboard " + media, "MediaType": media, "Data": data, "DraftboardUpload": True}
    if disc_audio:
        cover = values.get("preserveartwork",False)
        if type(cover) is not bool:
            raise ValueError("Choose whether to preserve the CD artwork.")
        document.update(Name="Audio CD track",DiscAudio=True)
        data["PreserveArtwork"] = cover
    return compile_document(document)


def compile_document(doc):
    data = doc["Data"]
    media_type = doc["MediaType"]
    nodes = []

    def step(element, model, ports):
        key = str(len(nodes) + 1)
        if nodes:
            nodes[-1]["ports"] = dict.fromkeys(nodes[-1]["ports"], key)
        nodes.append({"id":key,"native":element,"model":model,
                      "ports":{str(i):None for i in range(1,ports+1)}})

    if media_type == "Audio":
        codec = str(data.get("Codec") or "aac").lower()
        codec = {"opus":"libopus", "vorbis":"ogg"}.get(codec,codec)
        model = {"codec":codec,"bitrate":data.get("BitrateKbps") or 0,
                 "sample_rate":data.get("SampleRate") or 0}
        if doc.get("DiscAudio"):
            model["preserve_artwork"] = data["PreserveArtwork"]
            if codec=="libopus":
                model["custom_extension"] = "opus"
        mode = str(data.get("Normalization") or "Off").lower()
        if mode in ("music","broadcast","voice"):
            model["normalize_mode"] = mode
        elif mode != "off":
            raise ValueError("Unknown formula normalization mode")
        media.validate(media.AUDIO_CONVERT,model)
        step(media.AUDIO_FILE,{"DiscMetadata":True} if doc.get("DiscAudio") else {},1)
        step(media.AUDIO_CONVERT,model,2)
        if data.get("NormalizeTags"):
            tags = DRAFTBOARD_AUDIO_TAGS if doc.get("DraftboardUpload") and not doc.get("DiscAudio") else media.KEEP_TAGS
            step(media.TAG_NORMALIZER, {"use_common": False, "tags_to_keep": list(tags)}, 2)
    elif media_type == "Image":
        fmt = str(data.get("Format") or "Jpeg").lower()
        formats = {"jpg":"Jpeg","jpeg":"Jpeg","png":"Png","webp":"WebP","ico":"Ico","icon":"Ico","icns":"Icns",
                   "bmp":"Bmp","tiff":"Tiff","gif":"Gif"}
        if fmt not in formats:
            raise ValueError("Unknown formula image format")
        model = {"format":formats[fmt],"quality":100}
        quality = data.get("Quality")
        if fmt in ("jpg","jpeg","webp") and isinstance(quality,int) and 1 < quality <= 100:
            model["quality"] = quality
        resize = str(data.get("ResizeMode") or "Off").lower()
        step(media.IMAGE_FILE,{},1)
        if fmt not in ("ico","icon","icns") and resize in ("fill","cover","contain","pad"):
            # Modes used by the shipped ImageResizer workflow override.
            model.update(mode={"fill":1,"contain":2,"cover":3,"pad":4}[resize],
                         width={"Value":data.get("ResizeWidth") or 1920},
                         height={"Value":data.get("ResizeHeight") or 1080})
            media.validate(media.RESIZE,model)
            step(media.RESIZE,model,1)
        else:
            step(media.IMAGE_CONVERT,model,2)
    elif media_type == "Video":
        from server_video_formula import unsupported
        reason = unsupported(data)
        if reason:
            raise ValueError(reason)
        # Older workers fail explicitly when handed this pinned server formula.
        nodes.append({"id":"1","fail":"This formula requires a video formula worker","next":None})
        return doc["Name"],json.dumps({"start":"1","nodes":nodes,"formulaDocument":doc})
    else:
        raise ValueError("Unknown formula media type")
    step("log.write",{"message":"Formula completed"},1)
    return doc["Name"],json.dumps({"start":"1","nodes":nodes,"formulaDocument":doc})


def output_path(doc, variables, name):
    if doc.get("DraftboardUpload") and not doc.get("DiscAudio"):
        return "", name
    data = doc["Data"]
    pattern = data.get("RenamePattern") if doc["MediaType"] == "Audio" else None
    if not pattern:
        return "",name
    if pattern == "Custom":
        pattern = data.get("RenameCustomPattern") or ""
    aliases = {"AlbumArtist","Album","Track","Title","Codec","Year","Disc","TotalDiscs"}
    if doc.get("DiscAudio"):
        aliases.update({"Artist","Genre"})
    pattern = re.sub(r"\{([a-zA-Z]+)",lambda m:"{audio."+variable_names.snake(m[1]) if m[1] in aliases else m[0],pattern)
    parts = []
    for component in pattern.replace(chr(92),"/").split("/"):
        value = expand(component,variables)
        if not value.strip():
            continue
        if value in (".",".."):
            raise ValueError("Formula rename must stay within the output folder")
        value = format_value(value,"filename")
        if not leaf(value):
            raise ValueError("Formula rename produced an invalid filename")
        parts.append(value)
    if not parts:
        return "", name
    extension = Path(name).suffix
    if doc.get("DraftboardUpload") and extension and not parts[-1].lower().endswith(extension.lower()):
        parts[-1] += extension
    return "/".join(parts[:-1]), parts[-1]
