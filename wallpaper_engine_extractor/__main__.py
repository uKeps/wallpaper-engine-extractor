"""Command-line entry point: `wallpaper-engine-extractor`, `python -m wallpaper_engine_extractor`."""

import argparse
import contextlib
import errno
import os
import re
import sys
from importlib import metadata
from pathlib import Path

from wallpaper_engine_extractor.extractor import (
    DISK_ERRORS,
    extract_package,
    failure_reason,
    is_extracted,
    plan_outputs,
)
from wallpaper_engine_extractor.steam_finder import PACKAGE_EXTENSIONS, find_wallpaper_assets
from wallpaper_engine_extractor.tex_parser import extract_tex_file
from wallpaper_engine_extractor.video_extractor import extract_video_file, SUPPORTED_VIDEO_EXTENSIONS


class OutputClosed(BaseException):
    """Whoever was reading the output is gone (`| head`). Like Ctrl-C, not a failure of one wallpaper."""


def say(*args, error=False):
    """Print to stdout, or to stderr for errors."""
    try:
        print(*args, file=sys.stderr if error else sys.stdout)
    except BrokenPipeError as e:
        raise OutputClosed from e
    except OSError as e:
        # On Windows a closed pipe raises OSError(EINVAL=22); real disk errors (ENOSPC/EROFS/EIO) must propagate.
        if e.errno in DISK_ERRORS:
            raise
        if e.errno in (errno.EPIPE, errno.EINVAL):
            raise OutputClosed from e
        raise


def extract_one(input_path: Path, output_dir: Path | None, options: dict, problems: list[str]) -> Path:
    """Extract a single package, .tex or video file and return where the output went.

    problems receives "<file>: <reason>" for each file of a package that couldn't be extracted.
    """
    suffix = input_path.suffix.lower()
    if suffix in PACKAGE_EXTENSIONS:
        output_dir = output_dir or input_path.parent / f"{input_path.stem}_extracted"
        extract_package(input_path, output_dir, **options, log_callback=say, problems=problems)
    elif suffix == ".tex":
        output_dir = output_dir or input_path.parent
        say(f"Reading texture: {input_path.name}...")
        imgs = extract_tex_file(input_path, output_dir, options["extract_all_mipmaps"], log_callback=say)
        say(f"Successfully extracted {len(imgs)} image(s) from .tex container.")
        for img in imgs:
            say(f"Created: {img.name}")
    elif suffix in SUPPORTED_VIDEO_EXTENSIONS:
        output_dir = output_dir or input_path.parent
        say(f"Processing video wallpaper: {input_path.name}...")
        output_video = extract_video_file(input_path, output_dir, log_callback=say)
        say(f"Created: {output_video.name}")
    else:
        raise ValueError("Unsupported file format. Must be .pkg, .mpkg, .tex, .mp4, .webm, or a folder")
    return output_dir


def warn_about_problems(label: str, problems: list[str]):
    if problems:
        say(f"Warning: {label}: {len(problems)} file(s) couldn't be extracted (first: {problems[0]})", error=True)


def package_version() -> str:
    """The version_info.txt next to the sources (checkout, exe), else the installed metadata (wheel)."""
    try:
        text = (Path(__file__).resolve().parent.parent / "assets" / "version_info.txt").read_text(
            encoding="utf-8", errors="replace"
        )
        return re.search(r'"ProductVersion", "(\d+\.\d+\.\d+)', text).group(1)
    except (OSError, AttributeError):
        pass
    try:
        return metadata.version("wallpaper-engine-extractor")
    except metadata.PackageNotFoundError:
        return "unknown"


def run_cli(args):
    """Execute the extraction in CLI mode."""
    if not args.input or not args.input.strip():
        say("Error: Input path cannot be empty.", error=True)
        sys.exit(1)
    if args.main_only and args.no_tex_convert:
        say("Error: --main-only cannot be combined with --no-tex-convert.", error=True)
        sys.exit(1)
    input_path = Path(args.input).resolve()
    output_dir = Path(args.output) if args.output else None
    options = {
        "extract_tex": not args.no_tex_convert,
        "extract_all_mipmaps": args.all_mipmaps,
        "cleanup_non_images": not args.no_cleanup,
        "keep_audio": args.keep_audio,
        "main_only": args.main_only,
    }

    if input_path.is_dir():
        wallpapers, skipped = find_wallpaper_assets(input_path)
        for title, reason in skipped:
            if wallpapers:
                say(f'Skipped "{title}": {reason}')
            else:
                say(f'Error: "{title}" can\'t be extracted: {reason}', error=True)
        jobs = []  # (label, asset, output dir)
        if wallpapers:
            kind, output_root = "wallpaper", output_dir or input_path.parent / f"{input_path.name}_extracted"
            plan = plan_outputs([folder for folder, _asset in wallpapers], output_root)
            jobs = [(out.name, asset, out) for (_folder, asset), (_input, out) in zip(wallpapers, plan)]
        elif not skipped:
            # Loose textures, like RePKG's -t: converted next to themselves, or mirrored into -o
            kind, output_root = "texture", output_dir or input_path
            # os.path.isdir never raises: a texture that can't be read fails alone, when its turn comes
            for tex in sorted(p for p in input_path.rglob("*") if p.suffix.lower() == ".tex" and not os.path.isdir(p)):
                rel = tex.relative_to(input_path)
                jobs.append((rel.as_posix(), tex, output_root / rel.parent))
        if not jobs:
            if not skipped:
                say(f"Error: No wallpaper (.pkg, .mpkg, video or .tex) found under: {input_path}", error=True)
            sys.exit(1)
        failed = incomplete = already = 0
        for n, (label, asset, out) in enumerate(jobs, 1):
            say(f"\n[{n}/{len(jobs)}] {label}")
            if not args.overwrite and is_extracted(asset, out, **options):
                already += 1
                say("Already extracted, skipped")
                continue
            problems: list[str] = []
            try:
                extract_one(asset, out, options, problems)
            except Exception as e:
                failed += 1
                say(f"Error during extraction of {label}: {failure_reason(e)}", error=True)
                continue
            incomplete += bool(problems)
            warn_about_problems(label, problems)
        notes = ", ".join(f"{count} {text}" for count, text in (
            (failed, "failed"),
            (incomplete, "with missing files"),
            (already, "already extracted, use --overwrite to redo"),
            (len(skipped), "skipped"),
        ) if count)
        say(f"\n{'Finished with errors.' if failed or incomplete else 'Done!'} "
            f"Extracted {len(jobs) - failed - already} of {len(jobs)} {kind}(s) to: {output_root}"
            + (f" ({notes})" if notes else ""))
        if failed:
            sys.exit(1)
        return

    if not input_path.is_file():
        say(f"Error: Input path does not exist: {input_path}", error=True)
        sys.exit(1)

    problems = []
    try:
        output = extract_one(input_path, output_dir, options, problems)
    except Exception as e:
        say(f"Error during extraction: {failure_reason(e)}", error=True)
        sys.exit(1)
    warn_about_problems(input_path.name, problems)
    say(f"{'Finished with errors.' if problems else 'Done!'} Output: {output}")


def list_installed_wallpapers():
    """Print installed Wallpaper Engine Steam Workshop wallpapers and their extractable asset paths."""
    from wallpaper_engine_extractor.steam_finder import find_installed_wallpapers

    wallpapers = find_installed_wallpapers()
    if not wallpapers:
        say("No Wallpaper Engine workshop items found.")
        return

    say(f"Found {len(wallpapers)} wallpaper(s):\n")
    for wp in wallpapers:
        location = str(wp.asset_path) if wp.asset_path else "No extractable asset found"
        say(f"[{wp.workshop_id}] {wp.title} ({wp.wp_type})")
        say(f"    {location}")


def _launch_gui(paths: Path | list[Path] | None = None):
    try:
        from wallpaper_engine_extractor.gui import main as launch_gui
    except ImportError as e:
        if e.name in ("tkinter", "_tkinter") or "tkinter" in str(e).lower():
            say(
                "Error: Tkinter is not installed, so the window cannot open "
                "(on Debian/Ubuntu, install python3-tk). Pass a file or folder to use the CLI, or run with --help.",
                error=True
            )
            sys.exit(1)
        raise
    launch_gui(paths)


def run_command(command, *args):
    """Run a CLI command, ending without a traceback on Ctrl-C, on a disk error or when its output is closed."""
    try:
        try:
            command(*args)
        except KeyboardInterrupt:
            say("Stopped. Wallpapers already extracted were kept.", error=True)
            sys.exit(130)
        except OSError as e:  # e.g. the input is inside a folder without permission or disk full
            with contextlib.suppress(OSError):
                say(f"Error: {failure_reason(e)}", error=True)
            sys.exit(1)
    except OutputClosed:
        # Python flushes both at exit, and would complain about the closed pipe there
        with contextlib.suppress(Exception):  # e.g. a stream that isn't a real file
            devnull = os.open(os.devnull, os.O_WRONLY)
            for stream in (sys.stdout, sys.stderr):
                os.dup2(devnull, stream.fileno())
        sys.exit(1)


def main():
    # Avoid crashes when workshop titles contain characters outside the console's codepage.
    # Line by line even into a pipe: `| head` stops the work early, and stderr stays in order.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace", line_buffering=True)

    # The exe has no console (sys.stdout is None): files dropped on its icon, or opened with it,
    # go to the window instead of being extracted silently next to those files
    if sys.stdout is None and len(sys.argv) >= 2 and not any(a.startswith("-") for a in sys.argv[1:]):
        dropped = [Path(a) for a in sys.argv[1:]]
        _launch_gui(dropped[0] if len(dropped) == 1 else dropped)
        return

    # If no arguments are provided, default to launching the GUI
    if len(sys.argv) == 1:
        _launch_gui()
        return

    # CLI Arguments Parser
    parser = argparse.ArgumentParser(
        description="Extract Wallpaper Engine .pkg and .mpkg files and convert .tex textures to standard images."
    )
    parser.add_argument("--version", action="version", version=f"wallpaper-engine-extractor {package_version()}")
    parser.add_argument(
        "input",
        nargs="?",
        help="Path to a scene.pkg or .mpkg, a .tex file, a video wallpaper (.mp4/.webm), or a folder "
             "(every wallpaper found under it is extracted into its own subfolder)."
    )
    parser.add_argument(
        "-o", "--output",
        help="Directory to save extracted files. Defaults to '<pkg_name>_extracted' (or '<folder>_extracted' for a folder)."
    )
    parser.add_argument(
        "--no-tex-convert",
        action="store_true",
        help="Keep .tex files as they are instead of converting them to images."
    )
    parser.add_argument(
        "--all-mipmaps",
        action="store_true",
        help="Extract all mipmap sizes instead of only the highest resolution texture."
    )
    parser.add_argument(
        "--no-cleanup",
        action="store_true",
        help="Disable cleaning up non-image files (keeps shaders, scene.json, scripts, etc.)."
    )
    parser.add_argument(
        "--keep-audio",
        action="store_true",
        help="Keep audio files (.mp3, .wav, .ogg, etc.) when cleaning up non-image files."
    )
    parser.add_argument(
        "--main-only",
        action="store_true",
        help="Save only the main (or composed) image for each scene wallpaper."
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Extract again the wallpapers that were already extracted, instead of skipping them (for a folder)."
    )
    parser.add_argument(
        "--gui",
        action="store_true",
        help="Force launch the Graphical User Interface."
    )
    parser.add_argument(
        "--list-wallpapers",
        action="store_true",
        help="List installed Wallpaper Engine Steam Workshop wallpapers and exit."
    )

    args = parser.parse_args()

    if args.list_wallpapers:
        run_command(list_installed_wallpapers)
        return

    if args.gui or args.input is None:
        _launch_gui(Path(args.input) if args.input else None)
    else:
        run_command(run_cli, args)


if __name__ == "__main__":
    main()
