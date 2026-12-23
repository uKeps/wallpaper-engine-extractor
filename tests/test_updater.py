"""The update check: what counts as a newer release, and that nothing about it can bother the user."""

import os
import unittest
from unittest import mock

from wallpaper_engine_extractor import updater

TAG_URL = "https://github.com/uKeps/wallpaper-engine-extractor/releases/tag/"


class FakeResponse:
    """What urlopen returns after following the release page's redirect."""

    def __init__(self, final_url):
        self.final_url = final_url

    def geturl(self):
        return self.final_url

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class ParseVersionTest(unittest.TestCase):
    def test_release_tags(self):
        self.assertEqual(updater.parse_version("1.4.0"), (1, 4, 0))
        self.assertEqual(updater.parse_version("v1.10.2"), (1, 10, 2))
        self.assertLess(updater.parse_version("1.9.0"), updater.parse_version("1.10.0"))  # not text order

    def test_anything_else_is_not_a_version(self):
        for text in ("unknown", "", "1.4", "1.4.0-beta", "v1.4.0rc1", "latest", "1.4.0/../x"):
            self.assertIsNone(updater.parse_version(text), text)


class LatestVersionTest(unittest.TestCase):
    def latest(self, final_url):
        with mock.patch.object(updater.urllib.request, "urlopen", return_value=FakeResponse(final_url)) as urlopen:
            version = updater.latest_version()
        return version, urlopen

    def test_version_comes_from_the_tag_the_release_page_redirects_to(self):
        version, urlopen = self.latest(TAG_URL + "v1.4.0")
        self.assertEqual(version, "1.4.0")
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, updater.RELEASE_PAGE)
        self.assertEqual(request.get_method(), "HEAD")  # the page itself is never downloaded
        self.assertTrue(urlopen.call_args.kwargs["timeout"])  # never hangs on a dead connection

    def test_no_release_or_an_unexpected_page_is_no_version(self):
        for final_url in (
            "https://github.com/uKeps/wallpaper-engine-extractor/releases",  # a repo with no release yet
            "https://github.com/login?return_to=x",
            "https://example.com/uKeps/wallpaper-engine-extractor/releases/tag/v9.9.9",  # not GitHub
            TAG_URL + "nightly",
        ):
            self.assertIsNone(self.latest(final_url)[0], final_url)


class NewerVersionTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop(updater.OPT_OUT_ENV, None)

    def newer(self, current, latest):
        with mock.patch.object(updater, "latest_version", return_value=latest):
            return updater.newer_version(current)

    def test_only_a_higher_version_is_an_update(self):
        self.assertEqual(self.newer("1.3.0", "1.4.0"), "1.4.0")
        self.assertEqual(self.newer("1.9.0", "1.10.0"), "1.10.0")
        self.assertIsNone(self.newer("1.4.0", "1.4.0"))
        self.assertIsNone(self.newer("1.5.0", "1.4.0"))  # a build newer than the last release

    def test_unknown_versions_are_never_an_update(self):
        self.assertIsNone(self.newer("unknown", "1.4.0"))  # a wheel that lost its metadata
        self.assertIsNone(self.newer("1.3.0", None))

    def test_offline_or_broken_network_is_silent(self):
        for error in (OSError("no route to host"), TimeoutError(), ValueError("bad url"), RuntimeError("anything")):
            with mock.patch.object(updater, "latest_version", side_effect=error):
                self.assertIsNone(updater.newer_version("1.3.0"))

    def test_opt_out_makes_no_request(self):
        os.environ[updater.OPT_OUT_ENV] = "1"
        with mock.patch.object(updater, "latest_version", return_value="9.9.9") as latest:
            self.assertIsNone(updater.newer_version("1.3.0"))
        latest.assert_not_called()


if __name__ == "__main__":
    unittest.main()
