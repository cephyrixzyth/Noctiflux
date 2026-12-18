"""Rank TMDB matches for a DVD and name its exported titles."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from hashlib import sha256
from math import log10
import re

import native_tmdb
from disc_dvd import TICKS_PER_SECOND


LABEL_WORDS = re.compile(r"[^\W_]+")
DISC_NUMBER = re.compile(r"(?:D|DISC|DISK|R|CD|S)\d{1,2}", re.IGNORECASE)
RELEASE_YEAR = re.compile(r"\(?\b(19[2-9]\d|20[0-4]\d)\b\)?\s*$")
NOISE_WORDS = frozenset("DISC DISK DVD VIDEO SIDE WS FS WIDESCREEN FULLSCREEN PAL NTSC REGION SE CE LE "
                        "SPECIAL COLLECTORS DIRECTORS EDITION UNRATED EXTENDED THEATRICAL 16X9 4X3 ANAMORPHIC "
                        "RETAIL VOL VOLUME SEASON".split())
INDEX_WORDS = frozenset(("DISC", "DISK", "SIDE", "VOL", "VOLUME", "SEASON"))


def clean_label(label):
    words = iter(LABEL_WORDS.findall(label))
    title = []
    year = None
    token = next(words, None)
    while token is not None:
        upper = token.upper()
        if upper in INDEX_WORDS:
            following = next(words, None)
            token = next(words, None) if following is not None and len(following) <= 2 else following
            continue
        if upper not in NOISE_WORDS and not DISC_NUMBER.fullmatch(token):
            if (year is None and len(token) == 4 and token.isascii() and token.isdecimal()
                    and 1920 <= int(token) <= 2040):
                year = int(token)
            else:
                title.append(token.capitalize())
        token = next(words, None)
    if not title and year is not None:
        return str(year), None
    return " ".join(title), year


def split_year(query):
    match = RELEASE_YEAR.search(query)
    if match and match.start():
        return query[:match.start()].strip(), int(match[1])
    return query.strip(), None


@dataclass(frozen=True)
class Match:
    kind: str
    id: int
    title: str
    year: int = 0
    runtime: int = 0
    episodes: int = 0
    overview: str = ""
    poster: str = ""
    popularity: float = 0.0
    score: float = 0.0

    @property
    def filename(self):
        return f"{self.title} ({self.year})" if self.year else self.title


def disc_key(disc):
    signature = [disc.label]
    for title in disc.titles:
        ticks = round(title.duration * TICKS_PER_SECOND)
        signature.append(f"|{title.number}:{title.title_set}:{title.angles}:{ticks}")
        signature.extend(f":{cell.first_sector}-{cell.last_sector}" for cell in title.cells)
    return sha256("".join(signature).encode("utf-8")).hexdigest()[:32]


def default_name(label):
    return " ".join(word.capitalize() for word in label.replace("_", " ").split(" ") if word) or "DVD"


def title_filename(disc, title, match=None):
    name = match.filename if match else default_name(disc.label)
    return name if title is disc.main else f"{name} - Title {title.number:02d}"


def similarity(first, second):
    def words(value):
        return set(LABEL_WORDS.findall(value.replace("'", "").replace("’", "").lower()))

    left, right = words(first), words(second)
    if not left or not right:
        return 0.0
    overlap = len(left & right) / len(left | right)
    return (1 + overlap) / 2 if left <= right or right <= left else overlap


def score(match, query, year, durations):
    result = 50 * similarity(query, match.title)
    if year and match.year:
        difference = abs(match.year - year)
        result += {0: 20, 1: 8}.get(difference, -10)
    minutes = [duration / 60 for duration in durations if duration >= 10 * 60]
    longest = max(minutes, default=0)
    episodic = sum(15 <= length <= 70 for length in minutes) >= 3
    runtime_match = False
    if match.runtime and match.kind == "tv":
        playing = sum(abs(length - match.runtime) <= 4 for length in minutes)
        individual = 25 + min(10, (playing - 1) * 5) if playing else 0
        combined = 35 if (0 < match.episodes <= 12 and longest > 0
                          and abs(longest - match.runtime * match.episodes) <= longest * .06) else 0
        result += max(individual, combined)
        runtime_match = bool(individual or combined)
    elif match.runtime:
        distance = abs(longest - match.runtime)
        result += 35 if distance <= 3 else 25 if distance <= 8 else 10 if distance <= 12 else 0
        runtime_match = distance <= 12
    if episodic:
        result += 10 if match.kind == "tv" else -5
    elif longest >= 75 and not runtime_match:
        result += -5 if match.kind == "tv" else 5
    return result + min(5, 2 * log10(1 + match.popularity))


def positive_int(value):
    return value if type(value) is int and value > 0 else 0


def match_from_result(item):
    if not isinstance(item, dict):
        return None
    kind = item.get("media_type")
    key = positive_int(item.get("id"))
    if not key or kind not in ("movie", "tv"):
        return None
    tv = kind == "tv"
    title = item.get("name" if tv else "title")
    if not isinstance(title, str) or not title.strip():
        return None
    released = str(item.get("first_air_date" if tv else "release_date") or "")[:4]
    year = int(released) if released.isascii() and released.isdecimal() and len(released) == 4 else 0
    popularity = item.get("popularity")
    popularity = popularity if type(popularity) in (int, float) and popularity >= 0 else 0
    info = item.get("overview")
    poster = item.get("poster_path")
    return Match(kind, key, title, year, overview=info if isinstance(info, str) else "",
                 poster=poster if isinstance(poster, str) else "", popularity=popularity)


def enrich(match):
    try:
        details = native_tmdb.fetch(f"/{match.kind}/{match.id}")
    except native_tmdb.TMDBRequestError:
        return match
    runtime = positive_int(details.get("runtime"))
    if match.kind == "movie":
        return replace(match, runtime=runtime)
    times = details.get("episode_run_time")
    if isinstance(times, list) and times:
        runtime = positive_int(times[0]) or runtime
    return replace(match, runtime=runtime, episodes=positive_int(details.get("number_of_episodes")))


def search(query, year, titles):
    if not query.strip():
        return ()
    response = native_tmdb.fetch("/search/multi", query=query, include_adult="false")
    results = response.get("results") or []
    if not isinstance(results, list):
        raise ValueError("TMDB returned an invalid DVD search result.")
    matches = [match for item in results if (match := match_from_result(item)) is not None][:12]
    if not matches:
        return ()
    with ThreadPoolExecutor(max_workers=min(6, len(matches))) as workers:
        matches[:6] = list(workers.map(enrich, matches[:6]))
    durations = [title.duration for title in titles]
    ranked = [replace(match, score=score(match, query, year, durations)) for match in matches]
    return tuple(sorted(ranked, key=lambda match: match.score, reverse=True))
