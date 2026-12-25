"""Download and publish checksum-pinned Faster-Whisper models."""
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import shutil
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from urllib.error import URLError
from uuid import UUID

TASK = "download-speech-model"
MARKER = ".noctiflux-model.json"
STAGING = ".noctiflux-downloads"


@lru_cache(maxsize=1)
def presets():
    return json.loads(Path(__file__).with_name("workshop_model_presets.json").read_text())


def model_bytes(model):
    return sum(part["bytes"] for part in model["files"])


def model_root(data):
    return data/"faster-whisper"


def staging(data, job):
    return model_root(data)/STAGING/str(UUID(job))


def assert_space(path, model):
    needed = model_bytes(model)
    if shutil.disk_usage(path).free < needed:
        raise ValueError(f"The model needs {needed:,} bytes of free space on the Workshop host")


def verified_marker(path, job, preset, *, recheck=False):
    model = presets()[preset]
    if path.is_symlink() or not path.is_dir():
        return False
    try:
        marker = json.loads((path/MARKER).read_text())
        if marker!={"job":job,"model":preset,"revision":model["revision"]}:
            return False
        for part in model["files"]:
            file = path/part["name"]
            if file.is_symlink() or not file.is_file() or file.stat().st_size!=part["bytes"]:
                return False
            if recheck:
                with file.open("rb") as source:
                    if hashlib.file_digest(source,"sha256").hexdigest()!=part["sha256"]:
                        return False
        return True
    except (OSError,ValueError):
        return False


class ModelRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, url):
        if urlsplit(url).scheme!="https":
            raise ValueError("The model source redirected outside HTTPS")
        return super().redirect_request(req,fp,code,msg,headers,url)


def fetch(url):
    request = Request(url,headers={"User-Agent":"Noctiflux Workshop","Accept-Encoding":"identity"})
    return build_opener(ModelRedirect()).open(request,timeout=30)


def remove_staging(data, job):
    root = model_root(data)
    pending = staging(data,job)
    if root.is_symlink() or pending.parent.is_symlink() or pending.is_symlink():
        raise ValueError("The model staging path has changed")
    if pending.exists():
        shutil.rmtree(pending)


def download(data, job, preset, progress):
    model = presets()[preset]
    root = model_root(data)
    pending = staging(data,job)
    root.mkdir(parents=True,exist_ok=True,mode=0o700)
    if root.is_symlink() or pending.parent.is_symlink():
        raise ValueError("Choose a regular Faster-Whisper model directory")
    final = root/preset
    total = model_bytes(model)
    if verified_marker(final,job,preset,recheck=True):
        progress(total,total,"bytes")
        return {"model":preset,"bytes":total}
    if final.exists() or final.is_symlink():
        raise ValueError("A local model already uses this name")
    remove_staging(data,job)
    assert_space(root,model)
    pending.mkdir(parents=True,mode=0o700)
    copied = 0
    for part in model["files"]:
        expected = part["bytes"]
        digest = hashlib.sha256()
        size = 0
        url = f'https://huggingface.co/{model["repo"]}/resolve/{model["revision"]}/{quote(part["name"],safe="")}?download=true'
        try:
            with fetch(url) as source, (pending/part["name"]).open("xb") as output:
                while block := source.read(1024*1024):
                    size += len(block)
                    if size>expected:
                        raise ValueError(f'Model file {part["name"]} exceeds its pinned size')
                    digest.update(block)
                    output.write(block)
                    progress(copied+size,total,"bytes")
                if size!=expected or digest.hexdigest()!=part["sha256"]:
                    raise ValueError(f'Model file {part["name"]} failed SHA-256 verification')
                output.flush()
                os.fsync(output.fileno())
        except URLError as error:
            status = getattr(error,"code",None)
            message = f"Model source returned HTTP {status}" if status else "Could not reach the model source"
            raise ValueError(message) from None
        copied += size
    with (pending/MARKER).open("x") as receipt:
        json.dump({"job":job,"model":preset,"revision":model["revision"]},receipt)
        receipt.flush()
        os.fsync(receipt.fileno())
    return {"model":preset,"bytes":total}


def publish(data, job, preset):
    from native_files import directory_fd, rename_exclusive
    root = model_root(data)
    if verified_marker(root/preset,job,preset):
        return
    pending = staging(data,job)
    if not verified_marker(pending,job,preset):
        raise ValueError("The staged model is incomplete")
    with directory_fd(root) as destination, directory_fd(pending.parent) as source, directory_fd(pending) as stage:
        os.fsync(stage)
        try:
            rename_exclusive(source,pending.name,destination,preset)
        except FileExistsError:
            raise ValueError("A local model already uses this name") from None
        os.fsync(destination)
