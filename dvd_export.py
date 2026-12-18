"""Export selected DVD-Video titles using the local media tools."""

import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory

import desktop_video
import dvd_audio
from disc_dvd import SECTOR_BYTES
from dvd_protection import require_clear_vob
from dvd_volume import ImageFile
from local_formulas import MEDIA_JOB, MEDIA_PROGRESS, check_cancelled, output_path, run_media_encode, save_conversion
from native_variables import format_value


CONTAINERS = ("mkv", "mp4", "mpg", "avi")
TRANSCODE_CONTAINERS = ("mkv", "mp4")
SHORT_LANGUAGE_CODES = {short: terminology or bibliographic for bibliographic, terminology, short, _
                        in json.loads(Path(__file__).with_name("iso639.json").read_text(encoding="utf-8")) if short}


def vob_files(disc, title_set):
    pattern = re.compile(rf"VTS_{title_set:02d}_([1-9])\.VOB", re.IGNORECASE)
    files = {}
    if disc.volume:
        members = ((name, disc.volume.path, entry) for name, entry in disc.volume.files.items())
    else:
        members = ((path.name, path, None) for path in disc.folder.iterdir() if path.is_file())
    for name, path, member in members:
        match = pattern.fullmatch(name)
        if match:
            number = int(match[1])
            if number in files:
                raise ValueError("The DVD has duplicate video files for this title set.")
            if member is None:
                size = path.stat().st_size
                member = ImageFile(size, ((0, size),))
            if not member.size or member.size % SECTOR_BYTES:
                raise ValueError(f"{name} has an incomplete DVD sector.")
            files[number] = (path, member)
    if not files or sorted(files) != list(range(1, len(files) + 1)):
        raise ValueError("The DVD video files for this title set are incomplete.")
    start = 0
    for _, (path, member) in sorted(files.items()):
        stop = start + member.size // SECTOR_BYTES
        yield path, member, start, stop
        start = stop


def copy_title(disc, title, output, cancelled=None, *, progress=None):
    if title not in disc.titles:
        raise ValueError("Choose a title from the open DVD.")
    disc.require_source()
    files = tuple(vob_files(disc, title.title_set))
    total_sectors = sum(cell.last_sector - cell.first_sector + 1 for cell in title.cells) if progress else 0
    sectors_read = 0
    last_percent = -1
    for cell in title.cells:
        if cell.last_sector >= files[-1][3]:
            raise ValueError("A DVD title extends past the end of its video files.")
        for path, member, start, stop in files:
            first = max(start, cell.first_sector)
            end = min(stop, cell.last_sector + 1)
            if first >= end:
                continue
            with disc.volume.open() if disc.volume else path.open("rb") as stream:
                while first < end:
                    check_cancelled(cancelled)
                    disc.require_source()
                    sectors = min(64, end - first)
                    block = member.read(stream, (first - start) * SECTOR_BYTES, sectors * SECTOR_BYTES)
                    require_clear_vob(block)
                    output.write(block)
                    first += sectors
                    if total_sectors:
                        sectors_read += sectors
                        percent = 100 * sectors_read // total_sectors
                        if percent != last_percent:
                            progress(percent)
                            last_percent = percent
    disc.require_source()


def write_chapters(path, title):
    lines = [";FFMETADATA1"]
    for number, (start, end) in enumerate(zip(title.chapters, (*title.chapters[1:], title.duration)), 1):
        if end > start:
            lines.extend(("[CHAPTER]", "TIMEBASE=1/1000", f"START={int(start * 1000)}",
                          f"END={int(end * 1000)}", f"title=Chapter {number}"))
    path.write_text("\n".join(lines) + "\n", encoding="ascii")


def stream_options(args, tracks, kind):
    for index, stream in enumerate(tracks):
        specifier = f"{kind}:{index}"
        args.extend(("-map", f"0:i:0x{stream.stream_id:x}?"))
        language = SHORT_LANGUAGE_CODES.get(stream.language)
        if language:
            args.extend((f"-metadata:s:{specifier}", f"language={language}"))
        if stream.purpose:
            args.extend((f"-metadata:s:{specifier}", f"title={stream.purpose}"))
        if kind == "s" and (stream.forced or stream.captions):
            args.extend((f"-disposition:{specifier}", "forced" if stream.forced else "hearing_impaired"))


def export(disc, title, destination, container, audio_ids=None, subtitle_ids=None, *, name="", avi_quality=7,
           audio_outputs=None, show_preview=True):
    if container not in CONTAINERS:
        raise ValueError("Choose MKV, MP4, MPG or AVI.")
    audio = dvd_audio.tracks_for(title, container, audio_ids, audio_outputs)
    subtitles = tuple(stream for stream in title.subtitles if subtitle_ids is None or stream.stream_id in subtitle_ids)
    if container in ("avi", "mp4"):
        subtitles = ()
    name = name or f"{disc.label} - Title {title.number:02d}"
    safe_name = format_value(name, "filename") or f"Title {title.number:02d}"
    output = output_path(Path(destination), "", {"FileName": safe_name}, "." + container)
    _, cancelled = MEDIA_JOB.get()
    progress = MEDIA_PROGRESS.get()

    def mux(target):
        video = target.with_name("dvd-title.vob")
        read_progress = (lambda percent: progress(percent, "Reading title")) if progress else None
        with video.open("wb") as stream:
            copy_title(disc, title, stream, cancelled, progress=read_progress)
        args = ["ffmpeg", "-nostdin", "-v", "error", "-fflags", "+genpts", "-f", "mpeg", "-i", str(video)]
        has_chapters = len(title.chapters) > 1 and container != "avi"
        if has_chapters:
            metadata = target.with_name("chapters.txt")
            write_chapters(metadata, title)
            args.extend(("-f", "ffmetadata", "-i", str(metadata)))
        args.extend(("-map", "0:v:0", "-c", "copy"))
        stream_options(args, (track for track, _ in audio), "a")
        for index, (track, row) in enumerate(audio):
            args.extend(dvd_audio.encoding_args(index, track.channels, row))
        stream_options(args, subtitles, "s")
        if has_chapters:
            args.extend(("-map_chapters", "1"))
        if container == "avi":
            height = 404 if title.video.widescreen else 540
            quality = 11 - min(9, max(1, avi_quality))
            args.extend(("-c:v", "mpeg4", "-vtag", "XVID", "-q:v", str(quality),
                         "-vf", f"yadif=deint=interlaced,scale=720:{height}:flags=lanczos,setsar=1"))
        if container == "mpg":
            args.extend(("-f", "dvd"))
        args.extend(("-metadata", f"title={name}", "-max_muxing_queue_size", "4096", str(target)))
        encoding = container == "avi"
        run_media_encode(args, title.duration, label="Encoding video" if encoding else "Writing output",
                         track_frames=encoding, preview_copy=not encoding if show_preview else None)

    return save_conversion(output, mux)


def convert_local(disc, title, destination, container, profile, audio=None, subtitles=None, *, name="", audio_outputs=None):
    if container not in TRANSCODE_CONTAINERS:
        raise ValueError("Choose MKV or MP4 for DVD video conversion.")
    _, cancelled = MEDIA_JOB.get()
    check_cancelled(cancelled)
    options = {**profile, "Container": container, "Audio": {"CopyAudio": True}, "Subtitle": {"Types": 7}}
    selected = subtitles if container == "mkv" else ()
    with TemporaryDirectory(prefix="hellfiles-dvd-convert-") as directory:
        source = export(disc, title, directory, "mkv", audio, selected, name=name, audio_outputs=audio_outputs,
                        show_preview=False)
        return desktop_video.video(source, destination, options, deliver_extras=False)
