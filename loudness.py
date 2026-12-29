"""Measures how loud sound is, after EBU R128, from the blocks of 0.4 seconds that FFmpeg reports."""
import math
import re
from typing import NamedTuple

BLOCK = re.compile(rb"lavfi\.r128\.M=(\S+)")
PEAK = re.compile(rb"Peak level dB: (\S+)")
SILENCE, BELOW_AVERAGE = -70, 10  # LUFS, and LU under the first average: such blocks do not count.
FILTERS = "astats=measure_perchannel=none:measure_overall=Peak_level,ebur128=metadata=1:framelog=verbose,ametadata=print:key=lavfi.r128.M:file=-"


class Sound(NamedTuple):
    blocks: list
    peak: float  # The highest sample in dB, where 0 is the loudest a file normally holds.


def command(ffmpeg, path, options=()):
    return [ffmpeg, "-hide_banner", "-nostats", "-nostdin", *options, "-i", path, "-map", "0:a:0", "-af", FILTERS, "-f", "null", "-"]


def read(stdout, stderr):
    """What FFmpeg said about a file. The first three blocks are not full yet."""
    blocks = [float(value) for value in BLOCK.findall(stdout)][3:]
    peaks = PEAK.findall(stderr)
    return Sound([value for value in blocks if value > SILENCE], float(peaks[-1]) if peaks else -math.inf)


def energy(value):
    return 10 ** (value / 10)


def loudness(*sounds):
    """The loudness of one song, or of several taken as an album, in LUFS. None when nothing can be heard."""
    blocks = [value for sound in sounds for value in sound.blocks]
    if not blocks:
        return None
    least = 10 * math.log10(math.fsum(map(energy, blocks)) / len(blocks)) - BELOW_AVERAGE
    blocks = [value for value in blocks if value > least]
    return 10 * math.log10(math.fsum(map(energy, blocks)) / len(blocks))


def gain(target, *sounds):
    """How many dB bring the sounds to the target. A gain that makes them louder stops where they would distort."""
    if (found := loudness(*sounds)) is None:
        return None
    change = target - found
    return min(change, -max(sound.peak for sound in sounds)) if change > 0 else change
