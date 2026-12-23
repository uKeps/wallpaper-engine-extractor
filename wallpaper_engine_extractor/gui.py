"""Tkinter GUI for Wallpaper Engine Extractor: pick one or many wallpapers, extract them, open the folder."""

import os
import queue
import shutil
import socket
import subprocess
import sys
import threading
import tkinter as tk
import webbrowser
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from tkinter import font as tkfont
from urllib.parse import unquote, urlparse

from wallpaper_engine_extractor import updater
from wallpaper_engine_extractor.extractor import extract_package, wallpaper_output_name
from wallpaper_engine_extractor.steam_finder import find_wallpaper_assets, wallpaper_from_folder
from wallpaper_engine_extractor.tex_parser import HAS_PILLOW, extract_tex_file
from wallpaper_engine_extractor.theme import (
    ACCENT_COLOR, BG_COLOR, BORDER_COLOR, ERROR_COLOR, LOG_BG, MONO_FONT, PRIMARY_COLOR, PRIMARY_TEXT,
    STRONG_BORDER, SURFACE_COLOR, TEXT_COLOR, TEXT_MUTED, WARNING_COLOR, Card, ModernButton,
    enable_dpi_awareness, font, init_scale, px, rounded, rounded_photo, style_title_bar, upload_icon,
)
from wallpaper_engine_extractor.video_extractor import SUPPORTED_VIDEO_EXTENSIONS, extract_video_file
from wallpaper_engine_extractor.wallpaper_browser import WallpaperBrowserDialog, _load_thumbnail

# Try to import tkinterdnd2 for drag-and-drop support (optional)
try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
    HAS_DND = True
except ImportError:
    DND_FILES = None
    TkinterDnD = None
    HAS_DND = False

SUPPORTED_INPUT_EXTENSIONS = (".pkg", ".tex", *SUPPORTED_VIDEO_EXTENSIONS)
CONTENT_WIDTH = 440  # every block is this wide, so the drawn shapes have a known size
DROP_ZONE_FULL_HEIGHT = 184
DROP_ZONE_COMPACT_HEIGHT = 122
THUMB_SIZE = (80, 45)
BATCH_ROW_HEIGHT = 31
BATCH_MAX_VISIBLE_ROWS = 4
BATCH_ROWS_WITH_LOG = 3


def resource_path(relative: str) -> Path:
    """Locate a bundled asset: package data when installed or run from source, sys._MEIPASS in a PyInstaller build."""
    base = getattr(sys, "_MEIPASS", None) or Path(__file__).resolve().parent
    return Path(base) / relative


def _path_key(path: Path) -> str:
    """Canonical deduplication key for a path across Windows (case-insensitive) and POSIX."""
    try:
        resolved = str(path.resolve())
    except OSError:
        resolved = str(path)
    return resolved.casefold() if os.name == "nt" else resolved


def _split_tcl_fallback(raw: str) -> list[str]:
    """Parse a Tcl-like list of brace-grouped (nested-safe) or whitespace-separated paths."""
    tokens: list[str] = []
    i, n = 0, len(raw)
    while i < n:
        while i < n and raw[i].isspace():
            i += 1
        if i >= n:
            break
        if raw[i] == "{":
            depth = 1
            start = i + 1
            i += 1
            while i < n and depth > 0:
                if raw[i] == "{":
                    depth += 1
                elif raw[i] == "}":
                    depth -= 1
                i += 1
            tokens.append(raw[start:i - 1] if depth == 0 else raw[start:])
        else:
            start = i
            while i < n and not raw[i].isspace():
                i += 1
            tokens.append(raw[start:i])
    return tokens


def _has_unbraced_win_backslash(raw: str) -> bool:
    """True when an unbraced token holds a raw single Windows backslash (which Tcl splitlist would strip)."""
    depth = 0
    i, n = 0, len(raw)
    while i < n:
        ch = raw[i]
        if ch == "{":
            depth += 1
        elif ch == "}" and depth > 0:
            depth -= 1
        elif depth == 0 and ch == "\\":
            # Doubled backslash (\\) or escaped space/brace (\ , \{) is valid Tcl list escaping
            nxt = raw[i + 1] if i + 1 < n else ""
            if nxt in ("\\", " ", "{", "}", "\t", "\n"):
                i += 2
                continue
            if i > 0 and raw[i - 1] == ":":
                return True
        i += 1
    return False


def _is_local_uri_host(netloc: str) -> bool:
    host = netloc.lower()
    if not host or host == "localhost":
        return True
    if os.name != "nt":
        try:
            return host == socket.gethostname().lower()
        except OSError:
            return False
    return False


def _uri_to_path_str(token: str) -> str:
    """Decode a file:// URI (Linux/macOS/Windows/UNC, 2-slash or 3-slash) into a local path string."""
    parsed = urlparse(token)
    uri_path = unquote(parsed.path)
    # 2-slash Windows drive URI: file://C:/Users/... -> netloc="C:", path="/Users/..."
    if len(parsed.netloc) == 2 and parsed.netloc[0].isalpha() and parsed.netloc[1] == ":":
        return f"{parsed.netloc}{uri_path}"
    if parsed.netloc and not _is_local_uri_host(parsed.netloc):
        return f"//{parsed.netloc}{uri_path}"
    # 3-slash Windows file URI: file:///C:/Users/... -> C:/Users/...
    if len(uri_path) >= 3 and uri_path[0] == "/" and uri_path[2] == ":" and uri_path[1].isalpha():
        return uri_path[1:]
    return uri_path


def parse_drop_data(raw: str, splitlist=None) -> list[Path]:
    """Parse DND_FILES drop payload from Windows OLE or Linux/macOS XDND into deduplicated Paths."""
    if not raw or not raw.strip():
        return []

    stripped = raw.strip()
    if "\n" in stripped and "file://" in stripped.lower() and not stripped.startswith("{"):
        raw_tokens = [line.strip() for line in stripped.splitlines()]
    elif _has_unbraced_win_backslash(stripped):
        raw_tokens = _split_tcl_fallback(stripped)
    elif splitlist is not None:
        try:
            raw_tokens = list(splitlist(raw))
        except Exception:
            raw_tokens = [line.strip() for line in stripped.splitlines()] if "\n" in stripped else _split_tcl_fallback(stripped)
    else:
        raw_tokens = _split_tcl_fallback(stripped)

    # Unwrap any single Tcl element that still holds a multi-line text/uri-list payload
    expanded: list[str] = []
    for token in raw_tokens:
        if "\n" in token or "\r" in token:
            expanded.extend(line.strip() for line in token.splitlines())
        else:
            expanded.append(token.strip())

    paths: list[Path] = []
    seen: set[str] = set()
    for token in expanded:
        if not token or token.startswith("#"):
            continue
        if token.lower().startswith("file://"):
            token = _uri_to_path_str(token)
        if not token:
            continue
        path = Path(token)
        key = _path_key(path)
        if key not in seen:
            seen.add(key)
            paths.append(path)
    return paths


def resolve_input_paths(raw_paths, allow_drop_hint: bool = True) -> tuple[list[Path], list[tuple[Path, str]]]:
    """Resolve dropped or picked files/folders into deduplicated extractable asset paths.

    Accepts individual .pkg/.tex/.mp4/.webm files, wallpaper folders (or project.json/preview inside
    one), and parent directories containing multiple wallpaper folders or loose .tex files.
    Returns (valid_paths, skipped) where each skipped entry is (path, human_reason).
    """
    valid: list[Path] = []
    skipped: list[tuple[Path, str]] = []
    seen: set[str] = set()

    def add_valid(asset: Path):
        key = _path_key(asset)
        if key not in seen:
            seen.add(key)
            valid.append(asset)

    hint_action = "Drop wallpaper folders, or" if allow_drop_hint else "Choose"

    for raw in raw_paths:
        path = Path(raw)
        if path.is_dir():
            has_project = (path / "project.json").is_file()
            if not has_project:
                try:
                    has_project = any(p.is_file() and p.name.casefold() == "project.json" for p in path.iterdir())
                except OSError:
                    has_project = False
            if has_project:
                wallpaper = wallpaper_from_folder(path)
                if wallpaper and wallpaper.asset_path:
                    add_valid(wallpaper.asset_path)
                elif wallpaper and wallpaper.wp_type in ("web", "application"):
                    skipped.append((
                        path,
                        f'"{wallpaper.title}" is a {wallpaper.wp_type} wallpaper and has no image or video to extract.',
                    ))
                else:
                    skipped.append((path, f"'{path.name}' has no extractable wallpaper file."))
                continue

            # Directory without project.json: may be a parent folder of wallpapers, or loose packages/videos/.tex
            wallpapers, skipped_wps = find_wallpaper_assets(path)
            if wallpapers or skipped_wps:
                for _folder, asset in wallpapers:
                    add_valid(asset)
                for title, reason in skipped_wps:
                    skipped.append((path / title, f'"{title}": {reason}'))
                continue

            try:
                direct_videos = sorted(
                    p for p in path.iterdir() if p.is_file() and p.suffix.lower() in SUPPORTED_VIDEO_EXTENSIONS
                )
                loose_tex = sorted(p for p in path.rglob("*") if p.is_file() and p.suffix.lower() == ".tex")
            except OSError as e:
                skipped.append((path, f"Could not read '{path.name}': {e}"))
                continue
            if direct_videos or loose_tex:
                for asset in (*direct_videos, *loose_tex):
                    add_valid(asset)
            else:
                skipped.append((path, f"'{path.name}' is not a supported wallpaper folder."))
            continue

        if path.suffix.lower() in SUPPORTED_INPUT_EXTENSIONS:
            add_valid(path)
            continue

        wallpaper = wallpaper_from_folder(path.parent) if (path.parent / "project.json").is_file() else None
        if wallpaper and wallpaper.asset_path:
            add_valid(wallpaper.asset_path)
        elif wallpaper and wallpaper.wp_type in ("web", "application"):
            skipped.append((
                path,
                f'"{wallpaper.title}" is a {wallpaper.wp_type} wallpaper and has no image or video to extract.',
            ))
        else:
            skipped.append((
                path,
                f"'{path.name}' is not a supported wallpaper file.\n"
                f"{hint_action} .pkg, .tex, .mp4 or .webm files.",
            ))

    return valid, skipped


def plan_batch_outputs(inputs: list[Path], output_root: Path) -> list[tuple[Path, Path]]:
    """Assign each input its own collision-free subfolder under output_root (case-insensitive)."""
    used: set[str] = set()
    jobs: list[tuple[Path, Path]] = []
    for input_path in inputs:
        base = wallpaper_output_name(input_path)
        name = base
        if name.casefold() in used:
            parent_tag = input_path.parent.name
            candidate = f"{base} ({parent_tag})" if parent_tag and parent_tag.casefold() != base.casefold() else ""
            if candidate and candidate.casefold() not in used:
                name = candidate
            else:
                n = 2
                while f"{base} ({n})".casefold() in used:
                    n += 1
                name = f"{base} ({n})"
        used.add(name.casefold())
        jobs.append((input_path, output_root / name))
    return jobs


def get_default_output_dir() -> Path:
    """Best-effort discovery of the user's Desktop folder as the default output location."""
    try:
        import winreg
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders"
        ) as key:
            value, _ = winreg.QueryValueEx(key, "Desktop")
            desktop = Path(os.path.expandvars(value))
            if desktop.is_dir():
                return desktop / "Wallpaper Extracted"
    except (ImportError, OSError):
        pass

    desktop = Path.home() / "Desktop"
    base = desktop if desktop.is_dir() else Path.home()
    return base / "Wallpaper Extracted"


def _is_kde_desktop() -> bool:
    for var in ("XDG_CURRENT_DESKTOP", "XDG_SESSION_DESKTOP"):
        if "kde" in os.environ.get(var, "").casefold():
            return True
    return bool(os.environ.get("KDE_FULL_SESSION"))


def _open_folder_command(path: Path) -> list[str]:
    """Return the non-Windows command to open a folder in the user's default file manager."""
    resolved = str(path.resolve())
    if sys.platform == "darwin":
        return ["open", resolved]
    # On KDE, xdg-open delegates to kde-open; elsewhere on Linux (e.g. Hyprland/Sway/GNOME),
    # prefer `gio open` because xdg-open's generic shell fallback fails on quoted Exec= paths
    # in .desktop files and falls back to opening the folder in a web browser.
    if not _is_kde_desktop() and shutil.which("gio"):
        return ["gio", "open", resolved]
    return ["xdg-open", resolved]


def _launch_linux_open(cmd: list[str], path: Path):
    """Run gio open and silently fall back to xdg-open if gio exits non-zero (e.g. missing gvfs)."""
    try:
        proc = subprocess.Popen(cmd, start_new_session=True)
        if cmd[0] == "gio" and shutil.which("xdg-open"):
            def watch():
                try:
                    if proc.wait(timeout=4) != 0:
                        subprocess.Popen(["xdg-open", str(path.resolve())], start_new_session=True)
                except (OSError, subprocess.TimeoutExpired):
                    pass
            threading.Thread(target=watch, daemon=True).start()
    except OSError:
        raise


def open_folder(path: Path | None):
    if not path or not path.exists():
        messagebox.showerror("Error", "Output folder no longer exists.")
        return
    try:
        if sys.platform == "win32":
            os.startfile(path)
        else:
            _launch_linux_open(_open_folder_command(path), path)
    except OSError as e:
        messagebox.showerror("Error", f"Could not open folder:\n{e}")


def _fit(text: str, font_spec, width: int) -> str:
    """text cut with an ellipsis to fit width pixels."""
    if width <= 0:
        return "\u2026"
    f = tkfont.Font(font=font_spec)
    if f.measure(text) <= width:
        return text
    while text and f.measure(text + "\u2026") > width:
        text = text[:-1]
    return text.rstrip() + "\u2026"


def _input_display(path: Path):
    """Return (title, detail, wallpaper_info_or_none) for a resolved input path."""
    wallpaper = wallpaper_from_folder(path.parent) if (path.parent / "project.json").is_file() else None
    if wallpaper and path == wallpaper.asset_path:
        return wallpaper.title, f"{wallpaper.wp_type.capitalize()} \u00b7 {path.name}", wallpaper
    return path.name, f"in {path.parent.name}", wallpaper


def _is_descendant(widget, ancestor) -> bool:
    cur = widget
    while cur is not None:
        if cur is ancestor:
            return True
        cur = getattr(cur, "master", None)
    return False


_APP_BASES = (TkinterDnD.DnDWrapper, tk.Tk) if HAS_DND else (tk.Tk,)


class App(*_APP_BASES):
    def __init__(self):
        enable_dpi_awareness()
        tk.Tk.__init__(self)
        init_scale(self)

        # Initialize tkdnd gracefully: if the Tcl package fails to load (e.g. missing hook in a
        # bundle), keep running as plain Tk instead of crashing startup.
        self._dnd_active = False
        if HAS_DND:
            try:
                self.TkdndVersion = TkinterDnD._require(self)
                self._dnd_active = True
            except (tk.TclError, RuntimeError):
                self._dnd_active = False

        self.title("Wallpaper Engine Extractor")
        self.configure(bg=BG_COLOR)
        self.resizable(False, False)

        # Set Window Icon if possible (fallback gracefully).
        # `default=` also applies it to child Toplevels such as the wallpaper browser.
        try:
            self.iconbitmap(default=str(resource_path("assets/icon.ico")))
        except Exception:
            pass

        # State
        self._main_thread = threading.current_thread()
        self._ui_queue: queue.SimpleQueue = queue.SimpleQueue()
        self._polling = False
        self._run_id = 0
        self._cancel_event = threading.Event()
        self.input_paths: list[Path] = []
        self.input_path_var = tk.StringVar()
        self.output_path_var = tk.StringVar(value=str(get_default_output_dir()))
        self.cleanup_non_images_var = tk.BooleanVar(value=True)
        self.is_running = False
        self.extracting = None  # input string (single) or tuple[Path, ...] (batch) of current/last run
        self.result_dir = None
        self._syncing_var = False
        self._run_completed = False
        self._skip_notice = ""
        self._single_detail_raw = ""
        self._single_text_width = px(CONTENT_WIDTH - 90)
        self._display_cache: dict[str, tuple[str, str, object]] = {}
        self._item_status: dict[str, tuple[str, str]] = {}
        self._batch_row_labels: dict[str, tk.Label] = {}
        self._batch_row_frames: dict[str, tk.Frame] = {}
        self._batch_remove_btns: list[tk.Label] = []

        self.create_widgets()
        style_title_bar(self)
        self.input_path_var.trace_add("write", self._on_input_var_write)
        self.output_path_var.trace_add("write", self._on_setting_changed)
        self.cleanup_non_images_var.trace_add("write", self._on_setting_changed)

        if self._dnd_active:
            self._register_drop_target(self)
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.bind("<Return>", self._on_return)
        # Bind scroll on the root window so Windows dispatches <MouseWheel> even when canvas isn't focused
        self.bind("<MouseWheel>", self._on_mousewheel)
        self.bind("<Button-4>", lambda e: self._scroll_under_pointer(e, -1))
        self.bind("<Button-5>", lambda e: self._scroll_under_pointer(e, 1))

    def _register_drop_target(self, widget):
        widget.drop_target_register(DND_FILES)
        widget.dnd_bind("<<Drop>>", self.on_drop)
        widget.dnd_bind("<<DropEnter>>", lambda e: self.highlight_drop_zone(True) or e.action)
        widget.dnd_bind("<<DropPosition>>", lambda e: e.action)
        widget.dnd_bind("<<DropLeave>>", lambda e: self.highlight_drop_zone(False))

    def _on_close(self):
        if self.is_running:
            if not messagebox.askyesno(
                "Extraction in progress",
                "Extraction is still running. Stop after the current file and close?",
            ):
                return
            self._cancel_event.set()
        self.destroy()

    def _on_return(self, _event=None):
        if self.is_running:
            return
        if self._run_completed and self.result_dir and self.result_dir.exists():
            open_folder(self.result_dir)
        elif self.input_paths:
            self.start_extraction()

    def _on_mousewheel(self, event):
        units = int(-event.delta / 120) or (-1 if event.delta > 0 else 1)
        self._scroll_under_pointer(event, units)

    def _scroll_under_pointer(self, event, units: int):
        target = self.winfo_containing(event.x_root, event.y_root)
        if target is None:
            return
        if self.batch_card.winfo_manager() and _is_descendant(target, self.batch_card):
            if self.batch_canvas.yview() != (0.0, 1.0):
                self.batch_canvas.yview_scroll(units, "units")
        elif self.log_visible and _is_descendant(target, self.log_frame):
            self.log_text.yview_scroll(units, "units")

    def _on_setting_changed(self, *_):
        if self.is_running or not self._run_completed or not self.input_paths:
            return
        self._run_completed = False
        self.result_dir = None
        self._item_status = {_path_key(p): ("Ready", TEXT_MUTED) for p in self.input_paths}
        self.show_input()

    def _on_input_var_write(self, *_):
        if self._syncing_var:
            return
        value = self.input_path_var.get().strip()
        self.input_paths = [Path(value)] if value else []
        self._item_status.clear()
        self._skip_notice = ""
        self._run_completed = False
        self.show_input()

    def _sync_input_var(self):
        self._syncing_var = True
        try:
            if not self.input_paths:
                self.input_path_var.set("")
            elif len(self.input_paths) == 1:
                self.input_path_var.set(str(self.input_paths[0]))
            else:
                self.input_path_var.set(f"{len(self.input_paths)} wallpapers")
        finally:
            self._syncing_var = False

    def _cached_display(self, path: Path):
        key = _path_key(path)
        if key not in self._display_cache:
            self._display_cache[key] = _input_display(path)
        return self._display_cache[key]

    def create_widgets(self):
        self._style_widgets()
        main = self.main_frame = tk.Frame(self, bg=BG_COLOR, padx=px(28), pady=px(24))
        main.pack(fill="both", expand=True)

        header = tk.Frame(main, bg=BG_COLOR)
        header.pack(fill="x")
        tk.Label(
            header, text="Wallpaper Engine Extractor", font=font(14, "semibold"), bg=BG_COLOR, fg=TEXT_COLOR
        ).pack(side="left")
        # Packed by show_update() once a newer release is found
        self.btn_update = ModernButton(header, "", self.open_update, "accent", size=9, padx=10, pady=3)
        # Its height is reserved from the start, so the window doesn't jump when it appears
        tk.Frame(header, bg=BG_COLOR, height=self.btn_update.winfo_reqheight()).pack(side="right")
        tk.Label(
            main, text="Get the image or video out of any wallpaper.", font=font(10), bg=BG_COLOR, fg=TEXT_MUTED
        ).pack(anchor="w", pady=(px(2), px(16)))

        # Drop zone: the whole dashed area opens the file picker, the buttons pick from Steam or disk
        self.drop_zone = Card(main, CONTENT_WIDTH, DROP_ZONE_FULL_HEIGHT, BG_COLOR, STRONG_BORDER, dash=True)
        self.drop_zone.pack()
        zone = self.drop_zone.inner
        self.upload_image = upload_icon(px(40), TEXT_MUTED, BG_COLOR, BORDER_COLOR)
        self.upload_icon_label = None
        if self.upload_image:
            self.upload_icon_label = tk.Label(zone, image=self.upload_image, bg=BG_COLOR)
            self.upload_icon_label.pack(pady=(0, px(10)))
        self.drop_heading = tk.Label(
            zone, text="Drop wallpapers here" if self._dnd_active else "Choose wallpapers",
            font=font(11, "semibold"), bg=BG_COLOR, fg=TEXT_COLOR
        )
        self.drop_heading.pack()
        tk.Label(
            zone, text="one or many \u2014 or pick from your Steam library", font=font(9), bg=BG_COLOR, fg=TEXT_MUTED
        ).pack(pady=(px(2), px(12)))
        buttons = tk.Frame(zone, bg=BG_COLOR)
        buttons.pack()
        self.btn_steam = ModernButton(buttons, "Find in Steam", self.open_wallpaper_browser, size=10, pady=6)
        self.btn_steam.pack(side="left", padx=px(4))
        self.btn_browse = ModernButton(buttons, "Browse files", self.browse_input, "secondary", size=10, pady=6)
        self.btn_browse.pack(side="left", padx=px(4))
        self._drop_click_widgets = (self.drop_zone, zone, *zone.pack_slaves()[:-1])
        for widget in self._drop_click_widgets:
            widget.bind("<Button-1>", lambda e: self.browse_input())
            widget.configure(cursor="hand2")
        hint_text = (
            "Steam Workshop folders, or .pkg, .tex, .mp4 and .webm files"
            if self._dnd_active else
            "Pick from Steam, or browse .pkg, .tex, .mp4 and .webm files"
        )
        self.hint = tk.Label(main, text=hint_text, font=font(9), bg=BG_COLOR, fg=TEXT_MUTED)
        self.hint.pack(anchor="w", pady=(px(8), 0))

        # Single-item card, shown when exactly one wallpaper is picked
        self.file_card = Card(main, CONTENT_WIDTH, 73, SURFACE_COLOR, anchor="w")
        card = self.file_card.inner
        # Pack clear button BEFORE info so long status text can never crush `x`
        self.btn_clear_single = ModernButton(card, "\u00d7", self.clear_inputs, "ghost", size=12, padx=8, pady=0)
        self.btn_clear_single.pack(side="right")
        self.preview_label = tk.Label(card, bg=SURFACE_COLOR, bd=0)
        self.preview_photo = None  # keeps the Tk image alive
        info = tk.Frame(card, bg=SURFACE_COLOR)
        info.pack(side="left", fill="x", expand=True)
        self.input_title = tk.Label(info, font=font(10, "semibold"), bg=SURFACE_COLOR, fg=TEXT_COLOR, anchor="w")
        self.input_title.pack(anchor="w")
        meta = tk.Frame(info, bg=SURFACE_COLOR)
        meta.pack(anchor="w", pady=(px(1), 0))
        self.input_detail = tk.Label(meta, font=font(9), bg=SURFACE_COLOR, fg=TEXT_MUTED)
        self.input_detail.pack(side="left")
        self.status_label = tk.Label(meta, font=font(9), bg=SURFACE_COLOR, fg=TEXT_MUTED)
        self.status_label.pack(side="left", padx=(px(6), 0))

        # Batch queue card, shown when two or more wallpapers are queued
        self.batch_card = tk.Frame(
            main, bg=SURFACE_COLOR, highlightthickness=1, highlightbackground=BORDER_COLOR
        )
        batch_header = tk.Frame(self.batch_card, bg=SURFACE_COLOR, padx=px(14), pady=px(8))
        batch_header.pack(fill="x")
        self.batch_title = tk.Label(batch_header, font=font(10, "semibold"), bg=SURFACE_COLOR, fg=TEXT_COLOR)
        self.batch_title.pack(side="left")
        self.batch_status = tk.Label(batch_header, font=font(9), bg=SURFACE_COLOR, fg=TEXT_MUTED)
        self.batch_status.pack(side="left", padx=(px(6), 0))
        self.btn_clear_batch = ModernButton(batch_header, "Clear", self.clear_inputs, "ghost", size=9, padx=8, pady=2)
        self.btn_clear_batch.pack(side="right")
        tk.Frame(self.batch_card, bg=BORDER_COLOR, height=1).pack(fill="x")

        batch_list_wrap = tk.Frame(self.batch_card, bg=SURFACE_COLOR, padx=px(8), pady=px(4))
        batch_list_wrap.pack(fill="x")
        # width=1 so batch_card follows drop_zone's exact width and never widens when scrollbar appears
        self.batch_canvas = tk.Canvas(
            batch_list_wrap, width=1, height=px(BATCH_ROW_HEIGHT * 2),
            bg=SURFACE_COLOR, highlightthickness=0, bd=0
        )
        self.batch_scrollbar = ttk.Scrollbar(
            batch_list_wrap, orient="vertical", command=self.batch_canvas.yview, style="Batch.Vertical.TScrollbar"
        )
        self.batch_items_frame = tk.Frame(self.batch_canvas, bg=SURFACE_COLOR)
        self._batch_window = self.batch_canvas.create_window((0, 0), window=self.batch_items_frame, anchor="nw")
        self.batch_items_frame.bind(
            "<Configure>", lambda e: self.batch_canvas.configure(scrollregion=self.batch_canvas.bbox("all"))
        )
        self.batch_canvas.bind(
            "<Configure>", lambda e: self.batch_canvas.itemconfigure(self._batch_window, width=e.width)
        )
        self.batch_canvas.pack(side="left", fill="x", expand=True)

        def on_batch_scroll(first, last):
            self.batch_scrollbar.set(first, last)
            if float(first) <= 0 and float(last) >= 1:
                self.batch_scrollbar.pack_forget()
            else:
                self.batch_scrollbar.pack(side="right", fill="y", padx=(px(4), 0))
        self.batch_canvas.configure(yscrollcommand=on_batch_scroll)

        # Settings
        self.settings = settings = tk.Frame(main, bg=BG_COLOR)
        settings.pack(fill="x", pady=(px(18), 0))
        output_row = tk.Frame(settings, bg=BG_COLOR)
        output_row.pack(fill="x")
        tk.Label(output_row, text="Save to", font=font(9), bg=BG_COLOR, fg=TEXT_MUTED).pack(side="left")
        self.btn_change_output = ModernButton(output_row, "Change", self.browse_output, "ghost", size=9, padx=8, pady=3)
        self.btn_change_output.pack(side="right")
        # Read-only so long paths clip instead of stretching the window
        tk.Entry(
            output_row, textvariable=self.output_path_var, state="readonly", font=font(9),
            readonlybackground=BG_COLOR, fg=TEXT_COLOR, relief="flat", bd=0, highlightthickness=0
        ).pack(side="left", fill="x", expand=True, padx=(px(8), 0))
        self.chk_cleanup = ttk.Checkbutton(
            settings, text="Only keep images and videos", variable=self.cleanup_non_images_var,
            style="Flat.TCheckbutton" if self.check_images[0] else "TCheckbutton", takefocus=True,
        )
        self.chk_cleanup.pack(anchor="w", pady=(px(6), 0))
        if not HAS_PILLOW:
            tk.Label(
                settings, text="Pillow not installed: RAW textures will be saved as BMP",
                font=font(9), bg=BG_COLOR, fg=TEXT_MUTED
            ).pack(anchor="w", pady=(px(4), 0))

        # Log with slim auto-hiding scrollbar: hidden until asked for, or until something goes wrong
        self.log_visible = False
        self.log_frame = tk.Frame(
            main, bg=LOG_BG, highlightthickness=1, highlightbackground=BORDER_COLOR
        )
        self.log_text = tk.Text(
            self.log_frame, width=1, height=7, bg=LOG_BG, fg=TEXT_MUTED, relief="flat", bd=0,
            padx=px(10), pady=px(8), highlightthickness=0, font=(MONO_FONT, 9), state="disabled", wrap="word"
        )
        self.log_scrollbar = ttk.Scrollbar(
            self.log_frame, orient="vertical", command=self.log_text.yview, style="Log.Vertical.TScrollbar"
        )
        self.log_text.pack(side="left", fill="both", expand=True)

        def on_log_scroll(first, last):
            self.log_scrollbar.set(first, last)
            if float(first) <= 0 and float(last) >= 1:
                self.log_scrollbar.pack_forget()
            else:
                self.log_scrollbar.pack(side="right", fill="y", padx=(px(2), px(2)), pady=px(2))
        self.log_text.configure(yscrollcommand=on_log_scroll)

        # Footer: the actions, right-aligned, the primary one last
        tk.Frame(main, bg=BORDER_COLOR, height=1).pack(fill="x", pady=(px(18), px(14)))
        footer = tk.Frame(main, bg=BG_COLOR)
        footer.pack(fill="x")
        self.btn_details = ModernButton(footer, "Show log", self.toggle_log, "ghost", size=9, padx=8, pady=5)
        self.btn_run = ModernButton(footer, "Extract", self.start_extraction, "disabled")
        self.btn_run.pack(side="right")
        self.btn_stop = ModernButton(footer, "Stop", self.cancel_extraction, "secondary")
        self.btn_open = ModernButton(footer, "Open folder", lambda: open_folder(self.result_dir), "primary")
        self.show_input()

    def check_for_update(self) -> threading.Thread:
        """Ask GitHub for a newer release without holding up the window; finding one shows the update button."""
        from wallpaper_engine_extractor.__main__ import package_version  # that module is what launches this one

        found = []  # filled by the thread; only poll(), on the main thread, touches Tk
        thread = threading.Thread(
            target=lambda: found.append(updater.newer_version(package_version())), daemon=True
        )
        thread.start()

        def poll():
            if thread.is_alive():
                self.after(100, poll)
            elif found and found[0]:
                self.show_update(found[0])

        self.after(100, poll)
        return thread

    def show_update(self, version: str):
        self.btn_update.restyle(f"Update to {version}")
        self.btn_update.pack(side="right")

    def open_update(self):
        # The exe is its own installer, so download the new one; from source there is only the release page
        webbrowser.open(updater.EXE_DOWNLOAD if getattr(sys, "frozen", False) else updater.RELEASE_PAGE)

    def _style_widgets(self):
        style = ttk.Style()
        style.theme_use("clam")
        # clam draws its check as an X: draw a rounded box with a real check mark instead
        self.check_images = (
            rounded(px(16), px(16), px(4), BG_COLOR, STRONG_BORDER),
            rounded(px(16), px(16), px(4), PRIMARY_COLOR, check=PRIMARY_TEXT),
        )
        if self.check_images[0]:
            style.element_create(
                "Flat.indicator", "image", self.check_images[0], ("selected", self.check_images[1]),
                width=px(24), sticky="w",  # wider than the box: the gap before the label
            )
            style.layout("Flat.TCheckbutton", [("Checkbutton.padding", {"sticky": "nswe", "children": [
                ("Flat.indicator", {"side": "left", "sticky": "w"}),
                ("Checkbutton.label", {"side": "left", "sticky": "nswe"}),
            ]})])
        for name in ("Flat.TCheckbutton", "TCheckbutton"):
            style.configure(
                name, background=BG_COLOR, foreground=TEXT_MUTED, font=font(9), padding=(0, px(2)),
                focuscolor=BG_COLOR, indicatorbackground=BG_COLOR, indicatorforeground=PRIMARY_COLOR,
            )
            style.map(
                name,
                background=[("active", BG_COLOR)],
                foreground=[("disabled", STRONG_BORDER), ("active", TEXT_COLOR)],
                indicatorbackground=[("selected", PRIMARY_COLOR), ("active", SURFACE_COLOR)],
                indicatorforeground=[("selected", PRIMARY_TEXT)],
            )

        for sb_name, trough in (("Batch.Vertical.TScrollbar", SURFACE_COLOR), ("Log.Vertical.TScrollbar", LOG_BG)):
            style.layout(sb_name, [("Vertical.Scrollbar.trough", {
                "sticky": "ns", "children": [("Vertical.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})]
            })])
            style.configure(
                sb_name, troughcolor=trough, background=STRONG_BORDER, bordercolor=trough,
                lightcolor=STRONG_BORDER, darkcolor=STRONG_BORDER, gripcount=0, arrowsize=px(8)
            )
            style.map(sb_name, background=[("active", TEXT_MUTED)])

    def _set_single_status(self, text: str, color: str):
        """Update single-card status and re-fit detail so nothing ever overflows into the x button."""
        self.status_label.configure(text=text, fg=color)
        status_w = tkfont.Font(font=self.status_label["font"]).measure(text) + px(10)
        detail_budget = max(px(40), self._single_text_width - status_w)
        self.input_detail.configure(text=_fit(self._single_detail_raw, self.input_detail["font"], detail_budget))

    def _update_batch_canvas_height(self):
        self.batch_items_frame.update_idletasks()
        children = self.batch_items_frame.winfo_children()
        cap = BATCH_ROWS_WITH_LOG if self.log_visible else BATCH_MAX_VISIBLE_ROWS
        visible = min(len(children), cap)
        height = sum(c.winfo_reqheight() for c in children[:visible]) if visible else px(BATCH_ROW_HEIGHT)
        self.batch_canvas.configure(height=height)

    def _clamp_window_to_screen(self):
        """Shift window upward if expanding batch/log would push the footer below the screen bottom."""
        try:
            self.update_idletasks()
            sh = self.winfo_screenheight()
            req_h = self.winfo_reqheight()
            y = self.winfo_y()
            max_y = max(0, sh - req_h - px(60))
            if y > max_y and 0 <= y < sh:
                self.geometry(f"+{self.winfo_x()}+{max_y}")
        except tk.TclError:
            pass

    def _rebuild_batch_rows(self):
        for child in self.batch_items_frame.winfo_children():
            child.destroy()
        self._batch_row_labels.clear()
        self._batch_row_frames.clear()
        self._batch_remove_btns.clear()

        # Disambiguate duplicate display titles in the queue list
        titles = [self._cached_display(p)[0] for p in self.input_paths]
        title_counts: dict[str, int] = {}
        for t in titles:
            title_counts[t.casefold()] = title_counts.get(t.casefold(), 0) + 1

        title_width = px(CONTENT_WIDTH - 170)
        for path, raw_title in zip(self.input_paths, titles):
            key = _path_key(path)
            display_title = (
                f"{raw_title} ({path.parent.name})"
                if title_counts[raw_title.casefold()] > 1 and path.parent.name
                else raw_title
            )
            row = tk.Frame(self.batch_items_frame, bg=SURFACE_COLOR, padx=px(6), pady=px(4))
            row.pack(fill="x")
            self._batch_row_frames[key] = row

            # Pack right-aligned controls BEFORE title so status and `x` never clip
            rm_btn = tk.Label(
                row, text="\u00d7", font=font(11), bg=SURFACE_COLOR, fg=TEXT_MUTED,
                padx=px(4), cursor="hand2"
            )
            rm_btn.pack(side="right")
            rm_btn.bind("<Enter>", lambda e, w=rm_btn: not self.is_running and w.configure(fg=TEXT_COLOR))
            rm_btn.bind("<Leave>", lambda e, w=rm_btn: w.configure(fg=STRONG_BORDER if self.is_running else TEXT_MUTED))

            def on_rm_release(e, p=path, w=rm_btn):
                if not self.is_running and self.winfo_containing(e.x_root, e.y_root) is w:
                    self.remove_input(p)

            rm_btn.bind("<ButtonRelease-1>", on_rm_release)
            self._batch_remove_btns.append(rm_btn)

            status_text, status_fg = self._item_status.get(key, ("Ready", TEXT_MUTED))
            status_lbl = tk.Label(row, text=status_text, font=font(8), bg=SURFACE_COLOR, fg=status_fg)
            status_lbl.pack(side="right", padx=(px(6), px(4)))
            self._batch_row_labels[key] = status_lbl

            title_lbl = tk.Label(
                row, text=_fit(display_title, font(9, "semibold"), title_width),
                font=font(9, "semibold"), bg=SURFACE_COLOR, fg=TEXT_COLOR, anchor="w"
            )
            title_lbl.pack(side="left", fill="x", expand=True)

        self._update_batch_canvas_height()
        self.batch_canvas.yview_moveto(0)

    def _set_drop_zone_compact(self, compact: bool):
        if self.upload_icon_label is not None:
            if compact:
                self.upload_icon_label.pack_forget()
            elif not self.upload_icon_label.winfo_manager():
                self.upload_icon_label.pack(pady=(0, px(10)), before=self.drop_heading)
        self.drop_zone.set_height(DROP_ZONE_COMPACT_HEIGHT if compact else DROP_ZONE_FULL_HEIGHT)

    def _set_running_ui(self, running: bool):
        cursor = "" if running else "hand2"
        for widget in self._drop_click_widgets:
            widget.configure(cursor=cursor)
        self.chk_cleanup.configure(state="disabled" if running else "normal")
        if running:
            self.btn_steam.restyle(variant="disabled")
            self.btn_browse.restyle(variant="disabled")
            self.btn_change_output.restyle(variant="disabled")
            self.btn_clear_single.restyle(variant="disabled")
            self.btn_clear_batch.restyle("Clear", "disabled")
            for rm_btn in self._batch_remove_btns:
                if rm_btn.winfo_exists():
                    rm_btn.configure(cursor="", fg=STRONG_BORDER)
        else:
            count = len(self.input_paths)
            self.btn_steam.restyle(variant="secondary" if count else "primary")
            self.btn_browse.restyle(variant="secondary")
            self.btn_change_output.restyle(variant="ghost")
            self.btn_clear_single.restyle(variant="ghost")
            self.btn_clear_batch.restyle("Clear", "ghost")
            for rm_btn in self._batch_remove_btns:
                if rm_btn.winfo_exists():
                    rm_btn.configure(cursor="hand2", fg=TEXT_MUTED)

    def show_input(self):
        count = len(self.input_paths)
        self._set_drop_zone_compact(count >= 2)
        if count == 1:
            self.batch_card.pack_forget()
            path = self.input_paths[0]
            title, detail, wallpaper = self._cached_display(path)
            thumbnail = _load_thumbnail(wallpaper, (px(THUMB_SIZE[0]), px(THUMB_SIZE[1]))) if wallpaper else None
            self.preview_photo = rounded_photo(thumbnail, px(6), SURFACE_COLOR) if thumbnail else None
            if self.preview_photo:
                self.preview_label.configure(image=self.preview_photo)
                self.preview_label.pack(side="left", padx=(0, px(12)), before=self.input_title.master)
            else:
                self.preview_label.pack_forget()
            self._single_text_width = px(CONTENT_WIDTH - 68 - (THUMB_SIZE[0] + 12 if self.preview_photo else 0))
            self._single_detail_raw = detail
            self.input_title.configure(text=_fit(title, self.input_title["font"], self._single_text_width))
            ready_text = f"\u00b7 Ready ({self._skip_notice})" if self._skip_notice else "\u00b7 Ready"
            self._set_single_status(ready_text, WARNING_COLOR if self._skip_notice else TEXT_MUTED)
            self.file_card.pack(pady=(px(14), 0), after=self.hint)
        elif count >= 2:
            self.file_card.pack_forget()
            self.batch_title.configure(text=f"{count} wallpapers")
            ready_text = f"\u00b7 Ready ({self._skip_notice})" if self._skip_notice else "\u00b7 Ready"
            self.batch_status.configure(text=ready_text, fg=WARNING_COLOR if self._skip_notice else TEXT_MUTED)
            self._rebuild_batch_rows()
            self.batch_card.pack(fill="x", pady=(px(14), 0), after=self.hint)
        else:
            self.file_card.pack_forget()
            self.batch_card.pack_forget()

        self.btn_stop.pack_forget()
        if not self.is_running:
            self._set_running_ui(False)
            run_label = f"Extract {count}" if count >= 2 else "Extract"
            self.btn_run.restyle(run_label, "primary" if count else "disabled")
        self.btn_open.pack_forget()  # the last result belongs to the previous run
        if self._skip_notice:
            self.btn_details.pack(side="left")
        else:
            self.btn_details.pack_forget()
        self.toggle_log(False)
        self._clamp_window_to_screen()

    def highlight_drop_zone(self, active: bool):
        if active and self.is_running:
            return
        self.drop_zone.paint(BG_COLOR, TEXT_MUTED if active else STRONG_BORDER)

    def toggle_log(self, show: bool | None = None):
        self.log_visible = not self.log_visible if show is None else show
        if self.log_visible:
            # Keep total window compact on 125-150% DPI displays when batch card is also visible
            self.log_text.configure(height=5 if len(self.input_paths) >= 2 else 7)
            self.log_frame.pack(fill="x", pady=(px(14), 0), after=self.settings)
        else:
            self.log_frame.pack_forget()
        if len(self.input_paths) >= 2 and self.batch_card.winfo_manager():
            self._update_batch_canvas_height()
        self.btn_details.restyle("Hide log" if self.log_visible else "Show log")
        if self.log_visible:
            self._clamp_window_to_screen()

    def clear_inputs(self):
        if self.is_running:
            return
        self.input_paths = []
        self._item_status.clear()
        self._skip_notice = ""
        self._run_completed = False
        self.result_dir = None
        self._sync_input_var()
        self.show_input()

    def remove_input(self, path: Path):
        if self.is_running:
            return
        target = _path_key(path)
        self.input_paths = [p for p in self.input_paths if _path_key(p) != target]
        self._item_status = {_path_key(p): ("Ready", TEXT_MUTED) for p in self.input_paths}
        self._skip_notice = ""
        self._run_completed = False
        self.result_dir = None
        self._sync_input_var()
        self.show_input()

    def _set_log_lines(self, lines: list[str]):
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        if lines:
            self.log_text.insert("end", "\n".join(lines) + "\n")
        self.log_text.configure(state="disabled")

    def add_inputs(self, raw_paths, replace: bool = False, source: str = "selected"):
        """Resolve and queue one or more wallpaper files or folders."""
        if self.is_running:
            return
        raw_list = [Path(p) for p in raw_paths]
        if not raw_list:
            return

        valid, skipped = resolve_input_paths(raw_list, allow_drop_hint=self._dnd_active)
        if not valid:
            if len(skipped) == 1:
                _path, reason = skipped[0]
                is_web_or_app = "web wallpaper" in reason or "application wallpaper" in reason
                messagebox.showerror(
                    "Cannot Extract Wallpaper" if is_web_or_app else "Unsupported File",
                    reason,
                )
            else:
                preview = "\n".join(f"- {reason.splitlines()[0]}" for _p, reason in skipped[:5])
                extra = f"\n...and {len(skipped) - 5} more." if len(skipped) > 5 else ""
                verb = "dropped" if source == "dropped" else "selected"
                messagebox.showerror(
                    "Unsupported Files",
                    f"Found {len(skipped)} unsupported {verb} item(s), nothing to extract:\n\n{preview}{extra}",
                )
            return

        base = [] if (replace or self._run_completed) else list(self.input_paths)
        seen = {_path_key(p) for p in base}
        for asset in valid:
            key = _path_key(asset)
            if key not in seen:
                seen.add(key)
                base.append(asset)

        self.input_paths = base
        self._item_status = {_path_key(p): ("Ready", TEXT_MUTED) for p in self.input_paths}
        self._run_completed = False
        self.result_dir = None
        if skipped:
            self._skip_notice = f"{len(skipped)} skipped"
            self._set_log_lines([f"Skipped: {reason.splitlines()[0]}" for _p, reason in skipped])
        else:
            self._skip_notice = ""
        self._sync_input_var()
        self.show_input()

    def set_input(self, path: Path):
        """Accept a wallpaper file, or the wallpaper's folder, preview or project.json."""
        self.add_inputs([path], replace=True)

    def browse_input(self):
        if self.is_running:
            return
        selected = filedialog.askopenfilenames(
            title="Select scene.pkg, .tex, or video wallpaper files",
            filetypes=[
                ("Wallpaper Engine Files", ("*.pkg", "*.tex", "*.mp4", "*.webm")),
                ("Wallpaper Package (scene.pkg)", "*.pkg"),
                ("Wallpaper Texture (.tex)", "*.tex"),
                ("Video Wallpaper (.mp4/.webm)", ("*.mp4", "*.webm")),
                ("All files", "*.*"),
            ]
        )
        if not selected:
            return
        paths = list(self.tk.splitlist(selected)) if isinstance(selected, str) else list(selected)
        if paths:
            self.add_inputs([Path(p) for p in paths], source="selected")

    def browse_output(self):
        if self.is_running:
            return
        folder_path = filedialog.askdirectory(title="Select Output Directory")
        if folder_path:
            self.output_path_var.set(folder_path)

    def open_wallpaper_browser(self):
        if self.is_running:
            return
        initial = [] if self._run_completed else list(self.input_paths)
        dialog = WallpaperBrowserDialog(self, initial_paths=initial)
        self.wait_window(dialog)
        if not dialog.confirmed:
            return

        picked = [wp.asset_path for wp in dialog.selected_items if wp.asset_path]
        # Keep non-Steam files already in the queue while replacing Steam selections with what is checked
        if self._run_completed or not self.input_paths:
            merged = picked
        else:
            steam_keys = {
                _path_key(entry[1].asset_path)
                for entry in dialog._rows
                if entry[1].asset_path is not None
            }
            kept = [p for p in self.input_paths if _path_key(p) not in steam_keys]
            seen = {_path_key(p) for p in kept}
            merged = list(kept)
            for asset in picked:
                key = _path_key(asset)
                if key not in seen:
                    seen.add(key)
                    merged.append(asset)

        self.input_paths = merged
        self._item_status = {_path_key(p): ("Ready", TEXT_MUTED) for p in self.input_paths}
        self._skip_notice = ""
        self._run_completed = False
        self.result_dir = None
        self._sync_input_var()
        self.show_input()

    def on_drop(self, event):
        self.highlight_drop_zone(False)
        if self.is_running:
            return
        paths = parse_drop_data(event.data, self.tk.splitlist)
        if not paths:
            return
        self.add_inputs(paths, source="dropped")

    def _post(self, callback, *args):
        """Queue a UI update safely from any thread (never touches Tk off the main thread)."""
        self._ui_queue.put((callback, args))

    def _drain_queue(self):
        if not self.winfo_exists():
            return
        while True:
            try:
                callback, args = self._ui_queue.get_nowait()
            except queue.Empty:
                break
            if not self.winfo_exists():
                return
            callback(*args)

    def _poll_ui_queue(self):
        self._drain_queue()
        if self.winfo_exists() and (self.is_running or not self._ui_queue.empty()):
            self._polling = True
            self.after(30, self._poll_ui_queue)
        else:
            self._polling = False

    def _start_polling(self):
        if not self._polling and self.winfo_exists():
            self._polling = True
            self.after(30, self._poll_ui_queue)

    def log_message(self, message: str):
        # Called from the extraction thread: enqueue for the Tk main loop
        self._post(self._append_log, message)

    def _append_log(self, message: str):
        if not self.winfo_exists():
            return
        self.log_text.configure(state="normal")
        self.log_text.insert("end", message + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _extract_one(self, input_path: Path, output_path: Path, cleanup: bool) -> list[Path]:
        suffix = input_path.suffix.lower()
        if suffix == ".pkg":
            return extract_package(
                pkg_path=input_path,
                output_dir=output_path,
                cleanup_non_images=cleanup,
                log_callback=self.log_message,
            )
        if suffix == ".tex":
            self.log_message(f"Reading texture {input_path.name}...")
            paths = extract_tex_file(input_path, output_path, log_callback=self.log_message)
            self.log_message(f"Saved {len(paths)} file(s) to {output_path}")
            return paths
        if suffix in SUPPORTED_VIDEO_EXTENSIONS:
            self.log_message(f"Processing video wallpaper {input_path.name}...")
            paths = [extract_video_file(input_path, output_path, log_callback=self.log_message)]
            self.log_message(f"Saved {len(paths)} file(s) to {output_path}")
            return paths
        raise ValueError("Unsupported file format")

    def cancel_extraction(self):
        if not self.is_running or self._cancel_event.is_set():
            return
        self._cancel_event.set()
        self.btn_stop.restyle("Stopping\u2026", "disabled")
        self.log_message("Stopping after the current wallpaper...")

    def start_extraction(self):
        if self.is_running:
            return

        inputs = list(self.input_paths)
        output_folder = self.output_path_var.get().strip()

        if not inputs:
            drop_part = ", or drop them on the window" if self._dnd_active else ""
            messagebox.showinfo(
                "No wallpaper selected",
                f"Pick one or more wallpapers first: Find in Steam or Browse files{drop_part}."
            )
            return

        if len(inputs) == 1 and not inputs[0].is_file():
            messagebox.showerror("Error", "That file is gone. It may have been moved or unsubscribed in Steam.")
            return

        if not output_folder:
            messagebox.showerror("Error", "Please select an output folder.")
            return

        output_root = Path(output_folder)
        jobs = plan_batch_outputs(inputs, output_root)

        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")
        self.btn_open.pack_forget()
        self.btn_details.pack(side="left")  # let the user watch live progress during slow extractions
        self._skip_notice = ""

        # Lock UI
        self._run_id += 1
        run_id = self._run_id
        self._cancel_event.clear()
        self.is_running = True
        self._run_completed = False
        self._set_running_ui(True)
        cleanup = self.cleanup_non_images_var.get()
        self._start_polling()

        if len(jobs) == 1:
            input_path, output_path = jobs[0]
            self.extracting = str(input_path)
            self._set_single_status("\u00b7 Extracting\u2026", TEXT_MUTED)
            self.btn_run.restyle("Extracting\u2026", "disabled")
            thread = threading.Thread(
                target=self.run_extraction,
                args=(input_path, output_path, cleanup, run_id),
                daemon=True,
            )
            thread.start()
            return

        run_key = tuple(inputs)
        self.extracting = run_key
        self.batch_status.configure(text=f"\u00b7 Extracting 1/{len(jobs)}\u2026", fg=TEXT_MUTED)
        self.btn_run.restyle(f"Extracting 1/{len(jobs)}\u2026", "disabled")
        self.btn_stop.restyle("Stop", "secondary")
        self.btn_stop.pack(side="right", padx=(px(8), 0), before=self.btn_run)
        for path in inputs:
            self._set_item_status(path, "Queued", TEXT_MUTED)

        thread = threading.Thread(
            target=self.run_batch_extraction,
            args=(run_key, output_root, jobs, cleanup, run_id),
            daemon=True,
        )
        thread.start()

    def _set_item_status(self, path: Path, text: str, color: str):
        key = _path_key(path)
        self._item_status[key] = (text, color)
        lbl = self._batch_row_labels.get(key)
        if lbl is not None and lbl.winfo_exists():
            lbl.configure(text=text, fg=color)

    def _scroll_row_into_view(self, path: Path):
        row = self._batch_row_frames.get(_path_key(path))
        if row is None or not row.winfo_exists():
            return
        total_h = self.batch_items_frame.winfo_height()
        if total_h <= 0 or self.batch_canvas.yview() == (0.0, 1.0):
            return
        top = row.winfo_y() / total_h
        bottom = (row.winfo_y() + row.winfo_height()) / total_h
        first, last = self.batch_canvas.yview()
        if top < first:
            self.batch_canvas.yview_moveto(top)
        elif bottom > last:
            self.batch_canvas.yview_moveto(max(0.0, bottom - (last - first)))

    def _update_batch_progress(self, run_id: int, run_key: tuple[Path, ...], idx: int, total: int,
                               path: Path, status: str, color: str):
        if not self.winfo_exists() or run_id != self._run_id or tuple(self.input_paths) != run_key:
            return
        self._set_item_status(path, status, color)
        if status == "Extracting\u2026":
            self.batch_status.configure(text=f"\u00b7 Extracting {idx}/{total}\u2026", fg=TEXT_MUTED)
            self.btn_run.restyle(f"Extracting {idx}/{total}\u2026", "disabled")
            self._scroll_row_into_view(path)

    def run_extraction(self, input_path: Path, output_path: Path, cleanup: bool, run_id: int | None = None):
        if run_id is None:
            run_id = self._run_id
        try:
            self.log_message("Starting extraction process...\n")
            paths = self._extract_one(input_path, output_path, cleanup)
            self._post(self.show_result, paths, run_id)
        except Exception as e:
            self.log_message(f"\nFailed: {e}")
            self._post(self.show_result, None, run_id)
        if threading.current_thread() is self._main_thread:
            self._drain_queue()

    def run_batch_extraction(
        self,
        run_key: tuple[Path, ...],
        output_root: Path,
        jobs: list[tuple[Path, Path]],
        cleanup: bool,
        run_id: int | None = None,
    ):
        if run_id is None:
            run_id = self._run_id
        outcomes: list[tuple[Path, list[Path] | None, str | None]] = []
        total = len(jobs)
        cancelled = False
        self.log_message(f"Starting batch extraction of {total} wallpapers...\n")
        for idx, (input_path, output_path) in enumerate(jobs, 1):
            if self._cancel_event.is_set():
                cancelled = True
                self._post(self._update_batch_progress, run_id, run_key, idx, total, input_path, "Cancelled", TEXT_MUTED)
                continue
            title, _detail, _wp = self._cached_display(input_path)
            self.log_message(f"[{idx}/{total}] {title}")
            self._post(self._update_batch_progress, run_id, run_key, idx, total, input_path, "Extracting\u2026", TEXT_MUTED)
            try:
                if not input_path.is_file():
                    raise FileNotFoundError("File not found (moved or unsubscribed in Steam)")
                paths = self._extract_one(input_path, output_path, cleanup)
                outcomes.append((input_path, paths, None))
                if paths:
                    n = len(paths)
                    self._post(
                        self._update_batch_progress, run_id, run_key, idx, total, input_path,
                        f"{n} file{'s' if n != 1 else ''}", ACCENT_COLOR,
                    )
                else:
                    self._post(
                        self._update_batch_progress, run_id, run_key, idx, total, input_path,
                        "Empty", WARNING_COLOR,
                    )
            except Exception as e:
                self.log_message(f"Failed ({title}): {e}")
                outcomes.append((input_path, None, str(e)))
                self._post(
                    self._update_batch_progress, run_id, run_key, idx, total, input_path,
                    "Failed", ERROR_COLOR,
                )
            self.log_message("")

        succeeded = sum(1 for _p, paths, _err in outcomes if paths)
        total_files = sum(len(paths) for _p, paths, _err in outcomes if paths)
        prefix = "Stopped!" if cancelled else "Done!"
        self.log_message(
            f"{prefix} Extracted {succeeded} of {total} wallpaper(s) ({total_files} file(s)) to {output_root}"
        )
        self._post(self.show_batch_result, run_key, output_root, outcomes, run_id, cancelled)
        if threading.current_thread() is self._main_thread:
            self._drain_queue()

    def show_result(self, paths: list[Path] | None, run_id: int | None = None):
        """Unlock the UI after a single-item run: paths extracted, or None when it failed."""
        if not self.winfo_exists():
            return
        if run_id is not None and run_id != self._run_id:
            return
        self.is_running = False
        self._set_running_ui(False)
        if self.input_path_var.get().strip() != self.extracting:
            self.show_input()  # another wallpaper was picked meanwhile: this result isn't about it
            return
        self.btn_details.pack(side="left")
        if not paths:
            failed = paths is None
            self._run_completed = False
            self.btn_run.restyle("Extract", "primary")
            self._set_single_status(
                "\u00b7 Failed" if failed else "\u00b7 Nothing extracted",
                ERROR_COLOR if failed else WARNING_COLOR,
            )
            self.toggle_log(True)
            return
        self._run_completed = True
        self.result_dir = Path(os.path.commonpath([p.parent for p in paths]))
        count = len(paths)
        self._set_single_status(f"\u00b7 Saved {count} file{'s' if count != 1 else ''}", ACCENT_COLOR)
        # The folder is the next step now
        self.btn_run.restyle("Extract", "secondary")
        self.btn_open.pack(side="right", padx=(px(8), 0), before=self.btn_run)

    def show_batch_result(
        self,
        run_key: tuple[Path, ...],
        output_root: Path,
        outcomes: list[tuple[Path, list[Path] | None, str | None]],
        run_id: int | None = None,
        cancelled: bool = False,
    ):
        """Unlock the UI after a batch run and display the overall + per-item result."""
        if not self.winfo_exists():
            return
        if run_id is not None and run_id != self._run_id:
            return
        self.is_running = False
        self.btn_stop.pack_forget()
        self._set_running_ui(False)
        if tuple(self.input_paths) != run_key:
            self.show_input()
            return

        total = len(run_key)
        succeeded = sum(1 for _p, paths, _err in outcomes if paths)
        failed = sum(1 for _p, paths, _err in outcomes if paths is None)
        empty = sum(1 for _p, paths, _err in outcomes if paths is not None and len(paths) == 0)
        skipped_cancel = total - len(outcomes)
        total_files = sum(len(paths) for _p, paths, _err in outcomes if paths)
        run_label = f"Extract {len(self.input_paths)}"

        self.btn_details.pack(side="left")
        if succeeded == 0:
            self._run_completed = False
            self.result_dir = None
            self.btn_run.restyle(run_label, "primary")
            if cancelled:
                msg, color = f"\u00b7 Stopped ({failed} failed)" if failed else "\u00b7 Stopped", WARNING_COLOR
            elif failed:
                parts = [f"{failed} failed"] + ([f"{empty} empty"] if empty else [])
                msg, color = f"\u00b7 {', '.join(parts)}", ERROR_COLOR
            else:
                msg, color = "\u00b7 Nothing extracted", WARNING_COLOR
            self.batch_status.configure(text=msg, fg=color)
            self.toggle_log(True)
            return

        self.result_dir = output_root
        all_clean = (succeeded == total and not cancelled)
        self._run_completed = all_clean
        if all_clean:
            self.batch_status.configure(
                text=f"\u00b7 Saved {total_files} file{'s' if total_files != 1 else ''}",
                fg=ACCENT_COLOR,
            )
            self.btn_run.restyle(run_label, "secondary")
        else:
            parts = [f"{succeeded}/{total} extracted"]
            if failed:
                parts.append(f"{failed} failed")
            if empty:
                parts.append(f"{empty} empty")
            if skipped_cancel:
                parts.append(f"{skipped_cancel} stopped")
            self.batch_status.configure(text=f"\u00b7 {', '.join(parts)}", fg=WARNING_COLOR)
            self.btn_run.restyle(run_label, "secondary")
            self.toggle_log(True)
        self.btn_open.pack(side="right", padx=(px(8), 0), before=self.btn_run)


def main(paths: Path | list[Path] | None = None):
    app = App()
    if isinstance(paths, Path):
        app.after_idle(app.set_input, paths)
    elif paths:
        app.after_idle(app.add_inputs, list(paths), True)
    app.check_for_update()
    app.mainloop()


if __name__ == "__main__":
    main()
