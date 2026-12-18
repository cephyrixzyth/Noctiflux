"""Local title formatting and default flags for selected media streams."""

import re

from native_variables import format_value


SUBTITLE_TYPES = (("Standard", 1), ("Forced", 2), ("SDH", 4))
ALL_SUBTITLE_TYPES = 7


def enabled_tag(value):
    if not isinstance(value, str) or not re.fullmatch(r"[+-]?[0-9]+", value.strip()):
        return False
    digits = value.strip().lstrip("+-").lstrip("0")
    if not digits or len(digits) > 10:
        return False
    limit = 2**31 if value.strip().startswith("-") else 2**31 - 1
    return int(digits) <= limit


def track_title_values(stream):
    tags = {key.casefold(): value for key, value in stream.get("tags", {}).items()}
    flags = stream.get("disposition", {})
    return {
        **{key.casefold(): value for key, value in stream.items()},
        **tags,
        "lang": tags.get("language", ""),
        "codec": stream.get("codec_name", ""),
        "title": tags.get("title", ""),
        "channels": stream.get("channels", ""),
        "sdh": ("sdh" if "sdh" in tags or enabled_tag(tags.get("hearing_impaired"))
                or flags.get("hearing_impaired") else ""),
        "forced": "forced" if enabled_tag(tags.get("forced")) or flags.get("forced") else "",
    }


def subtitle_matches_types(stream, wanted):
    values = track_title_values(stream)
    types = (2 if values["forced"] else 0) | (4 if values["sdh"] else 0)
    return bool(wanted & (types or 1))


def format_title(template, values):
    def replace(match):
        token = match[1]
        lower = token.startswith("!")
        upper = token.endswith("!")
        if lower:
            token = token[1:]
        if upper:
            token = token[:-1]
        parts = token.split("|")
        value = values.get(parts[0].strip().casefold())
        fallback = parts[1] if len(parts) > 1 else ""
        if value is None or value == "":
            title = fallback
        elif fallback:
            title = format_value(value, fallback.strip())
        else:
            title = str(value)
        return title.lower() if lower else title.upper() if upper else title

    return re.sub(r"\{([^}]*)\}", replace, template)


def metadata_args(stream, settings, kind, index):
    args = []
    template = settings.get("TitleFormat")
    if settings.get("TitleSetFormat") and isinstance(template, str) and template.strip():
        title = format_title(template, track_title_values(stream))
        if title:
            args.extend((f"-metadata:s:{kind}:{index}", f"title={title}"))
    default = settings.get("DefaultTrackLanguage") or ""
    if default.strip():
        language = stream.get("tags", {}).get("language", "")
        flags = ["default"] if default.casefold() == language.casefold() else []
        if kind == "s":
            disposition = stream.get("disposition", {})
            flags.extend(name for name in ("forced", "hearing_impaired") if disposition.get(name))
        args.extend((f"-disposition:{kind}:{index}", "+".join(flags) or "0"))
    return args
