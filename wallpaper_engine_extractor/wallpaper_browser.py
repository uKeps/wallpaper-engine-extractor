"""Dialog for browsing Wallpaper Engine wallpapers installed via Steam Workshop."""

import os
import queue
import threading
import tkinter as tk
from pathlib import Path
from tkinter import font as tkfont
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
MAX_PREVIEW_PIXELS = 50_000_000  # larger previews are not worth the memory to decode
MAX_CACHED_THUMBNAILS = 200
MAX_TEXT_CHARS = 500  # titles come from untrusted project.json files; no row is this wide
KNOWN_TYPES = ("Scene", "Video", "Web", "Application")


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
            if image.width * image.height > MAX_PREVIEW_PIXELS:
                return None
            image.draft("RGB", (size[0] * 2, size[1] * 2))  # JPEGs decode much faster when reduced
            return ImageOps.fit(image.convert("RGB"), size)
    except Exception:
        return None


def _type_label(wp) -> str:
    """The type filter a wallpaper belongs to; any type we don't know is "Other"."""
    label = wp.wp_type.capitalize()
    return label if label in KNOWN_TYPES else "Other"


def _fit_text(text: str, text_font: tkfont.Font, width: int) -> str:
    """One line of text that fits in width pixels, cut with an ellipsis when needed."""
    line = " ".join(text[:MAX_TEXT_CHARS].split())
    if len(text) <= MAX_TEXT_CHARS and text_font.measure(line) <= width:
        return line
    lo, hi = 0, len(line)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if text_font.measure(line[:mid] + "\u2026") <= width:
            lo = mid
        else:
            hi = mid - 1
    return line[:lo].rstrip() + "\u2026"


def _browser_worker(requests: queue.SimpleQueue, results: queue.SimpleQueue, cancelled: threading.Event, size):
    """Scan Steam, then decode the previews the list asks for.

    A module function on purpose: a thread holding the dialog would keep it (and its images) alive.
    Each request is a list of (row index, wallpaper) that replaces the one before, so rows that
    scrolled away are never decoded; None stops the thread.
    """
    try:
        wallpapers = sorted(find_installed_wallpapers(), key=lambda w: (w.asset_path is None, w.title.casefold()))
    except Exception as e:
        results.put(("error", str(e) or type(e).__name__))
        return
    results.put(("wallpapers", wallpapers))
    del wallpapers
    pending = []
    while True:
        if not pending:
            pending = requests.get()
        while True:
            if pending is None or cancelled.is_set():
                return
            try:
                pending = requests.get_nowait()
            except queue.Empty:
                break
        if pending:
            idx, wp = pending.pop(0)
            results.put(("thumbnail", idx, _load_thumbnail(wp, size)))


def _draw_canvas_checkbox(canvas: tk.Canvas, x: int, y: int, s: int, checked: bool, bg: str, tags: str):
    """Pillow-free checkbox drawn on a Tk Canvas (avoids unreliable Unicode glyphs on Windows)."""
    pad = max(1, px(1))
    fill, outline = (PRIMARY_COLOR, PRIMARY_COLOR) if checked else (bg, STRONG_BORDER)
    canvas.create_rectangle(
        x + pad, y + pad, x + s - pad - 1, y + s - pad - 1, fill=fill, outline=outline, tags=tags
    )
    if checked:
        points = ((0.24, 0.52), (0.43, 0.70), (0.76, 0.30))
        canvas.create_line(
            [(x + round(a * s), y + round(b * s)) for a, b in points],
            fill=PRIMARY_TEXT, width=max(2, round(s * 0.13)), joinstyle="round", capstyle="round", tags=tags,
        )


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
        self._clear_label = None  # confirm button text when unchecking everything changes the queue
        self._rows = []  # (casefolded search text, wallpaper)
        self._visible = []  # indices in self._rows currently shown by the filter
        self._selected = set()  # indices in self._rows currently checked
        self._last_clicked = None  # row index for Shift+Click range selection
        self._type = None  # active type filter, None for all
        self._type_buttons = {}
        self._sort_by = "name"  # "name" (A-Z) or "recent" (newest mtime first)
        self._cursor = 0  # keyboard position in self._visible
        self._pointer_y = None  # mouse position over the list, None when it is elsewhere
        self._photos = {}  # row index -> PhotoImage, or None if it can't be shown; oldest first
        self._asked = set()  # rows in the last thumbnail request
        self._cancelled = threading.Event()
        self._requests: queue.SimpleQueue = queue.SimpleQueue()
        self._results: queue.SimpleQueue = queue.SimpleQueue()
        self._check_images = (
            rounded(px(16), px(16), px(4), BG_COLOR, STRONG_BORDER),
            rounded(px(16), px(16), px(4), PRIMARY_COLOR, check=PRIMARY_TEXT),
        )

        self._build_widgets()
        self.protocol("WM_DELETE_WINDOW", self.destroy)
        self.bind("<Escape>", self._on_escape)
        self.bind("<Return>", self._on_return)
        self._poll_id = self.after(30, self._poll_queue)
        threading.Thread(
            target=_browser_worker,
            args=(self._requests, self._results, self._cancelled, (px(THUMB_SIZE[0]), px(THUMB_SIZE[1]))),
            daemon=True,
        ).start()

    def destroy(self):
        self._cancelled.set()
        self._requests.put(None)  # wakes the worker so it can end
        self.after_cancel(self._poll_id)
        for mode, name in self.search_var.trace_info():
            self.search_var.trace_remove(mode, name)  # Tcl would keep the dialog alive through the trace
        buttons = self.type_bar.winfo_children() + self.btn_select.master.winfo_children() + [self.btn_sort]
        super().destroy()
        # Free everything whose finalizer calls Tcl now, on this thread. Left to the garbage collector it
        # can run on the next worker thread, which crashes the process on Tcl 9.
        for button in buttons:
            button._image = None
        self._photos.clear()
        self._check_images = self.search_var = self._title_font = self._detail_font = None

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
        return bool(self._selected or self._clear_label)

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
        self.btn_sort = ModernButton(
            self.search_box, "Sort: A\u2013Z", self._toggle_sort, "ghost", size=9, padx=8, pady=2
        )
        self.btn_sort.pack(side="right", padx=(px(8), 0))
        self.search_entry.pack(side="left", fill="x", expand=True, padx=(px(10), 0))
        self.search_entry.bind("<Return>", lambda e: "break")
        self.search_entry.bind("<Down>", self._focus_list)

        # One button per wallpaper type, filled and shown once there is more than one type
        self.type_bar = tk.Frame(main, bg=BG_COLOR)

        self.list_frame = tk.Frame(main, bg=BG_COLOR)
        self.list_frame.pack(fill="both", expand=True)
        # Rows are drawn on the canvas, and only the ones in view: a widget per row exhausts X11 memory
        # and Windows' 32,767 px window limit in large libraries. The size here is only a minimum.
        self.canvas = canvas = tk.Canvas(
            self.list_frame, width=px(300), height=px(200), bg=BG_COLOR, highlightthickness=0, takefocus=1
        )
        footer.lift()  # Tab follows the stacking order: search, types, list, footer
        self._title_font = tkfont.Font(self, font=font(10, "semibold"))
        self._detail_font = tkfont.Font(self, font=font(9))
        self._title_height = self._title_font.metrics("linespace") + px(6)
        self._text_height = self._title_height + self._detail_font.metrics("linespace")
        self._row_height = max(px(THUMB_SIZE[1]), self._text_height) + 2 * px(8) + 2
        self._row_pitch = self._row_height + px(2)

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
            self.list_frame, orient="vertical", command=self._scroll, style="Slim.Vertical.TScrollbar", takefocus=0
        )

        canvas.bind("<Configure>", lambda e: self._render())
        canvas.bind("<Motion>", lambda e: self._on_pointer(e.y))
        canvas.bind("<Leave>", lambda e: self._on_pointer(None))
        canvas.bind("<Button-1>", self._on_canvas_click)
        canvas.bind("<Double-Button-1>", self._on_canvas_double_click)
        canvas.bind("<FocusIn>", lambda e: self._render())
        canvas.bind("<FocusOut>", lambda e: self._render())
        for key in ("Up", "Down", "Prior", "Next", "Home", "End"):
            canvas.bind(f"<{key}>", self._on_move_key)
        canvas.bind("<space>", self._on_space)
        canvas.pack(side="left", fill="both", expand=True)

        def on_scroll(first, last):
            scrollbar.set(first, last)
            if float(first) <= 0 and float(last) >= 1:
                scrollbar.pack_forget()  # everything fits
            else:
                scrollbar.pack(side="right", fill="y", padx=(px(8), 0))
        canvas.configure(yscrollcommand=on_scroll)

        # Windows and macOS report the wheel as <MouseWheel>, X11 as buttons 4 and 5
        self.bind("<MouseWheel>", lambda e: self._scroll(
            "scroll", int(-e.delta / 120) or (-1 if e.delta > 0 else 1), "units"))
        self.bind("<Button-4>", lambda e: self._scroll("scroll", -1, "units"))
        self.bind("<Button-5>", lambda e: self._scroll("scroll", 1, "units"))

        # Centered message for the scanning, empty and no-match states
        self.message = tk.Frame(canvas, bg=BG_COLOR)
        self.message_title = tk.Label(self.message, font=font(11, "semibold"), bg=BG_COLOR, fg=TEXT_COLOR)
        self.message_title.pack()
        self.message_detail = tk.Label(
            self.message, font=font(10), bg=BG_COLOR, fg=TEXT_MUTED, wraplength=px(380), justify="center"
        )
        self.message_detail.pack(pady=(px(4), 0))
        self._show_message("Scanning Steam libraries...")

    def _show_message(self, title, detail=""):
        self.message_title.configure(text=title)
        self.message_detail.configure(text=detail)
        self.message.place(relx=0.5, y=px(70), anchor="n")

    def _poll_queue(self):
        got_thumbnail = False
        while True:
            try:
                kind, *data = self._results.get_nowait()
            except queue.Empty:
                break
            if kind == "thumbnail":
                self._store_thumbnail(*data)
                got_thumbnail = True
            elif kind == "wallpapers":
                self._populate(*data)
            else:
                self._show_message("Couldn't scan Steam libraries", *data)
        if got_thumbnail:
            self._render()
        self._poll_id = self.after(30, self._poll_queue)

    def _store_thumbnail(self, idx, image):
        self._photos.pop(idx, None)
        self._photos[idx] = ImageTk.PhotoImage(image) if image else None
        while len(self._photos) > MAX_CACHED_THUMBNAILS:
            del self._photos[next(iter(self._photos))]

    def _populate(self, wallpapers):
        if not wallpapers:
            self._show_message(
                "No wallpapers found",
                "Subscribe to a wallpaper on the Steam Workshop and let Wallpaper Engine download it, "
                "then try again. You can still pick scene.pkg or video files with Browse files."
            )
            return

        self._rows = [(f"{wp.title} {wp.workshop_id}".casefold(), wp) for wp in wallpapers]
        if self._initial_keys:
            keys = {i: _path_key(wp.asset_path) for i, wp in enumerate(wallpapers) if wp.asset_path}
            self._selected = {i for i, key in keys.items() if key in self._initial_keys}
            if self._selected:
                self._last_clicked = max(self._selected)
                # The queue may also hold files from outside Steam, which this dialog never touches
                all_listed = self._initial_keys <= set(keys.values())
                self._clear_label = "Clear queue" if all_listed else "Remove from queue"

        present = {_type_label(wp) for wp in wallpapers}
        if len(present) > 1:
            for label in ("All", *KNOWN_TYPES, "Other"):
                if label == "All" or label in present:
                    value = None if label == "All" else label
                    button = ModernButton(
                        self.type_bar, label, lambda v=value: self._set_type(v),
                        "ghost" if value else "secondary", size=9, padx=8, pady=5,
                    )
                    button.pack(side="left", padx=(0, px(4)))
                    self._type_buttons[value] = button
            self.type_bar.pack(fill="x", pady=(0, px(12)), before=self.list_frame)
        self.search_box.pack(
            fill="x", pady=(0, px(12)), before=self.type_bar if self._type_buttons else self.list_frame
        )
        self._apply_filter()
        self.search_entry.focus_set()

    # --- Drawing and scrolling ---

    def _view_height(self) -> int:
        # A hidden window reports a height of 1
        return max(self.canvas.winfo_height(), self.canvas.winfo_reqheight())

    def _scroll(self, *args):
        """Every scroll goes through here: moves the view like canvas.yview, then draws what it shows."""
        if self.canvas.yview() != (0.0, 1.0):
            self.canvas.yview(*args)
            self._render()

    def _on_pointer(self, y):
        before = self._position_at(self._pointer_y)
        self._pointer_y = y
        if self._position_at(y) != before:
            self._render()

    def _position_at(self, y) -> int | None:
        """The position in self._visible drawn at window coordinate y."""
        if y is None:
            return None
        pos = int(self.canvas.canvasy(y) // self._row_pitch)
        return pos if 0 <= pos < len(self._visible) else None

    def _is_extractable(self, idx) -> bool:
        return self._rows[idx][1].asset_path is not None

    def _render(self):
        """Redraw the rows in view, plus one above and one below, and ask for their thumbnails."""
        canvas = self.canvas
        canvas.delete("row")
        top = canvas.canvasy(0)
        first = max(0, int(top // self._row_pitch) - 1)
        last = min(len(self._visible), int((top + self._view_height()) // self._row_pitch) + 2)
        width = max(canvas.winfo_width(), canvas.winfo_reqwidth())
        hover = self._position_at(self._pointer_y)
        cursor = self._cursor if self.focus_get() is canvas else None
        for pos in range(first, last):
            self._draw_row(pos, width, pos == hover, pos == cursor)
        clickable = hover is not None and self._is_extractable(self._visible[hover])
        canvas.configure(cursor="hand2" if clickable else "")

        if HAS_PILLOW:
            missing = [
                (i, self._rows[i][1]) for i in self._visible[first:last]
                if i not in self._photos and self._rows[i][1].preview_path is not None
            ]
            wanted = {i for i, _wp in missing}
            if not wanted <= self._asked:
                self._asked = wanted
                self._requests.put(missing)

    def _draw_row(self, pos, width, hover, cursor):
        canvas, idx = self.canvas, self._visible[pos]
        wp = self._rows[idx][1]
        extractable, selected = wp.asset_path is not None, idx in self._selected
        y = pos * self._row_pitch
        middle = y + self._row_height // 2
        bg = SURFACE_COLOR if selected or (hover and extractable) else BG_COLOR
        if cursor:
            border = TEXT_COLOR
        elif selected:
            border = TEXT_MUTED if hover else STRONG_BORDER
        else:
            border = bg
        canvas.create_rectangle(0, y, width - 1, y + self._row_height - 1, fill=bg, outline=border, tags="row")

        x = 1 + px(8)
        if extractable:
            size = px(16)
            box_x, box_y = x + (px(24) - size) // 2, middle - size // 2
            if self._check_images[0]:
                canvas.create_image(box_x, box_y, image=self._check_images[selected], anchor="nw", tags="row")
            else:
                _draw_canvas_checkbox(canvas, box_x, box_y, size, selected, bg, "row")

        x = self._thumb_x()
        thumb_w, thumb_h = px(THUMB_SIZE[0]), px(THUMB_SIZE[1])
        thumb_y = middle - thumb_h // 2
        photo = self._photos.get(idx)
        if photo:
            canvas.create_image(x, thumb_y, image=photo, anchor="nw", tags="row")
        else:
            canvas.create_rectangle(
                x, thumb_y, x + thumb_w, thumb_y + thumb_h, fill=BORDER_COLOR, width=0, tags="row"
            )
            if not HAS_PILLOW or wp.preview_path is None or idx in self._photos:
                canvas.create_text(
                    x + thumb_w // 2, middle, text="No preview", font=font(8), fill=TEXT_MUTED, tags="row"
                )

        x += thumb_w + px(14)
        if extractable:
            detail = f"{wp.wp_type.capitalize()} \u00b7 {wp.workshop_id}"
        elif wp.wp_type in ("web", "application"):
            detail = f"{wp.wp_type.capitalize()} wallpaper, nothing to extract"
        else:
            detail = "No image or video file found"
        room = width - x - px(9)
        text_y = middle - self._text_height // 2
        canvas.create_text(
            x, text_y, text=_fit_text(wp.title, self._title_font, room), font=self._title_font, anchor="nw",
            fill=TEXT_COLOR if extractable else TEXT_MUTED, tags="row"
        )
        canvas.create_text(
            x, text_y + self._title_height, text=_fit_text(detail, self._detail_font, room),
            font=self._detail_font, anchor="nw", fill=TEXT_MUTED, tags="row"
        )

    def _thumb_x(self) -> int:
        return 1 + px(8) + px(24) + px(8)

    # --- Mouse and keyboard ---

    def _focus_list(self, _event=None):
        self.canvas.focus_set()
        return "break"

    def _on_canvas_click(self, event):
        self.canvas.focus_set()
        pos = self._position_at(event.y)
        if pos is None:
            return
        self._cursor = pos
        if self._is_extractable(self._visible[pos]):
            self._on_row_click(self._visible[pos], event)
        else:
            self._render()

    def _on_canvas_double_click(self, event):
        pos = self._position_at(event.y)
        # On the checkbox, or on another row than the first click, it is just one more click
        if pos is None or event.x < self._thumb_x() or self._visible[pos] != self._last_clicked:
            self._on_canvas_click(event)
        else:
            self._on_row_double_click(self._visible[pos])

    def _on_move_key(self, event):
        if not self._visible:
            return "break"
        page = max(1, self._view_height() // self._row_pitch - 1)
        last = len(self._visible) - 1
        target = {
            "Up": self._cursor - 1, "Down": self._cursor + 1,
            "Prior": self._cursor - page, "Next": self._cursor + page, "Home": 0, "End": last,
        }[event.keysym]
        self._cursor = min(max(target, 0), last)

        top, height = self.canvas.canvasy(0), self._view_height()
        row_top = self._cursor * self._row_pitch
        total = len(self._visible) * self._row_pitch
        if row_top < top:
            self._scroll("moveto", row_top / total)
        elif row_top + self._row_pitch > top + height:
            self._scroll("moveto", (row_top + self._row_pitch - height) / total)
        self._render()
        return "break"

    def _on_space(self, event):
        if self._visible and self._is_extractable(self._visible[self._cursor]):
            self._on_row_click(self._visible[self._cursor], event)
        return "break"

    def _on_row_click(self, idx, event=None):
        shift = bool(event is not None and (event.state & 0x0001))
        if shift and self._last_clicked is not None and self._last_clicked in self._visible and idx in self._visible:
            a, b = self._visible.index(self._last_clicked), self._visible.index(idx)
            lo, hi = (a, b) if a <= b else (b, a)
            for pos in range(lo, hi + 1):
                row_idx = self._visible[pos]
                if self._is_extractable(row_idx):
                    self._selected.add(row_idx)
        else:
            if idx in self._selected:
                self._selected.remove(idx)
            else:
                self._selected.add(idx)
        self._last_clicked = idx
        self._selection_changed()

    def _on_row_double_click(self, idx):
        # Quick-pick shortcut only when nothing else is selected; never hijack multi-select
        other_selected = self._selected - {idx}
        if other_selected:
            return
        self._selected = {idx}
        self._confirm_selection()

    def _visible_extractable(self) -> list[int]:
        return [i for i in self._visible if self._is_extractable(i)]

    def _toggle_select_all(self):
        targets = self._visible_extractable()
        if not targets:
            return
        if all(i in self._selected for i in targets):
            self._selected.difference_update(targets)
        else:
            self._selected.update(targets)
        self._selection_changed()

    def _clear_selection(self):
        self._selected.clear()
        self._selection_changed()

    def _selection_changed(self):
        self._render()
        self._sync_selection_ui()

    def _sync_selection_ui(self):
        total = len(self._rows)
        extractable = sum(e[1].asset_path is not None for e in self._rows)
        count = len(self._selected)
        filtering = bool(self.search_var.get().strip() or self._type)
        visible_set = set(self._visible)
        hidden_selected = sum(1 for i in self._selected if i not in visible_set)

        if count == 0:
            if filtering:
                self.status_label.configure(text=f"{len(self._visible)} of {total} shown \u00b7 Click or Shift+Click to select")
            else:
                self.status_label.configure(
                    text=f"{total} installed, {extractable} can be extracted. Click or Shift+Click to select."
                )
            if self._clear_label:
                self.btn_select.restyle(self._clear_label, "primary")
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

    def _set_type(self, value):
        self._type = value
        for key, button in self._type_buttons.items():
            button.restyle(variant="secondary" if key == value else "ghost")
        self._apply_filter()

    def _toggle_sort(self):
        """Switch between A-Z and newest-first ordering while preserving selections and cached thumbnails."""
        self._sort_by = "recent" if self._sort_by == "name" else "name"
        if self._sort_by == "recent":
            self.btn_sort.restyle("Sort: Recent", "secondary")
            key = lambda row: (row[1].asset_path is None, -row[1].mtime, row[1].title.casefold())
        else:
            self.btn_sort.restyle("Sort: A\u2013Z", "ghost")
            key = lambda row: (row[1].asset_path is None, row[1].title.casefold())

        selected_ids = {id(self._rows[i][1]) for i in self._selected}
        photos_by_id = {id(self._rows[i][1]): photo for i, photo in self._photos.items()}
        last_id = id(self._rows[self._last_clicked][1]) if self._last_clicked is not None else None

        self._rows.sort(key=key)
        self._selected = {i for i, (_text, wp) in enumerate(self._rows) if id(wp) in selected_ids}
        self._photos = {i: photos_by_id[id(wp)] for i, (_text, wp) in enumerate(self._rows) if id(wp) in photos_by_id}
        self._last_clicked = next((i for i, (_text, wp) in enumerate(self._rows) if id(wp) == last_id), None)
        self._asked.clear()
        self._apply_filter()

    def _apply_filter(self):
        query = self.search_var.get().strip().casefold()
        self._visible = [
            i for i, (text, wp) in enumerate(self._rows)
            if query in text and self._type in (None, _type_label(wp))
        ]
        self._cursor = 0
        if self._visible:
            self.message.place_forget()
        else:
            where = f"Nothing under {self._type}" if self._type else "Nothing installed"
            self._show_message("No matches", f'{where} matches "{query}".')
        self.canvas.configure(scrollregion=(0, 0, 1, len(self._visible) * self._row_pitch))
        self.canvas.yview_moveto(0)
        self._selection_changed()

    def _confirm_selection(self):
        if not self._can_confirm():
            return
        self.selected_items = [self._rows[i][1] for i in sorted(self._selected)]
        self.selected = self.selected_items[0] if self.selected_items else None
        self.confirmed = True
        self.destroy()
