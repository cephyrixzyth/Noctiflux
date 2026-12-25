"""Run the optional Faster-Whisper backend in its own Python environment."""
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory, TemporaryFile
import textwrap
import wave

import subtitle_ops
from media_ops import INPUT_OPTIONS

DEFAULT_PYTHON = subtitle_ops.TOOLS / "faster-whisper/bin/python"
SAMPLE_RATE = 16000


def run(path, model, settings, task, target, progress):
    interpreter = Path(os.environ.get("NOCTIFLUX_FASTER_WHISPER_PYTHON", DEFAULT_PYTHON))
    if not interpreter.is_file():
        raise ValueError("Install the Faster-Whisper Python environment or set NOCTIFLUX_FASTER_WHISPER_PYTHON")
    job = {"audio":str(path),"model":str(model),"task":task,"target":target,
           "device":settings["device"],"compute_type":settings["compute_type"],"verbose":settings.get("verbose", False)}
    env = {**os.environ,"HF_HUB_OFFLINE":"1"}
    final = None
    with TemporaryFile() as config:
        config.write(json.dumps(job).encode())
        config.seek(0)
        with subprocess.Popen([str(interpreter),__file__],stdin=config,stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL,env=env) as child:
            for line in child.stdout:
                message = json.loads(line)
                if "progress" in message and progress:
                    progress(*message["progress"],"seconds")
                if "result" in message or "error" in message:
                    final = message
            if child.wait()!=0 or final is None:
                raise ValueError("Faster-Whisper did not finish. Check its Python environment and device libraries.")
    if "error" in final:
        raise ValueError(final["error"])
    return final["result"]


def timed_cues(segment):
    words = segment.words or ()
    start = end = None
    current = ""
    for word in words:
        if not word.word.strip() or not (0<=word.start<word.end):
            continue
        if current and (len(current+word.word)>84 or word.end-start>6 or word.start-end>.9):
            yield start,end,textwrap.fill(current.strip(),width=42)
            start, current = None, ""
        start = word.start if start is None else start
        end = word.end
        if current and current[-1].isalnum() and word.word[0].isalnum() and word.word.isascii():
            current += " "
        current += word.word
    if current:
        yield start,end,textwrap.fill(current.strip(),width=42)
    elif segment.end>segment.start and segment.text.strip():
        yield segment.start,segment.end,textwrap.fill(segment.text.strip(),width=42)


def positioned_cues(segment, offset, duration):
    for start,end,text in timed_cues(segment):
        end = min(end,duration)
        if end>start:
            yield offset+start,offset+end,text


def translate_region(model, clip, cues, source, target, offset):
    models = subtitle_ops.TOOLS/"translation"
    direct = (models/f"{source}_{target}"/"model").is_dir()
    if source!="en" and not direct and (target=="en" or (models/f"en_{target}"/"model").is_dir()):
        segments,_ = model.transcribe(clip,language=source,task="translate",word_timestamps=True,beam_size=5,
                                     condition_on_previous_text=False)
        duration = len(clip)/SAMPLE_RATE
        cues = [cue for segment in segments for cue in positioned_cues(segment,offset,duration)]
        source = "en"
        if target=="en" or not cues:
            return cues
    translated = subtitle_ops.translate_text(subtitle_ops.srt(cues),source,target)
    bodies = re.split(r"\n{2,}",translated.strip())
    if len(bodies)!=len(cues):
        raise ValueError("Forced subtitle translation returned an unexpected cue count")
    return [(start,end,textwrap.fill(" ".join(body.splitlines()[2:]),width=42))
            for (start,end,_),body in zip(cues,bodies)]


def process(job):
    try:
        from faster_whisper import WhisperModel
        from faster_whisper.vad import get_speech_timestamps
        import numpy
    except ImportError:
        raise ValueError("Install requirements-workshop-speech.txt in the Faster-Whisper Python environment") from None
    with TemporaryDirectory() as folder:
        wav = Path(folder)/"audio.wav"
        subtitle_ops.run(["ffmpeg","-nostdin","-v","error",*INPUT_OPTIONS,"-i",job["audio"],"-map","0:a:0",
                          "-ac","1","-ar",str(SAMPLE_RATE),"-c:a","pcm_s16le",wav])
        with wave.open(str(wav),"rb") as source:
            audio = numpy.frombuffer(source.readframes(source.getnframes()),dtype="<i2").astype("float32")/32768
    total = max(1,math.ceil(len(audio)/SAMPLE_RATE))
    emit(progress=[0,total])
    device, precision = job["device"], job["compute_type"]
    if job["task"] == "detect-language-transcript" and precision == "default":
        if device == "auto":
            import ctranslate2
            device = "cuda" if ctranslate2.get_cuda_device_count() else "cpu"
        precision = "float16" if device == "cuda" else "int8"
    model = WhisperModel(job["model"],device=device,compute_type=precision,local_files_only=True,
                         cpu_threads=max(1,min(4,os.cpu_count() or 1)))
    if job["task"] == "detect-language-transcript":
        segments, info = model.transcribe(
            audio, language=job["target"], task="transcribe", vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 1000, "speech_pad_ms": 200},
            condition_on_previous_text=False, word_timestamps=False,
            no_speech_threshold=0.5, log_prob_threshold=-0.8, compression_ratio_threshold=2.2,
        )
        lines = [(segment.start, segment.end, segment.text.strip())
                 for segment in segments if (segment.text or "").strip()]
        emit(progress=[total, total])
        return {"lines": lines, "language": (info.language or "") if lines else ""}
    if job["task"]=="audio-language":
        if not model.model.is_multilingual:
            raise ValueError("Audio language detection requires a multilingual Faster-Whisper model")
        speech = []
        remaining = 90*SAMPLE_RATE
        for chunk in get_speech_timestamps(audio):
            start,end = chunk["start"],chunk["end"]
            part = audio[start:min(end,start+remaining)]
            speech.append(part)
            remaining -= len(part)
            if not remaining:
                break
        language,confidence,candidates = ("und",0,[]) if not speech else model.detect_language(
            numpy.concatenate(speech),language_detection_segments=3)
        result = {"language":language,"confidence":round(confidence,6)}
        if job["verbose"]:
            result["debug"] = {"languages":[{"language":code,"confidence":round(p,6)} for code,p in candidates[:5]]}
        emit(progress=[total,total])
        return result
    cues = []
    forced = []
    languages = {}
    last_reported = 0
    for chunk in get_speech_timestamps(audio,min_silence_duration_ms=700):
        start,end = chunk["start"],chunk["end"]
        offset = start/SAMPLE_RATE
        duration = (end-start)/SAMPLE_RATE
        clip = audio[start:end]
        segments,info = model.transcribe(clip,word_timestamps=True,beam_size=5,
                                        condition_on_previous_text=False)
        region = []
        for segment in segments:
            region.extend(positioned_cues(segment,offset,duration))
            done = min(total,math.ceil(offset+segment.end))
            if done>last_reported:
                emit(progress=[done,total])
                last_reported = done
        if region:
            cues.extend(region)
            spoken = sum(b-a for a,b,_ in region)
            previous,score = languages.get(info.language,(0.0,0.0))
            languages[info.language] = previous+spoken,score+spoken*info.language_probability
            if job["target"] and job["target"]!=info.language:
                if not model.model.is_multilingual:
                    raise ValueError("Forced subtitles require a multilingual Faster-Whisper model")
                forced.extend(translate_region(model,clip,region,info.language,job["target"],offset))
    language = max(languages,key=lambda code:languages[code][0],default="und")
    duration,score = languages.get(language,(1,0))
    confidence = round(score/duration,6)
    result = {"srt":subtitle_ops.srt(cues),"language":language,"confidence":confidence}
    if forced:
        result["forced_srt"] = subtitle_ops.srt(forced)
    if job["verbose"]:
        result["debug"] = {"language":language,"confidence":confidence,
                           "segments":[{"start":round(a,3),"end":round(b,3),"text":text} for a,b,text in cues[:200]]}
    emit(progress=[total,total])
    return result


def emit(**value):
    print(json.dumps(value),flush=True)


if __name__ == "__main__":
    try:
        emit(result=process(json.load(sys.stdin)))
    except (ValueError,RuntimeError,OSError,subprocess.SubprocessError) as error:
        emit(error=str(error)[:500] or "Faster-Whisper failed")
