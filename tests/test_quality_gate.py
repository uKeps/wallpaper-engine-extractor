"""Quality, security, architecture and test-suite lint gates.

Prevents regressions in security boundaries, optional-dependency guards, release version
consistency and test quality before anything can merge or release.
"""

import ast
import io
import json
import re
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PKG_DIR = ROOT / "wallpaper_engine_extractor"
TESTS_DIR = ROOT / "tests"

FORBIDDEN_CALLS = {"eval", "exec", "compile", "__import__"}
FORBIDDEN_ATTR_CALLS = {
    ("os", "system"),
    ("os", "popen"),
    ("pickle", "load"),
    ("pickle", "loads"),
    ("marshal", "loads"),
    ("tempfile", "mktemp"),
    ("yaml", "load"),
}
NETWORK_MODULES = {
    "urllib.request", "http.client", "http.server", "requests", "httpx", "aiohttp", "ftplib", "smtplib", "socket",
}
OPTIONAL_DEPS = {"PIL", "tkinterdnd2"}


def _imported_names(node: ast.AST) -> list[str]:
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if isinstance(node, ast.ImportFrom) and node.module:
        return [node.module]
    return []


def _imported_roots(node: ast.AST) -> list[str]:
    return [name.split(".")[0] for name in _imported_names(node)]


def _is_guarded_try_import(tree: ast.Module, target_node: ast.AST) -> bool:
    """True when target_node sits directly inside a `try: ... except ImportError:` block."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Try):
            catches_import_error = any(
                h.type is None
                or (isinstance(h.type, ast.Name) and h.type.id in {"ImportError", "ModuleNotFoundError", "Exception"})
                or (
                    isinstance(h.type, ast.Tuple)
                    and any(isinstance(e, ast.Name) and e.id in {"ImportError", "ModuleNotFoundError"} for e in h.type.elts)
                )
                for h in node.handlers
            )
            if catches_import_error and any(child is target_node for child in ast.walk(ast.Module(body=node.body, type_ignores=[]))):
                return True
    return False


class SecurityAndArchitectureGateTests(unittest.TestCase):
    def _prod_files(self) -> list[Path]:
        return sorted(PKG_DIR.rglob("*.py"))

    def test_no_dangerous_dynamic_execution_or_shell_true_in_production(self):
        violations: list[str] = []
        for path in self._prod_files():
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    if isinstance(node.func, ast.Name) and node.func.id in FORBIDDEN_CALLS:
                        violations.append(f"{path.name}:{node.lineno}: forbidden call {node.func.id}()")
                    if isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
                        pair = (node.func.value.id, node.func.attr)
                        if pair in FORBIDDEN_ATTR_CALLS:
                            violations.append(f"{path.name}:{node.lineno}: forbidden call {pair[0]}.{pair[1]}()")
                    for kw in node.keywords:
                        if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                            violations.append(f"{path.name}:{node.lineno}: subprocess called with shell=True")
        self.assertEqual(violations, [], "\n".join(violations))

    def test_single_network_boundary_contract(self):
        """Only updater.py may use network HTTP libraries (socket allowed in gui.py only for gethostname)."""
        violations: list[str] = []
        for path in self._prod_files():
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                for name in _imported_names(node):
                    matched = next((net for net in NETWORK_MODULES if name == net or name.startswith(net + ".")), None)
                    if not matched:
                        continue
                    if path.name == "updater.py" and matched == "urllib.request":
                        continue
                    if path.name == "gui.py" and matched == "socket":
                        continue
                    violations.append(f"{path.name}:{node.lineno}: unexpected network import {name!r}")
        self.assertEqual(violations, [], "\n".join(violations))

    def test_optional_dependencies_are_always_guarded(self):
        """PIL and tkinterdnd2 must never be imported without an ImportError fallback."""
        violations: list[str] = []
        for path in self._prod_files():
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                for root in _imported_roots(node):
                    if root in OPTIONAL_DEPS and not _is_guarded_try_import(tree, node):
                        violations.append(f"{path.name}:{node.lineno}: unguarded optional import {root!r}")
        self.assertEqual(violations, [], "\n".join(violations))


class ReleaseMetadataGateTests(unittest.TestCase):
    def test_version_info_pyproject_and_package_version_agree(self):
        from wallpaper_engine_extractor.__main__ import package_version

        version_text = (ROOT / "assets/version_info.txt").read_text(encoding="utf-8")
        pyproject_text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")

        filevers = re.search(r"filevers=\((\d+),\s*(\d+),\s*(\d+),\s*(\d+)\)", version_text)
        prodvers = re.search(r"prodvers=\((\d+),\s*(\d+),\s*(\d+),\s*(\d+)\)", version_text)
        file_str = re.search(r'StringStruct\("FileVersion",\s*"(\d+\.\d+\.\d+\.\d+)"\)', version_text)
        prod_str = re.search(r'StringStruct\("ProductVersion",\s*"(\d+\.\d+\.\d+\.\d+)"\)', version_text)
        self.assertTrue(all((filevers, prodvers, file_str, prod_str)), "Missing version fields in assets/version_info.txt")

        expected_tuple = filevers.groups()
        self.assertEqual(prodvers.groups(), expected_tuple)
        expected_quad = ".".join(expected_tuple)
        self.assertEqual(file_str.group(1), expected_quad)
        self.assertEqual(prod_str.group(1), expected_quad)

        semver = ".".join(expected_tuple[:3])
        self.assertEqual(package_version(), semver)

        pattern_match = re.search(r"pattern\s*=\s*'([^']+)'", pyproject_text)
        self.assertIsNotNone(pattern_match)
        hatch_match = re.search(pattern_match.group(1), version_text)
        self.assertIsNotNone(hatch_match)
        self.assertEqual(hatch_match.group("version"), semver)

    def test_pyinstaller_spec_bundles_required_runtime_assets(self):
        spec_text = (ROOT / "WallpaperExtractor.spec").read_text(encoding="utf-8")
        self.assertIn("wallpaper_engine_extractor/assets/icon.ico", spec_text)
        self.assertIn("assets/version_info.txt", spec_text)
        self.assertTrue((PKG_DIR / "assets/icon.ico").is_file())


class TestSuiteLintGateTests(unittest.TestCase):
    """Lints the test suite itself so empty, shadowed or undiscoverable tests can never sneak in."""

    def test_all_test_files_have_valid_unique_non_empty_tests(self):
        test_files = sorted(TESTS_DIR.glob("test_*.py"))
        self.assertGreaterEqual(len(test_files), 6)
        issues: list[str] = []
        total_tests = 0

        for path in test_files:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            classes = [n for n in tree.body if isinstance(n, ast.ClassDef)]
            if not classes:
                issues.append(f"{path.name}: no test classes defined")
            for cls in classes:
                seen_names: set[str] = set()
                for item in cls.body:
                    if not isinstance(item, ast.FunctionDef) or not item.name.startswith("test_"):
                        continue
                    total_tests += 1
                    if item.name in seen_names:
                        issues.append(f"{path.name}:{item.lineno}: duplicate test name {cls.name}.{item.name}")
                    seen_names.add(item.name)

                    # Strip leading docstring and ensure executable assertions/code remain
                    body = list(item.body)
                    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) and isinstance(body[0].value.value, str):
                        body = body[1:]
                    is_noop = (
                        not body
                        or all(
                            isinstance(stmt, ast.Pass)
                            or (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and stmt.value.value is Ellipsis)
                            for stmt in body
                        )
                    )
                    if is_noop:
                        issues.append(f"{path.name}:{item.lineno}: empty no-op test {cls.name}.{item.name}")

        self.assertEqual(issues, [], "\n".join(issues))
        self.assertGreaterEqual(total_tests, 200)


class AdversarialE2EGateTests(unittest.TestCase):
    """End-to-end adversarial battery verifying hostile inputs never exhaust disk/memory or leak temp files."""

    def test_hostile_package_battery_and_broken_pipe(self):
        sys.path.insert(0, str(TESTS_DIR))
        from builders import mip, pkg_bytes, tex_bytes
        from wallpaper_engine_extractor import extractor

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rgba = tex_bytes(size=(4, 4), images=[[mip(4, 4, b"\x11\x22\x33\xff" * 16)]])

            # 1. Overlap bomb: 2000 entries pointing to the same 32 KB slice (~64 MB virtual)
            buf = io.BytesIO()
            hdr = b"PKGV0024"
            buf.write(struct.pack("<I", len(hdr)) + hdr + struct.pack("<I", 2000))
            for i in range(2000):
                name = f"f{i}.png".encode()
                buf.write(struct.pack("<I", len(name)) + name + struct.pack("<II", 0, 32768))
            buf.write(b"\x89PNG\r\n\x1a\n" + b"\x00" * (32768 - 8))
            overlap_pkg = root / "overlap.pkg"
            overlap_pkg.write_bytes(buf.getvalue())
            probs: list[str] = []
            res = extractor.extract_package(
                overlap_pkg, root / "out_overlap", cleanup_non_images=True, log_callback=lambda _: None, problems=probs
            )
            self.assertLessEqual(len(res), 3)
            self.assertGreater(len(probs), 1990)
            self.assertFalse(list(root.rglob(".wee-*")))

            # 2. Combined traversal + UNC + reserved Windows device names + reserved marker/temp names
            mixed_pkg = root / "mixed.pkg"
            mixed_pkg.write_bytes(pkg_bytes({
                "../../escape.png": b"x",
                "//evil.invalid/share/leak.png": b"x",
                "CON.tex": rgba,
                "materials/NUL.png": b"x",
                "AUX/bad.png": b"x",
                ".wallpaper-extractor.json": b"{}",
                ".wee-deadbeef/x.png": b"x",
                "safe.png": b"\x89PNG\r\n\x1a\n",
            }))
            mixed_probs: list[str] = []
            mixed_res = extractor.extract_package(
                mixed_pkg, root / "out_mixed", cleanup_non_images=True, log_callback=lambda _: None, problems=mixed_probs
            )
            self.assertEqual([p.name for p in mixed_res], ["safe.png"])
            self.assertEqual(len(mixed_probs), 7)
            self.assertFalse(list(root.rglob(".wee-*")))

            # 3. Broken pipe through CLI never prints a Python traceback
            lib = root / "lib"
            for i in range(15):
                d = lib / str(5000 + i)
                d.mkdir(parents=True)
                (d / "project.json").write_text(json.dumps({"title": f"Item {i}", "type": "scene"}), encoding="utf-8")
                (d / "scene.pkg").write_bytes(pkg_bytes({"scene.json": b"{}", "materials/bg.tex": rgba}))
            proc = subprocess.Popen(
                [sys.executable, str(ROOT / "main.py"), str(lib), "-o", str(root / "out_pipe")],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            self.assertIsNotNone(proc.stdout)
            self.assertIsNotNone(proc.stderr)
            proc.stdout.readline()
            proc.stdout.close()
            stderr_text = proc.stderr.read().decode("utf-8", errors="replace")
            proc.stderr.close()
            proc.wait(timeout=15)
            self.assertNotIn("Traceback", stderr_text)
            if (root / "out_pipe").exists():
                self.assertFalse(list((root / "out_pipe").rglob(".wee-*")))


if __name__ == "__main__":
    unittest.main()
