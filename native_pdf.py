"""PDF text extraction using PdfPig reader."""
import child_process
from contextlib import ExitStack
from pathlib import Path
import os
import subprocess

from native_convert import image_helper
import native_files


def read(path, expression=None, *, matches=False):
    dotnet, _ = image_helper()
    helper = os.environ.get("NOCTIFLUX_PDF_READER") or Path.home()/".local/share/noctiflux/tools/pdf-reader/PdfReader.dll"
    args = [dotnet, str(helper), str(path)]
    if expression is not None:
        args.append(expression)
        if matches:
            args.append("matches")
    return child_process.run(args, capture_output=True, timeout=120)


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
