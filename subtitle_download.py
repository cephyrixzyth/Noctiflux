"""Find subtitles for a video on OpenSubtitles.com and save them beside it."""
from contextlib import ExitStack
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import struct
import threading
import time
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request
import uuid

import child_process
import native_files
import native_tmdb
import outbound_guard
import plugin_settings
from native_variables import expand

DOWNLOAD = "subtitle.download"
TYPES = {DOWNLOAD: ("Download Subtitles", 1, 2, 2, "fas fa-closed-captioning")}
PROVIDER = "OpenSubtitles"
API = "https://api.opensubtitles.com/api/v1"
LANGUAGE = re.compile(r"[a-z]{2}(?:-[a-z]{2})?")
HASHED = 64 * 1024
LARGEST = 10 * 1024 * 1024
SESSION_SECONDS = 6 * 3600
_sessions, _session_lock = {}, threading.Lock()


def supports(kind, model):
    languages = model.get("languages")
    return (kind == DOWNLOAD and set(model) <= {"languages", "hearing_impaired", "match_title", "replace_existing", "destination_path"}
            and (languages is None or isinstance(languages, list) and all(isinstance(code, str) for code in languages))
            and model.get("hearing_impaired") in (None, "any", "avoid", "prefer")
            and (model.get("destination_path") is None or isinstance(model["destination_path"], str))
            and all(type(model.get(name, False)) is bool for name in ("match_title", "replace_existing")))


def movie_hash(path):
    """The size plus the first and last 64 KB, added up as 64-bit numbers. None for files too short for it."""
    size = path.stat().st_size
    if size < 2 * HASHED:
        return None
    total = size
    with path.open("rb") as reader:
        for start in (0, size - HASHED):
            reader.seek(start)
            total += sum(struct.unpack(f"<{HASHED // 8}Q", reader.read(HASHED)))
    return f"{total & 0xFFFFFFFFFFFFFFFF:016x}"


class Client:
    def __init__(self, config, version="1"):
        self.base, self.token = API, None
        self.headers = {"Api-Key": config["api_key"].strip(), "User-Agent": "Noctiflux v" + version,
                        "Accept": "application/json", "Content-Type": "application/json"}
        user, password = (config.get("username") or "").strip(), config.get("password") or ""
        if not user or not password:
            return
        with _session_lock:  # The service allows one sign-in per second, so jobs share one.
            known = _sessions.get((user, password))
            if known is None or known[0] < time.monotonic():
                answer = self.call("login", body={"username": user, "password": password})
                host = answer.get("base_url") or ""
                # A paying account gets its own address. Its token goes to no other company.
                base = f"https://{host}/api/v1" if re.fullmatch(r"[a-z0-9-]+\.opensubtitles\.com", host) else API
                known = _sessions[user, password] = (time.monotonic() + SESSION_SECONDS, base, answer.get("token"))
        self.key, (_, self.base, self.token) = (user, password), known

    def call(self, endpoint, params=None, body=None):
        # The service redirects a search whose settings are not in its own order, so sort them.
        address = f"{self.base}/{endpoint}" + ("?" + urlencode(sorted(params.items()), safe=",") if params else "")
        headers = {**self.headers, **({"Authorization": "Bearer " + self.token} if self.token else {})}
        for attempt in range(4):
            child_process.check_cancelled()
            request = Request(address, None if body is None else json.dumps(body).encode(), headers)
            try:
                with outbound_guard.build_opener().open(request, timeout=30) as response:
                    result = json.loads(response.read(LARGEST))
                if not isinstance(result, dict):
                    raise ValueError("unexpected reply")
                return result
            except HTTPError as error:
                with error:
                    if error.code in (429, 502, 503, 504) and attempt < 3:
                        wait = error.headers.get("Retry-After") or ""
                        time.sleep(min(int(wait) if wait.isdigit() else 2 ** attempt, 15))
                        continue
                    raise ValueError(self.refusal(error, endpoint)) from None
            except (OSError, HTTPException, ValueError) as error:
                raise ValueError(f"{PROVIDER} could not be reached: {outbound_guard.reason(error)}") from None

    def refusal(self, error, endpoint):
        try:
            answer = json.loads(error.read(64 * 1024))
            detail = answer.get("message") or "; ".join(map(str, answer.get("errors") or []))
        except (OSError, HTTPException, ValueError, AttributeError):
            answer, detail = {}, ""
        if error.code == 401:
            with _session_lock:
                _sessions.pop(getattr(self, "key", None), None)
        if error.code == 406 and endpoint == "download":
            again = answer.get("reset_time")
            return f"The daily number of downloads from {PROVIDER} is used up" + (f". More in {again}" if again else "")
        reason = {401: "refused the user name or password", 403: "refused the API key"}.get(error.code, f"answered with HTTP {error.code}")
        return f"{PROVIDER} {reason}" + (f": {detail[:300]}" if detail else "")

    def subtitle(self, number):
        link = self.call("download", body={"file_id": number, "sub_format": "srt"}).get("link")
        if not isinstance(link, str) or urlsplit(link).scheme != "https":
            raise ValueError(f"{PROVIDER} gave no address for the subtitles")
        try:
            # Someone else's address: it gets neither the key nor the token.
            request = Request(link, headers={"User-Agent": self.headers["User-Agent"]})
            with outbound_guard.urlopen(request, timeout=30) as response:
                raw = response.read(LARGEST + 1)
        except (OSError, HTTPException, ValueError) as error:
            raise ValueError(f"The subtitles could not be downloaded: {outbound_guard.reason(error)}") from None
        if len(raw) > LARGEST or b"-->" not in raw:
            raise ValueError(f"{PROVIDER} sent something that is not a subtitle file")
        return raw


def describe(source):
    """What to search for when nobody knows the file itself: the title with its year or episode."""
    path = Path(source)
    episode = native_tmdb.EPISODE.search(path.stem)
    if episode:
        folder = path.parent
        if re.match(r"(?i)(season|staffel|saison|specials|s\d+)", folder.name):
            folder = folder.parent
        title, _ = native_tmdb.series_lookup_title(path.stem, folder, False, False)
        title = title or folder.name
        season, number = (int(value) for value in (episode[1] or episode[3], episode[2] or episode[4]))
        return {"query": title.lower(), "season_number": season, "episode_number": number} if title else None
    title, year = native_tmdb.movie_lookup_name(native_tmdb.strip_series_tags(path.stem))
    if not title:
        return None
    return {"query": title.lower(), "type": "movie", **({"year": year} if year else {})}


def choose(rows, language, hearing, by_hash):
    """The best answer: made for exactly this file, then by the wish for sound descriptions, trust and popularity."""
    found = []
    for row in rows:
        about = row.get("attributes") or {}
        files = about.get("files") or []
        # A film in two parts has two files, which would not fit one video.
        if len(files) != 1 or (about.get("language") or "").lower() != language or not files[0].get("file_id"):
            continue
        if (by_hash and not about.get("moviehash_match") or about.get("foreign_parts_only")
                or about.get("machine_translated") or about.get("ai_translated")):
            continue
        described = bool(about.get("hearing_impaired"))
        found.append(((described == (hearing == "prefer") if hearing in ("avoid", "prefer") else True,
                       bool(about.get("from_trusted")), about.get("download_count") or 0), files[0]["file_id"], about.get("release") or ""))
    return max(found, default=None)


def run(model, path, name, variables, source_name=None, provenance=None, log=lambda message: None):
    languages = list(dict.fromkeys(code.strip().lower() for code in model.get("languages") or [] if code.strip()))
    if not languages:
        raise ValueError("Enter at least one language")
    if wrong := [code for code in languages if not LANGUAGE.fullmatch(code)]:
        raise ValueError(f"Use two-letter language codes such as en or pt-br, not {', '.join(wrong)}")
    config = plugin_settings.current(PROVIDER)
    if not (config.get("api_key") or "").strip():
        raise ValueError(f"Enter an API key for {PROVIDER} under Integrations")
    original = Path(provenance["root"], provenance["relative"]) if provenance else Path(source_name or name)
    with ExitStack() as stack:
        folder, _, _ = native_tmdb.sidecar_folder(stack, name, expand(model.get("destination_path") or "", variables),
                                                  source_name, provenance, what="subtitle")
        wanted = {}
        for language in languages:
            target = f"{original.stem}.{language}.srt"
            if not native_files.leaf(target):
                raise ValueError("The file name cannot be used for subtitles")
            if not model.get("replace_existing"):
                try:
                    os.stat(target, dir_fd=folder, follow_symlinks=False)
                    log(f"Info: {target} is already there")
                    continue
                except FileNotFoundError:
                    pass
            wanted[language] = target
        if not wanted:
            return 2
        # The service knows released files, so the untouched original is worth more than the working file.
        digest = None
        for candidate in (variables.get("file.original.path"), path):
            try:
                if candidate and (digest := movie_hash(Path(str(candidate)))):
                    break
            except OSError:
                continue
        client = Client(config)
        searches = [({"moviehash": digest}, True)] if digest else []
        about = describe(original) if model.get("match_title", True) else None
        if about:
            searches.append((about, False))
        saved = 0
        for search, by_hash in searches:
            if not wanted:
                break
            rows = client.call("subtitles", {**search, "languages": ",".join(sorted(wanted)), "ai_translated": "exclude",
                                             "order_by": "download_count"}).get("data") or []
            for language in list(wanted):
                best = choose(rows, language, model.get("hearing_impaired"), by_hash)
                if best is None:
                    continue
                target = wanted.pop(language)
                write(folder, target, client.subtitle(best[1]))
                saved += 1
                log(f"Info: Saved {target} ({'made for this file' if by_hash else 'found by title'}: {best[2]})")
        for language in wanted:
            log(f"Info: No subtitles found in {language}")
        return 1 if saved else 2


def write(folder, target, raw):
    temporary = ".noctiflux-" + uuid.uuid4().hex
    try:
        with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644, dir_fd=folder), "wb") as output:
            output.write(raw)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, target, src_dir_fd=folder, dst_dir_fd=folder)
    except BaseException:
        try:
            os.unlink(temporary, dir_fd=folder)
        except FileNotFoundError:
            pass
        raise
