"""Stream audio to a configured Whisper ASR endpoint and read timestamped text."""
import http.client
import json
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from urllib.parse import quote, urlencode
from uuid import uuid4

from forge_llm import endpoint
from media_ops import INPUT_OPTIONS

MAX_RESPONSE = 16 * 1024**2
CUE_TIMING = re.compile(
    r"^(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*"
    r"(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})"
)


def cue_time(groups):
    hours, minutes, seconds, fraction = groups
    return int(hours)*3600 + int(minutes)*60 + int(seconds) + int(fraction.ljust(3, "0"))/1000


def parse_lines(content):
    lines = []
    normalized = content.replace("\r\n", "\n").replace("\r", "\n").strip()
    for block in re.split(r"\n\s*\n", normalized):
        lines_in_block = [line for line in block.split("\n") if line.strip()]
        if len(lines_in_block) < 3:
            continue
        text = "\n".join(lines_in_block[2:]).strip()
        match = CUE_TIMING.match(lines_in_block[1])
        if text and match:
            start, end = cue_time(match.groups()[:4]), cue_time(match.groups()[4:])
            lines.append((start, end, text))
    return lines


def upload(parts, operation, options, audio, timeout):
    protocol = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    conn = protocol(parts.hostname, parts.port, timeout=timeout)
    route = f"{parts.path.rstrip('/')}/{operation}?{urlencode(options, quote_via=quote)}"
    boundary = uuid4().hex
    head = (f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="audio_file"; filename="audio.wav"\r\n'
            "Content-Type: audio/wav\r\n\r\n").encode()
    end = f"\r\n--{boundary}--\r\n".encode()
    size = len(head) + audio.stat().st_size + len(end)
    headers = {"Content-Type":f"multipart/form-data; boundary={boundary}", "Content-Length":str(size)}

    def body():
        yield head
        with audio.open("rb") as source:
            while chunk := source.read(64 * 1024):
                yield chunk
        yield end

    try:
        conn.request("POST", route, body(), headers)
        response = conn.getresponse()
        text = response.read(MAX_RESPONSE + 1)
        if len(text) > MAX_RESPONSE:
            raise ValueError("Whisper ASR response exceeds 16 MiB")
        return response.status, text.decode("utf-8-sig", errors="replace")
    finally:
        conn.close()


def detected_language(parts, audio, timeout, *, task_log=None):
    try:
        status, payload = upload(parts, "detect-language", {"encode":"false"}, audio, timeout)
        if not 200 <= status < 300:
            if task_log:
                task_log(f"Whisper ASR: language detection failed ({status}): {payload[:500]}")
            return ""
        code = json.loads(payload).get("language_code")
    except (OSError, ValueError, AttributeError, http.client.HTTPException) as error:
        if task_log:
            task_log(f"Whisper ASR: language detection failed: {error}")
        return ""
    language = code.strip() if isinstance(code, str) else ""
    if task_log:
        task_log(f"Whisper ASR: detected language '{language or 'unknown'}'")
    return language


def transcribe(source, hint=None, address="", timeout_minutes=60, *, task_log=None):
    from native_builder import original_language_codes

    if not address.strip():
        raise ValueError("External Whisper URL is not configured. Set it in the Generate Subtitles task settings.")
    try:
        parts = endpoint(address.strip().rstrip("/"))
    except ValueError:
        raise ValueError(f"External Whisper URL is not a valid absolute URL: {address.strip()}") from None
    minutes = max(1, timeout_minutes)
    timeout = minutes * 60
    if task_log:
        task_log(f"Whisper ASR endpoint: {address.strip().rstrip('/')} (timeout {minutes} min)")
    with TemporaryDirectory(prefix="forge-whisper-asr-") as folder:
        audio = Path(folder) / "audio.wav"
        converted = subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", *INPUT_OPTIONS,
             "-i", source, "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", audio],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=600,
        )
        if converted.returncode:
            raise ValueError(f"ffmpeg audio extraction failed: {converted.stderr.strip()}")
        language = original_language_codes(hint.strip())[1] if hint and hint.strip() else ""
        if not language:
            language = detected_language(parts, audio, timeout, task_log=task_log)
        options = {"task":"transcribe", "output":"srt", "encode":"false"}
        if language:
            options["language"] = language
        try:
            status, content = upload(parts, "asr", options, audio, timeout)
        except TimeoutError:
            raise ValueError(f"Whisper ASR request timed out after {minutes} minute(s).") from None
        except (OSError, http.client.HTTPException) as error:
            raise ValueError(f"Could not reach the Whisper ASR endpoint: {error}") from None
        if not 200 <= status < 300:
            message = content if len(content) <= 500 else content[:500] + "..."
            raise ValueError(f"Whisper ASR transcription failed ({status}): {message}")
        lines = parse_lines(content)
        if task_log:
            if lines:
                from forge_language import LANGUAGE_CODES

                code = LANGUAGE_CODES.get(language.lower(), "und")
                task_log(f"Whisper ASR result: language_raw={language or 'unknown'}, language_iso3={code}, cues={len(lines)}")
            else:
                task_log("Whisper ASR: No speech or transcribable content detected. Returning empty transcription result.")
        return {"language":language if lines else "", "lines":lines, "srt":content if lines else ""}
