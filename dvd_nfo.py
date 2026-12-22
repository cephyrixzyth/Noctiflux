"""Check the optional movie NFO that can accompany an uploaded main feature."""

from xml.etree import ElementTree


MAX_DOCUMENT_BYTES = 2 * 1024 * 1024
JOB_FILENAME = "dvd.nfo"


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
