# Wallpaper Engine Extractor — Roadmap

## Now
<!-- In progress. At most 3. Each names its branch/PR when it has one. -->

## Next
<!-- Ordered; the top item is what starts when Now frees up. At most 10. -->
1. winget: write portable manifests for 1.4.0 (`uKeps.WallpaperEngineExtractor`) and submit to microsoft/winget-pkgs — why: no Wallpaper Engine extractor is on winget; Windows is the main audience
2. AUR: `wallpaper-engine-extractor` PKGBUILD built with python-build/python-installer from the release tarball — why: empty niche, low effort
3. Demo GIF in the README (Find in Steam → Extract → Open folder) — why: search visitors decide on the first screen, and the best presented tool in this niche shows 11 of them
4. README in Simplified Chinese — why: the Chinese-first GUIs in this niche have 4 to 16 times our downloads, and every GUI above 100 stars but ours ships Chinese
5. AlternativeTo listing as a RePKG alternative — why: discovery outside GitHub search (RePKG itself has no page there yet)

## Debt
<!-- Known problems we are living with. Never deleted silently: fixed, or moved to Done. -->
| ID | Problem | Risk if ignored | Fix idea |
|----|---------|-----------------|----------|
| D1 | The exe is built windowed (`console=False`, `sys.stdout` is `None`), so CLI flags passed to it print nothing (`--version`, `--list-wallpapers`). A single file opened with the exe now opens the window (2026-11-20, #12) | Users of the winget command alias think the CLI is broken | Keep docs saying the CLI is from source; or `AttachConsole` + reopen `CONOUT$` / ship a separate console shim |
| D2 | Scene composition covers static 2D image layers (position, alignment, scale, rotation, alpha, tint, normal/translucent/additive blending); live shaders, particles, puppets and video backgrounds are not rendered | Scenes driven primarily by shaders, 3D puppets or video layers won't match the live engine frame | Only solvable by running an actual shader/engine renderer |
| D3 | Unsigned PyInstaller onefile exe | Defender/SmartScreen false positives, manual review on winget | See O1 |
| D5 | Two extractions into the same output folder at the same time share one temporary folder | One of them fails with a file-not-found error; the other finishes | A temporary name per process, plus a sweep of stale ones |
| D6 | Without Pillow, a small `.tex` inside the limits can still write about 2 GiB of BMP and take minutes of CPU | A hostile wallpaper is slow and disk-hungry on the no-dependencies install | Lower `MAX_TOTAL_MIPMAP_BYTES` when Pillow is missing |
| D7 | An embedded image that isn't an image is saved as it is and counted as a success; converting a loose `.tex` writes through a symlink already in the output folder | A garbage `.png` in the output; a write outside the folder only if the user's folder already holds such a link | Check the magic bytes of embedded images; resolve the target before writing, as packages do |
| D8 | On a Linux Tk built without Xft (uv's Python, some pyenv builds) the window renders in the bitmap `fixed` font, and `theme.py` has no fallback list | The app looks broken to people who run it from source that way | A font fallback list, and a line in the README |
| D9 | The `×` on a queue row and the log aren't reachable by keyboard; redirected output on a full disk ends with exit code 1 and no message | Keyboard-only users can't remove one item; a rare silent failure in scripts | `takefocus` and key bindings on the row; tell `ENOSPC` from a closed pipe |

## Decisions pending
<!-- Questions only a human can settle. Each states the options and a recommendation. -->
- O1 — Code signing — options: apply to SignPath Foundation (free for OSS built in public CI) / stay unsigned with published checksums — recommend: apply after v1.2.0 ships, because winget and AV friction grow with reach
- O2 — Output folders made by 1.3.0 or older have no marker — options: treat them as someone else's, so the wallpaper goes to `Title (ID)` next to the old folder, once (what 1.4.0 does) / adopt a marker-less folder with the same title — recommend: adopt, if people re-extract whole libraries after upgrading; the mixing it allows back is limited to those old folders
- O3 — Redoing a whole batch in the window — options: none, extract one at a time or delete the folder (what 1.4.0 does) / an "Extract again" choice next to Extract when everything is already there — recommend: add it the first time someone asks; `--overwrite` covers the command line

## Ideas
- Check #14 on a real Windows machine at 100% and 150% scaling, light and dark — value: DPI awareness and the DWM title bar were only exercised by CI, never looked at
<!-- Suggestions not yet committed to. Cheap to add, cheap to drop. -->
- `--only` / `--ignore` extension filters (RePKG `-e`/`-i`) — value: modders who want shaders or models only
- Export as an editable project (project.json, preview, `.tex-json`) — value: creators and modders, RePKG `-c` parity
- Output folders by author/title plus `metadata.json` — value: people backing up their library
- Answer "how do I get the animated version" with the phone export: Wallpaper Engine can send a wallpaper to the phone app as a pre-rendered `.mpkg`, and its MP4 comes out of 1.4.0 — value: the most repeated question in RePKG's issues; needs checking on a real export first
- One-line run for Linux and macOS: `uvx --from git+https://github.com/uKeps/wallpaper-engine-extractor@v1.4.0 wallpaper-engine-extractor` — value: no clone, no pip; good for the command line, but see D8 for the window
- BC7 and 16-bit float textures (formats 10 to 15) — value: unknown; only linux-wallpaperengine lists them and no user has reported one
- GitHub Pages landing page answering "extract / get mp4 / use on Linux" — value: long-tail search traffic
- Short YouTube tutorial — value: existing guides are old and RePKG/.bat based
- Not doing: rendering animated scenes to video (100h+), promoting on the Wallpaper Engine Steam community hub (the main extraction guide there was removed for breaking its guidelines)

## Done (recent)
<!-- Last ~10 items, newest first, each with its PR/commit. Older ones: delete; git has them. -->
- 2026-12-23 — v1.4.0: an update button fed by one request to GitHub; `.mpkg` packages and ETC2 textures; extraction through a temporary folder, so nothing is left half-done; a bad `project.json`, file name or folder no longer stops a batch; limits against hostile wallpapers; a marker per output folder that keeps equal titles apart and lets a batch skip what is already extracted (`--overwrite`); Find in Steam draws only the visible rows, loads thumbnails lazily, works from the keyboard and filters by type (fixes D4); the reason of a failure on its row, errors on stderr; the cleanup keeps only images and videos (#18)
- 2026-11-28 — v1.3.0: GUI batch extraction (multi-select in Find in Steam, multi-file Browse, cross-platform multi-drop, scrollable queue with stop/progress and duplicate-title handling), 2D `scene.json` layer compositor, 8K RGBA8888 (256 MiB) `.tex` sprite-sheet support, Linux default file manager (`gio open`) fix, and Windows/Linux UI+UX+QA hardening
- 2026-11-20 — Dropped PyPI publishing: the exe is the product, other platforms run from source (#16)
- 2026-11-20 — v1.2.0 tagged: exe and checksum on the GitHub release (#15)
- 2026-11-20 — New look: neutral zinc palette (follows the Windows light/dark setting), dashed drop zone, file card with preview and status, footer actions, log behind "Show log"; crisp on scaled Windows displays (DPI aware) with a dark title bar; first Tk smoke tests (#14)
- 2026-11-20 — Path/GIF hardening, Steam scan survives unreadable drives, a file opened with the exe opens the window (#12)
- 2026-11-20 — Never open a path from a wallpaper that leaves its folder (Windows UNC/NTLM leak), skip tiny stretched textures as the main image (#13)
- 2026-10-31 — Save a copy of the scene's main image at the top of the output folder (#11)
- 2026-10-31 — Fix Linux Steam paths (Snap, `XDG_DATA_HOME`, symlink dedup), report skipped web/application wallpapers, convert loose `.tex` folders, and add `--version` (#10)
- 2026-10-30 — Installable from PyPI as `wallpaper-engine-extractor`; package renamed from `src` (#9)
