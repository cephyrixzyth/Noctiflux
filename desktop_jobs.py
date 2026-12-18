"""Media and status views of the desktop's persisted job history."""

from pathlib import Path


MEDIA_TYPES = ("All media", "Video", "Audio", "Image", "Other")
STATES = {
    "Processing": ("Preparing", "Processing", "Downloading"),
    "Queued": ("Queued", "Uploading"),
    "Finished": ("Completed", "Failed"),
}
MODES = {
    "Local video": "Video", "Animated GIF": "Video", "DVD video": "Video",
    "Local audio": "Audio", "Audio CD": "Audio", "Local image": "Image",
}
EXTENSIONS = {
    "Video": {".avi", ".flv", ".m2ts", ".m4v", ".mkv", ".mov", ".mp4", ".mpeg", ".mpg", ".ts", ".webm", ".wmv"},
    "Audio": {".aac", ".aif", ".aiff", ".alac", ".flac", ".m4a", ".mp3", ".oga", ".ogg", ".opus", ".wav", ".wma"},
    "Image": {".avif", ".bmp", ".gif", ".heic", ".icns", ".ico", ".jpeg", ".jpg", ".png", ".tif", ".tiff", ".webp"},
}


def media_for(job):
    explicit = MODES.get(job["mode"]) or job.get("media_type")
    if explicit in MEDIA_TYPES[1:]:
        return explicit
    suffix = Path(job["source"]).suffix.lower()
    return next((kind for kind, extensions in EXTENSIONS.items() if suffix in extensions), "Other")


def matches_media(job, media):
    return media == "All media" or media_for(job) == media


def visible_jobs(jobs, media, group):
    jobs = [job for job in jobs if matches_media(job, media)]
    groups = tuple(STATES) if group == "All statuses" else (group,)
    visible = []
    for name in groups:
        rows = [job for job in jobs if job["state"] in STATES[name]]
        rows.sort(key=lambda job: job.get("created") or "")
        if name == "Finished":
            rows.sort(key=lambda job: job.get("finished") or "", reverse=True)
        visible.extend(rows)
    if group == "All statuses":
        states = {state for values in STATES.values() for state in values}
        visible.extend(job for job in jobs if job["state"] not in states)
    return visible
