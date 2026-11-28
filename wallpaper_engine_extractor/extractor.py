"""Core parser and extractor for Wallpaper Engine .pkg files."""

import json
import math
import os
import re
import shutil
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from wallpaper_engine_extractor import tex_parser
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

# Files a wallpaper is made of that are not images; "images only" cleanup deletes these.
JUNK_EXTENSIONS = {
    ".json", ".lua", ".vs", ".fs", ".glsl", ".vert", ".frag",
    ".hlsl", ".fx", ".cfg", ".txt", ".xml",
}
MEDIA_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".tga", ".mp4", ".webm"}

WINDOWS_RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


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
    return read_string(file.read(length))


def parse_package(pkg_path: Path) -> PackageInfo:
    """Parse the .pkg file header and file metadata table."""
    if not pkg_path.is_file():
        raise FileNotFoundError(f"Package file not found: {pkg_path}")
        
    with open(pkg_path, "rb") as f:
        root = read_pascal_string(f, "header")
        num_files_bytes = f.read(4)
        if len(num_files_bytes) < 4:
            raise ValueError(f"{PACKAGE_ERROR}: cannot read file count")
        num_files = read_uint32(num_files_bytes)
        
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
    name = ""
    try:
        project = json.loads((folder / "project.json").read_text(encoding="utf-8", errors="replace"))
        title = project.get("title") if isinstance(project, dict) else None
        name = title if isinstance(title, str) else ""
    except (OSError, ValueError):
        pass
    if not name.strip():
        name = folder.name if input_path.is_dir() or folder.name.isdigit() else input_path.stem

    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip()[:60].rstrip(". ")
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


def _inside(folder: Path, rel: str) -> Path:
    """folder/rel without touching the disk, ValueError if it leaves folder.

    On Windows an absolute or UNC rel (//host/share/x) replaces folder, and opening it sends the
    user's login hash to that host. Backslashes count as separators everywhere, as on Windows.
    """
    if not isinstance(rel, str):
        raise ValueError(f"{rel!r} is not a path")
    folder = Path(os.path.normpath(folder))
    path = Path(os.path.normpath(folder / rel.replace("\\", "/")))
    if not path.is_relative_to(folder):
        raise ValueError(f"{rel} is outside the package")
    return path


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
MAX_COMPOSE_PIXELS = 16384 * 8192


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
    """Walk an object's parent chain; return None if hidden, else (x, y, sx, sy, rz, alpha)."""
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
    unavailable, scene.json is missing/invalid, or the scene has fewer than 2 visible image layers
    (so single-layer scenes keep their lossless original image via find_main_image).
    """
    if not tex_parser.HAS_PILLOW or Image is None:
        return None
    root = Path(root)
    json_by_rel = {
        p.relative_to(root).as_posix().casefold(): p
        for p in root.rglob("*") if p.is_file() and p.suffix.lower() == ".json"
    }
    tex_by_rel = {t.relative_to(root).as_posix().casefold(): t for t in textures if t.is_relative_to(root)}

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

    layers = []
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
        blending = str(_value(pass0.get("blending")) or "translucent").strip().lower()
        layers.append((obj, img_path, transform, blending))

    if len(layers) < 2:
        return None

    clear = _vec(general.get("clearcolor"), 3) or [0.0, 0.0, 0.0]
    bg_rgb = tuple(max(0, min(255, round(c * 255))) for c in clear)
    canvas = Image.new("RGBA", (canvas_w, canvas_h), (*bg_rgb, 255))

    rendered = 0
    for obj, img_path, (wx, wy, wsx, wsy, wrz, walpha), blending in layers:
        if abs(wsx) < 1e-6 or abs(wsy) < 1e-6:
            continue
        try:
            with Image.open(img_path) as raw_im:
                layer = raw_im.convert("RGBA")
        except Exception:
            continue

        size = _vec(obj.get("size"), 2)
        base_w = size[0] if (size and size[0] > 0) else float(layer.width)
        base_h = size[1] if (size and size[1] > 0) else float(layer.height)
        tw = max(1, round(abs(base_w * wsx)))
        th = max(1, round(abs(base_h * wsy)))
        if tw > MAX_COMPOSE_DIM or th > MAX_COMPOSE_DIM or tw * th > MAX_COMPOSE_PIXELS:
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
            rot_w = abs(tw * c_ang) + abs(th * s_ang)
            rot_h = abs(tw * s_ang) + abs(th * c_ang)
            if rot_w > MAX_COMPOSE_DIM or rot_h > MAX_COMPOSE_DIM or rot_w * rot_h > MAX_COMPOSE_PIXELS:
                continue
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


def extract_package(
    pkg_path: Path,
    output_dir: Path | None = None,
    extract_tex: bool = True,
    extract_all_mipmaps: bool = False,
    cleanup_non_images: bool = False,
    log_callback=None
) -> list[Path]:
    """Extract all files from a Wallpaper Engine .pkg package.
    
    Args:
        pkg_path: Path to the .pkg file.
        output_dir: Optional output directory. Defaults to a folder named after the package.
        extract_tex: If True, automatically convert .tex files to standard images.
        extract_all_mipmaps: If True, convert all mipmap sizes of .tex files.
        cleanup_non_images: If True, delete the non-image files this run extracted and keep only converted wallpapers.
        log_callback: Optional callable for logging progress (e.g. log_callback(message)).
        
    Returns:
        List of paths to the extracted/converted files.

    Raises:
        ValueError: If the package is damaged, or it has textures and none of them could be decoded.
    """
    pkg_path = Path(pkg_path)
    if output_dir is None:
        # Default to a folder next to the .pkg
        output_dir = pkg_path.parent / f"{pkg_path.stem}_extracted"
    else:
        output_dir = Path(output_dir)
        
    def log(msg: str):
        if log_callback:
            log_callback(msg)
        else:
            print(msg)
            
    log(f"Reading package metadata for {pkg_path.name}...")
    info = parse_package(pkg_path)
    log(f"Found {len(info.files)} files inside package ({info.root})")

    # Only after a successful parse, so a damaged package leaves no empty folder behind
    output_dir.mkdir(parents=True, exist_ok=True)
    base_path = output_dir.resolve()
    
    extracted_paths: list[Path] = []
    created_dirs: set[Path] = set()
    tex_files_to_convert: list[Path] = []
    
    # 1. Extract raw files from the package
    with open(pkg_path, "rb") as pkg_file:
        pkg_size = os.fstat(pkg_file.fileno()).st_size
        for i, file_entry in enumerate(info.files):
            try:
                # resolve() only once the name stays inside: on Windows it opens the path (see _inside)
                file_path = _inside(base_path, file_entry.name).resolve()
            except ValueError:
                file_path = base_path
            if not file_path.is_relative_to(base_path) or file_path == base_path:
                log(f"Skipping unsafe path in package: {file_entry.name}")
                continue
            for parent in file_path.parents:
                if parent == base_path or parent.exists():
                    break
                created_dirs.add(parent)
            file_path.parent.mkdir(parents=True, exist_ok=True)
            
            log(f"[{i+1}/{len(info.files)}] Extracting: {file_entry.name}")
            if info.data_offset + file_entry.offset + file_entry.length > pkg_size:
                raise ValueError(f"{PACKAGE_ERROR}: {file_entry.name} is cut off")
            pkg_file.seek(info.data_offset + file_entry.offset)
            data = pkg_file.read(file_entry.length)
            if len(data) < file_entry.length:
                raise ValueError(f"{PACKAGE_ERROR}: {file_entry.name} is cut off")
            
            with open(file_path, "wb") as f:
                f.write(data)
                
            extracted_paths.append(file_path)
            
            if file_path.suffix.lower() == ".tex":
                tex_files_to_convert.append(file_path)
                
    # 2. Convert .tex files to standard images if requested
    converted_image_paths: list[Path] = []
    converted_tex: dict[Path, list[Path]] = {}
    if extract_tex and tex_files_to_convert:
        log(f"Converting {len(tex_files_to_convert)} .tex file(s) to standard images...")
        for tex_path in tex_files_to_convert:
            try:
                log(f"Decoding texture: {tex_path.relative_to(base_path)}")
                imgs = extract_tex_file(tex_path, tex_path.parent, extract_all_mipmaps, log_callback=log)
                converted_image_paths.extend(imgs)
                converted_tex[tex_path] = imgs
            except Exception as e:
                log(f"Error converting texture {tex_path.name}: {e}")
                
    # Combine lists
    all_paths = list(dict.fromkeys(extracted_paths + converted_image_paths))

    # A ready-to-use image at the top of the folder, built before cleanup deletes scene.json:
    # compose multi-layer 2D scenes when possible, else copy the main background texture.
    # Best effort: a composition error falls back to find_main_image and never fails extraction.
    composed_copy = base_path / f"{wallpaper_output_name(pkg_path)}.png"
    composed_ok = False
    try:
        if compose_scene_image(base_path, converted_tex, composed_copy):
            if composed_copy not in all_paths:
                all_paths.append(composed_copy)
            log(f"Composed wallpaper: {composed_copy.name}")
            composed_ok = True
    except Exception as e:
        log(f"Couldn't compose scene layers: {e}")
    if not composed_ok:
        try:
            main_image = find_main_image(base_path, converted_tex)
            if main_image:
                main_copy = base_path / f"{wallpaper_output_name(pkg_path)}{main_image.suffix}"
                if main_copy not in all_paths:
                    shutil.copyfile(main_image, main_copy)
                    all_paths.append(main_copy)
                    log(f"Main image: {main_copy.name}")
        except Exception as e:
            log(f"Couldn't pick the main image: {e}")
    
    # 3. Clean up non-image files if requested. Only files this run wrote are touched,
    # and a .tex is only removed once it was converted, so nothing is lost.
    if cleanup_non_images:
        log("Cleaning up non-image files...")
        converted = set(converted_tex)
        kept_paths: list[Path] = []
        for file_path in all_paths:
            if file_path.suffix.lower() in JUNK_EXTENSIONS or file_path in converted:
                try:
                    file_path.unlink()
                except OSError:
                    kept_paths.append(file_path)
            else:
                kept_paths.append(file_path)
                    
        # Remove the folders this run created that ended up empty, deepest first
        for directory in sorted(created_dirs, key=lambda d: len(d.parts), reverse=True):
            try:
                directory.rmdir()
            except OSError:
                pass
        all_paths = kept_paths

    log(f"Saved {len(all_paths)} file(s) to {output_dir}")
    failed = len(tex_files_to_convert) - len(converted_tex) if extract_tex else 0
    if failed:
        log(f"{failed} of {len(tex_files_to_convert)} texture(s) couldn't be converted")
        has_media = any(p.suffix.lower() in MEDIA_EXTENSIONS for p in all_paths)
        if not converted_tex and not has_media:
            raise ValueError("Couldn't decode any image in this wallpaper")
        
    return all_paths
