"""Resolve Emby playback links using the configured server and account."""
import json
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request

import media_connections
from outbound_guard import build_opener


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def request_json(client, server, token, endpoint, params=()):
    url = server + endpoint
    if params:
        url += "?" + urlencode(params)
    request = Request(url, headers={"X-Emby-Token": token, "Accept": "application/json"})
    with client.open(request, timeout=10) as response:
        raw = response.read(4 * 1024 * 1024 + 1)
    if len(raw) > 4 * 1024 * 1024:
        raise ValueError("Emby response is too large")
    return json.loads(raw)


def first_item_id(item_list):
    if isinstance(item_list, list) and item_list and isinstance(item_list[0], dict):
        return safe_id(item_list[0].get("Id"))
    return None


def safe_id(value):
    return str(value) if type(value) in (str,int) and value != "" else None


def playback_url(con, path, meta_id):
    if not path or not isinstance(path,str):
        return None
    config = media_connections.settings("Emby", con)
    server = config["server_url"].strip().rstrip("/")
    token = config["access_token"]
    user = config.get("user", "").strip()
    base = urlsplit(server)
    if not server or not token or not user or base.scheme not in ("http","https") or not base.hostname:
        return None
    for pair in config["mapping"]:
        if pair["Key"]:
            path = path.replace(pair["Key"], pair["Value"])
    client = build_opener(_NoRedirect)
    try:
        user_id = first_item_id(request_json(client,server,token,"/Users",{"Name":user}))
        if not user_id:
            return None
        info = request_json(client,server,token,"/System/Info")
        server_id = safe_id(info.get("Id")) if isinstance(info,dict) else None
        if not server_id:
            return None
        endpoint = "/Users/" + quote(user_id,safe="") + "/Items"
        item = None
        if isinstance(meta_id,str) and meta_id.startswith("tmdb-"):
            tail = meta_id.removeprefix("tmdb-")
            if tail.isascii() and tail.isdecimal() and len(tail)<=10 and int(tail)<=2**31-1:
                try:
                    result = request_json(client, server, token, endpoint,
                                          {"Recursive":"true","SearchTerm":str(int(tail))})
                    item = first_item_id(result.get("Items")) if isinstance(result,dict) else None
                except (ValueError,OSError):
                    pass
        if not item:
            result = request_json(client, server, token, endpoint, {"Recursive":"true","Path":path})
            item = first_item_id(result.get("Items")) if isinstance(result,dict) else None
        if item:
            return server + "/web/index.html#!/item?" + urlencode({"id":item,"serverId":server_id})
    except (ValueError,OSError):
        return None
    return None
