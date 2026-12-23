"""The command line, the video copy and Steam library discovery, run in-process.

test_extractor.py already runs main.py as a subprocess for the folder flows. These call main()
directly: faster, and the lines they run show up in a coverage report.
"""

import contextlib
import io
import json
import sys
import tempfile
import types
import unittest
from importlib import metadata
from pathlib import Path
from unittest import mock

from builders import mip, pkg_bytes, tex_bytes
from wallpaper_engine_extractor import __main__ as cli
from wallpaper_engine_extractor import steam_finder
from wallpaper_engine_extractor.video_extractor import extract_video_file

MP4_BYTES = b"\0\0\0\x18ftypisom" + b"\0" * 20
RGBA_TEX = tex_bytes(size=(2, 2), images=[[mip(2, 2, b"\x10\x20\x30\xff" * 4)]])
GOOD_PKG = pkg_bytes({"a.tex": RGBA_TEX})


class TempDirCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # Resolved like the CLI resolves its input (Windows temp dirs can be 8.3 short names)
        self.tmp = Path(tmp.name).resolve()

    def wallpaper(self, rel, title=None, files=None, wp_type="scene"):
        folder = self.tmp / "library" / rel
        folder.mkdir(parents=True)
        if title is not None:
            (folder / "project.json").write_text(json.dumps({"title": title, "type": wp_type}))
        for name, data in (files or {}).items():
            (folder / name).write_bytes(data)
        return folder


class CliTest(TempDirCase):
    def run_cli(self, *args):
        """Run main() with these arguments. Returns (exit code, everything it printed)."""
        printed = io.StringIO()
        code = 0
        with mock.patch.object(sys, "argv", ["wallpaper-engine-extractor", *map(str, args)]), \
                contextlib.redirect_stdout(printed), contextlib.redirect_stderr(printed):
            try:
                cli.main()
            except SystemExit as e:
                code = e.code or 0
        return code, printed.getvalue()

    def test_single_tex_is_converted_next_to_itself(self):
        tex = self.tmp / "a.tex"
        tex.write_bytes(RGBA_TEX)
        code, out = self.run_cli(tex)
        self.assertEqual(code, 0, out)
        self.assertTrue(list(self.tmp.glob("a.[bp][mn][pg]")), out)  # .png with Pillow, .bmp without
        self.assertIn(f"Done! Output: {self.tmp}", out)

    def test_single_video_is_copied_to_the_output_folder(self):
        video = self.tmp / "CLIP.WEBM"  # the extension check ignores case
        video.write_bytes(MP4_BYTES)
        code, out = self.run_cli(video, "-o", self.tmp / "out" / "nested")
        self.assertEqual(code, 0, out)
        self.assertEqual((self.tmp / "out/nested/CLIP.WEBM").read_bytes(), MP4_BYTES)
        self.assertIn("Created: CLIP.WEBM", out)

    def test_unsupported_and_damaged_files_exit_1_with_a_message(self):
        notes = self.tmp / "notes.txt"
        notes.write_bytes(b"hi")
        damaged = self.tmp / "scene.pkg"
        damaged.write_bytes(b"not a package at all")
        for path, message in ((notes, "Unsupported file format"), (damaged, "Not a Wallpaper Engine package")):
            code, out = self.run_cli(path, "-o", self.tmp / "out")
            self.assertEqual(code, 1, out)
            self.assertIn(message, out)
            self.assertNotIn("Traceback", out)
        self.assertFalse((self.tmp / "out").exists())  # nothing half-written is left behind

    def test_batch_keeps_going_after_a_failure_and_exits_1(self):
        self.wallpaper("111", "Good", {"scene.pkg": GOOD_PKG})
        self.wallpaper("222", "Broken", {"scene.pkg": b"not a package at all"})
        self.wallpaper("333", "Also Good", {"clip.mp4": MP4_BYTES}, wp_type="video")
        out_dir = self.tmp / "out"
        code, out = self.run_cli(self.tmp / "library", "-o", out_dir)
        self.assertEqual(code, 1, out)
        self.assertIn("Error during extraction of Broken: Not a Wallpaper Engine package", out)
        self.assertIn("Extracted 2 of 3 wallpaper(s)", out)
        self.assertEqual(sorted(d.name for d in out_dir.iterdir()), ["Also Good", "Good"])

    def test_folder_with_nothing_to_extract_exits_1(self):
        (self.tmp / "empty").mkdir()
        code, out = self.run_cli(self.tmp / "empty")
        self.assertEqual(code, 1)
        self.assertIn("No wallpaper (.pkg, video or .tex) found", out)

        ghost = self.wallpaper("444", "Ghost")  # a project.json, but its package is gone
        code, out = self.run_cli(ghost)
        self.assertEqual(code, 1)
        self.assertIn('"Ghost" can\'t be extracted: no .pkg or video found', out)

    def test_same_title_in_same_named_folders_is_numbered(self):
        # The workshop id normally tells duplicates apart; here it can't, so they are numbered
        for parent in ("a", "b", "c"):
            self.wallpaper(f"{parent}/Same", "Same", {"scene.pkg": GOOD_PKG})
        out_dir = self.tmp / "out"
        code, out = self.run_cli(self.tmp / "library", "-o", out_dir)
        self.assertEqual(code, 0, out)
        self.assertEqual(sorted(d.name for d in out_dir.iterdir()), ["Same", "Same (2)", "Same (3)"])

    def test_list_wallpapers(self):
        with mock.patch.object(steam_finder, "find_workshop_content_dirs", return_value=[]):
            code, out = self.run_cli("--list-wallpapers")
        self.assertEqual((code, out.strip()), (0, "No Wallpaper Engine workshop items found."))

        scene = self.wallpaper("111", "Night City", {"scene.pkg": GOOD_PKG})
        self.wallpaper("222", "Clock", {"index.html": b"<html></html>"}, wp_type="web")
        with mock.patch.object(steam_finder, "find_workshop_content_dirs", return_value=[self.tmp / "library"]):
            code, out = self.run_cli("--list-wallpapers")
        self.assertEqual(code, 0, out)
        self.assertIn("Found 2 wallpaper(s):", out)
        self.assertIn(f"[111] Night City (scene)\n    {scene / 'scene.pkg'}", out)
        self.assertIn("[222] Clock (web)\n    No extractable asset found", out)

    def test_gui_is_opened_with_no_arguments_or_with_the_gui_flag(self):
        for args, expected in (((), ()), (("--gui",), (None,)), (("--gui", "scene.pkg"), (Path("scene.pkg"),))):
            with mock.patch.object(cli, "_launch_gui") as gui, mock.patch.object(cli, "run_cli") as run:
                self.run_cli(*args)
            gui.assert_called_once_with(*expected)
            run.assert_not_called()

    def test_version_falls_back_to_the_installed_package_then_unknown(self):
        self.assertRegex(cli.package_version(), r"^\d+\.\d+\.\d+$")  # from assets/version_info.txt
        with mock.patch.object(Path, "read_text", side_effect=OSError):  # a wheel has no assets/ folder
            with mock.patch.object(cli.metadata, "version", return_value="9.9.9"):
                self.assertEqual(cli.package_version(), "9.9.9")
            with mock.patch.object(cli.metadata, "version", side_effect=metadata.PackageNotFoundError):
                self.assertEqual(cli.package_version(), "unknown")


class VideoTest(TempDirCase):
    def test_copy_into_a_new_output_folder(self):
        video = self.tmp / "clip.mp4"
        video.write_bytes(MP4_BYTES)
        logs = []
        copied = extract_video_file(video, self.tmp / "out" / "deep", log_callback=logs.append)
        self.assertEqual(copied, self.tmp / "out/deep/clip.mp4")
        self.assertEqual(copied.read_bytes(), MP4_BYTES)
        self.assertEqual(logs, ["Copying video wallpaper: clip.mp4..."])

    def test_same_folder_does_not_copy_the_file_onto_itself(self):
        video = self.tmp / "clip.mp4"
        video.write_bytes(MP4_BYTES)
        logs = []
        for output_dir in (None, self.tmp):
            self.assertEqual(extract_video_file(video, output_dir, log_callback=logs.append), video)
        self.assertEqual(logs, ["Video wallpaper already in output location: clip.mp4"] * 2)
        self.assertEqual(video.read_bytes(), MP4_BYTES)

    def test_missing_or_unsupported_file_is_rejected(self):
        with self.assertRaises(FileNotFoundError):
            extract_video_file(self.tmp / "nope.mp4")
        other = self.tmp / "clip.avi"
        other.write_bytes(b"RIFF")
        with self.assertRaisesRegex(ValueError, "Unsupported video format: .avi"):
            extract_video_file(other, self.tmp / "out")
        self.assertFalse((self.tmp / "out").exists())


class LibraryDiscoveryTest(TempDirCase):
    def content_dir(self, library: Path) -> Path:
        path = library / "steamapps/workshop/content" / steam_finder.WALLPAPER_ENGINE_APP_ID
        path.mkdir(parents=True)
        return path

    def test_extra_libraries_are_read_from_libraryfolders_vdf(self):
        steam, second = self.tmp / "Steam", self.tmp / "Second Library"
        expected = [self.content_dir(steam), self.content_dir(second)]

        def vdf_path(path):  # Steam doubles the backslashes of Windows paths
            return str(path).replace("\\", "\\\\")

        (steam / "steamapps/libraryfolders.vdf").write_text(
            '"libraryfolders"\n{\n'
            f'\t"0"\n\t{{\n\t\t"path"\t\t"{vdf_path(steam)}"\n\t}}\n'
            f'\t"1"\n\t{{\n\t\t"path"\t\t"{vdf_path(second)}"\n\t}}\n'
            f'\t"2"\n\t{{\n\t\t"path"\t\t"{vdf_path(self.tmp / "unplugged drive")}"\n\t}}\n'
            '}\n', encoding="utf-8")
        with mock.patch.object(steam_finder, "find_steam_install_paths", return_value=[steam]):
            self.assertEqual(steam_finder.find_workshop_content_dirs(), expected)

    def test_steam_without_a_vdf_or_a_workshop_folder(self):
        steam = self.tmp / "Steam"
        steam.mkdir()
        self.assertEqual(steam_finder._parse_library_folders(steam), [steam])
        with mock.patch.object(steam_finder, "find_steam_install_paths", return_value=[steam]):
            self.assertEqual(steam_finder.find_workshop_content_dirs(), [])

    def test_default_install_paths_per_platform(self):
        home = self.tmp / "home"
        with mock.patch.object(Path, "home", return_value=home):
            with mock.patch.object(steam_finder.platform, "system", return_value="Windows"):
                self.assertEqual(steam_finder._default_steam_paths(),
                                 [Path("C:/Program Files (x86)/Steam"), Path("C:/Program Files/Steam")])
            with mock.patch.object(steam_finder.platform, "system", return_value="Darwin"):
                self.assertEqual(steam_finder._default_steam_paths(), [home / "Library/Application Support/Steam"])

    def test_install_path_from_the_windows_registry(self):
        # A stand-in winreg, so this path is also checked on Linux
        keys = {
            ("HKCU", r"Software\Valve\Steam"): {"SteamPath": "C:/Steam"},
            ("HKLM", r"SOFTWARE\WOW6432Node\Valve\Steam"): {"SteamPath": "", "InstallPath": "D:/Games/Steam"},
        }

        class Key(dict):
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def open_key(hive, subkey):
            if (hive, subkey) not in keys:
                raise FileNotFoundError
            return Key(keys[hive, subkey])

        def query_value(key, name):
            if name not in key:
                raise FileNotFoundError
            return key[name], 1

        winreg = types.SimpleNamespace(HKEY_CURRENT_USER="HKCU", HKEY_LOCAL_MACHINE="HKLM",
                                       OpenKey=open_key, QueryValueEx=query_value)
        with mock.patch.dict(sys.modules, {"winreg": winreg}):
            self.assertEqual(steam_finder._registry_steam_paths(), [Path("C:/Steam"), Path("D:/Games/Steam")])


if __name__ == "__main__":
    unittest.main()
