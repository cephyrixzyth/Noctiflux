"""Basic variable assignment and existence decisions."""
import json
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import math
import operator
import re
import struct
import time
from urllib.parse import quote_plus

ANY = "logic.matches"
ALL = "logic.matches_all"
IF_STRING = "logic.if_text"
IF_BOOLEAN = "logic.if_true"
STARTED_AT = object()
FOLDER_VARIABLE_SCOPE = object()
ORIGINAL_PATH_OVERRIDES = object()
FOLDER_INTERNAL_FILE_FIELDS = frozenset({
    "ext", "file.name", "file.stem", "file.path", "file.extension", "file.size",
    "file.original_name", "file.original.name", "file.original.stem", "file.original.file_name",
    "file.original.file_stem", "file.original.extension", "file.original.path",
    "file.original.path_stem", "file.original.relative_name", "file.original.size",
    "ORIGINAL_CREATE_UTC", "ORIGINAL_LAST_WRITE_UTC",
    *(f"file.{field}{suffix}" for field in ("created", "modified") for suffix in ("", ".year", ".month", ".day")),
})

SET = "variable.set"
MATCH = "variable.matches"
EXISTS = "variable.exists"
FLOW_ELEMENT_LIMIT = "Exceeded maximum number of flow elements to process"
FLOW_VISIT_LIMIT = "Too many flow elements in flow, processing aborted."
NAME = re.compile(r"[a-zA-Z_]\w*(?:\.[a-zA-Z_]\w*)*", re.ASCII)
TOKEN = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_.]*)(?:\|([^{}]*))?\}")
TYPES = {
    IF_STRING: ("If String", 1, None, 3, "fas fa-question"),
    IF_BOOLEAN: ("If Boolean", 1, 2, 3, "fas fa-question"),
    ANY: ("Matches", 1, None, 3, "fas fa-equals"),
    ALL: ("Matches All", 1, 2, 3, "fas fa-equals"),
    MATCH: ("Variable Match", 1, 2, 3, "fas fa-equals"),
    SET: ("Set Variable", 1, 1, 3, "fas fa-at"),
    EXISTS: ("Variable Exists", 1, 2, 3, "fas fa-question"),
}


class Int64(int):
    """A workflow value explicitly assigned as System.Int64."""


class MissingVariableName(ValueError):
    """A variable element could not start because its configured name was blank."""


def maximum_flow_elements(variables):
    """Read the case-sensitive global runner setting as a signed Int32."""
    raw = variables.get("MaxFlowElements")
    if isinstance(raw, str):
        value = raw.strip(" \t\r\n\v\f")
        if re.fullmatch(r"[+-]?[0-9]+", value):
            magnitude = value.lstrip("+-").lstrip("0") or "0"
            if len(magnitude) <= 10:
                number = int(("-" if value.startswith("-") else "") + magnitude)
                if -2147483648 <= number <= 2147483647:
                    return min(10000, max(10, number))
    return 250


class Double(float):
    """Round-trip text used by .NET Double workflow variables."""

    def __str__(self):
        if not math.isfinite(self):
            return "NaN" if math.isnan(self) else ("-Infinity" if self < 0 else "Infinity")
        decimal = Decimal(repr(float(self)))
        exponent = decimal.adjusted()
        if decimal and (exponent < -4 or exponent >= 17):
            coefficient = format(decimal.scaleb(-exponent).normalize(), "f")
            return f"{coefficient}E{exponent:+03d}"
        return format(decimal, "f").removesuffix(".0")


class Single(float):
    """A workflow number stored with .NET Single precision."""

    def __new__(cls, value):
        rounded, = struct.unpack("f", struct.pack("f", float(value)))
        return super().__new__(cls, rounded)

    def __str__(self):
        if not math.isfinite(self):
            return "NaN" if math.isnan(self) else ("-Infinity" if self < 0 else "Infinity")
        bits = struct.pack("f", self)
        for precision in range(1, 10):
            digits = format(self, f".{precision}g")
            try:
                candidate = struct.pack("f", float(digits))
            except OverflowError:
                continue
            if candidate == bits:
                break
        decimal = Decimal(digits)
        exponent = decimal.adjusted()
        if decimal and (exponent < -4 or exponent >= 9):
            coefficient = format(decimal.scaleb(-exponent).normalize(), "f")
            return f"{coefficient}E{exponent:+03d}"
        return format(decimal, "f")


def supports(kind, model):
    if kind == IF_STRING:
        options = model.get("options")
        return (set(model) <= {"variable", "options", "outputs"} and
                (model.get("variable") is None or isinstance(model["variable"], str)) and
                (options is None or isinstance(options, list) and
                 all(option is None or isinstance(option, str) for option in options)) and
                type(model.get("outputs", 0)) is int and model.get("outputs", 0) >= 0)
    if kind == IF_BOOLEAN:
        return set(model) <= {"variable"} and (model.get("variable") is None or isinstance(model["variable"], str))
    if kind in (ANY, ALL):
        pairs = model.get("match_conditions")
        return set(model) <= {"match_conditions"} and (pairs is None or isinstance(pairs,list) and
               all(isinstance(p,dict) and set(p) == {"Key","Value"} and
                   all(isinstance(v,str) for v in p.values()) for p in pairs))
    if kind == MATCH:
        reference = model.get("variable")
        return (set(model) <= {"variable","variable_name","input"} and
                all(model.get(k) is None or isinstance(model[k],str) for k in ("variable_name","input")) and
                (reference is None or isinstance(reference,dict) and isinstance(reference.get("Name"),str)))
    allowed = {"variable", "value"} if kind == SET else {"variable"}
    return (isinstance(model, dict) and not set(model) - allowed and
            (model.get("variable") is None or isinstance(model["variable"], str)) and
            (model.get("value") is None or isinstance(model["value"], str)))


class ExecutedNode(dict):
    def __str__(self):
        return "Noctiflux.Shared.Models.ExecutedNode"


class ExecutedFlowElements(list):
    def __str__(self):
        return "System.Collections.Generic.List`1[Noctiflux.Shared.Models.ExecutedNode]"


def workflow_items(variables):
    hidden = variables.get(FOLDER_VARIABLE_SCOPE, ())
    original = variables.get(ORIGINAL_PATH_OVERRIDES, {})
    return ((key, original.get(key, value)) for key, value in variables.items()
            if isinstance(key, str) and key not in hidden and (key not in original or original[key] is not None))


def assign_workflow_value(variables, name, value):
    original = variables.get(ORIGINAL_PATH_OVERRIDES, {})
    if name in original:
        variables[ORIGINAL_PATH_OVERRIDES] = {**original, name: value}
    variables[name] = value


def lookup(variables, key):
    if key == "time.now":
        now = datetime.now()
        return f"{now.hour % 12 or 12}:{now.minute:02}\u202f" + ("PM" if now.hour >= 12 else "AM")
    if key in ("time.processing", "time.processing_seconds") and STARTED_AT in variables:
        ticks = (time.monotonic_ns() - variables[STARTED_AT]) // 100
        seconds, fraction = divmod(ticks, 10_000_000)
        days, seconds = divmod(seconds, 86400)
        hours, seconds = divmod(seconds, 3600)
        minutes, seconds = divmod(seconds, 60)
        prefix = f"{days}." if days else ""
        suffix = f".{fraction:07}" if fraction else ""
        return f"{prefix}{hours:02}:{minutes:02}:{seconds:02}{suffix}"
    hidden = variables.get(FOLDER_VARIABLE_SCOPE, ())
    original = variables.get(ORIGINAL_PATH_OVERRIDES, {})
    segments = key.split(".")
    for count in range(len(segments), 0, -1):
        prefix = ".".join(segments[:count])
        if prefix in hidden or prefix not in variables:
            continue
        value = original.get(prefix, variables[prefix])
        for part in segments[count:]:
            if not isinstance(value, dict) or part not in value:
                return None
            value = value[part]
        return value
    return None


def channel_layout(value):
    text = value.strip()
    if text.lower() in ("mono", "stereo", "quad"):
        return text.capitalize()
    try:
        parsed = Decimal(text.replace(",", ""))
        if not parsed.is_finite():
            return text
        channels = parsed.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return text
    names = {1:"Mono", 2:"Stereo", 3:"2.1", 4:"Quad", 5:"5.0",
             6:"5.1", 7:"7.0", 8:"7.1", 10:"9.1"}
    return names.get(channels, format(channels, "f").removesuffix(".0"))


def title_word(word):
    if "-" in word:
        return "-".join(title_word(piece) for piece in word.split("-") if piece)
    if re.fullmatch(r"(?:[a-zA-Z]\.)+", word):
        return word.upper()
    word = word.lower()
    if word.count("o'") == 1:
        return "O'" + word.split("o'", 1)[1].capitalize()
    for prefix in ("mc", "mac"):
        if word.startswith(prefix) and len(word) > len(prefix):
            return prefix.capitalize() + word[len(prefix):].capitalize()
    return word.capitalize()


def title_value(value):
    title = " ".join(title_word(word) for word in value.split(" ") if word)
    title = re.sub(r"\b[ivxlcdm]+(?=\b|\s*:)", lambda match: match[0].upper(), title, flags=re.I)
    key = re.sub(r"[,./\\\-‐ ]", "", title.lower().replace("the ", ""))
    return "AC/DC" if key == "acdc" else title


def date_value(value, pattern):
    try:
        stamp = datetime.fromisoformat(value.strip())
    except ValueError:
        try:
            stamp = datetime.strptime(value.strip(), "%m/%d/%Y")
        except ValueError:
            return value
    ticks = stamp.microsecond * 10
    fraction = re.search(r"[T ]\d{2}:\d{2}:\d{2}\.(\d+)", value)
    if fraction:
        digits = fraction[1].ljust(8, "0")
        ticks = int(digits[:7]) + int(digits[7] >= "5")
        if ticks == 10_000_000:
            try:
                stamp += timedelta(seconds=1)
            except OverflowError:
                return value
            ticks = 0
    if stamp.tzinfo is not None:
        stamp = stamp.astimezone()
    hour = stamp.hour % 12 or 12
    ampm = "AM" if stamp.hour < 12 else "PM"
    date = f"{stamp.month}/{stamp.day}/{stamp.year}"
    time = f"{hour}:{stamp.minute:02}"
    standard = {"date":date, "time":time+"\u202f"+ampm,
                "datetime":f"{date} {time}:{stamp.second:02}\u202f{ampm}"}
    if pattern.lower() in standard:
        return standard[pattern.lower()]
    def token(match):
        word = match[0]
        c, width = word[0], len(word)
        if c=="d" and width>=3:
            return stamp.strftime("%a" if width==3 else "%A")
        if c=="M" and width>=3:
            return stamp.strftime("%b" if width==3 else "%B")
        if c=="t":
            return ampm[:width]
        if c=="f":
            if width > 7:
                raise ValueError("Input string was not in a correct format.")
            return f"{ticks:07}"[:width]
        number = {"d":stamp.day, "M":stamp.month, "y":stamp.year % 100 if width<=2 else stamp.year,
                  "H":stamp.hour, "h":hour, "m":stamp.minute, "s":stamp.second}[c]
        return str(number).zfill(width)
    return re.sub(r"(?:d+|M+|y+|H+|h+|m+|s+|f+|t+)", token, pattern)


def format_value(value, formats):
    for pattern in formats.split("|"):
        source = value
        value = str(value)
        name = pattern.lower()
        if name in ("lower", "lowercase", "lcase"):
            value = value.lower()
        elif name in ("upper", "!"):
            value = value.upper()
        elif name == "the" and value[:4].lower() == "the ":
            value = value[4:].strip() + ", The"
        elif name == "dots":
            value = value.replace(" ", ".")
        elif name == "nospaces":
            value = value.replace(" ", "")
        elif name == "count":
            count = len(source) if isinstance(source, (list, tuple)) else len(value.encode("utf-16-le", errors="surrogatepass")) // 2
            value = str(count)
        elif name == "urlencode":
            encoded = quote_plus(value, safe="!()*").replace("~", "%7e")
            value = re.sub(r"%[0-9A-F]{2}", lambda m: m[0].lower(), encoded)
        elif name == "htmlencode":
            escaped = {"&":"&amp;", "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;"}
            value = "".join(escaped.get(c, f"&#{ord(c)};" if 160 <= ord(c) <= 255 or ord(c) > 65535 else c) for c in value)
        elif name in ("size", "filesize", "bitrate"):
            raw = value.strip()
            if re.fullmatch(r"[+-]?[0-9]{1,19}", raw):
                number = int(raw)
                if -(2**63) <= number < 2**63:
                    units = ("bps", "kbps", "Mbps", "Gbps", "Tbps") if name == "bitrate" else ("B", "KB", "MB", "GB", "TB")
                    scaled = Decimal(number)
                    for unit in units:
                        if scaled < 1000 or unit == units[-1]:
                            break
                        scaled /= 1000
                    precision = Decimal("0.1" if name == "bitrate" else "0.01")
                    rounded = scaled.quantize(precision, rounding=ROUND_HALF_UP)
                    value = format(rounded, "f").rstrip("0").rstrip(".") + " " + unit
        elif name in ("file", "filename", "safe"):
            value = value.replace(" : ", " - ").replace(": ", " - ")
            value = re.sub(r'[\x00-\x1f<>:"/\\|?*]', "", value).rstrip(". ")
        elif name in ("channels", "channellayout", "channel_layout"):
            value = channel_layout(value)
        elif name in ("name", "title"):
            value = title_value(value)
        elif name in ("date", "time", "datetime") or re.fullmatch(r"[dMyhHmsft\s:./_-]{2,}", pattern):
            # Worker JSON integers within Int32 range are materialized as System.Int32.
            is_long = isinstance(source, Int64) or (type(source) is int and not -(2**31) <= source < 2**31)
            if is_long or type(source) in (float, Double):
                ticks = int(source)
                if not 0 <= ticks <= 3155378975999999999:
                    raise ValueError("Ticks must be within the .NET DateTime range")
                if ticks:
                    stamp = datetime.min + timedelta(microseconds=ticks // 10)
                    value = stamp.isoformat(timespec="seconds") + f".{ticks % 10_000_000:07}"
                    value = date_value(value, pattern)
            else:
                value = date_value(value, pattern)
    return value


def expand(value, variables, *, strip_missing=True, case_insensitive=False):
    folded = {key.lower(): item for key, item in workflow_items(variables)} if case_insensitive else None
    for match in TOKEN.finditer(value):
        token, key = match.group(), match[1]
        found = folded.get(key.lower()) if folded is not None else lookup(variables, key)
        if found is None and not strip_missing:
            continue
        replacement = "" if found is None else format_value(found, match[2] or "").strip()
        if not replacement:
            for left, right in (("(", ")"), ("[", "]")):
                value = value.replace(left + token + right, token)
            value = re.sub(r"\s*" + re.escape(token) + r"\s*", " ", value)
        else:
            value = value.replace(token, replacement)
    for key, found in workflow_items(variables):
        replacement = "" if found is None else str(found)
        for suffix in ("}", "!}"):
            token = "{" + key + suffix
            if token not in value:
                continue
            text = replacement.upper() if suffix == "!}" else replacement
            def substitute(match):
                parts = {"$$":"$", "$&":match[0], "$0":match[0], "${0}":match[0], "$+":match[0],
                         "$_":match.string, "$`":match.string[:match.start()], "$'":match.string[match.end():]}
                def expand_group(item):
                    token = item[0]
                    if token in parts:
                        return parts[token]
                    digits = token[1:].strip("{}").lstrip("0")
                    if not digits:
                        return match[0]
                    if len(digits) > 10 or (len(digits) == 10 and digits > "2147483647"):
                        raise ValueError("Replacement group number exceeds Int32 range")
                    return token
                return re.sub(r"\$(?:[&+$`'_]|[0-9]+|\{[0-9]+\})", expand_group, text)
            value = re.sub(re.escape(token), substitute, value, flags=re.I)
    if strip_missing:
        value = re.sub(r"\{" + NAME.pattern + r"\}", "", value)
    return value.strip()


NUMERIC_RANGE = re.compile(r"(\d+(?:\.\d+)?)(><|<>)(\d+(?:\.\d+)?)")
COMPARISONS = {"==":operator.eq, "=":operator.eq, "!=":operator.ne, "<":operator.lt, ">":operator.gt,
               "<=":operator.le, ">=":operator.ge}
UNITS = {"":1, "kbps":1000, "mbps":1000000}
for exponent, prefix in enumerate("kmgt",1):
    UNITS[prefix+"b"] = 1000**exponent
    UNITS[prefix+"ib"] = 1024**exponent


def parse_invariant_number(text):
    text = text.strip()
    if text.startswith("(") and text.endswith(")"):
        text = "-" + text[1:-1].strip()
    elif text.endswith(("+", "-")):
        text = text[-1] + text[:-1].strip()
    if not re.fullmatch(r"[+-]?(?:[0-9][0-9,]*(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?|[+-]?(?:NaN|Infinity)",
                        text, re.IGNORECASE):
        raise ValueError("Invalid numeric value")
    return float(text.replace(",", ""))


def variable_text(value):
    if value is None:
        return ""
    if type(value) is float:
        return str(Double(value))
    if isinstance(value, (bytes, bytearray)):
        return f"{len(value)} bytes"
    if isinstance(value, ExecutedNode):
        return str(value)
    if isinstance(value, (dict, list)):
        return json_text(value)
    return str(value)


def json_text(value):
    """A list or an object as text, the way a script would print it."""
    def plain(part):
        if isinstance(part, dict):
            return {str(key): plain(item) for key, item in part.items()}
        if isinstance(part, (list, tuple)):
            return [plain(item) for item in part]
        # A whole number prints without a fraction, as it does in a script.
        if isinstance(part, float) and part.is_integer() and abs(part) < 2**53:
            return int(part)
        return part

    return json.dumps(plain(value), ensure_ascii=False, separators=(",", ":"), default=str)



def log_variables(variables, recursive):
    def line(name,value):
        if isinstance(value,dict):
            if recursive:
                return "\n".join(line(name+"."+k,v) for k,v in value.items()).rstrip()
            text = ", ".join("["+k+", "+variable_text(v)+"]" for k,v in value.items())
            return f"{name}: [{text}]"
        if isinstance(value,(list, bytes, bytearray)):
            return f"{name}: ["+", ".join(variable_text(v) for v in value)+"]"
        if value is None:
            return "null" if recursive else name+": null"
        text = f"{name}: {variable_text(value)}"
        return text.rstrip() if recursive else text

    return "Variables: \n"+"".join(line(k,v)+"\n" for k,v in workflow_items(variables))


def variable_match(model, variables):
    name = model.get("variable_name") or (model.get("variable") or {}).get("Name")
    if not name or not name.strip():
        raise ValueError("No variable defined to match against")
    value = lookup(variables,name)
    if value is None or not str(value).strip():
        return 2
    expression = expand(model.get("input") or "",variables)
    return 1 if matches_expression(value,expression) else 2


def matches_expression(value, expression):
    from file_properties import string_matches
    bounds = NUMERIC_RANGE.fullmatch(expression.strip())
    if bounds:
        try:
            actual = float(str(value).replace(",", ""))
        except ValueError:
            return False
        inside = float(bounds[1]) <= actual <= float(bounds[3])
        return inside if bounds[2] == "><" else not inside
    comparison = re.fullmatch(r"(<=|>=|!=|==|=|<|>)\s*([+-]?(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d*)?|\.\d+))\s*([a-z]*)",
                              expression.strip(),re.IGNORECASE)
    if comparison and comparison[3].lower() in UNITS:
        try:
            actual = float(str(value).replace(",",""))
        except ValueError:
            pass
        else:
            limit = float(comparison[2].replace(",", "")) * UNITS[comparison[3].lower()]
            return COMPARISONS[comparison[1]](actual,limit)
    return string_matches(expression,str(value))


def evaluate(kind, model, variables, log=lambda message: None):
    if kind in (IF_BOOLEAN, IF_STRING):
        name = model.get("variable")
        if not name or not name.strip():
            log("Warning: Variable not set")
            return 2
        value = lookup(variables, name)
        if value is None:
            log(f"Warning: Variable '{name}' was null.")
            return 2
        if kind == IF_STRING:
            text = str(value)
            log("Info: Value is: " + text)
            options = model.get("options")
            if not options:
                log("Error: No Options configured")
                raise ValueError("No Options configured")
            for index, option in enumerate(options):
                log(f"Info: Option[{index}] = {option if option is not None else 'null'}")
            index = next((i for i, option in enumerate(options) if (option or "") == text), -1)
            log(f"Info: Index of option: {index}")
            if index >= 0:
                return index + 1
            log("Error: Failed to locate value in options")
            raise ValueError("Failed to locate value in options: " + text)
        if type(value) in (int, float, Single, Double):
            typename = "System.Int32" if isinstance(value, int) else ("System.Single" if isinstance(value, Single) else "System.Double")
            log("Info: Value was an unexpected type: " + typename)
        return 1 if value is True or isinstance(value, str) and value.lower() in ("true", "1") else 2
    if kind in (ANY, ALL):
        pairs = model.get("match_conditions")
        if not pairs:
            raise ValueError("No matches defined")
        for port,pair in enumerate(pairs,1):
            matched = matches_expression(expand(pair["Key"],variables),pair["Value"])
            if kind == ANY and matched:
                return port
            if kind == ALL and not matched:
                return 2
        return len(pairs)+1 if kind == ANY else 1
    if kind == MATCH:
        return variable_match(model,variables)
    name = model.get("variable") or ""
    if kind == EXISTS:
        if not name.strip():
            raise MissingVariableName("Variable not set")
        found = lookup(variables, name) is not None
        log(f"Variable '{name}' " + ("exists" if found else "does not exist"))
        return 1 if found else 2
    name = expand(name, variables).strip()
    if not name:
        raise MissingVariableName("No variable name defined")
    if not NAME.fullmatch(name):
        raise ValueError("Invalid variable name: " + name)
    value = model.get("value")
    if isinstance(value, str):
        value = expand(value, variables)
        literal = value.strip()
        if literal.lower() in ("true", "false"):
            value = literal.lower() == "true"
        elif re.fullmatch(r"[0-9]+", literal) and len(literal.lstrip("0")) <= 10:
            number = int(literal.lstrip("0") or "0")
            if number <= 2147483647:
                value = number
        elif re.fullmatch(r"[0-9]+\.[0-9]+", literal):
            value = Single(literal)
    if name in variables.get(FOLDER_VARIABLE_SCOPE, ()):
        variables[FOLDER_VARIABLE_SCOPE] = variables[FOLDER_VARIABLE_SCOPE] - {name}
    assign_workflow_value(variables, name, value)
    return 1
