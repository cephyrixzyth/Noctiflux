"""Runs a local voice model in its own process. Prints JSON."""
import ctypes
import ctypes.util
import json
import os
import re
import sys
import unicodedata
import wave

import numpy
import sherpa_onnx


def threads():
    return max(1, min(8, (os.cpu_count() or 2) // 2))


def samples(path):
    with wave.open(path) as reader:
        return numpy.frombuffer(reader.readframes(reader.getnframes()), numpy.int16).astype(numpy.float32) / 32768


def speakers(sound, parts, voices, count):
    """Who speaks when, as [start, end, number]."""
    config = sherpa_onnx.OfflineSpeakerDiarizationConfig(
        segmentation=sherpa_onnx.OfflineSpeakerSegmentationModelConfig(pyannote=sherpa_onnx.OfflineSpeakerSegmentationPyannoteModelConfig(model=parts), num_threads=threads()),
        embedding=sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=voices, num_threads=threads()),
        clustering=sherpa_onnx.FastClusteringConfig(num_clusters=int(count) or -1, threshold=.5), min_duration_on=.2, min_duration_off=.5)
    if not config.validate():
        raise ValueError("The speaker models cannot be read")
    result = sherpa_onnx.OfflineSpeakerDiarization(config).process(samples(sound))
    return [[round(part.start, 3), round(part.end, 3), part.speaker] for part in result.sort_by_start_time()]


def sounds(language):
    """A function that turns text into the sounds a voice was trained on, one list of characters for each sentence."""
    try:
        library = ctypes.CDLL(ctypes.util.find_library("espeak-ng") or "libespeak-ng.so.1")
    except OSError:
        raise SystemExit("Reading aloud needs espeak-ng, which is not installed") from None
    library.espeak_TextToPhonemes.restype = ctypes.c_char_p
    library.espeak_TextToPhonemes.argtypes = (ctypes.POINTER(ctypes.c_void_p), ctypes.c_int, ctypes.c_int)
    if library.espeak_Initialize(2, 0, None, 0) < 0 or library.espeak_SetVoiceByName(language.encode()) != 0:
        raise ValueError(f"The language {language} cannot be read aloud here")

    def convert(text):
        data = ctypes.create_string_buffer(text.replace("\0", " ").encode("utf-8"))
        begin = ctypes.addressof(data)
        rest, found, sentence = ctypes.c_void_p(begin), [], ""
        while rest.value:
            before = rest.value
            # 1: the text is UTF-8. 2: the answer is in the international phonetic alphabet.
            clause = (library.espeak_TextToPhonemes(ctypes.byref(rest), 1, 2) or b"").decode("utf-8", "replace")
            read = data.raw[before - begin:(rest.value or begin + len(data) - 1) - begin].decode("utf-8", "ignore")
            # It leaves out punctuation, which the voice needs for its melody. "(en)" marks a word in another language.
            # Version 1.51 writes "??" for the vowel and r of the German "kurz".
            sentence += re.sub(r"\([a-z-]+\)", "", clause).replace("??", "\u028a\u027e")
            # The library looks one character ahead before it ends a clause.
            mark = re.search(r"([.!?,;:\u2026])[^\w.!?,;:\u2026]*\w?$", read)
            mark = (mark[1] if mark else ".").replace("\u2026", ".")
            if mark in ".!?" or not rest.value:
                if sentence.strip():
                    found.append(list(map(ord, unicodedata.normalize("NFD", sentence.strip() + mark))))
                sentence = ""
            else:
                sentence += mark + " "
        return found
    return convert


def speak(voice, texts, target, speed):
    """Read lists of paragraphs into one WAV file. Gives the second at which each list starts, and the end."""
    model = next(name for name in sorted(os.listdir(voice)) if name.endswith(".onnx"))
    engine = sherpa_onnx.OfflineTts(sherpa_onnx.OfflineTtsConfig(model=sherpa_onnx.OfflineTtsModelConfig(
        vits=sherpa_onnx.OfflineTtsVitsModelConfig(model=os.path.join(voice, model), tokens=os.path.join(voice, "tokens.txt"), data_dir=os.path.join(voice, "espeak-ng-data")), num_threads=threads())))
    with open(texts, encoding="utf-8") as file:
        sections = json.load(file)
    with open(os.path.join(voice, model + ".json"), encoding="utf-8") as file:
        convert = sounds(json.load(file)["espeak"]["voice"])
    rate, starts, written = engine.sample_rate, [], 0
    with open(target, "wb") as raw, wave.open(raw, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(rate)
        for paragraphs in sections:
            starts.append(written / rate)
            for text in paragraphs:
                settings = sherpa_onnx.GenerationConfig()
                settings.speed = float(speed)
                settings.phoneme_codepoints = convert(text)
                if not settings.phoneme_codepoints:
                    continue
                made = numpy.asarray(engine.generate(text, settings).samples, numpy.float32)
                made = numpy.concatenate((made, numpy.zeros(rate * 2 // 5, numpy.float32)))
                writer.writeframesraw((numpy.clip(made, -1, 1) * 32767).astype(numpy.int16).tobytes())
                written += len(made)
            writer.writeframesraw(bytes(2 * rate))
            written += rate
    return [*starts, written / rate]


def separate(models, source, folder, piece=30, shared=1):
    """Take a stereo WAV file apart into voices.wav and music.wav, in pieces that fade into each other."""
    engine = sherpa_onnx.OfflineSourceSeparation(sherpa_onnx.OfflineSourceSeparationConfig(model=sherpa_onnx.OfflineSourceSeparationModelConfig(
        spleeter=sherpa_onnx.OfflineSourceSeparationSpleeterModelConfig(vocals=os.path.join(models, "vocals.fp16.onnx"), accompaniment=os.path.join(models, "accompaniment.fp16.onnx")), num_threads=threads())))
    with open(source, "rb") as raw:
        # Written by FFmpeg as RIFF or, when it is long, RF64, which the wave module does not know.
        head = raw.read(1 << 16)
        begin = head.index(b"data") + 8
        frames, rate = (os.path.getsize(source) - begin) // 4, 44100
        raw.seek(begin)
        writers = [wave.open(os.path.join(folder, name), "wb") for name in ("voices.wav", "music.wav")]
        for writer in writers:
            writer.setnchannels(2)
            writer.setsampwidth(2)
            writer.setframerate(rate)
        fade, kept, position, before = shared * rate, [None, None], 0, numpy.zeros((0, 2), numpy.float32)
        up = numpy.linspace(0, 1, fade, dtype=numpy.float32)[:, None]
        while position < frames:
            new = numpy.frombuffer(raw.read(piece * rate * 4), numpy.int16).reshape(-1, 2).astype(numpy.float32) / 32768
            position += len(new)
            sound, last = numpy.concatenate((before, new)), position >= frames
            size = len(sound)
            # The model needs some length to work with.
            padded = numpy.pad(sound, ((0, max(0, 6 * rate - size)), (0, 0)))
            stems = engine.process(rate, numpy.ascontiguousarray(padded.T)).stems
            for number, writer in enumerate(writers):
                made = numpy.asarray(stems[number].data, numpy.float32).T[:size]
                made = numpy.pad(made, ((0, size - len(made)), (0, 0)))
                if kept[number] is not None:
                    width = min(len(kept[number]), size)
                    made[:width] = kept[number][:width] * (1 - up[:width]) + made[:width] * up[:width]
                if not last:
                    made, kept[number] = made[:-fade], made[-fade:].copy()
                writer.writeframesraw((numpy.clip(made, -1, 1) * 32767).astype(numpy.int16).tobytes())
            before = sound[-fade:]
        for writer in writers:
            writer.close()
    return frames / rate


if __name__ == "__main__":
    print(json.dumps({"speakers": speakers, "speak": speak, "separate": separate}[sys.argv[1]](*sys.argv[2:])))
