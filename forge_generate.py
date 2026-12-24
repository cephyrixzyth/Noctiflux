"""Build Forge full and forced subtitle tracks from timestamped speech."""
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys

import forge_language
import subtitle_ops

NO_SPEECH = "No speech or transcribable content detected in the source media. No subtitles generated."
NO_REQUESTED_TRACKS = "Neither forced nor full subtitles were requested. Enable at least one."
FILLERS = frozenset((
    "uh-huh", "uh huh", "hmm", "mm-hmm", "mm hmm", "huh", "hmm.", "uh.", "mm.", "mmm", "mmm.", "huh.",
    "(applause)", "(laughter)", "(music)", "(noise)", "(cheering)", "(laughs)", "(sigh)", "(cough)", "(sniff)",
    "(crying)", "(sneeze)", "(door closes)", "(door opens)", "(phone rings)", "(bell rings)", "(clapping)",
    "(shouting)", "(whispering)", "(background noise)", "(indistinct)", "(inaudible)", "(unintelligible)",
))


CUE_HEADER = re.compile(r"^[0-9]+\n[0-9:,]+ --> [0-9:,]+$", re.M)


def translate_lines(texts, source, target):
    """Translate every line with one helper process. A line without a translation comes back as None."""
    from native_builder import original_language_codes

    if not target or not source or source == target:
        return texts
    source_code = original_language_codes(source)[1]
    target_code = original_language_codes(target)[1]
    configured = os.environ.get("NOCTIFLUX_FORGE_ARGOS_PYTHON")
    interpreter = Path(configured) if configured else subtitle_ops.TOOLS / "forge-argos/bin/python"
    if configured or interpreter.is_file():
        # The Forge service limits the whole task.
        completed = subprocess.run(
            [interpreter, Path(__file__).with_name("forge_argos.py")], timeout=86400,
            input=json.dumps([texts, source_code, target_code]), capture_output=True, text=True,
        )
        if completed.returncode:
            raise ValueError("Argos subtitle translation failed")
        output = json.loads(completed.stdout)
        if "error" in output:
            raise ValueError(output["error"])
        translations = output["translations"]
    else:
        wrapped = subtitle_ops.srt([(index, index + .5, " ".join(text.split())) for index, text in enumerate(texts)])
        translated = subtitle_ops.translate_text(wrapped, source_code, target_code).strip()
        translations = [" ".join(cue.split()) or None for cue in CUE_HEADER.split(translated)[1:]]
    if len(translations) != len(texts):
        raise ValueError("The subtitle translation returned a different number of lines")
    return translations


def track(lines, language, kind):
    from native_builder import LANGUAGE_NAMES, canon

    code = language or "eng"
    name = LANGUAGE_NAMES.get(canon(code), code)
    suffix = " (Forced).srt" if kind == "forced" else ".srt"
    cues = []
    for start, end, text in lines:
        if not text.strip():
            continue
        start = max(0, start) if math.isfinite(start) else 0
        end = max(start, end) if math.isfinite(end) else start
        cues.append((start, end, text.strip()))
    if cues:
        content = subtitle_ops.srt(cues).rstrip()
        return {"name":name + suffix, "languageCode":code, "kind":kind, "content":content, "cueCount":sum(" --> " in line.strip() for line in content.split("\n"))}
    return None


def build_tracks(lines, classified, previous, target, full, forced, translator, *, task_log=None):
    from native_builder import original_language_codes

    spoken, waiting = [], {}
    for (_, _, text), language in zip(lines, classified, strict=True):
        if language:
            previous = original_language_codes(language)[0]
        direct = (not text.strip() or text.strip().strip(".!?\"'").casefold() in FILLERS
                  or not previous or previous == target)
        spoken.append(None if direct else previous)
        if not direct:
            waiting.setdefault(previous, {})[text] = None
    problem = None
    for language, translations in waiting.items():
        try:
            translations.update(zip(list(translations), translator(list(translations), language, target), strict=True))
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            problem = problem or error
            if task_log:
                task_log(f"Could not translate the {language} lines: {error}")

    full_lines, forced_lines = [], []
    translated_lines = understood = 0
    for (start, end, text), language in zip(lines, spoken, strict=True):
        translated = waiting[language][text] if language else None
        if translated:
            translated_lines += 1
        elif language is None:
            understood += 1
        if full:
            # An untranslated line still tells the viewer that someone speaks.
            full_lines.append((start, end, translated or text))
        if forced and translated:
            forced_lines.append((start, end, translated))
    if problem and not translated_lines and not (full and understood):
        raise ValueError(f"Could not translate the subtitles: {problem}")
    if task_log and translated_lines:
        task_log(f"Translated {translated_lines} non-target subtitle line(s) to {target}.")
    tracks = [value for value in (track(full_lines, target, "full"), track(forced_lines, target, "forced"))
              if value is not None]
    if task_log:
        for value in tracks:
            task_log(f"Creating subtitle '{value['name']}' from {value['cueCount']} subtitles.")
    return {"tracks":tracks}


def generate(audio, fields, data, settings, progress, *, task_log=None):
    from native_builder import original_language_codes

    full = fields.get("fullsubtitles") is True
    forced = fields.get("forcesubtitles") is True
    if not (full or forced):
        raise ValueError(NO_REQUESTED_TRACKS)
    try:
        source = fields.get("sourcelanguage")
        if source is not None and not isinstance(source, str):
            raise ValueError("SourceLanguage must be a string")
        target = fields.get("translatelanguage")
        if target is not None and not isinstance(target, str):
            raise ValueError("TranslateLanguage must be a string")
        requested_target = (target or "").strip() or ("eng" if forced else "")
        target_code = original_language_codes(requested_target)[0]
        if task_log:
            task_log(f"GenerateSubtitles config: forceSubtitles={forced}, fullSubtitles={full}, "
                     f"sourceLanguageHint={(source or '').strip() or 'auto'}, targetLanguage={requested_target or 'none'}")
            task_log("Step 1: Transcribing source audio into timestamped lines...")
        duration = forge_language.source_duration(audio)
        model = forge_language.transcription_model(data, settings)
        overall, lines = forge_language.transcribe(audio, model, settings, source, duration, progress, task_log=task_log)
        if lines:
            if task_log:
                task_log("Step 2: Detecting language per transcribed line...")
            classified = forge_language.text_languages([text for _, _, text in lines])
            previous = original_language_codes((source or "").strip() or overall or "")[0]
            if settings.get("verbose"):
                transcription = "Transcribed subtitles:\n" + subtitle_ops.srt(lines).rstrip()
                table = "\n".join(f"{language or 'und'} | {text}" for language, (_, _, text) in zip(classified, lines))
                if task_log:
                    task_log(transcription)
                    task_log("Detected segment language table:\n" + table)
                else:
                    print(transcription, file=sys.stderr)
                    print("Detected segment language table:\n" + table, file=sys.stderr)
            if task_log:
                task_log(f"Step 3: Building subtitle tracks for target language {requested_target}...")
            return build_tracks(lines, classified, previous, target_code, full, forced, translate_lines, task_log=task_log)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        if task_log:
            task_log(f"Failed to generate subtitles: {error}")
        raise ValueError(f"Failed to generate subtitles: {error}") from None
    if task_log:
        task_log("No speech or transcribable content detected in the source. Exiting early.")
    raise ValueError(NO_SPEECH)
