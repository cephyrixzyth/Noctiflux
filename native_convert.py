"""Processing elements used by the seven seeded media conversions."""
import agent_workspace
import child_process
import json
import elements
import variable_names
import os
import math
from urllib.parse import quote, urlsplit
import operator
import re
from datetime import datetime, timezone
import shutil
import subprocess
import sys
import time
import tempfile
from collections import Counter
from contextlib import ExitStack
from functools import lru_cache
from http.client import HTTPException
from pathlib import Path

import native_book
import native_audiobook
from outbound_guard import save, urlopen
from media_ops import INPUT_OPTIONS, ffmpeg_affinity_options, ffmpeg_with_progress

IMAGE_FILE="image.input"
IMAGE_CONVERT="image.convert"
def audio_mime(name):
    extension = Path(name).suffix.lower().lstrip(".")
    return {"mp3":"audio/mpeg", "wav":"audio/wav", "flac":"audio/flac", "aac":"audio/aac",
            "ogg":"audio/ogg", "m4a":"audio/mp4", "opus":"audio/opus", "wma":"audio/x-ms-wma",
            "amr":"audio/amr", "aif":"audio/aiff", "aiff":"audio/aiff"}.get(extension, "audio/"+extension)


AUDIO_FILE="audio.input"
ALBUM_ART = "audio.embed_album_art"
EMBED_ARTWORK = "legacy.audio_embed_artwork"
TAG_NORMALIZER = "audio.normalize_tags"
KEEP_TAGS = ("title","artist","album","album_artist","cover_art","track","genres","year","disc")
AUDIO_TAGGER = "audio.tag"
AUDIO_TAG_FIELDS = {"title","album","artist","album_artist","track","disc","cover_art","music_brainz_artist_id",
                    "music_brainz_release_group_id","music_brainz_release_id","music_brainz_release_type","music_brainz_track_id"}
AUDIO_NORMALIZE = "audio.normalize"
AUDIO_CODEC = "audio.codec_is"
AUDIO_RATE = "audio.bitrate_matches"
AUDIO_DURATION = "audio.duration_changed"
AUDIO_PREDICATES = (AUDIO_CODEC, AUDIO_RATE, AUDIO_DURATION)
AUDIO_STATE = object()
RATE_COMPARISONS = {"=":operator.eq, "!=":operator.ne, "<":operator.lt, "<=":operator.le,
                    ">":operator.gt, ">=":operator.ge}
REMOVE_ADS = "video.remove_ads"
AUDIO_TO_VIDEO = "audio.to_video"
AUDIO_CONVERT="audio.convert"
AUDIO_FLAC = "audio.to_flac"
VARIABLE="variable.matches"
LIBRARY_OUTPUT="library.deliver"
TYPES={kind:(label,inputs,outputs,typ,icon) for kind,label,inputs,outputs,typ,icon in [
    (REMOVE_ADS,"Comskip Remove Ads",1,2,2,"fas fa-video"),
    (AUDIO_TO_VIDEO,"Audio to Video",1,1,2,"fas fa-headphones"),
    (ALBUM_ART,"Album Art Embedder",1,2,2,"fas fa-image"),
    (EMBED_ARTWORK,"Embed Artwork",1,2,2,"fas fa-image"),
    (TAG_NORMALIZER,"Tag Normalizer",1,2,2,"fas fa-music"),
    (AUDIO_TAGGER,"Audio Tagger",1,2,2,"fas fa-music"),
    (AUDIO_NORMALIZE,"Audio File Normalization",1,1,2,"fas fa-volume-up"),
    (AUDIO_CODEC,"Audio Is Codec",1,2,3,"fas fa-question"),
    (AUDIO_RATE,"Audio Bitrate Matches",1,2,3,"fas fa-question"),
    (AUDIO_DURATION,"Audio Duration Compare",1,2,3,"fas fa-clock"),
    (IMAGE_FILE,"Image File",0,1,0,"fas fa-file-image"),(AUDIO_FILE,"Audio File",0,1,0,"fas fa-music"),
    (IMAGE_CONVERT,"Image Convert",1,2,2,"fas fa-file-image"),(AUDIO_CONVERT,"Convert Audio",1,2,2,"fas fa-music"),
    (VARIABLE,"Variable Match",1,2,3,"fas fa-equals"),(LIBRARY_OUTPUT,"Library Output",1,1,2,"fas fa-save")
]}
LANDSCAPE = "image.is_landscape"
PORTRAIT = "image.is_portrait"
PHOTO_DATE = "image.set_photo_date"
IMAGE_VIDEO = "image.to_video"
CROP = "image.auto_crop"
RESIZE = "image.resize"
ROTATE = "image.rotate"
FLIP = "image.flip"
HARDWARE_CHECK = "video.can_hardware_encode"
DISABLE_HARDWARE = {"build."+suffix:(flag,label,icon)
                    for suffix,flag,label,icon in (
                        ("disable_amd","NoAMD","Disable AMD","svg:amd"),
                        ("disable_intel_qsv","NoQSV","Disable Intel QSV","svg:intel"),
                        ("disable_nvidia","NoNvidia","Disable NVIDIA","svg:nvidia"),
                        ("disable_vaapi","NoVAAPI","Disable VAAPI","far fa-times-circle"))}
HARDWARE_ENCODERS = {1:("nvenc","nonvidia"),2:("amf","noamd"),3:("qsv","noqsv"),
                     4:("vaapi","novaapi"),5:("videotoolbox","novideotoolbox"),6:("vulkan","novulkan")}
VIDEO_ERRORS = "video.has_errors"
IS_IMAGE = "image.is_image"
PIXELS = "image.pixel_check"
TYPES.update({
    HARDWARE_CHECK: ("Can Use Hardware Encoding",1,2,3,"fas fa-eye"),
    VIDEO_ERRORS: ("Video Has Errors",1,2,3,"fas fa-exclamation-circle"),
    LANDSCAPE: ("Image Is Landscape",1,2,3,"fas fa-image"),
    PORTRAIT: ("Image Is Portrait",1,2,3,"fas fa-portrait"),
    PHOTO_DATE: ("Set Photo Date",1,1,2,"fas fa-calendar"),
    IMAGE_VIDEO: ("Image To Video",1,1,2,"fas fa-file-video"),
    CROP: ("Auto Crop Image",1,2,2,"fas fa-crop"),
    RESIZE: ("Image Resizer",1,1,2,"fas fa-expand"),
    ROTATE: ("Image Rotate",1,1,2,"fas fa-undo"),
    FLIP: ("Image Flip",1,1,2,"fas fa-sync-alt"),
    IS_IMAGE: ("Is Image",1,2,3,"fas fa-question"),
    PIXELS: ("Pixel Check",1,2,3,"fas fa-th"),
})
TYPES.update({kind:(label,1,1,3,icon) for kind,(_,label,icon) in DISABLE_HARDWARE.items()})
TYPES.update(native_book.TYPES)
TYPES.update(native_audiobook.TYPES)
VIDEO_HAS_STREAM = "video.has_stream"
TYPES[VIDEO_HAS_STREAM] = ("VideoHasStream", 1, 2, 3, "fas fa-film")
CHANNEL_OPERATORS = {
    "<=": ("LessOrEqual", "less or equal to", operator.le),
    ">=": ("GreaterOrEqual", "greater or equal to", operator.ge),
    "==": ("Equal", "equal to", lambda actual, wanted: abs(actual - wanted) < 0.01),
    "!=": ("NotEqual", "equal to", lambda actual, wanted: abs(actual - wanted) > 0.01),
    "<": ("LessThan", "less than", operator.lt),
    ">": ("GreaterThan", "greater than", operator.gt),
}
CHANNEL_OPERATORS["="] = CHANNEL_OPERATORS["=="]
AUDIO={"aac":("m4a","aac","ipod"),"flac":("flac","flac","flac"),
       "mp3":("mp3","libmp3lame","mp3"),"ogg":("ogg","libvorbis","ogg"),
       "alac":("m4a","alac","ipod"),"wav":("wav","pcm_s16le","wav"),"libopus":("ogg","libopus","ogg")}
AUDIO_CONTAINERS = {"aac":"adts","adts":"adts","m4a":"ipod","m4b":"ipod","mp4":"mp4",
                    "mka":"matroska","mkv":"matroska","mov":"mov","mp3":"mp3","ogg":"ogg",
                    "oga":"ogg","opus":"opus","webm":"webm","wav":"wav","flac":"flac",
                    "aif":"aiff","aiff":"aiff","caf":"caf","w64":"w64","wma":"asf",
                    "ac3":"ac3","eac3":"eac3","mp2":"mp2","ts":"mpegts","nut":"nut",
                    "au":"au","m4r":"ipod","3gp":"3gp","3g2":"3g2"}
AUDIO_TARGETS = {"audio.to_"+codec:codec
                 for codec in ("aac","alac","flac","mp3","ogg","wav")}
for element,codec_name in AUDIO_TARGETS.items():
    TYPES[element] = ("Convert To "+codec_name.upper(),1,2,2,"svg:"+codec_name)


def audio_target_model(kind,model):
    codec = AUDIO_TARGETS[kind]
    options = dict(model)
    if codec == "ogg":
        requested = options.pop("codec",None)
        if requested is not None and not isinstance(requested,str):
            raise ValueError("Expected an Ogg codec name")
        if requested and requested.lower() == "opus":
            codec = "libopus"
    elif "codec" in options:
        raise ValueError("A format-specific audio node has a fixed codec")
    if codec in ("flac","wav") and "bit_depth" in options:
        depth = options["bit_depth"]
        if depth is not None and not isinstance(depth,str):
            raise ValueError("Expected an FFmpeg sample format")
    return {**options,"codec":codec}

IMAGE={"Jpeg":("jpg","mjpeg"),"Png":("png","png"),"WebP":("webp","libwebp"),
       "Bmp":("bmp","bmp"),"Gif":("gif","gif"),"Pbm":("pbm","pbm"),
       "Tga":("tga","targa"),"Tiff":("tiff","tiff"),"Heic":("heic",None),"Ico":("ico",None),"Icns":("icns",None)}


def normalization_target(model):
    mode = (model.get("normalize_mode") or "").strip().lower()
    if not mode and not model.get("Normalize"):
        return None
    presets = {"music":(-14,8,-1), "broadcast":(-23,7,-1), "voice":(-16,6,-1)}
    target = presets.get(mode or "music", (model.get("target_loudness") or -14,
                         model.get("loudness_range") or 8,model.get("true_peak") or -1.5))
    return "I={:g}:LRA={:g}:TP={:g}".format(*target)


def measured_normalization(ffmpeg,src,target):
    result = child_process.run([ffmpeg,"-hide_banner",*INPUT_OPTIONS,"-i",str(src),"-af",
                             f"loudnorm={target}:print_format=json","-f","null","-"],
                            stdin=subprocess.DEVNULL,capture_output=True,timeout=300)
    output = result.stderr.decode(errors="replace").rstrip()
    start = output.rfind("{")
    if result.returncode or start < 0:
        return None
    try:
        levels = json.loads(output[start:output.index("}",start)+1])
        return (f"loudnorm=print_format=summary:linear=false:{target}:measured_I={levels['input_i']}"
                f":measured_LRA={levels['input_lra']}:measured_tp={levels['input_tp']}"
                f":measured_thresh={levels['input_thresh']}:offset={levels['target_offset']}")
    except (ValueError,KeyError):
        return None


def duration_tolerance(value):
    match = re.fullmatch(r"(-)?(?:(\d+)\.)?(\d{1,2}):([0-5]\d):([0-5]\d)(?:\.(\d{1,7}))?",str(value))
    if not match or int(match[3])>23:
        raise ValueError("Expected a duration in days.hours:minutes:seconds format")
    seconds = (int(match[2] or 0)*24+int(match[3]))*3600+int(match[4])*60+int(match[5])
    return (-1 if match[1] else 1)*(seconds+int((match[6] or "").ljust(7,"0"))/10000000)


def validate(kind,model):
    if not isinstance(model,dict) or kind not in TYPES:
        raise ValueError("Unsupported image or audio element")
    if kind == REMOVE_ADS:
        if set(model) - {"run_comskip_if_no_edl"} or type(model.get("run_comskip_if_no_edl",False)) is not bool:
            raise ValueError("Expected a Comskip detection switch")
        return
    if kind == AUDIO_TO_VIDEO:
        if (set(model) - {"resolution","visualization","codec","container","hardware_encoding","color"}
                or type(model.get("visualization", 0)) is not int
                or type(model.get("hardware_encoding", False)) is not bool
                or any(v is not None and not isinstance(v, str) for k,v in model.items() if k not in ("visualization","hardware_encoding"))):
            raise ValueError("Invalid Audio to Video settings")
        return
    if kind == VIDEO_HAS_STREAM:
        text_fields = {"stream", "title", "codec", "language", "channels", "forced", "default"}
        flags = {"check_deleted", "invert"}
        if (model.keys() - (text_fields | flags)
                or any(model.get(key) is not None and not isinstance(model[key], str) for key in text_fields)
                or any(type(model.get(key, False)) is not bool for key in flags)):
            raise ValueError("Unsupported video stream condition")
        return
    if kind in DISABLE_HARDWARE and not model:
        return
    if kind == HARDWARE_CHECK and set(model) <= {"encoder"}:
        value = model.get("encoder",0)
        if type(value) is int and value in (0,1,2,3,4,5,11,12,13,14,15,21,22):
            return
    if kind == VIDEO_ERRORS:
        if set(model) <= {"hardware_decoding"} and type(model.get("hardware_decoding",True)) is bool:
            return
        raise ValueError("Expected a hardware decoding switch")
    if kind in native_audiobook.TYPES:
        return native_audiobook.validate(kind,model)
    if kind in native_book.TYPES:
        return native_book.validate(kind,model)
    if kind == ALBUM_ART:
        if set(model)-{"save_mode","destination_path","destination_file"} or model.get("save_mode") not in ("",None,"custom","library") or any(v is not None and not isinstance(v,str) for v in model.values()):
            raise ValueError("Invalid album artwork destination settings")
        return
    if kind == EMBED_ARTWORK:
        if model:
            raise ValueError("Embed Artwork has no settings")
        return
    if kind == TAG_NORMALIZER:
        keep = model.get("tags_to_keep") if model.get("tags_to_keep") is not None else list(KEEP_TAGS)
        if isinstance(keep,list):
            # Blueprints saved before the option was renamed hold "Year".
            keep = ["year" if k=="Year" else k for k in keep]
        if (set(model)-{"tags_to_keep","use_library_file","use_common"} or not isinstance(keep,list)
                or any(not isinstance(k,str) or k not in KEEP_TAGS for k in keep)
                or type(model.get("use_common",False)) is not bool or type(model.get("use_library_file",False)) is not bool):
            raise ValueError("Expected working-file tags and explicit fields to retain")
        return
    if kind == AUDIO_TAGGER:
        genres = model.get("genres") or []
        if (set(model)-AUDIO_TAG_FIELDS-{"genres"} or not isinstance(genres,list)
                or any(g is not None and not isinstance(g,str) for g in genres)
                or any(v is not None and not isinstance(v,str) for k,v in model.items() if k!="genres")):
            raise ValueError("Expected audio tag expressions and a list of genres")
        return
    if kind == AUDIO_NORMALIZE:
        if set(model)-{"target_loudness","loudness_range","true_peak"}:
            raise ValueError("Unsupported audio normalization settings")
        return validate(AUDIO_CONVERT,{**model,"codec":"flac"})
    if kind in AUDIO_TARGETS:
        options = audio_target_model(kind,model)
        if AUDIO_TARGETS[kind] in ("flac","wav"):
            options.pop("bit_depth",None)
        return validate(AUDIO_CONVERT,options)
    if kind == AUDIO_CODEC:
        if set(model)-{"codec"} or model.get("codec") is not None and not isinstance(model["codec"],str):
            raise ValueError("Expected a codec match expression")
        return
    if kind == AUDIO_RATE:
        if (set(model)-{"match","bitrate_kilobytes"} or type(model.get("bitrate_kilobytes",0)) is not int
                or model.get("match") is not None and not isinstance(model["match"],str)):
            raise ValueError("Expected a bitrate and comparison operator")
        return
    if kind == AUDIO_DURATION:
        if set(model)-{"allowed_difference"}:
            raise ValueError("Unsupported duration settings")
        duration_tolerance(model.get("allowed_difference","00:00:00"))
        return
    if kind == PHOTO_DATE:
        if set(model)-{"date"} or model.get("date") is not None and not isinstance(model["date"],str):
            raise ValueError("Expected a photo date or variable expression")
        return
    if kind == IMAGE_VIDEO:
        if (set(model)-{"container","codec"} or not isinstance(model.get("codec","hevc"),str)
                or not isinstance(model.get("container","mkv"),str)
                or model.get("container","mkv").lower() not in ("mkv","mp4","mov","webm")):
            raise ValueError("Expected an image-to-video codec and MKV, MP4, MOV or WebM container")
        return
    if kind == CROP:
        if (set(model)-{"threshold","format","quality"} or type(model.get("threshold",0)) is not int
                or not -(2**31)<=model.get("threshold",0)<2**31):
            raise ValueError("Expected an integer trim threshold")
        return validate(IMAGE_CONVERT,{k:v for k,v in model.items() if k!="threshold"})
    if kind == RESIZE:
        settings = dict(model)
        for axis in ("width", "height"):
            dimension = settings.pop(axis, {})
            if not isinstance(dimension, dict) or set(dimension) - {"Value", "Percentage"}:
                raise ValueError("Expected image dimensions in pixels or percent")
            if type(dimension.get("Value", 0)) is not int or type(dimension.get("Percentage", False)) is not bool:
                raise ValueError("Invalid resize dimension")
        mode = settings.pop("mode", 0)
        if type(mode) is not int or mode not in range(7) or set(settings) - {"quality", "format"}:
            raise ValueError("Unsupported resize settings")
        return validate(FLIP, settings)
    if kind in (FLIP,ROTATE):
        option="angle" if kind==ROTATE else "vertical"
        if kind==ROTATE and (type(model.get("angle",0)) is not int or not -(2**31)<=model.get("angle",0)<2**31):
            raise ValueError("Expected an integer rotation in degrees")
        quality=model.get("quality",100)
        if (set(model)-{option,"quality","format"} or type(model.get("vertical",False)) is not bool
                or type(quality) is not int or not 1<=quality<=100 or model.get("format") not in
                (None,"","Jpeg","Png","Bmp","Tiff","Tga","WebP","Gif","Pbm")):
            raise ValueError("Unsupported image transformation settings")
        return
    if kind == IS_IMAGE:
        if set(model)-{"file"} or (model.get("file") is not None and not isinstance(model["file"],str)):
            raise ValueError("Expected an optional image path")
        return
    if kind == PIXELS:
        minimum=model.get("pixels",250000)
        if set(model)-{"pixels"} or type(minimum) is not int or not -(2**31)<=minimum<2**31:
            raise ValueError("Expected an integer pixel threshold")
        return
    if kind==AUDIO_FILE and model=={"DiscMetadata":True}:
        return
    if kind in (IMAGE_FILE,AUDIO_FILE,LIBRARY_OUTPUT,LANDSCAPE,PORTRAIT):
        if model:
            raise ValueError("Only default input and library output settings are supported")
    elif kind==VARIABLE:
        if (set(model)!={"variable_name","input"} or model["variable_name"]!="media.codec"
                or not isinstance(model["input"],str) or model["input"].lower() not in AUDIO):
            raise ValueError("This media condition supports literal media.codec comparisons")
    elif kind==IMAGE_CONVERT:
        if (set(model)-{"format","quality"} or model.get("format") is not None and not isinstance(model["format"],str)
                or type(model.get("quality",0)) is not int or not 0<=model.get("quality",0)<=100):
            raise ValueError("Expected a format string and integer quality from 0 to 100")
    elif kind==AUDIO_CONVERT:
        if (set(model)-{"codec","bit_depth","sample_rate","channels","bitrate","Normalize","skip_if_codec_matches","high_efficiency",
                        "normalize_mode","target_loudness","loudness_range","true_peak","custom_extension","preserve_artwork"}
                or model.get("codec") is not None and (not isinstance(model["codec"],str) or model["codec"].lower() not in ("",*AUDIO))
                or type(model.get("Normalize",False)) is not bool or type(model.get("skip_if_codec_matches",False)) is not bool
                or type(model.get("high_efficiency",False)) is not bool or type(model.get("preserve_artwork",False)) is not bool):
            raise ValueError("Unsupported audio conversion settings")
        if model.get("bit_depth") is not None and not isinstance(model["bit_depth"],str):
            raise ValueError("Expected an FFmpeg sample format")
        if model.get("custom_extension") is not None and not isinstance(model["custom_extension"],str):
            raise ValueError("Expected an output extension or variable expression")
        if model.get("normalize_mode") is not None and not isinstance(model["normalize_mode"],str):
            raise ValueError("Expected a normalization mode")
        for key in ("target_loudness","loudness_range","true_peak"):
            value = model.get(key,0)
            if type(value) not in (float,int) or not math.isfinite(value):
                raise ValueError("Expected a finite loudness setting")
        for key in ("sample_rate","channels","bitrate"):
            value = model.get(key,0)
            if type(value) is not int or not -(2**31)<=value<2**31:
                raise ValueError(f"Expected a signed 32-bit integer for {key}")


def supports(kind,model):
    try:
        validate(kind,model)
        return True
    except (TypeError,ValueError):
        return False


def run(args, *, processor_affinity=None, affinity_log=None):
    if processor_affinity is None:
        result=child_process.run(args,stdin=subprocess.DEVNULL,capture_output=True,timeout=300)
    else:
        result=ffmpeg_with_progress(args,processor_affinity=processor_affinity,affinity_log=affinity_log)
    if result.returncode:
        raise ValueError(result.stderr.decode(errors="replace")[-1400:] or "Media conversion failed")
    return result


@lru_cache(maxsize=8)
def encoders(path):
    output=run([path,"-hide_banner","-encoders"]).stdout.decode(errors="replace")
    return {p[1] for line in output.splitlines() if len(p:=line.split())>1 and len(p[0])==6}


def encoder(codec):
    configured=os.environ.get("NOCTIFLUX_CONVERT_FFMPEG")
    if configured:
        candidates=[configured]
    else:
        candidates=[shutil.which("ffmpeg"),Path.home()/".local/share/noctiflux/tools/ffmpeg-convert"]
    for candidate in candidates:
        if candidate and Path(candidate).is_file() and codec in encoders(str(candidate)):
            return str(candidate)
    raise ValueError(f"Install an FFmpeg build with {codec} or set NOCTIFLUX_CONVERT_FFMPEG")


def probe(path):
    data=run(["ffprobe","-v","error",*INPUT_OPTIONS,"-show_format","-show_streams","-of","json","-i",str(path)])
    return json.loads(data.stdout)


def audio_info(path,data=None):
    if data is None:
        data=probe(path)
    stream=next((s for s in data["streams"] if s.get("codec_type")=="audio"),None)
    if not stream:
        raise ValueError("Audio File needs a readable audio track")
    codec=stream["codec_name"]
    formats=data.get("format",{}).get("format_name","").split(",")
    if codec=="vorbis" and "ogg" in formats:
        codec="ogg"
    if codec.startswith("pcm_") and "wav" in formats:
        codec="wav"
    container_rate = data["format"].get("bit_rate")
    if str(container_rate).isdigit():
        bitrate = int(container_rate)//1000*1024
    else:
        stream_rate = stream.get("bit_rate")
        bitrate = int(stream_rate) if str(stream_rate).isdigit() else 0
    return codec,bitrate,stream


def refresh_audio_state(path, variables):
    data = probe(path)
    codec, bitrate, stream = audio_info(path, data)
    duration = int(float(data["format"].get("duration") or 0))
    state = data, codec, bitrate, stream, duration
    variables[AUDIO_STATE] = state
    variables.setdefault("audio.original_duration", duration)
    variables.update({"audio.codec": codec, "audio.bitrate": bitrate, "audio.channels": stream.get("channels"),
                      "audio.frequency": int(stream.get("sample_rate", 0)), "audio.duration": duration})
    return state


def audio_state(path, variables):
    # Audio nodes share the first read until an audio converter reads its output.
    return variables.get(AUDIO_STATE) or refresh_audio_state(path, variables)


def positive_tag_number(value, default=0):
    text = str(value).strip()
    if text.isascii() and text.isdigit() and len(text) <= 10:
        number = int(text)
        if 0 < number <= 2147483647:
            return number
    return default


def heic_header(header):
    return header[4:8] == b"ftyp" and header[8:12] in (b"heic",b"heix",b"hevc",b"hevx")


def image_info(path):
    dotnet, helper = image_helper()
    if helper.is_file() and Path(dotnet).is_file():
        result = child_process.run([dotnet,str(helper),"identify",str(path)],capture_output=True,timeout=60)
        lines = result.stdout.decode().splitlines()
        if result.returncode == 0 and len(lines) >= 3:
            kind = lines[2].lower()
            codec = {"jpeg":"mjpeg", "tga":"targa"}.get(kind,kind)
            return {"width":int(lines[0]), "height":int(lines[1]), "codec_name":codec,
                    "date_taken":lines[3] if len(lines) > 3 else ""}
    with Path(path).open("rb") as source:
        header = source.read(12)
    icon = header[:4] == b"icns"
    if (icon or heic_header(header)) and shutil.which("sips"):
        result = run(["sips","-g","pixelWidth","-g","pixelHeight",str(Path(path).resolve())])
        fields = dict(line.strip().split(": ",1) for line in result.stdout.decode().splitlines()
                      if line.strip().startswith(("pixelWidth: ","pixelHeight: ")))
        if all(fields.get(key,"").isdigit() for key in ("pixelWidth","pixelHeight")):
            return {"width":int(fields["pixelWidth"]), "height":int(fields["pixelHeight"]), "codec_name":"icns" if icon else "hevc"}
    return image_stream(probe(path))


def image_helper():
    root = Path.home()/".local/share/noctiflux/tools"
    helper = Path(os.environ.get("NOCTIFLUX_IMAGE_ENCODER",root/"image-encoder/ImageEncoder.dll"))
    dotnet = os.environ.get("NOCTIFLUX_DOTNET") or shutil.which("dotnet") or str(root/"dotnet/dotnet")
    return dotnet, helper


def audio_helper():
    dotnet,_ = image_helper()
    default = Path.home()/".local/share/noctiflux/tools/audio-tagger/AudioTagger.dll"
    helper = Path(os.environ.get("NOCTIFLUX_AUDIO_TAGGER",default))
    if not helper.is_file():
        raise ValueError("Build audio_tagger/AudioTagger.csproj and set NOCTIFLUX_AUDIO_TAGGER to the published AudioTagger.dll")
    return dotnet,helper


def image_stream(data):
    fmt=data.get("format",{}).get("format_name","").split(",")
    if not any(f.endswith("_pipe") or f in ("gif","ico","image2","image2pipe") for f in fmt):
        raise ValueError("Image File needs a readable image")
    image=next((s for s in data["streams"] if s.get("codec_type")=="video"),None)
    if not image or not image.get("width") or not image.get("height"):
        raise ValueError("Image File could not read image dimensions")
    return image


def is_image(model,path,variables):
    from native_variables import expand
    import native_files
    configured=expand(model.get("file") or "",variables)
    with ExitStack() as stack:
        if configured and configured!=str(path):
            root,parts=native_files.mapping(configured)
            if not parts:
                raise ValueError("The mapped image path identifies a directory")
            base=stack.enter_context(native_files.directory_fd(root))
            parent=native_files.descend(base,parts[:-1],stack)[-1]
            reader=stack.enter_context(native_files.checked_file(parent,parts[-1]))
        else:
            reader=stack.enter_context(open(path,"rb"))
        dotnet, helper = image_helper()
        if helper.is_file() and Path(dotnet).is_file():
            result = child_process.run([dotnet,str(helper),"is-image"],stdin=reader,capture_output=True,timeout=60)
            if result.returncode == 0:
                return True
            reader.seek(0)
        probe_result=child_process.run(["ffprobe","-v","error",*INPUT_OPTIONS,"-show_format","-show_streams",
                                     "-of","json","-i","pipe:0"],stdin=reader,capture_output=True,timeout=300)
        if probe_result.returncode:
            return False
        try:
            image_stream(json.loads(probe_result.stdout))
        except ValueError:
            return False
        return True


def imagemagick():
    installed = shutil.which("magick") or shutil.which("convert")
    bundled = Path.home()/".local/share/noctiflux/tools/imagemagick/bin/magick"
    return installed or (str(bundled) if bundled.is_file() else None)


DRAFTBOARD_IMAGE_CONVERTER = object()
DRAFTBOARD_AUDIO_FORMULA = object()


def configured_image_converter(variables):
    for name, value in reversed(variables.items()):
        if isinstance(name, str) and name.casefold() == "convert" and isinstance(value, str):
            if not value or "\x00" in value:
                return None
            path = Path(value)
            if path.is_absolute() and path.is_file() and os.access(path, os.X_OK):
                return str(path)
            return None
    return None


def write_icon(magick, src, dst, name, ext):
    with tempfile.TemporaryDirectory(dir=Path(dst).parent) as tmp:
        output = Path(tmp)/("icon."+ext)
        options = [magick]
        if Path(name).suffix.lower() == ".svg":
            options += ["-density","300" if ext == "ico" else "600"]
        options += ["-background","none",str(src),"-gravity","center"]
        if ext == "ico":
            run([*options,"-resize","256x256","-extent","256x256","-define",
                 "icon:auto-resize=256,128,64,48,32,16",str(output)])
        else:
            sizes = [("icp4",16),("ic11",32),("ic12",64),("ic07",128),
                     ("ic08",256),("ic09",512),("ic10",1024)]
            with output.open("wb") as icon:
                icon.write(b"icns"+bytes(4))
                for chunk,size in sizes:
                    geometry = f"{size}x{size}"
                    frame = Path(tmp)/(chunk+".png")
                    run([*options,"-resize",geometry,"-extent",geometry,str(frame)])
                    icon.write(chunk.encode("ascii"))
                    icon.write((frame.stat().st_size+8).to_bytes(4,"big"))
                    with frame.open("rb") as source:
                        shutil.copyfileobj(source,icon)
                length = icon.tell()
                icon.seek(4)
                icon.write(length.to_bytes(4,"big"))
        os.replace(output,dst)


class ConvertOperation(str):
    def __new__(cls,kind,model):
        value=super().__new__(cls,TYPES[kind][0])
        value.kind=kind
        value.model=dict(model)
        return value

    def run(self,src,dst,name):
        model=self.model
        if self.kind == AUDIO_TO_VIDEO:
            extension = model.get("container") or "mkv"
            container = extension.lower()
            muxers = {"mkv":"matroska","mp4":"mp4","mov":"mov","webm":"webm",
                      "avi":"avi","ts":"mpegts","m4v":"ipod"}
            if container not in muxers:
                raise ValueError("Unsupported visualization container")
            resolution = model.get("resolution") or ""
            if resolution and not re.fullmatch(r"[A-Za-z0-9-]+", resolution):
                raise ValueError("Invalid visualization dimensions")
            color = model.get("color") or ""
            color = color if re.fullmatch(r"#[0-9a-fA-F]{6}", color) else "#ff0090"
            filters = {1:f"showwaves=s={resolution}:mode=line:colors={color}",
                       2:f"avectorscope=s={resolution}",
                       3:f"showspectrum=s={resolution}:mode=separate:color=intensity:slide=1:scale=cbrt"}
            args = [self.ffmpeg,"-nostdin","-v","error",*INPUT_OPTIONS,"-i",str(src),"-y"]
            if container == "mp4":
                args += ["-movflags","+faststart"]
            effect = filters.get(model.get("visualization"))
            if effect is None:
                raise ValueError("Unsupported audio visualization")
            args += ["-filter_complex",f"[0:a]{effect}[v]"]
            args += ["-map","[v]","-vcodec",*self.video_options]
            affinity = ffmpeg_affinity_options(self.variables, self.log)
            run([*args,"-map","0:a","-strict","-2","-f",muxers[container],str(dst)], **affinity)
            return Path(name).stem+"."+extension
        if self.kind == native_book.ZIP:
            self.target, self.target_signature = native_book.create_zip(
                src, name, model, self.variables, self.provenance, working_output=dst,
                original_metadata=self.archive_metadata)
            self.output_path = Path(dst)
            return Path(self.target).name
        if self.kind == native_book.COMIC_INFO:
            native_book.write_comic_info(src,dst,model["xml"],getattr(self,"archived_at",None))
            self.output_path = Path(dst)
            if model["xml"] is not None and (log := getattr(self,"log",None)):
                log("Info: Added comicinfo.xml to archive")
            return model["output_name"]
        if self.kind == ALBUM_ART:
            with self.staging:
                shutil.copyfile(self.tagged,dst)
            return name
        if self.kind == EMBED_ARTWORK:
            mux = AUDIO_CONTAINERS.get(Path(name).suffix[1:].lower())
            if not mux:
                raise ValueError("Unsupported artwork output container")
            with self.staging:
                run(["ffmpeg","-v","error","-y",*INPUT_OPTIONS,"-i",str(src),"-i",str(self.artwork),
                     "-c","copy","-disposition:v","attached_pic","-f",mux,str(dst)])
            return name
        if self.kind in (AUDIO_TAGGER,AUDIO_FILE):
            import native_files
            fields = dict(model)
            dotnet,helper = audio_helper()
            with tempfile.TemporaryDirectory(dir=Path(dst).parent) as tmp, ExitStack() as stack:
                work = Path(tmp)/("track"+Path(name).suffix)
                shutil.copyfile(src,work)
                if hasattr(self,"downloaded_art"):
                    stack.enter_context(self.downloaded_art)
                elif fields.get("cover_art"):
                    root,parts = native_files.mapping(fields["cover_art"])
                    base = stack.enter_context(native_files.directory_fd(root))
                    parent = native_files.descend(base,parts[:-1],stack)[-1]
                    if not parts:
                        raise ValueError("Expected a cover image file")
                    try:
                        reader = stack.enter_context(native_files.checked_file(parent,parts[-1]))
                    except FileNotFoundError:
                        fields.pop("cover_art")
                    else:
                        cover = Path(tmp)/"artwork"/parts[-1]
                        cover.parent.mkdir()
                        with cover.open("wb") as output:
                            shutil.copyfileobj(reader,output)
                        fields["cover_art"] = str(cover)
                mode = ["merge"] if self.kind == AUDIO_FILE else []
                result = child_process.run([dotnet,str(helper),*mode,str(work)],input=json.dumps(helper_fields(fields)).encode(),
                                        capture_output=True,timeout=300)
                if result.returncode:
                    raise ValueError(result.stderr.decode(errors="replace")[-1400:] or "Audio tagging failed")
                os.replace(work,dst)
            if hasattr(self,"normalized_variables"):
                for key,value in fields.items():
                    if key not in ("genres","cover_art"):
                        self.normalized_variables["audio."+variable_names.snake(key)] = int(value) if key in ("year","track","disc") else value
            return name
        if self.kind == AUDIO_NORMALIZE:
            run([model["ffmpeg"],"-v","error","-y",*INPUT_OPTIONS,"-i",str(src),"-c:a",model["encoder"],
                 "-ar",str(model["frequency"]),"-af",model["filter"],"-f",model["mux"],str(dst)])
            return name
        if self.kind == PHOTO_DATE:
            tool = shutil.which("exiftool") or "/opt/homebrew/bin/exiftool"
            shutil.copyfile(src,dst)
            stamp = model["timestamp"]
            run([tool,"-DateTimeOriginal="+stamp,"-CreateDate="+stamp,"-ModifyDate="+stamp,
                 "-overwrite_original",str(Path(dst).resolve())])
            return name
        if self.kind == IMAGE_VIDEO:
            container = model.get("container","mkv").lower()
            codec = {"h264":"libx264","vp9":"libvpx-vp9","av1":"libsvtav1"}.get(
                model.get("codec","hevc").lower(),"libx265")
            muxer = "matroska" if container == "mkv" else container
            run([encoder(codec),"-v","error","-y",*INPUT_OPTIONS,"-i",str(src),"-vf","format=rgba,format=yuv420p",
                 "-c:v",codec,"-pix_fmt","yuv420p","-an","-f",muxer,str(dst)])
            if not Path(dst).stat().st_size:
                raise ValueError("Image to Video produced an empty file")
            return Path(name).stem+"."+container
        if self.kind in (CROP,REMOVE_ADS):
            with self.staging:
                shutil.copyfile(self.staged_output,dst)
            return Path(name).stem+self.staged_output.suffix
        if self.kind in (native_book.EBOOK,native_book.COMIC):
            ext=model["format"].lower()
            if self.kind==native_book.EBOOK:
                native_book.ebook(Path(src),Path(dst),name,ext,getattr(self,"log",None))
            else:
                self.comic_traits = native_book.comic(
                    Path(src),Path(dst),name,ext,flatten=model.get("ensure_top_directory",False),
                    delete_non_pages=model.get("delete_non_page_images",False),
                    max_width=model.get("max_width",0),max_height=model.get("max_height",0),
                    codec=model.get("codec",""),quality=model.get("quality",0),log=getattr(self,"log",None),
                    image_tools=getattr(self,"comic_image_tools",None))
        elif self.kind in (IMAGE_CONVERT,FLIP,ROTATE,RESIZE):
            dotnet, helper = image_helper()
            if self.kind in (FLIP,ROTATE,RESIZE):
                operation=str(model.get("angle",0)) if self.kind==ROTATE else ("vertical" if model.get("vertical") else "horizontal")
                if self.kind == RESIZE:
                    width, height, mode = model["dimensions"]
                    operation = f"resize:{width}:{height}:{mode}"
                has_helper = helper.is_file() and Path(dotnet).is_file()
                magick = model.get("imagemagick_path")
                if not magick and (self.kind != RESIZE or not has_helper):
                    magick = imagemagick()
                if magick:
                    source_image = image_info(src) if not model.get("format") or self.kind == RESIZE and not (width and height) else None
                    format_name = (model.get("format") or source_image["codec_name"]).lower()
                    ext = {"mjpeg":"jpg", "jpeg":"jpg", "targa":"tga"}.get(format_name,format_name)
                    args = [magick,str(src)]
                    if self.kind == RESIZE:
                        if not width:
                            width = round(source_image["width"] / source_image["height"] * height)
                        elif not height:
                            height = round(source_image["height"] / source_image["width"] * width)
                        size = f"{width}x{height}"
                        suffix = {2:"", 3:"^", 4:"", 5:">", 6:"^"}.get(mode,"!")
                        args += ["-resize",size+suffix]
                        if mode in (3,4):
                            if mode == 4:
                                args += ["-background","#000000"]
                            args += ["-gravity","center","-extent",size]
                    elif self.kind == ROTATE:
                        args += ["-rotate",operation]
                    else:
                        args.append("-flip" if model.get("vertical") else "-flop")
                    if ext in ("jpg","jpe","webp"):
                        args += ["-quality",str(model.get("quality",100))]
                    with tempfile.TemporaryDirectory(dir=Path(dst).parent) as tmp:
                        output = Path(tmp)/("transformed."+ext)
                        result = child_process.run([*args,str(output)],capture_output=True)
                        if result.returncode == 0 and output.is_file():
                            os.replace(output,dst)
                            return Path(name).stem+"."+ext
                if not has_helper:
                    raise ValueError("Image transforms require the Noctiflux image helper or ImageMagick")
                result=run([dotnet,str(helper),str(src),str(dst),str(model.get("quality",100)),
                            (model.get("format") or "source").lower(),operation])
                return Path(name).stem+"."+result.stdout.decode().strip()
            ext,codec=IMAGE[model["format"]]
            configured = model.get("imagemagick_path")
            magick = configured or (imagemagick() if codec is None else shutil.which("magick"))
            if magick and ext in ("ico","icns"):
                write_icon(magick,src,dst,name,ext)
                return Path(name).stem+"."+ext
            if magick:
                args = [magick, str(src)]
                if configured:
                    image = image_info(src)
                    if image["codec_name"] == codec and ext not in ("jpg", "webp"):
                        shutil.copyfile(src, dst)
                        return Path(name).stem+"."+ext
                    args.extend(["-resize", f"{image['width']}x{image['height']}!"])
                if not configured or ext in ("jpg", "webp"):
                    args.extend(["-quality", str(model["quality"])])
                with tempfile.TemporaryDirectory(dir=Path(dst).parent) as tmp:
                    output = Path(tmp)/("converted."+ext)
                    result = child_process.run([*args, str(output)], capture_output=True, timeout=300)
                    if ext == "heic":
                        def encoded():
                            if not output.is_file():
                                return False
                            with output.open("rb") as reader:
                                return heic_header(reader.read(12))
                        if not encoded() and shutil.which("sips"):
                            result = child_process.run(["sips","-s","format","heic","-s","formatOptions",
                                                     str(model["quality"]),str(src),"--out",str(output)],
                                                    capture_output=True,timeout=300)
                        if not encoded():
                            raise ValueError("HEIC encoder did not produce a HEIC file")
                    if result.returncode == 0 and output.is_file():
                        os.replace(output,dst)
                        return Path(name).stem+"."+ext
            if codec is None:
                raise ValueError(f"{ext.upper()} conversion requires ImageMagick with {ext.upper()} encoding")
            if ext == "jpg" and model["quality"] == 0:
                raise ValueError("JPEG quality must be between 1 and 100")
            if helper.is_file() and Path(dotnet).is_file():
                run([dotnet,str(helper),str(src),str(dst),str(model["quality"]),ext])
            elif ext=="jpg":
                cjpeg=shutil.which("cjpeg")
                if not cjpeg:
                    raise ValueError("JPEG percentage quality requires libjpeg-turbo cjpeg")
                # Use a PPM intermediate so cjpeg receives the exact 1–100
                # JPEG quality, independent of FFmpeg's 2–31 qscale.
                with tempfile.TemporaryDirectory(dir=Path(dst).parent) as tmp:
                    ppm=Path(tmp)/"pixels.ppm"
                    run(["ffmpeg","-v","error","-y",*INPUT_OPTIONS,"-i",str(src),"-frames:v","1","-pix_fmt","rgb24",
                         "-c:v","ppm","-f","image2pipe",str(ppm)])
                    run([cjpeg,"-quality",str(model["quality"]),"-outfile",str(dst),str(ppm)])
            else:
                flags=["-quality",str(model["quality"])] if ext=="webp" else []
                run([encoder(codec),"-v","error","-y",*INPUT_OPTIONS,"-i",str(src),"-frames:v","1","-c:v",codec,
                     *flags,"-f","image2pipe",str(dst)])
        else:
            ext,codec,mux=AUDIO[model["codec"].lower()]
            codec = model.get("audioEncoder",codec)
            flags=[]
            for key,opt,minimum in (("sample_rate","-ar",2),("channels","-ac",1)):
                value=model.get(key,0)
                if value>=minimum:
                    flags.extend([opt,str(value)])
            if model.get("bit_depth"):
                flags.extend(["-sample_fmt",model["bit_depth"]])
            rate = model.get("bitrate",0)
            if 10 < rate <= 20:
                if model["codec"].lower() not in ("aac","mp3","ogg","libopus"):
                    raise ValueError("Variable bitrate is unsupported for this codec")
                quality = 20-rate if ext=="mp3" else rate-10
                if codec == "libfdk_aac":
                    flags.extend(["-vbr",str(max(1,min(5,quality//2)))])
                else:
                    flags.extend(["-qscale:a",str(quality)])
            elif rate:
                flags.extend(["-b:a",str(model["sourceRate"]) if rate==-1 else f"{rate}k"])
            if rate and model.get("high_efficiency") and model["codec"].lower()=="aac":
                channels = model.get("channels") or audio_info(src)[2]["channels"]
                flags.extend(["-profile:a","aac_he_v2" if channels<=2 else "aac_he"])
            ffmpeg = encoder(codec)
            target = normalization_target(model)
            if target:
                normalization = measured_normalization(ffmpeg,src,target)
                if normalization:
                    flags.extend(["-af",normalization])
            for field, value in model.get("audioMetadata", {}).items():
                flags.extend(["-metadata", f"{field}={value}"])
            requested = model.get("outputExtension")
            cover_extension = (requested or ext).lower()
            if requested:
                ext = requested.lstrip(".")
                mux = AUDIO_CONTAINERS.get(ext.lower())
                if not mux:
                    raise ValueError(f"Unsupported audio output extension: {ext}")
            track = 0
            tag_writer = None
            if self.kind == AUDIO_FLAC and getattr(self, "temporary_output", None) == Path(dst):
                if not model.get("audioMetadata", {}).get("TRACK"):
                    match = re.search(r"[-_\s.]*([0-9]{1,2})[-_\s.]+", Path(dst).name)
                    track = int(match[1]) if match else 0
                if track:
                    try:
                        dotnet, helper = audio_helper()
                        if Path(dotnet).is_file() or shutil.which(dotnet):
                            tag_writer = (dotnet, str(helper))
                    except ValueError:
                        pass
                    if tag_writer is None:
                        flags.extend(["-metadata", f"TRACK={track}"])
            base = [ffmpeg, "-v", "error", "-y", *INPUT_OPTIONS, "-i", str(src)]
            output = ["-map_metadata", "0", "-c:a", codec, *flags, "-f", mux, str(dst)]
            audio_map = ["-map", "0:a:0"]
            cover = None
            if cover_extension in ("mp3", "m4a", "m4b"):
                cover = next((stream for stream in probe(src)["streams"]
                              if stream.get("disposition", {}).get("attached_pic")), None)
            with ExitStack() as staging:
                inputs, mapping, artwork = [], audio_map, []
                if cover and model.get("draftboardAudio"):
                    if cover_extension == "mp3":
                        # The MP3 muxer selects and encodes the highest-resolution eligible picture.
                        mapping = []
                    else:
                        directory = Path(staging.enter_context(tempfile.TemporaryDirectory(
                            prefix="draftboard-audio-cover-", dir=Path(dst).parent)))
                        png = draftboard_audio_cover(base, cover["index"], directory)
                        if png is not None:
                            inputs = ["-protocol_whitelist", "file", "-f", "image2", "-pattern_type", "none", "-i", str(png)]
                            mapping = []
                            artwork = ["-c:v", "mjpeg", "-disposition:v:0", "attached_pic"]
                elif cover:
                    art_codec = "copy" if cover_extension == "mp3" and cover["codec_name"] in ("mjpeg", "png") else "mjpeg"
                    artwork = ["-map", f"0:{cover['index']}", "-c:v", art_codec, "-disposition:v:0", "attached_pic"]
                try:
                    run([*base, *inputs, *mapping, *artwork, *output])
                except ValueError as error:
                    if inputs:
                        run([*base, *audio_map, *output])
                    elif self.kind == AUDIO_FLAC and model.get("bit_depth") == "s24" and "Invalid sample format 's24'" in str(error):
                        from native_media import FlacSampleFormatFailure

                        raise FlacSampleFormatFailure(str(error)) from error
                    else:
                        raise
            if tag_writer:
                tagged = child_process.run([*tag_writer, "merge", str(dst)],
                                        input=json.dumps({"Track": str(track)}).encode(),
                                        capture_output=True, timeout=300)
                if tagged.returncode:
                    raise ValueError(tagged.stderr.decode(errors="replace")[-1400:] or "FLAC track tagging failed")
            if model.get("preserve_artwork"):
                preserve_source_artwork(src,Path(name).suffix,dst,ext)
        return Path(name).stem+"."+ext


IMAGE_TRANSFORMS = {IMAGE_CONVERT, ROTATE, FLIP, RESIZE, CROP}


def update_image_variables(stream, variables, name):
    width, height = stream["width"], stream["height"]
    extension = Path(name).suffix.lstrip(".").upper()
    variables.update({"image.width":width, "image.height":height,
                      "image.is_portrait":height > width, "image.is_landscape":width > height})
    if extension:
        variables["image.format"] = extension
    else:
        variables.pop("image.format",None)
    from file_properties import ACCESS
    store = variables.get(ACCESS)
    if store:
        detected = stream.get("codec_name", "").lower()
        aliases = {"mjpeg":"jpeg","jpg":"jpeg","jpe":"jpeg","targa":"tga","hevc":"heic"}
        kind = aliases.get(detected, detected)
        if kind not in {"bmp","jpeg","png","gif","tiff","webp","pbm","tga","heic"}:
            kind = aliases.get(extension.lower(), extension.lower())
        if kind:
            store("set-output-mime",None,"image/"+kind)
    taken = stream.get("date_taken")
    if taken:
        year = int(taken[:4])
        variables.update({"image.date_taken":taken, "image.date_year":year, "image.date_month":year})
    else:
        variables.pop("image.date_taken",None)



def read_audio_tags(path,name):
    dotnet,helper = audio_helper()
    with tempfile.TemporaryDirectory() as tmp:
        view = Path(tmp)/("track"+Path(name).suffix)
        view.symlink_to(Path(path).resolve())
        return {elements.setting_name(key): value
                for key, value in json.loads(run([dotnet,str(helper),"read",str(view)]).stdout).items()}


def helper_fields(fields):
    """Name tag fields the way the audio tagger helper reads them."""
    return {"".join(part.capitalize() for part in key.split("_")): value for key, value in fields.items()}


def draftboard_audio_cover(ffmpeg_input, index, directory):
    jpeg, png = directory / "cover.jpg", directory / "cover.png"
    try:
        run([*ffmpeg_input, "-map", f"0:{index}", "-an", "-frames:v", "1", "-f", "image2", str(jpeg)])
        dotnet, helper = image_helper()
        if helper.is_file() and (Path(dotnet).is_file() or shutil.which(dotnet)):
            run([dotnet, str(helper), str(jpeg), str(png), "100", "png"])
        else:
            run([ffmpeg_input[0], "-v", "error", *INPUT_OPTIONS, "-i", str(jpeg), "-frames:v", "1", str(png)])
    except ValueError:
        return None
    return png if png.is_file() and png.stat().st_size else None


def draftboard_audio_metadata(data, stream, variables):
    tags = {key.casefold(): value for key, value in data["format"].get("tags", {}).items()}
    tags.update({key.casefold(): value for key, value in stream.get("tags", {}).items()})
    metadata = {key.upper(): tags[key] for key in ("title", "artist", "album", "genre") if tags.get(key)}
    if (year := variables.get("audio.year", 0)) > 1900:
        date_value = variables.get("audio.date")
        date = datetime.fromisoformat(date_value) if date_value else datetime(year, 1, 1)
        metadata["DATE"] = year if (date.month, date.day) == (1, 1) else f"{year}-{date.month}-{date.day}"
    if track := variables.get("audio.track"):
        metadata["TRACK"] = track
    return metadata


def flac_metadata(data, stream, source_name):
    tags = {key.casefold(): value for key, value in data["format"].get("tags", {}).items()}
    tags.update({key.casefold(): value for key, value in stream.get("tags", {}).items()})
    folder = Path(str(source_name).replace(chr(92), "/")).parent
    artist = tags.get("artist") or tags.get("album_artist") or folder.parent.name
    album = tags.get("album") or folder.name
    track = positive_tag_number(str(tags.get("track", "")).partition("/")[0])
    fields = (("TITLE", tags.get("title")), ("ARTIST", artist), ("ALBUM", album), ("TRACK", track))
    return {field: value for field, value in fields if value}


def preserve_source_artwork(source, source_extension, target, target_extension):
    dotnet,helper = audio_helper()
    with tempfile.TemporaryDirectory(prefix="audio-cover-",dir=Path(target).parent) as directory:
        temp = Path(directory)
        view = temp/("source"+source_extension)
        if os.name=="nt":
            shutil.copyfile(source,view)
        else:
            view.symlink_to(Path(source).resolve())
        cover = temp/"cover"
        kind = run([dotnet,str(helper),"extract-cover",str(view),str(cover)]).stdout.decode().strip()
        if kind not in ("png","jpg"):
            return
        typed_cover = cover.with_suffix("."+kind)
        cover.rename(typed_cover)
        encoded = temp/("result."+target_extension)
        os.replace(target,encoded)
        run([dotnet,str(helper),"embed-cover",str(encoded),str(typed_cover)])
        os.replace(encoded,target)


def online_album_art(variables,picture):
    artist = variables.get("audio.album_artist") or variables.get("album.artist")
    album = variables.get("audio.album")
    if not artist or not album:
        return False
    endpoint = ("https://www.theaudiodb.com/api/v1/json/123/searchalbum.php?s="
                +quote(str(artist),safe="")+"&a="+quote(str(album),safe=""))
    with urlopen(endpoint,timeout=30) as reply:
        albums = json.load(reply).get("album")
    if not isinstance(albums,list) or not albums or not isinstance(albums[0],dict):
        return False
    url = albums[0].get("strAlbumThumb")
    if not isinstance(url,str) or not url.strip() or url.endswith("null"):
        return False
    if urlsplit(url).scheme not in ("http","https"):
        return False
    try:
        with urlopen(url,timeout=60) as reply, picture.open("wb") as out:
            save(reply,out,limit=64*2**20)
    except InterruptedError:
        raise
    except (OSError,ValueError):
        return False
    return picture.stat().st_size>0


def prepare_album_art(path,name,source,model,variables):
    import native_files as files
    from native_variables import expand
    dotnet,helper = audio_helper()
    staging = tempfile.TemporaryDirectory(prefix="noctiflux-album-")
    stack = ExitStack()
    keep = False
    try:
        work = Path(staging.name)/("track"+Path(name).suffix)
        shutil.copyfile(path,work)
        dest = None
        existing = False
        if model.get("save_mode"):
            logical = expand(model.get("destination_path") or "",variables) if model["save_mode"]=="custom" else ""
            if not logical.strip():
                if not source:
                    raise ValueError("Source-folder artwork requires library provenance")
                logical = str(Path(source["root"])/Path(source["relative"]).parent)
            base,parts = files.mapping(logical)
            root = stack.enter_context(files.directory_fd(base))
            dest = files.descend(root,parts,stack,create=True)[-1]
            stem = expand(model.get("destination_file") or "",variables).strip() or "cover"
            if not files.leaf(stem):
                raise ValueError("Expected an artwork filename")
            if stem.find(".")>0:
                stem = stem.split(".",1)[0]
            filename = stem+".jpg"
            for ext in (".jpeg",".jpe",".jpg"):
                try:
                    with files.checked_file(dest,stem+ext):
                        filename,existing = stem+ext,True
                        break
                except FileNotFoundError:
                    continue

        def save(picture):
            tmp = files.fresh()
            writer = os.open(tmp,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600,dir_fd=dest)
            try:
                with os.fdopen(writer,"wb") as out, picture.open("rb") as reader:
                    shutil.copyfileobj(reader,out)
                    out.flush()
                    os.fsync(out.fileno())
                os.replace(tmp,filename,src_dir_fd=dest,dst_dir_fd=dest)
            finally:
                try:
                    os.unlink(tmp,dir_fd=dest)
                except FileNotFoundError:
                    pass

        if run([dotnet,str(helper),"has-cover",str(work)]).stdout.strip()==b"yes":
            if dest is not None:
                extracted = Path(staging.name)/"embedded"
                ext = run([dotnet,str(helper),"extract-cover",str(work),str(extracted)]).stdout.strip()
                if ext == b"png":
                    jpeg = extracted.with_suffix(".jpg")
                    ConvertOperation(IMAGE_CONVERT,{"format":"Jpeg","quality":75}).run(extracted,jpeg,"embedded.png")
                    save(jpeg)
                elif ext == b"jpg":
                    save(extracted)
            return 1,None
        if existing:
            picture = Path(staging.name)/filename
            with files.checked_file(dest,filename) as reader, picture.open("wb") as out:
                shutil.copyfileobj(reader,out)
        else:
            entries = {n.lower():n for n in source["siblings"]} if source else {}
            chosen = next((entries[stem+ext] for stem in ("cover","folder","albumart","front")
                           for ext in (".jpg",".jpeg",".jpe",".png",".webp") if stem+ext in entries),None)
            if chosen is None:
                picture = Path(staging.name)/(filename if dest is not None else "cover.jpg")
                if not online_album_art(variables,picture):
                    return 2,None
            else:
                local,prefix = files.mapping(source["root"])
                parts = files.relative_parts(source["relative"])
                base = stack.enter_context(files.directory_fd(local))
                root = files.descend(base,prefix,stack)[-1]
                folders = files.descend(root,parts[:-1],stack)
                if [files.identity(os.fstat(fd)) for fd in folders]!=source["directories"]:
                    raise ValueError("Library directory changed since enqueue")
                picture = Path(staging.name)/chosen
                with files.checked_file(folders[-1],chosen,source["siblings"][chosen]) as reader, picture.open("wb") as out:
                    shutil.copyfileobj(reader,out)
        result = child_process.run([dotnet,str(helper),"embed-cover",str(work),str(picture)],capture_output=True,timeout=300)
        if result.returncode:
            return 2,None
        if dest is not None and not existing:
            save(picture)
        op = ConvertOperation(ALBUM_ART,{})
        op.staging,op.tagged = staging,work
        keep = True
        return 1,op
    finally:
        stack.close()
        if not keep:
            staging.cleanup()


def prepare_artwork(name,source):
    import native_files as files
    if not source:
        raise ValueError("Embed Artwork requires a library directory")
    parts = files.relative_parts(source["relative"])
    stems = [Path(name).stem.lower(),Path(parts[-1]).stem.lower()]
    candidates = [n for n in source["siblings"] if Path(n).suffix.lower() in
                  (".jpg",".jpeg",".jpe",".gif",".png",".webp")]
    def rank(candidate):
        lower = candidate.lower()
        if lower.startswith(stems[0]):
            return 0
        if lower.startswith(stems[1]):
            return 1
        if lower.startswith(("poster","cover","front")):
            return 2
        return 3
    local,prefix = files.mapping(source["root"])
    with files.directory_fd(local) as base, ExitStack() as stack:
        root = files.descend(base,prefix,stack)[-1]
        folders = files.descend(root,parts[:-1],stack)
        if [files.identity(os.fstat(fd)) for fd in folders]!=source["directories"]:
            raise ValueError("Library directory changed since enqueue")
        for candidate in sorted(candidates,key=rank):
            if rank(candidate)==3:
                break
            staging = tempfile.TemporaryDirectory(prefix="noctiflux-art-")
            keep = False
            try:
                art = Path(staging.name)/("cover"+Path(candidate).suffix.lower())
                with files.checked_file(folders[-1],candidate,source["siblings"][candidate]) as reader, art.open("wb") as out:
                    shutil.copyfileobj(reader,out)
                try:
                    info = image_info(art)
                except (OSError,ValueError):
                    continue
                if min(info["width"],info["height"])<=200:
                    continue
                if art.suffix not in (".jpeg",".jpg",".jpe"):
                    jpg = art.with_suffix(".jpg")
                    try:
                        ConvertOperation(IMAGE_CONVERT,{"format":"Jpeg","quality":75}).run(art,jpg,art.name)
                    except (OSError,ValueError,subprocess.SubprocessError):
                        return 2,None
                    art = jpg
                op = ConvertOperation(EMBED_ARTWORK,{})
                op.staging,op.artwork = staging,art
                keep = True
                return 1,op
            finally:
                if not keep:
                    staging.cleanup()
    return 2,None


def normalizer_cover(source,collect):
    import native_files as files
    if not source:
        return None
    local,prefix = files.mapping(source["root"])
    parts = files.relative_parts(source["relative"])
    folder_name = Path(source["root"])/Path(source["relative"]).parent
    with files.directory_fd(local) as base, ExitStack() as stack:
        root = files.descend(base,prefix,stack)[-1]
        folders = files.descend(root,parts[:-1],stack)
        if [files.identity(os.fstat(fd)) for fd in folders]!=source["directories"]:
            raise ValueError("Library directory changed since enqueue")
        parent = folders[-1]
        for ext in ("jpg","jpeg","png","jpe"):
            filename = "cover."+ext
            try:
                with files.checked_file(parent,filename):
                    return str(folder_name/filename)
            except FileNotFoundError:
                continue
        if collect:
            dotnet,helper = audio_helper()
            entries = {parts[-1]:source["signature"],**source["siblings"]}
            with tempfile.TemporaryDirectory() as tmp:
                for name,sig in entries.items():
                    suffix = Path(name).suffix.lower()
                    if suffix not in (".m4a",".mp3",".aac",".flac",".wav",".ogg",".mka"):
                        continue
                    staged = Path(tmp)/("track"+suffix)
                    cover = Path(tmp)/"embedded"
                    try:
                        with files.checked_file(parent,name,sig) as reader, staged.open("wb") as writer:
                            shutil.copyfileobj(reader,writer)
                        ext = run([dotnet,str(helper),"extract-cover",str(staged),str(cover)]).stdout.decode().strip()
                    except (OSError,ValueError):
                        continue
                    if ext in ("png","jpg"):
                        filename = "cover."+ext
                        with cover.open("rb") as reader:
                            try:
                                files.publish(reader,parent,filename)
                            except FileExistsError:
                                pass
                        return str(folder_name/filename)
    return None


def common_audio_tags(source):
    import native_files as files
    if not source:
        raise ValueError("Common audio tags require a library directory")
    local,prefix = files.mapping(source["root"])
    parts = files.relative_parts(source["relative"])
    entries = {parts[-1]:source["signature"],**source["siblings"]}
    audio = {name:sig for name,sig in entries.items()
             if Path(name).suffix.lower() in (".m4a",".mp3",".aac",".flac",".wav",".ogg",".mka")}
    if not audio:
        return None
    counts = {k:Counter() for k in ("album","artist","album_artist","year","genres")}
    spelling = {k:{} for k in counts}
    with files.directory_fd(local) as base, ExitStack() as stack, tempfile.TemporaryDirectory() as tmp:
        root = files.descend(base,prefix,stack)[-1]
        folders = files.descend(root,parts[:-1],stack)
        if [files.identity(os.fstat(fd)) for fd in folders]!=source["directories"]:
            raise ValueError("Library directory changed since enqueue")
        for name,sig in audio.items():
            work = Path(tmp)/("source"+Path(name).suffix)
            try:
                with files.checked_file(folders[-1],name,sig) as reader, work.open("wb") as output:
                    shutil.copyfileobj(reader,output)
                tags = read_audio_tags(work,name)
            except (ValueError,OSError):
                continue
            for key in counts:
                choices = tags[key].split(";") if key=="genres" else [tags[key]]
                for value in choices:
                    if value.strip() and (key!="year" or value!="0"):
                        folded = value.casefold()
                        spelling[key].setdefault(folded,value)
                        counts[key][folded] += 1
    result = {}
    for key,count in counts.items():
        if key=="genres":
            threshold = round(len(audio)*0.5)+1
            genres = sorted((k for k,v in count.items() if v>=threshold),key=lambda k:(-count[k],k))
            if genres:
                result[key] = ";".join(spelling[key][g] for g in genres)
        elif count:
            result[key] = spelling[key][count.most_common(1)[0][0]]
    return result


def hardware_available(value, variables, log, *, ffmpeg=None, gpu_index=None, probe_options=()):
    if not value:
        return False
    device,flag = HARDWARE_ENCODERS[value % 10]
    flags = {flag,"noamf"} if device == "amf" else {flag}
    disabled = next((v for key,v in variables.items() if str(key).lower() in flags),False)
    if disabled is True:
        return False
    if device == "vaapi" and sys.platform == "win32":
        return False
    ffmpeg = ffmpeg or os.environ.get("NOCTIFLUX_CONVERT_FFMPEG")
    if not ffmpeg:
        from native_optimize import encoder_executable

        try:
            ffmpeg = shutil.which(encoder_executable(variables))
        except ValueError as error:
            log(str(error))
            return False
    if not ffmpeg:
        log("FFmpeg tool not found.")
        return False
    codec = ("h264","hevc","av1")[value // 10]+"_"+device
    builder = variables.get("FfmpegBuilderModel")
    if gpu_index is None:
        gpu_index = builder.get("GpuIndex",1) if isinstance(builder,dict) else 1
    gpu = max(0,gpu_index-1) if type(gpu_index) is int else 0
    render_device = f"/dev/dri/renderD{128+gpu}" if gpu else variables.get("_noctiflux_vaapi_device","/dev/dri/renderD128")
    setup = []
    filters = []
    if device == "vaapi":
        setup = ["-hwaccel","vaapi","-vaapi_device",render_device]
        filters = ["-vf","format=nv12,hwupload"]
    elif device == "nvenc" and gpu:
        setup = ["-init_hw_device",f"cuda=gpu:{gpu}","-hwaccel","nvdec"]
    elif device == "qsv" and gpu:
        target = str(gpu) if sys.platform == "win32" else f"hw_any,child_device={render_device}"
        setup = ["-init_hw_device",f"qsv=gpu:{target}","-hwaccel","qsv"]
    args = [ffmpeg,"-nostdin",*setup,"-loglevel","error","-fflags","+genpts","-f","lavfi",
            "-i","color=black:s=1080x1080","-vframes","1","-an",*filters,"-c:v",codec,*probe_options,"-f","null","-"]
    for attempt in range(2 if device == "amf" else 1):
        if attempt:
            time.sleep(2)
        try:
            result = child_process.run(args,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,timeout=15)
            output = result.stdout or b""
            if result.returncode == 0 and (not output.strip() or b"va_openDriver() returns 0" in output):
                return True
        except (OSError,subprocess.TimeoutExpired):
            pass
    return False


def audio_visualization_video_args(codec, hardware, variables, ffmpeg, log):
    from native_builder import advanced_encoder_options, quality_encoder_device

    if codec not in ("h264", "h265", "h265 10BIT", "av1"):
        raise ValueError(f"Unsupported codec: {codec}")
    family = codec.split()[0]
    # The Audio to Video node uses the environment's HW_OFF switch.
    settings = {key:value for key, value in variables.items() if key != "HW_OFF"}
    settings["FFmpeg"] = ffmpeg
    requested = "" if hardware else "CPU"
    no_videotoolbox = next((value for key, value in settings.items()
                            if str(key).casefold() == "novideotoolbox"), False)
    if hardware and sys.platform == "darwin" and family != "av1" and no_videotoolbox is not True:
        requested = "Mac VideoToolbox"
    device = quality_encoder_device(family, requested, {"gpu_index":0}, settings, log, advanced=True)
    options = advanced_encoder_options(codec, device, "", {"quality":28,"speed":"fast"}, settings, 0)
    encoder = options.pop("c")
    if encoder == "-q:v":
        return [encoder, "28", "-preset:v", options["preset"]]
    flags = (("load_plugin","-load_plugin"), ("rc","-rc"), ("qp","-qp:v"), ("q","-q:v"),
             ("global_quality","-global_quality:v"), ("preset","-preset:v"), ("crf","-crf"),
             ("spatial-aq","-spatial-aq"))
    if device == "qsv":
        flags += (("profile","-profile:v:0"), ("pix_fmt","-pix_fmt"))
    else:
        flags += (("pix_fmt","-pix_fmt:v:0"), ("profile","-profile:v:0"))
    args = [encoder]
    for key, flag in flags:
        if key in options:
            args.extend([flag, options[key]])
    return args


def remove_ads(model,path,name,variables,provenance,log):
    from native_builder import comskip_breakpoints, comskip_edl
    from native_media import FIRST_VIDEO_DURATION, VIDEO_SNAPSHOT
    from native_variables import Single
    from native_optimize import encoder_executable

    if VIDEO_SNAPSHOT not in variables:
        raise ValueError("No codec information loaded, use a 'VideoFile' flow element first")
    data = comskip_edl(Path(path).resolve(),model.get("run_comskip_if_no_edl",False),provenance,variables,publish_results=True,log=log)
    if not data:
        return 2,None
    duration = Single(variables.get(FIRST_VIDEO_DURATION, variables.get("video.duration", 0)))
    previous_end = None
    segments = []
    for start, end in comskip_breakpoints(data):
        if start < -1:
            continue
        keep_from = previous_end if previous_end is not None else Single(0)
        segment_length = Single(start - keep_from)
        if segment_length >= 30:
            segments.append((keep_from, segment_length))
        previous_end = end
    if previous_end is None:
        return 2,None
    final_length = Single(duration - previous_end)
    if final_length >= 30:
        segments.append((previous_end, final_length))
    if not segments:
        return 2,None
    staging = agent_workspace.scratch(path)
    folder = Path(staging.name)
    try:
        files = []
        suffix = Path(name).suffix
        if suffix.lower() not in (".mp4",".mkv",".avi",".mov",".ts",".m4v",".webm",".mpeg",".mpg",".m2ts"):
            staging.cleanup()
            return 2,None
        ffmpeg = encoder_executable(variables)
        options = ["-map","0","-c","copy","-strict","-2"]
        for index,(start,length) in enumerate(segments):
            part = folder/f"segment-{index}{suffix}"
            run([ffmpeg,"-nostdin","-v","error",*INPUT_OPTIONS,"-i",str(path),"-y",
                 "-ss",str(start),"-t",str(length),*options,str(part)], **ffmpeg_affinity_options(variables, log))
            files.append("file "+part.name)
        listing = folder/"segments.txt"
        listing.write_text("\n".join(files)+"\n")
        output = folder/("edited"+suffix)
        run([ffmpeg,"-nostdin","-v","error","-f","concat","-safe","1","-i",str(listing),*options,str(output)],
            **ffmpeg_affinity_options(variables, log))
        operation = ConvertOperation(REMOVE_ADS,model)
        operation.staging,operation.staged_output = staging,output
        return 1,operation
    except ValueError as error:
        staging.cleanup()
        log(str(error))
        return 2,None
    except BaseException:
        staging.cleanup()
        raise


def video_stream_value_matches(expression, value, log):
    from file_properties import string_matches

    if not expression.strip():
        return True
    if not value:
        return False
    if value.lower() == "hevc" and expression.lower() in ("h265", "265", "h.265"):
        return True
    return string_matches(expression, value, log=log)


def video_stream_channels_match(expression, actual, log):
    from native_variables import NUMERIC_RANGE, UNITS, parse_invariant_number

    if not expression.strip() or expression.strip() in CHANNEL_OPERATORS:
        return True
    if bounds := NUMERIC_RANGE.fullmatch(expression):
        low, high = float(bounds[1]), float(bounds[3])
        inside = low <= actual <= high
        outside = bounds[2] == "<>"
        log(f"Info: {'NotBetween' if outside else 'Between'}: {actual:g} is"
            f"{'' if inside else ' NOT'} between {low:g} and {high:g}")
        return outside != inside

    op = next((op for op in CHANNEL_OPERATORS if expression.startswith(op)), "")
    if op:
        operand = expression[len(op):].strip()
        quantity = re.fullmatch(r"(.+?)\s*([a-z]+)", operand, re.IGNORECASE)
        if quantity and quantity[2].lower() in UNITS:
            operand = quantity[1]
            unit = UNITS[quantity[2].lower()]
        else:
            unit = 1
        try:
            wanted = parse_invariant_number(operand) * unit
        except ValueError:
            bad = expression[len(op):].strip()
            raise ValueError(f"The input string '{bad}' was not in a correct format.") from None
        label, relation, compare = CHANNEL_OPERATORS[op]
    else:
        try:
            wanted = parse_invariant_number(expression)
        except ValueError:
            return False
        _, relation, compare = CHANNEL_OPERATORS["=="]
        label = "NumberEquals"
    matched = compare(actual, wanted)
    negative = matched if op == "!=" else not matched
    tolerance = " with tolerance 0.01" if relation == "equal to" else ""
    log(f"Info: {label}: {actual:g} is{' NOT' if negative else ''} {relation} {wanted:g}{tolerance}")
    return matched


def video_stream_language_matches(expression, language, variables, log):
    from file_properties import string_matches
    from native_builder import title_language_fields
    from native_variables import expand

    negate = expression.startswith("!")
    term = expression[1:] if negate else expression
    if re.fullmatch(r"/[a-zA-Z-]+(?:\|[a-zA-Z-]+)*/", term):
        matched = any(video_stream_language_matches(item, language, variables, log)
                      for item in term[1:-1].split("|"))
        return matched != negate
    term = expand(term.replace("{orig}", "{OriginalLanguage}"), variables)
    original = variables.get("OriginalLanguage")
    if isinstance(original, str) and original.strip():
        term = re.sub("OriginalLanguage", lambda _: original, term, flags=re.IGNORECASE)
        term = term.replace("original", original).replace("orig", original)
    if term.casefold() == language.casefold():
        return not negate
    if re.fullmatch(r"[a-zA-Z][a-zA-Z(){}-]*", term):
        term = "=" + term
    english, iso1, iso2 = title_language_fields(language)
    matches = [(label, value) for label, value in (("ISO-1", iso1), ("ISO-2", iso2), ("English", english))
               if term.strip() and value and string_matches(term, value, log=log)]
    for label, value in matches:
        log(f"Info: Language {label} match found: '{value}' vs '{term}'")
    if not matches:
        log(f"Info: Language does not match: '{language}' vs '{term}'")
    return bool(matches) != negate


def video_stream_matches(stream_type, stream, model, variables, log):
    title = stream.get("Title") or ""
    codec = stream.get("Codec") or ""
    if not video_stream_value_matches(model["title"], title, log):
        log("Info: Title does not match: " + title)
        return False
    if stream_type == "Video" and model["codec"].strip() and (tag := stream.get("CodecTag")):
        if tag.strip() and video_stream_value_matches(model["codec"], tag, log):
            log("Info: Codec Tag does not match: " + tag)
            return True
    if not video_stream_value_matches(model["codec"], codec, log):
        log("Info: Codec does not match: " + codec)
        return False
    if stream_type == "Video":
        return True
    language = stream.get("Language") or ""
    if model["language"] and not video_stream_language_matches(model["language"], language, variables, log):
        return False
    if stream_type == "Audio":
        channels = round(float(stream.get("Channels") or 0), 1)
        if not video_stream_channels_match(model["channels"], channels, log):
            log(f"Info: Channels does not match: {channels:g} vs {model['channels']}")
            return False
    default = bool(stream.get("Default"))
    if model["default"] and default != (model["default"] == "Default"):
        log(f"Info: Defaults does not match: {default} vs {model['default'] == 'Default'}")
        return False
    if stream_type == "Subtitle":
        forced = bool(stream.get("Forced"))
        if model["forced"] and forced != (model["forced"] == "Forced"):
            log(f"Info: Forced does not match: {forced} vs {model['forced']}")
            return False
    else:
        parts = [str(stream.get("Index", 0)), language, codec, title,
                 f"{channels:.1f}" if channels else "", "Default" if default else ""]
        log("Info: Matching audio found: " + " / ".join(part for part in parts if part))
    return True


def video_has_stream(path, model, variables, log):
    from native_builder import STATE
    from native_builder_model import active_source_tracks
    from native_media import cached_video_info
    from native_variables import expand

    info = cached_video_info(Path(path), variables, log)
    if info is None:
        log("Error: Failed to retrieve video info")
        raise ValueError("Failed to retrieve video info")
    stream_type = model.get("stream")
    builder_model = variables.get("FfmpegBuilderModel")
    plan = variables.get(STATE)
    has_model = isinstance(builder_model, dict) or bool(plan and "script_source_info" in plan)
    log("Info: FFmpeg Model found and will be used." if has_model
        else "Info: FFmpeg Model not found, using VideoInfo.")
    if model.get("check_deleted"):
        log("Info: Checking deleted, ignoring FFmpeg model")
        has_model = False
    filters = {name: expand(model.get(name) or "", variables)
               for name in ("title", "codec", "language")}
    filters.update({name: model.get(name) or "" for name in ("channels", "default", "forced")})
    if filters["channels"].strip() in CHANNEL_OPERATORS:
        filters["channels"] = ""
    log(f"Info: Title to match: {filters['title']}")
    log(f"Info: Codec to match: {filters['codec']}")
    log(f"Info: Lang to match: {filters['language']}")
    if stream_type == "audio":
        log(f"Info: Channels to match: {filters['channels']}")
        log(f"Info: Default to match: {filters['default']}")

    tracks = ()
    if stream_type in ("Video", "Audio", "Subtitle"):
        key = stream_type + "Streams"
        if not has_model:
            tracks = info.get("video_info.details", {}).get(key, ())
        elif isinstance(builder_model, dict):
            tracks = (entry["Stream"] for entry in builder_model.get(key, ())
                      if not entry.get("Deleted") and entry.get("Stream") is not None)
        else:
            tracks = active_source_tracks(plan, stream_type.lower())
    matched = any(video_stream_matches(stream_type, track, filters, variables, log) for track in tracks)
    log(f"Info: Found stream: {matched}")
    if model.get("invert"):
        log("Info: Invert result")
        matched = not matched
    return 1 if matched else 2


def video_error_decoder(path, ffmpeg, track, variables, log):
    if not track.get("Codec"):
        return ()
    disabled = {key.casefold() for key, value in variables.items() if isinstance(key, str) and value is True}
    pixel_format = track.get("PixelFormat")
    candidates = (
        ("novideotoolbox", "auto", None, sys.platform == "darwin"),
        ("nonvidia", "cuda", "#FORMAT#", True),
        ("nonvidia", "cuda", "cuda", True),
        ("nonvidia", "cuda", None, True),
        ("noqsv", "qsv", "qsv", True),
        ("noqsv", "qsv", "#FORMAT#", True),
        ("noqsv", "qsv", None, True),
        ("novaapi", "vaapi", None, True),
        ("novaapi", "vaapi", "vaapi", True),
        ("novulkan", "vulkan", "vulkan", True),
        ("nodxva2", "dxva2", None, sys.platform == "win32"),
        ("nod3d11va", "d3d11va", None, sys.platform == "win32"),
        ("noopencl", "opencl", None, True),
    )
    tried = set()
    for flag, device, output_format, available in candidates:
        if not available or flag in disabled:
            continue
        if output_format == "#FORMAT#" and not pixel_format:
            log(f"Info: No pixel format detected skipping check for: -hwaccel {device} -hwaccel_output_format #FORMAT#")
            continue
        options = ("-hwaccel", device)
        if output_format:
            options += ("-hwaccel_output_format", pixel_format if output_format == "#FORMAT#" else output_format)
        if options in tried:
            continue
        tried.add(options)
        if device == "vaapi":
            log("Info: VAAPI detected adjusting parameters for testing")
        display = " ".join(options)
        command = [ffmpeg, "-y", *options, "-i", str(path), "-frames:v", "1", "-f", "null", "-"]
        try:
            checked = ffmpeg_with_progress(command, timeout=10)
        except subprocess.TimeoutExpired as error:
            log(f"Info: FFmpeg hardware decoding test exit code:  , {display}")
            log("Info: Test timed out")
            if b"frame=" in (error.stdout or b"") or b"frame=" in (error.stderr or b""):
                log(f"Info: Sort of supported hardware decoding detected via frame=: {display}")
            continue
        except OSError:
            continue
        if checked.returncode == 0:
            log(f"Info: Supported hardware decoding detected: {display}")
            return options
        log(f"Info: FFmpeg hardware decoding test exit code: {checked.returncode} , {display}")
    log("Info: No hardware decoding available")
    return ()


def video_has_errors(path, model, variables, log):
    from native_media import cached_video_info
    from native_optimize import encoder_executable

    path = Path(path)
    ffmpeg = os.environ.get("NOCTIFLUX_CONVERT_FFMPEG")
    if not ffmpeg:
        ffmpeg = shutil.which(encoder_executable(variables))
        if not ffmpeg:
            raise ValueError("FFmpeg variable not found.")
    info = cached_video_info(path, variables, log)
    if not Path(ffmpeg).is_file() or not path.is_file():
        return 1
    if info is None:
        raise ValueError("Object reference not set to an instance of an object.")
    decoder = ()
    if model.get("hardware_decoding", False):
        streams = info.get("video_info.details", {}).get("VideoStreams", ())
        track = next((stream for stream in streams if not stream.get("IsImage")), {})
        decoder = video_error_decoder(path, ffmpeg, track, variables, log)
    args = [ffmpeg, "-v", "error", *decoder, "-i", str(path), "-f", "null", "-"]
    display = "Executing: " + " ".join(f'"{arg}"' if arg.find(" ") > 0 else arg for arg in args)
    separator = "-" * len(display)
    for line in (separator, display, separator):
        log("Info: " + line)
    result = ffmpeg_with_progress(args, timeout=None, cancelled=child_process.is_cancelled, error_tail=65536)
    diagnostic = result.stderr.decode("utf-8", errors="replace")
    if "error" in diagnostic.lower():
        log("Info: Errors detected in file")
        log("Warning: " + diagnostic)
        return 1
    log("Info: No errors detected")
    if diagnostic.strip():
        log("Info: " + diagnostic)
    return 2


def prepare(kind,model,path,name,variables,*,original=None,original_name=None,provenance=None,
            archive_metadata=None,log=lambda message: None):
    kind = native_book.LEGACY_COMIC_TYPES.get(kind, kind)
    validate(kind,model)
    if kind == REMOVE_ADS:
        return remove_ads(model,path,name,variables,provenance,log)
    if kind == AUDIO_TO_VIDEO:
        from native_optimize import encoder_executable

        operation = ConvertOperation(kind,model)
        operation.variables = variables
        operation.log = log
        operation.ffmpeg = encoder_executable(variables)
        operation.video_options = audio_visualization_video_args(
            model.get("codec") or "", model.get("hardware_encoding"), variables, operation.ffmpeg, log)
        return 1, operation
    if kind in DISABLE_HARDWARE:
        variables[DISABLE_HARDWARE[kind][0]] = True
        return 1,None
    if kind == HARDWARE_CHECK:
        value = model.get("encoder",0)
        return (1 if hardware_available(value, variables, log) else 2), None
    if kind == VIDEO_ERRORS:
        return video_has_errors(path, model, variables, log), None
    if kind in IMAGE_TRANSFORMS:
        info = image_info(path)
        update_image_variables(info,variables,name)
        model = dict(model)
        chosen_format = variables.pop("SetImageFormat",None)
        if chosen_format is not None:
            model["format"] = str(chosen_format)
        quality = variables.pop("SetImageQuality",None)
        if quality is not None:
            try:
                model["quality"] = int(str(quality))
            except ValueError:
                pass
        validate(kind,model)
        if kind in (IMAGE_CONVERT, RESIZE) and (converter := variables.get(DRAFTBOARD_IMAGE_CONVERTER)):
            model["imagemagick_path"] = converter
    if kind == ALBUM_ART:
        return prepare_album_art(path,name,provenance,model,variables)
    if kind == EMBED_ARTWORK:
        return prepare_artwork(name,provenance)
    if kind == TAG_NORMALIZER:
        values = read_audio_tags(path,name)
        if model.get("use_common"):
            common = common_audio_tags(provenance)
            if common is None:
                return 2,None
            values.update(common)
        elif model.get("use_library_file") and original is not None and (original!=path or original_name!=name):
            library = read_audio_tags(original,original_name or name)
            for key in ("album","artist","album_artist","year","genres"):
                value = library[key]
                if value.strip() and (key!="year" or value!="0"):
                    values[key] = value
        exact_aliases = {"pink": "P!nk", "p j harvey": "PJ Harvey"}
        aliases = {"blink182":"blink-182","rem":"R.E.M.",
                   "acdc":"AC/DC","thomasrhett":"Thomas Rhett","cure":"The Cure","avrillavigne":"Avril Lavigne",
                   "cranberries":"The Cranberries","offspring":"The Offspring","rebamcentire":"Reba McEntire",
                   "smashingpumpkins":"The Smashing Pumpkins"}
        fields = {}
        keep = model.get("tags_to_keep")
        for key in KEEP_TAGS if keep is None else ["year" if k=="Year" else k for k in keep]:
            if key=="cover_art":
                cover = normalizer_cover(provenance,model.get("use_common"))
                if cover:
                    fields[key] = cover
                continue
            value = values[key]
            if not value.strip():
                continue
            if key in ("album","artist","album_artist"):
                value = re.sub(r"[.\-_()/\\\[\]{}]*proper[.\-_()/\\\[\]{}]+|[.\-_()/\\\[\]{}]+proper[.\-_()/\\\[\]{}]*",
                               " ",value,flags=re.I)
                value = " ".join(value.split())
            if key in ("artist","album_artist"):
                name_key = value.lower()
                if name_key in exact_aliases:
                    value = exact_aliases[name_key]
                else:
                    lookup = re.sub(r"[,. /\\‐-]","",name_key.replace("the ",""))
                    value = aliases.get(lookup, value)
            if key=="album":
                value = re.sub(r"\b[ivxlcdm]+\b",lambda m:m[0].upper(),value,flags=re.I)
            if key in ("year","track","disc") and not (value.isascii() and value.isdigit() and 0<int(value)<=4294967295):
                continue
            fields[key] = value
        if not fields:
            return 2,None
        operation = ConvertOperation(AUDIO_TAGGER,fields)
        operation.normalized_variables = variables
        return 1,operation
    if kind == AUDIO_TAGGER:
        from native_variables import expand
        fields = {}
        for key,value in model.items():
            if key=="genres":
                expanded = (expand(g or "",variables) for g in (value or []))
                value = ";".join(genre for genre in expanded if genre.strip())
            else:
                value = expand(value or "",variables)
            if not value.strip():
                continue
            if key in ("track","disc"):
                try:
                    number = int(value)
                except ValueError:
                    continue
                if not 0 < number <= 2147483647:
                    continue
                value = str(number)
            fields[key] = value
        if not fields:
            return 2,None
        op = ConvertOperation(kind,fields)
        url = fields.get("cover_art","")
        if url.lower().startswith("http"):
            staging = tempfile.TemporaryDirectory(prefix="noctiflux-tag-cover-")
            try:
                parsed = urlsplit(url)
                if parsed.scheme not in ("http","https") or not parsed.hostname:
                    raise ValueError("Invalid cover URL")
                leaf = Path(parsed.path).name
                target = Path(staging.name)/(leaf if leaf not in ("",".","..") else "cover")
                with urlopen(url,timeout=60) as reply, target.open("wb") as out:
                    save(reply,out,limit=64*2**20)
                op.model["cover_art"] = str(target)
                op.downloaded_art = staging
            except InterruptedError:
                staging.cleanup()
                raise
            except (ValueError,OSError,HTTPException) as error:
                log(f"Warning: Could not download the cover: {error}")
                staging.cleanup()
                op.model.pop("cover_art")
                if not op.model:
                    return 2,None
        return 1,op
    if kind in (*AUDIO_PREDICATES, AUDIO_FILE, AUDIO_NORMALIZE):
        data, codec, bitrate, stream, duration = audio_state(path, variables)
        if kind == AUDIO_NORMALIZE:
            source_codec = stream["codec_name"]
            codec_name = {"mp3":"libmp3lame","vorbis":"libvorbis","opus":"libopus"}.get(source_codec,source_codec)
            ffmpeg = shutil.which("ffmpeg")
            if not ffmpeg:
                raise ValueError("FFmpeg is required to normalize audio")
            target = normalization_target({**model,"normalize_mode":"custom"})
            measured = measured_normalization(ffmpeg,path,target)
            if not measured:
                return 1,None
            mux = AUDIO_CONTAINERS.get(Path(name).suffix[1:].lower())
            if not mux:
                raise ValueError("Unsupported normalization output container")
            return 1,ConvertOperation(kind,{"ffmpeg":encoder(codec_name),"encoder":codec_name,"filter":measured,
                                            "frequency":int(stream.get("sample_rate") or 48000),"mux":mux})
        if kind == AUDIO_CODEC:
            from file_properties import string_matches
            from native_variables import expand
            value = expand(model.get("codec") or "",variables)
            if not value.strip():
                log("Warning: Codec match is not set")
                return 2,None
            matched = string_matches(codec,value)
            log("Info: Codec is "+("" if matched else "not ")+"a match")
            return (1 if matched else 2),None
        if kind == AUDIO_RATE:
            compare = RATE_COMPARISONS.get(model.get("match"))
            rate = bitrate
            target = (model.get("bitrate_kilobytes",0)*1000 + 2**31) % 2**32 - 2**31
            method = model.get("match") or ""
            log(f"Info: Audio Bitrate: {rate}")
            log(f"Info: Match Bitrate: {target}")
            log(f"Info: Match: {method}")
            matched = compare and compare(rate,target)
            outcome = "matches" if matched else "does not match"
            log(f"Info: Bitrate {outcome} expected: {rate} {method} {target}")
            return (1 if matched else 2),None
        if kind == AUDIO_DURATION:
            from native_media import VideoTimeSpan
            original = variables.get("audio.original_duration")
            if type(original) is not int:
                raise ValueError("Original duration for the audio file not set")
            tolerance = duration_tolerance(model.get("allowed_difference","00:00:00"))
            difference = abs(original-duration)
            log("Info: Using duration from audio information.")
            for label,seconds in (("Original Duration",original),("Final Duration",duration),
                                  ("Allowed Difference",tolerance),("Difference",difference)):
                log(f"Info: {label}: {VideoTimeSpan(seconds)}")
            matched = difference<=tolerance
            log("Info: Time difference is "+("within" if matched else "greater than")+" the allowed difference")
            return (1 if matched else 2),None
    if kind == VIDEO_HAS_STREAM:
        return video_has_stream(path, model, variables, log), None
    if kind==native_audiobook.FOLDER:
        if (provenance or {}).get("input_type") != "folder":
            raise ValueError("Input Folder requires a folder library")
        return 1,None
    if kind==native_audiobook.BOOK:
        from native_files import SelectWorkingFile
        port,working=native_audiobook.process(original or path,model,variables,provenance)
        return port,SelectWorkingFile(str(working),False,False) if working else None
    if kind==native_book.SEVEN_ZIP:
        native_book.create_seven_zip(path,name,model,variables,provenance)
        return 1,None
    if kind==native_book.ZIP:
        if model.get("set_working_file"):
            operation = ConvertOperation(kind,model)
            operation.variables = variables
            operation.provenance = provenance
            operation.archive_metadata = archive_metadata
            return 1,operation
        native_book.create_zip(path,name,model,variables,provenance,original_metadata=archive_metadata)
        return 1,None
    if kind==native_book.UNPACK:
        from native_variables import expand
        from native_files import directory_fd, mapping, descend, checked_file
        from native_media import NativeMediaFailure
        selected=expand(model.get("file") or "",variables)
        destination=expand(model.get("destination_path") or "",variables)
        if not selected or selected in (str(path),variables.get("file.path")):
            native_book.extract_comic(path,name,destination,archive_files=True)
        else:
            root,parts=mapping(selected.replace(chr(92),"/"))
            if not parts:
                raise ValueError("Expected an archive file")
            with ExitStack() as stack, agent_workspace.scratch(path) as directory:
                base=stack.enter_context(directory_fd(root))
                try:
                    parent=descend(base,parts[:-1],stack)[-1]
                    source=stack.enter_context(checked_file(parent,parts[-1]))
                except FileNotFoundError as error:
                    raise NativeMediaFailure("File does not exist: " + selected) from error
                snapshot=Path(directory)/"archive"
                with snapshot.open("wb") as writer:
                    shutil.copyfileobj(source,writer)
                native_book.extract_comic(snapshot,parts[-1],destination,archive_files=True)
        return 1,None
    if kind==native_book.EXTRACTOR:
        from native_variables import expand
        image_tools = native_book.comic_image_tools(variables) if Path(name).suffix.lower()==".pdf" else None
        destination = expand(model.get("destination_path") or "", variables)
        variables[native_book.EXTRACTED_COMIC_METADATA] = native_book.extract_comic(
            path, name, destination, image_tools=image_tools)
        return 1,None
    if kind==native_book.COMIC_INFO:
        source_name = variables.get("file.original.path") or variables.get("file.original.relative_name") or name
        port, xml, output = native_book.comic_info_plan(path,source_name,name,model,log)
        if xml is None and output == name:
            return port,None
        operation = ConvertOperation(kind,{"xml":xml,"output_name":output})
        operation.log = log
        return port,operation
    if kind==native_book.BOOK_FILE:
        if Path(name).suffix.lower().lstrip(".") not in native_book.EBOOK_FORMATS|native_book.COMIC_FORMATS:
            raise ValueError("Unsupported input book format")
    elif kind==native_book.EXTENSION:
        extension=Path(name).suffix.lower().lstrip(".")
        return (1 if extension in [s.lower() for s in model["extensions"]] else 2),None
    elif kind in (native_book.EBOOK,native_book.COMIC):
        if kind == native_book.COMIC:
            from file_properties import ACCESS
            if store := variables.get(ACCESS):
                native_book.record_comic_statistics(path, name, store)
            target = model["format"].lower()
            flatten = model.get("ensure_top_directory", False) and target!="pdf"
            if Path(name).suffix.lower() == "." + target and not model.get("codec", "").strip() and not flatten:
                return 2,None
            operation = ConvertOperation(kind,model)
            operation.log = log
            if model.get("codec") or target=="pdf" or Path(name).suffix.lower()==".pdf":
                operation.comic_image_tools = native_book.comic_image_tools(variables)
            return 1,operation
        return 1,ConvertOperation(kind,model)
    elif kind == PHOTO_DATE:
        from native_variables import expand
        expression = (model.get("date") or "").strip()
        token = re.fullmatch(r"\{\s*([^}]*)\s*\}",expression)
        value = variables.get(token[1]) if token else expand(expression,variables)
        if type(value) is int:
            try:
                stamp = datetime.fromtimestamp(value,timezone.utc).strftime("%Y:%m:%d %H:%M:%S")
            except (ValueError,OverflowError,OSError) as exc:
                raise ValueError("Photo date is outside the supported range") from exc
        else:
            dotnet,helper = image_helper()
            parsed = child_process.run([dotnet,str(helper),"parse-photo-date",str(value or "")],
                                    capture_output=True,timeout=60)
            if parsed.returncode or not parsed.stdout.strip():
                raise ValueError("The provided date string could not be parsed into a valid DateTime.")
            stamp = parsed.stdout.decode().strip()
        return 1,ConvertOperation(kind,{"timestamp":stamp})
    elif kind == IMAGE_VIDEO:
        return 1,ConvertOperation(kind,model)
    elif kind == CROP:
        magick = imagemagick()
        if not magick:
            return 2,None
        requested = model.get("format") or ""
        extension = IMAGE[requested][0] if requested in IMAGE else Path(name).suffix.lstrip(".")
        if not extension.isascii() or not extension.isalnum():
            return 2,None
        staging = tempfile.TemporaryDirectory(prefix="noctiflux-crop-")
        output = Path(staging.name)/("trimmed."+extension.lower())
        threshold = model.get("threshold",0)
        args = [magick,str(Path(path).resolve())]
        if threshold > 0:
            args.extend(["-fuzz",f"{threshold}%"])
        args.append("-trim")
        if output.suffix in (".jpg",".jpe",".webp"):
            args.extend(["-quality",str(model.get("quality",0))])
        try:
            result = child_process.run([*args,str(output)],capture_output=True,timeout=300)
            if result.returncode or not output.is_file():
                staging.cleanup()
                return 2,None
            image_info(output)
        except (OSError,ValueError,subprocess.SubprocessError):
            staging.cleanup()
            return 2,None
        operation = ConvertOperation(kind,model)
        operation.staging = staging
        operation.staged_output = output
        return 1,operation
    elif kind == RESIZE:
        source = info
        dimensions = []
        for axis in ("width","height"):
            override = variables.get("SetImageResize"+axis)
            spec = model.get(axis,{})
            value = spec.get("Value",0)
            if spec.get("Percentage"):
                value = int(source[axis.lower()] * value / 100)
            try:
                override = int(override or 0)
            except (ValueError,TypeError):
                override = 0
            dimensions.append(override if override > 0 else value)
        if min(dimensions) < 0 or max(dimensions) == 0:
            raise ValueError("Resize requires at least one positive dimension")
        mode = model.get("mode",0)
        override = variables.get("SetImageResize",variables.get("SetImageResizeMode"))
        if override is not None:
            mode = {"contain":2,"stretch":3,"cover":3,"fit":4,"pad":4}.get(str(override).lower(),1)
        return 1,ConvertOperation(kind,{**model,"dimensions":(*dimensions,mode)})
    elif kind in (FLIP,ROTATE):
        return 1,ConvertOperation(kind,model)
    elif kind==IS_IMAGE:
        return (1 if is_image(model,path,variables) else 2),None
    elif kind in (LANDSCAPE,PORTRAIT,PIXELS):
        info=image_info(path)
        update_image_variables(info,variables,name)
        width,height=info["width"],info["height"]
        if kind==PIXELS:
            matched=width*height>=model.get("pixels",250000)
        else:
            matched=width>height if kind==LANDSCAPE else height>width
        return (1 if matched else 2),None
    elif kind==IMAGE_FILE:
        update_image_variables(image_info(path),variables,name)
        from file_properties import ACCESS
        if (store := variables.get(ACCESS)) and (image_format := variables.get("image.format")):
            store("record-running-total", "IMAGE_FORMAT", image_format)
    elif kind==AUDIO_FILE:
        tags = {k.lower():v for k,v in data["format"].get("tags",{}).items()}
        tags.update({k.lower():v for k,v in stream.get("tags",{}).items()})
        artist_tag = "artist" if tags.get("artist") else "album_artist"
        album_artist = "album_artist" if model.get("DiscMetadata") and tags.get("album_artist") else artist_tag
        fields = (("album","album"),("album_artist",album_artist),("artist",artist_tag),("title","title"))
        if model.get("DiscMetadata"):
            fields += (("Genre","genre"),)
        for field,key in fields:
            if tags.get(key):
                value = tags[key]
                if field=="artist" and value.endswith(", The"):
                    value = "The "+value[:-5].strip()
                variables["audio."+variable_names.snake(field)] = value
        disc, _, total = str(tags.get("disc","")).partition("/")
        variables["audio.track"] = positive_tag_number(str(tags.get("track","")).partition("/")[0])
        variables["audio.disc"] = positive_tag_number(disc, 1)
        variables["audio.total_discs"] = positive_tag_number(total or tags.get("disctotal") or tags.get("totaldiscs"), 1)
        variables["audio.duration"] = duration
        date_tag = str(tags.get("date","")).strip()
        date_value = datetime.min
        for pattern in ("%Y-%m-%d","%Y%m%d","%Y-%m","%Y"):
            try:
                date_value = datetime.strptime(date_tag,pattern)
                break
            except ValueError:
                continue
        inferred = {}
        if not all(tags.get(key) for key in ("artist","album","title")) or not variables["audio.track"]:
            logical = Path(str(original_name or name).replace(chr(92),"/")).with_name(Path(name).name)
            album = logical.parent.name
            year = re.search(r"\((\d{4})",str(logical.parent))
            if year:
                album = album.replace("("+year[1]+")","").strip()
                if date_value.year < 1900 and int(year[1]) > 0:
                    date_value = datetime(int(year[1]),1,1)
                    inferred["year"] = str(date_value.year)
            artist = logical.parent.parent.name
            for field,key,value in (("album","album",album),("artist",artist_tag,artist),("album_artist","album_artist",artist)):
                if value and not tags.get(key):
                    if field in ("artist","album_artist"):
                        inferred["album_artist"] = tags.get("artist") or artist
                    else:
                        inferred[field] = value
                    if field=="artist" and value.endswith(", The"):
                        value = "The "+value[:-5].strip()
                    if field!="album_artist" or not tags.get("artist"):
                        variables["audio."+variable_names.snake(field)] = value
            if not variables["audio.track"]:
                track_match = re.search(r"([0-9]{1,2})[-_\s.]+",logical.name)
                if track_match:
                    variables["audio.track"] = int(track_match[1])
                    inferred["track"] = track_match[1]
            if not positive_tag_number(disc):
                disc_match = re.search(r"/(?:cd|disc)\s*([0-9]+)",str(logical),re.I)
                if disc_match:
                    variables["audio.disc"] = positive_tag_number(disc_match[1], 1)
                    inferred["disc"] = str(variables["audio.disc"])
            if not tags.get("title") and logical.name.rfind(" - ")>0:
                variables["audio.title"] = logical.stem.rsplit(" - ",1)[-1]
                inferred["title"] = variables["audio.title"]
        variables["audio.date"] = date_value.isoformat()
        variables["audio.year"] = date_value.year
        genre = tags.get("genre")
        variables["audio.genres"] = [part.strip() for part in re.split("[;,]",genre) if part] if genre else None
        for field,key in (("Language","language"),("Encoder","encoder")):
            if tags.get(key):
                variables["audio."+variable_names.snake(field)] = tags[key]
        s = stream
        variables.update({"audio.codec":codec,"audio.channels":s.get("channels"),"audio.bitrate":bitrate,
                          "audio.frequency":int(s.get("sample_rate",0))})
        if (codec == "flac" and not model.get("DiscMetadata") and tags.get("artist")
                and tags.get("album") and inferred.keys() == {"album_artist"}):
            # An album-artist value derived from the performer alone leaves this source unchanged.
            return 1, None
        if inferred:
            return 1,ConvertOperation(AUDIO_FILE,inferred)
    elif kind==VARIABLE:
        actual=str(variables.get(model["variable_name"],""))
        return (1 if actual.casefold()==model["input"].casefold() else 2),None
    elif kind==AUDIO_CONVERT or kind in AUDIO_TARGETS:
        if kind==AUDIO_CONVERT:
            model = dict(model)
            selected = variables.pop("SetAudioCodec",None)
            if isinstance(selected,str) and selected.strip():
                model["codec"] = selected
                log(f"Info: Codec: {selected}")
            for name,field in (("Bitrate","bitrate"),("SampleRate","sample_rate")):
                value = variables.pop("SetAudio"+name,None)
                if not re.fullmatch(r"[+-]?[0-9]+",str(value).strip()):
                    continue
                number = int(str(value).strip())
                if -(2**31)<=number<2**31 and (field!="bitrate" or number>0):
                    model[field] = number
                    log(f"Info: {field}: {number}")
            mode = variables.pop("SetAudioNormalization",None)
            if isinstance(mode,str) and mode.lower() in ("music","voice","broadcast"):
                model["normalize_mode"] = mode.lower()
                log(f"Info: Normalize audio to {mode.lower()}")
            validate(kind,model)
            if not model.get("codec"):
                raise ValueError("Convert Audio requires a codec or SetAudioCodec workflow variable")
        default_codec = AUDIO_TARGETS.get(kind,model.get("codec","").lower())
        if kind in AUDIO_TARGETS:
            model = audio_target_model(kind,model)
        data, codec, bitrate, stream, _ = audio_state(path, variables)
        if kind == AUDIO_CONVERT and variables.get(DRAFTBOARD_AUDIO_FORMULA):
            model["audioMetadata"] = draftboard_audio_metadata(data, stream, variables)
            model["draftboardAudio"] = True
        elif kind == AUDIO_FLAC:
            tags = flac_metadata(data, stream, original_name or name)
            model["audioMetadata"] = tags
            if artist := tags.get("ARTIST"):
                variables.update({"audio.artist": artist, "audio.album_artist": artist})
            if album := tags.get("ALBUM"):
                variables["audio.album"] = album
            if title := tags.get("TITLE"):
                variables["audio.title"] = title
            if track := tags.get("TRACK"):
                variables["audio.track"] = track
            variables.update({"audio.codec": codec, "audio.bitrate": bitrate})
        if not normalization_target(model) and codec==default_codec:
            summary = f"Info: Audio file already '{default_codec}' at bitrate '{bitrate} bps"
            if model.get("skip_if_codec_matches"):
                log(summary+"', and set to skip if codec matches")
                return 2,None
            target_rate = model.get("bitrate",0)
            log(f"Info: Comparing bitrate {bitrate} is less than or equal to {target_rate*1000}")
            if bitrate<=target_rate*1024:
                divisor = 1000 if bitrate<=target_rate*1000 else 1024
                log(summary+f" ({bitrate//divisor} KBps)'")
                return 2,None
        from native_variables import expand
        extension = expand(model.get("custom_extension") or "",variables).strip()
        tool_codec = "ogg" if default_codec=="libopus" else default_codec
        override = variables.get(tool_codec.upper()+"_Codec") or variables.get(tool_codec+"_codec")
        if isinstance(override,str) and override.endswith("_codec"):
            override = override[:-6]
        if override and override!=tool_codec:
            if not isinstance(override,str) or not re.fullmatch(r"[A-Za-z0-9_]+",override):
                raise ValueError(f"Invalid {tool_codec.upper()} encoder name")
            if not extension:
                extension = {"mp3":"mp3","alac":"m4a","aac":"m4a","libopus":"ogg",
                             "libvorbis":"ogg","ogg":"ogg"}.get(override,tool_codec)
                if tool_codec=="aac" and model.get("high_efficiency") and model.get("bitrate"):
                    extension = "m4a"
            if override=="ogg":
                override = "libvorbis"
            if model["codec"].lower()=="libopus" and override=="libvorbis":
                override = "libopus"
            model = {**model,"audioEncoder":override}
        operation = ConvertOperation(kind, {**model, "sourceRate": bitrate, "outputExtension": extension})
        suffix = extension.lstrip(".")
        if kind == AUDIO_FLAC and suffix.casefold() in ("", "flac"):
            operation.temporary_suffix = "." + (suffix or "flac")
        return 1, operation
    elif kind==IMAGE_CONVERT:
        requested = model.get("format") or ""
        aliases = {"jpeg":"Jpeg","jpe":"Jpeg","jpg":"Jpeg","webp":"WebP","png":"Png",
                   "heic":"Heic","ico":"Ico","icns":"Icns"}
        resolved = requested if requested in IMAGE else aliases.get(requested.lower())
        if resolved is None or name.lower().endswith("."+requested.lower()):
            return 2,None
        return 1,ConvertOperation(kind,{**model,"format":resolved,"quality":model.get("quality",0)})
    # LibraryOutput is supported only as a terminal. The job finalizer handles
    # local delivery once the result is committed.
    return 1,None
