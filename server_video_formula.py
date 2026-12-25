"""Plan server video formula stages against the streams on the processing worker."""
import math
import re
import subprocess
from pathlib import Path

import compute
import native_builder as builder
import native_media
import native_tmdb


def unsupported(data):
    if str(data.get("LookupMethod") or "None").lower() not in ("0","none","movie","tvshow"):
        return "Choose None, Movie or TVShow for metadata lookup"
    if not all(isinstance(data.get(key),dict) for key in ("Video","Audio","Subtitle")):
        return "Video formulas require video, audio and subtitle settings"
    video = data["Video"]
    profiles = video.get("Profiles",[])
    if not isinstance(profiles,list) or any(not isinstance(p,dict) for p in profiles):
        return "Video profiles must be an array of profiles"
    for profile in profiles:
        height = profile.get("MaximumHeight", 0)
        if type(height) is not int or height < 0:
            return "Enter a nonnegative maximum video height"
        if profile.get("UseMaxHourlySize") and not video.get("CopyVideo"):
            cap = profile.get("MaxHourlySizeMB",1000)
            if type(cap) not in (int,float) or not math.isfinite(cap) or cap <= 0:
                return "Enter a positive maximum size per hour"
    if data.get("Container") not in builder.CONTAINERS:
        return "Unsupported video container"
    subtitle = data["Subtitle"]
    if str(subtitle.get("ProcessMode","Copy")).lower() not in ("copy","process","remove","0","1","2","3"):
        return "Choose Copy, Process or Remove for subtitle processing"
    languages = subtitle.get("Languages") or []
    if not isinstance(languages,list) or any(not isinstance(lang,str) for lang in languages):
        return "Subtitle languages must be a list of language names or codes"
    return ""


def choose_profile(settings, width, height):
    if settings.get("CopyVideo"):
        return None
    level = next((n for n,w,h in ((5,3700,2060),(4,2400,1300),(3,1800,1000),(2,1200,680))
                  if width > w or height >= h),1)
    best, fallback, best_level = None, None, -1
    for profile in settings.get("Profiles") or []:
        value = profile.get("Resolution")
        label = str(value).lower()
        if label.startswith(("auto","any","0")):
            if fallback is None:
                fallback = profile
            continue
        rank = next((i for i,pattern in enumerate(("sd","720","1080|fullhd|fhd","1440|qhd|2k","4k|2160|uhd"),1)
                     if value == i or re.search(pattern,label)),0)
        if best_level < rank <= level:
            best, best_level = profile, rank
    return fallback if best is None else best


def companion_sizes(duration, audio_rates, subtitles):
    audio_bps = sum(rate * 1000 if rate < 10000 else rate for rate in audio_rates)
    subtitle_bytes = sum(math.floor(duration / 3600 * 25 * 1024**2 + .5)
                         if re.search("pgs|hdmv|dvd|vobsub",track["codec"],re.I) else 50 * 1024
                         for track in subtitles)
    return math.floor(audio_bps * duration / 8 + .5), subtitle_bytes


def target_bitrate(profile, container, duration, audio_rates, subtitles):
    if str(profile.get("BitrateMode")).lower() != "totalsize":
        return int(profile.get("Bitrate",5000))
    size = float(profile.get("BitrateSizeMb") or 0)
    if size < 1 or not math.isfinite(size) or not math.isfinite(duration) or duration <= 0:
        raise ValueError("Target size and media duration must be positive")
    size *= 1_000_000
    overhead = {"mp4":.006,"m4v":.006,"mov":.007}.get(container,.015)
    audio_bytes, subtitle_bytes = companion_sizes(duration,audio_rates,subtitles)
    available = size - math.floor(size * overhead + .5) - audio_bytes - subtitle_bytes
    if available < 1:
        raise ValueError("Audio, subtitles and container overhead exceed the target size")
    return max(100,math.floor(available * 8 / (1000 * duration) + .5))


def codec_name(value):
    value = str(value).lower()
    if re.search("hevc|265",value):
        if re.search(r"10\s*bit|10b",value):
            return "h265 10BIT"
        return "h265 8BIT" if re.search(r"8\s*bit|8b",value) else "h265"
    if value.startswith("av1"):
        return "av1 10BIT" if "10" in value else "av1"
    return "h264" if re.search("avc|264",value) else value


def subtitle_stages(data, variables, titles, *, draftboard_upload=False):
    settings = data["Subtitle"]
    mode = str(settings.get("ProcessMode","Copy")).lower()
    if mode in ("remove","2","3"):
        yield builder.TRACK_REMOVER, {"stream_type":"Subtitle","custom_track_selection":False,"track_selection_options":[]}
        return

    has_compute = compute.configured()
    requires_ocr = settings.get("RequireImageOcr") is True
    plan = variables[builder.STATE]
    if draftboard_upload and not requires_ocr:
        # The pinned Draftboard runner extracts image subtitles through the SUP muxer.
        plan["bitmap_subtitle_container"] = "sup"

    def has_bitmap_subtitles():
        return any(track["kind"] == "subtitle" and builder.is_image_subtitle(track["codec"])
                   for track in plan["streams"])

    if requires_ocr and not has_compute and has_bitmap_subtitles():
        raise ValueError("Configure the Workshop to convert DVD bitmap subtitles to text.")
    if has_compute:
        yield builder.SUBTITLE_LANGUAGE, {}
    yield builder.LANGUAGE, {"stream_type":"Subtitle","language":data.get("DefaultLanguage","")}
    languages = settings.get("Languages") or []
    if not settings.get("CopySubtitles"):
        # Remote Draftboard uses the basic subtitle route when generation is off.
        use_resolver = settings.get("GenerateIfMissing") or (languages and not draftboard_upload)
        if has_compute and use_resolver:
            model = {"languages":languages,"remove_others":True,
                     "convert_image_subtitles":bool(settings.get("ConvertImageSubtitles"))}
            if mode in ("process","1"):
                types = str(settings.get("Types",3)).lower()
                mask = int(types) if types.isdecimal() else 0
                model.update(type_standard=bool(mask & 1 or "standard" in types),
                             type_forced=bool(mask & 2 or "force" in types),
                             type_sdh=bool(mask & 4 or "sdh" in types))
                default = str(settings.get("DefaultTrack") or "").lower()
                model["default_track"] = "first" in default or "force" in default
                model["default_forced"] = "force" in default
                model["default_language"] = (settings.get("DefaultTrackLanguage") or "").replace(","," ").replace(";"," ").split()
                if settings.get("StandardizeSubtitles"):
                    variables["SetSubtitleCodec"] = "mov_text" if data["Container"] == "mp4" else "srt"
            yield builder.RESOLVE_SUBTITLE, model
        else:
            if languages:
                yield builder.REMOVE, {"stream_type":"Subtitle","languages":languages,"not_matching":True}
            elif draftboard_upload and not requires_ocr:
                yield builder.TRACK_REMOVER, {"stream_type":"Subtitle","custom_track_selection":False,
                                              "track_selection_options":[]}
            if has_compute and settings.get("ConvertImageSubtitles"):
                yield builder.IMAGE_SUBTITLE, {"convert_all":True}
    if requires_ocr and has_bitmap_subtitles():
        raise ValueError("The Workshop could not convert the selected DVD bitmap subtitles.")
    variables["SetSubtitleTitleFormat"] = settings.get("TitleFormat")
    yield builder.TITLES, {**titles,"stream_type":"Subtitle"}


EXECUTE = {"hardware_decoding":"auto","strictness":"experimental","keep_model":True,"refresh_metadata":True}
MODES = {"balanced":0,"fastscan":1,"thorough":2}
QUALITIES = {"acceptable":-2,"fair":-1,"good":0,"excellent":1,"lossless":2}


def optimize_model(profile):
    mode = profile.get("OptimizeMode","Balanced")
    quality = profile.get("OptimizeQuality","Good")
    return {"mode":MODES.get(str(mode).lower(),mode),"quality":QUALITIES.get(str(quality).lower(),quality),
            "codec":profile.get("Codec","hevc"),"encoder":profile.get("Encoder") or "",
            "force_codec":True,"encoder_speed":-1,"max_size_percent":90}


class RemuxOriginalVideo(str):
    """Copy the first source video and the processed audio, subtitles and data."""
    optimization = None

    def __new__(cls, original, container):
        operation = super().__new__(cls,"Remux Original Video Stream")
        operation.original = original
        operation.container = container
        return operation

    def run(self,src,dst,name):
        from media_ops import INPUT_OPTIONS
        args = ["ffmpeg","-nostdin","-hide_banner","-v","error","-fflags","+genpts",
                *INPUT_OPTIONS,"-i",self.original,*INPUT_OPTIONS,"-i",str(src),
                "-map","0:v:0","-map","1:a?","-map","1:s?","-map","1:d?","-c","copy",
                "-f",builder.CONTAINERS[self.container],str(dst)]
        result = subprocess.run(args,capture_output=True,timeout=3600)
        if result.returncode:
            raise ValueError("Original video remux failed: "+result.stderr.decode(errors="replace")[-1000:])
        return name


def hourly_size(size, duration):
    return math.floor(size * 3600 * 100 / (1024**2 * duration) + .5) / 100 if duration > 0 else 0


def limit_size(profile, variables, duration, audio_bytes, subtitle_bytes):
    from graph import ORIGINAL_FILE
    plan = variables[builder.STATE]
    if "working_path" not in plan:
        return
    limit = profile.get("MaxHourlySizeMB",1000)
    optimized = str(profile.get("EncodingMethod","Optimized")).lower() in ("optimized","0")
    level = optimize_model(profile)["quality"] if optimized else 0
    tried = set()
    while hourly_size(Path(plan["working_path"]).stat().st_size,duration) > limit:
        previous = variables.get("OptimizedValue")
        if previous:
            tried.add(previous)
        if level <= -2:
            remaining = max(0,limit-hourly_size(audio_bytes,duration)-hourly_size(subtitle_bytes,duration))
            bitrate = max(250,math.floor(remaining * 8192 / 3600 + .5))
            yield builder.VIDEO, {"codec":"h265","encoder":"","bitrate":bitrate}
            yield builder.EXECUTOR, EXECUTE
            break
        level -= 1
        # The retry element has its own HEVC and balanced-mode defaults.
        if plan.get("draftboard_video_formula") and not optimized:
            plan["draftboard_retry_sample"] = plan["working_path"]
        try:
            yield builder.OPTIMIZED, {**optimize_model({}),"quality":level}
        finally:
            plan.pop("draftboard_retry_sample", None)
        value = variables.get("OptimizedValue")
        if value and value in tried:
            continue
        yield builder.EXECUTOR, EXECUTE
        if plan.get("draftboard_video_formula"):
            # A new retry renders once and advances directly to the original-size comparison.
            break

    yield native_media.COMPARE_SIZE, {}
    original, current = variables["fscOriginalSize"], variables["fscWorkingFileSize"]
    if current <= original or not optimized:
        return
    strategy = str(profile.get("LargerFileStrategy", "Accept")).lower()
    if plan.get("draftboard_video_formula"):
        strategy = {"0": "accept", "1": "targetbitrate", "2": "remuxvideo", "3": "keeporiginal"}.get(strategy, strategy)
    if "original" in strategy:
        yield ORIGINAL_FILE, {}
    elif "remux" in strategy:
        yield RemuxOriginalVideo(plan["path"],plan["ext"]), {}
        yield native_media.READ_INFO, {}
    elif "bitrate" in strategy:
        if duration <= 0:
            raise ValueError("A positive media duration is required to target a smaller file")
        available = math.floor(max(0,original-audio_bytes-subtitle_bytes) * .85 + .5)
        rate = max(100,math.floor(available * 8 / (1000 * duration) + .5))
        yield builder.VIDEO, {"codec":codec_name(profile.get("Codec","hevc")),
                              "encoder":profile.get("Encoder") or "","bitrate":rate}
        yield builder.EXECUTOR, EXECUTE


def stages(data, variables, *, draftboard_upload=False):
    reason = unsupported(data)
    if reason:
        raise ValueError(reason)
    yield native_media.VIDEO_FILE, {}
    lookup = str(data.get("LookupMethod") or "").lower()
    if lookup == "movie":
        yield native_tmdb.MOVIE, {"use_folder_name":True,"use_spoken_language":False}
    elif lookup == "tvshow":
        yield native_tmdb.TV, {"use_folder_name":True}
    yield builder.START, {}
    plan = variables[builder.STATE]
    if draftboard_upload:
        plan["draftboard_video_formula"] = True
    video = next((s for s in plan["streams"] if s["kind"]=="video" and not s["picture"]),None)
    if video is None:
        raise ValueError("Video formula requires a video stream")
    original_audio = [s["bitrate"] for s in plan["audio_order"]]
    if data.get("TrimSilence"):
        yield builder.TRIM, {"minimum_silence_duration":5,"silence_threshold_db":-30}
    audio = data["Audio"]
    language = data.get("DefaultLanguage","")
    if audio.get("SetMissingLanguages",True) and compute.configured():
        yield builder.DETECT_AUDIO_LANGUAGE, {"max_samples":5,"sample_duration_seconds":60,"min_split_duration_seconds":180}
    yield builder.LANGUAGE, {"stream_type":"Audio","language":language}
    if not audio.get("CopyAudio"):
        levels = {"off":0,"nightmode":1,"cinema":2,"standard":3}
        profiles = []
        for entry in audio.get("Profiles",[]):
            mode = entry.get("NormalizationMode",0)
            profiles.append({**entry,"NormalizationMode":levels.get(str(mode).lower(),mode)})
        variables["SetAudioProfiles"] = profiles
        yield builder.AUDIO_PROFILER, {}
    titles = {"format":"lang / codec / channels","separator":" / ","commentary_format":"Commentary"}
    variables["SetAudioTitleFormat"] = audio.get("TitleFormat")
    yield builder.TITLES, {**titles,"stream_type":"Audio"}
    yield from subtitle_stages(data,variables,titles,draftboard_upload=draftboard_upload)
    profile = choose_profile(data["Video"],video["width"],video["height"])
    check_size = profile is not None and profile.get("UseMaxHourlySize") is True
    if profile is not None:
        if draftboard_upload:
            method = str(profile.get("EncodingMethod", "Optimized"))
            bitrate_mode = str(profile.get("BitrateMode", "Fixed"))
            profile = {**profile, "EncodingMethod": {"0": "Quality", "1": "Bitrate", "2": "Optimized"}.get(method, method),
                       "BitrateMode": {"0": "Fixed", "1": "TotalSize"}.get(bitrate_mode, bitrate_mode)}
        container = data["Container"]
        plan["dirty"] |= plan["ext"] != container
        plan["ext"] = container
        tracks = [s for s in plan["streams"] if s is video or s["kind"] != "video" or s["picture"]]
        plan["dirty"] |= len(tracks) != len(plan["streams"])
        plan["streams"] = tracks
        fps = video.get("parsed_fps") or 0
        desired = profile.get("FrameRate") or 0
        if desired > 0 and (fps / 100 if fps > 200 else fps) - desired > .5:
            yield builder.SET_FPS, {"fps":desired,"only_if_higher":True}
        if profile.get("CropBlackBars"):
            yield builder.CLUSTER_CROP, {"detection_mode":"Default","analysis_frames":15,"min_crop_difference":10,
                                        "consistency_threshold":65,"significant_alternative_crop_percent":30}
        scaled = profile.get("ScaledResolution")
        if profile.get("MaximumHeight"):
            yield builder.SCALER, {"resolution": f"-2:{profile['MaximumHeight']}"}
        elif scaled and str(scaled).lower() not in ("automatic","auto","0"):
            variables["SetVideoResolution"] = scaled
            yield builder.SCALER, {"resolution":"3840:-2","force":False,"only_if_larger":False}
        method = str(profile.get("EncodingMethod","Optimized")).lower()
        codec = codec_name(profile.get("Codec","hevc"))
        encoder = profile.get("Encoder") or ""
        if method in ("bitrate","2"):
            rate = target_bitrate(profile,container,float(variables.get("video_info.duration") or plan["duration"]),
                                  original_audio,[s for s in plan["streams"] if s["kind"]=="subtitle"])
            kbps = math.floor(video["bitrate"] / 1000 + .5)
            compatible = codec_name(video["codec"]).split()[0] == codec.split()[0]
            filters = video.get("crop") or video.get("scaling") or (not draftboard_upload and video.get("fps_filter"))
            if filters or not compatible or not 0 < kbps <= math.floor(rate * 1.1 + .5):
                yield builder.VIDEO, {"codec":codec,"encoder":encoder,"bitrate":rate}
            else:
                check_size = False
        elif method in ("quality","1"):
            yield builder.SIMPLE, {"codec":codec,"encoder":encoder,"quality":profile.get("Quality",7),
                                   "speed":profile.get("Speed",3)}
        elif method in ("optimized","0"):
            yield builder.OPTIMIZED, optimize_model(profile)
        else:
            raise ValueError("Unknown video formula encoding method")
    duration = float(variables.get("video_info.duration") or plan["duration"])
    yield builder.EXECUTOR, EXECUTE
    if check_size:
        subtitles = [s for s in plan["streams"] if s["kind"] == "subtitle"]
        yield from limit_size(profile,variables,duration,*companion_sizes(duration,original_audio,subtitles))


def execution_plans(data, variables, *, draftboard_upload=False):
    from interchange import NATIVE_TYPES
    for index,(kind,model) in enumerate(stages(data,variables,draftboard_upload=draftboard_upload),1):
        key = str(index)
        if isinstance(kind,RemuxOriginalVideo):
            node = {"id":key,"op":kind,"next":None}
        else:
            outputs = NATIVE_TYPES[kind][2]
            node = {"id":key,"native":kind,"model":model,"ports":{str(port):None for port in range(1,outputs+1)}}
        yield {"start":key,"nodes":[node]}
