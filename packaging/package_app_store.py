#!/usr/bin/env python3
"""Validate an already App Store-signed sandboxed app, then create its upload PKG.

This deliberately cannot turn the current full-featured app into a store app.
Runtime changes are required before using it.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import plistlib
from pathlib import Path
import re
import subprocess
import sys


def validate_metadata(info):
    errors = []
    for key in ("CFBundleIdentifier", "CFBundleExecutable", "CFBundleIconFile", "LSApplicationCategoryType"):
        if not info.get(key):
            errors.append(f"Missing {key}")
    for key in ("CFBundleShortVersionString", "CFBundleVersion"):
        if not re.fullmatch(r"[0-9]{1,4}\.[0-9]{1,2}\.[0-9]{1,2}", str(info.get(key, ""))):
            errors.append(f"{key} must be a numeric version (maximum 4.2.2 digits)")
    return errors


def validate_entitlements(entitlements):
    errors = []
    if entitlements.get("com.apple.security.app-sandbox") is not True:
        errors.append("App Sandbox is not enabled. This full-featured direct-distribution build is not App Store ready.")
    if entitlements.get("com.apple.security.get-task-allow") or entitlements.get("get-task-allow"):
        errors.append("Debugging entitlement get-task-allow must be disabled for distribution")
    if any(key.startswith("com.apple.security.temporary-exception") for key in entitlements):
        errors.append("Temporary sandbox exceptions require a separate review; this packaging path does not approve them")
    return errors


def validate_profile(profile, info, entitlements):
    errors = []
    expiry = profile.get("ExpirationDate")
    if not isinstance(expiry, datetime) or expiry.replace(tzinfo=timezone.utc) <= datetime.now(timezone.utc):
        errors.append("Provisioning profile is missing an expiry or has expired")
    team = entitlements.get("com.apple.developer.team-identifier")
    if not team or team not in profile.get("TeamIdentifier", []):
        errors.append("App signing team does not match the provisioning profile")
    app_id = entitlements.get("com.apple.application-identifier")
    profile_id = profile.get("Entitlements", {}).get("com.apple.application-identifier")
    # Explicit app IDs keep the profile check predictable and reviewable.
    if not app_id or app_id != profile_id or app_id != f"{team}.{info.get('CFBundleIdentifier')}":
        errors.append("Use an explicit App Store profile matching the signed app's bundle identifier and team")
    if profile.get("ProvisionedDevices") or profile.get("ProvisionsAllDevices"):
        errors.append("Use a Mac App Store distribution profile, not a development or Developer ID profile")
    return errors


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("app", type=Path, help="Already sandboxed and signed with Apple Distribution")
    parser.add_argument("--check-only", action="store_true")
    parser.add_argument("--installer-identity", help="Mac Installer Distribution / 3rd Party Mac Developer Installer identity")
    parser.add_argument("--output", type=Path, help="New .pkg file to create")
    args = parser.parse_args(argv)
    if sys.platform != "darwin":
        parser.error("Run on macOS with Xcode tools")
    app = args.app.resolve()
    errors = []
    try:
        info = plistlib.loads((app / "Contents/Info.plist").read_bytes())
        errors += validate_metadata(info)
        subprocess.run(["codesign", "--verify", "--deep", "--strict", str(app)], check=True)
        result = subprocess.run(["codesign", "--display", "--entitlements", "-", "--xml", str(app)],
                                capture_output=True, check=True)
        entitlements = plistlib.loads(result.stdout)
        errors += validate_entitlements(entitlements)
        signature = subprocess.run(["codesign", "--display", "--verbose=4", str(app)],
                                   capture_output=True, text=True, check=True).stderr
        if not any(line.startswith(("Authority=Apple Distribution:", "Authority=3rd Party Mac Developer Application:"))
                   for line in signature.splitlines()):
            errors.append("App needs an Apple Distribution / Mac App Distribution signature; Developer ID and ad-hoc signatures cannot be submitted")
        profile_path = app / "Contents/embedded.provisionprofile"
        if not profile_path.is_file():
            errors.append("Missing Contents/embedded.provisionprofile from the App Store signing process")
        else:
            decoded = subprocess.check_output(["security", "cms", "-D", "-i", str(profile_path)])
            errors += validate_profile(plistlib.loads(decoded), info, entitlements)
    except (OSError, ValueError, plistlib.InvalidFileException, subprocess.CalledProcessError) as exc:
        errors.append(f"Could not validate app: {exc}")
    if errors:
        print("App Store preflight failed:", file=sys.stderr)
        for error in errors:
            print(f"- {error}", file=sys.stderr)
        return 2
    print("Bundle/signature/profile checks passed. This does not certify sandbox behavior or App Review eligibility.")
    if args.check_only:
        return 0
    if not args.output or args.output.suffix != ".pkg":
        parser.error("Provide --output ending in .pkg")
    if args.output.exists():
        parser.error("Refusing to overwrite the output package")
    if not args.installer_identity or not args.installer_identity.startswith(("3rd Party Mac Developer Installer:", "Mac Installer Distribution:")):
        parser.error("Provide --installer-identity using a Mac Installer Distribution certificate")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["productbuild", "--component", str(app), "/Applications", "--sign",
                    args.installer_identity, str(args.output)], check=True)
    subprocess.run(["pkgutil", "--check-signature", str(args.output)], check=True)
    print(f"Created upload package: {args.output.resolve()}")
    print("Validate and upload with Transporter. This command does not submit or publish the app.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
