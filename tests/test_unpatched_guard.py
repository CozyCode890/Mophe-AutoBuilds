import unittest
from unittest.mock import patch, Mock

from src import playstore, utils
from src.__main__ import _mostly_unpatched


class TestMostlyUnpatched(unittest.TestCase):

    def test_rejects_when_the_source_patches_all_failed(self):
        output = "ERROR: Failed: Hide ads\nERROR: Failed: Hide Meta AI\nINFO: Applied: Disable Play Store updates"
        self.assertEqual(_mostly_unpatched(output), ["Hide Meta AI", "Hide ads"])

    def test_allows_a_few_failures(self):
        output = "INFO: Applied: A\nINFO: Applied: B\nERROR: Failed: C"
        self.assertEqual(_mostly_unpatched(output), [])

    def test_ignores_second_copy_of_a_bundle(self):
        output = "INFO: Applied: A\nINFO: Applied: B\nERROR: Failed: A\nERROR: Failed: B"
        self.assertEqual(_mostly_unpatched(output), [])

    def test_rejects_when_the_source_patches_were_all_skipped(self):
        output = (
            'INFO: Skipping "Hide ads": incompatible with com.facebook.katana 589.0.0.103.55\n'
            'INFO: Skipping "Hide Reels": incompatible with com.facebook.katana 589.0.0.103.55\n'
            "INFO: Applied: Disable Play Store updates"
        )
        self.assertEqual(_mostly_unpatched(output), ["Hide Reels", "Hide ads"])

    def test_allows_output_without_patch_lines(self):
        self.assertEqual(_mostly_unpatched("Saved to out.apk"), [])
        self.assertEqual(_mostly_unpatched(None), [])


class TestPinnedVersionCodes(unittest.TestCase):

    CONFIG = {"package": "com.example", "version_codes": {"1.0": [11, 12, 13]}}

    @patch("src.playstore._merge_splits", return_value=False)
    @patch("src.playstore._download_splits", side_effect=[False, True])
    @patch("src.playstore._run_info")
    @patch("src.playstore._tool_available", return_value=True)
    def test_tries_pinned_codes_in_order(self, _tool, info: Mock, download: Mock, _merge):
        playstore.get_download_link("1.0", "example", self.CONFIG)
        self.assertEqual([c.args[2] for c in download.call_args_list], ["11", "12"])
        info.assert_not_called()


class TestBundleVersionCode(unittest.TestCase):
    """The build named by the patch bundle wins over Play's latest of that version."""

    @patch.dict("src.playstore._exodus_cache", clear=True)
    @patch.dict("src.utils.cli_version_codes",
                {("com.example", "2.0"): {"armeabi_v7a": 136, "arm64_v8a": 137}}, clear=True)
    @patch("src.playstore._download_splits", return_value=False)
    @patch("src.playstore._run_info")
    @patch("src.playstore._tool_available", return_value=True)
    def test_downloads_the_arm64_build(self, _tool, info: Mock, download: Mock):
        for arch in ("arm64-v8a", "universal"):
            playstore.get_download_link("2.0", "example", {"package": "com.example", "arch": arch})
        self.assertEqual([c.args[2] for c in download.call_args_list], ["137", "137"])
        info.assert_not_called()

    def test_reads_short_version_codes(self):
        self.assertEqual(playstore._parse_info_output("│ Version │ 1.3.2 (132) │"), ("1.3.2", "132"))

    @patch.dict("src.utils.cli_version_codes",
                {("com.example", "2.0"): {"armeabi_v7a": 136}}, clear=True)
    def test_never_uses_another_abi(self):
        self.assertIsNone(utils.get_cli_version_code("com.example", "2.0", "arm64-v8a"))


if __name__ == "__main__":
    unittest.main()
