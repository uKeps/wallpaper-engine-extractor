"""Dialog for browsing Wallpaper Engine wallpapers installed via Steam Workshop."""

import os
import queue
import threading
import tkinter as tk
from pathlib import Path
from tkinter import ttk

from wallpaper_engine_extractor.steam_finder import find_installed_wallpapers
from wallpaper_engine_extractor.theme import (
    BG_COLOR, BORDER_COLOR, PRIMARY_COLOR, PRIMARY_TEXT, STRONG_BORDER, SURFACE_COLOR,
    TEXT_COLOR, TEXT_MUTED, ModernButton, font, px, rounded, style_title_bar,
)

try:
    from PIL import Image, ImageOps, ImageTk
    HAS_PILLOW = True
except ImportError:
    HAS_PILLOW = False

THUMB_SIZE = (96, 54)


def _path_key(path: Path) -> str:
    try:
        resolved = str(path.resolve())
    except OSError:
        resolved = str(path)
    return resolved.casefold() if os.name == "nt" else resolved


def _load_thumbnail(wp, size=THUMB_SIZE):
    """Decode a preview off the UI thread; the Tk image is made later, on the main thread."""
    if not HAS_PILLOW or wp.preview_path is None:
        return None
    try:
        with Image.open(wp.preview_path) as image:
            return ImageOps.fit(image.convert("RGB"), size)
    except Exception:
        return None


def _draw_canvas_checkbox(canvas: tk.Canvas, checked: bool, bg: str):
    """Pillow-free checkbox drawn on a Tk Canvas (avoids unreliable Unicode glyphs on Windows)."""
    canvas.delete("all")
    canvas.configure(bg=bg)
    s = int(canvas["width"])
    pad = max(1, px(1))
    if checked:
        canvas.create_rectangle(pad, pad, s - pad - 1, s - pad - 1, fill=PRIMARY_COLOR, outline=PRIMARY_COLOR)
        canvas.create_line(
            round(0.24 * s), round(0.52 * s), round(0.43 * s), round(0.70 * s), round(0.76 * s), round(0.30 * s),
            fill=PRIMARY_TEXT, width=max(2, round(s * 0.13)), joinstyle="round", capstyle="round",
        )
    else:
        canvas.create_rectangle(pad, pad, s - pad - 1, s - pad - 1, fill=bg, outline=STRONG_BORDER)


class WallpaperBrowserDialog(tk.Toplevel):
    """Modal dialog listing installed Steam Workshop wallpapers with multi-select and preview thumbnails."""

    def __init__(self, master, initial_paths: list[Path] | set[Path] | None = None):
        super().__init__(master)
        self.title("Find in Steam")
        sw, sh = master.winfo_screenwidth(), master.winfo_screenheight()
        w = min(px(620), max(px(480), sw - px(40)))
        h = min(px(560), max(px(360), sh - px(80)))
        rx, ry = master.winfo_rootx(), master.winfo_rooty()
        offset = px(40)
        # Clamp only on the primary screen so multi-monitor setups aren't snapped away from `master`
        x = max(0, min(rx + offset, max(0, sw - w))) if 0 <= rx < sw else rx + offset
        y = max(0, min(ry + offset, max(0, sh - h - px(60)))) if 0 <= ry < sh else ry + offset
        self.geometry(f"{w}x{h}+{x}+{y}")
        self.minsize(min(px(480), w), min(px(360), h))
        self.configure(bg=BG_COLOR)
        self.transient(master)
        self.grab_set()
        self.focus_set()
        style_title_bar(self)

        self.selected = None  # first WallpaperInfo picked (backward compatibility)
        self.selected_items = []  # all WallpaperInfo items picked, in list order
        self.confirmed = False
        self._initial_keys = {_path_key(Path(p)) for p in (initial_paths or ())}
        # (frame, wallpaper, PhotoImage, repaint_widgets, check_widget, title_label)
        self._rows = []
        self._visible = []  # indices in self._rows currently shown by the filter
        self._selected = set()  # indices in self._rows currently checked
        self._last_clicked = None  # row index for Shift+Click range selection
        self._cancelled = threading.Event()
        self._ui_queue: queue.SimpleQueue = queue.SimpleQueue()
        self._scan_done = False
        self._check_images = (
            rounded(px(16), px(16), px(4), BG_COLOR, STRONG_BORDER),
            rounded(px(16), px(16), px(4), PRIMARY_COLOR, check=PRIMARY_TEXT),
        )

        self._build_widgets()
        self.protocol("WM_DELETE_WINDOW", self.destroy)
        self.bind("<Escape>", self._on_escape)
        self.bind("<Return>", self._on_return)
        self.after(30, self._poll_queue)
        threading.Thread(target=self._scan_worker, daemon=True).start()

    def destroy(self):
        self._cancelled.set()
        super().destroy()

    def _on_escape(self, _event=None):
        if self.search_var.get():
            self.search_var.set("")
            return "break"
        self.destroy()
        return "break"

    def _on_return(self, _event=None):
        # Never submit hidden selections when pressing Enter inside the search field
        if self.focus_get() is self.search_entry:
            return "break"
        if self._can_confirm():
            self._confirm_selection()
        return "break"

    def _can_confirm(self) -> bool:
        return bool(self._selected) or bool(self._initial_keys)

    def _build_widgets(self):
        main = tk.Frame(self, bg=BG_COLOR, padx=px(28), pady=px(24))
        main.pack(fill="both", expand=True)

        tk.Label(main, text="Find in Steam", font=font(14, "semibold"), bg=BG_COLOR, fg=TEXT_COLOR).pack(anchor="w")
        self.status_label = tk.Label(
            main, text="Wallpapers you are subscribed to on the Steam Workshop.",
            font=font(10), bg=BG_COLOR, fg=TEXT_MUTED
        )
        self.status_label.pack(anchor="w", pady=(px(2), px(4) if not HAS_PILLOW else px(16)))
        if not HAS_PILLOW:
            tk.Label(
                main, text="Install Pillow to see preview thumbnails.", font=font(9), bg=BG_COLOR, fg=TEXT_MUTED
            ).pack(anchor="w", pady=(0, px(12)))

        # Packed before the list so it keeps its space when the window shrinks
        footer = tk.Frame(main, bg=BG_COLOR)
        footer.pack(side="bottom", fill="x", pady=(px(16), 0))
        self.btn_select_all = ModernButton(footer, "Select all", self._toggle_select_all, "ghost", size=9, padx=8, pady=5)
        self.btn_clear = ModernButton(footer, "Clear", self._clear_selection, "ghost", size=9, padx=8, pady=5)
        self.btn_select = ModernButton(footer, "Select", self._confirm_selection, "disabled")
        self.btn_select.pack(side="right")
        ModernButton(footer, "Cancel", self.destroy, "secondary").pack(side="right", padx=(0, px(8)))

        # Search box: shown once there is something to search
        self.search_box = tk.Frame(
            main, bg=BG_COLOR, padx=px(12), pady=px(7), highlightthickness=1, highlightbackground=STRONG_BORDER,
            highlightcolor=TEXT_MUTED
        )
        tk.Label(self.search_box, text="Search", font=font(10), bg=BG_COLOR, fg=TEXT_MUTED).pack(side="left")
        self.search_var = tk.StringVar()
        self.search_var.trace_add("write", lambda *_: self._apply_filter())
        self.search_entry = tk.Entry(
            self.search_box, textvariable=self.search_var, font=font(10), bg=BG_COLOR, fg=TEXT_COLOR,
            insertbackground=TEXT_COLOR, relief="flat", bd=0, highlightthickness=0
        )
        self.search_entry.pack(side="left", fill="x", expand=True, padx=(px(10), 0))
        self.search_entry.bind("<Return>", lambda e: "break")

        self.list_frame = tk.Frame(main, bg=BG_COLOR)
        self.list_frame.pack(fill="both", expand=True)
        self.canvas = canvas = tk.Canvas(self.list_frame, bg=BG_COLOR, highlightthickness=0)

        # A slim scrollbar: just the thumb, no arrows
        style = ttk.Style(self)
        style.layout("Slim.Vertical.TScrollbar", [("Vertical.Scrollbar.trough", {
            "sticky": "ns", "children": [("Vertical.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})]
        })])
        style.configure(
            "Slim.Vertical.TScrollbar", troughcolor=BG_COLOR, background=STRONG_BORDER, bordercolor=BG_COLOR,
            lightcolor=STRONG_BORDER, darkcolor=STRONG_BORDER, gripcount=0, arrowsize=px(8)
        )
        style.map("Slim.Vertical.TScrollbar", background=[("active", TEXT_MUTED)])
        scrollbar = ttk.Scrollbar(
            self.list_frame, orient="vertical", command=canvas.yview, style="Slim.Vertical.TScrollbar"
        )

        self.items_frame = tk.Frame(canvas, bg=BG_COLOR)
        window = canvas.create_window((0, 0), window=self.items_frame, anchor="nw")
        self.items_frame.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))

        def on_canvas_resize(e):
            canvas.itemconfigure(window, width=e.width)
            wrap = max(px(140), e.width - px(166))
            for entry in self._rows:
                entry[5].configure(wraplength=wrap)

        canvas.bind("<Configure>", on_canvas_resize)
        canvas.pack(side="left", fill="both", expand=True)

        def on_scroll(first, last):
            scrollbar.set(first, last)
            if float(first) <= 0 and float(last) >= 1:
                scrollbar.pack_forget()  # everything fits
            else:
                scrollbar.pack(side="right", fill="y", padx=(px(8), 0))
        canvas.configure(yscrollcommand=on_scroll)

        # Windows and macOS report the wheel as <MouseWheel>, X11 as buttons 4 and 5
        def scroll(units):
            if canvas.yview() != (0.0, 1.0):
                canvas.yview_scroll(units, "units")
        self.bind("<MouseWheel>", lambda e: scroll(int(-e.delta / 120) or (-1 if e.delta > 0 else 1)))
        self.bind("<Button-4>", lambda e: scroll(-1))
        self.bind("<Button-5>", lambda e: scroll(1))

        # Centered message for the scanning, empty and no-match states
        self.message = tk.Frame(self.items_frame, bg=BG_COLOR)
        self.message_title = tk.Label(self.message, font=font(11, "semibold"), bg=BG_COLOR, fg=TEXT_COLOR)
        self.message_title.pack()
        self.message_detail = tk.Label(
            self.message, font=font(10), bg=BG_COLOR, fg=TEXT_MUTED, wraplength=px(380), justify="center"
        )
        self.message_detail.pack(pady=(px(4), 0))
        self._show_message("Scanning Steam libraries...")

    def _show_message(self, title, detail=""):
        if not self.winfo_exists():
            return
        self.message_title.configure(text=title)
        self.message_detail.configure(text=detail)
        self.message.pack(pady=(px(70), 0))

    def _poll_queue(self):
        if not self.winfo_exists():
            return
        while True:
            try:
                callback, args = self._ui_queue.get_nowait()
            except queue.Empty:
                break
            callback(*args)
        if not self._scan_done and self.winfo_exists():
            self.after(30, self._poll_queue)

    def _scan_worker(self):
        try:
            wallpapers = sorted(
                find_installed_wallpapers(), key=lambda w: (w.asset_path is None, w.title.casefold())
            )
            size = (px(THUMB_SIZE[0]), px(THUMB_SIZE[1]))
            thumbnails = []
            for wp in wallpapers:
                if self._cancelled.is_set():
                    return
                thumbnails.append(_load_thumbnail(wp, size))
        except Exception as e:
            if not self._cancelled.is_set():
                self._ui_queue.put((self._show_message, ("Couldn't scan Steam libraries", str(e))))
        else:
            if not self._cancelled.is_set():
                self._ui_queue.put((self._populate, (wallpapers, thumbnails)))
        finally:
            self._scan_done = True

    def _populate(self, wallpapers, thumbnails):
        if not self.winfo_exists():
            return
        if not wallpapers:
            self._show_message(
                "No wallpapers found",
                "Subscribe to a wallpaper on the Steam Workshop and let Wallpaper Engine download it, "
                "then try again. You can still pick scene.pkg or video files with Browse files."
            )
            return

        self.message.pack_forget()
        for wp, thumbnail in zip(wallpapers, thumbnails):
            idx = len(self._rows)
            self._add_row(idx, wp, thumbnail)
            if wp.asset_path and _path_key(wp.asset_path) in self._initial_keys:
                self._selected.add(idx)
                self._paint(idx, hover=False)
        if self._selected:
            self._last_clicked = max(self._selected)
        self._visible = list(range(len(self._rows)))
        self._sync_selection_ui()
        self.search_box.pack(fill="x", pady=(0, px(12)), before=self.list_frame)
        self.search_entry.focus_set()

    def _add_row(self, idx, wp, thumbnail):
        extractable = wp.asset_path is not None

        row = tk.Frame(
            self.items_frame, bg=BG_COLOR, padx=px(8), pady=px(8), highlightthickness=1, highlightbackground=BG_COLOR
        )
        row.pack(fill="x", pady=(0, px(2)))

        check_box = tk.Frame(row, width=px(24), height=px(24), bg=BG_COLOR)
        check_box.pack_propagate(False)
        check_box.pack(side="left", padx=(0, px(8)))
        check_widget = None
        if extractable:
            if self._check_images[0]:
                check_widget = tk.Label(check_box, image=self._check_images[0], bg=BG_COLOR, bd=0)
            else:
                check_widget = tk.Canvas(
                    check_box, width=px(16), height=px(16), bg=BG_COLOR, highlightthickness=0, bd=0
                )
                _draw_canvas_checkbox(check_widget, False, BG_COLOR)
            check_widget.pack(expand=True)

        thumb_box = tk.Frame(row, width=px(THUMB_SIZE[0]), height=px(THUMB_SIZE[1]), bg=BORDER_COLOR)
        thumb_box.pack_propagate(False)
        thumb_box.pack(side="left")
        photo = ImageTk.PhotoImage(thumbnail) if thumbnail else None
        thumb = tk.Label(
            thumb_box, image=photo, text="" if photo else "No preview",
            font=font(8), bg=BORDER_COLOR, fg=TEXT_MUTED, bd=0
        )
        thumb.pack(fill="both", expand=True)

        info = tk.Frame(row, bg=BG_COLOR)
        info.pack(side="left", fill="x", expand=True, padx=(px(14), 0))
        title = tk.Label(
            info, text=wp.title, font=font(10, "semibold"), bg=BG_COLOR,
            fg=TEXT_COLOR if extractable else TEXT_MUTED, anchor="w", justify="left", wraplength=px(320)
        )
        title.pack(anchor="w")

        if extractable:
            detail = f"{wp.wp_type.capitalize()} \u00b7 {wp.workshop_id}"
        elif wp.wp_type in ("web", "application"):
            detail = f"{wp.wp_type.capitalize()} wallpaper, nothing to extract"
        else:
            detail = "No image or video file found"
        subtitle = tk.Label(info, text=detail, font=font(9), bg=BG_COLOR, fg=TEXT_MUTED, anchor="w")
        subtitle.pack(anchor="w", pady=(px(2), 0))

        repaint_widgets = (row, check_box, info, title, subtitle) + ((check_widget,) if check_widget else ())
        entry = (row, wp, photo, repaint_widgets, check_widget, title)
        self._rows.append(entry)
        if not extractable:
            return
        all_widgets = (row, check_box, check_widget, thumb, info, title, subtitle)
        for widget in all_widgets:
            widget.configure(cursor="hand2")
            widget.bind("<Enter>", lambda e, i=idx: self._paint(i, hover=True))
            widget.bind("<Leave>", lambda e, i=idx: self._paint(i, hover=False))
            widget.bind("<Button-1>", lambda e, i=idx: self._on_row_click(i, e))
        # Double-click quick-picks only on the content area, never on the checkbox itself
        for widget in (row, thumb, info, title, subtitle):
            widget.bind("<Double-Button-1>", lambda e, i=idx: self._on_row_double_click(i))

    def _paint(self, idx, hover):
        entry = self._rows[idx]
        selected = idx in self._selected
        bg = SURFACE_COLOR if hover or selected else BG_COLOR
        for widget in entry[3]:
            widget.configure(bg=bg)
        border = (TEXT_MUTED if hover else STRONG_BORDER) if selected else bg
        entry[0].configure(highlightbackground=border)
        check_widget = entry[4]
        if check_widget is not None:
            if self._check_images[0]:
                check_widget.configure(image=self._check_images[1 if selected else 0])
            else:
                _draw_canvas_checkbox(check_widget, selected, bg)

    def _on_row_click(self, idx, event=None):
        shift = bool(event is not None and (event.state & 0x0001))
        if shift and self._last_clicked is not None and self._last_clicked in self._visible and idx in self._visible:
            a, b = self._visible.index(self._last_clicked), self._visible.index(idx)
            lo, hi = (a, b) if a <= b else (b, a)
            for pos in range(lo, hi + 1):
                row_idx = self._visible[pos]
                if self._rows[row_idx][1].asset_path is not None:
                    self._selected.add(row_idx)
                    self._paint(row_idx, hover=(row_idx == idx))
        else:
            if idx in self._selected:
                self._selected.remove(idx)
            else:
                self._selected.add(idx)
            self._paint(idx, hover=True)
        self._last_clicked = idx
        self._sync_selection_ui()

    def _on_row_double_click(self, idx):
        # Quick-pick shortcut only when nothing else is selected; never hijack multi-select
        other_selected = self._selected - {idx}
        if other_selected:
            return
        self._selected = {idx}
        self._confirm_selection()

    def _visible_extractable(self) -> list[int]:
        return [i for i in self._visible if self._rows[i][1].asset_path is not None]

    def _toggle_select_all(self):
        targets = self._visible_extractable()
        if not targets:
            return
        if all(i in self._selected for i in targets):
            for i in targets:
                self._selected.discard(i)
                self._paint(i, hover=False)
        else:
            for i in targets:
                self._selected.add(i)
                self._paint(i, hover=False)
        self._sync_selection_ui()

    def _clear_selection(self):
        previous = list(self._selected)
        self._selected.clear()
        for i in previous:
            self._paint(i, hover=False)
        self._sync_selection_ui()

    def _sync_selection_ui(self):
        total = len(self._rows)
        extractable = sum(e[1].asset_path is not None for e in self._rows)
        count = len(self._selected)
        filtering = bool(self.search_var.get().strip())
        visible_set = set(self._visible)
        hidden_selected = sum(1 for i in self._selected if i not in visible_set)

        if count == 0:
            if filtering:
                self.status_label.configure(text=f"{len(self._visible)} of {total} shown \u00b7 Click or Shift+Click to select")
            else:
                self.status_label.configure(
                    text=f"{total} installed, {extractable} can be extracted. Click or Shift+Click to select."
                )
            if self._initial_keys:
                self.btn_select.restyle("Clear queue", "primary")
            else:
                self.btn_select.restyle("Select", "disabled")
        else:
            prefix = f"{len(self._visible)} of {total} shown" if filtering else f"{total} installed"
            hidden_part = f" ({hidden_selected} hidden)" if hidden_selected else ""
            self.status_label.configure(text=f"{prefix} \u00b7 {count} selected{hidden_part}")
            self.btn_select.restyle("Select" if count == 1 else f"Select {count}", "primary")

        visible_ext = self._visible_extractable()
        all_checked = bool(visible_ext) and all(i in self._selected for i in visible_ext)
        show_clear = count > 0 and (filtering or not all_checked)

        # Pack in canonical left-to-right order so toggling search never swaps buttons
        self.btn_select_all.pack_forget()
        self.btn_clear.pack_forget()
        if visible_ext:
            if filtering:
                label = "Deselect shown" if all_checked else "Select shown"
            else:
                label = "Deselect all" if all_checked else "Select all"
            self.btn_select_all.restyle(label, "ghost")
            self.btn_select_all.pack(side="left")
        if show_clear:
            clear_label = "Clear all" if hidden_selected else "Clear"
            self.btn_clear.restyle(clear_label, "ghost")
            self.btn_clear.pack(side="left", padx=(px(4), 0) if visible_ext else 0)

    def _apply_filter(self):
        query = self.search_var.get().strip().casefold()
        self._visible = [
            i for i, e in enumerate(self._rows)
            if query in f"{e[1].title} {e[1].workshop_id}".casefold()
        ]
        for entry in self._rows:
            entry[0].pack_forget()
        for i in self._visible:
            self._rows[i][0].pack(fill="x", pady=(0, px(2)))

        if self._visible:
            self.message.pack_forget()
        else:
            self._show_message("No matches", f'Nothing installed matches "{query}".')
        self._sync_selection_ui()
        self.canvas.yview_moveto(0)

    def _confirm_selection(self):
        if not self._can_confirm():
            return
        self.selected_items = [self._rows[i][1] for i in sorted(self._selected)]
        self.selected = self.selected_items[0] if self.selected_items else None
        self.confirmed = True
        self.destroy()
