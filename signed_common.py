"""Small helpers shared by the signed route modules."""
import json
import sqlite3
from uuid import UUID


class Missing(ValueError):
    pass


class Conflict(ValueError):
    pass


def routes(doc):
    return tuple(" ".join(line.split()[:2]).replace("<", "{").replace(">", "}")
                 for line in doc.splitlines() if line.strip().startswith(("GET ", "POST ", "PUT ", "DELETE ")))


def key(value, what="an id"):
    try:
        text = str(UUID(value))
    except (ValueError, AttributeError, TypeError):
        raise ValueError("Expected " + what) from None
    if text != value.lower():
        raise ValueError("Expected " + what)
    return text


def body(raw, allowed, required=()):
    model = json.loads(raw) if raw else {}
    if not isinstance(model, dict):
        raise ValueError("Expected a JSON object")
    unknown = sorted(set(model) - set(allowed))
    if unknown:
        raise ValueError("Unknown field: " + ", ".join(unknown))
    absent = [name for name in required if name not in model]
    if absent:
        raise ValueError("Missing field: " + ", ".join(absent))
    return model


def ids(raw, what="an id"):
    model = body(raw, ("ids",), ("ids",))
    if not isinstance(model["ids"], list) or not model["ids"]:
        raise ValueError('Send {"ids": [...]}')
    return list(dict.fromkeys(key(value, what) for value in model["ids"]))


def guarded(handler, route):
    try:
        result = route()
    except Missing as error:
        return handler.reply({"error": str(error)}, code=404)
    except Conflict as error:
        return handler.reply({"error": str(error)}, code=409)
    except (ValueError, TypeError, sqlite3.IntegrityError) as error:
        return handler.reply({"error": str(error)}, code=400)
    if result is NotImplemented:
        return handler.reply({"error": "Unknown endpoint"}, code=404)
    return result
