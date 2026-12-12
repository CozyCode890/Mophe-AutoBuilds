import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src import reseam

YT = "com.google.android.youtube"


def entry(id_, name, package=YT, versions=("2.0", "1.0")):
    compat = {"kind": "packages", "packages": [{"package": package, "versions": list(versions)}]}
    return {"bundle": "rvx", "id": id_, "name": name, "compatibility": compat}


class TestReseam(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        index = self.dir / "patches.json"
        index.write_text(json.dumps({"releases": [{"patches": [
            entry("yt.gms", "GmsCore support"),
            entry("yt.ads", "Hide ads", versions=("2.0", "10.0", "1.0")),
            entry("music.gms", "GmsCore support", package="music", versions=("9.0",)),
            {"bundle": "rvx", "id": "all.sig", "name": "Spoof signature", "compatibility": {"kind": "universal"}},
        ]}]}))
        self.patches = reseam.load_patches(index, YT)
        self.cli = self.dir / reseam.CLI_ASSET
        self.cli.touch()

    def run_patch(self, output, include=(), exclude=()):
        with patch("src.reseam.utils.run_process", return_value=output) as run:
            result = reseam.patch_apk(self.cli, Path("b.reseam"), "key", self.patches, list(include),
                                      list(exclude), Path("in.apk"), self.dir / "out.apk")
        return result, run

    def test_versions_prefer_most_patches_then_newest(self):
        self.assertEqual(reseam.supported_versions(self.patches, YT), ["2.0", "1.0", "10.0"])

    def test_uses_references_of_this_app_and_hides_secrets(self):
        log = "INFO patch applied patch=rvx/yt.gms"
        with patch.dict("os.environ", {"KEYSTORE_PASSWORD": "x"}):
            _, run = self.run_patch(log, ["GmsCore support"], ["Hide ads"])
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[cmd.index("--enable") + 1], "rvx/yt.gms")
        self.assertNotIn("rvx/music.gms", cmd)
        self.assertEqual(cmd[cmd.index("--disable") + 1], "rvx/yt.ads")
        self.assertNotIn("KEYSTORE_PASSWORD", run.call_args.kwargs["env"])

    def test_summarizes_results(self):
        log = ('\x1b[32mINFO\x1b[0m patch applied \x1b[3mpatch\x1b[0m=rvx/yt.gms\n'
               'ERROR patch failed patch=rvx/yt.ads reason="no match"')
        self.assertEqual(self.run_patch(log)[0], "Applied: GmsCore support\nFailed: Hide ads")

    def test_rejects_when_a_requested_patch_did_not_apply(self):
        with self.assertRaises(subprocess.CalledProcessError) as error:
            self.run_patch("INFO patch applied patch=rvx/yt.ads", ["GmsCore support"])
        self.assertIn("patching aborted", error.exception.output)


if __name__ == "__main__":
    unittest.main()
