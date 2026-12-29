"""Blueprint elements for photos: remove private details, read camera and place, and pack them as JPEG XL."""
from contextlib import contextmanager
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

import child_process
from native_files import FileOperation

REMOVE, READ = "image.remove_details", "image.read_details"
PACK, UNPACK = "image.to_jpeg_xl", "image.from_jpeg_xl"
DEVELOP = "image.develop_raw"
TYPES = {
    REMOVE: ("Remove Photo Details", 1, 2, 2, "fas fa-user-secret"),
    READ: ("Read Photo Details", 1, 2, 2, "fas fa-map-marker-alt"),
    PACK: ("Convert to JPEG XL", 1, 2, 2, "fas fa-compress-alt"),
    UNPACK: ("Convert From JPEG XL", 1, 2, 2, "fas fa-expand-alt"),
    DEVELOP: ("Develop RAW Photo", 1, 2, 2, "fas fa-camera-retro"),
}
LOCATION, PEOPLE, EVERYTHING = "location", "location_and_people", "everything"
TIMEOUT = 600
LARGEST_DETAILS = 64 * 1024 * 1024
# Where cameras, phones and photo programs write down a place. Without a group a tag is removed everywhere.
PLACES = ("GPS:all", "GPSPosition", "GPSCoordinates", "GPSLatitude", "GPSLongitude", "GPSAltitude", "GPSDateTime", "GPSDateStamp",
          "GPSTimeStamp", "LocationInformation", "Location", "LocationName", "LocationShown", "LocationCreated", "City", "State",
          "Province-State", "Country", "CountryCode", "Country-PrimaryLocationName", "Country-PrimaryLocationCode", "Sub-location",
          "ContentLocationName", "ContentLocationCode", "Landmark")
PERSONS = ("Artist", "Creator", "By-line", "By-lineTitle", "Copyright", "CopyrightNotice", "Rights", "CameraOwnerName", "OwnerName",
           "SerialNumber", "InternalSerialNumber", "LensSerialNumber", "CameraSerialNumber", "BodySerialNumber", "PersonInImage", "RegionInfo",
           "RegionInfoMP", "Author", "Writer-Editor", "CaptionWriter", "CreatorContactInfo", "CreatorAddress", "CreatorCity",
           "CreatorWorkEmail", "CreatorWorkTelephone", "HostComputer", "ImageUniqueID", "XPAuthor")
LEFT = re.compile(r"GPS(?!VersionID)|^Location|^City$|^State$|^Province-State$|^Country|Sub-?location|^ContentLocation|^Landmark$")
LEFT_PEOPLE = re.compile("^(?:" + "|".join(map(re.escape, PERSONS)) + ")$")
DETAILS = {"image.camera": ("Make", "Model"), "image.lens": ("LensModel", "LensID", "Lens"),
           "image.latitude": ("GPSLatitude",), "image.longitude": ("GPSLongitude",), "image.city": ("GeolocationCity",),
           "image.region": ("GeolocationRegion",), "image.country": ("GeolocationCountry",), "image.country_code": ("GeolocationCountryCode",)}
READABLE = {b"\xff\xd8\xff": "jpg", b"\x89PNG\r\n\x1a\n": "png", b"GIF8": "gif"}  # What cjxl opens itself.
JXL = (b"\xff\x0a", b"\x00\x00\x00\x0cJXL \r\n\x87\n")


def supports(kind, model):
    if kind == REMOVE:
        return set(model) <= {"remove"} and model.get("remove") in (None, LOCATION, PEOPLE, EVERYTHING)
    if kind == PACK:
        quality = model.get("quality", 100)
        return set(model) <= {"quality"} and type(quality) is int and 1 <= quality <= 100
    if kind == DEVELOP:
        quality = model.get("quality", 92)
        return (set(model) <= {"source", "format", "quality"} and model.get("source", "sensor") in ("sensor", "camera") and model.get("format", "jpg") in PICTURES
                and type(quality) is int and 1 <= quality <= 100)
    return kind in (READ, UNPACK) and not model


def tool(name, purpose):
    if not (found := shutil.which(name)):
        raise ValueError(f"{purpose} needs {name}, which is not installed on this worker")
    return found


def run(command, accepted=(0,)):
    result = child_process.run([str(part) for part in command], stdin=subprocess.DEVNULL, capture_output=True, timeout=TIMEOUT)
    said = result.stderr.decode("utf-8", "replace").strip()
    if result.returncode not in accepted:
        raise ValueError(f"{Path(command[0]).name} failed: {said.splitlines()[-1] if said else f'code {result.returncode}'}")
    return result.stdout, said


def tags(path, *options):
    """What ExifTool finds, by group and name."""
    raw, _ = run([tool("exiftool", "Reading photo details"), "-config", "", "-j", "-G1", "-a", "-s", "-n", *options, Path(path).resolve()])
    found = json.loads(raw)[0]
    return {name: value for name, value in found.items() if not name.startswith(("SourceFile", "ExifTool:", "System:"))}


def private(found, remove):
    names = {name.rpartition(":")[2] for name in found if not name.startswith("Composite:")}
    return sorted(name for name in names if LEFT.search(name) or remove != LOCATION and LEFT_PEOPLE.search(name))


def expand(path):
    """Write the packed details of a JPEG XL file out in full, because ExifTool skips them otherwise. In place."""
    if not head(path).startswith(JXL[1]):
        return
    try:
        import brotli
    except ImportError as error:
        raise ValueError("brotli is not installed on this worker, so the details in JPEG XL files cannot be read") from error
    raw, out, start = Path(path).read_bytes(), [], 0
    while start + 8 <= len(raw):
        size, kind, body = int.from_bytes(raw[start:start + 4], "big"), raw[start + 4:start + 8], start + 8
        if size == 1:
            size, body = int.from_bytes(raw[body:body + 8], "big"), body + 8
        end = start + size if size else len(raw)
        if not body <= end <= len(raw):
            raise ValueError("This JPEG XL file is damaged")
        if kind == b"brob":
            reader = brotli.Decompressor()
            try:
                details = reader.process(raw[body + 4:end], output_buffer_limit=LARGEST_DETAILS)
            except brotli.error as error:
                raise ValueError("The details in this JPEG XL file are damaged") from error
            if not reader.is_finished():
                raise ValueError("The details in this JPEG XL file are damaged or too large")
            out.append((len(details) + 8).to_bytes(4, "big") + raw[body:body + 4] + details)
        else:
            out.append(raw[start:end])
        start = end
    Path(path).write_bytes(b"".join(out))


@contextmanager
def readable(path):
    """The picture itself, or a copy that ExifTool can read completely."""
    if not head(path).startswith(JXL[1]):
        yield path
        return
    with tempfile.TemporaryDirectory(prefix=".jxl-", dir=Path(path).parent) as work:
        copy = Path(work) / "picture.jxl"
        shutil.copyfile(path, copy)
        expand(copy)
        yield copy


class RemoveDetails(FileOperation):
    def __init__(self, remove):
        self.remove = remove

    def run(self, src, dst, name):
        shutil.copyfile(src, dst)
        expand(dst)
        path = Path(dst).resolve()
        exiftool = [tool("exiftool", "Removing photo details"), "-config", "", "-q", "-m", "-overwrite_original"]
        if self.remove == EVERYTHING:
            # How to turn the picture and what its colors mean are part of how it looks.
            run([*exiftool, "-all=", "-tagsfromfile", "@", "-Orientation", "-ICC_Profile", "-ColorSpace", "-ColorSpaceTags", path])
        chosen = PLACES if self.remove == LOCATION else (*PLACES, *PERSONS)
        run([*exiftool, *(f"-{tag}=" for tag in chosen), path], accepted=(0, 1))
        if left := private(tags(path), self.remove):
            raise ValueError(f"These details cannot be removed from this kind of file: {', '.join(left)}")
        return name


def remove_details(model, path, log):
    remove = model.get("remove") or LOCATION
    with readable(path) as picture:
        found = tags(picture)
    if remove == EVERYTHING:
        there = [name for name in found if name.startswith(("IFD", "ExifIFD:", "GPS:", "XMP", "IPTC", "MakerNotes", "Photoshop", "ItemList:",
                                                            "Keys:", "UserData:", "PNG:", "File:Comment", "InteropIFD:", "MPF"))]
    else:
        there = private(found, remove)
    if not there:
        log("Info: This picture holds no such details")
        return None
    log(f"Info: Removing {len(there)} details" + ("" if remove == EVERYTHING else ": " + ", ".join(there)))
    return RemoveDetails(remove)


def read_details(path, variables, log):
    options = ("-api", "geolocation", "-api", "GeolocFeature=-PPLX", "-api", "GeolocMaxDist=100")
    raw, _ = run([tool("exiftool", "Reading photo details"), "-config", "", "-j", "-s", "-n", *options, "-Make", "-Model", "-LensModel", "-LensID#", "-Lens",
                  "-GPSLatitude", "-GPSLongitude", "-Geolocation*", Path(path).resolve()])
    found = json.loads(raw)[0]
    values = {}
    for variable, names in DETAILS.items():
        given = [str(found[name]).strip() for name in names if str(found.get(name, "")).strip()]
        if variable == "image.camera":
            # Many cameras repeat the make in the model.
            values[variable] = given[-1] if len(given) == 2 and given[1].casefold().startswith(given[0].split()[0].casefold()) else " ".join(given)
        else:
            values[variable] = given[0] if given else ""
    variables.update(values)
    for variable, value in values.items():
        if value and variable not in ("image.latitude", "image.longitude"):
            log(f"Info: {variable}: {value}")
    if values["image.latitude"] and not values["image.country"]:
        version = run([tool("exiftool", "Reading photo details"), "-ver"])[0].decode().strip()
        if tuple(map(int, version.split("."))) < (12, 78):
            raise ValueError(f"Looking up places needs ExifTool 12.78 or later. This worker has {version}")
        log("Info: No town is known within 100 km of this place")
    return 1 if values["image.country"] else 2


def head(path):
    with Path(path).open("rb") as source:
        return source.read(12)


class PackJpegXl(FileOperation):
    def __init__(self, quality):
        self.quality = quality

    def run(self, src, dst, name):
        start = head(src)
        with tempfile.TemporaryDirectory(prefix=".jxl-", dir=Path(dst).parent) as work:
            work = Path(work)
            kind = next((kind for magic, kind in READABLE.items() if start.startswith(magic)), None)
            picture, converted = work / f"picture.{kind or 'png'}", work / "result.jxl"
            source = picture if kind else work / ("source" + Path(name).suffix.lower())
            shutil.copyfile(src, source)
            if not kind:
                from native_convert import imagemagick
                run([imagemagick(), str(source) + "[0]", "-auto-orient", picture])
            lossless = self.quality == 100
            how = ["--lossless_jpeg=1"] if lossless and kind == "jpg" else ["--lossless_jpeg=0", "-q", self.quality]
            run([tool("cjxl", "Converting to JPEG XL"), picture, converted, "--container=1", *how])
            expand(converted)
            if kind != "jpg":  # cjxl carries the details over from JPEG files only.
                run([tool("exiftool", "Converting to JPEG XL"), "-config", "", "-q", "-m", "-overwrite_original", "-tagsfromfile", source, "-all:all",
                     "--Orientation", converted], accepted=(0, 1))
            os.replace(converted, dst)
        return Path(name).stem + ".jxl"


class UnpackJpegXl(FileOperation):
    def run(self, src, dst, name):
        with tempfile.TemporaryDirectory(prefix=".jxl-", dir=Path(dst).parent) as work:
            source = Path(work) / "source.jxl"
            shutil.copyfile(src, source)
            expand(source)
            about, _ = run([tool("jxlinfo", "Converting from JPEG XL"), source])
            suffix = ".jpg" if b"JPEG bitstream reconstruction data available" in about else ".png"
            result = Path(work) / ("result" + suffix)
            _, said = run([tool("djxl", "Converting from JPEG XL"), source, result])
            if suffix == ".jpg" and "Retrying" in said:  # Its details were changed afterwards, so the old file can't come back.
                suffix, result = ".png", result.with_suffix(".png")
                run([tool("djxl", "Converting from JPEG XL"), source, result])
            if suffix == ".png":
                run([tool("exiftool", "Converting from JPEG XL"), "-config", "", "-q", "-m", "-overwrite_original", "-tagsfromfile", source, "-all:all",
                     "--Orientation", result], accepted=(0, 1))
            os.replace(result, dst)
        return Path(name).stem + suffix


PICTURES = {"jpg": "JPEG", "png": "PNG", "tif": "TIFF"}
RAW = frozenset(".cr2 .cr3 .crw .nef .nrw .arw .srf .sr2 .dng .raf .orf .rw2 .pef .srw .3fr .fff .erf .kdc .dcr .mrw .x3f .iiq .mos .rwl .raw".split())


def camera_picture(path):
    """The largest finished picture that the camera stored inside a RAW photo."""
    found = []
    for name in ("JpgFromRaw", "PreviewImage", "OtherImage", "ThumbnailImage"):
        raw, _ = run([tool("exiftool", "Reading RAW photos"), "-config", "", "-b", f"-{name}", Path(path).resolve()], accepted=(0, 1))
        if raw.startswith(b"\xff\xd8"):
            found.append(raw)
    if not found:
        raise ValueError("The camera stored no finished picture in this photo")
    return max(found, key=len)


class DevelopRaw(FileOperation):
    def __init__(self, source, form, quality):
        self.source, self.form, self.quality = source, form, quality

    def run(self, src, dst, name):
        from PIL import Image

        source = Path(src).resolve()
        if self.source == "camera":
            with Image.open(io.BytesIO(camera_picture(source))) as opened:
                from PIL import ImageOps

                # The picture inside often lacks the turn that the photo itself notes down.
                turned = opened.getexif().get(0x0112)
                picture = ImageOps.exif_transpose(opened).convert("RGB")
            if turned is None:
                turn = str(json.loads(run([tool("exiftool", "Reading RAW photos"), "-config", "", "-j", "-n", "-Orientation", source])[0])[0].get("Orientation", 1))
                if turn in ("3", "6", "8"):
                    picture = picture.transpose({"3": Image.Transpose.ROTATE_180, "6": Image.Transpose.ROTATE_270, "8": Image.Transpose.ROTATE_90}[turn])
        else:
            try:
                import rawpy
            except ImportError as error:
                raise ValueError("rawpy is not installed on this worker, so RAW photos cannot be developed") from error
            try:
                with rawpy.imread(str(source)) as photo:
                    picture = Image.fromarray(photo.postprocess(use_camera_wb=True, output_bps=8))
            except rawpy.LibRawError as error:
                raise ValueError(f"This photo cannot be developed: {error}") from error
        with tempfile.TemporaryDirectory(prefix=".raw-", dir=Path(dst).parent) as work:
            made = Path(work) / ("photo." + self.form)
            picture.save(made, PICTURES[self.form], **({"quality": self.quality} if self.form == "jpg" else {"compression": "tiff_lzw"} if self.form == "tif" else {}))
            run([tool("exiftool", "Developing RAW photos"), "-config", "", "-q", "-m", "-overwrite_original", "-tagsfromfile", source, "-EXIF:all", "-XMP:all", "-IPTC:all", "--Orientation",
                 "--ImageWidth", "--ImageHeight", "--ExifImageWidth", "--ExifImageHeight", "--ColorSpace", "--ThumbnailImage", "--PreviewImage", "--JpgFromRaw", made], accepted=(0, 1))
            os.replace(made, dst)
        return Path(name).stem + "." + self.form


def prepare(kind, model, path, variables, log, name=None):
    """The operation that changes the picture, or the number of the output to follow."""
    if kind == READ:
        with readable(path) as picture:
            return read_details(picture, variables, log)
    if kind == REMOVE:
        return remove_details(model, path, log) or 2
    if kind == DEVELOP:
        if Path(name or path).suffix.lower() not in RAW:
            log("Info: This is not a RAW photo")
            return 2
        return DevelopRaw(model.get("source", "sensor"), model.get("format", "jpg"), model.get("quality", 92))
    packed = head(path).startswith(JXL)
    if packed == (kind == PACK):
        log("Info: This picture is JPEG XL already" if packed else "Info: This picture is not JPEG XL")
        return 2
    return PackJpegXl(model.get("quality", 100)) if kind == PACK else UnpackJpegXl()
