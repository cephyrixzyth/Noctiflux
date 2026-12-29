"""Ask qBittorrent and SABnzbd about the download a file came from, and tidy it up afterwards."""
from http.client import HTTPException
import json
import os
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request

import plugin_settings
from native_arr import mapped_path, match_path
from outbound_guard import reason, urlopen

CHECK, FINISH = "download.check", "download.finish"
TYPES = {CHECK: ("Download Check", 1, 3, 3, "fas fa-cloud-download-alt"),
         FINISH: ("Finish Download", 1, 2, 2, "fas fa-check-double")}
PROGRAMS = ("qBittorrent", "SABnzbd")
DONE, BUSY, UNKNOWN = 1, 2, 3
ANSWER = 64 * 1024 * 1024


class DownloadError(ValueError):
    pass


def supports(kind, model):
    if model.get("program", PROGRAMS[0]) not in PROGRAMS:
        return False
    if kind == CHECK:
        return set(model) <= {"program", "shared"} and type(model.get("shared", False)) is bool
    action, category = model.get("action", "remove"), model.get("category")
    return (set(model) <= {"program", "action", "category"} and action in ("remove", "stop", "category")
            and (category is None or isinstance(category, str)) and (action != "category" or bool((category or "").strip())))


def provider(node):
    """The connection a blueprint step needs, or None."""
    return (node.get("model") or {}).get("program", PROGRAMS[0]) if node.get("native") in TYPES else None


class Program:
    def __init__(self, name):
        saved = plugin_settings.current(name)
        prefix = "NOCTIFLUX_" + name.upper() + "_"
        self.name = name
        self.server = (saved.get("server_url") or os.environ.get(prefix + "SERVER") or "").strip().rstrip("/")
        self.mapping = saved.get("mapping") or json.loads(os.environ.get(prefix + "MAPPING") or "[]")
        self.saved, self.prefix = saved, prefix
        if not self.server.startswith(("http://", "https://")):
            raise DownloadError(f"Enter the {name} server address under Integrations")

    def setting(self, field, variable):
        return self.saved.get(field) or os.environ.get(self.prefix + variable) or ""

    def request(self, route, values=None, headers=None):
        request = Request(self.server + route, data=None if values is None else urlencode(values).encode(), headers=headers or {})
        try:
            with urlopen(request, timeout=60) as response:
                raw = response.read(ANSWER + 1)
                if len(raw) > ANSWER:
                    raise DownloadError(f"{self.name} sent too much")
                return raw, response.headers
        except HTTPError as error:
            error.close()
            if error.code in (401, 403):
                raise DownloadError(f"{self.name} refused the sign-in") from error
            raise

    def find(self, path):
        """The download that holds the file. The most exact folder wins."""
        return match_path([entry for entry in self.downloads() if entry["path"]], mapped_path(path, self.mapping), [])


class QBittorrent(Program):
    """https://github.com/qbittorrent/qBittorrent/wiki, web API version 2"""

    def __init__(self):
        super().__init__("qBittorrent")
        self.headers = {"Referer": self.server, "Origin": self.server}
        user, password = self.setting("user", "USER"), self.setting("access_token", "PASSWORD")
        if user or password:
            raw, headers = self.request("/api/v2/auth/login", {"username": user, "password": password}, self.headers)
            cookie = (headers.get("Set-Cookie") or "").partition(";")[0]
            if raw.strip() == b"Fails." or not cookie:
                raise DownloadError("qBittorrent refused the sign-in")
            self.headers["Cookie"] = cookie

    def ask(self, route, values=None):
        return self.request("/api/v2/" + route, values, self.headers)[0]

    def downloads(self):
        found = json.loads(self.ask("torrents/info"))
        if not isinstance(found, list):
            raise DownloadError("Unexpected answer from qBittorrent")
        for entry in found:
            # While a file is still being fetched it can be in another folder, which "content_path" tells too.
            complete = entry.get("progress") == 1 and not str(entry.get("state")).startswith(("moving", "checking", "missing", "error"))
            yield {"path": entry.get("content_path") or "", "id": entry["hash"], "name": entry.get("name") or "", "complete": complete,
                   "shared": complete and entry.get("state") in ("pausedUP", "stoppedUP")}

    def remove(self, entry):
        self.ask("torrents/delete", {"hashes": entry["id"], "deleteFiles": "false"})

    def stop(self, entry):
        try:
            self.ask("torrents/stop", {"hashes": entry["id"]})
        except HTTPError as error:
            if error.code != 404:
                raise
            self.ask("torrents/pause", {"hashes": entry["id"]})  # Its name before version 5.

    def categorize(self, entry, category):
        try:
            self.ask("torrents/createCategory", {"category": category})
        except HTTPError as error:
            if error.code != 409:  # It is there already.
                raise
        self.ask("torrents/setCategory", {"hashes": entry["id"], "category": category})


class SABnzbd(Program):
    """https://sabnzbd.org/wiki/advanced/api"""

    def __init__(self):
        super().__init__("SABnzbd")
        self.key = self.setting("api_key", "API_KEY")
        if not self.key:
            raise DownloadError("SABnzbd needs an API key. Enter it under Integrations")

    def ask(self, mode, **values):
        found = json.loads(self.request("/api", {"mode": mode, "output": "json", "apikey": self.key, **values})[0])
        if not isinstance(found, dict) or found.get("status") is False:
            raise DownloadError("SABnzbd: " + str(found.get("error") if isinstance(found, dict) else "Unexpected answer"))
        return found

    def downloads(self):
        start = 0
        while True:
            history = self.ask("history", start=start, limit=500)["history"]
            slots = history.get("slots") or []
            for slot in slots:
                complete = slot.get("status") == "Completed"
                yield {"path": slot.get("storage") or slot.get("path") or "", "id": slot["nzo_id"], "name": slot.get("name") or "",
                       "complete": complete, "shared": complete}
            start += len(slots)
            if not slots or start >= int(history.get("noofslots") or 0):
                return

    def remove(self, entry):
        self.ask("history", name="delete", value=entry["id"], del_files=0, archive=0)

    def stop(self, entry):
        raise DownloadError("SABnzbd has nothing to stop once a download is complete. Choose to remove it from the list")

    def categorize(self, entry, category):
        raise DownloadError("SABnzbd cannot change the category of a finished download. Choose to remove it from the list")


def run(kind, model, path, log=lambda message: None):
    name = model.get("program", PROGRAMS[0])
    try:
        program = QBittorrent() if name == "qBittorrent" else SABnzbd()
        entry = program.find(path)
        if entry is None:
            log(f"Info: {name} has no download that holds {path}")
            return UNKNOWN if kind == CHECK else 2
        if kind == CHECK:
            ready = entry["shared" if model.get("shared") else "complete"]
            log(f"Info: {entry['name']} is " + ("finished" if ready else "still being shared" if entry["complete"] else "not complete yet"))
            return DONE if ready else BUSY
        action = model.get("action", "remove")
        if action == "remove":
            program.remove(entry)
        elif action == "stop":
            program.stop(entry)
        else:
            program.categorize(entry, model["category"].strip())
    except DownloadError:
        raise
    except (OSError, ValueError, KeyError, TypeError, HTTPException) as error:
        # Without an answer nobody knows whether the download is finished, so the job must not go on as if it were.
        raise DownloadError(f"{name} did not answer as expected: " + reason(error)) from error
    log(f"Info: {entry['name']}: " + {"remove": "removed from the list. Its files are still there", "stop": "stopped", "category": "moved to its new category"}[action])
    return 1
