"""Handles Wallpaper Engine video wallpapers (.mp4/.webm).

Unlike scene wallpapers, video wallpapers store the finished video file directly
with no .pkg container to parse, so "extracting" one just means copying it out
of the Steam Workshop folder into the chosen output location.
"""

import shutil
from pathlib import Path

from wallpaper_engine_extractor.extractor import (
    find_clashes,
    output_marker,
    publish,
    resolve_output_dir,
    staging_folder,
)

SUPPORTED_VIDEO_EXTENSIONS = {".mp4", ".webm"}


def extract_video_file(video_path: Path, output_dir: Path | None = None, log_callback=None) -> Path:
    """Copy a Wallpaper Engine video wallpaper into the output directory.

    A copy that fails or is interrupted leaves nothing behind, and raising from log_callback cancels it.

    Args:
        video_path: Path to the .mp4 or .webm file.
        output_dir: Optional output directory. Defaults to the same directory as the video.
        log_callback: Optional callable for logging progress (e.g. log_callback(message)).

    Returns:
        Path to the copied video file.
    """
    video_path = Path(video_path)
    if not video_path.is_file():
        raise FileNotFoundError(f"Video file not found: {video_path}")
    if video_path.suffix.lower() not in SUPPORTED_VIDEO_EXTENSIONS:
        raise ValueError(f"Unsupported video format: {video_path.suffix}")

    output_dir = video_path.parent if output_dir is None else Path(output_dir)
    dest = resolve_output_dir(output_dir)
    log = log_callback or print

    name = video_path.name
    if (dest / name).resolve() == video_path.resolve():
        # No marker here: this is Steam's own folder
        log(f"Video wallpaper already in output location: {name}")
        return output_dir / name

    log(f"Copying video wallpaper: {name}...")
    marker = output_marker(video_path)
    with staging_folder(dest) as stage:
        shutil.copy2(video_path, stage / name)
        clashes = find_clashes(dest, [name], video_path)
        if clashes:
            raise ValueError(f"Can't save {name}: {clashes[name]}")
        # Logged before the move: after it, a log_callback that raises could no longer undo the copy
        log(f"Saved 1 file(s) to {output_dir}")
        publish(stage, dest, [name], {**marker, "complete": True})
    return output_dir / name
