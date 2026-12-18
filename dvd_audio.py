"""DVD output-track format rules and media arguments."""

from dataclasses import dataclass, replace


ENCODERS = {
    "aac": "aac", "ac3": "ac3", "eac3": "eac3", "dts": "dca",
    "flac": "flac", "opus": "libopus", "mp3": "libmp3lame",
}
LAYOUTS = {"Mono": 1.0, "Stereo": 2.0, "5.1 surround": 5.1, "7.1 surround": 7.1}
BITRATES = (32, 48, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320)
RATES = (44100, 48000)


@dataclass(frozen=True)
class Output:
    stream_id: int
    codec: str = "copy"
    layout: float = 2.0
    bitrate: int = 96
    rate: int = 0


def codecs(container):
    if container == "avi":
        return ("copy", "mp3", "ac3")
    if container == "mpg":
        return ("copy", "ac3")
    return ("copy", *ENCODERS)


def layouts(codec):
    if codec == "mp3":
        return tuple(LAYOUTS)[:2]
    if codec == "ac3":
        return tuple(LAYOUTS)[:3]
    return tuple(LAYOUTS)


def primary(tracks, outputs):
    return next((row for row in outputs if not tracks[row.stream_id].purpose), outputs[0])


def tracks_for(title, container, audio_ids, outputs):
    tracks = {track.stream_id: track for track in title.audio}
    if outputs is None:
        outputs = tuple(Output(track.stream_id) for track in title.audio
                        if audio_ids is None or track.stream_id in audio_ids)
    if any(row.stream_id not in tracks for row in outputs):
        raise ValueError("Choose an audio track from the selected DVD title.")
    if container == "avi" and tracks:
        row = primary(tracks, outputs or tuple(Output(stream) for stream in tracks))
        source = tracks[row.stream_id]
        if row.codec not in codecs(container) or (row.codec == "copy" and source.codec not in ("AC3", "MPEG")):
            row = Output(row.stream_id, "mp3")
        outputs = (row,)
    elif container == "mpg":
        outputs = tuple(replace(row, codec="ac3") if row.codec != "copy" else row for row in outputs)
    return tuple((tracks[row.stream_id], row) for row in outputs)


def encoding_args(index, channels, row):
    if row.codec == "copy":
        return []
    if row.codec not in ENCODERS:
        raise ValueError(f"Unsupported DVD audio codec {row.codec}.")
    layout = row.layout
    target = 1 if layout < 1.5 else 2 if layout < 3 else 6 if layout < 6 else 8
    if row.codec == "mp3":
        target = min(2, target)
    count = min(channels, target)
    suffix = f":a:{index}"
    args = [f"-c{suffix}", ENCODERS[row.codec], f"-ac{suffix}", str(count)]
    if row.codec != "flac" and row.bitrate > 0:
        args.extend((f"-b{suffix}", f"{count * row.bitrate}k"))
    if row.rate > 0:
        args.extend((f"-ar{suffix}", str(row.rate)))
    if row.codec == "opus" and count > 2:
        args.extend((f"-mapping_family{suffix}", "1"))
    if row.codec == "dts":
        args.extend(("-strict", "-2"))
    return args
