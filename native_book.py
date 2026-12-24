"""Book input, comic pages and Calibre conversions used by the shipped seed flows."""
import agent_workspace
import child_process
import ctypes
import ctypes.util
import io
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
import zlib
import xml.etree.ElementTree as ET
from contextlib import ExitStack, contextmanager
from pathlib import Path, PurePosixPath

from media_ops import INPUT_OPTIONS

BOOK_FILE="book.input"
EXTENSION="file.extension_is"
EBOOK="book.convert"
COMIC="comic.convert"
COMIC_INFO="comic.write_info"
EXTRACTOR="comic.extract"
SEVEN_ZIP="archive.seven_zip"
ZIP="archive.zip"
UNPACK="archive.unpack"
TYPES={SEVEN_ZIP:("7-Zip",1,1,2,"svg:7zip"), ZIP:("Zip",1,1,2,"fas fa-file-archive"), UNPACK:("Unpack",1,1,2,"fas fa-file-archive"), EXTRACTOR:("Comic Extractor",1,1,2,"fas fa-file-pdf"), COMIC_INFO:("Create Comic Info",1,2,2,"fas fa-user-secret"), BOOK_FILE:("Book File",0,1,0,"fas fa-file-image"), EXTENSION:("File Extension",1,2,3,"fas fa-file"),
       EBOOK:("eBook Converter",1,1,2,"fas fa-book"), COMIC:("Comic Converter",1,2,2,"fas fa-book")}
LEGACY_COMIC_TYPES = {kind.replace("comic.", "legacy.comic_"): kind
                      for kind in (COMIC, EXTRACTOR, COMIC_INFO)}
TYPES.update({legacy: TYPES[current] for legacy, current in LEGACY_COMIC_TYPES.items()})
EBOOK_FORMATS={"epub","mobi","pdf"}
COMIC_FORMATS={"cbz","cb7","cbr","pdf","gz","bz2"}
PDF_PAGE_EXT={".png",".jpeg",".jpe",".jpg",".webp"}
COMIC_STAT_PAGES = {".jpeg", ".jpg", ".jpe", ".jp2", ".png", ".bmp", ".tiff", ".webp", ".gif"}
EXTRACTED_COMIC_METADATA = object()


def validate(kind,model):
    kind = LEGACY_COMIC_TYPES.get(kind, kind)
    if kind == SEVEN_ZIP and set(model) <= {"destination_path","destination_file","compression_method","compression_level"}:
        level = model.get("compression_level",0)
        if (type(level) is int and 0 <= level <= 10 and
                model.get("compression_method","lzma2") in ("lzma2","lzma","ppmd","bzip2","deflate","copy") and
                all(model.get(k) is None or isinstance(model[k],str) for k in ("destination_path","destination_file"))):
            return
    if kind == ZIP and set(model) <= {"path","destination_path","destination_file","set_working_file"}:
        if (type(model.get("set_working_file",False)) is bool and
                all(model.get(k) is None or isinstance(model[k],str) for k in ("path","destination_path","destination_file"))):
            return
    if kind in (UNPACK, EXTRACTOR):
        fields = {"destination_path", "file"} if kind == UNPACK else {"destination_path"}
        if set(model) <= fields and all(value is None or isinstance(value, str) for value in model.values()):
            return
    if kind == COMIC_INFO:
        digits = model.get("issue_digits", 0)
        flags = {key: value for key, value in model.items() if key != "issue_digits"}
        if (type(digits) is int and 0 <= digits <= 255 and
                all(key in ("publisher", "rename_file") and type(value) is bool for key, value in flags.items())):
            return
    if kind==BOOK_FILE and not model:
        return
    if kind==EXTENSION and set(model)=={"extensions"}:
        extensions=model["extensions"]
        if isinstance(extensions,list) and extensions and all(isinstance(s,str) and re.fullmatch("[A-Za-z0-9]{1,16}",s) for s in extensions):
            return
    if kind==EBOOK and set(model)=={"format"} and model["format"] in EBOOK_FORMATS:
        return
    if kind==COMIC and isinstance(model.get("format"),str) and model["format"].upper() in ("CBZ","CB7","PDF"):
        defaults={"ensure_top_directory":False,"delete_non_page_images":False,"codec":"",
                  "quality":0,"max_width":0,"max_height":0}
        codec=model.get("codec","")
        quality=model.get("quality",0)
        if not isinstance(codec,str) or codec.lower() not in ("","jpeg","jpg","png","webp"):
            raise ValueError("Unsupported comic page codec")
        if type(quality) is not int or not 0<=quality<=100:
            raise ValueError("Comic page quality must be between 0 and 100")
        defaults.update(codec=codec,quality=quality)
        for axis in ("max_width","max_height"):
            limit=model.get(axis,0)
            if type(limit) is not int or not 0<=limit<=2147483647:
                raise ValueError("Expected a nonnegative maximum page dimension")
            defaults[axis]=limit
        if all(key=="format" or key in defaults and type(value) is type(defaults[key])
               and (key in ("ensure_top_directory","delete_non_page_images") or value==defaults[key]) for key,value in model.items()):
            return
    raise ValueError("Unsupported book conversion settings")


def checked(args, *, pdf_retry_output=None, **kwargs):
    options = dict(stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                   timeout=kwargs.pop("timeout", 86400), **kwargs)
    res = child_process.run(args, **options)
    if pdf_retry_output is not None and res.returncode == -signal.SIGSEGV:
        # QtWebEngine can crash during offscreen PDF rendering on macOS.
        pdf_retry_output.unlink(missing_ok=True)
        res = child_process.run(args, **options)
    if res.returncode:
        details = [stream.decode(errors="replace").strip()[-1800:]
                   for stream in (res.stdout, res.stderr) if stream]
        raise ValueError(f"Book conversion failed (exit {res.returncode}): " + "\n".join(details))
    return res.stdout


def calibre():
    explicit=os.environ.get("NOCTIFLUX_EBOOK_CONVERT")
    paths=([explicit] if explicit else
           [shutil.which("ebook-convert"),Path.home()/".local/share/noctiflux/tools/calibre.app/Contents/MacOS/ebook-convert",
            "/Applications/calibre.app/Contents/MacOS/ebook-convert"])
    for name in paths:
        if name and os.path.isfile(name) and os.access(name,os.X_OK):
            return str(name)
    raise ValueError("Install Calibre's ebook-convert or set NOCTIFLUX_EBOOK_CONVERT")


def ebook(src,dst,name,target):
    extension=Path(name).suffix.lower().lstrip(".")
    if extension not in EBOOK_FORMATS:
        raise ValueError("Supported eBook inputs are EPUB, MOBI and PDF")
    with tempfile.TemporaryDirectory(dir=Path(dst).parent) as tmp:
        tmp=Path(tmp)
        infile=tmp/("source."+extension)
        try:
            os.link(src,infile)
        except OSError:
            shutil.copyfile(src,infile)
        output=tmp/("book."+target)
        env={**os.environ, "CALIBRE_CONFIG_DIRECTORY":str(tmp/"config"),
             "CALIBRE_CACHE_DIRECTORY":str(tmp/"cache"), "QT_QPA_PLATFORM":"offscreen"}
        mac_pdf = target == "pdf" and sys.platform == "darwin"
        if mac_pdf:
            env.setdefault("QTWEBENGINE_CHROMIUM_FLAGS","--disable-gpu --disable-gpu-compositing --disable-features=SkiaGraphite")
        checked([calibre(),str(infile),str(output)],env=env, pdf_retry_output=output if mac_pdf else None)
        output.replace(dst)


def rar_integer(stream):
    value = 0
    for shift in range(0, 64, 7):
        octet = stream.read(1)
        if not octet:
            break
        value |= (octet[0] & 127) << shift
        if octet[0] < 128:
            return value
    raise ValueError("Invalid RAR5 header integer")


def rar5_file_parts(path):
    with path.open("rb") as source:
        if source.read(8) != bytes.fromhex("526172211a070100"):
            raise ValueError("Expected a RAR5 volume")
        while source.read(4):
            length = rar_integer(source)
            if length > 2**21:
                raise ValueError("Invalid RAR5 header length")
            header = io.BytesIO(source.read(length))
            kind = rar_integer(header)
            flags = rar_integer(header)
            if flags & 1:
                rar_integer(header)  # extra area size
            data_size = rar_integer(header) if flags & 2 else 0
            if kind == 5:
                break
            if kind == 4:
                raise ValueError("Encrypted RAR5 headers require a password")
            if kind == 2:
                attributes = rar_integer(header)
                unpacked_size = rar_integer(header)
                rar_integer(header)  # file attributes
                if attributes & 2:
                    header.read(4)  # modification time
                if attributes & 4:
                    header.read(4)  # data CRC
                compression = rar_integer(header)
                rar_integer(header)  # host OS
                name_size = rar_integer(header)
                if name_size > length:
                    raise ValueError("Invalid RAR5 member name length")
                name = header.read(name_size).decode("utf-8")
                yield name, bool(attributes & 1), bool(flags & 16), compression, source.tell(), data_size, unpacked_size, bool(flags & 8)
            source.seek(data_size, os.SEEK_CUR)


def later_rar5_volumes(path, split):
    volume = path
    index = 2
    while volume.is_file():
        yield volume
        volume = path.with_name(split[1] + str(index).zfill(len(split[2])) + split[3])
        index += 1


def later_rar5_names(path, split):
    pending = None
    for volume in later_rar5_volumes(path, split):
        for name, directory, continues, *_ in rar5_file_parts(volume):
            if pending is None:
                pending = (name, directory)
            if not continues:
                if not pending[1]:
                    yield pending[0]
                pending = None
    if pending is not None and not pending[1]:
        yield pending[0]


def stage_stored_continuation(path, target):
    split = re.fullmatch(r"(.*[.]part)([0-9]+)([.]rar)", path.name, re.IGNORECASE)
    with path.open("rb") as source:
        if not split or source.read(8) != bytes.fromhex("526172211a070100"):
            return
    expected = None
    with target.open("xb") as output:
        for volume in later_rar5_volumes(path, split):
            for name, directory, continues, compression, offset, length, size, continuation in rar5_file_parts(volume):
                if directory or not continuation or (compression >> 7) & 7:
                    return
                if expected is None:
                    expected = size
                with volume.open("rb") as source:
                    source.seek(offset)
                    remaining = min(length, expected - output.tell())
                    while remaining > 0:
                        chunk = source.read(min(remaining, 65536))
                        if not chunk:
                            return
                        output.write(chunk)
                        remaining -= len(chunk)
                if not continues:
                    return


def ends_rar_set(path):
    """Recognize the final end-of-archive header (RAR4 or RAR5)."""
    with path.open("rb") as stream:
        stream.seek(max(0, path.stat().st_size - 64))
        tail = stream.read()
    for start in range(len(tail) - 6):
        header = tail[start:]
        if header[2] == 0x7b:
            size = int.from_bytes(header[5:7], "little")
            if 7 <= size <= len(header) and zlib.crc32(header[2:size]) & 0xffff == int.from_bytes(header[:2], "little"):
                return not header[3] & 1
        if header[4:8] == bytes((3, 5, 4, 0)) and zlib.crc32(header[4:8]) == int.from_bytes(header[:4], "little"):
            return True
    return False


@contextmanager
def archive_reader(path, *, listing=False):
    """Use libarchive as a reader only. Archive paths never become disk paths."""
    name=ctypes.util.find_library("archive")
    if not name:
        raise ValueError("Reading CBR, CB7 and compressed comics requires libarchive")
    c=ctypes.CDLL(name)
    ptr=ctypes.c_void_p
    for fn,result,parameters in [
        ("archive_read_new",ptr,[]),("archive_read_support_filter_all",ctypes.c_int,[ptr]),
        ("archive_read_support_format_all",ctypes.c_int,[ptr]),("archive_read_support_format_raw",ctypes.c_int,[ptr]),
        ("archive_read_open_filenames",ctypes.c_int,[ptr,ctypes.POINTER(ctypes.c_char_p),ctypes.c_size_t]),
        ("archive_read_next_header",ctypes.c_int,[ptr,ctypes.POINTER(ptr)]),
        ("archive_entry_size",ctypes.c_int64,[ptr]),("archive_entry_size_is_set",ctypes.c_int,[ptr]),
        ("archive_entry_pathname",ctypes.c_char_p,[ptr]),("archive_entry_filetype",ctypes.c_uint,[ptr]),
        ("archive_entry_hardlink",ctypes.c_char_p,[ptr]),("archive_read_data",ctypes.c_ssize_t,[ptr,ptr,ctypes.c_size_t]),
        ("archive_error_string",ctypes.c_char_p,[ptr]),("archive_read_free",ctypes.c_int,[ptr])]:
        method=getattr(c,fn);method.restype=result;method.argtypes=parameters
    reader=c.archive_read_new()
    if not reader:
        raise MemoryError("Could not allocate comic archive reader")
    try:
        c.archive_read_support_filter_all(reader)
        c.archive_read_support_format_all(reader)
        with Path(path).open("rb") as source:
            magic=source.read(3)
        if magic[:2]==b"\x1f\x8b" or magic==b"BZh":
            c.archive_read_support_format_raw(reader)
        path = Path(path)
        volumes = [os.fsencode(path)]
        split = re.fullmatch(r"(.*[.]part)([0-9]+)([.]rar)", path.name, re.IGNORECASE)
        if split and magic == b"Rar" and (listing or split[2].lstrip("0") == "1"):
            index = 2
            while True:
                member = path.with_name(split[1] + str(index).zfill(len(split[2])) + split[3])
                if not member.is_file():
                    break
                volumes.append(os.fsencode(member))
                index += 1
        elif magic == b"Rar" and path.suffix.lower() == ".rar":
            index = 0
            while index < 900:
                suffix = f".{chr(ord('r') + index // 100)}{index % 100:02d}"
                member = path.with_suffix(suffix)
                if not member.is_file():
                    break
                volumes.append(os.fsencode(member))
                index += 1
        filenames = (ctypes.c_char_p * (len(volumes) + 1))(*volumes, None)
        if c.archive_read_open_filenames(reader, filenames, 65536)<0:
            raise ValueError("Cannot open comic archive: "+(c.archive_error_string(reader) or b"unknown").decode(errors="replace"))
        yield c,reader
    finally:
        c.archive_read_free(reader)


def asset_name(raw):
    path=PurePosixPath(raw.replace("\\","/"))
    if path.is_absolute() or ".." in path.parts or not path.parts or re.match("^[A-Za-z]:",str(path)):
        raise ValueError("Comic contains an unsafe archive path")
    return path.as_posix()


def archive_member_names(path):
    path = Path(path)
    sources = [path]
    split = re.fullmatch(r"(.*[.]part)([0-9]+)([.]rar)", path.name, re.IGNORECASE)
    if split and split[2].lstrip("0") != "1":
        with path.open("rb") as stream:
            rar5 = stream.read(8) == bytes.fromhex("526172211a070100")
        if rar5:
            yield from later_rar5_names(path, split)
            return
        if ends_rar_set(path):
            second = path.with_name(split[1] + "2".zfill(len(split[2])) + split[3])
            if second.is_file():
                sources.append(second)
    for source in sources:
        with archive_reader(source, listing=True) as (lib, reader):
            entry = ctypes.c_void_p()
            while True:
                status = lib.archive_read_next_header(reader, ctypes.byref(entry))
                if status == 1:
                    break
                if status < 0:
                    raise ValueError("Could not read archive header")
                if not stat.S_ISDIR(lib.archive_entry_filetype(entry)):
                    yield os.fsdecode(lib.archive_entry_pathname(entry))


def record_comic_statistics(path, name, record):
    extension = Path(name).suffix[1:].upper()
    if not extension or not Path(path).is_file():
        return
    if extension != "PDF":
        try:
            pages = sum(PurePosixPath(entry).suffix.lower() in COMIC_STAT_PAGES
                        for entry in archive_member_names(path))
        except (OSError, ValueError):
            pages = 0
        if pages:
            record("record-average", "COMIC_PAGES", pages)
    record("record-running-total", "COMIC_FORMAT", extension)


def unpack_limits():
    """Largest unpacked size (bytes) and member count one archive may reach."""
    return (int(os.environ.get("NOCTIFLUX_UNPACK_MAX_GB", "200")) * 2**30,
            int(os.environ.get("NOCTIFLUX_UNPACK_MAX_FILES", "100000")))


def member_name(raw, *, exact=False):
    """The text of an archive member's name. ``exact`` keeps bytes that are not UTF-8 for a file system."""
    if raw is None:
        raise ValueError("An archive member has no readable name")
    if exact:
        return os.fsdecode(raw)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        # Older ZIP programs stored names in the DOS character set.
        return raw.decode("cp437")


def unpack_comic(source,temp,*,archive_files=False, report_incomplete=False):
    assets=[]
    seen=set()
    most_bytes, most_members = unpack_limits()
    written = 0
    with archive_reader(source) as (lib,archive):
        entry=ctypes.c_void_p()
        buffer=ctypes.create_string_buffer(65536)
        while True:
            status=lib.archive_read_next_header(archive,ctypes.byref(entry))
            if status==1:
                break
            if status<0:
                raise ValueError("Could not read comic archive header")
            if archive_files and stat.S_ISDIR(lib.archive_entry_filetype(entry)):
                directory = os.fsdecode(lib.archive_entry_pathname(entry))
                if PurePosixPath(directory).parts:
                    assets.append((asset_name(directory),None))
                continue
            if not stat.S_ISREG(lib.archive_entry_filetype(entry)) or lib.archive_entry_hardlink(entry):
                continue
            name=asset_name(member_name(lib.archive_entry_pathname(entry), exact=archive_files))
            if name in seen:
                raise ValueError("Comic has duplicate member names")
            seen.add(name)
            if len(seen) > most_members:
                raise ValueError(f"Archive holds more than {most_members} files")
            path=temp/str(len(assets))
            expected = lib.archive_entry_size(entry) if lib.archive_entry_size_is_set(entry) else None
            with path.open("xb") as out:
                while True:
                    count=lib.archive_read_data(archive,buffer,len(buffer))
                    if count<0:
                        raise ValueError("Cannot decode comic archive member")
                    if not count:
                        break
                    written += count
                    if written > most_bytes:
                        raise ValueError(f"Archive unpacks to more than {most_bytes // 2**30} GB")
                    if written % (256 * 2**20) < count and shutil.disk_usage(temp).free < 2**30:
                        raise ValueError("Not enough free space to unpack the archive")
                    out.write(buffer.raw[:count])
                if expected is not None and out.tell() != expected:
                    if report_incomplete:
                        assets.append((name, False))
                        return assets
                    raise ValueError("Incomplete archive member: " + name)
            if not archive_files and name=="data":
                with path.open("rb") as f: signature=f.read(16)
                if signature.startswith(b"\x89PNG"):name="page-0001.png"
                elif signature.startswith(b"\xff\xd8\xff"):name="page-0001.jpg"
            assets.append((name,path))
    return assets


def sort_key(name):
    return [(0,int(part)) if part.isdigit() else (1,part.casefold()) for part in re.split(r"(\d+)",name)]


def pdf_from_pages(pages,destination,temp,magick=None):
    if magick:
        try:
            checked([magick, *(str(path) for _,path in pages), str(destination)])
        except ValueError as error:
            reason = str(error).casefold()
            if "security policy" not in reason or "pdf" not in reason:
                raise
        else:
            return
    # Keep native PDF assembly available on installations whose ImageMagick
    # policy disables the PDF coder.
    offsets=[0]
    with destination.open("wb") as out:
        out.write(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        def begin():
            offsets.append(out.tell())
            out.write(f"{len(offsets)-1} 0 obj\n".encode())
        def end():
            out.write(b"\nendobj\n")
        begin();out.write(b"<< /Type /Catalog /Pages 2 0 R >>");end()
        ids=" ".join(f"{3+i*3} 0 R" for i in range(len(pages)))
        begin();out.write(f"<< /Type /Pages /Count {len(pages)} /Kids [{ids}] >>".encode());end()
        for index,(_,page) in enumerate(pages):
            ppm=temp/"page.ppm"
            checked(["ffmpeg","-v","error","-y",*INPUT_OPTIONS,"-i",str(page),"-frames:v","1",
                     "-pix_fmt","rgb24","-c:v","ppm","-f","image2pipe",str(ppm)])
            compressed=temp/"page.z"
            with ppm.open("rb") as pixels, compressed.open("wb") as data:
                if pixels.readline().strip()!=b"P6":
                    raise ValueError("Could not decode comic page")
                w,h=map(int,pixels.readline().split())
                if pixels.readline().strip()!=b"255":
                    raise ValueError("Unsupported comic page color depth")
                compressor=zlib.compressobj()
                for chunk in iter(lambda:pixels.read(65536),b""):
                    data.write(compressor.compress(chunk))
                data.write(compressor.flush())
            image_id=4+index*3
            begin()
            out.write(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {w} {h}] /Resources << /XObject << /Pg {image_id} 0 R >> >> /Contents {image_id+1} 0 R >>".encode())
            end()
            begin()
            out.write(f"<< /Type /XObject /Subtype /Image /Width {w} /Height {h} /ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /FlateDecode /Length {compressed.stat().st_size} >>\nstream\n".encode())
            with compressed.open("rb") as img:
                shutil.copyfileobj(img,out)
            out.write(b"\nendstream");end()
            contents=f"q {w} 0 0 {h} 0 0 cm /Pg Do Q".encode()
            begin();out.write(f"<< /Length {len(contents)} >>\nstream\n".encode()+contents+b"\nendstream");end()
        xref=out.tell()
        out.write(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode())
        for offset in offsets[1:]:out.write(f"{offset:010d} 00000 n \n".encode())
        out.write(f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())


def comic_image_tools(variables):
    from native_variables import lookup
    tools = []
    for key in ("convert", "identify"):
        value = lookup(variables,key)
        if isinstance(value,str) and value:
            command = shutil.which(value)
        else:
            command = (shutil.which("magick") if key=="convert" else None) or shutil.which(key)
        if not command:
            return None
        try:
            version = child_process.run([command,"--version"],stdin=subprocess.DEVNULL,
                                     capture_output=True,timeout=4)
        except (OSError,subprocess.TimeoutExpired):
            return None
        if version.returncode:
            return None
        tools.append(command)
    return tuple(tools)


def pdf_page_assets(source, staging, image_tools=None):
    from native_convert import imagemagick

    identify = None
    if image_tools:
        convert, identify_tool = image_tools
        identify = [identify_tool]
    elif convert := imagemagick():
        if Path(convert).stem.casefold() == "magick":
            identify = [convert, "identify"]
        elif identify_tool := shutil.which("identify"):
            identify = [identify_tool]

    if identify:
        env = None
        bundled_bin = Path.home() / ".local/share/noctiflux/tools/ghostscript/bin"
        ghostscript = shutil.which("gs")
        if not ghostscript and (ghostscript := shutil.which(str(bundled_bin / "gs"))):
            env = {**os.environ, "PATH": str(bundled_bin) + os.pathsep + os.environ.get("PATH", os.defpath)}
        try:
            page_count = checked([*identify, str(source)], env=env).count(b"\n")
        except ValueError as error:
            message = str(error).casefold()
            unavailable = ("pdf" in message and ("security policy" in message or "no decode delegate" in message)
                           or "gs: command not found" in message or "gs: not found" in message
                           or "can't find initialization file gs_init.ps" in message)
            if not unavailable:
                return []
        else:
            if not image_tools and page_count == 1 and ghostscript:
                # Some ImageMagick builds report a single image from the Ghostscript PNG stream.
                pdf = str(source.resolve())
                try:
                    info = checked([ghostscript, "-q", "-dSAFER", "-dNODISPLAY", "-dBATCH",
                                    "-dDumpMediaSizes=false", "-dDumpFontsNeeded=false",
                                    f"--permit-file-read={pdf}", f"-sFile={pdf}", "pdf_info.ps"], env=env)
                except ValueError:
                    info = b""
                if count := re.search(rb" has ([0-9]+) pages?\r?$", info, re.MULTILINE):
                    page_count = int(count[1])
            assets = []
            for index in range(page_count):
                page = staging / f"output-{index:04d}.png"
                try:
                    checked([convert, "-density", "300", f"{source}[{index}]", "-quality", "100", str(page)], env=env)
                except ValueError:
                    # The nodes publish the rendered set only after every page succeeds.
                    return []
                if not page.is_file():
                    return []
                assets.append((page.name, page))
            return assets

    renderer = shutil.which("pdftoppm")
    if not renderer:
        raise ValueError("PDF extraction requires ImageMagick with Ghostscript or Poppler pdftoppm")
    checked([renderer, "-r", "72", "-png", str(source), str(staging / "page")])
    return [(page.name, page) for page in sorted(staging.glob("page-*.png"))]


def comic_dimensions(width,height,max_width,max_height):
    if not max_width and not max_height:
        return width,height
    scale = max(1,width/max_width if max_width else 0,height/max_height if max_height else 0)
    return round(width/scale),round(height/scale)


def comic(src,dst,name,target,*,flatten=False,delete_non_pages=False,max_width=0,max_height=0,
          codec="",quality=0,log=None,image_tools=None):
    extension=Path(name).suffix.lower().lstrip(".")
    if extension not in COMIC_FORMATS:
        raise ValueError("Supported comic inputs are CBZ, CBR, CB7, PDF, GZ and BZ2")
    with tempfile.TemporaryDirectory(dir=dst.parent) as tmp:
        temp=Path(tmp)
        if extension=="pdf":
            assets=pdf_page_assets(src,temp,image_tools)
        else:
            assets=unpack_comic(src,temp)
        if delete_non_pages:
            names=[name for name,_ in assets if PurePosixPath(name).suffix.lower() in COMIC_STAT_PAGES]
            non_pages={name for name in names if not re.search(r"\d{2,}$",PurePosixPath(name).stem)}
            if len(non_pages)*10 < len(names):
                assets=[entry for entry in assets if entry[0] not in non_pages]
        if flatten:
            root = {name:path for name,path in assets if len(PurePosixPath(name).parts)==1}
            # The reference copies direct children into the root before removing their folders.
            for name,path in assets:
                member = PurePosixPath(name)
                if len(member.parts)==2:
                    root[member.name] = path
            assets = list(root.items())
        traits = []
        if codec:
            from native_convert import image_helper, image_info, imagemagick
            dotnet, helper = image_helper()
            use_image_sharp = helper.is_file() and Path(dotnet).is_file()
            tool = None if use_image_sharp else imagemagick()
            if not (use_image_sharp or tool or image_tools):
                raise ValueError("Comic page conversion requires ImageSharp or ImageMagick")
            suffix = "jpg" if codec.lower() in ("jpeg", "jpg") else codec.lower()
            if suffix in ("jpg","webp"):
                traits = ["1 Page" if len(assets)==1 else f"{len(assets)} Pages",
                          "JPEG" if suffix=="jpg" else "WebP"]
            converted={}
            discarded=set()
            for item,path in assets:
                member = PurePosixPath(item)
                extension = member.suffix.lower()
                if extension==".pdf":
                    discarded.add(item)
                    continue
                if extension not in COMIC_STAT_PAGES:
                    continue
                output_page=temp/f"converted-{len(converted)}.{suffix}"
                target_name=str(member.with_suffix("."+suffix))
                try:
                    if image_tools:
                        convert,identify = image_tools
                        try:
                            dimensions = checked([identify,"-format","%w %h",str(path)]).split()
                            width,height = map(int,dimensions)
                            width,height = comic_dimensions(width,height,max_width,max_height)
                            args = [convert,str(path),"-resize",f"{width}x{height}!"]
                            if suffix in ("jpg","webp"):
                                args += ["-quality",str(quality)]
                            checked([*args,str(output_page)])
                            if not output_page.is_file():
                                raise ValueError("The encoder produced no page")
                        except InterruptedError:
                            raise
                        except (OSError,ValueError,subprocess.SubprocessError):
                            output_page.unlink(missing_ok=True)
                            if not use_image_sharp and not tool:
                                raise
                        else:
                            converted[item]=(target_name,output_page)
                            continue
                    size = None
                    if max_width or max_height:
                        info=image_info(path)
                        width,height = info["width"],info["height"]
                        target_size = comic_dimensions(width,height,max_width,max_height)
                        if target_size != (width,height):
                            size = target_size
                    if use_image_sharp:
                        if suffix=="jpg" and quality==0:
                            raise ValueError("JPEG quality must be from 1 to 100")
                        args=[dotnet,str(helper),str(path),str(output_page),str(quality),suffix]
                        if size:
                            args.append(f"resize:{size[0]}:{size[1]}")
                        checked(args)
                    else:
                        args=[tool,str(path)]
                        if size:
                            args.extend(["-resize",f"{size[0]}x{size[1]}!"])
                        checked([*args,"-quality",str(quality),str(output_page)])
                    if not output_page.is_file():
                        raise ValueError("The encoder produced no page")
                except InterruptedError:
                    raise
                except (OSError,ValueError,subprocess.SubprocessError) as error:
                    if log:
                        log(f"Error: Failed to convert image: {target_name}. {error}")
                    break
                converted[item]=(target_name,output_page)
            assets=[converted.get(item,(item,path)) for item,path in assets if item not in discarded]
        if target!="pdf" and len({item for item,path in assets})!=len(assets):
            raise ValueError("Comic conversion would create duplicate member names")
        output=temp/("comic."+target)
        if target=="pdf":
            from native_convert import imagemagick
            pages = [(PurePosixPath(item).name,path) for item,path in assets
                     if PurePosixPath(item).suffix.lower() in PDF_PAGE_EXT]
            pages.sort(key=lambda pair:(pair[0].casefold(),pair[0].swapcase()))
            if not pages:
                raise ValueError("Comic contains no supported page images")
            pdf_from_pages(pages,output,temp,image_tools[0] if image_tools else imagemagick())
        else:
            listing=temp/"members.zip" if target=="cb7" else output
            with zipfile.ZipFile(listing,"w",zipfile.ZIP_STORED if target=="cb7" else zipfile.ZIP_DEFLATED) as archive:
                for item,path in sorted(assets,key=lambda a:sort_key(a[0])):
                    archive.write(path,item)
            if target=="cb7":
                writer=shutil.which("bsdtar")
                if not writer:
                    raise ValueError("CB7 output requires bsdtar with 7-Zip support")
                checked([writer,"--format","7zip","-cf",str(output),"@"+str(listing)])
        output.replace(dst)
        return traits

def extract_comic(source, name, destination, *, archive_files=False, image_tools=None):
    from native_files import descend, directory_fd, mapping, publish
    from native_media import NativeMediaFailure

    if not destination.strip():
        raise NativeMediaFailure("No destination specified")
    root, prefix = mapping(destination.replace(chr(92), "/"))
    extension = Path(name).suffix.lower().lstrip(".")
    if not archive_files and extension not in COMIC_FORMATS:
        raise ValueError("Unsupported comic format for extraction")
    with agent_workspace.scratch(source) as directory, ExitStack() as stack:
        base = stack.enter_context(directory_fd(root))
        target = descend(base, prefix, stack, create=True)[-1]
        staging = Path(directory)
        if not archive_files and extension == "pdf":
            assets = pdf_page_assets(source, staging, image_tools)
        else:
            assets = unpack_comic(source, staging, archive_files=archive_files)
        files = {PurePosixPath(member) for member,path in assets if path is not None}
        for member,path in assets:
            entry = PurePosixPath(member)
            if (path is None and entry in files) or any(parent in files for parent in entry.parents):
                raise ValueError(f"Archive uses a file as a directory: {member}")
        for member, path in assets:
            if path is None:
                continue
            parts = PurePosixPath(asset_name(member)).parts
            with ExitStack() as folders, path.open("rb") as reader:
                parent = descend(target, parts[:-1], folders, create=True)[-1]
                publish(reader, parent, parts[-1], overwrite=True)
        if not archive_files:
            pages = 0
            for _, _, files, folder in os.fwalk(".", dir_fd=target, follow_symlinks=False):
                for filename in files:
                    if (Path(filename).suffix in COMIC_STAT_PAGES and
                            stat.S_ISREG(os.stat(filename, dir_fd=folder, follow_symlinks=False).st_mode)):
                        pages += 1
            return {"Format": extension.upper(), "Pages": pages}


def comic_has_info(source):
    try:
        with zipfile.ZipFile(source) as archive:
            return any(name.lower() == "comicinfo.xml" for name in archive.namelist())
    except zipfile.BadZipFile as error:
        raise ValueError("End of Central Directory record could not be found.") from error


def write_comic_info(src, dst, xml, archived_at=None):
    if hasattr(src, "read"):
        src.seek(0)
        with Path(dst).open("wb") as target:
            shutil.copyfileobj(src, target, length=1024 * 1024)
    else:
        shutil.copyfile(src, dst)
    if xml is not None:
        with zipfile.ZipFile(dst, "a", zipfile.ZIP_DEFLATED) as archive:
            entry = zipfile.ZipInfo("comicinfo.xml", archived_at) if archived_at else "comicinfo.xml"
            archive.writestr(entry, xml, compress_type=zipfile.ZIP_DEFLATED)


def comic_info_plan(path, source_name, name, model, log=None):
    xml, filename = comic_metadata(source_name, model.get("issue_digits", 0),
                                   publisher=model.get("publisher", False), log=log)
    present = comic_has_info(path)
    rename = model.get("rename_file", False)
    if present and not rename:
        if log:
            log("Info: comicinfo.xml already present")
        return 2, None, name
    if rename and not filename and log:
        log("Warning: No issue number found, cannot rename")
    output = Path(filename).stem + Path(name).suffix if rename and filename else name
    return 1, None if present else xml, output


def comic_issue(text):
    separators = " #(.-[_"
    for match in re.finditer(r"\b[0-9]{1,3}\b", text):
        start = match.start()
        before = text[start-1:start]
        if before == "-":
            if start > 1 and text[start-2] not in separators:
                continue
            number, start = -int(match[0]), start-1
        elif start == 0 or before in separators:
            number = int(match[0])
            if before == "#":
                start -= 1
        else:
            continue
        return number, (text[:start] + text[match.end():]).strip()
    return None, text


def comic_metadata(source_name, issue_digits=0, *, publisher=False, log=None):
    path = PurePosixPath(str(source_name).replace(chr(92), "/"))
    folder = path.parent
    if folder.name.lower() in ("annuals", "specials"):
        folder = folder.parent
    series = folder.name
    series = series or path.stem.split(" - ", 1)[0]
    volume = year[0][1:-1] if (year := re.search(r"\((?:19|20)[0-9]{2}\)", series)) else None
    tags = re.findall(r"\[(.*?)\]", path.name)
    title = re.sub(r"\[(.*?)\]", "", path.name).strip().rsplit(".", 1)[0]
    count = None
    if total := re.search(r"\(of\s+#?([0-9]+)\)", title):
        count = int(total[1])
        title = title.replace(total[0], "").strip()
    if explicit := re.search(r"\bv(?:olume|ol)?\s*([0-9]+)\b", title, re.I):
        volume = "Volume " + str(int(explicit[1]))
        title = title.replace(explicit[0], "").strip()

    number, title = comic_issue(title)
    years = r"\b(?:\((?:19|20)[0-9]{2}\)|(?:19|20)[0-9]{2})\b"
    if number is not None:
        title = re.sub(years, "", title).strip()
    elif annual := re.search(r"\bAnnual\s*(?:['#]?\s*-?\s*)?([0-9]{2}|[0-9]{4})\b", title):
        number = int(annual[1])
        if len(annual[1]) == 2:
            number += 2000 if number < 40 else 1900
        volume = "Annual"
        title = title.replace(annual[0], "").strip()
    elif dated := list(re.finditer(years, title)):
        annual = dated[-1]
        year = annual[0].strip("()")
        if year not in series:
            number, volume = int(year), "Annual"
            title = (title[:annual.start()] + title[annual.end():]).strip().replace("()", "")

    title = re.sub(r"\((-?[0-9]+)\)", r"\1", title).strip()
    parts = re.sub(r"\s*\([^)]*\)\s*", " ", title).strip().split(" - ")
    if series.lower() in ("other", "misc", "miscellaneous", "assorted"):
        series = parts[0].strip()
    title = parts[-1] if len(parts) > 1 else None

    if log:
        log("Info: Got ComicInfo from filename")
        for label, value in (("Series", series), ("Issue", number), ("Volume", volume), ("Title", title)):
            if value is not None and str(value).strip():
                log(f"Info: {label}: {value}")

    # The archive serializer uses these fields in order and omits unset values.
    fields = {"Title": title, "Series": series, "Number": number, "Count": count,
              "Volume": volume, "Publisher": (folder.parent.name or None) if publisher else None,
              "Tags": ",".join(tags) if tags else None}
    root = ET.Element("ComicInfo", xmlns="http://www.w3.org/2001/XMLSchema")
    for key, value in fields.items():
        if value is not None:
            ET.SubElement(root, key).text = str(value)
    ET.indent(root, space="  ")
    xml = ('<?xml version="1.0" encoding="utf-8"?>\n' +
           ET.tostring(root, encoding="unicode", short_empty_elements=False)).encode("utf-8-sig")

    if not series.strip() or (number is None and volume and not volume.startswith("Volume")):
        return xml, None
    if number is None:
        issue = volume
    elif issue_digits > 0 and volume == "Annual":
        issue = f"Annual {number}"
    elif issue_digits > 0 and number > 1960:
        issue = str(number)
    else:
        issue = "#" + str(number).zfill(issue_digits)
        if count:
            issue += f" (of {count})"
    filename = " - ".join(part for part in (series, issue, title) if part and part.strip())
    if tags:
        filename += " " + " ".join(f"({tag})" for tag in tags)
    return xml, filename + path.suffix

def archive_destination(model, variables, provenance):
    from native_variables import expand
    destination = expand(model.get("destination_path") or "",variables)
    if destination:
        return destination
    if provenance and provenance.get("root"):
        return provenance["root"]
    # Watched jobs retain their original full and library-relative paths even
    # when the flow did not request a full filesystem provenance record.
    relative = PurePosixPath(str(variables.get("file.original.relative_name") or "").replace(chr(92),"/"))
    source = PurePosixPath(str(variables.get("file.original.path") or "").replace(chr(92),"/"))
    if (relative.parts and not relative.is_absolute() and ".." not in relative.parts
            and source.is_absolute() and source.parts[-len(relative.parts):] == relative.parts):
        return str(source.parents[len(relative.parts)-1])
    raise ValueError("Archive destination requires a library root or a destination folder")


try:
    from zlib_ng import zlib_ng as _zip_compression
except ImportError:
    _zip_compression = None


class _BasicZipFile(zipfile.ZipFile):
    def _open_to_write(self, zinfo, force_zip64=False):
        # Replace only this entry's encoder. Other ZIP writers keep their normal settings.
        compressor = None
        if _zip_compression and zinfo.compress_type == zipfile.ZIP_DEFLATED:
            compressor = _zip_compression.compressobj(9, _zip_compression.DEFLATED, -15)
        entry = super()._open_to_write(zinfo, force_zip64)
        if compressor is not None:
            entry._compressor = compressor
        return entry


class _BasicZipEntry(zipfile.ZipInfo):
    def _encodeFilenameFlags(self):
        name, flags = super()._encodeFilenameFlags()
        return name, flags | 2


def create_zip(path, name, model, variables, provenance, working_output=None, *, original_metadata=None):
    from native_files import PUBLISHED_WORKING, checked_file, descend, directory_fd, leaf, mapping, publish, signature
    from native_variables import expand
    from path_filters import move_directory
    selected = expand(model.get("path") or "",variables).replace(chr(92),"/")
    original = PurePosixPath(str(variables.get("file.original.path") or "").replace(chr(92),"/"))
    destination = expand(model.get("destination_path") or "",variables)
    if not destination:
        destination = str(original.parent) if original.is_absolute() else archive_destination(model,variables,provenance)
    root, folders = mapping(destination)
    current = not selected or selected in (str(path),variables.get("file.path"))
    item = Path(name if current else selected).name
    filename = expand(model.get("destination_file") or "",variables) or ((original.name or Path(name).name)+".zip")
    if not leaf(filename) or not leaf(item):
        raise ValueError("Invalid ZIP filename")
    archive_path = root.joinpath(*folders,filename)
    if current and str(archive_path) in (str(path),variables.get("file.original.path")):
        raise ValueError("ZIP destination overlaps its input")
    with agent_workspace.scratch(path) as tmp, ExitStack() as stack:
        output = Path(working_output) if working_output is not None else Path(tmp)/"output.zip"
        with _BasicZipFile(output,"w",zipfile.ZIP_DEFLATED) as archive:
            def add_file(reader, member, metadata=None):
                source = os.fstat(reader.fileno())
                modified, mode = metadata or (source.st_mtime_ns, source.st_mode)
                seconds = (modified if modified is not None else source.st_mtime_ns) // 1_000_000_000
                date = time.localtime(seconds)[:6]
                if not 1980 <= date[0] <= 2107:
                    date = (1980,1,1,0,0,0)
                info = _BasicZipEntry(member, date)
                info.external_attr = (mode if mode is not None else source.st_mode) << 16
                info.file_size = source.st_size
                # Python 3.12 exposes the same per-entry setting as a private slot.
                info._compresslevel = 9
                info.compress_type = archive.compression if source.st_size else zipfile.ZIP_STORED
                with archive.open(info,"w") as entry:
                    shutil.copyfileobj(reader,entry)
                    if signature(os.fstat(reader.fileno())) != signature(source):
                        raise ValueError("ZIP input changed during compression")
            def add_folder(fd, prefix):
                subfolders = []
                for child in os.listdir(fd):
                    if move_directory(child):
                        continue
                    entry = os.stat(child,dir_fd=fd,follow_symlinks=False)
                    if stat.S_ISDIR(entry.st_mode):
                        subfolders.append((child,entry))
                    elif stat.S_ISREG(entry.st_mode):
                        with checked_file(fd,child,signature(entry)) as reader:
                            add_file(reader,prefix+child)
                for child, entry in subfolders:
                    with ExitStack() as nested:
                        folder = descend(fd,(child,),nested)[-1]
                        if not os.path.samestat(entry,os.fstat(folder)):
                            raise ValueError("ZIP input directory changed during compression")
                        add_folder(folder,prefix+child+"/")
            if current:
                published = variables.get(PUBLISHED_WORKING)
                if published and published[0] == Path(path):
                    published_root,published_parts = mapping(published[1])
                    if archive_path == published_root.joinpath(*published_parts):
                        raise ValueError("ZIP destination overlaps its input")
                    base = stack.enter_context(directory_fd(published_root))
                    parent = descend(base,published_parts[:-1],stack)[-1]
                    with checked_file(parent,published_parts[-1],published[2]) as reader:
                        add_file(reader,item)
                else:
                    with Path(path).open("rb") as reader:
                        add_file(reader,item,original_metadata)
            else:
                base,parts = mapping(selected)
                if archive_path.is_relative_to(base.joinpath(*parts)):
                    raise ValueError("ZIP destination overlaps its input")
                fd = stack.enter_context(directory_fd(base))
                parent = descend(fd,parts[:-1],stack)[-1]
                if not parts or stat.S_ISDIR(os.stat(parts[-1],dir_fd=parent,follow_symlinks=False).st_mode):
                    add_folder(descend(parent,parts[-1:],stack)[-1],"")
                else:
                    with checked_file(parent,parts[-1]) as reader:
                        add_file(reader,item)
        target = descend(stack.enter_context(directory_fd(root)),folders,stack,create=True)[-1]
        with output.open("rb") as reader:
            published = publish(reader,target,filename,overwrite=True)
    return str(Path(destination)/filename), published

def create_seven_zip(path, name, model, variables, provenance):
    from native_files import descend, directory_fd, leaf, mapping, publish
    from native_variables import expand
    destination = archive_destination(model,variables,provenance)
    root, folders = mapping(destination)
    filename = expand(model.get("destination_file") or "",variables) or (Path(name).stem+".7z")
    if not leaf(filename) or not leaf(name):
        raise ValueError("Invalid 7-Zip filename")
    archive_path=root.joinpath(*folders,filename)
    if str(archive_path) in (str(path),variables.get("file.original.path")):
        raise ValueError("7-Zip destination overlaps its input")
    writer = shutil.which("bsdtar")
    if not writer:
        raise ValueError("7-Zip creation requires bsdtar with 7-Zip support")
    method = model.get("compression_method","lzma2")
    level = model.get("compression_level",0)
    codec = "copy" if level==1 else "lzma1" if method=="lzma" else method
    options = "7zip:compression="+codec
    if level>1:
        options += ",7zip:compression-level="+str(level-1)
    with agent_workspace.scratch(path) as tmp, ExitStack() as stack:
        staging=Path(tmp)/"input"
        staging.mkdir()
        shutil.copyfile(path,staging/name)
        output=Path(tmp)/"archive.7z"
        checked([writer,"--format","7zip","--options",options,"-cf",str(output),"--","./"+name],cwd=staging)
        target=descend(stack.enter_context(directory_fd(root)),folders,stack,create=True)[-1]
        with output.open("rb") as reader:
            publish(reader,target,filename,overwrite=True)

if __name__ == "__main__":
    import json
    if len(sys.argv) == 4 and sys.argv[1] == "stage-continuation":
        stage_stored_continuation(Path(sys.argv[2]), Path(sys.argv[3]))
        raise SystemExit(0)
    if len(sys.argv) == 4 and sys.argv[1] == "stage-files":
        for member, file in unpack_comic(Path(sys.argv[2]), Path(sys.argv[3]), archive_files=True, report_incomplete=True):
            if file is not None:
                print(json.dumps([member, file.name if file else None]))
        raise SystemExit(0)
    if len(sys.argv) != 3 or sys.argv[1] != "list-files":
        raise SystemExit("Expected list-files and an archive path")
    for member in archive_member_names(sys.argv[2]):
        print(json.dumps(member))
