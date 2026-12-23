"""Run the platform interpreters used by native agent admission scripts."""
import os
import signal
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


def run(language, code, *, notification_access=None):
    try:
        with tempfile.TemporaryDirectory(prefix="noctiflux-agent-script-") as directory:
            folder = Path(directory).resolve()
            launcher = interpreter(language)
            script = folder/("check"+EXTENSIONS[language])
            script.write_text(code,encoding="utf-8-sig" if language==3 else "utf-8")
            value,log = _launch([*launcher,str(script)],folder)
            return dict(ok=True,value=value,log=log)
    except (OSError,ValueError) as error:
        return dict(ok=False,error=str(error))
