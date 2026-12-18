"""Raster report charts for mail clients that block external images."""
from bisect import bisect_right
from colorsys import hls_to_rgb
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from itertools import accumulate
from math import atan2, tau
import struct
import zlib


@dataclass(frozen=True)
class ReportChart:
    label: str
    png: bytes
    plot: dict | None = None

    def __iter__(self):
        # Mail and existing report consumers accept a label and PNG pair.
        return iter((self.label, self.png))


DIGITS = ("111101101101111","010110010010111","111001111100111","111001111001111",
            "101101111001001","111100111001111","111100111101111","111001001001001",
            "111101111101111","111101111001111")


def encode_png(width,height,pixels):
    def chunk(kind,data):
        return struct.pack(">I",len(data))+kind+data+struct.pack(">I",zlib.crc32(kind+data))
    scans=b"".join(b"\x00"+pixels[y*width*3:(y+1)*width*3] for y in range(height))
    png=b"\x89PNG\r\n\x1a\n"+chunk(b"IHDR",struct.pack(">IIBBBBB",width,height,8,2,0,0,0))
    png+=chunk(b"IDAT",zlib.compress(scans))+chunk(b"IEND",b"")
    return png


METRIC_GLYPHS = {
    "period": ("00000", "11111", "10001", "10101", "11111"),
    "video": ("11111", "10001", "10101", "10001", "11111"),
    "audio": ("00100", "00110", "00101", "11100", "11000"),
    "subtitle": ("11111", "10001", "11101", "10111", "11111"),
    "image": ("11111", "11001", "10101", "11011", "11111"),
    "files": ("01110", "01011", "01001", "01001", "01111"),
    "storage": ("01110", "10001", "11111", "10001", "01110"),
    "library": ("01100", "11111", "10001", "10001", "11111"),
    "manual": ("01110", "01010", "01110", "00100", "01110"),
    "top": ("00100", "01110", "11111", "00100", "00100"),
    "least": ("00100", "00100", "11111", "01110", "00100"),
    "average": ("00000", "10101", "11111", "10101", "00000"),
    "time-average": ("01110", "10101", "10111", "10001", "01110"),
    "time-median": ("01110", "10101", "10101", "10011", "01110"),
    "time-shortest": ("01110", "10001", "11111", "11001", "01110"),
    "time-longest": ("01110", "10001", "10011", "11011", "01110"),
}


def metric_icon(kind):
    glyph = METRIC_GLYPHS[kind]
    scale = 4
    pixels = b"".join(
        b"".join((b"\x20\x65\x97" if pixel == "1" else b"\xf0\xf5\xfa") * scale
                 for pixel in row) * scale
        for row in glyph
    )
    return encode_png(len(glyph[0]) * scale, len(glyph) * scale, pixels)


def daily_charts(rows):
    if not rows:
        return []
    values_by_day = {date.fromisoformat(day) if isinstance(day,str) else day: values for day,*values in rows}
    first, last = min(values_by_day), max(values_by_day)
    days = (last-first).days+1
    measurements = {(day-first).days: values for day,values in values_by_day.items()}
    charts=[]
    width,height=600,100
    for column,title in enumerate(("Files processed","Original bytes","Processing minutes")):
        values=[measurements.get(i,(0,0,0))[column] for i in range(days)]
        maximum=max((n for n in values if n is not None),default=0)
        pixels=bytearray(b"\xff"*(width*height*3))
        def dot(x,y,color):
            for yy in range(y-1,y+2):
                offset=(yy*width+x-1)*3
                pixels[offset:offset+9]=color*3
        for x in range(3,width-3):
            dot(x,height-5,b"\xd4\xd4\xd4")
        previous=None
        for day,value in enumerate(values):
            if value is None:
                previous=None
                continue
            x=width//2 if days==1 else round(4+(width-9)*day/(days-1))
            y=round(height-5-(height-10)*value/(maximum or 1))
            x0,y0=previous or (x,y)
            steps=max(abs(x-x0),abs(y-y0),1)
            for step in range(steps+1):
                dot(round(x0+(x-x0)*step/steps),round(y0+(y-y0)*step/steps),b"\x20\x65\x97")
            previous=x,y
        png=encode_png(width,height,pixels)
        charts.append(ReportChart(f"{title} · {first} to {last} UTC · scale 0–{maximum:g}", png))
    return charts


REPORT_SERIES_COLORS = (
    ("Blue", b"\x20\x65\x97"), ("Orange", b"\xaa\x49\x19"), ("Teal", b"\x13\x79\x73"),
    ("Purple", b"\x79\x4e\x9a"), ("Green", b"\x47\x74\x29"), ("Red", b"\xa0\x35\x52"),
)


def series_style(index):
    if index < len(REPORT_SERIES_COLORS):
        return REPORT_SERIES_COLORS[index]
    color = bytes(round(channel * 255) for channel in hls_to_rgb(((index * 47) % 360) / 360, .39, .66))
    return "#" + color.hex(), color


def series_legend(names):
    return " · ".join(f"{series_style(index)[0]}: {name}" for index, name in enumerate(names))


def processing_trends(series, first, last, *, complete_days=False):
    width, height = 600, 120
    hourly = isinstance(first, datetime)
    step = timedelta(hours=1) if hourly else timedelta(days=1)
    count = (last - first) // step + 1
    if count <= 730:
        days = range(count)
    else:
        active = {(day - first) // step for points in series.values() for day in points}
        days = sorted({0, count - 1} | {offset + delta for offset in active for delta in (-1, 0, 1)
                                        if 0 <= offset + delta < count})
    dates = [(offset, first + step * offset) for offset in days]
    plot_days = [day for _, day in dates]
    if complete_days and len(plot_days) < count:
        plot_days = [first + step * offset for offset in range(count)]
    labels = [day.isoformat().replace("+00:00", "Z") for day in plot_days]
    charts = []
    for column, title in enumerate(("Files processed", "Original bytes", "Processing seconds")):
        minimum = min(0, min((value[column] for points in series.values() for value in points.values()), default=0))
        maximum = max(0, max((value[column] for points in series.values() for value in points.values()), default=0))
        span = maximum - minimum or 1
        pixels = bytearray(b"\xff" * (width * height * 3))

        def ordinate(value):
            return round(height - 5 - (height - 10) * (value - minimum) / span)

        def dot(x, y, color):
            for row in range(y-1, y+2):
                offset = (row * width + x-1) * 3
                pixels[offset:offset+9] = color * 3

        for x in range(3, width-3):
            dot(x, ordinate(0), b"\xd4\xd4\xd4")
        for index, points in enumerate(series.values()):
            _, color = series_style(index)
            previous = None
            for offset, day in dates:
                value = points.get(day, (0, 0, 0))[column]
                x = width//2 if count == 1 else round(4 + (width-9)*offset/(count-1))
                y = ordinate(value)
                x0, y0 = previous or (x, y)
                steps = max(abs(x-x0), abs(y-y0), 1)
                for step in range(steps+1):
                    dot(round(x0 + (x-x0)*step/steps), round(y0 + (y-y0)*step/steps), color)
                previous = x, y
        label = f"{title} · {first} to {last} · Scale {minimum:g}–{maximum:g} · {series_legend(series)}"
        plot = {
            "type": "trend",
            "title": title,
            "unit": ("count", "bytes", "seconds")[column],
            "labels": labels,
            "series": [{"label": name, "values": [int(points.get(day, (0, 0, 0))[column]) for day in plot_days]}
                       for name, points in series.items()],
        }
        if hourly:
            plot["interval"] = "hour"
        charts.append(ReportChart(label, encode_png(width, height, pixels), plot))
    return charts


def library_distribution(libraries, *, titles=("Files by library", "Original bytes by library")):
    by_count = sorted(libraries, key=lambda row: row[1], reverse=True)
    by_size = sorted(libraries, key=lambda row: row[2] or 0, reverse=True)
    counts = [count for _, count, _ in by_count]
    edges = list(accumulate(counts))
    colors = [series_style(index)[1] for index in range(len(counts))]
    width, height = 600, 168
    pixels = bytearray(b"\xff" * (width * height * 3))
    radius = 74
    for y in range(-radius, radius + 1):
        for x in range(-radius, radius + 1):
            if x*x + y*y <= radius*radius:
                fraction = (atan2(x, -y) / tau) % 1
                index = min(bisect_right(edges, fraction * edges[-1]), len(colors) - 1)
                offset = ((height//2 + y)*width + width//2 + x) * 3
                pixels[offset:offset+3] = colors[index]
    names = [name for name, _, _ in by_count]
    sizes = {str(index): int(size or 0) for index, (_, _, size) in enumerate(by_size, 1)}
    indexed = " · ".join(f"{index}: {name}" for index, (name, _, _) in enumerate(by_size, 1))
    count_title, size_title = titles
    return [
        ReportChart(f"{count_title} · {series_legend(names)}", encode_png(width, height, pixels),
                    {"type": "donut", "title": count_title, "unit": "count", "points": list(zip(names, counts))}),
        ReportChart(f"{size_title} · {indexed}", distribution_chart(sizes),
                    {"type": "bar", "title": size_title, "unit": "bytes",
                     "points": [(name, int(size or 0)) for name, _, size in by_size]}),
    ]


def optimization_bars(label, buckets):
    return ReportChart(label, distribution_chart(buckets),
                       {"type": "bar", "title": label, "unit": "count", "points": list(buckets.items())})


def distribution_chart(buckets):
    """Draw file counts by measured value, with sorted numeric bucket labels."""
    width, height = 600, 160
    left, right, top, bottom = 60, width - 24, 14, height - 27
    pixels = bytearray(b"\xff" * (width * height * 3))
    grid, ink, fill = b"\xd9\xe0\xe6", b"\x23\x30\x3e", b"\x20\x65\x97"
    glyphs = dict(zip("0123456789.-", (*DIGITS, "000000000000010", "000000111000000")))

    def rectangle(x, y, w, h, color):
        stripe = color * w
        for row in range(y, y + h):
            offset = (row * width + x) * 3
            pixels[offset:offset + len(stripe)] = stripe

    def label(text, x, y):
        for position, char in enumerate(text):
            for bit, enabled in enumerate(glyphs[char]):
                if enabled == "1":
                    rectangle(x + position * 8 + bit % 3 * 2, y + bit // 3 * 2, 2, 2, ink)

    minimum, maximum = min(0, min(buckets.values())), max(0, max(buckets.values()))
    span = maximum - minimum or 1

    def ordinate(value):
        return bottom - round((bottom - top) * (value - minimum) / span)

    for count, y in ((maximum, top), (minimum, bottom)):
        rectangle(left, y, right - left, 1, grid)
        text = str(count)
        label(text, max(0, left - 8 * len(text) - 5), y - 5)

    spacing = (right - left) / len(buckets)
    label_width = max(len(value) for value in buckets) * 8
    label_interval = max(1, int((label_width + 6) / spacing) + 1)
    for index, (value, count) in enumerate(buckets.items()):
        middle = left + (index + .5) * spacing
        x, end = round(middle - spacing * .35), round(middle + spacing * .35)
        y, baseline = ordinate(count), ordinate(0)
        rectangle(x, min(y, baseline), end - x, abs(y - baseline), fill)
        if index % label_interval == 0:
            label_x = min(width - 8 * len(value), max(0, round(middle - 4 * len(value))))
            label(value, label_x, bottom + 8)
    return encode_png(width, height, pixels)


def treemap_rectangles(entries, width, height):
    def split_map(start,end,total,x,y,w,h):
        if not w or not h:
            return
        if end-start==1:
            yield start, x, y, w, h
            return
        split=start+1
        weight=entries[start][1]
        while split<end-1 and abs(total/2-weight-entries[split][1])<abs(total/2-weight):
            weight+=entries[split][1]
            split+=1
        if w>=h:
            cut=round(w*weight/total)
            yield from split_map(start,split,weight,x,y,cut,h)
            yield from split_map(split,end,total-weight,x+cut,y,w-cut,h)
        else:
            cut=round(h*weight/total)
            yield from split_map(start,split,weight,x,y,w,cut)
            yield from split_map(split,end,total-weight,x,y+cut,w,h-cut)

    total = sum(count for _, count in entries)
    if total:
        yield from split_map(0, len(entries), total, 0, 0, width, height)


def stream_treemap(entries):
    """Draw proportional tiles with numbers matching the accompanying text legend."""
    width,height=600,240
    pixels=bytearray(b"\xff"*(width*height*3))

    def rectangle(x,y,w,h,color):
        stripe=color*w
        for row in range(y,y+h):
            offset=3*(row*width+x)
            pixels[offset:offset+len(stripe)]=stripe

    for index, x, y, w, h in treemap_rectangles(entries, width, height):
        color=bytes(round(c*255) for c in hls_to_rgb(((index*47+18)%360)/360,.32,.48))
        rectangle(x,y,max(1,w-1),max(1,h-1),color)
        label=str(index+1)
        if w>=len(label)*8+4 and h>=14:
            for pos,char in enumerate(label):
                for bit,enabled in enumerate(DIGITS[int(char)]):
                    if enabled=="1":
                        rectangle(x+3+pos*8+bit%3*2,y+3+bit//3*2,2,2,b"\xff\xff\xff")
    return encode_png(width,height,pixels)


def media_treemap(label, entries):
    ranked = sorted(entries, key=lambda row: row[1], reverse=True)
    visible = [("mpeg2" if name == "mpeg2video" else name, count) for name, count in ranked[:10]]
    remainder = sum(count for _, count in ranked[10:])
    if remainder:
        visible.append(("Other", remainder))
    width, height = 600, 240
    tiles = [{"label": visible[index][0], "value": visible[index][1], "left": x / width, "top": y / height,
              "width": w / width, "height": h / height}
             for index, x, y, w, h in treemap_rectangles(visible, width, height)]
    plot = {"type": "treemap", "title": label.removesuffix(" · numbered by occurrence count"),
            "unit": "count", "tiles": tiles}
    return ReportChart(label, stream_treemap(entries), plot)
