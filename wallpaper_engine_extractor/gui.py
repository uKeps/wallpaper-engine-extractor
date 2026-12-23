"""Tkinter GUI for Wallpaper Engine Extractor: pick one or many wallpapers, extract them, open the folder."""

import os
import queue
import shutil
import socket
import subprocess
import sys
import threading
import time
import tkinter as tk
import webbrowser
from collections import Counter
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from tkinter import font as tkfont
from urllib.parse import unquote, urlparse

from wallpaper_engine_extractor import updater
from wallpaper_engine_extractor.desktop_wallpaper import pick_wallpaper_image, set_desktop_wallpaper
from wallpaper_engine_extractor.extractor import (
    NothingToExtract, extract_package, failure_reason, is_extracted, plan_outputs,
)
from wallpaper_engine_extractor.steam_finder import PACKAGE_EXTENSIONS, find_wallpaper_assets, wallpaper_from_folder
from wallpaper_engine_extractor.tex_parser import HAS_PILLOW, extract_tex_file
from wallpaper_engine_extractor.theme import (
    ACCENT_COLOR, BG_COLOR, BORDER_COLOR, ERROR_COLOR, LOG_BG, PRIMARY_COLOR, PRIMARY_TEXT,
    STRONG_BORDER, SURFACE_COLOR, TEXT_COLOR, TEXT_MUTED, WARNING_COLOR, Card, ModernButton,
    enable_dpi_awareness, font, init_scale, mono_font, px, rounded, rounded_photo, style_title_bar, upload_icon,
)
from wallpaper_engine_extractor.video_extractor import SUPPORTED_VIDEO_EXTENSIONS, extract_video_file
from wallpaper_engine_extractor.wallpaper_browser import WallpaperBrowserDialog, _fit_text, _load_thumbnail

# Try to import tkinterdnd2 for drag-and-drop support (optional)
try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
    HAS_DND = True
except ImportError:
    DND_FILES = None
    TkinterDnD = None
    HAS_DND = False

SUPPORTED_INPUT_EXTENSIONS = (*PACKAGE_EXTENSIONS, ".tex", *SUPPORTED_VIDEO_EXTENSIONS)
CONTENT_WIDTH = 440  # every block is this wide, so the drawn shapes have a known size
DROP_ZONE_FULL_HEIGHT = 184
DROP_ZONE_COMPACT_HEIGHT = 122
THUMB_SIZE = (80, 45)
BATCH_MAX_VISIBLE_ROWS = 3
BATCH_ROWS_WITH_LOG = 2
CLOSE_TIMEOUT = 30  # seconds a closed window waits for the extraction to clean up after itself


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

    Accepts individual .pkg/.mpkg/.tex/.mp4/.webm files, wallpaper folders (or project.json/preview inside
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
        # os.path.isfile() and isdir(): unlike Path's, they never raise on a folder without permission
        if os.path.isdir(path):
            has_project = os.path.isfile(path / "project.json")
            if not has_project:
                try:
                    has_project = any(os.path.isfile(p) and p.name.casefold() == "project.json" for p in path.iterdir())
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
                    p for p in path.iterdir() if os.path.isfile(p) and p.suffix.lower() in SUPPORTED_VIDEO_EXTENSIONS
                )
                loose_tex = sorted(p for p in path.rglob("*") if p.suffix.lower() == ".tex" and os.path.isfile(p))
            except OSError as e:
                skipped.append((path, f"Could not read '{path.name}': {e.strerror or e}"))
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

        wallpaper = wallpaper_from_folder(path.parent) if os.path.isfile(path.parent / "project.json") else None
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
                f"{hint_action} .pkg, .mpkg, .tex, .mp4 or .webm files.",
            ))

    return valid, skipped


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
        proc = subprocess.Popen(cmd, start_new_session=True)  # noqa: S603 - fixed OS opener command, no shell
        if cmd[0] == "gio" and (xdg_open := shutil.which("xdg-open")):
            def watch():
                try:
                    if proc.wait(timeout=4) != 0:
                        subprocess.Popen(  # noqa: S603 - resolved system xdg-open fallback
                            [xdg_open, str(path.resolve())], start_new_session=True
                        )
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
            os.startfile(path)  # noqa: S606 - opens the verified output folder in Windows Explorer
        else:
            _launch_linux_open(_open_folder_command(path), path)
    except OSError as e:
        messagebox.showerror("Error", f"Could not open folder:\n{e}")


def _fit(text: str, font_spec, width: int) -> str:
    """text cut with an ellipsis to fit width pixels."""
    return _fit_text(text, tkfont.Font(font=font_spec), width)


def _wallpaper_display(wallpaper) -> tuple[str, str, object]:
    return wallpaper.title, f"{wallpaper.wp_type.capitalize()} \u00b7 {wallpaper.asset_path.name}", wallpaper


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}{'' if n == 1 else 's'}"


def _outcome_status(paths: list[Path] | None, note: str | None) -> tuple[str, str]:
    """(text, color) for how one wallpaper went.

    paths and no note: extracted; paths and a note: extracted, but not everything; [] and a note:
    nothing in it to extract; None and a note: failed; None and no note: it was already extracted.
    """
    if paths:
        text = _count(len(paths), "file")
        return (f"{text}, {note}", WARNING_COLOR) if note else (text, ACCENT_COLOR)
    if paths is not None:
        return note or "Nothing to extract", WARNING_COLOR
    return (f"Failed: {note}", ERROR_COLOR) if note else ("Already extracted", TEXT_MUTED)


def _input_display(path: Path):
    """Return (title, detail, wallpaper_info_or_none) for a resolved input path."""
    wallpaper = wallpaper_from_folder(path.parent) if os.path.isfile(path.parent / "project.json") else None
    if wallpaper and path == wallpaper.asset_path:
        return _wallpaper_display(wallpaper)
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
        except Exception:  # noqa: S110 - iconbitmap is unsupported on some Tk/X11 builds
            pass

        # State
        self._main_thread = threading.current_thread()
        self._ui_queue: queue.SimpleQueue = queue.SimpleQueue()
        self._poll_id = None  # the pending _poll_ui_queue, if any
        self._run_id = 0
        self._cancel_event = threading.Event()
        self.input_paths: list[Path] = []
        self.input_path_var = tk.StringVar()
        self.output_path_var = tk.StringVar(value=str(get_default_output_dir()))
        self.cleanup_non_images_var = tk.BooleanVar(value=True)
        self.keep_audio_var = tk.BooleanVar(value=False)
        self.main_only_var = tk.BooleanVar(value=False)
        self.is_running = False
        self.extracting = None  # input string (single) or tuple[Path, ...] (batch) of current/last run
        self.result_dir = None
        self.main_image_path: Path | None = None
        self._syncing_var = False
        self._has_result = False
        self._run_completed = False
        self._skip_notice = ""
        self._single_detail_raw = ""
        self._single_text_width = px(CONTENT_WIDTH - 90)
        self._display_cache: dict[Path, tuple[str, str, object]] = {}
        self._item_status: dict[Path, tuple[str, str]] = {}  # rows without one are "Ready"
        self._titles: dict[Path, str] = {}  # queue titles, told apart when two are the same
        self._batch_result = None  # (output root, outcomes) of the batch the queue is showing
        self._batch_drawn = range(0)  # positions of the queue rows on the canvas now
        self._batch_hover = self._batch_pressed = None  # paths whose "x" is under the pointer / was pressed
        self._worker = None  # extraction thread of the current or last run
        self._closing = threading.Event()

        self.create_widgets()
        style_title_bar(self)
        self.input_path_var.trace_add("write", self._on_input_var_write)
        self.output_path_var.trace_add("write", self._on_setting_changed)
        self.cleanup_non_images_var.trace_add("write", self._on_setting_changed)
        self.keep_audio_var.trace_add("write", self._on_setting_changed)
        self.main_only_var.trace_add("write", self._on_setting_changed)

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
        if self._closing.is_set():
            return
        if self.is_running:
            if not messagebox.askyesno(
                "Extraction in progress",
                "Extraction is still running. Stop and close?\n\n"
                "The wallpaper being extracted is discarded; the finished ones are kept.",
            ):
                return
            self._closing.set()  # makes the extraction stop at its next log message
            self._cancel_event.set()
            self.withdraw()
            self._destroy_when_stopped(time.monotonic() + CLOSE_TIMEOUT)
        else:
            self.destroy()

    def _destroy_when_stopped(self, deadline: float):
        """Close once the extraction has removed its temporary folder, which the process ending would leave."""
        if self._worker is not None and self._worker.is_alive() and time.monotonic() < deadline:
            self.after(50, self._destroy_when_stopped, deadline)
        else:
            self.destroy()

    def _on_return(self, _event=None):
        """Enter presses the primary button."""
        if self.is_running:
            return
        if self.btn_open.winfo_manager():
            open_folder(self.result_dir)
        elif self.btn_run.variant == "primary":
            self.start_extraction()

    def _on_mousewheel(self, event):
        units = int(-event.delta / 120) or (-1 if event.delta > 0 else 1)
        self._scroll_under_pointer(event, units)

    def _scroll_under_pointer(self, event, units: int):
        target = self.winfo_containing(event.x_root, event.y_root)
        if target is None:
            return
        if self.batch_card.winfo_manager() and _is_descendant(target, self.batch_card):
            self._scroll_batch("scroll", units, "units")
        elif self.log_visible and _is_descendant(target, self.log_frame):
            self.log_text.yview_scroll(units, "units")

    def _on_setting_changed(self, *_):
        self._sync_option_states()
        if self.is_running or not self._has_result or not self.input_paths:
            return
        self._reset_results()
        self.show_input()

    def _reset_results(self):
        """Forget how the last run went: every queued wallpaper is "Ready" again."""
        self._item_status.clear()
        self._batch_result = None
        self._has_result = False
        self._run_completed = False
        self.result_dir = None
        self.main_image_path = None
        self.batch_canvas.yview_moveto(0)

    def _on_input_var_write(self, *_):
        if self._syncing_var:
            return
        value = self.input_path_var.get().strip()
        self.input_paths = [Path(value)] if value else []
        self._skip_notice = ""
        self._reset_results()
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
        if path not in self._display_cache:
            self._display_cache[path] = _input_display(path)
        return self._display_cache[path]

    def create_widgets(self):
        self._style_widgets()
        main = self.main_frame = tk.Frame(self, bg=BG_COLOR, padx=px(28), pady=px(24))
        main.pack(fill="both", expand=True)

        header = tk.Frame(main, bg=BG_COLOR, width=px(CONTENT_WIDTH))
        header.pack(fill="x")
        self.title_label = tk.Label(
            header, text="Wallpaper Engine Extractor", font=font(14, "semibold"), bg=BG_COLOR, fg=TEXT_COLOR, anchor="w"
        )
        # Packed by show_update() once a newer release is found
        self.btn_update = ModernButton(header, "", self.open_update, "accent", size=9, padx=10, pady=3)
        # Fixed width + reserved height so showing the update button never resizes the window on any font
        header.configure(height=max(self.title_label.winfo_reqheight(), self.btn_update.winfo_reqheight()))
        header.pack_propagate(False)
        self.title_label.pack(side="left", fill="y")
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
            "Steam Workshop folders, or .pkg, .mpkg, .tex, .mp4 and .webm files"
            if self._dnd_active else
            "Pick from Steam, or browse .pkg, .mpkg, .tex, .mp4 and .webm files"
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
        # Rows are drawn on the canvas, and only the ones in view: with a widget per row, about 1,400
        # queued wallpapers pass X11's 32,767 px window limit and the app dies.
        self._row_title_font = tkfont.Font(self, font=font(9, "semibold"))
        self._row_status_font = tkfont.Font(self, font=font(8))
        self._row_remove_font = tkfont.Font(self, font=font(11))
        self._row_status_y = px(5) + self._row_title_font.metrics("linespace") + px(1)
        self._row_pitch = self._row_status_y + self._row_status_font.metrics("linespace") + px(5)
        self._row_remove_width = self._row_remove_font.measure("\u00d7") + px(16)
        # width=1 so batch_card follows drop_zone's exact width and never widens when scrollbar appears
        self.batch_canvas = tk.Canvas(
            batch_list_wrap, width=1, height=self._row_pitch * 2, yscrollincrement=self._row_pitch,
            bg=SURFACE_COLOR, highlightthickness=0, bd=0
        )
        self.batch_scrollbar = ttk.Scrollbar(
            batch_list_wrap, orient="vertical", command=self._scroll_batch, style="Batch.Vertical.TScrollbar"
        )
        self.batch_canvas.bind("<Configure>", lambda e: self._render_batch())
        self.batch_canvas.bind("<Motion>", self._on_batch_pointer)
        self.batch_canvas.bind("<Leave>", self._on_batch_pointer)
        self.batch_canvas.bind("<Button-1>", self._on_batch_press)
        self.batch_canvas.bind("<ButtonRelease-1>", self._on_batch_release)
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
        chk_style = "Flat.TCheckbutton" if self.check_images[0] else "TCheckbutton"
        self.chk_cleanup = ttk.Checkbutton(
            settings, text="Only keep images and videos", variable=self.cleanup_non_images_var,
            style=chk_style, takefocus=True,
        )
        self.chk_cleanup.pack(anchor="w", pady=(px(6), 0))
        options_row = tk.Frame(settings, bg=BG_COLOR)
        options_row.pack(fill="x", pady=(px(2), 0))
        self.chk_main_only = ttk.Checkbutton(
            options_row, text="Only save main image", variable=self.main_only_var,
            style=chk_style, takefocus=True,
        )
        self.chk_main_only.pack(side="left")
        self.chk_keep_audio = ttk.Checkbutton(
            options_row, text="Keep audio", variable=self.keep_audio_var,
            style=chk_style, takefocus=True,
        )
        self.chk_keep_audio.pack(side="left", padx=(px(14), 0))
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
            padx=px(10), pady=px(8), highlightthickness=0, font=mono_font(9), state="disabled", wrap="word"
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
        self.btn_set_wallpaper = ModernButton(
            footer, "Set wallpaper", self.apply_desktop_wallpaper, "secondary", padx=10
        )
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
        room = px(CONTENT_WIDTH) - self.btn_update.winfo_reqwidth() - px(8)
        self.title_label.configure(text=_fit("Wallpaper Engine Extractor", self.title_label["font"], room))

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

    def _set_single_status(self, text: str, color: str, alone: bool = False):
        """Update single-card status and re-fit detail so nothing ever overflows into the x button.

        alone gives the status the whole line, hiding the detail.
        """
        room = self._single_text_width - px(10)
        text = text if alone else f"\u00b7 {text}"
        text = _fit(text, self.status_label["font"], room if alone else room - px(40))
        self.status_label.configure(text=text, fg=color)
        self.status_label.pack_configure(padx=(0 if alone else px(6), 0))
        status_w = tkfont.Font(font=self.status_label["font"]).measure(text)
        detail = "" if alone else _fit(self._single_detail_raw, self.input_detail["font"], room - status_w)
        self.input_detail.configure(text=detail)

    def _set_batch_status(self, text: str, color: str):
        """Update the queue header's status, cut so it can never push the Clear button out."""
        room = (
            px(CONTENT_WIDTH - 2 * 14 - 6) - self.batch_title.winfo_reqwidth()
            - self.btn_clear_batch.winfo_reqwidth() - px(8)
        )
        self.batch_status.configure(text=_fit(f"\u00b7 {text}", self.batch_status["font"], room), fg=color)

    def _update_batch_canvas_height(self):
        count = len(self.input_paths)
        cap = BATCH_ROWS_WITH_LOG if self.log_visible else BATCH_MAX_VISIBLE_ROWS
        self.batch_canvas.configure(
            height=min(count, cap) * self._row_pitch, scrollregion=(0, 0, 1, count * self._row_pitch)
        )
        self._render_batch()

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

    def _name_rows(self):
        """Work out the title of every queue row, telling apart the ones with the same title."""
        titles = [self._cached_display(p)[0] for p in self.input_paths]
        counts = Counter(t.casefold() for t in titles)
        self._titles = {
            path: f"{title} ({path.parent.name})" if counts[title.casefold()] > 1 and path.parent.name else title
            for path, title in zip(self.input_paths, titles)
        }

    def _batch_width(self) -> int:
        width = self.batch_canvas.winfo_width()
        # A hidden window reports a width of 1: use what the card leaves for the list
        return width if width > 1 else px(CONTENT_WIDTH) - 2 * px(8) - 2

    def _render_batch(self):
        """Redraw the queue rows in view, plus one above and one below."""
        canvas, pitch = self.batch_canvas, self._row_pitch
        canvas.delete("all")
        top = canvas.canvasy(0)
        first = max(0, int(top // pitch) - 1)
        last = min(len(self.input_paths), int((top + canvas.winfo_reqheight()) // pitch) + 2)
        self._batch_drawn = range(first, last)
        width = self._batch_width()
        for pos in self._batch_drawn:
            path, y = self.input_paths[pos], pos * pitch
            status, color = self._item_status.get(path, ("Ready", TEXT_MUTED))
            canvas.create_text(
                px(6), y + px(5), anchor="nw", font=self._row_title_font, fill=TEXT_COLOR,
                text=_fit_text(self._titles[path], self._row_title_font, width - px(6) - self._row_remove_width),
            )
            canvas.create_text(
                px(6), y + self._row_status_y, anchor="nw", font=self._row_status_font, fill=color,
                text=_fit_text(status, self._row_status_font, width - 2 * px(6)),
            )
            if self.is_running:
                remove_color = STRONG_BORDER
            else:
                remove_color = TEXT_COLOR if path == self._batch_hover else TEXT_MUTED
            canvas.create_text(
                width - self._row_remove_width // 2, y + self._row_status_y // 2 + px(1),
                text="\u00d7", font=self._row_remove_font, fill=remove_color,
            )

    def _scroll_batch(self, *args):
        """Every scroll of the queue goes through here: moves the view like canvas.yview, then draws it."""
        if self.batch_canvas.yview() != (0.0, 1.0):
            self.batch_canvas.yview(*args)
            self._render_batch()

    def _scroll_row_into_view(self, pos: int):
        top, height = self.batch_canvas.canvasy(0), self.batch_canvas.winfo_reqheight()
        row_top, total = pos * self._row_pitch, len(self.input_paths) * self._row_pitch
        if row_top < top:
            self._scroll_batch("moveto", row_top / total)
        elif row_top + self._row_pitch > top + height:
            self._scroll_batch("moveto", (row_top + self._row_pitch - height) / total)

    def _remove_button_at(self, event) -> Path | None:
        """The queued wallpaper whose "x" is under the pointer, None while extracting."""
        width = self._batch_width()
        if self.is_running or not width - self._row_remove_width <= event.x < width:
            return None
        pos, offset = divmod(int(self.batch_canvas.canvasy(event.y)), self._row_pitch)
        # The status line below the "x" runs under it, and isn't part of the button
        return self.input_paths[pos] if 0 <= pos < len(self.input_paths) and offset < self._row_status_y else None

    def _on_batch_pointer(self, event):
        hover = None if event.type == tk.EventType.Leave else self._remove_button_at(event)
        if hover != self._batch_hover:
            self._batch_hover = hover
            self.batch_canvas.configure(cursor="hand2" if hover else "")
            self._render_batch()

    def _on_batch_press(self, event):
        self._batch_pressed = self._remove_button_at(event)

    def _on_batch_release(self, event):
        if self._batch_pressed and self._batch_pressed == self._remove_button_at(event):
            self.remove_input(self._batch_pressed)

    def _set_drop_zone_compact(self, compact: bool):
        if self.upload_icon_label is not None:
            if compact:
                self.upload_icon_label.pack_forget()
            elif not self.upload_icon_label.winfo_manager():
                self.upload_icon_label.pack(pady=(0, px(10)), before=self.drop_heading)
        self.drop_zone.set_height(DROP_ZONE_COMPACT_HEIGHT if compact else DROP_ZONE_FULL_HEIGHT)

    def _sync_option_states(self):
        if self.is_running:
            self.chk_cleanup.configure(state="disabled")
            self.chk_keep_audio.configure(state="disabled")
            self.chk_main_only.configure(state="disabled")
            return
        main_only = self.main_only_var.get()
        self.chk_main_only.configure(state="normal")
        self.chk_cleanup.configure(state="disabled" if main_only else "normal")
        keep_audio_enabled = not main_only and self.cleanup_non_images_var.get()
        self.chk_keep_audio.configure(state="normal" if keep_audio_enabled else "disabled")

    def _set_running_ui(self, running: bool):
        cursor = "" if running else "hand2"
        for widget in self._drop_click_widgets:
            widget.configure(cursor=cursor)
        self._sync_option_states()
        if running:
            self.btn_steam.restyle(variant="disabled")
            self.btn_browse.restyle(variant="disabled")
            self.btn_change_output.restyle(variant="disabled")
            self.btn_clear_single.restyle(variant="disabled")
            self.btn_clear_batch.restyle("Clear", "disabled")
            self._batch_hover = None
            self.batch_canvas.configure(cursor="")
        else:
            count = len(self.input_paths)
            self.btn_steam.restyle(variant="secondary" if count else "primary")
            self.btn_browse.restyle(variant="secondary")
            self.btn_change_output.restyle(variant="ghost")
            self.btn_clear_single.restyle(variant="ghost")
            self.btn_clear_batch.restyle("Clear", "ghost")
        self._render_batch()  # the "x" of each row follows too

    def show_input(self):
        count = len(self.input_paths)
        self._set_drop_zone_compact(count >= 2)
        self._name_rows()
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
            ready_text = f"Ready ({self._skip_notice})" if self._skip_notice else "Ready"
            self._set_single_status(ready_text, WARNING_COLOR if self._skip_notice else TEXT_MUTED)
            self.file_card.pack(pady=(px(14), 0), after=self.hint)
        elif count >= 2:
            self.file_card.pack_forget()
            self.batch_title.configure(text=f"{count} wallpapers")
            ready_text = f"Ready ({self._skip_notice})" if self._skip_notice else "Ready"
            self._set_batch_status(ready_text, WARNING_COLOR if self._skip_notice else TEXT_MUTED)
            self._update_batch_canvas_height()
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
        self.btn_set_wallpaper.pack_forget()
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
        self._skip_notice = ""
        self._reset_results()
        self._sync_input_var()
        self.show_input()

    def remove_input(self, path: Path):
        if self.is_running:
            return
        self.input_paths = [p for p in self.input_paths if p != path]
        self._item_status.pop(path, None)
        self._skip_notice = ""
        self._sync_input_var()
        log_visible = self.log_visible
        self.show_input()
        if self._batch_result:  # the other rows keep how they went
            output_root, outcomes = self._batch_result
            self._batch_result = output_root, [o for o in outcomes if o[0] != path]
            self._show_outcomes()
            self.toggle_log(log_visible)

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
        self._reset_results()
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
            title="Select package, .tex, or video wallpaper files",
            filetypes=[
                ("Wallpaper Engine Files", ("*.pkg", "*.mpkg", "*.tex", "*.mp4", "*.webm")),
                ("Wallpaper Package (.pkg/.mpkg)", ("*.pkg", "*.mpkg")),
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
        # The dialog has read them all: reading thousands of project.json again would freeze the window
        self._display_cache.update((wp.asset_path, _wallpaper_display(wp)) for wp in dialog.selected_items if wp.asset_path)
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
        self._skip_notice = ""
        self._reset_results()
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

    def _drain_queue(self, seconds: float = float("inf")):
        """Run the queued UI updates, leaving what is left after some seconds for the next call."""
        if not self.winfo_exists():
            return
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
                callback, args = self._ui_queue.get_nowait()
            except queue.Empty:
                break
            if not self.winfo_exists():
                return
            callback(*args)

    def _poll_ui_queue(self):
        # A batch of small wallpapers queues updates faster than they are drawn: never freeze the window for them
        self._drain_queue(0.05)
        self._poll_id = None
        if self.is_running or not self._ui_queue.empty():
            self._start_polling()

    def _start_polling(self):
        if self._poll_id is None and self.winfo_exists():
            self._poll_id = self.after(30, self._poll_ui_queue)

    def destroy(self):
        if self._poll_id is not None:
            self.after_cancel(self._poll_id)
        super().destroy()

    def log_message(self, message: str):
        # Called from the extraction thread: enqueue for the Tk main loop
        if self._closing.is_set():
            raise SystemExit  # ends the thread quietly; on the way out the extraction removes what it wrote
        self._post(self._append_log, message)

    def _append_log(self, message: str):
        if not self.winfo_exists():
            return
        self.log_text.configure(state="normal")
        self.log_text.insert("end", message + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _extract_one(
        self,
        input_path: Path,
        output_path: Path,
        cleanup: bool,
        problems: list[str],
        keep_audio: bool = False,
        main_only: bool = False,
    ) -> list[Path]:
        suffix = input_path.suffix.lower()
        if suffix in PACKAGE_EXTENSIONS:
            return extract_package(
                pkg_path=input_path,
                output_dir=output_path,
                cleanup_non_images=cleanup,
                log_callback=self.log_message,
                problems=problems,
                keep_audio=keep_audio,
                main_only=main_only,
            )
        if suffix == ".tex":
            self.log_message(f"Reading texture {input_path.name}...")
            paths = extract_tex_file(input_path, output_path, log_callback=self.log_message)
            self.log_message(f"Saved {len(paths)} file(s) to {output_path}")
            return paths
        if suffix in SUPPORTED_VIDEO_EXTENSIONS:
            self.log_message(f"Processing video wallpaper {input_path.name}...")
            return [extract_video_file(input_path, output_path, log_callback=self.log_message)]
        raise ValueError("Unsupported file format")

    def _attempt(
        self,
        input_path: Path,
        output_path: Path,
        cleanup: bool,
        keep_audio: bool = False,
        main_only: bool = False,
    ) -> tuple[list[Path] | None, str | None]:
        """Extract one wallpaper and say how it went, as _outcome_status() takes it."""
        problems: list[str] = []
        try:
            if not os.path.isfile(input_path):
                raise FileNotFoundError("File not found (moved or unsubscribed in Steam)")
            paths = self._extract_one(
                input_path, output_path, cleanup, problems, keep_audio=keep_audio, main_only=main_only
            )
        except NothingToExtract as e:
            return [], failure_reason(e)
        except Exception as e:
            return None, failure_reason(e)
        return paths, f"{_count(len(problems), 'problem')}: {problems[0]}" if problems else None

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

        if len(inputs) == 1 and not os.path.isfile(inputs[0]):
            messagebox.showerror("Error", "That file is gone. It may have been moved or unsubscribed in Steam.")
            return

        if not output_folder:
            messagebox.showerror("Error", "Please select an output folder.")
            return

        output_root = Path(output_folder)

        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")
        self.btn_open.pack_forget()
        self.btn_set_wallpaper.pack_forget()
        self.btn_details.pack(side="left")  # let the user watch live progress during slow extractions
        self._skip_notice = ""

        # Lock UI
        self._run_id += 1
        run_id = self._run_id
        self._cancel_event.clear()
        self.is_running = True
        self._reset_results()
        self._set_running_ui(True)
        cleanup = self.cleanup_non_images_var.get()
        keep_audio = self.keep_audio_var.get()
        main_only = self.main_only_var.get()
        self._start_polling()

        if len(inputs) == 1:
            self.extracting = str(inputs[0])
            self._set_single_status("Extracting\u2026", TEXT_MUTED)
            self.btn_run.restyle("Extracting\u2026", "disabled")
            target, item = self.run_extraction, inputs[0]
        else:
            self.extracting = item = tuple(inputs)
            self._set_batch_status("Preparing\u2026", TEXT_MUTED)
            self.btn_run.restyle("Preparing\u2026", "disabled")
            self.btn_stop.restyle("Stop", "secondary")
            self.btn_stop.pack(side="right", padx=(px(8), 0), before=self.btn_run)
            self._item_status = dict.fromkeys(inputs, ("Queued", TEXT_MUTED))
            self._render_batch()
            target = self.run_batch_extraction
        self._worker = threading.Thread(
            target=target, args=(item, output_root, cleanup, run_id, keep_audio, main_only), daemon=True
        )
        self._worker.start()

    def _update_batch_progress(self, run_id: int, run_key: tuple[Path, ...], pos: int, status: str, color: str):
        if not self.winfo_exists() or run_id != self._run_id or tuple(self.input_paths) != run_key:
            return
        self._item_status[run_key[pos]] = (status, color)
        if status == "Extracting\u2026":
            progress = f"Extracting {pos + 1}/{len(run_key)}\u2026"
            self._set_batch_status(progress, TEXT_MUTED)
            self.btn_run.restyle(progress, "disabled")
            self._scroll_row_into_view(pos)
        if pos in self._batch_drawn:
            self._render_batch()

    def run_extraction(
        self,
        input_path: Path,
        output_root: Path,
        cleanup: bool,
        run_id: int | None = None,
        keep_audio: bool = False,
        main_only: bool = False,
    ):
        if run_id is None:
            run_id = self._run_id
        self.log_message("Starting extraction process...\n")
        try:
            [(_input, output_path)] = plan_outputs([input_path], output_root)
        except Exception as e:
            paths, note = None, failure_reason(e)
        else:
            paths, note = self._attempt(input_path, output_path, cleanup, keep_audio=keep_audio, main_only=main_only)
        if note:
            self.log_message(f"\nFinished with errors. {note}" if paths else f"\n{_outcome_status(paths, note)[0]}")
        self._post(self.show_result, paths, run_id, note)
        if threading.current_thread() is self._main_thread:
            self._drain_queue()

    def run_batch_extraction(
        self,
        run_key: tuple[Path, ...],
        output_root: Path,
        cleanup: bool,
        run_id: int | None = None,
        keep_audio: bool = False,
        main_only: bool = False,
    ):
        if run_id is None:
            run_id = self._run_id
        titles = self._titles
        outcomes: list[tuple[Path, list[Path] | None, str | None]] = []
        total = len(run_key)
        self.log_message(f"Starting batch extraction of {total} wallpapers...\n")
        try:
            for pos, (input_path, output_path) in enumerate(plan_outputs(list(run_key), output_root)):
                if self._cancel_event.is_set():
                    break
                self.log_message(f"[{pos + 1}/{total}] {titles[input_path]}")
                if is_extracted(
                    input_path, output_path, cleanup_non_images=cleanup, keep_audio=keep_audio, main_only=main_only
                ):
                    paths = note = None
                    self.log_message(f"Already extracted to {output_path}, skipped")
                else:
                    self._post(self._update_batch_progress, run_id, run_key, pos, "Extracting\u2026", TEXT_MUTED)
                    paths, note = self._attempt(
                        input_path, output_path, cleanup, keep_audio=keep_audio, main_only=main_only
                    )
                    if note and not paths:
                        self.log_message(_outcome_status(paths, note)[0])
                outcomes.append((input_path, paths, note))
                self._post(self._update_batch_progress, run_id, run_key, pos, *_outcome_status(paths, note))
                self.log_message("")
        except Exception as e:  # the outputs couldn't be planned: say so on every row and unlock the window
            outcomes += [(path, None, failure_reason(e)) for path in run_key[len(outcomes):]]

        extracted = [paths for _p, paths, _note in outcomes if paths]
        already = sum(1 for _p, paths, note in outcomes if paths is None and note is None)
        cancelled = len(outcomes) < total
        notes = [f"- {titles[path]}: {note}" for path, _paths, note in outcomes if note]
        prefix = "Stopped!" if cancelled else "Finished with errors." if notes else "Done!"
        self.log_message(
            f"{prefix} Extracted {len(extracted)} of {total} wallpaper(s) ({sum(map(len, extracted))} file(s)) "
            f"to {output_root}" + (f" ({already} already extracted, skipped)" if already else "")
        )
        if notes:  # last, so they are what the log shows when it opens
            self.log_message("\n".join(notes))
        self._post(self.show_batch_result, run_key, output_root, outcomes, run_id)
        if threading.current_thread() is self._main_thread:
            self._drain_queue()

    def show_result(self, paths: list[Path] | None, run_id: int | None = None, note: str | None = None):
        """Unlock the UI after a single-item run; paths and note are as _outcome_status() takes them."""
        if not self.winfo_exists():
            return
        if run_id is not None and run_id != self._run_id:
            return
        self.is_running = False
        self._set_running_ui(False)
        if self.input_path_var.get().strip() != self.extracting:
            self.show_input()  # another wallpaper was picked meanwhile: this result isn't about it
            return
        self._has_result = True
        self.btn_details.pack(side="left")
        text, color = _outcome_status(paths, note if paths or note else "see the log")
        self._set_single_status(f"{'Saved ' if paths else ''}{text}", color, alone=color != ACCENT_COLOR)
        self._run_completed = bool(paths)
        if note or not paths:
            self.toggle_log(True)
        self._offer_folder(
            Path(os.path.commonpath([p.parent for p in paths])) if paths else None,
            wallpaper_image=pick_wallpaper_image(paths) if paths else None,
        )

    def apply_desktop_wallpaper(self):
        if not self.main_image_path:
            return
        try:
            set_desktop_wallpaper(self.main_image_path)
        except (OSError, ValueError) as e:
            messagebox.showerror("Error", f"Could not set desktop wallpaper:\n{e}")
            return
        self.btn_set_wallpaper.restyle("Wallpaper set", "accent")
        self._append_log(f"Desktop wallpaper set to: {self.main_image_path}")

    def _offer_folder(self, folder: Path | None, wallpaper_image: Path | None = None):
        """Make opening folder the next step, or extracting again if there is none."""
        self.result_dir = folder
        self.main_image_path = wallpaper_image
        self.btn_set_wallpaper.pack_forget()
        self.btn_run.restyle(
            f"Extract {len(self.input_paths)}" if len(self.input_paths) >= 2 else "Extract",
            "secondary" if folder else "primary",
        )
        if folder:
            self.btn_open.pack(side="right", padx=(px(8), 0), before=self.btn_run)
            if wallpaper_image:
                self.btn_set_wallpaper.restyle("Set wallpaper", "secondary")
                self.btn_set_wallpaper.pack(side="right", padx=(px(8), 0), before=self.btn_run)

    def show_batch_result(
        self,
        run_key: tuple[Path, ...],
        output_root: Path,
        outcomes: list[tuple[Path, list[Path] | None, str | None]],
        run_id: int | None = None,
    ):
        """Unlock the UI after a batch run and display the overall + per-item result.

        outcomes holds (path, paths, note) as _outcome_status() takes them, for the wallpapers reached before a Stop.
        """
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
        self._has_result = True
        self._item_status = dict.fromkeys(run_key, ("Cancelled", TEXT_MUTED))
        self._item_status.update((path, _outcome_status(paths, note)) for path, paths, note in outcomes)
        self._batch_result = output_root, outcomes
        self._show_outcomes()
        if not self._run_completed:
            self.toggle_log(True)

    def _show_outcomes(self):
        """Sum up the last batch for the wallpapers still in the queue, and offer the next step."""
        output_root, outcomes = self._batch_result
        total = len(self.input_paths)
        results = [(paths, note) for _path, paths, note in outcomes]
        extracted = sum(1 for paths, _note in results if paths)
        already = results.count((None, None))
        partial = sum(1 for paths, note in results if paths and note)
        failed = sum(1 for paths, note in results if paths is None and note)
        empty = sum(1 for paths, _note in results if paths is not None and not paths)
        self._run_completed = extracted + already == total and not partial
        self.btn_details.pack(side="left")
        self._offer_folder(output_root if extracted or already else None)
        self._render_batch()

        if total == 1:  # the others were removed from the queue
            text, color = self._item_status[self.input_paths[0]]
            self._set_single_status(text, color, alone=True)
        elif self._run_completed:
            parts = [f"Saved {_count(sum(len(paths or ()) for paths, _note in results), 'file')}"] if extracted else []
            if already:
                parts.append(f"{already} already extracted" if extracted else "All already extracted")
            self._set_batch_status(", ".join(parts), ACCENT_COLOR)
        else:
            parts = [f"{extracted}/{total} extracted"] if extracted else []
            parts += [f"{n} {label}" for n, label in (
                # What is already there comes right after: cut off, the rest would look lost
                (already, "already extracted"), (failed, "failed"), (partial, "with problems"), (empty, "empty"),
                (total - len(outcomes), "stopped"),
            ) if n]
            self._set_batch_status(
                ", ".join(parts), ERROR_COLOR if failed and not extracted and not already else WARNING_COLOR
            )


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
