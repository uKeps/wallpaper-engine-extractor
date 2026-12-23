"""Set an extracted static image as the user's desktop wallpaper.

Uses only the Python standard library and OS-native tools (no third-party packages).
"""

import ctypes
import os
import shutil
import subprocess
import sys
from pathlib import Path

STATIC_WALLPAPER_EXTENSIONS = {".png", ".jpg", ".jpeg", ".bmp"}

SPI_SETDESKWALLPAPER = 20
SPIF_UPDATEINIFILE = 0x01
SPIF_SENDCHANGE = 0x02


def pick_wallpaper_image(paths: list[Path] | None) -> Path | None:
    """Pick the static wallpaper image from a single extraction's output paths, or None."""
    if not paths:
        return None
    images = [Path(p) for p in paths if Path(p).suffix.lower() in STATIC_WALLPAPER_EXTENSIONS and os.path.isfile(p)]
    if not images:
        return None
    if len(images) == 1:
        return images[0]
    try:
        root = Path(os.path.commonpath([p.parent for p in images]))
    except ValueError:
        return images[0]
    top_level = [p for p in images if p.parent == root]
    if top_level:
        return max(top_level, key=lambda p: p.stat().st_size)
    return max(images, key=lambda p: p.stat().st_size)


def _set_windows_wallpaper(resolved: Path) -> None:
    ok = ctypes.windll.user32.SystemParametersInfoW(
        SPI_SETDESKWALLPAPER, 0, str(resolved), SPIF_UPDATEINIFILE | SPIF_SENDCHANGE
    )
    if not ok:
        raise OSError("Windows rejected the wallpaper change (SystemParametersInfoW failed)")


def _set_macos_wallpaper(resolved: Path) -> None:
    # Pass path via argv so quotes or special characters in filenames can never inject AppleScript.
    script = [
        "osascript",
        "-e", "on run argv",
        "-e", 'tell application "System Events" to tell every desktop to set picture to POSIX file (item 1 of argv)',
        "-e", "end run",
        str(resolved),
    ]
    proc = subprocess.run(script, capture_output=True, text=True, timeout=10, check=False)  # noqa: S603
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip() or f"exit code {proc.returncode}"
        raise OSError(f"macOS could not set wallpaper: {detail}")


def _set_linux_wallpaper(resolved: Path) -> None:
    desktop = (
        f"{os.environ.get('XDG_CURRENT_DESKTOP', '')} {os.environ.get('XDG_SESSION_DESKTOP', '')}"
    ).casefold()
    uri = resolved.as_uri()
    commands: list[list[str]] = []
    if "kde" in desktop and shutil.which("plasma-apply-wallpaperimage"):
        commands.append(["plasma-apply-wallpaperimage", str(resolved)])
    elif any(name in desktop for name in ("gnome", "unity", "ubuntu", "budgie")) and shutil.which("gsettings"):
        commands.append(["gsettings", "set", "org.gnome.desktop.background", "picture-uri", uri])
        commands.append(["gsettings", "set", "org.gnome.desktop.background", "picture-uri-dark", uri])
    elif "cinnamon" in desktop and shutil.which("gsettings"):
        commands.append(["gsettings", "set", "org.cinnamon.desktop.background", "picture-uri", uri])
    elif "mate" in desktop and shutil.which("gsettings"):
        commands.append(["gsettings", "set", "org.mate.background", "picture-filename", str(resolved)])
    elif shutil.which("swww"):
        commands.append(["swww", "img", str(resolved)])
    elif "sway" in desktop and shutil.which("swaymsg"):
        commands.append(["swaymsg", "output", "*", "bg", str(resolved), "fill"])
    elif shutil.which("feh"):
        commands.append(["feh", "--bg-fill", str(resolved)])
    else:
        raise OSError("Could not detect a supported Linux wallpaper setter (GNOME, KDE, Sway, swww or feh)")

    any_ok = False
    last_error = ""
    for cmd in commands:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=10, check=False)  # noqa: S603
        if proc.returncode == 0:
            any_ok = True
        else:
            last_error = (proc.stderr or proc.stdout).strip() or f"exit code {proc.returncode}"
    if not any_ok:
        raise OSError(f"Could not set desktop wallpaper: {last_error}")


def set_desktop_wallpaper(image_path: Path) -> Path:
    """Apply a static extracted image (.png/.jpg/.jpeg/.bmp) as the desktop wallpaper."""
    path = Path(image_path)
    if not os.path.isfile(path):
        raise FileNotFoundError(f"Wallpaper image not found: {path}")
    if path.suffix.lower() not in STATIC_WALLPAPER_EXTENSIONS:
        raise ValueError(f"Only static images ({', '.join(sorted(STATIC_WALLPAPER_EXTENSIONS))}) can be set as wallpaper")
    resolved = path.resolve()
    if sys.platform == "win32":
        _set_windows_wallpaper(resolved)
    elif sys.platform == "darwin":
        _set_macos_wallpaper(resolved)
    else:
        _set_linux_wallpaper(resolved)
    return resolved
