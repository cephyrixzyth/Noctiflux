"""Blueprint elements for documents: put PDF files together, take them apart, make them smaller, and turn office files into PDF."""
from contextlib import ExitStack
from io import BytesIO
import os
from pathlib import Path
import re
import shutil
import tempfile
from urllib.error import HTTPError
from urllib.request import Request
from uuid import uuid4
from zipfile import BadZipFile, ZipFile

import child_process
import file_clone
import library_inputs
import native_files
import native_tmdb
import outbound_guard
import pdf_ocr
import plugin_settings
from native_files import FileOperation
from native_variables import expand

MERGE, SPLIT, COMPRESS, CONVERT = "pdf.merge", "pdf.split", "pdf.compress", "document.to_pdf"
TYPES = {
    MERGE: ("Merge Into PDF", 1, 2, 2, "fas fa-object-group"),
    SPLIT: ("Split PDF", 1, 2, 2, "fas fa-cut"),
    COMPRESS: ("Compress PDF", 1, 2, 2, "fas fa-compress-alt"),
    CONVERT: ("Convert Document to PDF", 1, 2, 2, "fas fa-file-word"),
}
SETTINGS = {
    MERGE: {"first": str, "last": str, "bookmarks": bool},
    SPLIT: {"by": ("pages", "ranges", "bookmarks", "blank"), "pages": int, "ranges": str, "replace_existing": bool, "destination_path": str},
    COMPRESS: {"dpi": int, "quality": int},
    CONVERT: {"archive": bool},
}
GOTENBERG = "Gotenberg"
PROVIDERS = {CONVERT: GOTENBERG}
PICTURES = frozenset("jpg jpeg png tif tiff bmp gif webp".split())
OFFICE = frozenset("""doc docx docm dot dotx odt ott fodt rtf wpd wps pages txt xls xlsx xlsm xlsb xlt xltx ods ots fods csv numbers
    ppt pptx pptm pps ppsx pot potx odp otp fodp key odg vsd vsdx pub epub""".split())
A4 = 595.276, 841.89


def supports(kind, model):
    for name, value in model.items():
        wanted = SETTINGS[kind].get(name)
        if wanted is None or value is not None and (value not in ("", *wanted) if isinstance(wanted, tuple) else type(value) is not wanted):
            return False
    limits = {"pages": (1, 10_000), "dpi": (50, 600), "quality": (10, 95)}
    return all(low <= model[name] <= high for name, (low, high) in limits.items() if model.get(name) is not None)


def library():
    try:
        import pikepdf
    except ImportError as error:
        raise ValueError("pikepdf is not installed on this worker. Install it with: python3 -m pip install -r requirements-pdf.txt") from error
    return pikepdf


def opened(source, name="This file"):
    pdf = library()
    try:
        return pdf.open(source)
    except pdf.PasswordError:
        raise ValueError(f"{name} needs a password to be opened") from None
    except pdf.PdfError as error:
        raise ValueError(f"{name} is not a readable PDF file: {error}") from None


def suffix(name):
    return Path(name).suffix.lower().lstrip(".")


# Bookmarks

def named_destinations(document):
    """Destinations that bookmarks refer to by a name."""
    pdf, found = library(), {}
    if (old := document.Root.get("/Dests")) is not None:
        found.update({str(key).lstrip("/"): value for key, value in old.items()})
    names = document.Root.get("/Names")
    if names is not None and (tree := names.get("/Dests")) is not None:
        found.update({str(key): value for key, value in pdf.NameTree(tree).items()})
    return found


def bookmarks(document):
    """Every bookmark that leads to a page, as (title, page number from 0, bookmarks below it)."""
    pdf = library()
    numbers = {page.objgen: number for number, page in enumerate(document.pages)}
    named = named_destinations(document)

    def page_of(item):
        target = item.destination
        if target is None and item.action is not None and item.action.get("/S") == "/GoTo":
            target = item.action.get("/D")
        if isinstance(target, (pdf.String, pdf.Name, str)):
            target = named.get(str(target).lstrip("/"), named.get(str(target)))
        if isinstance(target, pdf.Dictionary):
            target = target.get("/D")
        try:
            return numbers.get(target[0].objgen)
        except (AttributeError, IndexError, TypeError, ValueError):
            return None

    def level(items, depth=0):
        result = []
        for item in items:
            below = level(item.children, depth + 1) if depth < 20 else []
            number = page_of(item)
            if number is None:
                result += below  # What leads nowhere does not hide what is below it.
            else:
                result.append((" ".join((item.title or "").split()), number, below))
        return result
    with document.open_outline() as outline:
        return level(outline.root)


def add_bookmarks(document, items):
    pdf = library()

    def made(title, number, below):
        item = pdf.OutlineItem(title or "–", min(number, len(document.pages) - 1))
        item.children.extend(made(*entry) for entry in below)
        return item
    with document.open_outline() as outline:
        outline.root.clear()
        outline.root.extend(made(*entry) for entry in items)


def moved(items, by, end=None):
    """Bookmarks for pages that start at another number. With ``end``, only those for pages 0 to end stay."""
    result = []
    for title, number, below in items:
        below = moved(below, by, end)
        if end is None or 0 <= number + by < end:
            result.append((title, number + by, below))
        else:
            result += below
    return result


# Merging

def picture_pages(document, source, name):
    """Add a page for every picture in a file. A JPEG goes in as it is."""
    from PIL import Image, ImageOps, ImageSequence
    pdf = library()

    try:
        with Image.open(source) as image:
            plain = image.format == "JPEG" and image.mode in ("RGB", "L") and image.getexif().get(274, 1) == 1
            for number, frame in enumerate([image] if plain or image.format != "TIFF" else ImageSequence.Iterator(image)):
                child_process.check_cancelled()
                dots = frame.info.get("dpi") or (0, 0)
                if plain:
                    width, height, gray = *frame.size, frame.mode == "L"
                    stream = pdf.Stream(document, Path(source).read_bytes())
                    stream.Filter = pdf.Name.DCTDecode
                else:
                    frame = ImageOps.exif_transpose(frame)
                    if "A" in frame.getbands() or "transparency" in frame.info:
                        frame = frame.convert("RGBA")
                        paper = Image.new("RGBA", frame.size, "white")
                        frame = Image.alpha_composite(paper, frame)
                    gray = frame.mode in ("1", "L", "I;16", "I", "F")
                    if frame.mode in ("I;16", "I"):
                        frame = frame.point(lambda value: value / 256).convert("L")
                    frame = frame.convert("L" if gray else "RGB")
                    width, height = frame.size
                    stream = pdf.Stream(document, frame.tobytes())  # Compressed without loss when the file is saved.
                stream.Type, stream.Subtype = pdf.Name.XObject, pdf.Name.Image
                stream.Width, stream.Height, stream.BitsPerComponent = width, height, 8
                stream.ColorSpace = pdf.Name.DeviceGray if gray else pdf.Name.DeviceRGB
                across, down = (float(value) if 60 <= float(value or 0) <= 2400 else 0 for value in dots[:2])
                if across and down:
                    size = width * 72 / across, height * 72 / down
                else:  # The size on paper is unknown.
                    paper = A4 if width <= height else A4[::-1]
                    scale = min(paper[0] / width, paper[1] / height)
                    size = width * scale, height * scale
                document.add_blank_page(page_size=size)
                page = document.pages[-1]
                page.Resources = pdf.Dictionary(XObject=pdf.Dictionary(Im0=stream))
                page.Contents = pdf.Stream(document, f"q {size[0]:.4f} 0 0 {size[1]:.4f} 0 0 cm /Im0 Do Q".encode())
    except (OSError, Image.DecompressionBombError) as error:
        raise ValueError(f"{name} is not a readable picture: {error}") from None


class Merge(FileOperation):
    """``parts`` is a list of (name, function that answers an open file or a path)."""

    def __init__(self, parts, with_bookmarks, name):
        self.parts, self.with_bookmarks, self.name = parts, with_bookmarks, name

    def run(self, src, dst, name):
        pdf = library()
        lines = []
        with ExitStack() as stack, tempfile.TemporaryDirectory(prefix=".merge-", dir=Path(dst).parent) as work:
            document = stack.enter_context(pdf.new())
            for number, (part, get) in enumerate(self.parts):
                child_process.check_cancelled()
                source, start = get(Path(work) / str(number)), len(document.pages)
                if suffix(part) == "pdf":
                    other = stack.enter_context(opened(source, part))
                    document.pages.extend(other.pages)
                    below = moved(bookmarks(other), start)
                else:
                    picture_pages(document, source, part)
                    below = []
                if len(document.pages) > start:
                    lines += [(Path(part).stem, start, below)] if self.with_bookmarks else below
            if not len(document.pages):
                raise ValueError("The files to merge have no pages")
            if lines:
                add_bookmarks(document, lines)
            document.save(dst, object_stream_mode=pdf.ObjectStreamMode.generate, compress_streams=True)
        return self.name


def order(name):
    return [(1, int(part), "") if part.isdigit() else (0, 0, part) for part in re.split(r"(\d+)", name.casefold())]


def fitting(name):
    return suffix(name) in PICTURES or suffix(name) == "pdf"


def merge(model, path, name, variables, provenance, log):
    parts = []

    def chosen(setting):
        target = expand(model.get(setting) or "", variables).strip()
        if not target:
            return
        if not fitting(target):
            raise ValueError(f"{Path(target).name} is neither a PDF file nor a picture")

        def fetch(local):
            root, components = native_files.working_file_source(path.parent.resolve(), target)
            with library_inputs.parent_directory(root, components[:-1]) as parent, library_inputs.open_file(parent, components[-1]) as reader, local.open("xb") as writer:
                file_clone.copy(reader, writer)
            return local
        parts.append((Path(target).name, fetch))

    chosen("first")
    folder = (provenance or {}).get("input_type") == "folder"
    if folder or suffix(name) == "zip":
        # A folder arrives as an archive of the files in it.
        def member(entry):
            def fetch(local):
                with ZipFile(path) as archive, archive.open(entry) as reader, local.open("xb") as writer:
                    shutil.copyfileobj(reader, writer, 1024 * 1024)
                return local
            return fetch
        try:
            with ZipFile(path) as archive:
                names = [entry.filename for entry in archive.infolist() if not entry.is_dir() and fitting(entry.filename)
                         and not Path(entry.filename).name.startswith(".") and not entry.filename.startswith("__MACOSX/")]
        except BadZipFile as error:
            raise ValueError("This archive cannot be read") from error
        parts += [(Path(entry).name, member(entry)) for entry in sorted(names, key=order)]
        result = (Path(provenance["relative"]).name if folder else Path(name).stem) + ".pdf"
        found = len(names)
    elif fitting(name):
        parts.append((name, lambda local: path))
        result, found = Path(name).stem + ".pdf", 1
    else:
        raise ValueError("Choose a PDF file, a picture, or a folder or ZIP archive of them")
    chosen("last")
    if not found or len(parts) < 2 and not folder and suffix(name) == "pdf":
        log("Info: There is nothing to merge")
        return 2
    log(f"Info: Merging {len(parts)} files: " + ", ".join(part for part, _ in parts[:20]) + (" …" if len(parts) > 20 else ""))
    return Merge(parts, model.get("bookmarks", True) is not False, result)


# Splitting

def ranges(text, count):
    """Pages from 0 for each part of a text such as ``1-3, 5, 8-``."""
    result = []
    for part in re.split(r"[,;]", text):
        if not part.strip():
            continue
        found = re.fullmatch(r"\s*(\d+)?\s*(-)?\s*(\d+)?\s*", part)
        if not found or not (found[1] or found[3]):
            raise ValueError("Enter pages as in 1-3, 5, 8-")
        first = int(found[1] or 1)
        last = int(found[3]) if found[3] else count if found[2] else first
        if not 1 <= first <= last:
            raise ValueError(f"The pages {part.strip()} are in the wrong order")
        if first <= count:
            result.append(("", range(first - 1, min(last, count))))
    return result


def blank_pages(source, count):
    """Pages without text on which almost nothing is drawn, such as the empty sheets between scanned documents."""
    from PIL import Image

    result = []
    candidates = pdf_ocr.pages_without_text(source, count)
    with tempfile.TemporaryDirectory(prefix=".pages-", dir=Path(source).parent) as work:
        for number in candidates:
            child_process.check_cancelled()
            target = Path(work) / "page"
            pdf_ocr.run([pdf_ocr.tool("pdftoppm"), "-f", number, "-l", number, "-singlefile", "-r", 50, "-gray", source, target])
            with Image.open(target.with_suffix(".pgm")) as page:
                width, height = page.size
                inner = page.crop((width // 20, height // 20, max(width - width // 20, 1), max(height - height // 20, 1)))  # Scanners leave shadows at the edges.
                shades = inner.histogram()
            pixels = sum(shades)
            paper = max(range(128, 256), key=lambda shade: shades[shade])
            if sum(shades[:max(paper - 40, 0)]) <= pixels * .001:
                result.append(number - 1)
    return result


def parts_of(document, path, model, variables):
    count, by = len(document.pages), model.get("by") or "pages"
    if by == "ranges":
        return ranges(expand(model.get("ranges") or "", variables), count)
    if by == "blank":
        empty, result, start = set(blank_pages(path, count)), [], None
        for number in range(count + 1):
            if number < count and number not in empty:
                start = number if start is None else start
            elif start is not None:
                result.append(("", range(start, number)))
                start = None
        return result
    if by == "bookmarks":
        starts = {}
        for title, number, _ in bookmarks(document):
            starts.setdefault(number, title)
        if starts:
            starts.setdefault(0, "")
        numbers = sorted(starts)
        return [(starts[number], range(number, after)) for number, after in zip(numbers, [*numbers[1:], count])]
    size = model.get("pages") or 1
    return [("", range(start, min(start + size, count))) for start in range(0, count, size)]


def part_name(stem, number, total, title):
    title = re.sub(r'[\x00-\x1f<>:"/\\|?*]+', " ", title).strip(" .")
    text = f"{stem} {number:0{max(2, len(str(total)))}d}" + (f" {' '.join(title.split())}" if title else "")
    while len(text.encode()) > 240:
        text = text[:-1]
    return text.rstrip(" .") + ".pdf"


def split(model, path, name, variables, source_name, provenance, log):
    from music_tools import exists
    pdf = library()

    if suffix(name) != "pdf":
        raise ValueError("Choose a PDF file")
    with ExitStack() as stack:
        folder, _, _ = native_tmdb.sidecar_folder(stack, name, expand(model.get("destination_path") or "", variables), source_name, provenance, what="PDF")
        document = stack.enter_context(opened(path, name))
        parts = parts_of(document, path, model, variables)
        if not parts or len(parts) == 1 and len(parts[0][1]) == len(document.pages):
            log("Info: There is nothing to split")
            return 2
        lines, written = bookmarks(document), 0
        with tempfile.TemporaryDirectory(prefix=".parts-", dir=Path(path).parent) as work:
            for number, (title, numbers) in enumerate(parts, 1):
                child_process.check_cancelled()
                target = part_name(Path(name).stem, number, len(parts), title)
                if exists(folder, target) and not model.get("replace_existing"):
                    log(f"Info: {target} is already there")
                    continue
                made = Path(work) / "part.pdf"
                with pdf.new() as part:
                    part.pages.extend(document.pages[numbers.start:numbers.stop])
                    if inside := moved(lines, -numbers.start, len(numbers)):
                        add_bookmarks(part, inside)
                    part.remove_unreferenced_resources()
                    part.save(made, object_stream_mode=pdf.ObjectStreamMode.generate)
                native_files.publish_sidecar(made, folder, target)
                made.unlink()
                written += 1
                log(f"Info: Saved {target}")
        return 1 if written else 2


# Compressing

def product(one, two):
    a, b, c, d, e, f = one
    g, h, i, j, k, m = two
    return a * g + b * i, a * h + b * j, c * g + d * i, c * h + d * j, e * g + f * i + k, e * h + f * j + m


def drawn_sizes(document):
    """The largest size in points at which each picture is drawn, by its object number."""
    pdf, sizes = library(), {}

    def follow(holder, matrix, depth):
        resources = holder.get("/Resources")
        objects = resources.get("/XObject") if resources is not None else None
        if objects is None or depth > 8:
            return
        kept = []
        for operands, operator in pdf.parse_content_stream(holder, "q Q cm Do"):
            what = str(operator)
            if what == "q":
                kept.append(matrix)
            elif what == "Q":
                matrix = kept.pop() if kept else matrix
            elif what == "cm" and len(operands) == 6:
                matrix = product([float(value) for value in operands], matrix)
            elif what == "Do" and operands and (item := objects.get(str(operands[0]))) is not None:
                if item.get("/Subtype") == "/Image":
                    wide, high = (matrix[0] ** 2 + matrix[1] ** 2) ** .5, (matrix[2] ** 2 + matrix[3] ** 2) ** .5
                    before = sizes.get(item.objgen, (0, 0))
                    sizes[item.objgen] = max(before[0], wide), max(before[1], high)
                elif item.get("/Subtype") == "/Form":
                    own = [float(value) for value in item.get("/Matrix", [])]
                    inner = product(own, matrix) if len(own) == 6 else matrix
                    follow(item, inner, depth + 1)
    for page in document.pages:
        child_process.check_cancelled()
        try:
            scale = float(page.obj.get("/UserUnit", 1))
            follow(page.obj, (scale, 0, 0, scale, 0, 0), 0)
        except (pdf.PdfError, pdf.PdfParsingError, ValueError, TypeError):
            continue  # A page that cannot be followed keeps its pictures.
    return sizes


def smaller_picture(stream, drawn, dpi, quality):
    """The picture as a smaller JPEG with its size, or None when it should stay."""
    from PIL import Image
    pdf = library()

    image = pdf.PdfImage(stream)
    if (stream.get("/ImageMask") or image.bits_per_component != 8 or "/Mask" in stream or "/Decode" in stream or image.width * image.height < 10_000
            or any(name in ("/JBIG2Decode", "/CCITTFaxDecode") for name in image.filters) or image.colorspace not in ("/DeviceRGB", "/DeviceGray", "/CalRGB", "/CalGray", "/ICCBased")):
        return None
    picture = image.as_pil_image()
    if picture.mode not in ("RGB", "L"):
        return None
    if drawn:
        scale = min(1, max(drawn[0] / 72 * dpi / picture.width, drawn[1] / 72 * dpi / picture.height))
        if scale < .8:  # Closer than that, it would only lose sharpness.
            picture = picture.resize((max(1, round(picture.width * scale)), max(1, round(picture.height * scale))), Image.Resampling.LANCZOS)
    if "/DCTDecode" not in image.filters and picture.size == (image.width, image.height) and picture.getcolors(256):
        return None  # A drawing with few colors is small already, and JPEG would blur its edges.
    result = BytesIO()
    picture.save(result, "JPEG", quality=quality, optimize=True, progressive=True)
    data = result.getvalue()
    return (data, picture.size) if len(data) < len(stream.read_raw_bytes()) * .9 else None


class Compressed(FileOperation):
    def __init__(self, result):
        self.result = result

    def run(self, src, dst, name):
        with self.result:
            shutil.move(Path(self.result.name) / "result.pdf", dst)
        return name


def compress(model, path, name, log):
    pdf = library()
    if suffix(name) != "pdf":
        raise ValueError("Choose a PDF file")
    if pdf_ocr.signed(path):
        log("Info: This file has a digital signature, which any change would break. It is left as it is")
        return 2
    dpi, quality = model.get("dpi") or 150, model.get("quality") or 75
    work, keep, changed = tempfile.TemporaryDirectory(prefix=".compress-", dir=Path(path).parent), False, 0
    try:
        with opened(path, name) as document:
            sizes = drawn_sizes(document)
            masks = {item.get("/SMask").objgen for item in document.objects if isinstance(item, pdf.Stream) and isinstance(item.get("/SMask"), pdf.Stream)}
            for item in document.objects:
                if not isinstance(item, pdf.Stream) or item.get("/Subtype") != "/Image" or item.objgen in masks:
                    continue
                child_process.check_cancelled()
                try:
                    made = smaller_picture(item, sizes.get(item.objgen), dpi, quality)
                except (pdf.PdfError, NotImplementedError, ValueError, OSError, TypeError, AttributeError, KeyError, SyntaxError):
                    continue  # A rare kind of picture stays as it is.
                if made:
                    item.write(made[0], filter=pdf.Name.DCTDecode)
                    item.Width, item.Height = made[1]
                    changed += 1
            document.remove_unreferenced_resources()
            target = Path(work.name) / "result.pdf"
            document.save(target, object_stream_mode=pdf.ObjectStreamMode.generate, compress_streams=True, recompress_flate=True, encryption=document.is_encrypted)
        before, after = Path(path).stat().st_size, target.stat().st_size
        if after > before * .97:
            log("Info: This file cannot be made much smaller")
            return 2
        log(f"Info: From {before / 1e6:.2f} MB to {after / 1e6:.2f} MB, with {changed} smaller pictures")
        keep = True
        return Compressed(work)
    except pdf.PdfError as error:
        raise ValueError(f"The PDF file could not be changed: {error}") from None
    finally:
        if not keep:
            work.cleanup()


# Office files

class Upload:
    """The body of a form with one file, read piece by piece."""

    def __init__(self, path, name, fields):
        self.boundary = uuid4().hex
        head = "".join(f'--{self.boundary}\r\nContent-Disposition: form-data; name="{field}"\r\n\r\n{value}\r\n' for field, value in fields.items())
        plain = re.sub(r"[^A-Za-z0-9._-]+", "_", name)[-100:]
        self.path = path
        self.head = (head + f'--{self.boundary}\r\nContent-Disposition: form-data; name="files"; filename="{plain}"\r\n'
                     "Content-Type: application/octet-stream\r\n\r\n").encode()
        self.end = f"\r\n--{self.boundary}--\r\n".encode()

    def __len__(self):
        return len(self.head) + Path(self.path).stat().st_size + len(self.end)

    def __iter__(self):
        yield self.head
        with Path(self.path).open("rb") as reader:
            while block := reader.read(256 * 1024):
                child_process.check_cancelled()
                yield block
        yield self.end


class ToPdf(FileOperation):
    def __init__(self, model, address, original):
        self.archive, self.address, self.original = bool(model.get("archive")), address, original

    def run(self, src, dst, name):
        (self.ask_service if self.address else self.ask_office)(src, dst)
        with Path(dst).open("rb") as reader:
            if not reader.read(1024).lstrip().startswith(b"%PDF"):
                raise ValueError("The conversion did not produce a PDF file")
        return Path(self.original).stem + ".pdf"

    def ask_service(self, src, dst):
        body = Upload(src, "file." + suffix(self.original), {"pdfa": "PDF/A-2b"} if self.archive else {})
        request = Request(self.address.rstrip("/") + "/forms/libreoffice/convert", body, {"Content-Type": f"multipart/form-data; boundary={body.boundary}", "Content-Length": str(len(body))})
        try:
            with outbound_guard.urlopen(request, timeout=600) as response, Path(dst).open("wb") as writer:
                outbound_guard.save(response, writer, folder=Path(dst).parent)
        except HTTPError as error:
            with error:
                answer = " ".join(error.read(500).decode("utf-8", "replace").split())
            raise ValueError(f"Gotenberg could not convert this file: {answer or error.code}") from None
        except OSError as error:
            raise ValueError(f"Gotenberg could not be reached: {outbound_guard.reason(error)}") from None

    def ask_office(self, src, dst):
        program = shutil.which("soffice") or shutil.which("libreoffice")
        if not program:
            raise ValueError("Enter the address of Gotenberg under Integrations → Gotenberg, or install LibreOffice on this worker")
        with tempfile.TemporaryDirectory(prefix=".office-", dir=Path(dst).parent) as work:
            work = Path(work).resolve()
            source = work / ("file." + suffix(self.original))
            with Path(src).open("rb") as reader, source.open("xb") as writer:
                file_clone.copy(reader, writer)
            kind = "pdf" + (':writer_pdf_Export:{"SelectPdfVersion":{"type":"long","value":"2"}}' if self.archive else "")
            # Its own profile, so that several can run at the same time and nobody's settings apply.
            pdf_ocr.run([program, f"-env:UserInstallation={(work / 'profile').as_uri()}", "--headless", "--norestore", "--convert-to", kind, "--outdir", work / "out", source],
                        timeout=1800, env={**os.environ, "HOME": str(work)})
            made = work / "out" / "file.pdf"
            if not made.is_file():
                raise ValueError("LibreOffice could not open this file")
            shutil.move(made, dst)


def convert(model, name, log):
    if suffix(name) not in OFFICE:
        log("Info: This is not an office document")
        return 2
    address = (plugin_settings.current(GOTENBERG).get("server_url") or "").strip()
    return ToPdf(model, address, name)


def evaluate(kind, model, path, name, variables, source_name=None, provenance=None, log=lambda message: None):
    """The operation that changes the file, or the number of the output to follow."""
    path = Path(path)
    if kind == MERGE:
        return merge(model, path, name, variables, provenance, log)
    if kind == COMPRESS:
        return compress(model, path, name, log)
    if kind == CONVERT:
        return convert(model, name, log)
    return split(model, path, name, variables, source_name, provenance, log)
