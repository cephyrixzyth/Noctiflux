import bz2
import gzip
import hashlib
import json
import shutil
import subprocess
import zipfile
import plugins
import media_ops
import subtitle_ops
from native_builder import BuilderOperation
from native_convert import ConvertOperation
from native_url import Download, InputUrlDownload
from pathlib import Path

FORMATS = {
    "Extract MP3": (["-vn", "-c:a", "libmp3lame"], "mp3", ".mp3"),
    "Convert to FLAC": (["-vn", "-c:a", "flac"], "flac", ".flac"),
    "Convert to WAV": (["-vn", "-c:a", "pcm_s16le"], "wav", ".wav"),
    "Remux to MKV": (["-map", "0", "-c", "copy"], "matroska", ".mkv"),
    "Convert to MP4": (["-c:v", "libx264", "-c:a", "aac"], "mp4", ".mp4"),
    "Video thumbnail": (["-frames:v", "1", "-c:v", "mjpeg"], "image2", ".jpg"),
}
OPS = ["Copy file", "Gzip compress", "SHA-256 manifest", "Gzip decompress",
       "Bzip2 compress", "Bzip2 decompress", "Create ZIP", "Format JSON"]
if shutil.which("ffmpeg"):
    OPS.extend(FORMATS)


OPS.extend(plugins.CATALOG)
OPS.extend(media_ops.OPS)
OPS.extend(subtitle_ops.OPS)


def apply(op, src, dst, name):
    from server_video_formula import RemuxOriginalVideo
    from native_pdf import SaveExtractedText
    from native_files import EditedScriptInput, SelectWorkingFile
    from pdf_ocr import MakeSearchable
    if isinstance(op, (BuilderOperation, ConvertOperation, RemuxOriginalVideo, Download, InputUrlDownload,
                       SelectWorkingFile, EditedScriptInput, SaveExtractedText, MakeSearchable)):
        return op.run(src,dst,name)
    if op in subtitle_ops.OPS:
        return subtitle_ops.apply(op,src,dst,name)
    if op in media_ops.OPS:
        return media_ops.apply(op,src,dst,name)
    if op in plugins.CATALOG:
        return plugins.run(op,src,dst,name)
    if op == "Copy file":
        shutil.copyfile(src, dst)
        return name
    if op in ("Gzip compress", "Bzip2 compress", "Gzip decompress", "Bzip2 decompress"):
        codec, suffix = (gzip, ".gz") if op.startswith("Gzip") else (bz2, ".bz2")
        compress = op.endswith(" compress")
        reader = src.open("rb") if compress else codec.open(src, "rb")
        with reader as a, (codec.open(dst, "wb") if compress else dst.open("wb")) as b:
            shutil.copyfileobj(a, b)
        return name + suffix if compress else name.removesuffix(suffix)
    if op == "SHA-256 manifest":
        with src.open("rb") as f:
            digest = hashlib.file_digest(f, "sha256").hexdigest()
        dst.write_text(f"{digest}  {name}\n")
        return name + ".sha256"
    if op == "Create ZIP":
        with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.write(src, arcname=Path(name).name)
        return name + ".zip"
    if op == "Format JSON":
        dst.write_text(json.dumps(json.loads(src.read_bytes()), ensure_ascii=False, indent=2) + "\n")
        return name
    if op in FORMATS:
        args, fmt, suffix = FORMATS[op]
        result = subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error",
                                 "-protocol_whitelist", "file,pipe", "-format_whitelist",
                                 "mov,mp3,wav,matroska,ogg,flac,aac,avi,mpegts", "-i", str(src),
                                 *args, "-f", fmt, "-y", str(dst)], timeout=300, capture_output=True)
        if result.returncode:
            raise ValueError(result.stderr.decode(errors="replace")[-1200:])
        return Path(name).stem + suffix
    raise ValueError(f"Unknown operation {op}")
