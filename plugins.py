"""Operator-installed transformations. Uploaded flow definitions can reference installed IDs."""
import json
import os
import subprocess
from pathlib import Path


def load():
    configured = os.environ.get("NOCTIFLUX_PLUGIN_DIR")
    if not configured:
        return {}
    directory = Path(configured).resolve(strict=True)
    catalog = {}
    for path in sorted(directory.glob("*.json")):
        spec = json.loads(path.read_text())
        label = "Plugin · " + spec["name"]
        command = spec["command"]
        if label in catalog or not isinstance(command,list) or not command or not all(isinstance(p,str) for p in command):
            raise ValueError(f"Invalid plugin command in {path}")
        exe = Path(command[0])
        exe = exe if exe.is_absolute() else directory / exe
        if not exe.is_file() or not os.access(exe,os.X_OK):
            raise ValueError(f"Plugin executable unavailable in {path}")
        if "{input}" not in command or "{output}" not in command:
            raise ValueError(f"Plugin must declare input and output arguments in {path}")
        suffix = spec.get("suffix","")
        if suffix and (not suffix.startswith(".") or not suffix[1:].isalnum()):
            raise ValueError("Invalid output suffix")
        catalog[label] = ([str(exe.resolve()),*command[1:]],suffix)
    return catalog


CATALOG = load()


def run(op,src,dst,name):
    command,suffix = CATALOG[op]
    replacements={"{input}":str(src.resolve()),"{output}":str(dst.resolve()),"{name}":name}
    args=[replacements.get(a,a) for a in command]
    from native_shell import shell_environment

    # Plugins get a plain environment, without the server's passwords and tokens.
    result=subprocess.run(args,cwd=dst.parent,env=shell_environment(),stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,
                          stderr=subprocess.PIPE,timeout=300)
    if result.returncode or dst.is_symlink() or not dst.is_file():
        raise ValueError(f"Plugin {op} failed with code {result.returncode} "+result.stderr[-500:].decode(errors="replace"))
    return Path(name).stem+suffix if suffix else name
