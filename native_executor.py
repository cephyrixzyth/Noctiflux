"""Basic File Executor on a worker with operator-configured commands."""
import json
import os
import re
import subprocess
import queue
import threading
import time

import child_process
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
    return [argument for argument, _, _ in argument_spans(text)]


def argument_spans(text):
    """Each argument with the start and end of the text it was read from."""
    result = []
    index = 0
    while index < len(text):
        if text[index] in " \t":
            index += 1
            continue
        argument = []
        first = index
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
        result.append(("".join(argument), first, index))
    return result


def expanded_arguments(template, variables):
    """Fill in variables and split the result into arguments.

    A quoted argument is one argument whatever its variables hold, so a file name that contains
    a quotation mark cannot add options. Text outside quotes may expand to several arguments.
    """
    result = []
    position = 0
    def unquoted(end):
        result.extend(process_arguments(expand(template[position:end], variables, strip_missing=False)))

    for argument, start, end in argument_spans(template):
        if '"' not in template[start:end]:
            continue
        unquoted(start)
        result.append(expand(argument, variables, strip_missing=False) if "{" in argument else argument)
        position = end
    unquoted(len(template))
    return result


def capture(argv, cwd, timeout, log, cancelled=None):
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
        process.own_group = True
        readers = [threading.Thread(target=read_lines, args=(stream, channel))
                   for channel, stream in enumerate((process.stdout, process.stderr))]
        for reader in readers:
            reader.start()
        try:
            previous = None
            open_streams = 2
            while open_streams:
                if cancelled and cancelled():
                    raise InterruptedError("Processing cancelled")
                wait = remaining()
                if wait == 0:
                    raise subprocess.TimeoutExpired(argv, timeout)
                try:
                    channel, line = events.get(timeout=child_process.POLL_SECONDS if wait is None
                                               else min(wait, child_process.POLL_SECONDS))
                except queue.Empty:
                    continue
                if line is None:
                    open_streams -= 1
                    continue
                line = re.sub(r"(.[3[\d]m)|([\x00-\x19])", "", line).replace("[\x1b", "").replace("\x1b", "")
                if line != previous:
                    log(line)
                    streams[channel].append(line + os.linesep)
                previous = line
            code = process.wait(timeout=remaining())
        except BaseException:
            child_process.stop(process)
            raise
        finally:
            for reader in readers:
                reader.join()
    return code, "".join(streams[0]), "".join(streams[1])


def execute(model, variables, directory, log, cancelled=None):
    command = expand(model.get("file_name") or "", variables)
    tools = json.loads(os.environ.get("NOCTIFLUX_EXECUTOR_COMMANDS", "{}"))
    if not isinstance(tools, dict) or not isinstance(tools.get(command), str):
        raise ValueError(f"File Executor command is not configured on this worker: {command}")
    arguments = expanded_arguments(model.get("arguments") or "", variables)
    cwd = expand(model.get("working_directory") or "", variables) or directory
    try:
        code, stdout, stderr = capture([tools[command], *arguments], cwd, model.get("timeout"), log, cancelled)
    except InterruptedError:
        raise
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
