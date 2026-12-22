# -*- mode: python ; coding: utf-8 -*-
# macOS build: dist/SimpleTrainer.app   (run from the project folder: pyinstaller packaging/SimpleTrainer-mac.spec)
# Riders, settings and recordings live in ~/Library/Application Support/SimpleTrainer, not in the app.
import os
from PyInstaller.utils.hooks import collect_all, collect_submodules

ROOT = os.path.abspath(os.path.join(SPECPATH, ".."))
VERSION = os.environ.get("APP_VERSION", "0.1.0")

datas = [(os.path.join(ROOT, "data", "workouts", "*.fit"), "workouts")]
binaries = []
hiddenimports = ["qasync"]
for pkg in ("bleak", "openant", "simpletrainer", "trainercal"):
    hiddenimports += collect_submodules(pkg, filter=lambda m: ".winrt" not in m and ".bluezdbus" not in m
                                        and ".p4android" not in m)
d, b, h = collect_all("libusb_package")      # ships libusb-1.0.dylib for the ANT+ stick
datas += d; binaries += b; hiddenimports += h

a = Analysis(
    [os.path.join(ROOT, "packaging", "simpletrainer_app.py")],
    pathex=[ROOT],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    excludes=["tkinter", "matplotlib", "winrt", "PySide6.QtWebEngineCore", "PySide6.QtWebEngineWidgets",
              "PySide6.QtPdf", "PySide6.Qt3DCore", "PySide6.QtQuick3D"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="SimpleTrainer", console=False,
          argv_emulation=False, target_arch=None, codesign_identity=None, entitlements_file=None)
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name="SimpleTrainer")
app = BUNDLE(
    coll,
    name="SimpleTrainer.app",
    bundle_identifier="local.simpletrainer",
    version=VERSION,
    info_plist={
        "CFBundleDisplayName": "Simple Trainer",
        "CFBundleShortVersionString": VERSION,
        "NSHighResolutionCapable": True,
        "LSMinimumSystemVersion": "12.0",
        # without these macOS closes the app the moment it touches Bluetooth
        "NSBluetoothAlwaysUsageDescription": "Simple Trainer connects to your trainer, power pedals and "
                                             "heart-rate strap over Bluetooth.",
        "NSBluetoothPeripheralUsageDescription": "Simple Trainer connects to your trainer, power pedals "
                                                 "and heart-rate strap over Bluetooth.",
    },
)
