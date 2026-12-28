"""Self-contained, onedir macOS app. Settings come from build_macos.py."""
import os
from pathlib import Path
from PyInstaller.utils.hooks import collect_all, collect_data_files, copy_metadata

root = Path(SPECPATH).parent
work = Path(os.environ["SIDEPULSE_BUILD_DIR"])
usb_data, usb_binaries, usb_imports = collect_all("libusb_package")
datas = collect_data_files("sidepulse.resources") + usb_data + copy_metadata("sidepulse")
datas += [(str(root / "LICENSE"), "."), (str(work / "build-info.json"), ".")]
a = Analysis(
    [str(root / "packaging/sidepulse_entry.py")],
    pathex=[],
    binaries=usb_binaries + [(str(work / "sd-eject-guard"), "sidepulse/resources")],
    datas=datas,
    hiddenimports=usb_imports + ["Cocoa", "JavaScriptCore", "WebKit", "ScriptingBridge", "certifi"],
    hookspath=[],
    runtime_hooks=[str(root / "packaging/runtime_hook.py")],
    excludes=["tkinter", "pytest", "IPython", "matplotlib"],
    noarchive=False,
)
pyz = PYZ(a.pure)
identity = os.environ.get("APP_SIGN_IDENTITY") or None
exe = EXE(
    pyz, a.scripts, [], exclude_binaries=True, name="SidePulse",
    debug=False, strip=False, upx=False, console=False,
    target_arch=os.environ["SIDEPULSE_ARCH"],
    codesign_identity=identity,
    entitlements_file=str(root / "packaging/entitlements.plist"),
)
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name="SidePulse")
app = BUNDLE(
    coll, name="SidePulse.app",
    icon=str(root / "src/sidepulse/resources/SidePulse.icns"),
    bundle_identifier=os.environ.get("APP_ID", "io.sidepulse.cli"),
    version=os.environ["SIDEPULSE_APP_VERSION"],
    info_plist={
        "CFBundleDisplayName": "SidePulse",
        "CFBundleShortVersionString": os.environ["SIDEPULSE_APP_VERSION"],
        "CFBundleVersion": os.environ["SIDEPULSE_BUILD_NUMBER"],
        "LSUIElement": True,
        "LSApplicationCategoryType": "public.app-category.developer-tools",
        "LSMinimumSystemVersion": "11.0",
        "NSHighResolutionCapable": True,
        "NSAppleEventsUsageDescription": "SidePulse opens the terminal or editor for the agent session you select.",
        "NSLocalNetworkUsageDescription": "SidePulse connects to your paired devices on the local network.",
        "NSRemovableVolumesUsageDescription": "SidePulse writes LED animations to your connected SidePulse device.",
        "NSHumanReadableCopyright": "Copyright © Peter Kuhar. MIT License.",
    },
)
