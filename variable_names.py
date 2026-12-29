"""Names of the variables a job carries.

Blueprints, scripts and the engine all use these names as written here.
"""
import re

NAMES = [
    "album.artist", "audio.album", "audio.album_artist", "audio.artist", "audio.artist_the",
    "audio.bitrate", "audio.channels", "audio.codec", "audio.date", "audio.disc", "audio.duration",
    "audio.encoder", "audio.frequency", "audio.genres", "audio.language", "audio.original_duration",
    "audio.title", "audio.total_discs", "audio.track", "audio.year", "book.pages",
    "episode.air_date", "episode.episode", "episode.last_episode", "episode.overview",
    "episode.season", "episode.subtitle", "episode.title", "episode.year", "fail.blueprint",
    "fail.log", "fail.log_plain", "fail.message", "fail.message_plain", "fail.step", "file.created",
    "file.extension", "file.file_name", "file.file_stem", "file.modified", "file.modified.year",
    "file.name", "file.original.extension", "file.original.file_name", "file.original.file_stem",
    "file.original.name", "file.original.path", "file.original.path_stem",
    "file.original.relative_name", "file.original.size", "file.original.stem", "file.original_name",
    "file.path", "file.path_stem", "file.size", "file.stem", "folder.date", "folder.name",
    "folder.original.name", "folder.original.path", "folder.original.size", "folder.original_name",
    "folder.path", "folder.size", "folder.source_name", "folder.source_path", "image.camera", "image.city", "image.country",
    "image.country_code", "image.date_month",
    "image.date_taken", "image.date_taken.day", "image.date_taken.month", "image.date_taken.year",
    "image.date_year", "image.format", "image.height", "image.is_landscape", "image.is_portrait",
    "image.latitude", "image.lens", "image.longitude", "image.region",
    "image.width", "library.name", "library.path", "media.codec", "movie.genre", "movie.imdb_id",
    "movie.title", "movie.tmdb_id", "movie.year", "music.album", "music.artist", "music.track.name",
    "music.track.number", "music.year", "show.description", "show.score", "show.title",
    "show.title_english", "show.title_native", "show.title_romaji", "show.year", "subtitle.codec",
    "subtitle.commentary", "subtitle.default", "subtitle.file_name", "subtitle.forced",
    "subtitle.hearing_impaired", "subtitle.index", "subtitle.language", "subtitle.language_name",
    "subtitle.title", "subtitle.type", "time.now", "time.processing", "time.processing_seconds",
    "video.audio.channels", "video.audio.codec", "video.audio.codecs", "video.audio.language",
    "video.audio.languages", "video.codec", "video.details", "video.duration", "video.fps",
    "video.frames_per_second", "video.hdr", "video.height", "video.resolution", "video.video.codec",
    "video.width", "video_info.audio.codec", "video_info.audio.codecs", "video_info.audio.language",
    "video_info.audio.languages", "video_info.details", "video_info.duration", "video_info.height",
    "video_info.original_duration", "video_info.resolution", "video_info.video.codec",
    "video_info.width", "web.body", "web.status_code",
]

def snake(word):
    """Turn a tag or field word such as AlbumArtist into album_artist."""
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", word).lower()
