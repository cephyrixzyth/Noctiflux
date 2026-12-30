"""Render module syntax diagnostics for scheduled and manual System tasks."""

import re
import shutil
import subprocess

import script_documents

PLACE = re.compile(r"\[stdin\]:(\d+)\n(.*)\n( *)\^")


def syntax_error(code):
    code = code.strip()
    try:
        imports, body = script_documents.split_flow_imports(code, diagnostic=True)
    except script_documents.ModuleReferenceError:
        imports, body = "", code
    preamble = imports + "\n" if imports else ""
    source = preamble + "export function Script() {\n" + body + "\n}"
    try:
        checked = subprocess.run([shutil.which("node") or "node", "--check", "--input-type=module"], input=source, text=True, encoding="utf-8",
                                 capture_output=True, timeout=5)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None
    found = re.search(r"^SyntaxError: (.+)", checked.stderr, re.M)
    if not checked.returncode or not found:
        return None
    place = PLACE.search(checked.stderr)
    where = f" (Script:{place[1]}:{len(place[3]) + 1})" if place else ""
    return "Error while loading module: error in module 'Script': " + found[1] + where


def message(execution, code):
    original = execution.get("taskErrorMessage", execution.get("error", "Script failed"))
    error_type = execution.get("taskErrorType")
    if error_type == "SyntaxError":
        return syntax_error(code) or original
    if error_type == "ReferenceError" and (undefined := re.fullmatch(r"'([^']+)' is not defined", original)):
        return f"{undefined[1]} is not defined"
    return original
