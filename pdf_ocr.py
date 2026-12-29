"""Add an invisible text layer to scanned PDF files and pictures, so that they can be searched and copied from.

Only pages without any text are read. Their pictures stay as they are: Tesseract writes a page that holds nothing but
the recognized words, and that goes on top of the original page.
"""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

import child_process
from native_files import FileOperation
import subtitle_ops

SEARCHABLE = "pdf.make_searchable"
TYPES = {SEARCHABLE: ("Make PDF Searchable", 1, 2, 2, "fas fa-file-pdf")}
PICTURES = frozenset(("png", "jpg", "jpeg", "tif", "tiff", "bmp", "webp"))
DPI = 300
LONGEST_SIDE = 12_000  # Pixels. A poster is read at a lower resolution than a letter.
PAGE_TIMEOUT = 900
PAGE_BOX = re.compile(r"^Page\s+(\d+)\s+(rot|CropBox):\s+(.+)$", re.M)


def supports(kind, model):
    languages = model.get("languages") or []
    return set(model) <= {"languages"} and isinstance(languages, list) and all(isinstance(name, str) for name in languages)


def tool(name, setting=None):
    found = setting and os.environ.get(setting) or shutil.which(name)
    if not found:
        raise ValueError(f"{name} is not installed on this worker")
    return found


def run(command, timeout=PAGE_TIMEOUT, **options):
    result = child_process.run([str(part) for part in command], stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, **options)
    if result.returncode:
        lines = result.stderr.decode("utf-8", "replace").strip().splitlines()
        raise ValueError(f"{Path(command[0]).name} failed: {lines[-1] if lines else f'code {result.returncode}'}")
    return result.stdout


def tesseract_languages(names):
    """The names of the chosen languages for Tesseract, or an explanation of what is missing."""
    executable = tool("tesseract", "NOCTIFLUX_TESSERACT")
    chosen = subtitle_ops.tesseract_language("+".join(name for name in names or [] if name.strip())) if names else ""
    chosen = chosen or os.environ.get("NOCTIFLUX_OCR_LANGUAGE", "eng")
    installed = subtitle_ops.installed_ocr_languages(executable, os.environ.get("TESSDATA_PREFIX"))
    if missing := [name for name in chosen.split("+") if name not in installed]:
        raise ValueError(f"Tesseract cannot read {', '.join(missing)} on this worker. It knows: {', '.join(sorted(installed - {'osd'}))}")
    return chosen


def pages(source):
    """Rotation and crop box of every page."""
    found = {}
    for number, field, value in PAGE_BOX.findall(run([tool("pdfinfo"), "-box", "-f", 1, "-l", 1_000_000, source]).decode("utf-8", "replace")):
        numbers = [float(part) for part in value.split()]
        found.setdefault(int(number), {})[field] = numbers[0] if field == "rot" else numbers
    return found


def pages_without_text(source, count):
    texts = run([tool("pdftotext"), "-enc", "UTF-8", source, "-"]).decode("utf-8", "replace").split("\f")
    return [number for number in range(1, count + 1) if number > len(texts) or not texts[number - 1].strip()]


def signed(source):
    """Any change breaks a digital signature."""
    tail = b""
    with Path(source).open("rb") as reader:
        while block := reader.read(1024 * 1024):
            if re.search(rb"/ByteRange\s*\[", tail + block):
                return True
            tail = block[-64:]
    return False


def shown_size(box):
    """Width and height of a page as it is displayed, in points."""
    left, bottom, right, top = box["CropBox"]
    return (top - bottom, right - left) if box["rot"] % 180 else (right - left, top - bottom)


def placement(box, layer):
    """The matrix that puts a text page of size ``layer`` on the displayed part of a page, whatever way that is turned."""
    left, bottom, right, top = box["CropBox"]
    wide, high = (shown / size for shown, size in zip(shown_size(box), layer))
    return {0: (wide, 0, 0, high, left, bottom), 90: (0, wide, -high, 0, right, bottom),
            180: (-wide, 0, 0, -high, right, top), 270: (0, -wide, high, 0, left, top)}[box["rot"] % 360]


def recognize_page(source, number, box, languages, folder):
    dpi = min(DPI, LONGEST_SIDE * 72 / max(*shown_size(box), 1))
    picture, target = folder / f"{number}", folder / f"{number}-text"
    run([tool("pdftoppm"), "-f", number, "-l", number, "-singlefile", "-cropbox", "-r", f"{dpi:.3f}", "-gray", "-png", source, picture])
    picture = picture.with_suffix(".png")
    recognize(picture, target, languages, "--dpi", round(dpi), "-c", "textonly_pdf=1")
    picture.unlink()
    return target.with_suffix(".pdf")


def recognize(picture, target, languages, *options):
    run([tool("tesseract", "NOCTIFLUX_TESSERACT"), picture, target, "-l", languages, *options, "pdf"],
        env={**os.environ, "OMP_THREAD_LIMIT": "1"})
    # Tesseract reports success for a picture it can't open and writes a file without pages.
    if b"/Type /Page\n" not in Path(f"{target}.pdf").read_bytes():
        raise ValueError("Tesseract cannot open this picture. Save it as an 8-bit PNG or JPEG file first")


class MakeSearchable(FileOperation):
    """Write the result once the blueprint's working file may change."""

    def __init__(self, source, name, numbers, boxes, languages, cancelled=None):
        self.source, self.name, self.numbers, self.boxes = Path(source), name, numbers, boxes
        self.languages, self.cancelled = languages, cancelled

    def run(self, src, dst, name):
        dst = Path(dst)
        with tempfile.TemporaryDirectory(prefix=".searchable-", dir=dst.parent) as work:
            work = Path(work)
            if self.numbers is None:
                picture = work / ("picture" + Path(name).suffix.lower())
                os.symlink(Path(src).resolve(), picture) if os.name != "nt" else shutil.copyfile(src, picture)
                recognize(picture, work / "result", self.languages)
            else:
                self.lay_over(Path(src), work)
            os.replace(work / "result.pdf", dst)
        self.output_path = dst
        return Path(name).stem + ".pdf"

    def lay_over(self, source, work):
        try:
            import pikepdf
        except ImportError as error:
            raise ValueError("pikepdf is not installed on this worker") from error

        def read(number):
            with child_process.watching(self.cancelled):
                return recognize_page(source, number, self.boxes[number], self.languages, work)

        with ThreadPoolExecutor(min(4, os.cpu_count() or 1)) as pool:
            layers = list(pool.map(read, self.numbers))
        try:
            with pikepdf.open(source) as document:
                for number, path in zip(self.numbers, layers):
                    child_process.check_cancelled()
                    with pikepdf.open(path) as layer:
                        text = layer.pages[0]
                        box = [float(value) for value in text.mediabox]
                        matrix = placement(self.boxes[number], (box[2] - box[0], box[3] - box[1]))
                        page = document.pages[number - 1]
                        name = page.add_resource(document.copy_foreign(text.as_form_xobject()), pikepdf.Name.XObject)
                    # What the page draws itself is closed off first, so that its settings don't move the text.
                    page.contents_add(b"q\n", prepend=True)
                    page.contents_add(f"\nQ\nq {' '.join(f'{value:.6f}' for value in matrix)} cm {name} Do Q\n".encode())
                document.save(work / "result.pdf", encryption=document.is_encrypted)
        except pikepdf.PdfError as error:
            raise ValueError(f"The PDF file could not be changed: {error}") from error


def prepare(model, path, name, log, cancelled=None):
    """The operation that adds the text, or None when there is nothing to add."""
    suffix = Path(name).suffix.lower().lstrip(".")
    if suffix in PICTURES:
        log("Info: Reading the text in this picture")
        return MakeSearchable(path, name, None, None, tesseract_languages(model.get("languages")), cancelled)
    if suffix != "pdf":
        raise ValueError("Choose a PDF file or a picture")
    boxes = pages(path)
    numbers = pages_without_text(path, len(boxes))
    if not numbers:
        log("Info: Every page has text already")
        return None
    if signed(path):
        log("Info: This file has a digital signature, which a text layer would break. It is left as it is")
        return None
    log(f"Info: Reading {len(numbers)} of {len(boxes)} pages")
    return MakeSearchable(path, name, numbers, boxes, tesseract_languages(model.get("languages")), cancelled)
