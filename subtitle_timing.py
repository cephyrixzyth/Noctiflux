"""Move subtitles to where people speak.

Speech rises and falls a few times a second, in every language, and music and noise seldom do. How strongly the sound
does so is compared with the times at which subtitles are shown, for each shift and for the usual mix-ups of frame rates.
"""
from fractions import Fraction
import re
import wave

RATE, STEP, WINDOW = 16000, 160, 512
FRAMES = RATE // STEP
BANDS = (100, 300, 500, 800, 1200, 1800, 2600, 4000)
FILM, CINEMA, PAL = Fraction(24000, 1001), Fraction(24), Fraction(25)
SCALES = (1.0, *(float(a / b) for a in (FILM, CINEMA, PAL) for b in (FILM, CINEMA, PAL) if a != b))
FEW = 5  # So few lines say nothing about speed, and little about being right.
LONGEST = 10  # Seconds. Something that stays longer is not one spoken line.
SRT_TIMES = re.compile(r"^(\s*)(\d+):(\d\d):(\d\d)[,.](\d{1,3})(\s*-->\s*)(\d+):(\d\d):(\d\d)[,.](\d{1,3})", re.M)
ASS_TIMES = re.compile(r"^(\s*(?:Dialogue|Comment):[^,\r\n]*,\s*)(\d+):(\d\d):(\d\d)[.:](\d{1,3})(\s*,\s*)(\d+):(\d\d):(\d\d)[.:](\d{1,3})", re.M | re.I)
NOT_SPOKEN = re.compile(r"\\pos\(|\\move\(|\\p[1-9]")
SOUND_NOTE = re.compile(r"[\[(][^\])]*[\])]|[♪♫#].*", re.S)


def times(match):
    return tuple(int(hours) * 3600 + int(minutes) * 60 + int(seconds) + float("0." + rest)
                 for hours, minutes, seconds, rest in (match.group(2, 3, 4, 5), match.group(7, 8, 9, 10)))


def spoken(text, format_):
    """When each spoken line starts and ends, in seconds."""
    every, lines = [], []
    matches = list((SRT_TIMES if format_ == "srt" else ASS_TIMES).finditer(text))
    for number, match in enumerate(matches):
        start, end = times(match)
        if end <= start or format_ != "srt" and match.group(1).lstrip().lower().startswith("comment"):
            continue
        span = start, min(end, start + LONGEST)
        every.append(span)
        if format_ == "srt":
            after = matches[number + 1].start() if number + 1 < len(matches) else len(text)
            words = text[match.end():after].split("\n", 1)[-1]
            words = re.sub(r"\n\s*\d+\s*$", "", words) if number + 1 < len(matches) else words
        else:
            words = text[match.end():].split("\n", 1)[0].split(",", 7)[-1]
            if NOT_SPOKEN.search(words):
                continue
        if not SOUND_NOTE.fullmatch(re.sub(r"<[^>]*>|\{[^}]*\}", "", words).strip()):
            lines.append(span)
    return lines or every


def smooth(values, length):
    """The average of the values around each one."""
    import numpy as np

    length = min(length, len(values))
    before = length // 2
    total = np.cumsum(np.concatenate(([0.0], np.pad(values.astype(np.float64), (before, length - 1 - before), "edge"))))
    return (total[length:] - total[:-length]) / length


def speech(path):
    """How much each hundredth of a second of a 16 kHz mono WAV file sounds like speech."""
    import numpy as np

    window = np.hanning(WINDOW).astype(np.float32)
    edges = [round(edge * WINDOW / RATE) for edge in BANDS]
    bands = []
    with wave.open(str(path)) as sound:
        if (sound.getframerate(), sound.getnchannels(), sound.getsampwidth()) != (RATE, 1, 2):
            raise ValueError("Expected 16 kHz mono sound")
        rest = np.zeros(WINDOW // 2, np.float32)
        while block := sound.readframes(STEP * 20000):
            samples = np.concatenate((rest, np.frombuffer(block, "<i2").astype(np.float32) / 32768))
            count = (len(samples) - WINDOW) // STEP + 1
            if count < 1:
                rest = samples
                continue
            frames = np.lib.stride_tricks.sliding_window_view(samples, WINDOW)[::STEP][:count]
            power = np.abs(np.fft.rfft(frames * window)) ** 2
            bands.append(np.stack([power[:, low:high].sum(axis=1) for low, high in zip(edges, edges[1:])], axis=1))
            rest = samples[count * STEP:]
    if not bands:
        return np.zeros(0)
    loud = 10 * np.log10(np.concatenate(bands) + 1e-7)
    return np.mean([smooth(np.abs(smooth(band, 9) - smooth(band, 51)), 51) for band in loud.T], axis=0)


def compare(sound, spans, reach):
    """How well the spans fit the sound for each shift from -reach to reach frames, as a correlation."""
    import numpy as np

    mask = np.zeros(max(len(sound), round(max(end for _, end in spans) * FRAMES) + 1))
    if len(spans) <= FEW:
        # A line comes with the first word, so it is quiet just before.
        for start, _ in spans:
            mask[max(0, round(start * FRAMES) - FRAMES // 2):round(start * FRAMES)] = -1
    for start, end in spans:
        mask[round(start * FRAMES):max(round(end * FRAMES), round(start * FRAMES) + 1)] = 1
    size = 1 << (len(sound) + len(mask) + reach).bit_length()
    level, mask = sound - sound.mean(), mask - mask.mean()
    fit = np.fft.irfft(np.fft.rfft(level, size) * np.conj(np.fft.rfft(mask, size)), size)
    fit = np.concatenate((fit[-reach:], fit[:reach + 1])) if reach else fit[:1]
    return fit / (np.sqrt((level ** 2).sum() * (mask ** 2).sum()) or 1)


def find(sound, spans, longest_shift, change_speed=True):
    """The shift in seconds and the scale that bring the spans to the speech."""
    import numpy as np

    if not spans:
        raise ValueError("The subtitles hold no times.")
    if not len(sound) or sound.max() - sound.min() < 1e-3:
        raise ValueError("The sound holds no speech.")
    reach = round(longest_shift * FRAMES)
    shifts = np.arange(-reach, reach + 1)
    # Among places that fit equally well, the nearest one is right.
    near = 1 - .02 * np.abs(shifts) / max(reach, 1)
    found = []
    for scale in SCALES if change_speed else SCALES[:1]:
        fit = compare(sound, [(start * scale, end * scale) for start, end in spans], reach) * near
        place = int(fit.argmax())
        # Another speed has to fit clearly better than none.
        found.append((float(fit[place]) / (1 if scale == 1 else 1.05), int(shifts[place]), scale))
    fit, shift, scale = max(found)
    # Subtitles of something else also fit a little at their best place, the less the more there is to compare.
    chance = min(.2, max(1.2 / len(spans) ** .5, 4.6 / (len(sound) / FRAMES) ** .5))
    if fit <= 0 or len(spans) > FEW and fit < chance:
        raise ValueError("The subtitles do not clearly fit the speech.")
    return shift / FRAMES, scale


def move(text, format_, shift, scale):
    """The same subtitles with other times. Everything else stays as it is."""
    def stamp(seconds):
        parts = 1000 if format_ == "srt" else 100
        value = max(0, round((seconds * scale + shift) * parts))
        whole, rest = divmod(value, parts)
        clock = whole // 3600, whole // 60 % 60, whole % 60
        return f"{clock[0]:02}:{clock[1]:02}:{clock[2]:02},{rest:03}" if format_ == "srt" else f"{clock[0]}:{clock[1]:02}:{clock[2]:02}.{rest:02}"

    def change(match):
        start, end = times(match)
        return match[1] + stamp(start) + match[6] + stamp(end)

    return (SRT_TIMES if format_ == "srt" else ASS_TIMES).sub(change, text)


def synchronize(wav, text, format_, longest_shift, change_speed=True):
    """The subtitles in step with the speech of a WAV file, with the shift and the scale that were used."""
    spans = spoken(text, format_)
    shift, scale = find(speech(wav), spans, longest_shift, change_speed and len(spans) > FEW)
    return move(text, format_, shift, scale), shift, scale
