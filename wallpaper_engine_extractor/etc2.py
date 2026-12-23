"""Pure-Python ETC2 RGBA8 (EAC alpha) decoder, for the textures of mobile (.mpkg) packages.

Written from the Khronos Data Format Specification, "ETC2 Compressed Texture Image Formats".
Each 4x4 block is 16 bytes: 8 of EAC alpha, then 8 of color. Both are big-endian bit
fields, and both number the pixels by column: pixel i is at x = i // 4, y = i % 4.
"""

from functools import lru_cache

# (small, large) intensity modifiers of the individual and differential modes
_MODIFIERS = ((2, 8), (5, 17), (9, 29), (13, 42), (18, 60), (24, 80), (33, 106), (47, 183))
_DISTANCES = (3, 6, 11, 16, 23, 32, 41, 64)  # T and H modes
_ALPHA_MODIFIERS = (
    (-3, -6, -9, -15, 2, 5, 8, 14), (-3, -7, -10, -13, 2, 6, 9, 12),
    (-2, -5, -8, -13, 1, 4, 7, 12), (-2, -4, -6, -13, 1, 3, 5, 12),
    (-3, -6, -8, -12, 2, 5, 7, 11), (-3, -7, -9, -11, 2, 6, 8, 10),
    (-4, -7, -8, -11, 3, 6, 7, 10), (-3, -5, -8, -11, 2, 4, 7, 10),
    (-2, -6, -8, -10, 1, 5, 7, 9), (-2, -5, -8, -10, 1, 4, 7, 9),
    (-2, -4, -8, -10, 1, 3, 7, 9), (-2, -5, -7, -10, 1, 4, 6, 9),
    (-3, -4, -7, -10, 2, 3, 6, 9), (-1, -2, -3, -10, 0, 1, 2, 9),
    (-4, -6, -8, -9, 3, 5, 7, 8), (-3, -5, -7, -9, 2, 4, 6, 8),
)


def _spread(bits: int, first_column: int) -> int:
    """8 index bits (two columns) as a 16-byte integer holding one pixel per byte, row by row."""
    return sum((bits >> i & 1) << 8 * (i % 4 * 4 + i // 4 + first_column) for i in range(8))


_LEFT = [_spread(bits, 0) for bits in range(256)]
_RIGHT = [_spread(bits, 2) for bits in range(256)]
# Added to the pixels of the second sub-block, so they use palette entries 4..7
_SECOND_HALF = (_RIGHT[255] << 2, int.from_bytes(bytes(8) + b"\x04" * 8, "little"))  # [flip bit]


def _clamp(value: int) -> int:
    return 0 if value < 0 else 255 if value > 255 else value


def _shifted(color: tuple[int, int, int], delta: int) -> bytes:
    """The color with every channel moved by delta, as opaque RGBA."""
    r, g, b = color
    return bytes((_clamp(r + delta), _clamp(g + delta), _clamp(b + delta), 255))


def _planar(v: int) -> bytes:
    """Three corner colors (origin, horizontal, vertical) extrapolated over the block."""
    r6 = [v >> 57 & 63, v >> 33 & 62 | v >> 32 & 1, v >> 13 & 63]
    g7 = [v >> 50 & 64 | v >> 49 & 63, v >> 25 & 127, v >> 6 & 127]
    b6 = [v >> 43 & 32 | v >> 40 & 24 | v >> 39 & 7, v >> 19 & 63, v & 63]
    corners = ([c << 2 | c >> 4 for c in r6], [c << 1 | c >> 6 for c in g7], [c << 2 | c >> 4 for c in b6])
    out = bytearray()
    for y in range(4):
        for x in range(4):
            out += bytes(_clamp((x * (h - o) + y * (w - o) + 4 * o + 2) >> 2) for o, h, w in corners) + b"\xff"
    return bytes(out)


@lru_cache(maxsize=4096)
def _color_block(block: bytes) -> bytes:
    """Decode 8 bytes of color into 16 opaque RGBA pixels, row by row."""
    v = int.from_bytes(block, "big")
    second_half = 0
    if v >> 33 & 1:
        first = [v >> 59 & 31, v >> 51 & 31, v >> 43 & 31]
        # 3-bit signed deltas; a sum that leaves 0..31 selects one of the ETC2 modes
        r, g, b = (c + ((v >> at & 7) ^ 4) - 4 for c, at in zip(first, (56, 48, 40)))
        if not 0 <= r <= 31:  # T mode
            c1 = ((v >> 57 & 12 | v >> 56 & 3) * 17, (v >> 52 & 15) * 17, (v >> 48 & 15) * 17)
            c2 = ((v >> 44 & 15) * 17, (v >> 40 & 15) * 17, (v >> 36 & 15) * 17)
            d = _DISTANCES[v >> 33 & 6 | v >> 32 & 1]
            palette = [_shifted(c1, 0), _shifted(c2, d), _shifted(c2, 0), _shifted(c2, -d)]
        elif not 0 <= g <= 31:  # H mode
            c1 = ((v >> 59 & 15) * 17, (v >> 55 & 14 | v >> 52 & 1) * 17, (v >> 48 & 8 | v >> 47 & 7) * 17)
            c2 = ((v >> 43 & 15) * 17, (v >> 39 & 15) * 17, (v >> 35 & 15) * 17)
            d = _DISTANCES[v >> 32 & 4 | v >> 31 & 2 | (c1 >= c2)]
            palette = [_shifted(c1, d), _shifted(c1, -d), _shifted(c2, d), _shifted(c2, -d)]
        elif not 0 <= b <= 31:
            return _planar(v)
        else:
            bases = [tuple(c << 3 | c >> 2 for c in color) for color in (first, (r, g, b))]
            palette = None
    else:  # individual mode
        bases = [tuple((v >> at & 15) * 17 for at in ats) for ats in ((60, 52, 44), (56, 48, 40))]
        palette = None
    if palette is None:
        palette = []
        for base, codeword in zip(bases, (v >> 37 & 7, v >> 34 & 7)):
            small, large = _MODIFIERS[codeword]
            palette += [_shifted(base, d) for d in (small, large, -small, -large)]
        second_half = _SECOND_HALF[v >> 32 & 1]
    indices = (
        _LEFT[v & 255] | _RIGHT[v >> 8 & 255] | (_LEFT[v >> 16 & 255] | _RIGHT[v >> 24 & 255]) << 1 | second_half
    )
    return b"".join(map(palette.__getitem__, indices.to_bytes(16, "little")))


@lru_cache(maxsize=4096)
def _alpha_block(block: bytes) -> bytes:
    """Decode 8 bytes of EAC alpha into 16 values, row by row."""
    base, multiplier = block[0], block[1] >> 4
    codes = [_clamp(base + m * multiplier) for m in _ALPHA_MODIFIERS[block[1] & 15]]
    bits = int.from_bytes(block[2:], "big")
    return bytes(codes[bits >> 45 - 3 * (x * 4 + y) & 7] for y in range(4) for x in range(4))


def decode_etc2_rgba(data: bytes, width: int, height: int) -> bytes:
    """Decode an ETC2 RGBA8 image into width x height RGBA pixels."""
    row_bytes = (width + 3) // 4 * 16
    need = row_bytes * ((height + 3) // 4)
    if len(data) < need:
        raise ValueError(f"ETC2 data too short for {width}x{height}: {len(data)} of {need} bytes")
    lines = []
    for at in range(0, need, row_bytes):
        blocks = []
        for o in range(at, at + row_bytes, 16):
            pixels = bytearray(_color_block(data[o + 8:o + 16]))
            pixels[3::4] = _alpha_block(data[o:o + 8])
            blocks.append(pixels)
        for y in range(0, 64, 16):
            lines.append(b"".join([block[y:y + 16] for block in blocks])[:width * 4])
    return b"".join(lines[:height])
