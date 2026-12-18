"""Basic File Executor on a worker with operator-configured commands."""
import json
import os
import re
import subprocess
import queue
import threading
import time
import signal

from native_variables import expand

KIND = "run.program"
TEXT_FIELDS = {"file_name", "arguments", "working_directory", "output_variable", "output_error_variable"}


def outputs(model):
    if set(model) - TEXT_FIELDS - {"timeout", "success_code"}:
        return None
    if any(model.get(key) is not None and not isinstance(model[key], str) for key in TEXT_FIELDS):
        return None
    if any(type(model.get(key, 0)) is not int for key in ("timeout", "success_code")):
        return None
    return 2 if model.get("timeout", 0) >= 0 else None


def process_arguments(text):
    """Split ProcessStartInfo.Arguments using double-quote and backslash rules."""
    result = []
    index = 0
    while index < len(text):
        if text[index] in " \t":
            index += 1
            continue
        argument = []
        quoted = False
        while index < len(text) and (quoted or text[index] not in " \t"):
            start = index
            while index < len(text) and text[index] == chr(92):
                index += 1
            slashes = index - start
            if index < len(text) and text[index] == '"':
                argument.append(chr(92) * (slashes // 2))
                index += 1
                if slashes % 2:
                    argument.append('"')
                elif quoted and text[index:index + 1] == '"':
                    argument.append('"')
                    index += 1
                else:
                    quoted = not quoted
            else:
                argument.append(chr(92) * slashes)
                if index < len(text) and (quoted or text[index] not in " \t"):
                    argument.append(text[index])
                    index += 1
        result.append("".join(argument))
    return result


def capture(argv, cwd, timeout, log):
    events = queue.Queue()
    def read_lines(stream, channel):
        try:
            for line in stream:
                events.put((channel, line.removesuffix("\n")))
        finally:
            events.put((channel, None))

    deadline = time.monotonic() + timeout if timeout else None
    def remaining():
        return max(0, deadline - time.monotonic()) if deadline is not None else None

    streams = [[], []]
    with subprocess.Popen(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True, errors="replace", start_new_session=True) as process:
        readers = [threading.Thread(target=read_lines, args=(stream, channel))
                   for channel, stream in enumerate((process.stdout, process.stderr))]
        for reader in readers:
            reader.start()
        try:
            previous = None
            open_streams = 2
            while open_streams:
                wait = remaining()
                if wait == 0:
                    raise subprocess.TimeoutExpired(argv, timeout)
                channel, line = events.get(timeout=wait)
                if line is None:
                    open_streams -= 1
                    continue
                line = re.sub(r"(.[3[\d]m)|([\x00-\x19])", "", line).replace("[\x1b", "").replace("\x1b", "")
                if line != previous:
                    log(line)
                    streams[channel].append(line + os.linesep)
                previous = line
            code = process.wait(timeout=remaining())
        except (queue.Empty, subprocess.TimeoutExpired):
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            raise subprocess.TimeoutExpired(argv, timeout) from None
        finally:
            for reader in readers:
                reader.join()
    return code, "".join(streams[0]), "".join(streams[1])


def execute(model, variables, directory, log):
    command = expand(model.get("file_name") or "", variables)
    tools = json.loads(os.environ.get("HELLFILES_EXECUTOR_COMMANDS", "{}"))
    if not isinstance(tools, dict) or not isinstance(tools.get(command), str):
        raise ValueError(f"File Executor command is not configured on this worker: {command}")
    arguments = expand(model.get("arguments") or "", variables, strip_missing=False)
    cwd = expand(model.get("working_directory") or "", variables) or directory
    try:
        code, stdout, stderr = capture([tools[command], *process_arguments(arguments)], cwd, model.get("timeout"), log)
    except (OSError, subprocess.TimeoutExpired) as error:
        log("Error: Process failed to complete")
        raise ValueError("Process failed to complete") from error
    for field, value in (("output_variable", stdout), ("output_error_variable", stderr)):
        key = model.get(field)
        if key and re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9]*", key):
            variables[key] = value
    if code == model.get("success_code", 0):
        return 1
    log(f"Info: Unsuccessful exit code returned: {code}")
    return 2
