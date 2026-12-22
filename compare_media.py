"""Compare the observable outputs from a reference run and a Noctiflux run."""
import child_process
import argparse
import hashlib
import json
from pathlib import Path
import subprocess

from media_ops import INPUT_OPTIONS


def stream_hash(path,index,kind):
    decode=["-c:a","pcm_s32le","-f","s32le"] if kind=="audio" else ["-c:v","rawvideo","-f","rawvideo"]
    with subprocess.Popen(["ffmpeg","-nostdin","-v","error",*INPUT_OPTIONS,"-i",str(path),"-map",f"0:{index}",*decode,"pipe:1"],
                          stdout=subprocess.PIPE) as proc:
        digest=hashlib.file_digest(proc.stdout,"sha256").hexdigest()
        if proc.wait():raise ValueError("Could not decode stream for "+str(path))
    return digest


def inspect(path):
    with path.open("rb") as f:digest=hashlib.file_digest(f,"sha256").hexdigest()
    result=child_process.run(["ffprobe","-v","error",*INPUT_OPTIONS,"-show_format","-show_streams","-of","json",str(path)],
                          capture_output=True)
    record=dict(bytes=path.stat().st_size,sha256=digest)
    if result.returncode:return record
    doc=json.loads(result.stdout)
    record["format"]=doc["format"].get("format_name")
    record["streams"]=[]
    for s in doc["streams"]:
        item={k:s[k] for k in ("codec_type","codec_name","width","height","pix_fmt","sample_rate","channels","channel_layout",
                               "color_range","color_space","duration","avg_frame_rate","nb_frames") if k in s}
        item["tags"]={k:v for k,v in s.get("tags",{}).items() if k.casefold() in ("title","language")}
        item["disposition"]={k:v for k,v in s.get("disposition",{}).items() if v}
        if s["codec_type"] in ("audio","video"):
            item["decoded_sha256"]=stream_hash(path,s["index"],s["codec_type"])
        record["streams"].append(item)
    return record


def compare(left,right):
    a,b=inspect(left),inspect(right)
    media="streams" in a and "streams" in b
    return {"reference":a,"noctiflux":b,"identical_bytes":a["sha256"]==b["sha256"],
            "matching_media_observations":media and a["streams"]==b["streams"] and a["format"]==b["format"]}


if __name__=="__main__":
    p=argparse.ArgumentParser();p.add_argument("reference",type=Path);p.add_argument("noctiflux",type=Path)
    args=p.parse_args();print(json.dumps(compare(args.reference,args.noctiflux),indent=2))
