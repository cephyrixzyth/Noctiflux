"""Resolve Forge's speech language code from a transcription."""
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

import forge_asr
import forge_catalog
import forge_speech
from media_ops import INPUT_OPTIONS
import subtitle_ops

UNCLASSIFIED = "Unable to detect language from the audio."
UPLOAD_MISSING = "File not found or expired. Upload a file first and pass its GUID."
LANGUAGE_CODES = {
    alias: group.split()[0]
    for group in (
        "eng en english", "deu de ger german", "fra fr fre french", "spa es spanish",
        "ita it italian", "rus ru russian", "jpn ja japanese", "kor ko korean",
        "zho zh chi chinese",
    )
    for alias in group.split()
}
CLASSIFIER = "ForgeLanguage.dll"


def classify_text(payload, *, batch=False):
    tool_dir = Path(__file__).resolve().with_name("forge_language_helper") / "published"
    dotnet = subtitle_ops.TOOLS / "dotnet/dotnet"
    if not dotnet.is_file():
        dotnet = shutil.which("dotnet")
    helper = tool_dir / CLASSIFIER
    if not dotnet or not helper.is_file():
        raise ValueError("Install the Forge Lingua transcription classifier to identify the transcript language")
    command = [dotnet, helper]
    if batch:
        command.append("--batch")
    detected = subprocess.run(command, input=payload, capture_output=True, text=True, timeout=600 if batch else 120)
    if detected.returncode:
        raise ValueError("The Forge Lingua transcription classifier failed")
    return json.loads(detected.stdout)


def text_language(text):
    if sum(character.isalpha() for character in text) < 5:
        return None
    return classify_text(text)


def text_languages(texts):
    return classify_text(json.dumps(texts), batch=True)


def probe_audio(path):
    result = subprocess.run(
        ["ffprobe", "-v", "error", *INPUT_OPTIONS, "-show_entries", "format=duration",
         "-of", "default=nokey=1:noprint_wrappers=1", path],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120,
    )
    if result.returncode:
        raise ValueError(f"ffprobe failed: {result.stderr.strip()}")
    measured = result.stdout.strip()
    try:
        duration = float(measured)
    except ValueError:
        raise ValueError(f"Failed to parse audio duration from ffprobe output: {measured}") from None
    return max(0, duration) if math.isfinite(duration) else 0


def chunk_setting(name, default, minimum):
    try:
        value = type(default)(os.environ.get("FORGE_TRANSCRIBE_" + name, default))
    except ValueError:
        return default
    maximum = 2**31 - 1 if type(default) is int else float("inf")
    return value if minimum <= value <= maximum and value != float("inf") else default


def comparable_text(text):
    cleaned = "".join(character if character.isalpha() or character.isdecimal() else " " if character.isspace() else ""
                      for character in text.lower())
    return " ".join(cleaned.split())


def merge_lines(merged, lines, start, end, offset):
    for lower, upper, text in sorted(lines, key=lambda line: line[0]):
        lower, upper = lower + offset, upper + offset
        if upper <= lower or upper <= start + 0.01 or lower >= end - 0.01:
            continue
        lower, upper = max(lower, start), min(upper, end)
        if upper <= lower:
            continue
        if merged:
            previous_start, previous_end, previous_text = merged[-1]
            normalized = comparable_text(text)
            if (normalized and normalized == comparable_text(previous_text)
                    and abs(previous_start - lower) <= 1 and abs(previous_end - upper) <= 1):
                continue
        merged.append((lower, upper, text))


def transcribe(path, model, settings, hint, duration, progress, *, task_log=None):
    def read(audio, callback):
        if settings.get("transcription_engine") == "whisper-asr":
            return forge_asr.transcribe(audio, hint, settings["whisper_asr_url"], settings["whisper_asr_timeout"],
                                        task_log=task_log)
        return forge_speech.run(audio, model, settings, "detect-language-transcript", hint, callback)

    length = chunk_setting("CHUNK_SECONDS", 900.0, 60)
    overlap = chunk_setting("CHUNK_OVERLAP_SECONDS", 15.0, 1)
    minimum = chunk_setting("MIN_DURATION_TO_CHUNK_SECONDS", 1200.0, 120)
    if duration < minimum or duration <= length:
        item = read(path, progress)
        return LANGUAGE_CODES.get(item["language"].strip().lower()), item["lines"]

    count = math.ceil(duration / length)
    limit = chunk_setting("MAX_CHUNKS", 200, 2)
    if count > limit:
        raise ValueError(f"Chunking aborted: generated more than {limit} chunks.")
    code, lines = None, []
    with TemporaryDirectory(prefix="forge-language-") as folder:
        chunk = Path(folder) / "chunk.wav"
        if progress:
            progress(0, duration, "seconds")
        for index in range(count):
            start = index * length
            end = min(duration, start + length)
            offset = max(0, start - overlap)
            stop = min(duration, end + overlap)
            result = subprocess.run(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", *INPUT_OPTIONS,
                 "-ss", f"{offset:.3f}", "-i", path, "-t", f"{stop - offset:.3f}",
                 "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", chunk],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=600,
            )
            if result.returncode:
                raise ValueError(f"ffmpeg chunk extraction failed: {result.stderr.strip()}")
            item = read(chunk, None)
            code = code or LANGUAGE_CODES.get(item["language"].strip().lower())
            merge_lines(lines, item["lines"], start, end, offset)
            if progress:
                progress(end, duration, "seconds")
    return code, sorted(lines, key=lambda line: line[:2])


def source_duration(path):
    disable_chunking = os.environ.get("FORGE_TRANSCRIBE_DISABLE_CHUNKING", "").strip().lower()
    return 0 if disable_chunking in ("1", "true", "yes") else probe_audio(path)


def transcription_model(data, settings):
    selected = settings.get("model") or "small"
    if settings.get("transcription_engine") != "whisper-asr" and selected not in forge_catalog.models(data):
        raise ValueError(f"Install the {selected} Faster-Whisper model in the Forge model directory")
    return data / "faster-whisper" / selected


def detect(path, source, data, settings, progress, *, task_log=None):
    try:
        duration = source_duration(path)
        if source is not None and not isinstance(source, str):
            raise ValueError("SourceLanguage must be a string")
        hint = source if isinstance(source, str) and source.strip() else None
        model_path = transcription_model(data, settings)
        remote = settings.get("transcription_engine") == "whisper-asr"
        if task_log:
            task_log("Transcribing audio to detect language...")
        if remote or model_path.is_dir():
            code, lines = transcribe(path, model_path, settings, hint, duration, progress, task_log=task_log)
            if not code:
                if task_log:
                    task_log("Transcriber did not detect a language, falling back to language detector on transcribed text.")
                code = text_language(" ".join(text for _, _, text in lines))
        else:
            if hint:
                raise ValueError("SourceLanguage requires a Faster-Whisper model")
            code = LANGUAGE_CODES.get(subtitle_ops.detect_audio_language(path).lower())
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        if task_log:
            task_log(f"Failed to detect language: {error}")
        raise ValueError(f"Failed to detect language: {error}") from None
    if not code:
        raise ValueError(UNCLASSIFIED)
    if task_log:
        task_log(f"Detected language: {code}")
    return {"detectedLanguageCode": code}
