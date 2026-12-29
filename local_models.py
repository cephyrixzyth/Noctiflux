"""Models that run on this computer. Each is downloaded once, when an element first needs it, and checked against a known sum."""
import hashlib
import importlib.util
import os
from pathlib import Path
import sys
import tarfile
import tempfile
import threading
from typing import NamedTuple
from urllib.request import Request

import outbound_guard

RELEASES = "https://github.com/k2-fsa/sherpa-onnx/releases/download/"
_turn = threading.Lock()


class Model(NamedTuple):
    address: str
    digest: str
    megabytes: int
    archive: bool = False


MODELS = {
    "speech-parts": Model(RELEASES + "speaker-segmentation-models/sherpa-onnx-pyannote-segmentation-3-0.tar.bz2",
                          "24615ee884c897d9d2ba09bb4d30da6bb1b15e685065962db5b02e76e4996488", 7, True),
    "speaker-voices": Model(RELEASES + "speaker-recongition-models/3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx",
                            "53cab20ba8f2eb2f6e2d89ecc18e88ef3222169b61b4419cbc13666744a4574b", 28),
}


def folder():
    chosen = os.environ.get("NOCTIFLUX_MODELS")
    data = os.environ.get("NOCTIFLUX_DATA")
    return Path(chosen) if chosen else Path(data) / "models" if data else Path.home() / ".local/share/noctiflux/models"


def path(name, log=lambda message: None):
    """The file or folder of a model, downloaded when it is not there yet."""
    model, root = MODELS[name], folder()
    place = root / name
    if place.exists():
        return place
    with _turn:
        if place.exists():
            return place
        root.mkdir(parents=True, exist_ok=True)
        log(f"Info: Downloading a model once, about {model.megabytes} MB")
        with tempfile.TemporaryDirectory(prefix=".download-", dir=root) as work:
            made = Path(work) / "model"
            request = Request(model.address, headers={"User-Agent": "Noctiflux"})
            try:
                with outbound_guard.build_opener().open(request, timeout=60) as response, made.open("wb") as output:
                    outbound_guard.save(response, output, limit=(model.megabytes + 5) * 2 * 2 ** 20, folder=root)
            except OSError as error:
                raise ValueError(f"The model {name} could not be downloaded: {outbound_guard.reason(error)}") from None
            with made.open("rb") as reader:
                if hashlib.file_digest(reader, "sha256").hexdigest() != model.digest:
                    raise ValueError(f"The model {name} arrived damaged or changed, so it is not used")
            if model.archive:
                unpacked = Path(work) / "unpacked"
                with tarfile.open(made) as archive:
                    archive.extractall(unpacked, filter="data")
                inside = list(unpacked.iterdir())
                made = inside[0] if len(inside) == 1 and inside[0].is_dir() else unpacked
            try:
                made.rename(place)
            except OSError:
                if not place.exists():  # Another worker on this computer was faster.
                    raise
    return place


def helper(purpose, *arguments):
    """The command for work with these models. It runs in its own process, so its memory is free afterwards."""
    if importlib.util.find_spec("sherpa_onnx") is None:
        raise ValueError(f"{purpose} needs the Python package sherpa-onnx on this worker. Install it with: python3 -m pip install -r requirements-voice.txt")
    return [sys.executable, "-B", str(Path(__file__).with_name("voice_helper.py")), *map(str, arguments)]
