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


def duplicate(first, second):
    """Whether two recognized texts are one caption read twice, allowing for a misread letter."""
    left, right = normalize(first), normalize(second)
    if not left or not right:
        return first.split() == second.split()
    digits = [[letter for letter in text if letter.isdecimal()] for text in (left, right)]
    return digits[0] == digits[1] and similarity(left, right) >= 0.9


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
