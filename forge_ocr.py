"""Select local OCR and vision for raw Forge bitmap subtitles."""
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic

import subtitle_ops

ROOT = Path(__file__).resolve().parent
LOCAL_TOOLS = subtitle_ops.TOOLS
LOCALES = json.loads((ROOT / "forge_ocr_locales.json").read_text(encoding="utf-8"))
EASY_LANGUAGES = {"eng":"en", "deu":"de", "fra":"fr", "spa":"es", "ita":"it",
                  "jpn":"ja", "kor":"ko", "zho":"ch_sim", "chi":"ch_sim"}
EASY_THRESHOLD = struct.unpack("f", struct.pack("f", 0.3))[0]
ENGLISH_WHITELIST = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.,?!'\"-() \n\r"


def dictionary_languages(language):
    first = language.strip().lower().split("+", 1)[0].replace("-", "_")
    if not first:
        first = "en_gb"
    for prefix, variants in LOCALES["groups"].items():
        if first.startswith(prefix):
            return variants
    return LOCALES["aliases"].get(first, [first])


def dictionary_files(language, store):
    configured = os.environ.get("NOCTIFLUX_FORGE_OCR_DICTIONARIES")
    if configured:
        roots = list(map(Path, configured.split(os.pathsep)))
    else:
        roots = [store / "ocr-dictionaries", LOCAL_TOOLS / "ocr-dictionaries"]
        packaged = os.environ.get("NOCTIFLUX_FORGE_OCR_BUNDLED_DICTIONARIES")
        if packaged:
            roots.append(Path(packaged))
    matches = {}
    for root in roots:
        for code in dictionary_languages(language):
            if not re.fullmatch(r"[a-zA-Z0-9_-]+", code):
                continue
            variants = (root / code / (code + ".dic"),
                        root / code / (code.replace("_", "-") + ".dic"),
                        root / (code + ".dic"))
            for path in variants:
                if path.is_file() and path.with_suffix(".aff").is_file():
                    matches[path] = None
    return list(matches)


def dotnet_executable():
    installed = LOCAL_TOOLS / "dotnet" / ("dotnet.exe" if os.name == "nt" else "dotnet")
    return installed if installed.is_file() else shutil.which("dotnet")


def confidence(samples):
    dotnet = dotnet_executable()
    if not dotnet:
        raise ValueError("The Forge OCR confidence checker requires .NET 10")
    helper = ROOT / "forge_ocr_helper/published/ForgeOcr.dll"
    request = [{"text":text, "language":language, "dictionaries":[str(path) for path in dictionaries]}
               for text, language, dictionaries in samples]
    completed = subprocess.run([dotnet, helper], input=json.dumps(request), capture_output=True, text=True, timeout=120)
    if completed.returncode:
        raise ValueError("The Forge OCR confidence checker could not load its dictionaries")
    return json.loads(completed.stdout)


def tesseract_text(image, language):
    tool_root = LOCAL_TOOLS / "forge-tesseract"
    binary = "tesseract.exe" if os.name == "nt" else "tesseract"
    installed = tool_root / "bin" / binary
    executable = os.environ.get("NOCTIFLUX_TESSERACT") or (installed if installed.is_file() else shutil.which(binary))
    if not executable:
        raise FileNotFoundError(f"{binary} was not found")
    options = []
    default_tessdata = tool_root / "share/tessdata" if executable == installed else "/usr/share/tesseract-ocr/5/tessdata"
    tessdata = os.environ.get("TESSDATA_PREFIX") or default_tessdata
    if Path(tessdata).is_dir():
        options.extend(("--tessdata-dir", tessdata))
    options.extend(("-l", language, "--psm", "3"))
    if language.lower() == "eng":
        options.extend(("-c", "tessedit_char_whitelist=" + ENGLISH_WHITELIST))
    elif language.lower() in ("kor", "jpn", "chi_sim"):
        options.extend(("-c", "preserve_interword_spaces=1"))
    options.extend(("-c", "load_system_dawg=1", "-c", "load_freq_dawg=1"))
    with TemporaryDirectory(prefix="forge-tesseract-") as work:
        target = Path(work) / "output"
        process = subprocess.run([executable, image, target, *options], capture_output=True, timeout=120)
        text = target.with_suffix(".txt")
        return text.read_text(encoding="utf-8").strip() if process.returncode == 0 and text.is_file() else ""


def easy_language(language):
    if not language.strip():
        return "en"
    return EASY_LANGUAGES.get(language.lower(), language[:2])


def easy_lines(image, language):
    helper = Path(os.environ.get("NOCTIFLUX_FORGE_EASYOCR_HELPER",
                                 LOCAL_TOOLS / "forge-easyocr/ForgeEasyOcr.dll"))
    dotnet = dotnet_executable()
    if not dotnet or not helper.is_file():
        return []
    env = dict(os.environ)
    env.setdefault("EASYOCRSHARP_CACHE", str(LOCAL_TOOLS / "forge-easyocr-models"))
    process = subprocess.run([dotnet, helper, image, easy_language(language)],
                             env=env, capture_output=True, text=True, timeout=600)
    if process.returncode:
        raise ValueError(process.stderr.strip() or f"EasyOCR process exited with status {process.returncode}")
    return json.loads(process.stdout)


def accept_easy(lines):
    if lines and all(score >= EASY_THRESHOLD for _, score in lines):
        return "\n".join(text for text, _ in lines)
    return ""


def select(image, language, dictionaries, vision, *, provider_name=None, task_log=None):
    if not dictionaries:
        return vision(image)
    local = ""
    started = monotonic()
    try:
        local = tesseract_text(image, language)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        if task_log:
            task_log(f"Internal Tesseract binary call exception encountered: {error}")
    if task_log:
        elapsed = int((monotonic() - started) * 1000)
        task_log(f"Tesseract image-to-text took {elapsed}ms : {local or '<empty>'}")
    summary = "No text detected."
    if local:
        try:
            quality = confidence([(local, language, dictionaries)])[0]
            if quality["confident"]:
                return local
            summary = quality["summary"]
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            summary = str(error)
    started = monotonic()
    try:
        easy = accept_easy(easy_lines(image, language))
        if easy:
            return easy
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        if task_log:
            elapsed = int((monotonic() - started) * 1000)
            task_log(f"EasyOCR failed on file '{image.name}' after {elapsed}ms: {error}")
    if task_log and provider_name:
        task_log(f'Tesseract and EasyOCR results failed confidence check. Falling back to LLM image-to-text '
                 f'"{provider_name}". Detected text: "{local or "<empty>"}". Confidence summary: {summary}')
    try:
        return vision(image) or local
    except (OSError, ValueError, subprocess.SubprocessError):
        return local
