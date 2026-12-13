import json
import logging
import re
from sys import exit
from pathlib import Path
from os import getenv
import subprocess
from dotenv import load_dotenv

load_dotenv()

from src import (
    utils,
    downloader,
    reseam
)

def _should_retry_with_older_version(output: str | None) -> bool:
    """Detect common patterns that indicate the chosen app version is not
    actually compatible with the selected patches (fingerprint mismatch, etc.)."""
    if not output:
        return False
    t = output.lower()
    return (
        "failed to match the fingerprint" in t
        or "patch.patchexception" in t
        or ("fingerprint" in t and "failed" in t)
        or "patching aborted" in t
    )

def _mostly_unpatched(output: str | None) -> list[str]:
    """Patches that never applied, when they are at least as many as those that did.

    --continue-on-error lets Morphe write an APK even when nearly every patch
    failed (e.g. an app build the bundle does not support), so such an output
    must not be published. Patches skipped as incompatible count too: that is
    what Morphe reports for the right version but a build it does not accept.
    A name that also applied is not counted: a bundle loaded twice reports each
    second copy as failed.
    """
    output = output or ""
    results = re.findall(r"\b(Applied|Failed):\s+(.+?)\s*$", output, re.MULTILINE)
    applied = {name for state, name in results if state == "Applied"}
    failed = {name for state, name in results if state == "Failed"}
    failed |= set(re.findall(r'\bSkipping "(.+?)": incompatible with ', output))
    failed -= applied
    return sorted(failed) if failed and len(failed) >= len(applied) else []


def _record_failed_patches(app_name: str, output: str):
    """Scan CLI output for failed patches and record them."""
    if not output:
        return
        
    failed_patches = []
    # Match lines like "FAILED: Disable email confirmation dialog" or "Failed to apply patch: ..."
    for line in output.splitlines():
        match = re.search(r'(?:FAILED:\s+|Failed to apply patch:\s*)(.+?)$', line, re.IGNORECASE)
        if match:
            patch_name = match.group(1).strip()
            # Avoid recording duplicates
            if patch_name not in failed_patches:
                failed_patches.append(patch_name)
    
    if failed_patches:
        import json
        out_path = Path("build_records/failed_patches.json")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        
        # Load existing
        data = {}
        if out_path.exists():
            try:
                with open(out_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                pass
                
        # Update and save
        data[app_name] = failed_patches
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)


def _keystore_args() -> list[str]:
    """apksigner key arguments: the private keystore at KEYSTORE_PATH when one is
    configured (CI decodes it from secrets), otherwise the bundled public keystore."""
    keystore = (getenv("KEYSTORE_PATH") or "").strip()
    if not keystore:
        return [
            "--ks", "keystore/public.jks",
            "--ks-pass", "pass:public",
            "--key-pass", "pass:public",
            "--ks-key-alias", "public",
        ]
    # Never fall back to the public key here: APKs signed with a different key
    # cannot be installed over the ones already on the device.
    if not Path(keystore).is_file():
        raise RuntimeError(f"KEYSTORE_PATH does not point to a file: {keystore}")
    # Passwords are passed as env: references so they never show up in the
    # process arguments. PKCS12 keys normally share the store password.
    args = [
        "--ks", keystore,
        "--ks-pass", "env:KEYSTORE_PASSWORD",
        "--key-pass", "env:KEY_PASSWORD" if getenv("KEY_PASSWORD") else "env:KEYSTORE_PASSWORD",
    ]
    alias = (getenv("KEY_ALIAS") or "").strip()
    if alias:
        args += ["--ks-key-alias", alias]
    return args


_ENV_REF = re.compile(r"\$\{(\w+)\}")


def _resolve_patch_option(line: str) -> str | None:
    """Expand ${VAR} references in a "key=value" patch option line.

    Secrets such as API credentials live in the environment (CI secrets), not in
    the public patches/ files. An option whose variable is unset is skipped, so
    the patch keeps its own default instead of receiving a literal "${VAR}".
    """
    missing = [v for v in _ENV_REF.findall(line) if not (getenv(v) or "").strip()]
    if missing:
        logging.warning(f"Skipping patch option {line.split('=', 1)[0]!r}: {', '.join(missing)} not set")
        return None
    return _ENV_REF.sub(lambda m: getenv(m.group(1)).strip(), line)


def _source_uses_global_patches(source: str) -> bool:
    """Whether the official Morphe patches bundle is added next to this source's own.

    Sources whose bundle already patches the same apps as Morphe's (anddea's
    ReVanced Extended for YouTube) opt out with "global_patches": false on their
    first sources/<name>.json entry; otherwise both would patch the same package.
    """
    try:
        info = json.loads((Path("sources") / f"{source}.json").read_text(encoding="utf-8"))
        return bool(info[0].get("global_patches", True))
    except Exception:
        return True


_bundle_names_cache: dict[tuple[str, str], set[str]] = {}


def _bundle_patch_names(cli: Path, bundle: Path) -> set[str]:
    """Patch names in one .mpp bundle, read from `list-patches` ("Name: ..." lines)."""
    key = (str(cli), str(bundle))
    if key not in _bundle_names_cache:
        output = utils.run_process(
            ["java", "-jar", str(cli), "list-patches", "--patches", str(bundle)],
            capture=True, silent=True, check=False,
        ) or ""
        _bundle_names_cache[key] = {m.group(1).strip() for m in re.finditer(r"^Name:\s*(.+)$", output, re.MULTILINE)}
    return _bundle_names_cache[key]


def _morphe_selection_args(
    cli: Path, bundles: list[Path], selections: list[tuple[str, str]], patch_options: dict[str, list[str]]
) -> list[str]:
    """`--patches` arguments with each -e/-d/-O placed after its own bundle.

    morphe-cli binds name-based selections to the bundle they follow, so a
    selection placed after the wrong bundle is silently ignored. A name found
    in no bundle (or when listing fails) goes after the last bundle, as before.
    """
    names = {str(b): _bundle_patch_names(cli, b) for b in bundles}
    placed = set()
    args = []
    for i, bundle in enumerate(bundles):
        args += ["--patches", str(bundle)]
        last = i == len(bundles) - 1
        for flag, patch in selections:
            if patch in names[str(bundle)] or (last and patch not in placed):
                if patch not in names[str(bundle)]:
                    logging.warning(f"Patch {patch!r} not found in any bundle; passing it to {bundle.name}")
                placed.add(patch)
                args += [flag, patch]
                if flag == "-e":
                    # -O applies to the patch enabled just before it.
                    args += [f"-O{o}" for o in patch_options.get(patch, [])]
    return args


def run_build(app_name: str, source: str, arch: str = "universal", report: dict = None) -> str:
    """Build APK for specific architecture"""
    from src import apkmirror
    apkmirror.reset_cloudflare_block()

    download_files, name = downloader.download_required(source)

    # Log downloaded files for debugging
    logging.info(f"Downloaded {len(download_files)} files for {source}:")
    for file in download_files:
        logging.info(f"  - {file.name} ({file.stat().st_size} bytes)")

    # DETECT SOURCE TYPE BASED ON DOWNLOADED FILES
    is_morphe = False
    is_revanced = False
    is_reseam = any(file.suffix == ".reseam" for file in download_files)

    # Check file contents to determine source type
    for file in download_files:
        if "morphe-cli" in file.name.lower():
            is_morphe = True
            break
        elif "revanced-cli" in file.name.lower():
            is_revanced = True
            break

    # If not detected by CLI name, check patch file extension
    if not is_morphe and not is_revanced:
        for file in download_files:
            if file.suffix == ".mpp":
                is_morphe = True
                break
            elif file.suffix in [".rvp", ".jar"] and "patches" in file.name.lower():
                is_revanced = True
                break

    # If still not detected, fallback to source name
    integrations = None
    if not is_morphe and not is_revanced:
        is_morphe = "morphe" in source.lower() or "custom" in source.lower()
        is_revanced = not is_morphe  # Default to ReVanced if not Morphe

    if is_reseam:
        is_morphe = False
    logging.info(f"Detected: {'Reseam' if is_reseam else 'Morphe' if is_morphe else 'ReVanced'} source type")

    # FIND FILES BASED ON DETECTED TYPE
    if is_reseam:
        cli = utils.find_file(download_files, contains=reseam.CLI_ASSET)
        patches = utils.find_files(download_files, suffix=".reseam")
    elif is_morphe:
        # Find Morphe files - prefer non-dev version
        cli = utils.find_file(download_files, contains="morphe-cli", suffix=".jar", exclude=["dev"])
        if not cli:
            # Fallback to any Morphe CLI
            cli = utils.find_file(download_files, contains="morphe", suffix=".jar")
        
        if not cli:
            cli = utils.find_file(download_files, suffix=".jar")
        patches = utils.find_files(download_files, contains="patches", suffix=".mpp")
        if not patches:
            # Fallback to any .mpp file
            patches = utils.find_files(download_files, suffix=".mpp")

        # Ensure universal/global patches bundle is loaded if not already present
        has_morphe_global = any("morphe-patches" in p.name.lower() for p in patches)
        if not has_morphe_global and _source_uses_global_patches(source):
            global_mpp = downloader.download_global_morphe_patches()
            if global_mpp and global_mpp not in patches:
                patches.append(global_mpp)
                logging.info(f"Loaded global Morphe patches bundle: {global_mpp.name}")
    else:
        # Find ReVanced files
        cli = utils.find_file(download_files, contains="revanced-cli", suffix=".jar")
        patches = utils.find_files(download_files, contains="patches", suffix=".rvp")
        
        if not patches:
            # Try .jar extension for patches
            patches = utils.find_files(download_files, contains="patches", suffix=".jar")
            
        integrations = utils.find_file(download_files, contains="integrations", suffix=".apk")

    # Validate tools
    if not cli:
        logging.error(f"CLI not found for source: {source}")
        logging.error(f"Available files: {[f.name for f in download_files]}")
        if report is not None:
            report["error"] = "Patcher CLI not found in the source's releases"
        return None
    if not patches:
        logging.error(f"Patches not found for source: {source}")
        logging.error(f"Available files: {[f.name for f in download_files]}")
        if report is not None:
            report["error"] = "No usable patch bundle in the source's releases"
        return None

    logging.info(f"Using CLI: {cli.name}")
    logging.info(f"Using patches: {[p.name for p in patches]}")

    download_methods = [
        downloader.download_direct,    # 0. Manual direct URL (apps/direct/<app>.json) — wins when configured
        downloader.download_playstore,   # 1. Google Play (Canonical split fallback via gplaydl)
        downloader.download_apkmirror,   # 2. APKMirror (Fastest scraper, high availability of universal packages)
        downloader.download_uptodown,    # 3. Uptodown (Robust scraper alternative)
        downloader.download_apkpure,     # 4. APKPure (direct CDN + mobile API)
        downloader.download_apkcombo,   # 5. APKCombo (Cloudflare R2, no CF challenges)
        downloader.download_aptoide,     # 6. Aptoide
        downloader.download_github,      # 7. GitHub releases
    ]

    # 1. Fetch package name
    package_name = None
    for platform in ["playstore", "apkmirror", "uptodown", "apkpure"]:
        config_path = Path("apps") / platform / f"{app_name}.json"
        if config_path.exists():
            with config_path.open() as f:
                package_name = json.load(f).get("package")
            if package_name:
                break
    
    # 2. Get supported versions from CLI
    reseam_patches = []
    if is_reseam:
        index = utils.find_file(download_files, contains="patches", suffix=".json")
        if not index or not package_name:
            raise RuntimeError(f"Reseam source {source} needs a patches.json asset and a package in apps/")
        reseam_patches = reseam.load_patches(index, package_name)
        supported_versions = reseam.supported_versions(reseam_patches, package_name)
        logging.info(f"Versions supported by {patches[0].name}: {supported_versions}")
    else:
        supported_versions = utils.get_supported_versions(package_name, str(cli), patches) if package_name else []
    if not supported_versions:
        # Fallback to a single attempt with latest
        supported_versions = [None]
        logging.warning("No supported versions found, will attempt to fetch latest.")

    exclude_patches = []
    include_patches = []
    patch_options = {}

    patches_path = Path("patches") / f"{app_name}-{source}.txt"
    if patches_path.exists():
        with patches_path.open('r') as patches_file:
            for line in patches_file:
                line = line.strip()
                if line.startswith('-'):
                    exclude_patches.append(line[1:].strip())
                elif line.startswith('+'):
                    include_patches.append(line[1:].strip())
                elif include_patches and '=' in line and not line.startswith('#'):
                    # "key=value" under a "+ Patch" line sets that patch's option.
                    option = _resolve_patch_option(line)
                    if option:
                        patch_options.setdefault(include_patches[-1], []).append(option)

    # Start the grand loop!
    for attempt_idx, ver in enumerate(supported_versions):
        if ver:
            logging.info(f"Targeting version: {ver}")
        
        input_apk = None
        version = None
        
        # Source fallback loop
        dl_method_name = None
        for method in download_methods:
            try:
                input_apk, dl_ver, _ = method(app_name, str(cli), patches, arch, override_version=ver)
                if input_apk:
                    version = dl_ver
                    dl_method_name = method.__name__
                    break
            except Exception as e:
                logging.debug(f"{method.__name__} failed: {e}")
                continue
                
        if not input_apk or not version:
            logging.warning(f"Failed to download version {ver or 'latest'} from all sources.")
            if report is not None:
                report["error"] = f"Failed to download version {ver or 'latest'}"
            continue # Try next version

        # --- Normalize/merge input into .apk when needed ---
        if input_apk.suffix != ".apk":
            logging.warning("Input file is not .apk, using APKEditor to merge")
            apk_editor = downloader.download_apkeditor()

            merged_apk = input_apk.with_suffix(".apk")

            utils.run_process([
                "java", "-Xms256m", "-Xmx4g", "-jar", apk_editor, "m",
                "-i", str(input_apk),
                "-o", str(merged_apk)
            ], silent=True)

            input_apk.unlink(missing_ok=True)

            if not merged_apk.exists():
                logging.error("Merged APK file not found")
                raise RuntimeError("Merged APK file not found")

            # Clean up filename: remove build number like (1575420) and -1575420.
            # Only strip 6+ digit build-number tokens so legitimate short version
            # segments (e.g. "app-2_0") are not mangled.
            clean_name = re.sub(r'\(\d+\)', '', merged_apk.name)  # Remove (1575420)
            clean_name = re.sub(r'-\d{6,}_', '_', clean_name)  # Remove -1575420_ -> _
            if clean_name != merged_apk.name:
                clean_apk = merged_apk.with_name(clean_name)
                merged_apk.rename(clean_apk)
                merged_apk = clean_apk

            input_apk = merged_apk
            logging.info(f"Merged APK file generated: {input_apk}")

        # Verify real APK manifest version and adopt canonical versionName
        apk_manifest = utils.get_apk_manifest_info(input_apk)
        actual_vn = apk_manifest.get("versionName")
        if actual_vn:
            if ver and not utils.is_version_compatible(actual_vn, ver):
                logging.error(
                    f"APK manifest version '{actual_vn}' is not compatible with target version '{ver}'. Rejecting."
                )
                input_apk.unlink(missing_ok=True)
                continue
            version = actual_vn
            logging.info(f"Verified APK manifest version: {version}")

        # --- ARCHITECTURE-SPECIFIC PROCESSING ---
        # Keeping a single ABI is the biggest size win in the pipeline and it
        # also cuts down the work the patcher has to do on the archive.
        if arch == "arm64-v8a":
            keep_abis = {"arm64-v8a"}
        elif arch == "armeabi-v7a":
            keep_abis = {"armeabi-v7a", "armeabi"}
        else:
            keep_abis = {"arm64-v8a", "armeabi-v7a", "armeabi"}
        logging.info(f"Processing APK for {arch} architecture...")
        utils.strip_apk_abis(input_apk, keep_abis)

        # FIX: Repair corrupted APK (e.g. from Uptodown) ONLY when integrity check fails.
        # Previously this ran on every build and could silently alter healthy APKs.
        logging.info("Checking APK integrity...")
        try:
            integrity = subprocess.run(
                ["zip", "-T", str(input_apk)],
                check=False, capture_output=True, text=True,
            )
            if integrity.returncode != 0:
                logging.warning(f"APK integrity check failed; attempting repair: {integrity.stdout.strip()}")
                fixed_apk = Path(f"{app_name}-fixed-v{utils.filename_version(version)}.apk")
                subprocess.run([
                    "zip", "-FF", str(input_apk), "--out", str(fixed_apk)
                ], check=False, capture_output=True)

                if fixed_apk.exists() and fixed_apk.stat().st_size > 0:
                    input_apk.unlink(missing_ok=True)
                    fixed_apk.rename(input_apk)
                    logging.info("APK fixed successfully")
                else:
                    logging.warning("Repair produced no usable file; keeping original APK")
            else:
                logging.info("APK integrity OK; no repair needed")
        except Exception as e:
            logging.warning(f"Could not check/fix APK: {e}")
            
        # Inject dynamic global patches based on download source
        # Note: In morphe-cli, -e stands for --enable (not exclude)
        dynamic_includes = []
        
        # Determine correct patch names based on CLI type
        patch_playstore = "Disable Play Store updates" if is_morphe else "disable-play-store-updates"
        patch_installer = "Change installer source" if is_morphe else "change-installer-source"
        
        if is_reseam:
            pass  # these Morphe/ReVanced patches have no Reseam counterpart
        elif dl_method_name == "download_playstore":
            if patch_playstore not in include_patches and patch_playstore not in exclude_patches:
                dynamic_includes.append(patch_playstore)
        elif dl_method_name:
            if patch_installer not in include_patches and patch_installer not in exclude_patches:
                dynamic_includes.append(patch_installer)
        
        if is_morphe and dynamic_includes:
            # A bundle without these Morphe-named patches (e.g. anddea's) would
            # be handed a name it does not know; drop what no bundle defines.
            known = set().union(*(_bundle_patch_names(cli, b) for b in patches))
            if known:
                dynamic_includes = [p for p in dynamic_includes if p in known]

        current_include_patches = include_patches + dynamic_includes

        if report is not None:
            report["version"] = utils.strip_arch_suffix(version)
            report["dl_method"] = dl_method_name
            report["patches"] = current_include_patches

        if dynamic_includes:
            logging.info(f"Dynamically injected global patches: {dynamic_includes}")

        # Filenames use a cleaned version so trackers read a plain dotted
        # version (the full CLI string stays in use for downloads above).
        safe_version = utils.filename_version(version)

        # Include architecture in output filename
        output_apk = Path(f"{app_name}-{arch}-patch-v{safe_version}.apk")

        try:
            # USE DIFFERENT COMMANDS BASED ON SOURCE TYPE
            if is_reseam:
                logging.info("Using Reseam patching system...")
                if patch_options:
                    logging.warning(f"Patch options are not supported for Reseam sources: {patch_options}")
                output = reseam.patch_apk(
                    cli, patches[0], reseam.trusted_key(source), reseam_patches,
                    include_patches, exclude_patches, input_apk, output_apk,
                )
                _record_failed_patches(app_name, output)
            elif is_morphe:
                logging.info("Using Morphe patching system...")
                # --continue-on-error: skip individual patch failures instead of aborting.
                # Do NOT pass -f (force): we want Morphe to reject APKs whose version is
                # not supported by the patches so the outer version-retry loop can fall
                # back to an older, compatible version automatically.
                morphe_cmd = [
                    "java", "-Xms256m", "-Xmx4g", "-XX:+UseG1GC",
                    "-jar", str(cli),
                    "patch", "--continue-on-error",
                ]
                selections = [("-d", p) for p in exclude_patches] + [("-e", p) for p in current_include_patches]
                morphe_cmd += _morphe_selection_args(cli, patches, selections, patch_options)

                morphe_cmd.extend([
                    "--out", str(output_apk), str(input_apk)
                ])
                output = utils.run_process(morphe_cmd, capture=True, stream=True)
                _record_failed_patches(app_name, output)
            else:
                logging.info("Using ReVanced patching system...")
                cli_name = Path(cli).name.lower()
                is_revanced_v6_or_newer = (
                    'revanced-cli-6' in cli_name or 'revanced-cli-7' in cli_name or 'revanced-cli-8' in cli_name
                )

                if is_revanced_v6_or_newer:
                    cmd = [
                        "java", "-Xms256m", "-Xmx4g", "-XX:+UseG1GC",
                        "-jar", str(cli),
                        "patch"
                    ]
                    for p in patches:
                        cmd.extend(["-p", str(p)])
                    cmd.extend([
                        "-b",
                        "--out", str(output_apk), str(input_apk)
                    ])
                    for p in exclude_patches:
                        cmd.extend(["-e", str(p)])
                    for p in current_include_patches:
                        cmd.extend(["-i", str(p)])
                    output = utils.run_process(cmd, capture=True, stream=True)
                    _record_failed_patches(app_name, output)
                else:
                    cmd = [
                        "java", "-Xms256m", "-Xmx4g", "-XX:+UseG1GC",
                        "-jar", str(cli),
                        "-m", str(integrations)
                    ]
                    for p in patches:
                        cmd.extend(["-b", str(p)])
                    cmd.extend([
                        "-a", str(input_apk),
                        "-o", str(output_apk)
                    ])
                    for p in exclude_patches:
                        cmd.extend(["-e", str(p)])
                    for p in current_include_patches:
                        cmd.extend(["-i", str(p)])
                    output = utils.run_process(cmd, capture=True, stream=True)
                    _record_failed_patches(app_name, output)

        except subprocess.CalledProcessError as e:
            # Remove temp input apk; we'll re-download if retrying.
            input_apk.unlink(missing_ok=True)
            output_apk.unlink(missing_ok=True)

            if attempt_idx < len(supported_versions) - 1 and _should_retry_with_older_version(getattr(e, "output", None)):
                continue
            raise

        # Patch succeeded -> cleanup input, trim stray native libraries, align
        # the archive, then sign.
        input_apk.unlink(missing_ok=True)

        unpatched = _mostly_unpatched(output)
        if unpatched:
            message = (
                f"{len(unpatched)} patches failed or were skipped on version {version} from {dl_method_name}; "
                "not publishing this APK"
            )
            logging.error(message)
            if report is not None:
                report["error"] = message
            output_apk.unlink(missing_ok=True)
            continue

        # Patches can add their own native code, so check the final archive even
        # though the input was already trimmed above.
        utils.strip_apk_abis(output_apk, keep_abis)

        # zipalign must run after the archive stops changing and before
        # apksigner: signing first would invalidate the signature. "-P 16"
        # aligns uncompressed .so entries to 16 KB so Android 15+ devices with
        # 16 KB memory pages can mmap them, and it restores the 4-byte alignment
        # that zip --delete breaks.
        zipalign = utils.find_zipalign()
        if zipalign:
            aligned_apk = output_apk.with_name(f"{output_apk.stem}-aligned{output_apk.suffix}")
            try:
                utils.run_process(
                    [zipalign, "-f", "-P", "16", "4", str(output_apk), str(aligned_apk)],
                    capture=True,
                )
                output_apk.unlink(missing_ok=True)
                output_apk = aligned_apk
            except subprocess.CalledProcessError as e:
                logging.warning(f"zipalign failed; continuing with the unaligned APK: {e}")
                aligned_apk.unlink(missing_ok=True)
        else:
            logging.warning("zipalign not found; native libraries may not be page-aligned")

        signed_apk = Path(f"{app_name}-{arch}-{name}-v{safe_version}-b{utils.build_stamp()}.apk")

        apksigner = utils.find_apksigner()
        if not apksigner:
            raise RuntimeError("apksigner not found")

        keystore_args = _keystore_args()
        try:
            utils.run_process([
                str(apksigner), "sign", "--verbose",
                *keystore_args,
                "--in", str(output_apk), "--out", str(signed_apk)
            ], capture=True, stream=True)
        except Exception as e:
            logging.warning(f"Standard signing failed: {e}")
            logging.info("Trying alternative signing method...")

            utils.run_process([
                str(apksigner), "sign", "--verbose",
                "--min-sdk-version", "21",
                *keystore_args,
                "--in", str(output_apk), "--out", str(signed_apk)
            ], capture=True, stream=True)

        output_apk.unlink(missing_ok=True)

        # Raises on a bad signature: Android would refuse to install that APK.
        utils.run_process([
            str(apksigner), "verify", "--verbose", str(signed_apk)
        ], capture=True, silent=True)
        logging.info(f"Signature verified successfully for {signed_apk.name}")

        print(f"APK built: {signed_apk.name}")
        return str(signed_apk)

    # If we got here, every candidate version failed.
    return None

def main():
    app_name = getenv("APP_NAME")
    source = getenv("SOURCE")

    if not app_name or not source:
        logging.error("APP_NAME and SOURCE environment variables must be set")
        exit(1)

    built_apks = []
    crashed = False

    # Read arch-config.json
    arch_config_path = Path("arch-config.json")
    if arch_config_path.exists():
        with open(arch_config_path) as f:
            arch_config = json.load(f)
        
        # Find arches for this app
        arches = [(getenv("ARCH") or "universal").strip()]
        for config in arch_config:
            if not getenv("ARCH") and config["app_name"] == app_name and config["source"] == source:
                arches = config["arches"]
                break
        
        # Build for each architecture
        build_reports = []
        for arch in arches:
            logging.info(f"Building {app_name} for {arch} architecture...")
            report = {"app": app_name, "arch": arch, "source": source, "status": "failed", "version": None, "patches": []}
            try:
                apk_path = run_build(app_name, source, arch, report=report)
            except Exception as e:
                logging.error(f"Error building {app_name} for {arch}: {e}")
                apk_path = None
                report["error"] = report.get("error") or str(e)
                crashed = True
            if apk_path:
                built_apks.append(apk_path)
                report["status"] = "success"
                report["apk"] = Path(apk_path).name
            build_reports.append(report)
            if apk_path:
                print(f"Built {arch} version: {Path(apk_path).name}")
        
        Path("build_records").mkdir(exist_ok=True)
        with open(f"build_records/build_report_{app_name}.json", "w") as f:
            json.dump(build_reports, f)
        
        # Summary
        print(f"\nBuilt {len(built_apks)} APK(s) for {app_name}:")
        for apk in built_apks:
            print(f"  {Path(apk).name}")
        
    else:
        # Fallback to single universal build
        logging.warning("arch-config.json not found, building universal only")
        report = {"app": app_name, "arch": "universal", "source": source, "status": "failed", "version": None, "patches": []}
        apk_path = run_build(app_name, source, "universal", report=report)
        if apk_path:
            built_apks.append(apk_path)
            report["status"] = "success"
            report["apk"] = Path(apk_path).name
            print(f"Final APK path: {apk_path}")
            
        Path("build_records").mkdir(exist_ok=True)
        with open(f"build_records/build_report_{app_name}.json", "w") as f:
            json.dump([report], f)

    # A crash can leave an unsigned or unpatched .apk behind. Fail this step, after
    # the report is written, so the workflow does not upload and release it.
    if crashed:
        exit(1)

    # Interactive/manual builds set FAIL_ON_NO_APK so a missing artifact fails
    # the build step with a clear error instead of a later "no APK found" check.
    # Scheduled matrix builds exit 0 here: patch.yml still has to upload the
    # build records before its last step fails the job.
    if getenv("FAIL_ON_NO_APK", "").lower() in ("1", "true", "yes") and not built_apks:
        logging.error(f"No APK was produced for {app_name} ({source}).")
        exit(1)

if __name__ == "__main__":
    main()
