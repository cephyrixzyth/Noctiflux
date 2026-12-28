# Subtitle processing

Each operation runs on the processing node. Set `NOCTIFLUX_COMPUTE_URL` and `NOCTIFLUX_COMPUTE_TOKEN` on that node to delegate processing to the authenticated compute worker. Configure tool paths, models and languages on the machine doing the computation. Start the worker with `python3 compute.py --port 8790`. Its listener binds to loopback. The client accepts HTTPS or an HTTP loopback tunnel.

| Flow operation | Input | Output |
| --- | --- | --- |
| Recognize subtitle image text | Single subtitle image | UTF-8 plain text |
| OCR PGS subtitles to SRT | Blu-ray SUP or a container whose first subtitle track is PGS | Timed UTF-8 SubRip captions |
| Transcribe audio to SRT | First audio stream of supported media | Timed UTF-8 SubRip captions |
| Identify subtitle text language | UTF-8 text, SRT or WebVTT captions | JSON with language and confidence |

## Image OCR and text language identification

OCR uses Tesseract when present. `NOCTIFLUX_TESSERACT` can point to its executable, and it reads each track in the track's own language, or the language chosen for a Workshop task, when that language data is installed. The Docker image has English, German, French, Spanish, Italian, Portuguese, Japanese, Korean and Chinese. `NOCTIFLUX_OCR_LANGUAGE` (default `eng`) is used when the language is unknown or its data is missing. Otherwise macOS Vision provides OCR with `NOCTIFLUX_VISION_LANGUAGE` (default `en-US`).

Build the helper from the Noctiflux runtime directory:

```sh
mkdir -p "$HOME/.local/share/noctiflux/tools"
xcrun clang -fobjc-arc -framework Foundation -framework Vision -framework NaturalLanguage subtitle_macos.m -o "$HOME/.local/share/noctiflux/tools/subtitle-macos"
```

Use `NOCTIFLUX_SUBTITLE_MACOS` for an alternate OCR helper path. Text language identification runs offline with the bundled FastText model on 64-bit macOS, Linux, and Windows. The local operation reports the language and confidence, or `und` when the detector has insufficient confidence. A Workshop Subtitle Identification task returns the language code on success and reports an identification failure for unclassified subtitles.

The PGS reader supports single, uncropped subtitle objects with explicit display start and end times. Compound objects, cropped compositions, DVD VobSub and burned-in captions are outside current coverage.

## Offline speech transcription

The default backend uses a Python interpreter containing PocketSphinx and its English language model. Set `NOCTIFLUX_SPEECH_PYTHON` to that interpreter. The default is `~/.local/share/noctiflux/tools/subtitle-speech/bin/python`. For a different acoustic model, language model and matching pronunciation dictionary, configure `NOCTIFLUX_SPEECH_MODEL`, `NOCTIFLUX_SPEECH_LM` and `NOCTIFLUX_SPEECH_DICT`. Recognition quality depends on the model and the recording.

Alternatively, configure `NOCTIFLUX_WHISPER_MODEL` to an existing whisper.cpp GGML model and `NOCTIFLUX_WHISPER_CLI` to the local whisper-cli executable. `NOCTIFLUX_WHISPER_LANGUAGE` defaults to `auto`. FFmpeg decodes audio to 16 kHz mono PCM. Neither backend downloads a model at runtime.
