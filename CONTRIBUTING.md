# Contributing

Thanks for helping out. To run the app from source, see [Run from source](README.md#run-from-source-linux-macos-command-line) in the README.

Python 3.12 in practice, **3.10+ minimum**: the code uses PEP 604 unions (`Path | None`).

## Workflow

`master` is protected: changes land only through a pull request, and the CI gates must pass.

- `lint`: ruff bug + security rules (`[tool.ruff.lint]` in `pyproject.toml`), pinned version, plus `compileall`.
- `test-minimal`: Python 3.10 with no optional dependencies, the install path the README promises.
- `test-linux-full`: Linux Python 3.12 with Pillow and `xvfb-run` covering GUI and Steam browser tests.
- `test-packaging`: builds the sdist and wheel, checks bundled assets (`icon.ico`), installs the wheel in a clean venv and smoke-tests the CLI.
- `build`: Windows, Python 3.12, unit tests with Pillow, then the exe, verifying its embedded PE version and checksum.
- `release`: runs on `v*` tags only after every check above passes, re-verifies the tag and SHA256 checksum, and publishes the GitHub release.

Run the same checks locally before pushing:

```bash
python -m unittest discover -s tests
pipx run ruff==0.12.0 check .
```

`tests/test_quality_gate.py` enforces security invariants (no dynamic execution or `shell=True`, single network boundary in `updater.py`, guarded optional imports), release version consistency, and test-suite lint rules (no empty or shadowed tests).

Commits and PR titles follow [Conventional Commits](https://www.conventionalcommits.org/). Everything in the repo is in English: code, comments, docs, commit messages.

Releases: bump `assets/version_info.txt` in a PR, then push a `v*` tag. That file is the only place the version lives: `pyproject.toml` reads the package version from its `ProductVersion` line. The tag makes `build.yml` attach the exe and `checksums.txt` to the release. `build.yml` can also be run by hand from the Actions tab; the exe and checksum then show up as a build artifact instead of a release. The app is not published to PyPI: Windows users get the exe, everyone else runs it from source.

## Optional dependencies are genuinely optional

Pillow and tkinterdnd2 are both listed in `requirements.txt`, but the app must keep working without them. Every use is behind a `HAS_PILLOW` / `HAS_DND` guard with a real fallback: hand-built BMP output in `wallpaper_engine_extractor/tex_parser.py`, plain `tk.Tk` in `wallpaper_engine_extractor/gui.py`. An unguarded import of either one silently breaks the no-dependencies install path that the README promises (`test-minimal` catches it).

## An extraction leaves nothing half-done

`extract_package` and `extract_video_file` write into a temporary folder (`.wee-…`, in or next to the output) and move the result into place at the end. A failure, Ctrl-C or a closed window therefore leaves the output folder as it was. To cancel a running extraction, raise from `log_callback`: nothing in `wallpaper_engine_extractor/extractor.py` may call it inside a `try` that swallows exceptions.

The last thing written to an output folder is `.wallpaper-extractor.json`: which wallpaper the folder belongs to, from which file and with which options. `plan_outputs` reads it to keep two wallpapers with the same title apart, and `is_extracted` to skip what is already there. It is hidden on Windows, where a hidden file can't be written over, only replaced: a test that changes it deletes it first. Run the suite on Windows after touching anything the app writes.

Wallpapers come from the Workshop, so every size read from a file is checked against a limit before memory or disk is spent on it (`MAX_*` in `extractor.py` and `tex_parser.py`). A new format or field needs its limit and a test with a hostile value.

## One network request, and only from the window

The app goes online for one thing: `wallpaper_engine_extractor/updater.py` asks GitHub which release is the latest, and `gui.main()` starts that check when the window opens. The README promises users nothing else is sent, so don't add another request without changing that promise. The command line stays offline. So do the tests: `App()` alone never checks, only `gui.main()` does, and a test that needs a result patches `updater.newer_version`.

## Packaging

`.\build.ps1` produces `dist\WallpaperExtractor.exe` (PyInstaller, onefile, windowed, about 17 MB). Python, Tk, Pillow and the `tkdnd` Tcl package are all bundled in.

Runtime assets live inside the package (`wallpaper_engine_extractor/assets/`), so the wheel ships them, and must be resolved through `resource_path()` in `wallpaper_engine_extractor/gui.py`. A plain relative path works from a source checkout and breaks inside the bundle, where files live under `sys._MEIPASS`; a new asset also needs a `datas` entry in `WallpaperExtractor.spec`. The top-level `assets/` folder holds only what the README and the exe build use.

**If drag-and-drop stops working in a build but works from source, look here first.** tkinterdnd2 ships its support as a Tcl package (`tkdnd`) of `.dll`/`.tcl` files, not as ordinary imports. PyInstaller's contrib hook collects them today. If that ever regresses, `App` in `wallpaper_engine_extractor/gui.py` falls back to plain `tk.Tk` and drag-and-drop just disappears, with no exception and no log line.

The executable is deliberately **unsigned**. A code signing certificate is a recurring yearly cost, and an OV certificate would not even grant immediate SmartScreen reputation. Please open an issue before proposing a signing step; the published SHA256 checksum is the intended substitute. If signing ever happens, [SignPath Foundation](https://signpath.org/) is the route to look at: it gives open source projects that build in public CI a free certificate. See the [README](README.md#is-it-safe-windows-says-it-protected-my-pc) for what users are told.
