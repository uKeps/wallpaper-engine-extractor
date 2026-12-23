"""Core parser and extractor for Wallpaper Engine .pkg files."""

import contextlib
import ctypes
import errno
import functools
import itertools
import json
import math
import os
import re
import shutil
import struct
import sys
import time
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from wallpaper_engine_extractor import tex_parser
from wallpaper_engine_extractor.steam_finder import (
    PACKAGE_EXTENSIONS,
    read_json_dict,
    read_project,
    wallpaper_from_folder,
)
from wallpaper_engine_extractor.tex_parser import extract_tex_file

try:
    from PIL import Image, ImageChops
except ImportError:
    Image = ImageChops = None


@dataclass
class FileEntry:
    name: str
    offset: int
    length: int


@dataclass
class PackageInfo:
    root: str
    files: list[FileEntry]
    data_offset: int


def read_uint32(data: bytes) -> int:
    """Read a 32-bit unsigned little-endian integer from bytes."""
    return int.from_bytes(data, byteorder="little", signed=False)


def read_string(data: bytes) -> str:
    """Read a null-terminated UTF-8 string and strip padding."""
    return data.decode("utf-8", errors="replace").rstrip("\x00").strip()


PACKAGE_ERROR = "Not a Wallpaper Engine package, or the file is damaged"

# What "images only" cleanup keeps, on top of the images this run made and the textures it couldn't convert
MEDIA_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".tga", ".tif", ".tiff", ".ico", ".dds", ".avif",
    ".mp4", ".webm", ".mov", ".mkv", ".avi", ".m4v",
}
AUDIO_EXTENSIONS = {".mp3", ".wav", ".ogg", ".flac", ".m4a", ".aac", ".opus"}

# Safety limits, far above what real packages use
MAX_ENTRIES = 100_000
MAX_NAME_BYTES = 4096
MAX_COMPONENT_BYTES = 255  # what Linux file systems accept; Windows counts characters, so it takes at least as much
MAX_FOLDER_DEPTH = 64

WINDOWS_RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


class NothingToExtract(ValueError):
    """The package is fine, but it is empty or holds nothing the caller asked to keep."""


def failure_reason(exc: BaseException) -> str:
    """Why something failed, in words fit for the user. Never empty."""
    if isinstance(exc, MemoryError):
        return "Not enough memory"
    if isinstance(exc, OSError) and exc.strerror:
        return f"{exc.strerror}: {exc.filename}" if exc.filename else exc.strerror
    return str(exc).strip() or type(exc).__name__


def read_pascal_string(file: BinaryIO, what: str) -> str:
    """Read a 4-byte length prefixed string from a binary file."""
    length_bytes = file.read(4)
    if len(length_bytes) < 4:
        raise ValueError(f"{PACKAGE_ERROR}: cannot read {what}")
    length = read_uint32(length_bytes)
    # Check against the bytes left so a corrupt length can't trigger a huge read
    remaining = os.fstat(file.fileno()).st_size - file.tell()
    if length > remaining:
        raise ValueError(f"{PACKAGE_ERROR}: {what} is longer than the file")
    if length > MAX_NAME_BYTES:
        raise ValueError(f"{PACKAGE_ERROR}: {what} is too long")
    return read_string(file.read(length))


def parse_package(pkg_path: Path) -> PackageInfo:
    """Parse the header and file table of a .pkg (PKGV) or .mpkg (PKGM) package."""
    if not pkg_path.is_file():
        raise FileNotFoundError(f"Package file not found: {pkg_path}")
        
    with open(pkg_path, "rb") as f:
        root = read_pascal_string(f, "header")
        if not root.startswith(("PKGV", "PKGM")):
            raise ValueError(f"{PACKAGE_ERROR}: wrong signature")
        num_files_bytes = f.read(4)
        if len(num_files_bytes) < 4:
            raise ValueError(f"{PACKAGE_ERROR}: cannot read file count")
        num_files = read_uint32(num_files_bytes)
        if num_files > MAX_ENTRIES:
            raise ValueError(f"{PACKAGE_ERROR}: too many files ({num_files})")
        
        files: list[FileEntry] = []
        for _ in range(num_files):
            name = read_pascal_string(f, "file name")
            offset_bytes = f.read(4)
            length_bytes = f.read(4)
            if len(offset_bytes) < 4 or len(length_bytes) < 4:
                raise ValueError(f"{PACKAGE_ERROR}: truncated file entry table")
                
            offset = read_uint32(offset_bytes)
            length = read_uint32(length_bytes)
            files.append(FileEntry(name=name, offset=offset, length=length))
            
        data_offset = f.tell()
        
    return PackageInfo(root=root, files=files, data_offset=data_offset)


def wallpaper_output_name(input_path: Path) -> str:
    """A filesystem-safe folder name for a wallpaper's output.

    Uses the title from project.json next to the input, else the workshop folder
    name (numeric id), else the input's stem.
    """
    input_path = Path(input_path)
    folder = input_path if input_path.is_dir() else input_path.parent
    title = read_project(folder).get("title")
    name = title if isinstance(title, str) else ""
    if not name.strip():
        name = folder.name if input_path.is_dir() or folder.name.isdigit() else input_path.stem

    # A lone surrogate (half an emoji) can't be written in a file name
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f\ud800-\udfff]', "_", name).strip()[:60].rstrip(". ")
    stem, dot, rest = name.partition(".")
    if stem.rstrip().upper() in WINDOWS_RESERVED_NAMES:
        name = f"{stem.rstrip()}_{dot}{rest}"
    return name or "wallpaper"


# Texture names that are almost never the wallpaper itself
NOT_BACKGROUND = re.compile(r"mask|particle|fx|effect|noise|flowmap|shadow|glow", re.IGNORECASE)
MIN_MAIN_IMAGE_AREA = 64 * 64


def _tex_size(tex_path: Path) -> tuple[int, int]:
    """Image width and height from a .tex header, (0, 0) if unreadable."""
    try:
        with open(tex_path, "rb") as f:
            head = f.read(42)
        # "TEXV0005\0TEXI0001\0", format, flags, texture w/h, image w/h
        tex_w, tex_h, img_w, img_h = struct.unpack_from("<4i", head, 26)
        return (img_w or tex_w, img_h or tex_h) if head.startswith(b"TEXV") else (0, 0)
    except (OSError, struct.error):
        return (0, 0)


def _short_component(name: str) -> str:
    """A file or folder name, shortened (extension kept) if it is too long for the disk.

    Down to 100 bytes, so the whole path has a chance to fit the 260 characters Windows allows.
    """
    raw = name.encode("utf-8", "replace")
    if len(raw) <= MAX_COMPONENT_BYTES:
        return name
    tail = f"-{zlib.crc32(raw):08x}{Path(name).suffix[:20]}"
    return raw[:100 - len(tail.encode("utf-8", "replace"))].decode("utf-8", "ignore") + tail


def _inside(folder: Path, rel: str) -> Path:
    """folder/rel without touching the disk, ValueError if it leaves folder.

    Names too long for the disk come back shortened, the same way for a package entry and for the
    scene files that refer to it.

    On Windows an absolute or UNC rel (//host/share/x) replaces folder, and opening it sends the
    user's login hash to that host. Backslashes count as separators everywhere, as on Windows.
    """
    if not isinstance(rel, str):
        raise ValueError(f"{rel!r} is not a path")
    folder = Path(os.path.normpath(folder))
    path = Path(os.path.normpath(folder / rel.replace("\\", "/")))
    if not path.is_relative_to(folder):
        raise ValueError(f"{rel} is outside the package")
    return folder.joinpath(*map(_short_component, path.relative_to(folder).parts))


def _value(v):
    """Unwrap a value bound to a user property: {"user": "name", "value": ...}."""
    return v["value"] if isinstance(v, dict) and "value" in v else v


def _vec(v, n: int) -> list[float] | None:
    """First n finite numbers of a scene vector ("1.0 2.0 3.0", a list, or a single number)."""
    v = _value(v)
    if isinstance(v, bool):
        return None
    try:
        if isinstance(v, (int, float)):
            val = float(v)
            return [val] * n if math.isfinite(val) else None
        raw = v.split() if isinstance(v, str) else v
        parts = []
        for x in raw:
            if isinstance(x, bool):
                return None
            fv = float(x)
            if not math.isfinite(fv):
                return None
            parts.append(fv)
    except (TypeError, ValueError):
        return None
    return parts[:n] if len(parts) >= n else None


def _scene_main_texture(root: Path, sizes: dict[Path, tuple[int, int]]) -> Path | None:
    """The .tex of the bottom-most scene.json image layer that covers the screen, else of the largest layer."""
    json_by_rel = {
        p.relative_to(root).as_posix().casefold(): p
        for p in root.rglob("*") if p.is_file() and p.suffix.lower() == ".json"
    }
    sizes_by_rel = {t.relative_to(root).as_posix().casefold(): t for t in sizes if t.is_relative_to(root)}

    @functools.cache
    def load(rel) -> dict:
        path = _inside(root, rel)
        if not path.is_file():  # a package made on Windows may name files in another case
            path = json_by_rel.get(path.relative_to(root).as_posix().casefold(), path)
        data = json.loads(path.read_text(encoding="utf-8-sig", errors="replace"))
        return data if isinstance(data, dict) else {}

    scene = load("scene.json")
    general = _value(scene.get("general"))
    projection = _value(general.get("orthogonalprojection")) if isinstance(general, dict) else None
    screen = _vec([_value(projection.get(k)) for k in ("width", "height")], 2) if isinstance(projection, dict) else None
    objects = _value(scene.get("objects"))
    best, best_area = None, 0.0
    for obj in objects if isinstance(objects, list) else []:
        # Objects are drawn in list order, so the first full-screen one is the bottom layer
        if not isinstance(obj, dict) or not isinstance(obj.get("image"), str) or _value(obj.get("visible")) is False:
            continue
        try:
            material = load(load(obj["image"])["material"])
            tex = _inside(root / "materials", f"{material['passes'][0]['textures'][0]}.tex")
        except (OSError, ValueError, LookupError, TypeError):
            continue  # e.g. a model from Wallpaper Engine's own assets, not in this package
        tex = tex if tex in sizes else sizes_by_rel.get(tex.relative_to(root).as_posix().casefold())
        if tex is None or sizes[tex][0] * sizes[tex][1] < MIN_MAIN_IMAGE_AREA:
            continue  # not in the package, or a tiny texture stretched into a backdrop
        size = _vec(obj.get("size"), 2)
        if not size or not all(size):
            size = sizes[tex]
        scale = _vec(obj.get("scale"), 2) or [1.0, 1.0]
        w, h = abs(size[0] * scale[0]), abs(size[1] * scale[1])
        if screen and all(screen) and w >= 0.9 * screen[0] and h >= 0.9 * screen[1]:
            return tex
        if w * h > best_area:
            best, best_area = tex, w * h
    return best


MAX_COMPOSE_DIM = 16384
MAX_COMPOSE_PIXELS = 8192 * 4320  # an 8K screen; applies to the canvas and to each layer
MAX_COMPOSE_WORK = 512_000_000  # pixels summed over the layers, about 60 full-screen 4K ones
MAX_PARENTS = 64


def _layer_image_file(imgs: list[Path]) -> Path | None:
    """Pick the renderable image for a texture: frame 0 of an animated GIF, else the converted image."""
    if not imgs or imgs[0].suffix.lower() in {".mp4", ".webm"}:
        return None
    if len(imgs) >= 2 and imgs[-1].suffix.lower() == ".gif":
        return imgs[-1]
    return imgs[0]


def _valid_obj_id(raw):
    val = _value(raw)
    return val if isinstance(val, (int, str)) and not isinstance(val, bool) else None


def _resolve_layer_transform(obj: dict, by_id: dict, default_origin: tuple[float, float]):
    """Walk an object's parent chain; return None if hidden or nested too deep, else (x, y, sx, sy, rz, alpha)."""
    chain = []
    seen: set[int] = set()
    cur: dict | None = obj
    while isinstance(cur, dict):
        if id(cur) in seen:
            break
        seen.add(id(cur))
        if _value(cur.get("visible")) is False:
            return None
        chain.append(cur)
        if len(chain) > MAX_PARENTS + 1:
            return None
        parent_id = _valid_obj_id(cur.get("parent"))
        if parent_id is None:
            break
        cur = by_id.get(parent_id)
    chain.reverse()

    wx, wy = 0.0, 0.0
    wsx, wsy = 1.0, 1.0
    wrz = 0.0
    walpha = 1.0
    for idx, node in enumerate(chain):
        origin = _vec(node.get("origin"), 2)
        if origin is None:
            ox, oy = default_origin if idx == 0 else (0.0, 0.0)
        else:
            ox, oy = origin[0], origin[1]
        if wrz:
            c, s = math.cos(wrz), math.sin(wrz)
            lx, ly = ox * wsx, oy * wsy
            wx += lx * c - ly * s
            wy += lx * s + ly * c
        else:
            wx += ox * wsx
            wy += oy * wsy

        angles = _vec(node.get("angles"), 3)
        if angles:
            # Reflected parent scale reverses child rotation direction
            wrz += -angles[2] if (wsx * wsy < 0) else angles[2]
        scale = _vec(node.get("scale"), 2)
        if scale:
            wsx *= scale[0]
            wsy *= scale[1]
        alpha = _value(node.get("alpha"))
        if isinstance(alpha, (int, float)) and not isinstance(alpha, bool) and math.isfinite(float(alpha)):
            walpha *= max(0.0, min(1.0, float(alpha)))

    return wx, wy, wsx, wsy, wrz, walpha


def _tint_layer(layer, color: list[float] | None, alpha: float):
    """Apply Wallpaper Engine RGB color multiplier and alpha scalar to an RGBA Pillow image."""
    r_mul = max(0.0, min(1.0, color[0])) if color else 1.0
    g_mul = max(0.0, min(1.0, color[1])) if color else 1.0
    b_mul = max(0.0, min(1.0, color[2])) if color else 1.0
    a_mul = max(0.0, min(1.0, alpha))
    if r_mul >= 0.999 and g_mul >= 0.999 and b_mul >= 0.999 and a_mul >= 0.999:
        return layer
    r, g, b, a = layer.split()
    if r_mul < 0.999:
        r = r.point([round(i * r_mul) for i in range(256)])
    if g_mul < 0.999:
        g = g.point([round(i * g_mul) for i in range(256)])
    if b_mul < 0.999:
        b = b.point([round(i * b_mul) for i in range(256)])
    if a_mul < 0.999:
        a = a.point([round(i * a_mul) for i in range(256)])
    return Image.merge("RGBA", (r, g, b, a))


def compose_scene_image(root: Path, textures: dict[Path, list[Path]], output_path: Path) -> Path | None:
    """Compose multi-layer 2D scenes from scene.json into a single PNG image.

    Returns output_path when 2 or more visible image layers were composed, or None if Pillow is
    unavailable, scene.json is missing/invalid, the scene is too big to compose, or it has fewer than
    2 visible image layers (so single-layer scenes keep their lossless original image via
    find_main_image).
    """
    if not tex_parser.HAS_PILLOW or Image is None:
        return None
    root = Path(root)
    json_by_rel = {
        p.relative_to(root).as_posix().casefold(): p
        for p in root.rglob("*") if p.is_file() and p.suffix.lower() == ".json"
    }
    tex_by_rel = {t.relative_to(root).as_posix().casefold(): t for t in textures if t.is_relative_to(root)}

    @functools.cache
    def load_json(rel: str) -> dict:
        path = _inside(root, rel)
        if not path.is_file():
            path = json_by_rel.get(path.relative_to(root).as_posix().casefold(), path)
        data = json.loads(path.read_text(encoding="utf-8-sig", errors="replace"))
        return data if isinstance(data, dict) else {}

    try:
        scene = load_json("scene.json")
    except (OSError, ValueError):
        return None

    general = _value(scene.get("general"))
    if not isinstance(general, dict):
        return None
    projection = _value(general.get("orthogonalprojection"))
    screen = _vec([_value(projection.get(k)) for k in ("width", "height")], 2) if isinstance(projection, dict) else None
    if not screen or screen[0] <= 0 or screen[1] <= 0:
        return None
    canvas_w, canvas_h = round(screen[0]), round(screen[1])
    if canvas_w > MAX_COMPOSE_DIM or canvas_h > MAX_COMPOSE_DIM or canvas_w * canvas_h > MAX_COMPOSE_PIXELS:
        return None

    objects = _value(scene.get("objects"))
    if not isinstance(objects, list):
        return None
    by_id = {}
    for o in objects:
        if isinstance(o, dict):
            oid = _valid_obj_id(o.get("id"))
            if oid is not None:
                by_id[oid] = o

    layers, work = [], 0
    default_origin = (canvas_w / 2.0, canvas_h / 2.0)
    for obj in objects:
        if not isinstance(obj, dict) or not isinstance(obj.get("image"), str):
            continue
        transform = _resolve_layer_transform(obj, by_id, default_origin)
        if transform is None or transform[5] <= 0.0:
            continue
        try:
            model = load_json(obj["image"])
            material = load_json(model["material"])
            pass0 = material["passes"][0]
            tex = _inside(root / "materials", f"{pass0['textures'][0]}.tex")
        except (OSError, ValueError, LookupError, TypeError):
            continue
        tex = tex if tex in textures else tex_by_rel.get(tex.relative_to(root).as_posix().casefold())
        if tex is None:
            continue
        img_path = _layer_image_file(textures[tex])
        if img_path is None or not img_path.is_file():
            continue
        _wx, _wy, wsx, wsy, wrz, _alpha = transform
        if abs(wsx) < 1e-6 or abs(wsy) < 1e-6:
            continue
        try:
            with Image.open(img_path) as raw_im:  # reads the header only
                source_w, source_h = raw_im.size
        except Exception:  # noqa: S112 - unreadable layer image is skipped cleanly
            continue

        size = _vec(obj.get("size"), 2)
        base_w = size[0] if (size and size[0] > 0) else float(source_w)
        base_h = size[1] if (size and size[1] > 0) else float(source_h)
        raw_w, raw_h = abs(base_w * wsx), abs(base_h * wsy)
        if not (math.isfinite(raw_w) and math.isfinite(raw_h)) or raw_w > MAX_COMPOSE_DIM or raw_h > MAX_COMPOSE_DIM:
            continue
        tw = max(1, round(raw_w))
        th = max(1, round(raw_h))
        c_ang, s_ang = (math.cos(wrz), math.sin(wrz)) if abs(wrz) > 1e-4 else (1.0, 0.0)
        rot_w = abs(tw * c_ang) + abs(th * s_ang)
        rot_h = abs(tw * s_ang) + abs(th * c_ang)
        if any(w > MAX_COMPOSE_DIM or h > MAX_COMPOSE_DIM or w * h > MAX_COMPOSE_PIXELS
               for w, h in ((tw, th), (rot_w, rot_h))):
            continue
        work += max(tw * th, rot_w * rot_h, source_w * source_h)
        if work > MAX_COMPOSE_WORK:
            return None
        blending = str(_value(pass0.get("blending")) or "translucent").strip().lower()
        layers.append((obj, img_path, transform, blending, tw, th))

    if len(layers) < 2:
        return None

    clear = _vec(general.get("clearcolor"), 3) or [0.0, 0.0, 0.0]
    bg_rgb = tuple(max(0, min(255, round(c * 255))) for c in clear)
    canvas = Image.new("RGBA", (canvas_w, canvas_h), (*bg_rgb, 255))

    rendered = 0
    for obj, img_path, (wx, wy, wsx, wsy, wrz, walpha), blending, tw, th in layers:
        try:
            with Image.open(img_path) as raw_im:
                layer = raw_im.convert("RGBA")
        except MemoryError:
            raise  # composing without this layer would give a wrong image
        except Exception:  # noqa: S112 - corrupt layer image is skipped cleanly
            continue

        if wsx < 0:
            layer = layer.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
        if wsy < 0:
            layer = layer.transpose(Image.Transpose.FLIP_TOP_BOTTOM)
        if (tw, th) != layer.size:
            layer = layer.resize((tw, th), Image.Resampling.LANCZOS)

        color = _vec(obj.get("color"), 3)
        if blending == "normal":
            # Opaque material: source texture alpha is ignored; only object alpha applies
            layer = _tint_layer(layer, color, 1.0)
            r, g, b, _ = layer.split()
            a_val = max(0, min(255, round(walpha * 255)))
            layer = Image.merge("RGBA", (r, g, b, Image.new("L", layer.size, a_val)))
        else:
            layer = _tint_layer(layer, color, walpha)

        align = str(_value(obj.get("alignment")) or "center").strip().lower()
        dx = tw / 2.0 if "left" in align else (-tw / 2.0 if "right" in align else 0.0)
        dy = -th / 2.0 if "top" in align else (th / 2.0 if "bottom" in align else 0.0)
        if abs(wrz) > 1e-4:
            c_ang, s_ang = math.cos(wrz), math.sin(wrz)
            cx = wx + dx * c_ang - dy * s_ang
            cy_up = wy + dx * s_ang + dy * c_ang
            layer = layer.rotate(math.degrees(wrz), resample=Image.Resampling.BICUBIC, expand=True)
        else:
            cx = wx + dx
            cy_up = wy + dy
        cy_px = canvas_h - cy_up

        left = round(cx - layer.width / 2.0)
        top = round(cy_px - layer.height / 2.0)
        dst_x0 = max(0, left)
        dst_y0 = max(0, top)
        dst_x1 = min(canvas_w, left + layer.width)
        dst_y1 = min(canvas_h, top + layer.height)
        if dst_x0 >= dst_x1 or dst_y0 >= dst_y1:
            continue

        src = layer.crop((dst_x0 - left, dst_y0 - top, dst_x1 - left, dst_y1 - top))
        dst = canvas.crop((dst_x0, dst_y0, dst_x1, dst_y1))
        if blending == "additive":
            sr, sg, sb, sa = src.split()
            dr, dg, db, da = dst.split()
            blended = Image.merge("RGBA", (
                ImageChops.add(dr, ImageChops.multiply(sr, sa)),
                ImageChops.add(dg, ImageChops.multiply(sg, sa)),
                ImageChops.add(db, ImageChops.multiply(sb, sa)),
                da,
            ))
        else:
            blended = Image.alpha_composite(dst, src)
        canvas.paste(blended, (dst_x0, dst_y0))
        rendered += 1

    if rendered < 2:
        return None
    output_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.convert("RGB").save(output_path, "PNG")
    return output_path


def find_main_image(root: Path, textures: dict[Path, list[Path]]) -> Path | None:
    """Pick "the wallpaper" among the images converted from a scene's textures.

    textures maps each converted .tex (still on disk) to the images made from it. Uses the
    layers in scene.json when it can, else the largest texture that isn't a mask, effect or tiny.
    """
    images = {tex: imgs[0] for tex, imgs in textures.items() if imgs and imgs[0].suffix.lower() not in {".mp4", ".webm"}}
    sizes = {tex: _tex_size(tex) for tex in images}
    try:
        tex = _scene_main_texture(root, sizes)
    except Exception:
        tex = None  # missing or malformed scene.json
    if tex is None:
        # ponytail: name/size heuristic, wrong when a character or effect layer is bigger than the background
        candidates = [t for t in images if sizes[t][0] * sizes[t][1] >= MIN_MAIN_IMAGE_AREA
                      and not NOT_BACKGROUND.search(t.relative_to(root).as_posix())]
        tex = max(candidates, key=lambda t: (sizes[t][0] * sizes[t][1], t.stat().st_size), default=None)
    return images.get(tex)


MARKER_NAME = ".wallpaper-extractor.json"  # written last in every output folder: whose it is and how it was made
TEMP_PREFIX = ".wee-"
MOVE_ATTEMPTS = 5  # on Windows an antivirus may hold a new file for a moment
MOVE_DELAY = 0.2
# Errors of the disk, not of one file: every other file would fail too
DISK_ERRORS = {getattr(errno, name) for name in ("ENOSPC", "EDQUOT", "EROFS", "EIO") if hasattr(errno, name)}


def _raise_if_disk_error(exc: BaseException):
    if isinstance(exc, OSError) and exc.errno in DISK_ERRORS:
        raise exc


def resolve_output_dir(output_dir: Path) -> Path:
    """The real path of an output folder that may not exist yet, ValueError if a file is in its place."""
    dest = Path(output_dir).resolve()
    nearest = next((p for p in (dest, *dest.parents) if os.path.exists(p)), None)
    if nearest and not os.path.isdir(nearest):
        raise ValueError(f"Can't use {output_dir} as the output folder: {nearest.name} is a file")
    return dest


def _pid_alive(pid: int) -> bool:
    """Whether a process with the given PID is still running."""
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if sys.platform == "win32":
        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.windll.kernel32.GetLastError() != 87  # ERROR_INVALID_PARAMETER means no such process
        try:
            code = ctypes.c_ulong()
            if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == 259  # STILL_ACTIVE
            return True
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _sweep_stale_staging(folder: Path, prefix: str, own_name: str) -> None:
    """Remove stale temp folders left by killed processes for the same destination, never active ones."""
    if not os.path.isdir(folder):
        return
    with contextlib.suppress(OSError):
        for entry in os.listdir(folder):
            if entry == own_name or entry == prefix:
                shutil.rmtree(folder / entry, ignore_errors=True)
            elif entry.startswith(prefix + "-"):
                tail = entry[len(prefix) + 1:]
                try:
                    other_pid = int(tail, 16)
                except ValueError:
                    continue
                if not _pid_alive(other_pid):
                    shutil.rmtree(folder / entry, ignore_errors=True)


@contextlib.contextmanager
def staging_folder(dest: Path):
    """A temporary folder on the same disk as dest, always gone at the end, even on Ctrl-C.

    It sits inside dest if that exists, else beside it. The name includes this process's PID so two
    concurrent extractions into the same folder don't collide, while stale ones from dead processes
    are swept up automatically.
    """
    prefix = f"{TEMP_PREFIX}{zlib.crc32(dest.name.encode('utf-8', 'surrogatepass')):08x}"
    name = f"{prefix}-{os.getpid():x}"
    home = dest if dest.is_dir() else dest.parent
    stage = home / name
    created: list[Path] = []
    try:
        try:
            for parent in reversed([home, *home.parents]):
                if not os.path.isdir(parent):
                    parent.mkdir()
                    created.append(parent)
            for folder in {home, dest.parent}:
                _sweep_stale_staging(folder, prefix, name)
            stage.mkdir()
        except OSError as e:
            raise OSError(e.errno, e.strerror, str(dest)) from e
        yield stage
    except OSError as e:
        if isinstance(e.filename, str):  # the user never sees the temporary folder
            e.filename = e.filename.replace(str(stage), str(dest))
        raise
    finally:
        shutil.rmtree(stage, ignore_errors=True)
        for parent in reversed(created):
            with contextlib.suppress(OSError):
                parent.rmdir()  # only if still empty


def _move(source: Path, target: Path, attempts: int = MOVE_ATTEMPTS):
    for left in reversed(range(attempts)):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if not left:
                raise
            time.sleep(MOVE_DELAY)


def find_clashes(dest: Path, files: list[str], source: Path) -> dict[str, str]:
    """{file: reason} for the staged files that can't go into an output folder that already exists."""
    clashes = {}
    for rel in files if dest.is_dir() else ():
        target = dest / rel
        parent = target.parent.resolve()
        if not parent.is_relative_to(dest):
            clashes[rel] = "a link in the output folder leads outside of it"
            continue
        while not os.path.lexists(parent):
            parent = parent.parent
        if not os.path.isdir(parent):
            clashes[rel] = f"a file named {parent.name} is in the way"
        elif os.path.isdir(target) and not os.path.islink(target):
            clashes[rel] = "a folder with the same name is in the way"
        elif os.path.exists(target) and os.path.samefile(target, source):
            clashes[rel] = "it would overwrite the wallpaper being extracted"
    return clashes


def publish(stage: Path, dest: Path, files: list[str], marker: dict) -> dict[str, str]:
    """Move the finished files from the staging folder to dest, with their marker.

    A new dest appears all at once. In an existing one the files are replaced one by one and nothing
    else is touched. Returns {file: reason} for the ones that couldn't be moved; raises if none could.
    """
    def write_marker_bytes(raw: bytes, folder: Path):
        staged = stage / MARKER_NAME
        staged.write_bytes(raw)
        if sys.platform == "win32":
            # Explorer shows dot files: hidden, the marker doesn't sit among the user's images
            ctypes.windll.kernel32.SetFileAttributesW(str(staged), 2)  # FILE_ATTRIBUTE_HIDDEN
        if folder != stage:
            _move(staged, folder / MARKER_NAME)

    def save_marker(folder: Path, **changes):
        write_marker_bytes(json.dumps({**marker, "files": files, **changes}).encode("utf-8"), folder)

    if not dest.is_dir():
        save_marker(stage)
        _move(stage, dest)
        return {}

    previous_marker = None
    with contextlib.suppress(OSError):
        previous_marker = (dest / MARKER_NAME).read_bytes()

    # Incomplete until every file is in place, so an interruption can't pass for a finished extraction
    save_marker(dest, files=[], complete=False)
    failures: dict[str, str] = {}
    attempts = MOVE_ATTEMPTS
    for rel in files:
        target = dest / rel
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            _move(stage / rel, target, attempts)
        except OSError as e:
            _raise_if_disk_error(e)
            failures[rel] = e.strerror or failure_reason(e)
            if isinstance(e, PermissionError):
                attempts = 1  # waiting again for each of the other files could take minutes
    if failures and len(failures) == len(files):
        # Nothing in dest was replaced, so leave its previous marker state untouched
        with contextlib.suppress(OSError):
            if previous_marker is not None:
                write_marker_bytes(previous_marker, dest)
            else:
                (dest / MARKER_NAME).unlink(missing_ok=True)
        raise ValueError(f"Couldn't save any file to {dest}: {next(iter(failures.values()))}")
    save_marker(dest, files=[rel for rel in files if rel not in failures],
                complete=marker["complete"] and not failures)
    return failures


def wallpaper_key(input_path: Path) -> str:
    """What identifies a wallpaper from one run to the next, given its package, video or folder.

    The Workshop ID if its folder is named with one and has a project.json, else its full path.
    """
    input_path = Path(input_path)
    folder = input_path if input_path.is_dir() else input_path.parent
    if folder.name.isdigit() and os.path.isfile(folder / "project.json"):
        return folder.name
    if folder == input_path:
        wallpaper = wallpaper_from_folder(folder)
        input_path = (wallpaper and wallpaper.asset_path) or input_path
    return os.path.normcase(input_path.resolve())


def output_marker(source: Path, options: dict | None = None) -> dict:
    """The marker for an extraction of source, before its files and its result are known."""
    stat = source.stat()
    return {"owner": wallpaper_key(source), "size": stat.st_size, "mtime_ns": stat.st_mtime_ns, "options": options}


def output_owner(output_dir: Path) -> str | None:
    """The wallpaper_key() of the wallpaper extracted into this folder, None if there is no marker to tell."""
    owner = read_json_dict(Path(output_dir) / MARKER_NAME).get("owner")
    return owner if isinstance(owner, str) else None


def is_extracted(
    input_path: Path,
    output_dir: Path,
    extract_tex: bool = True,
    extract_all_mipmaps: bool = False,
    cleanup_non_images: bool = False,
    keep_audio: bool = False,
    main_only: bool = False,
) -> bool:
    """Whether output_dir already holds everything extracting this package or video would give.

    True only for the same wallpaper, unchanged since, extracted with the same options (they don't
    matter for a video) and without any problem, with all its files still there.
    """
    input_path, output_dir = Path(input_path), Path(output_dir)
    marker = read_json_dict(output_dir / MARKER_NAME)
    options = None
    if input_path.suffix.lower() in PACKAGE_EXTENSIONS:
        options = _package_options(extract_tex, extract_all_mipmaps, cleanup_non_images, keep_audio, main_only)
    try:
        expected = output_marker(input_path, options)
        files = marker.get("files")
        return (
            marker.get("complete") is True
            and all(marker.get(k) == v for k, v in expected.items())
            and isinstance(files, list) and bool(files)
            and all(os.path.isfile(_inside(output_dir, rel)) for rel in files)
        )
    except (OSError, ValueError):
        return False


def _package_options(
    extract_tex: bool,
    extract_all_mipmaps: bool,
    cleanup_non_images: bool,
    keep_audio: bool = False,
    main_only: bool = False,
) -> dict:
    options = {
        "extract_tex": bool(extract_tex),
        "extract_all_mipmaps": bool(extract_all_mipmaps),
        "cleanup_non_images": bool(cleanup_non_images),
    }
    if keep_audio:
        options["keep_audio"] = True
    if main_only:
        options["main_only"] = True
    return options


def _is_free(folder: Path, key: str) -> bool:
    """Whether a wallpaper may be extracted into folder without mixing with something else."""
    if not os.path.lexists(folder):  # also when output_root itself can't be used: extracting will say why
        return True
    try:
        if all(name.startswith(TEMP_PREFIX) for name in os.listdir(folder)):
            return True
    except OSError:
        return False
    return output_owner(folder) == key


def plan_outputs(inputs: list[Path], output_root: Path) -> list[tuple[Path, Path]]:
    """Give each wallpaper its own folder under output_root: [(input, output folder), ...].

    The folder is the wallpaper's title, else "title (its folder)", else "title (2)" and so on. A name
    is taken when another input of this call has it (in any case), or when that folder already exists
    with something else in it. A wallpaper extracted before gets its own folder back. Loose .tex files
    leave no marker, so for them only the other inputs of the call and the folders with one count.
    """
    output_root = Path(output_root)
    used: set[str] = set()
    wanted = []
    for input_path in map(Path, inputs):
        key = None if input_path.suffix.lower() == ".tex" else wallpaper_key(input_path)
        base = wallpaper_output_name(input_path)
        tag = (input_path if input_path.is_dir() else input_path.parent).name
        tagged = [_short_component(f"{base} ({tag})")] if tag and tag.casefold() != base.casefold() else []
        wanted.append((input_path, key, [base, *tagged]))

    # The folders that already have an owner are given back first, so a new wallpaper can't take one
    names: dict[int, str] = {}
    for i, (_path, key, options) in enumerate(wanted):
        own = next((n for n in options if key and n.casefold() not in used and output_owner(output_root / n) == key), None)
        if own:
            names[i] = own
            used.add(own.casefold())

    def is_available(name: str, key: str | None) -> bool:
        if name.casefold() in used:
            return False
        return output_owner(output_root / name) is None if key is None else _is_free(output_root / name, key)

    for i, (_path, key, options) in enumerate(wanted):
        if i not in names:
            numbered = (f"{options[0]} ({n})" for n in itertools.count(2))
            names[i] = next(n for n in itertools.chain(options, numbered) if is_available(n, key))
            used.add(names[i].casefold())
    return [(path, output_root / names[i]) for i, (path, _key, _options) in enumerate(wanted)]


def extract_package(
    pkg_path: Path,
    output_dir: Path | None = None,
    extract_tex: bool = True,
    extract_all_mipmaps: bool = False,
    cleanup_non_images: bool = False,
    log_callback=None,
    problems: list[str] | None = None,
    keep_audio: bool = False,
    main_only: bool = False,
) -> list[Path]:
    """Extract all files from a Wallpaper Engine .pkg or .mpkg package.

    Everything is written to a temporary folder first and moved to output_dir at the end, so a failed
    or interrupted extraction leaves nothing behind. To cancel one, raise from log_callback: whatever
    it raises comes out of this function, with nothing extracted.

    Args:
        pkg_path: Path to the package.
        output_dir: Optional output directory. Defaults to a folder named after the package.
        extract_tex: If True, automatically convert .tex files to standard images.
        extract_all_mipmaps: If True, convert all mipmap sizes of .tex files.
        cleanup_non_images: If True, keep only images, videos and the textures that couldn't be converted.
        log_callback: Optional callable for logging progress (e.g. log_callback(message)).
        problems: Optional list that receives "<file>: <reason>" for each file that was skipped or
            couldn't be converted.
        keep_audio: If True, keep audio files (.mp3, .wav, .ogg, etc.) during cleanup.
        main_only: If True, save only the main/composed wallpaper image (or embedded video).

    Returns:
        List of paths to the extracted/converted files.

    Raises:
        NothingToExtract: If the package is empty, or nothing is left after the cleanup.
        ValueError: If the package is damaged, or cleanup_non_images/main_only is set and none of
            its textures could be decoded.
    """
    if main_only and not extract_tex:
        raise ValueError("Cannot use main_only when texture conversion is disabled")
    pkg_path = Path(pkg_path)
    if output_dir is None:
        # Default to a folder next to the package
        output_dir = pkg_path.parent / f"{pkg_path.stem}_extracted"
    dest = resolve_output_dir(output_dir)
    log = log_callback or print
    problems = [] if problems is None else problems
    earlier_problems = len(problems)

    def report(name: str, reason: str):
        problems.append(f"{name}: {reason}")

    log(f"Reading package metadata for {pkg_path.name}...")
    info = parse_package(pkg_path)
    marker = output_marker(
        pkg_path, _package_options(extract_tex, extract_all_mipmaps, cleanup_non_images, keep_audio, main_only)
    )
    log(f"Found {len(info.files)} files inside package ({info.root})")
    if not info.files:
        raise NothingToExtract("Nothing to extract: the package is empty")

    # Never call log() inside a try that swallows exceptions: what it raises must stop the extraction
    with staging_folder(dest) as stage:
        def reason_for(e: Exception) -> str:
            return failure_reason(e).replace(str(stage), str(dest))

        extracted_paths: list[Path] = []
        tex_files: dict[Path, str] = {}  # .tex on disk -> its name in the package

        # 1. Extract raw files from the package
        with open(pkg_path, "rb") as pkg_file:
            pkg_size = os.fstat(pkg_file.fileno()).st_size
            written = 0
            for i, entry in enumerate(info.files):
                reserved = False
                try:
                    file_path = _inside(stage, entry.name)
                    rel_parts = file_path.relative_to(stage).parts
                    depth = len(rel_parts)
                    reserved = bool(rel_parts) and (
                        rel_parts[0].casefold().startswith((MARKER_NAME, TEMP_PREFIX))
                        or any(part.partition(".")[0].rstrip(" ").upper() in WINDOWS_RESERVED_NAMES for part in rel_parts)
                    )
                    if depth <= MAX_FOLDER_DEPTH + 1 and not reserved:
                        # resolve() only once the name stays inside: on Windows it opens the path (see _inside)
                        file_path = file_path.resolve()
                except ValueError:
                    file_path = stage
                if not file_path.is_relative_to(stage) or file_path == stage:
                    report(entry.name, "unsafe path")
                    log(f"Skipping unsafe path in package: {entry.name}")
                    continue

                log(f"[{i+1}/{len(info.files)}] Extracting: {entry.name}")
                if info.data_offset + entry.offset + entry.length > pkg_size:
                    raise ValueError(f"{PACKAGE_ERROR}: {entry.name} is cut off")

                reason = None
                if depth > MAX_FOLDER_DEPTH + 1:
                    reason = "too many nested folders"
                elif reserved:
                    reason = "this name is reserved"
                elif written + entry.length > pkg_size:
                    # Entries that share the same bytes: a tiny package could fill the disk
                    reason = "the files add up to more than the package holds"
                else:
                    pkg_file.seek(info.data_offset + entry.offset)
                    data = pkg_file.read(entry.length)
                    if len(data) < entry.length:
                        raise ValueError(f"{PACKAGE_ERROR}: {entry.name} is cut off")
                    try:
                        file_path.parent.mkdir(parents=True, exist_ok=True)
                        file_path.write_bytes(data)
                    except (OSError, ValueError) as e:
                        _raise_if_disk_error(e)
                        reason = getattr(e, "strerror", None) or failure_reason(e)
                        with contextlib.suppress(OSError):
                            file_path.unlink()  # half-written
                if reason:
                    report(entry.name, reason)
                    log(f"Skipping {entry.name}: {reason}")
                    continue

                written += entry.length
                extracted_paths.append(file_path)
                if file_path.suffix.lower() == ".tex":
                    tex_files[file_path] = entry.name

        # 2. Convert .tex files to standard images if requested
        converted_image_paths: list[Path] = []
        converted_tex: dict[Path, list[Path]] = {}
        first_tex_error = None
        if extract_tex and tex_files:
            log(f"Converting {len(tex_files)} .tex file(s) to standard images...")
            for tex_path, name in tex_files.items():
                log(f"Decoding texture: {tex_path.relative_to(stage)}")
                messages: list[str] = []
                try:
                    imgs = extract_tex_file(tex_path, tex_path.parent, extract_all_mipmaps, log_callback=messages.append)
                    converted_image_paths.extend(imgs)
                    converted_tex[tex_path] = imgs
                except Exception as e:
                    _raise_if_disk_error(e)
                    reason = reason_for(e)
                    first_tex_error = first_tex_error or reason
                    report(name, reason)
                    messages.append(f"Error converting texture {tex_path.name}: {reason}")
                for message in messages:
                    log(message)

        # Combine lists
        # A texture that fails halfway takes along a file of the package that it had overwritten
        all_paths = [p for p in dict.fromkeys(extracted_paths + converted_image_paths) if p.is_file()]

        # A ready-to-use image at the top of the folder, built before cleanup deletes scene.json:
        # compose multi-layer 2D scenes when possible, else copy the main background texture.
        # Best effort: a composition error falls back to find_main_image and never fails extraction.
        title = wallpaper_output_name(pkg_path)
        main_copy = message = None
        composed_copy = stage / f"{title}.png"
        try:
            main_copy = compose_scene_image(stage, converted_tex, composed_copy)
            if main_copy:
                message = f"Composed wallpaper: {composed_copy.name}"
        except Exception as e:
            _raise_if_disk_error(e)
            message = f"Couldn't compose scene layers: {reason_for(e)}"
            if composed_copy not in all_paths:
                composed_copy.unlink(missing_ok=True)  # half-written
        if message:
            log(message)
        if not main_copy:
            message = None
            try:
                main_image = find_main_image(stage, converted_tex)
                if main_image and (copy := stage / f"{title}{main_image.suffix}") not in all_paths:
                    shutil.copyfile(main_image, copy)
                    main_copy = copy
                    message = f"Main image: {copy.name}"
            except Exception as e:
                _raise_if_disk_error(e)
                message = f"Couldn't pick the main image: {reason_for(e)}"
            if message:
                log(message)
        if main_copy and main_copy not in all_paths:
            all_paths.append(main_copy)

        # When main_only is set and the scene had no full-size background (e.g. an embedded MP4
        # phone export or a tiny texture), fall back to the largest embedded video or media image.
        if main_only and not main_copy:
            videos = [p for p in all_paths if p.suffix.lower() in {".mp4", ".webm"}]
            media_imgs = [p for p in all_paths if p.suffix.lower() in MEDIA_EXTENSIONS and p not in videos]
            fallback = max(videos, key=lambda p: p.stat().st_size, default=None) or max(
                media_imgs, key=lambda p: p.stat().st_size, default=None
            )
            if fallback:
                copy = stage / f"{title}{fallback.suffix}"
                if fallback != copy:
                    shutil.copyfile(fallback, copy)
                main_copy = copy
                if main_copy not in all_paths:
                    all_paths.append(main_copy)
                log(f"Main media: {main_copy.name}")

        # 3. Clean up non-image files if requested. A .tex is only removed once it was converted, so nothing is lost.
        keep_exts = MEDIA_EXTENSIONS | AUDIO_EXTENSIONS if keep_audio else MEDIA_EXTENSIONS
        if main_only:
            log("Keeping only the main wallpaper image...")
            for file_path in all_paths:
                if file_path != main_copy:
                    with contextlib.suppress(OSError):
                        file_path.unlink(missing_ok=True)
            all_paths = [main_copy] if main_copy and main_copy.is_file() else []
        elif cleanup_non_images:
            log("Cleaning up non-image files...")
            made_here = {*converted_image_paths, main_copy}
            kept_paths: list[Path] = []
            for file_path in all_paths:
                suffix = file_path.suffix.lower()
                if file_path not in made_here and suffix not in keep_exts and (
                        suffix != ".tex" or file_path in converted_tex):
                    try:
                        file_path.unlink(missing_ok=True)
                        continue
                    except OSError:
                        pass
                kept_paths.append(file_path)
            all_paths = kept_paths
        for folder, _dirs, _files in os.walk(stage, topdown=False):
            if folder != str(stage):
                with contextlib.suppress(OSError):
                    os.rmdir(folder)  # only if empty

        failed = len(tex_files) - len(converted_tex) if extract_tex else 0
        if failed:
            log(f"{failed} of {len(tex_files)} texture(s) couldn't be converted")
            has_media = any(p.suffix.lower() in keep_exts for p in all_paths)
            # Without the cleanup the raw files were asked for too, so they are kept and the textures reported
            if (cleanup_non_images or main_only) and not converted_tex and not has_media:
                raise ValueError(f"Couldn't decode any image in this wallpaper: {first_tex_error}")

        # 4. Move the result to the output folder
        files = [p.relative_to(stage).as_posix() for p in all_paths]
        clashes = find_clashes(dest, files, pkg_path)
        for rel, reason in clashes.items():
            report(rel, reason)
            log(f"Skipping {rel}: {reason}")
        files = [rel for rel in files if rel not in clashes]
        if not files:
            if len(problems) > earlier_problems:
                raise ValueError(f"Nothing could be extracted: {problems[earlier_problems]}")
            raise NothingToExtract("Nothing to extract: no image or video in this wallpaper")
        # Logged before the move: after it, a log_callback that raises could no longer undo the extraction
        log(f"Saved {len(files)} file(s) to {output_dir}")
        failures = publish(stage, dest, files, {**marker, "complete": len(problems) == earlier_problems})
        for rel, reason in failures.items():
            report(rel, reason)
            log(f"Couldn't save {rel}: {reason}")

    return [dest / rel for rel in files if rel not in failures]
