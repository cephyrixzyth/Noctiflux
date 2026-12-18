"""Script-visible video metadata and FFmpeg Builder stream plans."""

import re
from copy import deepcopy

from native_builder_hardware import CROP_FILTER, SCALING_FILTER
from native_media import VideoTimeSpan, decoder_pixel_format, stream_bit_depth, tagged_stream_duration

STREAM_KINDS = ("video", "audio", "subtitle")
COLOR_DESCRIPTION = re.compile(r"\((tv|pc)(?:, ([a-z0-9-]+)(?:/([a-z0-9-]+)/([a-z0-9-]+))?)?[,)]")


def parsed_interlace(header):
    return bool(re.search(r"top first|bottom first|interlaced", header, re.I))


def stream_sources(tracks, descriptions, probe_streams, duration):
    """Record source descriptors before any builder steps change track options."""
    source = {}
    counts = dict.fromkeys(STREAM_KINDS, 0)
    for track in tracks:
        kind = track["kind"]
        if kind not in counts:
            continue
        index = track["index"]
        probe = probe_streams[index]
        header = descriptions.get(index, "").partition("\n")[0]
        # FFprobe uses [0][0][0][0] when there is no container codec tag.
        tag = probe.get("codec_tag_string", "") if kind == "video" else ""
        if tag == "[0][0][0][0]":
            tag = ""
        language = (track["source_language"] or "").lower()
        item = dict(Index=probe.get("position", index), TypeIndex=counts[kind], Title=track["source_title"],
                    Language=None if kind == "video" else ("" if language == "und" else language), Bitrate=track["bitrate"],
                    Codec=track["source_codec"], CodecTag=tag, IsImage=track["picture"],
                    IndexString=f"0:{index}", InputFileIndex=0, PixelFormat=None,
                    IsInterlaced=False, Is444=False, ColorSpace=None, ColorPrimaries=None,
                    ColorTransfer=None, ColorRange=None, Is422=False)
        if kind == "video":
            pix = track["pix"].lower()
            decoder_format = decoder_pixel_format(pix)
            bits = stream_bit_depth(header)
            profile, level = track.get("dv_profile") or 0, track.get("dv_level") or 0
            width, height = track["width"], track["height"]
            if min(width, height) < 100:
                width = height = 0
            item.update(HDR=track["hdr"], Bits=bits, Is10Bit=bits == 10, Is12Bit=bits == 12,
                        Width=width, Height=height, FramesPerSecond=track["parsed_fps"],
                        Duration=duration(track["duration"] or 0), DolbyVision=track["dolby_vision"],
                        DolbyVisionProfile=profile, DolbyVisionLevel=level,
                        DolbyVisionVersion=float(f"{profile}.{level}") if profile and level else 0,
                        PixelFormat=decoder_format, IsInterlaced=track["interlaced"],
                        Is444="yuv444" in pix, Is422=decoder_format == "p010le",
                        ColorSpace=track["color_space"], ColorPrimaries=track["color_primaries"],
                        ColorTransfer=track["transfer"], ColorRange=track["color_range"])
        elif kind == "audio":
            item.update(Channels=track["source_channel_layout"], Duration=duration(track["duration"]),
                        SampleRate=int(track["rate"] or 0), Default=track["source_default"])
        else:
            item.update(Forced=track["source_forced"], Default=track["source_default"],
                        HearingImpaired=track["hearing_impaired"])
        counts[kind] += 1
        source[index] = item
    return source


def duration_text(seconds):
    return str(VideoTimeSpan(seconds))


def source_model(path, tracks, descriptions, probe, report, bitrate, *, duration=duration_text):
    streams = {item["index"]: item for item in probe.get("streams", [])}
    originals = stream_sources(tracks, descriptions, streams, duration)
    chapters = [
        dict(Title=item.get("tags", {}).get("title", ""),
             Start=duration(float(item["start_time"])),
             End=duration(float(item["end_time"])))
        for item in probe.get("chapters", [])
    ]
    attachments = []
    for item in streams.values():
        if item["codec_type"] != "attachment":
            continue
        index = item["index"]
        tags = item.get("tags", {})
        attachments.append(dict(FileName=tags.get("filename", ""), MimeType=tags.get("mimetype", ""),
                                Index=item.get("position", index), TypeIndex=0, Title="", Language=None, Bitrate=0,
                                Codec=item.get("codec_name", "none"), CodecTag="", IsImage=False,
                                IndexString=f"0:{index}", InputFileIndex=0, PixelFormat=None,
                                IsInterlaced=False, Is444=False, ColorSpace=None, ColorPrimaries=None,
                                ColorTransfer=None, ColorRange=None, Is422=False))
    result = dict(FileName=str(path), Bitrate=bitrate, AlreadyProcessed="Created by Hellfiles" in report,
                  Chapters=chapters, Attachments=attachments)
    for kind in STREAM_KINDS:
        result[kind.title() + "Streams"] = [originals[track["index"]] for track in tracks if track["kind"] == kind]
    return result


def source_model_from_report(path, report, streams, blocks, bitrate_by_stream, durations, frame_rates, bitrate, *,
                             log=None):
    """Project the worker's FFmpeg header into the script-visible VideoInfo."""
    positions = {index: position for position, index in enumerate(blocks)}
    probe = []
    tracks = []
    for stream in streams:
        index, kind = stream["index"], stream["codec_type"]
        block = blocks[index]
        header = block.partition("\n")[0]
        tags, flags = stream["tags"], stream["disposition"]
        properties = dict(stream, position=positions[index])
        track = dict(index=index, kind=kind, source_title=tags.get("title", ""),
                     source_language=tags.get("language", ""), bitrate=0, source_codec=stream["codec_name"],
                     picture=False, source_default=flags.get("default", False))
        if kind == "video":
            tag = re.search(r": Video: [^(,]+\([^)]+\)[^(,]+\(([^)]+)\)", header)
            properties["codec_tag_string"] = tag[1].partition(" /")[0].strip() if tag else ""
            color = COLOR_DESCRIPTION.search(header)
            color_range, space, primaries, transfer = color.groups() if color else (None,) * 4
            ignored_colors = ("unknown", "progressive", "top", "bottom")
            if space in ignored_colors:
                space = None
            primaries = space if primaries is None else (None if primaries in ignored_colors else primaries)
            transfer = space if transfer is None else (None if transfer in ignored_colors else transfer)
            dovi = next(iter(stream.get("side_data_list", ())), None)
            track.update(bitrate=bitrate_by_stream.get(index, 0), picture=flags["attached_pic"],
                         pix=stream.get("pix_fmt", ""), width=stream["width"], height=stream["height"],
                         parsed_fps=frame_rates.get(index, 0), duration=durations.get(index),
                         hdr=stream.get("color_transfer") in ("arib-std-b67", "smpte2084"),
                         dolby_vision=dovi is not None, dv_profile=dovi["dv_profile"] if dovi else 0,
                         dv_level=dovi["dv_level"] if dovi else 0,
                         interlaced=parsed_interlace(header),
                         color_range=color_range, color_space=space, color_primaries=primaries, transfer=transfer)
        elif kind == "audio":
            sample_rate = re.search(r"[, ](\d+) ?hz\b", header, re.I)
            track.update(bitrate=bitrate_by_stream.get(index, 0), source_channel_layout=stream["parsed_channels"],
                         duration=tagged_stream_duration(block) or 0, rate=sample_rate[1] if sample_rate else 0)
        else:
            if track["source_codec"] == "none" and "Unknown/unsupported AVCodecID S_TEXT/WEBVTT" in report:
                track["source_codec"] = "webvtt"
            track.update(source_forced=flags.get("forced", False), hearing_impaired=flags.get("hearing_impaired", False))
        tracks.append(track)
        probe.append(properties)

    primary = next((track for track in tracks if track["kind"] == "video"), None)
    if primary and not primary["bitrate"] and bitrate > 0:
        from native_variables import Single

        audio_rate = Single(0)
        for track in tracks:
            if track["kind"] != "audio":
                continue
            measured = track["bitrate"]
            if measured <= 0:
                channels = Single(track["source_channel_layout"] or 2)
                measured = Single(channels * 64000)
                if log is not None:
                    log(f"Info: Audio stream #0:{track['index']} bitrate missing. "
                        f"Estimated audio bitrate at {round(Single(measured / 1000))} kbps ({channels} ch).")
            audio_rate = Single(audio_rate + measured)
        estimate = primary["bitrate"] = Single(max(0, bitrate - audio_rate))
        if log is not None:
            log(f"Info: Primary video stream #0:{primary['index']} bitrate not found in metadata. "
                f"Estimated video bitrate: {round(Single(estimate / 1000))} kbps "
                f"(Overall: {round(Single(bitrate / 1000))} kbps, "
                f"Audio Total: {round(Single(audio_rate / 1000))} kbps)")

    for index, block in blocks.items():
        match = re.match(r"[^\n]*?: Attachment: (\S+)", block)
        if match:
            tags = {key: value.strip() for key, value in
                    re.findall(r"(?m)^[ \t]+(filename|mimetype)[ \t]+:[ \t]*(.*)$", block)}
            probe.append(dict(index=index, position=positions[index], codec_type="attachment",
                              codec_name=match[1].rstrip(",").lower(), tags=tags))

    return source_model(path, tracks, blocks, {"streams": probe, "chapters": report_chapters(report)}, report, bitrate,
                        duration=VideoTimeSpan)


def report_chapters(report):
    chapter_text = re.search(r"(?ms)^[ \t]+Chapters:\s*(.*?)(?=^[ \t]+Stream #)", report)
    chapters = []
    if chapter_text:
        for chapter in re.split(r"(?m)^[ \t]*Chapter #\d+:\d+: ", chapter_text[1])[1:]:
            start = re.search(r"\bstart (\d+\.\d+)", chapter)
            end = re.search(r"\bend (\d+\.\d+)", chapter)
            first, last = (float(start[1]) if start else 0), (float(end[1]) if end else 0)
            if first or last:
                title = re.search(r"(?m)^[ \t]+title[ \t]+:[ \t]*(.*)$", chapter)
                chapters.append(dict(tags={"title": title[1].strip() if title else ""},
                                     start_time=first, end_time=last))
    return chapters


def scale_model(scale):
    fields = SCALING_FILTER.fullmatch(scale or "")
    if not fields:
        return scale
    pad_width = pad_height = None
    if fields[4]:
        width, height, *_ = fields[4].removeprefix("pad=").split(":")
        if not width.isdecimal() or not height.isdecimal():
            return scale
        pad_width, pad_height = int(width), int(height)
    return dict(ScaleWidth=int(fields[1]), ScaleHeight=int(fields[2]), ScaleFlags=fields[3],
                PadWidth=pad_width, PadHeight=pad_height)


def crop_model(crop):
    fields = CROP_FILTER.fullmatch(crop or "")
    if not fields:
        return crop
    return dict(Width=int(fields[1]), Height=int(fields[2]),
                X=int(fields[3]) if fields[3] is not None else None,
                Y=int(fields[4]) if fields[4] is not None else None)


def builder_language(track, source):
    if "new_lang" in track:
        return track["new_lang"]
    if "builder_language" in track:
        return track["builder_language"]
    return source["Language"] if source is not None else (track["lang"] or None)


def track_model(track, source, position, deleted, *, native_document=False):
    kind = track["kind"]
    codec = track.get("planned_codec") or track["codec"]
    options = track["opts"]
    filters = track.get("audio_filters", []) if kind == "audio" else track.get("filters", [])
    encoding = [token for key, value in options.items() for token in (f"-{key}", str(value))]
    flags_changed = track.get("script_forced_change", any(
        track.get(flag + "_changed") for flag in ("default", "forced", "hearing_impaired")))
    result = dict(Stream=source, Deleted=deleted, Index=source["TypeIndex"] if source else position,
                  Title=track["title"], Language=builder_language(track, source) if native_document else (track["lang"] or None),
                  Codec=codec,
                  IsDefault=track["default"] if kind != "video" else bool(track.get("default_changed") and track["default"]),
                  ForcedChange=flags_changed, Metadata=[],
                  HasChange=bool(encoding or filters or track.get("fps_filter") or track.get("crop")
                                 or track.get("scaling") or codec != track.get("source_codec")))
    if kind == "video":
        crop = track.get("crop")
        scaling = track.get("scaling")
        if native_document:
            crop, scaling = crop_model(crop), scale_model(scaling)
        result.update(Filter=filters, FilterComplex=[], ConvertToSdr=bool(track.get("tone_map")),
                      Fps=track.get("fps"), Crop=crop, Scaling=scaling,
                      OptionalFilter=[], EncodingParameters=encoding,
                      CustomSoftwareFilters=track.get("custom_software_filters", []),
                      CustomHardwareFilters=track.get("custom_hardware_filters", []), AdditionalParameters=[],
                      Tag=track.get("tag"), BurntInSubtitle=track.get("burn_subtitle"),
                      Deinterlace=track.get("deinterlace"), Denoise=track.get("denoise_strength"))
        result["HasChange"] |= result["Denoise"] is not None
    elif kind == "audio":
        result.update(Channels=track.get("source_channel_layout", track["channels"]),
                      EncodingParameters=encoding, Filter=filters)
    else:
        result.update(IsForced=track["forced"], IsHearingImpaired=track["hearing_impaired"])
    return result


def duration_value(plan, key):
    seconds = plan.get(key)
    return str(VideoTimeSpan(seconds)) if seconds is not None else None


def active_source_tracks(plan, kind):
    sources = {track["IndexString"]: track for track in plan["script_source_info"][kind.title() + "Streams"]}
    for track in plan["streams"]:
        if track["kind"] != kind:
            continue
        index = track["index"]
        if not track.get("added") and (source := sources.get(f"0:{index}")) is not None:
            yield source
        else:
            language = track.get("source_language") or ""
            yield {
                "Index": index,
                "Title": track.get("source_title") or "",
                "Codec": track.get("source_codec") or track["codec"],
                "Language": "" if language == "und" else language.lower(),
                "Channels": track.get("source_channel_layout", track.get("channels", 0)),
                "Default": track.get("source_default", False),
                "Forced": track.get("source_forced", False),
            }


def script_builder_model(plan):
    """Expose the current builder controls alongside the original input descriptors."""
    source = plan["script_source_info"]
    input_files = [dict(FileName=plan["path"], DeleteAfterwards=False)]
    to_delete = plan.get("delete_merged_inputs", {})
    input_files.extend(dict(FileName=name, DeleteAfterwards=name in to_delete)
                       for name, _ in plan.get("additional_inputs", []))
    model = dict(MetadataParameters=[], Extension=plan["ext"], InputFiles=input_files,
                 CustomParameters=plan.get("custom_parameters", []),
                 ParameterReplacements=plan.get("parameter_replacements", []),
                 force_encode=plan.get("force_encode", False), PreExecuteCode=plan.get("pre_execute"),
                 RemoveAttachments=plan.get("remove_attachments", False), GpuIndex=plan.get("gpu_index", 1),
                 VideoInfo=source, CutDuration=duration_value(plan, "trim_end"), StartTime=duration_value(plan, "start_time"),
                 device=plan.get("device"), remove_additional_metadata=plan.get("remove_metadata", False),
                 StripDovi=bool(plan.get("strip_dovi")), PostProcessing=[],
                 **{"DisableHellfilesMetadata": plan.get("disable_metadata", False)})
    originals = {stream["IndexString"]: stream for kind in STREAM_KINDS
                 for stream in source[kind.title() + "Streams"]}
    current = plan["streams"]
    for kind in STREAM_KINDS:
        key = kind.title() + "Streams"
        live = [track for track in current if track["kind"] == kind]
        deleted = plan.get("deleted_subtitles" if kind == "subtitle" else f"deleted_{kind}", [])
        model[key] = [
            track_model(track, originals.get(f"0:{track['index']}") if not track.get("added") else None,
                        position, position >= len(live), native_document=plan.get("element_model", False))
            for position, track in enumerate([*live, *deleted])
        ]
    return deepcopy(model)
