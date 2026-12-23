"""Radarr and Sonarr rescan commands for native workflows."""
import json
import os
import re
import time
from http.client import HTTPException
from urllib.parse import quote
from pathlib import PurePosixPath
from urllib.request import Request

import media_connections
from native_variables import expand
from ordinal_case import ORDINAL_CASE
from outbound_guard import reason, urlopen

RADARR="radarr.refresh"
SONARR="sonarr.refresh"

RADARR_LANGUAGE="radarr.original_language"
SONARR_LANGUAGE="sonarr.original_language"
RADARR_LOOKUP="radarr.lookup"
SONARR_LOOKUP="sonarr.lookup"
RADARR_IMPORT="radarr.import"
SONARR_IMPORT="sonarr.import"
KINDS=(RADARR_IMPORT,SONARR_IMPORT,SONARR_LOOKUP,RADARR,SONARR,RADARR_LANGUAGE,SONARR_LANGUAGE,RADARR_LOOKUP)


def supports(model,kind=None):
    if kind in (RADARR_IMPORT,SONARR_IMPORT) and isinstance(model,dict):
        model=dict(model)
        if type(model.pop("move",False)) is not bool:return False
    if not isinstance(model,dict) or set(model)-{"server_url","api_key","mapping","file_path"}:
        return False
    pairs=model.get("mapping") or []
    return (all(model.get(key) is None or isinstance(model[key],str) for key in ("server_url","api_key","file_path"))
            and isinstance(pairs,list) and all(isinstance(p,dict) and isinstance(p.get("Key"),str)
            and (p.get("Value") is None or isinstance(p["Value"],str)) for p in pairs))


def mapped_path(path, mapping):
    normalized = path.translate(ORDINAL_CASE)
    for pair in mapping:
        key = pair["Key"].translate(ORDINAL_CASE)
        if not key or key not in normalized:
            continue
        replacement = pair.get("Value") or ""
        pieces = []
        start = 0
        for match in re.finditer(re.escape(key), normalized):
            pieces.extend((path[start:match.start()], replacement))
            start = match.end()
        return "".join(pieces) + path[start:]
    return path


def match_path(entries,path,mapping):
    for candidate in (mapped_path(path,mapping),path):
        name=candidate.translate(ORDINAL_CASE)
        matches=[]
        for entry in entries:
            original=entry.get("path") or ""
            root=original.rstrip("/\\").translate(ORDINAL_CASE)
            if root and (name==root or name.startswith((root+"/",root+chr(92)))):
                matches.append((len(original.encode("utf-16-le", "surrogatepass")),entry))
        if matches:
            return max(matches,key=lambda row:row[0])[1]
    return None


def sonarr_show_info(raw):
    """Return the inferred title, year and optional (season, first, last) episode range."""
    def clean(value):
        value = re.sub(r"\[[^\]]+\]", "", value).strip(" ._-")
        return "S.W.A.T." if value.translate(ORDINAL_CASE) == "S W A T" else value

    title = re.sub(r"(\d+)x(\d+)", r"s\1e\2", raw, flags=re.I)
    title = re.sub(r"(s\d+)[.\s]?e?(\d+)", r"\1e\2", title, flags=re.I)
    title = re.sub(r"\{[a-zA-Z]+-[0-9]+\}", " ", title).strip()
    year_match = re.search(r"(19[5-9]\d|20[0-9]\d)(?=\D|$)", title)
    year = None
    if year_match and int(year_match[0]) <= time.localtime().tm_year + 5:
        year = year_match[0]
        title = title.replace(year, "").replace("()", "")
        title = re.sub(r"\s+", " ", title).replace("..", ".").strip()
    title = clean(title)
    series = re.match(r"^([\w\s',&$!.\-]+)[. _-]?[sS](\d+)[eE](\d+)(?:-(\d+))?", title)
    if series:
        return clean(series[1].replace(".", " ")), year, (int(series[2]), int(series[3]), int(series[4] or series[3]))
    title = clean(re.split(r"[\s.]s\d{1,2}[.ex]", title, maxsplit=1, flags=re.I)[0])
    marker = re.search(r"[sS](\d+)[eE](\d+)", raw)
    numbers = (int(marker[1]), int(marker[2]), int(marker[2])) if marker else None
    return (title if title != raw else None), year, numbers


def match_series_title(entries,path):
    source=PurePosixPath(path.replace(chr(92),"/"))
    folder=source.parent
    season_folder=bool(re.match(r"^(season|staffel|saison|specials|s[0-9]+)",folder.name,re.I))
    if season_folder:
        folder=folder.parent
    title,year,_=sonarr_show_info(folder.name)
    if title is None and season_folder:
        title=folder.name
    if not title:
        title,year,_=sonarr_show_info(source.stem)
    if not title:
        return None
    def clean(text):
        return re.sub(r"[ .:-]","",text.lower().replace("&","and"))
    lookup=clean(title)
    possible=[]
    for entry in entries:
        candidate=clean(entry.get("title") or "")
        if year and (entry.get("year") or 0)>0 and str(entry["year"])!=year:
            continue
        if candidate==lookup:
            return entry
        if candidate and (lookup.startswith(candidate) or candidate.startswith(lookup)):
            possible.append((abs(len(candidate)-len(lookup)),entry))
    return min(possible,key=lambda row:row[0])[1] if possible else None


def match_file(files,path,mapping):
    for candidate in (mapped_path(path,mapping),path):
        target=candidate.translate(ORDINAL_CASE)
        for file in files:
            source=(file.get("path") or "").translate(ORDINAL_CASE)
            basename=os.path.basename(source)
            if source and (source==target or (basename and basename==os.path.basename(target))):
                return file
    return None


def metadata_rating(record):
    value = record.get("certification")
    return value if value and value.strip() else None


def metadata_date(value):
    if value is None:
        return "0001-01-01T00:00:00"
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        return value + "T00:00:00"
    return value


def episode_lookup(request,series,path,mapping,variables,on_poster=None):
    from native_builder import ORIGINAL_LANGUAGE_CODES
    from file_properties import ACCESS
    series_id=str(series["id"])
    file=match_file(request("episodefile?seriesId="+series_id),path,mapping)
    if file:
        episodes=request("episode?episodeFileId="+str(file["id"]))
    else:
        source=PurePosixPath(path.replace(chr(92),"/"))
        numbers = sonarr_show_info(source.stem)[2] or sonarr_show_info(source.parent.name)[2]
        if numbers is None:
            return 2
        season, start, end = numbers
        episodes=[e for e in request(f"episode?seriesId={series_id}&seasonNumber={season}")
                  if e["seasonNumber"] == season and start <= e["episodeNumber"] <= max(start, end)]
    if not episodes:return 2
    episodes=sorted(episodes,key=lambda e:(e["seasonNumber"], e["episodeNumber"]))
    first=episodes[0]
    season,number=first["seasonNumber"],first["episodeNumber"]
    variables.update({"episode.title":first.get("title",""),"episode.season":season,"episode.episode":number,
                      "episode.air_date":metadata_date(first.get("airDate")),"episode.overview":first.get("overview",""),
                      "Series.Title":series.get("title",""),"Series.Id":series_id,"Series.Year":str(series.get("year",0)),
                      "Sonarr.seriesId":series_id})
    code=f"{season}x{number:02d}"
    if len(episodes)>1:
        last=episodes[-1]["episodeNumber"]
        variables["episode.last_episode"]=last
        code+=f"-{last:02d}"
    name=(series.get("originalLanguage") or {}).get("name")
    if not name and file and file.get("languages"):
        name=file["languages"][0].get("name")
    language=None
    if name:
        language=(ORIGINAL_LANGUAGE_CODES.get(name.casefold()) or [name])[0] or name
        variables["OriginalLanguage"]=language
    if variables.get(ACCESS):
        runtime=first.get("runtime") or 0
        if runtime<=0:
            runtime=series.get("runtime") or 0
        metadata={"reference":f"sonarr-{file['id']}" if file else f"sonarr-episode-{first.get('id',0)}",
                  "seriesReference":"sonarr-"+series_id,"type":"episode","title":series.get("title",""),
                  "subtitle":first.get("title",""),"seasonNumber":season,"episodeNumber":number,
                  "lastEpisodeNumber":episodes[-1]["episodeNumber"] if len(episodes)>1 else None,
                  "overview":first.get("overview",""),"releaseDate":metadata_date(first.get("airDate")),
                  "runtimeMinutes":runtime if runtime>0 else None,"rating":metadata_rating(series),
                  "originalLanguage":language,"genres":series.get("genres") or [],
                  "poster":image(series,"poster"),"backgroundImage":image(series,"fanart"),"logoImage":image(series,"clearlogo")}
        variables[ACCESS]("set-media-metadata",None,metadata)
        variables[ACCESS]("set-display-name",None,f"{series.get('title') or ''} - {code} - {first.get('title') or ''}")
        if on_poster and metadata["poster"]:
            on_poster(metadata["poster"])
    return 1


def image(owner,kind):
    return next((img.get("remoteUrl") or "" for img in owner.get("images") or []
                 if (img.get("coverType") or "").lower()==kind),"")


def movie_metadata(movie,credits,language,file_id):
    cast=sorted((c for c in credits if (c.get("type") or "").lower()=="cast"),key=lambda c:c.get("order") or 0)
    return {"reference":"radarr-"+str(file_id),"movieReference":"radarr-"+str(movie["id"]),"type":"movie","title":movie.get("title",""),
            "overview":movie.get("overview",""),"releaseDate":metadata_date(movie.get("releaseDate") or movie.get("inCinemas")),
            "runtimeMinutes":movie["runtime"] if (movie.get("runtime") or 0)>0 else None,"rating":metadata_rating(movie),
            "originalLanguage":language,"genres":movie.get("genres") or [],"tags":movie.get("keywords") or [],
            "poster":image(movie,"poster"),"backgroundImage":image(movie,"fanart"),"logoImage":image(movie,"clearlogo"),
            "cast":[{"actor":c.get("personName",""),"role":c.get("character",""),"photo":image(c,"headshot") or None} for c in cast],
            "creators":list(dict.fromkeys(c.get("personName","") for c in credits if c.get("job")=="Director"))}


def send_command(request,payload,timeout):
    command=request("command",payload)
    if not command or not command.get("id"):return 2
    endpoint="command/"+str(int(command["id"]))
    deadline=time.monotonic()+timeout
    while time.monotonic()<deadline:
        try:
            response=request(endpoint)
        except (OSError, ValueError):
            response=None
        status=response.get("status") if isinstance(response,dict) else None
        if status=="completed":return 1
        if status=="failed":return 2
        time.sleep(1)
    return 2


def manual_import(request,path,movie,move):
    source=PurePosixPath(path)
    numbers=None if movie else sonarr_show_info(source.name)[2]
    if not path or (not movie and numbers is None):return 2
    candidates=request("manualimport?folder="+quote(os.path.dirname(path) or path,safe=""))
    for candidate in candidates:
        same_path=(candidate.get("path") or "").translate(ORDINAL_CASE)==path.translate(ORDINAL_CASE)
        episodes=candidate.get("episodes") or []
        if same_path or (numbers and any(e.get("seasonNumber")==numbers[0] and
                                      e.get("episodeNumber")==numbers[1] for e in episodes)):
            break
    else:return 2
    item={key:candidate.get(key) for key in ("path","quality","languages","releaseGroup")}
    item["releaseType"]=candidate.get("releaseType") or ("movie" if movie else "singleEpisode")
    item["indexerFlags"]=candidate.get("indexerFlags") or 0
    if movie:
        nested_movie = candidate.get("movie")
        movie_id = candidate.get("movieId")
        nested_id = nested_movie.get("id", 0) if nested_movie is not None else None
        if not movie_id and not (nested_id is not None and nested_id > 0):
            filename = source.stem.translate(ORDINAL_CASE)
            results = request("movie/lookup?term=" + quote(source.stem, safe=""))
            selected = next((r for r in results if r.get("title") and
                             r["title"].translate(ORDINAL_CASE) in filename), None)
            if selected is None:
                return 2
            movie_id = selected.get("id", 0)
        item["movieId"] = nested_id if nested_movie is not None else movie_id
    else:
        series = candidate.get("series")
        item["seriesId"] = series.get("id", 0) if series is not None else candidate.get("seriesId")
        item["episodeIds"] = ([episode.get("id", 0) for episode in episodes]
                              if candidate.get("episodes") is not None else candidate.get("episodeIds") or [])
    return send_command(request,{"name":"ManualImport","files":[item],"importMode":"move" if move else "copy"},60)


def execute(kind,model,variables,path,on_poster=None,log=lambda message: None):
    movie=kind in (RADARR,RADARR_LANGUAGE,RADARR_LOOKUP,RADARR_IMPORT)
    connection = {"server_url": expand(model.get("server_url") or "",variables).strip(),
                  "access_token": expand(model.get("api_key") or "",variables).strip(),
                  "mapping": model.get("mapping")}
    server, api_key, mapping = media_connections.resolve("Radarr" if movie else "Sonarr", connection)
    server = server.rstrip("/")
    service = "Radarr" if movie else "Sonarr"
    if not api_key or not server.startswith(("https://","http://")):
        log(f"Warning: {service} needs a server address and an API key")
        return 2
    def request(endpoint,payload=None):
        data=json.dumps(payload).encode() if payload is not None else None
        req=Request(server+"/api/v3/"+endpoint,data=data,headers={"X-API-Key":api_key,"Content-Type":"application/json"})
        with urlopen(req,timeout=30) as response:
            return json.load(response)
    try:
        path=expand(model.get("file_path") or "",variables) or path
        if kind in (RADARR_IMPORT,SONARR_IMPORT):
            return manual_import(request,mapped_path(path,mapping),movie,model.get("move",False))
        entries=request("movie" if movie else "series")
        entry=match_path(entries,path,mapping)
        if not entry and not movie:
            entry=match_series_title(entries,path)
        if not entry:
            log(f"Info: {service} does not list this file")
            return 2
        if kind==SONARR_LOOKUP:
            return episode_lookup(request,entry,path,mapping,variables,on_poster)
        if kind==RADARR_LOOKUP:
            files=request("moviefile?movieId="+str(int(entry["id"])))
            movie_file=match_file(files,path,mapping)
            if not movie_file:
                return 2
            variables.update({"movie.title":entry.get("title",""),"movie.year":str(entry.get("year",0)),
                              "movie.tmdb_id":str(entry.get("tmdbId",0)),"movie.imdb_id":entry.get("imdbId",""),
                              "Radarr.movieId":str(entry["id"])})
        if kind in (RADARR_LANGUAGE,SONARR_LANGUAGE,RADARR_LOOKUP):
            from native_builder import ORIGINAL_LANGUAGE_CODES
            if movie:
                languages=entry.get("languages") or []
                name=languages[0].get("name") if languages else None
            else:
                language=entry.get("originalLanguage")
                name=(language or {}).get("name")
            if kind==RADARR_LOOKUP:
                name=(entry.get("originalLanguage") or {}).get("name") or name
            language=None
            if name:
                code=ORIGINAL_LANGUAGE_CODES.get(name.casefold())
                language=(code[0] if code else None) or name
                variables["OriginalLanguage"]=language
            elif kind!=RADARR_LOOKUP:
                return 2
            if kind==RADARR_LOOKUP:
                from file_properties import ACCESS
                store=variables.get(ACCESS)
                if store:
                    try:
                        credits=request("credit?movieId="+str(int(entry["id"]))) or []
                    except (OSError,ValueError):
                        credits=[]
                    metadata=movie_metadata(entry,credits,language,movie_file.get("id",0))
                    store("set-media-metadata",None,metadata)
                    if on_poster and metadata["poster"]:
                        on_poster(metadata["poster"])
            return 1
        return send_command(request,{"name":"RescanMovie" if movie else "RescanSeries",
                                     ("movieId" if movie else "seriesId"):entry["id"]},30)
    except (OSError,HTTPException,ValueError,KeyError,TypeError) as error:
        log(f"Warning: The {service} request failed: {reason(error)}")
        return 2
    return 2
