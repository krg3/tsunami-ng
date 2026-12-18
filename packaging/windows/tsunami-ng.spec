# PyInstaller spec for Tsunami NG on Windows (a folder, which the Inno Setup script installs).
# .github/workflows/windows.yml runs it with TSUNAMI_NG_STAGE set to a folder holding:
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
binaries += [(str(path), "gpg") for path in sorted((stage / "gpg").iterdir()) if path.is_file()]

a = Analysis(
    [str(root / "packaging" / "windows" / "tsunami-ng-win.py")],
    pathex=[str(root)],
    binaries=binaries,
    datas=datas,
    # tsunami-ng-gui is run from source, so PyInstaller cannot see what it imports.
    hiddenimports=["tsunami_desktop", "tsunami_manager", "tsunami_qt", "tsunami_sshmux", "tsunami_release",
                   *collect_submodules("paramiko")],
    excludes=["tkinter", "PyQt6", "gi"],
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="Tsunami NG", console=False,
          icon=str(stage / "tsunami-ng.ico"))
coll = COLLECT(exe, a.binaries, a.datas, name="Tsunami NG")
