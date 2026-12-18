"""Adapt shipped Forge task documents to the media compute engines."""
import hashlib
import os
import re
from ctypes import c_float
import subprocess
from uuid import UUID

import compute
import forge_audio
import forge_bitmap
import forge_catalog
import forge_generate
import forge_language
import forge_llm
import forge_ocr
import forge_subsync
import forge_vmaf
import subtitle_ops
from subtitle_language import identify

TIMESTAMP = re.compile(r"(\d+):(\d\d):(\d\d)[.,](\d{2,3})")


def key_file(root, value):
    try:
        path = root/str(UUID(value))
    except (TypeError,ValueError,AttributeError):
        raise ValueError("Provide a valid uploaded file ID") from None
    if not path.is_file():
        raise ValueError("The Forge input has not been uploaded")
    return path


def srt_value(value):
    if not isinstance(value,str) or not value.strip() or len(value.encode())>16*1024**2:
        raise ValueError("Enter nonempty subtitle text within 16 MiB")
    return value


def timestamps(content, format):
    lines = (line for line in content.splitlines() if
             ("-->" in line if format == "srt" else line.startswith("Dialogue:")))
    result = []
    for line in lines:
        match = TIMESTAMP.search(line if format=="srt" else line.partition(",")[2])
        if match:
            h,m,s,sub = match.groups()
            result.append(int(h)*3600+int(m)*60+int(s)+int(sub)/10**len(sub))
    return result


def convert_bitmaps(path, language, settings, progress, *, raw_pgs=False, task_log=None):
    primary, secondary = settings.get("llm"), settings.get("fallback_llm")
    if (settings.get("provider") and primary is None
            or settings.get("fallback_provider") and secondary is None):
        raise ValueError("A selected bitmap subtitle provider is unavailable")
    dictionaries = forge_ocr.dictionary_files(language, path.parent.parent) if raw_pgs and primary else []
    engines = [primary]
    if secondary:
        engines.append(secondary)
    if primary and not dictionaries and settings.get("fallback_local", True):
        engines.append(None)
    def read_vision(provider, image):
        if settings.get("plain_vision_reply"):
            return forge_llm.read_plain_bitmap(provider, image, language, error_details=task_log is not None)
        return forge_llm.read_bitmap(provider, image, language)

    def recognize_frame(image):
        blank, failure = False, None
        for index, provider in enumerate(engines):
            try:
                text = read_vision(provider, image) if provider else subtitle_ops.recognize(image)
            except (ValueError, OSError, subprocess.SubprocessError) as error:
                failure = error
                if task_log and provider:
                    detail = str(error)
                    if isinstance(error, forge_llm.ProviderResponseError) and provider.get("kind") == "lmstudio":
                        status = forge_llm.forge_http_status(error.status)
                        detail = f"LM Studio request failed: {status} | {error.body}"
                    task_log(f"LLM subtitle OCR failed: {detail}")
                continue
            if text:
                return text, index > 0
            blank = True
        if failure and not blank:
            raise ValueError(f"Could not recognize a subtitle bitmap. {failure}") from None
        return "", False

    if raw_pgs:
        def recognize_pgs(image):
            return forge_ocr.select(image, language, dictionaries, lambda page: recognize_frame(page)[0],
                                    provider_name=(primary or {}).get("name"), task_log=task_log)

        return forge_bitmap.convert(path, recognize_pgs, language, progress, task_log=task_log)

    cache = {}
    processed = 0
    fallbacks = 0

    def recognize(image):
        nonlocal processed, fallbacks
        with image.open("rb") as source:
            fingerprint = hashlib.file_digest(source,"sha256").digest()
        if fingerprint not in cache:
            text, used_fallback = recognize_frame(image)
            fallbacks += used_fallback
            if len(cache)==128:
                del cache[next(iter(cache))]
            cache[fingerprint] = text
        processed += 1
        if progress:
            progress(processed,None,"images")
        return cache[fingerprint]

    output = subtitle_ops.process("subtitle-pgs",path,recognizer=recognize)
    return {"srtContent":output["srt"],"cueCount":len(timestamps(output["srt"],"srt")),
            "language":language,"imagesProcessed":processed,"fallbackCount":fallbacks}


def run(task, data, root, settings, progress=None, *, upload_name=None, workspace=None, open_native_tool=None,
        task_log=None):
    fields = {key.casefold():value for key,value in data.items()}
    if task == "detectlanguage":
        try:
            audio = key_file(root, fields.get("fileguid"))
        except ValueError:
            raise ValueError(forge_language.UPLOAD_MISSING) from None
        return forge_language.detect(audio, fields.get("sourcelanguage"), root.parent, settings, progress,
                                     task_log=task_log)
    if task == "generatesubtitles":
        try:
            audio = key_file(root, fields.get("fileguid"))
        except ValueError:
            raise ValueError(forge_language.UPLOAD_MISSING) from None
        if fields.get("fullsubtitles") is False and fields.get("forcesubtitles") is not True:
            raise ValueError(forge_generate.NO_REQUESTED_TRACKS)
        model_name = settings.get("model") or ""
        selected = root.parent / "faster-whisper" / model_name
        if (settings.get("transcription_engine") == "whisper-asr"
                or model_name not in forge_catalog.models(root.parent) or not selected.is_file()):
            return forge_generate.generate(audio, fields, root.parent, settings, progress, task_log=task_log)
        os.environ["HELLFILES_WHISPER_MODEL"] = str(selected)
        want_forced = fields.get("forcesubtitles") is True
        target = fields.get("translatelanguage") if want_forced else None
        result = compute.measure("subtitle-speech", {"forced_language":target} if target else {}, [audio])
        tracks = []
        if fields.get("fullsubtitles", True) and result["srt"]:
            tracks.append(dict(name="Subtitles",languageCode=result.get("language","und"),kind="Full",content=result["srt"]))
        if result.get("forced_srt") and want_forced:
            tracks.append(dict(name="Forced",languageCode=target,kind="Forced",content=result["forced_srt"]))
        return {"tracks":tracks} | {key:result[key] for key in ("confidence","debug") if key in result}
    if task=="audionormalization":
        target = (fields.get("targetloudness",-24),fields.get("loudnessrange",7),fields.get("truepeakmax",-2))
        try:
            source = key_file(root, fields.get("fileguid"))
        except ValueError:
            raise ValueError(forge_audio.MISSING_UPLOAD) from None
        if not upload_name:
            raise ValueError(forge_audio.MISSING_UPLOAD)
        total = compute.measurement_duration([source], 0) if progress else None
        if progress:
            progress(0, total, "seconds")
        result = forge_audio.measure(source, upload_name, workspace, target, open_process=open_native_tool,
                                     task_log=task_log)
        if progress and total is not None:
            progress(total, total, "seconds")
        return {"filter": result}
    if task=="computevmaf":
        request = forge_vmaf.parse(fields, root)
        total = compute.measurement_duration([request.source, request.transcoded], 0) if progress else None
        return {"vmaf": forge_vmaf.measure(request, settings["threads"], progress, total,
                                           open_process=open_native_tool, task_log=task_log)}
    if task == "imagesubtitleconverter":
        try:
            audio = key_file(root, fields.get("fileguid"))
        except ValueError:
            raise ValueError(forge_language.UPLOAD_MISSING) from None
        with audio.open("rb") as source:
            is_raw_pgs = source.read(2) == b"PG" or str(upload_name or "").lower().endswith(".sup")
        language = fields.get("language")
        if is_raw_pgs:
            if language is not None and not isinstance(language, str):
                raise ValueError("Invalid parameters type")
            result = convert_bitmaps(audio, (language or "").strip() or "eng", settings, progress,
                                     raw_pgs=True, task_log=task_log)
            if task_log:
                result["bitmapUploadId"] = audio.name
            return result
        language = language or "und"
        if not isinstance(language,str) or not re.fullmatch("[a-zA-Z0-9-]{2,20}",language):
            raise ValueError("Enter a valid bitmap subtitle language")
        return convert_bitmaps(audio, language, settings, progress)
    if task=="subtitletranslator":
        from native_builder import original_language_codes
        text = srt_value(fields.get("srtcontent"))
        source, target = [fields.get(name) for name in ("sourcelanguagecode","targetlanguagecode")]
        if not all(isinstance(code,str) and re.fullmatch("[A-Za-z]{2,3}",code) for code in (source,target)):
            raise ValueError("Enter valid subtitle source and target language codes")
        if settings.get("provider"):
            provider = settings.get("llm")
            if not provider:
                raise ValueError("The selected subtitle provider is unavailable")
            if provider.get("kind") in ("ollama","lmstudio","openrouter"):
                return forge_llm.translate_forge(provider,text,source,target,
                                                 settings["batch"],settings["before"],settings["after"],progress,
                                                 task_log=task_log)
            return forge_llm.translate(provider,text,source.lower(),target.lower(),
                                       settings["batch"],settings["before"],settings["after"],progress)
        if fields.get("requireconfiguredprovider") is True:
            raise ValueError("A configured Forge translation provider is required")
        source, target = (original_language_codes(code.lower())[1] for code in (source,target))
        translated = subtitle_ops.translate_text(text,source,target)
        return {"translatedSrt":translated,"cueCount":len(timestamps(translated,"srt")),"errorCount":0}
    if task=="subtitleidentification":
        text = fields.get("srtcontent")
        if settings.get("wire_logs") and (text is None or isinstance(text,str) and not text.strip()):
            raise ValueError("Subtitle content must not be empty.")
        text = srt_value(text)
        prediction = None
        if task_log:
            lines = re.split(r"\r\n|\n|\r",text.strip())
            preview = text if len(lines)<=20 else "\n".join(lines[:20]).strip()
            task_log(f"Identifying subtitle language...\n{preview}")

            def prediction(language, confidence):
                if language is None:
                    task_log("No language detected.")
                    return
                percent = int(c_float(confidence*100).value)
                task_log(f"Top Match '{language}' with probability '{percent}%'")

        language = identify(text.removeprefix("\ufeff"),report=prediction)["language"]
        if language == "und":
            raise ValueError("Unable to identify subtitle language.")
        if task_log:
            task_log(f"Detected subtitle language: {language}")
        return {"detectedLanguageCode":language}
    if task=="subtitlesync":
        return forge_subsync.synchronize(fields, root, settings, workspace, task_log=task_log)
    raise ValueError("Unknown Forge task")
