"""Jellyfin library updater for native documents."""
import json
import media_connections
import re
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request

from ordinal_case import ORDINAL_CASE
from outbound_guard import reason, urlopen

KIND="jellyfin.refresh"
EMBY="emby.refresh"
ITEMS="Items?Recursive=true&Fields=Path&IncludeItemTypes=Movie,Episode,Series,Season,Video,MusicVideo&EnableImages=false&EnableUserData=false&EnableTotalRecordCount=false"


def supports(model):
    return (isinstance(model,dict) and set(model)<= {"server_url","access_token","mapping"}
            and all(isinstance(model.get(k) or "",str) for k in ("server_url","access_token"))
            and isinstance(model.get("mapping") or [],list)
            and all(isinstance(pair,dict) and isinstance(pair.get("Key"),str) and (isinstance(pair.get("Value"),str) or pair.get("Value") is None)
                    for pair in model.get("mapping") or []))


def parent_directory(path):
    separator=chr(92) if path.startswith(chr(92)) or re.match(r"^[a-zA-Z]:\\",path) else "/"
    split=path.rfind(separator)
    return path[:split] if split>0 else path


def response_items(body):
    payload = json.loads(body)
    if not isinstance(payload, dict) or not isinstance(payload.get("Items"), list):
        raise ValueError("Expected an Items array")
    for entry in payload["Items"]:
        if not isinstance(entry, dict):
            raise ValueError("Expected a media item object")
        yield entry


def string_property(entry, key):
    value = entry.get(key)
    if value is not None and not isinstance(value, str):
        raise ValueError(f"Expected a string for {key}")
    return value


def find_item(items,path,is_directory):
    candidates=[path] if is_directory else [path,parent_directory(path)]
    def normalize(value):
        return value.replace(chr(92),"/").rstrip("/")
    entries = []
    for entry in items:
        actual = string_property(entry, "Path")
        if actual:
            entries.append((normalize(actual).translate(ORDINAL_CASE), string_property(entry, "Id")))
    for candidate in candidates:
        target=normalize(candidate).translate(ORDINAL_CASE)
        for actual, item_id in entries:
            if actual == target and item_id is not None:
                return item_id
    return None


def update(model,path,is_directory=False,kind=KIND,log=lambda message: None):
    service="Emby" if kind==EMBY else "Jellyfin"
    server, token, pairs = media_connections.resolve(service, model)
    server = server.strip().rstrip("/")
    if not server or not token.strip():
        raise ValueError(f"{service} server and access token are required")
    if not server.startswith(("https://","http://")):
        raise ValueError(f"Expected an HTTP {service} server URL")
    for pair in pairs:
        if pair["Key"]:
            path=path.replace(pair["Key"],pair.get("Value") or "")
    headers={"Authorization":f'MediaBrowser Token="{token}"'}
    if kind==EMBY:
        headers={"X-MediaBrowser-Token":token}
    def request(route,body=None,method="GET"):
        request_headers = headers if body is None else {**headers, "Content-Type": "application/json; charset=utf-8"}
        req = Request(server+"/"+route, data=body, headers=request_headers, method=method)
        try:
            with urlopen(req,timeout=30) as response:
                return response.read()
        except HTTPError as error:
            error.close()
            raise
    if kind==EMBY:
        target=path if is_directory else parent_directory(path)
        try:
            items=response_items(request("Items?Recursive=true&Fields=Path&Path="+quote(target,safe="")))
            expected=target.replace(chr(92),"/").translate(ORDINAL_CASE)
            for entry in items:
                value=string_property(entry, "Path")
                if isinstance(value,str) and value.replace(chr(92),"/").translate(ORDINAL_CASE)==expected and "Id" in entry:
                    if not isinstance(entry["Id"], str):
                        return 2
                    request("Items/"+quote(entry["Id"],safe="")+"/Refresh?MetadataRefreshMode=FullRefresh",method="POST")
                    return 1
            log("Info: Emby does not list this file")
        except (ValueError,OSError,HTTPException) as error:
            log("Warning: Could not reach Emby: " + reason(error))
        return 2
    try:
        item=find_item(response_items(request(ITEMS)),path,is_directory)
    except (ValueError,OSError,HTTPException) as error:
        log("Warning: Could not search Jellyfin: " + reason(error))
        item=None
    try:
        if item is not None:
            request("Items/"+quote(item,safe="")+"/Refresh?MetadataRefreshMode=FullRefresh&ReplaceAllMetadata=true",method="POST")
        else:
            request("Library/Media/Updated",json.dumps({"Updates":[{"Path":path,"UpdateType":"Modified"}]},separators=(",",":")).encode(),method="POST")
        return 1
    except (OSError,ValueError,HTTPException) as error:
        log("Warning: Could not reach Jellyfin: " + reason(error))
        return 2
