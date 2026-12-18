"""FastText-based language identification for subtitle text."""

from atexit import register
from ctypes import (
    CDLL, POINTER, Structure, byref, c_char_p, c_float, c_int32, c_size_t,
    c_void_p, sizeof, string_at,
)
from functools import cache
from pathlib import Path
import platform
import re
import sys
import sysconfig
from threading import Lock

ASSETS = Path(__file__).with_name("subtitle_language_data")
TIMESTAMP = re.compile(r"\d{2}:\d{2}:\d{2}[,.]\d{3}\s*-->\s*\d{2}:\d{2}:\d{2}[,.]\d{3}")
INTEGER = re.compile(r"[+-]?[0-9]+")
_LOCK = Lock()


class Prediction(Structure):
    _fields_ = [("probability", c_float), ("label", c_char_p)]


class Predictions(Structure):
    _fields_ = [("items", POINTER(Prediction)), ("length", c_size_t)]


def native_library():
    system = {"darwin": "osx", "linux": "linux", "win32": "win"}.get(sys.platform)
    machine = sysconfig.get_platform().removeprefix("win-") if system == "win" else platform.machine()
    architecture = {"aarch64": "arm64", "arm64": "arm64", "x86_64": "x64", "amd64": "x64"}.get(machine.lower())
    if not system or not architecture or sizeof(c_void_p) != 8:
        raise ValueError("Bundled subtitle language identification requires 64-bit macOS, Linux or Windows")
    filename = {"osx": "libfasttext.dylib", "linux": "libfasttext.so", "win": "fasttext.dll"}[system]
    try:
        return CDLL(str(ASSETS / f"{system}-{architecture}" / filename))
    except OSError as error:
        raise ValueError(f"Could not load subtitle language identification on {system}-{architecture}: {error}") from error


class Detector:
    def __init__(self):
        self.lib = native_library()
        signatures = {
            "create_fasttext": ([], c_void_p),
            "destroy_fasttext": ([c_void_p], None),
            "destroy_string": ([c_void_p], None),
            "fasttext_load_model_data": ([c_void_p, c_char_p, c_size_t, POINTER(c_void_p)], None),
            "fasttext_predict": ([c_void_p, c_char_p, c_size_t, c_int32, c_float, POINTER(c_void_p)], POINTER(Predictions)),
            "destroy_predictions": ([POINTER(Predictions)], None),
        }
        for name, (arguments, result) in signatures.items():
            function = getattr(self.lib, name)
            function.argtypes = arguments
            function.restype = result
        try:
            model = (ASSETS / "lid.176.ftz").read_bytes()
        except OSError as error:
            raise ValueError("The bundled subtitle language model is unavailable") from error
        self.handle = self.lib.create_fasttext()
        if not self.handle:
            raise ValueError("Could not initialize the subtitle language detector")
        error = c_void_p()
        try:
            self.lib.fasttext_load_model_data(self.handle, model, len(model), byref(error))
            self.check_error(error)
        except BaseException:
            self.lib.destroy_fasttext(self.handle)
            raise
        register(self.lib.destroy_fasttext, self.handle)

    def check_error(self, error):
        if error:
            try:
                raise ValueError("Subtitle language identification failed: " + string_at(error).decode("utf-8", errors="replace"))
            finally:
                self.lib.destroy_string(error)

    def predict(self, text, report=None):
        error = c_void_p()
        predictions = self.lib.fasttext_predict(self.handle, text, len(text), 1, 0.0, byref(error))
        try:
            self.check_error(error)
            if predictions and predictions.contents.length:
                best = predictions.contents.items[0]
                language = best.label.decode("utf-8").removeprefix("__label__")
                if report is not None:
                    report(language,best.probability)
                if best.probability > 0.4:
                    return {"language": language,
                            "confidence": min(1.0, best.probability)}
            elif report is not None:
                report(None,0)
            return {"language": "und", "confidence": 0}
        finally:
            if predictions:
                self.lib.destroy_predictions(predictions)


@cache
def detector():
    return Detector()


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
    with _LOCK:
        return detector().predict(text.encode("utf-8"),report)
