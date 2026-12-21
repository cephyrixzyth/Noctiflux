"""Web Request node."""
import base64
import json
import re
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request
from uuid import uuid4

from native_variables import Double, expand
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


def form_content(body):
    boundary = str(uuid4())
    lines = []
    for field in body.split("&"):
        parts = field.split("=")
        if len(parts) != 2:
            continue
        key, value = parts
        if not key.strip() or "\r" in key or "\n" in key:
            raise ValueError("Invalid form field name")
        quoted = len(key) >= 2 and key.startswith('"') and key.endswith('"')
        field_name = key[1:-1] if quoted else key
        if '"' in field_name:
            raise ValueError("Invalid form field name")
        if not field_name.isascii():
            encoded = base64.b64encode(field_name.encode()).decode("ascii")
            field_name = f'"=?utf-8?B?{encoded}?="'
        elif quoted or not re.fullmatch(r"[!#$%&'*+.^_`|~a-zA-Z0-9-]+", field_name):
            field_name = f'"{field_name}"'
        lines.extend(["--" + boundary, "Content-Type: text/plain; charset=utf-8",
                      f"Content-Disposition: form-data; name={field_name}", "", value])
    if not lines:
        lines.extend(["--" + boundary, ""])
    lines.extend(["--" + boundary + "--", ""])
    return "\r\n".join(lines).encode(), f'multipart/form-data; boundary="{boundary}"'


class ResponseArray(list):
    def __str__(self):
        return "System.Collections.Generic.List`1[System.Object]"


class ResponseObject(dict):
    def __str__(self):
        return "System.Collections.Generic.Dictionary`2[System.String,System.Object]"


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
        body = resolve(model["body"])
        if kind.lower() == "application/x-www-form-urlencoded":
            content, headers["Content-Type"] = form_content(body)
        else:
            content = body.encode()
            headers["Content-Type"] = kind + "; charset=utf-8"
    request = Request(url, data=content, headers=headers, method=method)
    try:
        try:
            response = urlopen(request, timeout=100)
        except HTTPError as error:
            response = error
        with response:
            charset = response.headers.get_content_charset() or "utf-8-sig"
            body = response.read().decode(charset, errors="replace")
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
