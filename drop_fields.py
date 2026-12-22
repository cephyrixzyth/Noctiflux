"""Validate FileDrop selections and bind them to a private job snapshot."""
import base64
import binascii
import json
import re
from uuid import UUID

TYPES = ("text", "long_text", "flag", "number", "choice", "slider", "radio", "image")

INTEGER = re.compile(r"[+-]?[0-9]{1,10}\Z")
IMAGE_MEDIA_TYPE = r"(?ai:image/[a-z0-9][a-z0-9!#$&^_.+-]{0,126})"
IMAGE_MIME = re.compile(IMAGE_MEDIA_TYPE)
IMAGE = re.compile(rf"data:({IMAGE_MEDIA_TYPE});base64,([A-Za-z0-9+/=]+)")
MAX_IMAGE = 512_000
MAX_HEADER = 16384


def schema(doc):
    declarations = (doc or {}).get("fields") or []
    if not isinstance(declarations, list):
        raise ValueError("FileDrop fields must be a list")
    result = []
    seen = set()
    for raw in declarations:
        if not isinstance(raw, dict):
            raise ValueError("Invalid FileDrop field")
        row = {key.casefold(): value for key, value in raw.items()}
        name, key = row.get("name"), row.get("variable")
        kind = row.get("type")
        data = row.get("data") or {}
        if (not isinstance(name, str) or not name.strip() or not isinstance(key, str) or not key.strip()
                or len(key) > 200 or key in seen or kind not in TYPES
                or not isinstance(data, dict)):
            raise ValueError("Invalid or duplicate FileDrop field")
        seen.add(key)
        data = {label.casefold(): value for label, value in data.items()}
        item = {"name":name, "variable":key, "type":kind, "default":data.get("default"),
                "description":row.get("description") or "", "conditionField":row.get("show_if") or "",
                "conditionValue":row.get("show_value") or ""}
        if not all(isinstance(item[label], str) for label in ("description", "conditionField", "conditionValue")):
            raise ValueError("Invalid FileDrop field description or condition")
        if kind in ("number", "slider"):
            for field, stored in (("minimum", "min"), ("maximum", "max")):
                bound = data.get(stored)
                if bound is not None and type(bound) is not int:
                    raise ValueError("FileDrop bounds must be integers")
                item[field] = bound
            if item["minimum"] is not None and item["maximum"] is not None and item["minimum"] > item["maximum"]:
                raise ValueError("Invalid FileDrop field bounds")
        if kind in ("choice", "radio"):
            allowed = data.get("options")
            if not isinstance(allowed, list) or not allowed:
                raise ValueError("FileDrop selections require at least one option")
            options = []
            for option in allowed:
                if not isinstance(option, dict):
                    raise ValueError("Invalid FileDrop option")
                normalized = {label.casefold(): value for label, value in option.items()}
                title, value, cost = normalized.get("name"), normalized.get("value"), normalized.get("tokens", 0)
                if (not isinstance(title, str) or not isinstance(value, str)
                        or type(cost) is not int or not 0 <= cost < 2**31):
                    raise ValueError("Invalid FileDrop option")
                options.append({"name":title, "value":value, "tokens":cost})
            item["options"] = options
        result.append(item)
    return result


def integer(value):
    if type(value) is int:
        return value
    if isinstance(value, str) and INTEGER.fullmatch(value):
        return int(value)
    raise ValueError("Expected a whole number")


def flag(value):
    if type(value) is bool:
        return value
    if isinstance(value, str) and value.casefold() in ("true", "false"):
        return value.casefold() == "true"
    raise ValueError("Expected true or false")


class FieldValidationError(ValueError):
    def __init__(self, message, upload_message=None):
        super().__init__(message)
        self.upload_message = upload_message or message


def validate(fields, values):
    if not isinstance(values, dict):
        raise ValueError("Send FileDrop fields as a JSON object")
    declared = {field["variable"] for field in fields}
    if set(values) - declared:
        raise ValueError("Unknown FileDrop field")
    result = {}
    surcharge = 0
    for field in fields:
        key, kind = field["variable"], field["type"]
        if key not in values:
            raise FieldValidationError("Missing field: " + field["name"])
        value = values[key]
        try:
            if key.casefold() in ("ffmpeg", "ffmpegvmaf") and kind not in ("choice", "radio"):
                raise ValueError("Executable paths require configured choices")
            if kind in ("text", "long_text"):
                if not isinstance(value, str):
                    raise ValueError("Expected text")
            elif kind == "flag":
                value = flag(value)
            elif kind in ("number", "slider"):
                value = integer(value)
                lo, hi = field.get("minimum"), field.get("maximum")
                if not -(2**31) <= value < 2**31 or lo is not None and value < lo or hi is not None and value > hi:
                    raise ValueError("Value is outside the allowed range")
            elif kind in ("choice", "radio"):
                option = next((option for option in field["options"] if option["value"] == value), None)
                if option is None:
                    raise ValueError("Choose an allowed option")
                surcharge += option["tokens"]
            else:
                image = IMAGE.fullmatch(value) if isinstance(value, str) else None
                data = base64.b64decode(image[2], validate=True) if image else b""
                if not data:
                    raise ValueError("Expected an inline image")
                if len(data) > MAX_IMAGE:
                    raise ValueError("Image is too large. Maximum size is 512 KB.")
        except (ValueError, binascii.Error) as error:
            raise FieldValidationError(f"{field['name']}: {error}", "Invalid field: " + field["name"]) from None
        result[key] = value
    return result, surcharge


def bind(plan, values):
    """Apply only declared overrides. Retain pinned subflows and script revisions."""
    if not values:
        return plan, {}, {}
    steps = json.loads(plan)
    current = steps["definitions"][steps["root"]] if isinstance(steps, dict) and "definitions" in steps else steps
    doc = current.get("blueprint") if isinstance(current, dict) else None
    if not doc:
        return plan, values, {}
    from interchange import from_native
    import elements

    models = {}
    for part in doc["steps"]:
        try:
            identifier = str(UUID(part["id"]))
        except ValueError:
            continue
        models[identifier] = part
    variables = {}
    overrides = {}
    for key, value in values.items():
        prefix, sep, prop = key.partition(".")
        try:
            identifier = str(UUID(prefix))
        except ValueError:
            variables[key] = value
            continue
        if not sep or identifier not in models:
            raise ValueError("Unknown FileDrop field target")
        part = models[identifier]
        model = part.get("settings") or {}
        prior = model.get(prop)
        if prop not in model:
            element = elements.table().get(part["element"])
            defaults = element["defaults"] if element and isinstance(element["defaults"], dict) else {}
            if prop not in defaults:
                raise ValueError("Unknown FileDrop model property")
            prior = defaults[prop]
        if type(prior) is int:
            value = integer(value)
        elif type(prior) is bool:
            value = flag(value)
        elif isinstance(prior, str) and not isinstance(value, str):
            value = str(value).lower() if type(value) is bool else str(value)
        part["settings"] = model | {prop:value}
        overrides[f"{identifier}.{prop}"] = value
    if overrides:
        projected = from_native(doc)["steps"]
        if projected.get("nativeDraft"):
            detail = projected["diagnostics"][0]
            raise ValueError("FileDrop options cannot run: " + detail)
        current.update(projected)
    return json.dumps(steps), variables, overrides
