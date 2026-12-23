"""Tests for v1.5.0 features (recent sort, main-only, keep-audio, desktop wallpaper) and D5/D7/D8/D9 fixes."""

import errno
import gc
import io
import json
import os
import sys
import tempfile
import time
import tkinter as tk
import unittest
import weakref
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from builders import mip, pkg_bytes, tex_bytes  # noqa: E402
from wallpaper_engine_extractor import (  # noqa: E402
    __main__ as cli,
    desktop_wallpaper,
    extractor,
    gui,
    steam_finder,
    tex_parser as tp,
    theme,
    wallpaper_browser,
)

RGBA_64 = tex_bytes(size=(64, 64), images=[[mip(64, 64, b"\x10\x20\x30\xff" * (64 * 64))]])
RGBA_4 = tex_bytes(size=(4, 4), images=[[mip(4, 4, b"\xaa\xbb\xcc\xff" * 16)]])
MP4_BYTES = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 20
WEBP_BYTES = b"RIFF\x10\x00\x00\x00WEBP" + b"\x00" * 8


class MainOnlyAndKeepAudioTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def _make_scene_folder(self, name: str, title: str, entries: dict[str, bytes]) -> Path:
        folder = self.tmp / name
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "project.json").write_text(json.dumps({"title": title, "type": "scene"}), encoding="utf-8")
        pkg = folder / "scene.pkg"
        pkg.write_bytes(pkg_bytes(entries))
        return pkg

    def test_keep_audio_preserves_audio_and_tracks_marker_options(self):
        pkg = self._make_scene_folder("101", "Music Scene", {
            "scene.json": b"{}",
            "materials/bg.tex": RGBA_64,
            "sounds/theme.mp3": b"ID3audio",
            "sounds/rain.ogg": b"OggSaudio",
            "shaders/fx.frag": b"void main(){}",
        })
        out = self.tmp / "out_audio"
        paths = extractor.extract_package(
            pkg, out, cleanup_non_images=True, keep_audio=True, log_callback=lambda _: None
        )
        names = sorted(p.relative_to(out.resolve()).as_posix() for p in paths)
        self.assertIn("sounds/theme.mp3", names)
        self.assertIn("sounds/rain.ogg", names)
        self.assertNotIn("shaders/fx.frag", names)
        self.assertNotIn("scene.json", names)
        self.assertTrue(extractor.is_extracted(pkg, out, cleanup_non_images=True, keep_audio=True))
        self.assertFalse(extractor.is_extracted(pkg, out, cleanup_non_images=True, keep_audio=False))

        # Default options omit keep_audio/main_only so v1.4.0 markers remain compatible
        out_default = self.tmp / "out_default"
        extractor.extract_package(pkg, out_default, cleanup_non_images=True, log_callback=lambda _: None)
        marker = json.loads((out_default / extractor.MARKER_NAME).read_text(encoding="utf-8"))
        self.assertNotIn("keep_audio", marker["options"])
        self.assertNotIn("main_only", marker["options"])
        self.assertFalse((out_default / "sounds/theme.mp3").exists())

    def test_main_only_saves_only_the_main_wallpaper_image(self):
        pkg = self._make_scene_folder("102", "Clean Background", {
            "scene.json": b"{}",
            "materials/bg.tex": RGBA_64,
            "materials/fx_particle.tex": RGBA_4,
            "sounds/bgm.mp3": b"ID3audio",
        })
        out = self.tmp / "out_main"
        paths = extractor.extract_package(pkg, out, cleanup_non_images=True, main_only=True, log_callback=lambda _: None)
        self.assertEqual(len(paths), 1)
        self.assertEqual(paths[0].parent, out.resolve())
        self.assertTrue(paths[0].name.startswith("Clean Background."))
        self.assertFalse((out / "materials").exists())
        self.assertFalse((out / "sounds").exists())
        self.assertTrue(extractor.is_extracted(pkg, out, cleanup_non_images=True, main_only=True))
        self.assertFalse(extractor.is_extracted(pkg, out, cleanup_non_images=True, main_only=False))

    def test_main_only_falls_back_to_embedded_video_and_tiny_textures(self):
        mp4_tex = tex_bytes(size=(4, 4), images=[[mip(4, 4, MP4_BYTES)]], container="TEXB0004", mp4=True)
        pkg_vid = self._make_scene_folder("103", "Phone Loop", {"scene.json": b"{}", "materials/loop.tex": mp4_tex})
        out_vid = self.tmp / "out_mp4"
        paths = extractor.extract_package(pkg_vid, out_vid, main_only=True, log_callback=lambda _: None)
        self.assertEqual([p.name for p in paths], ["Phone Loop.mp4"])
        self.assertEqual(paths[0].read_bytes(), MP4_BYTES)

        pkg_tiny = self._make_scene_folder("104", "Tiny Icon", {"materials/fx_dot.tex": RGBA_4})
        out_tiny = self.tmp / "out_tiny"
        paths_tiny = extractor.extract_package(pkg_tiny, out_tiny, main_only=True, log_callback=lambda _: None)
        self.assertEqual(len(paths_tiny), 1)
        self.assertTrue(paths_tiny[0].name.startswith("Tiny Icon."))

    def test_main_only_rejects_disabled_tex_conversion(self):
        pkg = self._make_scene_folder("105", "No Tex", {"materials/bg.tex": RGBA_64})
        with self.assertRaisesRegex(ValueError, "main_only"):
            extractor.extract_package(pkg, self.tmp / "out", extract_tex=False, main_only=True)

    def test_cli_main_only_and_keep_audio_flags(self):
        pkg = self._make_scene_folder("106", "CLI Scene", {
            "scene.json": b"{}",
            "materials/bg.tex": RGBA_64,
            "sounds/track.mp3": b"ID3audio",
        })
        out_audio = self.tmp / "cli_audio"
        out_main = self.tmp / "cli_main"

        def run_argv(*argv):
            stdout, stderr = io.StringIO(), io.StringIO()
            with mock.patch.object(sys, "argv", ["wallpaper-engine-extractor", *map(str, argv)]), \
                    mock.patch.object(sys, "stdout", stdout), mock.patch.object(sys, "stderr", stderr):
                try:
                    cli.main()
                    rc = 0
                except SystemExit as e:
                    rc = e.code if isinstance(e.code, int) else 1
            return rc, stdout.getvalue(), stderr.getvalue()

        rc, _out, err = run_argv(pkg, "-o", out_audio, "--keep-audio")
        self.assertEqual(rc, 0, err)
        self.assertTrue((out_audio / "sounds/track.mp3").is_file())

        rc, _out, err = run_argv(pkg, "-o", out_main, "--main-only")
        self.assertEqual(rc, 0, err)
        visible = [p.name for p in out_main.iterdir() if p.name != extractor.MARKER_NAME]
        self.assertEqual(len(visible), 1)
        self.assertTrue(visible[0].startswith("CLI Scene."))

        rc, _out, err = run_argv(pkg, "-o", self.tmp / "cli_bad", "--main-only", "--no-tex-convert")
        self.assertEqual(rc, 1)
        self.assertIn("--main-only cannot be combined with --no-tex-convert", err)


class DesktopWallpaperTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def test_pick_wallpaper_image_prefers_top_level_static_image(self):
        nested = self.tmp / "materials/big.png"
        nested.parent.mkdir(parents=True)
        nested.write_bytes(b"x" * 500)
        main = self.tmp / "My Wallpaper.png"
        main.write_bytes(b"x" * 100)
        video = self.tmp / "clip.mp4"
        video.write_bytes(MP4_BYTES)

        self.assertEqual(desktop_wallpaper.pick_wallpaper_image([nested, main]), main)
        self.assertEqual(desktop_wallpaper.pick_wallpaper_image([nested]), nested)
        self.assertIsNone(desktop_wallpaper.pick_wallpaper_image([video]))
        self.assertIsNone(desktop_wallpaper.pick_wallpaper_image([]))

    def test_set_desktop_wallpaper_validation(self):
        with self.assertRaises(FileNotFoundError):
            desktop_wallpaper.set_desktop_wallpaper(self.tmp / "missing.png")
        vid = self.tmp / "clip.mp4"
        vid.write_bytes(MP4_BYTES)
        with self.assertRaises(ValueError):
            desktop_wallpaper.set_desktop_wallpaper(vid)

    def test_set_desktop_wallpaper_windows(self):
        img = self.tmp / "bg.png"
        img.write_bytes(b"\x89PNG\r\n\x1a\n")
        fake_windll = mock.MagicMock()
        fake_windll.user32.SystemParametersInfoW.return_value = 1
        with mock.patch.object(desktop_wallpaper.sys, "platform", "win32"), \
                mock.patch.object(desktop_wallpaper.ctypes, "windll", fake_windll, create=True):
            result = desktop_wallpaper.set_desktop_wallpaper(img)
        self.assertEqual(result, img.resolve())
        fake_windll.user32.SystemParametersInfoW.assert_called_once_with(20, 0, str(img.resolve()), 3)

        fake_windll.user32.SystemParametersInfoW.return_value = 0
        with mock.patch.object(desktop_wallpaper.sys, "platform", "win32"), \
                mock.patch.object(desktop_wallpaper.ctypes, "windll", fake_windll, create=True), \
                self.assertRaises(OSError):
            desktop_wallpaper.set_desktop_wallpaper(img)

    def test_set_desktop_wallpaper_macos_passes_path_via_argv(self):
        img = self.tmp / "my 'cool' wallpaper.png"
        img.write_bytes(b"\x89PNG\r\n\x1a\n")
        ok = mock.Mock(returncode=0, stdout="", stderr="")
        with mock.patch.object(desktop_wallpaper.sys, "platform", "darwin"), \
                mock.patch.object(desktop_wallpaper.subprocess, "run", return_value=ok) as run:
            desktop_wallpaper.set_desktop_wallpaper(img)
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[0], "osascript")
        self.assertEqual(cmd[-1], str(img.resolve()))
        self.assertFalse(run.call_args.kwargs.get("shell", False))

        # Also verify paths containing double quotes (invalid on NTFS) are passed via argv, never interpolated
        quoted = Path('/tmp/quote "and" space.png')
        with mock.patch.object(desktop_wallpaper.sys, "platform", "darwin"), \
                mock.patch.object(desktop_wallpaper.os.path, "isfile", return_value=True), \
                mock.patch.object(Path, "resolve", return_value=quoted), \
                mock.patch.object(desktop_wallpaper.subprocess, "run", return_value=ok) as run_q:
            desktop_wallpaper.set_desktop_wallpaper(quoted)
        self.assertEqual(run_q.call_args.args[0][-1], str(quoted))

    def test_set_desktop_wallpaper_linux_backends(self):
        img = self.tmp / "bg.png"
        img.write_bytes(b"\x89PNG\r\n\x1a\n")
        ok = mock.Mock(returncode=0, stdout="", stderr="")
        with mock.patch.object(desktop_wallpaper.sys, "platform", "linux"), \
                mock.patch.dict(os.environ, {"XDG_CURRENT_DESKTOP": "GNOME", "XDG_SESSION_DESKTOP": ""}, clear=False), \
                mock.patch.object(desktop_wallpaper.shutil, "which", side_effect=lambda x: "/usr/bin/gsettings" if x == "gsettings" else None), \
                mock.patch.object(desktop_wallpaper.subprocess, "run", return_value=ok) as run:
            desktop_wallpaper.set_desktop_wallpaper(img)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args_list[0].args[0][:3], ["gsettings", "set", "org.gnome.desktop.background"])

        with mock.patch.object(desktop_wallpaper.sys, "platform", "linux"), \
                mock.patch.dict(os.environ, {"XDG_CURRENT_DESKTOP": "Unknown", "XDG_SESSION_DESKTOP": ""}, clear=False), \
                mock.patch.object(desktop_wallpaper.shutil, "which", return_value=None), \
                self.assertRaises(OSError):
            desktop_wallpaper.set_desktop_wallpaper(img)


class HardeningDebtTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def test_d5_concurrent_staging_uses_per_pid_dirs_and_sweeps_only_dead_pids(self):
        dest = self.tmp / "My Wallpaper"
        with mock.patch.object(extractor.os, "getpid", return_value=11111), \
                extractor.staging_folder(dest) as stage1:
            with mock.patch.object(extractor.os, "getpid", return_value=22222), \
                    mock.patch.object(extractor, "_pid_alive", side_effect=lambda p: p == 11111), \
                    extractor.staging_folder(dest) as stage2:
                self.assertNotEqual(stage1, stage2)
                self.assertTrue(stage1.is_dir())
                self.assertTrue(stage2.is_dir())

        # Create one stale dead-PID leftover and one legacy leftover; both must be swept
        prefix = stage1.name.rsplit("-", 1)[0]
        dead = self.tmp / f"{prefix}-dead"
        legacy = self.tmp / prefix
        for d in (dead, legacy):
            d.mkdir()
            (d / "stale").write_text("x", encoding="utf-8")
        with mock.patch.object(extractor, "_pid_alive", return_value=False), \
                extractor.staging_folder(dest):
            self.assertFalse(dead.exists())
            self.assertFalse(legacy.exists())

    def test_d7_embedded_image_magic_validation_and_webp(self):
        # Garbage claiming to be PNG, JPG, BMP or GIF must be rejected
        for fif in (0, 2, 13, 25):
            tex = tex_bytes(size=(4, 4), images=[[mip(4, 4, b"not a valid image payload")]], fif=fif)
            path = self.tmp / f"bad_{fif}.tex"
            path.write_bytes(tex)
            out = self.tmp / f"out_bad_{fif}"
            with self.subTest(fif=fif), self.assertRaisesRegex(ValueError, "damaged or not an image"):
                tp.extract_tex_file(path, out)
            self.assertFalse(out.exists())

        # Valid WebP embedded payload gets .webp extension
        webp_tex = tex_bytes(size=(4, 4), images=[[mip(4, 4, WEBP_BYTES)]], fif=13)
        webp_path = self.tmp / "good_webp.tex"
        webp_path.write_bytes(webp_tex)
        extracted = tp.extract_tex_file(webp_path, self.tmp / "out_webp")
        self.assertEqual([p.name for p in extracted], ["good_webp.webp"])

    def test_d7_loose_tex_refuses_symlink_escape(self):
        outside = self.tmp / "outside.txt"
        outside.write_text("keep-me", encoding="utf-8")
        out = self.tmp / "out_link"
        out.mkdir()
        ext = ".png" if tp.HAS_PILLOW else ".bmp"
        link = out / f"trap{ext}"
        try:
            link.symlink_to(outside)
        except OSError:
            self.skipTest("symlinks not permitted")
        tex_path = self.tmp / "trap.tex"
        tex_path.write_bytes(RGBA_4)
        with self.assertRaisesRegex(ValueError, "link in the output folder"):
            tp.extract_tex_file(tex_path, out)
        self.assertEqual(outside.read_text(encoding="utf-8"), "keep-me")

    def test_d8_font_fallback_picks_first_installed_family(self):
        self.assertEqual(theme._pick_font(theme.FONT_FALLBACKS, {"DejaVu Sans", "fixed"}, "TkDefaultFont"), "DejaVu Sans")
        self.assertEqual(theme._pick_font(theme.FONT_FALLBACKS, {"fixed"}, "TkDefaultFont"), "TkDefaultFont")
        self.assertEqual(theme._pick_font(theme.MONO_FALLBACKS, {"liberation mono"}, "TkFixedFont"), "liberation mono")

    def test_d9_say_distinguishes_enospc_from_broken_pipe(self):
        class BrokenStream:
            def __init__(self, exc):
                self.exc = exc

            def write(self, _text):
                raise self.exc

        with mock.patch.object(sys, "stdout", BrokenStream(BrokenPipeError(errno.EPIPE, "Broken pipe"))), \
                self.assertRaises(cli.OutputClosed):
            cli.say("hello")

        with mock.patch.object(sys, "stdout", BrokenStream(OSError(errno.EINVAL, "Invalid argument"))), \
                self.assertRaises(cli.OutputClosed):
            cli.say("hello")

        enospc = OSError(errno.ENOSPC, "No space left on device")
        stderr = io.StringIO()
        with mock.patch.object(sys, "stdout", BrokenStream(enospc)), \
                mock.patch.object(sys, "stderr", stderr), \
                self.assertRaises(SystemExit) as cm:
            cli.run_command(lambda: cli.say("hello"))
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("No space left on device", stderr.getvalue())


class GuiV15Tests(unittest.TestCase):
    def setUp(self):
        try:
            tk.Tk().destroy()
        except tk.TclError as e:
            self.skipTest(f"no display: {e}")
        gc.collect()
        self.app = gui.App()
        self.app.withdraw()
        self.addCleanup(self.app.destroy)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def _wait(self, condition, timeout=20):
        deadline = time.monotonic() + timeout
        while not condition():
            self.assertLess(time.monotonic(), deadline, "the window never got there")
            self.app.update()
            time.sleep(0.005)

    def test_gui_main_only_keep_audio_and_set_wallpaper_button(self):
        folder = self.tmp / "123"
        folder.mkdir()
        (folder / "project.json").write_text(json.dumps({"title": "Sunset", "type": "scene"}), encoding="utf-8")
        (folder / "scene.pkg").write_bytes(pkg_bytes({
            "scene.json": b"{}",
            "materials/bg.tex": RGBA_64,
            "sounds/bgm.mp3": b"ID3audio",
        }))
        out = self.tmp / "out"
        self.app.output_path_var.set(str(out))
        self.app.set_input(folder)

        # Checkbox state sync: main_only disables cleanup + keep_audio
        self.app.main_only_var.set(True)
        self.assertEqual(str(self.app.chk_cleanup["state"]), "disabled")
        self.assertEqual(str(self.app.chk_keep_audio["state"]), "disabled")

        self.app.update_idletasks()
        width_before = self.app.winfo_reqwidth()
        self.app.btn_run.command()
        self._wait(lambda: not self.app.is_running)

        self.assertTrue(self.app.btn_open.winfo_manager())
        self.assertTrue(self.app.btn_set_wallpaper.winfo_manager())
        self.assertIsNotNone(self.app.main_image_path)
        self.assertEqual(self.app.main_image_path.parent, (out / "Sunset").resolve())
        self.assertFalse((out / "Sunset/materials").exists())

        # Showing Set wallpaper must never stretch the window wider
        self.app.update_idletasks()
        self.assertEqual(self.app.winfo_reqwidth(), width_before)

        with mock.patch.object(gui, "set_desktop_wallpaper", return_value=self.app.main_image_path) as set_wp:
            self.app.btn_set_wallpaper.command()
        set_wp.assert_called_once_with(self.app.main_image_path)
        self.assertEqual(self.app.btn_set_wallpaper.text, "Wallpaper set")

        # Switching to Keep audio extracts the mp3 too
        self.app.main_only_var.set(False)
        self.app.keep_audio_var.set(True)
        self.assertEqual(str(self.app.chk_keep_audio["state"]), "normal")
        self.app.btn_run.command()
        self._wait(lambda: not self.app.is_running)
        self.assertTrue((out / "Sunset/sounds/bgm.mp3").is_file())

    def test_find_in_steam_sort_recent_preserves_selection_and_frees_resources(self):
        wps = [
            steam_finder.WallpaperInfo("101", "Alpha Old", self.tmp, self.tmp / "a.pkg", None, None, "scene", mtime=100.0),
            steam_finder.WallpaperInfo("102", "Beta Mid", self.tmp, self.tmp / "b.pkg", None, None, "scene", mtime=200.0),
            steam_finder.WallpaperInfo("103", "Gamma New", self.tmp, self.tmp / "c.pkg", None, None, "video", mtime=300.0),
            steam_finder.WallpaperInfo("104", "Delta Web", self.tmp, None, None, None, "web", mtime=999.0),
        ]
        with mock.patch.object(wallpaper_browser.threading, "Thread"):
            dialog = wallpaper_browser.WallpaperBrowserDialog(self.app)
        dialog.withdraw()
        self.addCleanup(lambda: dialog.winfo_exists() and dialog.destroy())
        dialog._populate(wps)

        # Default is A-Z, extractable first
        self.assertEqual([dialog._rows[i][1].title for i in dialog._visible],
                         ["Alpha Old", "Beta Mid", "Gamma New", "Delta Web"])
        dialog._on_row_click(0)  # select Alpha Old
        self.assertEqual([dialog._rows[i][1].title for i in dialog._selected], ["Alpha Old"])

        # Toggle to Recent: newest extractable first, web stays at the bottom, selection preserved
        dialog.btn_sort.command()
        self.assertEqual(dialog.btn_sort.text, "Sort: Recent")
        self.assertEqual([dialog._rows[i][1].title for i in dialog._visible],
                         ["Gamma New", "Beta Mid", "Alpha Old", "Delta Web"])
        self.assertEqual([dialog._rows[i][1].title for i in dialog._selected], ["Alpha Old"])

        # Toggle back to A-Z
        dialog.btn_sort.command()
        self.assertEqual(dialog.btn_sort.text, "Sort: A\u2013Z")
        self.assertEqual([dialog._rows[i][1].title for i in dialog._visible],
                         ["Alpha Old", "Beta Mid", "Gamma New", "Delta Web"])

        # Ensure btn_sort image is released cleanly on destroy (Tcl 9 GC safety)
        sort_img_ref = weakref.ref(dialog.btn_sort._image) if dialog.btn_sort._image is not None else None
        dialog.destroy()
        if sort_img_ref is not None:
            self.assertIsNone(sort_img_ref())


if __name__ == "__main__":
    unittest.main()
