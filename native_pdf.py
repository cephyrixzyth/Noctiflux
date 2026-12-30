"""Reads the text of PDF files with Poppler, and looks for words in it."""
from contextlib import ExitStack
from pathlib import Path
import re

import native_files
import pdf_ocr


def read(path):
    text = pdf_ocr.run([pdf_ocr.tool("pdftotext"), "-enc", "UTF-8", Path(path).resolve(), "-"]).decode("utf-8", "replace")
    return "\n".join(page.rstrip() + "\n" for page in text.split("\f") if page.strip())


def forms(text):
    """The text as it stands, and as one line, because a page breaks its lines anywhere."""
    text = text.casefold().strip()
    return text, " ".join(text.split())


def contains_text(text, wanted):
    return any(wanted.casefold() in form for form in forms(text))


def matches_text(text, expression):
    """``!`` turns the answer round. ``*`` at an end stands for anything, ``=`` asks for the whole text and ``/.../`` is a regular expression."""
    pattern = expression.strip()
    opposite = pattern.startswith("!")
    pattern = pattern[opposite:]
    if len(pattern) > 2 and pattern.startswith("/") and pattern.endswith("/"):
        try:
            search = re.compile(re.sub(r"\(\?<(?=[^=!])", "(?P<", pattern[1:-1]), re.I).search
            found = bool(search(text.strip()) or search(" ".join(text.split())))
        except re.error:
            found = False
        return (found or contains_text(text, pattern)) != opposite
    folded = pattern.casefold()
    found = contains_text(text, folded)
    if not found:
        start, end = folded.startswith("*"), folded.endswith("*")
        for form in forms(text):
            if start and end:
                found |= folded[1:-1] in form
            elif end:
                found |= form.startswith(folded[:-1])
            elif start:
                found |= form.endswith(folded[1:])
            elif folded.startswith("="):
                found |= form == folded[1:]
            else:
                found |= (folded, form) in (("true", "1"), ("false", "0"), ("1", "true"), ("0", "false"))
    return found != opposite


class SaveExtractedText:
    def __init__(self, target, contents, catch_error):
        self.target = target
        self.contents = contents
        self.catch_error = catch_error
        self.failure = None

    def run(self, src, dst, name):
        target = Path(self.target)
        if not self.target.strip():
            raise ValueError("Failed to write text to file: No filename supplied")
        if target.is_absolute() and target.parent != Path(src).parent:
            root, parts = native_files.mapping(self.target)
        else:
            root = Path(src).parent
            parts = native_files.relative_parts(target.name if target.is_absolute() else self.target)
        if not parts:
            raise ValueError("Expected a text filename")
        with native_files.directory_fd(root) as fd, ExitStack() as stack:
            parent = native_files.descend(fd,parts[:-1],stack)[-1]
            with Path(dst).open("x+b") as working:
                working.write(self.contents)
                working.seek(0)
                native_files.publish(working,parent,parts[-1],overwrite=True)
        self.output_path = Path(dst)
        return parts[-1]
