#!/bin/bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
ARCH="$(uname -m)"
DIST_DIR="$ROOT_DIR/dist"
APP_ID="${APP_ID:-io.sidepulse.cli}"
PYTHON_BIN="${PYTHON_BIN:-python3}"

APP_SIGN_IDENTITY="${APP_SIGN_IDENTITY:-}"
INSTALLER_SIGN_IDENTITY="${INSTALLER_SIGN_IDENTITY:-}"
NOTARY_PROFILE="${NOTARY_PROFILE:-}"
ALLOW_UNSIGNED="${ALLOW_UNSIGNED:-0}"
SIDEPULSE_VERSION="${SIDEPULSE_VERSION:-0.1.0}"
BUILD_NUMBER="${BUILD_NUMBER:-1.0.0}"

if { [ -z "$APP_SIGN_IDENTITY" ] || [ -z "$INSTALLER_SIGN_IDENTITY" ]; } && [ "$ALLOW_UNSIGNED" != "1" ]; then
    echo "Set APP_SIGN_IDENTITY to a Developer ID Application identity and" >&2
    echo "INSTALLER_SIGN_IDENTITY to a Developer ID Installer identity." >&2
    exit 2
fi

mkdir -p "$ROOT_DIR/build/macos-pkg" "$DIST_DIR"
BUILD_DIR="$(mktemp -d "$ROOT_DIR/build/macos-pkg/build.XXXXXX")"
COMPONENT_PKG="$BUILD_DIR/SidePulse-component.pkg"
VERSION="$SIDEPULSE_VERSION"
APP_LABEL="SidePulse-${VERSION}-${BUILD_NUMBER}-${ARCH}"
BUILD_ARGS=(--version "$VERSION" --build-number "$BUILD_NUMBER" --arch "$ARCH"
    --output-dir "$BUILD_DIR/app" --app-only)
if [ -z "$APP_SIGN_IDENTITY" ]; then
    BUILD_ARGS+=(--unsigned)
    APP_LABEL="${APP_LABEL}-local"
fi
OUTPUT_PKG="$DIST_DIR/${APP_LABEL}.pkg"
if [ -e "$OUTPUT_PKG" ]; then
    echo "Refusing to overwrite $OUTPUT_PKG; select another BUILD_NUMBER." >&2
    exit 2
fi
# Notarize the final PKG below, not the intermediate app-only build.
APP_SIGN_IDENTITY="$APP_SIGN_IDENTITY" APP_ID="$APP_ID" NOTARY_PROFILE="" \
    "$PYTHON_BIN" "$ROOT_DIR/packaging/build_macos.py" "${BUILD_ARGS[@]}"
APP_PATH="$BUILD_DIR/app/$APP_LABEL/SidePulse.app"

chmod 755 "$ROOT_DIR/packaging/scripts/postinstall"
export COPYFILE_DISABLE=1
pkgbuild \
    --component "$APP_PATH" \
    --install-location /Applications \
    --identifier "$APP_ID" \
    --version "$VERSION" \
    --scripts "$ROOT_DIR/packaging/scripts" \
    "$COMPONENT_PKG"
if [ -n "$INSTALLER_SIGN_IDENTITY" ]; then
    productbuild --package "$COMPONENT_PKG" \
        --sign "$INSTALLER_SIGN_IDENTITY" \
        --timestamp "$OUTPUT_PKG"
    pkgutil --check-signature "$OUTPUT_PKG"
else
    productbuild --package "$COMPONENT_PKG" "$OUTPUT_PKG"
fi

if [ -n "$NOTARY_PROFILE" ] && [ -n "$INSTALLER_SIGN_IDENTITY" ]; then
    xcrun notarytool submit "$OUTPUT_PKG" --keychain-profile "$NOTARY_PROFILE" --wait
    xcrun stapler staple "$OUTPUT_PKG"
    xcrun stapler validate "$OUTPUT_PKG"
else
    echo "Built package: $OUTPUT_PKG"
    if [ -n "$INSTALLER_SIGN_IDENTITY" ]; then
        echo "Set NOTARY_PROFILE to submit and staple it automatically."
    else
        echo "Local verification build only: this package is not Developer ID signed or notarized."
    fi
fi
