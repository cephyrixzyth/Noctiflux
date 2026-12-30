"""TheTVDB lookups, and trailers and posters for films that a lookup has recognized."""
from contextlib import ExitStack
from http.client import HTTPException
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request

import child_process
import native_files
import native_tmdb
import plugin_settings
from outbound_guard import reason, urlopen

TVDB, TRAILER, POSTER = "meta.tvdb_lookup", "meta.save_trailer", "meta.save_poster"
TYPES = {TVDB: ("TVDB Lookup", 1, 2, 3, "fas fa-tv"), TRAILER: ("Save Trailer", 1, 2, 2, "fas fa-film"), POSTER: ("Save Poster", 1, 2, 2, "fas fa-image")}
PROVIDERS = {TVDB: "TheTVDB", **dict.fromkeys((native_tmdb.MOVIE, native_tmdb.SHOW, native_tmdb.TV, TRAILER, POSTER), "TMDB")}
ORDERS = {"aired": "default", "dvd": "dvd", "absolute": "absolute"}
BADGES = ("resolution", "hdr", "sound")
HEIGHTS = (720, 1080, 2160)
LANGUAGE = re.compile(r"[a-z]{3}")
ANSWER = 32 * 1024 * 1024


def supports(kind, model):
    text = lambda *fields: all(model.get(name) is None or isinstance(model[name], str) for name in fields)
    flag = lambda *fields: all(type(model.get(name, False)) is bool for name in fields)
    if kind == TVDB:
        return set(model) <= {"use_folder_name", "language", "order"} and flag("use_folder_name") and text("language") and model.get("order", "aired") in ORDERS
    if kind == TRAILER:
        return set(model) <= {"destination_path", "language", "height"} and text("destination_path", "language") and model.get("height", 1080) in HEIGHTS
    return (set(model) <= {"destination_path", "name", "replace_existing", *BADGES} and text("destination_path") and flag("replace_existing", *BADGES)
            and model.get("name", "file") in ("file", "folder"))


# TheTVDB

_tokens = {}
_signing = threading.Lock()


class TVDBSource:
    """Answers native_tmdb's questions from TheTVDB, in the same shape. https://github.com/thetvdb/v4-api"""

    name = "tvdb"
    BASE = "https://api4.thetvdb.com/v4"

    def __init__(self, language, order):
        config = plugin_settings.current("TheTVDB")
        self.key = (config.get("api_key") or os.environ.get("NOCTIFLUX_TVDB_API_KEY") or "").strip()
        self.pin = (config.get("pin") or os.environ.get("NOCTIFLUX_TVDB_PIN") or "").strip()
        if not self.key:
            raise ValueError("Enter an API key for TheTVDB under Integrations")
        self.language, self.order = language, ORDERS[order]

    def request(self, route, body=None, token=None):
        headers = {"Accept": "application/json", "Content-Type": "application/json", **({"Authorization": "Bearer " + token} if token else {})}
        request = Request(self.BASE + route, data=None if body is None else json.dumps(body).encode(), headers=headers)
        with urlopen(request, timeout=30) as response:
            return json.loads(response.read(ANSWER)).get("data")

    def token(self, renew=False):
        with _signing:
            saved = _tokens.get((self.key, self.pin))
            if saved and not renew and saved[0] > time.time():
                return saved[1]
            token = self.request("/login", {"apikey": self.key, **({"pin": self.pin} if self.pin else {})})["token"]
            _tokens[self.key, self.pin] = (time.time() + 7 * 86400, token)  # It is good for a month.
            return token

    def ask(self, route):
        try:
            try:
                return self.request(route, token=self.token())
            except HTTPError as error:
                error.close()
                if error.code != 401:
                    raise
                return self.request(route, token=self.token(renew=True))
        except HTTPError as error:
            error.close()
            if error.code == 404:
                return None
            raise native_tmdb.TMDBRequestError("TheTVDB refused the API key" if error.code == 401 else f"TheTVDB returned HTTP {error.code}") from None
        except (OSError, HTTPException, ValueError, KeyError, TypeError, AttributeError) as error:
            raise native_tmdb.TMDBRequestError(reason(error)) from error

    def translated(self, route, entry):
        """The name and the description in the wanted language, as far as there are any."""
        words = self.ask(f"{route}/translations/{self.language}") or {} if self.language in (entry.get("nameTranslations") or []) + (entry.get("overviewTranslations") or []) else {}
        return {"name": words.get("name") or entry.get("name"), "overview": words.get("overview") or entry.get("overview")}

    def __call__(self, endpoint, **params):
        parts = endpoint.strip("/").split("/")
        if parts == ["search", "tv"]:
            rows = self.ask("/search?" + urlencode({"query": params["query"], "type": "series", "limit": 20})) or []
            return {"results": [{"id": int(row["tvdb_id"]), "name": re.sub(r" \(\d{4}\)$", "", (row.get("translations") or {}).get(self.language) or row.get("name") or ""),
                                 "first_air_date": row.get("first_air_time") or row.get("year")} for row in rows if str(row.get("tvdb_id") or "").isdigit()]}
        series = int(parts[1])
        if len(parts) == 2:
            entry = self.ask(f"/series/{series}/extended?short=true")
            if not entry:
                return {}
            imdb = next((row.get("id") for row in entry.get("remoteIds") or [] if row.get("sourceName") == "IMDB"), None)
            return {"id": series, **self.translated(f"/series/{series}", entry), "original_name": entry.get("name"), "original_language": entry.get("originalLanguage") or "",
                    "genres": [{"id": row.get("id"), "name": row.get("name")} for row in entry.get("genres") or []], "first_air_date": entry.get("firstAired") or "",
                    "origin_country": [entry["originalCountry"]] if entry.get("originalCountry") else [], "poster_path": entry.get("image"), "external_ids": {"imdb_id": imdb}}
        season, number = int(parts[3]), int(parts[5])
        found = (self.ask(f"/series/{series}/episodes/{self.order}?" + urlencode({"page": 0, "season": season, "episodeNumber": number})) or {}).get("episodes") or []
        entry = next((row for row in found if row.get("number") == number and row.get("seasonNumber") == season), None)
        if not entry:
            return {}
        return {"id": entry["id"], **self.translated(f"/episodes/{entry['id']}", entry), "air_date": entry.get("aired"), "season_number": season, "episode_number": number,
                "still_path": entry.get("image"), "runtime": entry.get("runtime")}


def look_up(model, source, variables, workspace, log):
    language = (model.get("language") or "eng").strip().lower()
    if not LANGUAGE.fullmatch(language):
        raise ValueError("TheTVDB uses language codes of three letters, such as eng or deu")
    settings = {"use_folder_name": model.get("use_folder_name", False), "language": language}
    with native_tmdb.using(TVDBSource(language, model.get("order", "aired"))):
        name = Path(str(source))
        episode = native_tmdb.EPISODE.search(name.stem) or native_tmdb.EPISODE.search(name.parent.name)
        return native_tmdb.lookup(native_tmdb.TV if episode else native_tmdb.SHOW, settings, source, variables, workspace, log=log)


# Trailers and posters

def film(variables, model):
    """What the lookup found. Files of an episode do not get the trailer or poster of the whole show, unless a folder is given."""
    found = variables.get(native_tmdb.LOOKUP_DETAILS) or {}
    if not found:
        raise ValueError("Look up the movie in an earlier step")
    if "movie" in found:
        return "movie", found["movie"]
    return ("tv", found["tv"]) if (model.get("destination_path") or "").strip() else (None, None)


def choose_trailer(rows):
    """The official trailer first, and the best picture among equals. YouTube only, because that is what can be fetched."""
    rows = [row for row in rows if row.get("site") == "YouTube" and re.fullmatch(r"[\w-]{6,20}", row.get("key") or "", re.A) and row.get("type") in ("Trailer", "Teaser")]
    return max(rows, key=lambda row: (row["type"] == "Trailer", bool(row.get("official")), row.get("size") or 0, row.get("published_at") or ""), default=None)


def fetch_trailer(key, height, folder):
    import native_url

    command = [native_url.tool("NOCTIFLUX_YTDLP", "yt-dlp"), "--ignore-config", "--no-plugin-dirs", "--no-playlist", "--ffmpeg-location", native_url.tool("NOCTIFLUX_FFMPEG", "ffmpeg"),
               "-f", f"bv*[height<={height}][ext=mp4]+ba[ext=m4a]/bv*[height<={height}]+ba/b[height<={height}]", "--merge-output-format", "mp4", "--max-filesize", "1G",
               "-o", "trailer.%(ext)s", "--", "https://www.youtube.com/watch?v=" + key]
    result = child_process.run(command, cwd=folder, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=1800, check=False)
    made = Path(folder) / "trailer.mp4"
    if result.returncode or not made.is_file():
        lines = result.stderr.decode(errors="replace").strip().splitlines()
        raise ValueError((lines[-1].removeprefix("ERROR:").strip() if lines else "yt-dlp saved nothing")[:300])
    return made


def picture_facts(path):
    """What the badges say about the working file."""
    result = child_process.run([shutil.which("ffprobe") or "ffprobe", "-v", "error", "-show_streams", "-of", "json", "file:" + str(path)],
                               stdin=subprocess.DEVNULL, capture_output=True, timeout=120)
    streams = json.loads(result.stdout or b"{}").get("streams") or []
    video = next((entry for entry in streams if entry.get("codec_type") == "video" and not (entry.get("disposition") or {}).get("attached_pic")), {})
    sound = [entry for entry in streams if entry.get("codec_type") == "audio"]
    width, height = video.get("width") or 0, video.get("height") or 0
    facts = {"resolution": next((name for name, w, h in (("8K", 7000, 4000), ("4K", 3200, 1800), ("1440p", 2400, 1300), ("1080p", 1800, 1000), ("720p", 1200, 700)) if width >= w or height >= h), "SD") if video else None}
    data = {entry.get("side_data_type") for entry in video.get("side_data_list") or []}
    facts["hdr"] = ("Dolby Vision" if "DOVI configuration record" in data else {"smpte2084": "HDR", "arib-std-b67": "HLG"}.get(video.get("color_transfer")))
    profiles = " ".join(f"{entry.get('codec_name')} {entry.get('profile')}" for entry in sound)
    channels = max((entry.get("channels") or 0 for entry in sound), default=0)
    facts["sound"] = "Atmos" if "Atmos" in profiles else "DTS:X" if "DTS:X" in profiles else {8: "7.1", 7: "6.1", 6: "5.1"}.get(channels)
    return facts


def with_badges(raw, texts):
    """The poster with one label below the other in its upper left corner."""
    from video_outputs import drawing

    Image, ImageDraw, ImageFont = drawing()
    with Image.open(io.BytesIO(raw)) as opened:
        poster = opened.convert("RGB")
    size = max(14, poster.width // 14)
    font, gap, top = ImageFont.load_default(size), size // 2, size // 2
    layer = Image.new("RGBA", poster.size)
    draw = ImageDraw.Draw(layer)
    for text in texts:
        width = draw.textlength(text, font=font) + 2 * gap
        draw.rounded_rectangle((gap, top, gap + width, top + size * 1.6), size // 3, fill=(12, 14, 20, 215), outline=(255, 255, 255, 90), width=max(1, size // 20))
        draw.text((gap + width / 2, top + size * .8), text, font=font, fill="white", anchor="mm")
        top += round(size * 1.6) + gap // 2
    made = io.BytesIO()
    Image.alpha_composite(poster.convert("RGBA"), layer).convert("RGB").save(made, "JPEG", quality=92)
    return made.getvalue()


def there(folder, name):
    try:
        os.stat(name, dir_fd=folder, follow_symlinks=False)
        return True
    except FileNotFoundError:
        return False


def save(kind, model, path, name, variables, source_name, provenance, log):
    from native_variables import expand

    media, details = film(variables, model)
    if media is None:
        log("Info: This is an episode. Enter a folder to save the trailer or poster of its show")
        return 2
    original = Path(provenance["root"], provenance["relative"]) if provenance else Path(source_name or name)
    with ExitStack() as stack:
        folder, _, _ = native_tmdb.sidecar_folder(stack, name, expand(model.get("destination_path") or "", variables), source_name, provenance, what="trailer" if kind == TRAILER else "poster")
        what = "trailer.mp4" if kind == TRAILER else "poster.jpg"
        target = what if media == "tv" or kind == POSTER and model.get("name") == "folder" else f"{original.stem}-{what}"
        if not native_files.leaf(target):
            raise ValueError("The file name cannot be used")
        if there(folder, target) and not model.get("replace_existing"):
            log(f"Info: {target} is already there")
            return 2
        with tempfile.TemporaryDirectory(prefix="noctiflux-extra-", dir=Path(path).parent if path else None) as work:
            made = Path(work) / what
            if kind == TRAILER:
                language = (model.get("language") or "").strip() or "en"
                rows = native_tmdb.fetch(f"/{media}/{int(details['id'])}/videos", language=language).get("results") or []
                if not rows and language != "en":
                    rows = native_tmdb.fetch(f"/{media}/{int(details['id'])}/videos", language="en").get("results") or []
                chosen = choose_trailer(rows)
                if chosen is None:
                    log("Info: No trailer is known")
                    return 2
                try:
                    made = fetch_trailer(chosen["key"], model.get("height", 1080), work)
                except ValueError as error:
                    log(f"Warning: The trailer could not be fetched: {error}")
                    return 2
            else:
                if not details.get("poster_path"):
                    log("Info: No poster is known")
                    return 2
                try:
                    with urlopen(native_tmdb.art_address(details["poster_path"], "w780"), timeout=30) as response:
                        raw = response.read(ANSWER)
                except (OSError, HTTPException) as error:
                    log(f"Warning: The poster could not be fetched: {reason(error)}")
                    return 2
                facts = picture_facts(path) if any(model.get(badge) for badge in BADGES) else {}
                made.write_bytes(with_badges(raw, [facts[badge] for badge in BADGES if model.get(badge) and facts.get(badge)]))
            native_files.publish_sidecar(made, folder, target)
        log(f"Info: Saved {target}")
        return 1


def run(kind, model, path, name, variables, source_name=None, provenance=None, log=lambda message: None):
    if kind == TVDB:
        return look_up(model, source_name or name, variables, Path(path).parent if path else None, log)
    return save(kind, model, path, name, variables, source_name, provenance, log)
