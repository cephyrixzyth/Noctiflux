"""Render module syntax diagnostics for scheduled and manual System tasks."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess

import script_documents


TOOLS = Path.home() / ".local/share/hellfiles/tools"


def syntax_error(code):
    parser = Path(__file__).with_name("task_parser") / "published" / "TaskParser.dll"
    dotnet = os.environ.get("HELLFILES_DOTNET") or shutil.which("dotnet") or str(TOOLS / "dotnet/dotnet")
    if not parser.is_file():
        return None
    code = code.strip()
    try:
        imports, body = script_documents.split_flow_imports(code, diagnostic=True)
    except script_documents.ModuleReferenceError:
        imports, body = "", code
    preamble = imports + "\n" if imports else ""
    source = preamble + "export function Script() {\n" + body + "\n}"
    try:
        parsed = subprocess.run([dotnet, str(parser)], input=source, text=True, capture_output=True,
                                check=True, timeout=5)
        message = json.loads(parsed.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if isinstance(message, str):
        return "Error while loading module: error in module 'Script': " + message


def message(execution, code):
    original = execution.get("taskErrorMessage", execution.get("error", "Script failed"))
    error_type = execution.get("taskErrorType")
    if error_type == "SyntaxError":
        return syntax_error(code) or original
    if error_type == "ReferenceError" and (undefined := re.fullmatch(r"'([^']+)' is not defined", original)):
        return f"{undefined[1]} is not defined"
    return original
