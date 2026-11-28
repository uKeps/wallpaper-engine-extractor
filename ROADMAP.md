# Wallpaper Engine Extractor — Roadmap

## Now
<!-- In progress. At most 3. Each names its branch/PR when it has one. -->

## Next
<!-- Ordered; the top item is what starts when Now frees up. At most 10. -->
1. winget: write portable manifests for 1.2.0 (`uKeps.WallpaperEngineExtractor`) and submit to microsoft/winget-pkgs — why: no Wallpaper Engine extractor is on winget; Windows is the main audience
2. AUR: `wallpaper-engine-extractor` PKGBUILD built with python-build/python-installer from the release tarball — why: empty niche, low effort
3. Batch polish in the GUI: type filter (`scene`/`video`) and skip-already-extracted option — why: multi-select, multi-drop and duplicate-title handling are in; these two round out large-library batch runs
4. Demo GIF in the README (Find in Steam → Extract → Open folder) — why: search visitors decide on the first screen
5. AlternativeTo listing as a RePKG alternative — why: discovery outside GitHub search

## Debt
<!-- Known problems we are living with. Never deleted silently: fixed, or moved to Done. -->
| ID | Problem | Risk if ignored | Fix idea |
|----|---------|-----------------|----------|
| D1 | The exe is built windowed (`console=False`, `sys.stdout` is `None`), so CLI flags passed to it print nothing (`--version`, `--list-wallpapers`). A single file opened with the exe now opens the window (2026-11-20, #12) | Users of the winget command alias think the CLI is broken | Keep docs saying the CLI is from source; or `AttachConsole` + reopen `CONOUT$` / ship a separate console shim |
| D2 | Scene composition covers static 2D image layers (position, alignment, scale, rotation, alpha, tint, normal/translucent/additive blending); live shaders, particles, puppets and video backgrounds are not rendered | Scenes driven primarily by shaders, 3D puppets or video layers won't match the live engine frame | Only solvable by running an actual shader/engine renderer |
| D3 | Unsigned PyInstaller onefile exe | Defender/SmartScreen false positives, manual review on winget | See O1 |
| D4 | `WallpaperBrowserDialog` decodes all preview thumbnails before showing the list | Slow startup on Workshop libraries with 500+ items | Lazy/incremental thumbnail decoding in batches |

## Decisions pending
<!-- Questions only a human can settle. Each states the options and a recommendation. -->
- O1 — Code signing — options: apply to SignPath Foundation (free for OSS built in public CI) / stay unsigned with published checksums — recommend: apply after v1.2.0 ships, because winget and AV friction grow with reach

## Ideas
- Check #14 on a real Windows machine at 100% and 150% scaling, light and dark — value: DPI awareness and the DWM title bar were only exercised by CI, never looked at
<!-- Suggestions not yet committed to. Cheap to add, cheap to drop. -->
- Skip already-extracted wallpapers unless `--overwrite` (RePKG `--overwrite`) — value: re-running on a library doesn't redo everything
- `--only` / `--ignore` extension filters (RePKG `-e`/`-i`) — value: modders who want shaders or models only
- Export as an editable project (project.json, preview, `.tex-json`) — value: creators and modders, RePKG `-c` parity
- Output folders by author/title plus `metadata.json` — value: people backing up their library
- `.mpkg` (mobile) packages — value: low; their ETC textures aren't decoded by any tool yet
- GitHub Pages landing page answering "extract / get mp4 / use on Linux" — value: long-tail search traffic
- Short YouTube tutorial — value: existing guides are old and RePKG/.bat based
- Not doing: rendering animated scenes to video (100h+), promoting on the Wallpaper Engine Steam community hub (the main extraction guide there was removed for breaking its guidelines)

## Done (recent)
<!-- Last ~10 items, newest first, each with its PR/commit. Older ones: delete; git has them. -->
- 2026-11-28 — v1.3.0: GUI batch extraction (multi-select in Find in Steam, multi-file Browse, cross-platform multi-drop, scrollable queue with stop/progress and duplicate-title handling), 2D `scene.json` layer compositor, 8K RGBA8888 (256 MiB) `.tex` sprite-sheet support, Linux default file manager (`gio open`) fix, and Windows/Linux UI+UX+QA hardening
- 2026-11-20 — Dropped PyPI publishing: the exe is the product, other platforms run from source (#16)
- 2026-11-20 — v1.2.0 tagged: exe and checksum on the GitHub release (#15)
- 2026-11-20 — New look: neutral zinc palette (follows the Windows light/dark setting), dashed drop zone, file card with preview and status, footer actions, log behind "Show log"; crisp on scaled Windows displays (DPI aware) with a dark title bar; first Tk smoke tests (#14)
- 2026-11-20 — Path/GIF hardening, Steam scan survives unreadable drives, a file opened with the exe opens the window (#12)
- 2026-11-20 — Never open a path from a wallpaper that leaves its folder (Windows UNC/NTLM leak), skip tiny stretched textures as the main image (#13)
- 2026-10-31 — Save a copy of the scene's main image at the top of the output folder (#11)
- 2026-10-31 — Fix Linux Steam paths (Snap, `XDG_DATA_HOME`, symlink dedup), report skipped web/application wallpapers, convert loose `.tex` folders, and add `--version` (#10)
- 2026-10-30 — Installable from PyPI as `wallpaper-engine-extractor`; package renamed from `src` (#9)
- 2026-10-30 — README rewritten for end users, format notes moved to docs/FORMAT.md (#8)
- 2026-10-29 — Repo description, topics and homepage set for search (`gh repo edit`, no PR)
