<img src="https://raw.githubusercontent.com/uKeps/wallpaper-engine-extractor/master/assets/icon.png" width="64" align="right" alt="">

# Wallpaper Engine Extractor

Get the original image or video out of a Wallpaper Engine wallpaper. It unpacks `scene.pkg` and converts `.tex` textures to normal images, so you can use the picture as a regular desktop background.

[![Latest release](https://img.shields.io/github/v/release/uKeps/wallpaper-engine-extractor?label=version)](https://github.com/uKeps/wallpaper-engine-extractor/releases/latest)
[![Downloads](https://img.shields.io/github/downloads/uKeps/wallpaper-engine-extractor/total)](https://github.com/uKeps/wallpaper-engine-extractor/releases)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](https://github.com/uKeps/wallpaper-engine-extractor/blob/master/LICENSE)

<p align="center">
  <a href="https://github.com/uKeps/wallpaper-engine-extractor/releases/latest/download/WallpaperExtractor.exe">
    <img src="https://img.shields.io/badge/Download_for_Windows-WallpaperExtractor.exe-2563eb?style=for-the-badge&logo=windows" alt="Download WallpaperExtractor.exe for Windows">
  </a>
  <br>
  <sub>Windows 10 and 11 · one file, no install · no Python, .NET or RePKG needed · <a href="#is-it-safe-windows-says-it-protected-my-pc">is it safe?</a></sub>
</p>

<p align="center"><img src="https://raw.githubusercontent.com/uKeps/wallpaper-engine-extractor/master/assets/screenshot.png" width="460" alt="Wallpaper Engine Extractor after extracting a wallpaper"></p>

## How to use

1. Open `WallpaperExtractor.exe`.
2. Click **Find in Steam** and pick one or several wallpapers from the list (it finds every wallpaper you've downloaded, with thumbnails, search, type filter, and **A–Z / Recent** sorting). Or drag Workshop folders onto the window.
3. Click **Extract**, then **Open folder** (or **Set wallpaper** to apply the extracted background in one click).

Your files land in **`Desktop\Wallpaper Extracted\<wallpaper title>`**. Click **Change** to save somewhere else.

## What you get

- **Scene wallpapers:** every image inside, as PNG (or JPG, when that's how it was packed). Animated textures also come out as a `.gif`.
- **The main image:** a copy of the scene's background, named after the wallpaper, at the top of its folder.
- **Video wallpapers:** the original `.mp4` or `.webm`, copied out.
- **Just the pictures:** "Only keep images and videos" (on by default) throws away everything else: shaders, scripts, sounds, fonts and settings files. Check **Keep audio** if you also want the wallpaper's music (`.mp3`, `.ogg`, `.wav`), or **Only save main image** to keep a single ready-to-use background image per wallpaper.
- **Phone packages:** wallpapers exported for the Wallpaper Engine phone app (`.mpkg`) work like `scene.pkg`.

Compressed (DXT and ETC2), LZ4-packed and animated textures are all handled. Details are in [docs/FORMAT.md](https://github.com/uKeps/wallpaper-engine-extractor/blob/master/docs/FORMAT.md).

## FAQ

#### Where are my files?

In `Wallpaper Extracted` on your Desktop, one folder per wallpaper, named after its title. Click **Open folder** after extracting to jump straight there.

Two wallpapers with the same title get a folder each: the second one is named `Title (Workshop ID)`.

#### I extracted the same wallpapers again and nothing happened

When you extract several wallpapers at once, the ones that are already in the output folder, unchanged and extracted with the same options, are skipped. The list says **Already extracted** next to them. To redo one, extract it on its own: a single wallpaper is always extracted again.

#### A wallpaper failed. Why?

The reason is written under its name in the list, and in full under **Show log**. The most common one is a texture in a format the app can't read yet: the other images of that wallpaper are still saved. A wallpaper that fails, or that you interrupt by closing the window, leaves nothing half-done in the output folder.

#### What is the `.wallpaper-extractor.json` file in each folder?

A small note the app leaves so it knows which wallpaper a folder belongs to, and can skip it next time. It is hidden on Windows. Deleting it is harmless: the app then no longer knows the folder is its own, and extracts that wallpaper into a new folder, `Title (Workshop ID)`. The same happens once with folders made by version 1.3.0 or older, which don't have the note.

#### Why do I get several images instead of one?

A scene wallpaper is built from layers: a background, plus things like rain, particles or a character drawn on top. Wallpaper Engine combines and animates them live. The extractor gives you each layer as its own image, and puts a copy of the main one (usually the background) at the top of the folder, named after the wallpaper. The live effects can't be saved as a picture, so record your screen if you want the animated version.

#### Does it work on web or application wallpapers?

No. They show up in the list but can't be extracted. A web wallpaper is a web page and an application wallpaper is a program, so neither has an image or video file to pull out. Scene and video wallpapers both work.

#### Do I need to own Wallpaper Engine?

Yes. The extractor reads wallpapers that Wallpaper Engine has already downloaded through the Steam Workshop. Subscribe to a wallpaper first, then it shows up under **Find in Steam**.

#### Is it safe? Windows says it "protected my PC"

The exe isn't code signed. Signing costs money every year, which is hard to justify for a free tool. Because of that, Windows shows a warning for any new download from an unknown publisher.

- **"Windows protected your PC" (blue screen):** click **More info**, then **Run anyway**.
- **Blocked by Smart App Control with no "Run anyway" button** (some Windows 11 PCs): [run it from source](#run-from-source-linux-macos-command-line) instead. Don't turn Smart App Control off for this: on many PCs it can't be turned back on without reinstalling Windows.

The exe is built from this repository's source by GitHub Actions. Each release includes a `checksums.txt` so you can check that your download matches: run `Get-FileHash WallpaperExtractor.exe` in PowerShell and compare the hash.

#### How do I update?

When a newer version is out, an **Update to x.y.z** button shows up at the top of the window. Click it and your browser downloads the new `WallpaperExtractor.exe`. Use it in place of the old file.

Version 1.3.0 and older don't have this button: get the new exe from the [releases page](https://github.com/uKeps/wallpaper-engine-extractor/releases/latest) once, and later versions will tell you.

#### Does the app go online?

Only for that update check. Each time the window opens, it asks GitHub for the number of the latest release. Nothing about you or your wallpapers is sent, and the app works the same with no internet. To turn the check off, set the environment variable `WALLPAPER_EXTRACTOR_NO_UPDATE_CHECK=1`. The command line never checks.

#### Does it work on Linux or macOS?

There's no Linux or macOS download, but the app runs from source on both ([see below](#run-from-source-linux-macos-command-line)). **Find in Steam** checks the usual Steam folders on Linux, including Flatpak Steam, and on macOS.

#### How is this different from RePKG?

[RePKG](https://github.com/notscuffed/repkg) is the command-line tool this project's texture decoding is modeled on. This app is a standalone reimplementation with a window, Steam auto-detection and a one-click extract, so you don't need to download RePKG or use a terminal.

## Run from source (Linux, macOS, command line)

You need [Python 3.10+](https://www.python.org/downloads/). On Windows, check "Add Python to PATH" during install. On Linux, the window also needs your distro's Tk package (`python3-tk` on Debian/Ubuntu); the command line works without it.

```bash
git clone https://github.com/uKeps/wallpaper-engine-extractor.git
cd wallpaper-engine-extractor
pip install -r requirements.txt   # optional
python main.py                    # opens the app
```

`pip install` is optional. Without it, extraction still works, but decoded textures are saved as BMP instead of PNG, there's no `.gif` for animated textures, no thumbnails in the Steam list, and no drag and drop.

<details>
<summary><b>Command line</b></summary>

```bash
python main.py --list-wallpapers                    # installed wallpapers: title, ID, type, file
python main.py "path/to/scene.pkg"                  # output goes to scene_extracted/ next to the .pkg
python main.py "path/to/scene.pkg" -o out           # choose the output folder
python main.py "path/to/texture.tex" -o out         # a single .tex, .mpkg, or an .mp4/.webm, works the same way
python main.py ".../workshop/content/431960" -o out # a whole folder: one subfolder per wallpaper, skipping the ones already there
```

| Option | What it does |
|---|---|
| `-o, --output PATH` | Output folder. Default: `<name>_extracted` next to a `.pkg` or folder, and the input's own folder for a `.tex` or video |
| `--no-tex-convert` | Keep `.tex` files as they are |
| `--all-mipmaps` | Save every mipmap size, not just the largest |
| `--no-cleanup` | Keep everything in the package: shaders, JSON, scripts, sounds and so on |
| `--keep-audio` | Keep audio files (`.mp3`, `.wav`, `.ogg`, etc.) when cleaning up non-image files |
| `--main-only` | Save only the main (or composed) image for each scene wallpaper |
| `--overwrite` | For a folder: extract again the wallpapers that are already in the output, instead of skipping them |
| `--gui` | Open the app even when arguments are given |
| `--list-wallpapers` | List installed Wallpaper Engine wallpapers and exit |

Errors and warnings go to stderr, the rest to stdout. The last line says `Done!`, or `Finished with errors.` with what failed. The exit code is 0 when every wallpaper was extracted, 1 when one failed, and 130 after Ctrl-C, which keeps the wallpapers already finished.

</details>

To contribute or build the exe, see [CONTRIBUTING.md](https://github.com/uKeps/wallpaper-engine-extractor/blob/master/CONTRIBUTING.md).

## Disclaimer

For personal use, like saving the picture of a wallpaper you're subscribed to. Wallpapers belong to their creators. Don't redistribute extracted files without the creator's permission.

## License

[MIT](https://github.com/uKeps/wallpaper-engine-extractor/blob/master/LICENSE) © uKeps
