"""Extract an OCR timeline and black-on-white bitmaps from a Forge PGS upload."""
from dataclasses import dataclass
from pathlib import Path
import struct

from subtitle_ops import bitmap_rows, write_subtitle_png


@dataclass
class Frame:
    start: float
    end: float
    image: Path


def segments(path, *, strict=False):
    with path.open("rb") as source:
        while header := source.read(13):
            offset = source.tell() - len(header)
            if len(header) != 13 or header[:2] != b"PG":
                if strict:
                    raise ValueError(f"Invalid PGS segment header at offset {offset}.")
                return
            pts, _, kind, length = struct.unpack(">IIBH", header[2:])
            data = source.read(length)
            if len(data) != length:
                if strict:
                    raise ValueError(f"Invalid PGS segment length at offset {offset}.")
                return
            yield pts / 90000, kind, data


def palette_entry(y, cr, cb, alpha):
    y = max(0, y - 16)
    v, u = cr - 128, cb - 128
    red, green, blue = (1.164 * y + 1.793 * v, 1.164 * y - 0.213 * v - 0.533 * u,
                        1.164 * y + 2.112 * u)
    rgb = tuple(min(255, max(0, round(value))) for value in (red, green, blue))
    return (*rgb, alpha)


def presentation(data):
    width, height = struct.unpack_from(">HH", data)
    refs = []
    offset = 11
    for _ in range(data[10]):
        if offset + 8 > len(data):
            break
        number, _, flags, x, y = struct.unpack_from(">HBBHH", data, offset)
        offset += 16 if flags & 128 and offset + 16 <= len(data) else 8
        refs.append((number, x, y))
    return width, height, refs


def render(width, height, refs, objects, colors):
    layers = [(x, y, *objects[number]) for number, x, y in refs if number in objects]
    if not layers or colors is None:
        return None
    width = min(4096, max(1, width, *(x + w for x, _, w, _, _ in layers)))
    height = min(2160, max(1, height, *(y + h for _, y, _, h, _ in layers)))
    canvas = bytearray(width * height * 4)
    for x, y, w, h, payload in layers:
        if x >= width or y >= height:
            continue
        rows = bitmap_rows(payload, w, h)
        for dy, row in enumerate(rows[:height - y], y):
            for dx, index in enumerate(row[:width - x], x):
                color = colors.get(index)
                if color is None or not color[3]:
                    continue
                alpha = color[3]
                position = (dy * width + dx) * 4
                for channel, value in enumerate(color):
                    numerator = (255 if channel == 3 else value) * alpha + canvas[position + channel] * (255 - alpha)
                    canvas[position + channel] = (numerator + 127) // 255
    left, top, right, bottom = width, height, -1, -1
    for index, alpha in enumerate(canvas[3::4]):
        if alpha:
            y, x = divmod(index, width)
            left, top = min(left, x), min(top, y)
            right, bottom = max(right, x), max(bottom, y)
    if right < 0:
        return None
    right += 1
    bottom += 1
    pixels = bytearray()
    for y in range(top, bottom):
        for x in range(left, right):
            index = (y * width + x) * 4
            red, green, blue, alpha = canvas[index:index + 4]
            luma = 0.299 * red + 0.587 * green + 0.114 * blue
            pixels.append(0 if alpha > 50 and luma > 120 else 255)
    return right - left, bottom - top, bytes(pixels)


def visually_equal(left, right):
    if len(left) != len(right):
        return False
    if left == right:
        return True
    union = shared = 0
    for a, b in zip(left, right):
        union += (not a or not b)
        shared += (not a and not b)
    return not union or shared / union >= 0.95


def frames(path, work, *, strict=False):
    palettes, objects = {}, {}
    pending = previous_pixels = None
    result = []
    for time, kind, data in segments(path, strict=strict):
        if kind == 0x14 and len(data) >= 2:
            colors = palettes.setdefault(data[0], {})
            for index in range(2, len(data) - 4, 5):
                colors[data[index]] = palette_entry(*data[index + 1:index + 5])
        elif kind == 0x15 and len(data) >= 4:
            number = int.from_bytes(data[:2], "big")
            if data[3] & 128 and len(data) >= 11:
                width, height = struct.unpack_from(">HH", data, 7)
                objects[number] = (width, height, bytearray(data[11:]))
            elif number in objects:
                objects[number][2].extend(data[4:])
        elif kind == 0x16 and len(data) >= 13:
            if data[7] == 128:
                palettes.clear()
                objects.clear()
            width, height, refs = presentation(data)
            pending = (time, data[9], width, height, refs)
        elif kind == 0x80 and pending is not None:
            start, palette, width, height, refs = pending
            pending = None
            start = start or time
            if result and start > result[-1].start:
                result[-1].end = start
            bitmap = render(width, height, refs, objects, palettes.get(palette))
            if not bitmap:
                continue
            width, height, pixels = bitmap
            if previous_pixels is not None and visually_equal(pixels, previous_pixels):
                result[-1].end = start
                continue
            image = work / f"frame_{len(result)}.png"
            rgba = {0:b"\x00\x00\x00\xff", 255:b"\xff\xff\xff\xff"}
            rows = (b"".join(rgba[pixel] for pixel in pixels[i:i + width])
                    for i in range(0, len(pixels), width))
            write_subtitle_png(rows, width, height, image, color_type=6)
            units = max(1, len(pixels) // 70) + max(1, height // 24) * 8
            result.append(Frame(start, start + max(2, min(8, 1.5 + units * 0.07)), image))
            previous_pixels = pixels
    for index, frame in enumerate(result):
        if frame.end <= frame.start:
            frame.end = frame.start + 3.5
        if index + 1 < len(result):
            frame.end = min(frame.end, result[index + 1].start)
    return result
