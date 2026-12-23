"""Tests for cross-platform drop/batch helpers, main window batch flow, and multi-select Steam browser."""

import json
import sys
import tempfile
import time
import tkinter as tk
import types
import unittest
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


class ResolveAndPlanTests(unittest.TestCase):
    """Pure tests (no display required) for multi-input resolution and duplicate-title disambiguation."""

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

    def test_plan_batch_outputs_disambiguates_duplicate_titles_case_insensitively(self):
        wp1 = self._make_wallpaper("101", "Night Sky")
        wp2 = self._make_wallpaper("102", "night sky")
        wp3 = self._make_wallpaper("103", "Night Sky")
        out_root = self.root / "out"

        jobs = gui.plan_batch_outputs([wp1 / "scene.pkg", wp2 / "scene.pkg", wp3 / "scene.pkg"], out_root)
        names = [out.name for _inp, out in jobs]
        self.assertEqual(names, ["Night Sky", "night sky (102)", "Night Sky (103)"])
        self.assertEqual(len({n.casefold() for n in names}), 3)

    def test_plan_batch_outputs_falls_back_to_numeric_suffix_when_parent_also_collides(self):
        a = self.root / "same" / "a" / "same" / "scene.pkg"
        b = self.root / "same" / "b" / "same" / "scene.pkg"
        a.parent.mkdir(parents=True)
        b.parent.mkdir(parents=True)
        a.write_bytes(b"")
        b.write_bytes(b"")
        jobs = gui.plan_batch_outputs([a, b], self.root / "out")
        self.assertEqual([out.name for _inp, out in jobs], ["scene", "scene (same)"])

        c = self.root / "same" / "c" / "same" / "scene.pkg"
        c.parent.mkdir(parents=True)
        c.write_bytes(b"")
        jobs3 = gui.plan_batch_outputs([a, b, c], self.root / "out")
        self.assertEqual([out.name for _inp, out in jobs3], ["scene", "scene (same)", "scene (2)"])


class MainWindowTests(unittest.TestCase):
    def setUp(self):
        try:
            tk.Tk().destroy()
        except tk.TclError as e:
            self.skipTest(f"no display: {e}")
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

        jobs = gui.plan_batch_outputs(self.app.input_paths, out_root)
        run_key = tuple(self.app.input_paths)
        self.app.extracting = run_key
        self.app.run_batch_extraction(run_key, out_root, jobs, cleanup=True)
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
        clean_jobs = gui.plan_batch_outputs(self.app.input_paths, out_root)
        clean_key = tuple(self.app.input_paths)
        self.app.extracting = clean_key
        self.app.run_batch_extraction(clean_key, out_root, clean_jobs, cleanup=True)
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


class WallpaperBrowserDialogTests(unittest.TestCase):
    def setUp(self):
        try:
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

    def _open_dialog(self, initial_paths=None):
        # Prevent background thread from racing the test; populate synchronously
        with mock.patch.object(wallpaper_browser.threading, "Thread"):
            dialog = wallpaper_browser.WallpaperBrowserDialog(self.root, initial_paths=initial_paths)
        dialog.withdraw()
        self.addCleanup(lambda: dialog.winfo_exists() and dialog.destroy())
        dialog._populate(self.wps, [None] * len(self.wps))
        return dialog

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


if __name__ == "__main__":
    unittest.main()
