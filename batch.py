"""Submit a batch to a local Noctiflux server and retrieve its processed outputs."""
import argparse
import filecmp
import http.cookiejar
from urllib.parse import urlencode, urlsplit
import json
import os
import re
import tempfile
import time
import urllib.error
import urllib.request
from contextlib import contextmanager, nullcontext
from pathlib import Path
from urllib.parse import quote,unquote

JOB_CANCELLED = "Job canceled by user."
JOB_REMOVED = "Job removed by user."


class TransferCancelled(ValueError):
    pass


class PreparationFailed(ValueError):
    pass


def check_transfer(cancelled):
    if cancelled is not None and cancelled():
        raise TransferCancelled()


def transfer_counter(total, report):
    if report is None or type(total) is not int or total <= 0:
        return None
    transferred = 0
    last = -1

    def advance(size):
        nonlocal transferred, last
        transferred += size
        percent = min(100, transferred * 100 // total)
        if percent != last:
            last = percent
            report(percent)

    return advance


class UploadBody:
    def __init__(self, stream, cancelled, prefix=b"", progress=None):
        self.stream = stream
        self.cancelled = cancelled
        self.prefix = prefix
        self.progress = progress

    def read(self, size):
        check_transfer(self.cancelled)
        if self.prefix and size < 0:
            prefix, self.prefix = self.prefix, b""
            chunk = prefix + self.stream.read()
        elif self.prefix:
            chunk, self.prefix = self.prefix[:size], self.prefix[size:]
        else:
            chunk = self.stream.read(size)
        if self.progress and chunk:
            self.progress(len(chunk))
        return chunk


@contextmanager
def open_transfer(open_request, request, cancelled):
    try:
        response = open_request(request) if cancelled is None else open_request(request,timeout=15)
        with response as stream:
            yield stream
    except OSError:
        check_transfer(cancelled)
        raise


def session(server, username, password):
    url = urlsplit(server)
    if url.scheme != "https" and not (url.scheme == "http" and url.hostname in ("127.0.0.1","localhost","::1")):
        raise ValueError("Use HTTPS or a loopback server to sign in")
    client = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    with client.open(server.rstrip("/")+"/login",urlencode({"user":username,"password":password}).encode(),timeout=15):
        pass
    return client


def run(server, flow, files, dest, progress=print, client=None, *, formula=None,
        server_folder=None, server_path="", on_job=None, cancelled=None, audio=None, video=None, prepare=None,
        nfo=b"", on_progress=None, report_fps=False, report_overall=False):
    open_request = client.open if client else urllib.request.urlopen
    base = server.rstrip("/")
    def state():
        with open_request(base + "/api") as response:
            return json.load(response)
    catalog = state()
    settings = [("X-Draftboard-Audio", audio), ("X-Draftboard-Video", video)]
    configured = [(header, value) for header, value in settings if value is not None]
    if len(configured) > 1 or (configured and formula):
        raise ValueError("Choose one processing mode.")
    if formula:
        if not any(f["uid"] == formula and f.get("serverReady") for f in catalog.get("formulas",[])):
            raise ValueError("Supply a server-ready formula UUID from the processing desk")
    elif not configured and not any(str(f["id"]) == flow for f in catalog["flows"]):
        raise ValueError("Supply a blueprint ID from the processing desk")
    if configured:
        header, value = configured[0]
        processor = {header:quote(json.dumps(value))}
    else:
        processor = {"X-Formula":formula} if formula else {"X-Flow":flow}
    files = list(files)
    if nfo and (video is None or server_folder is None or len(files) != 1):
        raise ValueError("An NFO sidecar requires one video and a named server output folder.")
    if server_folder is not None:
        if not formula and not configured:
            raise ValueError("Choose a server formula for server-side delivery")
        target = next((folder for folder in catalog.get("draftboardOutputFolders", [])
                       if server_folder in (folder["uid"],folder["name"])),None)
        if not target:
            raise ValueError("Choose a configured server output folder")
    else:
        if server_path:
            raise ValueError("Choose a server output folder before setting a relative path")
        dest.mkdir(exist_ok=True,parents=True)
    pending = []
    failures = []
    for path in files:
        def upload_cancelled():
            return cancelled is not None and cancelled(path, None)

        if upload_cancelled():
            if on_job:
                on_job(path, "Failed", error=JOB_REMOVED)
            continue
        try:
            with (prepare(path,upload_cancelled) if prepare else nullcontext(path)) as source:
                if on_job:
                    on_job(path, "Uploading")
                total = source.stat().st_size + len(nfo)
                headers = {"Content-Type":"application/octet-stream","Content-Length":str(total),
                           "X-Filename":quote(source.name), **processor}
                if nfo:
                    headers["X-Draftboard-Nfo-Length"] = str(len(nfo))
                if server_folder is not None:
                    if len(files) == 1 and server_path and not server_path.endswith(("/",chr(92))):
                        relative = server_path
                    elif server_path:
                        relative = server_path.rstrip("/" + chr(92)) + "/" + source.name
                    else:
                        relative = source.name
                    headers["X-Draftboard-Output"] = quote(json.dumps({"FolderUid":target["uid"],"RelativePath":relative}))
                with source.open("rb") as f:
                    sent = transfer_counter(total, lambda percent: on_progress(path, "Uploading", percent)) if on_progress else None
                    body = UploadBody(f, upload_cancelled, nfo, sent) if cancelled is not None or nfo or sent else f
                    req = urllib.request.Request(base+"/upload",data=body,headers=headers)
                    with open_transfer(open_request,req,upload_cancelled if cancelled is not None else None) as response:
                        key = job_id(json.load(response)["id"])
        except TransferCancelled:
            if on_job:
                on_job(path,"Failed",error=JOB_REMOVED)
            continue
        except PreparationFailed as exc:
            if on_job:
                on_job(path,"Failed",error=str(exc))
            failures.append(f"{path.name}: {exc}")
            continue
        pending.append((key,path,dest if server_folder is None else None))
        if on_job:
            on_job(path, "Queued", job_id=key)
        if upload_cancelled():
            try:
                cancel(server,key,client)
            except (OSError,ValueError) as exc:
                progress(f"{path.name}: {exc}")
        elif server_folder is not None:
            progress(f"Queued {path.name} for {target['name']}")
    if server_folder is not None:
        return sorted(item[0] for item in pending)
    collect(server, pending, progress, client, on_job=on_job, cancelled=cancelled,
            cancel_pending=video is not None, on_progress=on_progress, report_fps=report_fps,
            report_overall=report_overall)
    if failures:
        raise SystemExit("\n".join(failures))


def job_id(value):
    if not isinstance(value,str) or not re.fullmatch(r"[A-Za-z0-9_-]+",value):
        raise ValueError("Invalid server job identifier")
    return value


def download_result(open_request, base, key, destination, size, cancelled=None, *, on_progress=None):
    check_transfer(cancelled)
    folder = destination/job_id(key)
    folder.mkdir(parents=True,exist_ok=True)
    if folder.is_symlink():
        raise ValueError("The job download folder is a symbolic link.")
    with open_transfer(open_request,base+"/output/"+key,cancelled) as response:
        length = response.headers.get("Content-Length", "")
        total = size if type(size) is int else int(length) if length.isascii() and length.isdecimal() else None
        received = transfer_counter(total, on_progress)
        name = Path(unquote(response.headers["Content-Disposition"].split("''",1)[1])).name
        if not name or name in (".",".."):
            raise ValueError("Invalid output filename.")
        target = folder/name
        with tempfile.TemporaryDirectory(prefix=".download-",dir=folder) as work:
            staged = Path(work)/"output"
            read = getattr(response,"read1",response.read)
            with staged.open("wb") as output:
                while True:
                    check_transfer(cancelled)
                    chunk = read(128 * 1024)
                    if not chunk:
                        break
                    output.write(chunk)
                    if received:
                        received(len(chunk))
            check_transfer(cancelled)
            if type(size) is int and size >= 0 and size != staged.stat().st_size:
                raise ValueError("The downloaded output size differs from the server result.")
            if target.is_symlink():
                raise ValueError("The existing download is a symbolic link.")
            if target.exists():
                if not target.is_file() or not filecmp.cmp(target,staged,shallow=False):
                    raise ValueError("The existing download differs from the server result.")
            else:
                os.replace(staged,target)
    return target


def download_extras(open_request, base, key, movie, cancelled):
    from desktop_media_extras import publish
    from draftboard_extras import relative_name

    with open_transfer(open_request, base + "/output-extras/" + key, cancelled) as response:
        manifest = json.load(response)
    original = manifest["baseName"]
    files = manifest["files"]
    if not isinstance(files, list) or not files:
        raise ValueError("The thumbnail file list is missing.")
    with tempfile.TemporaryDirectory(prefix=".download-extras-", dir=movie.parent) as directory:
        work = Path(directory)
        for member in files:
            name = relative_name(member, original, movie.stem)
            if name is None:
                raise ValueError("Invalid thumbnail file name.")
            staged = work / name
            staged.parent.mkdir(parents=True, exist_ok=True)
            url = base + "/output-extra/" + key + "?path=" + quote(member, safe="")
            with open_transfer(open_request, url, cancelled) as response, staged.open("xb") as output:
                while chunk := response.read(128 * 1024):
                    check_transfer(cancelled)
                    output.write(chunk)
                size = response.headers.get("Content-Length")
                if size is not None and output.tell() != int(size):
                    raise ValueError("The downloaded thumbnail is incomplete.")
        check_transfer(cancelled)
        outputs = []
        for staged in work.iterdir():
            if staged.is_dir():
                outputs.extend((size, movie.parent / staged.name / size.name) for size in staged.iterdir())
            else:
                outputs.append((staged, movie.parent / staged.name))
        publish(outputs, work)


def collect(server, jobs, progress=print, client=None, *, on_job=None, initial_states=None, cancelled=None,
            cancel_pending=False, on_progress=None, report_fps=False, report_overall=False):
    open_request = client.open if client else urllib.request.urlopen
    base = server.rstrip("/")
    pending = {job_id(key):(source,destination) for key,source,destination in jobs}
    reported_states = {key:"Queued" for key in pending} if initial_states is None else dict(initial_states)
    cancellation_sent = set()
    failed = []
    while pending:
        for key, (source,destination) in list(pending.items()):
            try:
                with open_request(base+"/job-status/"+key) as response:
                    j=json.load(response)
            except urllib.error.HTTPError as exc:
                if exc.code != 404:
                    raise
                exc.close()
                detail = "The server no longer has this job."
                if on_job:
                    on_job(source,"Failed",job_id=key,error=detail)
                failed.append(f"{source.name}: {detail}")
                del pending[key]
                continue
            if j["status"] in ("Queued","Running","Stopping"):
                if cancel_pending and cancelled is not None and key not in cancellation_sent and cancelled(source,key):
                    cancel(server,key,client)
                    cancellation_sent.add(key)
                state_name = "Queued" if j["status"] == "Queued" else "Processing"
                if on_job and reported_states[key] != state_name:
                    on_job(source, state_name, job_id=key)
                reported_states[key] = state_name
                percent = j.get("step_percent")
                if on_progress and j["status"] == "Running" and type(percent) in (int, float) and 0 <= percent <= 100:
                    details = {"job_id": key, "label": j.get("stage")}
                    if report_fps:
                        info = j.get("step_info")
                        value = info.get("FPS") if isinstance(info, dict) else None
                        try:
                            details["fps"] = float(value) if type(value) in (str, int, float) else None
                        except (ValueError, OverflowError):
                            details["fps"] = None
                    if report_overall:
                        overall = j.get("overall_percent")
                        if type(overall) in (int, float) and 0 <= overall <= 100:
                            details["overall"] = overall
                    on_progress(source, "Processing", percent, **details)
                continue
            if j["status"] == "Complete":
                delivery = (j.get("extra") or {}).get("draftboard_output")
                if destination is None:
                    label = f"{delivery['folder_name']}/{delivery['relative_path']}" if delivery else None
                    if on_job:
                        on_job(source,"Completed",job_id=key,final_bytes=j.get("final_bytes"),result_label=label)
                elif j.get("stage") == "No output file" and j.get("final_bytes") is None:
                    progress(f"{j['name']} completed without an output file")
                    if on_job:
                        on_job(source, "Completed", job_id=key)
                else:
                    if on_job:
                        on_job(source, "Downloading", job_id=key)
                    try:
                        notify = (lambda percent: on_progress(source, "Downloading", percent, job_id=key)) if on_progress else None
                        should_stop = None if cancelled is None else lambda: cancelled(source, key)
                        target = download_result(open_request, base, key, destination, j.get("final_bytes"),
                                                 should_stop, on_progress=notify)
                        if j.get("has_extras") is True:
                            try:
                                download_extras(open_request, base, key, target, should_stop)
                            except TransferCancelled:
                                raise
                            except (OSError, ValueError, KeyError, TypeError) as error:
                                progress(f"{source.name}: Could not download thumbnails. {error}")
                    except TransferCancelled:
                        failed.append(f"{source.name}: {JOB_CANCELLED}")
                        if on_job:
                            on_job(source,"Failed",job_id=key,error=JOB_CANCELLED)
                    else:
                        progress(str(target))
                        if on_job:
                            on_job(source, "Completed", job_id=key, output=target)
            else:
                if j["status"] == "Cancelled":
                    detail = JOB_REMOVED if reported_states[key]=="Queued" else JOB_CANCELLED
                else:
                    detail = f"{j['status']} {j['stage']}"
                failed.append(f"{j['name']} {detail}")
                if on_job:
                    on_job(source, "Failed", job_id=key, error=detail)
            del pending[key]
        if pending:
            time.sleep(1)
    if failed:
        raise SystemExit("\n".join(failed))


def cancel(server, key, client=None, *, queued_only=False):
    open_request = client.open if client else urllib.request.urlopen
    action = "cancel-queued" if queued_only else "cancel"
    body = json.dumps({"id": job_id(key), "action": action}).encode()
    request = urllib.request.Request(server.rstrip("/")+"/job-action",data=body,
                                     headers={"Content-Type":"application/json"})
    with open_request(request,timeout=10) as response:
        if not json.load(response).get("ok"):
            raise ValueError("The server did not accept the cancellation.")


def read_log(server, key, client=None):
    base = server.rstrip("/")
    key = job_id(key)
    open_request = client.open if client else urllib.request.urlopen
    limit = 2 * 1024 * 1024
    try:
        with open_request(base + "/job-log/runner/" + key, timeout=10) as response:
            text = response.read(limit + 1)
            suffix = "\nFurther entries omitted.\n" if len(text) > limit else ""
            return text[:limit].decode("utf-8", errors="replace") + suffix
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
        exc.close()
    with open_request(base + "/events/" + key, timeout=10) as response:
        payload = response.read(limit + 1)
    if len(payload) > limit:
        raise ValueError("The server event log is too large to display.")
    return "\n".join(f"{stamp} {message}" for stamp,message in json.loads(payload))


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--server",default="http://127.0.0.1:8787")
    processor=p.add_mutually_exclusive_group(required=True)
    processor.add_argument("--flow")
    processor.add_argument("--formula",help="Server formula UUID")
    destination=p.add_mutually_exclusive_group(required=True)
    destination.add_argument("--output", type=Path)
    destination.add_argument("--server-output", help="Configured Draftboard output folder name or UUID")
    p.add_argument("--server-path", default="", help="Relative file path, or a subfolder for multiple files")
    p.add_argument("files",nargs="+",type=Path)
    a = p.parse_args()
    run(a.server,a.flow,a.files,a.output,formula=a.formula,
        server_folder=a.server_output,server_path=a.server_path)
