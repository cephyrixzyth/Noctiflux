"""Materialize the resources shipped with a job in its private workspace."""
import base64
from pathlib import Path

import repository


def filename(name, mime):
    if not name or name in (".", "..") or any(c in name for c in ("/", "\\", "\x00")):
        raise ValueError("Resource name must be a filename component")
    parts = (mime or "").split("/")
    subtype = parts[1].lower() if len(parts) == 2 else ""
    if subtype and all(char == "-" or (ord(char) <= 0xffff and (char.isalpha() or char.isdecimal()))
                       for char in subtype):
        extension = subtype
    else:
        extension = "svg" if subtype == "svg+xml" else "bin"
    assigned = f"{name}.{extension}"
    if len(assigned.encode()) > 255:
        raise ValueError("Resource filename is too long")
    return assigned


def materialize(resources, folder, log):
    variables = {}
    for resource in resources:
        name = resource["name"]
        try:
            target = Path(folder) / filename(name, resource["mime"])
            body = base64.b64decode(resource["data"], validate=True)
            repository.resource_bytes(body, resource["digest"])
            with target.open("xb") as output:
                output.write(body)
        except (OSError, ValueError) as error:
            if log:
                log("Resources", f"Error: Failed saving resource '{name}': {error}")
            continue
        variables["resource." + name] = str(target)
    return variables
