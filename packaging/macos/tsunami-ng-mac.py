"""Entry point of the macOS app: tsunami-ng-gui, with the app's own programs and the Qt
interface. PyInstaller builds it into Tsunami NG.app (packaging/macos/build-app.sh)."""
import os
from pathlib import Path
import runpy
import sys

root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))

# Apps opened from the Finder get only the system's PATH; zstd and lz4 for compression
# are usually installed with Homebrew.
path = os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin").split(os.pathsep)
os.environ["PATH"] = os.pathsep.join(path + [d for d in ("/opt/homebrew/bin", "/usr/local/bin") if d not in path])
os.environ.setdefault("TSUNAMI_NG_TOOLKIT", "qt")

# The local pane opens where the app starts, unless the last session saved a folder (and it
# still exists). The Finder starts apps in /, so start in the home folder instead.
os.chdir(Path.home())

# The programs uploaded to servers are Linux builds, one per machine type, in remote/x86_64
# and remote/aarch64; RemoteSession.helper picks the server's. Nothing is at remote/tsunamid
# itself, so without these options the app's own macOS tsunamid would be the one uploaded.
# SSH runs this app to ask for passwords too (TSUNAMI_NG_ASKPASS), with the prompt as argument.
if os.environ.get("TSUNAMI_NG_ASKPASS") != "1":
    given = {argument.split("=", 1)[0] for argument in sys.argv[1:]}
    if "--server-binary" not in given:
        sys.argv[1:1] = ["--server-binary", str(root / "remote" / "tsunamid")]
    if "--remote-client-binary" not in given:
        sys.argv[1:1] = ["--remote-client-binary", str(root / "remote" / "tsunami")]

runpy.run_path(str(root / "tsunami-ng-gui"), run_name="__main__")
