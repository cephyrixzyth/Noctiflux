"""Script documents and portable comment headers."""
from functools import lru_cache
import json
import os
from pathlib import Path, PurePath
import posixpath
import re
import shutil
import subprocess
from typing import NamedTuple
from uuid import UUID

TYPES = ("flow", "system", "shared", "template", "webhook")
LANGUAGES = ("JavaScript", "Shell", "Batch", "PowerShell", "CSharp")
EXTENSIONS = (".js", ".sh", ".bat", ".ps1", ".cs")
PARAMETER_TYPES = {"string":0, "int":1, "bool":2}
NAME = re.compile(r"[A-Za-z_$][\w$]*", re.ASCII)
COMMENT = re.compile(r"/\*\*?(.*?)\*/", re.S)
PARAMETER = re.compile(r"""@param\s+\{((?:[^}'"]|'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*")+)\}\s+(\w+)(?:\s+(.*))?$""")
OPTION = re.compile(r"""(['"])((?:\\.|(?!\1).)*?)\1""")
IMPORT = re.compile(r"""import\s+(?:(?:\{[^}]*\}|[\w$*,\s]+?)\s+from\s+)?(['"])([^\r\n]+?)\1[ \t]*;?""")
TRIVIA = re.compile(r"(?:(?:\s+)|(?://[^\n]*\n)|(?:/\*.*?\*/))*", re.S)


def has_flow_entry(code):
    return re.search(r"\bfunction\s+Script\s*\(", code) is not None


def script_type(value):
    if type(value) is int and value in range(len(TYPES)):
        return value
    if isinstance(value,str):
        value = value.casefold()
        if value in TYPES:
            return TYPES.index(value)
        if value in tuple(map(str,range(len(TYPES)))):
            return int(value)
    raise ValueError("Unknown script type")


def script_language(value):
    if type(value) is int and value in range(len(LANGUAGES)):
        return value
    if isinstance(value,str):
        name = value.strip().casefold()
        if name=="c#":
            return 4
        for code, language in enumerate(LANGUAGES):
            if name in (language.casefold(),str(code)):
                return code
    raise ValueError("Unknown script language")


def download_name(document):
    return document["name"] + EXTENSIONS[document.get("language",0)]


def leading_imports(code):
    offset = 0
    while True:
        start = TRIVIA.match(code,offset).end()
        match = IMPORT.match(code,start)
        if not match:
            return
        yield match
        offset = match.end()


def split_imports(code):
    offset = 0
    modules = []
    for match in leading_imports(code):
        modules.append(match.group() + (";" if not match.group().endswith(";") else ""))
        offset = match.end()
    return "\n".join(modules),code[offset:]


class ModuleReference(NamedTuple):
    specifier: str
    start: int
    end: int
    statement_start: int
    statement_end: int


class ModuleReferenceError(ValueError):
    """The script module reference scanner could not read the source."""


@lru_cache(maxsize=128)
def module_references(code, *, flow=False):
    """Return static specifiers with source spans, plus any runtime module syntax."""
    if "import" not in code and "export" not in code:
        return (), (), False
    scanner = Path(__file__).with_name("script_module_refs.mjs")
    command = [shutil.which("node") or "node", str(scanner)]
    if flow:
        command.append("flow")
    try:
        result = subprocess.run(command,
                                input=code.encode(), capture_output=True,
                                timeout=10, check=True, env={"PATH": os.defpath})
        dependencies, dynamic, module_metadata = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        raise ModuleReferenceError("Could not identify JavaScript module references") from error
    return (tuple(ModuleReference(*entry) for entry in dependencies),
            tuple(tuple(entry) for entry in dynamic), module_metadata)


def flow_imports(code, *, validate_placement=True):
    if "import" not in code:
        return ()
    references, _, _ = module_references(code, flow=validate_placement)
    return tuple(ref for ref in references if code.startswith("import", ref.statement_start))


def flow_import_specifier(specifier):
    if specifier.startswith(("./", "../")):
        return posixpath.normpath(posixpath.join("Shared", specifier))
    return specifier


def requires_extended_imports(code, references):
    return (any(flow_import_specifier(ref.specifier) != ref.specifier for ref in references)
            or [(ref.start, ref.end) for ref in references] !=
            [match.span(2) for match in leading_imports(code)])


def split_flow_imports(code, *, diagnostic=False):
    imports, body = [], []
    offset = 0
    for ref in flow_imports(code, validate_placement=not diagnostic):
        first, last = ref.statement_start, ref.statement_end
        specifier = flow_import_specifier(ref.specifier)
        literal = json.dumps(specifier, ensure_ascii=False)
        imports.append(code[first:ref.start - 1] + literal + code[ref.end + 1:last] + ";")
        body.extend((code[offset:first], re.sub(r"[^\r\n\u2028\u2029]", " ", code[first:last])))
        offset = last
    return "\n".join(imports), "".join((*body, code[offset:]))


def dynamic_shared_path(specifier):
    return specifier.startswith(("./", "../")) and specifier.endswith(".js")


def rewrite_module_source(code, dynamic, edits, *, aliases, parent):
    """Keep native import promises while confining their specifiers to Shared."""
    edits = list(edits)
    helper = ""
    if dynamic:
        name = "__noctifluxImportShared"
        while name in code:
            name += "_"
        edits.extend((start, start + len("import"), name) for _, start in dynamic)
        paths = json.dumps(aliases, ensure_ascii=True, separators=(",", ":"))
        origin = json.dumps(parent, ensure_ascii=True)
        resolve = f"""
    const segments = {origin}.split("/");
    for (const component of requested.split("/")) {{
        if (component === "." || !component) continue;
        if (component === "..") {{
            if (segments.length < 2) throw Error("Dynamic import is outside Shared");
            segments.pop();
        }} else {{
            segments.push(component);
        }}
    }}
    const key = segments.join("/").slice(0, -3);
    const alias = {paths}[key];
    if (typeof alias !== "string") return Promise.reject(Error("Shared script is unavailable: " + requested));
    return import("./" + alias + ".js", options);"""
        helper = f"""
function {name}(specifier, options) {{
    const requested = `${{specifier}}`;
    if (!(requested.startsWith("./") || requested.startsWith("../")))
        throw Error("Dynamic import requires a relative Shared path: " + requested);
    if (!requested.endsWith(".js"))
        throw Error("Dynamic import requires a .js module: " + requested);
    {resolve}
}}
"""
    chunks = []
    offset = 0
    for first, last, replacement in sorted(edits):
        chunks.extend((code[offset:first], replacement))
        offset = last
    return "".join((*chunks, code[offset:], helper))


def imported(filename,code,kind):
    if not isinstance(code,str) or not code.strip():
        raise ValueError("No script found")
    if not isinstance(filename,str) or not filename or "\\" in filename:
        raise ValueError("Choose a script filename")
    path = PurePath(filename)
    suffix = path.suffix.casefold()
    language = 4 if suffix==".csx" else EXTENSIONS.index(suffix) if suffix in EXTENSIONS else 0
    name = path.stem if suffix in (*EXTENSIONS,".csx") else path.name
    result = dict(name=name,type=kind,language=language,code=code)
    if language:
        match = COMMENT.match(code.lstrip())
        if not match or not re.search(r"(?m)^\s*\*?\s*@(name|param|outputs?)\b", match[1]):
            return result
        body = code.lstrip()[match.end():]
        result["code"] = body.removeprefix("\r\n") if body.startswith("\r\n") else body.removeprefix("\n")
    else:
        match = COMMENT.search(code)
        if not match:
            if kind==0:
                raise ValueError("A Flow script needs a comment block")
            return result
    return parse_header(result, code, match)


def parse_header(result, code, match, *, include_uid=True):
    lines = [line.lstrip().lstrip("*").strip() for line in match[1].splitlines()]
    narrative = []
    parameters, outputs = [], []
    seen_tag = False
    for line in lines:
        if line.startswith("@"):
            seen_tag = True
        elif not seen_tag:
            narrative.append(line)
        if parameter := PARAMETER.fullmatch(line):
            style, binding, description = parameter.groups()
            canonical = style.lower()
            if canonical in PARAMETER_TYPES:
                field, options = PARAMETER_TYPES[canonical], None
            elif style.startswith("(") and style.endswith((")",")[]")):
                field = 4 if style.endswith("[]") else 3
                options = [item[2].replace(r"\'", "'").replace(r'\"','"') for item in OPTION.finditer(style)]
                if not options:
                    raise ValueError("Script selection parameters need at least one option")
            else:
                raise ValueError("Unsupported script parameter type")
            parameters.append(dict(name=binding,description=description or "",type=field,options=options))
        elif line.startswith("@output "):
            outputs.append(dict(key=len(outputs)+1,value=line[8:].strip()))
        elif line.startswith("@outputs "):
            count = line[9:].strip()
            if not count.isdecimal() or not 0<=int(count)<=255:
                raise ValueError("Choose 0 to 255 script outputs")
            outputs.extend(dict(key=i,value=f"Output {i}") for i in range(1,int(count)+1))
        elif line.startswith(("@name ","@description ","@author ","@uid ")):
            key, value = line[1:].split(" ",1)
            if key != "uid" or include_uid:
                result[key] = str(UUID(value.strip())) if key == "uid" else value.strip()
    if "description" not in result and any(narrative):
        result["description"] = "\n".join(narrative).strip()
    if not result["language"]:
        result["code"] = (code[:match.start()] + code[match.end():]).strip()
    result.update(parameters=parameters,outputs=outputs)
    return result


def normalized_fields(model,kind):
    if kind!=0:
        return None,None
    parameters, outputs = model.get("parameters") or [],model.get("outputs") or []
    if not isinstance(parameters,list) or not isinstance(outputs,list) or len(parameters)>128 or len(outputs)>255:
        raise ValueError("Invalid script parameters or outputs")
    fields, names = [],set()
    for item in parameters:
        if not isinstance(item,dict):
            raise ValueError("Invalid script parameter")
        field = {key.lower():value for key,value in item.items()}
        name, style, options = field.get("name"),field.get("type",0),field.get("options")
        if not isinstance(name,str) or not NAME.fullmatch(name) or name in names or type(style) is not int or style not in range(5):
            raise ValueError("Invalid or duplicate script parameter")
        if style in (3,4) and (not isinstance(options,list) or not options or any(not isinstance(v,str) for v in options)):
            raise ValueError("Script selection parameters need a list of options")
        description = field.get("description") or ""
        if not isinstance(description,str):
            raise ValueError("Invalid parameter description")
        fields.append(dict(name=name,type=style,description=description,options=options if style in (3,4) else None))
        names.add(name)
    ports = []
    for index, item in enumerate(outputs,1):
        if not isinstance(item,dict):
            raise ValueError("Invalid script output")
        label = next((value for key,value in item.items() if key.lower()=="value"),None)
        if not isinstance(label,str):
            raise ValueError("Invalid script output label")
        ports.append(dict(key=index,value=label))
    return fields,ports


def export(document, *, add_native_header=False):
    language = document.get("language", 0)
    if language and document.get("type") != 0 and not add_native_header:
        return document["code"]
    def clean(value):
        return " ".join(str(value).replace("*/","* /").splitlines())
    lines = [f" * @name {clean(document['name'])}"]
    if document.get("description"):
        lines.append(" * @description "+clean(document["description"]))
    for field in document.get("parameters") or []:
        style = field["type"]
        if style<3:
            tag = ("string","int","bool")[style]
        else:
            tag = "("+"|".join("'"+str(x).replace("\\","\\\\").replace("'","\\'")+"'" for x in field["options"])+")"
            if style==4:
                tag += "[]"
        lines.append(f" * @param {{{clean(tag)}}} {field['name']} {clean(field['description'])}".rstrip())
    lines.extend(" * @output "+clean(item["value"]) for item in document.get("outputs") or [])
    header = "/**\n"+"\n".join(lines)+"\n */"
    if language:
        return header + "\n" + document["code"]
    imports,code = split_imports(document["code"])
    prefix = imports+"\n\n" if imports else ""
    return (prefix+header+"\n"+code.strip()).strip()
