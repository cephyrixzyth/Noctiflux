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
import zipfile

import outbound_guard

RELEASES = "https://github.com/k2-fsa/sherpa-onnx/releases/download/"
ZOO = "https://media.githubusercontent.com/media/opencv/opencv_zoo/main/models/"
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
    "voices-and-music": Model(RELEASES + "source-separation-models/sherpa-onnx-spleeter-2stems-fp16.tar.bz2",
                              "d54561979bd2e08a51e7dbd99ac36bb47564e089eefd403636dbca93e811bba2", 34, True),
    "enlarge": Model("https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.5.0/realesrgan-ncnn-vulkan-20220424-ubuntu.zip",
                     "e5aa6eb131234b87c0c51f82b89390f5e3e642b7b70f2b9bbe95b6a285a40c96", 45, True),
    "objects": Model(ZOO + "object_detection_yolox/object_detection_yolox_2022nov.onnx", "c5c2d13e59ae883e6af3b45daea64af4833a4951c92d116ec270d9ddbe998063", 35),
    "faces": Model(ZOO + "face_detection_yunet/face_detection_yunet_2023mar.onnx", "8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4", 1),
    "face-marks": Model(ZOO + "face_recognition_sface/face_recognition_sface_2021dec.onnx", "0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79", 37),
    "voice-en-us": Model(RELEASES + "tts-models/vits-piper-en_US-lessac-medium.tar.bz2", "9e3febfacf0abf4270172d2958bcec246032b7e88efc2720840cc80c93de334e", 65, True),
    "voice-en-gb": Model(RELEASES + "tts-models/vits-piper-en_GB-alan-medium.tar.bz2", "a48d4017da0f77668b27bed63fe6e04dd64c6397e1fadad4f460efb0ef7c9012", 65, True),
    "voice-de": Model(RELEASES + "tts-models/vits-piper-de_DE-thorsten-medium.tar.bz2", "50487d9c95fdf2191f31d2588569381063ba1591dcd4c7d4bdd30f12b2191714", 65, True),
    "voice-es": Model(RELEASES + "tts-models/vits-piper-es_ES-davefx-medium.tar.bz2", "a3f6beb54a9cb893279f72978a22f807a4d9fc9c7848157b524d5cc7b7f58b22", 65, True),
    "voice-fr": Model(RELEASES + "tts-models/vits-piper-fr_FR-siwis-medium.tar.bz2", "375909aa30842b3a4efa10b1beb1d761af792960ae6873b4d53889f96c66195b", 65, True),
    "voice-it": Model(RELEASES + "tts-models/vits-piper-it_IT-paola-medium.tar.bz2", "7541f75778afa164e44e34baaef63befad7698595df26a95ca944b63ef1a16b4", 65, True),
    "voice-nl": Model(RELEASES + "tts-models/vits-piper-nl_NL-ronnie-medium.tar.bz2", "d2cc688abf46054eba1d47b3b1406c742ccf66732cd47998a3ee727c1b96c09f", 65, True),
    "voice-pl": Model(RELEASES + "tts-models/vits-piper-pl_PL-darkman-medium.tar.bz2", "444727aa46eb6db645a2bc88fe73868e4bd7596b7f56ca39fad5ef53c41210d4", 65, True),
    "voice-pt-br": Model(RELEASES + "tts-models/vits-piper-pt_BR-faber-medium.tar.bz2", "7add3f923ad6bc25ca8a192805fd1a64d1b3893e4611c4a9719545a825039a83", 65, True),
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
                if zipfile.is_zipfile(made):
                    with zipfile.ZipFile(made) as archive:
                        archive.extractall(unpacked)
                else:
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
