"""Recognizes the language of subtitles."""
import re

import language_model

TIMESTAMP = re.compile(r"\d{2}:\d{2}:\d{2}[,.]\d{3}\s*-->\s*\d{2}:\d{2}:\d{2}[,.]\d{3}")
INTEGER = re.compile(r"[+-]?[0-9]+")
LEAST = .4


def subtitle_text(raw):
    lines = []
    for row in re.split(r"\r\n|\n|\r", raw):
        line = row.strip()
        if not line or TIMESTAMP.fullmatch(line):
            continue
        if INTEGER.fullmatch(line):
            magnitude = line.lstrip("+-").lstrip("0")
            limit = 2147483648 if line.startswith("-") else 2147483647
            if len(magnitude) <= 10 and int(magnitude or "0") <= limit:
                continue
        lines.append(line)
    return "\n".join(lines)


def identify(raw, *, report=None):
    text = subtitle_text(raw)
    if not text:
        return {"language": "und", "confidence": 0}
    found = language_model.likelihoods(text)
    language = max(found, key=found.get, default=None)
    if report is not None:
        report(language, found.get(language, 0))
    if found.get(language, 0) > LEAST:
        return {"language": language, "confidence": min(1.0, found[language])}
    return {"language": "und", "confidence": 0}
