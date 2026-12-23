"""Detects Wallpaper Engine wallpapers installed via Steam Workshop."""

import json
import os
import platform
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

WALLPAPER_ENGINE_APP_ID = "431960"
PACKAGE_EXTENSIONS = (".pkg", ".mpkg")  # .mpkg is the package Wallpaper Engine sends to phones
MAX_JSON_BYTES = 8 * 1024 * 1024


def read_json_dict(path: Path) -> dict:
    """The object in a JSON file, {} if the file is missing, unreadable, malformed or not an object."""
    try:
        with open(path, "rb") as f:
            raw = f.read(MAX_JSON_BYTES)
        # detect_encoding also covers a byte order mark and UTF-16
        data = json.loads(raw.decode(json.detect_encoding(raw), errors="replace"))
    except (OSError, ValueError, RecursionError):  # RecursionError: thousands of nested brackets
        return {}
    return data if isinstance(data, dict) else {}


def read_project(folder: Path) -> dict:
    """The contents of a wallpaper folder's project.json, {} if there is nothing usable in it."""
    return read_json_dict(Path(folder) / "project.json")


@dataclass
class WallpaperInfo:
    workshop_id: str
    title: str
    folder: Path
    pkg_path: Optional[Path]
    video_path: Optional[Path]
    preview_path: Optional[Path]
    wp_type: str
    mtime: float = 0.0

    @property
    def asset_path(self) -> Optional[Path]:
        """The extractable file for this wallpaper, regardless of its type."""
        return self.pkg_path or self.video_path


def _registry_steam_paths() -> list[Path]:
    """Read Steam's install location from the Windows registry, if available."""
    paths = []
    try:
        import winreg
    except ImportError:
        return paths

    for hive, subkey in (
        (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Valve\Steam"),
    ):
        try:
            with winreg.OpenKey(hive, subkey) as key:
                for value_name in ("SteamPath", "InstallPath"):
                    try:
                        value, _ = winreg.QueryValueEx(key, value_name)
                        if value:
                            paths.append(Path(value))
                    except FileNotFoundError:
                        continue
        except FileNotFoundError:
            continue
    return paths


def _default_steam_paths() -> list[Path]:
    """Fall back to the conventional Steam install locations per platform."""
    system = platform.system()
    home = Path.home()
    if system == "Windows":
        return [Path("C:/Program Files (x86)/Steam"), Path("C:/Program Files/Steam")]
    if system == "Darwin":
        return [home / "Library/Application Support/Steam"]
    data_home = Path(os.environ.get("XDG_DATA_HOME") or home / ".local/share")
    return [
        home / ".steam/steam",  # usually a symlink to the next one; callers dedupe by resolved path
        data_home / "Steam",
        home / ".var/app/com.valvesoftware.Steam/data/Steam",  # Flatpak
        home / "snap/steam/common/.local/share/Steam",  # Snap
    ]


def find_steam_install_paths() -> list[Path]:
    """Find likely Steam installation directories, deduplicated (symlinks resolved)."""
    found = []
    for path in _registry_steam_paths() + _default_steam_paths():
        try:
            path = path.resolve()
            if path.is_dir() and path not in found:
                found.append(path)
        except OSError:
            continue
    return found


def _parse_library_folders(steam_path: Path) -> list[Path]:
    """Parse steamapps/libraryfolders.vdf to find every Steam library location."""
    libraries = [steam_path]
    vdf_path = steam_path / "steamapps" / "libraryfolders.vdf"
    if not vdf_path.is_file():
        return libraries
    try:
        text = vdf_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return libraries
    for match in re.finditer(r'"path"\s*"([^"]+)"', text):
        lib_path = Path(match.group(1).replace("\\\\", "\\"))
        try:
            if lib_path.is_dir() and lib_path not in libraries:
                libraries.append(lib_path)
        except OSError:
            continue
    return libraries


def find_workshop_content_dirs() -> list[Path]:
    """Find every steamapps/workshop/content/431960 folder across all Steam libraries."""
    content_dirs = []
    for steam_path in find_steam_install_paths():
        for library in _parse_library_folders(steam_path):
            try:
                content_dir = (library / "steamapps" / "workshop" / "content" / WALLPAPER_ENGINE_APP_ID).resolve()
                if content_dir.is_dir() and content_dir not in content_dirs:
                    content_dirs.append(content_dir)
            except OSError:
                continue
    return content_dirs


def _find_file(folder: Path, names: list, exts: tuple[str, ...]) -> Optional[Path]:
    """The file in folder called one of names (in any case), else the first file with one of exts.

    Only the file name part of each name is used: Wallpaper Engine keeps these files at the folder
    root, and on Windows a UNC path (//host/share/x) would be checked over the network and leak
    the user's login.
    """
    try:
        files = sorted((p for p in folder.iterdir() if p.is_file()), key=lambda p: p.name.casefold())
    except OSError:
        return None
    by_name = {p.name.casefold(): p for p in files}
    for name in names:
        if isinstance(name, str) and name.strip():
            match = by_name.get(Path(name.strip().replace("\\", "/")).name.casefold())
            if match and match.suffix.lower() in exts:
                return match
    return next((p for p in files if p.suffix.lower() in exts), None)


def _find_preview(folder: Path, project: dict) -> Optional[Path]:
    exts = (".jpg", ".jpeg", ".png", ".gif")
    return _find_file(folder, [project.get("preview"), *(f"preview{e}" for e in exts)], exts)


def _find_pkg(folder: Path, project: dict) -> Optional[Path]:
    return _find_file(folder, [project.get("file"), "scene.pkg"], PACKAGE_EXTENSIONS)


def _find_video(folder: Path, project: dict) -> Optional[Path]:
    return _find_file(folder, [project.get("file")], (".mp4", ".webm"))


def wallpaper_from_folder(folder: Path) -> Optional[WallpaperInfo]:
    """Describe one wallpaper folder (a workshop item), or None if it isn't a folder.

    Never raises because of what is in the folder: one bad item must not hide the others.
    """
    folder = Path(folder)
    if not os.path.isdir(folder):  # unlike Path.is_dir(), never raises on a folder without permission
        return None

    project = read_project(folder)
    raw_title = project.get("title")
    title = raw_title.strip() if isinstance(raw_title, str) and raw_title.strip() else folder.name
    raw_type = project.get("type")
    wp_type = raw_type.strip().lower() if isinstance(raw_type, str) and raw_type.strip() else "unknown"

    pkg_path = _find_pkg(folder, project)
    video_path = _find_video(folder, project)
    mtime = 0.0
    for candidate in (folder, pkg_path, video_path, folder / "project.json"):
        if candidate is None:
            continue
        try:
            mtime = max(mtime, candidate.stat().st_mtime)
        except OSError:
            continue

    return WallpaperInfo(
        workshop_id=folder.name,
        title=title,
        folder=folder,
        pkg_path=pkg_path,
        video_path=video_path,
        preview_path=_find_preview(folder, project),
        wp_type=wp_type,
        mtime=mtime,
    )


def find_installed_wallpapers() -> list[WallpaperInfo]:
    """Scan every detected Steam workshop library for Wallpaper Engine wallpapers."""
    wallpapers = []
    for content_dir in find_workshop_content_dirs():
        try:
            folders = sorted(content_dir.iterdir())
        except OSError:
            continue
        for folder in folders:
            wallpaper = wallpaper_from_folder(folder)
            if wallpaper:
                wallpapers.append(wallpaper)
    return wallpapers


def find_wallpaper_assets(directory: Path) -> tuple[list[tuple[Path, Path]], list[tuple[str, str]]]:
    """Every (wallpaper folder, package or video) under a directory, like RePKG's -r,
    plus (title, reason) for the wallpaper folders that have nothing to extract or can't be read."""
    folders: dict[Path, list[str]] = {}
    unreadable: list[tuple[str, str]] = []

    def on_error(e: OSError):
        unreadable.append((Path(e.filename).name, f"can't be read: {e.strerror}"))

    for root, _dirs, names in os.walk(directory, onerror=on_error):
        names = [n for n in names if n.casefold() == "project.json" or n.lower().endswith(PACKAGE_EXTENSIONS)]
        if not names:
            continue
        if os.access(root, os.X_OK):
            folders[Path(root)] = names
        else:  # its files can be listed but not opened
            unreadable.append((Path(root).name, "can't be read: Permission denied"))

    found, skipped = [], []
    for folder, names in sorted(folders.items()):
        if not any(n.casefold() == "project.json" for n in names):
            # Loose packages with no wallpaper metadata: each one is its own wallpaper
            pkgs = [folder / n for n in sorted(names, key=str.casefold)]
            found.extend((pkg, pkg) for pkg in pkgs if os.path.isfile(pkg))
            continue
        wallpaper = wallpaper_from_folder(folder)
        if wallpaper is None:
            continue
        if wallpaper.asset_path:
            found.append((folder, wallpaper.asset_path))
        elif wallpaper.wp_type in ("web", "application"):
            skipped.append((wallpaper.title, f"{wallpaper.wp_type} wallpaper, nothing to extract"))
        else:
            skipped.append((wallpaper.title, "no .pkg or video found"))
    # Reported only next to other wallpapers: alone, they would hide a folder of loose .tex files
    if found or skipped:
        skipped.extend(sorted(unreadable))
    return found, skipped
