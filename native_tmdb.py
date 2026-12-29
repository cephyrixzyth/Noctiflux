"""TMDB v3 movie/episode lookup and Kodi NFO sidecars for scanned libraries.

Set NOCTIFLUX_TMDB_TOKEN to an operator-provided TMDB API read access token
or NOCTIFLUX_TMDB_API_KEY to a v3 application key on the node doing the lookup.
The seeded NFO creators publish a sibling of the verified original library file.
"""
import json
import variable_names
import os
import re
import shutil
import stat
import tempfile
from http.client import HTTPException
import uuid
import xml.etree.ElementTree as ET
from datetime import date as calendar_date
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
import native_files
import plugin_settings

MOVIE="meta.movie_lookup"
SHOW="meta.show_lookup"
TV="meta.episode_lookup"
GENRE="meta.genre_matches"
KEYWORD="meta.movie_keyword_matches"
NFO="meta.write_nfo"
EXISTS="file.exists"
TYPES={MOVIE:("Movie Lookup",1,2,3,"fas fa-film"),TV:("TV Episode Lookup",1,2,3,"fas fa-tv"),
       SHOW:("TV Show Lookup",1,2,3,"fas fa-tv"),
       GENRE:("Genre Matches",1,2,3,"fas fa-theater-masks"),
       KEYWORD:("Movie Keyword Matches",1,2,3,"fas fa-equals"),
       NFO:("NFO File Creator",1,2,2,"fas fa-file"),EXISTS:("File Exists",1,2,3,"fas fa-file")}
NFO_SIBLING = "{file.original.file_stem}.nfo"
BASE="https://api.themoviedb.org/3"
LOOKUP_LANGUAGE_CODES = json.loads(Path(__file__).with_name("tmdb_language_codes.json").read_text(encoding="utf-8"))
POSTER_BASE="https://image.tmdb.org/t/p/w500"
ART="https://image.tmdb.org/t/p/original"
LOOKUP_DETAILS=object()
EPISODE_ITEMS=object()
LOOKUP_GENRES=object()
KEYWORD_STRIP = str.maketrans("", "", ' :-\n\r\t/"\'\\')
EPISODE=re.compile(r"(?i)(?<![a-z0-9])(?:S(\d+)(?:[.\s]?E?)(\d+)|(\d+)x(\d+))(?:-(\d+))?")
SERIES_YEAR = re.compile(r"\(?((?:19[5-9]|20[0-9])[0-9])(?:[-–—/]\d{2,4})?\)?")


def supports(kind,model):
    if not isinstance(model,dict):return False
    if kind == GENRE:
        genres = model.get("genres")
        return (set(model) <= {"genres", "match_all"} and type(model.get("match_all", False)) is bool
                and (genres is None or isinstance(genres, list) and all(isinstance(value, str) for value in genres)))
    if kind == KEYWORD:
        terms = model.get("keywords")
        return set(model) <= {"keywords"} and (terms is None or isinstance(terms, list) and all(isinstance(term, str) for term in terms))
    if kind==EXISTS:return set(model)<= {"file_name"} and (model.get("file_name") is None or isinstance(model["file_name"],str))
    if kind == NFO:
        return set(model) <= {"destination_path","destination_file","Name","color"} and all(value is None or isinstance(value,str) for value in model.values())
    if kind not in (MOVIE,TV,SHOW):return False
    keys={"use_folder_name","language","Name","color"} | ({"use_spoken_language"} if kind==MOVIE else set())
    return (not set(model)-keys and all(type(model.get(k,False)) is bool for k in ("use_folder_name","use_spoken_language"))
            and (model.get("language") is None or isinstance(model["language"],str)))


class TMDBRequestError(ValueError):
    """A failed request to the configured metadata service."""


_source = ContextVar("metadata_source", default=None)


@contextmanager
def using(source):
    """Ask another service in place of TMDB. It answers the same questions in the same shape."""
    token = _source.set(source)
    try:
        yield
    finally:
        _source.reset(token)


def source_name():
    return _source.get().name if _source.get() else "tmdb"


def art_address(resource, size="w500"):
    """TMDB gives the last part of a picture's address, other services all of it."""
    return resource if resource.startswith("https://") else POSTER_BASE.replace("/w500", "/" + size) + "/" + resource.lstrip("/")


def fetch(endpoint,**params):
    if source := _source.get():
        return source(endpoint, **params)
    saved = plugin_settings.current("TMDB")
    token = saved.get("access_token") or os.environ.get("NOCTIFLUX_TMDB_TOKEN")
    key = None if token else os.environ.get("NOCTIFLUX_TMDB_API_KEY")
    if not token and not key:raise ValueError("Configure NOCTIFLUX_TMDB_TOKEN or NOCTIFLUX_TMDB_API_KEY, or enter the access token for TMDB under Integrations")
    headers={"Accept":"application/json"}
    if token:headers["Authorization"]="Bearer "+token
    else:params["api_key"]=key
    req=Request(BASE+endpoint+"?"+urlencode(params),headers=headers)
    try:
        with urlopen(req, timeout=20) as response:
            result = json.load(response)
    except HTTPError as error:
        error.close()
        if error.code == 404:
            return {}
        raise TMDBRequestError(f"TMDB returned HTTP {error.code}") from None
    except (OSError, HTTPException, ValueError) as error:
        raise TMDBRequestError(str(error)) from error
    if not isinstance(result, dict):
        raise TMDBRequestError("TMDB returned a non-object JSON response")
    return result


def fix_language(code):
    return "zho" if code and code.lower() in ("cn","ch","chi") else code


def strip_series_tags(text):
    return re.sub(r"\[[^\]]+\]|\{[a-zA-Z]+-[0-9]+\}", "", text)


def download_poster(resource, workspace):
    if not resource or not workspace or not resource.strip():
        return None
    target = None
    try:
        with urlopen(art_address(resource, "w500"), timeout=20) as response:
            with tempfile.NamedTemporaryFile(dir=workspace, suffix=".jpg", delete=False) as handle:
                target = Path(handle.name)
                shutil.copyfileobj(response, handle)
        return str(target)
    except (OSError, HTTPException, ValueError) as error:
        if isinstance(error, HTTPError):
            error.close()
        if target:
            target.unlink(missing_ok=True)
        return None


def embedded_tmdb_id(source):
    match = re.search(source_name() + r"[-_]?([0-9]+)", str(source))
    if match:
        digits = match[1].lstrip("0") or "0"
        if len(digits) <= 10 and int(digits) <= 2147483647:
            return int(digits)
    return None


MOVIE_NUMERALS = dict(zip("ii iii iv v vi vii viii ix x xi xii".split(), map(str, range(2,13))))


def normalized_movie_title(title):
    return " ".join(MOVIE_NUMERALS.get(word,word) for word in (title or "").lower().split(" ") if word)


MOVIE_YEAR = r"(?:19[2-9][0-9]|20[0-9]{2})"


def movie_lookup_name(title):
    title = title.replace(".", " ").replace("_", " ")
    years = re.findall(r"(?<=\()" + MOVIE_YEAR + r"(?=\))", title)
    if not years:
        years = re.findall(r"(?<=[\s.\-\[(\{])" + MOVIE_YEAR + r"(?=[\s.\-_\])}]|$)", title)
    if years:
        title = title[:title.index(years[-1])].rstrip("(")
    return title.replace("  ", " ").rstrip("(- "), int(years[-1]) if years else 0


def find_movie(query, language, year):
    results = fetch("/search/movie", language=language, query=query).get("results") or []
    if not results and "ae" in query.lower():
        query = re.sub("ae", "Ä", query, flags=re.IGNORECASE)
        results = fetch("/search/movie", language="en", query=query).get("results") or []
    expected = normalized_movie_title(query)
    def rank(movie):
        date = (movie.get("release_date") or "")[:4]
        released = int(date) if date.isdigit() else 1
        nearby = abs(year - released) < 2
        title_matches = normalized_movie_title(movie.get("title")) == expected
        popular = (movie.get("vote_count") or 0) > 250
        return (bool(year) and not (nearby and title_matches and popular),
                bool(year) and released != year, bool(year) and not nearby,
                not popular, not title_matches)
    return min(results, key=rank, default=None)


def find_show(query, language, year):
    results = fetch("/search/tv", language=language, query=query).get("results") or []
    def normalized(name):
        return (name or "").lower().strip().replace(" ", "").replace("&","and").replace(":","")
    expected = normalized(query)
    def rank(show):
        name = show.get("name") or ""
        candidate = normalized(name)
        return (bool(year) and (show.get("first_air_date") or "")[:4] != year,
                candidate != expected, not expected.startswith(candidate), name)
    return min(results, key=rank, default=None)


def series_lookup_title(raw,folder,season_folder,use_folder):
    selected = folder.name if use_folder else raw
    title = strip_series_tags(selected)
    year = SERIES_YEAR.search(title)
    if year and int(year[1]) <= calendar_date.today().year + 5:
        title = title.replace(year[0], "")
    else:
        year = None
    marker = EPISODE.search(title)
    if marker:
        query = " ".join(title[:marker.start()].replace(".", " ").split()).strip(" -")
        if query == "S W A T":
            query = "S.W.A.T."
    elif year:
        query = title.strip(" .-")
    else:
        query = folder.name if use_folder and season_folder else ""
    return query,year


def record_metadata(variables,kind,mid,details,item,info,items):
    from file_properties import ACCESS

    store = variables.get(ACCESS)
    if not store:
        return
    movie = kind==MOVIE
    credit = item.get("credits") or {}
    all_cast = credit.get("cast") or []
    if not movie:
        all_cast = [*((details.get("credits") or {}).get("cast") or []),
                    *all_cast, *(item.get("guest_stars") or [])]
    seen = set()
    cast = []
    for person in all_cast:
        name,role = person.get("name"),person.get("character")
        if (name,role) in seen:
            continue
        seen.add((name,role))
        photo = person.get("profile_path")
        cast.append(dict(Actor=name,Role=role,Photo="https://image.tmdb.org/t/p/w185/"+photo.lstrip("/") if photo else None))
    creators = list(dict.fromkeys(person["name"] for person in (credit.get("crew") or [])
                                  if person.get("name") and person.get("job") in ("Director","Writer","Screenplay")))
    poster,backdrop = details.get("poster_path"),details.get("backdrop_path")
    logos = (details.get("images") or {}).get("logos") or []
    logo = next((image["file_path"] for image in logos if image.get("file_path")),None)
    metadata = dict(Title=info["Title"],Subtitle=info.get("Subtitle"),Type=0 if movie else 1,
                    ReleaseDate=info["ReleaseDate"],Overview=info["Description"],
                    OriginalLanguage=fix_language(info["OriginalLanguage"]),SeasonNumber=info["Season"],
                    EpisodeNumber=info["Episode"],LastEpisodeNumber=(items[-1].get("episode_number") if len(items)>1 else None),
                    runtimeMinutes=item.get("runtime") if movie else None,
                    Genres=info["Genres"],Creators=creators,Cast=cast,
                    Tags=[entry["name"] for entry in ((details.get("keywords") or {}).get("keywords") or [])
                          if entry.get("name")] if movie else None,
                    Poster=art_address(poster,"w500") if poster else None,
                    BackgroundImage="https://image.tmdb.org/t/p/w1280/"+backdrop.lstrip("/") if backdrop else None,
                    LogoImage=ART+"/"+logo.lstrip("/") if logo else None)
    key = f"{source_name()}-{mid if movie else item.get('id') or mid}"
    additional = f"{source_name()}-{item['season_id']}" if not movie and item.get("season_id") else None
    store("set-meta-reference",None,dict(metaId=key,metaIdAdditional=additional,metadata=metadata))


def publish_movie_candidate(variables, candidate):
    from file_properties import ACCESS

    title = candidate.get("title")
    if not title:
        return False
    release = (candidate.get("release_date") or "")[:4]
    year = int(release) if release.isdigit() else 1
    variables.update({"movie.title": title, "movie.year": year})
    if store := variables.get(ACCESS):
        store("set-display-name", None, f"{title} ({year})")
    return True


def lookup(kind,model,source,variables,workspace=None,*,log=lambda message: None):
    path=Path(str(source).replace("&amp;", "&") if kind in (TV, SHOW) else source)
    raw=path.stem
    folder=path.parent
    if kind in (TV,SHOW) and re.match(r"(?i)^(season|staffel|saison|specials|s\d+)",folder.name):
        folder=folder.parent
    ep=EPISODE.search(raw) if kind==TV else None
    if kind == TV and not ep and embedded_tmdb_id(source) is None:
        raw = path.parent.name
        ep = EPISODE.search(raw)
        if ep:
            folder = path.parent.parent
    if kind==TV and not ep:return 2
    title=folder.name if model.get("use_folder_name") and folder.name else raw[:ep.start()] if ep else raw
    if kind == MOVIE:
        query, movie_year = movie_lookup_name(title)
    elif kind == TV:
        title = strip_series_tags(title)
        year = SERIES_YEAR.search(strip_series_tags(raw))
        if year and int(year[1]) <= calendar_date.today().year + 5:
            title = title.replace(year[0], "")
        else:
            year = None
        query = " ".join(title.replace(".", " ").split()).strip(" -")
        if query == "S W A T":
            query = "S.W.A.T."
    else:
        query,year=series_lookup_title(raw,folder,folder!=path.parent,model.get("use_folder_name"))
    direct = embedded_tmdb_id(source)
    media="movie" if kind==MOVIE else "tv"
    requested_language = (model.get("language") or "").strip() or "en"
    lang = LOOKUP_LANGUAGE_CODES.get(requested_language.lower(), requested_language)
    published_candidate = False
    if kind == MOVIE:
        if direct is None:
            if not query:
                return 2
            try:
                match = find_movie(query, lang, movie_year)
            except TMDBRequestError as error:
                log(f"Error: Error searching for movie '{query}': {error}")
                return 2
            if not match:
                return 2
            mid = int(match["id"])
            published_candidate = publish_movie_candidate(variables, match)
        else:
            mid = direct
        try:
            details = fetch(f"/movie/{mid}", language=lang, append_to_response="credits,external_ids,keywords")
        except TMDBRequestError as error:
            if direct is None:
                log(f"Warning: Failed looking up movie: {error}")
            else:
                log(f"Error: Error searching for movie by TMDB ID '{mid}': {error}")
            return 2
        if details and not published_candidate:
            published_candidate = publish_movie_candidate(variables, details)
    else:
        if direct is None:
            if not query:
                return 2
        try:
            if direct is None:
                match = find_show(query, lang, year[1] if year else None)
                if not match:
                    return 2
                mid = int(match["id"])
            else:
                mid = direct
            details = fetch(f"/tv/{mid}", language=lang, append_to_response="credits,external_ids")
        except TMDBRequestError as error:
            log(f"Warning: Failed looking up show: {error}")
            return 2
    if not details:
        return 2
    season=episode=None
    items=[details]
    if ep:
        season=int(ep[1] or ep[3]);episode=int(ep[2] or ep[4]);last=int(ep[5] or episode)
        if not episode<=last<=episode+99:return 2
        try:
            items=[fetch(f"/tv/{mid}/season/{season}/episode/{i}",language=lang,append_to_response="credits,external_ids") for i in range(episode,last+1)]
        except TMDBRequestError as error:
            log(f"Warning: Failed looking up episode: {error}")
            return 2
        if not all(items):return 2
    item=items[0]
    date=item.get("first_air_date" if kind == SHOW else "air_date" if ep else "release_date") or ""
    year_value=int(date[:4]) if date[:4].isdigit() else None
    title=details.get("name" if media == "tv" else "title","")
    language=details.get("original_language","")
    credit=item.get("credits",{})
    crew=credit.get("crew",[])
    info=dict(Title=title,Subtitle=item.get("name","") if ep else "",Description=item.get("overview",""),
              ReleaseDate=date,Year=year_value,OriginalLanguage=language,Season=season,Episode=episode,
              Genres=[g["name"] for g in details.get("genres",[])],Actors=[a["name"] for a in credit.get("cast",[])],
              Writers=[a["name"] for a in crew if a.get("job") in ("Writer","Screenplay")],
              Directors=[a["name"] for a in crew if a.get("job")=="Director"],
              Producers=[a["name"] for a in crew if a.get("job")=="Producer"])
    if kind in (SHOW, MOVIE):
        art = download_poster(details.get("poster_path"), workspace)
        if art:
            info["ArtJpeg"] = art
    if source_name() != "tmdb":
        details["service"] = source_name()
    variables.setdefault(LOOKUP_DETAILS, {})[media] = details
    if media == "tv":
        language = fix_language(language)
        info["OriginalLanguage"] = language
        variables["TVShowInfo"] = {
            "Id":mid, "Name":title, "FirstAirDate":details.get("first_air_date"),
            "OriginalLanguage":language, "Genres":[{"Id":g.get("id"),"Name":g.get("name")} for g in details.get("genres") or []],
            "BackdropPath":details.get("backdrop_path"), "PosterPath":details.get("poster_path"),
        }
    if kind == SHOW:
        info.update(OriginalLanguage=fix_language(language), SpokenLanguages=[fix_language(code) for code in details.get("languages") or []])
        variables.update({"show.title":title, "show.year":year_value,
                          "VideoMetadata":info})
        if language:
            variables["OriginalLanguage"] = info["OriginalLanguage"]
        variables.setdefault(LOOKUP_GENRES, {})["tv"] = info["Genres"]
        return 1
    if kind == MOVIE:
        spoken = [fix_language(entry.get("iso_639_1")) for entry in details.get("spoken_languages") or []]
        info.update(OriginalLanguage=fix_language(language), SpokenLanguages=spoken, Subtitle=details.get("tagline"))
        if model.get("use_spoken_language") and spoken:
            language = spoken[0]
    variables["VideoMetadata"] = info
    if language:
        variables["OriginalLanguage"] = language
    variables.setdefault(LOOKUP_GENRES, {})[media] = info["Genres"]
    if ep:
        episode_items = variables.setdefault(EPISODE_ITEMS, {})
        for offset, entry in enumerate(items):
            episode_items[offset] = entry
            key = "TVEpisodeInfo" if offset == 0 else f"TVEpisodeInfo_{offset}"
            variables[key] = {
                "Id":entry.get("id"), "Name":entry.get("name"), "AirDate":entry.get("air_date"),
                "Overview":entry.get("overview"), "SeasonNumber":entry.get("season_number"),
                "EpisodeNumber":entry.get("episode_number"), "StillPath":entry.get("still_path"),
            }
        for k,v in dict(Title=title,Subtitle=info["Subtitle"],Year=year_value,AirDate=date,Season=season,
                        Episode=episode,Overview=info["Description"],LastEpisode=last if last!=episode else None).items():
            if v is not None:variables["episode."+variable_names.snake(k)]=v
    else:
        if not published_candidate:
            variables.update({"movie.title":title,"movie.year":year_value})
        if (item.get("imdb_id") or "").strip():
            variables["movie.imdb_id"] = item["imdb_id"]
        if (item.get("id") or 0) > 0:
            variables["movie.tmdb_id"] = str(item["id"])
        if info["Genres"]:
            variables["movie.genre"] = info["Genres"][0]
    record_metadata(variables,kind,mid,details,item,info,items)
    return 1


def element(parent,tag,value,**attrs):
    if value is not None and value!="":
        ET.SubElement(parent,tag,attrs).text=str(value)


def nfo(data, *, indent="    "):
    media,details,items=data
    documents=[]
    for item in items:
        tv=media=="tv"
        xml=ET.Element("episodedetails" if tv else "movie")
        if tv:
            fields = {"title":item.get("name"), "originaltitle":details.get("original_name"),
                      "showtitle":details.get("name"), "season":item.get("season_number"),
                      "episode":item.get("episode_number"), "plot":item.get("overview"), "premiered":item.get("air_date")}
        else:
            fields = {"title":item.get("title"), "originaltitle":details.get("original_title"),
                      "plot":item.get("overview"), "tagline":item.get("tagline"),
                      "runtime":item.get("runtime") if (item.get("runtime") or 0) > 0 else None,
                      "premiered":item.get("release_date")}
        for k,v in fields.items():element(xml,k,v)
        element(xml,"uniqueid",item.get("id"),type=details.get("service","tmdb"),default="true")
        genres = ",".join(g["name"] for g in details.get("genres") or [])
        if tv:
            element(xml,"overview",details.get("overview"))
            element(xml,"first_air_date",details.get("first_air_date"))
            element(xml,"origin_country",",".join(details.get("origin_country") or []))
            element(xml,"original_language",fix_language(details.get("original_language")))
            element(xml,"genres",genres)
            element(xml,"episode_id",item.get("id"))
            element(xml,"still_path",item.get("still_path"))
        else:
            element(xml,"uniqueid",item.get("imdb_id") or (item.get("external_ids") or {}).get("imdb_id"),type="imdb")
            element(xml,"genres",genres)
            companies = details.get("production_companies")
            if companies:
                element(xml,"studio",companies[0].get("name"))
            for key,aspect in (("poster_path","poster"),("backdrop_path","landscape")):
                if details.get(key):ET.SubElement(xml,"thumb",aspect=aspect,preview=ART+details[key])
        crew = (item.get("crew") if tv else (item.get("credits") or {}).get("crew")) or []
        def write_crew():
            writers = dict.fromkeys(c.get("name") for c in crew if c.get("department") == "Writing" or
                                    (not tv and c.get("job") in ("Writer","Screenplay")))
            directors = dict.fromkeys(c.get("name") for c in crew if c.get("job") == "Director")
            for writer in writers:
                element(xml,"credits",writer)
            for director in directors:
                element(xml,"director",director)
        if not tv:
            write_crew()
        if (item.get("vote_count") or 0) > 0:
            attrs = {"name":"themoviedb", "max":"10"}
            rating = ET.SubElement(ET.SubElement(xml,"ratings"),"rating",attrs)
            average = item.get("vote_average")
            if isinstance(average, float) and average.is_integer():
                average = int(average)
            element(rating,"value",average)
            element(rating,"votes",item["vote_count"])
        if tv:
            write_crew()
            cast = item.get("guest_stars")
        else:
            collection = (item.get("belongs_to_collection") or {}).get("name")
            if collection and collection.strip():
                element(ET.SubElement(xml,"set"),"name",collection)
            cast = (item.get("credits") or {}).get("cast")
        for index, c in enumerate(cast or []):
            actor=ET.SubElement(xml,"actor")
            for tag,key in (("name","name"),("role","character")):element(actor,tag,c.get(key))
            element(actor,"order",index)
            if c.get("profile_path"):element(actor,"thumb",ART+c["profile_path"])
        ET.indent(xml, space=indent)
        documents.append(ET.tostring(xml,encoding="utf-8"))
    return b"\n".join(documents)+b"\n"


def source_folder(stack, name, source_name, provenance):
    """Open the folder of the verified original. Answers it, or None for an upload, and the original's name."""
    source_fd = None
    filename = Path(source_name or name).name
    if provenance:
        parts = native_files.relative_parts(provenance["relative"])
        source_root = Path(provenance["root"])
        if any(source_root.is_relative_to(key) for key in native_files.mappings()):
            base_path,prefix = native_files.mapping(str(source_root))
        else:
            base_path,prefix = source_root,()
        base = stack.enter_context(native_files.directory_fd(base_path))
        library = native_files.descend(base,prefix,stack)[-1]
        folders = native_files.descend(library,parts[:-1],stack)
        if [native_files.identity(os.fstat(fd)) for fd in folders] != provenance["directories"]:
            raise ValueError("Library directory changed since enqueue")
        source_fd = folders[-1]
        filename = parts[-1]
        stack.enter_context(native_files.checked_file(source_fd,filename,provenance["signature"]))
    return source_fd, filename


def sidecar_folder(stack, name, destination, source_name, provenance, what="NFO"):
    """Open the folder for a file that belongs to the original: beside it, or where ``destination`` says."""
    source_fd, filename = source_folder(stack, name, source_name, provenance)
    if source_fd is None and not Path(destination).is_absolute():
        raise ValueError(f"An uploaded file needs a mapped absolute {what} destination")
    fd = source_fd
    if destination.strip():
        if Path(destination).is_absolute():
            root, components = native_files.mapping(destination)
            directory = stack.enter_context(native_files.directory_fd(root))
        else:
            components, directory = native_files.relative_parts(destination), fd
        fd = native_files.descend(directory, components, stack, create=True)[-1]
    return fd, source_fd, filename


def evaluate(kind,model,path,name,variables,source_name=None,provenance=None,log=lambda message: None):
    if not supports(kind,model):raise ValueError("Unsupported TMDB or sidecar settings")
    if kind == GENRE:
        expected = [value.lower() for value in model.get("genres") or []]
        if not expected:
            raise ValueError("No genres selected")
        require_all = model.get("match_all")
        mode = "all" if require_all else "any"
        log(f"Info: Expecting {mode}: " + ", ".join(model["genres"]))
        groups = variables.get(LOOKUP_GENRES, {})
        genres = []
        if "movie" in groups:
            log("Info: Found movie info")
            genres.extend(groups["movie"])
        else:
            movie = variables.get(LOOKUP_DETAILS, {}).get("movie")
            if movie is not None:
                log("Info: Found movie")
                genres.extend(row["name"] for row in movie.get("genres") or [])
        if "tv" in groups:
            log("Info: Found TV Show info")
            genres.extend(groups["tv"])
        found = list(dict.fromkeys(genres))
        if not found:
            log("Info: No genres found")
            return 2
        log("Info: Genres in info: " + ", ".join(found))
        matches = [genre for genre in found if genre.lower() in expected]
        if not matches:
            log("Info: No matching genres found")
            return 2
        log("Info: Matching Genres:" + ", ".join(matches))
        if require_all and len({genre.lower() for genre in matches}) < len(set(expected)):
            log("Info: Not all genres were matched")
            return 2
        return 1
    if kind == KEYWORD:
        from native_variables import expand
        from file_properties import string_matches
        if not model.get("keywords"):
            raise ValueError("No keywords defined")
        movie = variables.get(LOOKUP_DETAILS, {}).get("movie")
        if movie is None:
            log("Info: No movie information found")
            return 2
        keywords = (movie.get("keywords") or {}).get("keywords") or []
        if not keywords:
            log("Info: No movie keywords found")
            return 2
        names = [row.get("name") or "" for row in keywords]
        log("Info: Movie Keywords: " + ", ".join(names))
        def sanitize(value):
            return value.translate(KEYWORD_STRIP).lower() if value.strip() else ""
        names = [sanitize(name) for name in names]
        for term in model["keywords"]:
            pattern = sanitize(expand(term, variables))
            if pattern and any(string_matches(pattern, name) for name in names):
                log("Info: Keyword matches found: " + term)
                return 1
        log("Info: No keyword match found")
        return 2
    if kind in (MOVIE,TV,SHOW):
        return lookup(kind,model,source_name or name,variables,Path(path).parent if path else None,log=log)
    if kind==EXISTS and not (provenance and model.get("file_name")==NFO_SIBLING):
        from native_variables import expand
        target = expand(model.get("file_name") or "",variables)
        if not target or target == str(path):
            if not path:
                raise ValueError("FileName not set")
            return 1 if Path(path).is_file() else 2
        try:
            if Path(target).is_absolute():
                root,parts = native_files.mapping(target)
            else:
                root,parts = Path(path).parent,native_files.relative_parts(target)
            if not parts:
                return 2
            with native_files.predicate_stat(root, parts) as (_, mode, _, _):
                return 1 if mode is None or stat.S_ISREG(mode) else 2
        except (ValueError,FileNotFoundError,NotADirectoryError):
            return 2
    with ExitStack() as stack:
        source_fd, filename = source_folder(stack, name, source_name, provenance)
        fd = source_fd
        target = Path(filename).stem + ".nfo"
        if kind==EXISTS:
            try:return 1 if stat.S_ISREG(os.stat(target,dir_fd=fd,follow_symlinks=False).st_mode) else 2
            except FileNotFoundError:return 2
        metadata = variables.get(LOOKUP_DETAILS, {})
        if "tv" in metadata:
            episodes = variables.get(EPISODE_ITEMS)
            if not episodes:
                return 2
            data = ("tv", metadata["tv"], list(episodes.values()))
        elif "movie" in metadata:
            data = ("movie", metadata["movie"], [metadata["movie"]])
        else:
            return 2
        from native_variables import expand
        body = nfo(data).decode("utf-8").strip()
        variables["NFO"] = '<?xml version="1.0" encoding="UTF-8" standalone="yes" ?>' + os.linesep + body
        requested = expand(model.get("destination_file") or "",variables)
        if requested.strip():
            target = requested
        if not native_files.leaf(target):
            raise ValueError("Invalid NFO destination filename")
        destination = expand(model.get("destination_path") or "",variables)
        fd, source_fd, filename = sidecar_folder(stack, name, destination, source_name, provenance)
        if source_fd is not None and target == filename and os.path.samestat(os.fstat(fd),os.fstat(source_fd)):
            raise ValueError("NFO destination overlaps the library source")
        temp=".noctiflux-"+uuid.uuid4().hex
        with os.fdopen(os.open(temp,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o644,dir_fd=fd),"wb") as file:
            try:
                file.write(variables["NFO"].encode("utf-8"));file.flush();os.fsync(file.fileno())
                os.replace(temp,target,src_dir_fd=fd,dst_dir_fd=fd)
            except BaseException:
                os.unlink(temp,dir_fd=fd)
                raise
        return 1
