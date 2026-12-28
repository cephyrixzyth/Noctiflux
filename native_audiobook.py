"""Assemble a folder of audio tracks into a chaptered M4B."""
import child_process
import json
import re
import subprocess
import tempfile
from decimal import Decimal
from pathlib import Path

EXTENSIONS = {".aac", ".m4a", ".m4b", ".mp3", ".flac"}


def track_order(path):
    return tuple((1,int(part)) if part.isdigit() else (0,part.casefold())
                 for part in re.split(r"(\d+)",path.name)),path.name


def metadata_text(value):
    return re.sub(r"([\\=;#\n])",r"\\\1",str(value))


def assemble(folder, destination):
    tracks = sorted((entry for entry in Path(folder).iterdir()
                     if entry.suffix.lower() in EXTENSIONS and not entry.is_symlink() and entry.is_file()),
                    key=track_order)
    if len(tracks) < 2:
        return []
    destination = Path(destination)
    if destination.resolve() in (track.resolve() for track in tracks):
        raise ValueError("Audiobook destination overlaps an input track")
    with tempfile.TemporaryDirectory(dir=destination.parent) as directory:
        work = Path(directory)
        chapters = [";FFMETADATA1"]
        playlist = []
        elapsed = 0
        for index, track in enumerate(tracks):
            # Normalize each track before concatenation so sample-rate and codec changes work.
            pcm = work / f"{index}.wav"
            child_process.run(["ffmpeg","-nostdin","-v","error","-i",str(track),"-map","0:a:0","-vn",
                            "-ar","44100","-ac","2","-c:a","pcm_s16le",str(pcm)],check=True)
            info = json.loads(subprocess.check_output(["ffprobe","-v","error","-select_streams","a:0",
                "-show_entries","stream=duration_ts,time_base","-of","json",str(pcm)]))["streams"][0]
            num,den = map(int,info["time_base"].split("/"))
            samples = int(Decimal(info["duration_ts"])*num*44100/den)
            chapters.extend(["[CHAPTER]","TIMEBASE=1/44100",f"START={elapsed}",f"END={elapsed+samples}",
                             "title="+metadata_text(track.stem)])
            elapsed += samples
            playlist.append("file "+pcm.name)
        (work/"tracks.txt").write_text("\n".join(playlist)+"\n",encoding="utf-8")
        (work/"chapters.txt").write_text("\n".join(chapters)+"\n",encoding="utf-8")
        output = work/"book.m4b"
        from native_convert import probe
        cover = next((stream for stream in probe(tracks[0])["streams"]
                      if stream.get("disposition",{}).get("attached_pic")),None)
        artwork = []
        if cover:
            codec = "copy" if cover["codec_name"] in ("mjpeg","png") else "mjpeg"
            artwork = ["-map","1:"+str(cover["index"]),"-c:v",codec,"-disposition:v:0","attached_pic"]
        inputs = ["ffmpeg","-nostdin","-v","error","-y","-f","concat","-safe","1","-i",str(work/"tracks.txt"),
                  "-i",str(tracks[0]),"-f","ffmetadata","-i",str(work/"chapters.txt"),"-map","0:a:0"]
        mux = ["-map_metadata","1","-map_chapters","2","-c:a","aac","-f","ipod",str(output)]
        try:
            child_process.run(inputs+artwork+mux,check=True)
        except subprocess.CalledProcessError:
            if not artwork:
                raise
            child_process.run(inputs+mux,check=True)
        output.replace(destination)
    return tracks


FOLDER = "folder.input"
BOOK = "audio.make_audiobook"
TYPES = {FOLDER:("Input Folder",0,1,0,"far fa-folder"),BOOK:("Create Audio Book",1,2,2,"fas fa-book")}


def validate(kind, model):
    if kind == FOLDER and not model:
        return
    if (kind == BOOK and set(model) <= {"destination_path","delete_source_files","update_working_file"}
            and (model.get("destination_path") is None or isinstance(model["destination_path"],str))
            and all(type(model.get(key,False)) is bool for key in ("delete_source_files","update_working_file"))):
        return
    raise ValueError("Invalid folder audiobook settings")


def process(snapshot, model, variables, provenance):
    import shutil
    import zipfile
    from contextlib import ExitStack
    from native_variables import expand
    from native_files import leaf, directory_fd, mapping, descend, publish, remove_verified, checked_file, mappings
    from recycle_bin import original_path
    if (provenance or {}).get("input_type") != "folder":
        raise ValueError("Create Audio Book requires a folder library input")
    name = Path(provenance["relative"]).name + ".m4b"
    if not leaf(name):
        raise ValueError("Invalid audiobook filename")
    destination = expand(model.get("destination_path") or "",variables)
    with tempfile.TemporaryDirectory(dir=Path(snapshot).parent) as directory, ExitStack() as stack:
        work = Path(directory)
        tracks = work/"tracks"
        tracks.mkdir()
        with zipfile.ZipFile(snapshot) as archive:
            for member in archive.infolist():
                entry = member.filename
                if not leaf(entry) or Path(entry).suffix.lower() not in EXTENSIONS:
                    continue
                with archive.open(member) as reader, (tracks/entry).open("xb") as writer:
                    shutil.copyfileobj(reader,writer)
        output = work/"result.m4b"
        used = assemble(tracks,output)
        if not used:
            return 2,None
        original_folder = Path(provenance["root"],provenance["relative"])
        local_folder = original_folder
        if any(original_folder.is_relative_to(key) for key in mappings()):
            base,parts = mapping(str(original_folder))
            local_folder = base.joinpath(*parts)
        if model.get("delete_source_files"):
            base,parts = mapping(str(original_folder))
            source = descend(stack.enter_context(directory_fd(base)),parts,stack)[-1]
            for track in used:
                with checked_file(source,track.name,provenance["entries"][track.name]):
                    pass
        if destination:
            root,parts = mapping(destination)
            dest = descend(stack.enter_context(directory_fd(root)),parts,stack,create=True)[-1]
            if root.joinpath(*parts,name) in {local_folder/p.name for p in used}:
                raise ValueError("Audiobook destination overlaps an input track")
            with output.open("rb") as reader:
                publish(reader,dest,name,overwrite=True)
        working = Path(snapshot).parent/name
        if model.get("update_working_file") or not destination:
            output.replace(working)
        if model.get("delete_source_files"):
            for track in used:
                remove_verified(source,track.name,provenance["entries"][track.name],
                                logical=original_path(provenance)/track.name)
    return 1,working if model.get("update_working_file") else None
