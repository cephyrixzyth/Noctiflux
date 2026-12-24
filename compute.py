"""Optional authenticated media measurement service for Noctiflux processing nodes."""
import argparse
from contextlib import closing, contextmanager, suppress
import hmac
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
import json
import math
import os
from pathlib import Path
import re
import select
import signal
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import quote, urlencode
from uuid import UUID

from media_ops import INPUT_OPTIONS, ffmpeg_with_progress, scoring_ffmpeg, scoring_rate
from native_plugins import kill_process_group
import subtitle_ops
import forge_catalog
import forge_console
from forge_console_oidc import CALLBACK as FORGE_OIDC_CALLBACK
import forge_db
import forge_settings
import forge_service
from forge_worker_key import WorkerKey

MAX_BYTES = 16 * 1024**3
STATUS_ATTEMPTS = 5
CAPACITY = threading.BoundedSemaphore(2)
EVENT_CLIENTS = threading.BoundedSemaphore(32)
TASKS = {'loudness','vmaf','subtitle-translation','subtitle-sync'} | subtitle_ops.TASKS
FORGE_TASKS = {
    "subtitle-language":"SubtitleIdentification", "subtitle-translation":"SubtitleTranslator",
    "subtitle-sync":"SubtitleSync", "subtitle-pgs":"ImageSubtitleConverter", "audio-language":"DetectLanguage",
    "subtitle-speech":"GenerateSubtitles", "loudness":"AudioNormalization", "vmaf":"ComputeVmaf",
}
LOUDNESS_VALUES = {"measured_I":"input_i", "measured_TP":"input_tp", "measured_LRA":"input_lra",
                   "measured_thresh":"input_thresh", "offset":"target_offset"}
LOUDNESS_NUMBER = re.compile(r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?", re.ASCII)


class ForgeRouteUnavailable(ValueError):
    pass


def log_of(cmd, *, progress=None, total=None, timeout=600, tool="ffmpeg"):
    args = [tool,"-nostdin","-hide_banner","-nostats",*cmd]
    if progress:
        completed = 0
        progress(0,total,"seconds")
        def observe(microseconds):
            nonlocal completed
            observed = round(microseconds/1_000_000,3)
            if total is not None:
                observed = min(total,observed)
            if observed > completed:
                completed = observed
                progress(completed,total,"seconds")
        result = ffmpeg_with_progress(args, elapsed=observe, timeout=timeout, stats_period=.25, error_tail=65536)
    else:
        result = subprocess.run(args,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,timeout=timeout)
    if result.returncode:
        raise ValueError("FFmpeg measurement failed: "+result.stderr[-500:].decode(errors="replace"))
    return result.stderr.decode(errors="replace")


def measurement_duration(files, length):
    from reporting import _probe

    durations = [_probe(path).get("duration_seconds") for path in files]
    known = [value for value in durations if value is not None]
    if float(length) > 0:
        known.append(float(length))
    return round(min(known),3) if known else None


def integer(value,maximum):
    if type(value) is not int or not 0<=value<=maximum:
        raise ValueError("Invalid integer measurement option")
    return value


def seconds(value):
    if type(value) not in (int,float) or not math.isfinite(value) or not 0<=value<=7*86400:
        raise ValueError("Invalid measurement duration")
    return str(value)


def loudnorm_filter(target):
    limits = ((-70, -5), (1, 50), (-9, 0))
    if (not isinstance(target, (tuple, list)) or len(target) != 3
            or any(type(value) not in (int, float) or not low <= value <= high
                   for value, (low, high) in zip(target, limits))):
        raise ValueError("Invalid loudness target")
    return "loudnorm=I={:g}:LRA={:g}:TP={:g}".format(*target)


def vmaf_filter(fps, threads, four_k, pixel_format, *, reference_index=None, reference_filters=""):
    size, model = ("3840x2160", "vmaf_4k_v0.6.1") if four_k else ("1920x1080", "vmaf_v0.6.1")
    filters = scoring_rate(fps)
    filters.append(f"scale={size}:flags=bicubic")
    if pixel_format:
        filters.append(f"format={pixel_format}")
    filters.extend(("setpts=PTS-STARTPTS", "settb=AVTB"))
    prepared = ",".join(filters)
    if reference_filters:
        reference_filters += ","
    reference = "v:0" if reference_index is None else reference_index
    return (f"[0:v]{prepared}[dist];[1:{reference}]{reference_filters}{prepared}[ref];"
            f"[dist][ref]libvmaf=shortest=true:ts_sync_mode=nearest:n_threads={threads}:model=version={model}")


def measure(task,options,files,*,progress=None):
    if task == "subtitle-sync":
        from native_builder import sync_subtitle_files
        if (len(files) != 2 or set(options)-{"vad"} != {"format","max_offset","fix_framerate"}
                or options["format"] not in ("srt","ass") or type(options["fix_framerate"]) is not bool
                or type(options["max_offset"]) is not int or files[1].stat().st_size > 16*1024**2
                or options.get("vad","webrtc") not in ("webrtc","auditok","silero")):
            raise ValueError("Invalid subtitle synchronization inputs")
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            wav = root/"reference.wav"
            subprocess.run(["ffmpeg","-v","error","-nostdin",*INPUT_OPTIONS,"-i",files[0],
                            "-map","0:a:0","-ac","1","-ar","16000",wav],check=True,capture_output=True,timeout=600)
            original = root/("input."+options["format"])
            original.write_bytes(files[1].read_bytes())
            return {"text":sync_subtitle_files(wav,original,root/("output."+options["format"]),options)}
    if task == "subtitle-speech" and options:
        if len(files) != 1 or set(options) != {"forced_language"} or not isinstance(options["forced_language"],str):
            raise ValueError("Expected one audio file and forced subtitle language")
        return subtitle_ops.process(task,files[0],forced_language=options["forced_language"])
    if task == "subtitle-translation":
        if len(files) != 1 or set(options) != {"source","target"} or files[0].stat().st_size > 16*1024**2:
            raise ValueError("Expected one subtitle file and source and target languages")
        text = files[0].read_text(encoding="utf-8-sig")
        return {"srt":subtitle_ops.translate_text(text,options["source"],options["target"])}
    if task in subtitle_ops.TASKS and len(files)==1 and not options:
        return subtitle_ops.process(task,files[0])
    index=integer(options.get("index",0),4096)
    duration=seconds(options.get("length",0))
    clip=["-t",duration] if float(duration)>0 else []
    total = measurement_duration(files,duration) if progress and task in ("loudness","vmaf") else None
    if task=="loudness" and len(files)==1:
        text=log_of([*INPUT_OPTIONS,"-i",str(files[0]),"-map",f"0:{index}",*clip,
                     "-af",loudnorm_filter(options.get("target", (-14, 8, -1))) + ":print_format=json","-f","null","-"],
                    progress=progress,total=total)
        observed,_=json.JSONDecoder().raw_decode(text[text.rindex("{"):])
        return {k:observed[k] for k in ("input_i","input_tp","input_lra","input_thresh","target_offset")}
    if task=="vmaf" and len(files)==2:
        fps=integer(options.get("fps",0),240)
        threads=integer(options.get("threads",0),100)
        crop=options.get("crop","")
        pixel=options.get("pixel_format","")
        if pixel and not re.fullmatch(r"nv12|p010le|yuv(?:420|422|444)p(?:(?:10|12|16)(?:le|be))?",pixel):
            raise ValueError("Invalid VMAF pixel format")
        if crop and not re.fullmatch(r"crop=\d+:\d+:\d+:\d+",crop):
            raise ValueError("Invalid crop geometry")
        expr = vmaf_filter(fps, threads, options.get("four_k") is True, pixel,
                           reference_index=index if "index" in options else None, reference_filters=crop)
        text=log_of([*INPUT_OPTIONS,"-i",str(files[1]),"-ss",seconds(options.get("seek",0)),*clip,
                     *INPUT_OPTIONS,"-i",str(files[0]),"-filter_complex",expr,"-an","-sn","-f","null","-"],
                    progress=progress,total=total,timeout=3600 if progress else 600,tool=scoring_ffmpeg("ffmpeg"))
        score=re.search(r"VMAF score:\s*([\d.]+)",text)
        if not score:raise ValueError("Missing quality score")
        return {"score":float(score[1])}
    raise ValueError("Unknown measurement or input count")


def measure_until_disconnect(task, options, files, disconnected):
    with tempfile.TemporaryFile() as request_body, tempfile.TemporaryFile() as output:
        request_body.write(json.dumps([task, options, list(map(str, files))]).encode())
        request_body.seek(0)
        with subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--measure-stdin"],
                              stdin=request_body, stdout=output, stderr=subprocess.DEVNULL,
                              start_new_session=os.name == "posix",
                              env=dict(os.environ, TMPDIR=str(files[0].parent))) as worker:
            try:
                while worker.poll() is None:
                    if disconnected():
                        raise InterruptedError("Compute client disconnected")
                    try:
                        worker.wait(timeout=.15)
                    except subprocess.TimeoutExpired:
                        continue
            finally:
                if worker.poll() is None:
                    kill_process_group(worker)
        if worker.returncode:
            raise ValueError("Invalid media measurement")
        output.seek(0)
        raw = output.read(forge_service.MAX_RESULT+1)
        return raw


class Handler(BaseHTTPRequestHandler):
    def log_request(self, code="-", size="-"):
        if getattr(self, "path", "").partition("?")[0] == FORGE_OIDC_CALLBACK:
            self.requestline = f"{self.command} {FORGE_OIDC_CALLBACK} {self.request_version}"
        return super().log_request(code, size)

    def parse_request(self):
        if not super().parse_request():
            return False
        if (self.command!="GET" and forge_service.task_log_path(self.path.partition("?")[0])
                and forge_service.wire_request(self.command,self.path)):
            self.close_connection = True
            if self.authorized():
                self.send_response(405)
                self.send_header("Allow","GET")
                self.end_headers()
            return False
        return True

    def authorized(self):
        worker_key = getattr(self.server, "forge_worker_key", None)
        token, revision = worker_key.snapshot() if worker_key else (os.environ.get("NOCTIFLUX_COMPUTE_TOKEN",""), None)
        if forge_service.wire_request(self.command, self.path):
            supplied = self.headers.get("x-api-key", "")
            if not token or not hmac.compare_digest(supplied.encode(), token.encode()):
                self.data_reply(b"Unauthorized: Invalid API key", None, 401)
                return False
            if not self.headers.get("x-agent-name", "").strip():
                self.data_reply(b"Unauthorized: Missing x-agent-name header", None, 401)
                return False
            return True
        supplied, expected = self.headers.get("Authorization",""), "Bearer "+token
        path = self.path.partition("?")[0]
        console = self.command == "GET" and path == "/sse"
        if (self.path.startswith("/remote/") or console) and self.headers.get("x-api-key") is not None:
            supplied, expected = self.headers["x-api-key"], token
        if token and hmac.compare_digest(supplied.encode(), expected.encode()):
            if self.command == "GET" and path in ("/sse", "/remote/events"):
                self.forge_worker_revision = revision
            return True
        if console:
            browser = getattr(self.server, "forge_console", None)
            if browser and forge_console.same_origin(self):
                key = forge_console.session_id(self)
                if browser.active(key):
                    self.forge_session = key
                    return True
            self.data_reply(b"", None, 401)
        else:
            self.send_error(403)
        return False

    def json_reply(self, value, *, code=200):
        return self.data_reply(json.dumps(value).encode(),"application/json",code)

    def event_reply(self, events):
        if not EVENT_CLIENTS.acquire(blocking=False):
            return self.send_error(503)
        try:
            start_event_stream(self)
            key = getattr(self, "forge_session", "")
            revision = getattr(self, "forge_worker_revision", None)
            check_at = 0
            for message in events:
                if revision is not None and self.server.forge_worker_key.snapshot()[1] != revision:
                    break
                if key and time.monotonic() >= check_at:
                    if not self.server.forge_console.active(key):
                        break
                    check_at = time.monotonic() + 1
                self.wfile.write(message)
                self.wfile.flush()
        except OSError:
            return
        finally:
            EVENT_CLIENTS.release()

    def data_reply(self, data, content_type, code, *, no_store=True, headers=None):
        self.send_response(code)
        if content_type is not None:
            self.send_header("Content-Type",content_type)
        self.send_header("Content-Length",str(len(data)))
        if no_store:
            self.send_header("Cache-Control","no-store")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if self.command!="HEAD":
            self.wfile.write(data)

    def log_reply(self, path):
        try:
            source = path.open("rb")
        except FileNotFoundError:
            return self.data_reply(b"","text/plain; charset=utf-8",200,no_store=False)
        with source:
            size = os.fstat(source.fileno()).st_size
            self.send_response(200)
            self.send_header("Content-Type","text/plain; charset=utf-8")
            self.send_header("Content-Length",str(size))
            self.end_headers()
            for block in forge_service.read_bytes(source,size):
                self.wfile.write(block)

    def send_upload(self, path, name, *, ranges=True):
        with path.open("rb") as source:
            size = os.fstat(source.fileno()).st_size
            start, end = 0, size - 1
            selected = ranges and re.fullmatch(r"bytes=([0-9]{0,20})-([0-9]{0,20})", self.headers.get("Range", ""))
            partial = bool(selected and any(selected.groups()))
            if partial:
                first, last = selected.groups()
                if first:
                    start = int(first)
                    if last:
                        end = min(end, int(last))
                else:
                    start = max(0, size - int(last))
                if start > end:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
            self.send_response(206 if partial else 200)
            self.send_header("Content-Type","application/octet-stream")
            self.send_header("Content-Disposition","attachment; filename*=UTF-8''"+quote(name,safe=""))
            if ranges:
                self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1))
            if getattr(self, "forge_session", ""):
                self.send_header("Cache-Control", "no-store")
            if partial:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            source.seek(start)
            for block in forge_service.read_bytes(source, end - start + 1):
                self.wfile.write(block)

    def remote(self):
        store = getattr(self.server,"forge",None)
        try:
            return store.serve(self,getattr(self.server,"forge_upload_limit",10 * forge_service.GIB)) if store else self.send_error(404,"Forge queue is unavailable")
        except (ConnectionError, ssl.SSLEOFError):
            return

    def do_GET(self):
        browser = getattr(self.server, "forge_console", None)
        if browser and browser.handle(self):
            return
        if not self.authorized():
            return
        if self.path=="/v1/health":
            store = getattr(self.server,"forge",None)
            if store:
                try:
                    store.database.check_owner()
                except forge_db.DatabaseError:
                    return self.send_error(503,"Forge database is unavailable")
            return self.json_reply({"status":"ready","tasks":sorted(TASKS)})
        if self.path.startswith("/remote/") or self.path.partition("?")[0] == "/sse":
            return self.remote()
        return self.send_error(404)

    def do_DELETE(self):
        if not self.authorized():
            return
        return self.remote() if self.path.startswith("/remote/") else self.send_error(404)

    def disconnected(self):
        # Opting in means the client keeps both halves open while waiting.
        conn = self.connection
        try:
            if not select.select([conn], [], [], 0)[0]:
                return False
            if not isinstance(conn, ssl.SSLSocket):
                return not conn.recv(1, socket.MSG_PEEK)
            timeout = conn.gettimeout()
            try:
                conn.setblocking(False)
                return not conn.recv(1)
            except (ssl.SSLWantReadError, ssl.SSLWantWriteError):
                return False
            finally:
                conn.settimeout(timeout)
        except (ConnectionError, ssl.SSLEOFError):
            return True

    def do_POST(self):
        browser = getattr(self.server, "forge_console", None)
        if browser and browser.handle(self):
            return
        if not self.authorized():
            return
        if self.path.startswith("/remote/"):
            return self.remote()
        if self.path=="/api/subtitle-translator/test" and getattr(self.server,"forge",None) is not None:
            return self.server.forge.translation_test(self)
        if self.path not in {"/v1/"+name for name in TASKS}:
            return self.send_error(404)
        capacity = getattr(self.server,"compute_capacity",CAPACITY)
        if not capacity.acquire(blocking=False):return self.send_error(429)
        try:
            sizes=json.loads(self.headers["X-Input-Bytes"])
            if not isinstance(sizes,list) or len(sizes) not in (1,2) or any(type(x) is not int or x<=0 for x in sizes):
                raise ValueError("Invalid input sizes")
            if sum(sizes)>MAX_BYTES or sum(sizes)!=int(self.headers["Content-Length"]):
                return self.send_error(413)
            options=json.loads(self.headers["X-Options"])
            if not isinstance(options,dict):raise ValueError("Invalid options")
            with tempfile.TemporaryDirectory() as folder:
                files=[]
                for n,size in enumerate(sizes):
                    path=Path(folder)/str(n);files.append(path)
                    with path.open("wb") as target:
                        while size:
                            block=self.rfile.read(min(size,1024*1024))
                            if not block:raise ValueError("Incomplete upload")
                            target.write(block);size-=len(block)
                if self.headers.get("X-Noctiflux-Cancellable") == "1":
                    raw = measure_until_disconnect(self.path[4:],options,files,self.disconnected)
                else:
                    raw = json.dumps(measure(self.path[4:],options,files)).encode()
            if len(raw)>16*1024**2:return self.send_error(413)
            self.send_response(200);self.send_header("Content-Type","application/json")
            self.send_header("Content-Length",str(len(raw)));self.end_headers();self.wfile.write(raw)
        except (InterruptedError, ConnectionError, ssl.SSLEOFError):
            return
        except (OSError,ValueError,TypeError,KeyError,subprocess.SubprocessError):
            with suppress(ConnectionError, ssl.SSLEOFError):
                self.send_error(400,"Invalid media measurement")
        finally:
            capacity.release()


def configured():
    return bool(forge_settings.current()["url"])


def connect(config,timeout=660):
    if not config["url"] or not config["token"]:
        raise ValueError("Configure a Forge URL and key")
    address = forge_settings.validate(config["url"])
    connection = http.client.HTTPSConnection if address.scheme=="https" else http.client.HTTPConnection
    return address.path.rstrip("/"),connection(address.hostname,address.port,timeout=timeout)


def start_event_stream(handler):
    handler.close_connection = True
    handler.connection.settimeout(20)
    handler.send_response(200)
    handler.send_header("Content-Type","text/event-stream")
    handler.send_header("Cache-Control","no-cache, no-store")
    handler.send_header("X-Accel-Buffering","no")
    handler.send_header("Connection","close")
    handler.end_headers()


def stream_events(handler, config, *, console=False):
    try:
        prefix, conn = connect(config,timeout=20)
    except ValueError as error:
        return handler.send_error(400,str(error))
    if not EVENT_CLIENTS.acquire(blocking=False):
        conn.close()
        return handler.send_error(503)
    streaming = False
    try:
        with closing(conn):
            route = "/sse" if console else "/remote/events"
            conn.request("GET", prefix + route, headers={"x-api-key":config["token"]})
            with conn.getresponse() as response:
                if response.status!=200 or not response.getheader("Content-Type","").startswith("text/event-stream"):
                    return handler.send_error(502,"Forge events are unavailable")
                start_event_stream(handler)
                streaming = True
                deadline = time.monotonic()+60
                while time.monotonic()<deadline:
                    line = response.readline(8192)
                    if not line or not line.endswith(b"\n"):
                        return
                    handler.wfile.write(line)
                    handler.wfile.flush()
    except (OSError,http.client.HTTPException):
        if not streaming:
            with suppress(OSError):
                handler.send_error(502,"Could not reach Forge events")
    finally:
        EVENT_CLIENTS.release()


def check_cancelled(cancelled):
    if cancelled and cancelled():
        raise InterruptedError("Processing cancelled")


@contextmanager
def job_connection(conn, cancelled):
    """Close the connected socket on cancellation, including detached HTTP response sockets."""
    with closing(conn):
        if cancelled is None:
            yield conn
            return
        check_cancelled(cancelled)
        conn.connect()
        check_cancelled(cancelled)
        network = conn.sock
        finished = threading.Event()
        interruptions = []

        def watch():
            while not finished.wait(.15):
                try:
                    check_cancelled(cancelled)
                except Exception as exc:
                    interruptions.append(exc)
                    with suppress(OSError):
                        network.shutdown(socket.SHUT_RDWR)
                    return

        monitor = threading.Thread(target=watch, daemon=True)
        monitor.start()
        try:
            try:
                yield conn
            finally:
                finished.set()
                monitor.join()
        except Exception:
            if interruptions:
                raise interruptions[0] from None
            check_cancelled(cancelled)
            raise


def service_json(config, method, route, header, body=None, *, timeout=5,
                 read_error=False, response_limit=1024*1024, allow_empty=False, agent=None):
    prefix,conn = connect(config, timeout=timeout)
    try:
        headers = {header:("Bearer " if header=="Authorization" else "")+config["token"]}
        if agent:
            headers["x-agent-name"] = agent
        if body is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(body).encode()
        conn.request(method,prefix+route,body,headers)
        response = conn.getresponse()
        if response.status != 200:
            if read_error:
                try:
                    problem = json.loads(response.read(4096))
                except ValueError:
                    problem = None
                if isinstance(problem,dict) and isinstance(problem.get("error"),str):
                    raise ValueError(problem["error"])
            raise ValueError(f"Forge returned HTTP {response.status}")
        content = response.read(response_limit+1)
        if len(content)>response_limit:
            raise ValueError("Forge response exceeds the configured size limit")
        return None if allow_empty and not content else json.loads(content)
    except (OSError,http.client.HTTPException):
        raise ValueError("Could not reach the Forge service") from None
    finally:
        conn.close()


def health(config):
    state = service_json(config,"GET","/v1/health","Authorization")
    if not isinstance(state,dict) or state.get("status")!="ready" or not isinstance(state.get("tasks"),list):
        raise ValueError("Forge returned an invalid health response")
    return state


def queue_view(config, filters):
    values = {field:filters.get(field, "") for field in ("view","status","type")}
    if (cursor := filters.get("cursor")) is not None:
        values["cursor"] = cursor
    if not all(isinstance(value,str) and len(value)<=80 for value in values.values()):
        raise ValueError("Invalid Forge queue filter")
    return service_json(config,"GET","/remote/queue?"+urlencode(values),"x-api-key")


def dashboard(config, filters):
    values = {field:filters.get(field, "") for field in ("dateRange","taskType","status")}
    if not all(isinstance(value,str) and len(value)<=80 for value in values.values()):
        raise ValueError("Invalid Forge dashboard filter")
    return service_json(config,"GET","/remote/dashboard?"+urlencode(values),"x-api-key")


def recent(config):
    tasks = service_json(config,"GET","/remote/tasks","x-api-key")
    if not isinstance(tasks,list):
        raise ValueError("Forge returned an invalid task list")
    return tasks


def task_log(config, task_id):
    try:
        key = str(UUID(task_id))
    except (TypeError,ValueError,AttributeError):
        raise ValueError("Choose a Forge task") from None
    return service_json(config,"GET",f"/remote/task/{key}/log?format=noctiflux","x-api-key",response_limit=4*1024**2)


def task_details(config, task_id):
    try:
        key = str(UUID(task_id))
    except (TypeError,ValueError,AttributeError):
        raise ValueError("Choose a Forge task") from None
    return service_json(config,"GET",f"/remote/task/{key}/details","x-api-key",response_limit=4*1024**2)


def cancel(config, task_id):
    key = str(UUID(task_id))
    response = service_json(config,"POST",f"/remote/task/{key}/cancel","x-api-key",
                            allow_empty=True,agent="Noctiflux Forge desk")
    return {"id":key} if response is None else response


def task_settings(config, change=None):
    return service_json(config,"GET" if change is None else "POST","/remote/settings","x-api-key",change)


def service_options(config, change=None):
    return service_json(config,"GET" if change is None else "POST","/remote/service-options","x-api-key",change)


def upload_storage(config, change=None, *, cursor=None):
    route = "/remote/upload-storage"
    if cursor is not None:
        if not isinstance(cursor,str) or len(cursor)>80:
            raise ValueError("Invalid Forge upload cursor")
        route += "?" + urlencode({"cursor":cursor})
    return service_json(config,"GET" if change is None else "POST",route,"x-api-key",change)


def delete_uploads(config, identifier=None):
    route = "/remote/uploads" if identifier is None else f"/remote/upload/{UUID(identifier)}"
    try:
        return service_json(config, "DELETE", route, "x-api-key", timeout=30)
    except ValueError as error:
        if str(error) == "Forge returned HTTP 409":
            raise ValueError("This upload is used by a queued or running Forge task") from None
        raise


def stream_upload(handler, config, identifier):
    try:
        key = str(UUID(identifier))
    except ValueError:
        return handler.send_error(400, "Invalid upload ID")
    prefix, conn = connect(config, timeout=120)
    headers = {"x-api-key":config["token"],"x-agent-name":"Noctiflux Forge desk"}
    if requested := handler.headers.get("Range"):
        headers["Range"] = requested
    try:
        conn.request("GET", prefix + "/remote/download/" + key + "?format=noctiflux", headers=headers)
        with conn.getresponse() as response:
            if response.status not in (200, 206, 416):
                return handler.send_error(404 if response.status==404 else 502)
            byte_count = response.getheader("Content-Length", "")
            if not re.fullmatch(r"[0-9]{1,16}", byte_count):
                return handler.send_error(502, "Forge did not return an upload size")
            handler.send_response(response.status)
            handler.send_header("Cache-Control", "no-store")
            handler.send_header("Content-Type", "application/octet-stream")
            handler.send_header("Content-Length", byte_count)
            for header in ("Content-Disposition", "Accept-Ranges", "Content-Range"):
                value = response.getheader(header)
                if value and not any(ord(char)<32 for char in value):
                    handler.send_header(header, value)
            handler.end_headers()
            shutil.copyfileobj(response, handler.wfile, length=1024*1024)
    finally:
        conn.close()


def translation_preview(config, values):
    return service_json(config,"POST","/api/subtitle-translator/test","Authorization",values,
                        timeout=660,read_error=True,response_limit=forge_service.MAX_RESULT)


def providers(config, change=None):
    preview = isinstance(change,dict) and change.get("action") in ("models","test")
    return service_json(config,"GET" if change is None else "POST","/remote/providers","x-api-key",change,
                        timeout=250 if preview else 5)


def speech_models(config, change=None):
    return service_json(config,"GET" if change is None else "POST","/remote/models","x-api-key",change)


def submit_manual(config, kind, inputs, label, agent):
    name, title, values = forge_catalog.manual(kind,inputs)
    search = urlencode({"origin":"manual","format":"noctiflux",
                        "displayName":label.strip()[:200] if isinstance(label,str) and label.strip() else title})
    return forge_call(config,"POST",f"/remote/task/{name}?{search}",agent,body=values)


def upload_manual(config, stream, size, name, agent):
    if not 0<size<=MAX_BYTES or not name or len(name)>255 or any(ord(c)<32 for c in name):
        raise ValueError("Enter a valid Forge input file")
    prefix,conn = connect(config,timeout=120)
    headers = {"x-api-key":config["token"],"x-agent-name":agent.encode("ascii","replace").decode(),
               "x-file-name":name.encode("ascii","replace").decode(),
               "Content-Type":"application/octet-stream","Content-Length":str(size)}
    try:
        conn.request("POST",prefix+"/remote/upload?format=noctiflux",forge_service.read_bytes(stream,size),headers)
        response = conn.getresponse()
        if response.status == 507:
            raise ValueError("Forge upload storage is full")
        if response.status == 413:
            raise ValueError("The file exceeds the Forge upload size limit")
        if response.status!=200:
            raise ValueError(f"Forge upload returned HTTP {response.status}")
        return {"id":str(UUID(json.loads(response.read(65536))["id"]))}
    except (OSError,http.client.HTTPException):
        raise ValueError("Could not upload to the Forge service") from None
    finally:
        conn.close()


def task_result(config, key, agent):
    state = forge_call(config,"GET",f"/remote/task/{UUID(key)}?format=noctiflux",agent)
    result = state.get("result")
    if state.get("status") != 2:
        raise ValueError("This Forge task has no completed result")
    if isinstance(result,str):
        result = json.loads(result)
        if isinstance(result,dict):
            result = {key[:1].lower()+key[1:]:value for key,value in result.items()}
            if isinstance(result.get("tracks"),list):
                if not all(isinstance(track,dict) for track in result["tracks"]):
                    raise ValueError("Forge returned an invalid subtitle track")
                result["tracks"] = [{key[:1].lower()+key[1:]:value for key,value in track.items()}
                                    for track in result["tracks"]]
    if not isinstance(result,dict):
        raise ValueError("This Forge task has no completed result")
    return result


def subtitle_download(result, index):
    if type(index) is not int or index<0:
        raise ValueError("Choose a subtitle track")
    tracks = result.get("tracks")
    filename = None
    if isinstance(tracks,list) and index<len(tracks):
        track = tracks[index]
        text = track.get("content") if isinstance(track,dict) else None
        name = track.get("name") if isinstance(track,dict) else None
        if isinstance(name, str) and re.fullmatch(r"[a-zA-Z0-9 _().'-]{1,160}\.srt", name):
            filename = name
    elif index==0 and tracks is None:
        text = next((result[k] for k in ("srtContent","translatedSrt","syncedSubtitle") if k in result),None)
    else:
        text = None
    if not isinstance(text,str) or not text:
        raise ValueError("This Forge task has no subtitle text for that track")
    suffix = result.get("format")
    return text.encode(),filename or f"subtitles.{suffix if suffix in ('ass','ssa') else 'srt'}"


def forge_call(config, method, route, agent, *, body=None, media=None, optional=False,
               cancelled=None, timeout=30):
    prefix,conn = connect(config, timeout=timeout)
    headers = {"x-api-key":config["token"],"x-agent-name":agent.encode("ascii","replace").decode()}
    if optional:
        headers["Authorization"] = "Bearer "+config["token"]
    try:
        with job_connection(conn, cancelled):
            if media is not None:
                with media.open("rb") as source:
                    headers["x-file-name"] = media.name.encode("ascii","replace").decode()
                    headers["Content-Length"] = str(os.fstat(source.fileno()).st_size)
                    headers["Content-Type"] = "application/octet-stream"
                    try:
                        conn.request(method,prefix+route,source,headers)
                    except (BrokenPipeError,ConnectionResetError,ssl.SSLEOFError):
                        if not optional:
                            raise
            else:
                if body is not None:
                    headers["Content-Type"] = "application/json"
                    body = json.dumps(body).encode()
                conn.request(method,prefix+route,body,headers)
            try:
                response = conn.getresponse()
            except (ConnectionError, ssl.SSLEOFError) as error:
                # No task has been submitted while acquiring an upload ID.
                if optional and media is not None:
                    raise ForgeRouteUnavailable("Forge closed the upload before responding") from error
                raise
            with response:
                if optional and response.status in (404,405):
                    raise ForgeRouteUnavailable("This server does not accept asynchronous Forge tasks")
                if response.status==403 and method=="POST" and route.startswith("/remote/task/") and (
                        response.getheader("Content-Type","").startswith("text/plain")):
                    reason = response.read(256).decode("utf-8","replace")
                    if re.fullmatch(r"Task type [A-Za-z0-9]+ is disabled on this Forge", reason):
                        raise forge_service.TaskDisabledError(reason)
                if response.status != 200:
                    raise ValueError(f"Forge returned HTTP {response.status}")
                raw = response.read(forge_service.MAX_RESULT+1)
            if len(raw)>forge_service.MAX_RESULT:
                raise ValueError("Forge result exceeds 16 MiB")
            if not raw and method=="POST" and route.endswith("/cancel"):
                return {}
            state = json.loads(raw)
            if not isinstance(state,dict):
                raise ValueError("Forge returned an invalid task response")
            return {key.casefold():value for key,value in state.items()}
    except InterruptedError:
        raise
    except (OSError,http.client.HTTPException):
        raise ValueError("Could not reach the Forge service") from None


def subtitle_text(path):
    if path.stat().st_size > forge_service.MAX_RESULT:
        raise ValueError("Subtitle text exceeds 16 MiB")
    return path.read_text(encoding="utf-8-sig")


def upload_guid(config, agent, path, *, cancelled=None):
    result = forge_call(config,"POST","/remote/upload?format=noctiflux",agent,media=path,optional=True,cancelled=cancelled)
    return str(UUID(result["id"]))


def forge_loudness(config, agent, path, options, *, cancelled=None, audio_as_flac=False):
    target = options.get("target", (-14,8,-1))
    loudnorm_filter(target)
    index = integer(options.get("index",0),4096)
    limit = seconds(options.get("length",0))
    clip = ["-t",limit] if float(limit)>0 else []
    with tempfile.TemporaryDirectory() as directory:
        extracted = Path(directory) / "track.mka"
        args = ["ffmpeg", "-v", "error", "-nostdin", *INPUT_OPTIONS, "-i", str(path),
                "-map", f"0:{index}", "-vn", "-sn", "-dn", *clip]
        if audio_as_flac or ffmpeg_with_progress([*args, "-c:a", "copy", str(extracted)],
                                                cancelled=cancelled, timeout=600).returncode:
            extracted = extracted.with_suffix(".flac")
            ffmpeg_with_progress([*args, "-c:a", "flac", str(extracted)], cancelled=cancelled, timeout=600).check_returncode()
        uploaded = upload_guid(config,agent,extracted,cancelled=cancelled)
    payload = dict(fileGuid=uploaded, targetLoudness=target[0], loudnessRange=target[1], truePeakMax=target[2])
    return payload, extracted.suffix == ".mka"


def forge_request(config, task, options, paths, job, *, audio_as_flac=False):
    name,agent,cancelled = job
    agent = agent or "Noctiflux"
    check_cancelled(cancelled)
    payload = {}
    uploaded_mka = False
    if task=="vmaf":
        payload = dict(vmafFps=integer(options.get("fps",0),240),fourK=options.get("four_k") is True,
                       pixelFormat=options.get("pixel_format",""),
                       sourceFileGuid=upload_guid(config,agent,paths[0],cancelled=cancelled),
                       transcodedFileGuid=upload_guid(config,agent,paths[1],cancelled=cancelled))
    elif task=="loudness":
        payload, uploaded_mka = forge_loudness(config, agent, paths[0], options,
                                              cancelled=cancelled, audio_as_flac=audio_as_flac)
    elif task in ("subtitle-language","subtitle-translation"):
        payload["srtContent"] = subtitle_text(paths[0])
        if task=="subtitle-translation":
            from native_builder import canon

            payload.update(sourceLanguageCode=canon(options["source"]), targetLanguageCode=canon(options["target"]))
            if options.get("require_configured_provider"):
                payload["requireConfiguredProvider"] = True
    else:
        payload["fileGuid"] = upload_guid(config,agent,paths[0],cancelled=cancelled)
        if task=="subtitle-sync":
            payload.update(subtitleContent=subtitle_text(paths[1]),format=options["format"],
                           maxOffsetSeconds=options["max_offset"],fixFramerate=options["fix_framerate"])
        if task=="subtitle-pgs" and options.get("language"):
            payload["language"] = options["language"]
        if task=="subtitle-speech":
            forced = options.get("forced_language")
            target = options.get("target_language", forced)
            payload.update(fullSubtitles=options.get("full_subtitles", True),
                           forceSubtitles=bool(forced),translateLanguage=target)
    check_cancelled(cancelled)
    query = urlencode({"displayName":name or FORGE_TASKS[task],"format":"noctiflux"})
    submitted = forge_call(config,"POST",f"/remote/task/{FORGE_TASKS[task]}?{query}",agent,
                           body=payload,optional=True,cancelled=cancelled)
    route = "/remote/task/"+str(UUID(submitted["id"]))
    # Waiting in the queue and reported progress do not count against a task.
    patience = 3900 if task in ("subtitle-pgs","subtitle-speech","vmaf") else 1200
    deadline = time.monotonic()+patience
    last_day = time.monotonic()+86400
    seen = None
    unanswered = 0
    try:
        while True:
            check_cancelled(cancelled)
            if time.monotonic()>=min(deadline,last_day):
                raise TimeoutError("Forge task timed out")
            try:
                status = forge_call(config,"GET",route+"?format=noctiflux",agent,cancelled=cancelled)
                state = str(status["status"]).casefold()
                unanswered = 0
            except (ValueError,KeyError):
                # The task may still be running. Give up only when the service stays silent.
                unanswered += 1
                if unanswered>=STATUS_ATTEMPTS:
                    raise ValueError("Forge stopped answering") from None
                time.sleep(unanswered)
                continue
            check_cancelled(cancelled)
            if state in ("0","queued","pending") or status.get("progress")!=seen:
                seen = status.get("progress")
                deadline = time.monotonic()+patience
            if state in ("2","complete","completed","success","succeeded"):
                break
            if state not in ("0","1","queued","running","processing","pending"):
                break
            time.sleep(.3)
    except (InterruptedError,TimeoutError,ValueError):
        try:
            forge_call(config,"POST",route+"/cancel",agent,timeout=2)
        except ValueError:
            pass
        raise
    if state not in ("2", "complete", "completed", "success", "succeeded"):
        failure = status.get("error") or "Forge task failed"
        if uploaded_mka:
            from forge_audio import UNSUPPORTED_AUDIO

            if any(indicator in failure for indicator in UNSUPPORTED_AUDIO):
                return forge_request(config, task, options, paths, job, audio_as_flac=True)
        raise ValueError(failure)
    result = status.get("result")
    if isinstance(result,str):
        result = json.loads(result)
    if not isinstance(result,dict):
        raise ValueError("Forge returned an invalid result")
    result = {key.casefold():value for key,value in result.items()}
    if task=="vmaf":
        score = result.get("vmaf")
        if type(score) not in (int,float) or not math.isfinite(score):
            raise ValueError("Forge returned no VMAF score")
        return {"score":score}
    if task=="loudness":
        filter_ = result.get("filter")
        if not isinstance(filter_,str) or not filter_.startswith("loudnorm="):
            raise ValueError("Forge returned no loudness filter")
        arguments = filter_[len("loudnorm="):].split(":")
        options = [value.split("=", 1) for value in arguments if "=" in value]
        fields = {key.casefold(): value for key, value in options}
        readings = {field.casefold(): name for field, name in LOUDNESS_VALUES.items()}
        present = fields.keys() & readings.keys()
        if present and len(present) != len(LOUDNESS_VALUES):
            raise ValueError("Forge returned incomplete loudness measurements")
        measured = {name:fields.get(field,"nan") for field,name in readings.items()}
        for reading in measured.values():
            float(reading)
        result = measured | {"linear":fields.get("linear","").casefold()=="true"}
        recognized_numbers = set(readings) | {"i", "lra", "tp"}
        scalar_options = {"linear": {"true", "false"}, "print_format": {"none", "summary", "json"}}
        if len(options) == len(arguments) and all(
            (key.casefold() in recognized_numbers and LOUDNESS_NUMBER.fullmatch(value))
            or value in scalar_options.get(key, ()) for key, value in options
        ):
            result["filter"] = filter_
        return result
    if task in ("audio-language","subtitle-language"):
        detected = result.get("detectedlanguagecode") or result.get("languagecode")
        if not isinstance(detected,str) or not detected:
            raise ValueError("Forge returned no language")
        output = {"language":detected}
        if "confidence" in result:
            output["confidence"] = result["confidence"]
        return output
    if task=="subtitle-speech":
        tracks = result.get("tracks")
        if not isinstance(tracks,list):
            raise ValueError("Forge returned an invalid subtitle track list")
        if not tracks:
            raise ValueError("Forge did not return any subtitle tracks for generation.")
        output = {"srt":""}
        for track in tracks:
            if not isinstance(track,dict):
                continue
            fields = {key.casefold():value for key,value in track.items()}
            if not isinstance(fields.get("content"),str):
                continue
            if str(fields.get("kind","")).casefold()=="forced":
                output.setdefault("forced_srt",fields["content"])
            elif not output["srt"]:
                output["srt"] = fields["content"]
                output["language"] = fields.get("languagecode") or "und"
        return output
    key,field = {"subtitle-translation":("srt","translatedsrt"),"subtitle-sync":("text","syncedsubtitle"),
                 "subtitle-pgs":("srt","srtcontent")}[task]
    if not isinstance(result.get(field),str):
        raise ValueError("Forge returned no subtitle text")
    return {key:result[field]}


def request(task,options,*paths):
    config = forge_settings.current()
    paths=[Path(p) for p in paths]
    job = forge_settings.active_job.get()
    compatible_vmaf = task!="vmaf" or not any(options.get(key) for key in ("index","seek","length","crop"))
    if job is not None and task in FORGE_TASKS and compatible_vmaf:
        try:
            return forge_request(config,task,options,paths,job)
        except ForgeRouteUnavailable:
            pass
    if task == "subtitle-translation" and options.get("require_configured_provider"):
        raise ValueError("A configured Forge translation provider is required")
    if task=="subtitle-pgs":
        options = {key:value for key,value in options.items() if key!="language"}
    if task=="subtitle-speech":
        options = {key:value for key,value in options.items() if key=="forced_language"}
    token = config["token"]
    cancelled = job[2] if job is not None else None
    prefix,conn = connect(config)
    sizes=[p.stat().st_size for p in paths]
    with job_connection(conn, cancelled):
        conn.putrequest("POST",prefix+"/v1/"+task)
        for k,v in {"Authorization":"Bearer "+token,"Content-Length":str(sum(sizes)),
                    "X-Input-Bytes":json.dumps(sizes),"X-Options":json.dumps(options)}.items():conn.putheader(k,v)
        if cancelled is not None:
            conn.putheader("X-Noctiflux-Cancellable", "1")
        conn.endheaders()
        for path in paths:
            with path.open("rb") as f:
                for chunk in iter(lambda:f.read(1024*1024),b""):conn.send(chunk)
        with conn.getresponse() as response:
            if response.status!=200:raise ValueError(f"Compute service returned HTTP {response.status}")
            data=response.read(16*1024**2+1)
        check_cancelled(cancelled)
        if len(data)>16*1024**2:raise ValueError("Compute result exceeds 16 MiB")
        return json.loads(data)


class IPv6ForgeServer(ThreadingHTTPServer):
    address_family = socket.AF_INET6


if __name__=="__main__":
    if sys.argv[1:] == ["--measure-stdin"]:
        task, options, files = json.load(sys.stdin)
        sys.stdout.write(json.dumps(measure(task, options, [Path(path) for path in files])))
        raise SystemExit
    p=argparse.ArgumentParser()
    p.add_argument("--port",type=int,default=8790)
    p.add_argument("--listen", type=ip_address, default=os.getenv("NOCTIFLUX_COMPUTE_LISTEN", "127.0.0.1"),
                   help="IPv4 or IPv6 listen address")
    p.add_argument("--workers",type=int,help="Set and save the concurrent task limit at startup")
    p.add_argument("--console", action="store_true", help="Enable the standalone Forge browser console")
    p.add_argument("--data",type=Path,default=Path(os.getenv("NOCTIFLUX_FORGE_DATA",
                   Path.home()/".local/share/noctiflux/forge")))
    args=p.parse_args()
    if args.workers is not None and not 1 <= args.workers <= forge_service.MAX_WORKERS:
        p.error("Choose from 1 to 32 total workers")
    from backup import exclusive
    args.data.mkdir(parents=True,exist_ok=True,mode=0o700)
    server_type = IPv6ForgeServer if args.listen.version == 6 else ThreadingHTTPServer
    with exclusive(args.data), server_type((str(args.listen),args.port), Handler) as server:
        server.forge_external_listener = not args.listen.is_loopback
        try:
            server.forge_worker_key = WorkerKey(args.data)
        except (ValueError, OSError) as error:
            p.error(str(error))
        if not server.forge_worker_key.value:
            p.error("Set NOCTIFLUX_COMPUTE_TOKEN before the first startup")
        server.compute_capacity = forge_service.SlotLimit()
        raw_limit = os.getenv("FORGE_MAX_UPLOAD_BYTES", "")
        server.forge_upload_limit = (int(raw_limit.strip())
                                     if re.fullmatch(r"\+?[0-9]{1,19}", raw_limit.strip()) else 0)
        if not 0 < server.forge_upload_limit < 2**63:
            server.forge_upload_limit = 10 * forge_service.GIB
        try:
            server.forge = forge_service.Store(args.data,server.compute_capacity,args.workers,
                                              os.environ.get("FORGE_DB_CONNECTION",""))
            server.forge.worker_key = server.forge_worker_key
            if args.console:
                try:
                    server.forge_console = forge_console.Console(server.forge, subtitle_download, server.server_port)
                except BaseException:
                    server.forge.close()
                    raise
        except (ValueError,forge_db.DatabaseError) as error:
            p.error(str(error))

        def stop(*_):
            raise KeyboardInterrupt

        signal.signal(signal.SIGTERM,stop)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.forge.close()
            if args.console:
                server.forge_console.close()
