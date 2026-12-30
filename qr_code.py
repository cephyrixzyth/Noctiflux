"""Draws QR codes: text as bytes, error correction level M, for the picture of two-step sign-in."""

# For each version from 1 to 40: how many correction bytes a block has, and how many blocks there are.
CORRECTION = (10, 16, 26, 18, 24, 16, 18, 22, 22, 26, 30, 22, 22, 24, 24, 28, 28, 26, 26, 26,
              26, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28)
BLOCKS = (1, 1, 1, 2, 2, 4, 4, 4, 5, 5, 5, 8, 9, 9, 10, 10, 11, 13, 14, 16,
          17, 17, 18, 20, 21, 23, 25, 26, 28, 29, 31, 33, 35, 37, 38, 40, 43, 45, 47, 49)
MASKS = (
    lambda x, y: (x + y) % 2, lambda x, y: y % 2, lambda x, y: x % 3, lambda x, y: (x + y) % 3,
    lambda x, y: (x // 3 + y // 2) % 2, lambda x, y: x * y % 2 + x * y % 3,
    lambda x, y: (x * y % 2 + x * y % 3) % 2, lambda x, y: ((x + y) % 2 + x * y % 3) % 2,
)
FINDER_LIKE = ([1, 0, 1, 1, 1, 0, 1, 0, 0, 0, 0], [0, 0, 0, 0, 1, 0, 1, 1, 1, 0, 1])


def multiply(one, two):
    """In the field of 256 elements that QR codes use."""
    product = 0
    while two:
        if two & 1:
            product ^= one
        one = one << 1 ^ (0x11D if one & 128 else 0)
        two >>= 1
    return product


def generator(degree):
    result, root = [0] * (degree - 1) + [1], 1
    for _ in range(degree):
        for at in range(degree):
            result[at] = multiply(result[at], root)
            if at + 1 < degree:
                result[at] ^= result[at + 1]
        root = multiply(root, 2)
    return result


def correction(data, divisor):
    rest = [0] * len(divisor)
    for value in data:
        factor = value ^ rest.pop(0)
        rest.append(0)
        if factor:
            rest = [old ^ multiply(part, factor) for old, part in zip(rest, divisor)]
    return rest


def alignment(version):
    """Where the centers of the small squares are, in both directions."""
    if version == 1:
        return []
    count, last = version // 7 + 2, version * 4 + 10
    step = 26 if version == 32 else (version * 4 + count * 2 + 1) // (count * 2 - 2) * 2
    return [6] + [last - step * number for number in reversed(range(count - 1))]


def capacity(version):
    """All bytes that fit, correction included."""
    bits = (16 * version + 128) * version + 64
    if version > 1:
        count = version // 7 + 2
        bits -= (25 * count - 10) * count - 55
    if version > 6:
        bits -= 36
    return bits // 8


def codewords(raw):
    for version in range(1, 41):
        blocks, extra = BLOCKS[version - 1], CORRECTION[version - 1]
        total = capacity(version)
        room = total - blocks * extra
        length_bits = 8 if version < 10 else 16
        if 4 + length_bits + 8 * len(raw) <= room * 8:
            break
    else:
        raise ValueError("This text is too long for a QR code")
    bits = f"0100{len(raw):0{length_bits}b}" + "".join(f"{value:08b}" for value in raw)
    bits += "0" * min(4, room * 8 - len(bits))
    bits += "0" * (-len(bits) % 8)
    data = [int(bits[at:at + 8], 2) for at in range(0, len(bits), 8)]
    data += [(0xEC, 0x11)[number % 2] for number in range(room - len(data))]

    divisor, short = generator(extra), total // blocks - extra
    longer = total % blocks  # So many blocks at the end hold one byte more.
    parts, at = [], 0
    for number in range(blocks):
        size = short + (number >= blocks - longer)
        parts.append(data[at:at + size])
        at += size
    checks = [correction(part, divisor) for part in parts]
    woven = [part[at] for at in range(short + 1) for part in parts if at < len(part)]
    return version, woven + [check[at] for at in range(extra) for check in checks]


def remainder(value, divisor, bits):
    rest = value << bits
    while rest.bit_length() > bits:
        rest ^= divisor << rest.bit_length() - divisor.bit_length()
    return value << bits | rest


def penalty(rows):
    """How hard a code is to read. The mask with the lowest value is used."""
    size, points = len(rows), 0
    for lines in (rows, [list(column) for column in zip(*rows)]):
        for line in lines:
            length = 1
            for at in range(1, size + 1):
                if at < size and line[at] == line[at - 1]:
                    length += 1
                else:
                    points += length - 2 if length >= 5 else 0
                    length = 1
            points += 40 * sum(line[at:at + 11] in FINDER_LIKE for at in range(size - 10))
    points += 3 * sum(rows[y][x] == rows[y][x + 1] == rows[y + 1][x] == rows[y + 1][x + 1] for y in range(size - 1) for x in range(size - 1))
    dark = sum(map(sum, rows))
    return points + 10 * (abs(dark * 20 - size * size * 10) // (size * size))


def matrix(text):
    """The rows of the code without its white edge, 1 for a dark square."""
    version, stream = codewords(text.encode())
    size = version * 4 + 17
    rows, fixed = [[0] * size for _ in range(size)], [[False] * size for _ in range(size)]

    def put(x, y, dark):
        rows[y][x], fixed[y][x] = int(dark), True

    for at in range(size):
        put(6, at, at % 2 == 0)
        put(at, 6, at % 2 == 0)
    for left, top in ((3, 3), (size - 4, 3), (3, size - 4)):
        for dy in range(-4, 5):
            for dx in range(-4, 5):
                if 0 <= left + dx < size and 0 <= top + dy < size:
                    put(left + dx, top + dy, max(abs(dx), abs(dy)) not in (2, 4))
    centers = alignment(version)
    for y in centers:
        for x in centers:
            if (x, y) not in ((6, 6), (6, size - 7), (size - 7, 6)):
                for dy in range(-2, 3):
                    for dx in range(-2, 3):
                        put(x + dx, y + dy, max(abs(dx), abs(dy)) != 1)
    if version >= 7:
        note = remainder(version, 0x1F25, 12)
        for bit in range(18):
            across, down = size - 11 + bit % 3, bit // 3
            put(across, down, note >> bit & 1)
            put(down, across, note >> bit & 1)

    def note_mask(mask):
        note = remainder(mask, 0x537, 10) ^ 0x5412  # Level M is 0.
        for bit in range(15):
            dark = note >> bit & 1
            put(8, bit if bit < 6 else bit + 1 if bit < 8 else size - 15 + bit, dark)
            put(size - 1 - bit if bit < 8 else 7 if bit == 8 else 14 - bit, 8, dark)
        put(8, size - 8, True)

    note_mask(0)
    bits = "".join(f"{value:08b}" for value in stream)
    at, up = 0, True
    for right in (*range(size - 1, 6, -2), 5, 3, 1):
        for y in range(size - 1, -1, -1) if up else range(size):
            for x in (right, right - 1):
                if not fixed[y][x]:
                    rows[y][x] = int(at < len(bits) and bits[at] == "1")
                    at += 1
        up = not up

    plain, best = rows, None
    for mask, flips in enumerate(MASKS):
        rows = [[value if fixed[y][x] else value ^ (flips(x, y) == 0) for x, value in enumerate(row)] for y, row in enumerate(plain)]
        note_mask(mask)
        points = penalty(rows)
        if best is None or points < best[0]:
            best = points, rows
    return best[1]


def svg(text, *, scale=5, border=3):
    """The code as a picture, dark on white."""
    rows = matrix(text)
    side = len(rows) + 2 * border
    lines = "".join(f"M{x + border} {y + border}h1v1h-1z" for y, row in enumerate(rows) for x, dark in enumerate(row) if dark)
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{side * scale}" height="{side * scale}" viewBox="0 0 {side} {side}" shape-rendering="crispEdges">'
            f'<path fill="#fff" d="M0 0h{side}v{side}H0z"/><path d="{lines}"/></svg>')
