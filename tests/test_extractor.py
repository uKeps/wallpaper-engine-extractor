import errno
import json
import os
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from builders import mip, pkg_bytes, scene_pkg_entries, tex_bytes
from wallpaper_engine_extractor import tex_parser as tp
from wallpaper_engine_extractor import extractor, steam_finder
from wallpaper_engine_extractor.extractor import (
    MARKER_NAME,
    NothingToExtract,
    compose_scene_image,
    extract_package,
    failure_reason,
    is_extracted,
    output_owner,
    parse_package,
    plan_outputs,
    wallpaper_key,
    wallpaper_output_name,
)
from wallpaper_engine_extractor.steam_finder import find_wallpaper_assets, read_project, wallpaper_from_folder
from wallpaper_engine_extractor.video_extractor import extract_video_file

ROOT = Path(__file__).resolve().parent.parent
MP4_BYTES = b"\0\0\0\x18ftypisom" + b"\0" * 20
RGBA_TEX = tex_bytes(size=(2, 2), images=[[mip(2, 2, b"\x10\x20\x30\xff" * 4)]])
PNG_TEX = tex_bytes(size=(2, 2), images=[[mip(2, 2, b"\x89PNG\r\n\x1a\nfake")]], fif=13)
VIDEO_TEX = tex_bytes(size=(2, 2), images=[[mip(2, 2, MP4_BYTES)]], container="TEXB0004", mp4=True)
ENTRIES = {
    "scene.json": b"{}",
    "materials/back.tex": RGBA_TEX,
    "materials/logo.tex": PNG_TEX,
    "materials/clip.tex": VIDEO_TEX,
    "materials/broken.tex": b"TEXV0005\0garbage",
    "shaders/effect.frag": b"void main() {}",
    "models/model.json": b"{}",
}


class PackageTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.pkg = self.tmp / "scene.pkg"
        self.pkg.write_bytes(pkg_bytes(ENTRIES))
        self.out = self.tmp / "out"
        self.logs = []
        patcher = mock.patch.object(tp, "HAS_PILLOW", False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self._tmp.cleanup()

    def files(self):
        return sorted(p.relative_to(self.out).as_posix() for p in self.out.rglob("*")
                      if p.is_file() and p.name != MARKER_NAME)

    def test_no_cleanup_keeps_everything(self):
        extract_package(self.pkg, self.out, log_callback=self.logs.append)
        expected = sorted(list(ENTRIES) + ["materials/back.bmp", "materials/logo.png", "materials/clip.mp4"])
        self.assertEqual(self.files(), expected)
        self.assertEqual((self.out / "materials/back.bmp").read_bytes()[54:58], b"\x30\x20\x10\xff")
        self.assertIn("1 of 4 texture(s) couldn't be converted", self.logs)
        self.assertTrue(any(line.startswith("Saved 10 file(s) to") for line in self.logs))

    def test_cleanup_keeps_images_and_failed_textures(self):
        paths = extract_package(self.pkg, self.out, cleanup_non_images=True, log_callback=self.logs.append)
        expected = ["materials/back.bmp", "materials/broken.tex", "materials/clip.mp4", "materials/logo.png"]
        self.assertEqual(self.files(), expected)
        self.assertEqual(sorted(p.relative_to(self.out.resolve()).as_posix() for p in paths), expected)
        self.assertFalse((self.out / "shaders").exists())
        self.assertFalse((self.out / "models").exists())

    def test_cleanup_without_conversion_keeps_textures(self):
        extract_package(self.pkg, self.out, extract_tex=False, cleanup_non_images=True, log_callback=self.logs.append)
        self.assertEqual(self.files(), sorted(name for name in ENTRIES if name.endswith(".tex")))

    def test_cleanup_never_touches_existing_files(self):
        (self.out / "My Empty Folder").mkdir(parents=True)
        (self.out / "notes.txt").write_text("mine")
        (self.out / "models").mkdir()
        (self.out / "models/own.json").write_text("{}")
        extract_package(self.pkg, self.out, cleanup_non_images=True, log_callback=self.logs.append)
        self.assertTrue((self.out / "My Empty Folder").is_dir())
        self.assertEqual((self.out / "notes.txt").read_text(), "mine")
        self.assertTrue((self.out / "models/own.json").is_file())

    def test_all_textures_failing_raises(self):
        self.pkg.write_bytes(pkg_bytes({"a.tex": b"junk", "b.json": b"{}"}))
        problems = []
        with self.assertRaisesRegex(ValueError, "Couldn't decode any image in this wallpaper: .+"):
            extract_package(self.pkg, self.out, cleanup_non_images=True, log_callback=self.logs.append,
                            problems=problems)
        self.assertRegex(problems[0], "^a.tex: .+")
        self.assertFalse(self.out.exists())  # the texture is still in the package

    def test_all_textures_failing_without_cleanup_keeps_the_raw_files(self):
        # Without the cleanup, everything in the package was asked for, undecoded textures included
        self.pkg.write_bytes(pkg_bytes({"a.tex": b"junk", "b.json": b"{}"}))
        problems = []
        extract_package(self.pkg, self.out, log_callback=self.logs.append, problems=problems)
        self.assertEqual(self.files(), ["a.tex", "b.json"])
        self.assertRegex(problems[0], "^a.tex: .+")
        self.assertFalse(is_extracted(self.pkg, self.out))  # the next run tries that texture again

    @unittest.skipUnless(sys.platform == "win32", "Explorer hides a file by its attribute, not by a leading dot")
    def test_marker_is_hidden_on_windows(self):
        self.pkg.write_bytes(pkg_bytes({"a.tex": RGBA_TEX}))
        for _ in range(2):  # the second run replaces a marker that is already hidden
            extract_package(self.pkg, self.out, cleanup_non_images=True, log_callback=self.logs.append)
            self.assertTrue(os.stat(self.out / MARKER_NAME).st_file_attributes & stat.FILE_ATTRIBUTE_HIDDEN)
        self.assertTrue(is_extracted(self.pkg, self.out, cleanup_non_images=True))

    def test_unsafe_entry_names_are_skipped(self):
        self.pkg.write_bytes(pkg_bytes({"../evil.txt": b"x", "ok.json": b"{}"}))
        extract_package(self.pkg, self.out, log_callback=self.logs.append)
        self.assertFalse((self.tmp / "evil.txt").exists())
        self.assertEqual(self.files(), ["ok.json"])

    def test_damaged_packages(self):
        good = pkg_bytes(ENTRIES)
        for name, data in {"empty": b"", "huge name": b"\xff\xff\xff\x7f", "cut table": good[:40],
                           "cut data": good[:-5]}.items():
            with self.subTest(name):
                self.pkg.write_bytes(data)
                with self.assertRaisesRegex(ValueError, "Not a Wallpaper Engine package, or the file is damaged"):
                    extract_package(self.pkg, self.out, log_callback=self.logs.append)
                self.assertEqual(sorted(self.tmp.iterdir()), [self.pkg])  # nothing half-extracted is left behind

    def extract_scene(self, entries, cleanup=True):
        self.pkg.write_bytes(pkg_bytes(entries))
        (self.tmp / "project.json").write_text(json.dumps({"title": "Night Sky"}))
        return extract_package(self.pkg, self.out, cleanup_non_images=cleanup, log_callback=self.logs.append)

    def test_main_image_from_scene(self):
        paths = self.extract_scene(scene_pkg_entries())
        # The layer covering the screen, not the bigger character or mask textures
        self.assertEqual((self.out / "Night Sky.bmp").read_bytes(), (self.out / "materials/sky.bmp").read_bytes())
        self.assertIn("Main image: Night Sky.bmp", self.logs)
        self.assertIn(self.out.resolve() / "Night Sky.bmp", paths)
        self.assertFalse((self.out / "scene.json").exists())  # cleanup still ran

    def test_main_image_fallback_is_largest_non_mask(self):
        entries = scene_pkg_entries()
        del entries["scene.json"]
        self.extract_scene(entries, cleanup=False)
        self.assertEqual((self.out / "Night Sky.bmp").read_bytes(),
                         (self.out / "materials/character.bmp").read_bytes())

    def test_broken_scene_never_fails_extraction(self):
        self.extract_scene(scene_pkg_entries(scene=b"{not json"))
        self.assertTrue((self.out / "Night Sky.bmp").is_file())  # fell back to the textures
        shutil.rmtree(self.out)
        with mock.patch("wallpaper_engine_extractor.extractor.find_main_image", side_effect=RuntimeError("boom")):
            paths = self.extract_scene(scene_pkg_entries())
        self.assertIn("Couldn't pick the main image: boom", self.logs)
        self.assertEqual(len(paths), 4)  # the four converted textures, nothing at the top
        self.assertFalse((self.out / "Night Sky.bmp").exists())

    def scene_with(self, *objects):
        """scene_pkg_entries() with objects drawn under its layers."""
        scene = json.loads(scene_pkg_entries()["scene.json"])
        scene["objects"][:0] = objects
        return scene_pkg_entries(scene=json.dumps(scene).encode())

    def test_main_image_skips_tiny_stretched_layers(self):
        entries = self.scene_with({"image": "models/dot.json", "size": "128 64"})  # an 8x8 backdrop
        entries["models/dot.json"] = json.dumps({"material": "materials/dot.json"}).encode()
        entries["materials/dot.json"] = json.dumps({"passes": [{"textures": ["dot"]}]}).encode()
        self.extract_scene(entries)
        self.assertEqual((self.out / "Night Sky.bmp").read_bytes(), (self.out / "materials/sky.bmp").read_bytes())

    def test_scene_paths_outside_the_package_are_ignored(self):
        # On Windows "//host/share/model.json" replaces the folder, and opening it sends the login hash to that host
        outside = self.tmp / "outside.json"
        outside.write_text(json.dumps({"material": "materials/character.json"}))
        self.extract_scene(self.scene_with({"image": str(outside), "size": "128 64"}))
        self.assertEqual((self.out / "Night Sky.bmp").read_bytes(), (self.out / "materials/sky.bmp").read_bytes())

    def test_unc_names_are_never_resolved(self):
        # On Windows resolve() opens the path, so it must not run on a name that leaves the output folder
        entries = scene_pkg_entries()
        entries["//evil.invalid/share/x.txt"] = b"x"
        entries["materials/sky.json"] = json.dumps({"passes": [{"textures": ["//evil.invalid/share/t"]}]}).encode()
        resolved, real_resolve = [], Path.resolve

        def spy(path, *args, **kwargs):
            resolved.append(str(path))
            return real_resolve(path, *args, **kwargs)

        with mock.patch.object(Path, "resolve", spy):
            self.extract_scene(entries)
        self.assertEqual([p for p in resolved if "evil" in p], [])
        self.assertIn("Skipping unsafe path in package: //evil.invalid/share/x.txt", self.logs)

    def test_parse_package(self):
        info = parse_package(self.pkg)
        self.assertEqual(info.root, "PKGV0024")
        self.assertEqual([f.name for f in info.files], list(ENTRIES))

    def test_backslash_entry_names_and_mixed_case_scene_paths(self):
        entries = scene_pkg_entries(scene=json.dumps({
            "general": {"orthogonalprojection": {"width": 128, "height": 64}},
            "objects": [
                {"image": "Models\\character.json", "size": "100 100", "scale": "0.5 0.5"},
                {"image": "Models\\Sky.json", "scale": "1 1"},
            ],
        }).encode())
        # Rewrite keys with backslashes and mixed case to simulate Windows-created packages on Linux
        entries = {
            "scene.json": entries["scene.json"],
            "models\\sky.json": json.dumps({"material": "Materials\\Sky.json"}).encode(),
            "materials\\sky.json": json.dumps({"passes": [{"textures": ["Sky"]}]}).encode(),
            "models\\character.json": entries["models/character.json"],
            "materials\\character.json": entries["materials/character.json"],
            "materials\\sky.tex": entries["materials/sky.tex"],
            "materials\\character.tex": entries["materials/character.tex"],
        }
        self.extract_scene(entries)
        self.assertTrue((self.out / "materials/sky.bmp").is_file())
        self.assertEqual((self.out / "Night Sky.bmp").read_bytes(), (self.out / "materials/sky.bmp").read_bytes())

    def test_oversized_entry_length_raises_before_read(self):
        raw = bytearray(pkg_bytes({"a.txt": b"hi"}))
        # Header: 4 (root len) + 8 ("PKGV0024") + 4 (count) + 4 (name len) + 5 ("a.txt") + 4 (offset) = 29
        struct.pack_into("<I", raw, 29, 0x7FFFFFFF)
        self.pkg.write_bytes(bytes(raw))
        with self.assertRaisesRegex(ValueError, "is cut off"):
            extract_package(self.pkg, self.out, log_callback=self.logs.append)

    def extract(self, entries=None, **kwargs):
        if entries is not None:
            self.pkg.write_bytes(entries if isinstance(entries, bytes) else pkg_bytes(entries))
        return extract_package(self.pkg, self.out, log_callback=self.logs.append, **kwargs)

    def tree(self):
        """Everything under the test folder, with file contents."""
        return {p.relative_to(self.tmp).as_posix(): p.read_bytes() if p.is_file() else None
                for p in self.tmp.rglob("*")}

    def marker(self):
        return json.loads((self.out / MARKER_NAME).read_text())

    def test_signature_and_table_limits(self):
        for data in (bytes(8), pkg_bytes({"a.txt": b"x"}, magic="ZIP!"), pkg_bytes({"a" * 4097: b"x"}),
                     struct.pack("<I", 8) + b"PKGV0024" + struct.pack("<I", 100_001) + bytes(12) * 100_001):
            with self.subTest(data[:20]), self.assertRaisesRegex(ValueError, "Not a Wallpaper Engine package"):
                self.extract(data)
        self.pkg.write_bytes(pkg_bytes({"a.txt": b"x"}, magic="PKGM0018"))  # an .mpkg, from the mobile app
        self.assertEqual(parse_package(self.pkg).root, "PKGM0018")
        self.assertFalse(self.out.exists())

    def test_nothing_to_extract(self):
        for entries, cleanup in (({}, False), ({"scene.json": b"{}", "music.mp3": b"x"}, True)):
            with self.subTest(entries), self.assertRaises(NothingToExtract):
                self.extract(entries, cleanup_non_images=cleanup)
            self.assertEqual(sorted(self.tmp.iterdir()), [self.pkg])
        # Skipped for a reason is not the same as empty
        with self.assertRaisesRegex(ValueError, "unsafe path") as caught:
            self.extract({"../a.png": b"x"})
        self.assertNotIsInstance(caught.exception, NothingToExtract)

    def test_awkward_names_skip_or_shorten_one_entry_only(self):
        # 255 bytes is the limit on Linux; on Windows the whole path would be over its own limit
        long_name = "materials/" + "n" * (100 if os.name == "nt" else 251) + ".tex"
        cjk_name = "\u58c1" * 100 + ".png"  # 304 bytes, but only 104 characters
        deep_name = "/".join(["d"] * 1100) + "/f.txt"
        problems = []
        self.extract({
            "thing": b"first", "thing/inner.txt": b"x", "folder/a.txt": b"x", "folder": b"x", deep_name: b"x",
            long_name: RGBA_TEX, "materials/" + "n" * 260 + ".tex": RGBA_TEX, cjk_name: b"x",
            "/".join(["e"] * 64) + "/f.txt": b"x", "a.tex": RGBA_TEX,
        }, problems=problems)
        self.assertEqual([p.split(":")[0] for p in problems], ["thing/inner.txt", "folder", deep_name])
        self.assertEqual((self.out / "thing").read_bytes(), b"first")
        self.assertTrue((self.out / "a.bmp").is_file())
        names = {Path(f).name for f in self.files()}
        self.assertIn(Path(long_name).name, names)
        self.assertEqual(len([n for n in names if n.startswith("nnn") and n.endswith(".bmp")]), 2)
        self.assertTrue([n for n in names if n.startswith("\u58c1") and n.endswith(".png") and len(n.encode()) <= 100])
        self.assertFalse(self.marker()["complete"])

    def test_scene_can_refer_to_a_shortened_name(self):
        entries = scene_pkg_entries()
        long_name = "s" * 300
        entries["materials/sky.json"] = json.dumps({"passes": [{"textures": [long_name]}]}).encode()
        entries[f"materials/{long_name}.tex"] = entries.pop("materials/sky.tex")
        self.extract_scene(entries)
        self.assertEqual((self.out / "Night Sky.bmp").stat().st_size, 54 + 128 * 64 * 4)

    def test_entries_sharing_bytes_cannot_fill_the_disk(self):
        blob = b"\xaa" * 10_000
        table = b"".join(struct.pack("<I", 8) + b"%04d.bin" % i + struct.pack("<II", 0, len(blob)) for i in range(50))
        problems = []
        self.extract(struct.pack("<I", 8) + b"PKGV0024" + struct.pack("<I", 50) + table + blob, problems=problems)
        self.assertLess(sum(p.stat().st_size for p in self.out.rglob("*.bin")), 2 * len(blob))
        self.assertEqual(len(problems), 49)

    def test_one_file_error_is_a_problem_but_a_disk_error_aborts(self):
        real_write = Path.write_bytes

        def failing(code):
            def write(path, data):
                if path.name == "bad.png":
                    raise OSError(code, os.strerror(code), str(path))
                return real_write(path, data)
            return mock.patch.object(Path, "write_bytes", write)

        entries = {"bad.png": b"x", "good.png": b"y"}
        self.pkg.write_bytes(pkg_bytes(entries))
        problems = []
        with failing(errno.EINVAL):
            self.extract(problems=problems)
        self.assertEqual((self.files(), len(problems)), (["good.png"], 1))
        shutil.rmtree(self.out)
        with failing(errno.ENOSPC), self.assertRaises(OSError) as caught:
            self.extract()
        self.assertEqual(Path(caught.exception.filename), self.out.resolve() / "bad.png")  # not the temporary path
        self.assertEqual(sorted(self.tmp.iterdir()), [self.pkg])
        with mock.patch.object(extractor, "extract_tex_file", side_effect=OSError(errno.ENOSPC, "full")), \
                self.assertRaises(OSError):
            self.extract({"a.tex": RGBA_TEX, "good.png": b"y"})
        self.assertFalse(self.out.exists())

    def test_repeated_texture_is_converted_once(self):
        def pstr(name):
            return struct.pack("<I", len(name)) + name

        blob = b"junk" + RGBA_TEX
        table = pstr(b"t.tex") + struct.pack("<II", 0, 4) + pstr(b"t.tex") + struct.pack("<II", 4, len(RGBA_TEX))
        self.extract(pstr(b"PKGV0024") + struct.pack("<I", 2) + table + blob)
        self.assertEqual(self.files(), ["t.bmp", "t.tex"])
        self.assertFalse(any("couldn't be converted" in line for line in self.logs))

    def test_cleanup_keeps_only_images_and_videos(self):
        keep = ["a.png", "b.TIF", "c.mov", "bad.tex"]
        self.extract(dict.fromkeys([*keep, "rain.mp3", "x/font.ttf", "puppet.mdl", "common.h", "noext"], b"x"),
                     cleanup_non_images=True)
        self.assertEqual(self.files(), sorted(keep))
        self.assertFalse((self.out / "x").exists())

    def test_log_callback_can_cancel_at_any_point(self):
        class Cancelled(Exception):
            pass

        self.pkg.write_bytes(pkg_bytes(scene_pkg_entries() | ENTRIES))
        self.out = self.tmp / "deep/er/out"
        for existing in (False, True):
            if existing:
                self.out.mkdir(parents=True)
                (self.out / "scene.json").write_text("mine")
            before = self.tree()
            total = calls = 0
            while True:
                def log(_message, limit=total + 1):
                    nonlocal calls
                    calls += 1
                    if calls == limit:
                        raise Cancelled

                calls = 0
                try:
                    extract_package(self.pkg, self.out, cleanup_non_images=True, log_callback=log)
                    break
                except Cancelled:
                    self.assertEqual(self.tree(), before, f"cancelled at message {calls}")
                total += 1
            self.assertGreater(total, 20)
            shutil.rmtree(self.tmp / "deep")

    def test_interrupted_extraction_leaves_nothing(self):
        for existing in (False, True):
            with self.subTest(existing=existing):
                if existing:
                    self.extract()
                    (self.out / "notes.txt").write_text("mine")
                before = self.tree()
                with mock.patch.object(extractor, "extract_tex_file", side_effect=KeyboardInterrupt), \
                        self.assertRaises(KeyboardInterrupt):
                    self.extract()
                self.assertEqual(self.tree(), before)

    def test_leftovers_of_a_killed_process_are_removed(self):
        with extractor.staging_folder(self.out) as stage:
            name = stage.name
        for leftover in (self.tmp / name, self.out / name):
            leftover.mkdir(parents=True)
            (leftover / "junk").write_text("x")
        self.extract()
        self.assertEqual([p for p in self.tmp.rglob("*") if name in p.parts], [])

    def test_output_path_that_is_a_file(self):
        self.out.write_text("mine")
        for out in (self.out, self.out / "Title"):
            with self.assertRaisesRegex(ValueError, "out is a file"):
                extract_package(self.pkg, out, log_callback=self.logs.append)
        self.assertEqual(self.out.read_text(), "mine")

    def test_existing_output_only_loses_what_is_replaced(self):
        (self.out / "scene.json").mkdir(parents=True)  # in the way of a file
        (self.out / "models").write_text("mine")  # in the way of a folder
        problems = []
        paths = self.extract(problems=problems)
        self.assertEqual([p.split(":")[0] for p in problems], ["materials/broken.tex", "scene.json", "models/model.json"])
        self.assertEqual((self.out / "models").read_text(), "mine")
        self.assertTrue(all(p.is_file() for p in paths) and (self.out / "materials/back.bmp") in
                        [self.out / p.relative_to(self.out.resolve()) for p in paths])
        self.assertIn(f"Saved {len(paths)} file(s) to {self.out}", self.logs)
        # Every file blocked: an error, not an empty success
        with self.assertRaisesRegex(ValueError, "in the way"):
            self.extract({"models/a.png": b"x"})

    def test_links_in_the_output_folder_are_not_followed(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "target.txt").write_text("mine")
        self.out.mkdir()
        try:
            (self.out / "materials").symlink_to(outside, target_is_directory=True)
            (self.out / "a.bmp").symlink_to(outside / "target.txt")
        except OSError:
            self.skipTest("symlinks not permitted")
        self.extract({"a.tex": RGBA_TEX, "materials/b.png": b"x"})
        self.assertEqual([p.name for p in outside.iterdir()], ["target.txt"])
        self.assertEqual((outside / "target.txt").read_text(), "mine")
        self.assertEqual((self.out / "a.bmp").read_bytes()[:2], b"BM")

    def test_package_in_the_output_folder_is_not_overwritten(self):
        self.pkg.write_bytes(pkg_bytes({"scene.pkg": b"evil", "a.png": b"x"}))
        before = self.pkg.read_bytes()
        extract_package(self.pkg, self.tmp, log_callback=self.logs.append)
        self.assertEqual(self.pkg.read_bytes(), before)
        self.assertTrue((self.tmp / "a.png").is_file())

    def test_a_locked_file_is_retried_then_reported(self):
        real_replace, locked = os.replace, {"a.png": 2, "b.png": 99}

        def replace(source, target):
            name = Path(target).name
            if locked.get(name, 0) > 0:
                locked[name] -= 1
                raise PermissionError(errno.EACCES, "Permission denied", str(target))
            return real_replace(source, target)

        self.out.mkdir()
        problems = []
        with mock.patch.object(extractor.os, "replace", replace), mock.patch.object(extractor.time, "sleep"):
            self.extract({"a.png": b"a", "b.png": b"b", "c.png": b"c"}, problems=problems)
        self.assertEqual(self.files(), ["a.png", "c.png"])
        self.assertEqual(problems, ["b.png: Permission denied"])
        self.assertEqual((self.marker()["complete"], self.marker()["files"]), (False, ["a.png", "c.png"]))

    def test_interrupted_move_is_not_a_finished_extraction(self):
        good = {"a.png": b"a", "b.png": b"b"}
        self.extract(good)
        self.assertTrue(is_extracted(self.pkg, self.out))
        real_replace = os.replace

        def replace(source, target):
            if Path(target).name == "b.png":
                raise KeyboardInterrupt
            return real_replace(source, target)

        with mock.patch.object(extractor.os, "replace", replace), self.assertRaises(KeyboardInterrupt):
            self.extract()
        self.assertFalse(is_extracted(self.pkg, self.out))
        self.assertEqual(output_owner(self.out), wallpaper_key(self.pkg))

    def test_reserved_marker_name(self):
        problems = []
        paths = self.extract({".Wallpaper-Extractor.JSON": b"{}", f"{MARKER_NAME}/x.png": b"x", "a.png": b"x",
                              ".wee-12345678/b.png": b"x"},
                             problems=problems)
        self.assertEqual([p.name for p in paths], ["a.png"])
        self.assertEqual(len(problems), 3)
        self.assertEqual(self.marker()["files"], ["a.png"])

    def test_reserved_windows_device_names_are_skipped(self):
        resolved = []
        real_resolve = Path.resolve

        def track_resolve(path, *args, **kwargs):
            resolved.append(path.name.casefold())
            return real_resolve(path, *args, **kwargs)

        problems = []
        with mock.patch.object(Path, "resolve", track_resolve):
            paths = self.extract(
                {"NUL": b"x", "CON.tex": RGBA_TEX, "materials/AUX.png": b"x", "COM1/bg.png": b"x", "a.png": b"x"},
                problems=problems,
            )
        self.assertEqual([p.name for p in paths], ["a.png"])
        self.assertEqual(len(problems), 4)
        self.assertTrue(all("reserved" in p for p in problems), problems)
        self.assertFalse({"nul", "con.tex", "aux.png", "bg.png"} & set(resolved))

    def test_failed_publish_preserves_existing_marker(self):
        self.extract({"a.png": b"a"})
        before = self.marker()
        self.assertTrue(is_extracted(self.pkg, self.out))
        real_replace = os.replace

        def deny_files(source, target):
            if Path(target).name == "a.png":
                raise PermissionError(errno.EACCES, "Permission denied", str(target))
            return real_replace(source, target)

        with mock.patch.object(extractor.os, "replace", deny_files), mock.patch.object(extractor.time, "sleep"), \
                self.assertRaisesRegex(ValueError, "Couldn't save any file"):
            self.extract()
        self.assertEqual(self.marker(), before)
        self.assertTrue(is_extracted(self.pkg, self.out))

    def test_is_extracted(self):
        good = {"a.tex": RGBA_TEX, "b.json": b"{}"}
        self.assertFalse(is_extracted(self.pkg, self.out))
        self.extract(good)
        self.assertTrue(is_extracted(self.pkg, self.out))
        self.assertFalse(is_extracted(self.pkg, self.out, cleanup_non_images=True))
        self.assertFalse(is_extracted(self.pkg, self.out, extract_all_mipmaps=True))
        self.assertFalse(is_extracted(self.pkg, self.out, extract_tex=False))

        other = self.tmp / "other.pkg"
        shutil.copy2(self.pkg, other)
        self.assertFalse(is_extracted(other, self.out))
        (self.out / "a.bmp").unlink()
        self.assertFalse(is_extracted(self.pkg, self.out))
        self.extract()
        self.assertTrue(is_extracted(self.pkg, self.out))
        os.utime(self.pkg, ns=(1, 1))  # updated by its author
        self.assertFalse(is_extracted(self.pkg, self.out))
        self.extract()
        self.pkg.unlink()
        self.assertFalse(is_extracted(self.pkg, self.out))

        self.extract(ENTRIES)  # broken.tex can't be converted: worth trying again
        self.assertFalse(is_extracted(self.pkg, self.out))

    def test_damaged_or_hostile_marker(self):
        self.extract({"a.png": b"x"})
        (self.tmp / "outside.txt").write_text("x")
        good = self.marker()
        for text in ("", "[" * 100_000, "[]", '{"owner": 5}',
                     json.dumps(good | {"files": "a.png"}), json.dumps(good | {"files": [5]}),
                     json.dumps(good | {"files": []}), json.dumps(good | {"files": ["../outside.txt"]})):
            with self.subTest(text[:60]):
                self.replace_marker(text)
                self.assertFalse(is_extracted(self.pkg, self.out))
                output_owner(self.out)  # doesn't raise
        self.replace_marker('{"owner": 5}')
        self.assertIsNone(output_owner(self.out))

    def replace_marker(self, text):
        marker = self.out / MARKER_NAME
        marker.unlink()  # Windows refuses to write over a hidden file
        marker.write_text(text)

    def test_failure_reason(self):
        for exc, expected in (
            (MemoryError(), "Not enough memory"),
            (PermissionError(13, "Permission denied", "/x/a.png"), "Permission denied: /x/a.png"),
            (OSError(28, "No space left on device"), "No space left on device"),
            (FileNotFoundError("Package file not found: x"), "Package file not found: x"),
            (ValueError(" "), "ValueError"), (KeyError(), "KeyError"), (ValueError("bad"), "bad"),
        ):
            self.assertEqual(failure_reason(exc), expected)

    def test_memory_error_in_a_texture_has_a_reason(self):
        problems = []
        with mock.patch.object(extractor, "extract_tex_file", side_effect=MemoryError):
            self.extract({"m/a.tex": RGBA_TEX, "b.png": b"x"}, problems=problems)
        self.assertEqual(problems, ["m/a.tex: Not enough memory"])


@unittest.skipUnless(tp.HAS_PILLOW, "Pillow not installed")
class SceneComposeTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.out = self.tmp / "out"
        self.pkg = self.tmp / "scene.pkg"
        self.logs = []

    def _solid_tex(self, w: int, h: int, rgba: tuple[int, int, int, int]) -> bytes:
        return tex_bytes(size=(w, h), images=[[mip(w, h, bytes(rgba) * (w * h))]])

    def _build_scene(self, scene_dict: dict, layers: dict[str, tuple[bytes, str]]) -> dict[str, bytes]:
        """Build a scene.pkg entry dict: layers maps name -> (tex_bytes, blending)."""
        entries = {"scene.json": json.dumps(scene_dict).encode()}
        for name, (raw_tex, blending) in layers.items():
            entries[f"models/{name}.json"] = json.dumps({"material": f"materials/{name}.json"}).encode()
            entries[f"materials/{name}.json"] = json.dumps({
                "passes": [{"blending": blending, "textures": [name]}]
            }).encode()
            entries[f"materials/{name}.tex"] = raw_tex
        return entries

    def _extract(self, entries: dict[str, bytes], title: str = "Composed Scene"):
        self.pkg.write_bytes(pkg_bytes(entries))
        (self.tmp / "project.json").write_text(json.dumps({"title": title}))
        return extract_package(self.pkg, self.out, cleanup_non_images=True, log_callback=self.logs.append)

    def test_composes_layers_with_y_up_origin_parent_and_blending(self):
        from PIL import Image
        scene = {
            "general": {"orthogonalprojection": {"width": 16, "height": 16}, "clearcolor": "0 0 0"},
            "objects": [
                # Full red background
                {"id": 1, "image": "models/bg.json", "origin": "8 8 0", "size": "16 16"},
                # Parent group at top-left in Y-up (x=4, y=12 -> Pillow y=4)
                {"id": 2, "origin": "4 12 0", "visible": True},
                # Child semi-transparent blue square at parent's origin
                {"id": 3, "parent": 2, "image": "models/overlay.json", "origin": "0 0 0", "size": "8 8", "alpha": 0.5},
                # Additive green patch at bottom-right in Y-up (x=12, y=4 -> Pillow y=12)
                {"id": 4, "image": "models/glow.json", "origin": "12 4 0", "size": "8 8"},
                # Hidden parent whose child must not render
                {"id": 5, "origin": "8 8 0", "visible": False},
                {"id": 6, "parent": 5, "image": "models/hidden.json", "origin": "0 0 0", "size": "16 16"},
            ],
        }
        entries = self._build_scene(scene, {
            "bg": (self._solid_tex(16, 16, (200, 0, 0, 255)), "normal"),
            "overlay": (self._solid_tex(8, 8, (0, 0, 200, 255)), "translucent"),
            "glow": (self._solid_tex(8, 8, (0, 120, 0, 255)), "additive"),
            "hidden": (self._solid_tex(16, 16, (255, 255, 255, 255)), "normal"),
        })
        paths = self._extract(entries, title="Shore Test")
        composed = self.out / "Shore Test.png"
        self.assertTrue(composed.is_file())
        self.assertIn("Composed wallpaper: Shore Test.png", self.logs)
        self.assertIn(composed.resolve(), paths)

        with Image.open(composed) as im:
            self.assertEqual(im.size, (16, 16))
            # Top-left (4, 4): 50% blue over red(200,0,0) -> ~(100, 0, 100)
            r, g, b = im.getpixel((4, 4))
            self.assertTrue(95 <= r <= 105 and g == 0 and 95 <= b <= 105, (r, g, b))
            # Bottom-right (12, 12): red(200,0,0) + green(0,120,0) -> (200, 120, 0)
            self.assertEqual(im.getpixel((12, 12)), (200, 120, 0))
            # Top-right (12, 4): untouched red background (hidden white layer ignored)
            self.assertEqual(im.getpixel((12, 4)), (200, 0, 0))

    def test_negative_scale_flip_tint_alignment_and_rotation(self):
        from PIL import Image
        # 2x1 horizontal strip: left pixel red, right pixel green
        strip_pixels = bytes([255, 0, 0, 255, 0, 255, 0, 255])
        strip_tex = tex_bytes(size=(2, 1), images=[[mip(2, 1, strip_pixels)]])
        scene = {
            "general": {"orthogonalprojection": {"width": 16, "height": 16}, "clearcolor": "0 0 0"},
            "objects": [
                {"image": "models/bg.json", "origin": "8 8 0", "size": "16 16"},
                # Flipped horizontally (scale.x = -2), aligned bottomleft at (0, 0) -> covers x=0..4, y_px=14..16
                # After horizontal flip, left half becomes green, right half becomes red; tint (1, 0.5, 1) dims green
                {
                    "image": "models/strip.json",
                    "alignment": "bottomleft",
                    "origin": "0 0 0",
                    "size": "2 2",
                    "scale": "-2 1 1",
                    "color": "1 0.5 1",
                },
                # Rotated 90 deg CCW (pi/2 rad) at center (12, 8): left=red moves to bottom, right=green moves to top
                {
                    "image": "models/rot.json",
                    "origin": "12 8 0",
                    "size": "4 2",
                    "angles": "0 0 1.5707963",
                },
            ],
        }
        entries = self._build_scene(scene, {
            "bg": (self._solid_tex(16, 16, (10, 10, 10, 255)), "normal"),
            "strip": (strip_tex, "translucent"),
            "rot": (strip_tex, "translucent"),
        })
        self._extract(entries, title="Transform Test")
        with Image.open(self.out / "Transform Test.png") as im:
            # Bottom-left flipped strip: left pixel green tinted to ~128, right pixel red
            self.assertLess(im.getpixel((0, 15))[0], 20)
            self.assertGreater(im.getpixel((0, 15))[1], 115)
            self.assertGreater(im.getpixel((3, 15))[0], 230)
            # Rotated strip at (12, 8): top is green, bottom is red
            self.assertGreater(im.getpixel((12, 6))[1], 200)
            self.assertGreater(im.getpixel((12, 9))[0], 200)

    def test_single_visible_layer_and_huge_projection_fall_back_safely(self):
        # 1 visible + 1 hidden layer -> skip composition and copy original single layer
        scene = {
            "general": {"orthogonalprojection": {"width": 64, "height": 64}},
            "objects": [
                {"image": "models/bg.json", "origin": "32 32 0", "size": "64 64", "visible": True},
                {"image": "models/alt.json", "origin": "32 32 0", "size": "64 64", "visible": False},
            ],
        }
        entries = self._build_scene(scene, {
            "bg": (self._solid_tex(64, 64, (50, 100, 150, 255)), "translucent"),
            "alt": (self._solid_tex(64, 64, (255, 0, 0, 255)), "translucent"),
        })
        self._extract(entries, title="Single Visible")
        self.assertIn("Main image: Single Visible.png", self.logs)
        self.assertEqual(
            (self.out / "Single Visible.png").read_bytes(),
            (self.out / "materials/bg.png").read_bytes(),
        )

        # Oversized projection must return None without allocating
        huge_root = self.tmp / "huge"
        huge_root.mkdir()
        (huge_root / "scene.json").write_text(json.dumps({
            "general": {"orthogonalprojection": {"width": 999999, "height": 999999}},
            "objects": [],
        }))
        self.assertIsNone(compose_scene_image(huge_root, {}, huge_root / "out.png"))

        # Layer dimensions that overflow float to infinity must not raise OverflowError
        inf_root = self.tmp / "inf"
        (inf_root / "materials").mkdir(parents=True)
        (inf_root / "models").mkdir()
        from PIL import Image
        bg_png = inf_root / "materials/bg.png"
        Image.new("RGBA", (16, 16), (255, 0, 0, 255)).save(bg_png)
        bg_tex = inf_root / "materials/bg.tex"
        bg_tex.write_bytes(b"")
        (inf_root / "models/bg.json").write_text(json.dumps({"material": "materials/bg.json"}))
        (inf_root / "materials/bg.json").write_text(json.dumps({"passes": [{"textures": ["bg"]}]}))
        (inf_root / "scene.json").write_text(json.dumps({
            "general": {"orthogonalprojection": {"width": 64, "height": 64}},
            "objects": [
                {"id": 1, "image": "models/bg.json", "size": "1e308 1e308", "scale": "10 10"},
                {"id": 2, "image": "models/bg.json", "size": "16 16", "scale": "1 1"},
            ],
        }))
        self.assertIsNone(compose_scene_image(inf_root, {bg_tex: [bg_png]}, inf_root / "out.png"))

    def test_scenes_too_big_to_compose_fall_back_to_the_main_image(self):
        def layer(i, **extra):
            return {"id": i, "image": "models/bg.json", "origin": "32 32 0", "size": "64 64", **extra}

        def scene(objects, width=64, height=64):
            return {"general": {"orthogonalprojection": {"width": width, "height": height}}, "objects": objects}

        tex = {"bg": (self._solid_tex(64, 64, (50, 100, 150, 255)), "translucent")}
        too_big = {
            "canvas": scene([layer(1), layer(2)], 16384, 8192),
            "layers": scene([layer(i, size="16384 8192") for i in range(4)]),
            "rotated": scene([layer(i, size="8192 4096", angles="0 0 0.5") for i in range(4)]),
        }
        too_big["work"] = scene([layer(i) for i in range(4)])
        for name, big in too_big.items():
            limit = 3 * 64 * 64 if name == "work" else extractor.MAX_COMPOSE_WORK
            with self.subTest(name), mock.patch.object(extractor, "MAX_COMPOSE_WORK", limit):
                self._extract(self._build_scene(big, tex), title=name)
                self.assertIn(f"Main image: {name}.png", self.logs)
                shutil.rmtree(self.out)

    def test_layers_nested_too_deep_are_ignored(self):
        objects = [{"id": i, "parent": i - 1, "origin": "0 0 0"} for i in range(1, 80)]
        by_id = {o["id"]: o for o in objects}
        self.assertIsNotNone(extractor._resolve_layer_transform(by_id[64], by_id, (0, 0)))
        self.assertIsNone(extractor._resolve_layer_transform(by_id[79], by_id, (0, 0)))

    def test_model_files_are_read_once(self):
        layers = [{"image": "models/bg.json", "origin": "8 8 0", "size": "16 16"}] * 20
        entries = self._build_scene({"general": {"orthogonalprojection": {"width": 16, "height": 16}}, "objects": layers},
                                    {"bg": (self._solid_tex(16, 16, (1, 2, 3, 255)), "normal")})
        real_loads = json.loads
        with mock.patch.object(extractor.json, "loads", side_effect=real_loads) as loads:
            self._extract(entries)
        self.assertIn("Composed wallpaper: Composed Scene.png", self.logs)
        self.assertLess(loads.call_count, 10)

    def test_corrupt_nan_unhashable_and_parent_self_loop_never_crash(self):
        from PIL import Image
        # NaN/Inf/bool/unhashable id/parent + self-loop parent must not raise or double-apply
        scene = {
            "general": {"orthogonalprojection": {"width": 16, "height": 16}, "clearcolor": "nan 0 0"},
            "objects": [
                {"id": [1], "image": "models/bg.json", "origin": "8 8 0", "size": "16 16"},
                {"id": 11, "parent": [1], "image": "models/bg.json", "origin": "inf nan 0", "size": "16 16", "scale": True},
                {"id": 10, "parent": 10, "image": "models/fg.json", "origin": "8 8 0", "size": "8 8", "scale": "0.5 0.5", "alpha": 0.5},
            ],
        }
        entries = self._build_scene(scene, {
            "bg": (self._solid_tex(16, 16, (100, 0, 0, 255)), "normal"),
            "fg": (self._solid_tex(8, 8, (0, 200, 0, 255)), "translucent"),
        })
        self._extract(entries, title="Resilient Scene")
        with Image.open(self.out / "Resilient Scene.png") as im:
            # Self-loop id=10 applied once (scale 0.5 -> 4x4 at center, alpha 0.5 -> green ~100, not squared 0.25!)
            r, g, _b = im.getpixel((8, 8))
            self.assertTrue(45 <= r <= 55 and 95 <= g <= 105, (r, g))

        # Reserved Windows names with extensions/spaces before dot are sanitized before the dot
        for raw_title in ("CON.1", "CON .1"):
            d = self.tmp / f"res_{raw_title}"
            d.mkdir()
            (d / "project.json").write_text(json.dumps({"title": raw_title}))
            self.assertEqual(wallpaper_output_name(d), "CON_.1")


class FolderTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        # Resolved like the CLI resolves its input (Windows temp dirs can be 8.3 short names)
        self.tmp = Path(self._tmp.name).resolve()

    def tearDown(self):
        self._tmp.cleanup()

    def wallpaper(self, folder_name, title=None, files=None, wp_type="scene"):
        folder = self.tmp / "library" / folder_name
        folder.mkdir(parents=True)
        if title is not None:
            (folder / "project.json").write_text(json.dumps({"title": title, "type": wp_type}))
        for name, data in (files or {}).items():
            (folder / name).write_bytes(data)
        return folder

    def test_wallpaper_output_name(self):
        folder = self.wallpaper("123", 'Cool: "Night" City?. ', {"scene.pkg": b""})
        self.assertEqual(wallpaper_output_name(folder), "Cool_ _Night_ City_")
        self.assertEqual(wallpaper_output_name(folder / "scene.pkg"), "Cool_ _Night_ City_")
        self.assertEqual(wallpaper_output_name(self.wallpaper("456", None, {"scene.pkg": b""}) / "scene.pkg"), "456")
        self.assertEqual(wallpaper_output_name(self.wallpaper("loose", None, {"x.pkg": b""}) / "x.pkg"), "x")
        self.assertEqual(wallpaper_output_name(self.wallpaper("789", "con")), "con_")
        self.assertEqual(len(wallpaper_output_name(self.wallpaper("999", "a" * 300))), 60)

    def test_wallpaper_from_folder(self):
        folder = self.wallpaper("123", "Title", {"scene.pkg": b""})
        info = wallpaper_from_folder(folder)
        self.assertEqual((info.title, info.asset_path, info.wp_type), ("Title", folder / "scene.pkg", "scene"))
        self.assertIsNone(wallpaper_from_folder(folder / "scene.pkg"))

    def test_project_json_paths_stay_in_the_folder(self):
        # On Windows a UNC "file" or "preview" (//host/share/x) would be checked over the network
        outside = self.wallpaper("other", None, {"x.pkg": b"", "p.jpg": b""})
        folder = self.wallpaper("123")
        (folder / "project.json").write_text(json.dumps({"file": str(outside / "x.pkg"), "preview": str(outside / "p.jpg")}))
        info = wallpaper_from_folder(folder)
        self.assertEqual((info.pkg_path, info.preview_path), (None, None))

    def test_project_json_that_is_malformed_or_in_another_encoding(self):
        folder = self.wallpaper("123", None, {"scene.pkg": b""})
        good = json.dumps({"title": "Caf\u00e9", "type": "scene"}, ensure_ascii=False)
        for raw, title in ((good.encode("utf-8-sig"), "Caf\u00e9"), (good.encode("utf-16"), "Caf\u00e9"),
                           (b"[" * 200_000, "123"), (b'{"title": ' + b"9" * 4301 + b"}", "123"), (b"[1]", "123"),
                           (b"", "123"), (b'{"title": "\xff"}', "\ufffd")):
            with self.subTest(raw[:20]):
                (folder / "project.json").write_bytes(raw)
                self.assertEqual(wallpaper_from_folder(folder).title, title)
                self.assertEqual(wallpaper_output_name(folder / "scene.pkg"), title)
        (folder / "project.json").write_text('{"title": "bad\\ud800title"}')
        self.assertEqual(wallpaper_output_name(folder), "bad_title")
        self.assertEqual(read_project(folder / "missing"), {})

    def test_one_bad_wallpaper_does_not_stop_a_batch(self):
        bad = self.wallpaper("111", None, {"scene.pkg": pkg_bytes({"a.tex": RGBA_TEX})})
        (bad / "project.json").write_bytes(b"[" * 200_000)
        self.wallpaper("222", "Good", {"scene.pkg": pkg_bytes({"b" * 255 + ".tex": RGBA_TEX, "a.tex": RGBA_TEX})})
        result = self.run_cli(self.tmp / "library", "-o", self.tmp / "out")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(sorted(d.name for d in (self.tmp / "out").iterdir()), ["111", "Good"])
        self.assertTrue(list((self.tmp / "out/Good").glob("a.[bp][mn][pg]")))

    def test_unreadable_folder_is_reported_and_the_rest_found(self):
        self.wallpaper("111", "One", {"scene.pkg": b""})
        locked = self.wallpaper("222", "Two", {"scene.pkg": b""})
        self.wallpaper("333", "Three", {"scene.pkg": b""})
        library = self.tmp / "library"
        real_scandir = os.scandir

        def scandir(path):
            if str(path) == str(locked):
                raise PermissionError(13, "Permission denied", str(path))
            return real_scandir(path)

        with mock.patch.object(os, "scandir", scandir):
            found, skipped = find_wallpaper_assets(library)
            self.assertEqual([folder.name for folder, _ in found], ["111", "333"])
            self.assertEqual(skipped, [("222", "can't be read: Permission denied")])
        shutil.rmtree(library / "111")
        shutil.rmtree(library / "333")
        with mock.patch.object(os, "scandir", scandir):  # alone, it must not hide a folder of loose textures
            self.assertEqual(find_wallpaper_assets(library), ([], []))
        with mock.patch.object(os, "access", return_value=False):  # listed, but its files can't be opened
            self.assertEqual(find_wallpaper_assets(library), ([], []))

    def test_mpkg_is_found(self):
        folder = self.wallpaper("123", "Phone", {"wallpaper.mpkg": pkg_bytes({"a.tex": RGBA_TEX}, magic="PKGM0018")})
        loose = self.wallpaper("loose", None, {"a.MPKG": b"", "b.pkg": b""})
        self.assertEqual(wallpaper_from_folder(folder).asset_path, folder / "wallpaper.mpkg")
        found, _ = find_wallpaper_assets(self.tmp / "library")
        self.assertEqual([asset.name for _, asset in found], ["wallpaper.mpkg", "a.MPKG", "b.pkg"])
        self.assertEqual(found[1], (loose / "a.MPKG", loose / "a.MPKG"))
        extract_package(folder / "wallpaper.mpkg", self.tmp / "out", log_callback=lambda _: None)
        self.assertTrue(is_extracted(folder / "wallpaper.mpkg", self.tmp / "out"))

    def test_wallpaper_key(self):
        workshop = self.wallpaper("123", "Rain", {"scene.pkg": b""})
        named = self.wallpaper("mine", "Rain", {"scene.pkg": b""})
        loose = self.wallpaper("456", None, {"x.pkg": b""})
        self.assertEqual((wallpaper_key(workshop), wallpaper_key(workshop / "scene.pkg")), ("123", "123"))
        self.assertEqual(wallpaper_key(named / "scene.pkg"), os.path.normcase(named / "scene.pkg"))
        self.assertEqual(wallpaper_key(named), wallpaper_key(named / "scene.pkg"))
        self.assertEqual(wallpaper_key(loose / "x.pkg"), os.path.normcase(loose / "x.pkg"))

    def test_same_title_never_shares_a_folder(self):
        data = {"scene.pkg": pkg_bytes({"a.png": b"x"})}
        first, second, third = (self.wallpaper(i, t, data) / "scene.pkg"
                                for i, t in (("555", "Rain"), ("777", "Rain"), ("888", "rain")))
        out = self.tmp / "out"

        def run(*inputs):
            jobs = plan_outputs(list(inputs), out)
            for source, target in jobs:
                extract_package(source, target, log_callback=lambda _: None)
            return [target.name for _, target in jobs]

        self.assertEqual(run(second), ["Rain"])  # one at a time...
        self.assertEqual(run(first), ["Rain (555)"])
        self.assertEqual(run(first, second), ["Rain (555)", "Rain"])  # ...each gets its own folder back
        self.assertEqual([t.name for _, t in plan_outputs([first.parent, second.parent], out)],
                         ["Rain (555)", "Rain"])  # given as folders too
        self.assertEqual(output_owner(out / "Rain"), "777")
        self.assertEqual(plan_outputs([first, second, third], out)[2][1].name, "rain (888)")

        # A new wallpaper listed first can't take a folder that has an owner, whatever its case
        self.assertEqual([t.name for _, t in plan_outputs([third, second, first], out)],
                         ["rain (888)", "Rain", "Rain (555)"])
        texture = self.tmp / "Rain.tex"
        texture.write_bytes(RGBA_TEX)
        self.assertNotEqual(plan_outputs([texture], out)[0][1].name, "Rain")  # nor can a loose texture

        (out / "Rain" / MARKER_NAME).unlink()  # made by an older version, or the user's own folder
        self.assertEqual(plan_outputs([second], out)[0][1].name, "Rain (777)")
        (out / "Rain (777)").mkdir()
        self.assertEqual(plan_outputs([second], out)[0][1].name, "Rain (777)")  # empty: free to use
        (out / "Rain (777)/notes.txt").write_text("mine")
        self.assertEqual(plan_outputs([second], out)[0][1].name, "Rain (2)")

    def test_plan_outputs_for_textures_and_unusable_output(self):
        folder = self.wallpaper("tex", None, {"a.tex": RGBA_TEX})
        out = self.tmp / "out"
        (out / "a").mkdir(parents=True)
        (out / "a/a.png").write_bytes(b"x")
        self.assertEqual([t.name for _, t in plan_outputs([folder / "a.tex"] * 3, out)], ["a", "a (tex)", "a (2)"])
        pkg = self.wallpaper("1", "T", {"scene.pkg": b""}) / "scene.pkg"
        self.assertEqual(plan_outputs([pkg], out / "a/a.png"), [(pkg, out / "a/a.png/T")])  # a file: no endless search

    def test_video_output(self):
        video = self.wallpaper("123", "Clip", {"clip.mp4": MP4_BYTES}, wp_type="video") / "clip.mp4"
        out, logs = self.tmp / "new/out", []
        with mock.patch("wallpaper_engine_extractor.video_extractor.shutil.copy2", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            extract_video_file(video, out, log_callback=logs.append)
        self.assertFalse((self.tmp / "new").exists())
        for _ in range(2):  # into a new folder, then over itself
            extract_video_file(video, out, log_callback=logs.append)
            self.assertEqual(sorted(p.name for p in out.iterdir()), [MARKER_NAME, "clip.mp4"])
            self.assertTrue(is_extracted(video, out, cleanup_non_images=True))  # the options don't matter
        self.assertEqual(output_owner(out), "123")

        before = sorted(video.parent.iterdir())
        extract_video_file(video, log_callback=logs.append)
        self.assertEqual(sorted(video.parent.iterdir()), before)  # never a marker in Steam's folder

        (self.tmp / "taken/clip.mp4").mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, "in the way"):
            extract_video_file(video, self.tmp / "taken", log_callback=logs.append)

        # Cancelling via log_callback after copy2 finishes must discard the staged copy before publish
        cancelled_out = self.tmp / "cancelled_video"
        seen = []

        def cancel_before_publish(msg):
            seen.append(msg)
            if len(seen) >= 2:
                raise SystemExit

        with self.assertRaises(SystemExit):
            extract_video_file(video, cancelled_out, log_callback=cancel_before_publish)
        self.assertFalse(cancelled_out.exists())
        self.assertFalse(any(p.name.startswith(".wee-") for p in self.tmp.iterdir()))

    def run_cli(self, *args):
        return subprocess.run([sys.executable, str(ROOT / "main.py"), *map(str, args)],
                              capture_output=True, text=True, cwd=ROOT)

    def test_cli_directory_batch(self):
        self.wallpaper("111", "Scene One", {"scene.pkg": pkg_bytes(ENTRIES)})
        self.wallpaper("222", "Video Two", {"clip.mp4": MP4_BYTES})
        self.wallpaper("333", "Scene One", {"scene.pkg": pkg_bytes({"a.tex": RGBA_TEX})})
        self.wallpaper("444", None)  # nothing to extract
        out = self.tmp / "out"
        result = self.run_cli(self.tmp / "library", "-o", out)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue((out / "Scene One/materials/back.png").is_file()
                        or (out / "Scene One/materials/back.bmp").is_file())
        self.assertFalse((out / "Scene One/scene.json").exists())  # cleanup on by default
        self.assertTrue((out / "Scene One (333)").is_dir())
        self.assertEqual((out / "Video Two/clip.mp4").read_bytes(), MP4_BYTES)
        self.assertIn(f"Extracted 3 of 3 wallpaper(s) to: {out}", result.stdout)

    def test_cli_loose_packages_and_case_collisions(self):
        self.wallpaper("loose", None, {"a.pkg": pkg_bytes(ENTRIES), "b.pkg": pkg_bytes(ENTRIES)})
        self.wallpaper("777", "Rain", {"scene.pkg": pkg_bytes(ENTRIES)})
        self.wallpaper("888", "rain", {"scene.pkg": pkg_bytes(ENTRIES)})
        out = self.tmp / "out"
        result = self.run_cli(self.tmp / "library", "-o", out)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Extracted 4 of 4 wallpaper(s)", result.stdout)
        # NTFS is case-insensitive, so "rain" must not share "Rain"'s folder
        self.assertEqual(sorted(d.name for d in out.iterdir()), ["Rain", "a", "b", "rain (888)"])

    def test_cli_single_folder_and_flags(self):
        folder = self.wallpaper("555", "Solo", {"scene.pkg": pkg_bytes(ENTRIES)})
        out = self.tmp / "out"
        result = self.run_cli(folder, "-o", out, "--no-cleanup", "--no-tex-convert")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue((out / "Solo/scene.json").is_file())
        self.assertFalse(any((out / "Solo/materials").glob("*.png")))

    def test_cli_single_pkg_still_works(self):
        folder = self.wallpaper("666", "Solo", {"scene.pkg": pkg_bytes(ENTRIES)})
        result = self.run_cli(folder / "scene.pkg", "--all-mipmaps")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"Output: {folder / 'scene_extracted'}", result.stdout)
        self.assertTrue(list((folder / "scene_extracted/materials").glob("back_2x2.*")))

    def test_cli_skips_web_and_application_wallpapers(self):
        self.wallpaper("111", "Scene", {"scene.pkg": pkg_bytes(ENTRIES)})
        web = self.wallpaper("222", "Clock", {"index.html": b"<html></html>"}, wp_type="web")
        self.wallpaper("333", "Visualizer", {"app.exe": b"MZ"}, wp_type="application")
        out = self.tmp / "out"
        result = self.run_cli(self.tmp / "library", "-o", out)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('Skipped "Clock": web wallpaper, nothing to extract', result.stdout)
        self.assertIn('Skipped "Visualizer": application wallpaper, nothing to extract', result.stdout)
        self.assertIn("[1/1] Scene", result.stdout)
        self.assertIn(f"Extracted 1 of 1 wallpaper(s) to: {out} (1 with missing files, 2 skipped)", result.stdout)

        result = self.run_cli(web, "-o", out)
        self.assertEqual(result.returncode, 1)
        self.assertIn('"Clock" can\'t be extracted: web wallpaper', result.stderr)

    def test_cli_loose_textures(self):
        folder = self.tmp / "textures"
        (folder / "sub").mkdir(parents=True)
        (folder / "a.tex").write_bytes(RGBA_TEX)
        (folder / "sub/b.tex").write_bytes(RGBA_TEX)
        result = self.run_cli(folder, "-o", self.tmp / "out")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Extracted 2 of 2 texture(s)", result.stdout)
        self.assertTrue(list((self.tmp / "out").glob("a.*")) and list((self.tmp / "out/sub").glob("b.*")))
        result = self.run_cli(folder)  # no -o: next to each .tex
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(list(folder.glob("a.[bp][mn][pg]")) and list((folder / "sub").glob("b.[bp][mn][pg]")))

    def test_cli_version(self):
        result = self.run_cli("--version")
        self.assertRegex(result.stdout, r"^wallpaper-engine-extractor \d+\.\d+\.\d+")

    def test_cli_missing_input(self):
        result = self.run_cli(self.tmp / "nope")
        self.assertEqual(result.returncode, 1)
        self.assertIn("does not exist", result.stderr)

    def test_exe_without_console_opens_dropped_file_in_window(self):
        # The windowed exe has no stdout: a file dropped on its icon must open the window, not extract silently
        from wallpaper_engine_extractor import __main__ as cli
        with mock.patch.object(sys, "stdout", None), mock.patch.object(sys, "argv", ["exe", "scene.pkg"]), \
                mock.patch.object(cli, "_launch_gui") as gui, mock.patch.object(cli, "run_cli") as run:
            cli.main()
        gui.assert_called_once_with(Path("scene.pkg"))
        run.assert_not_called()

    def test_exe_without_console_opens_multiple_dropped_files_in_window(self):
        from wallpaper_engine_extractor import __main__ as cli
        with mock.patch.object(sys, "stdout", None), mock.patch.object(sys, "argv", ["exe", "a.pkg", "b.pkg"]), \
                mock.patch.object(cli, "_launch_gui") as gui, mock.patch.object(cli, "run_cli") as run:
            cli.main()
        gui.assert_called_once_with([Path("a.pkg"), Path("b.pkg")])
        run.assert_not_called()

    def test_cli_empty_input_is_rejected(self):
        result = self.run_cli("")
        self.assertEqual(result.returncode, 1)
        self.assertIn("cannot be empty", result.stderr)

    def test_cli_missing_tkinter_shows_helpful_error(self):
        code = (
            "import sys; sys.modules['tkinter'] = None; "
            "from wallpaper_engine_extractor.__main__ import main; "
            "sys.argv = ['wallpaper-engine-extractor']; main()"
        )
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=ROOT)
        self.assertEqual(result.returncode, 1)
        self.assertIn("python3-tk", result.stderr)
        self.assertIn("--help", result.stderr)


class SteamFinderTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name).resolve()
        for patcher in (mock.patch.object(Path, "home", return_value=self.home),
                        mock.patch.object(steam_finder.platform, "system", return_value="Linux"),
                        mock.patch.object(steam_finder, "_registry_steam_paths", return_value=[]),
                        mock.patch.dict(os.environ)):
            patcher.start()
            self.addCleanup(patcher.stop)
        os.environ.pop("XDG_DATA_HOME", None)

    def steam(self, root: Path, workshop_id: str):
        item = root / "steamapps/workshop/content/431960" / workshop_id
        item.mkdir(parents=True)
        (item / "project.json").write_text(json.dumps({"title": workshop_id}))
        # Steam lists its own folder as the first library, by its real path
        (root / "steamapps/libraryfolders.vdf").write_text(f'"libraryfolders" {{ "0" {{ "path" "{root}" }} }}')

    def ids(self):
        return sorted(wp.workshop_id for wp in steam_finder.find_installed_wallpapers())

    def test_symlinked_steam_root_is_listed_once(self):
        real = self.home / ".local/share/Steam"
        self.steam(real, "111")
        (self.home / ".steam").mkdir()
        try:
            (self.home / ".steam/steam").symlink_to(real, target_is_directory=True)
        except OSError:
            self.skipTest("symlinks not permitted")
        self.assertEqual(self.ids(), ["111"])

    def test_xdg_data_home_snap_and_flatpak(self):
        os.environ["XDG_DATA_HOME"] = str(self.home / "xdg")
        self.steam(self.home / "xdg/Steam", "111")
        self.steam(self.home / "snap/steam/common/.local/share/Steam", "222")
        self.steam(self.home / ".var/app/com.valvesoftware.Steam/data/Steam", "333")
        self.assertEqual(self.ids(), ["111", "222", "333"])

    def test_malformed_project_json_fields_and_traversal_do_not_crash(self):
        root = self.home / ".local/share/Steam"
        self.steam(root, "111")
        bad = root / "steamapps/workshop/content/431960/111"
        (bad / "project.json").write_text(json.dumps({
            "title": 123, "type": ["scene"], "file": {"nested": True}, "preview": 999
        }))
        self.steam(root, "222")
        traversal = root / "steamapps/workshop/content/431960/222"
        (traversal / "project.json").write_text(json.dumps({
            "title": "Bad", "type": "scene", "file": "../111/evil.pkg", "preview": "C:\\Windows\\win.ini"
        }))
        (root / "steamapps/workshop/content/431960/111/evil.pkg").write_bytes(b"x")
        found = {wp.workshop_id: wp for wp in steam_finder.find_installed_wallpapers()}
        self.assertEqual(sorted(found), ["111", "222"])
        self.assertEqual((found["111"].title, found["111"].wp_type), ("111", "unknown"))
        self.assertIsNone(found["222"].asset_path)
        self.assertIsNone(found["222"].preview_path)

    def test_case_insensitive_asset_lookup_and_unreadable_library(self):
        root = self.home / ".local/share/Steam"
        self.steam(root, "111")
        scene = root / "steamapps/workshop/content/431960/111"
        (scene / "project.json").write_text(json.dumps({"title": "S", "file": "Scene.PKG", "preview": "Preview.JPG"}))
        (scene / "scene.pkg").write_bytes(b"pkg")
        (scene / "preview.jpg").write_bytes(b"jpg")

        self.steam(root, "222")
        video = root / "steamapps/workshop/content/431960/222"
        (video / "project.json").write_text(json.dumps({"title": "V", "type": "video"}))
        (video / "CLIP.MP4").write_bytes(b"mp4")

        w1 = steam_finder.wallpaper_from_folder(scene)
        w2 = steam_finder.wallpaper_from_folder(video)
        self.assertEqual(w1.pkg_path, scene / "scene.pkg")
        self.assertEqual(w1.preview_path, scene / "preview.jpg")
        self.assertEqual(w2.video_path, video / "CLIP.MP4")

        bad_dir = mock.MagicMock(spec=Path)
        bad_dir.iterdir.side_effect = PermissionError("denied")
        good_dir = root / "steamapps/workshop/content/431960"
        with mock.patch.object(steam_finder, "find_workshop_content_dirs", return_value=[bad_dir, good_dir]):
            self.assertEqual(self.ids(), ["111", "222"])


if __name__ == "__main__":
    unittest.main()
