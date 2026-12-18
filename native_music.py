"""Music Meta variables from ID3 tags and the library-relative filename."""
from pathlib import Path
import re

KIND = "meta.music"


def read_tags(path):
    fields = {b"TPE1":"artist", b"TALB":"album", b"TYER":"date", b"TRCK":"track", b"TIT2":"title"}
    tags = {}
    with Path(path).open("rb") as source:
        header = source.read(10)
        if len(header)!=10 or header[:4]!=b"ID3\x03" or any(byte>=128 for byte in header[6:]):
            return tags
        remaining = sum(byte << shift for byte,shift in zip(header[6:],(21,14,7,0)))
        while remaining>=10:
            frame = source.read(10)
            if len(frame)!=10 or not frame[0]:
                break
            size = int.from_bytes(frame[4:8],"big")
            if size>remaining-10:
                break
            remaining -= size+10
            field = fields.get(frame[:4])
            if not field or not size or size>1024*1024 or frame[9]:
                source.seek(size,1)
                continue
            data = source.read(size)
            if len(data)!=size:
                break
            if data[0]==1:
                tags[field] = data[1:].decode("utf-16",errors="replace")
            else:
                # The v2.3 reader keeps unrecognized encoding markers as Latin-1 text.
                tags[field] = (data[1:] if data[0]==0 else data).decode("latin1")
            if field=="track":
                track=re.match(r"^(\d+)(?:/(\d+))?$",tags[field])
                if track and any(int(value)>2147483647 for value in track.groups() if value):
                    return {}
    return tags


def populate(path, filename, relative, variables):
    try:
        tags = read_tags(path)
    except (OSError, ValueError):
        tags = {}
    pieces = (relative or filename).replace("\\","/").split("/")
    leaf = pieces[-1]
    basename = filename.replace("\\","/").rsplit("/",1)[-1]
    artist_match = re.match(r"[^_-]+",leaf)
    album_match = re.search(r"(?<=[_-])[^_-]+",leaf)
    artist = pieces[-3] if len(pieces)>=3 else pieces[0] if len(pieces)==2 else (artist_match[0].strip() if artist_match else "")
    album = pieces[-2] if len(pieces)>=3 else (album_match[0].strip() if album_match else "")
    track = re.match(r"^\d+/(\d+)$",tags.get("track",""))
    count = int(track[1]) if track else 0
    number = re.search(r"\d{1,3}",basename)
    year_text = tags.get("date","").rstrip("\0").strip()
    year = int(year_text) if re.fullmatch(r"[+]?[0-9]{1,10}",year_text) else 0
    fallback_year = re.search(r"(?<=\D)\d{4}(?=\D)",basename)
    variables.update({"music.artist":tags.get("artist") or artist,"music.album":tags.get("album") or album,
                      "music.year":year if 0<year<=2147483647 else int(fallback_year[0]) if fallback_year else 0,
                      "music.track.number":count or (int(number[0]) if number else 0),
                      "music.track.name":tags.get("title","") if count else ""})
