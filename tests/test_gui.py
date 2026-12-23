"""Tests for cross-platform drop/batch helpers, main window batch flow, and multi-select Steam browser."""

import gc
import json
import os
import sys
import tempfile
import threading
import time
import tkinter as tk
import types
import unittest
import weakref
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from builders import mip, pkg_bytes, tex_bytes  # noqa: E402
from wallpaper_engine_extractor import gui, wallpaper_browser  # noqa: E402
from wallpaper_engine_extractor.steam_finder import WallpaperInfo  # noqa: E402

RGBA_TEX = tex_bytes(size=(2, 2), images=[[mip(2, 2, b"\x10\x20\x30\xff" * 4)]])
VALID_PKG = pkg_bytes({"scene.json": b"{}", "materials/bg.tex": RGBA_TEX})
CUT_PKG = VALID_PKG[:-10]
PARTIAL_PKG = pkg_bytes({"scene.json": b"{}", "materials/bg.tex": RGBA_TEX, "materials/bad.tex": b"garbage"})


class DropDataParsingTests(unittest.TestCase):
    """Pure tests (no display required) for Linux XDND and Windows OLE drop payloads."""

    def test_parses_tcl_braced_paths_with_spaces(self):
        raw = "{/home/user/My Wallpapers/123} {/home/user/Other Dir/456} /tmp/scene.pkg"
        paths = gui.parse_drop_data(raw)
        self.assertEqual(
            paths,
            [
                Path("/home/user/My Wallpapers/123"),
                Path("/home/user/Other Dir/456"),
                Path("/tmp/scene.pkg"),
            ],
        )

    def test_parses_windows_backslash_paths_braced_and_unbraced(self):
        raw = r"{C:\Users\Keps\My Wallpapers\123} C:\Steam\456\scene.pkg"
        paths = gui.parse_drop_data(raw)
        self.assertEqual(
            [str(p) for p in paths],
            [r"C:\Users\Keps\My Wallpapers\123", r"C:\Steam\456\scene.pkg"],
        )

    def test_parses_linux_file_uri_list_with_percent_encoding_and_comments(self):
        raw = (
            "# comment line\r\n"
            "file:///home/user/My%20Wallpapers/123\r\n"
            "file://localhost/home/user/Caf%C3%A9/456\r\n"
            "file:///home/user/My%20Wallpapers/123\r\n"
        )
        paths = gui.parse_drop_data(raw)
        self.assertEqual(
            paths,
            [
                Path("/home/user/My Wallpapers/123"),
                Path("/home/user/Café/456"),
            ],
        )

    def test_parses_windows_file_uris(self):
        raw = "file:///C:/Users/Keps/My%20Wallpapers/scene.pkg\r\nfile://D:/Steam/456\r\n"
        paths = gui.parse_drop_data(raw)
        self.assertEqual(
            paths,
            [
                Path("C:/Users/Keps/My Wallpapers/scene.pkg"),
                Path("D:/Steam/456"),
            ],
        )

    def test_parses_windows_braced_paths_with_nested_braces(self):
        raw = r"{C:\Users\Keps\My {Cool} Wallpaper\scene.pkg} {D:\Plain Folder\a.mp4}"
        paths = gui.parse_drop_data(raw)
        self.assertEqual(
            [str(p) for p in paths],
            [r"C:\Users\Keps\My {Cool} Wallpaper\scene.pkg", r"D:\Plain Folder\a.mp4"],
        )

    def test_handles_empty_and_malformed_braces(self):
        self.assertEqual(gui.parse_drop_data("   "), [])

        def broken_split(_raw):
            raise tk.TclError("unmatched open brace")

        paths = gui.parse_drop_data("/tmp/a{b.pkg\n/tmp/c.pkg", splitlist=broken_split)
        self.assertEqual(paths, [Path("/tmp/a{b.pkg"), Path("/tmp/c.pkg")])


class OpenFolderCommandTests(unittest.TestCase):
    """Pure tests (no display required) for cross-platform folder opening."""

    def test_prefers_gio_on_linux_desktops_and_falls_back_to_xdg_open(self):
        target = Path("/tmp/Wallpaper Extracted")
        resolved = str(target.resolve())
        clean_env = {"XDG_CURRENT_DESKTOP": "Hyprland", "XDG_SESSION_DESKTOP": "", "KDE_FULL_SESSION": ""}
        with mock.patch.object(gui.sys, "platform", "linux"), \
                mock.patch.dict(gui.os.environ, clean_env, clear=False), \
                mock.patch.object(gui.shutil, "which", return_value="/usr/bin/gio"):
            self.assertEqual(gui._open_folder_command(target), ["gio", "open", resolved])

        with mock.patch.object(gui.sys, "platform", "linux"), \
                mock.patch.dict(gui.os.environ, clean_env, clear=False), \
                mock.patch.object(gui.shutil, "which", return_value=None):
            self.assertEqual(gui._open_folder_command(target), ["xdg-open", resolved])

        with mock.patch.object(gui.sys, "platform", "linux"), \
                mock.patch.dict(gui.os.environ, {**clean_env, "KDE_FULL_SESSION": "true"}, clear=False), \
                mock.patch.object(gui.shutil, "which", return_value="/usr/bin/gio"):
            self.assertEqual(gui._open_folder_command(target), ["xdg-open", resolved])

        with mock.patch.object(gui.sys, "platform", "darwin"):
            self.assertEqual(gui._open_folder_command(target), ["open", resolved])


class ResolveInputTests(unittest.TestCase):
    """Pure tests (no display required) for multi-input resolution."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def _make_wallpaper(self, folder_name: str, title: str, wp_type: str = "scene", with_pkg: bool = True) -> Path:
        folder = self.root / folder_name
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "project.json").write_text(json.dumps({"title": title, "type": wp_type}), encoding="utf-8")
        if with_pkg:
            (folder / "scene.pkg").write_bytes(VALID_PKG)
        return folder

    def test_resolves_folders_files_parent_dir_and_skips_web(self):
        wp1 = self._make_wallpaper("101", "Rain")
        wp2 = self._make_wallpaper("102", "Wave")
        web = self._make_wallpaper("103", "Web Clock", wp_type="web", with_pkg=False)
        loose_mp4 = self.root / "clip.mp4"
        loose_mp4.write_bytes(b"mp4")

        valid, skipped = gui.resolve_input_paths([wp1, wp1 / "scene.pkg", wp2 / "project.json", web, loose_mp4])
        self.assertEqual(valid, [wp1 / "scene.pkg", wp2 / "scene.pkg", loose_mp4])
        self.assertEqual(len(skipped), 1)
        self.assertIn("web wallpaper", skipped[0][1])

        # Dropping a parent directory expands every extractable wallpaper under it
        parent_valid, parent_skipped = gui.resolve_input_paths([self.root])
        self.assertEqual(parent_valid, [wp1 / "scene.pkg", wp2 / "scene.pkg"])
        self.assertEqual(len(parent_skipped), 1)

    def test_mpkg_files_and_wallpapers_are_accepted(self):
        folder = self._make_wallpaper("101", "Phone", with_pkg=False)
        for path in (folder / "scene.mpkg", self.root / "loose.MPKG"):
            path.write_bytes(VALID_PKG)
        valid, skipped = gui.resolve_input_paths([folder, self.root / "loose.MPKG", self.root / "notes.txt"])
        self.assertEqual(valid, [folder / "scene.mpkg", self.root / "loose.MPKG"])
        self.assertIn(".mpkg", skipped[0][1])

    @unittest.skipIf(sys.platform == "win32" or getattr(os, "geteuid", lambda: 1)() == 0, "needs POSIX permissions")
    def test_an_unreadable_folder_does_not_lose_the_others(self):
        good = self._make_wallpaper("101", "Rain")
        for mode in (0o000, 0o400):
            with self.subTest(mode=oct(mode)):
                locked = self._make_wallpaper(f"9{mode}", "Locked")
                locked.chmod(mode)
                self.addCleanup(locked.chmod, 0o700)
                valid, skipped = gui.resolve_input_paths([locked, locked / "preview.jpg", good])
                self.assertEqual(valid, [good / "scene.pkg"])
                self.assertEqual([path for path, _reason in skipped], [locked, locked / "preview.jpg"])


class MainWindowTests(unittest.TestCase):
    def setUp(self):
        try:
            tk.Tk().destroy()
        except tk.TclError as e:
            self.skipTest(f"no display: {e}")
        gc.collect()  # free old Tk interpreters here: Tcl aborts if a worker thread's gc does it
        self.app = gui.App()  # any other Tk error fails the test
        self.app.withdraw()
        self.addCleanup(self.app.destroy)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.folder = self.tmp / "123"
        self.folder.mkdir()
        (self.folder / "scene.pkg").write_bytes(VALID_PKG)
        (self.folder / "project.json").write_text(json.dumps({"title": "Night Sky", "type": "scene"}))

    def _make_wp(self, folder_name: str, title: str, pkg_data: bytes | None = VALID_PKG, wp_type: str = "scene") -> Path:
        folder = self.tmp / folder_name
        folder.mkdir(exist_ok=True)
        (folder / "project.json").write_text(json.dumps({"title": title, "type": wp_type}))
        if pkg_data is not None:
            (folder / "scene.pkg").write_bytes(pkg_data)
        return folder

    def _run(self, *inputs):
        """Queue the inputs if any, press Extract and wait for the thread, as the window does."""
        if inputs:
            self.app.clear_inputs()
            self.app.add_inputs(inputs)
        self.app.btn_run.command()
        self._wait(lambda: not self.app.is_running)

    def _wait(self, condition, timeout=20):
        deadline = time.monotonic() + timeout
        while not condition():
            self.assertLess(time.monotonic(), deadline, "the window never got there")
            self.app.update()
            time.sleep(0.005)

    def _use_output(self) -> Path:
        out = self.tmp / "out"
        self.app.output_path_var.set(str(out))
        return out

    def _row_texts(self):
        """[(title, status), ...] of the queue rows drawn now."""
        canvas = self.app.batch_canvas
        texts = [canvas.itemcget(i, "text") for i in canvas.find_all()]
        return list(zip(texts[0::3], texts[1::3]))

    def _statuses(self):
        return [self.app._item_status.get(p, ("Ready",))[0] for p in self.app.input_paths]

    def _click_remove(self, pos, release_pos=None, dy=0):
        """Press and release the "x" of a queue row, which must be in view."""
        app = self.app

        def event(pos):
            y = int(pos * app._row_pitch - app.batch_canvas.canvasy(0)) + 5
            return types.SimpleNamespace(x=app._batch_width() - 5, y=y + dy)
        app._on_batch_press(event(pos))
        app._on_batch_release(event(pos if release_pos is None else release_pos))

    def test_extract_is_enabled_only_once_a_wallpaper_is_picked(self):
        self.assertEqual(self.app.btn_run.variant, "disabled")
        self.app.set_input(self.folder)
        self.assertEqual(self.app.input_path_var.get(), str(self.folder / "scene.pkg"))
        self.assertEqual(self.app.input_title["text"], "Night Sky")
        self.assertEqual(self.app.btn_run.variant, "primary")

    def test_failure_opens_the_log_and_success_offers_the_folder(self):
        self.app.set_input(self.folder)
        self.app.extracting = self.app.input_path_var.get()  # as start_extraction does
        self.app.show_result(None)
        self.assertTrue(self.app.log_visible)
        self.app.toggle_log(False)
        self.app.show_result([self.folder / "a.png"])
        self.assertFalse(self.app.log_visible)
        self.assertEqual(self.app.result_dir, self.folder)
        self.assertIn("Saved 1 file", self.app.status_label["text"])

    def test_a_result_for_a_wallpaper_no_longer_picked_is_dropped(self):
        self.app.set_input(self.folder)
        self.app.extracting = self.app.input_path_var.get()
        self.app.input_path_var.set("")  # cleared while extracting
        self.app.show_result([self.folder / "a.png"])
        self.assertIsNone(self.app.result_dir)
        self.assertEqual(self.app.btn_run.variant, "disabled")

    def test_multi_drop_queues_wallpapers_and_supports_remove_and_clear(self):
        wp2 = self._make_wp("456", "Midnight Wave")
        raw = f"{{{self.folder}}} {wp2.as_uri()}"
        self.app.on_drop(types.SimpleNamespace(data=raw))
        self.assertEqual(self.app.input_paths, [self.folder / "scene.pkg", wp2 / "scene.pkg"])
        self.assertEqual(self.app.batch_title["text"], "2 wallpapers")
        self.assertEqual(self.app.btn_run.text, "Extract 2")
        self.assertEqual(self.app.btn_run.variant, "primary")

        # Removing one item collapses back to the single-item card
        self.app.remove_input(wp2 / "scene.pkg")
        self.assertEqual(self.app.input_paths, [self.folder / "scene.pkg"])
        self.assertEqual(self.app.btn_run.text, "Extract")
        self.assertEqual(self.app.input_title["text"], "Night Sky")

        # Clearing empties the queue
        self.app.clear_inputs()
        self.assertEqual(self.app.input_paths, [])
        self.assertEqual(self.app.btn_run.variant, "disabled")

    def test_mixed_drop_queues_valid_and_notes_skipped_without_popup(self):
        wp2 = self._make_wp("456", "Midnight Wave")
        web = self._make_wp("789", "Clock Web", pkg_data=None, wp_type="web")
        with mock.patch.object(gui.messagebox, "showerror") as err:
            self.app.add_inputs([self.folder, wp2, web])
        err.assert_not_called()
        self.assertEqual(len(self.app.input_paths), 2)
        self.assertIn("1 skipped", self.app.batch_status["text"])

    def test_batch_extraction_handles_duplicate_titles_and_partial_failure(self):
        dup = self._make_wp("200", "Night Sky", pkg_data=VALID_PKG)
        bad = self._make_wp("300", "Broken Scene", pkg_data=b"corrupt")
        out_root = self.tmp / "extracted"
        self.app.output_path_var.set(str(out_root))
        self.app.add_inputs([self.folder, dup, bad])

        run_key = tuple(self.app.input_paths)
        self.app.extracting = run_key
        self.app.run_batch_extraction(run_key, out_root, cleanup=True)
        self.app.update()

        self.assertTrue((out_root / "Night Sky").is_dir())
        self.assertTrue((out_root / "Night Sky (200)").is_dir())
        self.assertTrue(list((out_root / "Night Sky").rglob("bg.*")))
        self.assertTrue(list((out_root / "Night Sky (200)").rglob("bg.*")))
        self.assertEqual(self.app.result_dir, out_root)
        self.assertTrue(self.app.log_visible)
        self.assertIn("2/3 extracted, 1 failed", self.app.batch_status["text"])
        # Partial failure keeps queue editable on add (not wiped as completed)
        self.assertFalse(self.app._run_completed)

        # A clean completed batch replaces the queue on next add, and resets when output dir changes
        self.app.clear_inputs()
        self.app.add_inputs([self.folder, dup])
        clean_key = tuple(self.app.input_paths)
        self.app.extracting = clean_key
        self.app.run_batch_extraction(clean_key, out_root, cleanup=True)
        self.app.update()
        self.assertTrue(self.app._run_completed)
        self.assertEqual(self.app.btn_run.variant, "secondary")

        self.app.output_path_var.set(str(self.tmp / "other_out"))
        self.assertFalse(self.app._run_completed)
        self.assertEqual(self.app.btn_run.variant, "primary")

        # Empty items in batch summary are reported as empty, not failed
        self.app.show_batch_result(clean_key, out_root, [(clean_key[0], [out_root / "a.png"], None), (clean_key[1], [], None)])
        self.assertIn("1 empty", self.app.batch_status["text"])
        self.assertNotIn("failed", self.app.batch_status["text"])

        # Dropping a new wallpaper after a clean completed batch replaces the old queue
        self.app._run_completed = True
        fresh = self._make_wp("400", "Fresh One")
        self.app.add_inputs([fresh])
        self.assertEqual(self.app.input_paths, [fresh / "scene.pkg"])

    def test_rows_say_why_a_wallpaper_failed(self):
        out = self._use_output()
        self._run(
            self.folder,
            self._make_wp("201", "Cut Off", CUT_PKG),
            self._make_wp("202", "Bad Texture", pkg_bytes({"scene.json": b"{}", "materials/bg.tex": b"garbage"})),
            self._make_wp("203", "Only JSON", pkg_bytes({"scene.json": b"{}"})),
            self._make_wp("204", "Partial", PARTIAL_PKG),
        )
        ok, cut, bad, empty, partial = self._statuses()
        self.assertRegex(ok, r"^\d files?$")
        self.assertRegex(cut, "^Failed: .*cut off")
        self.assertRegex(bad, "^Failed: Couldn't decode any image")
        self.assertRegex(empty, "^Nothing to extract")
        self.assertRegex(partial, r"^\d files?, 1 problem: materials/bad.tex: ")
        self.assertEqual(
            [self.app._item_status[p][1] for p in self.app.input_paths],
            [gui.ACCENT_COLOR, gui.ERROR_COLOR, gui.ERROR_COLOR, gui.WARNING_COLOR, gui.WARNING_COLOR],
        )
        self.assertEqual(sorted(p.name for p in out.iterdir()), ["Night Sky", "Partial"])
        self.assertIn("2/5 extracted, 2 failed", self.app.batch_status["text"])
        self.assertTrue(self.app.log_visible)

        # The end of the log, which is what shows when it opens, holds the full reasons
        log = self.app.log_text.get("1.0", "end").strip().splitlines()
        self.assertIn("Finished with errors. Extracted 2 of 5", log[-5])
        self.assertEqual(log[-4], f"- Cut Off: {cut.removeprefix('Failed: ')}")
        self.assertTrue(log[-1].startswith("- Partial: 1 problem: materials/bad.tex"))

        # The rows on screen show it, cut to the width of the queue
        self.app._scroll_row_into_view(1)
        shown = dict(self._row_texts())
        self.assertTrue(shown["Cut Off"].startswith("Failed: Not a Wallpaper"))
        for _title, status in shown.items():
            self.assertLessEqual(self.app._row_status_font.measure(status), self.app._batch_width())

    def test_removing_a_row_keeps_the_results_of_the_others(self):
        out = self._use_output()
        cut, empty = self._make_wp("201", "Cut Off", CUT_PKG), self._make_wp("203", "Only JSON", pkg_bytes({"a.json": b""}))
        self._run(self.folder, cut, empty)
        before = self._statuses()
        self._click_remove(1, release_pos=0)  # let go on another row's "x"
        self._click_remove(1, dy=self.app._row_status_y)  # the status line under it
        self.assertEqual(len(self.app.input_paths), 3)
        self._click_remove(2)
        self.assertEqual(self._statuses(), before[:2])
        self.assertIn("1/2 extracted, 1 failed", self.app.batch_status["text"])
        self.assertEqual((self.app.result_dir, self.app.btn_run.text), (out, "Extract 2"))
        self.assertTrue(self.app.btn_open.winfo_manager() and self.app.log_visible)

        self._click_remove(0)  # one left: its card says what the row said
        self.assertEqual(self.app.input_title["text"], "Cut Off")
        self.assertTrue(self.app.status_label["text"].startswith("Failed: Not a"))
        self.assertEqual(self.app.btn_open.winfo_manager(), "")
        self.assertEqual((self.app.btn_run.text, self.app.btn_run.variant), ("Extract", "primary"))

    def test_the_single_card_says_why_it_failed_without_reaching_the_remove_button(self):
        self._use_output()
        for pkg, status, color in (
            (CUT_PKG, "Failed: Not a", gui.ERROR_COLOR),
            (pkg_bytes({"scene.json": b"{}"}), "Nothing to extract", gui.WARNING_COLOR),
            (PARTIAL_PKG, "Saved ", gui.WARNING_COLOR),
        ):
            with self.subTest(status):
                self._run(self._make_wp("201", "Trouble", pkg))
                label = self.app.status_label
                self.assertTrue(label["text"].startswith(status), label["text"])
                self.assertEqual((label["fg"], self.app.input_detail["text"]), (color, ""))
                self.assertLessEqual(label.winfo_reqwidth(), self.app._single_text_width)
                self.assertTrue(self.app.log_visible)
                self.assertEqual(bool(self.app.btn_open.winfo_manager()), pkg is PARTIAL_PKG)

    def test_enter_does_what_the_primary_button_says(self):
        self._use_output()
        cut = self._make_wp("201", "Cut Off", CUT_PKG)
        self._run(self.folder, cut)
        with mock.patch.object(gui, "open_folder") as open_folder, \
                mock.patch.object(self.app, "start_extraction") as start:
            self.app._on_return()
            open_folder.assert_called_once_with(self.app.result_dir)
            start.assert_not_called()

            # A new output folder makes that result old: back to extracting
            self.app.output_path_var.set(str(self.tmp / "elsewhere"))
            self.app._on_return()
            start.assert_called_once_with()
            self.assertEqual(open_folder.call_count, 1)

        self._run(cut, self._make_wp("202", "Cut Too", CUT_PKG))  # nothing to open
        with mock.patch.object(gui, "open_folder") as open_folder, \
                mock.patch.object(self.app, "start_extraction") as start:
            self.app._on_return()
        start.assert_called_once_with()
        open_folder.assert_not_called()
        self.app.clear_inputs()
        with mock.patch.object(self.app, "start_extraction") as start:
            self.app._on_return()
        start.assert_not_called()

    def _pause_worker(self, text, occurrence=1):
        """Make the extraction thread wait at the nth log message containing text: (reached, resume)."""
        reached, resume = threading.Event(), threading.Event()
        log_message, seen = self.app.log_message, []

        def paused(message):
            log_message(message)
            if text in message:
                seen.append(message)
                if len(seen) == occurrence:
                    reached.set()
                    resume.wait(20)
        self.app.log_message = paused
        self.addCleanup(resume.set)
        return reached, resume

    def test_closing_mid_run_discards_only_the_wallpaper_in_progress(self):
        out = self._use_output()
        self.app.add_inputs([self.folder, self._make_wp("201", "Second"), self._make_wp("202", "Third")])
        reached, resume = self._pause_worker("[2/2] Extracting", occurrence=2)  # halfway through "Second"
        self.app.start_extraction()
        self._wait(reached.is_set)
        self.assertTrue(any(p.name.startswith(".wee-") for p in out.iterdir()))

        with mock.patch.object(gui.messagebox, "askyesno", return_value=False):
            self.app._on_close()
        self.assertFalse(self.app._closing.is_set())
        worker = self.app._worker
        with mock.patch.object(gui.messagebox, "askyesno", return_value=True) as ask, \
                mock.patch.object(self.app, "destroy") as destroy:
            self.app._on_close()
            self.app._on_close()
            ask.assert_called_once()
            self.app.update()
            destroy.assert_not_called()  # it waits for the thread, without blocking the window's thread
            resume.set()
            self._wait(lambda: destroy.called)
        self.assertFalse(worker.is_alive())
        self.assertEqual([p.name for p in out.iterdir()], ["Night Sky"])

    def test_closing_does_not_wait_forever_nor_when_nothing_runs(self):
        with mock.patch.object(self.app, "destroy") as destroy, mock.patch.object(gui.messagebox, "askyesno") as ask:
            self.app._on_close()
            destroy.assert_called_once_with()
            ask.assert_not_called()
            self.app._worker = mock.Mock(is_alive=lambda: True)
            self.app._destroy_when_stopped(time.monotonic() - 1)
            self.assertEqual(destroy.call_count, 2)

    def test_same_title_extracted_one_at_a_time_gets_two_folders(self):
        out = self._use_output()
        twin = self._make_wp("456", "Night Sky", pkg_bytes({"scene.json": b"{}", "materials/city.tex": RGBA_TEX}))
        for folder in (self.folder, twin, self.folder):  # the third time it goes back to its own folder
            self._run(folder)
        self.assertEqual(sorted(p.name for p in out.iterdir()), ["Night Sky", "Night Sky (456)"])
        self.assertFalse(list((out / "Night Sky").rglob("city.*")))
        self.assertFalse(list((out / "Night Sky (456)").rglob("bg.*")))

    def test_second_batch_run_skips_what_is_already_extracted(self):
        out = self._use_output()
        second = self._make_wp("456", "Midnight Wave")
        self._run(self.folder, second)
        self.assertRegex(self.app.batch_status["text"], r"Saved \d files$")
        with mock.patch.object(self.app, "_extract_one") as extract_one:
            self._run()
            extract_one.assert_not_called()
        self.assertEqual(self._statuses(), ["Already extracted"] * 2)
        self.assertIn("All already extracted", self.app.batch_status["text"])
        self.assertEqual(self.app.result_dir, out)
        self.assertTrue(self.app.btn_open.winfo_manager())
        self.assertFalse(self.app.log_visible)
        self.assertIn("Done! Extracted 0 of 2", self.app.log_text.get("1.0", "end"))

        # Next to failures, the ones already there come before what a long header cuts off
        self._run(self.folder, second, self._make_wp("999", "Cut", CUT_PKG))
        self.assertIn("2 already extracted, 1 failed", self.app.batch_status["text"])

        # Only the new one is extracted; other options make them all stale; a single one is always redone
        self._run(self.folder, second, self._make_wp("789", "Dawn"))
        self.assertIn(", 2 already extracted", self.app.batch_status["text"])
        self.app.cleanup_non_images_var.set(False)
        self._run()
        self.assertNotIn("Already extracted", self._statuses())
        self._run(self.folder)
        self.assertIn("Saved", self.app.status_label["text"])

    def test_stop_cancels_the_rest_in_one_go(self):
        self._use_output()
        self.app.add_inputs([self.folder] + [self._make_wp(str(200 + i), f"WP {i}") for i in range(4)])
        reached, resume = self._pause_worker("[1/5]")
        self.app.start_extraction()
        self._wait(reached.is_set)
        self.assertEqual(self._statuses()[1:], ["Queued"] * 4)
        self._click_remove(0)  # nothing can be removed now
        self.assertEqual(len(self.app.input_paths), 5)
        self.app.btn_stop.command()
        resume.set()
        self._wait(lambda: not self.app.is_running)
        self.assertEqual(self._statuses()[1:], ["Cancelled"] * 4)
        self.assertIn("1/5 extracted, 4 stopped", self.app.batch_status["text"])
        self.assertIn("Stopped! Extracted 1 of 5", self.app.log_text.get("1.0", "end"))

    def test_a_flood_of_updates_does_not_freeze_the_window(self):
        done = []
        for i in range(100):
            self.app._post(lambda i: (time.sleep(0.005), done.append(i)), i)
        self.app._start_polling()
        self._wait(lambda: done)
        self.assertLess(len(done), 100)
        self._wait(lambda: len(done) == 100)
        self.assertEqual(done, list(range(100)))

    def test_an_error_planning_the_outputs_unlocks_the_window(self):
        self._use_output()
        with mock.patch.object(gui, "plan_outputs", side_effect=PermissionError(13, "Permission denied", "/x")):
            self._run(self.folder)
            self.assertIn("Failed: Permission denied: /x", self.app.status_label["text"])
            self._run(self.folder, self._make_wp("456", "Midnight Wave"))
        self.assertEqual(self._statuses(), ["Failed: Permission denied: /x"] * 2)
        self.assertEqual((self.app.btn_run.text, self.app.btn_run.variant), ("Extract 2", "primary"))

    def test_mpkg_from_browse_and_drop_is_extracted(self):
        out = self._use_output()
        phone = self.tmp / "phone.mpkg"
        phone.write_bytes(pkg_bytes({"scene.json": b"{}", "materials/bg.tex": RGBA_TEX}, magic="PKGM0019"))
        with mock.patch.object(gui.filedialog, "askopenfilenames", return_value=(str(phone),)) as dlg:
            self.app.browse_input()
        self.assertTrue(all("*.mpkg" in patterns for _label, patterns in dlg.call_args.kwargs["filetypes"][:2]))
        self.assertEqual(self.app.input_paths, [phone])
        self.app.clear_inputs()
        self.app.on_drop(types.SimpleNamespace(data=f"{{{phone}}}"))
        self._run()
        self.assertIn("Saved", self.app.status_label["text"])
        self.assertTrue(list((out / "phone").rglob("bg.*")))
        self.assertIn(".mpkg", self.app.hint["text"])

    def _confirm_steam(self, installed, user):
        """Open Find in Steam over a fake library; user(dialog) picks, then the dialog is confirmed."""
        def wait_window(dialog):
            dialog.withdraw()
            while not dialog._rows:
                dialog.update()
            user(dialog)
            dialog.btn_select.command()
        with mock.patch.object(wallpaper_browser, "find_installed_wallpapers", return_value=installed), \
                mock.patch.object(self.app, "wait_window", wait_window):
            self.app.open_wallpaper_browser()

    def test_thousands_of_wallpapers_from_steam_are_queued_as_drawings(self):
        installed = [
            WallpaperInfo(str(i), f"Wallpaper {i:04d}", self.tmp / str(i), self.tmp / str(i) / "scene.pkg", None, None, "scene")
            for i in range(2000)
        ]
        with mock.patch.object(gui, "wallpaper_from_folder") as reread:
            self._confirm_steam(installed, lambda dialog: dialog._toggle_select_all())
            reread.assert_not_called()
        app, canvas = self.app, self.app.batch_canvas
        self.assertEqual((app.btn_run.text, canvas.winfo_children()), ("Extract 2000", []))
        self.assertEqual(self._row_texts()[0], ("Wallpaper 0000", "Ready"))
        app._scroll_batch("moveto", 1)
        self.assertEqual(self._row_texts()[-1], ("Wallpaper 1999", "Ready"))
        self.assertLess(len(canvas.find_all()), 30)
        self.assertLess(int(canvas["height"]), 200)

        app._scroll_batch("moveto", 1000 / 2000)
        self._click_remove(1001)
        self.assertEqual(len(app.input_paths), 1999)
        self.assertNotIn(installed[1001].asset_path, app.input_paths)
        self.assertIn("Wallpaper 1002", dict(self._row_texts()))  # and the view stays where it was

    def test_clear_queue_from_steam_empties_the_queue(self):
        self.app.add_inputs([self.folder])
        installed = [WallpaperInfo("123", "Night Sky", self.folder, self.folder / "scene.pkg", None, None, "scene")]

        def user(dialog):
            dialog._clear_selection()
            self.assertEqual(dialog.btn_select.text, "Clear queue")
        self._confirm_steam(installed, user)
        self.assertEqual((self.app.input_paths, self.app.btn_run.variant), ([], "disabled"))

    def test_steam_dialog_removes_only_steam_wallpapers_from_a_mixed_queue(self):
        loose = self.tmp / "my_scene.pkg"
        loose.write_bytes(VALID_PKG)
        self.app.add_inputs([self.folder, loose])

        def user(dialog):
            dialog._clear_selection()
            self.assertEqual(dialog.btn_select.text, "Remove from queue")
        installed = [WallpaperInfo("123", "Night Sky", self.folder, self.folder / "scene.pkg", None, None, "scene")]
        self._confirm_steam(installed, user)
        self.assertEqual(self.app.input_paths, [loose])

    def test_browse_output_is_blocked_while_running(self):
        self.app.is_running = True
        with mock.patch.object(gui.filedialog, "askdirectory") as ask:
            self.app.browse_output()
        ask.assert_not_called()
        self.app.is_running = False

    def test_browse_input_uses_cross_platform_tuple_filetypes_and_queues_multiple(self):
        wp2 = self._make_wp("456", "Midnight Wave")
        picked = (str(self.folder / "scene.pkg"), str(wp2 / "scene.pkg"))
        with mock.patch.object(gui.filedialog, "askopenfilenames", return_value=picked) as dlg:
            self.app.browse_input()
        filetypes = dlg.call_args.kwargs["filetypes"]
        for _label, patterns in filetypes:
            if isinstance(patterns, str):
                self.assertNotIn(";", patterns)
        self.assertEqual(self.app.input_paths, [self.folder / "scene.pkg", wp2 / "scene.pkg"])

    def test_update_button_appears_only_for_a_newer_release(self):
        self.assertEqual(self.app.btn_update.winfo_manager(), "")
        for found in (None, "9.9.9"):
            with mock.patch.object(gui.updater, "newer_version", return_value=found):
                self.app.check_for_update().join()
                time.sleep(0.15)  # the window looks at the finished check on a 100 ms timer
                self.app.update()
            self.assertEqual(bool(self.app.btn_update.winfo_manager()), bool(found))
        self.assertEqual(self.app.btn_update.text, "Update to 9.9.9")

    def test_update_button_downloads_the_exe_or_opens_the_release_page(self):
        self.app.show_update("9.9.9")
        for frozen, url in ((True, gui.updater.EXE_DOWNLOAD), (False, gui.updater.RELEASE_PAGE)):
            with mock.patch.object(sys, "frozen", frozen, create=True), \
                    mock.patch.object(gui.webbrowser, "open") as open_url:
                self.app.btn_update.command()
            open_url.assert_called_once_with(url)

    def test_showing_the_update_button_does_not_resize_the_window(self):
        self.app.update_idletasks()
        before = (self.app.winfo_reqwidth(), self.app.winfo_reqheight())
        self.app.show_update("10.20.30")
        self.app.update_idletasks()
        self.assertEqual((self.app.winfo_reqwidth(), self.app.winfo_reqheight()), before)

    def test_only_the_launcher_checks_for_updates(self):
        # App() alone stays offline: these tests build it without asking GitHub
        with mock.patch.object(gui, "App") as app_class:
            gui.main()
        app_class.return_value.check_for_update.assert_called_once_with()

    def test_changing_settings_after_failure_resets_status(self):
        self._use_output()
        cut = self._make_wp("201", "Cut Off", CUT_PKG)
        self._run(cut)
        self.assertTrue(self.app.status_label["text"].startswith("Failed:"))
        self.assertTrue(self.app.log_visible)
        self.app.output_path_var.set(str(self.tmp / "other_out"))
        self.assertIn("Ready", self.app.status_label["text"])
        self.assertFalse(self.app.log_visible)

        self._run(cut, self._make_wp("202", "Cut Too", CUT_PKG))
        self.assertIn("2 failed", self.app.batch_status["text"])
        self.app.cleanup_non_images_var.set(False)
        self.assertIn("Ready", self.app.batch_status["text"])
        self.assertEqual(self._statuses(), ["Ready", "Ready"])


class WallpaperBrowserDialogTests(unittest.TestCase):
    def setUp(self):
        try:
            gc.collect()  # free old Tk interpreters here: Tcl aborts if a worker thread's gc does it
            self.root = tk.Tk()
        except tk.TclError as e:
            self.skipTest(f"no display: {e}")
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

        self.wps = []
        for wid, title, wp_type, has_pkg in (
            ("101", "Alpha Rain", "scene", True),
            ("102", "Beta Forest", "scene", True),
            ("103", "Gamma City", "video", True),
            ("104", "Delta Web", "web", False),
        ):
            folder = self.tmp / wid
            folder.mkdir()
            pkg = folder / "scene.pkg" if (has_pkg and wp_type == "scene") else None
            vid = folder / "clip.mp4" if (has_pkg and wp_type == "video") else None
            if pkg:
                pkg.write_bytes(b"")
            if vid:
                vid.write_bytes(b"")
            self.wps.append(WallpaperInfo(wid, title, folder, pkg, vid, None, wp_type))

    def _open_dialog(self, initial_paths=None, wallpapers=None):
        # Prevent background thread from racing the test; populate synchronously
        with mock.patch.object(wallpaper_browser.threading, "Thread"):
            dialog = wallpaper_browser.WallpaperBrowserDialog(self.root, initial_paths=initial_paths)
        dialog.withdraw()
        self.addCleanup(lambda: dialog.winfo_exists() and dialog.destroy())
        dialog._populate(self.wps if wallpapers is None else wallpapers)
        return dialog

    def _fake_library(self, count):
        types_ = ("scene", "video", "web", "application")
        folder = self.tmp / "101"
        return [
            WallpaperInfo(
                str(1000 + i), f"Wallpaper {i:04d}", folder,
                self.tmp / f"{i}.pkg" if i % 4 < 2 else None, None, None, types_[i % 4],
            )
            for i in range(count)
        ]

    def _press(self, dialog, *keysyms, state=0):
        """Send keys to the list; a hidden window never has the focus, so call the bound handlers."""
        with mock.patch.object(dialog, "focus_get", return_value=dialog.canvas):
            for keysym in keysyms:
                handler = dialog._on_space if keysym == "space" else dialog._on_move_key
                handler(types.SimpleNamespace(keysym=keysym, state=state))

    def _run_until(self, dialog, condition, timeout=10):
        deadline = time.monotonic() + timeout
        while not condition():
            self.assertLess(time.monotonic(), deadline, "the dialog never got there")
            dialog.update()
            time.sleep(0.005)

    def _drawn_texts(self, dialog):
        canvas = dialog.canvas
        return [canvas.itemcget(i, "text") for i in canvas.find_withtag("row") if canvas.type(i) == "text"]

    def test_multi_select_shift_range_search_persistence_and_confirm(self):
        dialog = self._open_dialog(initial_paths=[self.wps[0].asset_path])
        self.assertEqual(dialog._selected, {0})
        self.assertEqual(dialog.btn_select.text, "Select")
        self.assertEqual(dialog.btn_select.variant, "primary")

        # Shift+Click row 2 selects range 0..2
        dialog._on_row_click(0, types.SimpleNamespace(state=0))  # toggle off 0
        dialog._on_row_click(0, types.SimpleNamespace(state=0))  # toggle on 0, sets _last_clicked=0
        dialog._on_row_click(2, types.SimpleNamespace(state=0x0001))
        self.assertEqual(dialog._selected, {0, 1, 2})
        self.assertEqual(dialog.btn_select.text, "Select 3")

        # Filtering hides other rows without losing their selection
        dialog.search_var.set("Gamma")
        self.assertEqual(dialog._visible, [2])
        self.assertEqual(dialog._selected, {0, 1, 2})
        self.assertEqual(dialog.btn_select.text, "Select 3")
        self.assertIn("2 hidden", dialog.status_label["text"])

        # Pressing Enter while focus is in search_entry must NOT confirm/close
        with mock.patch.object(dialog, "focus_get", return_value=dialog.search_entry):
            dialog._on_return()
        self.assertFalse(dialog.confirmed)
        self.assertTrue(dialog.winfo_exists())

        # Double-clicking while multiple items are selected does not hijack multi-select
        dialog._on_row_double_click(2)
        self.assertFalse(dialog.confirmed)

        # Escape clears non-empty search first without closing
        dialog._on_escape()
        self.assertEqual(dialog.search_var.get(), "")
        self.assertTrue(dialog.winfo_exists())

        # Empty search round-trip preserves Select all before Clear
        dialog.search_var.set("zzz-no-match")
        dialog.search_var.set("Gamma")
        self.assertEqual(dialog.btn_select_all.text, "Deselect shown")

        # Unchecking all pre-selected items allows confirming to clear queue (not dead end)
        dialog._clear_selection()
        self.assertEqual(dialog._selected, set())
        self.assertEqual(dialog.btn_select.text, "Clear queue")
        self.assertEqual(dialog.btn_select.variant, "primary")
        dialog._toggle_select_all()
        self.assertEqual(dialog._selected, {2})

        # Confirm populates selected_items and backward-compatible selected
        dialog._confirm_selection()
        self.assertTrue(dialog.confirmed)
        self.assertEqual(dialog.selected_items, [self.wps[2]])
        self.assertEqual(dialog.selected, self.wps[2])

    def test_browser_works_without_pillow(self):
        with mock.patch.object(wallpaper_browser, "HAS_PILLOW", False), \
                mock.patch.object(wallpaper_browser, "rounded", return_value=None):
            dialog = self._open_dialog()
            dialog._on_row_click(0, types.SimpleNamespace(state=0))
            dialog._on_row_click(1, types.SimpleNamespace(state=0))
            self.assertEqual(dialog._selected, {0, 1})
            self.assertEqual(dialog.btn_select.text, "Select 2")
            # Both check marks are drawn as lines, and no preview is ever asked for
            lines = [i for i in dialog.canvas.find_withtag("row") if dialog.canvas.type(i) == "line"]
            self.assertEqual(len(lines), 2)
            self.assertEqual(self._drawn_texts(dialog).count("No preview"), 4)
            self.assertTrue(dialog._requests.empty())

    def test_large_library_only_draws_the_rows_in_view(self):
        dialog = self._open_dialog(wallpapers=self._fake_library(2000))
        self.assertEqual(len(dialog._visible), 2000)
        seen = set()
        for step in range(21):
            dialog._scroll("moveto", step / 20)
            self.assertLess(len(dialog.canvas.find_all()), 250)
            seen.update(self._drawn_texts(dialog))
        self.assertIn("Wallpaper 0000", seen)
        self.assertIn("Wallpaper 1999", seen)
        # Rows are drawings, not widgets: nothing to run out of
        self.assertEqual(dialog.canvas.winfo_children(), [dialog.message])

    def test_keyboard_moves_scrolls_selects_and_confirms(self):
        dialog = self._open_dialog(wallpapers=self._fake_library(400))
        bound = dialog.canvas.bind()
        for key in ("Up", "Down", "Prior", "Next", "Home", "End"):
            self.assertIn(f"<Key-{key}>", bound)
        self.assertIn("<Key-space>", bound)
        self._press(dialog, "Up")
        self.assertEqual(dialog._cursor, 0)
        self._press(dialog, "End")
        self.assertEqual(dialog._cursor, 399)
        self.assertIn("Wallpaper 0399", self._drawn_texts(dialog))
        self._press(dialog, "Down")
        self.assertEqual(dialog._cursor, 399)
        dialog.canvas.configure(height=10 * dialog._row_pitch)
        self._press(dialog, "Prior")
        self.assertEqual(dialog._cursor, 390)  # a page is what fits, less one row of context
        self._press(dialog, "Next", "Home")
        self.assertEqual((dialog._cursor, dialog.canvas.canvasy(0)), (0, 0))
        for expected in range(1, 60):  # the cursor row stays fully in view all the way
            self._press(dialog, "Down")
            top, row = dialog.canvas.canvasy(0), expected * dialog._row_pitch
            self.assertGreaterEqual(row, top)
            self.assertLessEqual(row + dialog._row_pitch, top + dialog._view_height() + 1)

        # Space toggles, Shift+Space selects the range, rows with nothing to extract are skipped
        self._press(dialog, "Home", "space")
        self.assertEqual(dialog._selected, {0})
        self._press(dialog, "Down", "Down", "space")
        self.assertEqual((dialog._cursor, dialog._selected), (2, {0}))
        self._press(dialog, "Down", "Down", "Down")
        self._press(dialog, "space", state=0x0001)
        self.assertEqual(dialog._selected, {0, 1, 4, 5})
        self._press(dialog, "space")
        self.assertEqual(dialog._selected, {0, 1, 4})

        with mock.patch.object(dialog, "focus_get", return_value=dialog.canvas):
            dialog._on_return()
        self.assertTrue(dialog.confirmed)
        self.assertEqual([wp.workshop_id for wp in dialog.selected_items], ["1000", "1001", "1004"])

    def test_cursor_row_is_outlined_only_while_the_list_has_the_focus(self):
        dialog = self._open_dialog()

        def outlines():
            canvas = dialog.canvas
            return [canvas.itemcget(i, "outline") for i in canvas.find_withtag("row")
                    if canvas.type(i) == "rectangle"]
        self.assertNotIn(wallpaper_browser.TEXT_COLOR, outlines())
        self._press(dialog, "Down")
        self.assertEqual(outlines().count(wallpaper_browser.TEXT_COLOR), 1)

    def test_tab_order_is_search_types_list_footer(self):
        dialog = self._open_dialog()
        main = dialog.list_frame.master
        ring = [w for w in main.winfo_children() if w in (
            dialog.search_box, dialog.type_bar, dialog.list_frame, dialog.btn_select.master)]
        self.assertEqual(
            ring, [dialog.search_box, dialog.type_bar, dialog.list_frame, dialog.btn_select.master])

    def test_mouse_picks_rows_by_position(self):
        dialog = self._open_dialog(wallpapers=self._fake_library(400))
        dialog._scroll("moveto", 100 / 400)
        x, y = dialog._thumb_x() + 5, dialog._row_pitch // 2

        def at(row, x=x, state=0):
            return types.SimpleNamespace(x=x, y=y + row * dialog._row_pitch, state=state)
        dialog.canvas.winfo_id()  # a hidden canvas gets no events until its native window exists
        dialog.canvas.event_generate("<Motion>", x=x, y=y)
        self.assertEqual(dialog.canvas["cursor"], "hand2")
        dialog.canvas.event_generate("<Button-1>", x=x, y=y)
        self.assertEqual((dialog._cursor, dialog._selected), (100, {100}))
        dialog._on_canvas_click(at(2))  # a web wallpaper takes the cursor but can't be picked
        self.assertEqual((dialog._cursor, dialog._selected), (102, {100}))
        dialog._on_pointer(at(2).y)
        self.assertEqual(dialog.canvas["cursor"], "")

        # A second click on the checkbox is a plain click; on the content it picks the wallpaper
        dialog._on_canvas_double_click(at(0, x=dialog._thumb_x() - 1))
        self.assertEqual(dialog._selected, set())
        self.assertFalse(dialog.confirmed)
        dialog._on_canvas_click(at(1))
        dialog._on_canvas_double_click(at(1))
        self.assertTrue(dialog.confirmed)
        self.assertEqual([wp.workshop_id for wp in dialog.selected_items], ["1101"])

    def test_type_filter_combines_with_search_and_keeps_hidden_selection(self):
        odd = WallpaperInfo("105", "Epsilon City", self.tmp, self.tmp / "e.pkg", None, None, "h4x0r type")
        dialog = self._open_dialog(wallpapers=self.wps + [odd])
        self.assertEqual([b.text for b in dialog._type_buttons.values()], ["All", "Scene", "Video", "Web", "Other"])
        dialog._on_row_click(0, types.SimpleNamespace(state=0))

        dialog._type_buttons["Other"].command()
        self.assertEqual(dialog._visible, [4])
        self.assertEqual(dialog._type_buttons["Other"].variant, "secondary")
        self.assertEqual(dialog._type_buttons[None].variant, "ghost")
        self.assertEqual(dialog.btn_select_all.text, "Select shown")
        self.assertIn("1 of 5 shown", dialog.status_label["text"])
        self.assertIn("1 hidden", dialog.status_label["text"])

        dialog.search_var.set("city")
        self.assertEqual(dialog._visible, [4])
        dialog._type_buttons["Video"].command()
        self.assertEqual(dialog._visible, [2])
        dialog._type_buttons["Scene"].command()
        self.assertEqual(dialog._visible, [])
        self.assertEqual(dialog.message.winfo_manager(), "place")
        self._press(dialog, "Down", "End", "space")  # nothing to move over, nothing breaks

        dialog._on_escape()  # clears the search, not the type
        self.assertEqual((dialog._visible, dialog._cursor), ([0, 1], 0))
        self.assertEqual(dialog.message.winfo_manager(), "")
        dialog._type_buttons[None].command()
        self.assertEqual(dialog._visible, [0, 1, 2, 3, 4])
        self.assertEqual(dialog._selected, {0})

    def test_type_filter_is_hidden_when_there_is_only_one_type(self):
        dialog = self._open_dialog(wallpapers=self.wps[:2])
        self.assertEqual(dialog.type_bar.winfo_manager(), "")
        self.assertEqual(dialog.search_box.winfo_manager(), "pack")

    def test_clear_queue_is_offered_only_when_it_would_change_the_queue(self):
        steam, loose = self.wps[0].asset_path, self.tmp / "my_scene.pkg"
        for queue_, label in (([steam], "Clear queue"), ([steam, loose], "Remove from queue")):
            dialog = self._open_dialog(initial_paths=queue_)
            dialog._clear_selection()
            self.assertEqual((dialog.btn_select.text, dialog.btn_select.variant), (label, "primary"))
            dialog._on_return()
            self.assertTrue(dialog.confirmed)
            self.assertEqual(dialog.selected_items, [])

        dialog = self._open_dialog(initial_paths=[loose])
        self.assertEqual((dialog.btn_select.text, dialog.btn_select.variant), ("Select", "disabled"))
        dialog._on_return()
        self.assertFalse(dialog.confirmed)

    def test_enter_does_not_confirm_before_the_scan_ends(self):
        with mock.patch.object(wallpaper_browser.threading, "Thread"):
            dialog = wallpaper_browser.WallpaperBrowserDialog(self.root, [self.wps[0].asset_path])
        dialog.withdraw()
        dialog._on_return()
        self.assertFalse(dialog.confirmed)
        dialog.destroy()

    def test_long_titles_are_cut_to_one_line(self):
        self.wps[0].title = "Very long\nname " * 100_000
        dialog = self._open_dialog()
        cut = self._drawn_texts(dialog)
        cut = next(t for t in cut if t.startswith("Very long name"))
        self.assertTrue(cut.endswith("\u2026"))
        self.assertLessEqual(dialog._title_font.measure(cut), dialog.canvas.winfo_reqwidth())

    def test_scan_result_and_error_reach_the_window(self):
        for scan, check in (
            (mock.Mock(return_value=self.wps), lambda d: len(d._rows) == 4),
            (mock.Mock(side_effect=OSError("disk gone")), lambda d: d.message_detail["text"] == "disk gone"),
        ):
            with mock.patch.object(wallpaper_browser, "find_installed_wallpapers", scan):
                dialog = wallpaper_browser.WallpaperBrowserDialog(self.root)
                dialog.withdraw()
                self._run_until(dialog, lambda d=dialog, fn=check: fn(d))
                dialog.destroy()

    @unittest.skipUnless(wallpaper_browser.HAS_PILLOW, "needs Pillow")
    def test_thumbnails_load_for_the_rows_in_view_and_the_cache_is_bounded(self):
        from PIL import Image
        library = self._fake_library(600)
        good = self.tmp / "preview.jpg"
        Image.new("RGB", (640, 360), "red").save(good)
        broken = self.tmp / "broken.jpg"
        broken.write_bytes(b"not an image")
        for wp in library:
            wp.preview_path = good
        library[0].preview_path = broken

        with mock.patch.object(wallpaper_browser, "find_installed_wallpapers", return_value=library), \
                mock.patch.object(wallpaper_browser, "MAX_CACHED_THUMBNAILS", 30):
            dialog = wallpaper_browser.WallpaperBrowserDialog(self.root)
            dialog.withdraw()
            self.addCleanup(lambda: dialog.winfo_exists() and dialog.destroy())
            self._run_until(dialog, lambda: dialog._rows)
            self.assertLess(len(dialog._asked), 40)  # usable before 600 previews are decoded
            self._run_until(dialog, lambda: dialog._asked <= set(dialog._photos))
            broken_idx = next(i for i, (_t, wp) in enumerate(dialog._rows) if wp is library[0])
            self.assertIsNone(dialog._photos[broken_idx])
            self.assertEqual(self._drawn_texts(dialog).count("No preview"), 1)
            for step in range(1, 11):
                dialog._scroll("moveto", step / 10)
                self._run_until(dialog, lambda: dialog._asked <= set(dialog._photos))
                self.assertLessEqual(len(dialog._photos), 30)

    def test_worker_drops_requests_for_rows_that_left_the_view(self):
        requests, results = wallpaper_browser.queue.SimpleQueue(), wallpaper_browser.queue.SimpleQueue()
        batches = [[(i, self.wps[0]) for i in range(50)], [(99, self.wps[0])], None]

        def load(_wp, _size):
            requests.put(batches.pop(0))  # the user scrolls while a preview is being decoded
        requests.put(batches.pop(0))
        with mock.patch.object(wallpaper_browser, "find_installed_wallpapers", return_value=[]), \
                mock.patch.object(wallpaper_browser, "_load_thumbnail", load):
            wallpaper_browser._browser_worker(requests, results, wallpaper_browser.threading.Event(), (96, 54))
        sent = [results.get_nowait() for _ in range(results.qsize())]
        self.assertEqual([r[:2] for r in sent], [("wallpapers", []), ("thumbnail", 0), ("thumbnail", 99)])

    def test_worker_skips_superseded_queued_batches(self):
        requests, results = wallpaper_browser.queue.SimpleQueue(), wallpaper_browser.queue.SimpleQueue()
        requests.put([(1, self.wps[0]), (2, self.wps[0])])
        requests.put([(3, self.wps[0]), (4, self.wps[0])])
        requests.put([(5, self.wps[0])])
        with mock.patch.object(wallpaper_browser, "find_installed_wallpapers", return_value=[]), \
                mock.patch.object(wallpaper_browser, "_load_thumbnail", side_effect=lambda _w, _s: requests.put(None)):
            wallpaper_browser._browser_worker(requests, results, wallpaper_browser.threading.Event(), (96, 54))
        sent = [results.get_nowait() for _ in range(results.qsize())]
        self.assertEqual([r[:2] for r in sent], [("wallpapers", []), ("thumbnail", 5)])

    @unittest.skipUnless(wallpaper_browser.HAS_PILLOW, "needs Pillow")
    def test_oversized_previews_are_not_decoded(self):
        from PIL import Image
        path = self.tmp / "big.png"
        Image.new("RGB", (40, 20), "red").save(path)
        wp = WallpaperInfo("1", "Big", self.tmp, None, None, path, "scene")
        self.assertEqual(wallpaper_browser._load_thumbnail(wp).size, wallpaper_browser.THUMB_SIZE)
        with mock.patch.object(wallpaper_browser, "MAX_PREVIEW_PIXELS", 799):
            self.assertIsNone(wallpaper_browser._load_thumbnail(wp))

    def test_closed_dialog_is_released_and_its_thread_ends(self):
        before = set(wallpaper_browser.threading.enumerate())
        with mock.patch.object(wallpaper_browser, "find_installed_wallpapers", return_value=self.wps):
            dialog = wallpaper_browser.WallpaperBrowserDialog(self.root)
            dialog.withdraw()
            ref = weakref.ref(dialog)
            self._run_until(dialog, lambda: ref()._rows)
            workers = set(wallpaper_browser.threading.enumerate()) - before
            dialog._type_buttons["Video"].command()
            dialog.search_var.set("gamma")
            # Their finalizers call Tcl, so they must go on this thread and not wait for the gc
            tk_refs = [weakref.ref(o) for o in (
                dialog.search_var, dialog._title_font, dialog._detail_font, *dialog._check_images,
                *(b._image for b in (*dialog._type_buttons.values(), dialog.btn_select, dialog.btn_clear)),
            ) if o is not None]
            gc.disable()
            self.addCleanup(gc.enable)
            dialog.destroy()
            self.assertEqual([r() for r in tk_refs if r() is not None], [])
            del dialog
        for worker in workers:
            worker.join(5)
            self.assertFalse(worker.is_alive())
        self.root.update()
        gc.collect()
        self.assertIsNone(ref())


if __name__ == "__main__":
    unittest.main()
