"""Run the platform interpreters used by native agent admission scripts."""
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import tempfile
import threading
from pathlib import Path

from script_documents import EXTENSIONS, LANGUAGES


TIMEOUT = 20
LOG_LIMIT = 8000
TOOLS = Path.home()/".local/share/noctiflux/tools"


def interpreter(language):
    if (language == 1 and os.name == "nt") or (language in (2, 3) and os.name != "nt"):
        raise ValueError(f"{LANGUAGES[language]} scripts are unavailable on this platform")
    return {
        1: ["/bin/bash"],
        2: [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c"],
        3: ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File"],
    }[language]


def _launch(arguments, folder, payload=None, *, monitor=None):
    with tempfile.TemporaryFile() as output:
        with subprocess.Popen(arguments,cwd=folder,stdout=output,stderr=subprocess.STDOUT,
                              stdin=subprocess.PIPE if payload is not None else subprocess.DEVNULL,
                              start_new_session=os.name=="posix") as process:
            observer = None
            if monitor is not None:
                complete = threading.Event()
                observer = threading.Thread(target=monitor, args=(complete,), daemon=True)
                observer.start()
            try:
                process.communicate(payload,timeout=TIMEOUT)
            except subprocess.TimeoutExpired:
                if os.name=="posix":
                    try:
                        os.killpg(process.pid,signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                else:
                    process.kill()
                process.wait()
                raise TimeoutError("Script timed out") from None
            finally:
                if observer is not None:
                    complete.set()
                    observer.join(timeout=TIMEOUT)
        output.seek(max(0,output.tell()-LOG_LIMIT))
        return process.returncode,output.read(LOG_LIMIT).decode("utf-8",errors="replace").splitlines()


def csharp_notifications(path, callback, errors, complete):
    limit = 128 * 1024
    with path.open("rb") as stream:
        while True:
            offset = stream.tell()
            record = stream.readline(limit + 1)
            if len(record) > limit:
                errors.append("WARN Script notification exceeded the message limit")
                return
            if not record.endswith(b"\n"):
                if complete.is_set():
                    return
                stream.seek(offset)
                complete.wait(.05)
                continue
            try:
                callback(json.loads(record))
            except (OSError, ValueError, sqlite3.Error):
                if not errors:
                    errors.append("WARN Could not record a script notification")


def _csharp(code, folder, notification_access):
    assembly = Path(os.environ.get("NOCTIFLUX_SYSTEM_CSHARP",TOOLS/"system-csharp/SystemScript.dll")).expanduser().resolve()
    dotnet = os.environ.get("NOCTIFLUX_DOTNET") or shutil.which("dotnet") or str(TOOLS/"dotnet/dotnet")
    if not assembly.is_file():
        raise OSError("Publish system_csharp/SystemScript.csproj and set NOCTIFLUX_SYSTEM_CSHARP on this agent")
    result_file = folder/"result.json"
    payload = json.dumps(dict(code=code,variables={}),ensure_ascii=False).encode()
    command = [dotnet,str(assembly),str(result_file)]
    errors = []
    observe = None
    if notification_access is not None:
        notifications = folder/"notifications.jsonl"
        notifications.touch(mode=0o600)
        command.append(str(notifications))

        def observe(complete):
            csharp_notifications(notifications, notification_access, errors, complete)

    exit_code, log = _launch(command,folder,payload,monitor=observe)
    log.extend(errors)
    if exit_code or not result_file.is_file():
        return dict(ok=False,error="C# script host failed",log=log)
    with result_file.open(encoding="utf-8-sig") as result:
        output = json.loads(result.read(16384))
    return {**output,"log":log}


def run(language, code, *, notification_access=None):
    try:
        with tempfile.TemporaryDirectory(prefix="noctiflux-agent-script-") as directory:
            folder = Path(directory).resolve()
            if language==4:
                return _csharp(code,folder,notification_access)
            launcher = interpreter(language)
            script = folder/("check"+EXTENSIONS[language])
            script.write_text(code,encoding="utf-8-sig" if language==3 else "utf-8")
            value,log = _launch([*launcher,str(script)],folder)
            return dict(ok=True,value=value,log=log)
    except (OSError,ValueError) as error:
        return dict(ok=False,error=str(error))
