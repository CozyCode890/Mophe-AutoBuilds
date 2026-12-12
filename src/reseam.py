"""Patch with the Reseam CLI (.reseam bundles, e.g. anddea's since v5.0.0).

Unlike morphe-cli, Reseam is a native Linux binary. It refuses a bundle whose
signer is not trusted, so the source file pins the bundle's public key as
"trust" on its first entry.
"""
import json
import logging
import os
import re
import subprocess
from collections import Counter
from pathlib import Path

from src import utils

CLI_ASSET = "reseam-linux-x64"

_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_RESULT = re.compile(r"\bpatch (applied|failed)\s+patch=(\S+)")


def trusted_key(source: str) -> str:
    info = json.loads((Path("sources") / f"{source}.json").read_text(encoding="utf-8"))
    key = info[0].get("trust")
    if not key:
        raise RuntimeError(f"sources/{source}.json has no \"trust\" key for its .reseam bundle")
    return key


def load_patches(index: Path, package: str) -> list[dict]:
    """Patches of the newest release in patches.json that target `package` or any app."""
    releases = json.loads(index.read_text(encoding="utf-8"))["releases"]
    return [p for p in releases[0]["patches"]
            if p["compatibility"]["kind"] == "universal" or _versions(p, package) is not None]


def _versions(patch: dict, package: str) -> list[str] | None:
    for target in patch["compatibility"].get("packages", []):
        if target["package"] == package:
            return target.get("versions") or []
    return None


def supported_versions(patches: list[dict], package: str) -> list[str]:
    """App versions by number of patches made for them, then newest first."""
    counts = Counter(v for p in patches for v in _versions(p, package) or [])
    return sorted(counts, key=lambda v: (counts[v], utils.normalize_version(v)), reverse=True)


def patch_apk(cli: Path, bundle: Path, trust: str, patches: list[dict], include: list[str],
              exclude: list[str], input_apk: Path, output_apk: Path) -> str:
    """Patch `input_apk`; return one "Applied: <name>" or "Failed: <name>" line per patch.

    A patch in `include` that does not apply fails the build: without
    "GmsCore support", for example, the APK would keep YouTube's own package.
    """
    names = {f"{p['bundle']}/{p['id']}": p["name"] for p in patches}

    def refs(name: str) -> list[str]:
        found = [ref for ref, n in names.items() if n == name]
        if not found:
            logging.warning(f"Patch {name!r} not found in {bundle.name}")
        return found

    # Names can repeat across apps in one bundle, so pass full references.
    cmd = [str(cli.resolve()), "patch", str(input_apk), "--bundle", str(bundle),
           "--trust", trust, "--leave-out-failed", "--output", str(output_apk)]
    for name in include:
        for ref in refs(name):
            cmd += ["--enable", ref]
    for name in exclude:
        for ref in refs(name):
            cmd += ["--disable", ref]

    cli.chmod(0o755)
    # The APK is signed later by apksigner, so this process needs no secrets.
    env = {k: os.environ[k] for k in ("PATH", "HOME", "JAVA_HOME", "TMPDIR") if k in os.environ}
    env["NO_COLOR"] = "1"
    output = _ANSI.sub("", utils.run_process(cmd, capture=True, stream=True, env=env) or "")

    results = {names.get(ref, ref): state for state, ref in _RESULT.findall(output)}
    missing = [name for name in include if results.get(name) != "applied"]
    if missing:
        output_apk.unlink(missing_ok=True)
        raise subprocess.CalledProcessError(1, cmd, output=f"patching aborted: not applied: {missing}")
    return "\n".join(f"{state.capitalize()}: {name}" for name, state in results.items())
