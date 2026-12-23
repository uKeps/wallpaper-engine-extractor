"""Checks GitHub for a newer release.

The only network request the app makes: the window asks once when it opens, the command line
never does. Nothing is sent but the request itself, and setting WALLPAPER_EXTRACTOR_NO_UPDATE_CHECK
turns it off.
"""

import os
import re
import urllib.request

RELEASE_PAGE = "https://github.com/uKeps/wallpaper-engine-extractor/releases/latest"
EXE_DOWNLOAD = RELEASE_PAGE + "/download/WallpaperExtractor.exe"
OPT_OUT_ENV = "WALLPAPER_EXTRACTOR_NO_UPDATE_CHECK"


def parse_version(text: str) -> tuple[int, int, int] | None:
    """"1.4.0" or "v1.4.0" as (1, 4, 0); None for anything else, like a pre-release or "unknown"."""
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", text)
    return tuple(map(int, match.groups())) if match else None


def latest_version(timeout: float = 5) -> str | None:
    """The newest release's version, read from the tag its page redirects to.

    A HEAD request, so the page is never downloaded, and not the GitHub API, which limits
    requests per IP address.
    """
    request = urllib.request.Request(RELEASE_PAGE, method="HEAD")  # noqa: S310 - pinned HTTPS GitHub URL
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - pinned HTTPS GitHub URL
        match = re.fullmatch(r"https://github\.com/[^/]+/[^/]+/releases/tag/(v?[\d.]+)", response.geturl())
    return match.group(1).removeprefix("v") if match and parse_version(match.group(1)) else None


def newer_version(current: str) -> str | None:
    """The latest release's version when it is newer than current; None when up to date, offline or opted out."""
    if os.environ.get(OPT_OUT_ENV):
        return None
    try:
        latest = latest_version()
    except Exception:  # offline, proxy, GitHub down: an update check must never get in the user's way
        return None
    mine, theirs = parse_version(current), parse_version(latest or "")
    return latest if mine and theirs and theirs > mine else None
