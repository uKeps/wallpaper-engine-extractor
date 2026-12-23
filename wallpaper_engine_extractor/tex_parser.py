"""Parser and extractor for Wallpaper Engine .tex files.

The layout follows RePKG (github.com/notscuffed/repkg), which is the reference
implementation: RePKG.Application/Texture/Tex*Reader.cs.

    "TEXV0005\\0" "TEXI0001\\0"
    TEXI: format, flags, textureWidth, textureHeight, imageWidth, imageHeight, unk (7 x int32)
    TEXB: "TEXB000N\\0", imageCount, [v3+: freeImageFormat], [v4: isVideoMp4]
          per image: mipmapCount, then per mipmap:
            v1:    width, height, byteCount, bytes
            v2/v3: width, height, isLZ4, decompressedSize, byteCount, bytes
            v4:    1, 2, conditionJson\\0, 1, then the v2/v3 fields (only for MP4 textures)
    TEXS (only when flags has IsGif): "TEXS000N\\0", frameCount, [v3: gifWidth, gifHeight], frames
"""

import io
import math
import os
import struct
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

from wallpaper_engine_extractor.etc2 import decode_etc2_rgba

# Try to import Pillow for advanced image conversions (optional)
try:
    from PIL import Image
    HAS_PILLOW = True
except ImportError:
    HAS_PILLOW = False

# TexFormat (RePKG.Core/Texture/Enums/TexFormat.cs), plus ETC2 from the mobile .mpkg packages
RGBA8888, DXT5, ETC2, DXT3, DXT1, RG88, R8 = 0, 4, 5, 6, 7, 8, 9
TEX_FORMATS = {
    RGBA8888: "RGBA8888", DXT5: "DXT5", ETC2: "ETC2", DXT3: "DXT3", DXT1: "DXT1", RG88: "RG88", R8: "R8",
}

# TexFlags (RePKG.Core/Texture/Enums/TexFlags.cs)
FLAG_IS_GIF = 4
FLAG_IS_VIDEO = 32

# FreeImageFormat (RePKG.Core/Texture/Enums/FreeImageFormat.cs); -1 means raw pixels in the TEXI format.
# Extensions indexed by format id, as in RePKG's MipmapFormatExtensions.GetFileExtension.
FIF_UNKNOWN, FIF_MP4 = -1, 35
FIF_EXTENSIONS = (
    "bmp ico jpg jng koa lbm mng pbm pbm pcd pcx pgm pgm png ppm ppm ras tga tif wbmp "
    "psd cut xbm xpm dds gif hdr g3 sgi exr j2k jp2 pfm pict raw mp4"
).split()
IMAGE_SIGNATURES = (
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"\xFF\xD8\xFF", "jpg"),
    (b"GIF8", "gif"),
    (b"BM", "bmp"),
)
# Additional known signatures accepted when validating embedded image payloads (D7)
_EXTRA_EMBEDDED_SIGNATURES = (
    b"DDS ",
    b"II*\x00",
    b"MM\x00*",
    b"8BPS",
    b"v/1\x01",
    b"#?RADIANCE",
    b"\x00\x00\x01\x00",
    b"\x00\x00\x00\x0cjP  ",
    b"\xff\x4f\xff\x51",
)
# FreeImage formats that must begin with a recognized image signature (headerless formats like TGA/RAW are excluded)
_MAGIC_REQUIRED_FIFS = {0, 1, 2, 13, 18, 20, 24, 25, 26, 29, 30, 31}

# Safety limits (RePKG uses 250_000_000, but Wallpaper Engine emits 8192x8192 RGBA8888
# animated sprite sheets = 268,435,456 bytes = 256 MiB, so allow up to 512 MiB per mipmap,
# capped at 2 GiB total across all mipmaps in a single .tex file).
MAX_IMAGES = 100
MAX_MIPMAPS = 32
MAX_FRAMES = 100_000
MAX_MIPMAP_BYTES = 512 * 1024 * 1024
MAX_TOTAL_MIPMAP_BYTES = 2 * 1024 * 1024 * 1024
# LZ4 can claim 255x its own size. Raw pixels may unpack to this much, or twice what the image needs.
MIN_LZ4_ALLOWANCE = 1024 * 1024
# Embedded files are already compressed, so past this size a high ratio means a decompression bomb.
MAX_EMBEDDED_BYTES, MAX_EMBEDDED_RATIO = 64 * 1024 * 1024, 20
# GIF frames are all held in memory: allow this many pixels, or as many as the sheets have.
MIN_FRAME_PIXELS, MAX_FRAME_PIXELS = 64 * 1024 * 1024, 5 * 8192 * 8192


@dataclass
class Mipmap:
    width: int
    height: int
    stored: bytes  # as in the file, possibly LZ4-compressed
    lz4_size: int | None = None  # decompressed size, or None when stored isn't compressed

    @property
    def size(self) -> int:
        return len(self.stored) if self.lz4_size is None else self.lz4_size

    @property
    def data(self) -> bytes:
        """The texture's pixels or embedded file. Decompressed on every read, so read it once per use."""
        return self.stored if self.lz4_size is None else lz4_decompress(self.stored, self.lz4_size)


@dataclass
class Frame:
    image_id: int
    frametime: float
    x: float
    y: float
    width: float
    width_y: float
    height_x: float
    height: float


@dataclass
class TexInfo:
    container: str  # "TEXB0001".."TEXB0004"
    format: int
    flags: int
    texture_width: int
    texture_height: int
    image_width: int
    image_height: int
    image_format: int
    images: list[list[Mipmap]]
    frames: list[Frame] = field(default_factory=list)
    gif_width: int = 0
    gif_height: int = 0

    @property
    def is_gif(self) -> bool:
        return bool(self.flags & FLAG_IS_GIF)

    @property
    def is_video(self) -> bool:
        return bool(self.flags & FLAG_IS_VIDEO) or self.image_format == FIF_MP4


class _Reader:
    """Bounds-checked little-endian cursor; every overrun is a ValueError."""

    def __init__(self, data: bytes):
        self.data = data
        self.pos = 0

    def take(self, size: int, what: str) -> bytes:
        if size < 0 or self.pos + size > len(self.data):
            raise ValueError(
                f"Truncated or corrupt .tex file: {what} needs {size} bytes at offset {self.pos}, "
                f"file is {len(self.data)} bytes"
            )
        chunk = self.data[self.pos:self.pos + size]
        self.pos += size
        return chunk

    def i32(self, what: str) -> int:
        return struct.unpack("<i", self.take(4, what))[0]

    def count(self, what: str, limit: int) -> int:
        value = self.i32(what)
        if not 0 <= value <= limit:
            raise ValueError(f"Corrupt .tex file: {what} is {value} (allowed 0..{limit})")
        return value

    def cstring(self, what: str, max_len: int | None = 16) -> str:
        end_limit = len(self.data) if max_len is None else self.pos + max_len + 1
        end = self.data.find(b"\0", self.pos, end_limit)
        if end == -1:
            raise ValueError(f"Truncated or corrupt .tex file: unterminated {what} at offset {self.pos}")
        text = self.data[self.pos:end].decode("ascii", errors="replace")
        self.pos = end + 1
        return text


def lz4_decompress(src: bytes, size: int) -> bytes:
    """Decompress one LZ4 block into exactly `size` bytes (pure Python)."""
    out = bytearray()
    i, n = 0, len(src)
    while i < n:
        token = src[i]
        i += 1
        literal_len = token >> 4
        if literal_len == 15:
            while True:
                if i >= n:
                    raise ValueError("Corrupt LZ4 data: truncated literal length")
                extra = src[i]
                i += 1
                literal_len += extra
                if extra != 255:
                    break
        if i + literal_len > n or len(out) + literal_len > size:
            raise ValueError("Corrupt LZ4 data: literal run overflows")
        out += src[i:i + literal_len]
        i += literal_len
        if i >= n:
            break  # The last sequence carries literals only
        if i + 2 > n:
            raise ValueError("Corrupt LZ4 data: truncated match offset")
        offset = src[i] | src[i + 1] << 8
        i += 2
        if offset == 0 or offset > len(out):
            raise ValueError(f"Corrupt LZ4 data: invalid match offset {offset}")
        match_len = token & 15
        if match_len == 15:
            while True:
                if i >= n:
                    raise ValueError("Corrupt LZ4 data: truncated match length")
                extra = src[i]
                i += 1
                match_len += extra
                if extra != 255:
                    break
        match_len += 4
        if len(out) + match_len > size:
            raise ValueError("Corrupt LZ4 data: match overflows the decompressed size")
        start = len(out) - offset
        if match_len <= offset:
            out += out[start:start + match_len]
        else:
            # Overlapping match: the last `offset` bytes repeat as a pattern
            pattern = bytes(out[start:])
            repeats, rest = divmod(match_len, offset)
            out += pattern * repeats + pattern[:rest]
    if len(out) != size:
        raise ValueError(f"Corrupt LZ4 data: got {len(out)} bytes, expected {size}")
    return bytes(out)


def _read_mipmap(r: _Reader, version: int) -> Mipmap:
    if version == 4:
        # Unknown editor parameters; RePKG rejects anything but 1, 2, <json>, 1.
        params = (r.i32("mipmap param1"), r.i32("mipmap param2"))
        r.cstring("mipmap condition JSON", max_len=None)
        params += (r.i32("mipmap param3"),)
        if params != (1, 2, 1):
            raise ValueError(f"Unsupported TEXB0004 mipmap parameters: {params}")
    width, height = r.i32("mipmap width"), r.i32("mipmap height")
    is_lz4, decompressed_size = False, 0
    if version >= 2:
        is_lz4 = r.i32("mipmap LZ4 flag") == 1
        decompressed_size = r.i32("mipmap decompressed size")
    byte_count = r.i32("mipmap byte count")
    if byte_count > MAX_MIPMAP_BYTES:
        raise ValueError(f"Corrupt .tex file: mipmap byte count {byte_count} exceeds {MAX_MIPMAP_BYTES}")
    return Mipmap(width, height, r.take(byte_count, "mipmap data"), decompressed_size if is_lz4 else None)


def parse_tex(data: bytes, all_mipmaps: bool = True) -> TexInfo:
    """Parse a whole .tex file (bytes) into its header, images, mipmaps and frames.

    Sizes are checked here, but nothing is decompressed until Mipmap.data is read.
    all_mipmaps=False keeps only the largest mipmap of each image.
    """
    r = _Reader(data)
    magic = r.cstring("TEXV magic")
    if not magic.startswith("TEXV"):
        raise ValueError(f"Not a Wallpaper Engine texture: bad magic {magic[:16]!r}")
    magic = r.cstring("TEXI magic")
    if not magic.startswith("TEXI"):
        raise ValueError(f"Not a Wallpaper Engine texture: bad TEXI magic {magic[:16]!r}")

    fmt, flags, tex_w, tex_h, img_w, img_h, _unk = struct.unpack("<7i", r.take(28, "TEXI header"))
    if fmt not in TEX_FORMATS:
        raise ValueError(f"Unknown texture format {fmt}")

    container = r.cstring("TEXB magic")
    if container not in ("TEXB0001", "TEXB0002", "TEXB0003", "TEXB0004"):
        raise ValueError(f"Unsupported image container {container[:16]!r}")
    version = int(container[4:])
    image_count = r.count("image count", MAX_IMAGES)
    image_format = FIF_UNKNOWN
    if version >= 3:
        image_format = r.i32("FreeImage format")
    if version == 4:
        is_mp4 = r.i32("MP4 flag") == 1
        if image_format == FIF_UNKNOWN and is_mp4:
            image_format = FIF_MP4
        if image_format != FIF_MP4:
            version = 3  # TEXB0004 without MP4 uses the TEXB0003 mipmap layout
    if not FIF_UNKNOWN <= image_format <= FIF_MP4:
        raise ValueError(f"Unknown FreeImage format {image_format}")

    info = TexInfo(container, fmt, flags, tex_w, tex_h, img_w, img_h, image_format, [])
    embedded = image_format != FIF_UNKNOWN or info.is_video
    total_bytes = total_stored = 0
    for _ in range(image_count):
        mips = []
        for level in range(r.count("mipmap count", MAX_MIPMAPS)):
            mip = _read_mipmap(r, version)
            if level > 0 and not all_mipmaps:
                continue
            if not 0 <= mip.size <= MAX_MIPMAP_BYTES:
                raise ValueError(f"Corrupt .tex file: LZ4 decompressed size {mip.size} is out of range")
            total_stored += len(mip.stored)
            if embedded:
                total_bytes += mip.size
                if total_bytes > max(MAX_EMBEDDED_BYTES, MAX_EMBEDDED_RATIO * total_stored):
                    raise ValueError(
                        f"Corrupt .tex file: {total_stored} bytes claim to decompress to {total_bytes}"
                    )
            else:
                need = _pixel_bytes(fmt, mip.width, mip.height)
                if mip.lz4_size is not None and mip.size > max(2 * need, MIN_LZ4_ALLOWANCE):
                    raise ValueError(
                        f"Corrupt .tex file: LZ4 decompressed size {mip.size} is too big for "
                        f"{mip.width}x{mip.height} {TEX_FORMATS[fmt]}"
                    )
                total_bytes += max(mip.size, mip.width * mip.height * 4)
            if total_bytes > MAX_TOTAL_MIPMAP_BYTES:
                raise ValueError(f"Corrupt .tex file: total mipmap data exceeds {MAX_TOTAL_MIPMAP_BYTES} bytes")
            mips.append(mip)
        info.images.append(mips)

    if info.is_gif:
        texs = r.cstring("TEXS magic")
        if texs not in ("TEXS0001", "TEXS0002", "TEXS0003"):
            raise ValueError(f"Unsupported frame container {texs[:16]!r}")
        frame_count = r.count("frame count", MAX_FRAMES)
        if texs == "TEXS0003":
            info.gif_width, info.gif_height = r.i32("GIF width"), r.i32("GIF height")
        layout = "<if6i" if texs == "TEXS0001" else "<i7f"
        info.frames = [Frame(*struct.unpack(layout, r.take(32, "frame"))) for _ in range(frame_count)]
        # TEXS0001/0002 don't store the GIF size; RePKG takes it from the first frame.
        if (info.gif_width == 0 or info.gif_height == 0) and info.frames:
            fw, fh = info.frames[0].width, info.frames[0].height
            if not (math.isfinite(fw) and math.isfinite(fh)):
                raise ValueError("Corrupt GIF frame dimensions")
            info.gif_width, info.gif_height = int(fw), int(fh)

    return info


# --- Pixel decoding -------------------------------------------------------

_IDX2 = [bytes((b & 3, b >> 2 & 3, b >> 4 & 3, b >> 6)) for b in range(256)]
_IDX3 = [bytes((v & 7, v >> 3 & 7, v >> 6 & 7, v >> 9)) for v in range(4096)]
_NIBBLES = [bytes(((b & 15) * 17, (b >> 4) * 17)) for b in range(256)]


def _rgb565(v: int) -> tuple[int, int, int]:
    r, g, b = v >> 11 & 31, v >> 5 & 63, v & 31
    return r << 3 | r >> 2, g << 2 | g >> 4, b << 3 | b >> 2


def _color_palette(block: bytes, dxt1: bool) -> list[bytes]:
    """The 4 RGBA colors of a DXT color block (libsquish rounding, as in RePKG's DXT.cs)."""
    a, b = block[0] | block[1] << 8, block[2] | block[3] << 8
    c0, c1 = _rgb565(a), _rgb565(b)
    if dxt1 and a <= b:
        mid = bytes((x + y) // 2 for x, y in zip(c0, c1)) + b"\xff"
        return [bytes(c0) + b"\xff", bytes(c1) + b"\xff", mid, bytes(4)]
    c2 = bytes((2 * x + y) // 3 for x, y in zip(c0, c1)) + b"\xff"
    c3 = bytes((x + 2 * y) // 3 for x, y in zip(c0, c1)) + b"\xff"
    return [bytes(c0) + b"\xff", bytes(c1) + b"\xff", c2, c3]


def _dxt5_alphas(a0: int, a1: int) -> bytes:
    if a0 > a1:
        return bytes([a0, a1] + [((7 - i) * a0 + i * a1) // 7 for i in range(1, 7)])
    return bytes([a0, a1] + [((5 - i) * a0 + i * a1) // 5 for i in range(1, 5)] + [0, 255])


def decode_dxt(data: bytes, width: int, height: int, fmt: int) -> bytes:
    """Pure-Python DXT1/3/5 decoder returning RGBA bytes (the no-Pillow fallback)."""
    bw, bh = (width + 3) // 4, (height + 3) // 4
    block_size = 8 if fmt == DXT1 else 16
    color_at = 0 if fmt == DXT1 else 8
    row = bw * 16  # bytes per output row, padded to whole blocks
    out = bytearray(row * bh * 4)
    palettes: dict[bytes, list[bytes]] = {}
    alphas: dict[bytes, bytes] = {}
    o = 0
    for by in range(bh):
        for bx in range(bw):
            c = o + color_at
            key = data[c:c + 4]
            palette = palettes.get(key)
            if palette is None:
                if len(palettes) >= 65536:
                    palettes.clear()
                palette = palettes[key] = _color_palette(key, fmt == DXT1)
            indices = _IDX2[data[c + 4]] + _IDX2[data[c + 5]] + _IDX2[data[c + 6]] + _IDX2[data[c + 7]]
            pixels = bytearray(b"".join(map(palette.__getitem__, indices)))
            if fmt == DXT3:
                pixels[3::4] = b"".join(map(_NIBBLES.__getitem__, data[o:o + 8]))
            elif fmt == DXT5:
                akey = data[o:o + 2]
                codes = alphas.get(akey)
                if codes is None:
                    codes = alphas[akey] = _dxt5_alphas(data[o], data[o + 1])
                bits = int.from_bytes(data[o + 2:o + 8], "little")
                idx = _IDX3[bits & 4095] + _IDX3[bits >> 12 & 4095] + _IDX3[bits >> 24 & 4095] + _IDX3[bits >> 36]
                pixels[3::4] = bytes(map(codes.__getitem__, idx))
            dst = by * 4 * row + bx * 16
            for y in range(4):
                out[dst + y * row:dst + y * row + 16] = pixels[y * 16:y * 16 + 16]
            o += block_size
    return crop_rgba(bytes(out), bw * 4, bh * 4, width, height)


def crop_rgba(rgba: bytes, width: int, height: int, new_width: int, new_height: int) -> bytes:
    """Keep the top-left new_width x new_height pixels."""
    if (new_width, new_height) == (width, height):
        return rgba
    stride = width * 4
    return b"".join(rgba[y * stride:y * stride + new_width * 4] for y in range(new_height))


def _pixel_bytes(fmt: int, width: int, height: int) -> int:
    """How many bytes a width x height image takes in the given format; ValueError if it can't be decoded."""
    if width <= 0 or height <= 0:
        raise ValueError(f"Invalid mipmap size {width}x{height}")
    pixels = width * height
    if pixels * 4 > MAX_MIPMAP_BYTES:
        raise ValueError(f"Mipmap size {width}x{height} exceeds maximum decoded buffer ({MAX_MIPMAP_BYTES} bytes)")
    if fmt in (DXT1, DXT3, DXT5, ETC2):
        return ((width + 3) // 4) * ((height + 3) // 4) * (8 if fmt == DXT1 else 16)
    return pixels * {RGBA8888: 4, RG88: 2, R8: 1}[fmt]


def decode_pixels(fmt: int, width: int, height: int, data: bytes) -> bytes:
    """Decode one raw mipmap into RGBA bytes."""
    need = _pixel_bytes(fmt, width, height)
    if len(data) < need:
        raise ValueError(
            f"Mipmap data too short for {width}x{height} {TEX_FORMATS[fmt]}: {len(data)} of {need} bytes"
        )
    data = data[:need]

    if fmt == RGBA8888:
        return data
    if fmt in (DXT1, DXT3, DXT5):
        if HAS_PILLOW:
            n = {DXT1: 1, DXT3: 2, DXT5: 3}[fmt]
            return Image.frombytes("RGBA", (width, height), data, "bcn", n).tobytes()
        return decode_dxt(data, width, height, fmt)
    if fmt == ETC2:
        return decode_etc2_rgba(data, width, height)

    # R8 is grayscale; RG88 is gray in G and alpha in R (RePKG's RG88 pixel type).
    pixels = width * height
    rgba = bytearray(pixels * 4)
    if fmt == R8:
        rgba[0::4] = rgba[1::4] = rgba[2::4] = data
        rgba[3::4] = b"\xff" * pixels
    else:
        rgba[0::4] = rgba[1::4] = rgba[2::4] = data[1::2]
        rgba[3::4] = data[0::2]
    return bytes(rgba)


def create_bmp(width: int, height: int, bgra_data: bytes) -> bytes:
    """Construct a 32-bit BMP file in memory from raw BGRA pixel data (no external libraries)."""
    bpp = 32
    row_size = ((width * bpp + 31) // 32) * 4
    image_size = row_size * height
    file_size = 54 + image_size

    bmp = bytearray()

    # BMP Header
    bmp.extend(b"BM")                      # Signature
    bmp.extend(struct.pack("<I", file_size))# File Size
    bmp.extend(struct.pack("<H", 0))        # Reserved 1
    bmp.extend(struct.pack("<H", 0))        # Reserved 2
    bmp.extend(struct.pack("<I", 54))       # Pixel Data Offset

    # DIB Header (BITMAPINFOHEADER)
    bmp.extend(struct.pack("<I", 40))       # Header Size
    bmp.extend(struct.pack("<i", width))    # Width
    bmp.extend(struct.pack("<i", -height))   # Height (negative for top-down)
    bmp.extend(struct.pack("<H", 1))        # Color Planes
    bmp.extend(struct.pack("<H", bpp))      # Bits per Pixel (32 for BGRA)
    bmp.extend(struct.pack("<I", 0))        # Compression Method (0 = BI_RGB)
    bmp.extend(struct.pack("<I", image_size))# Image Size
    bmp.extend(struct.pack("<i", 0))        # Horizontal Resolution
    bmp.extend(struct.pack("<i", 0))        # Vertical Resolution
    bmp.extend(struct.pack("<I", 0))        # Colors in palette
    bmp.extend(struct.pack("<I", 0))        # Important colors

    # Normalize pixel data size
    if len(bgra_data) < image_size:
        bgra_data = bgra_data + b"\x00" * (image_size - len(bgra_data))
    else:
        bgra_data = bgra_data[:image_size]

    bmp.extend(bgra_data)
    return bytes(bmp)


def _check_safe_target(output_dir: Path, path: Path) -> None:
    """Refuse to write through a symlink in output_dir (prevents overwriting files outside it)."""
    root = output_dir.resolve()
    if os.path.islink(path) or not path.resolve().is_relative_to(root):
        raise ValueError(f"Can't save {path.name}: a link in the output folder leads outside of it")


def _save_rgba(rgba: bytes, width: int, height: int, output_dir: Path, name: str, written: list[Path]) -> None:
    """Save RGBA pixels as PNG with Pillow, or as a hand-built 32-bit BMP without it.

    Here and in the other writers, a path joins `written` once its file is open, so that a
    failed extraction deletes exactly the files it touched.
    """
    if HAS_PILLOW:
        path = output_dir / f"{name}.png"
        _check_safe_target(output_dir, path)
        image = Image.frombytes("RGBA", (width, height), rgba)
        with path.open("wb") as out:
            written.append(path)
            image.save(out, "PNG")
        return
    bgra = bytearray(rgba)
    bgra[0::4], bgra[2::4] = rgba[2::4], rgba[0::4]
    path = output_dir / f"{name}.bmp"
    _write_file(output_dir, path, create_bmp(width, height, bytes(bgra)), written)


def _write_file(output_dir: Path, path: Path, data: bytes, written: list[Path]) -> None:
    _check_safe_target(output_dir, path)
    with path.open("wb") as out:
        written.append(path)
        out.write(data)


def _is_webp(data: bytes) -> bool:
    return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"


def _has_known_image_signature(data: bytes) -> bool:
    return (
        any(data.startswith(sig) for sig, _ext in IMAGE_SIGNATURES)
        or _is_webp(data)
        or any(data.startswith(sig) for sig in _EXTRA_EMBEDDED_SIGNATURES)
    )


def _image_extension(data: bytes, image_format: int) -> str:
    """File extension for an embedded image: trust the magic bytes, else the FreeImage id."""
    for signature, ext in IMAGE_SIGNATURES:
        if data.startswith(signature):
            return ext
    if _is_webp(data):
        return "webp"
    if image_format in _MAGIC_REQUIRED_FIFS and not _has_known_image_signature(data):
        raise ValueError(f"Embedded {FIF_EXTENSIONS[image_format].upper()} image is damaged or not an image")
    return FIF_EXTENSIONS[image_format]


def _crop_size(info: TexInfo, mip: Mipmap) -> tuple[int, int]:
    """Visible size of a mipmap: textures are padded (e.g. to powers of two) beyond imageWidth x imageHeight."""
    if min(info.texture_width, info.texture_height, info.image_width, info.image_height) <= 0:
        return mip.width, mip.height
    return (
        min(mip.width, max(1, info.image_width * mip.width // info.texture_width)),
        min(mip.height, max(1, info.image_height * mip.height // info.texture_height)),
    )


def _open_sheet(data: bytes, convert: bool = True):
    """Open an embedded sprite sheet: as RGBA pixels, or just its header with convert=False."""
    try:
        sheet = Image.open(io.BytesIO(data))
        if sheet.width * sheet.height * 4 > MAX_MIPMAP_BYTES:
            raise ValueError(f"Sprite sheet of {sheet.width}x{sheet.height} is too big")
        return sheet.convert("RGBA") if convert else sheet
    except (OSError, SyntaxError, Image.DecompressionBombError) as e:
        raise ValueError("Can't read the sprite sheet: the embedded image is damaged, too big or not an image") from e


def _plan_gif(info: TexInfo) -> dict[int, list[tuple]]:
    """Check the whole frame table before anything is written.

    Returns {image id: [(frame index, crop box, clockwise degrees, duration in ms), ...]}, so
    each sprite sheet is decoded once and closed before the next.
    """
    plan: dict[int, list[tuple]] = {}
    sizes: dict[int, tuple[int, int]] = {}
    frame_pixels = 0
    outside = None
    for idx, f in enumerate(info.frames):
        if f.image_id not in plan:
            if not 0 <= f.image_id < len(info.images):
                raise ValueError(f"GIF frame points to missing image {f.image_id}")
            if not info.images[f.image_id]:
                raise ValueError("Animated texture has an image without mipmaps")
            mip = info.images[f.image_id][0]
            raw = info.image_format == FIF_UNKNOWN
            sizes[f.image_id] = (mip.width, mip.height) if raw else _open_sheet(mip.data, convert=False).size
            plan[f.image_id] = []
        sheet_w, sheet_h = sizes[f.image_id]
        # Rotated frames store their size in height_x/width_y instead of width/height.
        width = f.width if f.width != 0 else f.height_x
        height = f.height if f.height != 0 else f.width_y
        if not all(math.isfinite(v) for v in (f.x, f.y, width, height, f.frametime)) or not 0 <= f.frametime <= 655:
            raise ValueError("Corrupt GIF frame metadata")
        crop_w, crop_h = int(abs(width)), int(abs(height))
        if crop_w == 0 or crop_h == 0:
            raise ValueError("Corrupt GIF frame with zero size")
        if crop_w > sheet_w or crop_h > sheet_h:
            raise ValueError(f"Corrupt GIF frame size {crop_w}x{crop_h} exceeds sheet {sheet_w}x{sheet_h}")
        x, y = int(min(f.x, f.x + width)), int(min(f.y, f.y + height))
        if x >= sheet_w or y >= sheet_h or x + crop_w <= 0 or y + crop_h <= 0:
            # Real textures may list a few frames more than the sheet has room for: leave those out
            outside = outside or f"Corrupt GIF frame at {x},{y} is outside the {sheet_w}x{sheet_h} sheet"
            continue
        frame_pixels += crop_w * crop_h
        # Quarter turns, clockwise like RePKG's ImageSharp Rotate; Pillow rotates counter-clockwise.
        angle = math.atan2((height > 0) - (height < 0), (width > 0) - (width < 0))
        degrees = round(-(angle - math.pi / 4) * 180 / math.pi)
        duration = round(f.frametime * 100) * 10  # GIF delays are in centiseconds
        plan[f.image_id].append((idx, (x, y, x + crop_w, y + crop_h), degrees, duration))

    if outside and not any(plan.values()):
        raise ValueError(outside)
    limit = min(max(MIN_FRAME_PIXELS, sum(w * h for w, h in sizes.values())), MAX_FRAME_PIXELS)
    if frame_pixels > limit:
        raise ValueError(f"Animation is too big: {len(info.frames)} frames add up to {frame_pixels} of {limit} pixels")
    return plan


def _save_gif(frames: dict[int, tuple], output_dir: Path, path: Path, written: list[Path]) -> None:
    """Assemble the {index: (image, duration)} frames into an animated GIF (RePKG's ConvertToGif)."""
    _check_safe_target(output_dir, path)
    images, durations = zip(*(frames[idx] for idx in sorted(frames)))
    with path.open("wb") as out:
        written.append(path)
        try:
            images[0].save(out, "GIF", save_all=True, append_images=images[1:],
                           duration=list(durations), loop=0, disposal=2)
        except (OverflowError, struct.error) as e:  # Pillow adds up the delays of identical frames
            raise ValueError("Corrupt GIF frame metadata: a frame is shown for too long") from e


def _save_mipmap(info: TexInfo, mip: Mipmap, output_dir: Path, name: str, add_size: bool, crops: list[tuple],
                 frames: dict[int, tuple], written: list[Path]) -> None:
    """Write one mipmap, and cut its share of the GIF frames while it is decoded."""
    data = mip.data
    if info.image_format != FIF_UNKNOWN:
        # Embedded image file (PNG/JPG/...), written as-is
        if add_size:
            name += f"_{mip.width}x{mip.height}"
        _write_file(output_dir, output_dir / f"{name}.{_image_extension(data, info.image_format)}", data, written)
    else:
        width, height = _crop_size(info, mip)
        data = decode_pixels(info.format, mip.width, mip.height, data)
        if add_size:
            name += f"_{width}x{height}"
        _save_rgba(crop_rgba(data, mip.width, mip.height, width, height), width, height, output_dir, name, written)
    if not crops:
        return
    if info.image_format != FIF_UNKNOWN:
        sheet = _open_sheet(data)
    else:
        sheet = Image.frombytes("RGBA", (mip.width, mip.height), data)
    for idx, box, degrees, duration in crops:
        frame = sheet.crop(box)
        if degrees % 360:
            frame = frame.rotate(-degrees, expand=True)
        frames[idx] = frame, duration


def _extract(tex_path: Path, output_dir: Path, all_mipmaps: bool, log, written: list[Path], created: list[Path]) -> None:
    info = parse_tex(tex_path.read_bytes(), all_mipmaps)
    base_name = tex_path.stem
    if not info.images or not info.images[0]:
        raise ValueError(f"{tex_path.name} contains no image data")
    video = info.images[0][0].data if info.is_video else b""
    if info.is_video and video[4:8] != b"ftyp":
        raise ValueError(f"{tex_path.name} is a video texture without an MP4 header")
    has_gif = info.is_gif and bool(info.frames) and not info.is_video
    plan = _plan_gif(info) if has_gif and HAS_PILLOW else {}

    created += [folder for folder in (output_dir, *output_dir.parents) if not folder.exists()]
    output_dir.mkdir(parents=True, exist_ok=True)
    if info.is_video:
        _write_file(output_dir, output_dir / f"{base_name}.mp4", video, written)
        return

    frames: dict[int, tuple] = {}
    for i, image in enumerate(info.images):
        for j, mip in enumerate(image):
            _save_mipmap(info, mip, output_dir, base_name + (f"_{i}" if i else ""), all_mipmaps,
                         plan.get(i, []) if j == 0 else [], frames, written)
    if frames:
        _save_gif(frames, output_dir, output_dir / f"{base_name}.gif", written)
    elif has_gif:
        log(f"Pillow is not installed: saved the sprite sheet of {tex_path.name} but skipped the animated GIF.")


def extract_tex_file(
    tex_path: Path,
    output_dir: Path | None = None,
    extract_all_mipmaps: bool = False,
    log_callback=None,
) -> list[Path]:
    """Extract textures from a Wallpaper Engine .tex file to standard image formats.

    On any failure (a ValueError when the file is corrupt or too big), the files and folders
    this call created are deleted.

    Args:
        tex_path: Path to the .tex file.
        output_dir: Optional output directory. Defaults to the same directory as the .tex file.
        extract_all_mipmaps: If True, extract all mipmap sizes. Otherwise, only extract the largest (original) resolution.
        log_callback: Optional callable for logging warnings (e.g. log_callback(message)).

    Returns:
        List of paths to the extracted image (or video) files.
    """
    tex_path = Path(tex_path)
    if not tex_path.is_file():
        raise FileNotFoundError(f"TEX file not found: {tex_path}")
    output_dir = tex_path.parent if output_dir is None else Path(output_dir)
    written: list[Path] = []
    created: list[Path] = []
    try:
        _extract(tex_path, output_dir, extract_all_mipmaps, log_callback or print, written, created)
    except BaseException as e:
        for path in written:
            with suppress(OSError):
                path.unlink()
        for folder in created:
            with suppress(OSError):
                folder.rmdir()
        if isinstance(e, MemoryError):
            raise ValueError(f"Not enough memory to decode {tex_path.name}") from None
        raise
    return written
