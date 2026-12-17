# PyInstaller spec for Tsunami NG.app; packaging/macos/build-app.sh runs it with
# TSUNAMI_NG_STAGE set to a folder holding:
#   bin/tsunami, bin/tsunamid          the macOS transfer programs
#   remote/<machine>/tsunami{,d}       Linux programs uploaded to servers, per uname -m
#   tsunami-ng.icns                    the app icon
#   VERSION
import os
from pathlib import Path

from PyInstaller.utils.hooks import collect_all

root = Path(SPECPATH).resolve().parent.parent
stage = Path(os.environ["TSUNAMI_NG_STAGE"])
version = (stage / "VERSION").read_text().strip()

# icons/tsunami-ng.png is left out on purpose: Qt would show it in the Dock while the app
# runs, in place of the app icon, which macOS draws with its own finish.
datas = [
    (str(root / "tsunami-ng-gui"), "."),
    (str(root / "LICENSE"), "."),
]
# Linux programs are data to the app: they are only ever uploaded, never run or signed here.
for machine in sorted(p for p in (stage / "remote").iterdir() if p.is_dir()):
    datas += [(str(machine / name), f"remote/{machine.name}") for name in ("tsunami", "tsunamid")]

a = Analysis(
    [str(root / "packaging" / "macos" / "tsunami-ng-mac.py")],
    pathex=[str(root)],
    binaries=[(str(stage / "bin" / name), "bin") for name in ("tsunami", "tsunamid")],
    datas=datas,
    # tsunami-ng-gui is run from source, so PyInstaller cannot see what it imports.
    hiddenimports=["tsunami_desktop", "tsunami_manager", "tsunami_qt"],
    excludes=["tkinter", "PyQt6", "gi"],
)
# tsunami-ng-watch, a second program in the same app. Apprise finds its services by listing its
# own folder, so it needs its source files there.
apprise_datas, apprise_binaries, apprise_imports = collect_all("apprise", include_py_files=True)
w = Analysis(
    [str(root / "packaging" / "macos" / "tsunami-ng-watch-mac.py")],
    pathex=[str(root)],
    binaries=apprise_binaries,
    datas=apprise_datas,
    hiddenimports=apprise_imports + ["watchdog.observers.fsevents"],
    excludes=["tkinter", "PyQt6", "PySide6", "gi"],
)
watch = EXE(PYZ(w.pure), w.scripts, [], exclude_binaries=True, name="tsunami-ng-watch", console=True,
            target_arch="arm64", codesign_identity=os.environ.get("CODESIGN_IDENTITY") or None)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="Tsunami NG", console=False,
          target_arch="arm64", codesign_identity=os.environ.get("CODESIGN_IDENTITY") or None)
coll = COLLECT(exe, a.binaries, a.datas, watch, w.binaries, w.datas, name="Tsunami NG")
app = BUNDLE(
    coll,
    name="Tsunami NG.app",
    icon=str(stage / "tsunami-ng.icns"),
    # Set BUNDLE_ID to a reverse domain of your own before signing for distribution.
    bundle_identifier=os.environ.get("BUNDLE_ID") or "local.tsunami-ng",
    version=version,
    info_plist={
        "CFBundleExecutable": "Tsunami NG",
        "CFBundleDisplayName": "Tsunami NG",
        "CFBundleShortVersionString": version,
        "LSMinimumSystemVersion": "12.0",
        "LSApplicationCategoryType": "public.app-category.utilities",
        "NSHighResolutionCapable": True,
        "NSHumanReadableCopyright": "GPL-3.0-or-later",
    },
)
