# PyInstaller spec for Tsunami NG on Windows (a folder, which the Inno Setup script installs).
# build.ps1 runs it with TSUNAMI_NG_STAGE set to a folder holding:
#   bin/tsunami.exe, bin/tsunamid.exe       the Windows transfer programs
#   remote/tsunami, remote/tsunamid,        the signed Linux programs uploaded to servers
#   remote/MANIFEST, remote/MANIFEST.sig
#   gpg/                                     gpgv.exe and its DLLs, which check that signature
#   tsunami-ng.ico                           the app icon
import os
from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules

root = Path(SPECPATH).resolve().parent.parent
stage = Path(os.environ["TSUNAMI_NG_STAGE"])

datas = [
    (str(root / "tsunami-ng-gui"), "."),
    (str(root / "LICENSE"), "."),
    (str(root / "icons" / "tsunami-ng.png"), "icons"),
    (str(root / "keys" / "release-key.gpg"), "keys"),
]
# The Linux programs are data to the app: only ever uploaded, never run here.
datas += [(str(stage / "remote" / name), "remote") for name in ("tsunami", "tsunamid", "MANIFEST", "MANIFEST.sig")]
binaries = [(str(stage / "bin" / name), "bin") for name in ("tsunami.exe", "tsunamid.exe")]
# gpgv and its DLLs, in a folder of their own.
gnupg = sorted(path for path in (stage / "gpg").iterdir() if path.is_file())
binaries += [(str(path), "gpg") for path in gnupg]
GNUPG_NAMES = {path.name.lower() for path in gnupg}

# What the app does not use of Qt: it imports only QtCore, QtGui and QtWidgets, draws with the
# Windows platform plugin, speaks English, and shows PNG, ICO and SVG images. PyInstaller's
# hooks bring in Qt Quick, QML, PDF, OpenGL (with a 20 MB software renderer), networking,
# a virtual keyboard and translations besides, over half the app's size.
UNUSED_QT = ("opengl32sw.dll", "Qt6Quick", "Qt6Qml", "Qt6Pdf", "Qt6OpenGL", "Qt6Network", "QtNetwork.",
             "Qt6VirtualKeyboard", "/translations/", "/plugins/platforminputcontexts/", "/plugins/tls/",
             "/plugins/networkinformation/", "/plugins/generic/", "/plugins/platforms/qdirect2d",
             "/plugins/platforms/qminimal", "/plugins/platforms/qoffscreen")
KEPT_IMAGE_FORMATS = ("qico", "qsvg")


def used(entry):
    name = "/" + entry[0].replace("\\", "/")
    if name.count("/") == 1 and Path(name).name.lower() in GNUPG_NAMES:
        return False        # a second copy of a GnuPG DLL, beside the app, that PyInstaller found gpgv needs
    if "/PySide6/" not in name:
        return True
    if "/plugins/imageformats/" in name:
        return Path(name).stem in KEPT_IMAGE_FORMATS
    return not any(part in name for part in UNUSED_QT)


a = Analysis(
    [str(root / "packaging" / "windows" / "tsunami-ng-win.py")],
    pathex=[str(root)],
    binaries=binaries,
    datas=datas,
    # tsunami-ng-gui is run from source, so PyInstaller cannot see what it imports.
    hiddenimports=["tsunami_desktop", "tsunami_manager", "tsunami_qt", "tsunami_sshmux", "tsunami_release",
                   *collect_submodules("paramiko")],
    excludes=["tkinter", "PyQt6", "gi", "PySide6.QtNetwork", "PySide6.QtQml", "PySide6.QtQuick",
              "PySide6.QtOpenGL", "PySide6.QtPdf"],
)
a.binaries = [entry for entry in a.binaries if used(entry)]
a.datas = [entry for entry in a.datas if used(entry)]
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="Tsunami NG", console=False,
          icon=str(stage / "tsunami-ng.ico"))
coll = COLLECT(exe, a.binaries, a.datas, name="Tsunami NG")
