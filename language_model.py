"""Recognizes the language of a text with the fastText model lid.176.ftz.

A text is the sum of its words and of the pieces of 2 to 4 letters in them. Each has a row of 16 numbers in the
model. A tree of yes-or-no questions then turns the sum into the likelihood of each of the 176 languages.
"""
from functools import cache
from math import exp, prod
from pathlib import Path
import struct

MODEL = Path(__file__).with_name("subtitle_language_data") / "lid.176.ftz"
MAGIC, VERSION = 793712314, 12
WORD, LABEL = 0, 1
TREE, SUPERVISED = 1, 3
MOST_KEPT = 200_000


class Source:
    def __init__(self, raw):
        self.raw, self.at = raw, 0

    def take(self, form):
        values = struct.unpack_from("<" + form, self.raw, self.at)
        self.at += struct.calcsize("<" + form)
        return values if len(values) > 1 else values[0]

    def block(self, size):
        self.at += size
        if self.at > len(self.raw):
            raise ValueError("The language model is incomplete")
        return self.raw[self.at - size:self.at]

    def text(self):
        end = self.raw.index(b"\0", self.at)
        found, self.at = self.raw[self.at:end], end + 1
        return found


class Centers:
    """Every row of the model is put together from pieces that are shared by many rows."""
    def __init__(self, source):
        width, self.pieces, self.size, self.last = source.take("4i")
        self.values = struct.unpack(f"<{width * 256}f", source.block(width * 1024))

    def piece(self, number, code):
        size = self.last if number == self.pieces - 1 else self.size
        start = number * 256 * self.size + code * size
        return self.values[start:start + size]


class PackedRows:
    def __init__(self, source):
        lengths = source.take("?")
        count, _ = source.take("2q")
        self.codes = source.block(source.take("i"))
        self.centers, self.lengths = Centers(source), None
        if lengths:
            self.lengths = source.block(count)
            self.length_centers = Centers(source)

    def row(self, number):
        pieces = self.centers.pieces
        values = [value for part in range(pieces) for value in self.centers.piece(part, self.codes[number * pieces + part])]
        if self.lengths is None:
            return values
        length = self.length_centers.piece(0, self.lengths[number])[0]
        return [value * length for value in values]


class PlainRows:
    def __init__(self, source):
        count, self.width = source.take("2q")
        self.values = struct.unpack(f"<{count * self.width}f", source.block(count * self.width * 4))

    def row(self, number):
        return self.values[number * self.width:(number + 1) * self.width]


def questions(counts):
    """For each language the questions that lead to it, as (number, answer). Frequent languages need fewer."""
    size = len(counts)
    weights, parent, answer = [*counts, *[10 ** 15] * (size - 1)], {}, {}
    leaf, node = size - 1, size
    for made in range(size, 2 * size - 1):
        pair = []
        for _ in range(2):
            if leaf >= 0 and weights[leaf] < weights[node]:
                pair.append(leaf)
                leaf -= 1
            else:
                pair.append(node)
                node += 1
        weights[made] = weights[pair[0]] + weights[pair[1]]
        for at, child in enumerate(pair):
            parent[child], answer[child] = made, at == 1
    paths = []
    for child in range(size):
        path = []
        while child in parent:
            path.append((parent[child] - size, answer[child]))
            child = parent[child]
        paths.append(path)
    return paths


def number_of(piece):
    """FNV-1a, with bytes above 127 taken as negative numbers, as fastText does."""
    value = 2166136261
    for byte in piece:
        value = (value ^ (byte if byte < 128 else byte | 0xFFFFFF00)) * 16777619 & 0xFFFFFFFF
    return value


class Model:
    def __init__(self, raw):
        source = Source(raw)
        if source.take("2i") != (MAGIC, VERSION):
            raise ValueError("The language model has an unknown format")
        settings = source.take("12i")
        source.take("d")
        groups, loss, kind, self.buckets, self.shortest, self.longest = settings[5], *settings[6:11]
        if (groups, loss, kind) != (1, TREE, SUPERVISED):
            raise ValueError("The language model is of another kind")
        size, words, _ = source.take("3i")
        _, kept = source.take("2q")
        entries = [(source.text(), *source.take("qb")) for _ in range(size)]
        self.words = {word: number for number, (word, _, entry) in enumerate(entries) if entry == WORD}
        self.pieces = {piece: words + number for piece, number in (source.take("2i") for _ in range(kept))}
        source.take("?")
        self.inputs = PackedRows(source)
        self.outputs = PackedRows(source) if source.take("?") else PlainRows(source)
        labels = [(word.decode().removeprefix("__label__"), count) for word, count, entry in entries if entry == LABEL]
        self.languages = [name for name, _ in labels]
        self.paths = questions([count for _, count in labels])
        self.known = {}

    def parts(self, word):
        """The sum of the rows of a word, and how many there are."""
        if (found := self.known.get(word)) is not None:
            return found
        numbers = [self.words[raw]] if (raw := word.encode()) in self.words else []
        framed = f"<{word}>"
        for start in range(len(framed)):
            for length in range(self.shortest, min(self.longest, len(framed) - start) + 1):
                number = self.pieces.get(number_of(framed[start:start + length].encode()) % self.buckets)
                if number is not None:
                    numbers.append(number)
        found = [sum(column) for column in zip(*map(self.inputs.row, numbers))], len(numbers)
        if len(self.known) < MOST_KEPT:
            self.known[word] = found
        return found

    def likelihoods(self, text):
        """Languages with their likelihood, or nothing when the text has no part that the model knows."""
        parts = [part for part in map(self.parts, text.split()) if part[1]]
        if not parts:
            return {}
        count = sum(size for _, size in parts)
        middle = [sum(column) / count for column in zip(*(values for values, _ in parts))]
        yes = []
        for number in range(len(self.languages) - 1):
            total = sum(one * two for one, two in zip(middle, self.outputs.row(number)))
            yes.append(1 / (1 + exp(-max(-60, min(60, total)))))
        return {name: prod(yes[number] if answer else 1 - yes[number] for number, answer in path) for name, path in zip(self.languages, self.paths)}


@cache
def model():
    try:
        raw = MODEL.read_bytes()
    except OSError as error:
        raise ValueError("The language model is not available") from error
    return Model(raw)


def likelihoods(text):
    return model().likelihoods(text)
