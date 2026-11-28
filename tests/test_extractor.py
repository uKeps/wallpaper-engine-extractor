import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from builders import mip, pkg_bytes, scene_pkg_entries, tex_bytes
from wallpaper_engine_extractor import tex_parser as tp
from wallpaper_engine_extractor.extractor import compose_scene_image, extract_package, parse_package, wallpaper_output_name
from wallpaper_engine_extractor import steam_finder
from wallpaper_engine_extractor.steam_finder import wallpaper_from_folder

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
        return sorted(p.relative_to(self.out).as_posix() for p in self.out.rglob("*") if p.is_file())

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
        with self.assertRaisesRegex(ValueError, "Couldn't decode any image"):
            extract_package(self.pkg, self.out, cleanup_non_images=True, log_callback=self.logs.append)
        self.assertTrue((self.out / "a.tex").is_file())  # nothing lost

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
                if name != "cut data":  # header failures must not leave an empty folder behind
                    self.assertFalse(self.out.exists())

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
        self.assertIn(f"Extracted 1 of 1 wallpaper(s) to: {out} (2 skipped, nothing to extract)", result.stdout)

        result = self.run_cli(web, "-o", out)
        self.assertEqual(result.returncode, 1)
        self.assertIn('"Clock" can\'t be extracted: web wallpaper', result.stdout)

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
        self.assertIn("does not exist", result.stdout)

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
        self.assertIn("cannot be empty", result.stdout)

    def test_cli_missing_tkinter_shows_helpful_error(self):
        code = (
            "import sys; sys.modules['tkinter'] = None; "
            "from wallpaper_engine_extractor.__main__ import main; "
            "sys.argv = ['wallpaper-engine-extractor']; main()"
        )
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=ROOT)
        self.assertEqual(result.returncode, 1)
        self.assertIn("python3-tk", result.stdout)
        self.assertIn("--help", result.stdout)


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
