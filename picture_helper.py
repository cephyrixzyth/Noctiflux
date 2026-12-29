"""Enlarges raw pictures from standard input with a local model, in its own process. Writes raw pictures."""
import os
import sys

import ncnn
import numpy

TILE, EDGE = 192, 12
FILES = {"enlarge-fast": "realesr-animevideov3-x{}", "enlarge-photo": "realesrgan-x4plus", "enlarge-drawing": "realesrgan-x4plus-anime"}


def network(folder, style, factor):
    net = ncnn.Net()
    net.opt.num_threads = max(1, (os.cpu_count() or 2) - 1)
    try:
        net.opt.use_vulkan_compute = ncnn.get_gpu_count() > 0 and ncnn.get_gpu_info(ncnn.get_default_gpu_index()).type() != 3
    except (AttributeError, RuntimeError):
        net.opt.use_vulkan_compute = False
    name = os.path.join(folder, FILES[style].format(factor))
    if net.load_param(name + ".param") or net.load_model(name + ".bin"):
        raise SystemExit("The model cannot be read")
    return net


def enlarge(net, picture, factor):
    """In tiles, because a whole picture needs too much memory. Tiles overlap, so their borders do not show."""
    height, width = picture.shape[:2]
    padded = numpy.pad(picture, ((EDGE, EDGE), (EDGE, EDGE), (0, 0)), "symmetric" if min(height, width) >= EDGE else "edge")
    made = numpy.empty((height * factor, width * factor, 3), numpy.uint8)
    for top in range(0, height, TILE):
        for left in range(0, width, TILE):
            piece = padded[top:min(top + TILE, height) + 2 * EDGE, left:min(left + TILE, width) + 2 * EDGE]
            work = net.create_extractor()
            work.input("data", ncnn.Mat(numpy.ascontiguousarray(piece.transpose(2, 0, 1), numpy.float32) / 255))
            code, out = work.extract("output")
            if code:
                raise SystemExit("The model could not work on this picture")
            out = numpy.array(out)[:, EDGE * factor:-EDGE * factor, EDGE * factor:-EDGE * factor]
            made[top * factor:top * factor + out.shape[1], left * factor:left * factor + out.shape[2]] = numpy.clip(out.transpose(1, 2, 0) * 255 + .5, 0, 255)
    return made


def main(folder, style, factor, width, height):
    factor, width, height = int(factor), int(width), int(height)
    net, size, before = network(folder, style, factor), width * height * 3, None
    while raw := sys.stdin.buffer.read(size):
        if len(raw) != size:
            raise SystemExit("The picture is not complete")
        # Films repeat pictures, and drawn ones often do.
        if raw != before:
            made, before = enlarge(net, numpy.frombuffer(raw, numpy.uint8).reshape(height, width, 3), factor).tobytes(), raw
        sys.stdout.buffer.write(made)


if __name__ == "__main__":
    main(*sys.argv[1:])
