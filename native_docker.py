"""Docker Execute flow element."""
from contextlib import contextmanager
import os
from pathlib import Path
import subprocess
import tempfile
from uuid import uuid4

import child_process
from file_properties import string_matches
from native_variables import expand

KIND = "docker.run"
# How much of a container's output is searched for the additional outputs, at each end of a stream.
OUTPUT_EDGE = 32 * 2**20


def saved_output(file):
    """Read a stream back without holding an endless one in memory."""
    size = file.seek(0, os.SEEK_END)
    file.seek(0)
    if size <= 2 * OUTPUT_EDGE:
        return file.read().decode(errors="replace")
    start = file.read(OUTPUT_EDGE)
    file.seek(-OUTPUT_EDGE, os.SEEK_END)
    return start.decode(errors="replace") + "\n" + file.read().decode(errors="replace")


def outputs(model):
    if set(model) - {"image", "command", "volumes", "additional_outputs"}:
        return None
    if any(value is not None and not isinstance(value, str) for value in (model.get("image"), model.get("command"))):
        return None
    volumes = model.get("volumes")
    matches = model.get("additional_outputs")
    if volumes is None:
        volumes = []
    if matches is None:
        matches = []
    if not isinstance(volumes, list) or not isinstance(matches, list):
        return None
    if not all(isinstance(row, dict) and all(isinstance(row.get(key), str)
               for key in ("Key", "Value")) for row in volumes):
        return None
    return len(matches) + 1 if all(isinstance(value, str) for value in matches) else None


def split_command(command):
    # Only a literal space delimits arguments. Double quotes toggle grouping.
    args, current, quoted = [], [], False
    for char in command:
        if char == '"':
            quoted = not quoted
        elif char == " " and not quoted:
            if current:
                args.append("".join(current))
                current.clear()
        else:
            current.append(char)
    if current:
        args.append("".join(current))
    return args


@contextmanager
def host_workspace(temp, host_root, runner_uid, local_root):
    if not host_root or not runner_uid:
        yield str(temp)
        return
    workspace = Path(temp).resolve()
    root = Path(local_root) if local_root else workspace.parent
    name = "Runner-" + str(runner_uid)
    alias = root / name
    if alias == workspace:
        yield os.path.join(host_root, name)
        return
    target = os.path.relpath(workspace, root)
    alias.symlink_to(target, target_is_directory=True)
    try:
        yield os.path.join(host_root, name)
    finally:
        if alias.is_symlink() and os.readlink(alias) == target:
            alias.unlink()


def execute(model, variables, temp, log, *, runner_uid=None, local_root=None,
            working=None, filename=None, workspace=None, cancelled=None):
    cli = os.environ.get("NOCTIFLUX_DOCKER_CLI")
    if not cli:
        raise ValueError("Docker Execute requires NOCTIFLUX_DOCKER_CLI on this worker")
    temp = Path(temp)
    workspace = Path(workspace) if workspace and temp.is_relative_to(workspace) else temp
    working = Path(working).resolve() if working is not None else None
    mounted_file = None
    if working is not None and working.is_relative_to(workspace) and working.is_file():
        visible = working
        if not working.is_relative_to(temp):
            from native_files import leaf

            # A manual download and the selected step can live in sibling folders.
            name = filename if filename and leaf(filename) and ":" not in filename else working.name
            mounted_file = working.relative_to(workspace), "/temp/" + name
            visible = temp / name
        variables = {**variables, "file.path":str(visible), "folder.path":str(visible.parent)}
    command = expand(model.get("command") or "", variables).replace(str(temp), "/temp")
    image = expand(model.get("image") or "", variables)
    log("Info: Image: " + image)
    log("Info: Command: " + command)
    args = ["run", "--rm"]
    container = None
    if cancelled:
        container = "noctiflux-" + uuid4().hex
        args.extend(["--name", container])
    for volume in model.get("volumes") or []:
        args.extend(["-v", volume["Key"].strip() + ":" + volume["Value"].strip()])
    host_root = os.environ.get("TempPathHost")
    with host_workspace(workspace, host_root, runner_uid, local_root) as host_workspace_path:
        host_temp = os.path.join(host_workspace_path, *temp.relative_to(workspace).parts)
        args.extend(["-v", host_temp + ":/temp"])
        if mounted_file:
            source, target = mounted_file
            args.extend(["-v", os.path.join(host_workspace_path, *source.parts) + ":" + target])
        args.extend([image, *split_command(command)])
        for arg in args:
            log("Info: Arg: " + arg)
        try:
            with (tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors,
                  child_process.watching(cancelled)):
                result = child_process.run([cli, *args], stdin=subprocess.DEVNULL, stdout=output, stderr=errors)
                streams = saved_output(output), saved_output(errors)
        except InterruptedError:
            # Stopping the client leaves the container running.
            if container:
                try:
                    subprocess.run([cli, "kill", container], stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
                except (OSError, subprocess.SubprocessError) as error:
                    log(f"Warning: Could not stop the container {container}: {error}")
            raise
    for port, term in enumerate(model.get("additional_outputs") or [], 2):
        pattern = expand(term, variables)
        if any(string_matches(pattern, stream) for stream in streams):
            log(f"Info: Additional output[{port}] detected: {pattern}")
            return port
    log(f"Info: Exit Code: {result.returncode}")
    if result.returncode:
        raise ValueError(f"Invalid exit code received: {result.returncode}")
    log("Info: Success exit code received")
    return 1
