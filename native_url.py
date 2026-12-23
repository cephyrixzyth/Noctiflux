"""URL input and fixed native implementation of the shipped YouTube function."""
import child_process
import base64
import hashlib
import json
import os
import re
import shutil
import string
import subprocess
import tempfile
import time
from contextlib import ExitStack
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, quote, urlsplit
from uuid import uuid4

from file_properties import ACCESS
import native_files as files
import native_web_request
from outbound_guard import CarefulRedirect, build_opener, save, urlopen

INPUT = "web.input_url"
DOWNLOADER = "web.download"
FUNCTION = "function.javascript"
TYPES = {INPUT: ("Input URL", 0, 1, 0, "fas fa-globe"),
         native_web_request.KIND: ("Web Request", 1, 2, 8, "fas fa-globe"),
         DOWNLOADER: ("Downloader", 1, 2, 8, "fas fa-download"),
         FUNCTION: ("Function", 1, 1, 2, "svg:javascript")}
DIGEST = "81ea15c4edd52341a89c578e7da446f640c4c0541ba2d62b783540cb299c7d1b"
URL, PRODUCED, INPUT_PATH = object(), object(), object()
MAX_INPUT_BYTES = 2048


def supports(kind, model):
    if kind == INPUT:
        return not (set(model) - {"download"}) and type(model.get("download", False)) is bool
    if kind == native_web_request.KIND:
        return native_web_request.supports(model)
    if kind == DOWNLOADER:
        return set(model) <= {"url"} and (model.get("url") is None or isinstance(model["url"], str))
    return (kind == FUNCTION and set(model) == {"code", "outputs"} and type(model["outputs"]) is int
            and model["outputs"] == 1 and isinstance(model["code"], str)
            and hashlib.sha256(model["code"].encode()).hexdigest() == DIGEST)


def canonical(value):
    if not isinstance(value, str) or len(value) > MAX_INPUT_BYTES or any(ord(c) <= 32 for c in value):
        raise ValueError("Expected a YouTube video URL")
    p = urlsplit(value)
    if p.scheme != "https" or p.netloc.lower() not in {"youtube.com","www.youtube.com","m.youtube.com","youtu.be"}:
        raise ValueError("Expected an HTTPS YouTube video URL")
    if p.netloc.lower() == "youtu.be":
        ident = p.path[1:]
    elif p.path == "/watch":
        values = parse_qs(p.query).get("v", [])
        ident = values[0] if len(values) == 1 else ""
    else:
        match = re.fullmatch(r"/(?:shorts|live)/([\w-]+)", p.path)
        ident = match[1] if match else ""
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", ident):
        raise ValueError("Expected one YouTube video ID")
    return "https://www.youtube.com/watch?v=" + ident


def tool(env, name):
    value = os.environ.get(env) or shutil.which(name)
    if not value or not os.path.isabs(value) or not Path(value).is_file() or not os.access(value,os.X_OK):
        raise ValueError("Install " + name + " or configure " + env)
    return value


DOWNLOAD_EXTENSIONS = {
    "text/html": ".html", "text/plain": ".txt", "image/jpeg": ".jpg", "image/png": ".png",
    "image/gif": ".gif", "image/webp": ".webp", "application/pdf": ".pdf",
    "application/zip": ".zip", "application/json": ".json", "audio/mpeg": ".mp3",
    "video/mp4": ".mp4", "application/vnd.ms-excel": ".xls", "application/msword": ".doc",
    "application/vnd.ms-powerpoint": ".ppt", "application/x-rar-compressed": ".rar",
    "application/x-tar": ".tar", "application/x-7z-compressed": ".7z",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
}


def download_filename(url, headers):
    header = headers.get_param("filename", header="content-disposition")
    if isinstance(header, str) and header:
        clean = re.sub(r"\.\.[/\\]|[/\\]", "", header)
        name = re.sub(r"[^a-zA-Z0-9_.-]", "_", clean)
        if name not in ("", ".", ".."):
            return name
    name = urlsplit(url).path.rsplit("/", 1)[-1]
    if "." not in name or name in (".", ".."):
        name = str(uuid4())
    media_type = headers.get("Content-Type", "").partition(";")[0].strip()
    extension = DOWNLOAD_EXTENSIONS.get(media_type)
    return name.rsplit(".", 1)[0] + extension if extension else name


SCRIPT_DOWNLOAD_LIMIT = 10 * 1024 * 1024


class ScriptDownloadRedirect(CarefulRedirect):
    def redirect_request(self, request, fp, code, message, headers, target):
        if urlsplit(target).scheme not in ("http","https"):
            raise ValueError("Only HTTP and HTTPS download URLs are supported.")
        return super().redirect_request(request, fp, code, message, headers, target)


_URI_UNRESERVED = frozenset(string.ascii_letters + string.digits + "-._~")


def script_uri_component(value, safe):
    def normalize(match):
        character = chr(int(match[0][1:], 16))
        return character if character in _URI_UNRESERVED else match[0].upper()

    value = re.sub(r"%(?![0-9A-Fa-f]{2})", "%25", value)
    return quote(re.sub(r"%[0-9A-Fa-f]{2}", normalize, value), safe=safe)


def download_script_file(url, directory, deadline, log):
    from graph import _HTTP_ERROR_NAMES

    log("Info: Downloading: " + (url or ""))
    temporary = None
    try:
        parsed = urlsplit((url or "").strip())
        if parsed.scheme not in ("http","https") or not parsed.hostname:
            raise ValueError("An invalid request URI was provided. Either the request URI must be an absolute URI or BaseAddress must be set.")
        path = script_uri_component(parsed.path, "/:@!$&'()*+,;=%")
        query = script_uri_component(parsed.query, "/?:@!$&'()*+,;=%[]")
        request_url = parsed._replace(path=path, query=query, fragment="").geturl()
        segment = path.rsplit("/",1)[-1]
        suffix = Path(segment).suffix.lower()
        if not re.fullmatch(r"(?:[.][a-z0-9_%+-]{1,64})?", suffix):
            suffix = ""
        name = str(uuid4()) + suffix

        def time_left():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Download timed out.")
            return remaining

        opener = build_opener(ScriptDownloadRedirect)
        with opener.open(request_url, timeout=time_left()) as response:
            length = response.headers.get("Content-Length", "")
            declared = int(length) if length.isdecimal() and len(length) < 20 else None
            if declared is not None and declared > SCRIPT_DOWNLOAD_LIMIT:
                raise ValueError("File exceeds maximum allowed size.")
            with tempfile.NamedTemporaryFile(dir=directory, prefix=".download-", delete=False) as writer:
                temporary = Path(writer.name)
                size = 0
                while True:
                    time_left()
                    chunk = response.read1(min(64 * 1024, SCRIPT_DOWNLOAD_LIMIT + 1 - size))
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > SCRIPT_DOWNLOAD_LIMIT:
                        raise ValueError("File size exceeded limit during download.")
                    writer.write(chunk)
                if declared is not None and size != declared:
                    raise ValueError("The response ended prematurely.")
        time_left()
        temporary.replace(directory / name)
        log("Info: Downloaded file: " + str(directory / name))
        return name
    except HTTPError as error:
        error.close()
        log("Warning: Failed to download: " + _HTTP_ERROR_NAMES.get(error.code,str(error.code)))
    except (OSError, HTTPException, ValueError) as error:
        log("Warning: " + str(error))
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return ""


class InputUrlDownload(str):
    def __new__(cls, url):
        operation = super().__new__(cls, "Download input URL")
        operation.url = url
        return operation

    def run(self, src, dst, name):
        try:
            response = urlopen(self.url, timeout=60)
        except HTTPError as error:
            from graph import _HTTP_ERROR_NAMES
            error.close()
            status = _HTTP_ERROR_NAMES.get(error.code, str(error.code))
            raise ValueError(f"Failed to download URL: {self.url}. Status code: {status}") from error
        with response:
            filename = download_filename(self.url, response.headers)
            with Path(dst).open("wb") as writer:
                save(response, writer, folder=Path(dst).parent)
        return filename


def youtube_metadata(stdout):
    text = stdout.decode("utf-8", errors="replace")
    try:
        data = json.loads(text)
    except ValueError:
        data = {}
        for key in ("title", "thumbnail"):
            match = re.search(rf'"{key}"\s*:\s*"([^"\r\n]+)"', text)
            if match:
                data[key] = match[1]
    return (data.get("title"), data.get("thumbnail")) if isinstance(data, dict) else (None, None)


def safe_title(title):
    cleaned = re.sub(r'[/"\x00-\x08\x0a-\x1f\x7f]', "", title.replace(":", " - "))
    if os.name == "nt":
        cleaned = re.sub(r'[\\<>|?*\t]', "", cleaned)
    return re.sub(r"\s{2,}", " ", cleaned).strip()


class Download(str):
    def __new__(cls, variables):
        op = super().__new__(cls, "Download YouTube video")
        op.variables = variables
        op.thumbnail_set = False
        op.explicit_failure = False
        return op

    def fail(self, reason):
        self.explicit_failure = True
        raise ValueError(reason)

    def run(self, src, dst, name):
        url = self.variables[URL]
        # Exported URL shortcuts can append an ampersand suffix to the short-link path.
        if urlsplit(url).netloc.lower() == "youtu.be":
            url = url.partition("&")[0]
        url = canonical(url)
        args = [tool("NOCTIFLUX_YTDLP", "yt-dlp"), "--ignore-config", "--no-plugin-dirs",
                "--no-playlist", "--ffmpeg-location", tool("NOCTIFLUX_FFMPEG", "ffmpeg")]
        store = self.variables.get(ACCESS)
        with tempfile.TemporaryDirectory(dir=Path(dst).parent) as scratch:
            def run(options, capture=False):
                return child_process.run([*args, *options, "--", url], cwd=scratch,
                                      stdin=subprocess.DEVNULL,
                                      stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL, timeout=3600, check=False)

            metadata = run(["--dump-json"], capture=True)
            if metadata.returncode:
                self.fail("Failed getting video information JSON")
            title, thumbnail = youtube_metadata(metadata.stdout)
            if not isinstance(title, str) or not title:
                self.fail("Failed to get video title from yt-dlp output")
            stem = safe_title(title)
            filename = stem + ".mkv"
            poster_name = stem + "-poster.webp"
            self.variables["OutputName"] = filename

            pic = None
            if thumbnail:
                run(["--skip-download", "--write-thumbnail", "-o", "poster.%(ext)s"])
                # The flow keeps the downloaded image bytes for delivery and encodes its job thumbnail separately.
                pic = next((path for path in sorted(Path(scratch).glob("poster.*"))
                            if path.is_file() and not path.is_symlink()), None)
                if store and pic and pic.stat().st_size <= 10 * 1024 * 1024:
                    from graph import thumbnail_image

                    try:
                        preview = thumbnail_image(str(pic), pic, pic, pic.name, pic.name, lambda _: None)
                    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
                        preview = None
                    if preview:
                        store("set-thumbnail", None, base64.b64encode(preview).decode("ascii"))
                        self.thumbnail_set = True

            run(["-o", "media.mkv", "--embed-thumbnail", "-t", "mkv"])
            if store:
                store("set-display-name", None, title)
            output = Path(scratch) / "media.mkv"
            if not output.is_file() or output.is_symlink():
                self.fail("Output file does not exist")
            size = output.stat().st_size
            if size < 10:
                self.fail("Output file has no data")
            if store:
                store("set-original-size", None, size)
            output.replace(dst)

            poster = None
            if pic:
                with tempfile.NamedTemporaryFile(dir=Path(dst).parent, delete=False) as handle:
                    with pic.open("rb") as reader:
                        shutil.copyfileobj(reader, handle)
                    poster = Path(handle.name)
                self.variables.update(ThumbFile=poster_name, ThumbOutput=str(poster))

        self.variables[PRODUCED] = (filename, poster, poster_name)
        return filename

def prepare(kind, model, path, name, variables):
    if not supports(kind,model):
        raise ValueError("Unrecognized URL operation")
    if kind == INPUT:
        with open(path,"rb") as handle:
            value = handle.read(MAX_INPUT_BYTES + 1)
        if len(value) > MAX_INPUT_BYTES:
            raise ValueError("URL input exceeds 2048 bytes")
        variables["Url"] = variables[URL] = value.decode("utf-8").strip()
        variables[INPUT_PATH] = Path(path)
        if model.get("download") and re.match(r"^https?://", variables[URL], re.I):
            return 1, InputUrlDownload(variables[URL])
        return 1,None
    if kind == DOWNLOADER:
        from native_variables import expand
        target = expand(model.get("url") or "", variables)
        if not target:
            target = variables[URL] if variables.get(INPUT_PATH) == Path(path) else variables.get("file.path", name)
        if not re.match(r"^https?://", target, re.I):
            raise ValueError("Not a valid URL: " + target)
        return 1, InputUrlDownload(target)
    if URL not in variables:
        raise ValueError("YouTube download requires an Input URL")
    return 1,Download(variables)


def publication(model):
    return (not any(model.get(k) for k in ("move_folder","delete_original","additional_files",
            "additional_files_from_original","preserve_original_dates"))
            and (model.get("input_file"),model.get("destination_file")) in
            ((None,"{OutputName}"),("{ThumbOutput}","{ThumbFile}")))


def publish(model, working, original, variables, on_name):
    if PRODUCED not in variables or not publication(model) or not files.supports(files.MOVE,model):
        raise ValueError("URL delivery requires a downloaded artifact and mapped destination")
    filename,poster,poster_name = variables[PRODUCED]
    selected = Path(working)
    if model.get("input_file"):
        if not poster:
            raise ValueError("No downloaded thumbnail is available")
        selected,filename = poster,poster_name
    workspace = Path(original).parent
    local,parts = files.mapping(model["destination_path"])
    if selected == Path(original) or selected.parent != workspace or local.joinpath(*parts).is_relative_to(workspace):
        raise ValueError("Invalid URL delivery paths")
    with files.directory_fd(workspace) as src, files.directory_fd(local) as base, ExitStack() as stack:
        dest = files.descend(base,parts,stack,create=True)[-1]
        with files.checked_file(src,selected.name) as reader:
            signature = files.publish(reader, dest, filename)
    if not model.get("input_file"):
        logical_path = Path(model["destination_path"].replace(chr(92), "/")) / filename
        variables[files.PUBLISHED_WORKING] = (selected, logical_path, signature)
        if on_name:
            on_name(filename)
    return 1
