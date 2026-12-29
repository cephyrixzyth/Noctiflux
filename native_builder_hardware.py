"""Route FFmpeg hardware inputs and filters for the opt-in command planner."""

import child_process
import video_looks
from functools import lru_cache
import re
import subprocess

HARDWARE_FRAMES = {"Cuda", "Qsv", "Vaapi", "Vulkan"}
REQUIRES_UPLOAD = {"Vaapi", "Vulkan"}
FORMAT, METADATA = 2, 3
SCALING_FILTER = re.compile(r"scale=(-?\d+):(-?\d+)(?::flags=(\w+))?(?:,(pad=.*))?")
CROP_FILTER = re.compile(r"crop=(\d+):(\d+)(?::(\d+):(\d+))?")


def choose_placement(api, operations, allow_hardware_input):
    states = {False: ((0,0,0,0), [False])}
    if allow_hardware_input and api in HARDWARE_FRAMES:
        states[True] = ((0,0,0,0), [True])
    for operation in operations:
        next_states = {}
        special = operation['kind'] in (FORMAT, METADATA)
        for previous, (cost, path) in states.items():
            for location, key in ((False,'cpu'),(True,'gpu')):
                if operation[key] is None:
                    continue
                transfer = previous != location
                rank = (cost[0]+transfer,
                        cost[1]+(not location and operation['gpu'] is not None and not special),
                        cost[2]+transfer,
                        cost[3]+(location and special))
                if location not in next_states or rank < next_states[location][0]:
                    next_states[location] = rank, [*path,location]
        states = {location:next_states[location] for location in (False,True) if location in next_states}
    def terminal(item):
        location, (rank, _) = item
        return (rank[0]+(not location and api in HARDWARE_FRAMES), rank[1],
                rank[2]+(not location and api in REQUIRES_UPLOAD), rank[3])
    return min(states.items(), key=terminal)[1][1]


def filter_plan(api, operations, allow_hardware_input, source_format, target_format, encoder_sets_pixel_format):
    path = choose_placement(api, operations, allow_hardware_input)
    hardware = path[0]
    current_format = source_format
    pending_format = None
    filters = []
    uploaded = False

    def upload():
        nonlocal current_format, pending_format, uploaded
        current_format = pending_format or current_format
        pending_format = None
        format_filter = f'format={current_format}'
        last = filters[-1].split(',')[-1] if filters else ''
        if last != format_filter:
            filters.append(format_filter)
        filters.append('hwupload=extra_hw_frames=64' if api == 'Qsv' else 'hwupload')
        uploaded = True

    for operation,location in zip(operations,path[1:]):
        if hardware != location:
            if location:
                upload()
            else:
                filters.extend(('hwdownload',f'format={current_format}'))
            hardware = location
        kind = operation['kind']
        if kind == FORMAT and not hardware:
            pending_format = target_format
            continue
        current = operation['gpu' if hardware else 'cpu']
        previous = filters[-1] if filters else ''
        if previous.startswith('vpp_qsv=') and current.startswith('vpp_qsv='):
            filters[-1] = previous + ':' + current.removeprefix('vpp_qsv=')
        elif kind == FORMAT and 'format=' not in previous and previous.startswith(('scale_cuda=','scale_vaapi=','scale_qsv=')):
            filters[-1] = previous + ':format=' + target_format
        else:
            filters.append(current)
        if kind in (1, FORMAT):
            current_format = target_format

    if not hardware and api in REQUIRES_UPLOAD:
        upload()
        hardware = True
    elif not hardware and pending_format and not encoder_sets_pixel_format:
        filters.append('format='+pending_format)
    return dict(input='Hardware' if path[0] else 'System', output='Hardware' if hardware else 'System',
                filters=filters, uploads=uploaded)



def hardware_input_args(api, index, device, decode, hardware_frames, use_filter_device, system_format, *, windows):
    if api == "None" or not (decode or use_filter_device):
        return []
    if api == "VideoToolbox":
        return ["-hwaccel", "videotoolbox"] if decode else []

    gpu = max(0, index - 1)
    device = (device if device and device != "NONE" else None) or (f"/dev/dri/renderD{128+gpu}" if gpu else None)
    adapter_suffix = f":{gpu}" if gpu else ""
    if api == "Qsv":
        child = f":hw_any,child_device={device}" if device else ""
        initialization = "qsv=gpu" + (adapter_suffix if windows else child)
    elif api == "Amf" and windows:
        initialization = "d3d11va=gpu" + adapter_suffix
    elif api in ("Cuda", "Vulkan"):
        initialization = f"{api.lower()}=gpu" + adapter_suffix
    else:
        initialization = "vaapi=gpu" + (f":{device}" if device else "")

    flags = ["-init_hw_device", initialization]
    if use_filter_device:
        flags.extend(("-filter_hw_device", "gpu"))
    if decode:
        frame_type = "vaapi" if api == "Amf" else api.lower()
        decoder = "d3d11va" if api == "Amf" and windows else frame_type
        flags.extend(("-hwaccel", decoder, "-hwaccel_device", "gpu"))
        if hardware_frames or api == "Qsv":
            flags.extend(("-hwaccel_output_format", frame_type if hardware_frames else system_format))
    return flags


ENCODER_APIS = {"qsv":"Qsv", "nvenc":"Cuda", "vaapi":"Vaapi", "amf":"Amf",
                "vulkan":"Vulkan", "videotoolbox":"VideoToolbox"}
HARDWARE_CODECS = {"h264", "hevc", "h265", "av1", "vp9", "vp8", "mpeg2video", "mpeg1video", "vc1"}
VULKAN_CODECS = {"h264", "hevc", "h265", "av1"}
VIDEOTOOLBOX_CODECS = {"h264", "hevc", "h265", "vp9", "prores", "av1"}


def hardware_api(encoder):
    return next((api for key, api in ENCODER_APIS.items() if key in encoder.casefold()), "None")


def stream_bit_depth(track):
    if bits := track.get("source_bits"):
        return bits
    pixel = track.get("pix", "")
    if "12" in pixel:
        return 12
    return 10 if ten_bit_format(pixel) else 8


def ten_bit_format(pixel):
    return pixel.startswith("p010") or "10le" in pixel or "10be" in pixel


def can_decode(api, track):
    if api == "None" or track.get("picture"):
        return False
    codec = (track.get("source_codec", track.get("codec")) or "").casefold()
    if api == "VideoToolbox":
        return codec in VIDEOTOOLBOX_CODECS
    if codec not in (VULKAN_CODECS if api == "Vulkan" else HARDWARE_CODECS):
        return False
    depth = stream_bit_depth(track)
    return (depth != 12 and (codec != "h264" or depth != 10)
            and not any(token in track.get("pix", "") for token in ("422", "444", "12le")))


@lru_cache(maxsize=32)
def available_filters(executable):
    try:
        output = child_process.run([executable,"-hide_banner","-filters"], capture_output=True, timeout=15, check=True)
    except (OSError, subprocess.SubprocessError):
        return frozenset()
    return frozenset(re.findall(r"^\s*[.A-Z]{2,3}\s+(\w+)\s+", output.stdout.decode(errors="replace"), re.M))


def gpu_deinterlace(value, api, available, track):
    match = re.fullmatch(r"yadif(?:=(?:mode=)?(\d))?", value)
    if not match:
        return None
    mode = int(match[1] or 0)
    double = mode in (1, 3)
    if api == "Cuda" and "yadif_cuda" in available:
        return f"yadif_cuda={mode}"
    if api == "Vaapi" and "deinterlace_vaapi" in available:
        return "deinterlace_vaapi=rate=field" if double else "deinterlace_vaapi"
    if api != "Qsv":
        return None
    if not double:
        if "deinterlace_qsv" in available:
            return "deinterlace_qsv"
        return "vpp_qsv=deinterlace=2" if "vpp_qsv" in available else None
    fps = float(track.get("parsed_fps") or 0)
    if fps <= 0 or "vpp_qsv" not in available:
        return None
    ntsc = fps * 1.001
    rate = f"{round(ntsc)*2000}/1001" if abs(fps-round(fps)) > .01 and abs(ntsc-round(ntsc)) < .01 else f"{2*fps:.3f}".rstrip("0").rstrip(".")
    return f"vpp_qsv=deinterlace=2:framerate={rate}"


def gpu_denoise(strength, api, available, source_format):
    if api == "Cuda" and "bilateral_cuda" in available and source_format == "nv12":
        window = 5 if strength <= 33 else 7 if strength <= 66 else 9
        sigma = f"{max(.1, strength*.06):.2f}".rstrip("0").rstrip(".")
        return f"bilateral_cuda=window_size={window}:sigmaS={sigma}:sigmaR={max(.1,strength):g}"
    if api == "Cuda" and "nvdenoise" in available:
        return f"nvdenoise=strength={strength/100:.2f}:radius=1"
    if api == "Qsv" and {"denoise_qsv","vpp_qsv"} & available:
        return f"vpp_qsv=denoise={strength}"
    if api == "Vaapi" and "denoise_vaapi" in available:
        return f"denoise_vaapi=denoise={strength*64//100}"
    return None


def source_color_filter(track):
    space = track.get("color_space")
    override = (space or "").casefold() == "ipt-c2"
    transfer = track.get("transfer")
    hdr = transfer in ("smpte2084", "arib-std-b67")
    if not override and not hdr:
        return None
    params = []
    if hdr:
        params.extend(f"{key}={value}" for key, value in (("range",track.get("color_range")),
                      ("color_primaries",track.get("color_primaries")), ("color_trc",transfer)) if value)
    if space or override:
        params.append("colorspace=" + ("bt2020nc" if override else space))
    return "setparams=" + ":".join(params)


def scaling_geometry(scale, crop, input_width, input_height, *, keep_zero=False):
    match = SCALING_FILTER.fullmatch(scale)
    if match is None:
        return None
    width, height = map(int, match.group(1, 2))
    if keep_zero and 0 in (width, height) and max(width, height) == 0:
        # The default executor lets FFmpeg resolve an entirely unspecified scale.
        return 0, 0, match[3], match[4]
    original = re.match(r"crop=(\d+):(\d+)", crop or "")
    if original:
        input_width, input_height = map(int, original.groups())
    if width <= 0 and height > 0 and input_height:
        width = round(height * input_width / input_height)
    if height <= 0 and width > 0 and input_width:
        height = round(width * input_height / input_width)
    width, height = (max(2, (value + 1) // 2 * 2) for value in (width, height))
    return width, height, match[3], match[4]


def video_operations(track, api, available, source_format, target_format, subtitle_filter):
    operations = []

    def add(cpu=None, gpu=None, kind=0):
        operations.append({"cpu":cpu, "gpu":gpu, "kind":kind})

    hardware = api in HARDWARE_FRAMES
    if not track.get("watermarks") and (color := source_color_filter(track)):
        add(color, color if hardware else None, METADATA)
    if value := track.get("deinterlace"):
        add(value, gpu_deinterlace(value, api, available, track))
    for value in video_looks.early(track):
        add(value)
    if value := track.get("denoise"):
        strength = max(0, min(100, track.get("denoise_strength", 50)))
        add(value, gpu_denoise(strength, api, available, source_format))
    if value := track.get("tone_map"):
        format_name = target_format if api != "None" else ("yuv420p10le" if target_format == "p010le" else "yuv420p")
        profile = track.get("dv_profile") or 0
        level = track.get("dv_level") or 0
        version = float(f"{profile}.{level}") if profile > 0 and level > 0 else 0
        transfer = "arib-std-b67" if version == 8 and level <= 6 else "smpte2084"
        value = re.sub(r"transferin=[^:]+", "transferin=" + transfer, value, count=1)
        gpu = None
        if api == "Cuda" and "libplacebo_cuda" in available:
            gpu = f"libplacebo_cuda=format={target_format}:colorspace=bt709"
        elif api == "Qsv" and "tonemap_qsv" in available and version < 8:
            gpu = f"tonemap_qsv=format={target_format}"
        elif api == "Vaapi" and "tonemap_vaapi" in available:
            gpu = f"tonemap_vaapi=format={target_format}"
        hdr_metadata = ",sidedata=mode=delete:type=MASTERING_DISPLAY_METADATA,sidedata=mode=delete:type=CONTENT_LIGHT_LEVEL"
        add(value+",format="+format_name, gpu+hdr_metadata if gpu else None, 1)
    crop = track.get("crop")
    if crop:
        gpu = None
        geometry = CROP_FILTER.fullmatch(crop)
        if geometry:
            w,h = map(int, geometry.group(1,2))
            x = int(geometry[3]) if geometry[3] else max(0,(track["width"]-w)//2)
            y = int(geometry[4]) if geometry[4] else max(0,(track["height"]-h)//2)
            if api == "Cuda" and "crop_cuda" in available:
                gpu = f"crop_cuda=w={w}:h={h}:x={x}:y={y}"
            if api == "Qsv" and "vpp_qsv" in available:
                gpu = f"vpp_qsv=cw={w}:ch={h}:cx={x}:cy={y}"
        add(crop, gpu)
    if scale := track.get("scaling"):
        geometry = scaling_geometry(scale, crop, track["width"], track["height"])
        gpu_prefix = None
        if geometry:
            width, height, flags, padding = geometry
            if api == "Cuda" and "scale_cuda" in available:
                gpu_prefix = "scale_cuda"
            elif api == "Qsv":
                if crop and "vpp_qsv" in available:
                    gpu_prefix = "vpp_qsv"
                elif "scale_qsv" in available:
                    gpu_prefix = "scale_qsv"
                elif "vpp_qsv" in available:
                    gpu_prefix = "vpp_qsv"
            elif api == "Vaapi" and "scale_vaapi" in available:
                gpu_prefix = "scale_vaapi"
            cpu = f"scale={width}:{height}"
            if flags:
                cpu += ":flags=" + flags
            add(cpu, f"{gpu_prefix}=w={width}:h={height}" if gpu_prefix else None)
            if padding:
                add(padding)
        else:
            add(scale)
    if fps := track.get("fps_filter"):
        add(fps, "vpp_qsv=framerate="+fps.removeprefix("fps=fps=") if api == "Qsv" and "vpp_qsv" in available else None)
    for value in video_looks.late(track):
        add(value)
    if subtitle_filter:
        add(subtitle_filter)
    for value in track.get("custom_software_filters", ()):
        if value.strip():
            add(value)
    if hardware:
        for value in track.get("custom_hardware_filters", ()):
            if value.strip():
                add(gpu=value)
    if hardware and not track.get("tone_map") and source_format != target_format:
        choices = {"Cuda":("scale_cuda",),"Qsv":("vpp_qsv","scale_qsv"),"Vaapi":("scale_vaapi",)}
        gpu = next((f"{name}=format={target_format}" for name in choices.get(api,()) if name in available),None)
        add("format="+target_format, gpu, FORMAT)
    return operations


def plan_video(tracks, index, device, decode, filters, subtitle_filter=None, *, windows=False):
    encoded = [track for track in tracks if track["opts"] or any(track.get(key) for key in (
        "deinterlace", "denoise", "tone_map", "crop", "scaling", "fps_filter", "burn_subtitle",
        "custom_software_filters", "custom_hardware_filters", "watermarks", "looks"))]
    if not encoded:
        return [], {}
    if any(not track["opts"].get("c") for track in encoded):
        from native_media import NativeMediaFailure

        raise NativeMediaFailure("Video encoding is needed, but no encoding parameters set.")
    primary = encoded[0]
    primary_api = hardware_api(primary["opts"]["c"])
    can_use_decoder = decode and can_decode(primary_api, primary)
    planned = {}
    upload_primary = False
    for track in encoded:
        options = track["opts"]
        api = hardware_api(options["c"])
        source_format = "p010le" if stream_bit_depth(track) in (10,12) else "nv12"
        if pixel := options.get("pix_fmt"):
            target_format = "p010le" if ten_bit_format(pixel) else "nv12"
        elif track.get("tone_map"):
            target_format = "nv12"
        else:
            target_format = "p010le" if options.get("profile") == "main10" else source_format
        operations = video_operations(track,api,filters,source_format,target_format,
                                      subtitle_filter if track.get("burn_subtitle") else None)
        overlays = track.get("watermarks")
        allowed = can_use_decoder and len(encoded)==1 and not overlays
        placement = filter_plan(api,operations,allowed,source_format,target_format,"pix_fmt" in options)
        planned[id(track)] = placement
        upload_primary |= placement["uploads"] and api == primary_api
    primary_source_format = "p010le" if stream_bit_depth(primary) in (10,12) else "nv12"
    startup = hardware_input_args(primary_api,index,device,can_use_decoder,planned[id(primary)]["input"]=="Hardware",
                                  upload_primary,primary_source_format,windows=windows)
    return startup, planned
