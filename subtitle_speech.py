"""Offline PocketSphinx WAV-to-cues frontend. Run with a Python containing pocketsphinx."""
import json
import os
import sys
import wave
from pocketsphinx import Decoder

options={k:os.environ[v] for k,v in {"hmm":"HELLFILES_SPEECH_MODEL","lm":"HELLFILES_SPEECH_LM","dict":"HELLFILES_SPEECH_DICT"}.items() if v in os.environ}
decoder=Decoder(**options)
with wave.open(sys.argv[1],"rb") as audio:
    if audio.getframerate()!=16000 or audio.getsampwidth()!=2 or audio.getnchannels()!=1:
        raise ValueError("Expected 16kHz mono PCM")
    words=[]
    # Bound decoding memory on long recordings. Break first at silence when available.
    from pocketsphinx import Endpointer
    ep=Endpointer(sample_rate=16000)
    length=audio.getnframes()/16000
    offset=None
    def finish(start,end):
        decoder.end_utt()
        hypothesis=decoder.hyp()
        if hypothesis and hypothesis.hypstr.strip():
            words.append([start,end,hypothesis.hypstr.strip()])
    while block:=audio.readframes(ep.frame_bytes//2):
        full=len(block)==ep.frame_bytes
        speech=ep.process(block) if full else ep.end_stream(block)
        if speech:
            if offset is None:
                offset=ep.speech_start
                decoder.start_utt()
            decoder.process_raw(speech,False,False)
        if offset is not None and not ep.in_speech:
            finish(offset,min(length,ep.speech_end or length))
            offset=None
    if offset is not None:
        finish(offset,length)
print(json.dumps(words))
