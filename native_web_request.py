"""Web Request node."""
import json
import re
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import quote, quote_plus, urlsplit
from urllib.request import Request

from native_variables import Double, expand, json_text
from outbound_guard import urlopen

KIND = "web.request"
FIELDS = {"url", "method", "content_type", "headers", "body", "response_variable"}


def supports(model):
    headers = model.get("headers")
    return (set(model) <= FIELDS
            and all(model.get(k) is None or isinstance(model[k], str) for k in FIELDS - {"headers"})
            and (headers is None or isinstance(headers, list) and all(
                isinstance(h, dict) and set(h) <= {"Key", "Value"}
                and all(v is None or isinstance(v, str) for v in h.values()) for h in headers)))


MAX_REPLY = 64 * 2**20


def encode_typed(text):
    text = re.sub(r"%(?![0-9A-Fa-f]{2})", "%25", text)
    return quote(text, safe="%+ ").replace(" ", "+")


def form_content(body):
    """Encode the fields as typed. Text that is already percent-encoded stays as it is."""
    fields = [field.partition("=") for field in body.strip().split("&") if field]
    return "&".join(encode_typed(key) + equals + encode_typed(value) for key, equals, value in fields).encode()


PLACEHOLDER = re.compile(r"(\{[^{}]*\})")


def expanded_form(template, variables):
    """Fill in and encode a form. A variable's value stays inside the field that names it."""
    fields = [[]]
    for index, part in enumerate(PLACEHOLDER.split(template.strip())):
        if index % 2:
            value = expand(part, variables, strip_missing=False)
            fields[-1].append((value, value != part))
            continue
        first, *rest = part.split("&")
        fields[-1].append((first, False))
        fields.extend([(text, False)] for text in rest)
    encoded = []
    for field in fields:
        if not any("=" in text for text, filled in field if not filled):
            # A variable can also hold whole fields, such as "a=1&b=2".
            encoded.append(form_content("".join(text for text, _ in field)).decode())
            continue
        written, named = "", False
        for text, filled in field:
            if filled:
                written += quote_plus(text)
            elif not named and "=" in text:
                key, _, value = text.partition("=")
                written += encode_typed(key) + "=" + encode_typed(value)
                named = True
            else:
                written += encode_typed(text)
        encoded.append(written)
    return "&".join(field for field in encoded if field).encode()


class ResponseArray(list):
    def __str__(self):
        return json_text(self)


class ResponseObject(dict):
    def __str__(self):
        return json_text(self)


def response_value(value):
    if isinstance(value, list):
        return ResponseArray(response_value(item) for item in value)
    if isinstance(value, dict):
        return ResponseObject((key, response_value(item)) for key, item in value.items())
    return value


def invalid_json_constant(token):
    raise ValueError("Invalid JSON token: " + token)


def execute(model, variables, log):
    def resolve(value):
        return expand(value or "", variables, strip_missing=False)

    url = resolve(model.get("url"))
    method = model.get("method")
    if method not in ("POST", "PUT", "DELETE"):
        method = "GET"
    log(f"Info: Requesting: [{method}] {url}")
    if urlsplit(url).scheme.lower() not in ("http", "https"):
        raise ValueError("Expected HTTP or HTTPS request URL")
    headers = {}
    for item in model.get("headers") or []:
        key, value = resolve(item.get("Key")), resolve(item.get("Value"))
        if key and value:
            headers[key] = value
    content = None
    kind = model.get("content_type")
    if method != "GET" and kind and (model.get("body") or "").strip():
        if kind.lower() == "application/x-www-form-urlencoded":
            content = expanded_form(model["body"], variables)
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        else:
            content = resolve(model["body"]).encode()
            headers["Content-Type"] = kind + "; charset=utf-8"
    request = Request(url, data=content, headers=headers, method=method)
    try:
        try:
            response = urlopen(request, timeout=100)
        except HTTPError as error:
            response = error
        with response:
            charset = response.headers.get_content_charset() or "utf-8-sig"
            body = response.read(MAX_REPLY + 1)
            if len(body) > MAX_REPLY:
                raise OSError(f"the reply is larger than {MAX_REPLY // 2**20} MB")
            body = body.decode(charset, errors="replace")
            status = response.status
    except (OSError, HTTPException, LookupError) as error:
        message = f"Failed sending web request: {error}"
        log("Error: " + message)
        raise ValueError(message) from error
    variable = resolve(model.get("response_variable"))
    if re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9]*", variable):
        try:
            value = json.loads(body, parse_int=Double, parse_float=Double, parse_constant=invalid_json_constant)
            if value is not None:
                variables[variable] = response_value(value)
        except ValueError as error:
            log("Warning: Failed to parse JSON response: " + str(error))
    variables.update({"web.status_code": status, "web.body": body})
    return 1 if 200 <= status < 300 else 2
