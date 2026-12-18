"""Signed script lifecycle and portable source files."""
import re

import script_documents
import task_scripts

DOTNET_WHITESPACE = ("\t\n\v\f\r \x85\xa0\u1680\u2000\u2001\u2002\u2003\u2004"
                     "\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000")

def save_fields(model):
    kind = script_documents.script_type(model.get("type", 0))
    language = script_documents.script_language(model.get("language", 0))
    model.update(type=kind, language=language)
    code = model.get("code")
    if isinstance(code, str):
        if kind == 1:
            code = code.strip()
        elif kind == 0 and language:
            code = code.strip(DOTNET_WHITESPACE)
        model["code"] = code
    if language:
        return model
    if not isinstance(code, str) or len(code.encode()) > task_scripts.SOURCE_LIMIT:
        raise ValueError("Supply script source up to 128 KiB")
    match = script_documents.COMMENT.search(code)
    if match is None and kind == 0:
        raise ValueError("Failed to locate comment section.  "
                         "A script must start with a comment block describing the script.")
    for field in ("author", "description", "outputs", "parameters"):
        model.pop(field, None)
    if match is not None:
        tags = (line.lstrip(" *\t") for line in match[1].splitlines())
        if not any(re.match(r"@\w+[ \t]+\S", line) for line in tags):
            raise ValueError("No comment parameters found")
        script_documents.parse_header(model, code, match, include_uid=False)
        model.setdefault("description", "")
    return model
