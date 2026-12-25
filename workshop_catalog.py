"""Workshop task identities, manual inputs and service settings."""
import math

from workshop_llm import endpoint
from uuid import UUID


def field(key, label, kind, **options):
    return {"key":key,"label":label,"kind":kind,**options}


MEDIA = field("FileGuid","Media file","file",required=True)
SRT = field("SrtContent","Subtitle text","subtitle",required=True)
TASKS = {
    "audionormalization": ("AudioNormalization","Audio normalization",4,[
        MEDIA,field("TargetLoudness","Integrated loudness (LUFS)","number",value=-24,min=-70,max=-5,step="any"),
        field("TruePeakMax","True peak (dBTP)","number",value=-2,min=-9,max=0,step="any"),
        field("LoudnessRange","Loudness range (LU)","number",value=7,min=1,max=50,step="any")]),
    "computevmaf": ("ComputeVmaf","Compute VMAF",2,[
        field("SourceFileGuid","Reference video","file",required=True),
        field("TranscodedFileGuid","Encoded video","file",required=True),
        field("VmafFps","Samples per second","number",value=0,min=0,max=240),
        field("FourK","4K model","check",value=False),
        field("PixelFormat","Pixel format","text",value="",maxLength=128)]),
    "generatesubtitles": ("GenerateSubtitles","Generate subtitles",2,[
        MEDIA,field("SourceLanguage","Source language hint","text",maxLength=16),
        field("FullSubtitles","Full subtitles","check",value=False),
        field("ForceSubtitles","Forced subtitles","check",value=False),
        field("TranslateLanguage","Target subtitle language","text",value="",maxLength=16)]),
    "imagesubtitleconverter": ("ImageSubtitleConverter","Convert bitmap subtitles",2,[
        field("FileGuid","Bitmap subtitle file","file",required=True),
        field("Language","Subtitle language","text",value="eng",maxLength=10)]),
    "subtitleidentification": ("SubtitleIdentification","Identify subtitle language",4,[SRT]),
    "subtitlesync": ("SubtitleSync","Synchronize subtitles",2,[
        MEDIA,field("SubtitleContent","Subtitle text","subtitle",required=True),
        field("Format","Subtitle format","select",value="srt",choices=["srt","ass","ssa"]),
        field("MaxOffsetSeconds","Maximum offset (seconds)","number",value=0,min=0,max=600),
        field("FixFramerate","Correct frame rate","check",value=True)]),
    "subtitletranslator": ("SubtitleTranslator","Translate subtitles",2,[
        SRT,field("SourceLanguageCode","Source language","text",value="",required=True,maxLength=10),
        field("TargetLanguageCode","Target language","text",value="",required=True,maxLength=10)]),
    "detectlanguage": ("DetectLanguage","Identify audio language",2,[
        MEDIA,field("SourceLanguage","Source language hint","text",maxLength=16)]),
}


def models(data):
    root = data / "faster-whisper"
    if not root.is_dir():
        return []
    return sorted(path.name for path in root.iterdir() if not path.is_symlink() and (
        path.is_file() and path.suffix==".bin" or path.is_dir() and all(
            (path/name).is_file() for name in ("model.bin","config.json","tokenizer.json"))))


def setting_fields(kind, data, providers=()):
    fields = [field("concurrency","Concurrent tasks","number",value=TASKS[kind][2],min=0,max=32)]
    if kind == "computevmaf":
        fields.append(field("threads","VMAF threads","number",value=1,min=0,max=100))
    if kind == "subtitlesync":
        fields.extend([
            field("vad","Voice activity detector","select",value="webrtc",choices=["webrtc","auditok","silero"]),
            field("offset","Default offset (seconds)","number",value=60,min=5,max=600),
            field("verbose","Verbose debug output","check",value=False)])
    if kind in ("generatesubtitles","detectlanguage"):
        installed = models(data)
        labels = {name:f"{name} (Faster-Whisper)" for name in installed if (data/"faster-whisper"/name).is_dir()}
        if kind == "detectlanguage":
            labels[""] = "Use Generate subtitles model (small by default)"
        fields.extend([
            field("model","Local Whisper model","select",value="",choices=["",*installed],choiceLabels=labels),
            field("device","Faster-Whisper device","select",value="cpu",choices=["cpu","cuda","auto"]),
            field("compute_type","Faster-Whisper precision","select",value="default",
                  choices=["default","int8","int8_float16","float16","float32"])])
        if kind == "generatesubtitles":
            fields.extend([
                field("transcription_engine","Transcription engine","select",value="faster-whisper",
                      choices=["faster-whisper","whisper-asr"]),
                field("whisper_asr_url","External Whisper ASR URL","text",value="",maxLength=2000),
                field("whisper_asr_timeout","Whisper ASR timeout (minutes)","number",value=60,min=1,max=1440),
                field("verbose","Include transcription diagnostics","check",value=False),
            ])
    if kind=="subtitletranslator":
        labels = {"":"Installed offline models",**{p["id"]:p["name"] for p in providers}}
        fields.extend([
            field("provider","Translation provider","select",value="",choices=list(labels),choiceLabels=labels),
            field("batch","Cues per request","number",value=15,min=5,max=30,required=True),
            field("before","Context cues before","number",value=5,min=0,max=10,required=True),
            field("after","Context cues after","number",value=5,min=0,max=10,required=True)])
    if kind=="imagesubtitleconverter":
        labels = {p["id"]:p["name"] for p in providers}
        fields.extend([
            field("provider","Vision provider","select",value="",choices=["",*labels],
                  choiceLabels={"":"Installed OCR",**labels}),
            field("fallback_provider","Fallback vision provider","select",value="",choices=["",*labels],
                  choiceLabels={"":"None",**labels}),
            field("fallback_local","Try installed OCR after configured providers","check",value=True)])
    return fields


def defaults(kind, data):
    return {item["key"]:item["value"] for item in setting_fields(kind,data)}


def manual(kind, values):
    if not isinstance(kind,str) or kind not in TASKS or not isinstance(values,dict):
        raise ValueError("Choose a Workshop task type and inputs")
    name, label, _, fields = TASKS[kind]
    result = {spec["key"]:spec["value"] for spec in fields if "value" in spec} | values
    if set(result) - {spec["key"] for spec in fields}:
        raise ValueError("Unknown Workshop task input")
    for spec in fields:
        key, input_kind = spec["key"], spec["kind"]
        value = result.get(key)
        if value is None and not spec.get("required"):
            continue
        valid = True
        if input_kind=="file":
            try:
                result[key] = str(UUID(value))
            except (TypeError,ValueError,AttributeError):
                valid = False
        elif input_kind=="number":
            valid = (type(value) in (int,float) and spec["min"]<=value<=spec["max"] and math.isfinite(value)
                     and (spec.get("step")=="any" or type(value) is int))
        elif input_kind=="check":
            valid = type(value) is bool
        elif input_kind=="select":
            valid = value in spec["choices"]
        else:
            limit = spec.get("maxLength",16*1024**2)
            valid = isinstance(value,str) and len(value.encode())<=limit and (value.strip() or not spec.get("required"))
        if not valid:
            raise ValueError(f'Enter a valid {spec["label"].lower()}')
    return name,label,result


def update(kind, values, data, providers=()):
    if not isinstance(kind,str) or kind not in TASKS or not isinstance(values,dict):
        raise ValueError("Choose a Workshop task type and settings")
    specs = {field["key"]:field for field in setting_fields(kind,data,providers)}
    if set(values) - specs.keys():
        raise ValueError("Unknown Workshop task setting")
    for key,value in values.items():
        spec = specs[key]
        if spec["kind"] == "number" and (type(value) is not int or not spec["min"] <= value <= spec["max"]):
            raise ValueError(f'{spec["label"]} must be from {spec["min"]} to {spec["max"]}')
        if spec["kind"] == "select" and value not in spec["choices"]:
            raise ValueError(f'Select a valid {spec["label"].lower()}')
        if spec["kind"] == "check" and type(value) is not bool:
            raise ValueError(f'Select whether to {spec["label"].lower()}')
        if key == "whisper_asr_url":
            if not isinstance(value, str):
                raise ValueError("Enter the Whisper ASR base URL")
            value = value.strip().rstrip("/")
            if value:
                endpoint(value)
            values = values | {key:value}
    return values
