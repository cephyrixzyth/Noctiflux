"""Publish the optional movie NFO beside the exported main feature."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree

import native_tmdb
from disc_audio import publish_image_piece


XML_DECLARATION = b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
MAX_DOCUMENT_BYTES = 2 * 1024 * 1024
JOB_FILENAME = "dvd.nfo"


def movie_details(match, history=None):
    if match.kind != "movie":
        raise ValueError("Choose a movie match before creating an NFO file.")
    if history:
        cached = history.dvd_movie(match.id)
        if cached:
            return cached
    details = native_tmdb.fetch(f"/movie/{match.id}", append_to_response="credits")
    if details.get("id") != match.id or not details.get("title"):
        raise ValueError("TMDB did not return details for the selected movie.")
    if history:
        history.save_dvd_movie(match.id, details)
    return details


def serialize(details):
    try:
        document = native_tmdb.nfo(("movie", details, (details,)), indent="  ").removesuffix(b"\n")
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError("TMDB returned incomplete movie details.") from exc
    return XML_DECLARATION + b"\n" + document


def validate_document(document):
    if not document or len(document) > MAX_DOCUMENT_BYTES or b"<!" in document:
        raise ValueError("Invalid DVD movie NFO.")
    try:
        root = ElementTree.fromstring(document.decode("utf-8"))
    except (ElementTree.ParseError, UnicodeDecodeError):
        raise ValueError("Invalid DVD movie NFO.") from None
    identity = root.findtext("./uniqueid[@type='tmdb']")
    if root.tag != "movie" or not root.findtext("title") or not (identity and identity.isascii() and identity.isdecimal()):
        raise ValueError("The NFO must contain a movie title and TMDB identifier.")


def publish(movie, details, *, check=lambda: None):
    movie = Path(movie)
    if not movie.is_file():
        raise ValueError("The main feature must be saved before its NFO file.")
    target = movie.with_suffix(".nfo")
    with TemporaryDirectory(prefix=".noctiflux-nfo-", dir=movie.parent) as temp:
        staged = Path(temp) / "movie.nfo"
        with staged.open("wb") as stream:
            stream.write(serialize(details))
            stream.flush()
            os.fsync(stream.fileno())
        check()
        publish_image_piece(staged, target, check)
    return target
