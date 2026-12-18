# Subtitle processing

Each operation runs on the processing node. Set `HELLFILES_COMPUTE_URL` and `HELLFILES_COMPUTE_TOKEN` on that node to delegate processing to the authenticated compute worker. Configure tool paths, models and languages on the machine doing the computation. Start the worker with `python3 compute.py --port 8790`. Its listener binds to loopback. The client accepts HTTPS or an HTTP loopback tunnel.

| Flow operation | Input | Output |
| --- | --- | --- |
| Recognize subtitle image text | Single subtitle image | UTF-8 plain text |
| OCR PGS subtitles to SRT | Blu-ray SUP or a container whose first subtitle track is PGS | Timed UTF-8 SubRip captions |
| Transcribe audio to SRT | First audio stream of supported media | Timed UTF-8 SubRip captions |
| Identify subtitle text language | UTF-8 text, SRT or WebVTT captions | JSON with language and confidence |

## Image OCR and text language identification

OCR uses Tesseract when present. `HELLFILES_TESSERACT` can point to its executable, and `HELLFILES_OCR_LANGUAGE` selects its installed language data. Otherwise macOS Vision provides OCR with `HELLFILES_VISION_LANGUAGE` (default `en-US`).

Build the helper from the Hellfiles runtime directory:

```sh
mkdir -p "$HOME/.local/share/hellfiles/tools"
xcrun clang -fobjc-arc -framework Foundation -framework Vision -framework NaturalLanguage subtitle_macos.m -o "$HOME/.local/share/hellfiles/tools/subtitle-macos"
```

Use `HELLFILES_SUBTITLE_MACOS` for an alternate OCR helper path. Text language identification runs offline with the bundled FastText model on 64-bit macOS, Linux, and Windows. The local operation reports the language and confidence, or `und` when the detector has insufficient confidence. A Forge Subtitle Identification task returns the language code on success and reports an identification failure for unclassified subtitles.

The PGS reader supports single, uncropped subtitle objects with explicit display start and end times. Compound objects, cropped compositions, DVD VobSub and burned-in captions are outside current coverage.

## Offline speech transcription

The default backend uses a Python interpreter containing PocketSphinx and its English language model. Set `HELLFILES_SPEECH_PYTHON` to that interpreter. The default is `~/.local/share/hellfiles/tools/subtitle-speech/bin/python`. For a different acoustic model, language model and matching pronunciation dictionary, configure `HELLFILES_SPEECH_MODEL`, `HELLFILES_SPEECH_LM` and `HELLFILES_SPEECH_DICT`. Recognition quality depends on the model and the recording.

Alternatively, configure `HELLFILES_WHISPER_MODEL` to an existing whisper.cpp GGML model and `HELLFILES_WHISPER_CLI` to the local whisper-cli executable. `HELLFILES_WHISPER_LANGUAGE` defaults to `auto`. FFmpeg decodes audio to 16 kHz mono PCM. Neither backend downloads a model at runtime.
