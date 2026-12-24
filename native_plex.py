"""Plex library section refresh and item analysis."""
import json
import ssl
import unicodedata
import media_connections
from http.client import HTTPException
from urllib.parse import quote
from urllib.request import Request
from xml.etree import ElementTree

from outbound_guard import reason, urlopen

UPDATER="plex.refresh"
ANALYZE="plex.analyze"


_JSON_FIELDS = {key.lower(): key for key in
                ("MediaContainer", "Directory", "Metadata", "Location", "Media", "Part", "key", "ratingKey", "path", "file")}


def container(body):
    if not body.lstrip().startswith(b"<"):
        def fields(obj):
            return {_JSON_FIELDS.get(key.lower(), key): value for key, value in obj.items()}
        parsed = json.loads(body, object_hook=fields)
        if not isinstance(parsed, dict) or not isinstance(parsed.get("MediaContainer"), dict):
            raise ValueError("Expected Plex MediaContainer")
        return parsed["MediaContainer"]
    root=ElementTree.fromstring(body)
    directories=[]
    metadata=[]
    for node in root:
        item=dict(node.attrib)
        if node.tag=="Directory":
            directories.append({**item,"Location":[dict(loc.attrib) for loc in node.findall("Location")]})
        item["Media"]=[{"Part":[dict(part.attrib) for part in media.findall("Part")]} for media in node.findall("Media")]
        if "ratingKey" in item:
            metadata.append(item)
    return {"Directory":directories,"Metadata":metadata}


def select_section(sections, directory):
    def compare_path(path):
        return unicodedata.normalize("NFC", "İ".join(part.lower() for part in path.replace(chr(92), "/").split("İ")))

    target = compare_path(directory).removesuffix("/")
    best = None
    longest = -1
    for section in sections:
        for location in section.get("Location") or []:
            path = location.get("path")
            if isinstance(path, str) and target.startswith(compare_path(path)):
                length = len(path.encode("utf-16-le", "surrogatepass"))
                if length > longest:
                    longest, best = length, section
    return best


def execute(kind,model,path,is_directory,log=lambda message: None):
    server, token, mappings = media_connections.resolve("Plex", model)
    server = server.strip().rstrip("/")
    if not server.startswith(("http://","https://")) or not token.strip():
        log("Warning: Plex needs a server address and an access token")
        return 2
    normalized=path.replace(chr(92),"/")
    directory=path if is_directory else normalized.rpartition("/")[0]
    for pair in mappings:
        if pair["Key"]:
            directory=directory.replace(pair["Key"],pair.get("Value") or "")
    tls = {}
    if server.lower().startswith("https://") and media_connections.current("Plex").get("ignore_certificate_errors", False):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        tls["context"] = context
    def request(route,method="GET"):
        # Sent as a header: addresses end up in server and proxy logs.
        headers={"X-Plex-Token":token.strip()}
        with urlopen(Request(server+"/"+route.lstrip("/"),headers=headers,method=method),timeout=30,**tls) as response:
            return response.read()
    def matching_keys(route, depth, target):
        matches = []
        try:
            data = container(request(route))
            for item in data.get("Metadata") or []:
                if item is None:
                    continue
                media = item.get("Media") or []
                if media:
                    for track in media:
                        if any((part.get("file") or "").replace(chr(92), "/").casefold() == target
                               for part in track.get("Part") or []):
                            matches.append(item.get("ratingKey"))
                elif item.get("key") and depth < 10:
                    matches.extend(matching_keys(item["key"], depth + 1, target))
        except (OSError, HTTPException, ValueError, AttributeError, TypeError, ElementTree.ParseError) as error:
            log("Warning: Could not read a Plex library: " + reason(error))
            return []
        return matches
    try:
        sections=container(request("library/sections")).get("Directory") or []
        section = select_section(sections, directory)
        if section is None:
            log("Info: No Plex library contains " + directory)
            return 2
        route = "library/sections/" + quote(str(section.get("key") or ""), safe="")
        if kind==UPDATER:
            request(route+"/refresh?path="+quote(directory,safe=""))
        else:
            target = (directory + "/" + normalized.rpartition("/")[2]).replace(chr(92), "/").casefold()
            keys = matching_keys(route+"/all?includeCollections=1&includeAdvanced=1", 0, target)
            key = keys[0] if keys else None
            if not key:
                log("Info: Plex does not list this file")
                return 2
            request("library/metadata/"+quote(str(key),safe="")+"/analyze","PUT")
        return 1
    except (OSError,HTTPException,ValueError,ElementTree.ParseError) as error:
        log("Warning: Could not reach Plex: " + reason(error))
        return 2
