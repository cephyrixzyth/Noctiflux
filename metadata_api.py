"""Signed route for the media details that blueprints looked up.

    GET    /api/metadata/<reference>    what is known about a film, show, episode or album
"""
import json
import re
from urllib.parse import unquote

from signed_common import Missing, guarded, routes

ROUTES = routes(__doc__)
TYPES = {0: "movie", 1: "show", 2: "music"}


def _snake(name):
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


def publish(doc):
    """The stored details with plain names; an unset release date is null."""
    out = {("reference" if key == "metaId" else _snake(key)): value for key, value in doc.items()}
    out["type"] = TYPES.get(out.get("type"), "movie")
    if str(out.get("release_date") or "").startswith("0001-01-01"):
        out["release_date"] = None
    if isinstance(out.get("cast"), list):
        out["cast"] = [{_snake(key): value for key, value in member.items()} for member in out["cast"]]
    return out


def _route(handler, con, suffix):
    if handler.command != "GET" or not suffix:
        return NotImplemented
    reference = unquote(suffix)
    row = con.execute("SELECT document FROM api_media_info WHERE uid=?", (reference,)).fetchone()
    if row is None:
        raise Missing("Nothing is stored for this reference")
    return handler.reply({**publish(json.loads(row[0])), "reference": reference})


def serve(handler, con, suffix):
    return guarded(handler, lambda: _route(handler, con, suffix))
