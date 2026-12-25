"""Assemble recognized PGS frames into timed Workshop subtitle cues."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from functools import lru_cache
import struct
import subprocess
from tempfile import TemporaryDirectory
from pathlib import Path

import workshop_pgs


def normalize(text):
    cleaned = "".join(letter if ord(letter) <= 0xffff and (letter.isalpha() or letter.isdecimal()) else " "
                      for letter in text.lower())
    return " ".join(cleaned.split())


def tokens(text):
    return list(dict.fromkeys(word for word in text.split() if len(word) >= 3))


@lru_cache(maxsize=256)
def similarity(left, right):
    if not left or not right:
        return 0
    if left == right:
        return 1
    previous = list(range(len(right) + 1))
    for row, first in enumerate(left, 1):
        current = [row]
        for column, second in enumerate(right, 1):
            current.append(min(previous[column] + 1, current[-1] + 1, previous[column - 1] + (first != second)))
        previous = current
    return 1 - previous[-1] / max(len(left), len(right))


def similar_token(left, right):
    if left in right or right in left:
        return True
    if min(len(left), len(right)) < 3:
        return False
    if similarity(left, right) >= 0.75:
        return True
    for width in range(min(len(left), len(right)), 2, -1):
        for i in range(len(left) - width + 1):
            for j in range(len(right) - width + 1):
                if similarity(left[i:i + width], right[j:j + width]) >= 0.75:
                    return True
    return False


def duplicate(first, second):
    left, right = normalize(first), normalize(second)
    if left in right or right in left:
        return True
    words, other_words = tokens(left), tokens(right)
    matching = sum(any(similar_token(word, other) for other in other_words) for word in words)
    comparable_lengths = min(len(left), len(right)) / max(len(left), len(right)) >= 0.55
    if len(left) <= 35:
        if matching >= 2 and len(right) <= 90:
            return True
        if matching and len(right) <= 35 and comparable_lengths:
            return True
    if matching and matching / max(len(words), len(other_words)) >= 0.72 and comparable_lengths:
        return True
    if similarity(left, right) >= 0.68:
        return True
    a = {left[i:i + 2] for i in range(len(left) - 1)}
    b = {right[i:i + 2] for i in range(len(right) - 1)}
    return bool(a and b and len(a & b) / len(a | b) >= 0.8)


def timestamp(seconds):
    milliseconds = int(seconds * 1000 + 1e-7)
    return f"{milliseconds // 3600000:02}:{milliseconds // 60000 % 60:02}:{milliseconds // 1000 % 60:02},{milliseconds % 1000:03}"


def convert(source, recognize, language, progress=None):
    with TemporaryDirectory(prefix="workshop-pgs-") as directory:
        try:
            frames = workshop_pgs.frames(source, Path(directory))
        except (OSError, ValueError, IndexError, struct.error):
            raise ValueError("Sup to SRT conversion failed.") from None
        subtitles = [""] * len(frames)
        if frames:
            with ThreadPoolExecutor(max_workers=3) as workers:
                waiting = {workers.submit(recognize, frame.image):index for index, frame in enumerate(frames)}
                for done, completed in enumerate(as_completed(waiting), 1):
                    try:
                        subtitles[waiting[completed]] = (completed.result() or "").strip()
                    except (ValueError, OSError, subprocess.SubprocessError):
                        pass
                    if progress:
                        progress(done, len(frames), "images")
        cues = []
        for frame, text in zip(frames, subtitles):
            if not text:
                continue
            if cues and frame.start - cues[-1][1] <= 1 and duplicate(cues[-1][2], text):
                start, _, retained = cues[-1]
                cues[-1] = (start, frame.end, retained)
            else:
                cues.append((frame.start, frame.end, text))
    if not cues:
        raise ValueError("Sup to SRT conversion failed.")
    content = "".join(f"{index}\n{timestamp(start)} --> {timestamp(end)}\n{text}\n\n"
                      for index, (start, end, text) in enumerate(cues, 1))
    return {"srtContent":content, "cueCount":sum(" --> " in line.strip() for line in content.splitlines()),
            "language":language}
