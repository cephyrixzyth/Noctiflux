"""Select subtitle codecs for the target media container."""

import re


def is_image_subtitle(codec):
    normalized = (codec or "").replace("_","").replace("-","")
    return re.search(r"dvbsub|pgs|xsub|vobsub|dvdsub|arib",normalized,re.I) is not None


def subtitle_output_codec(codec,source,destination):
    if destination == "mkv" and codec == "mov_text":
        return "srt"
    if source == destination:
        return "copy"
    image = is_image_subtitle(codec)
    if codec == "dvb_teletext":
        return None
    if destination == "mkv":
        supported = {"ass","ssa","srt","subrip","vtt","webvtt","smi","sami","rt","realtext","stl","ttml","ttml_legacy"}
        return "copy" if image or codec in supported else "srt"
    if image:
        return None
    return {"mp4":"mov_text","webm":"webvtt"}.get(destination)
