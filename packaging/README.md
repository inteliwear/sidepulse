# macOS app, DMG, and App Store packaging

## Drag-to-Applications DMG

Build the standalone `SidePulse.app` and a compressed DMG with an Applications
shortcut. The bundle contains Python, native dependencies, TLS certificates,
the app icon, animation assets, and a precompiled SD eject helper. First-launch
setup handles optional integrations; dragging the app does not run installer
scripts or install command-line symlinks.

When opened from Finder/Spotlight, the app first opens settings in an already
running SidePulse. If it has been quit and the `setup.sh` installation exists at
`~/.local/share/sidepulse/venv`, the app runs that environment's `sidepulse settings`
command to restart the installed UI. Its existing daemon recovery also restarts
the installed background service if it was stopped. Hooks, CLI commands, updates,
and LaunchAgents stay attached to the local installation. `SIDEPULSE_INSTALL_ROOT`
can override the installation root when set in the app's launch environment.
The app only runs its bundled UI when there is no local installation; a damaged
local installation displays a repair error instead of silently switching versions.
Explicit command-line arguments to the app executable still use the bundled CLI.

On macOS with Python 3.10+ and Xcode command-line tools:

```sh
python3 packaging/build_macos.py --version 0.1.0 --build-number 1.0.0 --unsigned
```

This explicitly creates an **ad-hoc signed local test build**, not a notarized
public release. Gatekeeper may reject downloaded copies. Outputs go in a unique
`dist/macos/SidePulse-<version>-<build>-<architecture>-local/` directory, including
the `.app`, `.dmg`, checksum, dependency versions and build provenance. The script
refuses to overwrite an existing release. Build logs/workspaces remain under
`build/macos-app/`. Python dependencies are installed in an isolated build venv.

For a Developer ID release:

```sh
APP_SIGN_IDENTITY='Developer ID Application: Your Name (TEAMID)' \
python3 packaging/build_macos.py --version 0.1.0 --build-number 1.0.1 \
  --notary-profile sidepulse-notary
```

The app's nested code is signed by PyInstaller, the DMG is signed, notarization
must succeed, and tickets are stapled/validated for the DMG and standalone app.
Both app and disk-image signatures are checked, and the frozen executable is
smoke-tested outside the source tree (native imports, USB library, certificates,
resources and the WebAssembly engine). No credentials are stored in this repo.

Use `--app-only` to skip the DMG, `--output-dir` for a different destination, and
`--arch arm64|x86_64|universal2` to select architecture. Defaults to the host
architecture. Universal builds require a universal Python interpreter **and all
native dependencies**; the builder must not label an arm64 binary universal.
The deployment target is macOS 11.0; exercise the resulting app on supported OS
versions before announcing compatibility. Numeric Apple versions are separate
from Python's development/calendar version format.

## Mac App Store

`package_app_store.py` holds the preflight/upload-package workflow. The current
full-featured app is not sandboxed and will deliberately fail that preflight.
No features have been removed to produce a misleading store artifact.

## Legacy PKG installer

The existing `build_macos_pkg.sh` script uses the same app builder, signs it with
hardened runtime, wraps it in a signed PKG, submits it to Apple's notary
service, and staples the ticket.

Requirements:

- Developer ID Application and Developer ID Installer certificates
- Xcode command-line tools
- A notarytool keychain profile

Store notarization credentials once:

```sh
xcrun notarytool store-credentials sidepulse-notary \
  --apple-id you@example.com --team-id TEAMID --password APP_SPECIFIC_PASSWORD
```

Build, sign, notarize, and staple:

```sh
APP_SIGN_IDENTITY="Developer ID Application: Your Name (TEAMID)" \
INSTALLER_SIGN_IDENTITY="Developer ID Installer: Your Name (TEAMID)" \
NOTARY_PROFILE="sidepulse-notary" \
./packaging/build_macos_pkg.sh
```

The resulting installer is written to `dist/`. On installation it places the
app in `/Applications`, links the `sidepulse` command into `/usr/local/bin`,
and configures hooks and per-user LaunchAgents for the logged-in user.

For local packaging verification when release certificates are unavailable,
run `ALLOW_UNSIGNED=1 ./packaging/build_macos_pkg.sh`. That output is explicitly
not suitable for distribution and cannot be notarized.
Set `SIDEPULSE_VERSION` (default `0.1.0`), `BUILD_NUMBER` (default `1.0.0`), and
`PYTHON_BIN` to select the Apple version, build number and build interpreter.
PKG filenames include the build number and architecture, plus `-local` for an
ad-hoc app; existing outputs are never overwritten.
