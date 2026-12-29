"""Tell Lidarr, Readarr, Kodi, Navidrome and Audiobookshelf that a file has changed."""
from base64 import b64encode
from hashlib import md5
from http.client import HTTPException
import json
import secrets
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request

import media_connections
from native_arr import mapped_path, match_path
from native_jellyfin import parent_directory
from outbound_guard import reason, urlopen

SERVICES = {"lidarr.refresh": "Lidarr", "readarr.refresh": "Readarr", "kodi.refresh": "Kodi", "navidrome.refresh": "Navidrome",
            "audiobookshelf.refresh": "Audiobookshelf"}
TYPES = {
    "lidarr.refresh": ("Lidarr Refresh", 1, 2, 2, "fas fa-compact-disc"),
    "readarr.refresh": ("Readarr Refresh", 1, 2, 2, "fas fa-book"),
    "kodi.refresh": ("Kodi Refresh", 1, 2, 2, "fas fa-tv"),
    "navidrome.refresh": ("Navidrome Refresh", 1, 2, 2, "fas fa-music"),
    "audiobookshelf.refresh": ("Audiobookshelf Refresh", 1, 2, 2, "fas fa-headphones"),
}
MUSIC = frozenset("mp3 flac ogg opus m4a aac wav wma ape alac aiff wv mka".split())


def supports(kind, model):
    texts = {"server_url", "access_token"} | ({"user"} if SERVICES[kind] in media_connections.NAMED else set())
    pairs = model.get("mapping") or []
    return (set(model) <= {*texts, "mapping"} and all(model.get(key) is None or isinstance(model[key], str) for key in texts)
            and isinstance(pairs, list) and all(isinstance(pair, dict) and isinstance(pair.get("Key"), str)
                                                and (pair.get("Value") is None or isinstance(pair["Value"], str)) for pair in pairs))


def update(kind, model, path, is_directory=False, log=lambda message: None):
    """Start a scan. Returns 1 when the server accepted it, and 2 when it didn't."""
    service = SERVICES[kind]
    server, token, mapping = media_connections.resolve(service, model)
    server = server.strip().rstrip("/")
    if not server.startswith(("http://", "https://")):
        raise ValueError(f"Enter the {service} server address under Integrations")
    if not token and service != "Kodi":
        raise ValueError(f"{service} needs {'a password' if service == 'Navidrome' else 'an API key'}. Enter it under Integrations")
    user = media_connections.user(service, model, server) if service in media_connections.NAMED else ""

    def request(route, body=None, headers=None, method=None):
        req = Request(server + route, data=None if body is None else json.dumps(body).encode(), method=method,
                      headers={"Content-Type": "application/json", **(headers or {})})
        try:
            with urlopen(req, timeout=60) as response:
                return response.read()
        except HTTPError as error:
            error.close()
            if error.code in (401, 403):
                raise ValueError(f"{service} refused the sign-in") from error
            raise

    path = mapped_path(path, mapping)
    try:
        done = {"Lidarr": lidarr, "Readarr": readarr, "Kodi": kodi, "Navidrome": navidrome, "Audiobookshelf": audiobookshelf}[service](
            request, path, path if is_directory else parent_directory(path), user, token)
    except (OSError, ValueError, HTTPException) as error:
        log(f"Warning: {service} did not start a scan: " + reason(error))
        return 2
    log(f"Info: {service} is scanning {done}" if done else f"Info: No library in {service} holds {path}")
    return 1 if done else 2


def answer(raw, kind):
    found = json.loads(raw)
    if not isinstance(found, kind):
        raise ValueError("Unexpected answer")
    return found


def lidarr(request, path, folder, user, token):
    headers = {"X-Api-Key": token}
    artists = [entry for entry in answer(request("/api/v1/artist", headers=headers), list) if isinstance(entry, dict)]
    artist = match_path(artists, path, [])
    if artist is None:
        return None
    request("/api/v1/command", {"name": "RefreshArtist", "artistId": int(artist["id"])}, headers)
    return artist["path"]


def readarr(request, path, folder, user, token):
    headers = {"X-Api-Key": token}
    author = match_path([entry for entry in answer(request("/api/v1/author", headers=headers), list) if isinstance(entry, dict)], path, [])
    if author is None:
        return None
    request("/api/v1/command", {"name": "RefreshAuthor", "authorId": int(author["id"])}, headers)
    return author["path"]


def kodi(request, path, folder, user, token):
    library = "AudioLibrary" if path.rpartition(".")[2].lower() in MUSIC else "VideoLibrary"
    separator = "\\" if "\\" in folder and "/" not in folder else "/"
    directory = folder.rstrip("/\\") + separator  # Kodi only accepts a folder that ends this way.
    headers = {"Authorization": "Basic " + b64encode(f"{user}:{token}".encode()).decode()} if user or token else {}
    found = answer(request("/jsonrpc", {"jsonrpc": "2.0", "id": 1, "method": library + ".Scan",
                                        "params": {"directory": directory, "showdialogs": False}}, headers), dict)
    if found.get("result") != "OK":
        problem = found.get("error")
        raise ValueError(problem.get("message") if isinstance(problem, dict) else "Unexpected answer")
    return directory


def navidrome(request, path, folder, user, token):
    salt = secrets.token_hex(8)
    # The Subsonic API asks for this digest instead of the password.
    query = urlencode({"u": user, "t": md5((token + salt).encode(), usedforsecurity=False).hexdigest(), "s": salt,
                       "v": "1.16.1", "c": "Noctiflux", "f": "json"})
    found = answer(request("/rest/startScan.view?" + query), dict).get("subsonic-response")
    if not isinstance(found, dict) or found.get("status") != "ok":
        problem = found.get("error") if isinstance(found, dict) else None
        raise ValueError(problem.get("message") if isinstance(problem, dict) else "Unexpected answer")
    return "its library"


def audiobookshelf(request, path, folder, user, token):
    headers = {"Authorization": "Bearer " + token}
    libraries = answer(request("/api/libraries", headers=headers), dict).get("libraries")
    folders = [{"path": place["fullPath"], "id": entry["id"], "name": entry.get("name")}
               for entry in libraries or [] for place in entry.get("folders") or []]
    library = match_path(folders, path, [])
    if library is None:
        return None
    request(f"/api/libraries/{quote(library['id'], safe='')}/scan", headers=headers, method="POST")
    return library["name"]
