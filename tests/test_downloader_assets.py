import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src import downloader


class TestReleaseAssets(unittest.TestCase):

    def test_skips_tool_apks_but_keeps_integrations(self):
        names = ["patches-0.28.0.mpp", "hush-unpacker-0.28.0.apk", "revanced-integrations-1.0.apk"]
        release = {"assets": [{"name": n, "browser_download_url": n} for n in names]}
        source = [{"name": "example"}, {"user": "someone", "repo": "example"}]

        cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as tmp:
            os.chdir(tmp)
            try:
                Path("sources").mkdir()
                Path("sources/example.json").write_text(json.dumps(source), encoding="utf-8")
                with patch("src.downloader.utils.detect_release", return_value=release), \
                        patch("src.downloader.download_resource", side_effect=Path):
                    files, _ = downloader.download_required("example")
            finally:
                os.chdir(cwd)

        self.assertEqual([f.name for f in files], [names[0], names[2]])


if __name__ == "__main__":
    unittest.main()
