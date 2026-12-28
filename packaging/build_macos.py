#!/usr/bin/env python3
"""Build a macOS app and drag-to-Applications DMG without changing the host install."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def run(*args, **kwargs):
    print("+ " + " ".join(map(str, args)), flush=True)
    return subprocess.run(list(map(str, args)), check=True, **kwargs)


def apple_version(value):
    if not re.fullmatch(r"(?:0|[1-9][0-9]{0,3})\.(?:0|[1-9][0-9]?)\.(?:0|[1-9][0-9]?)", value):
        raise argparse.ArgumentTypeError("use three numeric components, e.g. 1.0.0 (max 4.2.2 digits)")
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", type=apple_version, required=True)
    parser.add_argument("--build-number", type=apple_version, default="1.0.0")
    parser.add_argument("--arch", choices=("arm64", "x86_64", "universal2"), default=platform.machine())
    parser.add_argument("--output-dir", type=Path, default=ROOT / "dist/macos")
    parser.add_argument("--unsigned", action="store_true", help="Explicit local-only ad-hoc build; not notarized")
    parser.add_argument("--app-only", action="store_true")
    parser.add_argument("--notary-profile", default=os.environ.get("NOTARY_PROFILE"))
    args = parser.parse_args(argv)
    identity = os.environ.get("APP_SIGN_IDENTITY", "")
    if sys.platform != "darwin":
        parser.error("Build on macOS with Xcode command-line tools installed")
    if args.unsigned and (identity or args.notary_profile):
        parser.error("--unsigned cannot be combined with signing or notarization credentials")
    if not args.unsigned and not identity.startswith("Developer ID Application:"):
        parser.error("Set APP_SIGN_IDENTITY to a Developer ID Application identity, or use --unsigned for local testing")
    if args.notary_profile and args.app_only:
        parser.error("notarization requires the DMG; omit --app-only")
    output = args.output_dir.resolve()
    output.mkdir(parents=True, exist_ok=True)
    label = f"SidePulse-{args.version}-{args.build_number}-{args.arch}"
    if args.unsigned:
        label += "-local"
    release = output / label
    if release.exists():
        parser.error(f"Refusing to overwrite {release}; choose a new build number or output directory")
    build_root = ROOT / "build/macos-app"
    build_root.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=label + "-", dir=build_root))
    venv = build_root / "venv"
    if not venv.exists():
        run(sys.executable, "-m", "venv", venv)
    python = venv / "bin/python"
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    env = os.environ | {
        "SETUPTOOLS_SCM_PRETEND_VERSION_FOR_SIDEPULSE": args.version,
        "SETUPTOOLS_SCM_PRETEND_METADATA_FOR_SIDEPULSE": '{node="g' + revision + '"}',
        "SIDEPULSE_BUILD_DIR": str(work), "SIDEPULSE_ARCH": args.arch,
        "SIDEPULSE_APP_VERSION": args.version, "SIDEPULSE_BUILD_NUMBER": args.build_number,
        "PYINSTALLER_CONFIG_DIR": str(build_root / "pyinstaller-cache"),
    }
    run(python, "-m", "pip", "install", "--disable-pip-version-check", "pyinstaller>=6.16,<7", "certifi", ROOT, env=env)
    arch_flags = ["-arch", args.arch] if args.arch != "universal2" else ["-arch", "arm64", "-arch", "x86_64"]
    run("xcrun", "clang", "-O2", "-mmacosx-version-min=11.0", *arch_flags,
        ROOT / "src/sidepulse/resources/sd_eject_guard.c", "-framework", "DiskArbitration",
        "-framework", "CoreFoundation", "-o", work / "sd-eject-guard")
    info = {
        "version": args.version, "build": args.build_number, "architecture": args.arch,
        "revision": revision,
        "dirty": bool(subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT, text=True).strip()),
        "built_at": datetime.now(timezone.utc).isoformat(),
        "distribution": "local-ad-hoc" if args.unsigned else "developer-id",
        "notarized": False,
    }
    (work / "build-info.json").write_text(json.dumps(info, indent=2) + "\n")
    run(python, "-m", "PyInstaller", "--noconfirm", "--clean", "--distpath", work / "output",
        "--workpath", work / "work", ROOT / "packaging/SidePulse.spec", env=env)
    app = work / "output/SidePulse.app"
    run("codesign", "--verify", "--deep", "--strict", "--verbose=2", app)
    # Test from outside the checkout with no inherited Python import path.
    smoke_env = {k: v for k, v in os.environ.items() if k not in {"PYTHONPATH", "PYTHONHOME"}}
    run(app / "Contents/MacOS/SidePulse", "--packaging-smoke-test", cwd=work, env=smoke_env)
    run(app / "Contents/MacOS/SidePulse", "--version", cwd=work, env=smoke_env)
    release.mkdir()
    destination = release / "SidePulse.app"
    run("ditto", app, destination)
    if not args.app_only:
        staging = work / "dmg"
        staging.mkdir()
        run("ditto", destination, staging / "SidePulse.app")
        (staging / "Applications").symlink_to("/Applications")
        (staging / "Read Me.txt").write_text(
            "SidePulse\n\nDrag SidePulse.app to Applications, then open it there.\n"
            "SidePulse runs in the menu bar and offers setup on first launch.\n"
            "Python and Xcode are not required.\n\n"
            + ("LOCAL TEST BUILD: ad-hoc signed; not Developer ID signed or notarized.\n" if args.unsigned else "")
        )
        dmg = release / (label + ".dmg")
        run("hdiutil", "create", "-volname", "SidePulse", "-srcfolder", staging,
            "-format", "UDZO", "-fs", "HFS+", dmg)
        run("hdiutil", "verify", dmg)
        if identity:
            run("codesign", "--sign", identity, "--timestamp", dmg)
        if args.notary_profile:
            run("xcrun", "notarytool", "submit", dmg, "--keychain-profile", args.notary_profile, "--wait")
            run("xcrun", "stapler", "staple", dmg)
            run("xcrun", "stapler", "validate", dmg)
            run("xcrun", "stapler", "staple", destination)
            run("xcrun", "stapler", "validate", destination)
            run("spctl", "--assess", "--type", "execute", "--verbose=2", destination)
            info["notarized"] = True
        digest = hashlib.sha256(dmg.read_bytes()).hexdigest()
        (release / "SHA256SUMS.txt").write_text(f"{digest}  {dmg.name}\n")
    (release / "build-info.json").write_text(json.dumps(info, indent=2) + "\n")
    with (release / "dependencies.txt").open("w") as handle:
        run(python, "-m", "pip", "freeze", stdout=handle)
    print(f"\nBuilt: {release}")
    if not info["notarized"]:
        print("This build has not been notarized. It is not a public distribution release.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
