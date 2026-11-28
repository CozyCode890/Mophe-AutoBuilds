import unittest
from unittest.mock import patch, Mock

from src import playstore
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


if __name__ == "__main__":
    unittest.main()
