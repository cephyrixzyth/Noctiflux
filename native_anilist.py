"""AniList show lookup for workflows."""
import json
import variable_names
from http.client import HTTPException
from pathlib import Path
import re
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from native_tmdb import series_lookup_title

KIND = "meta.anime_lookup"
ENDPOINT = "https://graphql.anilist.co"
QUERY = """query ($search: String) {
  Media(search: $search, type: ANIME) {
    title { romaji english native }
    description startDate { year } averageScore
  }
}"""


def media_fields(obj):
    if not isinstance(obj, dict):
        raise ValueError("Expected AniList object")
    return {key.lower(): value for key, value in obj.items()}


def integer_field(value):
    if type(value) is not int or not -(2**31) <= value < 2**31:
        raise ValueError("Expected AniList integer")
    return value


def execute(model, source, variables, log):
    path=Path(str(source).replace("\\","/"))
    use_folder=bool(model.get("use_folder_name"))
    folder=path.parent
    season=bool(re.match(r"(?i)^(season|staffel|saison|specials|s\d+)",folder.name))
    query,_=series_lookup_title(path.stem,folder.parent if season else folder,season,use_folder)
    if not query.strip():
        query=str(folder) if use_folder else path.stem
        if re.search(r" Episode \d+",query):
            query=query.split(" Episode ",1)[0]
    log("Info: Full File Name: "+str(source))
    log("Info: Use Folder Name: "+str(use_folder))
    log("Info: Lookup Name: "+query)
    if not query.strip():
        log("Warning: Failed ot get lookup name from: "+str(source))
        return 2
    payload=json.dumps({"query":QUERY,"variables":{"search":query}}).encode()
    request=Request(ENDPOINT,data=payload,headers={"Content-Type":"application/json; charset=utf-8"})
    try:
        with urlopen(request,timeout=30) as response:
            show=json.load(response)["data"]["Media"]
        show = media_fields(show)
        titles = media_fields(show["title"])
        date = media_fields(show["startdate"])
        english, native, romaji = (titles.get(k) for k in ("english", "native", "romaji"))
        description = show.get("description")
        if any(value is not None and not isinstance(value, str)
               for value in (english, native, romaji, description)):
            raise ValueError("Expected AniList string")
        score = show.get("averagescore")
        values = {"Title": english or native or romaji, "TitleRomaji": romaji,
                  "TitleEnglish": english, "TitleNative": native,
                  "Year": integer_field(date.get("year", 0)), "Description": description,
                  "Score": None if score is None else integer_field(score)}
    except (OSError,HTTPException,ValueError,TypeError,AttributeError,KeyError) as error:
        if isinstance(error,HTTPError):
            try:
                detail = error.read().decode("utf-8", errors="replace")
            except (OSError, HTTPException):
                detail = str(error)
            finally:
                error.close()
            log("Error: Error fetching data from AniList: " + detail)
        else:
            log("Error: Exception occurred: " + str(error))
        log(f"Warning: TV Show '{query}' not found.")
        return 2
    variables.update({"show."+variable_names.snake(key):value for key,value in values.items()})
    variables["VideoMetadata"]=values
    log(f"Info: Found TV Show: {values['Title']} ({values['Year']})")
    return 1
