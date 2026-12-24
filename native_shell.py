"""Execute trusted command scripts selected by a native flow."""
from contextlib import contextmanager
import hashlib
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path
from queue import Empty, Full, Queue
from threading import Event, Thread

from native_variables import format_value, lookup
from script_documents import EXTENSIONS, leading_imports
from system_script_runtime import interpreter

SCRIPT_TYPES = {
    "script.shell": 1,
    "script.batch": 2,
    "script.powershell": 3,
}
SAVED_SCRIPT_TYPES = {language: kind for kind, language in SCRIPT_TYPES.items()}
COMMAND_TYPES = {kind:language for language,kind in SAVED_SCRIPT_TYPES.items()}
TOKEN = r"\{([a-zA-Z_][\w.]*)(?:\|([^{}]*))?\}"
PLACEHOLDER = re.compile(r"(?<!\$)(?P<quoted>'" + TOKEN + r"')|(?<!\$)" + TOKEN)
HEREDOC = re.compile(r"""(?<!<)<<(?!<)(-?)[ \t]*(?:'([^'\n]+)'|"([^"\n]+)"|([\w.-]+))""")
SET_WORKING = "SETWORKINGFILE="
CAPABILITY = "commandWorkflowScripts"
HEADER = "X-Command-Workflow-Scripts"
SAVED_CAPABILITY = "savedNativeScripts"
SAVED_HEADER = "X-Saved-Native-Scripts"
WINDOWS_COMMAND_ERRORS = {
    2: "Cannot run a .bat file on a non Windows system",
    3: "Cannot run a PowerShell file on a non Windows system",
}
HELPERS = {
    1: 'Job_SetWorkingFile() { printf "SETWORKINGFILE=%s\\n" "$1"; }\n',
    2: ('@chcp 65001 >nul\n@setlocal EnableDelayedExpansion\n@goto :Job_Start\n'
        ':Job_SetWorkingFile\n@setlocal DisableDelayedExpansion\n@set "HF_SCRIPT_WORKING=%~1"\n'
        '@setlocal EnableDelayedExpansion\n@echo SETWORKINGFILE=!HF_SCRIPT_WORKING!\n'
        '@endlocal\n@endlocal\n@exit /b 0\n:Job_Start\n'),
    3: ("[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new()\n"
        'function SetWorkingFile([string]$Path) { Write-Output ("SETWORKINGFILE=" + $Path) }\n'
        '$Job = [pscustomobject]@{}\n'
        '$Job | Add-Member -MemberType ScriptMethod -Name SetWorkingFile -Value '
        '{ param($Path) SetWorkingFile $Path }\n'),
}


class CommandPlatformUnavailable(ValueError):
    """A workflow reached a command that its current runner cannot execute."""


def can_replace_working(model):
    return re.search(r"SetWorkingFile", model["code"], re.IGNORECASE) is not None


def command_nodes(steps):
    if not isinstance(steps, dict) or steps.get("nativeDraft"):
        return
    from native_javascript import saved_document

    bundle = steps.get("scriptBundle")
    plans = steps["definitions"].values() if "definitions" in steps else (steps,)
    for plan in plans:
        for node in plan.get("nodes", ()) if isinstance(plan, dict) else ():
            kind = node.get("native")
            if kind in SCRIPT_TYPES:
                yield node.get("id"), kind, SCRIPT_TYPES[kind], node.get("model", {}).get("outputs")
            elif (script := saved_document(kind, bundle)) and script.get("language") in (1, 2, 3):
                yield node["id"], "ScriptNode", script["language"], len(script["outputs"])


def has_posix_command(steps):
    return any(language == 1 for _, _, language, _ in command_nodes(steps))


def command_output_failure(steps, part, kind, reason):
    match = re.fullmatch(r"Unexpected output: (-?[0-9]{1,10})", reason)
    if match is None:
        return False
    port = int(match[1])
    return any(node == part and element == kind and type(outputs) is int and not 0 <= port <= outputs
               for node, element, _, outputs in command_nodes(steps))


@contextmanager
def script_input(path, original, name, model, *, preserve_name=False):
    source = Path(path)
    if source != Path(original) or not (preserve_name or can_replace_working(model)):
        yield source, None
        return
    from native_files import leaf
    filename = Path(name).name
    if not leaf(filename):
        raise ValueError("Invalid script working filename")
    with tempfile.TemporaryDirectory(prefix=".script-input-", dir=source.parent) as directory:
        copy = Path(directory) / filename
        shutil.copyfile(source, copy)
        yield copy, Path(directory)


def required_capabilities(steps):
    if not isinstance(steps, dict):
        return set()
    plans = steps["definitions"].values() if "definitions" in steps else (steps,)
    from native_javascript import DYNAMIC_CAPABILITY, IMPORT_CAPABILITY, SCOPE_CAPABILITY, saved_document
    bundle = steps.get("scriptBundle") or {}
    capabilities = {IMPORT_CAPABILITY} if bundle.get("extendedImports") else set()
    if bundle.get("dynamicImports"):
        capabilities.add(DYNAMIC_CAPABILITY)
    for plan in plans:
        for node in plan.get("nodes", ()) if isinstance(plan, dict) else ():
            kind = node.get("native")
            language = SCRIPT_TYPES.get(kind)
            if document := saved_document(kind, bundle):
                if document.get("language", 0):
                    capabilities.add(SAVED_CAPABILITY)
                elif document.get("parameters") or next(leading_imports(document["code"]), None):
                    capabilities.add(SCOPE_CAPABILITY)
                continue
            if language == 1:
                if can_replace_working(node["model"]):
                    capabilities.add(CAPABILITY)
            elif language in (2, 3) and literal_script_output(kind, node["model"]) is None:
                capabilities.add(CAPABILITY)
    return capabilities


def digest(code):
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


def approved(code, language=1):
    root = os.environ.get("NOCTIFLUX_TRUSTED_SHELL_DIR")
    if not root:
        return False
    path = Path(root) / (digest(code) + EXTENSIONS[language])
    try:
        return path.is_file() and path.read_bytes() == code.encode("utf-8")
    except OSError:
        return False


def output_count(model, *, minimum_outputs=1):
    if (isinstance(model, dict) and set(model) == {"code", "outputs"}
            and isinstance(model["code"], str) and type(model["outputs"]) is int
            and minimum_outputs <= model["outputs"] <= 255):
        return model["outputs"]
    return None


def supported_model(model, language=1, *, minimum_outputs=1):
    return (output_count(model, minimum_outputs=minimum_outputs) is not None
            and approved(model["code"], language))


def evaluate(model, working_path, original_path, variables=None, source_name=None):
    return execute(1, model, working_path, original_path, variables, source_name=source_name)[0]


def shell_environment():
    inherited = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "SYSTEMROOT", "WINDIR",
                 "COMSPEC", "PATHEXT", "USERPROFILE", "TEMP", "TMP", "PSMODULEPATH")
    return {key: os.environ[key] for key in inherited if key in os.environ}


def single_quoted(code, positions):
    """The positions that fall inside single quotes, where a shell expands nothing."""
    inside = set()
    wanted = set(positions)
    index, quote, pending = 0, None, []
    while index < len(code):
        character = code[index]
        if quote == "'":
            if index in wanted:
                inside.add(index)
            if character == "'":
                quote = None
        elif character == "\\":
            index += 1
        elif quote == '"':
            if character == '"':
                quote = None
        elif character in "'\"":
            quote = character
        elif character == "#" and (index == 0 or code[index - 1] in " \t\n;&|()"):
            while index + 1 < len(code) and code[index + 1] != "\n":
                index += 1
        elif here := HEREDOC.match(code, index):
            pending.append((here[1], here[2] or here[3] or here[4]))
            index = here.end() - 1
        elif character == "\n" and pending:
            for dash, word in pending:
                while index + 1 < len(code):
                    end = code.find("\n", index + 1)
                    end = len(code) if end < 0 else end
                    line = code[index + 1:end]
                    index = end
                    if (line.lstrip("\t") if dash else line) == word:
                        break
            pending = []
            index -= index < len(code)
        index += 1
    return set() if quote == "'" else inside


def execute(language, model, working_path, original_path, variables=None, *,
            source_name=None, log=None, cancelled=None, named=False, logical_working=False,
            validate_output=True):
    if not supported_model(model, language, minimum_outputs=0 if named else 1):
        raise ValueError("Shell script needs an identical operator-installed copy on this worker")
    if os.name == "nt" and language == 1:
        raise CommandPlatformUnavailable("Cannot run a SH script on a Windows system")
    if os.name != "nt" and language in WINDOWS_COMMAND_ERRORS:
        raise CommandPlatformUnavailable(WINDOWS_COMMAND_ERRORS[language])
    launcher = interpreter(language)
    src = Path(working_path).resolve()
    origin = Path(source_name) if source_name and Path(source_name).is_absolute() else Path(original_path).resolve()
    values = dict(variables or {})
    values.update({"file.original.path":str(origin),"folder.original.path":str(origin.parent)})
    if not logical_working:
        values["file.path"] = str(src)
    env = shell_environment()

    def expand(match):
        quoted = match["quoted"] is not None
        key, pattern = match.group(2, 3) if quoted else match.group(4, 5)
        value = lookup(values, key)
        if value is None:
            return match[0]
        name = "HF_VALUE_" + str(len(env))
        env[name] = format_value(value, pattern or "")
        if language == 2:
            return "!" + name + "!"
        if language == 3:
            return "${env:" + name + "}"
        reference = "${" + name + "}"
        if match.start() in quoted_places:
            # Close the single quotes around the value, which a shell would otherwise print as text.
            return "'\"" + reference + "\"'"
        return '"' + reference + '"' if quoted else reference

    quoted_places = single_quoted(model["code"], [match.start() for match in PLACEHOLDER.finditer(model["code"])
                                                  if match["quoted"] is None]) if language == 1 else ()
    code = PLACEHOLDER.sub(expand,model["code"])
    downloader = os.environ.get("NOCTIFLUX_YTDLP")
    if language == 1 and downloader:
        env["HF_YTDLP"] = downloader
        code = re.sub(r"(?m)^([ \t]*)/app/common/yt-dlp/yt-dlp(?=[ \t]|$)",
                      r'\1"${HF_YTDLP}"', code)
    workspace = Path(original_path).resolve().parent
    with tempfile.TemporaryDirectory(prefix="noctiflux-shell-") as temp:
        script = Path(temp) / ("step" + EXTENSIONS[language])
        script.write_text(HELPERS[language] + code, encoding="utf-8-sig" if language == 3 else "utf-8")
        with tempfile.TemporaryFile(mode="w+t", encoding="utf-8", errors="replace") as stdout, \
                tempfile.TemporaryFile(mode="w+t", encoding="utf-8", errors="replace") as stderr:
            with subprocess.Popen([*launcher, str(script)], cwd=workspace, env=env, stdin=subprocess.DEVNULL,
                                  stdout=stdout, stderr=stderr, start_new_session=os.name == "posix") as proc:
                port = wait(proc, cancelled)
            target = None
            stdout.seek(0)
            for line in stdout:
                if line.upper().startswith(SET_WORKING):
                    target = line[len(SET_WORKING):].strip()
                elif log:
                    log("Info: " + line.rstrip("\r\n"))
            stderr.seek(0)
            last_error = ""
            for line in stderr:
                last_error = line.rstrip("\r\n")
                if log:
                    log("Error: " + last_error)
            if log:
                log(f"Info: Exit Code: {port}")
            if validate_output and not named and not 0 <= port <= model["outputs"]:
                raise ValueError(f"Shell step exited {port}" + (f": {last_error}" if last_error else ""))
    if target is not None:
        candidate = workspace / target
        if target and candidate.is_file():
            return port, candidate
        if log:
            log(f"Warning: SETWORKINGFILE ignored, file not found: {target}")
    return port, None


STEP_SECONDS = 86400


def wait(process, cancelled):
    deadline = time.monotonic() + STEP_SECONDS
    while True:
        try:
            return process.wait(timeout=0.2)
        except subprocess.TimeoutExpired:
            if cancelled and cancelled():
                error = InterruptedError("Processing cancelled")
            elif time.monotonic() >= deadline:
                error = ValueError("Shell step exceeded one day")
            else:
                continue
        stop_process(process)
        raise error


def stop_process(process):
    if os.name == "posix":
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    else:
        subprocess.run(["taskkill", "/pid", str(process.pid), "/t", "/f"], capture_output=True, timeout=5)
        process.kill()
    process.wait()


PROCESS_TIMEOUT = 300
PROCESS_OUTPUT_LIMIT = 1024 * 1024


def flow_process_result(completed, code, output="", stdout="", stderr=""):
    return dict(completed=completed, exitCode=code, output=output, standardOutput=stdout, standardError=stderr)


class FlowProcess:
    """Forward lines from a single worker-local process and keep its result."""

    def __init__(self, command, args, cwd, timeout, env):
        self.deadline = time.monotonic() + timeout
        self.lines = Queue(maxsize=8)
        self.ended = Event()
        self.output = {"output": [], "standardOutput": [], "standardError": []}
        self.output_size = 0
        self.finished = 0
        self.process = subprocess.Popen([command,*args], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                        encoding="utf-8", errors="replace", start_new_session=os.name == "posix")
        self.readers = [Thread(target=self.read, args=(name,stream), daemon=True) for name,stream in
                        (("standardOutput",self.process.stdout),("standardError",self.process.stderr))]
        for reader in self.readers:
            reader.start()

    def publish(self, item):
        while not self.ended.is_set():
            try:
                self.lines.put(item, timeout=.1)
                return
            except Full:
                continue

    def read(self, name, stream):
        try:
            while not self.ended.is_set() and (line := stream.readline(PROCESS_OUTPUT_LIMIT)):
                self.publish((name,line.rstrip("\n")))
        finally:
            self.publish((name,None))

    def next(self, callbacks, cancelled):
        while not self.ended.is_set():
            remaining = self.deadline - time.monotonic()
            if cancelled and cancelled():
                self.close()
                raise InterruptedError("Processing cancelled")
            if remaining <= 0:
                result = self.result(False,None)
                self.close()
                return {"result":result}
            if self.finished == 2:
                try:
                    code = self.process.wait(timeout=min(.1,remaining))
                except subprocess.TimeoutExpired:
                    continue
                result = self.result(True,code)
                self.close()
                return {"result":result}
            try:
                name, line = self.lines.get(timeout=min(.1,remaining))
            except Empty:
                continue
            if line is None:
                self.finished += 1
                continue
            if self.output_size + len(line) + len(os.linesep) <= PROCESS_OUTPUT_LIMIT:
                stored = line + os.linesep
                self.output[name].append(stored)
                self.output["output"].append(stored)
                self.output_size += len(stored)
                if callbacks:
                    return {"stream":name,"line":line}
        raise ValueError("Process is closed")

    def result(self, completed, code):
        output, stdout, stderr = ("".join(self.output[name]) for name in
                                  ("output","standardOutput","standardError"))
        return flow_process_result(completed,code,output,stdout,stderr)

    def close(self):
        if self.ended.is_set():
            return
        self.ended.set()
        if self.process.poll() is None or self.finished != 2:
            stop_process(self.process)
        for reader in self.readers:
            reader.join(timeout=1)
        for stream in (self.process.stdout,self.process.stderr):
            stream.close()


class FlowProcesses:
    """Bind approved JavaScript process requests to the lifetime of one script."""

    def __init__(self, directory, cancelled=None):
        self.directory = directory
        self.job_cancelled = cancelled
        self.stopped = Event()
        self.running = {}
        self.next_id = 0
        self.deadline = None

    def stop(self):
        self.stopped.set()

    def cancelled(self):
        return self.stopped.is_set() or (self.job_cancelled is not None and self.job_cancelled())

    def request(self, message):
        action = message.get("action")
        if action == "start":
            return self.start(message)
        key = message.get("id")
        if type(key) is not int or key not in self.running or action not in ("next","close"):
            raise ValueError("Invalid process request")
        process, callbacks = self.running[key]
        if action == "close":
            process.close()
            del self.running[key]
            return None
        try:
            event = process.next(callbacks,self.cancelled)
        except InterruptedError:
            del self.running[key]
            raise ValueError("Processing cancelled") from None
        if "result" in event:
            del self.running[key]
        return event

    def start(self, message):
        from native_executor import process_arguments

        command = message.get("command")
        if not isinstance(command,str) or not command.strip() or "\x00" in command:
            raise ValueError("No command specified")
        text, args = message.get("arguments"), message.get("argumentList")
        if args is not None and (not isinstance(args,list) or
                                 any(not isinstance(arg,str) or "\x00" in arg for arg in args)):
            raise ValueError("Invalid argument list")
        if text is not None and (not isinstance(text,str) or "\x00" in text):
            raise ValueError("Invalid process arguments")
        if args and text:
            raise ValueError("Use either arguments or argumentList")
        argv = args or process_arguments(text or "")
        cwd = self.directory
        if explicit := message.get("directory"):
            if not isinstance(explicit,str) or "\x00" in explicit:
                raise ValueError("Invalid working directory")
            cwd = Path(cwd) / explicit
        timeout = message.get("timeout")
        if timeout is not None and type(timeout) not in (int,float):
            raise ValueError("Invalid process timeout")
        if self.cancelled():
            raise ValueError("Processing cancelled")
        if len(self.running) >= 8:
            raise ValueError("Too many nested process calls")
        now = time.monotonic()
        if self.deadline is None:
            self.deadline = now + PROCESS_TIMEOUT
        budget = min(self.deadline - now, timeout) if timeout is not None and timeout > 0 else self.deadline - now
        if budget <= 0:
            return {"result":flow_process_result(False,None)}
        try:
            process = FlowProcess(command, argv, cwd, budget, shell_environment())
        except OSError as error:
            message = (f"An error occurred trying to start process '{command}' with working directory "
                       f"'{cwd}'. {error.strerror}")
            return {"result":flow_process_result(True,-1,message,None,None)}
        self.next_id += 1
        self.running[self.next_id] = process, message.get("callbacks") is True
        return {"id":self.next_id}

    def close(self):
        for process,_ in self.running.values():
            process.close()
        self.running.clear()


def literal_script_output(kind, model):
    from interchange import BATCH, POWERSHELL
    if set(model) != {"code", "outputs"} or type(model["outputs"]) is not int or not 1 <= model["outputs"] <= 255:
        return None
    if not isinstance(model["code"], str):
        return None
    patterns = {POWERSHELL: r"(?i:exit)\s+([0-9]{1,3})",
                BATCH: r"(?i:@?exit\s+/b)\s+([0-9]{1,3})"}
    match = re.fullmatch(patterns[kind], model["code"].strip())
    return int(match[1]) if match and int(match[1]) <= 255 else None
